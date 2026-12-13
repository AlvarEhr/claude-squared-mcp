"""A self-woken task names the send it continues: offline, no model calls,
all package state in a fresh home. The reader is driven with synthetic
stdout events shaped like CLI 2.1.33x's: ``task_started`` (task id,
``is_backgrounded``, a sub-agent's own task carries ``owned_by_subagent`` /
``parent_task_id``), ``task_notification`` (status), ``system:init`` ahead of
a woken turn. Sends run through the real ``PairRuntime.send`` with their task
record registered and finalized the way the server's runner does it."""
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
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="swlink-", ignore_cleanup_errors=True)
# Isolation BEFORE importing the package: the import runs an orphan sweep.
os.environ["CLAUDE_HOME"] = str(Path(HOME.name) / "claude")
os.environ["CODEX_HOME"] = str(Path(HOME.name) / "codex")
os.environ.pop("CLAUDE_CONFIG_DIR", None)
sys.path.insert(0, str(ROOT / "src"))
from claude_squared import activity as A  # noqa: E402
from claude_squared import async_tasks as AT  # noqa: E402
from claude_squared import registry as R  # noqa: E402
from claude_squared import runtime as RT  # noqa: E402
from claude_squared import server as S  # noqa: E402
from claude_squared import triage as TR  # noqa: E402
from claude_squared.adapters.claude import ClaudeAdapter  # noqa: E402
from claude_squared.models import PairSpec, SendResult  # noqa: E402


def tool(value):
    return getattr(value, "fn", value)


def assistant(text="ok"):
    return {"type": "assistant", "message": {"role": "assistant",
                                             "content": [{"type": "text", "text": text}]}}


def result(text="done"):
    return {"type": "result", "subtype": "success", "is_error": False, "duration_ms": 10,
            "result": text, "total_cost_usd": 0.0, "terminal_reason": "completed",
            "usage": {"input_tokens": 1, "cache_read_input_tokens": 0,
                      "cache_creation_input_tokens": 0},
            "modelUsage": {"claude-haiku-4-5-20251001": {"contextWindow": 200000}}}


def started(tid, kind="local_bash", backgrounded=True, **extra):
    return {"type": "system", "subtype": "task_started", "task_id": tid, "task_type": kind,
            "description": f"work {tid}", "is_backgrounded": backgrounded, **extra}


def notified(tid, status="completed"):
    return {"type": "system", "subtype": "task_notification", "task_id": tid,
            "status": status, "summary": "done"}


INIT = {"type": "system", "subtype": "init", "model": "claude-haiku-4-5-20251001", "tools": []}


