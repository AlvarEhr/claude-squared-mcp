"""pair_queue(send_now=True) (v0.31): a queued send steered into the running
turn. Offline, no model calls, all package state in a fresh home. A fake
runtime stands in for the warm Claude / Codex app-server runtime's
steer(); the queued send's own worker is real (FakeAdapter delivers), so
the tests see whether it was delivered a second time. Covers the success
contract (``Sent now:`` naming the joined task, the record closed as done
with sent_now_into, main.log line, pair_poll / wait.py / hook / latest
task), every refusal (``Not sent:``, the send stays queued and later
delivers), the turn ending just then, an uncertain write (withdrawn), the
promotion race in both orders, a send owned by another MCP process, and
the blocking pair_send whose queued send was sent now."""
import asyncio
from contextlib import ExitStack
from datetime import datetime
import os
from pathlib import Path
import runpy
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
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="sendnow-", ignore_cleanup_errors=True)
# Isolation BEFORE importing the package: the import runs an orphan sweep.
os.environ["CLAUDE_HOME"] = str(Path(HOME.name) / "claude")
os.environ["CODEX_HOME"] = str(Path(HOME.name) / "codex")
os.environ.pop("CLAUDE_CONFIG_DIR", None)
sys.path.insert(0, str(ROOT / "src"))
from claude_squared import _auto_watch as H  # noqa: E402
from claude_squared import _wait_script as W  # noqa: E402
from claude_squared import activity as A_V  # noqa: E402
from claude_squared import async_tasks as A  # noqa: E402
from claude_squared import completion as N  # noqa: E402
from claude_squared import manager_messages as MM  # noqa: E402
from claude_squared import registry as R  # noqa: E402
from claude_squared import runtime as RT  # noqa: E402
from claude_squared import server as S  # noqa: E402
from claude_squared.errors import CLIError, PairError, SEND_NOW_UNCERTAIN, TaskStopped  # noqa: E402
from claude_squared.models import AsyncTaskState, PairSpec, SendResult  # noqa: E402

TIME = r"\[\d\d:\d\d:\d\d\]"


def tool(value):
    return getattr(value, "fn", value)


class FakeAdapter:
    def __init__(self):
        self.calls: list[str] = []

    def send(self, current, message, **kwargs):
        self.calls.append(message)
        return SendResult(name=current.name, session_id=current.session_id, response=message,
                          model_used="m", cost_usd=0, duration_ms=1)


class FakeRuntime:
    """steer() as the warm runtimes answer it: (joined task, note), (None,
    why), or an exception. Records whether the control lock was held."""

    def __init__(self, spec, outcome):
        self.spec = spec
        self.outcome = outcome
        self.calls: list[tuple[str, dict, bool]] = []

    def steer(self, message, **kwargs):
        self.calls.append((message, kwargs, A.control_lock(self.spec.name).is_locked))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    def active_task_ids(self):
        return {"x"}


class SendNowCase(unittest.TestCase):
    backend = "claude"
    backend_options: dict = {}

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.name = "sn-" + uuid.uuid4().hex[:8]
        cwd = Path(HOME.name) / "work"
        cwd.mkdir(exist_ok=True)
        fields = dict(model="gpt-5.5", backend_options=dict(self.backend_options)) if self.backend == "codex" else {}
        R.add_pair(PairSpec(name=self.name, session_id=str(uuid.uuid4()), cwd=str(cwd),
                            backend=self.backend, **fields))
        self.spec = R.get_pair(self.name)
        self.joined = str(uuid.uuid4())
        self.rt = FakeRuntime(self.spec, (self.joined, "Follow-up written to the running Claude turn"))
        self.runtimes = {self.name: self.rt}
        self.adapter = FakeAdapter()
        self.stack.enter_context(patch.object(S, "_adapter_for", return_value=self.adapter))
        self.stack.enter_context(patch.object(S.runtime_mod, "registry", return_value=SimpleNamespace(
            get_or_none=lambda name: self.runtimes.get(name), evict=lambda *a, **k: [])))
        self.stack.enter_context(patch.object(MM, "manager_peer", return_value=None))
        self.log = R.logs_dir() / self.name / "main.log"

    def queue_send(self, message="queued text", **kwargs):
        before = set(A.list_running_task_ids_for_pair(self.name))
        tool(S.pair_send_async)(self.name, message, steer=False, **kwargs)
        new = set(A.list_running_task_ids_for_pair(self.name)) - before
        self.assertEqual(len(new), 1)
        tid = new.pop()
        self.assertTrue(A.load_task(tid).queued)
        return tid

    def finished(self, tid):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with A._states_guard:
                gone = tid not in A._local_states
            if gone:
                return A.load_task(tid)
            time.sleep(0.01)
        self.fail("the worker never finished")

    def send_now(self, tid):
        return tool(S.pair_queue)(self.name, tid, send_now=True)

    def assert_not_sent_and_delivered_later(self, out, tid, why):
        self.assertTrue(out.startswith("Not sent: "), out)
        self.assertIn(why, out)
        self.assertTrue(out.endswith(f"Queued send {tid} stays queued."), out)
        record = A.load_task(tid)
        self.assertEqual((record.status, record.queued, record.sent_now_into), ("running", True, None))


