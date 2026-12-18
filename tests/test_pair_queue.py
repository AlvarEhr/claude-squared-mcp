"""pair_queue (list, edit, cancel a pair's queued sends), offline: no model
calls, all package state in a fresh home. Covers the delivery-side re-read
(fake adapter, the warm Claude runtime and a one-shot override send), the
edit/delivery race in both orders, cancel, an owner in another process,
every refusal, the manager note on edited text, the record's history, the
listing, a Codex send, old records, and the warm runtime's main.log line
counter after another process appended."""
import asyncio
from contextlib import ExitStack
from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import queue
import subprocess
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
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="queue-", ignore_cleanup_errors=True)
# Isolation BEFORE importing the package: the import runs an orphan sweep.
os.environ["CLAUDE_HOME"] = str(Path(HOME.name) / "claude")
os.environ["CODEX_HOME"] = str(Path(HOME.name) / "codex")
os.environ.pop("CLAUDE_CONFIG_DIR", None)
sys.path.insert(0, str(ROOT / "src"))
from claude_squared import async_tasks as A  # noqa: E402
from claude_squared import models as M  # noqa: E402
from claude_squared import manager_messages as MM  # noqa: E402
from claude_squared import registry as R  # noqa: E402
from claude_squared import runtime as RT  # noqa: E402
from claude_squared import server as S  # noqa: E402
from claude_squared.adapters import claude as CL  # noqa: E402
from claude_squared.adapters.claude import ClaudeAdapter  # noqa: E402
from claude_squared.errors import CANCELLED_WHILE_QUEUED, PairError  # noqa: E402
from claude_squared.models import AsyncTaskState, PairSpec, SendResult  # noqa: E402

TIME = r"\[\d\d:\d\d:\d\d\]"


def tool(value):
    return getattr(value, "fn", value)


