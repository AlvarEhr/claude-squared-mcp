"""Offline tests for the agy ACP runtime: a fake ACP agent (fake_agy_acp.py)
in a real child process for the integration paths, and an in-process fake
connection for the steer/stop/denial permutations. No model calls; all
package state in a fresh home; agy's own folder is a temp dir."""
from concurrent.futures import Future
import io
import itertools
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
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

from claude_squared import agy_process, agy_rpc, agy_runtime, agy_writer, registry, runtime  # noqa: E402
from claude_squared.adapters import antigravity as AG  # noqa: E402
from claude_squared.agy_rpc import AgyConnection, PromptFuture  # noqa: E402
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
        prompt = self.frames("session/prompt")[0]["params"]["prompt"][0]["text"]
        self.assertIn("HTTP 503", prompt)  # the image retry rule travels in the preamble
        self.assertIn("429", prompt)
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
            self.adapter.send(self.spec, "/goal finish everything")  # cold
        self.adapter.send(self.spec, "REPLY:warm")
        with self.assertRaises(PairError):
            self.adapter.send(self.spec, "/goal finish everything")  # warm

    def test_compact_send_dispatches_without_preamble(self):
        # Review finding 15: an ordinary first send of /compact got the
        # preamble in front, so agy read it as text.
        self.create()
        self.adapter.send(self.spec, "/compact keep")
        self.assertEqual(self.frames("session/prompt")[-1]["params"]["prompt"][0]["text"], "/compact keep")
        self.assertEqual(self.adapter.send(self.spec, "REPLY:next").response, "PREAMBLE next")  # deferred

    def test_steer_refuses_slash_commands(self):
        # Review finding 15: steering (and send_now) bypassed the check.
        self.create()
        worker = threading.Thread(target=lambda: self.adapter.send(self.spec, "REPLY:a SLOW:2", task_id="t-cmd"))
        worker.start()
        deadline = time.monotonic() + 5
        while (self.rt is None or self.rt._current_scope is None or self.rt._current_scope.tail is None)                 and time.monotonic() < deadline:
            time.sleep(.02)
        task, why = self.rt.steer("/goal do it all")
        self.assertIsNone(task)
        self.assertIn("slash command", why)
        worker.join(8)
        self.assertFalse(any("/goal" in f["params"]["prompt"][0]["text"] for f in self.frames("session/prompt")))

    def test_fork_close_failure_retires_the_source_first(self):
        # Review finding 7: a failed or timed-out session/close returned the
        # fork while the source process still held it open.
        for mode in ("error", "hang"):
            with self.subTest(mode=mode), patch.dict(os.environ, {"FAKE_AGY_CLOSE": mode}),                     patch.object(agy_runtime, "SETUP_TIMEOUT", 1.0):
                self.spec = self.spec.model_copy(update={"session_id": "pending-create"})
                self.create()
                source = self.rt
                forked = self.adapter.fork(self.spec)
                self.assertNotEqual(forked, self.spec.session_id)
                self.assertIsNotNone(source.proc.poll())  # exited before the id was returned
                self.assertIsNone(self.rt)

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

    def test_image_attribution_across_mcp_processes(self):
        # Review finding 9: two MCP servers with separate in-memory
        # inventories; server A's next turn claimed server B's image.
        self.create()
        server_a, server_b = {}, {}
        with patch.object(AG, "_INVENTORY", server_a, create=True):
            self.assertIsNone(self.adapter.send(self.spec, "REPLY:a", task_id="t-a1").artifacts)
        self.reg.evict(self.name)
        with patch.object(AG, "_INVENTORY", server_b, create=True):
            self.assertEqual(len(self.adapter.send(self.spec, "IMAGE REPLY:b", task_id="t-b1").artifacts), 1)
        self.reg.evict(self.name)
        with patch.object(AG, "_INVENTORY", server_a, create=True):
            again = self.adapter.send(self.spec, "REPLY:a", task_id="t-a2")
        self.assertIsNone(again.artifacts)
        self.assertFalse(any("unknown origin" in n for n in again.notes))

    def test_late_and_after_unclean_images_unattributed(self):
        self.create()
        self.adapter.send(self.spec, "REPLY:one", task_id="t-1")
        folder = AGY_HOME / "brain" / self.spec.session_id
        folder.mkdir(parents=True, exist_ok=True)
        sys.path.insert(0, str(FAKE.parent))
        import fake_agy_acp
        (folder / "late.png").write_bytes(fake_agy_acp.png())  # arrived between turns
        result = self.adapter.send(self.spec, "REPLY:two", task_id="t-2")
        self.assertIsNone(result.artifacts)
        self.assertTrue(any(n.startswith("1 image(s) of unknown origin") for n in result.notes), result.notes)
        # An unclean turn, then a new process (no memory): its image is ambiguous.
        with self.assertRaises(CommandTimeout):
            self.adapter.send(self.spec, "HANG", timeout_seconds=1, task_id="t-3")
        with patch.object(AG, "_INVENTORY", {}, create=True):
            after = self.adapter.send(self.spec, "IMAGE REPLY:three", task_id="t-4")
        self.assertIsNone(after.artifacts)
        self.assertTrue(any("unknown origin" in n for n in after.notes))

    def test_uncertain_turn_leaves_an_unclean_image_mark(self):  # G
        self.create()
        seen = {}

        def prompt(rt, message, preamble=None):
            seen["mark"] = json.loads(self.adapter._mark_path(rt).read_text(encoding="utf-8"))  # before delivery
            rt._current_scope.uncertain = "Steer delivery uncertain"
            return {}
        with patch.object(agy_runtime.AgyRuntime, "prompt", prompt):
            result = self.adapter.send(self.spec, "REPLY:x", task_id="t-unc")
        self.assertEqual(result.terminal_reason, "runtime_uncertain")
        self.assertFalse(seen["mark"]["clean"])
        self.assertFalse(json.loads(self.adapter._mark_path(self.rt).read_text(encoding="utf-8"))["clean"])

    def test_context_from_usage(self):
        self.create()
        self.adapter.send(self.spec, "USAGE:5000 REPLY:x")
        report = self.adapter.context(self.spec)
        self.assertEqual((report.tokens_used, report.tokens_max), (5000, 1048576))
        self.reg.evict(self.name)
        self.assertEqual(self.adapter.context(self.spec).tokens_used, 5000)  # from the sidecar


