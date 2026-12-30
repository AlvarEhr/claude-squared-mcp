"""v0.27 quiet self-update: offline, no model calls, all package state in a
fresh home. The end-to-end cases run a real server process from a COPY of the
package (so the test can change "the code on disk") and drive it over stdio."""
from contextlib import ExitStack
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = ROOT / ".test-homes"
SCRATCH.mkdir(exist_ok=True)
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="selfupd-", ignore_cleanup_errors=True)
# Isolation BEFORE importing the package: the import runs an orphan sweep.
os.environ["CLAUDE_HOME"] = str(Path(HOME.name) / "claude")
os.environ["CODEX_HOME"] = str(Path(HOME.name) / "codex")
os.environ.pop("CLAUDE_SQUARED_AUTO_UPDATE", None)
sys.path.insert(0, str(ROOT / "src"))
from claude_squared import activity as V  # noqa: E402
from claude_squared import async_tasks as AT  # noqa: E402
from claude_squared import completion as C  # noqa: E402
from claude_squared import registry as R  # noqa: E402
from claude_squared import runtime as RT  # noqa: E402
from claude_squared import self_update as U  # noqa: E402
from claude_squared import server as S  # noqa: E402
from claude_squared import settings as ST  # noqa: E402


def tool(fn):
    return getattr(fn, "fn", fn)


class FakeProc:
    def __init__(self, exits=True):
        self.exits, self.closed = exits, False

    def wait(self, timeout=None):
        if self.exits and self.closed:
            return 0
        raise subprocess.TimeoutExpired("claude", timeout)

    def poll(self):
        return 0 if self.exits and self.closed else None


def fake_runtime(scope=None, pending=(), active_ago=3600, exits=True):
    proc = FakeProc(exits)

    def close_stdin():
        proc.closed = True
        return proc
    then = datetime.utcnow() - timedelta(seconds=active_ago)
    return FakeRuntime(_current_scope=scope, pending_work=lambda: list(pending),
                       _input_lock=threading.Lock(), last_activity=then,
                       _last_log_activity_at=then, close_stdin=Mock(side_effect=close_stdin),
                       proc=proc, _reader_thread=None)


class FakeRuntime(SimpleNamespace, RT.WarmRuntimeState):
    """The private turn state plus the runtime.WarmRuntime properties over it."""


