"""The backend seam (release 1 of the Antigravity design): a THIRD backend
must never fall into a Claude or Codex path. Offline, no model calls, all
package state in a fresh home.

A test-only adapter ("fakeback", minimal capabilities: no steer, soft stop,
fork, rewind, handoff, connectors, API billing, warm runtime or shutdown
survival) is registered for the duration of each test, and every MCP tool and
terminal command is called on one of its pairs. Each call must either work
or raise ``UnsupportedForBackend`` naming the backend. Sentinels on the
Claude and Codex adapters, their runtimes, every subprocess spawn and the
backend-only helpers record any leak; the reply text must not mention
either backend. A second class runs the same table against a backend this
server knows by name but has no adapter for ("antigravity" before release 2,
as an entry written by a newer server): only backend-neutral tools work.
The tolerant defaults loader and the registry round-trip are pinned at the
end."""
import asyncio
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = ROOT / ".test-homes"
SCRATCH.mkdir(exist_ok=True)
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="seam-", ignore_cleanup_errors=True)
# Isolation BEFORE importing the package: the import runs an orphan sweep.
os.environ["CLAUDE_HOME"] = str(Path(HOME.name) / "claude")
os.environ["CODEX_HOME"] = str(Path(HOME.name) / "codex")
os.environ.pop("CLAUDE_CONFIG_DIR", None)
sys.path.insert(0, str(ROOT / "src"))
from claude_squared import __main__ as CLI  # noqa: E402
from claude_squared import _auto_watch as H  # noqa: E402
from claude_squared import _wait_script as W  # noqa: E402
from claude_squared import activity as ACT  # noqa: E402
from claude_squared import async_tasks as A  # noqa: E402
from claude_squared import codex_appserver as CXA  # noqa: E402
from claude_squared import codex_models as CM  # noqa: E402
from claude_squared import codex_plan as CP  # noqa: E402
from claude_squared import connectors as CONN  # noqa: E402
from claude_squared import models as M  # noqa: E402
from claude_squared import registry as R  # noqa: E402
from claude_squared import runtime as RT  # noqa: E402
from claude_squared import server as S  # noqa: E402
from claude_squared import settings as ST  # noqa: E402
from claude_squared.adapters import codex as CX  # noqa: E402
from claude_squared.adapters.base import BackendCapabilities, PairAdapter  # noqa: E402
from claude_squared.adapters.claude import ClaudeAdapter  # noqa: E402
from claude_squared.errors import PairError, UnsupportedForBackend  # noqa: E402
from claude_squared.models import (  # noqa: E402
    CompactResult, ContextReport, CreateResult, PairSpec, SendResult)

FAKE = "fakeback"
KNOWN_UNREGISTERED = "antigravity"
# Outcome categories for _Base.check.
OK, REFUSE, ERROR, EXIT = "ok", "refuse", "error", "exit"


def tool(value):
    return getattr(value, "fn", value)


class Leak(AssertionError):
    pass


class FakeAdapter(PairAdapter):
    """A third backend with the smallest capability set: every optional
    feature off, so each tool must refuse it cleanly or use the neutral
    adapter calls only."""

    backend_name = FAKE
    label = "Fakeback"
    capabilities = BackendCapabilities(invoke=True, native_context=True)
    calls: list[str] = []

    def create(self, spec, initial_message=None):
        self.calls.append("create")
        return CreateResult(name=spec.name, session_id=f"fake-{uuid.uuid4().hex[:8]}")

    def send(self, spec, message, *, model=None, effort=None, permission_mode=None,
             timeout_seconds=300, **_):
        self.calls.append("send")
        return SendResult(name=spec.name, response=f"echo: {message[:40]}", session_id=spec.session_id,
                          model_used=spec.model, cost_usd=None, duration_ms=1)

    def compact(self, spec, steering_prompt=None, timeout_seconds=600, should_stop=None, **_):
        self.calls.append("compact")
        return CompactResult(name=spec.name, session_id=spec.session_id, pre_tokens=1000,
                             post_tokens=100, duration_ms=1, trigger="manual")

    def context(self, spec, timeout_seconds=60):
        self.calls.append("context")
        return ContextReport(name=spec.name, session_id=spec.session_id, model=spec.model,
                             tokens_used=1000, tokens_max=100000, percent=1.0, raw_markdown="1k/100k")

    def invoke_skill(self, spec, skill_name, args=None, timeout_seconds=300):
        self.calls.append("invoke")
        return self.send(spec, f"/{skill_name} {args or ''}")

    def transcript_path(self, spec):
        return None

    def session_exists(self, spec):
        return True


# Replies about every backend (global settings, the tool catalogue), where
# naming Claude and Codex is the content, not a leak.
GLOBAL_TEXT = {"pair_settings_get", "pair_actions", "pair_actions all", "pair_actions verbose",
               "cli notifications"}

# Text that may legitimately contain a backend's name in any reply: our own
# package/home names, and the test's temp home.
_NEUTRAL = ("claude-squared", "claude_squared", ".claude", "claude_home", "claude-squared-note",
            "\claude\pairs", "/claude/pairs", "long opus briefings")


def backend_words(text: str) -> list[str]:
    low = text.lower().replace(HOME.name.lower().replace("\\", "/"), "").replace(HOME.name.lower(), "")
    for token in _NEUTRAL:
        low = low.replace(token, "")
    return [w for w in ("codex", "claude", "gpt-", "opus", "sonnet") if w in low]