class LinkCase(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.pair = "link-" + uuid.uuid4().hex[:8]
        self.spec = PairSpec(name=self.pair, session_id=str(uuid.uuid4()), model="haiku")
        R.add_pair(self.spec)
        self.stack.enter_context(patch.object(RT.subprocess, "Popen",
                                              side_effect=AssertionError("No live CLI")))
        self.stack.enter_context(patch.object(AT, "mark_task_executing"))
        # Interim self-woken turns would otherwise queue a Haiku triage call.
        self.stack.enter_context(patch.object(TR, "current_mode", lambda: "off"))
        self.addCleanup(lambda: RT.registry()._runtimes.pop(self.pair, None))
        self.rt = self.new_runtime()

    def new_runtime(self) -> RT.PairRuntime:
        """A runtime as a fresh process would have it: empty launch map."""
        rt = RT.PairRuntime(self.spec, ClaudeAdapter())
        rt.proc = SimpleNamespace(stdin=io.BytesIO(), poll=lambda: None)
        rt._drift_checked = True
        rt._triage_mode = "off"
        # Not this runtime's first result: inits announce wakes.
        rt._result_seq = 1
        return rt

    # -- harness --

    def feed(self, *events, rt=None):
        """What _stdout_reader does with each stdout line."""
        rt = rt or self.rt
        for ev in events:
            raw = json.dumps(ev)
            ok = rt._on_event_for_log(raw) is not False
            with rt._scope_lock:
                wanted = rt._current_scope is not None
            if wanted and ok:
                rt._stdout_q.put(raw)

    def send(self, *events, message="do X", rt=None) -> str:
        """One solicited send through PairRuntime.send: its task record is
        registered first and finalized with the SendResult after, like the
        server's runner. ``events`` are its turn's stdout (ending in a
        result). Returns the send's task id."""
        rt = rt or self.rt
        state = AT.register_external_task(self.pair, message)
        out: queue.Queue = queue.Queue()

        def run():
            try:
                out.put(rt.send(message, timeout_seconds=5, task_id=state.task_id))
            except Exception as exc:
                out.put(exc)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with rt._scope_lock:
                scope = rt._current_scope
                if scope is not None and scope.input_sent:
                    break
            time.sleep(0.01)
        self.feed(*events, rt=rt)
        thread.join(3)
        self.assertFalse(thread.is_alive(), "send() did not return")
        ev = out.get_nowait()
        if isinstance(ev, Exception):
            raise ev
        AT.finalize_external_task(state, status="done",
                                  result=ClaudeAdapter()._build_send_result(self.spec, ev))
        return state.task_id

    def wake(self, *notifications, text="woke", launches=(), rt=None):
        """Background completions with no turn open, then the woken turn:
        init, its first event, any launches of its own, its result. Returns
        the self-woken task's record."""
        rt = rt or self.rt
        self.feed(*notifications, rt=rt)
        self.feed(INIT, assistant(text), rt=rt)
        task = rt._implicit_task
        self.assertIsNotNone(task, "no self-woken turn opened")
        self.feed(*launches, rt=rt)
        self.feed(result(text), rt=rt)
        self.assertIsNone(rt._implicit_scope)
        state = AT.load_task(task.task_id)
        self.assertTrue(AT.is_self_woken_task(state))
        self.assertEqual(state.status, "done")
        return state

    def raw(self, task_id) -> dict:
        return json.loads((R.async_dir() / f"{task_id}.json").read_text(encoding="utf-8"))

    def poll(self, task_id) -> str:
        return tool(S.pair_poll)(task_id)


class LiveLinkTests(LinkCase):
    def test_a_send_launch_wakes_a_turn_that_continues_it(self):
        sid = self.send(started("wf1", kind="local_workflow"), assistant("launched"),
                        result("the workflow runs; I'll report when it lands"))
        self.assertEqual(self.raw(sid)["result"]["background_launch_ids"], ["wf1"])
        woke = self.wake(notified("wf1"))
        self.assertEqual(woke.woken_by, ["wf1"])
        self.assertEqual(woke.continues_task, sid)
        self.assertEqual((self.raw(woke.task_id)["woken_by"], self.raw(woke.task_id)["continues_task"]),
                         (["wf1"], sid))
        # Nothing left over for a later wake.
        self.assertEqual((self.rt._wake_launches, self.rt._launch_links), ([], {}))
        # The woken turn launched nothing: its record keeps the old shape.
        self.assertNotIn("background_launch_ids", self.raw(woke.task_id)["result"])

    def test_b_chain_continues_the_original_send(self):
        sid = self.send(started("L1"), result("placeholder"))
        w1 = self.wake(notified("L1"), launches=[started("L2", kind="local_agent")])
        self.assertEqual(w1.continues_task, sid)
        self.assertEqual(w1.result.background_launch_ids, ["L2"])
        w2 = self.wake(notified("L2"))
        self.assertEqual((w2.woken_by, w2.continues_task), (["L2"], sid))

    def test_b2_root_is_a_self_woken_task_whose_own_cause_is_unknown(self):
        w0 = self.wake(launches=[started("L9")])  # a peer-message wake that launches work
        self.assertIsNone(w0.continues_task)
        w1 = self.wake(notified("L9"))
        self.assertEqual((w1.woken_by, w1.continues_task), (["L9"], w0.task_id))

    def test_c_peer_wake_has_no_cause_and_leaves_the_link_for_the_real_wake(self):
        sid = self.send(started("Lp"), result("placeholder"))
        peer = self.wake()  # an init with no notification: a peer message
        self.assertIsNone(peer.woken_by)
        self.assertIsNone(peer.continues_task)
        self.assertNotIn("woken_by", self.raw(peer.task_id))
        self.assertNotIn("continues_task", self.raw(peer.task_id))
        later = self.wake(notified("Lp"))
        self.assertEqual((later.woken_by, later.continues_task), (["Lp"], sid))

    def test_d1_two_launches_of_one_send_wake_one_turn(self):
        sid = self.send(started("A1"), started("B1", kind="local_agent"), result("placeholder"))
        self.assertEqual(self.raw(sid)["result"]["background_launch_ids"], ["A1", "B1"])
        woke = self.wake(notified("A1"), notified("B1"))
        self.assertEqual((woke.woken_by, woke.continues_task), (["A1", "B1"], sid))

    def test_d2_launches_of_two_sends_wake_one_turn_without_a_root(self):
        self.send(started("A2"), result("first placeholder"))
        self.send(started("B2"), result("second placeholder"))
        woke = self.wake(notified("A2"), notified("B2"))
        self.assertEqual(woke.woken_by, ["A2", "B2"])
        self.assertIsNone(woke.continues_task)
        self.assertNotIn("continues_task", self.raw(woke.task_id))

    def test_d3_a_failed_launch_wakes_too_a_killed_one_does_not(self):
        sid = self.send(started("F1"), started("K1"), result("placeholder"))
        self.feed(notified("K1", "killed"))
        self.assertEqual(self.rt._wake_launches, [])
        woke = self.wake(notified("F1", "failed"))
        self.assertEqual((woke.woken_by, woke.continues_task), (["F1"], sid))

    def test_e_completion_folded_into_a_send_leaves_nothing_pending(self):
        self.send(started("Lf"), result("placeholder"))
        self.send(assistant("working"), notified("Lf"), result("second reply"))
        self.assertEqual((self.rt._wake_launches, self.rt._launch_links), ([], {}))
        peer = self.wake()
        self.assertIsNone(peer.woken_by)
        self.assertIsNone(peer.continues_task)

    def test_e2_an_expired_wake_is_dropped_by_a_send_and_by_a_fresh_wake(self):
        self.send(started("X1"), started("X2"), result("placeholder"))
        self.feed(notified("X1"))  # a wake whose turn never came
        self.assertEqual([lid for lid, _ in self.rt._wake_launches], ["X1"])
        self.rt._wake_at = time.monotonic() - A.WAKE_PENDING_SECONDS - 5
        self.send(result("a send after the wake expired"))
        self.assertEqual(self.rt._wake_launches, [])
        self.feed(notified("X2"))
        self.rt._wake_at = time.monotonic() - A.WAKE_PENDING_SECONDS - 5
        peer = self.wake()  # its init is a new wake: the stale entry is not its cause
        self.assertIsNone(peer.woken_by)

    def test_g_a_sub_agents_own_background_task_is_never_a_launch(self):
        sid = self.send(started("ag1", kind="local_agent"),
                        started("sub1", owned_by_subagent=True, parent_task_id="ag1"),
                        result("agent running"))
        self.assertEqual(self.raw(sid)["result"]["background_launch_ids"], ["ag1"])
        self.feed(notified("sub1"))  # goes to the sub-agent: no wake, nothing pending
        self.assertEqual(self.rt._wake_launches, [])
        self.assertIsNone(self.rt._wake_at)
        woke = self.wake(notified("ag1"))
        self.assertEqual((woke.woken_by, woke.continues_task), (["ag1"], sid))

    def test_g2_a_sub_agent_task_started_inside_a_woken_turn_is_not_recorded(self):
        sid = self.send(started("ag2", kind="local_agent"), result("agent running"))
        woke = self.wake(notified("ag2"),
                         launches=[started("sub2", owned_by_subagent=True, parent_task_id="x")])
        self.assertEqual(woke.continues_task, sid)
        self.assertIsNone(woke.result.background_launch_ids)

    def test_foreground_task_moved_to_the_background_is_a_launch(self):
        sid = self.send(started("fg1", backgrounded=False),
                        {"type": "system", "subtype": "task_updated", "task_id": "fg1",
                         "patch": {"is_backgrounded": True}},
                        result("placeholder"))
        self.assertEqual(self.raw(sid)["result"]["background_launch_ids"], ["fg1"])
        woke = self.wake(notified("fg1"))
        self.assertEqual(woke.continues_task, sid)


class RestartTests(LinkCase):
    """A runtime whose in-memory launch map lacks the id (a respawned
    runtime, a new server process) resolves the link from task files."""

    def test_f_fresh_runtime_resolves_send_and_chain_from_disk(self):
        sid = self.send(started("R1"), result("placeholder"))
        w1 = self.wake(notified("R1"), launches=[started("R2")])
        self.assertEqual(AT.resolve_launches(self.pair, ["R1", "R2", "nope"]),
                         {"R1": (sid, sid), "R2": (w1.task_id, sid)})
        self.assertEqual(AT.resolve_launches("other-pair", ["R2"]), {})
        # A new runtime: the tasks are tracked (no turn open at task_started,
        # so no link), then complete and wake it.
        fresh = self.new_runtime()
        self.feed(started("R2"), rt=fresh)
        self.assertEqual(fresh._launch_links, {})
        w2 = self.wake(notified("R2"), rt=fresh)
        self.assertEqual((w2.woken_by, w2.continues_task), (["R2"], sid))
        fresh2 = self.new_runtime()
        self.feed(started("R1"), rt=fresh2)
        w3 = self.wake(notified("R1"), rt=fresh2)
        self.assertEqual(w3.continues_task, sid)

    def test_f3_one_scan_for_all_missing_ids_outside_the_promote_lock(self):
        sid = self.send(started("M1"), started("M2"), result("placeholder"))
        fresh = self.new_runtime()
        self.feed(started("M1"), started("M2"), rt=fresh)
        calls = []

        def scan(pair, ids, **kw):
            calls.append((pair, sorted(ids), fresh._promote_lock.locked()))
            return real(pair, ids, **kw)
        real = AT.resolve_launches
        with patch.object(AT, "resolve_launches", side_effect=scan):
            woke = self.wake(notified("M1"), notified("M2"), rt=fresh)
        self.assertEqual(calls, [(self.pair, ["M1", "M2"], False)])
        self.assertEqual((woke.woken_by, woke.continues_task), (["M1", "M2"], sid))

    def test_f4_the_scan_parses_only_this_pairs_records(self):
        sid = self.send(started("P1"), result("placeholder"))
        other = "other-" + uuid.uuid4().hex[:8]
        AT._save(AT.AsyncTaskState(
            task_id=str(uuid.uuid4()), pair_name=other, message="m", status="done",
            started_at=AT.datetime.utcnow(),
            result=SendResult(name=other, response="r", session_id="s", model_used="m", duration_ms=1,
                              background_launch_ids=["X1"])))
        parsed = []
        real = AT.json.loads

        def loads(text, *a, **kw):
            parsed.append(text)
            return real(text, *a, **kw)
        with patch.object(AT.json, "loads", side_effect=loads):
            found = AT.resolve_launches(self.pair, ["P1", "X1", "nope"])
        self.assertEqual(found, {"P1": (sid, sid)})
        self.assertTrue(parsed)
        self.assertTrue(all(json.dumps(self.pair) in text for text in parsed), "another pair's file was parsed")
        self.assertEqual(set(AT.resolve_launches(other, ["X1"])), {"X1"})
        # The per-pair limit counts only this pair's records.
        self.assertEqual(AT.resolve_launches(self.pair, ["P1"], limit=1), {"P1": (sid, sid)})

    def test_f2_unresolvable_launch_leaves_no_root(self):
        sid = self.send(started("S1"), result("placeholder"))
        fresh = self.new_runtime()
        self.feed(started("S1"), started("ghost"), rt=fresh)
        woke = self.wake(notified("S1"), notified("ghost"), rt=fresh)
        self.assertEqual(woke.woken_by, ["S1", "ghost"])
        self.assertIsNone(woke.continues_task)
        self.assertNotEqual(woke.task_id, sid)



# Session-file rows, shaped like CLI 2.1.33x transcripts (structure only).
def row_user(text="do X"):
    return {"type": "user", "uuid": str(uuid.uuid4()), "message": {"role": "user", "content": text}}


def row_assistant(text="ok"):
    return {"type": "assistant", "uuid": str(uuid.uuid4()),
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}],
                        "stop_reason": "end_turn"}}


