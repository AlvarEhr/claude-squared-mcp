"""Offline tests for the agy ACP runtime: a fake ACP agent (fake_agy_acp.py)
in a real child process for the integration paths, and an in-process fake
connection for the steer/stop/denial permutations. No model calls; all
package state in a fresh home; agy's own folder is a temp dir."""
from concurrent.futures import Future
import itertools
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
SCRATCH = ROOT / ".test-homes"
SCRATCH.mkdir(exist_ok=True)
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="agyrt-", ignore_cleanup_errors=True)
os.environ.update(CLAUDE_HOME=str(Path(HOME.name) / "claude"), CODEX_HOME=str(Path(HOME.name) / "codex"))
AGY_HOME = Path(HOME.name) / "agy-home"
os.environ["FAKE_BRAIN"] = str(AGY_HOME / "brain")
FAKE = Path(__file__).with_name("fake_agy_acp.py")

from claude_squared import agy_process, agy_runtime, agy_writer, registry, runtime  # noqa: E402
from claude_squared.adapters import antigravity as AG  # noqa: E402
from claude_squared.agy_rpc import PermissionPending, PromptFuture  # noqa: E402
from claude_squared.agy_turn import Turn, normalise_output  # noqa: E402
from claude_squared.errors import CLIError, CommandTimeout, PairError, TaskStopped  # noqa: E402
from claude_squared.models import PairSpec  # noqa: E402


def perm(name, **raw):
    return "PERM:" + json.dumps({"name": name, "kind": "edit" if "Path" in raw else "execute",
                                 "rawInput": raw, "locations": [{"path": raw["Path"]}] if "Path" in raw else []})


class Base(unittest.TestCase):
    level = "workspace"

    def setUp(self):
        self.name = "agy-" + uuid.uuid4().hex[:6]
        self.cwd = Path(HOME.name) / ("ws-" + self.name)
        self.cwd.mkdir()
        self.spec = PairSpec(name=self.name, backend="antigravity", session_id="pending-create",
                             model="gemini-4-hydrogen", effort="low", permission_mode=self.level, cwd=str(self.cwd))
        self.reg = runtime.RuntimeRegistry()
        self.log = Path(HOME.name) / f"{self.name}.frames.jsonl"
        env = patch.dict(os.environ, {"FAKE_AGY_LOG": str(self.log), "FAKE_BRAIN": str(AGY_HOME / "brain")})
        for p in (patch.object(runtime, "_REGISTRY", self.reg),
                  patch.object(agy_process, "agy_command", return_value=[sys.executable, "-u", str(FAKE)]),
                  patch.object(AG, "agy_home", return_value=AGY_HOME), env):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.reg.stop_all)
        self.adapter = AG.AntigravityAdapter()

    def create(self):
        result = self.adapter.create(self.spec)
        self.spec = self.spec.model_copy(update={"session_id": result.session_id})
        return result

    def frames(self, method=None):
        out = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        return [f for f in out if method is None or f.get("method") == method]

    @property
    def rt(self):
        return self.reg.get_or_none(self.name)


