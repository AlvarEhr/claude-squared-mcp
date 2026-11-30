"""A cancelled MCP request must get no response and must not crash the server
(2026-10-30 disconnect; 2026-11-30 crash on Esc during pair_clear). Also the
registry write's retry when Windows refuses the replace (same incident)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

HOME = tempfile.TemporaryDirectory(prefix="cs-quiet-cancel-")
os.environ["CLAUDE_HOME"] = str(Path(HOME.name) / "claude")
os.environ["CODEX_HOME"] = str(Path(HOME.name) / "codex")
os.environ["CLAUDE_CONFIG_DIR"] = os.environ["CLAUDE_HOME"]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import anyio  # noqa: E402

try:  # mcp 1.x; 2.x reorganised its sessions and the patch then does nothing
    from mcp.shared.session import RequestResponder  # noqa: E402
except ImportError:  # pragma: no cover - depends on the installed SDK
    RequestResponder = None

from claude_squared import registry as R, server  # noqa: E402  (server installs the patch)


class FakeSession:
    def __init__(self):
        self.sent = []

    async def _send_response(self, request_id, response):
        self.sent.append((request_id, response))


@unittest.skipIf(RequestResponder is None, "mcp SDK without mcp.shared.session (2.x)")
class QuietCancellationTests(unittest.TestCase):
    def test_cancel_sends_no_response(self):
        session = FakeSession()
        completed = []

        async def scenario():
            responder = RequestResponder(request_id=7, request_meta=None, request=None, session=session,
                                         on_complete=completed.append)
            with responder:
                await responder.cancel()
            return responder

        responder = anyio.run(scenario)
        self.assertEqual(session.sent, [])
        self.assertEqual(completed, [responder])  # still leaves the in-flight table

    def test_patch_is_idempotent(self):
        before = RequestResponder.cancel
        server._quiet_cancellation()
        self.assertIs(RequestResponder.cancel, before)

    def test_a_cancelled_request_never_answers_late(self):
        # 2026-11-30: a thread-run tool finished after the cancel and the SDK's
        # respond() asserted "Request already responded to" -> server crash.
        session = FakeSession()

        async def scenario():
            responder = RequestResponder(request_id=8, request_meta=None, request=None, session=session,
                                         on_complete=lambda r: None)
            with responder:
                await responder.cancel()
                await responder.respond({"late": True})  # the tool's result, after the cancel

        anyio.run(scenario)
        self.assertEqual(session.sent, [])

    def test_an_uncancelled_request_still_answers_once(self):
        session = FakeSession()

        async def scenario():
            responder = RequestResponder(request_id=9, request_meta=None, request=None, session=session,
                                         on_complete=lambda r: None)
            with responder:
                await responder.respond({"ok": True})
                with self.assertRaises(AssertionError):
                    await responder.respond({"again": True})

        anyio.run(scenario)
        self.assertEqual(session.sent, [(9, {"ok": True})])


SERVER_WITH_SLOW_TOOL = textwrap.dedent("""
    import os, sys, time
    os.environ["CLAUDE_HOME"] = sys.argv[1]
    os.environ["CODEX_HOME"] = sys.argv[1] + "-codex"
    os.environ["CLAUDE_CONFIG_DIR"] = sys.argv[1]
    sys.path.insert(0, sys.argv[2])
    from claude_squared import server as S

    @S.mcp.tool()
    def slow_probe(gate: str) -> str:
        # A sync tool, run in a worker thread like pair_clear: it returns only
        # after the test opens the gate, i.e. after the cancel was sent.
        end = time.monotonic() + 60
        while not os.path.exists(gate) and time.monotonic() < end:
            time.sleep(0.05)
        return "slow done"

    S.run()