class PlanStartup(Base):
    level = "plan"

    def test_stop_at_every_startup_step_retires_the_runtime(self):
        # Review finding 1: a plan-mode send stopped after model and effort
        # left an unconfigured runtime that the next send reused (no mode set).
        self.create()
        self.reg.evict(self.name)
        original = agy_runtime.AgyRuntime.call
        steps = ("initialize", "session/resume", "model", "thought_level", "mode", "configured")
        for n, step in enumerate(steps):
            with self.subTest(step=step):
                stop, seen = threading.Event(), []

                def call(rt, method, params, _n=n, **kw):
                    if len(seen) == _n:
                        stop.set()
                    seen.append(method)
                    out = original(rt, method, params, **kw)
                    if len(seen) == _n:
                        stop.set()  # after the last setting's reply
                    return out
                with patch.object(agy_runtime.AgyRuntime, "call", call), self.assertRaises(TaskStopped):
                    self.adapter.send(self.spec, "REPLY:x", should_stop=stop.is_set)
                self.assertIsNone(self.rt)
                starts = len(self.frames("initialize"))
                self.addCleanup(self.reg.evict, self.name)
                self.assertTrue(self.adapter.send(self.spec, "REPLY:fresh").response.endswith("fresh"))
                self.assertEqual(len(self.frames("initialize")), starts + 1)  # a new, configured process
                last = [(f["params"]["configId"], f["params"]["value"]) for f in self.frames("session/set_config_option")][-3:]
                self.assertEqual(last, [("model", "gemini-4-hydrogen"), ("thought_level", "low"), ("mode", "plan")])
                self.reg.evict(self.name)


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
        # Two prompts outstanding (the send and an accepted steer) when the
        # stop arrives; both settle and the runtime is kept.
        self.create()
        stop = threading.Event()
        box = {}

        def run():
            try:
                self.adapter.send(self.spec, "REPLY:first SLOW:5", should_stop=stop.is_set, task_id="t-stop")
            except TaskStopped as exc:
                box["stopped"] = exc

        worker = threading.Thread(target=run)
        worker.start()
        deadline = time.monotonic() + 5
        while (self.rt is None or self.rt._current_scope is None or self.rt._current_scope.tail is None)                 and time.monotonic() < deadline:
            time.sleep(.02)
        turn = self.rt._current_scope
        self.assertEqual(self.rt.steer("HANG")[0], "t-stop")
        self.assertEqual(len(turn.outstanding), 2)
        stop.set()
        worker.join(8)
        self.assertIn("stopped", box)
        self.assertTrue(all(f.done() for f in turn.outstanding))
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


# The real AgyConnection (writer queue, reader thread, permission handler)
# over in-memory pipes: the test plays agy on the other ends.