def row_tool_result():
    return {"type": "user", "uuid": str(uuid.uuid4()), "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_x", "content": "out"}]}}


def notification_text(tid, status="completed"):
    return (f"<task-notification>\n<task-id>{tid}</task-id>\n<tool-use-id>toolu_x</tool-use-id>\n"
            f"<status>{status}</status>\n<summary>done</summary>\n</task-notification>")


def row_notification(tid, status="completed"):
    """A dequeued completion starting a turn."""
    return {"type": "user", "uuid": str(uuid.uuid4()),
            "origin": {"kind": "task-notification", "producer": "session-task"},
            "message": {"role": "user", "content": notification_text(tid, status)}}


def row_folded(tid):
    """A completion folded into a running turn between its tool rounds."""
    return {"type": "attachment", "uuid": str(uuid.uuid4()), "attachment": {
        "type": "queued_command", "commandMode": "task-notification",
        "origin": {"kind": "task-notification"}, "prompt": notification_text(tid)}}


def row_peer():
    return {"type": "user", "uuid": str(uuid.uuid4()), "isMeta": True, "origin": {"kind": "peer"},
            "message": {"role": "user", "content": "<cross-session-message>hi</cross-session-message>"}}


def row_meta():
    return {"type": "user", "uuid": str(uuid.uuid4()), "isMeta": True,
            "message": {"role": "user", "content": "<system-reminder>x</system-reminder>"}}