class Lifecycle(Base):
    def test_create_send_preamble_once_and_sidecar(self):
        created = self.create()
        self.assertTrue(any("WORKSPACE" in n.upper() or "workspace" in n for n in created.notes))
        self.assertTrue(any("untested agy version" in n for n in created.notes))
        first = self.adapter.send(self.spec, "REPLY:hello")
        self.assertEqual(first.response, "PREAMBLE hello")
        second = self.adapter.send(self.spec, "REPLY:again")
        self.assertEqual(second.response, "again")
        self.assertIsNone(second.terminal_reason)
        new = self.frames("session/new")[0]["params"]
        self.assertEqual(new["_meta"]["antigravity"]["systemPrompt"]["append"], agy_runtime.APPEND)
        self.assertNotIn(self.name, agy_runtime.APPEND)
        sets = [(f["params"]["configId"], f["params"]["value"]) for f in self.frames("session/set_config_option")]
        self.assertEqual(sets, [("model", "gemini-4-hydrogen"), ("thought_level", "low"), ("mode", "default")])
        sidecar = self.adapter.transcript(self.spec, 0)
        self.assertEqual([t["role"] for t in sidecar], ["user", "assistant", "user", "assistant"])
        self.assertIn("--sandbox", agy_process.LEVEL_FLAGS["workspace"])

    def test_resume_resends_extra_dirs_and_new_process_keeps_preamble_hash(self):
        extra = Path(HOME.name) / ("extra-" + self.name)
        extra.mkdir()
        self.spec = self.spec.model_copy(update={"extra_dirs": [str(extra)]})
        self.create()
        self.adapter.send(self.spec, "REPLY:one")
        self.reg.evict(self.name)
        reply = self.adapter.send(self.spec, "REPLY:two")
        self.assertEqual(reply.response, "two")  # same preamble: not resent
        resume = self.frames("session/resume")[-1]["params"]
        self.assertEqual(resume["additionalDirectories"], [str(extra)])
        self.assertNotIn("_meta", resume)
        # A level change is a new config: new process, new preamble.
        self.spec = self.spec.model_copy(update={"permission_mode": "read-only"})
        self.assertEqual(self.adapter.send(self.spec, "REPLY:three").response, "PREAMBLE three")

    def test_compact_never_prefixed(self):
        self.create()
        result = self.adapter.compact(self.spec, "keep the plan")
        self.assertEqual(result.post_tokens, 100)
        prompt = self.frames("session/prompt")[-1]["params"]["prompt"][0]["text"]
        self.assertEqual(prompt, "/compact keep the plan")

    def test_slash_command_refused(self):
        self.create()
        with self.assertRaises(PairError):
            self.adapter.send(self.spec, "/goal finish everything")

    def test_fork_closes_child_and_differs(self):
        self.create()
        forked = self.adapter.fork(self.spec)
        self.assertNotEqual(forked, self.spec.session_id)
        self.assertEqual(self.frames("session/close")[-1]["params"]["sessionId"], forked)
        self.assertIs(self.rt.spec.session_id, self.spec.session_id)  # the source stays warm

    def test_mode_drift_retires_runtime(self):
        self.create()
        with self.assertRaises(CLIError) as cm:
            self.adapter.send(self.spec, "DRIFT SLOW:0.5")
        self.assertIn("outside claude-squared", str(cm.exception))
        self.assertIsNone(self.rt)

    def test_crash_is_reported(self):
        self.create()
        with self.assertRaises(CLIError) as cm:
            self.adapter.send(self.spec, "CRASH")
        self.assertIn("agy exited", str(cm.exception))

    def test_image_collected_into_manifest(self):
        self.create()
        result = self.adapter.send(self.spec, "IMAGE REPLY:drawn", task_id="t-img")
        self.assertEqual(len(result.artifacts), 1)
        art = result.artifacts[0]
        self.assertEqual(art["kind"], "image/png")
        self.assertTrue(Path(art["path"]).is_file())
        self.assertIn("images", art["path"])

    def test_context_from_usage(self):
        self.create()
        self.adapter.send(self.spec, "USAGE:5000 REPLY:x")
        report = self.adapter.context(self.spec)
        self.assertEqual((report.tokens_used, report.tokens_max), (5000, 1048576))
        self.reg.evict(self.name)
        self.assertEqual(self.adapter.context(self.spec).tokens_used, 5000)  # from the sidecar


