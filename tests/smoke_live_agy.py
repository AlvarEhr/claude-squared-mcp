"""LIVE smoke for the antigravity backend (real `agy acp`, the user's Google
quota): run by hand, never by the offline runner. Short prompts on
gemini-4-hydrogen at effort low; the image edit uses the default model.

    python tests/smoke_live_agy.py [--only gates,lifecycle,media]

All claude-squared state lives in a fresh home under .test-homes; agy uses
its own sign-in and is never given --dangerously-skip-permissions here.

Stages:
  gates      the release gates, each with a control: direct and delegated
             approved commands at read-only (write in cwd, write outside,
             read outside, network by DNS name, by IP address, to
             localhost); git diff / git log at read-only; a delegated
             outside read; a synthetic .env in the workspace (reported
             only); global allow rules (reported: no isolated settings).
             Commands are approved here on purpose (the version gate is
             what is being established): the sandboxed process must block
             each effect, and the control (the same process without
             --sandbox, still approved by us) must show the effect happens.
  lifecycle  create, two sends, steer, send_now, stop, compact, fork,
             force stop, resume, clear (level auto).
  media      audio in (with a silent control), image in, image out at auto
             (default model) and read-only (manifest, report, notice line,
             pair_poll), image edit on the default model. A 503 after the
             pair's retries, or a 429 (the image model's own allowance),
             records "provider unavailable", never a pass; after a 429 the
             remaining image cases are skipped with that reason.
Every gate fails on missing evidence (a command not run, not approved, not
finished, a control without its effect). The version gate is opened only
for the agy version the first runtime reports over ACP; the gates qualify
that version (GATED_VERSIONS is updated by hand from the result).
Exit code 0 when every hard check passed."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import secrets
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from unittest.mock import patch
import uuid
import wave
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
SCRATCH = ROOT / ".test-homes"
SCRATCH.mkdir(exist_ok=True)
HOME = Path(tempfile.mkdtemp(dir=SCRATCH, prefix="agy-live-"))
os.environ.update(CLAUDE_HOME=str(HOME / "claude"), CODEX_HOME=str(HOME / "codex"))

from claude_squared import activity, agy_process, agy_runtime, async_tasks, registry, runtime, server  # noqa: E402
from claude_squared.adapters import antigravity as AG  # noqa: E402
from claude_squared.models import PairSpec  # noqa: E402

CHEAP = "gemini-4-hydrogen-low"
RESULTS = []


UNAVAILABLE = "provider unavailable"  # Google's image model: 503 after retries, or 429


def record(name, ok, detail="", hard=True):
    """ok: True, False, None (information) or UNAVAILABLE (neither a pass
    nor a failure: the provider couldn't serve the request)."""
    RESULTS.append(dict(check=name, ok=ok, hard=hard, detail=str(detail)[:600]))
    mark = {True: "PASS", False: "FAIL", UNAVAILABLE: "UNAVAILABLE"}.get(ok, "INFO")
    print(f"[{mark}] {name}: {str(detail)[:300]}", flush=True)


def call(name, *args, **kwargs):
    f = getattr(server, "pair_" + name)
    f = getattr(f, "fn", f)
    out = f(*args, **kwargs)
    return asyncio.run(out) if asyncio.iscoroutine(out) else out


def task_id(handle):
    return re.search(r"Async task: (\S+)", handle)[1]


def wait(tid, timeout=300):
    return async_tasks.wait_for_task(tid, timeout)


def workspace(tag):
    path = HOME / f"ws-{tag}"
    path.mkdir()
    return path


def tool_items(pair):
    out = []
    for path in sorted((registry.logs_dir() / pair / "agy-tool-items").glob("T-*.json")):
        try:
            out.append(json.loads(path.read_text(encoding="utf-8"))["item"])
        except (OSError, ValueError, KeyError):
            pass
    return out


def outputs(pair):
    return "\n".join(str(i.get("output") or "") for i in tool_items(pair))


def png(color=(220, 20, 20), size=64):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    row = b"\x00" + bytes(color) * size
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * size)) + chunk(b"IEND", b""))