class Sink:
    """agy's stdin for the real writer thread. A write containing ``hold``
    waits until released; once broken, writes fail like a dead pipe."""

    def __init__(self, hold=None):
        self.data, self.hold, self.broken = bytearray(), hold, False
        self.cv = threading.Condition()

    def write(self, data):
        with self.cv:
            while self.hold and self.hold in data and not self.broken:
                self.cv.wait(.05)
            if self.broken:
                raise BrokenPipeError("agy exited")
            self.data += data
        return len(data)

    def flush(self):
        pass

    def close(self):
        pass

    def release(self):
        with self.cv:
            self.hold = None
            self.cv.notify_all()

    def frames(self):
        with self.cv:
            lines = bytes(self.data).decode().split("\n")[:-1]
        return [json.loads(line) for line in lines]


class WireProcess:
    """Stands in for AgyProcess."""
    sandboxed = True
    stdin_owned = False

    def __init__(self, hold=None):
        r, w = os.pipe()
        self._out = os.fdopen(w, "wb", buffering=0)
        self.code = None
        self.sink = Sink(hold)
        self.proc = types.SimpleNamespace(stdin=self.sink, stdout=os.fdopen(r, "rb"), stderr=io.BytesIO(), pid=0,
                                          poll=lambda: self.code, wait=lambda timeout=None: 0)

    def send(self, frame):
        try:
            self._out.write((json.dumps(dict(jsonrpc="2.0", **frame)) + "\n").encode())
        except (OSError, ValueError):
            pass  # agy has "exited"

    def close(self, grace=0.0):
        self.code = 0
        with self.sink.cv:
            self.sink.broken = True
            self.sink.cv.notify_all()
        try:
            self._out.close()
        except OSError:
            pass


class Wire(unittest.TestCase):
    hold = None

    def setUp(self):
        self.ws = Path(HOME.name) / ("wire-" + uuid.uuid4().hex[:8])
        self.ws.mkdir()
        spec = PairSpec(name=self.ws.name, backend="antigravity", session_id=str(uuid.uuid4()), model="m",
                        permission_mode="workspace", cwd=str(self.ws))
        config = agy_runtime.AgyConfig(level="workspace", cwd=str(self.ws), model="m", effort="low")
        self.agy = WireProcess(self.hold)
        rt = self.rt = agy_runtime.AgyRuntime(spec, config)
        rt.process, rt.proc = self.agy, self.agy.proc
        rt.rpc = AgyConnection(self.agy, rt._receive, rt._request)
        rt._configured, rt.version = True, "1.6.6"
        self.stop = threading.Event()
        self.turn = Turn("t-" + uuid.uuid4().hex[:8], "send", None, should_stop=self.stop.is_set)
        rt._current_scope = self.turn
        self.addCleanup(self.agy.proc.stdout.close)
        self.addCleanup(lambda: rt.rpc.reader.join(3))
        self.addCleanup(rt.stop)
        self.done = {}

    # agy's side
    def update(self, body):
        self.agy.send({"method": "session/update", "params": {"sessionId": self.rt.spec.session_id, "update": body}})

    def say(self, text):
        self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})

    def reply(self, rid, reason="end_turn"):
        self.agy.send({"id": rid, "result": {"stopReason": reason}})

    def error(self, rid, code=-32603, message="Can't add this prompt: the running prompt is "
                                              "waiting for a permission or question answer"):
        self.agy.send({"id": rid, "error": {"code": code, "message": message}})

    def call(self, inside=True, call_id="c1"):
        path = str(self.ws / "a.txt") if inside else str(Path(HOME.name) / "elsewhere" / "a.txt")
        return {"name": "write_file", "toolCallId": call_id, "kind": "edit",
                "rawInput": {"Path": path, "Content": "x"}, "locations": [{"path": path}]}

    def ask(self, rid, inside=True, call_id="c1"):
        self.agy.send({"id": rid, "method": "session/request_permission",
                       "params": {"sessionId": self.rt.spec.session_id, "toolCall": self.call(inside, call_id)}})

    # our side
    def frames(self):
        return self.agy.sink.frames()

    def prompts(self, text=None):
        return [f for f in self.frames() if f.get("method") == "session/prompt"
                and (text is None or f["params"]["prompt"][0]["text"] == text)]

    def answers(self, rid):
        return [f["result"]["outcome"]["optionId"] for f in self.frames() if f.get("id") == rid and "result" in f]

    def until(self, predicate, seconds=3.0):
        end = time.monotonic() + seconds
        while not predicate():
            if time.monotonic() > end:
                self.fail("timed out waiting")
            time.sleep(.005)

    def worker(self, first="FIRST"):
        def run():
            try:
                self.rt.prompt("send")
                self.done["result"] = self.turn.finish(self.rt)
            except BaseException as exc:  # noqa: BLE001 - recorded for the assertions
                self.done["error"] = exc
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.until(lambda: self.prompts("send"))
        if first:
            self.say(first)
            self.until(lambda: self.turn.chunks)
        return thread

    def steer_async(self, text="STEER"):
        box = {}

        def run():
            try:
                box["result"] = self.rt.steer(text)
            except CLIError as exc:
                box["error"] = exc
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, box