class Base(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory(dir=HOME.name,
                                                                             ignore_cleanup_errors=True)))
        self.stack.enter_context(patch.dict(os.environ, {"CLAUDE_HOME": str(self.tmp / "home")}))
        os.environ.pop(U.ENV_SWITCH, None)
        self.stack.enter_context(patch.object(U, "_state", U._State()))
        self.stack.enter_context(patch.object(U, "_in_flight", 0))
        self.stack.enter_context(patch.object(U, "_last_activity", time.monotonic() - 3600))
        self.stack.enter_context(patch.object(U, "_phase", None))
        self.stack.enter_context(patch.object(U, "_vetoed", False))
        self.stack.enter_context(patch.object(U, "_phase_over", threading.Event()))
        self.stack.enter_context(patch.object(U, "_closing", []))
        self.stack.enter_context(patch.dict(U._client, {"name": "claude-code", "version": "2.1.345"}))
        U._phase_over.set()

        def retire(name, rt):
            if self.registry._runtimes.get(name) is not rt:
                return False
            self.registry._runtimes.pop(name)
            return True
        self.registry = SimpleNamespace(_lock=threading.Lock(), _runtimes={}, status=dict,
                                        retire_if_current=Mock(side_effect=retire),
                                        evict_if_current=Mock(side_effect=AssertionError("tree-kill")))
        self.stack.enter_context(patch.object(RT, "_REGISTRY", self.registry))
        self.stack.enter_context(patch.object(RT, "_SHUTTING_DOWN", threading.Event()))
        self.stack.enter_context(patch.object(RT, "_FAST_CLAUDE_SHUTDOWN", threading.Event()))
        self.stack.enter_context(patch.object(AT, "_local_states", {}))
        self.stack.enter_context(patch.object(AT, "_unsaved_results", {}))
        self.stack.enter_context(patch.object(C, "_thread", None))
        self.exit = self.stack.enter_context(patch.object(U, "_exit"))
        self.log = self.stack.enter_context(patch.object(U, "_log"))
        self.pkg = self.tmp / "pkg"
        self.pkg.mkdir()
        (self.pkg / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
        (self.pkg / "a.py").write_text("A = 1\n", encoding="utf-8")
        (self.pkg / "sub").mkdir()
        (self.pkg / "sub" / "b.py").write_text("B = 1\n", encoding="utf-8")
        (self.pkg / "__pycache__").mkdir()
        (self.pkg / "__pycache__" / "a.cpython-311.pyc").write_bytes(b"x")
        U.record_baseline(self.pkg)

    def change(self, rel="a.py", text="A = 2\n"):
        path = self.pkg / rel
        path.write_text(text, encoding="utf-8")
        st = path.stat()
        # Coarse clocks: push each change at least 5 s past the previous one, so
        # two quick same-size writes never share a stat fingerprint.
        bump = max(st.st_mtime_ns + 5_000_000_000, getattr(self, "_last_mtime_ns", 0) + 5_000_000_000)
        self._last_mtime_ns = bump
        os.utime(path, ns=(st.st_atime_ns, bump))

    def settle(self):
        """A changed tree is acted on only once it holds still for a check."""
        self.assertEqual(U.check_once(), "settling")
        return U.check_once()


class FingerprintTests(Base):
    def test_unchanged_tree_is_current_without_hashing_contents(self):
        with patch.object(U, "content_fingerprint", side_effect=AssertionError("hashed")):
            self.assertEqual(U.check_once(), "current")
            self.assertEqual(U.check_once(), "current")
        self.assertIsNone(U.status_line())

    def test_stat_fingerprint_sees_size_mtime_new_and_removed_files(self):
        base = U.stat_fingerprint(self.pkg)
        (self.pkg / "__pycache__" / "x.pyc").write_bytes(b"ignored")
        (self.pkg / "notes.txt").write_text("ignored", encoding="utf-8")
        self.assertEqual(U.stat_fingerprint(self.pkg), base)
        self.change("sub/b.py", "B = 22\n")
        changed = U.stat_fingerprint(self.pkg)
        self.assertNotEqual(changed, base)
        (self.pkg / "c.py").write_text("", encoding="utf-8")
        self.assertNotEqual(U.stat_fingerprint(self.pkg), changed)
        with_c = U.stat_fingerprint(self.pkg)
        (self.pkg / "c.py").unlink()
        self.assertNotEqual(U.stat_fingerprint(self.pkg), with_c)

    def test_touch_with_same_contents_moves_the_baseline(self):
        self.change("a.py", "A = 1\n")  # same bytes, newer mtime
        self.assertEqual(self.settle(), "current")
        with patch.object(U, "content_fingerprint", side_effect=AssertionError("hashed")):
            self.assertEqual(U.check_once(), "current")

    def test_changed_contents_while_still_changing_wait_for_a_stable_tree(self):
        self.change("a.py", "A = 2\n")
        self.assertEqual(U.check_once(), "settling")
        self.change("a.py", "A = 3\n")
        self.assertEqual(U.check_once(), "settling")
        with patch.object(U, "import_check", return_value=(True, "")):
            self.assertEqual(U.check_once(), "exit")
        self.exit.assert_called_once()

    def test_version_change_is_reported(self):
        self.change("__init__.py", '__version__ = "1.1.0"\n')
        with patch.object(U, "busy_reasons", return_value=["x: turn open"]):
            self.assertEqual(self.settle(), "busy")
        line = U.status_line()
        self.assertIn("1.0.0 -> 1.1.0", line)
        self.assertIn("waiting for idle — x: turn open", line)


class HostTests(Base):
    def test_only_claude_code_is_armed(self):
        for name in (None, "codex-mcp-client", "claude-ai", "Claude Desktop"):
            with self.subTest(name=name):
                U._client["name"] = name
                self.assertFalse(U.armed())
        U._client["name"] = "codex-mcp-client"
        self.change()
        with patch.object(U, "import_check", return_value=(True, "")) as check:
            self.assertEqual(self.settle(), "not-armed")
        check.assert_not_called()
        self.exit.assert_not_called()
        self.assertIn("restart this session to use it", U.status_line())
        self.assertIn("codex-mcp-client", U.status_line())

    def test_client_is_read_from_the_initialize_handshake(self):
        U._client["name"] = None
        msg = SimpleNamespace(params=SimpleNamespace(clientInfo=SimpleNamespace(name="claude-code",
                                                                               version="2.1.345")))
        U._client_from(SimpleNamespace(method="initialize", message=msg, fastmcp_context=None))
        self.assertEqual(U._client, {"name": "claude-code", "version": "2.1.345"})
        U._client["name"] = None
        session = SimpleNamespace(client_params=SimpleNamespace(clientInfo={"name": "other", "version": "1"}))
        U._client_from(SimpleNamespace(method="tools/call", message=None,
                                       fastmcp_context=SimpleNamespace(session=session)))
        self.assertEqual(U._client["name"], "other")


class IdleGateTests(Base):
    def assertBusy(self, fragment):
        reasons = U.busy_reasons(quiet=0)
        self.assertTrue(any(fragment in r for r in reasons), reasons)
        self.change()
        with patch.object(U, "import_check", return_value=(True, "")) as check:
            self.assertEqual(self.settle(), "busy")
        check.assert_not_called()
        self.exit.assert_not_called()

    def test_fully_idle_has_no_reasons(self):
        self.registry._runtimes["idle"] = fake_runtime()
        self.assertEqual(U.busy_reasons(), [])

    def test_quiet_window_is_five_minutes(self):
        self.assertEqual(U.QUIET_SECONDS, 300)
        U._last_activity = time.monotonic() - 200
        self.assertTrue(any("last MCP request" in r for r in U.busy_reasons()))

    def test_request_in_flight(self):
        U._enter()
        self.assertBusy("in flight")

    def test_recent_request_or_stdin_input(self):
        U.note_input()
        self.assertTrue(any("last MCP request" in r for r in U.busy_reasons()))
        self.change()
        with patch.object(U, "import_check", return_value=(True, "")):
            self.assertEqual(self.settle(), "busy")
        self.exit.assert_not_called()

    def test_runtime_activity_inside_the_quiet_window(self):
        # A manager waiting with wait.py sends no MCP traffic while its pair
        # works: the runtime's own log/stdout activity counts.
        self.registry._runtimes["p"] = fake_runtime(active_ago=120)
        self.assertTrue(any("p: active" in r for r in U.busy_reasons()))
        self.change()
        with patch.object(U, "import_check", return_value=(True, "")):
            self.assertEqual(self.settle(), "busy")
        self.exit.assert_not_called()

    def test_turn_open(self):
        self.registry._runtimes["p"] = fake_runtime(scope=SimpleNamespace(result_snapshot=None))
        self.assertBusy("p: turn open")

    def test_turn_closing(self):
        self.registry._runtimes["p"] = fake_runtime(scope=SimpleNamespace(result_snapshot={}))
        self.assertBusy("p: turn closing")

    def test_background_wake_and_self_woken_turn(self):
        for kind in ("background", "wake-up", "self-woken turn"):
            with self.subTest(kind=kind):
                self.registry._runtimes = {"p": fake_runtime(pending=[{"kind": kind}])}
                self.assertTrue(any(f"p: {kind} pending" in r for r in U.busy_reasons(quiet=0)))
        self.assertBusy("p: self-woken turn pending")

    def test_input_lock_in_use(self):
        rt = fake_runtime()
        rt._input_lock.acquire()
        self.registry._runtimes["p"] = rt
        self.assertBusy("p: input in use")

    def test_any_owned_task_entry_whatever_its_status(self):
        # A queued send is a running task with queued=True; a Codex turn this
        # process owns (in-process or detached child) is a running task too;
        # a finishing task is already "done" before its record is saved.
        AT._local_states["t1"] = SimpleNamespace(pair_name="p", owner_pid=os.getpid(), status="running")
        AT._local_states["t2"] = SimpleNamespace(pair_name="q", owner_pid=os.getpid() + 1, status="running")
        AT._local_states["t3"] = SimpleNamespace(pair_name="r", owner_pid=os.getpid(), status="done")
        self.assertEqual(sorted(AT.local_task_entries()), [("t1", "p", "running"), ("t3", "r", "done")])
        self.assertBusy("task t3 (r) done")

    def test_unsaved_task_result(self):
        AT._unsaved_results["t"] = object()
        self.assertBusy("not yet saved")

    def test_pair_lock_held(self):
        lock = S._pair_locks["held-pair"]
        lock.acquire()
        self.addCleanup(lock.release)
        self.assertBusy("held-pair: pair lock held")

    def test_completion_dispatcher_with_an_undelivered_notice(self):
        alive = threading.Event()
        thread = threading.Thread(target=alive.wait, daemon=True)
        thread.start()
        self.addCleanup(alive.set)
        C._thread = thread
        with patch.object(C, "records", return_value=[{"status": "delivered"}]):
            self.assertEqual(U._completion_reasons(), [])
        with patch.object(C, "records", return_value=[{"status": "delivered"}, {"status": "sending"}]):
            self.assertBusy("Codex completion notice")
        C._thread = None
        with patch.object(C, "records", side_effect=AssertionError("read without a dispatcher")):
            self.assertEqual(U._completion_reasons(), [])

    def test_failing_probe_counts_as_busy(self):
        self.registry._runtimes["p"] = FakeRuntime(_current_scope=None, pending_work=Mock(
            side_effect=RuntimeError("x")), _input_lock=threading.Lock())
        self.assertBusy("idle check failed")

    def test_self_wake_during_import_check_blocks_the_exit(self):
        self.change()
        def import_check():
            self.registry._runtimes["p"] = fake_runtime(pending=[{"kind": "wake-up"}])
            return True, ""
        with patch.object(U, "import_check", side_effect=import_check):
            self.assertEqual(self.settle(), "busy")
        self.exit.assert_not_called()


class ExitPathTests(Base):
    def test_idle_runtimes_close_gracefully_then_exit(self):
        a, b = fake_runtime(), fake_runtime()
        b.spec = SimpleNamespace(persistent=True)  # persistent pairs close the same way
        self.registry._runtimes.update(a=a, b=b)
        self.change()
        with patch.object(U, "import_check", return_value=(True, "")):
            self.assertEqual(self.settle(), "exit")
        self.assertEqual([c.args for c in self.registry.retire_if_current.call_args_list], [("a", a), ("b", b)])
        a.close_stdin.assert_called_once()
        b.close_stdin.assert_called_once()
        self.registry.evict_if_current.assert_not_called()  # no tree-kill
        self.assertEqual(self.registry._runtimes, {})
        self.assertTrue(RT._SHUTTING_DOWN.is_set())
        self.assertEqual(U._phase, "committed")
        self.exit.assert_called_once()

    def test_a_runtime_that_does_not_exit_on_eof_vetoes(self):
        stuck = fake_runtime(exits=False)
        self.registry._runtimes["s"] = stuck
        self.change()
        with patch.object(U, "RUNTIME_EXIT_WAIT_SECONDS", 0.1), \
                patch.object(U, "import_check", return_value=(True, "")):
            self.assertEqual(self.settle(), "vetoed")
            self.exit.assert_not_called()
            self.assertIn("s: closed runtime still exiting", " ".join(U.busy_reasons(quiet=0)))
            stuck.proc.exits = True  # it finished whatever it was doing
            self.assertEqual(U.busy_reasons(quiet=0), [])
            self.assertEqual(U.check_once(), "exit")

    def test_request_during_close_vetoes_and_waits_for_the_phase(self):
        a, b = fake_runtime(), fake_runtime()
        self.registry._runtimes.update(a=a, b=b)
        original = a.close_stdin.side_effect

        def close_a():
            U.note_input()  # a request arrives on stdin mid-close
            return original()
        a.close_stdin.side_effect = close_a
        self.change()
        with patch.object(U, "import_check", return_value=(True, "")):
            self.assertEqual(self.settle(), "vetoed")
        a.close_stdin.assert_called_once()
        b.close_stdin.assert_not_called()
        self.assertEqual(list(self.registry._runtimes), ["b"])  # a respawns at its next send
        self.assertIsNone(U._phase)
        self.assertTrue(U._phase_over.is_set())
        self.assertFalse(RT._SHUTTING_DOWN.is_set())
        self.exit.assert_not_called()

    def test_middleware_waits_out_the_close_and_refuses_after_commit(self):
        import anyio
        from mcp.shared.exceptions import McpError
        mw = U._make_middleware()
        calls = []

        async def call_next(ctx):
            calls.append(ctx)
            return "ok"

        def ctx(name):
            return SimpleNamespace(method="tools/call", message=name, fastmcp_context=None)

        async def closing():
            with anyio.fail_after(5):
                U._phase = "closing"
                U._phase_over.clear()
                async with anyio.create_task_group() as tg:
                    async def ends():
                        await anyio.sleep(.2)
                        self.assertTrue(U._vetoed)
                        self.assertEqual(calls, [])
                        U._phase = None
                        U._phase_over.set()
                    tg.start_soon(ends)
                    self.assertEqual(await mw.on_message(ctx("m1"), call_next), "ok")
        anyio.run(closing)
        self.assertEqual([c.message for c in calls], ["m1"])
        self.assertEqual(U._in_flight, 0)

        async def committed():
            U._phase = "committed"
            with self.assertRaises(McpError) as caught:
                await mw.on_message(ctx("m2"), call_next)
            self.assertIn("restarting to load updated code", str(caught.exception))
        anyio.run(committed)
        self.assertEqual(len(calls), 1)
        self.assertEqual(U._in_flight, 0)

    def test_import_failure_keeps_the_server_up_and_logs_once(self):
        self.change()
        with patch.object(U, "import_check", return_value=(False, "SyntaxError: boom")) as check:
            self.assertEqual(self.settle(), "import-failed")
            self.assertEqual(U.check_once(), "import-failed")
        check.assert_called_once()  # cached per code fingerprint
        self.assertEqual(self.log.call_count, 1)
        self.assertIn("does not import (SyntaxError: boom)", self.log.call_args.args[0])
        self.assertIn("does not import", U.status_line())
        # A request in flight (the pair_runtimes call asking for this
        # status) must not turn it into "waiting for idle" (CI 2026-12-13).
        with patch.object(U, "busy_reasons", return_value=["1 MCP request(s) in flight"]):
            self.assertEqual(U.check_once(), "import-failed")
        self.assertIn("does not import", U.status_line())
        self.assertNotIn("waiting for idle", U.status_line())
        self.exit.assert_not_called()
        # A fix lands: the new code is checked again.
        self.change("a.py", "A = 9\n")
        with patch.object(U, "import_check", return_value=(True, "")):
            self.assertEqual(self.settle(), "exit")

    def test_an_unfinished_import_check_is_retried(self):
        self.change()
        with patch.object(U, "import_check", side_effect=[(None, "timed out"), (True, "")]) as check:
            self.assertEqual(self.settle(), "import-unchecked")
            self.exit.assert_not_called()
            self.assertEqual(U.check_once(), "exit")
        self.assertEqual(check.call_count, 2)
        self.assertFalse([c for c in self.log.call_args_list if "does not import" in c.args[0]])

    def test_import_check_child(self):
        def package(name, files):
            d = self.tmp / name / "claude_squared"
            d.mkdir(parents=True)
            (d / "__init__.py").write_text("", encoding="utf-8")
            for rel, text in files.items():
                (d / rel).write_text(text, encoding="utf-8")
            return d
        good = package("good", {"server.py": "import os\nFLAG = os.environ.get('CLAUDE_SQUARED_IMPORT_CHECK')\n"
                                             "assert FLAG == '1'\n"})
        bad_import = package("bad", {"server.py": "def broken(:\n"})
        bad_late = package("late", {"server.py": "X = 1\n", "later.py": "<<<<<<< HEAD\nA = 1\n"})
        # The child runs from the package's parent, so the server's cwd can't
        # shadow it: plant a decoy in the cwd.
        decoy = self.tmp / "cwd" / "claude_squared"
        decoy.mkdir(parents=True)
        (decoy / "__init__.py").write_text("raise SystemExit('decoy imported')\n", encoding="utf-8")
        old = os.getcwd()
        os.chdir(decoy.parent)
        self.addCleanup(os.chdir, old)
        for pkg, ok, fragment in ((good, True, ""), (bad_import, False, "SyntaxError"),
                                  (bad_late, False, "SyntaxError")):
            with self.subTest(pkg=pkg.parent.name), patch.object(U, "package_dir", return_value=pkg), \
                    patch.dict(os.environ, {"PYTHONPATH": ""}):
                result, why = U.import_check()
                self.assertIs(result, ok, why)
                self.assertIn(fragment, why)
        with patch.object(U, "package_dir", return_value=good), \
                patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("py", 1)):
            self.assertEqual(U.import_check(), (None, "timed out"))

    def test_import_check_child_skips_import_time_side_effects(self):
        home = self.tmp / "childhome"
        env = dict(os.environ, CLAUDE_HOME=str(home), PYTHONPATH=str(ROOT / "src"),
                   CLAUDE_SQUARED_IMPORT_CHECK="1")
        code = ("import threading, claude_squared.server as s; "
                "print(s._WAIT_SCRIPT_PATH, s._AUTO_WATCH_SCRIPT_PATH, s.self_update._supported[0], "
                "[t.name for t in threading.enumerate() if t.name == 'codex-orphan-recovery'])")
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.split(), ["None", "None", "False", "[]"])
        self.assertFalse((home / "pairs" / "wait.py").exists())
        self.assertFalse((home / "pairs" / "auto_watch.py").exists())

    def test_exit_skips_the_own_task_sweep(self):
        # ORIGINAL_EXIT is the real _exit (Base patches the module's name).
        ran = []
        with patch.object(C, "shutdown", side_effect=lambda: ran.append("completion")), \
                patch("atexit._run_exitfuncs", side_effect=lambda: ran.append("handlers")), \
                patch("atexit.unregister", side_effect=lambda fn: ran.append(fn.__name__)), \
                patch.object(U, "REPLY_GRACE_SECONDS", 0), \
                patch("os._exit", side_effect=lambda code: ran.append(("exit", code))):
            ORIGINAL_EXIT()
        self.assertEqual(ran, ["completion", "_cleanup_orphaned_running_tasks", "handlers", ("exit", 0)])

    def test_exit_handlers_leave_no_loss_handoff_or_crash_bookkeeping(self):
        # What _exit runs after the graceful close: the process's exit
        # handlers with an empty runtime registry. An idle pair's activity
        # file is closed as "exited" with nothing lost, no receipt published.
        home = self.tmp / "home"
        w = V.writer("quiet")
        V.flush_all()
        with patch.object(RT, "_REGISTRY", None):
            RT._shutdown_runtimes()
        pairs = R.pairs_dir()
        data = json.loads((pairs / "activity" / "quiet" / f"{os.getpid()}.json").read_text(encoding="utf-8"))
        self.assertEqual(data["state"], "exited")
        self.assertFalse(data.get("background_lost"))
        self.assertFalse(data.get("background"))
        self.assertFalse([t for t in data.get("window_turns") or [] if t.get("status") == "aborted"])
        self.assertEqual(data.get("closed_reason"), "the owning MCP process exited")
        self.assertFalse((pairs / "handoff").exists() and any((pairs / "handoff").iterdir()))
        self.assertFalse(RT._FAST_CLAUDE_SHUTDOWN.is_set())
        self.assertTrue(str(pairs).startswith(str(home)))
        del w


