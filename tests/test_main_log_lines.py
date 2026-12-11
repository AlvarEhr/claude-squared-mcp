"""main.log lines added 2026-12-11, offline (no model calls, all package
state in a fresh home): DATE lines (every runtime start and the first line
after local midnight), exit code 0xC000013A named as a console close, logoff
or shutdown event, and a failed one-shot send's ``[error]`` line."""
from contextlib import ExitStack
from datetime import datetime
import io
import json
import os
from pathlib import Path
import queue
import re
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
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="mainlog-", ignore_cleanup_errors=True)
# Isolation BEFORE importing the package: the import runs an orphan sweep.
os.environ["CLAUDE_HOME"] = str(Path(HOME.name) / "claude")
os.environ["CODEX_HOME"] = str(Path(HOME.name) / "codex")
os.environ.pop("CLAUDE_CONFIG_DIR", None)
sys.path.insert(0, str(ROOT / "src"))
from claude_squared import codex_turns as T  # noqa: E402
from claude_squared import registry as R  # noqa: E402
from claude_squared import runtime as RT  # noqa: E402
from claude_squared import server as S  # noqa: E402
from claude_squared.adapters import claude as CL  # noqa: E402
from claude_squared.adapters import codex as C  # noqa: E402
from claude_squared.adapters.claude import ClaudeAdapter  # noqa: E402
from claude_squared.errors import CLIError, CommandTimeout  # noqa: E402
from claude_squared.models import PairSpec  # noqa: E402

DATE_RE = r"^\[\d\d:\d\d:\d\d\] === DATE (\d{4}-\d\d-\d\d) ===$"
CONSOLE_CLOSE = "exit code 0xC000013A (console close, logoff or shutdown event)"
# The Pairs pane's send/steer matcher (mods/pairs-pane/hooks/register.tsx MARK_RE).
PANE_MARK_RE = (r"^(?:\[(\d\d:\d\d):\d\d\]\s*)?(?:\[sub-agent(?: #\d+)?\]\s*)?(?:\[T-\d+\]\s*)?"
                r"\[(steer|send) [^\]\s]+\]\s*([\s\S]*)$")


def today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def age(path: Path, days: float = 2) -> None:
    """Last written ``days`` ago (2: a whole local day back, whatever the hour)."""
    old = time.time() - days * 86400
    os.utime(path, (old, old))