class Permissions(Base):
    def test_denial_ends_turn_and_reports(self):
        self.create()
        outside = str(Path(HOME.name) / "outside.txt")
        result = self.adapter.send(self.spec, perm("write_file", Path=outside, Content="x"))
        self.assertEqual(len(result.permission_denials), 1)
        self.assertIn("agy ended the turn when write_file was refused", result.response)
        answer = [f for f in self.frames() if f.get("id") == "1" and "result" in f][0]
        self.assertEqual(answer["result"]["outcome"]["optionId"], "deny")

    def test_edit_in_cwd_allowed(self):
        self.create()
        result = self.adapter.send(self.spec, perm("write_file", Path=str(self.cwd / "a.txt"), Content="x")
                                   + "\nREPLY:written")
        self.assertEqual(result.permission_denials, [])
        self.assertTrue(result.response.endswith("written"))

    def test_command_refused_on_ungated_version_allowed_on_gated(self):
        self.create()
        cmd = perm("run_command", CommandLine="git log -1")
        denied = self.adapter.send(self.spec, cmd)
        self.assertIn("sandbox gates", denied.permission_denials[0].reason)
        with patch.object(agy_runtime, "GATED_VERSIONS", frozenset({"0.0.0-fake"})), \
                patch.object(AG, "GATED_VERSIONS", frozenset({"0.0.0-fake"})):
            ok = self.adapter.send(self.spec, cmd + "\nREPLY:ran")
            self.assertEqual(ok.permission_denials, [])
            bypass = self.adapter.send(self.spec, perm("run_command", CommandLine="dir", BypassSandbox=True))
            self.assertIn("BypassSandbox", bypass.permission_denials[0].reason)

    def test_settings_allow_rules_fail_closed_and_recheck_on_reuse(self):
        settings = AGY_HOME / "settings.json"
        AGY_HOME.mkdir(exist_ok=True)
        try:
            self.create()
            self.adapter.send(self.spec, "REPLY:fine")
            settings.write_text(json.dumps({"permissions": {"allow": ["run_command(*)"]}}), encoding="utf-8")
            with self.assertRaises(CLIError) as cm:
                self.adapter.send(self.spec, "REPLY:x")
            self.assertIn("permissions.allow", str(cm.exception))
            self.assertIsNone(self.rt)  # retired on reuse
            settings.write_text("{not json", encoding="utf-8")
            with self.assertRaises(CLIError):
                self.adapter.send(self.spec, "REPLY:x")
            auto = self.spec.model_copy(update={"permission_mode": "auto"})
            self.assertEqual(self.adapter.send(auto, "REPLY:auto").response, "PREAMBLE auto")
        finally:
            settings.unlink(missing_ok=True)

    def test_disallowed_unenforceable_refused(self):
        self.spec = self.spec.model_copy(update={"disallowed_tools": ["read_file"]})
        with self.assertRaises(CLIError):
            self.create()


class Stopping(Base):
    def test_soft_stop_settles_both_prompts_and_keeps_runtime(self):
        self.create()
        stop = threading.Event()
        box = {}

        def run():
            try:
                self.adapter.send(self.spec, "HANG", should_stop=stop.is_set, task_id="t-stop")
            except TaskStopped as exc:
                box["stopped"] = exc

        worker = threading.Thread(target=run)
        worker.start()
        time.sleep(.5)
        stop.set()
        worker.join(8)
        self.assertIn("stopped", box)
        self.assertTrue(self.rt is not None and self.rt.is_alive())
        self.assertEqual(len(self.frames("session/cancel")), 1)
        self.assertEqual(self.adapter.send(self.spec, "REPLY:next").response, "next")

    def test_cancel_not_settling_closes_runtime(self):
        self.create()
        stop = threading.Event()
        with patch.object(agy_runtime, "CANCEL_SETTLE", .5):
            timer = threading.Timer(.4, stop.set)
            timer.start()
            with self.assertRaises(TaskStopped):
                self.adapter.send(self.spec, "HANG NOSETTLE", should_stop=stop.is_set)
        self.assertIsNone(self.rt)

    def test_hard_timeout(self):
        self.create()
        with self.assertRaises(CommandTimeout):
            self.adapter.send(self.spec, "HANG", timeout_seconds=1)

    def test_live_steer_accepted(self):
        self.create()
        box = {}
        worker = threading.Thread(target=lambda: box.update(r=self.adapter.send(
            self.spec, "REPLY:first SLOW:5", task_id="t-steer")))
        worker.start()
        deadline = time.monotonic() + 5
        while (self.rt is None or self.rt._current_scope is None or self.rt._current_scope.tail is None) \
                and time.monotonic() < deadline:
            time.sleep(.02)
        time.sleep(.2)
        task, note = self.rt.steer("REPLY:second")
        self.assertEqual(task, "t-steer")
        worker.join(8)
        self.assertEqual(box["r"].response, "second")

    def test_hung_warning(self):
        self.create()
        with patch.object(agy_runtime, "HUNG_SECONDS", .3):
            result = self.adapter.send(self.spec, "SLOW:0.8 REPLY:late")
        self.assertTrue(any("no agy updates" in n for n in result.notes))


# Deterministic permutations of the steer protocol on an in-process fake
# connection: predecessor completion (P), steer flush (W), -32603 (E), our
# permission answer (A allow / D deny), cancel (C) and connection loss (L).