ORIGINAL_EXIT = U._exit


class ClosedRuntimeGuardTests(Base):
    """Review: a runtime closed for an update whose CLI is still
    running is out of the registry, and the foreign checks skip this PID, so
    without this guard a send would resume a second CLI on the session."""

    def exits_later(self, proc, after):
        def finish():
            time.sleep(after)
            proc.exits = proc.closed = True
        threading.Thread(target=finish, daemon=True).start()

    def test_pair_lock_waits_for_the_closed_cli(self):
        proc = FakeProc(exits=False)
        U._closing.append(("p", proc))
        self.exits_later(proc, 0.6)
        t0 = time.monotonic()
        with S._PairLock("p", timeout_s=10):
            waited = time.monotonic() - t0
        self.assertGreaterEqual(waited, 0.5)
        self.assertFalse(U.closed_runtime_alive("p"))

    def test_refused_not_delivered_when_it_outlasts_the_bound(self):
        from claude_squared.errors import NOT_DELIVERED_PREFIX, PairError
        proc = FakeProc(exits=False)
        U._closing.append(("p", proc))
        with self.assertRaises(PairError) as caught:
            with S._PairLock("p", timeout_s=0.5):
                self.fail("entered while the closed CLI runs")
        self.assertTrue(str(caught.exception).startswith(NOT_DELIVERED_PREFIX), caught.exception)
        self.assertIn("Retry", str(caught.exception))
        # The lock was released: another pair is unaffected, and once the CLI
        # is gone the same pair is usable.
        with S._PairLock("other", timeout_s=1):
            pass
        proc.exits = proc.closed = True
        with S._PairLock("p", timeout_s=1):
            pass

    def test_pair_stop_cancels_the_wait(self):
        from claude_squared.errors import TaskStopped
        U._closing.append(("p", FakeProc(exits=False)))
        with self.assertRaises(TaskStopped):
            U.wait_for_closed_runtime("p", 10, should_stop=lambda: True)

    def test_get_or_start_never_spawns_beside_it(self):
        from claude_squared.errors import PairError
        from claude_squared.models import PairSpec
        U._closing.append(("p", FakeProc(exits=False)))
        reg = RT.RuntimeRegistry()
        spec = PairSpec(name="p", session_id="00000000-0000-4000-8000-000000000000",
                        cwd=str(self.tmp), model="haiku")
        with patch.object(RT, "PairRuntime", side_effect=AssertionError("spawned")):
            with self.assertRaises(PairError) as caught:
                reg.get_or_start(spec, Mock())
        self.assertIn("NOT DELIVERED", str(caught.exception))
        self.assertEqual(reg._runtimes, {})

    def test_reader_join_stays_inside_the_close_deadline(self):
        stuck = threading.Event()
        reader = threading.Thread(target=stuck.wait, daemon=True)
        reader.start()
        self.addCleanup(stuck.set)
        rt = fake_runtime()
        rt._reader_thread = reader
        self.registry._runtimes["r"] = rt
        self.change()
        t0 = time.monotonic()
        with patch.object(U, "RUNTIME_EXIT_WAIT_SECONDS", 0.3),                 patch.object(U, "import_check", return_value=(True, "")):
            self.assertEqual(self.settle(), "vetoed")
        self.assertLess(time.monotonic() - t0, 3)
        self.exit.assert_not_called()