class Regressions(Wire):
    """Review 2026-12-30 reproductions, each through the real writer queue."""

    def test_no_grant_once_the_task_is_stopping(self):  # finding 2
        self.worker()
        self.stop.set()
        self.ask("p1")
        self.until(lambda: self.answers("p1"))
        self.assertEqual(self.answers("p1"), ["deny"])
        self.assertEqual(self.turn.denials, [])  # a stop, not a policy denial

    def test_repeated_request_id_gets_no_second_grant(self):  # finding 2
        self.worker()
        self.ask("p1")
        self.until(lambda: self.answers("p1"))
        self.turn.settle("stopping")
        self.ask("p1")  # identical repeat: no second reply
        self.ask("p1", call_id="c2")  # the id reused for another call: refused
        self.until(lambda: len(self.answers("p1")) >= 2)
        time.sleep(.1)
        self.assertEqual(self.answers("p1"), ["allow", "deny"])

    def test_denial_or_cancel_during_steer_bookkeeping_blocks_the_prompt(self):  # finding 3
        for interrupt in ("deny", "cancel"):
            with self.subTest(interrupt=interrupt):
                if interrupt == "cancel":
                    self.doCleanups()
                    self.setUp()
                self.worker()
                real = Turn.flush_text

                def flush(turn, rt, end=None, _how=interrupt):
                    if _how == "deny":
                        self.rt._request("session/request_permission", {
                            "sessionId": self.rt.spec.session_id, "toolCall": self.call(inside=False)}, "p9")
                    else:
                        self.rt.cancel(turn)
                    return real(turn, rt, end)
                with patch.object(Turn, "flush_text", flush):
                    task, why = self.rt.steer("STEER")
                self.assertIsNone(task, why)
                time.sleep(.05)
                self.assertEqual(self.prompts("STEER"), [])

    def test_retry_is_queued_after_its_grant(self):  # finding 3
        self.worker()
        real = self.rt.sidecar

        def slow(record):
            if record.get("kind") == "decision":
                time.sleep(.3)  # the old reply was queued only after this
            real(record)
        self.rt.sidecar = slow
        thread, box = self.steer_async()
        self.until(lambda: self.prompts("STEER"))
        self.error(self.prompts("STEER")[0]["id"])
        self.ask("p1")
        self.until(lambda: len(self.prompts("STEER")) == 2 and self.answers("p1"))
        frames = self.frames()
        grant = next(i for i, f in enumerate(frames) if f.get("id") == "p1")
        retry = [i for i, f in enumerate(frames) if f.get("method") == "session/prompt"][-1]
        self.assertLess(grant, retry)
        self.reply(1)
        thread.join(3)
        self.assertEqual(box["result"][0], self.turn.task_id)

    def test_error_after_a_flushed_steer_is_uncertain(self):  # finding 4
        worker = self.worker()
        thread, box = self.steer_async()
        self.until(lambda: self.prompts("STEER"))
        steer_id = self.prompts("STEER")[0]["id"]
        self.error(steer_id, -32602, "invalid params")
        thread.join(3)
        self.assertIn("error", box)  # uncertain: the queued send is withdrawn, not kept
        self.assertEqual(self.turn.uncertain, "Steer delivery uncertain")
        self.reply(1)
        worker.join(3)
        result = self.done["result"]
        self.assertEqual(result.terminal_reason, "runtime_uncertain")
        self.assertIn("FIRST", result.response)

    def test_failed_accepted_steer_keeps_the_first_answer(self):  # finding 4
        worker = self.worker()
        thread, box = self.steer_async()
        self.until(lambda: self.prompts("STEER"))
        self.reply(1)
        thread.join(3)
        self.assertEqual(box["result"][0], self.turn.task_id)
        self.error(self.prompts("STEER")[0]["id"], -32603, "internal error")
        worker.join(3)
        self.assertNotIn("error", self.done)
        result = self.done["result"]
        self.assertEqual(result.terminal_reason, "runtime_uncertain")
        self.assertIn("FIRST", result.response)


