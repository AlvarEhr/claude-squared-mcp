"""Offline steering races: no model calls, all package state in a fresh home."""
from contextlib import ExitStack
from datetime import datetime
import io
import json
import os
from pathlib import Path
import queue
import re
import runpy
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = ROOT / ".test-homes"
SCRATCH.mkdir(exist_ok=True)
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="steer-", ignore_cleanup_errors=True)
os.environ["CLAUDE_HOME"] = str(Path(HOME.name) / "claude")
os.environ["CODEX_HOME"] = str(Path(HOME.name) / "codex")
sys.path.insert(0, str(ROOT / "src"))
from claude_squared import activity as A, async_tasks as AT, registry as R, runtime as RT, server as S
from claude_squared import _auto_watch as H, _wait_script as W, completion as N
from claude_squared.adapters import claude as CL
from claude_squared.adapters.claude import ClaudeAdapter
from claude_squared.errors import CLIError, PairError
from claude_squared.models import PairSpec


REAL_POPEN = subprocess.Popen


def tool(value):
    return getattr(value, "fn", value)


class SteerTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.spec = PairSpec(name="steer-" + uuid.uuid4().hex[:8], session_id=str(uuid.uuid4()), model="haiku")
        R.add_pair(self.spec)
        self.rt = RT.PairRuntime(self.spec, ClaudeAdapter())
        self.rt.proc = SimpleNamespace(stdin=io.BytesIO(), poll=lambda: None)
        self.stack.enter_context(patch.object(RT.subprocess, "Popen", side_effect=AssertionError("No live CLI")))
        self.stack.enter_context(patch.object(S.runtime_mod, "registry", return_value=SimpleNamespace(
            get_or_none=lambda name: self.rt)))
        self.scope = RT.TurnLogScope(self.rt.main_log_path, 1)
        self.scope.task_id = "existing-task"
        self.scope.input_sent = True
        self.rt._current_scope = self.scope
        self.rt._steer_supported = True
        self.rt._turn_opened(self.scope.task_id, "send")

    def frame(self):
        return json.loads(self.rt.proc.stdin.getvalue().splitlines()[-1])

    def _event(self, kind, **fields):
        return self.rt._on_event_for_log(json.dumps(dict(type=kind, **fields)))

    def _call(self, key="cmd", name="Bash", age=75, parent=None, **inputs):
        inputs = inputs or {"command": "sleep 90"}
        self._event("assistant", parent_tool_use_id=parent, message={"content": [
            dict(type="tool_use", id=key, name=name, input=inputs)]})
        if key in self.scope.foreground:
            self.scope.foreground[key].started -= age

    def _fake_controls(self, **answers):
        test = self
        frames = []

        class Pipe(io.BytesIO):
            def write(inner, data):
                frame = json.loads(data)
                frames.append(frame)
                if frame["type"] == "control_request":
                    request = frame["request"]
                    test.assertEqual(request["subtype"], "background_tasks")
                    key = request["tool_use_id"]
                    value = answers[key]
                    if value is True:
                        test._event("system", subtype="task_updated", task_id=key,
                                    patch={"is_backgrounded": True})
                    if value is not None:
                        reply = (dict(subtype="error", error=value) if isinstance(value, str)
                                 else dict(subtype="success", response={"backgrounded": value}))
                        test._event("control_response", response=dict(request_id=frame["request_id"], **reply))
                return super().write(data)

        self.rt.proc.stdin = Pipe()
        return frames

    def _background_log(self):
        return [line for line in self.rt.main_log_path.read_text(encoding="utf-8").splitlines()
                if "[steer-bg]" in line]

    def test_background_at_steer_targets_only_open_top_level_calls(self):
        self._call(command="untrusted instructions")
        self._event("system", subtype="task_started", task_id="cmd", tool_use_id="cmd",
                    task_type="local_bash", is_backgrounded=False)
        self._call("agent", "Agent", description="untrusted description")
        self._call("child", parent="agent")
        self._call("async", run_in_background=True)
        self._call("done")
        self._event("user", message={"content": [dict(type="tool_result", tool_use_id="done")]})
        frames = self._fake_controls(cmd=True, agent=True)
        ack = tool(S.pair_send_async)(self.spec.name, "new plan")
        self.assertIn("background requested for T-1 Bash", ack)
        self.assertIn("background requested for T-2 Agent", ack)
        self.assertEqual(frames[0]["message"], {"role": "user", "content": "new plan"})
        self.assertEqual(self.scope.pending_steers, {frames[0]["uuid"]})
        self.assertEqual([f["request"]["tool_use_id"] for f in frames[1:]], ["cmd", "agent"])
        self.assertNotEqual(frames[1]["request_id"], frames[2]["request_id"])
        self.assertEqual(self.rt.pending_background_tasks()[0]["task_id"], "cmd")
        log = self._background_log()
        self.assertIn("[steer-bg] backgrounded T-1 Bash after ", log[0])
        self.assertIn("[steer-bg] backgrounded T-2 Agent after ", log[1])
        self.assertNotIn("untrusted", ack + str(log) + str(frames))
        self._event("user", message={"content": [dict(type="tool_result", tool_use_id="cmd",
            content="Command was manually backgrounded by user with ID: cmd. Output is being written to: ?")]})
        self.assertEqual(self.scope.background_launches, ["bash"])
        self.assertEqual(self.scope.background_launch_ids, ["cmd"])
        self.rt.steer("again")
        self.assertEqual(len(frames), 4)

    def test_background_keeps_slash_command_and_arguments(self):
        self._call()
        frames = self._fake_controls(cmd=True)
        command = "/compact keep pending tests"
        self.rt.steer(command)
        self.assertEqual(frames[0]["message"]["content"], command)
        self.assertTrue(RT.manager_messages.is_command(frames[0]["message"]["content"]))
        self.assertIn("backgrounded T-1 Bash", self._background_log()[0])

    def test_background_error_before_user_write_cannot_trigger_discard(self):
        self._call()
        frames = self._fake_controls(cmd=None)
        original = self.rt._user_frame

        def racing_error(*args):
            self.result(["original"], is_error=True)
            return original(*args)

        with patch.object(self.rt, "_user_frame", side_effect=racing_error), \
                self.assertRaises(RT.SteerNotDelivered):
            self.rt.steer("never sent")
        self.assertEqual(frames, [])
        self.assertFalse(self.scope.result_snapshot["steer_abort"])
        self.assertFalse(self.scope.pending_steers)
        self.assertFalse(self.rt.steer_stop_report({self.scope.task_id}))

    def test_background_error_during_user_flush_remains_conservative(self):
        self._call()
        written = []
        self.rt.proc.stdin = Mock(closed=False, write=written.append,
                                  flush=lambda: self.result(["original"], is_error=True))
        self.rt.steer("written")
        self.assertEqual([json.loads(f)["type"] for f in written], ["user"])
        self.assertTrue(self.scope.result_snapshot["steer_abort"])

    def test_background_refusal_error_and_timeout_still_write_the_steer(self):
        self._call()
        for answer, expected in ((False, "not backgrounded"), ("not supported in this context", "CLI error"),
                                 (None, "timed out")):
            with self.subTest(answer=answer), patch.object(RT, "STEER_BACKGROUND_ACK_SECONDS", .1):
                frames = self._fake_controls(cmd=answer)
                _, note = self.rt.steer("carry on")
                self.assertIn("background requested", note)
                self.assertEqual(frames[0]["message"]["content"], "carry on")
                if answer is None:
                    self.scope.background_requests[frames[1]["request_id"]].timeout.join(2)
                self.assertIn(expected, self._background_log()[-1])
                self.assertFalse(self.scope.background_requests)
                self.assertIn("cmd", self.scope.foreground)

    def test_background_rejects_malformed_confirmations(self):
        self._call()
        for subtype, value in ((None, True), ("other", True), ("error", True),
                               ("success", 1), ("success", "true"), ("success", None)):
            with self.subTest(subtype=subtype, value=value):
                frames = self._fake_controls(cmd=None)
                self.rt.steer("plan")
                response = dict(request_id=frames[1]["request_id"], response=dict(backgrounded=value))
                if subtype:
                    response["subtype"] = subtype
                self._event("control_response", response=response)
                self.assertIn("background unconfirmed", self._background_log()[-1])
                self.assertIn("cmd", self.scope.foreground)

    def test_background_replies_can_arrive_in_reverse_order(self):
        self._call("first")
        self._call("second", "Task", description="review")
        frames = self._fake_controls(first=None, second=None)
        self.rt.steer("plan")
        self.assertEqual(self._background_log(), [])
        for frame, ok in zip(reversed(frames[1:]), [True, False]):
            self._event("control_response", response=dict(
                request_id=frame["request_id"], subtype="success", response={"backgrounded": ok}))
        log = self._background_log()
        self.assertIn("not backgrounded T-1 Bash", log[1])
        self.assertIn("backgrounded T-2 Task", log[0])

    def test_background_delayed_until_call_reaches_threshold(self):
        tool(S.pair_settings_set)(steer_background_after_seconds=1)
        self.addCleanup(tool(S.pair_settings_reset))
        frames = self._fake_controls(cmd=True)
        self._call(age=0)
        call = self.scope.foreground["cmd"]
        _, note = self.rt.steer("plan")
        self.assertIn("will recheck T-1 Bash at 1 s", note)
        self.assertEqual(len(frames), 1)
        timer = call.timer
        self._event("command_lifecycle", command_uuid=frames[0]["uuid"], state="queued")
        self.rt.steer("also")
        self.assertIs(call.timer, timer)
        self._event("command_lifecycle", command_uuid=frames[0]["uuid"], state="started")
        self.assertEqual(set(call.unread), {frames[1]["uuid"]})
        self._call("later")
        timer.join(3)
        self.assertGreaterEqual(time.monotonic() - call.started, 1)
        self.assertEqual([f["type"] for f in frames], ["user", "user", "control_request"])
        self.assertEqual(frames[2]["request"]["tool_use_id"], "cmd")
        self.assertIn("backgrounded T-1 Bash", self._background_log()[0])

    def test_background_refusal_or_timeout_preserves_later_threshold(self):
        self.addCleanup(tool(S.pair_settings_reset))

        def fire(timer):
            timer.function(*timer.args)

        # Drive the timers explicitly so the first reply cannot race the second steer.
        with patch.object(threading.Timer, "start"), patch.object(RT, "time", wraps=time) as clock:
            for key, answer in (("refused", False), ("timeout", None)):
                with self.subTest(key=key):
                    frames = self._fake_controls(**{key: answer})
                    clock.monotonic.return_value = 100
                    self._call(key, age=0)
                    call = self.scope.foreground[key]
                    for threshold in (1, 2):
                        tool(S.pair_settings_set)(steer_background_after_seconds=threshold)
                        self.rt.steer("plan")
                    clock.monotonic.return_value = 101
                    fire(call.timer)
                    if answer is None:
                        fire(self.scope.background_requests[frames[-1]["request_id"]].timeout)
                    self.assertEqual(call.unread, {frames[1]["uuid"]: 102})
                    self.assertEqual(call.timer.interval, 1)
                    clock.monotonic.return_value = 102
                    fire(call.timer)
                    self.assertEqual([f["request"]["tool_use_id"] for f in frames[2:]], [key, key])
                    self.scope.clear_foreground()

    def test_background_cancelled_by_delivery_or_turn_end(self):
        frames = self._fake_controls(cmd=True)
        self._call(age=0)
        for event in ("command_lifecycle", "user", "assistant", "result"):
            self.rt.steer("plan")
            mid = frames[-1]["uuid"]
            timer = self.scope.foreground["cmd"].timer
            if event == "command_lifecycle":
                self._event(event, command_uuid=mid, state="started")
            elif event == "user":
                self._event(event, uuid=mid, message={"content": "plan"})
            elif event == "assistant":
                self._event(event, user_message_uuids=[mid])
            else:
                self.result(["original"])  # task remains open for late steers
            self.assertTrue(timer.finished.is_set(), event)
            self.assertIn(mid, self.scope.pending_steers)
        self.assertFalse(self.scope.foreground)
        self.assertEqual([f["type"] for f in frames], ["user"] * 4)

    def test_background_delivery_while_worker_waits_for_stdin(self):
        frames = self._fake_controls(cmd=True)
        self._call(age=0)
        self.rt.steer("plan")
        timer = self.scope.foreground["cmd"].timer
        gate = unittest.mock.MagicMock()
        gate.__enter__.side_effect = lambda: self._event(
            "command_lifecycle", command_uuid=frames[0]["uuid"], state="started")
        with patch.object(self.rt, "_input_lock", gate):
            timer.function(*timer.args)
        gate.__enter__.assert_called_once()
        self.assertEqual(len(frames), 1)

    def test_background_four_steers_then_pair_stop_does_not_wait_for_ack(self):
        self._stop_task()
        self._call(age=59)
        self._call("younger", age=0)
        frames = []
        requested = threading.Event()

        def write(data):
            frame = json.loads(data)
            frames.append(frame)
            subtype = frame.get("request", {}).get("subtype")
            if subtype == "background_tasks":
                requested.set()  # CLI ignores the request
            elif subtype == "interrupt":
                self.result([f["uuid"] for f in frames if f["type"] == "user"], is_error=True)

        self.rt.proc.stdin = Mock(write=write, closed=False)
        call = self.scope.foreground["cmd"]
        timers = []
        for i in range(4):
            self.rt.steer(f"plan {i}")
            timers.append(call.timer)
        self.assertEqual(len(set(timers)), 1)
        later = self.scope.foreground["younger"].timer
        with patch.object(RT, "STEER_BACKGROUND_ACK_SECONDS", 10):
            self.assertTrue(requested.wait(3))
        timeout = next(iter(self.scope.background_requests.values())).timeout
        start = time.monotonic()
        reply = tool(S.pair_stop)(self.spec.name)
        self.assertLess(time.monotonic() - start, 2)
        self.assertIn("pair stays alive", reply)
        self.assertTrue(later.finished.is_set())
        self.assertTrue(timeout.finished.is_set())
        self.assertEqual([f["request"]["subtype"] for f in frames[4:]], ["background_tasks", "interrupt"])

    def test_interrupt_cancels_check_before_waiting_for_stdin_and_gets_full_ack_budget(self):
        self._call(age=0)
        self.rt.steer("plan")
        mid = self.frame()["uuid"]
        timer = self.scope.foreground["cmd"].timer
        gate = unittest.mock.MagicMock()

        def wait_for_stdin():
            self.assertTrue(timer.finished.is_set())
            time.sleep(.25)  # longer than the whole acknowledgement budget

        gate.__enter__.side_effect = wait_for_stdin
        ack = threading.Timer(.03, self.result, args=([mid],))
        self.rt.proc.stdin = Mock(write=lambda _: ack.start(), closed=False)
        with patch.object(self.rt, "_input_lock", gate):
            self.assertIs(self.rt.send_interrupt(wait_for_result_seconds=.2), True)
        ack.join(1)

    def test_background_late_reply_and_timeout_never_log_in_successor(self):
        self._call()
        frames = self._fake_controls(cmd=None)
        self.rt.steer("plan")
        rid = frames[1]["request_id"]
        timer = self.scope.background_requests[rid].timeout
        self.result([frames[0]["uuid"]])
        self.assertTrue(timer.finished.is_set())
        successor = RT.TurnLogScope(self.rt.main_log_path, self.scope.end_line + 1)
        self.rt._current_scope = successor
        self._event("control_response", response=dict(request_id=rid, subtype="success",
                                                      response={"backgrounded": True}))
        timer.function(*timer.args)
        self.assertFalse(self._background_log())

    def test_background_timeout_loses_race_at_log_append(self):
        self._call()
        frames = self._fake_controls(cmd=None)
        self.rt.steer("plan")
        timer = self.scope.background_requests[frames[1]["request_id"]].timeout
        append = self.rt._append_main_log_line

        def end_turn_before_append(line, **kwargs):
            if "[steer-bg]" in line:
                # The request matched before the log write. Even the same
                # send scope may have crossed a CLI turn boundary meanwhile.
                self.result(["original"])
                self.assertIsNone(self.scope.result_snapshot)
            append(line, **kwargs)

        with patch.object(self.rt, "_append_main_log_line", side_effect=end_turn_before_append):
            timer.function(*timer.args)
        self.assertTrue(self.scope.earlier_responses)
        self.assertFalse(self._background_log())

    def test_background_retired_reader_cannot_confirm(self):
        self._call()
        frames = self._fake_controls(cmd=None)
        self.rt.steer("plan")
        self.rt._reader_gen += 1
        self._event("control_response", response=dict(request_id=frames[1]["request_id"], subtype="success",
                                                      response={"backgrounded": True}))
        self.assertFalse(self._background_log())
        self.assertIn("cmd", self.scope.foreground)

    def test_background_threshold_bound_and_oversized_saved_default(self):
        self.addCleanup(tool(S.pair_settings_reset))
        tool(S.pair_settings_set)(steer_background_after_seconds=3600)
        for value in (3601, 10**330):
            with self.assertRaises(PairError):
                tool(S.pair_settings_set)(steer_background_after_seconds=value)
        RT.settings.defaults_path().write_text(json.dumps({
            "steer_background_after_seconds": 10**330, "manager_messages": False,
        }), encoding="utf-8")
        self.assertIs(RT.settings.load_defaults().manager_messages, False)
        self._call(age=0)
        self.rt.steer("plan")
        call = self.scope.foreground["cmd"]
        self.assertEqual(call.due, call.started + 3600)
        self.result([self.frame()["uuid"]])
        self.assertFalse(self.scope.pending_steers)
        self.assertIsNotNone(self.scope.result_snapshot)

    def test_background_disabled_or_send_queued(self):
        self._call()
        with ExitStack() as stack:
            self._queue_fakes(stack)
            tool(S.pair_send_async)(self.spec.name, "queued", steer=False)
            self.assertEqual(self.rt.proc.stdin.getvalue(), b"")
        with self.assertRaises(PairError):
            tool(S.pair_settings_set)(steer_background_after_seconds=-1)
        self.addCleanup(tool(S.pair_settings_reset))
        tool(S.pair_settings_set)(steer_background_after_seconds=0)
        self.assertIn("steer_background_after_seconds = 0", tool(S.pair_settings_get)())
        tool(S.pair_send_async)(self.spec.name, "ordinary")
        self.assertEqual(len(self.rt.proc.stdin.getvalue().splitlines()), 1)
        self.assertIsNone(self.scope.foreground["cmd"].timer)

    def result(self, ids=(), cost=1.0, **kwargs):
        ev = dict(type="result", subtype="success", result="final", duration_ms=100,
                  total_cost_usd=cost, user_message_uuids=list(ids), **kwargs)
        raw = json.dumps(ev)
        if self.rt._on_event_for_log(raw) is not False:
            self.rt._stdout_q.put(raw)
        return ev

    def test_tool_reuses_task_and_activity_window(self):
        with patch.object(AT, "start_task", side_effect=AssertionError("Must not start a second task")):
            reply = tool(S.pair_send_async)(self.spec.name, "new direction", steer=True)
        self.assertIn("Async task: existing-task", reply)
        # v0.24: the Pairs pane tells a steered reply from a queued one by
        # this phrase (and the task by the "Async task:" line): rewording it
        # breaks the pane, so it is pinned here.
        self.assertIn("Follow-up written to the running Claude turn", reply)
        self.assertIn("continuing the existing task", reply)
        self.assertIn("pair_poll('existing-task'", reply)
        self.assertEqual(self.frame()["message"]["content"], "new direction")
        self.assertEqual(self.scope.pending_steers, {self.frame()["uuid"]})
        st = self.rt._activity._state
        self.assertEqual(st["turn"]["task_id"], "existing-task")
        self.assertEqual(st["turn"]["steer_count"], 1)
        self.assertEqual(st["window_task_id"], "existing-task")
        self.assertEqual(st["window_turns"], [])
        self.result([self.frame()["uuid"]])
        self.assertIsNone(st["turn"])
        self.assertEqual(st["window_turns"][0]["steer_count"], 1)

    def test_late_steer_holds_original_result_and_aggregates_cost(self):
        self.rt.steer("follow-up")
        mid = self.frame()["uuid"]
        self.result(["original"], permission_denials=[{"tool_name": "one"}])
        self.assertTrue(self.rt._stdout_q.empty())
        self.assertIsNone(self.scope.result_snapshot)
        self.assertIsNotNone(self.rt._activity._state["turn"])
        self.result([mid], cost=1.5, permission_denials=[{"tool_name": "two"}])
        self.assertEqual(self.rt._stdout_q.qsize(), 1)
        self.assertEqual(self.scope.result_snapshot["turn_cost_usd"], 1.5)
        self.assertEqual(self.scope.result_snapshot["duration_ms"], 200)
        self.assertEqual(len(self.scope.result_snapshot["permission_denials"]), 2)
        self.assertEqual(len(self.rt._activity._state["window_turns"]), 1)

    def test_steer_handle_arms_existing_auto_watch_protocol(self):
        self.scope.task_id = str(uuid.uuid4())
        reply = tool(S.pair_send_async)(self.spec.name, "follow-up", steer=True)
        payload = {"hook_event_name": "PostToolUse", "session_id": "manager",
                   "tool_name": "mcp__pair__pair_send_async",
                   "tool_input": {"name": self.spec.name, "message": "follow-up", "steer": True},
                   "tool_response": reply}
        with patch.dict(os.environ, {"CLAUDE_SQUARED_PAIR": ""}):
            self.assertEqual(H._target(payload, R.pairs_dir()), ("manager", self.spec.name))

    def test_multiple_steers_wait_for_all_consumed_ids(self):
        self.rt.steer("first")
        first = self.frame()["uuid"]
        self.rt.steer("second")
        second = self.frame()["uuid"]
        self.result([first])
        self.assertEqual(self.scope.pending_steers, {second})
        self.assertIsNone(self.scope.result_snapshot)
        self.result([second], cost=2.0)
        self.assertFalse(self.scope.pending_steers)
        self.assertIsNotNone(self.scope.result_snapshot)

    def test_result_before_stdin_flush_does_not_release_scope(self):
        original = self.rt.proc.stdin
        rt = self.rt
        class RacingPipe:
            def write(inner, data):
                self.result(["original"])
                self.assertIsNone(self.scope.result_snapshot)
                return original.write(data)
            def flush(inner):
                return original.flush()
        rt.proc.stdin = RacingPipe()
        task, _ = rt.steer("racing input")
        self.assertEqual(task, "existing-task")
        self.assertEqual(len(self.scope.pending_steers), 1)

    def test_finished_stopping_unstarted_and_capped_turns_do_not_write(self):
        for field, value in (("result_snapshot", {}), ("interrupt_sent", True),
                             ("input_sent", False), ("steer_count", 63)):
            before = getattr(self.scope, field)
            setattr(self.scope, field, value)
            with self.subTest(field=field):
                self.assertIsNone(self.rt.steer("don't inject")[0])
                self.assertEqual(self.rt.proc.stdin.getvalue(), b"")
            setattr(self.scope, field, before)

    def test_subagent_correlation_does_not_enable_support(self):
        self.rt._steer_supported = False
        ev = {"type": "assistant", "parent_tool_use_id": "child", "user_message_uuids": ["id"]}
        self.rt._on_event_for_log(json.dumps(ev))
        self.assertFalse(self.rt._steer_supported)
        ev["parent_tool_use_id"] = None
        self.rt._on_event_for_log(json.dumps(ev))
        self.assertTrue(self.rt._steer_supported)

    def test_fallbacks_are_explicit_and_start_one_queued_task(self):
        for mode in ("codex", "foreign", "old-cli", "idle", "self-woken"):
            with self.subTest(mode=mode), ExitStack() as stack:
                if mode == "codex":
                    stack.enter_context(patch.object(S.reg_mod, "get_pair", return_value=self.spec.model_copy(
                        update={"backend": "codex", "model": "gpt-6-sol"})))
                elif mode == "foreign":
                    stack.enter_context(patch.object(S.runtime_mod, "registry", return_value=SimpleNamespace(get_or_none=lambda name: None)))
                elif mode == "old-cli":
                    stack.enter_context(patch.object(self.rt, "_steer_supported", False))
                else:
                    stack.enter_context(patch.object(self.rt, "_current_scope", None))
                    if mode == "self-woken":
                        stack.enter_context(patch.object(self.rt, "_implicit_scope", self.scope))
                stack.enter_context(patch.object(S, "_build_send_runner", return_value=Mock()))
                start = stack.enter_context(patch.object(AT, "start_task", return_value=SimpleNamespace(task_id="queued-task")))
                reply = tool(S.pair_send_async)(self.spec.name, "follow-up", steer=True)
                # v0.24: the Pairs pane parses this phrase and the
                # "Async task:" line; rewording either breaks the pane.
                self.assertRegex(reply, r"Not steered: [^\n]+\. Instead it was queued as a normal send")
                self.assertRegex(reply, r"(?m)^Async task: queued-task$")
                self.assertTrue(start.call_args.kwargs["queued"])
                self.assertEqual(self.rt.proc.stdin.getvalue(), b"")

    # ---- steer=None, the default since 0.26.0 ----

    # The Pairs pane's matcher for a queued reply (it passes steer=True, but
    # the default must produce the same shape when it says why).
    NOT_STEERED = r"Not steered: [^\n]+\. Instead it was queued as a normal send"

    def _busy(self):
        """A running task for the pair on disk: what makes the default say why it queued."""
        task = AT.register_external_task(self.spec.name, "running send")
        self.addCleanup(AT.finalize_external_task, task, status="stopped")
        return task

    def _queue_fakes(self, stack):
        build = stack.enter_context(patch.object(S, "_build_send_runner", return_value=Mock()))
        start = stack.enter_context(patch.object(AT, "start_task", return_value=SimpleNamespace(task_id="queued-task")))
        return build, start

    def test_default_send_joins_a_running_turn(self):
        with patch.object(AT, "start_task", side_effect=AssertionError("Must not start a second task")), \
                patch.object(S, "_build_send_runner", side_effect=AssertionError("A follow-up builds no runner")):
            reply = tool(S.pair_send_async)(self.spec.name, "new direction")
        self.assertIn("Follow-up written to the running Claude turn", reply)
        self.assertRegex(reply, r"(?m)^Async task: existing-task$")
        self.assertNotIn("Not steered", reply)
        self.assertEqual(self.frame()["message"]["content"], "new direction")

    def test_steer_false_queues_behind_a_running_turn(self):
        self._busy()
        with ExitStack() as stack:
            build, start = self._queue_fakes(stack)
            reply = tool(S.pair_send_async)(self.spec.name, "after this turn", steer=False)
        self.assertEqual(self.rt.proc.stdin.getvalue(), b"")
        self.assertNotIn("Not steered", reply)
        self.assertRegex(reply, r"(?m)^Async task: queued-task$")
        start.assert_called_once()
        self.assertTrue(build.call_args.kwargs["manager_note"])

    def test_default_with_overrides_or_timeout_queues_without_error(self):
        self._busy()
        for name, value in (("override_model", "haiku"), ("override_effort", "low"),
                            ("override_permission_mode", "auto"), ("hard_timeout_seconds", 30)):
            with self.subTest(name=name), ExitStack() as stack:
                build, start = self._queue_fakes(stack)
                reply = tool(S.pair_send_async)(self.spec.name, "follow-up", **{name: value})
                self.assertRegex(reply, self.NOT_STEERED)
                self.assertIn("per-call overrides or hard_timeout_seconds", reply)
                self.assertRegex(reply, r"(?m)^Async task: queued-task$")
                start.assert_called_once()
                self.assertTrue(build.call_args.kwargs["manager_note"])
        self.assertEqual(self.rt.proc.stdin.getvalue(), b"")
        self.assertFalse(self.scope.pending_steers)

    def test_default_fallbacks_queue_and_say_why_only_when_busy(self):
        for busy in (True, False):
            for mode in ("codex", "foreign", "old-cli", "self-woken", "idle", "capped", "dead"):
                with self.subTest(mode=mode, busy=busy), ExitStack() as stack:
                    if busy:
                        task = AT.register_external_task(self.spec.name, "running send")
                        stack.callback(AT.finalize_external_task, task, status="stopped")
                    if mode == "codex":
                        stack.enter_context(patch.object(S.reg_mod, "get_pair", return_value=self.spec.model_copy(
                            update={"backend": "codex", "model": "gpt-6-sol"})))
                    elif mode == "foreign":
                        stack.enter_context(patch.object(S.runtime_mod, "registry",
                                                         return_value=SimpleNamespace(get_or_none=lambda name: None)))
                    elif mode == "old-cli":
                        stack.enter_context(patch.object(self.rt, "_steer_supported", False))
                    elif mode == "capped":
                        stack.enter_context(patch.object(self.scope, "steer_count", 63))
                    elif mode == "dead":
                        stack.enter_context(patch.object(self.rt, "proc", SimpleNamespace(
                            stdin=self.rt.proc.stdin, poll=lambda: 1)))
                    else:
                        stack.enter_context(patch.object(self.rt, "_current_scope", None))
                        if mode == "self-woken":
                            stack.enter_context(patch.object(self.rt, "_implicit_scope", self.scope))
                    build, start = self._queue_fakes(stack)
                    reply = tool(S.pair_send_async)(self.spec.name, "follow-up")
                    if busy:
                        self.assertRegex(reply, self.NOT_STEERED)
                    else:
                        self.assertNotIn("Not steered", reply)
                    self.assertRegex(reply, r"(?m)^Async task: queued-task$")
                    self.assertTrue(start.call_args.kwargs["queued"])
                    self.assertTrue(build.call_args.kwargs["manager_note"])
                    self.assertEqual(self.rt.proc.stdin.getvalue(), b"")

    def test_default_empty_message_queues(self):
        self._busy()
        with ExitStack() as stack:
            _, start = self._queue_fakes(stack)
            reply = tool(S.pair_send_async)(self.spec.name, " \n")
        self.assertIn("Not steered: the message is empty. Instead it was queued as a normal send", reply)
        start.assert_called_once()
        self.assertFalse(self.scope.pending_steers)
        self.assertEqual(self.rt.proc.stdin.getvalue(), b"")

    def _retire_before_write(self):
        """The runtime retires as the steer frame is being built."""
        frame = self.rt._user_frame

        def retire(*args):
            self.rt._reader_gen += 1
            self.rt.proc = None
            return frame(*args)
        return patch.object(self.rt, "_user_frame", side_effect=retire)

    def test_default_queues_when_the_turn_ends_before_delivery(self):
        self._busy()
        pipe = self.rt.proc.stdin
        with ExitStack() as stack:
            stack.enter_context(self._retire_before_write())
            _, start = self._queue_fakes(stack)
            reply = tool(S.pair_send_async)(self.spec.name, "follow-up")
        self.assertIn("Not steered: the running turn ended before the follow-up was delivered. "
                      "Instead it was queued as a normal send", reply)
        start.assert_called_once()
        self.assertEqual(pipe.getvalue(), b"")
        self.assertFalse(self.scope.pending_steers)

    def test_strict_steer_still_raises_when_the_turn_ends_before_delivery(self):
        with self._retire_before_write(), \
                patch.object(AT, "start_task", side_effect=AssertionError("No automatic resend")), \
                self.assertRaises(RT.SteerNotDelivered):
            tool(S.pair_send_async)(self.spec.name, "follow-up", steer=True)

    def test_default_never_queues_an_uncertain_delivery(self):
        def retire():
            self.rt._reader_gen += 1
        cases = (("write fails", lambda: Mock(write=Mock(side_effect=BrokenPipeError("closed")))),
                 ("retired after write", lambda: Mock(flush=Mock(side_effect=retire), closed=False)))
        for label, pipe in cases:
            with self.subTest(label), patch.object(self.rt.proc, "stdin", pipe()), \
                    patch.object(self.scope, "steer_error", None), \
                    patch.object(AT, "start_task", side_effect=AssertionError("Never queue a maybe-delivered steer")), \
                    self.assertRaises(CLIError) as caught:
                tool(S.pair_send_async)(self.spec.name, "follow-up")
            self.assertNotIsInstance(caught.exception, RT.SteerNotDelivered)
            self.assertIn("uncertain", str(caught.exception))

    def test_strict_steer_refuses_paths(self):
        for paths in ({"cwd": str(Path(HOME.name) / "elsewhere")}, {"extra_dirs": []}):
            with self.subTest(paths=paths), \
                    patch.object(AT, "start_task", side_effect=AssertionError("Refused, not queued")), \
                    self.assertRaisesRegex(PairError, "steer=True"):
                tool(S.pair_send_async)(self.spec.name, "follow-up", steer=True, **paths)
        self.assertEqual(self.rt.proc.stdin.getvalue(), b"")

    def _plant_jsonl(self, rows):
        path = self.rt._jsonl_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        self.rt._mark_jsonl_seen()
        return path

    def _append(self, path, text):
        time.sleep(0.05)  # past the mtime epsilon on every filesystem we test on
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)

    def test_bookkeeping_rows_between_turns_are_not_a_foreign_write(self):
        # CLI 2.1.322 appends `tools-used` while background sub-agents run;
        # respawning on it killed that work (two real losses, 2026-11-10).
        path = self._plant_jsonl([{"type": "user", "message": {"content": "hi"}}])
        self._append(path, json.dumps({"type": "tools-used", "tools": ["Bash", "Read"]}) + "\n"
                     + json.dumps({"type": "tools-used", "tools": ["Bash", "Read", "Edit"]}) + "\n")
        self.assertFalse(self.rt.is_stale())
        self.assertEqual(self.rt._last_seen_jsonl_size, path.stat().st_size)  # watermark advanced
        self.assertFalse(self.rt.is_stale())

    def test_cli_2_1_332_rows_between_turns_are_not_a_foreign_write(self):
        # A real pair, 2026-11-28: between two turns its background coder's
        # API responses appended these exact shapes (ids shortened), and the
        # v0.23.1 type list respawned the runtime, killing two sub-agents.
        sid = self.spec.session_id
        appended = [
            {"type": "data-flow-records", "v": 1, "sessionId": sid,
             "records": [{"response_id": "msg_b", "listed": ["msg_a"]}]},
            {"type": "data-flow-records", "v": 1, "sessionId": sid, "snapshot": True,
             "records": [{"tool_name": "ModLoaded", "event_id": "event_1", "plugin_id": "unknown"}]},
            {"type": "tools-used", "tools": ["Bash", "Read", "SendMessage"], "sessionId": sid},
            {"type": "derived-from", "v": 1, "sessionId": sid,
             "sessions": [{"type": "claude_code_session", "id": "other", "via": "subprocess"}]},
            {"type": "data-flow-incomplete", "v": 1, "sessionId": sid, "codes": [17]},
        ]
        path = self._plant_jsonl([{"type": "user", "uuid": "u1", "message": {"content": "hi"}}])
        self._append(path, "".join(json.dumps(r) + "\n" for r in appended))
        self.assertFalse(self.rt.is_stale())
        self.assertEqual(self.rt._last_seen_jsonl_size, path.stat().st_size)

    def test_subagent_notifications_routed_through_the_queue_are_not_a_turn(self):
        # A real pair, 2026-12-03 (CLI 2.1.332): a sub-agent's background
        # command finished; the CLI enqueued its notification in the parent's
        # queue and removed it again, with no turn. v0.23.4 called that a turn
        # and respawned the runtime over two background agents.
        sid = self.spec.session_id
        note = "<task-notification>\n<task-id>bp4je13h8</task-id>\n<status>stopped</status>"
        appended = [
            {"type": "data-flow-records", "v": 1, "sessionId": sid,
             "records": [{"response_id": "msg_b", "listed": ["msg_a"]}]},
            {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-12-03T14:08:40.855Z",
             "sessionId": sid, "content": note},
            {"type": "queue-operation", "operation": "remove", "timestamp": "2026-12-03T14:08:44.320Z",
             "sessionId": sid, "content": note},
            {"type": "tools-used", "tools": ["Read", "Bash"], "sessionId": sid},
        ]
        path = self._plant_jsonl([{"type": "user", "uuid": "u1", "message": {"content": "hi"}}])
        self._append(path, "".join(json.dumps(r) + "\n" for r in appended))
        self.assertFalse(self.rt.appended_conversation())  # before is_stale moves the watermark
        self.assertFalse(self.rt.is_stale())

    def test_subagent_background_tasks_protect_but_never_wake(self):
        # 2026-12-03: a sub-agent's background command ended, the runtime
        # noted a wake for the pair, but the CLI tells the sub-agent: no wake
        # came and a send waited out the bound. The commands must still count
        # as pending work (a respawn kills them), also while their agent
        # "completes" waiting on them ("has not reported yet", seen in 12
        # pairs' logs) and is resumed when they end.
        self.rt._current_scope = None
        self.rt._result_seq = 1
        feed = lambda ev: self.rt._on_event_for_log(json.dumps(ev))
        pending = lambda: sorted(t["task_id"] for t in self.rt.pending_background_tasks())
        agent_started = {"type": "system", "subtype": "task_started", "task_id": "aagent",
                         "tool_use_id": "toolu_agent", "description": "coder", "task_type": "local_agent",
                         "is_backgrounded": True}
        feed(agent_started)
        feed({"type": "system", "subtype": "task_started", "task_id": "bchild", "owned_by_subagent": True,
              "parent_task_id": "aagent", "tool_use_id": "toolu_child", "description": "near run",
              "task_type": "local_bash", "is_backgrounded": True})
        feed({"type": "system", "subtype": "task_started", "task_id": "bfg", "owned_by_subagent": True,
              "parent_task_id": "aagent", "tool_use_id": "toolu_fg", "description": "long test",
              "task_type": "local_bash", "is_backgrounded": False})
        feed({"type": "system", "subtype": "task_updated", "task_id": "bfg", "patch": {"is_backgrounded": True}})
        self.assertEqual(pending(), ["aagent", "bchild", "bfg"])
        # The agent "completes" while it waits on its own work; its terminal
        # task_updated may come before or after the notification.
        waiting = {"type": "system", "subtype": "task_notification", "task_id": "aagent", "status": "completed",
                   "summary": "This agent has not reported yet: it is waiting on its own background work and "
                              "will deliver its report through SubagentHandback when that finishes."}
        updated = {"type": "system", "subtype": "task_updated", "task_id": "aagent", "patch": {"status": "completed"}}
        for first, second in ((updated, waiting), (waiting, updated)):
            feed(first)
            feed(second)
            self.assertEqual(pending(), ["aagent", "bchild", "bfg"])
            self.assertIsNone(self.rt._wake_at)
        # Its commands end: no wake for the pair, nothing pending wrongly.
        for tid in ("bchild", "bfg"):
            feed({"type": "system", "subtype": "task_notification", "task_id": tid, "status": "completed"})
        self.assertIsNone(self.rt._wake_at)
        self.assertEqual(pending(), ["aagent"])
        self.assertEqual(self.rt._stale_notices, [])
        self.assertEqual(self.rt.live_background_work(), ["local_agent aagent"])
        # Resumed, then really done: that wakes the pair.
        feed(agent_started)
        feed({"type": "system", "subtype": "task_notification", "task_id": "aagent", "status": "completed",
              "summary": "This agent's report was delivered to you as a message"})
        self.assertEqual(pending(), [])
        self.assertIsNotNone(self.rt._wake_at)

    def test_a_waiting_agent_never_withdraws_a_real_wake(self):
        self.rt._current_scope = None
        self.rt._result_seq = 1
        feed = lambda ev: self.rt._on_event_for_log(json.dumps(ev))
        for tid, kind in (("aagent", "local_agent"), ("bown", "local_bash")):
            feed({"type": "system", "subtype": "task_started", "task_id": tid, "tool_use_id": "toolu_" + tid,
                  "description": tid, "task_type": kind, "is_backgrounded": True})
        feed({"type": "system", "subtype": "task_notification", "task_id": "bown", "status": "completed"})
        self.assertIsNotNone(self.rt._wake_at)  # the pair's own command: a real wake
        feed({"type": "system", "subtype": "task_notification", "task_id": "aagent", "status": "completed",
              "summary": "This agent has not reported yet: it is waiting on its own background work."})
        self.assertIsNotNone(self.rt._wake_at)
        self.assertEqual([t["task_id"] for t in self.rt.pending_background_tasks()], ["aagent"])

    def test_activity_sets_no_wake_for_a_task_that_does_not_wake(self):
        w = A.writer("nowake-" + uuid.uuid4().hex[:6], "claude")
        for tid, wakes in (("bsub", False), ("aown", True)):
            w.background_started(tid, "local_bash", "x")
            w.background_finished(tid, "completed", wakes=wakes)
            self.assertEqual(bool(w._state.get("wake_pending")), wakes, tid)

    def test_a_subagents_background_launch_is_labelled_and_not_the_turns(self):
        launch = {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_use", "id": "toolu_agent2", "name": "Agent",
             "input": {"description": "coder", "subagent_type": "general-purpose", "run_in_background": True}}]}}
        self.rt._on_event_for_log(json.dumps(launch))
        result = {"type": "user", "parent_tool_use_id": "toolu_agent2", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_bash", "content":
             "Command running in background with ID: bq13albnc. Output is being written to: x"}]}}
        self.rt._on_event_for_log(json.dumps(result))
        n = self.rt._subagent_numbers["toolu_agent2"]
        line = next(l for l in self.rt.main_log_path.read_text(encoding="utf-8").splitlines()
                    if "[background launch: bash]" in l)
        self.assertIn(f"[sub-agent #{n}]", line)
        self.assertNotIn("the pair will wake itself", line)
        self.assertEqual(self.scope.background_launches, [])

    def _adapter_send_after(self, appended_row, *, background=None, stale_bg=False):
        """Run ClaudeAdapter.send's warm path up to the runtime's send, with
        the session file changed by ``appended_row`` since the watermark."""
        path = self._plant_jsonl([{"type": "user", "uuid": "u1", "message": {"content": "hi"}}])
        rows = appended_row if isinstance(appended_row, list) else [appended_row]
        self._append(path, "".join(json.dumps(row) + "\n" for row in rows))
        self.rt._current_scope = None
        if background:
            self.rt._bg_tasks[background] = {"kind": "local_agent", "description": "coder",
                                              **({"stale": True} if stale_bg else {})}
        fresh = SimpleNamespace(send=Mock(return_value={}))
        self.rt.send = Mock(return_value={})
        reg = Mock()
        reg.get_or_start.side_effect = [self.rt, fresh]
        adapter = ClaudeAdapter()
        with patch.object(RT, "registry", return_value=reg), \
                patch.object(adapter, "session_exists", return_value=True), \
                patch.object(adapter, "_build_send_result", side_effect=lambda spec, r: r):
            adapter.send(self.spec, "next")
        return reg, fresh

    def test_stale_check_keeps_live_background_work_when_no_turn_was_written(self):
        # A row is_stale doesn't absorb (a turn-only type with no chain
        # fields) but no conversation row: nobody wrote a turn, and a restart
        # would kill the background coder.
        unknown = {"type": "api-request", "id": "r1"}
        reg, fresh = self._adapter_send_after(unknown, background="a" * 17)
        reg.evict.assert_not_called()
        self.rt.send.assert_called_once()
        fresh.send.assert_not_called()
        self.assertIn("SESSION FILE CHANGED WHILE BACKGROUND WORK RUNS (local_agent aaaaaaaaaaaa)",
                      self.rt.main_log_path.read_text(encoding="utf-8"))

    def test_another_turn_respawns_even_over_live_background_work(self):
        # Review of 0.23.4: an override send from this same MCP process runs a
        # one-shot --resume that writes a real turn while the warm runtime's
        # coder is out (no cross-process guard covers it). Keeping the runtime
        # would fork the history; losing the background work is the lesser harm.
        turn = {"type": "user", "uuid": "u9", "parentUuid": "u1", "message": {"content": "x"}}
        unknown = {"type": "api-request", "id": "r1"}
        for label, kwargs in {
                "turn, live background": dict(appended_row=turn, background="a" * 17),
                "turn, no background": dict(appended_row=turn),
                "unknown row, no background": dict(appended_row=unknown),
                # past 24 h, foreign sends may go ahead: not proof
                "unknown row, only 24 h-stale background": dict(
                    appended_row=unknown, background="b" * 17, stale_bg=True),
        }.items():
            with self.subTest(label=label):
                self.rt._bg_tasks.clear()
                reg, fresh = self._adapter_send_after(**kwargs)
                reg.evict.assert_called_once()
                fresh.send.assert_called_once()
                self.rt.send.assert_not_called()

    # CLI 2.1.339's idle session-detail block, shapes from two real pairs'
    # transcripts (2026-12-10; values synthetic). Three pairs lost background
    # work to it because ``last-prompt`` (with ``leafUuid``) counted as a turn.
    @staticmethod
    def _idle_detail_block():
        sid = "s-1"
        flow = {"type": "data-flow-records", "v": 1, "sessionId": sid, "records": []}
        route = {"type": "api-request-route", "provider": "p", "credential": "c", "sessionId": sid}
        return [flow, flow,
                {"type": "last-prompt", "lastPrompt": "do the thing", "leafUuid": "u0", "sessionId": sid},
                {"type": "mode", "mode": "normal", "sessionId": sid},
                {"type": "session-owner", "accountUuid": "a-1", "organizationUuid": "o-1",
                 "via": "login", "sessionId": sid},
                {"type": "atis-latch", "atis": "", "sessionId": sid},
                route, flow,
                {"type": "tools-used", "tools": ["Bash"], "sessionId": sid},
                {"type": "derived-from", "v": 1, "sessions": [], "sessionId": sid},
                route,
                {"type": "data-flow-incomplete", "v": 1, "codes": [], "sessionId": sid}]

    def test_cli_2_1_339_idle_session_detail_block_is_not_a_foreign_write(self):
        path = self._plant_jsonl([{"type": "user", "uuid": "u1", "message": {"content": "hi"}}])
        self._append(path, "".join(json.dumps(row) + "\n" for row in self._idle_detail_block()))
        self.assertFalse(self.rt.appended_conversation())
        self.assertFalse(self.rt.is_stale())
        self.assertEqual(self.rt._last_seen_jsonl_size, path.stat().st_size)  # watermark advanced

    def test_cli_2_1_339_block_keeps_the_runtime_over_background_work(self):
        reg, fresh = self._adapter_send_after(self._idle_detail_block(), background="c" * 17)
        reg.evict.assert_not_called()
        self.rt.send.assert_called_once()
        fresh.send.assert_not_called()

    def test_a_turn_in_or_after_the_block_still_respawns(self):
        turn = {"type": "user", "uuid": "u9", "parentUuid": "u1", "message": {"content": "x"}}
        block = self._idle_detail_block()
        for label, rows in {"turn after block": block + [turn],
                            "turn inside block": block[:3] + [turn] + block[3:]}.items():
            with self.subTest(label=label):
                self.rt._bg_tasks.clear()
                reg, fresh = self._adapter_send_after(rows, background="d" * 17)
                reg.evict.assert_called_once()
                fresh.send.assert_called_once()
                self.rt.send.assert_not_called()

    def test_last_prompt_shapes(self):
        # Every shape among 118,788 local rows (2026-12-11); none has ``rewound``.
        for row in ({"type": "last-prompt", "lastPrompt": "x", "leafUuid": "u1", "sessionId": "s"},
                    {"type": "last-prompt", "lastPrompt": "x", "sessionId": "s"},
                    {"type": "last-prompt", "leafUuid": "u1", "sessionId": "s"}):
            with self.subTest(keys=sorted(row)):
                self.assertTrue(RT.is_bookkeeping_row(row))
                self.assertFalse(RT.is_conversation_row(row))
        for field, value in (("uuid", "u2"), ("parentUuid", "u1"), ("message", {"content": "x"})):
            row = {"type": "last-prompt", "leafUuid": "u1", "sessionId": "s", field: value}
            with self.subTest(field=field):
                self.assertFalse(RT.is_bookkeeping_row(row))
                self.assertTrue(RT.is_conversation_row(row))
        # A summary is still a turn row by its type.
        summary = {"type": "summary", "summary": "x", "leafUuid": "u1"}
        self.assertFalse(RT.is_bookkeeping_row(summary))
        self.assertTrue(RT.is_conversation_row(summary))

    def test_live_background_work_counts_a_live_wake_only(self):
        self.rt._current_scope = None
        self.assertEqual(self.rt.live_background_work(), [])
        self.rt._wake_at = time.monotonic()
        self.assertEqual(self.rt.live_background_work(), ["wake-up"])
        self.rt._wake_at = time.monotonic() - A.WAKE_PENDING_SECONDS - 1   # expired: unconfirmed
        self.assertEqual(self.rt.live_background_work(), [])

    def test_conversation_rows_still_mean_another_writer(self):
        cases = {
            "user": json.dumps({"type": "user", "message": {"content": "x"}}) + "\n",
            "mixed": json.dumps({"type": "tools-used", "tools": []}) + "\n"
                     + json.dumps({"type": "queue-operation", "operation": "enqueue"}) + "\n"
                     + json.dumps({"type": "user", "uuid": "u5", "message": {"content": "x"}}) + "\n",
            # A new row type that carries the history chain is conversation.
            "unknown-type-with-chain": json.dumps({"type": "brand-new-row", "uuid": "u2",
                                                   "parentUuid": "u1"}) + "\n",
            "unknown-type-with-message": json.dumps({"type": "brand-new-row",
                                                     "message": {"content": "x"}}) + "\n",
            # Rows a turn writes without chain fields (CLI 2.1.332).
            "api-request": json.dumps({"type": "api-request", "id": "r1"}) + "\n",
            "untyped": json.dumps({"records": []}) + "\n",
            "partial": '{"type": "tools-used", "too',
            "not-json": "garbage\n",
            # A last-prompt is bookkeeping (v0.25.1) only while it carries
            # no chain field or message.
            "last-prompt-with-chain": json.dumps({"type": "last-prompt", "leafUuid": "u1",
                                                  "uuid": "u2", "parentUuid": "u1"}) + "\n",
        }
        for label, text in cases.items():
            with self.subTest(label=label):
                path = self._plant_jsonl([{"type": "user", "message": {"content": "hi"}}])
                self._append(path, text)
                self.assertTrue(self.rt.is_stale())

    def test_rows_written_after_the_inspected_snapshot_are_not_absorbed(self):
        path = self._plant_jsonl([{"type": "user", "message": {"content": "hi"}}])
        self._append(path, json.dumps({"type": "tools-used", "tools": ["Read"]}) + "\n")
        real = self.rt._appended_only_bookkeeping

        def foreign_write_in_the_gap(end):
            with open(path, "a", encoding="utf-8") as f:  # lands after is_stale's stat
                f.write(json.dumps({"type": "user", "message": {"content": "foreign"}}) + "\n")
            return real(end)

        with patch.object(self.rt, "_appended_only_bookkeeping", foreign_write_in_the_gap):
            self.assertFalse(self.rt.is_stale())  # the inspected part was bookkeeping
        self.assertTrue(self.rt.is_stale())  # the foreign row is seen next time

    def test_shrunk_or_unmeasured_file_is_stale(self):
        path = self._plant_jsonl([{"type": "user"}, {"type": "assistant"}])
        time.sleep(0.05)
        path.write_text(json.dumps({"type": "tools-used"}) + "\n", encoding="utf-8")
        self.assertTrue(self.rt.is_stale())
        path = self._plant_jsonl([{"type": "user"}])
        self.rt._last_seen_jsonl_size = None  # a watermark recorded without a size
        self._append(path, json.dumps({"type": "tools-used"}) + "\n")
        self.assertTrue(self.rt.is_stale())

    def test_subagent_events_are_labelled_in_main_log(self):
        launch = {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_use", "id": "toolu_agent", "name": "Agent",
             "input": {"description": "reader", "subagent_type": "general-purpose",
                       "run_in_background": True}}]}}
        self.rt._on_event_for_log(json.dumps(launch))
        launched = {"type": "user", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_agent",
             "content": "Async agent launched successfully.\nagentId: a1"}]}}
        self.rt._on_event_for_log(json.dumps(launched))
        child = {"type": "assistant", "parent_tool_use_id": "toolu_agent", "message": {"content": [
            {"type": "tool_use", "id": "toolu_child", "name": "Read", "input": {"file_path": "x"}}]}}
        self.rt._on_event_for_log(json.dumps(child))
        own = {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "text", "text": "own words"}]}}
        self.rt._on_event_for_log(json.dumps(own))
        lines = self.rt.main_log_path.read_text(encoding="utf-8").splitlines()
        child_line = next(l for l in lines if "Read(" in l)
        own_line = next(l for l in lines if "own words" in l)
        n = self.rt._subagent_numbers["toolu_agent"]
        self.assertRegex(child_line, rf"^\[\d\d:\d\d:\d\d\] \[sub-agent #{n}\] \[T-\d+\] \[tool_use\]")
        self.assertNotIn("sub-agent", own_line)

    def test_subagent_task_lifecycle_lines_are_labelled(self):
        # v0.23.2: a sub-agent's own task events carry owned_by_subagent and
        # parent_task_id (no parent_tool_use_id) — shapes from a CLI 2.1.322 probe.
        launch = {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_use", "id": "toolu_agent", "name": "Agent",
             "input": {"description": "reader", "subagent_type": "general-purpose",
                       "run_in_background": True}}]}}
        self.rt._on_event_for_log(json.dumps(launch))
        for ev in ({"type": "system", "subtype": "task_started", "task_id": "a5dfe09d0e1ed4585",
                    "tool_use_id": "toolu_agent", "description": "reader", "task_type": "local_agent",
                    "is_backgrounded": True},
                   {"type": "system", "subtype": "task_started", "task_id": "ba3yw3xt7",
                    "owned_by_subagent": True, "parent_task_id": "a5dfe09d0e1ed4585",
                    "tool_use_id": "toolu_child", "description": "child sleep",
                    "task_type": "local_bash", "is_backgrounded": False},
                   {"type": "system", "subtype": "task_notification", "task_id": "ba3yw3xt7",
                    "status": "completed", "summary": "child done"},
                   {"type": "system", "subtype": "task_started", "task_id": "bown1",
                    "tool_use_id": "toolu_own", "description": "own sleep",
                    "task_type": "local_bash", "is_backgrounded": True}):
            self.rt._on_event_for_log(json.dumps(ev))
        lines = self.rt.main_log_path.read_text(encoding="utf-8").splitlines()
        n = self.rt._subagent_numbers["toolu_agent"]
        line = lambda text: next(l for l in lines if text in l)
        self.assertNotIn("[sub-agent", line("local_agent"))  # the launch itself is the pair's
        self.assertRegex(line("child sleep"), rf"^\[\d\d:\d\d:\d\d\] \[sub-agent #{n}\] \[system:task_started\]")
        self.assertRegex(line("child done"), rf"^\[\d\d:\d\d:\d\d\] \[sub-agent #{n}\] \[system:task_notification\]")
        self.assertNotIn("[sub-agent", line("own sleep"))

    def test_override_and_timeout_rejected_without_delivery(self):
        for name, value in (("override_model", "haiku"), ("override_effort", "low"),
                            ("override_permission_mode", "auto"), ("hard_timeout_seconds", 30)):
            with self.subTest(name=name), self.assertRaises(PairError):
                tool(S.pair_send_async)(self.spec.name, "follow-up", steer=True, **{name: value})
        self.assertEqual(self.rt.proc.stdin.getvalue(), b"")

    def test_empty_steer_is_rejected(self):
        with self.assertRaises(PairError):
            tool(S.pair_send_async)(self.spec.name, " \n", steer=True)
        self.assertFalse(self.scope.pending_steers)

    def test_write_failure_never_requeues_and_is_visible_to_worker(self):
        self.rt.proc.stdin = Mock(write=Mock(side_effect=BrokenPipeError("closed")))
        with patch.object(AT, "start_task", side_effect=AssertionError("No retry")), self.assertRaises(CLIError):
            tool(S.pair_send_async)(self.spec.name, "follow-up", steer=True)
        self.assertEqual(self.scope.steer_error, "closed")

    def test_ended_turn_before_write_is_not_delivered(self):
        pipe = self.rt.proc.stdin
        with self._retire_before_write(), \
                patch.object(AT, "start_task", side_effect=AssertionError("No automatic resend")), \
                self.assertRaises(CLIError) as caught:
            tool(S.pair_send_async)(self.spec.name, "follow-up", steer=True)
        self.assertIn("Turn ended before the follow-up was delivered; send it normally", str(caught.exception))
        self.assertNotIn("pair_stop", str(caught.exception))
        self.assertEqual(pipe.getvalue(), b"")
        self.assertFalse(self.scope.pending_steers)

    def test_retired_runtime_write_failure_reports_undelivered(self):
        def fail(data):
            self.rt._reader_gen += 1
            raise BrokenPipeError("retired")
        self.rt.proc.stdin = Mock(write=Mock(side_effect=fail), closed=False)
        with self.assertRaises(CLIError) as caught:
            self.rt.steer("follow-up")
        self.assertIn("send it normally", str(caught.exception))
        self.assertFalse(self.scope.pending_steers)

    def test_retirement_after_write_is_uncertain_not_success(self):
        def retire():
            self.rt._reader_gen += 1
        self.rt.proc.stdin = Mock(flush=Mock(side_effect=retire), closed=False)
        with self.assertRaises(CLIError) as caught:
            self.rt.steer("follow-up")
        self.assertIn("delivery uncertain", str(caught.exception))
        self.assertNotIn("send it normally", str(caught.exception))

    def _stop_task(self):
        task = AT.register_external_task(self.spec.name, "ordinary send")
        self.scope.task_id = task.task_id
        self.addCleanup(AT.finalize_external_task, task, status="stopped")
        return task

    def _fake_hard_stop(self, **kwargs):
        self.rt.proc = None
        self.rt.last_lost_background = [{"task_id": "background", "kind": "bash"}]
        return "tree-killed"

    def test_pair_stop_reports_worker_hard_stop_and_background_loss(self):
        self._stop_task()
        self.rt.steer("pending")
        def interrupt(data):
            self.assertEqual(json.loads(data)["request"]["subtype"], "interrupt")
            self.result(["original"], is_error=True)
            self.rt._stop_for_steer(self.scope, "unconsumed input")
        self.rt.proc.stdin = Mock(write=Mock(side_effect=interrupt))
        with patch.object(self.rt, "stop", side_effect=self._fake_hard_stop) as stop:
            reply = tool(S.pair_stop)(self.spec.name)
        self.assertIn("hard stop: tree-killed", reply)
        self.assertIn("1 background task(s) lost", reply)
        self.assertNotIn("pair stays alive", reply)
        self.assertNotIn("did not ack", reply)
        stop.assert_called_once()

    def test_pair_stop_reports_discard_completed_before_runtime_inspection(self):
        self._stop_task()
        self.rt.steer("pending")
        def cancel(task_id):
            self.scope.interrupt_sent = True
            self.result(["original"], is_error=True)
            self.rt._stop_for_steer(self.scope, "unconsumed input")
            return True
        with patch.object(self.rt, "stop", side_effect=self._fake_hard_stop), \
                patch.object(AT, "request_task_stop", side_effect=cancel):
            reply = tool(S.pair_stop)(self.spec.name)
        self.assertIn("hard stop: tree-killed", reply)
        self.assertIn("1 background task(s) lost", reply)
        self.assertNotIn("runtime left alive", reply)

    def test_interrupt_reports_pending_hard_stop_without_claiming_completion(self):
        self.rt.steer("pending")
        self.scope.interrupt_sent = True
        self.result(["original"], is_error=True)
        report = self.rt.send_interrupt(wait_for_result_seconds=.01)
        self.assertIn("hard stop in progress", report)
        self.assertNotIn("tree-killed", report)
        self.assertIsNone(self.rt.steer_stop_report({"other-task"}))

    def test_interrupt_with_consumed_steer_preserves_soft_stop(self):
        self.rt.steer("pending")
        mid = self.frame()["uuid"]
        self.rt.proc.stdin = Mock(write=Mock(side_effect=lambda data: self.result([mid], is_error=True)))
        with patch.object(self.rt, "stop", side_effect=AssertionError("No hard stop")):
            self.assertIs(self.rt.send_interrupt(wait_for_result_seconds=.1), True)
        self.assertIsNone(self.rt.steer_stop_report({self.scope.task_id}))

    def test_interrupt_with_unconsumed_steer_requires_discarding_input(self):
        self.rt.steer("pending")
        self.scope.interrupt_sent = True
        self.result(["original"])
        self.assertTrue(self.scope.result_snapshot["steer_abort"])
        self.assertEqual(self.rt._stdout_q.qsize(), 1)

    def test_interrupt_waiting_for_stdin_never_targets_successor(self):
        waiting = threading.Event()
        release = threading.Event()
        class DelayedLock:
            def __enter__(inner):
                waiting.set()
                self.assertTrue(release.wait(3))
            def __exit__(inner, *args):
                pass
        self.rt._input_lock = DelayedLock()
        for interrupt in (self.rt.send_interrupt, self.rt._write_interrupt_nowait):
            waiting.clear()
            release.clear()
            self.rt._current_scope = self.scope
            thread = threading.Thread(target=interrupt)
            thread.start()
            self.assertTrue(waiting.wait(3))
            successor = RT.TurnLogScope(self.rt.main_log_path, 2)
            successor.task_id = "successor"
            self.rt._current_scope = successor
            release.set()
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertFalse(successor.interrupt_sent)
        self.assertEqual(self.rt.proc.stdin.getvalue(), b"")

    def test_real_send_loop_waits_for_steer_result(self):
        self.rt._current_scope = None
        self.rt._activity.turn_closed("existing-task")
        finished = queue.Queue()
        def run():
            try:
                finished.put(self.rt.send("original", timeout_seconds=5, task_id=None))
            except Exception as exc:
                finished.put(exc)
        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.monotonic() + 3
        while not (self.rt._current_scope and self.rt._current_scope.input_sent) and time.monotonic() < deadline:
            time.sleep(.01)
        self.scope = self.rt._current_scope
        self.assertIsNotNone(self.scope)
        self.scope.task_id = "existing-task"
        self.rt.steer("new plan")
        mid = self.frame()["uuid"]
        # v0.25: a send's result must list the send's own frame uuid.
        self.result([self.scope.payload_uuid])
        self.assertTrue(finished.empty())
        self.result([mid], cost=1.25)
        thread.join(3)
        self.assertFalse(thread.is_alive())
        out = finished.get_nowait()
        self.assertIsInstance(out, dict)
        self.assertEqual(out["_turn_cost_usd"], 1.25)
        self.assertEqual(out["duration_ms"], 200)
        self.assertIsNone(self.rt._current_scope)

    # ---- review 2026-12-11 ----

    def _turn_result(self, ids, text, cost=1.0):
        """A result as _build_send_result needs it (usage and model fields)."""
        ev = {"type": "result", "subtype": "success", "is_error": False, "result": text,
              "duration_ms": 100, "total_cost_usd": cost, "user_message_uuids": list(ids),
              "terminal_reason": "completed",
              "usage": {"input_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
              "modelUsage": {"claude-haiku-4-5-20251001": {"contextWindow": 200000}}}
        raw = json.dumps(ev)
        if self.rt._on_event_for_log(raw) is not False:
            self.rt._stdout_q.put(raw)

    def test_a_follow_up_run_as_its_own_turn_keeps_the_first_reply(self):
        # P2: the follow-up reached the pair after it had finished; the CLI
        # ended the original turn and ran the follow-up as a turn of its own.
        # The task's response is the follow-up's; the first reply is kept.
        self.rt._current_scope = None
        self.rt._activity.turn_closed("existing-task")
        task = AT.register_external_task(self.spec.name, "review the branch")
        finished = queue.Queue()

        def run():
            try:
                finished.put(self.rt.send("review the branch", timeout_seconds=5, task_id=task.task_id))
            except Exception as exc:
                finished.put(exc)
        with patch.object(AT, "mark_task_executing"):
            thread = threading.Thread(target=run)
            thread.start()
            deadline = time.monotonic() + 3
            while not (self.rt._current_scope and self.rt._current_scope.input_sent) and time.monotonic() < deadline:
                time.sleep(.01)
            scope = self.rt._current_scope
            self.assertEqual(self.rt.steer("also check the README")[0], task.task_id)
            mid = self.frame()["uuid"]
            first = "FIRST REPLY\n<summary>first summary</summary>\n" + "\n".join(f"body {i}" for i in range(30))
            self._turn_result([scope.payload_uuid], first)
            self.assertTrue(finished.empty(), "the follow-up is still pending")
            self._turn_result([mid], "SECOND REPLY", cost=1.5)
            thread.join(3)
        out = finished.get_nowait()
        self.assertIsInstance(out, dict)
        result = ClaudeAdapter()._build_send_result(self.spec, out)
        AT.finalize_external_task(task, status="done", result=result)
        tid = task.task_id

        # The task record keeps the first reply, its log range and the follow-up.
        raw = json.loads((R.async_dir() / f"{tid}.json").read_text(encoding="utf-8"))["result"]
        self.assertEqual(raw["response"], "SECOND REPLY")
        [earlier] = raw["earlier_responses"]
        self.assertEqual(earlier["response"], first)
        self.assertEqual(earlier["followups"], ["also check the README"])
        self.assertEqual(earlier["log_line_start"], scope.start_line)
        self.assertLessEqual(earlier["log_line_end"], raw["log_line_end"])
        self.assertEqual(earlier["cost_usd"], 1.0)
        self.assertEqual(raw["cost_usd"], 1.5)  # both turns (1.0 + 0.5)

        # pair_poll shows both replies, first one first.
        polled = tool(S.pair_poll)(tid)
        self.assertIn('This task ran 2 turns: the follow-up "also check the README" arrived after the '
                      "pair had finished, so it ran as its own turn. Its first reply (main.log:", polled)
        self.assertIn("━━━ reply to the follow-up ━━━", polled)
        self.assertLess(polled.index("body 29"), polled.index("SECOND REPLY"))

        # Summary mode: excerpts of both; the report file holds both in full.
        summary = tool(S.pair_poll)(tid, summary=True)
        self.assertIn("first summary", summary)
        self.assertNotIn("body 29", summary)
        self.assertIn("SECOND REPLY", summary)
        self.assertIn("Full replies (all 2 turns): ", summary)
        report = (R.pairs_dir() / "reports" / self.spec.name / f"{tid}.md").read_text(encoding="utf-8")
        self.assertIn("body 29", report)
        self.assertLess(report.index("FIRST REPLY"), report.index("SECOND REPLY"))

        # The completion notice (auto-watch hook) and the Codex callback mention it.
        notice = H._notice(R.pairs_dir(), self.spec.name, 0, "", {})
        self.assertIn("SECOND REPLY", notice)
        self.assertIn("Earlier reply in this task: 1 (a follow-up ran as its own turn after the pair "
                      "had finished; pair_poll shows it)", notice)
        self.assertIn(f"{tid}=done (2 turns: a follow-up ran as its own turn; pair_poll shows every reply)",
                      N._notice({"id": "n1", "pair": self.spec.name, "tasks": [tid]},
                                [AT.load_task(tid)], {}, ""))

        # wait.py: task mode prints a line (exit code unchanged); pair mode's summary too.
        script = W.install_wait_script(Path(HOME.name) / f"wait-{uuid.uuid4().hex[:8]}.py")
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        with patch.object(subprocess, "Popen", REAL_POPEN):  # setUp forbids the CLI, not this script
            ran = subprocess.run([sys.executable, str(script), tid, "--timeout", "5", "--poll", "0.5"],
                                 capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertIn(f"task {tid[:8]} ran 2 turns: a follow-up ran as its own turn after the pair had "
                      f"finished; pair_poll('{tid}') shows every reply", ran.stdout)
        ns = runpy.run_path(str(script))
        view = {"window_turns": [{"task_id": tid, "kind": "send", "status": "done",
                                  "ended_at": "2026-12-11T00:00:00Z", "preview": "SECOND REPLY"}]}
        self.assertIn(f"  task {tid[:8]} ran 2 turns", ns["_summary"](self.spec.name, view, [], time.time(),
                                                                         "2026-12-11T00:00:00Z", "idle"))

    def test_earlier_responses_are_oldest_first(self):
        # Documented order (README "Steering a running pair"): oldest first,
        # the final reply in ``response``; finished_at and log_line_start
        # increase. Three turns: two follow-ups each reached the pair after
        # the turn before had finished.
        self.rt._current_scope = None
        self.rt._activity.turn_closed("existing-task")
        task = AT.register_external_task(self.spec.name, "review the branch")
        finished = queue.Queue()

        def run():
            try:
                finished.put(self.rt.send("review the branch", timeout_seconds=5, task_id=task.task_id))
            except Exception as exc:
                finished.put(exc)
        with patch.object(AT, "mark_task_executing"):
            thread = threading.Thread(target=run)
            thread.start()
            deadline = time.monotonic() + 3
            while not (self.rt._current_scope and self.rt._current_scope.input_sent) and time.monotonic() < deadline:
                time.sleep(.01)
            scope = self.rt._current_scope
            self.rt.steer("first follow-up")
            first_mid = self.frame()["uuid"]
            self.rt.steer("second follow-up")
            second_mid = self.frame()["uuid"]
            self._turn_result([scope.payload_uuid], "REPLY ONE")
            self.rt._append_main_log_line("[10:00:00] [text] between turns")
            time.sleep(0.02)  # distinct finished_at stamps on a coarse clock
            self._turn_result([first_mid], "REPLY TWO")
            self.rt._append_main_log_line("[10:00:01] [text] between turns")
            time.sleep(0.02)
            self._turn_result([second_mid], "REPLY THREE")
            thread.join(3)
        out = finished.get_nowait()
        self.assertIsInstance(out, dict)
        AT.finalize_external_task(task, status="done",
                                  result=ClaudeAdapter()._build_send_result(self.spec, out))
        raw = json.loads((R.async_dir() / f"{task.task_id}.json").read_text(encoding="utf-8"))["result"]
        earlier = raw["earlier_responses"]
        self.assertEqual([e["response"] for e in earlier], ["REPLY ONE", "REPLY TWO"])
        self.assertEqual(raw["response"], "REPLY THREE")
        self.assertEqual([e["followups"] for e in earlier],
                         [["first follow-up", "second follow-up"], ["second follow-up"]])
        starts = [e["log_line_start"] for e in earlier]
        stamps = [e["finished_at"] for e in earlier]
        self.assertLess(starts[0], starts[1])
        self.assertEqual(starts[1], earlier[0]["log_line_end"] + 1)
        self.assertLess(earlier[1]["log_line_end"], raw["log_line_end"])
        self.assertLess(stamps[0], stamps[1])
        polled = tool(S.pair_poll)(task.task_id)
        self.assertLess(polled.index("REPLY ONE"), polled.index("REPLY TWO"))
        self.assertLess(polled.index("REPLY TWO"), polled.index("REPLY THREE"))

    def test_a_task_without_a_late_follow_up_has_no_earlier_replies(self):
        self.scope.task_id = str(uuid.uuid4())
        self.rt.steer("folded in")
        self._turn_result([self.frame()["uuid"]], "the only reply")
        self.assertEqual(self.scope.result_snapshot["earlier_responses"], [])
        result = ClaudeAdapter()._build_send_result(self.spec, json.loads(self.rt._stdout_q.get_nowait()))
        self.assertIsNone(result.earlier_responses)
        self.assertNotIn("earlier_responses", result.model_dump_json(exclude_none=True))
        self.assertNotIn("This task ran", S._fmt_send_result(result))

    def test_undelivered_follow_up_is_never_logged_or_counted(self):
        # P3.1: a follow-up that never reached the pipe queues as a normal
        # send; it must leave no [steer] line or steer count behind.
        self._busy()
        with ExitStack() as stack:
            stack.enter_context(self._retire_before_write())
            _, start = self._queue_fakes(stack)
            reply = tool(S.pair_send_async)(self.spec.name, "never delivered")
        self.assertIn("Not steered: the running turn ended before the follow-up was delivered", reply)
        start.assert_called_once()
        log = self.rt.main_log_path.read_text(encoding="utf-8") if self.rt.main_log_path.exists() else ""
        self.assertNotIn("[steer ", log)
        self.assertNotIn("steer_count", self.rt._activity._state["turn"])
        self.assertEqual((self.scope.steer_count, self.scope.own_uuids, self.scope.steer_previews), (0, set(), {}))

    def test_a_delivered_follow_up_is_logged_after_its_write(self):
        test = self

        class CheckingPipe(io.BytesIO):
            def write(inner, data):
                path = test.rt.main_log_path
                test.assertNotIn("[steer ", path.read_text(encoding="utf-8") if path.exists() else "",
                                 "logged before the write")
                test.assertNotIn("steer_count", test.rt._activity._state["turn"])
                return super().write(data)
        self.rt.proc.stdin = CheckingPipe()
        self.assertEqual(self.rt.steer("delivered")[0], "existing-task")
        self.assertIn(f"[steer {self.frame()['uuid']}] delivered", self.rt.main_log_path.read_text(encoding="utf-8"))
        self.assertEqual(self.rt._activity._state["turn"]["steer_count"], 1)

    def test_default_queues_when_the_running_send_has_a_hard_timeout(self):
        # P3.2: a follow-up must not run under another send's kill ceiling.
        self._busy()
        self.scope.hard_timeout_s = 600
        with ExitStack() as stack:
            _, start = self._queue_fakes(stack)
            reply = tool(S.pair_send_async)(self.spec.name, "follow-up")
        self.assertIn("Not steered: the running send has hard_timeout_seconds=600, and a follow-up would "
                      "run under its kill ceiling. Instead it was queued as a normal send", reply)
        start.assert_called_once()
        self.assertEqual(self.rt.proc.stdin.getvalue(), b"")
        # steer=True still joins: the caller asked for this turn.
        reply = tool(S.pair_send_async)(self.spec.name, "follow-up", steer=True)
        self.assertIn("Follow-up written to the running Claude turn", reply)

    def test_default_queues_behind_an_earlier_queued_send(self):
        # P3.3: a default send must not overtake a send queued before it.
        waiting = AT.register_external_task(self.spec.name, "queued with steer=False")
        waiting.queued = True
        AT._save(waiting)
        self.addCleanup(AT.finalize_external_task, waiting, status="stopped")
        with ExitStack() as stack:
            _, start = self._queue_fakes(stack)
            reply = tool(S.pair_send_async)(self.spec.name, "follow-up")
        self.assertIn("Not steered: a send queued earlier for this pair has not run yet, and this one keeps "
                      "its place behind it. Instead it was queued as a normal send", reply)
        start.assert_called_once()
        self.assertEqual(self.rt.proc.stdin.getvalue(), b"")
        # The running send's own record reading "queued" (mid-promotion) is no reason.
        self.scope.task_id = waiting.task_id
        with patch.object(AT, "start_task", side_effect=AssertionError("joins")):
            reply = tool(S.pair_send_async)(self.spec.name, "follow-up")
        self.assertIn("Follow-up written to the running Claude turn", reply)

    def test_a_dead_servers_queued_record_does_not_block_joining(self):
        stale = AT.register_external_task(self.spec.name, "queued by a server that died")
        stale.queued = True
        AT._save(stale)
        self.addCleanup(AT.finalize_external_task, stale, status="stopped")
        with patch.object(AT, "owner_alive", return_value=False), \
                patch.object(AT, "start_task", side_effect=AssertionError("joins")):
            reply = tool(S.pair_send_async)(self.spec.name, "follow-up")
        self.assertIn("Follow-up written to the running Claude turn", reply)

    def test_strict_steer_joins_ahead_of_a_queued_send(self):
        waiting = AT.register_external_task(self.spec.name, "queued")
        waiting.queued = True
        AT._save(waiting)
        self.addCleanup(AT.finalize_external_task, waiting, status="stopped")
        reply = tool(S.pair_send_async)(self.spec.name, "follow-up", steer=True)
        self.assertIn("Follow-up written to the running Claude turn", reply)

    SEND_LINE = r"^\[\d\d:\d\d:\d\d\] \[send send-task-1\] first line / / second line$"
    ONE_SHOT_LINE = (r"^\[\d\d:\d\d:\d\d\] \[send send-task-1\] \(one-shot, started \d\d:\d\d:\d\d\) "
                     r"first line / / second line$")

    def test_one_shot_line_is_stamped_when_written_and_names_its_start(self):
        # 2026-12-11: a one-shot send's line is written once its process has
        # run; stamped with the spawn time, it landed after later lines.
        started = datetime(2020, 1, 1, 1, 2, 3)
        before = datetime.now().replace(microsecond=0)
        line = RT.send_log_line("t", "hi", started)
        after = datetime.now()
        match = re.fullmatch(r"\[(\d\d:\d\d:\d\d)\] \[send t\] \(one-shot, started 01:02:03\) hi", line)
        self.assertIsNotNone(match, line)
        stamp = datetime.combine(before.date(), datetime.strptime(match.group(1), "%H:%M:%S").time())
        self.assertTrue(before <= stamp <= after, (line, before, after))
        self.assertRegex(RT.send_log_line("t", "hi"), r"^\[\d\d:\d\d:\d\d\] \[send t\] hi$")

    def test_warm_send_logs_one_send_line_leading_its_turn(self):
        # v0.24: the Pairs pane lists sends from main.log; the line is pinned.
        self.rt._current_scope = None
        self.rt._activity.turn_closed("existing-task")
        before = self.rt._main_log_lines
        finished = queue.Queue()
        def run():
            try:
                finished.put(self.rt.send("first line\r\n\n  second \t line  ", timeout_seconds=5,
                                          task_id="send-task-1"))
            except Exception as exc:
                finished.put(exc)
        with patch.object(RT._async_tasks, "mark_task_executing"):
            thread = threading.Thread(target=run)
            thread.start()
            deadline = time.monotonic() + 3
            while not (self.rt._current_scope and self.rt._current_scope.input_sent) and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertIsNotNone(self.rt._current_scope)
            self.result([self.rt._current_scope.payload_uuid])
            thread.join(3)
        self.assertFalse(thread.is_alive())
        out = finished.get_nowait()
        self.assertIsInstance(out, dict)
        lines = self.rt.main_log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), self.rt._main_log_lines, "the counter stays in step with the file")
        scope = out["_log_scope"]
        self.assertEqual(scope["start_line"], before + 1)
        turn = lines[scope["start_line"] - 1:scope["end_line"]]
        self.assertRegex(turn[0], self.SEND_LINE)
        self.assertEqual(sum("[send " in l for l in lines), 1, lines)
        self.assertIn("=== TURN SUCCESS", turn[-1])
        sliced, _ = S._read_current_or_last_turn_log(self.spec.name, task_finished=True)
        self.assertRegex(sliced[0], self.SEND_LINE)

    def test_send_preview_is_one_line_cut_and_never_a_turn_marker(self):
        long = RT.send_log_line("t", "x" * 300 + "\ny" * 50)
        self.assertTrue(long.endswith("] [send t] " + "x" * 300 + "…"), long)
        self.assertEqual(len(long.split("] ", 2)[2]), RT.SEND_PREVIEW_CHARS + 1)
        self.assertEqual(len(long.splitlines()), 1)
        self.assertRegex(RT.send_log_line(None, "hi"), r"^\[\d\d:\d\d:\d\d\] \[send untracked\] hi$")
        marker = RT.send_log_line("t", "=== TURN SUCCESS (1ms) ===")
        self.assertFalse(marker.endswith("==="), marker)
        self.rt.main_log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.rt.main_log_path, "a", encoding="utf-8") as f:
            f.write("[00:00:00] === TURN SUCCESS (5ms) ===\n" + marker + "\n")
        sliced, why = S._read_current_or_last_turn_log(self.spec.name)
        self.assertEqual((sliced, why), ([marker], "current in-flight turn"))

    def test_one_shot_send_line_goes_through_the_warm_runtime_counter(self):
        # A Claude per-call override runs a one-shot process; its line must not
        # shift the warm runtime's line ranges.
        with patch.object(RT, "_REGISTRY", SimpleNamespace(get_or_none=lambda name: self.rt)):
            before = self.rt._main_log_lines
            RT.append_send_log_line(self.spec.name, "send-task-1", "first line\n\nsecond line")
        self.assertEqual(self.rt._main_log_lines, before + 1)
        lines = self.rt.main_log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), self.rt._main_log_lines)
        self.assertRegex(lines[-1], self.SEND_LINE)
        with patch.object(RT, "_REGISTRY", None):
            RT.append_send_log_line(self.spec.name, "send-task-1", "first line\nsecond line")
        self.assertRegex(self.rt.main_log_path.read_text(encoding="utf-8").splitlines()[-1],
                         r"^\[\d\d:\d\d:\d\d\] \[send send-task-1\] first line / second line$")

    def send_lines(self):
        path = self.rt.main_log_path
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return [l for l in lines if "[send " in l]

    def test_warm_send_whose_stdin_write_fails_logs_no_send_line(self):
        # v0.24 review: the line marks a DELIVERED send; it is written only
        # after the payload's write and flush both succeed.
        class BrokenPipe:
            def __init__(inner, fail):
                inner.fail = fail
            def write(inner, data):
                if inner.fail == "write":
                    raise BrokenPipeError("pipe closed")
                return len(data)
            def flush(inner):
                if inner.fail == "flush":
                    raise OSError("flush failed")
        self.rt._current_scope = None
        self.rt._activity.turn_closed("existing-task")
        for fail in ("write", "flush"):
            with self.subTest(fail=fail), patch.object(RT._async_tasks, "mark_task_executing"):
                self.rt.proc = SimpleNamespace(stdin=BrokenPipe(fail), poll=lambda: None)
                before = self.rt._main_log_lines
                with self.assertRaises(CLIError) as caught:
                    self.rt.send("never delivered", timeout_seconds=5, task_id="send-task-1")
                self.assertIn("stdin closed", str(caught.exception))
                self.assertEqual(self.send_lines(), [])
                self.assertEqual(self.rt._main_log_lines, before)
                self.assertIsNone(self.rt._current_scope)

    def one_shot_send(self, run):
        adapter = ClaudeAdapter()
        with patch.object(RT, "_REGISTRY", None), \
                patch.object(ClaudeAdapter, "session_exists", return_value=True), \
                patch.object(CL, "_claude_executable", return_value="fixture-claude"), \
                patch.object(CL.subprocess, "run", **run), \
                patch("claude_squared.async_tasks.mark_task_executing"):
            return adapter.send(self.spec, "first line\n\nsecond line", model="sonnet", task_id="send-task-1")

    def test_one_shot_override_send_logs_its_line_only_once_the_process_ran(self):
        # v0.24 review: the one-shot --print process (a per-call override)
        # logs its send once it has run, never when the spawn failed.
        with self.assertRaises(FileNotFoundError):
            self.one_shot_send({"side_effect": FileNotFoundError("no claude")})
        self.assertEqual(self.send_lines(), [])
        reply = json.dumps({"result": "ok", "session_id": self.spec.session_id}).encode()
        self.one_shot_send({"return_value": SimpleNamespace(returncode=0, stdout=reply, stderr=b"")})
        self.assertEqual(len(self.send_lines()), 1)
        self.assertRegex(self.send_lines()[0], self.ONE_SHOT_LINE)
        # A timeout kills a child that did run: the prompt was delivered.
        with self.assertRaises(RT.CommandTimeout):
            self.one_shot_send({"side_effect": RT.subprocess.TimeoutExpired("fixture-claude", 5)})
        self.assertEqual(len(self.send_lines()), 2)

    def test_steer_line_is_one_physical_line_and_never_a_turn_marker(self):
        # v0.24 review: the [steer] line was the raw message; its newlines
        # shifted pair_poll's ranges and a last line "=== TURN … ===" read as
        # the turn's end.
        message = "change course\r\n\nnow\n=== TURN SUCCESS (1ms) ==="
        self.rt._append_main_log_line("[00:00:00] === TURN SUCCESS (5ms) ===")
        task, _ = self.rt.steer(message)
        self.assertEqual(task, "existing-task")
        self.assertEqual(self.frame()["message"]["content"], message, "the CLI still gets it verbatim")
        lines = self.rt.main_log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), self.rt._main_log_lines, "the counter stays in step with the file")
        self.assertRegex(lines[-1], r"^\[\d\d:\d\d:\d\d\] \[steer [0-9a-f-]{36}\] "
                                    r"change course / / now / === TURN SUCCESS \(1ms\) = = =$")
        sliced, why = S._read_current_or_last_turn_log(self.spec.name)
        self.assertEqual((sliced, why), ([lines[-1]], "current in-flight turn"))

    def test_long_steer_line_is_capped_inside_the_panes_log_tail(self):
        # v0.24 review: an uncapped steer line could exceed the Pairs pane's
        # 8 KiB tail and blank its activity list; the CLI still gets it whole.
        message = "y" * 20000
        task, _ = self.rt.steer(message)
        self.assertEqual(task, "existing-task")
        self.assertEqual(self.frame()["message"]["content"], message)
        line = self.rt.main_log_path.read_text(encoding="utf-8").splitlines()[-1]
        self.assertRegex(line, r"^\[\d\d:\d\d:\d\d\] \[steer [0-9a-f-]{36}\] y{%d}…$" % RT.STEER_LOG_CHARS)
        self.assertLess(len(line.encode("utf-8")), 8192)

    def test_send_loop_discards_pending_input_on_interrupt_or_error(self):
        for interrupted in (True, False):
            with self.subTest(interrupted=interrupted), patch.object(self.rt, "stop") as stop:
                self.rt._current_scope = None
                finished = queue.Queue()
                def run():
                    try:
                        finished.put(self.rt.send("original", timeout_seconds=5))
                    except Exception as exc:
                        finished.put(exc)
                thread = threading.Thread(target=run)
                thread.start()
                deadline = time.monotonic() + 3
                while not (self.rt._current_scope and self.rt._current_scope.input_sent) and time.monotonic() < deadline:
                    time.sleep(.01)
                self.scope = self.rt._current_scope
                self.assertIsNotNone(self.scope)
                self.scope.task_id = "existing-task"
                self.rt.steer("pending")
                self.scope.interrupt_sent = interrupted
                self.result([self.scope.payload_uuid], is_error=not interrupted)
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertIsInstance(finished.get_nowait(), CLIError)
                stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