class FakeConn:
    def __init__(self):
        self.closed = False
        self.requests = []
        self.notes = []
        self._exited = threading.Event()

    def request(self, method, params, *, future=None):
        if self.closed:
            raise CLIError("agy connection closed before delivery")
        future = future or Future()
        future.request_id = len(self.requests) + 1
        self.requests.append((method, future))
        return future

    def notify(self, method, params):
        self.notes.append(method)

    def close(self):
        self.closed = True


class FakeProc:
    pid = 0

    def poll(self):
        return None


def written(future):
    future.delivery_possible = True
    future.written.set()


class SteerPermutations(unittest.TestCase):
    def setUp(self):
        spec = PairSpec(name="perm-" + uuid.uuid4().hex[:6], backend="antigravity", session_id=str(uuid.uuid4()),
                        model="m", permission_mode="workspace", cwd=HOME.name)
        config = agy_runtime.AgyConfig(level="workspace", cwd=HOME.name, model="m", effort="low")
        self.rt = agy_runtime.AgyRuntime(spec, config)
        self.rt.rpc, self.rt.proc = FakeConn(), FakeProc()
        self.turn = Turn("t-1", "send", None)
        self.prev = PromptFuture()
        written(self.prev)
        self.turn.tail = self.prev
        self.turn.outstanding.append(self.prev)
        self.rt._current_scope = self.turn

    def steer_async(self):
        box = {}

        def run():
            try:
                box["result"] = self.rt.steer("more")
            except CLIError as exc:
                box["error"] = exc
        thread = threading.Thread(target=run)
        thread.start()
        return thread, box

    def wait_request(self, n):
        deadline = time.monotonic() + 2
        while len(self.rt.rpc.requests) < n and time.monotonic() < deadline:
            time.sleep(.002)
        return self.rt.rpc.requests[n - 1][1]

    def outcome(self, box):
        if "error" in box:
            return "uncertain"
        return "accepted" if box["result"][0] else "rejected"

    def test_orders(self):
        ok = {"stopReason": "end_turn"}
        cases = {
            ("W", "P"): "accepted",
            ("P", "W"): "accepted",
            ("W", "C"): "accepted",
            ("W", "L"): "uncertain",
            ("L",): "rejected",
            ("W", "E", "A", "W2", "P"): "accepted",
            ("W", "E", "D"): "rejected",
            ("W", "A", "E", "W2", "P"): "accepted",
            ("W", "D", "E"): "rejected",
            ("W", "E", "C"): "rejected",
        }
        for order, expected in cases.items():
            with self.subTest(order=order):
                self.setUp()
                with patch.object(agy_runtime, "STEER_DEADLINE", 1.0):
                    thread, box = self.steer_async()
                    steer = self.wait_request(1)
                    for step in order:
                        if step == "W":
                            written(steer)
                        elif step == "W2":
                            steer = self.wait_request(2)
                            written(steer)
                        elif step == "P":
                            self.prev.set_result(ok)
                        elif step == "E":
                            steer.set_exception(PermissionPending("pending"))
                        elif step in ("A", "D"):
                            self.turn.answer(f"r-{step}", step == "A")
                        elif step == "C":
                            self.turn.settle("stopping")
                            if not self.prev.done():
                                self.prev.set_result({"stopReason": "cancelled"})
                            if not steer.done():
                                steer.set_result({"stopReason": "cancelled"})
                        elif step == "L":
                            self.rt.rpc.closed = True
                            steer.set_exception(CLIError("agy exited during session/prompt."))
                        time.sleep(.02)
                    thread.join(3)
                self.assertFalse(thread.is_alive())
                got = self.outcome(box)
                self.assertEqual(got, expected, box)
                if got == "accepted":
                    self.assertIs(self.turn.tail, steer)
                else:
                    self.assertIs(self.turn.tail, self.prev)
                if got == "uncertain":
                    self.assertIn(steer, self.turn.outstanding)  # kept outstanding
                prompts = [m for m, _ in self.rt.rpc.requests if m == "session/prompt"]
                self.assertLessEqual(len(prompts), 2)

    def test_deadline_without_signal_is_uncertain(self):
        with patch.object(agy_runtime, "STEER_DEADLINE", .2):
            thread, box = self.steer_async()
            written(self.wait_request(1))
            thread.join(2)
        self.assertEqual(self.outcome(box), "uncertain")
        self.assertEqual(self.turn.uncertain, "Steer delivery uncertain")

    def test_gates(self):
        self.turn.settle("denied")
        self.assertIsNone(self.rt.steer("x")[0])
        self.assertEqual(self.rt.rpc.requests, [])

    def test_answer_exactly_once_and_no_grant_after_stop(self):
        call = {"name": "write_file", "toolCallId": "c1", "rawInput": {"Path": str(Path(HOME.name) / "a.txt")},
                "locations": [{"path": str(Path(HOME.name) / "a.txt")}]}
        params = {"sessionId": self.rt.spec.session_id, "toolCall": call}
        first = self.rt._request("session/request_permission", params, "7")
        again = self.rt._request("session/request_permission", params, "7")
        self.assertEqual(first, again)
        self.assertEqual(first["outcome"]["optionId"], "allow")
        self.turn.settle("stopping")
        late = self.rt._request("session/request_permission", params, "8")
        self.assertEqual(late["outcome"]["optionId"], "deny")
        self.assertIsNone(self.rt._request("fs/read_text_file", {}, "9"))

    def test_denial_is_sticky(self):
        outside = {"name": "write_file", "toolCallId": "c2", "rawInput": {"Path": "C:\\elsewhere\\x.txt"},
                   "locations": [{"path": "C:\\elsewhere\\x.txt"}]}
        self.rt._request("session/request_permission", {"sessionId": self.rt.spec.session_id, "toolCall": outside}, "1")
        self.assertEqual(self.turn.state, "denied")
        inside = {"name": "write_file", "toolCallId": "c3", "rawInput": {"Path": str(Path(HOME.name) / "b.txt")},
                  "locations": [{"path": str(Path(HOME.name) / "b.txt")}]}
        reply = self.rt._request("session/request_permission", {"sessionId": self.rt.spec.session_id, "toolCall": inside}, "2")
        self.assertEqual(reply["outcome"]["optionId"], "deny")