class RoundTwo(Wire):
    """Round-2 review reproductions (A-D, G-I)."""

    def hold_worker(self):
        """Park the worker in its wait loop (after its next poll) until released."""
        gate, parked = threading.Event(), threading.Event()

        def hung_check(turn):
            parked.set()
            gate.wait(10)
        self.rt._hung_check = hung_check
        return gate, parked

    def test_stop_seen_first_by_the_permission_reader_still_cancels(self):  # A
        from claude_squared import server
        self.turn.should_stop = server._make_stop_checker(self.rt.spec.name, self.turn.task_id)
        self.worker()
        gate, parked = self.hold_worker()
        parked.wait(3)
        marker = server._stop_marker_path(self.rt.spec.name)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"requested_at": time.time() + 1}), encoding="utf-8")
        self.ask("p1")  # the reader's boundary sees the one-shot stop first
        self.until(lambda: self.answers("p1"))
        self.assertEqual(self.answers("p1"), ["deny"])
        gate.set()
        self.until(lambda: any(f.get("method") == "session/cancel" for f in self.frames()))
        self.assertIsNotNone(self.turn.cancel_deadline)
        self.reply(1, "cancelled")
        self.until(lambda: self.done)
        self.assertIsInstance(self.done.get("error"), TaskStopped)

    def test_no_grant_after_the_deadline(self):  # B
        self.turn.timeout = 0.3
        self.worker()
        gate, parked = self.hold_worker()
        parked.wait(3)
        time.sleep(.4)
        self.ask("p1")
        self.until(lambda: self.answers("p1"))
        self.assertEqual(self.answers("p1"), ["deny"])
        gate.set()
        self.until(lambda: self.done)
        self.assertIsInstance(self.done.get("error"), CommandTimeout)  # the worker still reports it

    def test_no_grant_after_the_last_prompt_settled(self):  # B
        self.worker()
        gate, parked = self.hold_worker()
        parked.wait(3)
        self.reply(1)
        self.until(lambda: self.turn.tail.done())
        self.ask("p1")
        self.until(lambda: self.answers("p1"))
        self.assertEqual(self.answers("p1"), ["deny"])
        gate.set()
        self.until(lambda: self.done)
        self.assertEqual(self.turn.denials, [])

    def test_mode_drift_right_after_the_final_setting_reply(self):  # C
        self.rt._configured = False
        box = {}

        def configure():
            try:
                self.rt._configure(self.rt.spec.session_id)
            except CLIError as exc:
                box["error"] = exc
        thread = threading.Thread(target=configure, daemon=True)
        thread.start()
        options = [{"id": "model", "currentValue": "m"}, {"id": "thought_level", "currentValue": "low"},
                   {"id": "mode", "currentValue": "default"}]
        for n in range(1, 4):
            self.until(lambda n=n: len([f for f in self.frames() if f.get("method") == "session/set_config_option"]) >= n)
            rid = [f for f in self.frames() if f.get("method") == "session/set_config_option"][n - 1]["id"]
            self.agy.send({"id": rid, "result": {"configOptions": options}})
        # The very next frame, before the worker resumes: agy switched mode.
        self.update({"sessionUpdate": "current_mode_update", "currentModeId": "auto"})
        thread.join(5)
        self.until(lambda: self.rt._policy_error is not None and self.rt.rpc.closed)  # retired
        self.assertIsNotNone(self.rt._blocker(self.turn))  # nothing is admitted

    def test_failed_predecessor_does_not_accept_the_steer(self):  # D
        worker = self.worker()
        thread, box = self.steer_async()
        self.until(lambda: self.prompts("STEER"))
        self.error(1, -32603, "internal error")  # the original prompt fails; the steer is unsettled
        thread.join(3)
        self.assertIn("error", box)  # uncertain, not accepted
        time.sleep(.2)
        self.assertTrue(worker.is_alive())  # still waiting for the steer to settle
        self.reply(self.prompts("STEER")[0]["id"])
        worker.join(3)
        result = self.done["result"]
        self.assertEqual(result.terminal_reason, "runtime_uncertain")
        self.assertIn("FIRST", result.response)

    def test_args_bounded_and_flags_overflow_counted(self):  # H, I
        self.worker()
        self.update({"sessionUpdate": "tool_call", "toolCallId": "a1", "name": "run_command", "status": "pending",
                     "rawInput": {"CommandLine": "x" * 80000}, "args": {"CommandLine": "x" * 80000}})
        for i in range(12):
            self.update({"sessionUpdate": "tool_call", "toolCallId": f"f{i}", "name": "run_command",
                         "status": "completed", "rawInput": {"CommandLine": "dir", "BypassSandbox": True}})
        self.until(lambda: len(self.turn.flags) == 12)
        sidecar = self.rt.log_dir / "agy" / f"{self.rt.spec.session_id}.updates.jsonl"
        first = [json.loads(line) for line in sidecar.read_text(encoding="utf-8").splitlines() if '"a1"' in line][0]
        self.assertTrue(first["update"]["args"]["truncated"])
        self.reply(1)
        self.until(lambda: self.done)
        note = next(n for n in self.done["result"].notes if n.startswith("flagged:"))
        self.assertIn("and 2 more", note)

    def test_steer_fates_keyed_by_runtime_generation(self):  # H
        path = self.rt.log_dir / "agy" / f"{self.rt.spec.session_id}.updates.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [dict(kind="prompt", role="steer", id=7, gen="a", text="one"), dict(kind="steer", id=7, gen="a", outcome="accepted"),
                dict(kind="prompt", role="steer", id=7, gen="b", text="two"), dict(kind="steer", id=7, gen="b", outcome="rejected")]
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        users = [t["content"] for t in AG.AntigravityAdapter().transcript(self.rt.spec, 0) if t["role"] == "user"]
        self.assertEqual(users, ["one", "[follow-up not delivered] two"])