def row_queue(op):
    return {"type": "queue-operation", "operation": op, "timestamp": "2026-12-11T00:00:00Z"}


class SessionFileTests(LinkCase):
    """A completion the reader saw with a turn open (folded, by the stream's
    account) that the CLI dequeued as the NEXT turn's first row: the turn's
    close reads the session file and links it."""

    def jl(self, *rows):
        path = self.rt._jsonl_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")

    def late_completion_send(self, tid="Lz"):
        """A send launches ``tid``; its completion reaches the stream before
        the send's result (turn open: nothing pending). Returns the send id."""
        self.jl(row_user(), row_assistant("launching"), row_tool_result())
        sid = self.send(started(tid), assistant("done soon"), notified(tid), result("placeholder"))
        self.assertEqual(self.rt._wake_launches, [])
        return sid

    def test_completion_dequeued_as_the_next_turn_links_at_close(self):
        sid = self.late_completion_send()
        # The send's last assistant row lands after its result was handled.
        self.jl(row_assistant("placeholder"), row_queue("enqueue"), row_queue("dequeue"),
                row_meta(), row_notification("Lz"), row_assistant("woke"))
        self.feed(INIT, assistant("woke"))
        running = AT.load_task(self.rt._implicit_task.task_id)
        self.assertIsNone(running.woken_by)  # unknown at registration
        self.feed(result("woke"))
        woke = AT.load_task(running.task_id)
        self.assertEqual((woke.woken_by, woke.continues_task), (["Lz"], sid))
        self.assertIn(f"  continues send {sid[:8]} (woken by Lz)", self.poll(woke.task_id).splitlines())

    def test_the_completed_root_carries_down_the_chain(self):
        sid = self.late_completion_send("Ly")
        self.jl(row_notification("Ly"), row_assistant("woke"), row_tool_result())
        self.feed(INIT, assistant("woke"), started("Ly2"), result("woke"))
        self.jl(row_assistant("woke, more out"))
        w2 = self.wake(notified("Ly2"))
        self.assertEqual((w2.woken_by, w2.continues_task), (["Ly2"], sid))

    def test_stream_ids_first_file_ids_added_and_root_recomputed(self):
        s1 = self.send(started("P1"), result("one"))
        self.jl(row_user(), row_assistant("two"))
        self.send(started("P2"), notified("P2"), result("two"))  # P2 folded by the stream's account
        self.feed(notified("P1"))  # no turn open: the stream knows P1
        self.jl(row_notification("P1"), row_notification("P2"), row_assistant("woke"))
        self.feed(INIT, assistant("woke"))
        reg = AT.load_task(self.rt._implicit_task.task_id)
        self.assertEqual((reg.woken_by, reg.continues_task), (["P1"], s1))
        self.feed(result("woke"))
        woke = AT.load_task(reg.task_id)
        # Two sends' work started this turn: no single root.
        self.assertEqual(woke.woken_by, ["P1", "P2"])
        self.assertIsNone(woke.continues_task)

    def test_peer_wake_row_gives_no_cause(self):
        self.late_completion_send("Lq")
        self.jl(row_assistant("placeholder"), row_queue("dequeue"), row_peer(), row_assistant("hi"))
        peer = self.wake()
        self.assertIsNone(peer.woken_by)
        self.assertIsNone(peer.continues_task)

    def test_a_completion_folded_into_the_send_is_not_the_next_turns_cause(self):
        self.jl(row_user(), row_assistant("working"), row_tool_result())
        self.jl(row_queue("remove"), row_folded("Lf2"))  # folded between the send's tool rounds
        self.send(started("Lf2"), notified("Lf2"), result("reply"))
        self.jl(row_folded("Lf2"), row_assistant("reply"))  # even if written after the result
        self.jl(row_queue("dequeue"), row_peer(), row_assistant("hi"))
        peer = self.wake()
        self.assertIsNone(peer.woken_by)

    def test_the_previous_turns_own_notification_row_is_not_counted(self):
        sid = self.send(started("Lw"), result("placeholder"))
        self.jl(row_notification("Lw"), row_assistant("woke"))
        w1 = self.wake(notified("Lw"))
        self.assertEqual(w1.continues_task, sid)
        self.jl(row_peer(), row_assistant("hi"))
        peer = self.wake()
        self.assertIsNone(peer.woken_by)

    def test_the_next_turns_rows_already_written_are_not_this_turns(self):
        self.late_completion_send("Ln")
        # A peer wake; by its close the CLI has already dequeued Ln as the
        # turn after it.
        self.jl(row_peer(), row_assistant("hi"), row_queue("dequeue"), row_notification("Ln"))
        peer = self.wake()
        self.assertIsNone(peer.woken_by)

    def test_a_stopped_notice_row_is_not_a_cause(self):
        self.late_completion_send("Ls")
        self.jl(row_notification("old1", status="stopped"), row_assistant("x"))
        peer = self.wake()
        self.assertIsNone(peer.woken_by)

    def test_unreadable_or_too_large_file_keeps_the_stream_fields(self):
        # No session file at all: the close reads nothing and fails nothing.
        sid = self.send(started("Lu"), notified("Lu"), result("placeholder"))
        self.assertFalse(self.rt._jsonl_path.exists())
        woke = self.wake()
        self.assertIsNone(woke.woken_by)
        # Too large: the stream-known fields stay as registered.
        sid2 = self.send(started("Lv"), result("placeholder"))
        self.jl(row_notification("Lv"), row_notification("Lu"), row_assistant("woke"))
        with patch.object(RT, "_BOOKKEEPING_SCAN_LIMIT", 16):
            woke2 = self.wake(notified("Lv"))
        self.assertEqual((woke2.woken_by, woke2.continues_task), (["Lv"], sid2))
        self.assertNotEqual(sid, sid2)

    def test_reader_function_bounds(self):
        path = Path(HOME.name) / f"direct-{uuid.uuid4().hex}.jsonl"
        self.assertIsNone(RT.woken_turn_notifications(path, 0))  # missing file
        rows = [row_assistant("prev"), row_folded("F"), row_meta(), row_notification("A"),
                row_notification("B", status="failed"), row_peer(), row_assistant("turn"),
                row_notification("NEXT")]
        path.write_text("".join(json.dumps(r) + "\n" for r in rows) + '{"type": "user", "trunc',
                        encoding="utf-8")
        self.assertEqual(RT.woken_turn_notifications(path, 0), ["A", "B"])
        self.assertEqual(RT.woken_turn_notifications(path, 7), ["A", "B"])  # starts mid-row
        self.assertIsNone(RT.woken_turn_notifications(path, 0, limit=100))
        # A turn whose first assistant row isn't written yet: what is there.
        path.write_text(json.dumps(row_notification("C")) + "\n", encoding="utf-8")
        self.assertEqual(RT.woken_turn_notifications(path, 0), ["C"])

    def test_a_task_id_quoted_in_the_result_is_not_a_cause(self):
        # Only the notification's own (first) <task-id>: a background agent's
        # <result> can quote another notification.
        row = row_notification("OWN")
        row["message"]["content"] = row["message"]["content"].replace(
            "</task-notification>", "<result>it said <task-id>QUOTED</task-id> earlier</result>\n"
                                    "</task-notification>")
        path = Path(HOME.name) / f"quoted-{uuid.uuid4().hex}.jsonl"
        path.write_text(json.dumps(row) + "\n" + json.dumps(row_assistant("turn")) + "\n", encoding="utf-8")
        self.assertEqual(RT.woken_turn_notifications(path, 0), ["OWN"])
        # The same in a list-of-blocks content.
        row["message"]["content"] = [{"type": "text", "text": row["message"]["content"]}]
        path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        self.assertEqual(RT.woken_turn_notifications(path, 0), ["OWN"])