def lines_of(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def date_lines(path: Path) -> list[str]:
    return [l for l in lines_of(path) if re.match(DATE_RE, l)]


class ExitCodeTests(unittest.TestCase):
    def test_console_close_code_is_named_unsigned_and_signed(self):
        self.assertEqual(RT.describe_exit_code(3221225786), CONSOLE_CLOSE)
        self.assertEqual(RT.describe_exit_code(0xC000013A), CONSOLE_CLOSE)
        self.assertEqual(RT.describe_exit_code(-1073741510), CONSOLE_CLOSE)

    def test_ordinary_and_missing_codes(self):
        self.assertEqual(RT.describe_exit_code(1), "exit code 1")
        self.assertEqual(RT.describe_exit_code(3221225477), "exit code 3221225477")
        self.assertEqual(RT.describe_exit_code(None), "exit code ?")
        self.assertEqual(RT.describe_exit_code(None, unknown="unknown"), "exit code unknown")


class WarmRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.spec = PairSpec(name="dates-" + uuid.uuid4().hex[:8], session_id=str(uuid.uuid4()),
                             model="haiku")
        R.add_pair(self.spec)
        self.rt = RT.PairRuntime(self.spec, ClaudeAdapter())
        self.rt._drift_checked = True
        self.stack.enter_context(patch.object(RT.subprocess, "Popen",
                                              side_effect=AssertionError("No live CLI")))
        self.path = self.rt.main_log_path

    def assert_in_step(self):
        self.assertEqual(len(lines_of(self.path)), self.rt._main_log_lines,
                         "the counter stays in step with the file")

    def test_new_file_gets_no_date_line(self):
        self.rt._append_main_log_line("[10:00:00] first")
        self.assertEqual(lines_of(self.path), ["[10:00:00] first"])
        self.assert_in_step()

    def test_first_line_after_midnight_gets_one_date_line_inside_the_turn(self):
        self.rt._append_main_log_line("[23:59:58] yesterday's line")
        age(self.path)
        scope = RT.TurnLogScope(self.path, self.rt._main_log_lines + 1)
        self.rt._current_scope = scope
        self.rt._append_main_log_line("[00:00:01] today's first line")
        lines = lines_of(self.path)
        self.assertEqual(re.match(DATE_RE, lines[-2]).group(1), today())
        self.assertEqual(lines[-1], "[00:00:01] today's first line")
        self.assert_in_step()
        self.assertEqual((scope.start_line, scope.end_line), (2, 3), "the DATE line is in the turn")
        self.rt._append_main_log_line("[00:00:02] same day")
        self.rt._append_main_log_line("[00:00:03] multi\nline")
        self.assertEqual(len(date_lines(self.path)), 1, "one DATE line a day")
        self.assert_in_step()
        self.assertEqual(scope.end_line, self.rt._main_log_lines)

    def test_send_line_without_a_runtime_is_dated_too(self):
        self.rt._append_main_log_line("[23:59:58] yesterday's line")
        age(self.path)
        with patch.object(RT, "_REGISTRY", None):
            RT.append_send_log_line(self.spec.name, "send-task-1", "hello")
        lines = lines_of(self.path)
        self.assertRegex(lines[-2], DATE_RE)
        self.assertRegex(lines[-1], r"^\[\d\d:\d\d:\d\d\] \[send send-task-1\] hello$")

    def start(self):
        adapter = Mock(spec=ClaudeAdapter)
        adapter._spawn_env.return_value = {}
        adapter._common_create_args.return_value = []
        adapter._extra_args.return_value = []
        adapter.cli_model.return_value = "haiku"
        adapter.native_permission.return_value = "manual"
        adapter.transcript_path.return_value = Path(HOME.name) / "missing.jsonl"
        self.rt.adapter = adapter
        proc = SimpleNamespace(pid=123456789, stdin=io.BytesIO(), stdout=io.BytesIO(b""),
                               stderr=io.BytesIO(b""), poll=lambda: 0, wait=lambda timeout=None: 0)
        with patch.object(RT.subprocess, "Popen", return_value=proc), \
                patch.object(RT, "_claude_executable", return_value="fixture"), \
                patch.object(RT.process_identity, "started_at", return_value=1.0):
            self.rt.start()
        # The fixture's stdout is already at EOF: let both readers finish.
        self.rt._reader_thread.join(5)
        self.rt._stderr_thread.join(5)

    def test_runtime_start_is_dated_every_time(self):
        self.start()
        lines = lines_of(self.path)
        self.assertEqual(len(lines), 2, lines)
        self.assertEqual(re.match(DATE_RE, lines[0]).group(1), today())
        self.assertRegex(lines[1], r"^\[\d\d:\d\d:\d\d\] === RUNTIME START " + today()
                         + r" \(pair=" + re.escape(self.spec.name) + r", model=haiku, ")
        self.assert_in_step()
        # The same day again (a respawn): still dated; after a day change,
        # still exactly one DATE line before the banner.
        self.start()
        age(self.path)
        self.start()
        lines = lines_of(self.path)
        self.assertEqual(len(date_lines(self.path)), 3)
        self.assertEqual([bool(re.match(DATE_RE, l)) for l in lines], [True, False] * 3)
        self.assert_in_step()

    def test_reader_eof_names_console_close_and_dates_its_lines(self):
        self.rt._on_event_for_log(json.dumps({
            "type": "system", "subtype": "task_started", "task_id": "bgX",
            "task_type": "local_bash", "description": "work", "is_backgrounded": True}))
        if self.rt._implicit_scope is None:
            self.rt._implicit_scope = RT.TurnLogScope(self.path, self.rt._main_log_lines + 1)
        self.rt.proc = SimpleNamespace(stdout=io.BytesIO(b""), wait=lambda timeout=None: 3221225786)
        self.rt._stdout_reader()
        log = self.path.read_text(encoding="utf-8")
        failed = next(l for l in log.splitlines() if "=== SELF-WOKEN TURN FAILED: " in l)
        self.assertIn(f"=== SELF-WOKEN TURN FAILED: {today()} — CRASHED: pair runtime exited mid "
                      f"self-woken turn ({CONSOLE_CLOSE}) ===", failed)
        lost = next(l for l in log.splitlines() if "=== BACKGROUND LOST " in l)
        self.assertIn(f"=== BACKGROUND LOST {today()} (local_bash): the pair's claude process exited "
                      f"({CONSOLE_CLOSE}) — its background work died with it ===", lost)
        self.assert_in_step()

    def test_mid_turn_crash_error_names_console_close(self):
        code = {"now": None}
        self.rt.proc = SimpleNamespace(stdin=io.BytesIO(), poll=lambda: code["now"], returncode=None)
        finished: queue.Queue = queue.Queue()

        def run():
            try:
                finished.put(self.rt.send("do X", timeout_seconds=10, task_id="send-1"))
            except Exception as exc:
                finished.put(exc)
        with patch.object(RT._async_tasks, "mark_task_executing"):
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            deadline = time.monotonic() + 3
            while not (self.rt._current_scope and self.rt._current_scope.input_sent) \
                    and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIsNotNone(self.rt._current_scope)
            code["now"] = self.rt.proc.returncode = 3221225786
            thread.join(5)
        self.assertFalse(thread.is_alive())
        err = finished.get_nowait()
        self.assertIsInstance(err, CLIError)
        self.assertTrue(str(err).startswith(
            f"CRASHED: pair runtime exited mid-turn ({CONSOLE_CLOSE})"), str(err))
        self.assertNotIn("(exit 3221225786)", str(err), "the code is named once")


class TurnReaderTests(unittest.TestCase):
    def test_date_line_is_not_a_turn_boundary(self):
        name = "dates-" + uuid.uuid4().hex[:8]
        path = R.logs_dir() / name / "main.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        date = RT.date_log_line()
        path.write_text("\n".join([
            "[23:59:00] [send a] first", "[23:59:30] === TURN SUCCESS (5ms) ===",
            date, "[00:00:01] [send b] second", "[00:00:02] [text] reply",
            "[00:00:03] === TURN SUCCESS (5ms) ===", "[00:00:04] " + date[11:],
        ]) + "\n", encoding="utf-8")
        sliced, why = S._read_current_or_last_turn_log(name, task_finished=True)
        self.assertEqual(why, "most recently completed turn")
        self.assertEqual(sliced[0], date)
        self.assertEqual(len(sliced), 4)
        sliced, why = S._read_current_or_last_turn_log(name)
        self.assertEqual(why, "current in-flight turn")
        self.assertEqual(len(sliced), 1)


class CodexTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.dir = Path(self.stack.enter_context(tempfile.TemporaryDirectory(dir=HOME.name)))
        self.log = self.dir / "main.log"
        self.events = self.dir / "turns" / "run.events.jsonl"
        self.events.parent.mkdir()
        self.events.write_text("", encoding="utf-8")
        self.receipt = {"run_id": "run", "log_path": str(self.log), "logged_offset": 0, "log": True}
        T.save_receipt(self.events, self.receipt)

    def test_new_log_gets_no_date_line(self):
        T.append_log(self.events, self.receipt, ["[10:00:00] a"], 1)
        self.assertEqual(lines_of(self.log), ["[10:00:00] a"])

    def test_day_change_date_is_its_own_physical_line(self):
        self.log.write_text("[23:59:00] old\n", encoding="utf-8")
        age(self.log)
        T.append_log(self.events, self.receipt, ["[00:00:01] two\nlines", "[00:00:02] b"], 1)
        lines = lines_of(self.log)
        self.assertEqual(len(lines), 4)
        self.assertEqual(re.match(DATE_RE, lines[1]).group(1), today())
        self.assertEqual(lines[2:], ["[00:00:01] two / lines", "[00:00:02] b"])
        T.append_log(self.events, self.receipt, ["[00:00:03] c"], 2)
        self.assertEqual(len(date_lines(self.log)), 1)

    def test_crash_replay_writes_the_date_line_once(self):
        self.log.write_text("[23:59:00] old\n", encoding="utf-8")
        age(self.log)
        # The owner dies after the write-ahead receipt, before the append.
        with patch.object(T, "finish_pending_log"):
            T.append_log(self.events, self.receipt, ["[00:00:01] a"], 1)
        self.assertEqual(lines_of(self.log), ["[23:59:00] old"])
        for _ in range(2):  # two recovering owners
            T.finish_pending_log(self.events, T.read_receipt(self.events))
        lines = lines_of(self.log)
        self.assertEqual(len(lines), 3, lines)
        self.assertRegex(lines[1], DATE_RE)
        self.assertEqual(lines[2], "[00:00:01] a")
        self.assertNotIn("pending_log", T.read_receipt(self.events))

    def test_log_line_outside_a_turn_is_dated_after_midnight(self):
        spec = PairSpec(name="dates-" + uuid.uuid4().hex[:8], backend="codex", model="gpt-6-luna",
                        session_id="t")
        path = R.logs_dir() / spec.name / "main.log"
        C.CodexAdapter._log_line(spec, "=== first ===")
        age(path)
        C.CodexAdapter._log_line(spec, "=== second ===")
        lines = lines_of(path)
        self.assertEqual(len(lines), 3)
        self.assertRegex(lines[1], DATE_RE)
        self.assertTrue(lines[2].endswith("=== second ==="))

    def test_each_exec_start_is_dated_even_when_the_spawn_fails(self):
        self.stack.enter_context(patch.dict(os.environ, {"LOCALAPPDATA": str(self.dir / "local")}))
        os.environ.pop("CLAUDE_PAIR_CODEX_PATH", None)
        self.stack.enter_context(patch.dict(C._EXE_CACHE, clear=True))
        spec = PairSpec(name="dates-" + uuid.uuid4().hex[:8], backend="codex", model="gpt-6-luna",
                        effort="low", permission_mode="read-only", session_id="t", cwd=str(self.dir))
        R.add_pair(spec)
        gone = str(self.dir / "gone" / "codex.exe")
        with patch.object(C, "codex_executable", return_value=gone), \
                patch.object(C.shutil, "which", return_value=None):
            for _ in range(2):
                with self.assertRaises(CLIError):
                    C.CodexAdapter()._run([gone, "exec", "-m", "gpt-6-luna"], spec, timeout_seconds=10,
                                          task_label="send", log=True, stdin_text="hi")
        lines = lines_of(R.logs_dir() / spec.name / "main.log")
        self.assertEqual(len(lines), 6, lines)
        for i in (0, 3):
            self.assertEqual(re.match(DATE_RE, lines[i]).group(1), today())
            self.assertIn("=== CODEX TURN START (pair=", lines[i + 1])
            self.assertIn("=== TURN ERROR: could not start codex", lines[i + 2])


class FailedOneShotSendTests(unittest.TestCase):
    def setUp(self):
        self.spec = PairSpec(name="dates-" + uuid.uuid4().hex[:8], session_id=str(uuid.uuid4()),
                             model="haiku")
        R.add_pair(self.spec)
        self.path = R.logs_dir() / self.spec.name / "main.log"

    def one_shot_send(self, run, registry=None):
        with patch.object(RT, "_REGISTRY", registry), \
                patch.object(ClaudeAdapter, "session_exists", return_value=True), \
                patch.object(CL, "_claude_executable", return_value="fixture-claude"), \
                patch.object(CL.subprocess, "run", **run), \
                patch("claude_squared.async_tasks.mark_task_executing"):
            return ClaudeAdapter().send(self.spec, "first line\n\nsecond line", model="sonnet",
                                        task_id="send-task-1")

    def lines(self):
        return lines_of(self.path) if self.path.exists() else []

    def assert_failed_after_send(self, reason_part):
        lines = self.lines()
        self.assertEqual(sum("[send " in l for l in lines), 1, lines)
        self.assertRegex(lines[-2], r"^\[\d\d:\d\d:\d\d\] \[send send-task-1\] \(one-shot, started \d\d:\d\d:\d\d\) first line / / second line$")
        self.assertRegex(lines[-1], r"^\[\d\d:\d\d:\d\d\] \[error\] send send-task-1 failed: \S")
        self.assertIn(reason_part, lines[-1])
        self.assertIsNone(re.match(PANE_MARK_RE, lines[-1]), "the pane must not read it as a send")

    def test_a_run_that_fails_logs_its_send_and_then_the_failure(self):
        failed = SimpleNamespace(returncode=1, stdout=b"", stderr=b"fixture failure\nmore detail\n")
        with self.assertRaises(CLIError):
            self.one_shot_send({"return_value": failed})
        self.assert_failed_after_send("failed: ")
        self.assertEqual(len(self.lines()), 2, "one line: the error's first line only")

    def test_a_timed_out_run_logs_its_send_and_then_the_timeout(self):
        with self.assertRaises(CommandTimeout):
            self.one_shot_send({"side_effect": CL.subprocess.TimeoutExpired("fixture-claude", 5)})
        self.assert_failed_after_send("auto-killed")

    def test_a_spawn_that_never_ran_logs_nothing(self):
        with self.assertRaises(FileNotFoundError):
            self.one_shot_send({"side_effect": FileNotFoundError("no claude")})
        self.assertEqual(self.lines(), [])

    def test_a_successful_run_logs_only_its_send(self):
        reply = json.dumps({"result": "ok", "session_id": self.spec.session_id}).encode()
        self.one_shot_send({"return_value": SimpleNamespace(returncode=0, stdout=reply, stderr=b"")})
        lines = self.lines()
        self.assertEqual(len(lines), 1)
        self.assertNotIn("[error]", lines[0])

    STOPPED = r"^\[\d\d:\d\d:\d\d\] \[stopped\] send send-task-1 stopped by pair_stop"

    def test_a_stopped_send_that_then_fails_logs_stopped_not_failed(self):
        # The task reads "stopped" (the async worker's rule for a stop
        # requested before the failure), and so does the log.
        failed = SimpleNamespace(returncode=1, stdout=b"", stderr=b"fixture failure\n")
        with patch("claude_squared.async_tasks.was_stopped", return_value=True), self.assertRaises(CLIError):
            self.one_shot_send({"return_value": failed})
        lines = self.lines()
        self.assertEqual(len(lines), 2, lines)
        self.assertRegex(lines[-1], self.STOPPED + r": \S")
        self.assertNotIn("[error]", "\n".join(lines))
        self.assertIsNone(re.match(PANE_MARK_RE, lines[-1]), "the pane must not read it as a send")

    def test_a_stopped_send_whose_process_finished_says_so(self):
        reply = json.dumps({"result": "ok", "session_id": self.spec.session_id}).encode()
        with patch("claude_squared.async_tasks.was_stopped", return_value=True):
            self.one_shot_send({"return_value": SimpleNamespace(returncode=0, stdout=reply, stderr=b"")})
        lines = self.lines()
        self.assertEqual(len(lines), 2, lines)
        self.assertRegex(lines[-1], self.STOPPED + r" \(its one-shot process had already run to the end; "
                                                   r"the reply is kept on the task\)$")

    def test_failure_line_goes_through_the_warm_runtime_counter(self):
        rt = RT.PairRuntime(self.spec, ClaudeAdapter())
        failed = SimpleNamespace(returncode=1, stdout=b"", stderr=b"fixture failure\n")
        with self.assertRaises(CLIError):
            self.one_shot_send({"return_value": failed},
                               registry=SimpleNamespace(get_or_none=lambda name: rt))
        self.assertEqual(rt._main_log_lines, len(self.lines()))
        self.assert_failed_after_send("failed: ")


if __name__ == "__main__":
    unittest.main()
