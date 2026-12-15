"""Manager-run Windows smoke. Uses real Luna turns, Codex exec and codex app-server.

Run python tests/smoke_live_codex_appserver.py from the feature checkout outside
the sandbox. Uses a private pair registry and removes only threads created
by this run. The signed-in Codex home stays in place.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
import traceback
import uuid

from appserver_smoke_cleanup import probe_directory, remove_probe_threads

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


CHECKS = ("create", "send", "steer", "soft", "force", "resume", "compact", "fork", "rewind", "clear", "switch")


async def run(root, selected):
    from fastmcp import Client
    from claude_squared import async_tasks as tasks, registry, server

    name = "probe-" + secrets.token_hex(4)
    fork = name + "-fork"
    switch = name + "-switch"
    probes = {}
    failures = []
    word = "word-" + secrets.token_hex(5)

    def check(label, passed, note="", exc=None):
        print("PASS" if passed else "FAIL", label, note, flush=True)
        if not passed:
            failures.append(label)
            if exc is not None:
                traceback.print_exception(type(exc), exc, exc.__traceback__, limit=-4, chain=False, file=sys.stdout)
            else:
                traceback.print_stack(limit=3, file=sys.stdout)
                print(f"AssertionError: {label} {note}".rstrip(), flush=True)

    def remember(pair):
        spec = registry.get_pair(pair)
        sid = spec.session_id
        uuid.UUID(sid)
        probes[sid] = spec
        return sid

    async with Client(server.mcp) as client:
        async def call(tool, **params):
            result = await client.call_tool("pair_" + tool, params, timeout=360)
            return result.content[0].text

        async def create(pair, kind):
            cwd = root / pair
            cwd.mkdir()
            (cwd / ".git").mkdir()
            (cwd / ".git" / "HEAD").touch()
            await call("create", name=pair, backend="codex", model="luna", effort="low",
                       permission_mode="workspace", cwd=str(cwd), backend_options={"runtime": kind})
            return remember(pair)

        async def submit(pair, message, **kwargs):
            handle = await call("send_async", name=pair, message=message, **kwargs)
            return re.search(r"Async task: (\S+)", handle)[1], handle

        async def wait(tid, expected="done"):
            state = await asyncio.to_thread(tasks.wait_for_task, tid, 300)
            if not state or state.status != expected:
                status = state.status if state else "missing"
                raise RuntimeError(f"task {tid}: expected {expected}, got {status}: {state and state.error}")
            return state

        async def ask(pair, message):
            tid, _ = await submit(pair, message)
            return await wait(tid)

        async def sleeping(label, seconds):
            # Wait for proof the command actually started before steering or stopping.
            start = label + ".started"
            finish = label + ".finished"
            command = (f"Set-Content {start} yes; Start-Sleep -Seconds {seconds}; "
                       f"Set-Content {finish} yes")
            tid, _ = await submit(name, "Run this exact PowerShell command once in the current folder. "
                                  "Wait for it to finish. Then reply READY unless I change instructions.\n"
                                  + command, steer=False)
            deadline = time.monotonic() + 90
            while not (root / name / start).exists():
                if time.monotonic() > deadline or tasks.load_task(tid).status != "running":
                    raise RuntimeError("no command-start marker")
                await asyncio.sleep(.2)
            return tid, root / name / finish

        async def steer():
            tid, _ = await sleeping("steer", 14)
            marker = "steered-" + secrets.token_hex(4)
            joined, handle = await submit(name, "Change the answer. Reply with exactly " + marker)
            check("MCP default steer injected", joined == tid and "Follow-up written to the running Codex turn" in handle)
            state = await wait(tid)
            check("steer effect in original turn", marker in state.result.response)
            if joined != tid:
                await wait(joined)

        async def cancel(force):
            label = "force" if force else "soft"
            tid, marker = await sleeping(label, 15)
            before = time.monotonic()
            response = await call("stop", name=name, force=force)
            await wait(tid, "stopped")
            check(label + " stop", time.monotonic() - before < 12 and
                  ("app-server" in response if force else "may still finish" in response))
            await asyncio.sleep(max(0, 18 - (time.monotonic() - before)))
            if force:
                check("force stopped the command", not marker.exists())
            else:
                print("INFO command survived soft stop:", marker.exists(), flush=True)

        async def compact():
            result = await call("compact", name=name, verbose=True)
            match = re.search(r"Async task: (\S+)", result)
            trigger = (await wait(match[1])).result.trigger if match else json.loads(result)["trigger"]
            check("thread/compact/start", "thread/compact/start" in trigger)

        async def branch():
            await call("fork", name=name, new_name=fork)
            child = remember(fork)
            discarded = "discard-" + secrets.token_hex(5)
            state = await ask(fork, "Ignore this label " + discarded + ". Reply with my remembered word only.")
            check("fork and resume", child != original and word in state.result.response
                  and state.result.session_id == child and remember(name) == original)

            if "rewind" in selected:
                async def points():
                    data = json.loads(await call("rewind_points", name=fork, verbose=True))
                    return data if isinstance(data, list) else data["points"]

                before = await points()
                prior = await call("transcript", name=fork, last_n=0)
                check("pre-revert transcript", discarded in prior)
                await call("rewind", name=fork, to_point=before[-1]["point"], archive=False)
                after = await points()
                check("thread/revert", len(before) > 1 and before[:-1] == after and remember(fork) == child)
                for kind in ("appserver", "exec"):
                    if kind == "exec":
                        await call("update", name=fork, backend_options={"runtime": "exec"})
                    transcript = await call("transcript", name=fork, last_n=0)
                    visible = await points()
                    check(kind + " retained history", discarded not in transcript and word in transcript
                          and all(discarded not in point["preview"] for point in visible) and bool(visible))

        async def rotate():
            await call("clear", name=name, archive_old=False)
            check("clear", remember(name) != original)

        async def handover():
            # Keep both MCP hosts alive through the return trip to exec.
            from fastmcp.client.transports import StdioTransport
            await call("persist", name=name, on=True)
            transport = StdioTransport(sys.executable, ["-m", "claude_squared"], cwd=str(root),
                                       env=dict(os.environ, PYTHONPATH=str(ROOT / "src")), keep_alive=False)
            async with Client(transport) as other:
                result = await other.call_tool("pair_send_async", {
                    "name": name, "message": "Reply with my remembered word only."}, timeout=90)
                tid = re.search(r"Async task: (\S+)", result.content[0].text)[1]
                state = await wait(tid)
                check("persistent app-server handover", state.codex_runtime == "appserver" and
                      state.result.session_id == original and word in state.result.response)
                await call("update", name=name, backend_options={"runtime": "exec"})
                state = await ask(name, "Reply with my remembered word only.")
                check("foreign app-server to exec", state.events_path and state.result.session_id == original
                      and word in state.result.response)

        async def switching():
            sid = await create(switch, "exec")
            token = "shared-" + secrets.token_hex(4)
            await ask(switch, "Remember this word and acknowledge it: " + token)
            for kind in ("appserver", "exec"):
                await call("update", name=switch, backend_options={"runtime": kind})
                state = await ask(switch, "Reply with the remembered word only.")
                check("switch to " + kind, state.result.session_id == sid and token in state.result.response
                      and (state.codex_runtime or "exec") == kind)

        async def attempt(label, action):
            try:
                await action()
            except Exception as exc:
                check(label, False, exc=exc)
                if name in registry.load().pairs:
                    await call("stop", name=name, force=True, drain_queue=True)

        try:
            if selected - {"switch"}:
                original = await create(name, "appserver")
            if "create" in selected:
                check("create app-server", "runtime: appserver" in await call("info", name=name))
            if selected & {"send", "resume", "compact", "fork", "rewind", "handover"}:
                first = await ask(name, "Remember this word. Reply with just the word: " + word)
                if "send" in selected:
                    check("send", first.codex_runtime == "appserver" and word in first.result.response)
            if "steer" in selected:
                await attempt("steer", steer)
            if "soft" in selected:
                await attempt("soft stop", lambda: cancel(False))
            if selected & {"force", "resume"}:
                await attempt("force stop", lambda: cancel(True))
            if "resume" in selected:
                resumed = await ask(name, "Reply with my remembered word only.")
                check("resume after force", resumed.result.session_id == original and word in resumed.result.response)
            if "compact" in selected:
                await attempt("compact", compact)
            if selected & {"fork", "rewind"}:
                await attempt("fork", branch)
            if "handover" in selected:
                await attempt("writer handover", handover)
            if "clear" in selected:
                await attempt("clear", rotate)
            if "switch" in selected:
                await attempt("exec to app-server to exec", switching)
        except Exception as exc:
            check("live sequence", False, exc=exc)
        finally:
            for pair in (fork, switch, name):
                try:
                    if pair not in registry.load().pairs:
                        continue
                    remember(pair)
                    if tasks.list_running_task_ids_for_pair(pair):
                        await call("stop", name=pair, force=True, drain_queue=True)
                    await call("forget", name=pair, archive=False)
                except Exception as exc:
                    print(f"WARN cleanup of {pair} ({type(exc).__name__}: {exc})", flush=True)
            await asyncio.to_thread(remove_probe_threads, probes)
    return int(bool(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", metavar="CHECK[,CHECK]", default=",".join(CHECKS),
                        help="Run selected checks and prerequisites. Choices: " + ", ".join(CHECKS) + ", handover (opt-in)")
    selected = {item.strip() for item in parser.parse_args().only.split(",")}
    if not selected <= set(CHECKS) | {"handover"}:
        parser.error("Choose checks from " + ", ".join(CHECKS) + ", handover")
    if os.name != "nt":
        sys.exit("This live check uses Windows PowerShell.")
    base = ROOT / ".test-homes"
    base.mkdir(exist_ok=True)
    with probe_directory(base, "live-appserver-") as root:
        os.environ.update(CLAUDE_HOME=str(root / "claude"), CLAUDE_PAIR_CODEX_COMPLETION="off")
        sys.exit(asyncio.run(run(root, selected)))
