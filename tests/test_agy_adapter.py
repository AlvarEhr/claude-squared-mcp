"""Antigravity through the MCP server's tool functions, with the fake ACP
agent (fake_agy_acp.py) as agy: creation rules (D10, aliases, model split,
disallowed_tools), the disclosures, send/steer/stop/fork/clear, transcript
and tool detail, and the artifact manifest in reports and notices. Offline;
all package state in a fresh home; agy's own folder is a temp dir."""
import asyncio
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
SCRATCH = ROOT / ".test-homes"
SCRATCH.mkdir(exist_ok=True)
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="agyad-", ignore_cleanup_errors=True)
os.environ.update(CLAUDE_HOME=str(Path(HOME.name) / "claude"), CODEX_HOME=str(Path(HOME.name) / "codex"))
AGY_HOME = Path(HOME.name) / "agy-home"
os.environ["FAKE_BRAIN"] = str(AGY_HOME / "brain")
FAKE = Path(__file__).with_name("fake_agy_acp.py")

from claude_squared import activity, agy_process, async_tasks, registry, runtime, server  # noqa: E402
from claude_squared.adapters import antigravity as AG  # noqa: E402
from claude_squared.errors import PairError, UnsupportedForBackend  # noqa: E402


def call(name, *args, **kwargs):
    f = getattr(server, "pair_" + name)
    f = getattr(f, "fn", f)
    out = f(*args, **kwargs)
    return asyncio.run(out) if asyncio.iscoroutine(out) else out