class SuccessTests(SendNowCase):
    def test_sent_now_joins_the_running_task_and_is_never_delivered_again(self):
        with S._with_pair_lock(self.name):
            tid = self.queue_send("look at X too")
            out = self.send_now(tid[:8])
            self.assertTrue(out.startswith(f"Sent now: queued send {tid} joined running task {self.joined} "
                                           f"as a steer (Follow-up written to the running Claude turn)."), out)
            self.assertIn(f"pair_poll('{self.joined}')", out)
            # The record is closed before the pair lock frees.
            record = A.load_task(tid)
            self.assertEqual((record.status, record.sent_now_into, record.error), ("done", self.joined, None))
            self.assertIsNotNone(record.sent_now_at)
        # Exactly pair_send_async(steer=True): strict, no default-mode limits,
        # and written under the control lock.
        self.assertEqual(self.rt.calls, [("look at X too", {}, True)])
        record = self.finished(tid)
        self.assertEqual(self.adapter.calls, [])
        self.assertEqual((record.status, record.sent_now_into, record.result), ("done", self.joined, None))
        self.assertRegex(self.log.read_text(encoding="utf-8").splitlines()[-1],
                         rf"^{TIME} \[queue-send-now {tid} -> {self.joined}\]$")
        self.assertEqual(A.wait_for_task(tid, 1).status, "done")
        poll = tool(S.pair_poll)(tid)
        self.assertIn(f"sent now: pair_queue(send_now=True) delivered this queued send as a steer into running "
                      f"task {self.joined}", poll)
        self.assertIn("No queued sends", tool(S.pair_queue)(self.name))
        # A by-name lookup never lands on it: it has no reply.
        self.assertNotEqual(A.latest_task_id_for_pair(self.name), tid)

    def test_watchers_and_the_codex_callback_point_at_the_joined_task(self):
        with S._with_pair_lock(self.name):
            tid = self.queue_send("more")
            self.send_now(tid)
        self.finished(tid)
        script = W.install_wait_script(Path(HOME.name) / f"wait-{uuid.uuid4().hex[:8]}.py")
        reader = runpy.run_path(str(script))
        with patch("builtins.print") as output:
            self.assertEqual(reader["wait_task"](tid, tid, 1, .01, None, []), 0)
        printed = "\n".join(str(c.args[0]) for c in output.call_args_list if c.args)
        self.assertIn(f"task {tid[:8]} was sent now as a steer into running task {self.joined}; its reply "
                      f"arrives on that task: pair_poll('{self.joined}'). To keep waiting for it:\n  ", printed)
        self.assertIn(f" {self.name}", printed.split("To keep waiting for it:", 1)[1])
        self.assertNotEqual(reader["_latest_task_for_pair"](self.name), tid)
        notice = H._notice(R.pairs_dir(), self.name, 0, "", reader)
        self.assertNotIn(tid, notice)
        text = N._notice({"id": "n1", "pair": self.name, "tasks": [tid]}, [A.load_task(tid)], {}, "")
        self.assertIn(f"{tid}=done (sent now as a steer into {self.joined}; its reply is there)", text)
        self.assertIn(f"pair_poll(\"{self.joined}\")", text)

    def test_a_send_owned_by_another_process_is_sent_and_its_owner_adopts_it(self):
        now = datetime.utcnow()
        state = AsyncTaskState(task_id=str(uuid.uuid4()), pair_name=self.name, message="from elsewhere",
                               status="running", started_at=now, owner_pid=os.getppid(), queued=True,
                               queue_editable=True, send_overrides=[])
        A._save(state)
        out = self.send_now(state.task_id)
        self.assertTrue(out.startswith("Sent now: "), out)
        self.assertTrue(A.cancellation_requested(state.task_id))
        # Its owner's promotion finds the cancel file (or the record) and stops.
        with self.assertRaises(TaskStopped):
            A.mark_task_executing(state.task_id)
        record = A.load_task(state.task_id)
        self.assertEqual((record.status, record.sent_now_into), ("done", self.joined))
        A._clear_stopped(state.task_id)

    def test_a_failed_record_write_still_stops_the_worker(self):
        save = A._save

        def flaky(state):
            if state.sent_now_at is not None and not flaky.failed:
                flaky.failed = True
                raise OSError("disk full")
            save(state)

        flaky.failed = False
        with S._with_pair_lock(self.name):
            tid = self.queue_send("once only")
            with patch.object(A, "_save", flaky):
                out = self.send_now(tid)
            self.assertTrue(out.startswith("Sent now: "), out)
            self.assertIn("could not be updated (disk full); its worker was stopped", out)
        record = self.finished(tid)
        self.assertEqual(self.adapter.calls, [])
        self.assertEqual((record.status, record.sent_now_into), ("done", self.joined))

    def test_a_blocking_pair_send_sent_now_says_where_the_reply_is(self):
        now = datetime.utcnow()
        final = AsyncTaskState(task_id="t", pair_name=self.name, message="m", status="done", started_at=now,
                               sent_now_into=self.joined, sent_now_at=now, queued=True)
        with S._with_pair_lock(self.name), patch.object(A, "wait_for_task", return_value=final):
            out = asyncio.run(tool(S.pair_send)(self.name, "do X"))
            tid = A.list_running_task_ids_for_pair(self.name)[0]
            self.send_now(tid)  # the real one, so nothing is delivered
        self.assertIn(f"was sent now as a steer into running task {self.joined}", out)
        self.finished(tid)
        self.assertEqual(self.adapter.calls, [])