""")


@unittest.skipIf(RequestResponder is None, "mcp SDK without mcp.shared.session (2.x)")
class CancelledSyncToolEndToEndTests(unittest.TestCase):
    """The real server over stdio: call a slow sync tool, cancel it, then send
    another request. Before v0.23.5 the server died at that request."""

    def test_server_survives_a_cancelled_sync_tool(self):
        home = Path(HOME.name) / "e2e"
        home.mkdir(exist_ok=True)
        script = home / "server_with_slow_tool.py"
        script.write_text(SERVER_WITH_SLOW_TOOL, encoding="utf-8")
        src = str(Path(__file__).resolve().parents[1] / "src")
        proc = subprocess.Popen([sys.executable, str(script), str(home / "claude"), src],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        lines: queue.Queue = queue.Queue()
        gate = home / "gate"
        gate.unlink(missing_ok=True)

        def read_stdout():
            for ln in proc.stdout:
                try:
                    lines.put(json.loads(ln))
                except ValueError:
                    pass  # not a JSON-RPC line

        threading.Thread(target=read_stdout, daemon=True).start()
        err: list = []
        threading.Thread(target=lambda: err.extend(proc.stderr), daemon=True).start()
        seen: list = []

        def send(obj):
            proc.stdin.write((json.dumps(obj) + "\n").encode())
            proc.stdin.flush()

        def reply(request_id, timeout):
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                try:
                    msg = lines.get(timeout=0.2)
                except queue.Empty:
                    continue
                if msg.get("id") == request_id:
                    return msg
                seen.append(msg)
            return None

        try:
            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"}}})
            self.assertIsNotNone(reply(1, 60), "server never initialized")
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                  "params": {"name": "slow_probe", "arguments": {"gate": str(gate)}}})
            time.sleep(0.3)
            send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                  "params": {"requestId": 2, "reason": "user interrupt"}})
            time.sleep(1.0)  # let the server take the cancel, then let the tool finish
            gate.write_text("open", encoding="utf-8")
            time.sleep(0.5)
            send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                  "params": {"name": "pair_list", "arguments": {}}})
            answer = reply(3, 30)
            stderr = b"".join(err).decode("utf-8", "replace")
            self.assertIsNotNone(answer, "server did not answer after the cancel:\n" + stderr[-1500:])
            self.assertIsNone(proc.poll())
            self.assertNotIn("Request already responded to", stderr)
            self.assertEqual([m for m in seen if m.get("id") == 2], [])  # the cancelled call: no answer
        finally:
            try:
                proc.stdin.close()
                proc.wait(15)
            except Exception:
                proc.kill()  # only the child this test started
            for stream in (proc.stdout, proc.stderr):
                stream.close()


class RegistryReplaceRetryTests(unittest.TestCase):
    """Windows refuses os.replace while another process has the target open."""

    def setUp(self):
        retry = patch.object(R, "_RETRY_REPLACE", True)  # Windows behaviour on every CI OS
        retry.start()
        self.addCleanup(retry.stop)

    def test_no_retry_off_windows(self):
        with patch.object(R, "_RETRY_REPLACE", False), \
                patch.object(R.os, "replace", side_effect=PermissionError(13, "denied")) as rep, \
                patch.object(R.time, "sleep") as slept:
            with self.assertRaises(PermissionError):
                R._replace_retrying(Path(HOME.name) / "x.tmp", Path(HOME.name) / "x.json")
        self.assertEqual(rep.call_count, 1)
        slept.assert_not_called()

    def test_retries_until_the_reader_lets_go(self):
        real = os.replace
        calls = []

        def flaky(src, dst):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError(5, "Access is denied")
            real(src, dst)

        target = Path(HOME.name) / "reg.json"
        tmp = Path(HOME.name) / "reg.tmp"
        tmp.write_text("new", encoding="utf-8")
        with patch.object(R.os, "replace", flaky), patch.object(R.time, "sleep"):
            R._replace_retrying(tmp, target)
        self.assertEqual(target.read_text(encoding="utf-8"), "new")
        self.assertEqual(len(calls), 3)

    def test_gives_up_with_the_error_after_its_budget(self):
        tmp = Path(HOME.name) / "reg2.tmp"
        tmp.write_text("x", encoding="utf-8")
        with patch.object(R.os, "replace", side_effect=PermissionError(5, "Access is denied")) as rep, \
                patch.object(R.time, "sleep") as slept:
            with self.assertRaises(PermissionError):
                R._replace_retrying(tmp, Path(HOME.name) / "reg2.json")
        self.assertEqual(rep.call_count, len(R._REPLACE_DELAYS) + 1)
        self.assertAlmostEqual(sum(c.args[0] for c in slept.call_args_list), sum(R._REPLACE_DELAYS))

    def test_registry_save_uses_it(self):
        with patch.object(R, "_replace_retrying", wraps=R._replace_retrying) as spy:
            R.add_pair(R.PairSpec(name="retry-probe", session_id="5f0c3e1a-0000-4000-8000-000000000001"))
        self.assertGreaterEqual(spy.call_count, 1)
        self.assertEqual(R.get_pair("retry-probe").name, "retry-probe")


if __name__ == "__main__":
    unittest.main()