OLD_SEND = {
    "task_id": "00000000-0000-4000-8000-00000000a001", "pair_name": None, "message": "review it",
    "status": "done", "started_at": "2026-12-01T01:31:30.502627",
    "finished_at": "2026-12-01T01:33:13.628430",
    "result": {"name": None, "response": "The workflow is still running.", "session_id": "s-1",
               "model_used": "claude-opus-5-5", "cost_usd": 1.5, "duration_ms": 98963,
               "permission_denials": [], "cache_read_tokens": 0, "log_path": "main.log",
               "log_line_start": 1, "log_line_end": 9, "subagent_logs": [],
               "background_launches": ["workflow", "bash"], "self_woken_completed": [],
               "terminal_reason": "completed", "backend": "claude", "guardian_notes": [],
               "notes": [], "billing": "plan"},
    "recovery_attempts": 0, "queued": False, "activity_seq": 148,
}
OLD_WOKEN = {
    "task_id": "00000000-0000-4000-8000-00000000a002", "pair_name": None,
    "message": AT.SELF_WOKEN_MESSAGE, "status": "done",
    "started_at": "2026-12-01T01:37:51.340812", "finished_at": "2026-12-01T01:38:31.958146",
    "result": {**OLD_SEND["result"], "response": "Verdict: ship.", "background_launches": [],
               "log_line_start": 10, "log_line_end": 20},
    "recovery_attempts": 0, "queued": False, "activity_seq": 168,
}