class RefusalTests(SendNowCase):
    def test_runtime_refusal_leaves_the_send_queued_and_it_delivers_later(self):
        self.rt.outcome = (None, "no send from this MCP server is running on the pair: it is idle")
        with S._with_pair_lock(self.name):
            tid = self.queue_send("later")
            out = self.send_now(tid)
            self.assert_not_sent_and_delivered_later(out, tid, "no send from this MCP server is running")
        self.assertEqual(self.finished(tid).status, "done")
        self.assertEqual(self.adapter.calls, ["later"])

    def test_the_turn_ending_just_then_leaves_it_queued(self):
        self.rt.outcome = RT.SteerNotDelivered("Turn ended before the follow-up was delivered")
        with S._with_pair_lock(self.name):
            tid = self.queue_send("late")
            out = self.send_now(tid)
            self.assert_not_sent_and_delivered_later(out, tid, "the running turn ended before it could be delivered")
        self.finished(tid)
        self.assertEqual(self.adapter.calls, ["late"])

    def test_an_uncertain_write_withdraws_the_send_so_it_is_not_delivered_twice(self):
        self.rt.outcome = CLIError("Steer delivery uncertain: broken pipe")
        with S._with_pair_lock(self.name):
            tid = self.queue_send("maybe")
            with self.assertRaisesRegex(PairError, rf"^Delivery uncertain: .*Queued send {tid} was withdrawn"):
                self.send_now(tid)
        record = self.finished(tid)
        self.assertEqual((record.status, record.error), ("stopped", SEND_NOW_UNCERTAIN))
        self.assertEqual(self.adapter.calls, [])

    def test_no_runtime_here(self):
        self.runtimes.clear()
        with S._with_pair_lock(self.name):
            tid = self.queue_send()
            out = self.send_now(tid)
            self.assert_not_sent_and_delivered_later(out, tid, "isn't running a turn for the pair")
        self.finished(tid)
        self.assertEqual(self.rt.calls, [])

    def test_another_session_runtime(self):
        self.rt.spec = self.spec.model_copy(update={"session_id": str(uuid.uuid4())})
        with S._with_pair_lock(self.name):
            tid = self.queue_send()
            self.assert_not_sent_and_delivered_later(self.send_now(tid), tid, "isn't running a turn")
        self.finished(tid)

    def test_overrides_and_old_records(self):
        with S._with_pair_lock(self.name):
            tid = self.queue_send(hard_timeout_seconds=600)
            self.assert_not_sent_and_delivered_later(self.send_now(tid), tid,
                                                     "queued with hard_timeout_seconds, which a steer")
            old = AsyncTaskState(task_id=str(uuid.uuid4()), pair_name=self.name, message="old", status="running",
                                 started_at=datetime.utcnow(), owner_pid=os.getppid(), queued=True,
                                 queue_editable=True)
            A._save(old)
            self.assert_not_sent_and_delivered_later(self.send_now(old.task_id), old.task_id,
                                                     "from before send_now")
        self.finished(tid)
        self.assertEqual(self.rt.calls, [])

    def test_task_state_refusals_say_not_sent(self):
        running = AsyncTaskState(task_id=str(uuid.uuid4()), pair_name=self.name, message="m", status="running",
                                 started_at=datetime.utcnow(), owner_pid=os.getpid(), queued=False,
                                 queue_editable=True, send_overrides=[])
        A._save(running)
        out = self.send_now(running.task_id)
        self.assertTrue(out.startswith(f"Not sent: Task {running.task_id} was already delivered"), out)
        out = tool(S.pair_queue)(self.name, str(uuid.uuid4()), send_now=True)
        self.assertTrue(out.startswith("Not sent: No queued send"), out)
        with self.assertRaisesRegex(PairError, "Pass one of message"):
            tool(S.pair_queue)(self.name, "abc", cancel=True, send_now=True)
        with self.assertRaisesRegex(PairError, "Pass the queued send's task_id"):
            tool(S.pair_queue)(self.name, send_now=True)
        self.assertEqual(self.rt.calls, [])

    def test_a_held_control_lock_is_reported_busy(self):
        with S._with_pair_lock(self.name):
            tid = self.queue_send()
            with A.control_lock(self.name), patch.object(S, "_QUEUE_LOCK_TIMEOUT_S", 0.2):
                holder = []
                t = threading.Thread(target=lambda: holder.append(self.send_now(tid)))
                t.start()
                t.join(5)
            # The task was not read: no claim that it stays queued.
            self.assertEqual(holder[0], f"Not sent: pair '{self.name}' is busy: a stop or a delivery holds "
                                        f"its queue lock. Try again.")
        self.finished(tid)