class SettingTests(Base):
    def test_setting_off_disables_and_env_overrides(self):
        tool(S.pair_settings_set)(auto_update=False)
        self.assertIs(ST.load_defaults().auto_update, False)
        self.change()
        with patch.object(U, "import_check", return_value=(True, "")):
            self.assertEqual(self.settle(), "off")
            self.assertIn("auto_update is off", U.status_line())
            self.assertIn("auto_update", tool(S.pair_settings_get)())
            self.assertIn("This server: update pending", tool(S.pair_runtimes)())
            with patch.dict(os.environ, {U.ENV_SWITCH: "on"}):
                self.assertEqual(U.check_once(), "exit")
        self.exit.assert_called_once()
        tool(S.pair_settings_set)(auto_update=True)
        with patch.dict(os.environ, {U.ENV_SWITCH: "off"}):
            self.assertFalse(U.enabled())
        self.assertTrue(U.enabled())

    def test_unreadable_setting_skips_the_round(self):
        ST.defaults_path().parent.mkdir(parents=True, exist_ok=True)
        ST.defaults_path().write_text("{not json", encoding="utf-8")
        self.assertIsNone(U.enabled())
        self.change()
        with patch.object(U, "import_check", return_value=(True, "")):
            self.assertEqual(self.settle(), "unreadable-setting")
        self.exit.assert_not_called()
        ST.defaults_path().unlink()
        self.assertTrue(U.enabled())