class DisplayTests(LinkCase):
    def write_old(self, record) -> str:
        data = json.loads(json.dumps(record))
        data["pair_name"] = data["result"]["name"] = self.pair
        data["owner_pid"] = os.getpid()
        (R.async_dir()).mkdir(parents=True, exist_ok=True)
        (R.async_dir() / f"{data['task_id']}.json").write_text(json.dumps(data), encoding="utf-8")
        return data["task_id"]

    def test_h_old_records_load_and_display_unchanged(self):
        for record in (OLD_SEND, OLD_WOKEN):
            tid = self.write_old(record)
            state = AT.load_task(tid)
            self.assertIsNone(state.woken_by)
            self.assertIsNone(state.continues_task)
            self.assertIsNone(state.result.background_launch_ids)
            self.assertIsNone(S._self_woken_link_line(state))
            shown = self.poll(tid)
            with patch.object(S, "_self_woken_link_line", lambda st: None):
                before = self.poll(tid)  # the render without the new line
            self.assertEqual(shown, before)
            self.assertNotIn("woken by", shown)
            verbose = json.loads(tool(S.pair_poll)(tid, verbose=True))
            for key in ("woken_by", "continues_task"):
                self.assertNotIn(key, verbose)
            self.assertNotIn("background_launch_ids", verbose["result"])
            # A load/save round trip keeps the old shape (exclude_none).
            AT._save(state)
            self.assertFalse({"woken_by", "continues_task"} & set(self.raw(tid)))
            self.assertNotIn("background_launch_ids", self.raw(tid)["result"])

    def test_i_pair_poll_shows_the_link(self):
        sid = self.send(started("wf1", kind="local_workflow"), result("placeholder"))
        woke = self.wake(notified("wf1"), launches=[started("bz2")])
        out = self.poll(woke.task_id)
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("(SELF-WOKEN turn"), lines[0])
        self.assertIn(f"  continues send {sid[:8]} (woken by wf1)", lines)
        # The send itself gets no such line.
        self.assertNotIn("continues", self.poll(sid))
        # A running self-woken turn shows it too.
        self.feed(notified("bz2"), INIT, assistant("again"))
        running = self.rt._implicit_task
        self.assertIn(f"  continues send {sid[:8]} (woken by bz2)", self.poll(running.task_id).splitlines())
        self.feed(result("again"))

    def test_i2_woken_by_only_and_a_self_woken_root(self):
        self.send(started("A3"), result("one"))
        self.send(started("B3"), result("two"))
        woke = self.wake(notified("A3"), notified("B3"), launches=[started("C3")])
        self.assertIn("  woken by A3, B3", self.poll(woke.task_id).splitlines())
        nxt = self.wake(notified("C3"))
        self.assertEqual(nxt.continues_task, woke.task_id)
        self.assertIn(f"  continues self-woken turn {woke.task_id[:8]} (woken by C3)",
                      self.poll(nxt.task_id).splitlines())
        verbose = json.loads(tool(S.pair_poll)(nxt.task_id, verbose=True))
        self.assertEqual((verbose["woken_by"], verbose["continues_task"]), (["C3"], woke.task_id))
        # v0.28: polling that root shows the turn continuing it, and calls
        # the root what it is, never "this send".
        root = self.poll(woke.task_id)
        self.assertTrue(root.startswith("⏩ CONTINUED: this self-woken turn launched background work"),
                        root[:120])
        self.assertIn("━━━ this self-woken turn's own reply (it ended while background work was still "
                      "out) ━━━", root)
        self.assertNotIn("this send", root)
        self.assertIn(f"pair_poll('{woke.task_id}') shows that self-woken turn",
                      self.poll(nxt.task_id))


if __name__ == "__main__":
    unittest.main()