def task_id(handle):
    return re.search(r"Async task: (\S+)", handle)[1]


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.name = "g" + uuid.uuid4().hex[:6]
        self.cwd = Path(HOME.name) / ("ws-" + self.name)
        self.cwd.mkdir()
        self.reg = runtime.RuntimeRegistry()
        for p in (patch.object(runtime, "_REGISTRY", self.reg),
                  patch.object(agy_process, "agy_command", return_value=[sys.executable, "-u", str(FAKE)]),
                  patch.object(AG, "agy_home", return_value=AGY_HOME),
                  patch.dict(os.environ, {"FAKE_BRAIN": str(AGY_HOME / "brain")})):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.reg.stop_all)

    def create(self, level="workspace", **kwargs):
        reply = call("create", self.name, backend="agy", permission_mode=level, cwd=str(self.cwd),
                     model=kwargs.pop("model", "gemini-4-hydrogen-low"), **kwargs)
        self.addCleanup(self._forget, self.name)
        return reply

    def _forget(self, name):
        try:
            registry.remove_pair(name)
        except Exception:
            pass

    def wait(self, tid, status="done"):
        state = async_tasks.wait_for_task(tid, 10)
        self.assertEqual(state.status, status, state.error)
        return state

    def test_explicit_level_required_and_aliases(self):
        with self.assertRaises(PairError) as cm:
            call("create", self.name, backend="gemini", cwd=str(self.cwd))
        self.assertIn("explicit permission_mode", str(cm.exception))
        reply = self.create()
        spec = registry.get_pair(self.name)
        self.assertEqual((spec.backend, spec.model, spec.effort), ("antigravity", "gemini-4-hydrogen", "low"))
        self.assertNotEqual(spec.session_id, "pending-create")
        self.assertIn("builds and tests that write files fail", reply)
        self.assertIn(".env files included", reply)

    def test_default_model_and_auto_disclosure(self):
        reply = call("create", self.name, backend="antigravity", permission_mode="auto", cwd=str(self.cwd))
        self.addCleanup(self._forget, self.name)
        spec = registry.get_pair(self.name)
        self.assertEqual((spec.model, spec.effort), ("gemini-4-neon", "high"))
        self.assertIn("Antigravity auto can write outside the workspace", reply)
        self.assertIn("Antigravity auto can write outside the workspace", call("info", self.name))

    def test_update_to_auto_discloses_and_disallowed_rules(self):
        with self.assertRaises(PairError):
            self.create(disallowed_tools=["read_file"])
        self.create(disallowed_tools=["run_command(git push*)"])
        with self.assertRaises(PairError):
            call("update", self.name, permission_mode="auto")  # its rule can't be enforced at auto
        call("update", self.name, disallowed_tools=[])
        reply = call("update", self.name, permission_mode="auto")
        self.assertIn("Antigravity auto can write outside the workspace", reply)

    def test_suffix_effort_beats_inherited(self):
        # Review finding 17: an update to an effort-suffixed model kept the
        # pair's inherited effort.
        self.create()
        call("update", self.name, model="gemini-4-neon-xhigh")
        spec = registry.get_pair(self.name)
        self.assertEqual((spec.model, spec.effort), ("gemini-4-neon", "xhigh"))
        self.assertEqual(AG.build_config(spec, model="gemini-4-hydrogen-medium").effort, "medium")  # per call
        self.assertEqual(AG.build_config(spec, model="gemini-4-hydrogen-medium", effort="low").effort, "low")
        self.assertEqual(AG.build_config(spec, model="gemini-4-hydrogen").effort, "xhigh")  # inherited last

    def test_malformed_settings_fail_closed(self):
        # Review finding 16: [], null, an empty file and wrong shapes passed D11.
        settings = AGY_HOME / "settings.json"
        AGY_HOME.mkdir(parents=True, exist_ok=True)
        self.addCleanup(settings.unlink, missing_ok=True)
        bad = ["[]", "null", "", "3", '{"permissions": null}', '{"permissions": []}',
               '{"permissions": {"allow": false}}', '{"permissions": {"allow": "x"}}', '{"permissions": {"allow": null}}']
        for text in bad:
            with self.subTest(text=text):
                settings.write_text(text, encoding="utf-8")
                self.assertIn("can't be parsed", AG.allow_rules_problem() or "")
        for text in ("{}", '{"permissions": {}}', '{"permissions": {"allow": []}}'):
            with self.subTest(text=text):
                settings.write_text(text, encoding="utf-8")
                self.assertIsNone(AG.allow_rules_problem())

    def test_agy_guidance(self):
        # Review finding 20: Claude-specific remedies on agy pairs.
        self.create()
        reply = call("update", self.name, system_prompt_append="Be brief.")
        self.assertIn("no pair_clear needed", reply)
        self.assertNotIn(f"Run pair_clear('{self.name}')", reply)
        from claude_squared.models import PermissionDenial, SendResult
        denied = SendResult(name=self.name, response="r", session_id="s", model_used="m", duration_ms=1,
                            backend="antigravity", permission_denials=[PermissionDenial(
                                tool_name="write_file", tool_use_id="1", reason="outside the workspace")])
        text = server._fmt_send_result(denied, verbose=True)
        self.assertIn("agy ended the turn on the refusal", text)
        self.assertNotIn("allowed_tools", text)

    def test_default_backend_refused(self):
        with self.assertRaises(UnsupportedForBackend):
            call("settings_set", backend="agy")

    def test_send_transcript_tool_detail(self):
        self.create()
        reply = call("send", self.name, "REPLY:hello")
        self.assertIn("PREAMBLE hello", reply)
        target = str(self.cwd / "f.txt")
        call("send", self.name, "PERM:" + json.dumps({"name": "write_file", "kind": "edit", "rawInput": {
            "Path": target}, "locations": [{"path": target}]}) + "\nREPLY:wrote")
        transcript = call("transcript", self.name)
        self.assertIn("hello", transcript)
        detail = call("tool_detail", self.name, "T-1")
        self.assertIn("write_file", detail)
        self.assertIn('"decision": "allow"', detail)

    def test_image_manifest_in_report_and_notice(self):
        self.create()
        tid = task_id(call("send_async", self.name, "IMAGE REPLY:drawn"))
        state = self.wait(tid)
        self.assertEqual(len(state.result.artifacts), 1)
        report = registry.pairs_dir() / "reports" / self.name / f"{tid}.md"
        text = report.read_text(encoding="utf-8")
        self.assertIn("Generated files:", text)
        lines = activity.report_lines(registry.pairs_dir(), self.name, [tid])
        self.assertTrue(any(line.startswith("Files: ") for line in lines), lines)
        self.assertIn(state.result.artifacts[0]["path"], lines[-1])

    def test_sync_send_with_an_mcp_context(self):
        # Round-3 finding J: with a context, the progress callback landed in
        # Turn's stop_seen slot and every synchronous send stopped itself.
        self.create()
        events = []

        async def info(msg):
            events.append(msg)
        ctx = types.SimpleNamespace(request_context=types.SimpleNamespace(meta={}), info=info)
        reply = call("send", self.name, "REPLY:hello", ctx=ctx)
        self.assertIn("PREAMBLE hello", reply)
        self.assertNotIn("stopped", reply)

    def test_image_paths_in_send_and_poll_replies(self):
        # Review finding 12: the path was only in the report and notices.
        self.create()
        long = "IMAGE REPLY:" + "word " * 300 + "<summary>drew it</summary>"
        sync = call("send", self.name, long)
        self.assertIn("Generated files: ", sync)
        tid = task_id(call("send_async", self.name, long))
        state = self.wait(tid)
        path = state.result.artifacts[0]["path"]
        for kwargs in ({}, {"summary": True}):
            with self.subTest(**kwargs):
                self.assertIn(path, call("poll", tid, **kwargs))
        # Only our own copies, by layout and name: a forged manifest entry is dropped.
        forged = self.cwd / "x.png"
        forged.write_bytes(b"x")
        self.assertEqual(activity.artifact_paths(registry.pairs_dir(), self.name, [{"path": str(forged)}]), [])
        self.assertEqual(activity.artifact_paths(registry.pairs_dir(), self.name, state.result.artifacts, "other"), [])
        # Review finding 19: other backends' verbose results gain no artifacts key.
        from claude_squared.models import SendResult
        plain = SendResult(name="c", response="r", session_id="s", model_used="m", duration_ms=1)
        self.assertNotIn("artifacts", server._drop_absent_link_fields({"result": plain.model_dump(mode="json")})["result"])

    def test_steer_and_soft_stop_through_server(self):
        self.create()
        tid = task_id(call("send_async", self.name, "REPLY:first SLOW:6"))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            rt = self.reg.get_or_none(self.name)
            if rt is not None and rt._current_scope is not None and rt._current_scope.tail is not None:
                break
            time.sleep(.05)
        time.sleep(.3)
        steered = call("send_async", self.name, "REPLY:second", steer=True)
        self.assertIn(tid, steered)
        self.assertEqual(self.wait(tid).result.response, "second")
        hang = task_id(call("send_async", self.name, "HANG"))
        time.sleep(1)
        call("stop", self.name)
        self.wait(hang, "stopped")
        self.assertIn("ok", call("send", self.name, "REPLY:ok"))

    def test_fork_gets_its_own_preamble_and_clear(self):
        self.create()
        call("send", self.name, "REPLY:one")
        out = call("fork", self.name, self.name + "-f")
        self.addCleanup(self._forget, self.name + "-f")
        self.assertIn(self.name + "-f", out)
        self.assertIn("PREAMBLE two", call("send", self.name + "-f", "REPLY:two"))
        old = registry.get_pair(self.name).session_id
        call("clear", self.name)
        self.assertNotEqual(registry.get_pair(self.name).session_id, old)


if __name__ == "__main__":
    unittest.main()