class _Base(unittest.TestCase):
    backend = FAKE
    registered = True

    def setUp(self):
        self.leaks: list[str] = []
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(M, "BACKENDS", M.BACKENDS + ((FAKE,) if FAKE not in M.BACKENDS else ())))
        if self.registered:
            self.stack.enter_context(patch.dict(S._ADAPTERS, {self.backend: FakeAdapter}))
        else:
            # A known backend id this server has no adapter for (antigravity
            # has one since release 2: take it out for this test).
            self.stack.enter_context(patch.dict(S._ADAPTERS))
            S._ADAPTERS.pop(self.backend, None)
        self._install_sentinels()
        self.name = f"p{uuid.uuid4().hex[:6]}"
        self.cwd = str(Path(HOME.name) / "work")
        Path(self.cwd).mkdir(exist_ok=True)
        R.add_pair(PairSpec(name=self.name, backend=self.backend, session_id=f"fake-{uuid.uuid4().hex[:8]}",
                            model="fake-model", effort="high", permission_mode="workspace", cwd=self.cwd))
        self.addCleanup(self._forget)

    def _forget(self):
        try:
            R.remove_pair(self.name)
        except Exception:
            pass

    def _sentinel(self, label):
        def hit(*args, **kwargs):
            # Name the package line that called it, for the audit list.
            where = next((f"{Path(f.filename).name}:{f.lineno}" for f in reversed(traceback.extract_stack()[:-1])
                          if "claude_squared" in f.filename), "?")
            self.leaks.append(f"{label} @ {where}")
            raise Leak(f"third backend fell into {label}")
        return hit

    def _install_sentinels(self):
        targets = [
            (ClaudeAdapter, "__init__", "ClaudeAdapter()"),
            (ClaudeAdapter, "validate_backend_options", "ClaudeAdapter.validate_backend_options"),
            (CX.CodexAdapter, "__init__", "CodexAdapter()"),
            (CX.CodexAdapter, "validate_backend_options", "CodexAdapter.validate_backend_options"),
            (RT.PairRuntime, "__init__", "PairRuntime()"),
            (CXA.AppServerRuntime, "__init__", "AppServerRuntime()"),
            (subprocess.Popen, "__init__", "subprocess.Popen"),
            (CM, "resolve_codex_model", "codex_models.resolve_codex_model"),
            (CM, "newer_generation_available", "codex_models.newer_generation_available"),
            (CX, "sandbox_notes", "codex sandbox_notes"),
            (CX, "sandbox_support_note", "codex sandbox_support_note"),
            (CX, "inflight_info", "codex inflight_info"),
            (CX, "stop_detached", "codex stop_detached"),
            (CP, "warning", "codex_plan.warning"),
            (CONN, "claude_inventory", "connectors.claude_inventory"),
            (CONN, "codex_inventory", "connectors.codex_inventory"),
            (S, "_detect_parent_model", "server._detect_parent_model"),
            (CXA, "prepare_external_writer", "codex_appserver.prepare_external_writer"),
        ]
        for owner, attr, label in targets:
            if not hasattr(owner, attr):
                continue
            original = getattr(owner, attr)
            sentinel = self._sentinel(label)
            if isinstance(owner, type) and isinstance(owner.__dict__.get(attr), (staticmethod, classmethod)):
                sentinel = staticmethod(sentinel)
            self.stack.enter_context(patch.object(owner, attr, sentinel))
            del original
        # Backend-only adapter methods (Claude's _run_stream_json, …) on the
        # fake adapter: a Claude or Codex branch that runs on its adapter
        # instance records a leak here instead of an AttributeError a tool
        # may swallow (review 2026-12-30: pair_actions caught it and passed).
        for cls in (ClaudeAdapter, CX.CodexAdapter, CXA.AppServerAdapter):
            for attr, value in vars(cls).items():
                if attr.startswith("__") or hasattr(FakeAdapter, attr):
                    continue
                if callable(value) or isinstance(value, (staticmethod, classmethod)):
                    self.stack.enter_context(patch.object(
                        FakeAdapter, attr, self._sentinel(f"{cls.__name__}.{attr} on the fake adapter"),
                        create=True))

    # One call: works, or a clean refusal naming the backend; never a leak,
    # another exception, or a reply that names Claude or Codex. ``expect``
    # pins the outcome (OK, REFUSE, ERROR, EXIT) so a fallback cannot turn a
    # refusal into a neutral-looking error or reply and still pass (review
    # 2026-12-30: an ordinary PairError used to stand in for the refusal).
    def check(self, label, call, settle=True, expect=None):
        with self.subTest(label):
            before = len(self.leaks)
            out = io.StringIO()
            outcome = OK
            try:
                with redirect_stdout(out), redirect_stderr(io.StringIO()):
                    result = call()
            except UnsupportedForBackend as exc:
                self.assertIn(self.backend, str(exc), f"{label}: refusal must name the backend")
                result, outcome = str(exc), REFUSE
            except Leak:
                result, outcome = None, "leak"
            except PairError as exc:
                # A backend-neutral error is the tool working ("no log yet");
                # a wrapped refusal must be raised as UnsupportedForBackend.
                self.assertNotIn("UnsupportedForBackend", str(exc), f"{label}: refusal wrapped, raise it directly")
                result, outcome = str(exc), ERROR
            except SystemExit as exc:
                result, outcome = out.getvalue() + f"\n(exit {exc.code})", EXIT
            except Exception:
                self.fail(f"{label} raised instead of working or refusing:\n{traceback.format_exc()}")
            if os.environ.get("SEAM_DUMP_OUTCOMES"):
                print(f"OUTCOME {type(self).__name__} {label!r}: {outcome}", file=sys.__stderr__)
            if expect is not None:
                self.assertEqual(outcome, expect, f"{label}: expected {expect}, got {outcome}:\n"
                                                  f"{str(result)[:800]}")
            if settle:
                self._settle()
            self.assertEqual(self.leaks[before:], [], f"{label} fell into a Claude/Codex path")
            text = (result if isinstance(result, str) else "") + out.getvalue()
            if label not in GLOBAL_TEXT:
                self.assertEqual(backend_words(text), [], f"{label} reply names another backend:\n{text[:1500]}")
            return result

    def _settle(self, timeout=10.0):
        """Wait for this pair's async tasks to leave 'running'."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not A.list_running_task_ids_for_pair(self.name):
                return
            time.sleep(0.05)
        self.fail("async task still running after 10 s")

    def _foreign_task(self, **extra):
        """A running task owned by another live process (the test's parent)."""
        tid = str(uuid.uuid4())
        extra.setdefault("owner_pid", os.getppid())
        state = A.AsyncTaskState(task_id=tid, pair_name=self.name, message="foreign", status="running",
                                 started_at=datetime.utcnow(), **extra)
        (R.async_dir() / f"{tid}.json").write_text(state.model_dump_json(), encoding="utf-8")
        self.addCleanup(lambda: [p.unlink(missing_ok=True) for p in R.async_dir().glob(f"{tid}*")])
        return tid

    def last_task(self):
        tid = A.latest_task_id_for_pair(self.name)
        return A.load_task(tid) if tid else None

    def table(self):
        """(label, expected with the fake adapter registered, expected for a
        known backend with no adapter, call), run in order on one pair."""
        n = self.name
        tid = lambda: A.latest_task_id_for_pair(n) or "missing"  # noqa: E731
        return [
            ("pair_send", OK, REFUSE, lambda: asyncio.run(tool(S.pair_send)(n, "hello"))),
            ("pair_send_async", OK, REFUSE, lambda: tool(S.pair_send_async)(n, "hello again")),
            ("pair_send_async steer=True", OK, REFUSE, lambda: tool(S.pair_send_async)(n, "steer me", steer=True)),
            ("pair_send_async steer=False", OK, REFUSE, lambda: tool(S.pair_send_async)(n, "queue me", steer=False)),
            ("pair_poll", OK, ERROR, lambda: tool(S.pair_poll)(tid())),
            ("pair_poll summary", OK, ERROR, lambda: tool(S.pair_poll)(tid(), summary=True, with_turn_log=True)),
            ("pair_list", OK, OK, lambda: tool(S.pair_list)()),
            ("pair_list verbose", OK, OK, lambda: tool(S.pair_list)(verbose=True)),
            ("pair_info", OK, OK, lambda: tool(S.pair_info)(n)),
            ("pair_info verbose", OK, OK, lambda: tool(S.pair_info)(n, verbose=True)),
            ("pair_status", OK, OK, lambda: tool(S.pair_status)(n)),
            ("pair_status verbose", OK, OK, lambda: tool(S.pair_status)(n, verbose=True)),
            ("pair_transcript", REFUSE, REFUSE, lambda: tool(S.pair_transcript)(n)),
            ("pair_actions", OK, REFUSE, lambda: tool(S.pair_actions)(n)),
            ("pair_actions all", OK, OK, lambda: tool(S.pair_actions)()),
            ("pair_update purpose", OK, OK, lambda: tool(S.pair_update)(n, purpose="new purpose")),
            ("pair_update permission", OK, REFUSE, lambda: tool(S.pair_update)(n, permission_mode="read-only")),
            ("pair_update effort", OK, REFUSE, lambda: tool(S.pair_update)(n, effort="medium")),
            ("pair_update model", OK, REFUSE, lambda: tool(S.pair_update)(n, model="fake-model-2")),
            ("pair_update backend_options", REFUSE, REFUSE, lambda: tool(S.pair_update)(n, backend_options={"x": 1})),
            ("pair_update disallowed_tools", REFUSE, REFUSE, lambda: tool(S.pair_update)(n, disallowed_tools=["Bash"])),
            ("pair_update mcp_whitelist", REFUSE, REFUSE, lambda: tool(S.pair_update)(n, mcp_whitelist=["github"])),
            ("pair_billing api", REFUSE, REFUSE, lambda: tool(S.pair_billing)(n, "api")),
            ("pair_billing plan", REFUSE, REFUSE, lambda: tool(S.pair_billing)(n, "plan")),
            ("pair_persist", OK, OK, lambda: tool(S.pair_persist)(n, True)),
            ("pair_tool_detail", REFUSE, REFUSE, lambda: tool(S.pair_tool_detail)(n, "T-1")),
            ("pair_log", ERROR, ERROR, lambda: tool(S.pair_log)(n)),
            ("pair_tail", OK, OK, lambda: tool(S.pair_tail)(n)),
            ("pair_runtimes", OK, OK, lambda: tool(S.pair_runtimes)()),
            ("pair_queue list", OK, OK, lambda: tool(S.pair_queue)(n)),
            ("pair_compact", OK, REFUSE, lambda: tool(S.pair_compact)(n, steering_prompt="keep the plan")),
            ("pair_context", OK, REFUSE, lambda: tool(S.pair_context)(n)),
            ("pair_invoke", OK, REFUSE, lambda: tool(S.pair_invoke)(n, "review", "now")),
            ("pair_fork", REFUSE, REFUSE, lambda: tool(S.pair_fork)(n, n + "-fork")),
            ("pair_rewind_points", REFUSE, REFUSE, lambda: tool(S.pair_rewind_points)(n)),
            ("pair_rewind", REFUSE, REFUSE, lambda: tool(S.pair_rewind)(n, 1)),
            ("pair_handoff", REFUSE, REFUSE, lambda: tool(S.pair_handoff)(n, n + "-h")),
            ("pair_stop", OK, OK, lambda: tool(S.pair_stop)(n)),
            ("pair_stop force", OK, OK, lambda: tool(S.pair_stop)(n, force=True)),
            ("pair_stop hard", OK, REFUSE, lambda: tool(S.pair_stop)(n, hard=True)),
            ("pair_clear", OK, REFUSE, lambda: tool(S.pair_clear)(n)),
            ("pair_settings_get", OK, OK, lambda: tool(S.pair_settings_get)(verbose=True)),
            ("pair_agent_list", OK, OK, lambda: tool(S.pair_agent_list)()),
            # Terminal commands (python -m claude_squared …).
            ("cli list", OK, OK, lambda: CLI._cmd_list([])),
            ("cli info", OK, OK, lambda: CLI._cmd_info([n])),
            ("cli context", OK, OK, lambda: CLI._cmd_context([n])),
            ("cli status", OK, OK, lambda: CLI._cmd_status([n])),
            ("cli log", OK, OK, lambda: CLI._cmd_log([n])),
            ("cli transcript", OK, OK, lambda: CLI._cmd_transcript([n])),
            ("cli poll", OK, OK, lambda: CLI._cmd_poll([n])),
            ("cli wait", OK, OK, lambda: CLI._cmd_wait([n, "--timeout", "1"])),
            ("cli stop", OK, OK, lambda: CLI._cmd_stop([n])),
            ("cli notifications", OK, OK, lambda: CLI._cmd_notifications([])),
            ("pair_forget", OK, REFUSE, lambda: tool(S.pair_forget)(n)),
        ]


class ThirdBackendGuard(_Base):
    """A registered third backend: every tool works or refuses cleanly."""

    def test_every_tool_and_command(self):
        for label, with_adapter, without, call in self.table():
            self.check(label, call, expect=with_adapter if self.registered else without)

    def test_create_and_adopt(self):
        name = f"c{uuid.uuid4().hex[:6]}"
        self.addCleanup(lambda: R.registry_path().exists() and name in R.load().pairs and R.remove_pair(name))
        out = self.check("pair_create", lambda: tool(S.pair_create)(
            name, backend=FAKE, model="fake-model", cwd=self.cwd, initial_message="brief"))
        self.assertIn("Created", out or "")
        spec = R.get_pair(name)
        self.assertEqual(spec.backend, FAKE)
        self.assertTrue(spec.session_id.startswith("fake-"))
        # Effort: an unknown backend's effort is kept as typed, never coerced
        # against the Claude (or Codex) effort set.
        self.assertEqual(spec.effort, "high")
        self.check("pair_create effort", lambda: tool(S.pair_create)(
            name + "e", backend=FAKE, model="fake-model", effort="ultra", cwd=self.cwd))
        if (name + "e") in R.load().pairs:
            self.assertEqual(R.get_pair(name + "e").effort, "ultra")
            R.remove_pair(name + "e")
        self.check("pair_create connectors", lambda: tool(S.pair_create)(
            name + "m", backend=FAKE, model="fake-model", cwd=self.cwd, mcp_whitelist=["github"]))
        self.check("pair_create disallowed", lambda: tool(S.pair_create)(
            name + "d", backend=FAKE, model="fake-model", cwd=self.cwd, disallowed_tools=["Bash"]))
        self.check("pair_adopt", lambda: tool(S.pair_adopt)(
            name + "a", "fake-thread", model="fake-model", backend=FAKE, cwd=self.cwd))
        for extra in ("m", "d", "a"):
            if (name + extra) in R.load().pairs:
                R.remove_pair(name + extra)

    def test_steer_is_refused_or_queued_neutrally(self):
        out = self.check("steer=True", lambda: tool(S.pair_send_async)(self.name, "steer", steer=True))
        self.assertIn("Fakeback pairs cannot be steered", out or "")

    def test_actions_structured_result(self):
        # Review 2026-12-30, finding 6: a Claude command probe on this pair
        # failed inside pair_actions' own try and the text reply still passed.
        out = self.check("pair_actions verbose", lambda: tool(S.pair_actions)(self.name, verbose=True), expect=OK)
        data = json.loads(out)
        self.assertEqual((data["pair_skills"], data["pair_agents"]), ([], []))
        self.assertEqual(data["pair_skills_error"], f"listing a {FAKE} pair's commands is not supported yet")

    def test_refusals_name_the_capability(self):
        for label, call, word in (
                ("fork", lambda: tool(S.pair_fork)(self.name), "pair_fork"),
                ("rewind", lambda: tool(S.pair_rewind_points)(self.name), "pair_rewind"),
                ("handoff", lambda: tool(S.pair_handoff)(self.name), "pair_handoff"),
                ("billing", lambda: tool(S.pair_billing)(self.name, "api"), "pair_billing")):
            with self.subTest(label):
                with self.assertRaises(UnsupportedForBackend) as cm:
                    call()
                self.assertIn(word, str(cm.exception))

    def test_wait_script_and_hook(self):
        # A finished send with a context figure: wait.py reports it and the
        # hook's notice builds, with no backend-specific alert wording.
        asyncio.run(tool(S.pair_send)(self.name, "hello"))
        script = W.install_wait_script(Path(HOME.name) / f"wait-{uuid.uuid4().hex[:8]}.py")
        reader = runpy.run_path(str(script))
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = reader["main"]([self.name, "--timeout", "20"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(backend_words(out.getvalue()), [], out.getvalue())
        notice = H._notice(R.pairs_dir(), self.name, 0, "", reader)
        self.assertEqual(backend_words(notice or ""), [], notice)
        # The stdlib view: no compaction estimate for a backend it doesn't know.
        self.assertIsNone(ACT.compaction_point(100000, FAKE))
        self.assertIsNone(reader["compaction_point"](100000, FAKE))


class KnownBackendWithoutAdapter(_Base):
    """A registry entry for a backend this server has no adapter for (written
    by a newer server): neutral tools work; everything else refuses."""

    backend = KNOWN_UNREGISTERED
    registered = False

    def test_every_tool_and_command(self):
        for label, with_adapter, without, call in self.table():
            self.check(label, call, expect=with_adapter if self.registered else without)

    def test_create_refused(self):
        with self.assertRaises(UnsupportedForBackend) as cm:
            tool(S.pair_create)(f"c{uuid.uuid4().hex[:6]}", backend=KNOWN_UNREGISTERED, model="x", cwd=self.cwd)
        self.assertIn(KNOWN_UNREGISTERED, str(cm.exception))

    def test_forget_refused_but_list_and_info_work(self):
        # Review 2026-12-30: forgetting here raced a send being queued and a
        # re-registration, so it refuses outright, before touching anything.
        tid = self._foreign_task(execution="warm")
        with self.assertRaises(UnsupportedForBackend) as cm:
            tool(S.pair_forget)(self.name)
        self.assertIn(f"can't run {KNOWN_UNREGISTERED} pairs", str(cm.exception))
        self.assertIn(self.name, R.load().pairs)
        self.assertFalse((R.async_dir() / f"{tid}.cancel").exists())
        self.assertIn(self.name, self.check("pair_list", lambda: tool(S.pair_list)(), settle=False, expect=OK))
        self.assertIn(self.name, self.check("pair_info", lambda: tool(S.pair_info)(self.name), settle=False,
                                            expect=OK))

    def test_hard_stop_refuses_before_cancelling(self):
        # Review 2026-12-30, finding 5: the refusal used to come after the
        # .cancel file was written, so work was interrupted anyway.
        tid = self._foreign_task(execution="warm")
        with self.assertRaises(UnsupportedForBackend):
            tool(S.pair_stop)(self.name, hard=True)
        self.assertFalse((R.async_dir() / f"{tid}.cancel").exists())
        # A plain stop still reaches the owner's worker.
        self.check("pair_stop", lambda: tool(S.pair_stop)(self.name), settle=False, expect=OK)
        self.assertTrue((R.async_dir() / f"{tid}.cancel").exists())


class FakeWarmAdapter(FakeAdapter):
    capabilities = BackendCapabilities(steer=True, soft_stop=True, warm_runtime=True,
                                       invoke=True, native_context=True)


class FakeWarmRuntime(RT.WarmRuntimeState):
    """A third backend's warm runtime: runtime.WarmRuntime and nothing more."""

    kind = "fakewarm"

    def __init__(self, spec):
        self.spec = spec
        self.started_at = datetime.utcnow()
        self.last_activity = datetime.utcnow()
        self.log_dir = R.logs_dir() / spec.name
        self.proc = None
        self._current_scope = self._implicit_scope = self._wake_at = self._last_log_activity_at = None
        self._bg_tasks = ()
        self._input_lock = __import__("threading").Lock()
        self.steers: list[str] = []
        self.stopped = 0
        self.active: set[str] = set()

    def is_alive(self):
        return self.stopped == 0

    def pending_work(self):
        return []

    pending_background_tasks = pending_work

    def active_task_ids(self):
        return set(self.active)

    def has_untracked_turn(self):
        return False

    def steer(self, message, *, join_hard_timeout=True, queued_ahead=()):
        self.steers.append(message)
        return (next(iter(self.active)), "Follow-up written to the running turn") if self.active else (
            None, "no send from this MCP server is running")

    def stop(self, reason=None):
        self.stopped += 1

    def close_stdin(self):
        return None


class ThirdWarmRuntime(_Base):
    """A third backend with a warm runtime: the server, the evictor and
    self-update drive it through runtime.WarmRuntime only."""

    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.dict(S._ADAPTERS, {FAKE: FakeWarmAdapter}))
        self.rt = FakeWarmRuntime(R.get_pair(self.name))
        reg = RT.registry()
        with reg._lock:
            reg._runtimes[self.name] = self.rt
        self.addCleanup(lambda: reg._runtimes.pop(self.name, None))

    def test_steer_joins_through_the_protocol(self):
        self.rt.active = {"t-running"}
        self.rt._current_scope = object()
        out = self.check("steer", lambda: tool(S.pair_send_async)(self.name, "also this", steer=True))
        self.assertEqual(self.rt.steers, ["also this"])
        self.assertIn("t-running", out)

    def test_force_stop_and_soft_stop(self):
        self.check("soft stop", lambda: tool(S.pair_stop)(self.name))
        self.assertEqual(self.rt.stopped, 0)
        out = self.check("force stop", lambda: tool(S.pair_stop)(self.name, force=True))
        self.assertEqual(self.rt.stopped, 1)
        self.assertIn("stopped the runtime process tree", out)

    def test_persist_status_runtimes(self):
        self.check("persist", lambda: tool(S.pair_persist)(self.name, True))
        self.assertTrue(self.rt.spec.persistent)
        self.check("status", lambda: tool(S.pair_status)(self.name))
        self.check("runtimes", lambda: tool(S.pair_runtimes)())
        self.assertEqual(RT.registry().status()[self.name]["kind"], "fakewarm")

    def test_evictor_and_self_update(self):
        from claude_squared import self_update as U
        self.assertEqual(U._runtime_busy(self.name, self.rt, 0), [])
        self.rt._current_scope = SimpleScope()
        self.assertEqual(U._runtime_busy(self.name, self.rt, 0), [f"{self.name}: turn open"])
        RT.registry()._evict_idle()
        self.assertEqual(self.rt.stopped, 0)  # busy: never evicted
        self.rt._current_scope = None
        self.rt.last_activity = datetime(2000, 1, 1)
        RT.registry()._evict_idle()
        self.assertEqual(self.rt.stopped, 1)
        self.assertEqual(self.leaks, [])

    def test_send_now_target(self):
        rt, why = S._send_now_target(R.get_pair(self.name))
        self.assertIs(rt, self.rt)
        with patch.dict(S._ADAPTERS, {FAKE: FakeAdapter}):
            rt, why = S._send_now_target(R.get_pair(self.name))
        self.assertIsNone(rt)
        self.assertEqual(why, "Fakeback pairs can't be steered")


class UncertainWarmAdapter(FakeWarmAdapter):
    def send(self, spec, message, **kwargs):
        result = super().send(spec, message, **kwargs)
        result.terminal_reason = "runtime_uncertain"
        result.safety_signal = "steer delivery could not be confirmed"
        return result


class WarmTaskSemantics(ThirdWarmRuntime):
    """Task-level behaviour for another backend's warm runtime, keyed on the
    persisted AsyncTaskState.execution, never on the Codex fields."""

    def test_local_send_is_classified_warm(self):
        asyncio.run(tool(S.pair_send)(self.name, "hello"))
        task = self.last_task()
        self.assertEqual((task.status, task.execution, task.codex_runtime), ("done", "warm", None))
        self.assertIsNone(task.events_path)
        self.assertIsNone(task.child_pid)
        raw = json.loads((R.async_dir() / f"{task.task_id}.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["execution"], "warm")

    def test_uncertain_result_fails_and_keeps_the_reply(self):
        with patch.dict(S._ADAPTERS, {FAKE: UncertainWarmAdapter}):
            tool(S.pair_send_async)(self.name, "maybe", steer=False)
            self._settle()
        task = A.load_task(A.latest_task_id_for_pair(self.name))
        self.assertEqual(task.status, "failed")
        self.assertEqual(task.error, "steer delivery could not be confirmed")
        self.assertEqual(task.result.response, "echo: maybe")
        # Rendered, the failure keeps its partial answer: pair_poll ...
        polled = self.check("poll", lambda: tool(S.pair_poll)(task.task_id))
        self.assertIn("failed: steer delivery could not be confirmed", polled)
        self.assertIn("echo: maybe", polled)
        # ... and the synchronous pair_send's error.
        with patch.dict(S._ADAPTERS, {FAKE: UncertainWarmAdapter}):
            with self.assertRaises(PairError) as cm:
                asyncio.run(tool(S.pair_send)(self.name, "again"))
        self.assertIn("steer delivery could not be confirmed", str(cm.exception))
        self.assertIn("echo: again", str(cm.exception))

    def test_claim_turn_needs_no_codex_attributes(self):
        reg, turn = RT.registry(), SimpleScope()
        self.assertFalse(reg.claim_turn(self.rt, turn, started=False))  # one is registered
        self.assertTrue(reg.claim_turn(self.rt, turn, started=True))
        self.assertTrue(self.rt.busy)
        self.assertFalse(reg.claim_turn(self.rt, SimpleScope(), started=True))  # busy

    def test_force_stop_from_another_process(self):
        tid = self._foreign_task(execution="warm")
        out = self.check("force stop", lambda: tool(S.pair_stop)(self.name, force=True), settle=False)
        self.assertEqual((R.async_dir() / f"{tid}.cancel").read_bytes(), b"force")
        self.assertIn("stop marker written", out)
        # A soft request never downgrades a force already published.
        self.assertTrue(A.request_task_stop(tid))
        self.assertEqual((R.async_dir() / f"{tid}.cancel").read_bytes(), b"force")

    def test_soft_stop_from_another_process_stays_soft(self):
        tid = self._foreign_task(execution="warm")
        self.check("soft stop", lambda: tool(S.pair_stop)(self.name), settle=False)
        self.assertEqual((R.async_dir() / f"{tid}.cancel").read_bytes(), b"stop requested")

    def test_plain_task_force_stays_a_plain_request(self):
        # A task not classified warm (an older record, or a one-shot backend).
        tid = self._foreign_task()
        self.check("force stop", lambda: tool(S.pair_stop)(self.name, force=True), settle=False)
        self.assertEqual((R.async_dir() / f"{tid}.cancel").read_bytes(), b"stop requested")

    def test_untracked_synchronous_operation(self):
        self.rt.has_untracked_turn = lambda: True
        out = self.check("soft stop", lambda: tool(S.pair_stop)(self.name))
        self.assertIn("synchronous operation with no task", out)
        self.assertEqual(self.rt.stopped, 0)
        self.check("force stop", lambda: tool(S.pair_stop)(self.name, force=True))
        self.assertEqual(self.rt.stopped, 1)

    def test_orphan_wording_and_old_records(self):
        tid = self._foreign_task(execution="warm")
        state = A.load_task(tid)
        self.assertTrue(A.runs_in_warm_runtime(state))
        self.assertEqual(A._orphan_message(state), A.WARM_ORPHAN)
        self.assertEqual(backend_words(A.WARM_ORPHAN), [])
        # A record written before the field existed reads as before.
        raw = json.loads((R.async_dir() / f"{tid}.json").read_text(encoding="utf-8"))
        raw.pop("execution")
        old = A.AsyncTaskState.model_validate(raw)
        self.assertIsNone(old.execution)
        self.assertFalse(A.runs_in_warm_runtime(old))


class SimpleScope:
    result_snapshot = None


class Vocabulary(unittest.TestCase):
    def test_known_backends(self):
        self.assertEqual(M.BACKENDS[:2], ("claude", "codex"))
        self.assertIn(KNOWN_UNREGISTERED, M.BACKENDS)
        self.assertEqual(M.infer_backend("gemini-4-neon"), "claude")  # unchanged: explicit only

    def test_capabilities(self):
        from claude_squared.codex_appserver import AppServerAdapter
        claude, cx, app = ClaudeAdapter.capabilities, CX.CodexAdapter.capabilities, AppServerAdapter.capabilities
        self.assertTrue(claude.steer and claude.soft_stop and claude.warm_runtime and claude.api_billing)
        self.assertTrue(claude.handoff_source and not claude.handoff_target)
        self.assertFalse(cx.steer or cx.soft_stop or cx.warm_runtime or cx.api_billing or cx.handoff_source)
        self.assertTrue(cx.handoff_target and cx.fork and cx.rewind and cx.shutdown_survival)
        self.assertTrue(app.steer and app.soft_stop and app.warm_runtime and app.fork and app.rewind)
        self.assertFalse(app.shutdown_survival)
        self.assertEqual(BackendCapabilities(), BackendCapabilities(**{f: False for f in BackendCapabilities.__dataclass_fields__}))

    def test_permission_and_effort_for_unknown_backend(self):
        self.assertNotIn("--permission-mode", M.permission_native("auto", KNOWN_UNREGISTERED))
        self.assertNotIn("-s ", M.permission_native("auto", KNOWN_UNREGISTERED))
        self.assertEqual(M.coerce_effort_for_model("x", "ultra", KNOWN_UNREGISTERED), ("ultra", None))
        spec = PairSpec(name="v", backend=KNOWN_UNREGISTERED, session_id="s", model="x", effort="xhigh")
        self.assertEqual(spec.effort, "xhigh")

    def test_runtime_protocol(self):
        from claude_squared.codex_appserver import AppServerRuntime
        # Derived from the Protocol itself (review 2026-12-30): its methods
        # and properties, plus ``kind``; the other annotated attributes are
        # set per instance.
        members = {k for k, v in vars(RT.WarmRuntime).items()
                   if not k.startswith("_") and (callable(v) or isinstance(v, property))}
        members.add("kind")
        self.assertTrue({"busy", "turn_phase", "steer", "stop", "begin_turn", "close_stdin"} <= members, members)
        for cls in (RT.PairRuntime, AppServerRuntime, FakeWarmRuntime):
            for member in members:
                self.assertTrue(hasattr(cls, member), f"{cls.__name__} lacks {member}")


class TolerantDefaults(unittest.TestCase):
    def setUp(self):
        self.path = R.pairs_dir() / "defaults.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(lambda: self.path.unlink(missing_ok=True))

    def test_unknown_and_invalid_keys_survive_a_write(self):
        self.path.write_text(json.dumps({
            "model": "opus", "effort": "high",
            "future_key": {"nested": [1, 2]},
            "persistent": "not-a-bool",
            "backend": "antigravity",
        }), encoding="utf-8")
        d = ST.load_defaults()
        self.assertEqual(d.model, "opus")
        self.assertIsNone(d.persistent)  # invalid → ignored for use
        tool(S.pair_settings_set)(effort="medium")
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["effort"], "medium")
        self.assertEqual(raw["model"], "opus")
        self.assertEqual(raw["future_key"], {"nested": [1, 2]})
        self.assertEqual(raw["persistent"], "not-a-bool")
        self.assertEqual(raw["backend"], "antigravity")

    def test_invalid_key_replaced_when_set(self):
        self.path.write_text(json.dumps({"persistent": "nope", "future_key": 1}), encoding="utf-8")
        tool(S.pair_settings_set)(persistent=True)
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertIs(raw["persistent"], True)
        self.assertEqual(raw["future_key"], 1)

    def test_reset_clears_everything(self):
        self.path.write_text(json.dumps({"future_key": 1}), encoding="utf-8")
        tool(S.pair_settings_reset)()
        self.assertFalse(self.path.exists() and json.loads(self.path.read_text(encoding="utf-8")))

    def test_backend_default_needs_an_adapter(self):
        with self.assertRaises(PairError):
            tool(S.pair_settings_set)(backend=KNOWN_UNREGISTERED)


class StoredDefaults(_Base):
    """pair_create with a defaults file this server can't fully use (review
    2026-12-30, findings 1 and 2), and the ordinary file that must behave as
    before. Sentinels from _Base: a Claude or Codex fallback is a leak."""

    def setUp(self):
        super().setUp()
        self.path = R.pairs_dir() / "defaults.json"
        self.addCleanup(lambda: self.path.unlink(missing_ok=True))
        self.new = f"d{uuid.uuid4().hex[:6]}"
        self.addCleanup(lambda: self.new in R.load().pairs and R.remove_pair(self.new))
        # The stored backend must have no adapter here (agy has one on this branch).
        self.stack.enter_context(patch.dict(S._ADAPTERS))
        S._ADAPTERS.pop(KNOWN_UNREGISTERED, None)
        FakeAdapter.calls.clear()

    def store(self, **data):
        self.path.write_text(json.dumps(data), encoding="utf-8")

    def create(self, **kw):
        return tool(S.pair_create)(self.new, cwd=self.cwd, **kw)

    def test_default_backend_without_adapter_refuses(self):
        self.store(backend=KNOWN_UNREGISTERED, permission_mode="read-only")
        with self.assertRaises(UnsupportedForBackend) as cm:
            self.create(initial_message="brief")
        self.assertIn(KNOWN_UNREGISTERED, str(cm.exception))
        self.store(backend=KNOWN_UNREGISTERED, model="gemini-4-neon", permission_mode="workspace")
        with self.assertRaises(UnsupportedForBackend):
            self.create()
        self.assertEqual((self.leaks, FakeAdapter.calls), ([], []))
        self.assertNotIn(self.new, R.load().pairs)
        # An explicit backend still wins over the stored one.
        self.assertIn("Created", self.create(backend=FAKE, model="fake-model"))
        self.assertEqual(R.get_pair(self.new).backend, FAKE)

    def test_unknown_default_backend_refuses(self):
        self.store(backend="fourthback")
        with self.assertRaises(PairError) as cm:
            self.create()
        self.assertNotIsInstance(cm.exception, UnsupportedForBackend)
        self.assertIn("default backend", str(cm.exception))
        self.assertEqual(self.leaks, [])

    def test_backend_precedence(self):
        d = ST.PairDefaults(backend=KNOWN_UNREGISTERED)
        self.assertEqual(S._create_backend(None, None, d), KNOWN_UNREGISTERED)
        self.assertEqual(S._create_backend("codex", None, d), "codex")
        self.assertEqual(S._create_backend(None, "sol", d), "codex")
        self.assertEqual(S._create_backend(None, "opus", d), "claude")
        # Ordinary files: as before the seam.
        self.assertEqual(S._create_backend(None, None, ST.PairDefaults()), "claude")
        self.assertEqual(S._create_backend(None, None, ST.PairDefaults(backend="codex")), "codex")
        self.assertEqual(S._create_backend(None, None, ST.PairDefaults(model="sol")), "codex")
        self.assertEqual(S._create_backend(None, None, ST.PairDefaults(model="opus")), "claude")

    def test_invalid_default_permission_refuses_until_the_call_names_one(self):
        extra = str(Path(HOME.name) / "extra")
        Path(extra).mkdir(exist_ok=True)
        self.store(permission_mode="locked-down", extra_dirs=[extra], codex_runtime="appserver",
                   future_key={"secret-ish": "value"})
        with self.assertRaises(PairError) as cm:
            self.create(backend=FAKE, model="fake-model")
        self.assertIn("permission_mode", str(cm.exception))
        self.assertNotIn("create", FakeAdapter.calls)
        self.assertNotIn(self.new, R.load().pairs)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["permission_mode"], "locked-down")
        # Listed by name, raw value not printed.
        text = self.check("pair_settings_get", lambda: tool(S.pair_settings_get)(), expect=OK)
        self.assertIn("ignored (invalid here, kept in the file; shown as unset above): permission_mode", text)
        self.assertIn("unknown keys (a newer server's?, kept in the file): future_key", text)
        self.assertNotIn("locked-down", text)
        self.assertNotIn("secret-ish", text)
        data = json.loads(tool(S.pair_settings_get)(verbose=True))
        self.assertEqual((data["ignored_defaults"], data["unknown_default_keys"]), (["permission_mode"], ["future_key"]))
        self.assertNotIn("locked-down", json.dumps(data))
        # A valid level on the call resolves it.
        self.assertIn("Created", self.create(backend=FAKE, model="fake-model", permission_mode="read-only"))
        self.assertEqual(R.get_pair(self.new).permission_mode, "read-only")
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["permission_mode"], "locked-down")

    def test_one_defaults_read_per_create(self):
        # Review 2026-12-30: the backend and the settings were read from the
        # file separately, so a write in between mixed two configurations.
        self.store(permission_mode="read-only")
        choose = S._create_backend

        def choose_then_rewrite(*args):
            be = choose(*args)
            self.store(permission_mode="workspace")  # another writer, between the old reads
            return be
        with patch.object(S, "_create_backend", choose_then_rewrite):
            self.assertIn("Created", self.create(backend=FAKE, model="fake-model"))
        self.assertEqual(R.get_pair(self.new).permission_mode, "read-only")

    def test_ordinary_defaults_unchanged(self):
        extra = str(Path(HOME.name) / "extra")
        Path(extra).mkdir(exist_ok=True)
        self.store(permission_mode="workspace", extra_dirs=[extra], effort="high", persistent=True)
        d = ST.load_defaults()
        self.assertEqual((d.ignored_fields(), d.unknown_keys()), ([], []))
        self.assertIn("Created", self.create(backend=FAKE, model="fake-model"))
        spec = R.get_pair(self.new)
        self.assertEqual((spec.permission_mode, spec.persistent), ("workspace", True))
        self.assertIn(extra, [str(Path(p)) for p in spec.extra_dirs])
        text = tool(S.pair_settings_get)()
        self.assertNotIn("ignored (", text)
        self.assertNotIn("unknown keys", text)
        self.assertEqual(self.leaks, [])


class CodexRuntimeRepair(unittest.TestCase):
    """Review 2026-12-30, finding 4: pair_update repairs an invalid stored
    Codex runtime (the writer hook no longer validates the old one)."""

    def test_update_replaces_invalid_runtime(self):
        name = f"x{uuid.uuid4().hex[:6]}"
        R.add_pair(PairSpec(name=name, backend="codex", session_id=str(uuid.uuid4()), model="gpt-5.5",
                            effort="high", permission_mode="workspace", cwd=str(Path(HOME.name)),
                            backend_options={"runtime": "future"}))
        self.addCleanup(lambda: name in R.load().pairs and R.remove_pair(name))
        with patch.object(subprocess.Popen, "__init__", side_effect=AssertionError("no subprocess")):
            tool(S.pair_update)(name, backend_options={"runtime": "exec"})
        self.assertEqual(R.get_pair(name).backend_options.get("runtime"), "exec")


class _CountingRuntime:
    """Just enough of a dead Claude runtime for pair_stop's branch choice."""

    kind = "claude"

    def __init__(self):
        self.alive_polls = 0

    def is_alive(self):
        self.alive_polls += 1
        return False


class ClaudeStopPollsOnce(unittest.TestCase):
    def test_liveness_polled_once(self):
        # Review 2026-12-30, finding 7: the third-backend branch polled first.
        name = f"s{uuid.uuid4().hex[:6]}"
        R.add_pair(PairSpec(name=name, backend="claude", session_id=str(uuid.uuid4()), model="opus",
                            effort="high", permission_mode="workspace", cwd=str(Path(HOME.name))))
        self.addCleanup(lambda: name in R.load().pairs and R.remove_pair(name))
        rt, reg = _CountingRuntime(), RT.registry()
        with reg._lock:
            reg._runtimes[name] = rt
        self.addCleanup(lambda: reg._runtimes.pop(name, None))
        tool(S.pair_stop)(name)
        self.assertEqual(rt.alive_polls, 1)


class RegistryRoundTrip(unittest.TestCase):
    def test_third_backend_entry_survives_and_lists(self):
        name = f"r{uuid.uuid4().hex[:6]}"
        R.add_pair(PairSpec(name=name, backend=KNOWN_UNREGISTERED, session_id="conv-1", model="m"))
        self.addCleanup(lambda: R.remove_pair(name))
        raw = json.loads(R.registry_path().read_text(encoding="utf-8"))
        self.assertEqual(raw["version"], 3)
        self.assertEqual(raw["pairs"][name]["backend"], KNOWN_UNREGISTERED)
        self.assertEqual(R.get_pair(name).backend, KNOWN_UNREGISTERED)
        self.assertIn(name, tool(S.pair_list)())


if __name__ == "__main__":
    unittest.main()
