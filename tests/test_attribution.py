"""v0.25 result attribution at send entry: offline, no model calls, all
package state in a fresh home. The reader is driven with synthetic stdout
events shaped like the 2026-12-06 probe (CLI 2.1.332): a result that consumed
the send's frame lists its uuid in ``user_message_uuids``; a peer-message or
task-notification wake's result has no such key; ``command_lifecycle`` events
track each frame (queued -> started -> completed, completed right after the
frame's result)."""
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = ROOT / ".test-homes"
SCRATCH.mkdir(exist_ok=True)
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="attrib-", ignore_cleanup_errors=True)
# Isolation BEFORE importing the package: the import runs an orphan sweep.
os.environ["CLAUDE_HOME"] = str(Path(HOME.name) / "claude")
os.environ["CODEX_HOME"] = str(Path(HOME.name) / "codex")
os.environ.pop("CLAUDE_CONFIG_DIR", None)
sys.path.insert(0, str(ROOT / "src"))
from claude_squared import registry as R  # noqa: E402
from claude_squared import runtime as RT  # noqa: E402
from claude_squared.adapters.claude import ClaudeAdapter  # noqa: E402
from claude_squared.errors import CLIError  # noqa: E402
from claude_squared.models import PairSpec  # noqa: E402

REJECTED = "ANOTHER TURN ENDED INSIDE A SEND"
RELEASED = "HELD RESULT RELEASED TO THE SEND"


def lifecycle(command_uuid, state):
    return {"type": "command_lifecycle", "command_uuid": command_uuid, "state": state,
            "uuid": str(uuid.uuid4()), "session_id": "s"}


def result(text, total, uuids=None, **kwargs):
    ev = {"type": "result", "subtype": "success", "is_error": False, "result": text,
          "duration_ms": 10, "total_cost_usd": total, "terminal_reason": "completed", **kwargs}
    if uuids is not None:
        ev["user_message_uuids"] = list(uuids)
    return ev


class AttributionTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.spec = PairSpec(name="attr-" + uuid.uuid4().hex[:8], session_id=str(uuid.uuid4()),
                             model="haiku")
        R.add_pair(self.spec)
        self.rt = RT.PairRuntime(self.spec, ClaudeAdapter())
        self.rt.proc = SimpleNamespace(stdin=io.BytesIO(), poll=lambda: None)
        self.stack.enter_context(patch.object(RT.subprocess, "Popen",
                                              side_effect=AssertionError("No live CLI")))
        self.stack.enter_context(patch.object(RT._async_tasks, "mark_task_executing"))
        # Not the first result of this runtime: inits announce wakes as live.
        self.rt._result_seq = 1
        self.finished: queue.Queue = queue.Queue()
        self.thread: threading.Thread | None = None

    # -- harness --

    def start_send(self, message="do X", timeout=5):
        def run():
            try:
                self.finished.put(self.rt.send(message, timeout_seconds=timeout, task_id="send-1"))
            except Exception as exc:  # surfaced by outcome()
                self.finished.put(exc)
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with self.rt._scope_lock:
                scope = self.rt._current_scope
                if scope is not None and scope.input_sent:
                    break
            time.sleep(0.01)
        self.assertIsNotNone(self.rt._current_scope)
        self.scope = self.rt._current_scope
        return self.frames()[-1]["uuid"]

    def frames(self):
        return [json.loads(l) for l in self.rt.proc.stdin.getvalue().splitlines()]

    def feed(self, ev):
        """What _stdout_reader does with one stdout line."""
        raw = json.dumps(ev)
        ok = self.rt._on_event_for_log(raw) is not False
        with self.rt._scope_lock:
            wanted = self.rt._current_scope is not None
        if wanted and ok:
            self.rt._stdout_q.put(raw)

    def outcome(self, timeout=3.0):
        self.thread.join(timeout)
        self.assertFalse(self.thread.is_alive(), "send() did not return")
        out = self.finished.get_nowait()
        if isinstance(out, Exception):
            raise out
        return out

    def still_waiting(self):
        time.sleep(0.15)
        self.assertTrue(self.thread.is_alive(), "send() returned a result that was not its own")
        self.assertIsNone(self.scope.result_snapshot)

    def pending(self):
        return R.get_pair(self.spec.name).self_woken_pending or []

    def log(self):
        return self.rt.main_log_path.read_text(encoding="utf-8")

    def assert_one_rejected(self, text, cost):
        recs = self.pending()
        self.assertEqual(len(recs), 1, recs)
        self.assertEqual(recs[0]["status"], "unattributed")
        self.assertIsNone(recs[0]["task_id"])
        self.assertEqual(recs[0]["response_preview"], text)
        self.assertAlmostEqual(recs[0]["cost_usd"], cost)
        self.assertEqual(self.log().count(REJECTED), 1)
        # Its spend is on the pair's totals (booked like any unattributed result).
        self.assertAlmostEqual(R.get_pair(self.spec.name).total_cost_usd, cost)

    def assert_note(self, out, reason_part):
        note = out.get("_attribution_note") or ""
        self.assertTrue(note.startswith("This reply may belong to another turn: "), note)
        self.assertIn(reason_part, note)
        self.assertTrue(note.endswith("This send's own message may still run, and its reply would "
                                      "then arrive as a self-woken turn."), note)

    # -- cases --

    def test_01_result_listing_ours_is_accepted(self):
        ours = self.start_send()
        self.feed(lifecycle(ours, "queued"))
        self.feed(lifecycle(ours, "started"))
        self.feed(result("OURS", 0.5, [ours]))
        self.feed(lifecycle(ours, "completed"))
        out = self.outcome()
        self.assertEqual(out["result"], "OURS")
        self.assertAlmostEqual(out["_turn_cost_usd"], 0.5)
        self.assertEqual(self.pending(), [])
        self.assertNotIn(REJECTED, self.log())
        self.assertNotIn("_attribution_note", out)
        self.assertEqual(ClaudeAdapter()._build_send_result(self.spec, out).notes, [])

    def test_02_old_cli_no_list_no_lifecycle_is_accepted(self):
        self.start_send()
        self.feed(result("OLD", 0.5))
        self.assertEqual(self.outcome()["result"], "OLD")
        self.assertEqual(self.pending(), [])

    def test_03_list_without_ours_is_not_ours(self):
        ours = self.start_send()
        self.feed(result("OTHER", 1.0, ["someone-elses-frame"]))
        self.still_waiting()
        self.assert_one_rejected("OTHER", 1.0)
        self.feed(result("OURS", 1.5, [ours]))
        out = self.outcome()
        self.assertEqual(out["result"], "OURS")
        self.assertAlmostEqual(out["_turn_cost_usd"], 0.5)  # every result still steps the cost

    def test_04_peer_wake_race(self):
        # Probe (b): the wake's command started before our frame was taken;
        # its result (no key) comes first while ours is queued.
        foreign = str(uuid.uuid4())
        self.feed(lifecycle(foreign, "started"))
        ours = self.start_send()
        self.feed(lifecycle(ours, "queued"))
        self.feed({"type": "assistant", "message": {"content": [{"type": "text", "text": "PONG"}]}})
        self.feed(result("PONG", 1.0))
        self.still_waiting()
        self.assert_one_rejected("PONG", 1.0)
        self.feed(lifecycle(foreign, "completed"))
        self.feed(lifecycle(ours, "started"))
        self.feed(result("OURS", 1.25, [ours]))
        self.feed(lifecycle(ours, "completed"))
        out = self.outcome()
        self.assertEqual(out["result"], "OURS")
        self.assertAlmostEqual(out["_turn_cost_usd"], 0.25)
        self.assertIsNone(self.rt._implicit_scope)

    def test_05_task_notification_race(self):
        # Probe (c)/(t): a task-notification wake has no lifecycle events.
        ours = self.start_send()
        self.feed(lifecycle(ours, "queued"))
        self.feed(result("The background sleep finished.", 1.0))
        self.still_waiting()
        self.assert_one_rejected("The background sleep finished.", 1.0)
        self.feed(lifecycle(ours, "started"))
        self.feed(result("OURS", 2.0, [ours]))
        self.feed(lifecycle(ours, "completed"))
        self.assertEqual(self.outcome()["result"], "OURS")

    def test_06_folded_into_a_woken_turns_tool_round(self):
        # Probe (b'): one result whose list is [ours] only.
        foreign = str(uuid.uuid4())
        self.feed(lifecycle(foreign, "started"))
        ours = self.start_send()
        self.feed(lifecycle(ours, "queued"))
        self.feed(lifecycle(ours, "started"))
        self.feed(lifecycle(ours, "completed"))
        self.feed(lifecycle(foreign, "completed"))
        self.feed(result("FOLDED", 0.5, [ours]))
        self.assertEqual(self.outcome()["result"], "FOLDED")
        self.assertEqual(self.pending(), [])

    def test_07_no_list_but_ours_started_is_accepted(self):
        ours = self.start_send()
        self.feed(lifecycle(ours, "queued"))
        self.feed(lifecycle(ours, "started"))
        self.feed(result("API ERROR", 0.0, subtype="error_during_execution", is_error=True))
        self.assertEqual(self.outcome()["result"], "API ERROR")
        self.assertEqual(self.pending(), [])

    def test_08_safety_net_completed_releases_the_held_result(self):
        ours = self.start_send()
        self.feed(lifecycle(ours, "queued"))
        self.feed(result("MISJUDGED", 1.0))
        self.still_waiting()
        self.assert_one_rejected("MISJUDGED", 1.0)
        self.feed(lifecycle(ours, "completed"))
        out = self.outcome()
        self.assertEqual(out["result"], "MISJUDGED")
        # Booked once, with the unattributed record — not again by the send.
        self.assertEqual(out["_turn_cost_usd"], 0.0)
        self.assertIn(RELEASED + ": the CLI reported this send's message as 'completed'", self.log())
        self.assert_note(out, "as 'completed' with no result of its own")
        self.assertIsNone(self.rt._activity._state["turn"])

    def test_08b_safety_net_does_not_fire_after_our_result(self):
        ours = self.start_send()
        self.feed(lifecycle(ours, "queued"))
        self.feed(result("WAKE", 1.0))
        self.feed(lifecycle(ours, "started"))
        self.feed(result("OURS", 2.0, [ours]))
        self.feed(lifecycle(ours, "completed"))
        self.assertEqual(self.outcome()["result"], "OURS")
        self.assertNotIn("HELD RESULT RELEASED", self.log())

    def test_09_steered_scope_later_result_lists_only_the_steer(self):
        ours = self.start_send()
        self.rt._steer_supported = True
        task, _ = self.rt.steer("follow-up")
        self.assertEqual(task, "send-1")
        steer = self.frames()[-1]["uuid"]
        self.feed(lifecycle(ours, "queued"))
        self.feed(lifecycle(ours, "started"))
        self.feed(result("ORIGINAL", 1.0, [ours]))  # held open for the steer
        self.feed(lifecycle(ours, "completed"))
        self.still_waiting()
        self.feed(result("AFTER STEER", 1.5, [steer]))
        out = self.outcome()
        self.assertEqual(out["result"], "AFTER STEER")
        self.assertAlmostEqual(out["_turn_cost_usd"], 1.5)
        self.assertEqual(self.pending(), [])
        self.assertNotIn(REJECTED, self.log())

    def test_10_empty_list_with_ours_started_is_accepted(self):
        ours = self.start_send()
        self.feed(lifecycle(ours, "queued"))
        self.feed(lifecycle(ours, "started"))
        self.feed(result("EMPTY", 0.5, []))
        self.assertEqual(self.outcome()["result"], "EMPTY")

    def test_11_stop_while_queued_behaves_as_before(self):
        # An interrupt written while ours is queued behind a wake: its ack
        # (the wake's interrupted result) still ends the send, as before.
        ours = self.start_send()
        self.feed(lifecycle(ours, "queued"))
        self.assertTrue(self.rt._claim_interrupt())
        self.feed(result("", 1.0, subtype="error_during_execution", is_error=True))
        out = self.outcome()
        self.assertEqual(out["subtype"], "error_during_execution")
        self.assertEqual(self.pending(), [])

    def test_12_foreign_lifecycle_and_lifecycle_lines_leave_no_log_noise(self):
        ours = self.start_send()
        before = self.log()
        self.feed(lifecycle(str(uuid.uuid4()), "started"))
        self.feed(lifecycle(ours, "queued"))
        self.assertEqual(self.log(), before)
        self.assertEqual(self.scope.payload_state, "queued")
        self.feed(lifecycle(ours, "started"))
        self.feed(lifecycle(ours, "queued"))  # never regresses
        self.assertEqual(self.scope.payload_state, "started")
        self.feed(result("OURS", 0.5, [ours]))
        self.assertEqual(self.outcome()["result"], "OURS")

    def test_13_timeout_while_a_result_is_held(self):
        ours = self.start_send(timeout=1)
        self.feed(lifecycle(ours, "queued"))
        self.feed(result("WAKE", 1.0))
        self.thread.join(4)
        self.assertFalse(self.thread.is_alive())
        self.assertIsInstance(self.finished.get_nowait(), RT.CommandTimeout)
        self.assertIsNone(self.rt._current_scope)
        self.assert_one_rejected("WAKE", 1.0)

    # -- review round 1: no hold may wait forever (P2) --

    def test_14_unprobed_lifecycle_state_releases_the_hold_without_timeout(self):
        ours = self.start_send(timeout=None)
        self.feed(lifecycle(ours, "queued"))
        self.feed(result("WAKE", 1.0))
        self.still_waiting()
        self.feed(lifecycle(ours, "dropped"))  # a state the probe never saw
        out = self.outcome()
        self.assertEqual(out["result"], "WAKE")
        self.assertEqual(out["_turn_cost_usd"], 0.0)
        self.assertIn(RELEASED + ": the CLI reported this send's message as 'dropped'", self.log())
        self.assert_note(out, "as 'dropped' with no result of its own")

    def test_15_quiet_queued_frame_releases_the_hold_without_timeout(self):
        self.stack.enter_context(patch.object(RT, "HELD_QUIET_RELEASE_S", 1.0))
        ours = self.start_send(timeout=None)
        self.feed(lifecycle(ours, "queued"))
        self.feed(result("WAKE", 1.0))
        # Any stdout line resets the quiet clock: a CLI still talking (here
        # another frame's lifecycle and a status line) keeps the hold.
        for _ in range(6):
            time.sleep(0.4)
            self.feed(lifecycle(str(uuid.uuid4()), "started"))
            self.feed({"type": "system", "subtype": "status", "status": "thinking"})
        self.still_waiting()
        out = self.outcome(timeout=5)  # then quiet: released by send()'s read loop
        self.assertEqual(out["result"], "WAKE")
        self.assertEqual(out["_turn_cost_usd"], 0.0)
        self.assertIn(RELEASED + ": this send's message was still waiting in the CLI's queue", self.log())
        self.assert_note(out, "still waiting in the CLI's queue after 1s with no output")
        # The adapter carries it into SendResult.notes (shown as "ℹ" lines).
        built = ClaudeAdapter()._build_send_result(self.spec, out)
        self.assertEqual(built.notes, [out["_attribution_note"]])
        self.assertIsNone(self.rt._activity._state["turn"])

    def test_15b_quiet_clock_never_releases_a_started_frame(self):
        # Our own turn may think silently for a long time: only "queued" counts.
        self.stack.enter_context(patch.object(RT, "HELD_QUIET_RELEASE_S", 0.3))
        ours = self.start_send(timeout=None)
        self.feed(lifecycle(ours, "queued"))
        self.feed(result("WAKE", 1.0))
        self.feed(lifecycle(ours, "started"))
        time.sleep(1.6)
        self.still_waiting()
        self.feed(result("OURS", 2.0, [ours]))
        self.assertEqual(self.outcome()["result"], "OURS")
        self.assertNotIn(RELEASED, self.log())

    # -- review round 1: steers with a queued frame (P3.1, P3.2) --

    def steer_now(self):
        self.rt._steer_supported = True
        task, _ = self.rt.steer("follow-up")
        self.assertEqual(task, "send-1")
        return self.frames()[-1]["uuid"]

    def test_16_steer_drained_with_the_queued_frame_into_a_wake(self):
        # Probe 2026-12-06 (CLI 2.1.332, 2 trials): frame A queued behind a
        # peer wake, steer S written during the wake's tool round: A and S
        # start together at the tool-round boundary; ONE result lists both.
        foreign = str(uuid.uuid4())
        self.feed(lifecycle(foreign, "started"))
        ours = self.start_send()
        self.feed(lifecycle(ours, "queued"))
        steer = self.steer_now()
        self.feed(lifecycle(steer, "queued"))
        self.feed(lifecycle(ours, "started"))
        self.feed(lifecycle(steer, "started"))
        self.feed(result("BOTH", 1.0, [ours, steer]))
        out = self.outcome()
        self.assertEqual(out["result"], "BOTH")
        self.assertNotIn("_attribution_note", out)
        self.assertEqual(self.scope.pending_steers, set())
        self.assertEqual(self.pending(), [])

    def test_16b_steer_folded_without_the_queued_frame_is_taken_as_the_reply(self):
        # Never seen in the probe, pinned as current behaviour: a result
        # listing only the steer while A is queued is the send's reply (a
        # known misattribution if the CLI ever did this), and nothing hangs.
        ours = self.start_send()
        self.feed(lifecycle(ours, "queued"))
        steer = self.steer_now()
        self.feed(result("STEER ONLY", 1.0, [steer]))
        out = self.outcome()
        self.assertEqual(out["result"], "STEER ONLY")
        self.assertEqual(self.scope.pending_steers, set())
        self.assertEqual(self.scope.payload_state, "queued")
        self.assert_note(out, "consumed only this send's follow-up (steer) while its original "
                              "message was still queued")

    def test_17_release_with_a_steer_pending_takes_the_steer_abort_path(self):
        # The forced release publishes steer_abort, so send() stops the
        # runtime to discard the unconsumed input and raises, exactly as for
        # any turn that ends before all its steers were consumed.
        stop = self.stack.enter_context(patch.object(self.rt, "stop", return_value="stopped"))
        ours = self.start_send()
        self.feed(lifecycle(ours, "queued"))
        steer = self.steer_now()
        self.feed(result("WAKE", 1.0))
        self.still_waiting()
        self.feed(lifecycle(ours, "completed"))
        self.thread.join(3)
        self.assertFalse(self.thread.is_alive())
        err = self.finished.get_nowait()
        self.assertIsInstance(err, CLIError)
        self.assertIn("before all steers were consumed", str(err))
        stop.assert_called_once()
        self.assertTrue(self.scope.result_snapshot["steer_abort"])
        self.assertEqual(self.scope.pending_steers, {steer})

    # -- review round 1: more holds (P3.4) --

    def test_18_second_wake_while_a_result_is_held(self):
        ours = self.start_send()
        self.feed(lifecycle(ours, "queued"))
        self.feed(result("WAKE 1", 1.0))
        self.assertEqual(self.scope.held_result["result"], "WAKE 1")
        self.feed(lifecycle(str(uuid.uuid4()), "started"))
        self.feed(result("WAKE 2", 1.5))
        self.still_waiting()
        self.assertEqual(self.scope.held_result["result"], "WAKE 2")  # the copy is replaced
        recs = self.pending()
        self.assertEqual([r["response_preview"] for r in recs], ["WAKE 1", "WAKE 2"])
        self.assertEqual({r["status"] for r in recs}, {"unattributed"})
        self.assertEqual([round(r["cost_usd"], 6) for r in recs], [1.0, 0.5])
        self.assertEqual(self.log().count(REJECTED), 2)
        self.feed(lifecycle(ours, "started"))
        self.feed(result("OURS", 2.25, [ours]))
        self.feed(lifecycle(ours, "completed"))
        out = self.outcome()
        self.assertEqual(out["result"], "OURS")
        self.assertAlmostEqual(out["_turn_cost_usd"], 0.75)
        self.assertIsNone(self.scope.held_result)
        self.assertNotIn(RELEASED, self.log())

    def test_19_stop_after_the_hold_while_our_frame_runs(self):
        ours = self.start_send()
        self.feed(lifecycle(ours, "queued"))
        self.feed(result("WAKE", 1.0))
        self.feed(lifecycle(ours, "started"))
        self.assertTrue(self.rt._claim_interrupt())  # pair_stop's interrupt
        self.feed(result("", 1.5, subtype="error_during_execution", is_error=True))
        out = self.outcome()
        self.assertEqual(out["subtype"], "error_during_execution")
        self.assertAlmostEqual(out["_turn_cost_usd"], 0.5)
        self.assertIsNone(self.scope.held_result)
        self.assertEqual(len(self.pending()), 1)  # only the wake
        self.assertEqual(self.rt._activity._state["window_turns"][-1]["status"], "stopped")


    # -- review round 2 --

    def test_20_quiet_release_waits_for_a_turn_running_ahead_of_our_frame(self):
        self.stack.enter_context(patch.object(RT, "HELD_QUIET_RELEASE_S", 0.5))
        ours = self.start_send(timeout=None)
        self.feed(lifecycle(ours, "queued"))
        self.feed(result("WAKE 1", 1.0))
        # A second wake starts ahead of our frame, then goes quiet in a long
        # tool call: its silence must not release wake 1's result.
        self.feed(lifecycle(str(uuid.uuid4()), "started"))
        self.feed({"type": "system", "subtype": "init", "model": "haiku", "tools": []})
        self.feed({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "toolu_long", "name": "Bash", "input": {"command": "sleep 600"}}]}})
        self.assertTrue(self.scope.turn_seen_since_hold)
        time.sleep(1.6)
        self.still_waiting()
        self.assertEqual(self.scope.held_result["result"], "WAKE 1")
        # Its result (no list) re-holds and restarts the clock; then silence.
        self.feed(result("WAKE 2", 1.5))
        self.assertFalse(self.scope.turn_seen_since_hold)
        out = self.outcome(timeout=4)
        self.assertEqual(out["result"], "WAKE 2")
        self.assertEqual(self.log().count(REJECTED), 2)
        self.assert_note(out, "still waiting in the CLI's queue")

    def test_21_quiet_release_covers_a_cli_without_lifecycle_events(self):
        # A CLI that lists uuids but emits no lifecycle: a result listing only
        # a foreign frame is refused with the frame state still None.
        self.stack.enter_context(patch.object(RT, "HELD_QUIET_RELEASE_S", 0.5))
        self.start_send(timeout=None)
        self.feed(result("LEFTOVER", 1.0, ["an-earlier-frame"]))
        self.assertIsNone(self.scope.payload_state)
        out = self.outcome(timeout=4)
        self.assertEqual(out["result"], "LEFTOVER")
        self.assert_note(out, "still waiting in the CLI's queue")

    def test_21b_no_lifecycle_cli_our_own_turn_running_is_never_released(self):
        self.stack.enter_context(patch.object(RT, "HELD_QUIET_RELEASE_S", 0.3))
        ours = self.start_send(timeout=None)
        self.feed(result("LEFTOVER", 1.0, ["an-earlier-frame"]))
        self.feed({"type": "system", "subtype": "init", "model": "haiku", "tools": []})  # our turn
        time.sleep(1.4)  # thinking silently, well past the bound
        self.still_waiting()
        self.feed(result("OURS", 2.0, [ours]))
        out = self.outcome()
        self.assertEqual(out["result"], "OURS")
        self.assertNotIn("_attribution_note", out)

    def test_22_result_after_the_reply_was_taken_is_never_re_accepted(self):
        # No send thread: the window between the reader publishing a snapshot
        # and send() taking its line off the queue, held open.
        ours = str(uuid.uuid4())
        scope = RT.TurnLogScope(self.rt.main_log_path, 1)
        scope.task_id, scope.input_sent = "send-1", True
        scope.payload_uuid = ours
        scope.own_uuids.add(ours)
        self.rt._current_scope = scope
        self.rt._turn_opened("send-1", "send")
        self.assertIsNone(self.rt._on_event_for_log(json.dumps(result("OURS", 1.0, [ours]))))
        snap = dict(scope.result_snapshot)
        self.assertEqual(len(self.rt._activity._state["window_turns"]), 1)
        late = result("LATE", 1.5, [ours])  # even one listing ours
        self.assertIs(self.rt._on_event_for_log(json.dumps(late)), False)  # never queued
        self.assertEqual(scope.result_snapshot, snap)
        self.assertIsNone(scope.held_result)
        self.assertEqual(len(self.rt._activity._state["window_turns"]), 1)
        recs = self.pending()
        self.assertEqual([(r["status"], r["response_preview"]) for r in recs], [("unattributed", "LATE")])
        self.assertAlmostEqual(recs[0]["cost_usd"], 0.5)
        self.assertIn(REJECTED + ": the result above is not the send's reply (this send's reply was "
                      "already taken); recorded as an unattributed self-woken turn ===", self.log())


if __name__ == "__main__":
    unittest.main()