class Writer(unittest.TestCase):
    def test_lock_child_receipt_and_handover(self):
        spec = PairSpec(name="w", backend="antigravity", session_id=str(uuid.uuid4()), model="m", cwd=HOME.name)
        lock = agy_writer.acquire(spec)
        with self.assertRaises(CLIError) as cm:
            agy_writer.acquire(spec, timeout=.3)
        self.assertIn(str(os.getpid()), str(cm.exception))
        lock.release(force=True)
        # A receipt whose child is still alive blocks the successor.
        import subprocess
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            agy_writer.publish_child(spec.session_id, child)
            with patch.object(agy_writer, "CHILD_EXIT_SECONDS", .3), self.assertRaises(CLIError):
                agy_writer.acquire(spec)
        finally:
            child.kill()
            child.wait()
        agy_writer.acquire(spec).release(force=True)

    def test_monitor_retires_idle_owner(self):
        spec = PairSpec(name="w2", backend="antigravity", session_id=str(uuid.uuid4()), model="m", cwd=HOME.name)
        lock = agy_writer.acquire(spec)

        class Owner:
            busy = False
            stopped = threading.Event()

            def __init__(self):
                self.spec, self.rpc, self.proc = spec, FakeConn(), FakeProc()

            def stop(self, reason=None):
                lock.release(force=True)
                self.rpc._exited.set()
                self.stopped.set()

            def release_writer(self):
                pass

        class Reg:
            def retire_if_current(self, name, rt, idle_only=False):
                return True

        owner = Owner()
        agy_writer.monitor(owner, Reg())
        agy_writer.acquire(spec, timeout=3).release(force=True)
        self.assertTrue(owner.stopped.is_set())


class Normaliser(unittest.TestCase):
    def test_shapes(self):
        self.assertEqual(normalise_output({"output": "x", "exit_code": 1}), {"text": "x", "exit_code": 1})
        self.assertEqual(normalise_output("plain"), {"text": "plain"})
        self.assertEqual(normalise_output(None), {"text": ""})
        self.assertEqual(normalise_output({}), {"text": ""})
        self.assertIn("weird", normalise_output({"weird": [1]})["text"])
        self.assertIn("1", normalise_output([1])["text"])


if __name__ == "__main__":
    unittest.main()
