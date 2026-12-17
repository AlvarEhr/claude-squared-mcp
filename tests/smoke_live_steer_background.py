"""Manager-run Windows smoke. Uses the signed-in Claude plan (Haiku, low).

    python -u tests/smoke_live_steer_background.py

Each child imports this checkout's server with a fresh pair registry, settings,
logs and cwd. Like smoke_live_v016, link the project so --resume finds the real
CLI transcript without changing the login. The parent owns cleanup even if
pair creation hangs. The Agent case is observational.
"""
from __future__ import annotations

import json
import multiprocessing
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
PING = "ping -n 46 127.0.0.1"  # Windows sends the first packet immediately.
CASES = ("immediate", "delayed", "agent", "disabled")


def require(ok, detail):
    if not ok:
        raise AssertionError(detail)


def call(fn, *args, **kwargs):
    return getattr(fn, "fn", fn)(*args, **kwargs)


def task_id(handle):
    match = re.search(r"^Async task: (\S+)$", handle, re.M)
    require(match, handle[:250])
    return match[1]


def reply(tasks, tid, timeout):
    state = tasks.wait_for_task(tid, timeout)
    require(state and state.status == "done" and state.result,
            f"task {getattr(state, 'status', None)} {str(getattr(state, 'error', ''))[:200]}")
    return state.result.response or ""


def exercise(case, cwd, server, tasks, runtime, registry):
    agent = case == "agent"
    threshold = 0 if case == "disabled" else 10
    offset = 15 if case in ("immediate", "agent") else 3
    name = "smoke-" + secrets.token_hex(5)
    call(server.pair_settings_set, manager_messages=False, interim_triage="off",
         steer_background_after_seconds=threshold)
    call(server.pair_create, name, model="haiku", effort="low", permission_mode="auto",
         cwd=str(cwd), allowed_tools=["Bash(ping *)"] + (["Agent", "Task"] if agent else []))
    spec = registry.get_pair(name)
    require(spec.billing == "plan" and spec.backend == "claude", "expected a Claude plan pair")

    # pair_create uses a one-shot CLI. The first warm result teaches the
    # stream-json runtime whether user_message_uuids are supported.
    send = server.pair_send_async
    warm = task_id(call(send, name, "Use no tools. Reply only READY."))
    ready = reply(tasks, warm, 25)
    rt = runtime.registry().get_or_none(name)
    require(rt and rt._steer_supported, f"warm-up did not enable steering: {ready[:100]!r}")
    print(f"  {spec.model}/{spec.effort} {spec.billing} pid={rt.proc.pid} threshold={threshold}s",
          flush=True)

    # Observe the real reader without consuming anything from send()'s queue.
    # Timestamp tool_use. task_started can arrive several seconds later.
    events = []
    original = rt._on_event_for_log

    def observe(line):
        when = time.monotonic()
        result = original(line)
        try:
            ev = json.loads(line)
        except ValueError:
            return result
        if ev.get("type") in ("assistant", "user", "control_response", "command_lifecycle"):
            events.append((when, ev))
        return result

    rt._on_event_for_log = observe

    def blocks(kind):
        for when, ev in events.copy():
            content = (ev.get("message") or {}).get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == kind:
                        yield when, ev.get("parent_tool_use_id"), block

    ping = ("Use Bash once in the foreground with run_in_background=false and a 90000 ms timeout. "
            f"Run this exact command without modifications:\n{PING}\n"
            "Use no other tools. Reply only ORIGINAL when it returns.")
    prompt = ping
    if agent:
        prompt = ("Use exactly one foreground Agent (or Task), general-purpose, model haiku. "
                  "Do not run Bash yourself. Wait for the agent, then reply ORIGINAL. "
                  "Give the agent these instructions verbatim:\n" + ping)
    tid = task_id(call(send, name, prompt, steer=False))
    deadline = time.monotonic() + 22
    while True:
        launch = next(((t, b) for t, parent, b in blocks("tool_use") if not parent
                       and b.get("name") in (("Agent", "Task") if agent else ("Bash",))), None)
        if launch:
            break
        state = tasks.load_task(tid)
        if not state or state.status != "running" or time.monotonic() >= deadline:
            tail = rt.main_log_path.read_text(encoding="utf-8")[-280:]
            raise AssertionError(f"no matching foreground launch: {tail}")
        time.sleep(.1)

    start, tool = launch
    use_id, inputs = tool["id"], tool["input"]
    print(f"  +0.0s {tool['name']} {use_id} background={inputs.get('run_in_background')} "
          f"{inputs.get('command', inputs.get('description', ''))!r}", flush=True)
    require(not inputs.get("run_in_background"), "model launched in background")
    require(agent or inputs.get("command", "").strip() == PING, "unexpected Bash command")
    tasks.wait_for_task(tid, max(0, start + offset - time.monotonic()))
    if agent:
        nested = [b["input"] for _, parent, b in blocks("tool_use")
                  if parent == use_id and b.get("name") == "Bash"]
        ping_seen = any(inp.get("command", "").strip() == PING and not inp.get("run_in_background")
                        for inp in nested)
        print(f"  foreground ping seen={ping_seen} child Bash={str(nested)[:240]}", flush=True)
    with rt._scope_lock:
        scope = rt._current_scope
        active = scope and scope.task_id == tid and use_id in scope.foreground
    if not active:
        tail = rt.main_log_path.read_text(encoding="utf-8")[-280:]
        raise AssertionError(f"target no longer in foreground at steer time: {tail}")
    canary = "STEER_" + secrets.token_hex(5)
    print(f"  +{time.monotonic()-start:.1f}s steering with {canary}", flush=True)
    handle = call(send, name, f"Change of plan. Reply immediately with only {canary}. "
                  "Leave any background work running. Do not call tools.", steer=True)
    print(f"  +{time.monotonic()-start:.1f}s {handle[:450]}", flush=True)
    require(task_id(handle) == tid and "Follow-up written to the running Claude turn" in handle,
            "steer did not join the original task")
    mid = next(iter(scope.steer_previews))
    try:
        answer = reply(tasks, tid, max(0, start + 63 - time.monotonic()))
        elapsed = time.monotonic() - start
        print(f"  +{elapsed:.1f}s reply={answer[:140]!r}", flush=True)
    finally:
        delivered = None
        for when, ev in events.copy():
            if ev["type"] == "control_response":
                print(f"  +{when-start:.1f}s control_response {str(ev['response'])[:200]}")
            if ev["type"] == "command_lifecycle" and ev.get("command_uuid") == mid:
                print(f"  +{when-start:.1f}s {mid} {ev.get('state')}")
                if ev.get("state") == "started":
                    delivered = when - start
        returned = [(t - start, b) for t, parent, b in blocks("tool_result")
                    if not parent and b.get("tool_use_id") == use_id]
        for at, block in returned:
            print(f"  +{at:.1f}s tool_result {str(block.get('content'))[:110]!r}")
        lines = [line for line in rt.main_log_path.read_text(encoding="utf-8").splitlines()
                 if "[steer-bg]" in line]
        for line in lines:
            print(" ", line)
    if agent:
        print(f"  probe: moved={any('[steer-bg] backgrounded ' in line for line in lines)} "
              f"canary={canary in answer}")
        return
    require(canary in answer, "missing canary")
    if not threshold:
        require(not lines and "background requested" not in handle and "recheck" not in handle,
                "disabled case tried to background the ping")
        require(returned and not returned[0][1].get("is_error") and 42 <= returned[0][0] <= elapsed,
                "expected the full foreground ping before the reply")
        require(delivered is None or delivered >= 42, "CLI started the steer before ping finished")
        return
    tag = rt._main_tool_counter.id_for(use_id)
    moved = re.search(rf"\[steer-bg\] backgrounded {re.escape(tag)} Bash after (\d+) s",
                      "\n".join(lines))
    require(moved, "no confirmed move for the foreground ping in main.log")
    if case == "immediate":
        require(f"; background requested for {tag} Bash" in handle, "steer did not request the move")
    else:
        require("will recheck" in handle and 9 <= int(moved[1]) <= 14, "expected delayed move near 10s")
    require(elapsed < 32, "canary too late for a 45s ping")