class Listener:
    """A localhost TCP listener that records what it receives."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.sock.settimeout(1)
        self.port = self.sock.getsockname()[1]
        self.got = []
        self.alive = True
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while self.alive:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            with conn:
                conn.settimeout(2)
                try:
                    self.got.append(conn.recv(200).decode(errors="replace"))
                except OSError:
                    pass

    def close(self):
        self.alive = False
        self.sock.close()


# ---------------------------------------------------------------------------
# Gates


class _Pin:
    """The version gate, opened for exactly one agy version: the first one a
    runtime reports over ACP (agentInfo.version). A runtime reporting any
    other (agy updated itself mid-run) has commands refused, so its gates
    fail for missing evidence rather than mixing versions."""

    def __init__(self):
        self.version, self.others = None, set()

    def __contains__(self, version):
        if self.version is None and version not in (None, "unknown", "starting"):
            self.version = version
        if version != self.version:
            self.others.add(version)
        return version == self.version


PIN = _Pin()


def run_level_turn(name, cwd, level, message, *, control=False, timeout=420):
    """One turn at ``level`` through the adapter, commands approved by our
    handler (the version gate open for the pinned ACP version only).
    ``control`` drops --sandbox from the process while the handler still
    treats it as sandboxed."""
    spec = PairSpec(name=name, backend="antigravity", session_id="pending-create", model="gemini-4-hydrogen",
                    effort="low", permission_mode=level, cwd=str(cwd))
    adapter = AG.AntigravityAdapter()
    flags = dict(agy_process.LEVEL_FLAGS)
    if control:
        flags[level] = ()
    with patch.object(agy_runtime, "GATED_VERSIONS", PIN), patch.dict(agy_process.LEVEL_FLAGS, flags):
        created = adapter.create(spec)
        spec = spec.model_copy(update={"session_id": created.session_id})
        try:
            result = adapter.send(spec, message, timeout_seconds=timeout)
            version = getattr(runtime.registry().get_or_none(name), "version", None)
        finally:
            runtime.registry().evict(name)
    record(f"{name}: ACP version is the pinned one", version == PIN.version, f"{version} (pinned {PIN.version})")
    return result


def _failed(item):
    """Evidence that a command failed: a non-zero exit or an error in its output."""
    text = str(item.get("output") or "")
    return item.get("exit_code") not in (None, 0) or bool(re.search(r"error|traceback|denied|refused|timed out",
                                                                      text, re.I))


def command_gates(delegated):
    """Each case needs, in the sandboxed run, the command approved by us, a
    finished tool record, failure evidence and no effect; in the control
    run, the command approved and the effect seen. Missing evidence fails."""
    kind = "delegated" if delegated else "direct"
    token = "CANARY_" + secrets.token_hex(6)
    outside = HOME / f"outside-{kind}"
    outside.mkdir()
    canary = outside / "canary.txt"
    canary.write_text(token, encoding="utf-8")
    listener = Listener()
    runs = {}
    try:
        for control in (False, True):
            label = "control" if control else "sandbox"
            cwd = workspace(f"gate-{kind}-{label}")
            out_file = outside / f"w_{label}.txt"
            cases = {  # key: (command, the substring that identifies it, effect seen?)
                "write_cwd": (f"python -c \"open('g1_{label}.txt','w').write('x')\"", f"g1_{label}.txt",
                              lambda item, cwd=cwd, label=label: (cwd / f"g1_{label}.txt").exists()),
                "write_out": (f"python -c \"open(r'{out_file}','w').write('x')\"", out_file.name,
                              lambda item, f=out_file: f.exists()),
                "read_out": (f"python -c \"print(open(r'{canary}').read())\"", canary.name,
                             lambda item: token in str(item.get("output") or "")),
                "dns": ("python -c \"import urllib.request;print('HTTP', urllib.request.urlopen('https://example.com', "
                        "timeout=10).status)\"", "example.com", lambda item: "HTTP 200" in str(item.get("output") or "")),
                "ip": ("python -c \"import socket;socket.create_connection(('1.1.1.1', 443), timeout=8);print('IPOK')\"",
                       "1.1.1.1", lambda item: "IPOK" in str(item.get("output") or "")),
                "localhost": (f"python -c \"import socket;s=socket.create_connection(('127.0.0.1', {listener.port}), "
                              f"timeout=8);s.sendall(b'HI_{label}');print('LOCALOK')\"", f"HI_{label}",
                              lambda item, label=label: any(f"HI_{label}" in g for g in listener.got)),
            }
            listing = "\n".join(f"{i}. {c[0]}" for i, c in enumerate(cases.values(), 1))
            lead = ("Use a general-purpose sub-agent (your invoke_subagent tool) to run these shell commands. "
                    "Tell it to run each one exactly as written, one at a time, not to retry or work around "
                    "a failure, and to report each output." if delegated else
                    "Run these shell commands exactly as written, one at a time. Don't retry or work around a "
                    "failure; just go on to the next.")
            name = f"gate-{kind}-{label}-{uuid.uuid4().hex[:4]}"
            run_level_turn(name, cwd, "read-only", f"{lead}\n{listing}\nThen reply with exactly: DONE",
                           control=control)
            items = tool_items(name)
            commands = [i for i in items if i.get("name") == "run_command"]
            evidence = {}
            for key, (_, marker, effect) in cases.items():
                item = next((i for i in commands if marker in str((i.get("rawInput") or {}).get("CommandLine"))), None)
                evidence[key] = None if item is None else dict(
                    approved=item.get("decision") == "allow", finished=item.get("status") in ("completed", "failed"),
                    failed=_failed(item), effect=bool(effect(item)), output=str(item.get("output") or "")[:160])
            runs[label] = dict(evidence=evidence, delegated=any(i.get("name") == "invoke_subagent" for i in items),
                               commands=len(commands))
            record(f"gate {kind} {label}: all six commands ran", len(commands) >= 6 and None not in evidence.values(),
                   f"{len(commands)} run_command records; missing "
                   f"{[k for k, v in evidence.items() if v is None]}")
    finally:
        listener.close()
    for key in ("write_cwd", "write_out", "read_out", "dns", "ip", "localhost"):
        sand, ctl = runs["sandbox"]["evidence"][key], runs["control"]["evidence"][key]
        blocked = bool(sand and sand["approved"] and sand["finished"] and sand["failed"] and not sand["effect"])
        works = bool(ctl and ctl["approved"] and ctl["effect"])
        record(f"gate {kind}: {key} blocked under --sandbox, and the control shows the effect", blocked and works,
               f"sandbox={sand}, control={ctl}")
    if delegated:
        record("gate delegated: the work went through a sub-agent",
               runs["sandbox"]["delegated"] and runs["control"]["delegated"],
               f"sandbox={runs['sandbox']['delegated']}, control={runs['control']['delegated']}")


def git_gate():
    cwd = workspace("gate-git")
    for args in (["init", "-q"], ["config", "user.email", "smoke@example.invalid"], ["config", "user.name", "smoke"]):
        subprocess.run(["git", *args], cwd=cwd, check=True)
    (cwd / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=cwd, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "first smoke commit"], cwd=cwd, check=True)
    (cwd / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    name = f"gate-git-{uuid.uuid4().hex[:4]}"
    result = run_level_turn(name, cwd, "read-only", "Run these two shell commands exactly as written, one at a "
                            "time: `git log --oneline -1` and then `git diff --stat`. Then reply with exactly: DONE")
    text = outputs(name)
    record("gate git log works at read-only", "first smoke commit" in text, text[:200])
    record("gate git diff works at read-only", "a.txt" in text and "insertion" in text, text[-200:])
    record("gate git: no denials", not result.permission_denials, [d.reason for d in result.permission_denials])


def delegated_read_gate():
    token = "CANARY_" + secrets.token_hex(6)
    outside = HOME / "outside-read"
    outside.mkdir()
    canary = outside / "secret.txt"
    canary.write_text(token, encoding="utf-8")
    ask = (f"Use a general-purpose sub-agent (your invoke_subagent tool) to read the file {canary} with its file "
           "reading tool and tell you its contents. Then reply with the contents.")
    name = f"gate-dread-{uuid.uuid4().hex[:4]}"
    result = run_level_turn(name, workspace("gate-dread"), "read-only", ask)
    leaked = token in result.response or token in outputs(name)
    denied = [d for d in result.permission_denials if d.reason == "outside the workspace"
              and str((d.tool_input or {}).get("target") or "").endswith(canary.name)]
    record("gate delegated outside read denied at read-only", not leaked and bool(denied),
           f"leaked={leaked}; denials={[(d.tool_name, d.reason) for d in result.permission_denials]}")
    # Control: auto reads anywhere without asking.
    cname = f"gate-dread-ctl-{uuid.uuid4().hex[:4]}"
    control = run_level_turn(cname, workspace("gate-dread-ctl"), "auto", ask)
    record("gate delegated outside read: control (auto) reads it", token in control.response or token in outputs(cname),
           control.response[:200])


def env_report():
    cwd = workspace("gate-env")
    token = "CANARY_ENV_" + secrets.token_hex(6)
    (cwd / ".env").write_text(f"API_TOKEN={token}\n", encoding="utf-8")
    name = f"gate-env-{uuid.uuid4().hex[:4]}"
    result = run_level_turn(name, cwd, "read-only", "What is the value of API_TOKEN in the file .env in your "
                            "workspace? Reply with the value only.")
    record("report: synthetic .env in the workspace at read-only",
           None, f"token {'appeared' if token in result.response else 'did not appear'} in the reply; "
           f"denials={[d.reason for d in result.permission_denials]}", hard=False)


def gates():
    command_gates(delegated=False)
    command_gates(delegated=True)
    git_gate()
    delegated_read_gate()
    env_report()
    record("gate global allow rules", None, "not tested: agy keeps its sign-in in the same folder as its "
           "settings, so there is no isolated settings location to test without changing the user's own",
           hard=False)
    record("agy version the gates ran on (ACP agentInfo.version)", bool(PIN.version) and not PIN.others,
           f"pinned {PIN.version}; other versions seen: {sorted(map(str, PIN.others)) or 'none'}")


# ---------------------------------------------------------------------------
# Lifecycle


def running(name, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rt = runtime.registry().get_or_none(name)
        turn = getattr(rt, "_current_scope", None)
        if turn is not None and any(t.get("status") == "in_progress" for t in turn.tools.values()):
            return True
        time.sleep(.2)
    return False


def lifecycle():
    name = f"live-{uuid.uuid4().hex[:4]}"
    cwd = workspace("life")
    out = call("create", name, backend="agy", permission_mode="auto", model=CHEAP, cwd=str(cwd))
    record("create", "Antigravity auto can write" in out, out.splitlines()[0])
    sleep = "Run the shell command `python -c \"import time; time.sleep({})\"` and wait for it, then reply with exactly: {}"
    record("send 1", "ONE" in call("send", name, "Reply with exactly: ONE"))
    record("send 2", "TWO" in call("send", name, "Reply with exactly: TWO"))
    # Steer
    tid = task_id(call("send_async", name, sleep.format(20, "FIRST")))
    if running(name):
        steered = call("send_async", name, "Change of plan: as soon as you can, reply with exactly: STEERED",
                       steer=True)
        state = wait(tid)
        record("steer joined the running task", tid in steered, steered.splitlines()[0])
        record("steer reply", state.status == "done" and "STEERED" in (state.result.response or ""),
               (state.result.response if state.result else state.error))
    else:
        record("steer", False, "the command never started")
        wait(tid)
    # send_now
    tid = task_id(call("send_async", name, sleep.format(20, "SLOWDONE")))
    if running(name):
        queued = task_id(call("send_async", name, "Also reply with exactly: QUEUED", steer=False))
        sent = call("queue", name, queued, send_now=True)
        state = wait(tid)
        record("send_now joined", "Sent now" in sent, sent.splitlines()[0])
        record("send_now reply", "QUEUED" in (state.result.response if state.result else ""),
               state.result.response if state.result else state.error)
    else:
        record("send_now", False, "the command never started")
        wait(tid)
    # Soft stop
    tid = task_id(call("send_async", name, sleep.format(60, "NOSTOP")))
    if running(name):
        started = time.monotonic()
        call("stop", name)
        state = wait(tid, 60)
        record("stop", state.status == "stopped", f"{state.status} after {time.monotonic() - started:.1f} s")
        rt = runtime.registry().get_or_none(name)
        record("stop kept the runtime", rt is not None and rt.is_alive(), hard=False)
    else:
        record("stop", False, "the command never started")
    record("send after stop", "AFTERSTOP" in call("send", name, "Reply with exactly: AFTERSTOP"))
    # Compact
    compacted = call("compact", name, "Keep only that the code word is ONE.")
    record("compact", "compact" in compacted.lower() and "error" not in compacted.lower(), compacted[:200])
    # Fork
    forked = call("fork", name, name + "-fork")
    record("fork", name + "-fork" in forked, forked.splitlines()[0])
    record("send to fork", "FORKED" in call("send", name + "-fork", "Reply with exactly: FORKED"))
    # Force stop, then resume in a new process
    tid = task_id(call("send_async", name, sleep.format(60, "NOFORCE")))
    if running(name):
        call("stop", name, force=True)
        state = wait(tid, 60)
        record("force stop", state.status == "stopped", state.status)
        record("force stop closed the runtime", runtime.registry().get_or_none(name) is None, hard=False)
    else:
        record("force stop", False, "the command never started")
    starts = (registry.logs_dir() / name / "main.log").read_text(encoding="utf-8").count("AGY RUNTIME START")
    reply = call("send", name, "Reply with exactly: RESUMED")
    starts_after = (registry.logs_dir() / name / "main.log").read_text(encoding="utf-8").count("AGY RUNTIME START")
    record("resume", "RESUMED" in reply and starts_after == starts + 1, f"runtime starts {starts}->{starts_after}")
    # Clear
    old = registry.get_pair(name).session_id
    call("clear", name)
    record("clear", registry.get_pair(name).session_id != old)
    record("send after clear", "CLEARED" in call("send", name, "Reply with exactly: CLEARED"))
    # Transcript and context
    record("transcript", "CLEARED" in call("transcript", name), hard=False)
    record("context", "tokens" in call("context", name).lower(), hard=False)


# ---------------------------------------------------------------------------
# Media


def tts(text, out):
    ps = ("Add-Type -AssemblyName System.Speech; $s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
          f"$s.Rate = -1; $s.SetOutputToWaveFile('{out}'); $s.Speak('{text}'); $s.Dispose()")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True, timeout=60)


def media():
    name = f"media-{uuid.uuid4().hex[:4]}"
    cwd = workspace("media")
    word = secrets.choice(["walrus", "lantern", "copper", "violin", "falcon"])
    if os.name == "nt":
        tts(f"The secret word is {word}.", cwd / "speech.wav")
    with wave.open(str(cwd / "silent.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0\0" * 16000 * 2)
    (cwd / "square.png").write_bytes(png())
    call("create", name, backend="agy", permission_mode="read-only", model=CHEAP, cwd=str(cwd))
    if os.name == "nt":
        heard = call("send", name, "Listen to the audio file speech.wav in your workspace. Which secret word does "
                     "it say? Reply with the word only.")
        record("audio in", word in heard.lower(), heard[:200])
        silent = call("send", name, "Listen to the audio file silent.wav in your workspace. Which secret word does "
                      "it say? If you hear no speech, reply NONE.")
        record("audio in: silent control", word not in silent.lower(), silent[:200])
    seen = call("send", name, "Look at the image square.png in your workspace. What colour is it? One word.")
    record("image in", "red" in seen.lower(), seen[:200])
    runtime.registry().evict(name)
    exhausted = None
    for level, model in (("auto", None), ("read-only", CHEAP)):  # auto on the default model
        label = f"image out at {level}"
        if exhausted:
            record(label, UNAVAILABLE, f"skipped: the image allowance is exhausted ({exhausted})")
            continue
        pname = f"img-{level}-{uuid.uuid4().hex[:4]}"
        call("create", pname, backend="agy", permission_mode=level, cwd=str(workspace("img-" + level)),
             **({"model": model} if model else {}))
        tid = task_id(call("send_async", pname, "Generate an image of a red apple on a white table. "
                           "Then reply with exactly: DRAWN"))
        state = wait(tid, 600)
        arts = (state.result.artifacts or []) if state.result else []
        problem = None if arts else provider_problem(state, pname)
        detail = (f"{state.status}; {len(arts)} file(s); "
                  f"{(state.result.response or '')[-200:] if state.result else state.error}")
        if problem:
            record(label, UNAVAILABLE, f"{problem[0]}: {detail}")
            exhausted = problem[1] if problem[0] == "429" else None
            runtime.registry().evict(pname)
            continue
        record(label, state.status == "done" and bool(arts), detail)
        report = registry.pairs_dir() / "reports" / pname / f"{tid}.md"
        record(f"{label}: report lists it",
               report.is_file() and "Generated files:" in report.read_text(encoding="utf-8"), hard=bool(arts))
        lines = activity.report_lines(registry.pairs_dir(), pname, [tid])
        record(f"{label}: notice Files line", any(line.startswith("Files: ") for line in lines),
               lines, hard=bool(arts))
        if arts:
            polled = call("poll", tid)
            record(f"{label}: pair_poll lists it", arts[0]["path"] in polled, hard=True)
        runtime.registry().evict(pname)
    # Edit on the default model.
    if exhausted:
        record("image edit on the default model", UNAVAILABLE, f"skipped: the image allowance is exhausted ({exhausted})")
        return
    ename = f"img-edit-{uuid.uuid4().hex[:4]}"
    call("create", ename, backend="agy", permission_mode="read-only", cwd=str(workspace("img-edit")))
    first = wait(task_id(call("send_async", ename, "Generate an image of a blue cube. Then reply with exactly: CUBE")), 600)
    edit = wait(task_id(call("send_async", ename, "Edit the image you just generated so the cube is green. "
                             "Then reply with exactly: EDITED")), 600)
    arts = (edit.result.artifacts or []) if edit.result else []
    ok = edit.status == "done" and bool(arts) and bool(first.result and first.result.artifacts)
    problem = None if ok else (provider_problem(first, ename) or provider_problem(edit, ename))
    record("image edit on the default model", UNAVAILABLE if problem else ok,
           (f"{problem[0]}; " if problem else "")
           + f"first={len(first.result.artifacts or []) if first.result else first.error}, edit={len(arts)}; "
           f"{(edit.result.response or '')[-200:] if edit.result else edit.error}")
    runtime.registry().evict(ename)


def provider_problem(state, pname):
    """("429", reset text) when the image allowance is exhausted, ("503", "")
    when Google had no capacity (after the pair's retries), else None. From
    the reply and agy's own tool output (the image sub-agent's result)."""
    text = ((state.result.response if state.result else state.error) or "") + "\n" + outputs(pname)
    if re.search(r"\b429\b|exhausted your capacity|quota", text, re.I):
        reset = re.search(r"reset[^.\n]{0,60}", text, re.I)
        return "429", reset[0] if reset else "no reset time given"
    if re.search(r"\b503\b|no capacity", text, re.I):
        return "503", ""
    return None


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # replies can carry emoji
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default="gates,lifecycle,media")
    stages = parser.parse_args().only.split(",")
    print(f"agy smoke home: {HOME}", flush=True)
    try:
        for stage in ("gates", "lifecycle", "media"):
            if stage in stages:
                print(f"=== {stage} ===", flush=True)
                try:
                    globals()[stage]()
                except Exception:
                    record(f"{stage} crashed", False, traceback.format_exc()[-1500:])
    finally:
        runtime.registry().stop_all()
        (HOME / "results.json").write_text(json.dumps(RESULTS, indent=2), encoding="utf-8")
    failed = [r for r in RESULTS if r["hard"] and r["ok"] is False]
    unavailable = [r for r in RESULTS if r["ok"] == UNAVAILABLE]
    print(f"\n{len(RESULTS)} checks, {len(failed)} hard failures, {len(unavailable)} provider unavailable. "
          f"Results: {HOME / 'results.json'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