def lines_of(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


class FakeAdapter:
    """A non-Claude adapter: the runner promotes and re-reads the text itself."""

    def __init__(self):
        self.calls: list[str] = []

    def send(self, current, message, **kwargs):
        self.calls.append(message)
        return SendResult(name=current.name, session_id=current.session_id, response=message,
                          model_used="m", cost_usd=0, duration_ms=1)


class QueueCase(unittest.TestCase):
    backend = "claude"

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.name = "q-" + uuid.uuid4().hex[:8]
        self.cwd = Path(HOME.name) / "work"
        self.cwd.mkdir(exist_ok=True)
        fields = dict(model="gpt-5.5") if self.backend == "codex" else {}
        R.add_pair(PairSpec(name=self.name, session_id=str(uuid.uuid4()), cwd=str(self.cwd),
                            backend=self.backend, **fields))
        self.adapter = FakeAdapter()
        self.stack.enter_context(patch.object(S, "_adapter_for", return_value=self.adapter))
        self.stack.enter_context(patch.object(S.runtime_mod, "registry", return_value=SimpleNamespace(
            get_or_none=lambda name: None, evict=lambda *a, **k: [])))
        self.stack.enter_context(patch.object(MM, "manager_peer", return_value=None))
        self.log = R.logs_dir() / self.name / "main.log"

    def queue_send(self, message="original text"):
        """pair_send_async under a held pair lock: the send stays queued."""
        before = set(A.list_running_task_ids_for_pair(self.name))
        tool(S.pair_send_async)(self.name, message)
        new = set(A.list_running_task_ids_for_pair(self.name)) - before
        self.assertEqual(len(new), 1)
        tid = new.pop()
        self.assertTrue(A.load_task(tid).queued)
        return tid

    def finished(self, tid):
        """The final record, once the owner's worker has saved it (its
        in-memory state goes last; a waiter may already have dropped the
        task's event)."""
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with A._states_guard:
                gone = tid not in A._local_states
            if gone:
                return A.load_task(tid)  # takes _states_guard itself
            time.sleep(0.01)
        self.fail("the worker never finished")

    def foreign(self, message="queued elsewhere", **fields):
        now = datetime.utcnow()
        data = dict(task_id=str(uuid.uuid4()), pair_name=self.name, message=message, status="running",
                    started_at=now, owner_pid=os.getppid(), queued=True, queue_editable=True)
        data.update(fields)
        state = AsyncTaskState(**data)
        A._save(state)
        return state

    def refused(self, pattern, *args, **kwargs):
        with self.assertRaisesRegex(PairError, pattern):
            tool(S.pair_queue)(self.name, *args, **kwargs)


class EditAndCancelTests(QueueCase):
    def test_edit_before_delivery_delivers_the_edited_text_and_keeps_history(self):
        with S._with_pair_lock(self.name):
            tid = self.queue_send("original text")
            t0 = datetime.utcnow()
            out = tool(S.pair_queue)(self.name, tid[:8], message="first edit")
            self.assertIn(f"Edited queued send {tid} for '{self.name}' (edit 1)", out)
            tool(S.pair_queue)(self.name, tid, message="second\nedit")
            t1 = datetime.utcnow()
            listing = tool(S.pair_queue)(self.name)
            self.assertRegex(listing, rf"\n- {tid} \| age \d+s \| owner this process \| editable \| "
                                      rf"edits 2 \| second / edit\n")
        done = A.wait_for_task(tid, 5)
        self.assertEqual(done.status, "done")
        self.assertEqual(self.adapter.calls, ["second\nedit"])
        record = self.finished(tid)
        self.assertEqual(record.message, "second\nedit")
        self.assertEqual(record.original_message, "original text")
        self.assertEqual([(e.preview, e.length) for e in record.message_edits],
                         [("first edit", 10), ("second\nedit", 11)])
        for edit in record.message_edits:
            self.assertTrue(t0 <= edit.at <= t1)
        self.assertTrue(record.queue_editable)
        self.assertFalse(record.queued)
        log = lines_of(self.log)
        self.assertRegex(log[0], rf"^{TIME} \[queue-edit {tid}\] first edit$")
        self.assertRegex(log[1], rf"^{TIME} \[queue-edit {tid}\] second / edit$")

    def test_edit_history_keeps_previews_so_the_record_stays_small(self):
        # 2026-12-11: full-text edits of a ~16 KiB message pushed the task
        # file past the Pairs pane's 64 KiB read cap. Only the original and
        # the current text are kept in full.
        original = "o" * 16384
        edits = [c * 16384 for c in "abc"]
        state = self.foreign(original)
        for text in edits:
            tool(S.pair_queue)(self.name, state.task_id, message=text)
        record = A.load_task(state.task_id)
        self.assertEqual(record.original_message, original)
        self.assertEqual(record.message, edits[-1])
        self.assertEqual([(e.preview, e.length) for e in record.message_edits],
                         [(t[:M.QUEUE_EDIT_PREVIEW_CHARS], len(t)) for t in edits])
        size = A._task_path(state.task_id).stat().st_size
        self.assertLess(size, 40 * 1024)

    def test_a_record_with_full_text_edits_still_loads(self):
        state = self.foreign("x")
        path = A._task_path(state.task_id)
        data = json.loads(path.read_text(encoding="utf-8"))
        data["message_edits"] = [{"at": datetime.utcnow().isoformat(), "message": "y" * 500}]
        path.write_text(json.dumps(data), encoding="utf-8")
        edit = A.load_task(state.task_id).message_edits[0]
        self.assertEqual((edit.preview, edit.length), ("y" * M.QUEUE_EDIT_PREVIEW_CHARS, 500))

    def test_cancel_drops_the_send_and_it_reads_stopped(self):
        with S._with_pair_lock(self.name):
            tid = self.queue_send()
            A._get_or_create_event(tid)
            out = tool(S.pair_queue)(self.name, tid, cancel=True)
            self.assertIn(f"Cancelled queued send {tid}", out)
            record = A.load_task(tid)
            self.assertEqual((record.status, record.error), ("stopped", CANCELLED_WHILE_QUEUED))
            self.assertIsNotNone(record.cancelled_at)
            self.assertIn("No queued sends", tool(S.pair_queue)(self.name))
            self.refused("already cancelled at", tid, cancel=True)
            # The owner's in-memory copy says so too: a stop no longer sees it.
            self.assertNotIn(tid, A.local_running_tasks(self.name))
        record = self.finished(tid)
        self.assertEqual(self.adapter.calls, [])
        self.assertEqual((record.status, record.error), ("stopped", CANCELLED_WHILE_QUEUED))
        self.assertIsNone(record.execution_started_at)
        self.assertEqual(record.finished_at, record.cancelled_at)
        self.assertRegex(lines_of(self.log)[-1], rf"^{TIME} \[queue-cancel {tid}\]$")
        self.assertFalse((A.async_dir() / f"{tid}.cancel").exists(), "the owner cleared its cancel file")

    def test_edit_racing_delivery_edit_first(self):
        # The edit holds the control lock first: the promotion waits for it
        # and delivers the edited text.
        inside, release, promoting = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real_edit, real_promote = A.edit_queued_task, A.mark_task_executing

        def slow_edit(state, message, at):
            inside.set()
            self.assertTrue(release.wait(5))
            real_edit(state, message, at)

        def promote(task_id):
            promoting.set()
            real_promote(task_id)
        errors = []
        with patch.object(A, "edit_queued_task", slow_edit), patch.object(A, "mark_task_executing", promote):
            with S._with_pair_lock(self.name):
                tid = self.queue_send("original")
                editor = threading.Thread(target=lambda: self.capture(errors, tid, "edited"))
                editor.start()
                self.assertTrue(inside.wait(5))
            self.assertTrue(promoting.wait(5))
            time.sleep(0.3)
            self.assertEqual(self.adapter.calls, [], "delivery waited for the edit")
            release.set()
            editor.join(5)
            self.assertEqual(A.wait_for_task(tid, 5).status, "done")
        self.assertEqual(errors, [None])
        self.assertEqual(self.adapter.calls, ["edited"])

    def test_edit_racing_delivery_delivery_first(self):
        # The promotion holds the control lock first: the edit waits for it
        # and is refused as delivered; the original text is delivered whole.
        saving, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real_save = A._save
        target: list[str] = []

        def stalled_save(state):
            if target and state.task_id == target[0] and not state.queued and not saving.is_set():
                saving.set()
                self.assertTrue(release.wait(5))
            real_save(state)
        errors = []
        with patch.object(A, "_save", stalled_save):
            with S._with_pair_lock(self.name):
                tid = self.queue_send("original")
                target.append(tid)
            self.assertTrue(saving.wait(5))
            editor = threading.Thread(target=lambda: self.capture(errors, tid, "edited"))
            editor.start()
            time.sleep(0.3)
            self.assertTrue(editor.is_alive(), "the edit waits for the promotion's lock")
            release.set()
            editor.join(5)
            self.assertEqual(A.wait_for_task(tid, 5).status, "done")
        self.assertEqual(len(errors), 1)
        # Refused either way; which wording depends on how far the delivery got
        # before the edit took the lock (a slow CI runner can finish the fake
        # send first: "already finished").
        self.assertRegex(str(errors[0]), r"already delivered at \d\d:\d\d:\d\d; use pair_send_async\(.*\) — it joins "
                                         r"the running turn by default|already finished \(done\)")
        self.assertEqual(self.adapter.calls, ["original"])
        record = self.finished(tid)
        self.assertIsNone(record.message_edits)
        self.assertEqual(record.message, "original")
        self.assertFalse(any("queue-edit" in l for l in lines_of(self.log)))

    def test_a_blocking_send_cancelled_while_queued_says_so(self):
        now = datetime.utcnow()
        final = AsyncTaskState(task_id="t", pair_name=self.name, message="m", status="stopped", started_at=now,
                               error=CANCELLED_WHILE_QUEUED, cancelled_at=now, queued=True)
        with S._with_pair_lock(self.name), patch.object(A, "wait_for_task", return_value=final):
            out = asyncio.run(tool(S.pair_send)(self.name, "do X"))
            tid = A.list_running_task_ids_for_pair(self.name)[0]
            tool(S.pair_queue)(self.name, tid, cancel=True)  # the real one, so nothing is delivered
        self.assertIn(f"pair_send to '{self.name}' was cancelled while queued (pair_queue", out)
        self.assertNotIn("pair_stop", out)
        self.finished(tid)
        self.assertEqual(self.adapter.calls, [])

    def capture(self, errors, tid, message):
        try:
            tool(S.pair_queue)(self.name, tid, message=message)
        except Exception as exc:
            errors.append(exc)
        else:
            errors.append(None)


class CrossProcessTests(QueueCase):
    def run_foreign(self, *argv):
        code = ("import sys; from claude_squared import server as S; f = getattr(S.pair_queue, 'fn', S.pair_queue); "
                "name, tid, text = sys.argv[1:4]; "
                "print(f(name, tid, cancel=True) if text == '--cancel' else f(name, tid, message=text))")
        result = subprocess.run([sys.executable, "-B", "-c", code, *argv],
                                env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
                                capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_another_process_edits_and_the_owner_delivers_the_edit(self):
        with S._with_pair_lock(self.name):
            tid = self.queue_send("original")
            out = self.run_foreign(self.name, tid, "edited elsewhere")
            self.assertIn(f"Edited queued send {tid}", out)
        self.assertEqual(A.wait_for_task(tid, 5).status, "done")
        self.assertEqual(self.adapter.calls, ["edited elsewhere"])
        record = self.finished(tid)
        self.assertEqual((record.original_message, record.message), ("original", "edited elsewhere"))
        self.assertEqual(len(record.message_edits), 1)
        self.assertRegex(lines_of(self.log)[-1], rf"^{TIME} \[queue-edit {tid}\] edited elsewhere$")

    def test_another_process_cancels_and_the_owner_never_delivers(self):
        with S._with_pair_lock(self.name):
            tid = self.queue_send("original")
            A._get_or_create_event(tid)
            out = self.run_foreign(self.name, tid, "--cancel")
            self.assertIn(f"Cancelled queued send {tid}", out)
        record = self.finished(tid)
        self.assertEqual(self.adapter.calls, [])
        # The owner's worker recorded a plain stop; its final save adopted
        # the cancel from the record instead of overwriting it.
        self.assertEqual((record.status, record.error), ("stopped", CANCELLED_WHILE_QUEUED))
        self.assertIsNotNone(record.cancelled_at)
        self.assertRegex(lines_of(self.log)[-1], rf"^{TIME} \[queue-cancel {tid}\]$")

    def test_an_edit_from_another_process_survives_a_queued_failure(self):
        # The send fails before delivery (the server is shutting down); the
        # owner's final save keeps the edit made by the other process.
        with S._with_pair_lock(self.name):
            tid = self.queue_send("original")
            self.run_foreign(self.name, tid, "edited elsewhere")
            self.stack.enter_context(patch.object(S.runtime_mod, "refuse_if_shutting_down",
                                                  side_effect=PairError("NOT DELIVERED — test")))
        record = self.finished(tid)
        self.assertEqual(record.status, "failed")
        self.assertEqual((record.original_message, record.message), ("original", "edited elsewhere"))


class RefusalTests(QueueCase):
    def test_argument_refusals(self):
        self.refused("Pass one of message", "abc", message="x", cancel=True)
        self.refused("Pass the queued send's task_id", message="x")
        self.refused("Pass the queued send's task_id", cancel=True)
        self.refused("Pass message='...'", "abc")
        self.refused("must not be empty", "abc", message="  \n ")
        self.refused("must not start with", "abc", message=A.SELF_WOKEN_MESSAGE + " x")
        self.refused(r"No queued send nope-nope; a steer has no task of its own — it joined the running turn\.",
                     "nope-nope", cancel=True)
        with self.assertRaises(PairError):
            tool(S.pair_queue)("no-such-pair-" + uuid.uuid4().hex[:6])

    def test_ambiguous_prefix(self):
        a = self.foreign(task_id="abcd1234-0000-0000-0000-000000000001")
        self.foreign(task_id="abcd1234-0000-0000-0000-000000000002")
        self.refused("ambiguous", "abcd", cancel=True)
        self.refused("ambiguous", "abcd1234-0000", cancel=True)
        tool(S.pair_queue)(self.name, a.task_id, message="exact id still works")

    def test_task_state_refusals(self):
        other = self.foreign()
        other.pair_name = "someone-else"
        A._save(other)
        self.refused(f"belongs to pair 'someone-else', not '{self.name}'", other.task_id, cancel=True)

        done = self.foreign(status="done")
        self.refused(r"already finished \(done\)", done.task_id, message="x")

        started = datetime.utcnow()
        executing = self.foreign(queued=False, execution_started_at=started)
        self.refused(r"already delivered at \d\d:\d\d:\d\d; use pair_send_async\('" + self.name
                     + r"', \.\.\.\) — it joins the running turn by default", executing.task_id, message="x")

        compaction = self.foreign(message="/compact", queue_editable=None)
        self.refused("not an editable send: compaction, self-woken, or queued by a server from before "
                     "pair_queue — restart that server", compaction.task_id, cancel=True)

        woken = A.register_external_task(self.name, A.SELF_WOKEN_MESSAGE)
        self.addCleanup(A.finalize_external_task, woken, status="done")
        self.refused("not an editable send", woken.task_id, message="x")

        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(30)
        orphan = self.foreign(owner_pid=proc.pid)
        self.refused(rf"MCP server \(pid {proc.pid}\) has exited; the send was never delivered and will read "
                     "NOT DELIVERED", orphan.task_id, message="x")
        listing = tool(S.pair_queue)(self.name)
        self.assertRegex(listing, rf"- {orphan.task_id} \| .*owner pid {proc.pid} \(exited: it will read "
                                  r"NOT DELIVERED\) \| not editable \|")
        # Nothing above changed a record or wrote a log line.
        self.assertFalse(lines_of(self.log))
        for state in (done, executing, compaction, orphan):
            self.assertIsNone(A.load_task(state.task_id).message_edits)

    def test_a_steer_returns_the_running_task_which_is_delivered(self):
        # pair_send_async(steer=True) hands back the RUNNING task's id.
        running = self.foreign(queued=False, execution_started_at=datetime.utcnow(), owner_pid=os.getpid())
        self.refused("already delivered", running.task_id, message="more")

    def test_an_old_record_without_the_new_fields_loads_and_is_not_editable(self):
        tid = str(uuid.uuid4())
        raw = {"task_id": tid, "pair_name": self.name, "message": "from an old server", "status": "running",
               "started_at": datetime.utcnow().isoformat(), "owner_pid": os.getppid(), "queued": True}
        (A.async_dir() / f"{tid}.json").write_text(json.dumps(raw), encoding="utf-8")
        state = A.load_task(tid)
        self.assertIsNone(state.queue_editable)
        self.assertIsNone(state.message_edits)
        self.refused("not an editable send", tid, message="x")
        self.refused("not an editable send", tid, cancel=True)
        self.assertIn(f"- {tid} | ", tool(S.pair_queue)(self.name))
        self.assertIn("| not editable | edits 0 | from an old server", tool(S.pair_queue)(self.name))

    def test_a_held_control_lock_is_reported_busy(self):
        held, done = threading.Event(), threading.Event()
        self.addCleanup(done.set)
        state = self.foreign()

        def hold():
            with A.control_lock(self.name):
                held.set()
                done.wait(5)
        holder = threading.Thread(target=hold)
        holder.start()
        self.assertTrue(held.wait(5))
        with patch.object(S, "_QUEUE_LOCK_TIMEOUT_S", 0.2):
            self.refused(f"Pair '{self.name}' is busy", state.task_id, message="x")
        done.set()
        holder.join(5)

    def test_compaction_and_its_runner_are_not_editable(self):
        # The runner waits, as a real one waits for the pair lock: one that
        # returned at once could finish the task before the refusal under load.
        release = threading.Event()
        with S._with_pair_lock(self.name):
            task = A.start_task(self.name, "/compact", lambda tid: release.wait(5) and None, queued=True)
            try:
                self.assertIsNone(A.load_task(task.task_id).queue_editable)
                self.refused("not an editable send", task.task_id, message="x")
            finally:
                release.set()
        A.wait_for_task(task.task_id, 5)


class ListingTests(QueueCase):
    def test_listing_is_oldest_first_with_owner_age_edits_and_preview(self):
        self.assertEqual(tool(S.pair_queue)(self.name),
                         f"No queued sends for '{self.name}' (nothing is waiting to be delivered).")
        old = self.foreign(message="from another server " + "x" * 200)
        time.sleep(0.02)
        with S._with_pair_lock(self.name):
            tid = self.queue_send("local one")
            tool(S.pair_queue)(self.name, tid, message="local, edited")
            self.foreign(queued=False, execution_started_at=datetime.utcnow())  # running: not listed
            lines = tool(S.pair_queue)(self.name).splitlines()
            tool(S.pair_queue)(self.name, tid, cancel=True)
        self.assertEqual(lines[0], f"Queued sends for '{self.name}' (2, not yet delivered; each is delivered "
                                   "when it takes the pair's lock, roughly in this order):")
        self.assertRegex(lines[1], rf"^- {old.task_id} \| age \d+s \| owner pid {os.getppid()} \| "
                                   r"editable \| edits 0 \| from another server x+…$")
        self.assertLessEqual(len(lines[1].split(" | ")[-1]), S._QUEUE_PREVIEW_CHARS + 1)
        self.assertRegex(lines[2], rf"^- {tid} \| age \d+s \| owner this process \| editable \| edits 1 \| "
                                   r"local, edited$")
        self.assertEqual(lines[3], f"Edit: pair_queue('{self.name}', task_id, message='...'). "
                                   f"Cancel: pair_queue('{self.name}', task_id, cancel=True). "
                                   f"Steer into the running turn now: pair_queue('{self.name}', task_id, "
                                   f"send_now=True).")
        self.finished(tid)

    def test_age_format(self):
        now = datetime.utcnow()
        for delta, text in ((timedelta(seconds=7), "7s"), (timedelta(minutes=3, seconds=5), "3m05s"),
                            (timedelta(hours=2, minutes=4, seconds=59), "2h04m")):
            with self.subTest(text=text):
                with patch.object(S, "datetime", SimpleNamespace(utcnow=lambda: now)):
                    self.assertEqual(S._queue_age(now - delta), text)


class CodexTests(QueueCase):
    backend = "codex"

    def test_a_queued_codex_send_delivers_its_edit(self):
        with S._with_pair_lock(self.name):
            tid = self.queue_send("original")
            tool(S.pair_queue)(self.name, tid, message="edited for codex")
        self.assertEqual(A.wait_for_task(tid, 5).status, "done")
        self.assertEqual(self.adapter.calls, ["edited for codex"])


class ClaudeDeliveryTests(unittest.TestCase):
    """The Claude adapter promotes and re-reads the text itself."""

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.spec = PairSpec(name="qc-" + uuid.uuid4().hex[:8], session_id=str(uuid.uuid4()), model="haiku",
                             cwd=str(Path(HOME.name)))
        R.add_pair(self.spec)
        self.log = R.logs_dir() / self.spec.name / "main.log"

    def queued_record(self, message):
        state = AsyncTaskState(task_id=str(uuid.uuid4()), pair_name=self.spec.name, message=message,
                               status="running", started_at=datetime.utcnow(), owner_pid=os.getpid(),
                               queued=True, queue_editable=True)
        A._save(state)
        return state.task_id

    def test_warm_runtime_delivers_and_logs_the_edit_and_resyncs_its_counter(self):
        rt = RT.PairRuntime(self.spec, ClaudeAdapter())
        rt.proc = SimpleNamespace(stdin=io.BytesIO(), poll=lambda: None)
        self.stack.enter_context(patch.object(RT.subprocess, "Popen", side_effect=AssertionError("No live CLI")))
        rt._append_main_log_line("[10:00:00] an earlier line")
        tid = self.queued_record("original")
        # No runtime is registered in this process, so the edit's line is a
        # direct append, as from another MCP server: the counter is behind.
        with patch.object(RT, "_REGISTRY", None):
            tool(S.pair_queue)(self.spec.name, tid, message="edited\nwarm")
        self.assertEqual(rt._main_log_lines, 1)
        finished = queue.Queue()

        def run():
            try:
                finished.put(rt.send("original", timeout_seconds=5, task_id=tid))
            except Exception as exc:
                finished.put(exc)
        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.monotonic() + 3
        while not (rt._current_scope and rt._current_scope.input_sent) and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertIsNotNone(rt._current_scope)
        frame = json.loads(rt.proc.stdin.getvalue().splitlines()[-1])
        self.assertEqual(frame["message"]["content"], "edited\nwarm")
        ev = dict(type="result", subtype="success", result="final", duration_ms=100, total_cost_usd=1.0,
                  user_message_uuids=[rt._current_scope.payload_uuid])
        raw = json.dumps(ev)
        if rt._on_event_for_log(raw) is not False:
            rt._stdout_q.put(raw)
        thread.join(3)
        out = finished.get_nowait()
        self.assertIsInstance(out, dict)
        lines = lines_of(self.log)
        self.assertEqual(len(lines), rt._main_log_lines, "the turn's open recounted the foreign line")
        scope = out["_log_scope"]
        self.assertEqual(scope["start_line"], 3)
        turn = lines[scope["start_line"] - 1:scope["end_line"]]
        self.assertRegex(turn[0], rf"^{TIME} \[send {tid}\] edited / warm$")
        self.assertRegex(lines[1], rf"^{TIME} \[queue-edit {tid}\] edited / warm$")
        self.assertFalse(A.load_task(tid).queued)

    def one_shot(self, original, edited, note_peer=True):
        """A per-call override send (one-shot process) through the real
        runner, edited while queued; returns (argv prompt, task id)."""
        argv: list[list[str]] = []
        reply = json.dumps({"result": "ok", "session_id": self.spec.session_id}).encode()

        def fake_run(cmd, *args, **kwargs):
            argv.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout=reply, stderr=b"")
        peer = MM.ManagerPeer(name="repo-04", address="repo-04", uds="uds:/tmp/x", session_id="mgr-sid")
        self.stack.enter_context(patch.object(MM, "manager_peer", return_value=peer if note_peer else None))
        self.stack.enter_context(patch.object(ClaudeAdapter, "session_exists", return_value=True))
        self.stack.enter_context(patch.object(CL, "_claude_executable", return_value="fixture-claude"))
        self.stack.enter_context(patch.object(CL.subprocess, "run", side_effect=fake_run))
        self.stack.enter_context(patch.object(RT, "_REGISTRY", None))
        with S._with_pair_lock(self.spec.name):
            runner = S._build_send_runner(self.spec.name, original, hard_timeout_seconds=None,
                                          override_model="sonnet", override_effort=None,
                                          override_permission_mode=None, manager_note=True)
            task = A.start_task(self.spec.name, original, runner, queued=True, editable=True)
            tool(S.pair_queue)(self.spec.name, task.task_id, message=edited)
        done = A.wait_for_task(task.task_id, 10)
        self.assertEqual(done.status, "done", done.error)
        self.assertEqual(len(argv), 1)
        cmd = argv[0]
        return cmd[cmd.index("-p") + 1], task.task_id

    def key(self):
        return R.get_pair(self.spec.name).manager_note_key

    def test_one_shot_send_delivers_and_logs_the_edit(self):
        prompt, tid = self.one_shot("original", "edited one-shot", note_peer=False)
        self.assertEqual(prompt, "edited one-shot")
        self.assertRegex(lines_of(self.log)[-1],
                         rf"^{TIME} \[send {tid}\] \(one-shot, started \d\d:\d\d:\d\d\) edited one-shot$")

    def test_note_follows_an_edit_from_plain_to_slash(self):
        prompt, _ = self.one_shot("do X", "/review")
        self.assertEqual(prompt, "/review", "a command never carries the note")
        self.assertIsNone(self.key(), "no key stored: the next plain message is told")

    def test_note_follows_an_edit_from_slash_to_plain(self):
        prompt, _ = self.one_shot("/review", "do X")
        self.assertTrue(prompt.startswith("do X\n\n<claude-squared-note>"), prompt)
        self.assertEqual(self.key(), [self.spec.session_id, "mgr-sid", "repo-04"])


class MainLogCounterTests(unittest.TestCase):
    def setUp(self):
        self.spec = PairSpec(name="qm-" + uuid.uuid4().hex[:8], session_id=str(uuid.uuid4()), model="haiku")
        R.add_pair(self.spec)
        self.rt = RT.PairRuntime(self.spec, ClaudeAdapter())
        self.path = self.rt.main_log_path

    def resync(self):
        with self.rt._main_log_lock:
            self.rt._resync_main_log_locked()

    def test_no_foreign_line_no_recount(self):
        self.rt._append_main_log_line("[10:00:00] a")
        self.rt._append_main_log_line("[10:00:01] b\nc")
        with patch.object(RT.PairRuntime, "_count_lines_and_size", side_effect=AssertionError("recounted")):
            self.resync()
        self.assertEqual(self.rt._main_log_lines, 3)

    def test_a_foreign_line_between_turns_is_counted(self):
        self.rt._append_main_log_line("[10:00:00] a")
        RT.append_main_log(self.path, "[10:00:01] foreign")
        self.assertEqual(self.rt._main_log_lines, 1)
        self.resync()
        self.assertEqual(self.rt._main_log_lines, 2)

    def test_a_foreign_line_followed_by_our_own_is_still_counted(self):
        # Our next append sees the file grown past what we last wrote, so
        # the size alone matching after it must not hide the foreign line.
        self.rt._append_main_log_line("[10:00:00] a")
        RT.append_main_log(self.path, "[10:00:01] foreign")
        self.rt._append_main_log_line("[10:00:02] b")
        self.assertEqual(self.rt._main_log_lines, 2)
        self.resync()
        self.assertEqual(self.rt._main_log_lines, 3)
        self.assertEqual(len(lines_of(self.path)), 3)

    def test_a_runtime_registered_here_counts_the_queue_line_itself(self):
        self.rt._append_main_log_line("[10:00:00] a")
        with patch.object(RT, "_REGISTRY", SimpleNamespace(get_or_none=lambda name: self.rt)):
            RT.append_main_log_line(self.spec.name, RT.queue_cancel_log_line("t-1"))
        self.assertEqual(self.rt._main_log_lines, 2)
        self.assertFalse(self.rt._main_log_foreign)

    def test_count_matches_iteration_with_and_without_a_final_newline(self):
        self.path.write_bytes(b"a\r\nb\r\nc")
        self.assertEqual(RT.PairRuntime._count_lines_and_size(self.path), (3, 7))
        self.path.write_bytes(b"a\nb\n")
        self.assertEqual(RT.PairRuntime._count_lines_and_size(self.path), (2, 4))
        self.path.unlink()
        self.assertEqual(RT.PairRuntime._count_lines_and_size(self.path), (0, 0))


if __name__ == "__main__":
    unittest.main()