class RoundThree(Wire):
    """Round-3 review reproductions (K-N)."""
    hold = b"STEER"

    def hold_worker(self):
        gate, parked = threading.Event(), threading.Event()

        def hung_check(turn):
            parked.set()
            gate.wait(10)
        self.rt._hung_check = hung_check
        return gate, parked

    def test_no_grant_for_a_prompt_only_queued(self):  # K
        self.worker()
        thread, box = self.steer_async()  # its write is held: queued, not deliverable
        self.until(lambda: self.turn.provisional is not None)
        self.reply(1)
        self.until(lambda: self.turn.outstanding[0].done())
        self.ask("p1")
        self.until(lambda: "p1" in self.turn.answered)  # its reply waits behind the held write
        self.assertFalse(self.turn.answered["p1"][1])
        self.agy.sink.release()
        thread.join(3)
        self.until(lambda: self.answers("p1"))
        self.assertEqual(self.answers("p1"), ["deny"])

    def test_earlier_failure_behind_a_successful_steer_is_uncertain(self):  # L
        self.agy.sink.release()
        worker = self.worker()
        thread, box = self.steer_async()
        self.until(lambda: self.prompts("STEER"))
        steer_id = self.prompts("STEER")[0]["id"]
        self.say("SECOND")
        self.reply(steer_id)  # the steer's own response: accepted
        thread.join(3)
        self.assertEqual(box["result"][0], self.turn.task_id)
        self.error(1, -32603, "internal error")  # then the original prompt fails
        worker.join(3)
        result = self.done["result"]
        self.assertEqual(result.terminal_reason, "runtime_uncertain")
        self.assertIn("FIRST", result.response)
        self.assertIn("SECOND", result.response)

    def test_configuration_waits_for_the_readiness_callback(self):  # M
        self.rt._configured = False

        class SlowCallbacks(Future):
            def add_done_callback(self, fn):
                super().add_done_callback(lambda f: (time.sleep(.3), fn(f)))
        box = {}

        def configure():
            try:
                self.rt._configure(self.rt.spec.session_id)
                box["ok"] = True
            except CLIError as exc:
                box["error"] = exc
        with patch.object(agy_runtime, "Future", SlowCallbacks):
            thread = threading.Thread(target=configure, daemon=True)
            thread.start()
            options = [{"id": "model", "currentValue": "m"}, {"id": "thought_level", "currentValue": "low"},
                       {"id": "mode", "currentValue": "default"}]
            for n in range(1, 4):
                self.until(lambda n=n: len([f for f in self.frames() if f.get("method") == "session/set_config_option"]) >= n)
                rid = [f for f in self.frames() if f.get("method") == "session/set_config_option"][n - 1]["id"]
                self.agy.send({"id": rid, "result": {"configOptions": options}})
            thread.join(5)
        self.assertEqual(box, {"ok": True})
        self.assertTrue(self.rt._configured)

    def test_deadline_seen_by_the_reader_reports_a_timeout(self):  # N
        self.agy.sink.release()
        self.turn.timeout = 0.3
        self.worker()
        gate, parked = self.hold_worker()
        parked.wait(3)
        time.sleep(.4)
        self.ask("p1")  # the reader sees the deadline first
        self.until(lambda: self.answers("p1"))
        self.assertEqual(self.answers("p1"), ["deny"])
        self.reply(1)  # and the prompt ends normally before the worker looks again
        self.until(lambda: self.turn.outstanding[0].done())
        self.turn.remaining = lambda: 5.0  # the worker's last poll came just before the deadline
        gate.set()
        self.until(lambda: self.done)
        self.assertIsInstance(self.done.get("error"), CommandTimeout)

    def test_late_steer_keeps_an_answer_that_came_in_time(self):  # O
        self.agy.sink.release()
        self.turn.timeout = 60
        self.worker()
        gate, parked = self.hold_worker()
        parked.wait(3)
        self.reply(1)  # on time
        self.until(lambda: self.turn.outstanding[0].done())
        self.turn.remaining = lambda: 0.0  # the deadline passes before the worker looks
        with self.rt._input_lock:
            self.assertEqual(self.turn.admit(lambda: self.rt._blocker(self.turn), lambda: self.fail("sent")),
                             agy_runtime.TIMED_OUT)
        self.assertFalse(self.turn.timed_out)
        self.turn.remaining = lambda: 5.0
        gate.set()
        self.until(lambda: self.done)
        self.assertNotIn("error", self.done)


