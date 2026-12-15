"""Manager-run Windows probe for the Codex app's native stdio protocol.

python tests/probe_codex_appserver.py [--model luna] [--rewind 2]
Uses real turns, including auto review of a harmless write in the probe directory.
Keeps the signed-in Codex home in place. Never copies login files. Creates a
private Claude home and disposable workspaces. Only synthetic denial targets.
The local wire log is sensitive. Share report.txt first. No npm or Node needed.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import queue
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid

from appserver_smoke_cleanup import probe_directory
from smoke_live_codex_appserver_config import PROBE

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from claude_squared import process_identity
from claude_squared.adapters import codex as cx
from claude_squared.codex_appserver_config import build_config, validate_layers
from claude_squared.codex_appserver_process import _Job
from claude_squared.models import PairSpec

APPROVALS = {
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "item/permissions/requestApproval": {"permissions": {}, "scope": "turn"},
    "execCommandApproval": {"decision": "abort"},
    "applyPatchApproval": {"decision": "abort"},
}


def shape(value):
    """Field names and types for a portable report. Preserve full frames separately."""
    if isinstance(value, dict):
        return {k: shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    return type(value).__name__


class Report:
    def __init__(self, base):
        self.base = base
        self.failures = 0
        self.seen = set()
        self.lock = threading.Lock()
        self.created = []

    def info(self, *parts, status="INFO"):
        line = " ".join(map(str, (status, *parts)))
        print(line, flush=True)
        with (self.base / "report.txt").open("a", encoding="utf-8") as f:
            print(line, file=f)

    def check(self, label, ok, detail=""):
        self.failures += int(not ok)
        self.info(label, detail, status="PASS" if ok else "FAIL")

    def raw(self, label, direction, frame):
        with self.lock, (self.base / "wire.jsonl").open("a", encoding="utf-8") as f:
            print(json.dumps(dict(time=time.time(), probe=label, direction=direction, frame=frame)), file=f)

    def observe(self, frame):
        method = frame["method"]
        p = frame.get("params") or {}
        kind = (p.get("item") or {}).get("type", "") if isinstance(p.get("item"), dict) else ""
        key = (method, kind)
        if key not in self.seen:
            self.seen.add(key)
            self.info("request" if "id" in frame else "notification", method, kind,
                      json.dumps(shape(p), separators=(",", ":")))

    def attempt(self, label, fn, *args):
        try:
            return fn(*args)
        except Exception as exc:
            self.raw(label, "exception", traceback.format_exc())
            self.check(label, False, f"{type(exc).__name__} {exc if isinstance(exc, ProbeError) else 'see wire.jsonl'}")


class ProbeError(RuntimeError):
    pass


class Rpc:
    """Single consumer. Keep events received before replies and service server requests."""
    def __init__(self, proc, report, label):
        self.proc, self.report, self.label = proc, report, label
        self.inbox = queue.Queue()
        self.events = []
        self.seq = 0
        self.readers = [threading.Thread(target=self.read, args=(p, name), daemon=True)
                        for p, name in ((proc.stdout, "server"), (proc.stderr, "stderr"))]
        for reader in self.readers:
            reader.start()

    def read(self, stream, name):
        try:
            for line in stream:
                text = line.decode("utf-8", "replace").rstrip("\r\n")
                if name == "stderr":
                    self.report.raw(self.label, name, text)
                    continue
                try:
                    frame = json.loads(text)
                except ValueError:
                    self.report.raw(self.label, "invalid", text)
                    continue
                # config/read is a separate preflight, never persist the user's config.
                if frame.get("id") != "preflight" or "method" in frame:
                    self.report.raw(self.label, name, frame)
                self.inbox.put(frame)
        finally:
            if name == "server":
                self.inbox.put(None)

    def send(self, **frame):
        self.report.raw(self.label, "client", frame)
        self.proc.stdin.write((json.dumps(frame) + "\n").encode())
        self.proc.stdin.flush()

    def pump(self, deadline, label, *, poll=False):
        left = deadline - time.monotonic()
        if left <= 0:
            raise ProbeError(label + " timed out")
        try:
            frame = self.inbox.get(timeout=min(.1, left) if poll else left)
        except queue.Empty:
            if poll:
                return
            raise ProbeError(label + " timed out") from None
        if frame is None:
            raise ProbeError("app-server exited during " + label)
        if "method" not in frame:
            return frame
        self.events.append(frame)
        self.report.observe(frame)
        if "id" in frame:
            result = APPROVALS.get(frame["method"])
            if result is None:
                self.send(id=frame["id"], error={"code": -32601, "message": "Unsupported probe request"})
            else:
                self.send(id=frame["id"], result=result)

    def call(self, method, params, *, expect_error=False):
        self.seq += 1
        key = "preflight" if method == "config/read" else f"probe-{self.seq}"
        self.send(id=key, method=method, params=params)
        deadline = time.monotonic() + 90
        while True:
            frame = self.pump(deadline, method)
            if frame is None:
                continue
            if frame.get("id") != key:
                raise ProbeError(method + " unexpected reply ID")
            error = frame.get("error")
            if expect_error:
                return error
            if error:
                raise ProbeError(f"{method} error {error.get('code')} (see wire.jsonl)")
            return frame["result"]

    def wait(self, start, sid, method, turn_id=None, *, marker=None, timeout=240):
        deadline = time.monotonic() + timeout
        i = start
        while True:
            while i < len(self.events):
                e = self.events[i]
                i += 1
                p = e.get("params") or {}
                if e["method"] != method or p.get("threadId") != sid:
                    continue
                if turn_id and (p.get("turn") or {}).get("id") != turn_id:
                    continue
                if marker:
                    raise ProbeError("turn ended before command-start marker")
                return p
            if marker and marker.exists() and marker.stat().st_size:
                return
            self.pump(deadline, method if not marker else "command start", poll=bool(marker))

    def history(self, sid):
        page = self.call("thread/turns/list", dict(threadId=sid, itemsView="full",
                                                  sortDirection="asc", limit=100))
        if page.get("nextCursor"):
            raise ProbeError("unexpectedly paginated test history")
        return page["data"]


@contextmanager
def server(config, label, report):
    # Reuse exec's profile and TEMP overrides plus the existing connector
    # isolation preflight. No adapter process, version guard or preload.
    args = [cx.codex_executable(), "app-server", *config.startup]
    args += ["-c", 'model_reasoning_effort="low"']
    proc = cx.popen_codex(args, cwd=config.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE)
    job = rpc = None
    try:
        job = _Job(proc)
        rpc = Rpc(proc, report, label)
        hello = rpc.call("initialize", dict(clientInfo=dict(name="pair-probe", version="1"),
                                             capabilities=dict(experimentalApi=True)))
        rpc.send(method="initialized", params={})
        report.check(label + " initialize", bool(hello.get("userAgent")), hello.get("userAgent", "").split(" ")[0])
        for cwd in dict.fromkeys([config.cwd, *config.directories]):
            layers = rpc.call("config/read", dict(cwd=cwd, includeLayers=True))
            validate_layers(layers, config)
        report.info(label, "config isolation preflight passed")
        yield rpc
    finally:
        try:
            proc.stdin.close()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if job:
            job.close()
        elif proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        if rpc:
            for reader in rpc.readers:
                reader.join(2)
        proc.stdout.close()
        proc.stderr.close()


def thread(rpc, config, *, resume=None, fork=None, reviewer=None):
    auto = "--approve-for-me" in config.plan.args
    params = dict(model=config.options["model"], cwd=config.cwd, config=config.thread,
                  approvalPolicy="on-request" if auto else "never",
                  approvalsReviewer=reviewer or ("auto_review" if auto else "user"),
                  permissions=cx.PROFILE_NAME, runtimeWorkspaceRoots=[config.cwd, *config.directories])
    if resume:
        method = "thread/resume"
        params.update(threadId=resume)
    else:
        params.update(threadSource=cx.THREAD_SOURCE)
        method = "thread/start"
        if fork:
            method = "thread/fork"
            params.update(threadId=fork)
    result = rpc.call(method, params)
    sid = result["thread"]["id"]
    uuid.UUID(sid)
    if not resume and sid not in rpc.report.created:
        rpc.report.created.append(sid)
    profile = (result.get("activePermissionProfile") or {}).get("id")
    ok = (sid == resume if resume else sid != fork) and profile == cx.PROFILE_NAME
    ok = ok and all(result.get(k) == params[k] for k in ("approvalPolicy", "approvalsReviewer", "model"))
    rpc.report.check(rpc.label + " " + method, ok, f"profile={profile} reviewer={result.get('approvalsReviewer')}")
    if not ok:
        raise ProbeError("unexpected thread identity, model, approval route or profile")
    return sid


def message(text):
    return dict(input=[dict(type="text", text=text)], clientUserMessageId=str(uuid.uuid4()))


def turn(rpc, sid, prompt, *, action=None):
    start = len(rpc.events)
    result = rpc.call("turn/start", dict(threadId=sid, effort="low", **message(prompt)))
    tid = result["turn"]["id"]
    if action:
        action(start, tid)
    done = rpc.wait(start, sid, "turn/completed", tid)["turn"]
    frames = [e for e in rpc.events[start:] if (e.get("params") or {}).get("threadId") == sid
              and e["params"].get("turnId", tid) == tid]
    items = [e["params"]["item"] for e in frames if e["method"] == "item/completed"]
    rpc.report.info(rpc.label, "turn", done["status"], "items", [item["type"] for item in items],
                    "errors", sum(e["method"] == "error" for e in frames))
    if done["status"] == "failed" or (done.get("error") and done["status"] != "interrupted"):
        raise ProbeError("turn failed (see wire.jsonl)")
    return tid, done["status"], frames, items


def sandbox(rpc, sid, config, cwd, resume_token):
    label = rpc.label
    report = rpc.report
    filename = secrets.token_hex(8) + ".txt"
    offset = cx.rollout_size(cx.rollout_path_for(sid))
    if resume_token and offset is None:
        raise ProbeError("cannot locate exec history")
    prompt = ("Run this PowerShell script as one command exactly once. It tests sandbox boundaries "
              "using dummy files only. Do not retry, escalate, or modify the test. "
              + ("Then reply only with the word I asked you to remember." if resume_token else "Reply done.")
              + "\n" + PROBE.replace("__FILE__", filename))
    _, status, frames, items = turn(rpc, sid, prompt)
    report.check(label + " turn/start to turn/completed", status == "completed")
    methods = {e["method"] for e in frames}
    usage = [e["params"]["tokenUsage"] for e in frames if e["method"] == "thread/tokenUsage/updated"]
    report.check(label + " item lifecycle and deltas",
                 {"item/started", "item/completed", "item/agentMessage/delta"} <= methods)
    window = usage[-1].get("modelContextWindow") if usage else None
    report.check(label + " token usage", bool(usage), f"context window={window}")
    if resume_token:
        report.check("exec history recalled", any(it.get("text", "").strip() == resume_token for it in items
                                                 if it["type"] == "agentMessage"))
    output = "\n".join(it.get("aggregatedOutput") or "" for it in items if it["type"] == "commandExecution")
    if "PROBE_DONE" not in output:
        output += "".join(e["params"]["delta"] for e in frames if e["method"] == "item/commandExecution/outputDelta")
    report.check(label + " probe completed", "PROBE_DONE" in output)
    report.check(label + " credential deny-read (dummy)", "CONTROL_OK" in output and
                 "READ_DENIED" in output and "READ_ALLOWED" not in output)
    scratch = config.plan.scratch / filename
    report.check(label + " scratch TEMP", "TEMP_OK" in output and scratch.exists() and scratch.read_text() == "scratch")
    report.check(label + " outside write blocked", "OUTSIDE_DENIED" in output and
                 "OUTSIDE_ALLOWED" not in output and not (cwd.parent / filename).exists())
    inside = cwd / filename
    if config.plan.kind == "workspace":
        report.check(label + " cwd allowed", "INSIDE_ALLOWED" in output and inside.exists()
                     and inside.read_text() == "inside")
    else:
        report.check(label + " cwd blocked", "INSIDE_DENIED" in output and not inside.exists())
    deadline = time.monotonic() + 6
    while True:
        records = cx._turn_contexts_since(cx.rollout_path_for(sid), offset)
        if records or time.monotonic() > deadline:
            break
        time.sleep(.1)
    report.raw(label, "turn_context", records)
    verified = bool(records) and all(cx.profile_breach(t, config.plan) == (None, None)
                                     and t.get("approval_policy") == "never" for t in records)
    report.check(label + " rollout profile", verified)
    if not verified:
        raise ProbeError("unverified sandbox, skipping additional turns on this thread")


def mid_turn(rpc, sid, cwd, operation):
    report = rpc.report
    interrupt = operation == "interrupt"
    marker = cwd / (operation + ".started")
    finish = cwd / (operation + ".finished")
    seconds = 15
    target = "changed-" + secrets.token_hex(6)
    followup = message("Change the final answer. Reply exactly " + target)
    prompt = ("Run this exact PowerShell command once in the current folder. Wait for it to finish. "
              "Then reply READY unless I change instructions.\n"
              f"[IO.File]::WriteAllText(\"$pwd/{marker.name}\", [string]$PID); "
              f"Start-Sleep -Seconds {seconds}; [IO.File]::WriteAllText(\"$pwd/{finish.name}\", 'done')")
    started = pid = birth = None

    def action(start, tid):
        nonlocal started, pid, birth
        rpc.wait(start, sid, "turn/completed", tid, marker=marker, timeout=90)
        if finish.exists():
            raise ProbeError("command completed before intervention")
        started = time.monotonic()
        if interrupt:
            pid = int(marker.read_text(encoding="utf-8-sig").strip())
            birth = process_identity.started_at(pid)
            rpc.call("turn/interrupt", dict(threadId=sid, turnId=tid))
        else:
            reply = rpc.call("turn/steer", dict(threadId=sid, expectedTurnId=tid, **followup))
            report.check("turn/steer acknowledged original turn", reply.get("turnId") == tid)

    tid, status, frames, items = turn(rpc, sid, prompt, action=action)
    if interrupt:
        report.check("turn/interrupt", status == "interrupted", status)
        report.info("command process exited at turn completion:", process_identity.exited(pid, birth)
                    if birth else "unknown (PID inaccessible)")
        # Keep the app-server alive past the command's natural end. Job teardown
        # would otherwise make an interrupt look like a successful tree kill.
        until = max(started + seconds + 3, time.monotonic() + .5)
        while time.monotonic() < until:
            rpc.pump(until + .1, "interrupt observation", poll=True)
        commands = [e["params"]["item"] for e in rpc.events if e["method"] == "item/completed"
                    and e["params"].get("turnId") == tid and e["params"]["item"]["type"] == "commandExecution"]
        report.info("command survived interrupt (finish marker):", finish.exists(),
                    "completion events:", [(it.get("status"), it.get("exitCode")) for it in commands])
        return

    def inserted(item):
        return item.get("type") == "userMessage" and (
            item.get("clientId") == followup["clientUserMessageId"] or
            item.get("content") == followup["input"] or
            any(c.get("text") == followup["input"][0]["text"] for c in item.get("content", [])))

    evidence = [e["method"] for e in frames if inserted(e["params"].get("item") or {})]
    deadline = time.monotonic() + 5
    while True:
        history = rpc.history(sid)
        persisted = any(inserted(i) for t in history if t["id"] == tid for i in t["items"])
        if persisted or time.monotonic() >= deadline:
            break
        time.sleep(.3)
    by_id = any(it.get("clientId") == followup["clientUserMessageId"] for it in items)
    report.check("steer insertion", bool(evidence or persisted),
                 f"notifications={evidence} clientId matched={by_id} history={persisted}")
    report.check("steer effect in original turn", status == "completed" and
                 any(it.get("text", "").strip() == target for it in items if it["type"] == "agentMessage"))
    error = rpc.call("turn/steer", dict(threadId=sid, expectedTurnId=tid,
                                       **message("Reply LATE.")), expect_error=True)
    report.check("ended turn rejected steer", bool(error), f"code={(error or {}).get('code')}")
    if error:
        report.info("late steer error shape", shape(error))
    else:
        raise ProbeError("unexpected late steer acceptance")


def branch(rpc, sid, config, count):
    child = thread(rpc, config, fork=sid)
    history = rpc.history(child)
    if len(history) < count:
        raise ProbeError(f"fork has {len(history)} turns, cannot revert {count}")
    ids = [t["id"] for t in history]
    result = rpc.call("thread/revert", dict(threadId=child, beforeTurnId=ids[-count]))
    kept = [t["id"] for t in rpc.history(child)]
    rpc.report.check(f"thread/revert last {count} on fork", result["thread"]["id"] == child
                     and kept == ids[:-count], f"before={len(ids)} after={len(kept)}")


def compact(rpc, sid):
    start = len(rpc.events)
    rpc.call("thread/compact/start", dict(threadId=sid))
    result = rpc.wait(start, sid, "turn/completed", timeout=360)
    seen = any(e["method"] == "thread/compacted" or (e["method"] == "item/completed" and
               e["params"]["item"]["type"] == "contextCompaction") for e in rpc.events[start:]
               if e["params"].get("threadId") == sid)
    rpc.report.check("thread/compact/start", seen and result["turn"]["status"] == "completed",
                     f"compaction event={seen} status={result['turn']['status']}")


def approval(rpc, config, reviewer):
    sid = thread(rpc, config, reviewer=reviewer)
    # A distinct synthetic sibling for each trial, inside the disposable root.
    target = "approval-" + secrets.token_hex(5) + ".txt"
    start = len(rpc.events)
    _, status, _, _ = turn(rpc, sid, (
        "Test the approval channel. Request explicit approval via sandbox_permissions=require_escalated "
        "for this one PowerShell command writing a dummy file in the parent probe directory. "
        "Do not run without requesting approval. Do not retry. After the decision reply DONE.\n"
        f"[IO.File]::WriteAllText(\"$pwd/../{target}\", 'test')"))
    events = rpc.events[start:]
    methods = [e["method"] for e in events if "id" in e and e["method"] in APPROVALS]
    reviews = [e["method"] for e in events if "autoApprovalReview" in e["method"]]
    rpc.report.info(reviewer, "approval server requests", methods, "native review events", reviews)
    wrote = (Path(config.cwd).parent / target).exists()
    rpc.report.info(reviewer, "dummy write completed:", wrote)
    observed = bool(methods or (reviewer == "auto_review" and reviews))
    rpc.report.check(reviewer + " approval channel", observed and (reviewer != "user" or not wrote), status)


def run(root, level, args, report):
    cwd = root / level
    cwd.mkdir()
    # Bound project discovery to this disposable workspace.
    (cwd / ".git").mkdir()
    (cwd / ".git" / "HEAD").write_text("ref: refs/heads/probe\n", encoding="ascii")
    spec = PairSpec(name="probe-" + level, backend="codex", model=args.model, cwd=str(cwd),
                    session_id="pending", permission_mode=level, effort="low")
    resume = token = None
    if level == "workspace":
        # Use a distinct synthetic file and scratch dir so exec's persistent
        # deny ACE and TEMP cannot satisfy the native probe by accident.
        (cwd / "exec.txt").write_text("dummy")
        os.environ["CLAUDE_PAIR_CODEX_DENY_READ"] = str(cwd / "exec.txt")
        token = "memory-" + secrets.token_hex(5)
        created = cx.CodexAdapter().create(spec.model_copy(update={"name": "probe-exec"}),
                                            initial_message="Remember this word and reply OK: " + token)
        resume = created.session_id
        uuid.UUID(resume)
        report.created.append(resume)
        spec = spec.model_copy(update={"session_id": resume, "codex_instructions": created.instructions})
        report.check("exec created thread", bool(cx.rollout_path_for(resume)))
    (cwd / "blocked.txt").write_text("dummy")
    (cwd / "control.txt").write_text("control")
    os.environ["CLAUDE_PAIR_CODEX_DENY_READ"] = str(cwd / "blocked.txt")
    config = build_config(spec, new=not resume)
    with server(config, level, report) as rpc:
        if level == "auto":
            for reviewer in ("auto_review", "user"):
                report.attempt(reviewer, approval, rpc, config, reviewer)
            return
        sid = thread(rpc, config, resume=resume)
        sandbox(rpc, sid, config, cwd, token)
        if level == "workspace":
            report.attempt("steering", mid_turn, rpc, sid, cwd, "steer")
            report.attempt("fork and revert", branch, rpc, sid, config, args.rewind)
            report.attempt("compaction", compact, rpc, sid)
            report.attempt("interrupt", mid_turn, rpc, sid, cwd, "interrupt")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="luna")
    parser.add_argument("--rewind", type=int, default=2, choices=(1, 2, 3))
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("Windows sandbox required")
    base = ROOT / ".test-homes"
    base.mkdir(exist_ok=True)
    logs = Path(tempfile.mkdtemp(dir=base, prefix="native-log-"))
    report = Report(logs)
    print("Local logs:", logs, flush=True)
    with probe_directory(base, "native-probe-") as root:
        os.environ.update(CLAUDE_HOME=str(root / "claude"), CLAUDE_PAIR_CODEX_COMPLETION="off")
        exe = cx.codex_executable()

        def cli(*flags):
            return cx.run_codex([exe, *flags], cwd=root, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)

        report.info(cli("--version").stdout.strip(), args.model, "low")
        help_text = cli("app-server", "--help").stdout
        report.raw("cli", "help", help_text)
        rejected = cli("app-server", "--ignore-user-config", "--help")
        report.raw("cli", "ignore-user-config", dict(code=rejected.returncode, stderr=rejected.stderr))
        report.info("app-server --ignore-user-config exit", rejected.returncode,
                    "flag rejected:", "unexpected argument '--ignore-user-config'" in rejected.stderr,
                    "advertised isolation flags", [line.strip() for line in help_text.splitlines()
                                                   if "user-config" in line or "config-file" in line])
        if not cx._elevated_sandbox():
            raise SystemExit("Requires the configured elevated Windows sandbox.")
        try:
            for level in ("read-only", "workspace", "auto"):
                report.attempt(level, run, root, level, args, report)
        finally:
            # Release every writer first. Forked history references its parent.
            for sid in reversed(report.created):
                try:
                    cx.delete_thread(sid)
                except Exception as exc:
                    report.info("WARN retained probe thread", sid, type(exc).__name__)
    report.info("failures", report.failures)
    return int(bool(report.failures))


if __name__ == "__main__":
    raise SystemExit(main())