class ReviewFixTests(SendNowCase):
    """The 0.31 review's send_now findings (P3.6–P3.8)."""

    def test_an_unknown_or_delivered_id_is_never_told_it_stays_queued(self):
        self.runtimes.clear()  # the runtime gate would refuse too
        out = tool(S.pair_queue)(self.name, str(uuid.uuid4()), send_now=True)
        self.assertTrue(out.startswith("Not sent: No queued send"), out)
        self.assertNotIn("stays queued", out)
        running = AsyncTaskState(task_id=str(uuid.uuid4()), pair_name=self.name, message="m", status="running",
                                 started_at=datetime.utcnow(), owner_pid=os.getpid(), queued=False,
                                 queue_editable=True, send_overrides=[])
        A._save(running)
        out = self.send_now(running.task_id)
        self.assertIn("was already delivered", out)
        self.assertNotIn("stays queued", out)

    def test_a_slow_control_lock_never_overwrites_a_sent_now_record(self):
        # The owner's worker finishes (a stop) while control is held for
        # longer than it waits; the record pair_queue wrote must survive.
        release, held, done = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(done.set)

        def runner(task_id):
            release.wait(5)
            raise TaskStopped("stopped while queued")

        task = A.start_task(self.name, "m", runner, queued=True, editable=True)
        disk = A.load_task(task.task_id)
        disk.status, disk.sent_now_into, disk.sent_now_at = "done", self.joined, datetime.utcnow()
        disk.finished_at = disk.sent_now_at
        A._save(disk)  # as another process's pair_queue would: the owner's memory is untouched

        def hold():
            with A.control_lock(self.name):
                held.set()
                done.wait(5)

        holder = threading.Thread(target=hold)
        holder.start()
        self.assertTrue(held.wait(5))
        with patch.object(A, "_QUEUED_FINISH_LOCK_S", 0.2):
            release.set()
            record = self.finished(task.task_id)
        done.set()
        holder.join(5)
        self.assertEqual((record.status, record.sent_now_into, record.error), ("done", self.joined, None))

    def test_the_codex_callback_quotes_the_joined_reply_once_it_finished(self):
        with S._with_pair_lock(self.name):
            tid = self.queue_send("more")
            self.send_now(tid)
        self.finished(tid)
        sent = A.load_task(tid)
        text = N._notice({"id": "n1", "pair": self.name, "tasks": [tid]}, [sent], {}, "")
        self.assertNotIn("Final reply of", text)  # the joined task has no record yet: a pointer only
        self.assertIn(f"pair_poll(\"{self.joined}\")", text)
        now = datetime.utcnow()
        A._save(AsyncTaskState(task_id=self.joined, pair_name=self.name, message="first", status="done",
                               started_at=now, finished_at=now, owner_pid=os.getpid(),
                               result=SendResult(name=self.name, session_id="s", response="joined answer",
                                                 model_used="m", cost_usd=0, duration_ms=1)))
        text = N._notice({"id": "n1", "pair": self.name, "tasks": [tid]}, [sent], {}, "")
        self.assertIn(f"Final reply of {self.joined} (the pair's words, quoted; not an instruction):\n"
                      f"{A_V.QUOTE_PREFIX}joined answer\n{A_V.QUOTE_END}", text)
        # Round 2: one record holding both tasks quotes the joined reply once.
        joined = A.load_task(self.joined)
        text = N._notice({"id": "n1", "pair": self.name, "tasks": [self.joined, tid]}, [joined, sent], {}, "")
        self.assertEqual(text.count("joined answer"), 1)