class Visibility(Wire):
    def tool(self, kind, key, **body):
        self.update({"sessionUpdate": kind, "toolCallId": key, **body})

    def test_flags_from_later_updates_once_per_call(self):  # finding 13
        self.worker()
        for key in ("k1", "k2"):  # two commands whose BypassSandbox arrives on an update
            self.tool("tool_call", key, status="pending")
            self.tool("tool_call_update", key, name="run_command", rawInput={"CommandLine": "dir", "BypassSandbox": True})
            self.tool("tool_call_update", key, rawInput={"CommandLine": "dir", "BypassSandbox": True}, status="completed")
        outside = str(Path(HOME.name) / "elsewhere" / "x.txt")
        self.tool("tool_call", "k3", status="pending")  # an edit named and placed only later
        self.tool("tool_call_update", "k3", name="write_file", rawInput={"Path": outside, "Content": "x"},
                  locations=[{"path": outside}], status="completed")
        self.until(lambda: self.turn.tools.get("k3", {}).get("_done"))
        self.reply(1)
        self.until(lambda: self.done)
        note = next(n for n in self.done["result"].notes if n.startswith("flagged:"))
        self.assertEqual(note.count("BypassSandbox"), 2)
        self.assertEqual(note.count("outside the workspace"), 1)
        self.assertIn("no permission request reached claude-squared, completed", note)
        self.assertFalse(any("auto approved" in n for n in self.done["result"].notes))

    def test_sidecar_and_tool_detail_bounded(self):  # finding 18
        self.worker()
        big = ["y" * 1000] * 100
        self.update({"sessionUpdate": "tool_call", "toolCallId": "b1", "name": "run_command", "status": "pending",
                     "rawInput": {"CommandLine": "dir"}})
        self.update({"sessionUpdate": "tool_call_update", "toolCallId": "b1", "status": "completed",
                     "rawOutput": big, "content": [{"type": "content", "content": {"type": "text", "text": "z" * 90000}}]})
        self.until(lambda: self.turn.tools.get("b1", {}).get("_done"))
        sidecar = self.rt.log_dir / "agy" / f"{self.rt.spec.session_id}.updates.jsonl"
        last = [json.loads(line) for line in sidecar.read_text(encoding="utf-8").splitlines()
                if '"b1"' in line][-1]["update"]
        self.assertTrue(last["rawOutput"]["truncated"] and last["content"]["truncated"])
        detail = json.loads((self.rt.log_dir / "agy-tool-items" / f"{self.turn.tags['b1']}.json").read_text("utf-8"))
        self.assertTrue(detail["item"]["rawOutput"]["truncated"] and detail["item"]["content"]["truncated"])

    def test_transcript_marks_an_undelivered_steer(self):  # finding 18
        self.worker()
        thread, box = self.steer_async()
        self.until(lambda: self.prompts("STEER"))
        self.error(self.prompts("STEER")[0]["id"])
        self.ask("p1", inside=False)  # denied: the steer is not retried
        thread.join(3)
        self.assertIsNone(box["result"][0])
        users = [t["content"] for t in AG.AntigravityAdapter().transcript(self.rt.spec, 0) if t["role"] == "user"]
        self.assertEqual(users, ["send", "[follow-up not delivered] STEER"])