class ThreadTests(unittest.TestCase):
    def test_check_thread_is_cheap_and_stops(self):
        root = U.package_dir()
        t0 = time.perf_counter()
        for _ in range(5):
            U.stat_fingerprint(root)
        per_check = (time.perf_counter() - t0) / 5
        self.assertLess(per_check, 0.5, f"stat check took {per_check:.3f}s")
        with patch.dict(os.environ, {U.ENV_INTERVAL: "0.05"}), \
                patch.object(U, "check_once", return_value="current") as check, \
                patch.object(U, "_thread", None):
            thread = U.start()
            self.assertIsNotNone(thread)
            deadline = time.monotonic() + 5
            while check.call_count < 2 and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertGreaterEqual(check.call_count, 2)
            self.assertTrue(thread.daemon)
            U.stop()
            thread.join(2)
            self.assertFalse(thread.is_alive())


class EndToEndTests(unittest.TestCase):
    """A real server process (python -m claude_squared) run from a copy of the
    package, driven over stdio. No model, no claude CLI."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(dir=HOME.name))
        self.src = self.tmp / "src"
        shutil.copytree(ROOT / "src" / "claude_squared", self.src / "claude_squared",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.home = self.tmp / "home"
        self.proc = None

    def tearDown(self):
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.kill()  # our own child, by handle
        self.proc.wait(10)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except OSError:
                pass

    def start(self, quiet="1", client="claude-code", hold=None):
        env = dict(os.environ, CLAUDE_HOME=str(self.home), CODEX_HOME=str(self.tmp / "codex"),
                   PYTHONPATH=str(self.src), PYTHONIOENCODING="utf-8")
        env.update({U.ENV_SWITCH: "on", U.ENV_INTERVAL: "0.2", U.ENV_QUIET: quiet})
        if hold:
            env[U.ENV_TEST_HOLD] = hold
        env.pop("CLAUDE_CONFIG_DIR", None)
        self.proc = subprocess.Popen([sys.executable, "-m", "claude_squared"], cwd=str(self.tmp),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     env=env)
        self.out = queue.Queue()
        self.err = []
        threading.Thread(target=lambda: [self.out.put(l) for l in self.proc.stdout], daemon=True).start()
        threading.Thread(target=lambda: [self.err.append(l.decode("utf-8", "replace"))
                                         for l in self.proc.stderr], daemon=True).start()
        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": client, "version": "0"}}, 1)
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def send(self, msg):
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        self.proc.stdin.flush()

    def rpc(self, method, params, rid, timeout=60):
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                msg = json.loads(self.out.get(timeout=1))
            except queue.Empty:
                continue
            if msg.get("id") == rid:
                return msg
        self.fail(f"no reply to {method}; stderr: {''.join(self.err)[-2000:]}")

    def call(self, name, rid, **args):
        reply = self.rpc("tools/call", {"name": name, "arguments": args}, rid)
        return "".join(c.get("text", "") for c in reply["result"]["content"])

    def edit(self, text):
        path = self.src / "claude_squared" / "tool_details.py"
        path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")

    def wait_exit(self, timeout):
        try:
            return self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            return None

    def wait_stderr(self, fragment, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if fragment in "".join(self.err):
                return True
            time.sleep(.1)
        return False

    def test_outdated_server_exits_cleanly_when_idle(self):
        self.start(quiet="2")
        self.assertIn("no live runtimes", self.call("pair_runtimes", 2))
        self.edit("\n# changed on disk\n")
        changed_at = time.monotonic()
        code = self.wait_exit(60)
        stderr = "".join(self.err)
        self.assertEqual(code, 0, stderr[-2000:])
        self.assertIn("code updated on disk", stderr)
        self.assertIn("idle, exiting so the next call starts the new code", stderr)
        self.assertGreaterEqual(time.monotonic() - changed_at, 0.2)
        pairs = self.home / "pairs"
        self.assertFalse((pairs / "handoff").exists() and any((pairs / "handoff").iterdir()))
        for path in pairs.rglob("*"):
            if path.is_file() and path.suffix in (".json", ".log"):
                text = path.read_text(encoding="utf-8", errors="replace")
                for marker in ("BACKGROUND LOST", "ORPHANED", "CRASHED"):
                    self.assertNotIn(marker, text, path)

    def test_another_host_is_not_armed(self):
        self.start(quiet="0.5", client="codex-mcp-client")
        self.edit("\n# changed on disk\n")
        self.assertIsNone(self.wait_exit(5))
        self.assertIn("restart this session to use it", self.call("pair_runtimes", 2))

    def test_a_call_after_the_commit_gets_an_explicit_error(self):
        self.start(quiet="0.5", hold="5")
        self.edit("\n# changed on disk\n")
        self.assertTrue(self.wait_stderr("idle, exiting", 60), "".join(self.err)[-2000:])
        reply = self.rpc("tools/call", {"name": "pair_runtimes", "arguments": {}}, 7, timeout=10)
        text = json.dumps(reply)
        self.assertIn("restarting to load updated code", text)
        self.assertEqual(self.wait_exit(30), 0)

    def test_import_failure_stays_up_until_fixed(self):
        self.start(quiet="0.5")
        self.edit("\ndef broken(:\n")
        self.assertIsNone(self.wait_exit(12))
        # Still serving on the loaded code, and says why it stays. Polled: on
        # a slow runner the import check may not have run yet (the status
        # then says what it waits for), but it must within the bound.
        deadline, rid, runtimes = time.monotonic() + 45, 2, ""
        while "does not import" not in runtimes and time.monotonic() < deadline:
            if rid > 2:
                time.sleep(1.5)  # leave idle gaps longer than quiet=0.5 s
            runtimes, rid = self.call("pair_runtimes", rid), rid + 1
        self.assertIn("does not import", runtimes)
        self.assertIsNone(self.proc.poll(), "the server stays up on the loaded code")
        stderr = "".join(self.err)
        self.assertEqual(stderr.count("does not import"), 1, stderr[-2000:])
        path = self.src / "claude_squared" / "tool_details.py"
        path.write_text(path.read_text(encoding="utf-8").replace("\ndef broken(:\n", "\n# fixed\n"),
                        encoding="utf-8")
        self.assertEqual(self.wait_exit(60), 0, "".join(self.err)[-2000:])


if __name__ == "__main__":
    unittest.main()