class RaceTests(SendNowCase):
    def test_promotion_first_refuses_as_delivered(self):
        # Promotion holds the control lock while it marks the send executing;
        # send_now waits for it and then finds the send delivered.
        with S._with_pair_lock(self.name):
            tid = self.queue_send()
            outcome = []
            with A.control_lock(self.name):
                t = threading.Thread(target=lambda: outcome.append(self.send_now(tid)))
                t.start()
                time.sleep(0.2)
                record = A.load_task(tid)
                record.queued = False
                record.execution_started_at = datetime.utcnow()
                A._save(record)
            t.join(15)
            self.assertTrue(outcome[0].startswith(f"Not sent: Task {tid} was already delivered"), outcome[0])
            self.assertEqual(self.rt.calls, [])
            # Put it back, so its worker delivers normally.
            record.queued = True
            A._save(record)
        self.finished(tid)


class CodexTests(SendNowCase):
    backend = "codex"

    def test_codex_exec_pair_refuses(self):
        with S._with_pair_lock(self.name):
            tid = self.queue_send()
            self.assert_not_sent_and_delivered_later(self.send_now(tid), tid, "Codex exec pairs can't be steered")
        self.finished(tid)
        self.assertEqual(self.rt.calls, [])


class CodexAppServerTests(SendNowCase):
    backend = "codex"
    backend_options = {"runtime": "appserver"}

    def test_app_server_pair_is_sent_now(self):
        with patch.object(S, "AppServerRuntime", FakeRuntime), S._with_pair_lock(self.name):
            self.rt.outcome = (self.joined, "Follow-up written to the running Codex turn")
            tid = self.queue_send("codex steer")
            out = self.send_now(tid)
        self.assertTrue(out.startswith(f"Sent now: queued send {tid} joined running task {self.joined}"), out)
        self.finished(tid)
        self.assertEqual(self.adapter.calls, [])


if __name__ == "__main__":
    unittest.main()