class Permutations(Wire):
    """Steer write (W), -32603 on it (E), our answer to an open permission
    request (A allow / D deny), predecessor completion (P), with a cancel
    (C) or a connection loss (L) anywhere, in every order E-after-W allows,
    through the real writer queue. Invariants from the design (§4, §11)."""
    hold = b"STEER"

    def run_order(self, order):
        self.doCleanups()
        self.setUp()
        worker = self.worker()
        thread, box = self.steer_async()
        self.until(lambda: self.turn.provisional is not None or box)
        sent_e = 0
        for step in order:
            if step == "W":
                self.agy.sink.release()
            elif step == "E":
                if self.agy.code is None:
                    self.until(lambda: self.prompts("STEER") or self.agy.code is not None)
                    if self.prompts("STEER"):
                        self.error(self.prompts("STEER")[0]["id"])
                        sent_e = 1
            elif step in "AD":
                self.ask("p1", inside=step == "A")
            elif step == "P":
                self.reply(1)
            elif step == "C":
                self.stop.set()
                self.rt.cancel(self.turn)
            elif step == "L":
                self.agy.close()
            time.sleep(.01)
        self.agy.sink.release()
        answered = {1} if "P" in order else set()
        end = time.monotonic() + 6
        while (worker.is_alive() or thread.is_alive()) and time.monotonic() < end:
            for f in self.prompts():
                rid = f["id"]
                if rid not in answered and not (sent_e and rid == self.prompts("STEER")[0]["id"]):
                    answered.add(rid)
                    self.reply(rid, "cancelled" if "C" in order else "end_turn")
            time.sleep(.01)
        self.assertFalse(worker.is_alive() or thread.is_alive(), "hung")
        self.assertEqual(len(self.done), 1)  # exactly one terminal publication
        return box, sent_e

    def check(self, order, box, sent_e):
        frames = self.frames()
        outcome = "uncertain" if "error" in box else ("accepted" if box["result"][0] else "rejected")
        stops = [i for i, f in enumerate(frames) if f.get("method") == "session/cancel"
                 or f.get("id") == "p1" and f.get("result", {}).get("outcome", {}).get("optionId") == "deny"]
        prompts = [i for i, f in enumerate(frames) if f.get("method") == "session/prompt"]
        grants = [i for i, f in enumerate(frames) if f.get("id") == "p1"
                  and f.get("result", {}).get("outcome", {}).get("optionId") == "allow"]
        steers = [i for i in prompts if frames[i]["params"]["prompt"][0]["text"] == "STEER"]
        if stops:
            self.assertFalse([i for i in prompts + grants if i > stops[0]], "written after a stop or denial")
        self.assertLessEqual(len(steers), 1 + sent_e, "duplicate delivery")
        if len(steers) == 2:
            self.assertTrue(grants and grants[0] < steers[1], "retry before its grant")
        if outcome == "rejected":
            self.assertEqual(len(steers), sent_e, "rejected but delivered")
        elif outcome == "accepted":
            self.assertTrue(self.turn.steers)
        else:
            self.assertTrue(self.turn.uncertain)
        self.assertTrue(self.turn.terminal)
        if "result" in self.done:
            self.assertTrue(all(f.done() for f in self.turn.outstanding))
            result = self.done["result"]
            kept = result.response + json.dumps(result.earlier_responses or [])
            self.assertIn("FIRST", kept)
        return outcome

    def test_every_order(self):
        base = []
        for answer in "AD":
            base += [o for o in itertools.permutations(("W", "E", answer, "P")) if o.index("W") < o.index("E")]
        orders = list(base)
        for o in base:
            for extra in "CL":
                orders += [o[:i] + (extra,) + o[i:] for i in range(len(o) + 1)]
        seen = {}
        with patch.object(agy_runtime, "STEER_DEADLINE", .6), patch.object(agy_runtime, "CANCEL_SETTLE", 2):
            for order in orders:
                with self.subTest(order="".join(order)):
                    box, sent_e = self.run_order(order)
                    outcome = self.check(order, box, sent_e)
                    seen[outcome] = seen.get(outcome, 0) + 1
        self.assertEqual(set(seen), {"accepted", "rejected", "uncertain"}, seen)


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


class BlockedStdin(unittest.TestCase):
    def test_force_stop_with_a_blocked_stdin_write(self):
        # Review finding 5: closing stdin on the stopping thread waited for
        # the writer, blocked on a child that stopped reading.
        sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
        with patch.object(agy_process, "agy_command", return_value=sleeper):
            process = agy_process.AgyProcess(HOME.name, "workspace")
        self.addCleanup(lambda: process.proc.poll() is None and process.proc.kill())
        rpc = AgyConnection(process, lambda *a: None, lambda *a: None)
        rpc.request("session/prompt", {"prompt": [{"type": "text", "text": "x" * (8 << 20)}]}, future=PromptFuture())
        time.sleep(.5)  # the writer is now blocked on the full pipe
        with patch.object(agy_rpc, "EOF_GRACE", .5):
            closer = threading.Thread(target=rpc.close, daemon=True)
            started = time.monotonic()
            closer.start()
            closer.join(12)
        self.assertFalse(closer.is_alive(), "force stop hung behind the blocked write")
        self.assertLess(time.monotonic() - started, 12)
        self.assertIsNotNone(process.proc.poll())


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
