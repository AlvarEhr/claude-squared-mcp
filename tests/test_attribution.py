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
from claude_squared.models import PairSpec  # noqa: E402

REJECTED = "ANOTHER TURN ENDED INSIDE A SEND"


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
        self.assertIn("SEND'S MESSAGE COMPLETED WITH NO RESULT OF ITS OWN", self.log())
        self.assertIsNone(self.rt._activity._state["turn"])

    def test_08b_safety_net_does_not_fire_after_our_result(self):
        ours = self.start_send()
        self.feed(lifecycle(ours, "queued"))
        self.feed(result("WAKE", 1.0))
        self.feed(lifecycle(ours, "started"))
        self.feed(result("OURS", 2.0, [ours]))
        self.feed(lifecycle(ours, "completed"))
        self.assertEqual(self.outcome()["result"], "OURS")
        self.assertNotIn("SEND'S MESSAGE COMPLETED", self.log())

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


if __name__ == "__main__":
    unittest.main()