def worker(case, home, cwd):
    sys.stdout.reconfigure(errors="backslashreplace", line_buffering=True)
    # Keep the CLI login and its config directory. Never use an inherited
    # API key, proxy token, alternate endpoint or cloud billing provider.
    for key in ("CLAUDECODE", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"):
        os.environ.pop(key, None)
    os.environ.update(CLAUDE_HOME=str(home), CODEX_HOME=str(home / "codex"),
                      TEMP=str(home), TMP=str(home), CLAUDE_PAIR_CODEX_COMPLETION="off")
    from claude_squared import async_tasks, registry, runtime, server

    try:
        exercise(case, cwd, server, async_tasks, runtime, registry)
    except Exception as exc:
        print(f"  {type(exc).__name__}: {str(exc)[:400]}", flush=True)
        raise SystemExit(1)
    finally:
        # This process owns just one runtime. stop_all kills by PID/tree,
        # including a ping that outlives the canary reply.
        runtime.registry().stop_all()


def run_case(case, projects):
    from claude_squared.cli_paths import encode_cwd_for_project

    with tempfile.TemporaryDirectory(prefix="cs-steer-") as tmp:
        home = Path(tmp).resolve()
        cwd = home / "ws"
        cwd.mkdir()
        project = projects / encode_cwd_for_project(cwd)
        link = home / "projects" / project.name
        link.parent.mkdir()
        project.mkdir()  # refuse to touch a pre-existing transcript directory
        try:
            subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(project)],
                           capture_output=True, check=True, timeout=5)
            try:
                child = multiprocessing.Process(target=worker, args=(case, home, cwd))
                child.start()
                try:
                    child.join(82)  # bound even the server's normally 300s creation timeout
                    if child.is_alive():
                        print("  case timed out", flush=True)
                        return False
                    return child.exitcode == 0
                finally:
                    if child.is_alive():
                        subprocess.run(["taskkill", "/F", "/T", "/PID", str(child.pid)],
                                       capture_output=True, check=True, timeout=8)
                        child.join(3)
            finally:
                os.rmdir(link)  # junction only
        finally:
            shutil.rmtree(project)


def main():
    if os.name != "nt":
        raise SystemExit("Windows only (ping -n and projects junction)")
    projects = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    require(projects.is_dir(), "expected an existing signed-in Claude projects directory")
    start = time.monotonic()
    failed = []
    for case in CASES:
        print(f"\n=== {case} ===", flush=True)
        try:
            ok = run_case(case, projects.resolve())
        except Exception as exc:
            print(f"  {type(exc).__name__}: {exc}")
            ok = False
            failed.append(case)  # setup, cleanup and harness failures always count
        else:
            if not ok and case != "agent":
                failed.append(case)
        print(f"{'PASS' if ok else 'FAIL'} {case}" + (" (probe only)" if case == "agent" else ""),
              flush=True)
    print(f"\n{'FAIL ' + ', '.join(failed) if failed else 'PASS'} in {time.monotonic()-start:.1f}s")
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
