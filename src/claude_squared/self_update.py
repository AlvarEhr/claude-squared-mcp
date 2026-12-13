"""Quiet self-update (v0.27): an outdated server exits while idle.

The installed server is usually an editable install, so a merge or reinstall
changes the code on disk while every running server keeps what it imported.
Probed 2026-12-11 (CLI 2.1.332/2.1.339 and Desktop's bundled 2.1.345,
headless stream-json): when a stdio MCP server exits cleanly (code 0) after
answering a call, Claude Code starts a fresh server at the NEXT tool call for
it; that call succeeds normally (no error, no retry). No other host has been
measured, so the exit is armed only when the client named itself
``claude-code`` in the initialize handshake (both CLIs above do); any other
host gets a status line asking for a restart.

Detection is cheap: a stat fingerprint (relative path, size, mtime_ns of every
``.py`` file in the package) every ``CHECK_INTERVAL_SECONDS``; contents are
hashed only when that changes, and a touch with identical contents just moves
the baseline. A new tree must also hold still for one interval (a merge or
install in progress is not acted on) and compile and import in a child
interpreter.

The exit is gated on this process being fully idle (``busy_reasons``, with a
``QUIET_SECONDS`` window over MCP traffic and every runtime's activity) and on
the request gate: every MCP message passes ``GateMiddleware`` and every stdin
read calls ``note_input``, both under ``_gate``. The decision, the graceful
close of idle runtimes and the commit are fenced by that gate. A message that
arrives after the commit is answered with an error asking to call again. Exit
runs the process's normal atexit handlers (minus the own-task sweep the gate
made moot) and then ``os._exit(0)``. Details: docs/self-update.md.
"""
from __future__ import annotations

import atexit
from datetime import datetime, timedelta
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable

import claude_squared

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 60.0
# Nothing for this long before an exit is considered: no MCP message, no
# stdin byte, and no runtime log or stdout activity (a manager waiting with
# wait.py sends no MCP traffic while its pair works). Nothing here is urgent.
QUIET_SECONDS = 300.0
IMPORT_CHECK_TIMEOUT_SECONDS = 60.0
# Closed runtimes get this long (in all) to exit on stdin EOF; one that is
# still running after it vetoes the exit until it is gone.
RUNTIME_EXIT_WAIT_SECONDS = 20.0
# Bound on atexit handlers during the exit; past it the process exits anyway
# (a hung handler must not leave a server that parks every request).
EXIT_HANDLERS_BUDGET_SECONDS = 5.0
# After the handlers: time for error replies to messages that lost the race
# to be written before the process ends.
REPLY_GRACE_SECONDS = 0.5
# A request that arrives while idle runtimes are being closed waits at most
# this long for that phase to end, then proceeds (the exit is vetoed).
CLOSE_PHASE_WAIT_SECONDS = 30.0
# The only host measured to restart a server that exited (clientInfo.name).
RESTARTING_CLIENTS = frozenset({"claude-code"})
RESTARTING_MESSAGE = ("claude-squared is restarting to load updated code; this call was not run. "
                      "Call again: the next call starts the new server.")

ENV_SWITCH = "CLAUDE_SQUARED_AUTO_UPDATE"            # on|off: overrides the setting
ENV_INTERVAL = "CLAUDE_SQUARED_AUTO_UPDATE_INTERVAL"  # seconds (tests, live checks)
ENV_QUIET = "CLAUDE_SQUARED_AUTO_UPDATE_QUIET"        # seconds (tests, live checks)
# Seconds to hold between the commit and the exit (tests, live checks only):
# widens the window so a late call can be observed.
ENV_TEST_HOLD = "CLAUDE_SQUARED_AUTO_UPDATE_TEST_HOLD"
# Set in the import-check child: skip import-time side effects (the orphan
# sweep, the wait.py / auto_watch.py installs, the fingerprint).
ENV_IMPORT_CHECK = "CLAUDE_SQUARED_IMPORT_CHECK"

_VERSION_RE = re.compile(r"""^__version__\s*=\s*['"]([^'"]+)['"]""", re.M)


def import_check_child() -> bool:
    return os.environ.get(ENV_IMPORT_CHECK) == "1"


def package_dir() -> Path:
    return Path(claude_squared.__file__).resolve().parent


def _sources(root: Path) -> list[Path]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__" and not d.startswith("."))
        out.extend(Path(dirpath) / f for f in filenames if f.endswith(".py"))
    return sorted(out)


def stat_fingerprint(root: Path | None = None) -> str:
    """Hash of (relative path, size, mtime_ns) of every package source."""
    root = root or package_dir()
    h = hashlib.sha256()
    for path in _sources(root):
        try:
            st = path.stat()
        except OSError:
            continue  # removed mid-walk: the next check sees the settled tree
        h.update(f"{path.relative_to(root).as_posix()}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
    return h.hexdigest()


def content_fingerprint(root: Path | None = None) -> str:
    root = root or package_dir()
    h = hashlib.sha256()
    for path in _sources(root):
        try:
            data = path.read_bytes()
        except OSError:
            continue
        h.update(path.relative_to(root).as_posix().encode() + b"\0")
        h.update(hashlib.sha256(data).digest())
    return h.hexdigest()


def disk_version(root: Path | None = None) -> str | None:
    try:
        text = ((root or package_dir()) / "__init__.py").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    m = _VERSION_RE.search(text)
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# Request gate
# ---------------------------------------------------------------------------

_gate = threading.Lock()
_in_flight = 0
_last_activity = time.monotonic()  # server start counts as activity
_phase: str | None = None          # None | "closing" | "committed"
_vetoed = False
_phase_over = threading.Event()
_phase_over.set()
_supported = [False]               # set when the middleware is installed
_client: dict[str, str | None] = {"name": None, "version": None}


def note_input() -> None:
    """Called by the stdin reader for every chunk read: covers a request that
    has been read but not yet dispatched to the middleware."""
    global _last_activity, _vetoed
    with _gate:
        _last_activity = time.monotonic()
        if _phase == "closing":
            _vetoed = True


def _enter() -> str | None:
    """Count a message in. Returns the phase it met (None = proceed)."""
    global _in_flight, _last_activity, _vetoed
    with _gate:
        _last_activity = time.monotonic()
        if _phase == "closing":
            _vetoed = True
        elif _phase == "committed":
            return "committed"
        _in_flight += 1
        return _phase


def _leave() -> None:
    global _in_flight, _last_activity
    with _gate:
        _in_flight -= 1
        _last_activity = time.monotonic()


def note_client(info: Any) -> None:
    """The initialize handshake's clientInfo (an object or a dict)."""
    get = info.get if isinstance(info, dict) else (lambda k: getattr(info, k, None))
    name = get("name")
    if isinstance(name, str):
        _client.update(name=name, version=get("version") if isinstance(get("version"), str) else None)


def _client_from(context: Any) -> None:
    if context.method == "initialize":
        params = getattr(context.message, "params", None)
        info = getattr(params, "clientInfo", None)
        if info is not None:
            note_client(info)
            return
    if _client["name"] is None:
        # Older FastMCP versions may not route initialize through middleware:
        # the session keeps the handshake's parameters.
        try:
            note_client(context.fastmcp_context.session.client_params.clientInfo)
        except Exception:
            pass


def _make_middleware():
    try:
        from fastmcp.server.middleware import Middleware
        from mcp.types import ErrorData
        try:
            from mcp.shared.exceptions import McpError
        except ImportError:  # mcp 2.x renamed it
            from mcp.shared.exceptions import MCPError as McpError
    except ImportError:  # fastmcp < 2.9 (no middleware) or an unknown layout: no self-update
        return None
    from anyio import to_thread

    class GateMiddleware(Middleware):
        """Counts every MCP message in flight for the self-update gate and
        records which host connected."""

        async def on_message(self, context, call_next):
            try:
                _client_from(context)
            except Exception:
                pass
            phase = _enter()
            if phase == "committed":
                # The process is exiting: this message lost the race. Refuse
                # it before any work starts (nothing ran, so calling again is
                # safe); the exit allows REPLY_GRACE_SECONDS for the reply.
                raise McpError(ErrorData(code=-32000, message=RESTARTING_MESSAGE))
            try:
                if phase == "closing":
                    # Idle runtimes are being closed; the exit is vetoed. Let
                    # that finish before touching them (bounded).
                    await to_thread.run_sync(_phase_over.wait, CLOSE_PHASE_WAIT_SECONDS)
                return await call_next(context)
            finally:
                _leave()

    return GateMiddleware()


def install(mcp) -> bool:
    if import_check_child():
        return False
    mw = _make_middleware()
    if mw is None:
        return False
    mcp.add_middleware(mw)
    _supported[0] = True
    try:
        record_baseline()  # what this process loaded (the server import is last)
    except Exception as exc:
        _supported[0] = False
        logger.warning("Self-update disabled: cannot fingerprint the package (%s)", type(exc).__name__)
    return _supported[0]


# ---------------------------------------------------------------------------
# Idle gate
# ---------------------------------------------------------------------------

_probes: list[tuple[str, Callable[[], list[str]]]] = []
# Runtimes closed by an exit attempt that have not exited yet (a vetoed
# attempt, or a CLI slow to exit on EOF): busy until their process is gone.
_closing: list[tuple[str, Any]] = []


def add_busy_probe(name: str, probe: Callable[[], list[str]]) -> None:
    """server.py registers what self_update cannot import (its pair locks)."""
    _probes.append((name, probe))


def _runtime_busy(name: str, rt: Any, quiet: float) -> list[str]:
    out = []
    scope = rt._current_scope
    if scope is not None and scope.result_snapshot is None:
        out.append(f"{name}: turn open")
    elif scope is not None:
        out.append(f"{name}: turn closing")
    for item in rt.pending_work():
        out.append(f"{name}: {item.get('kind') or 'background'} pending")
    if rt._input_lock.locked():
        out.append(f"{name}: input in use")
    if quiet > 0:
        stamps = [t for t in (getattr(rt, "last_activity", None), getattr(rt, "_last_log_activity_at", None))
                  if isinstance(t, datetime)]
        if stamps and datetime.utcnow() - max(stamps) < timedelta(seconds=quiet):
            out.append(f"{name}: active {(datetime.utcnow() - max(stamps)).total_seconds():.0f}s ago")
    return out


def _runtime_reasons(quiet: float) -> list[str]:
    from claude_squared import runtime
    out = []
    reg = runtime._REGISTRY
    if reg is not None:
        with reg._lock:
            runtimes = list(reg._runtimes.items())
        for name, rt in runtimes:
            out.extend(_runtime_busy(name, rt, quiet))
    for name, proc in list(_closing):
        if proc.poll() is None:
            out.append(f"{name}: closed runtime still exiting")
        else:
            _closing.remove((name, proc))
    return out


def closed_runtime_alive(name: str) -> bool:
    """A runtime this process closed for an update whose CLI is still
    running (a vetoed attempt, or a turn the CLI started at the EOF)."""
    return any(n == name and proc.poll() is None for n, proc in list(_closing))


def wait_for_closed_runtime(name: str, timeout_s: float | None,
                            should_stop: Callable[[], bool] | None = None) -> float:
    """Pair-lock guard: a closed runtime is out of the registry, so neither
    the registry's own wait (wait_for_implicit_idle) nor the foreign-process
    checks (they skip this PID) see it, and a send would resume a second CLI
    on the same session: forked history. Wait for that CLI to exit, bounded
    by the caller's timeout and pair_stop, like a local self-woken turn; then
    refuse NOT DELIVERED. Returns seconds waited."""
    from claude_squared.errors import NOT_DELIVERED_PREFIX, PairError, TaskStopped
    t0 = time.monotonic()
    end = t0 + (timeout_s if timeout_s is not None else CLOSE_PHASE_WAIT_SECONDS)
    last_stop_check = 0.0
    while closed_runtime_alive(name):
        now = time.monotonic()
        if now >= end:
            raise PairError(
                f"{NOT_DELIVERED_PREFIX}pair '{name}': its previous runtime, closed for a code "
                f"update, is still finishing (waited {now - t0:.0f}s). Retry in a moment.")
        if should_stop is not None and now - last_stop_check >= 1.0:
            last_stop_check = now
            try:
                stop_now = bool(should_stop())
            except Exception:
                stop_now = False
            if stop_now:
                raise TaskStopped("send cancelled while the pair's previous runtime was finishing")
        time.sleep(0.2)
    return time.monotonic() - t0


def _task_reasons() -> list[str]:
    from claude_squared import async_tasks
    # Any entry this process owns, whatever its status: a finishing task's
    # status flips before its record is saved (and before it is dropped).
    out = [f"task {tid} ({pair}) {status}" for tid, pair, status in async_tasks.local_task_entries()]
    if async_tasks._unsaved_results:
        out.append(f"{len(async_tasks._unsaved_results)} task result(s) not yet saved")
    return out


def _completion_reasons() -> list[str]:
    """Codex manager completion notices: a record that is not terminal may
    still be waiting or sending (a dropped send is marked uncertain and never
    resent), so a running dispatcher holds the exit."""
    from claude_squared import completion
    thread = completion._thread
    if thread is None or not thread.is_alive():
        return []
    pending = [r for r in completion.records() if r.get("status") not in completion.TERMINAL]
    return [f"{len(pending)} Codex completion notice(s) not delivered"] if pending else []


def busy_reasons(now: float | None = None, quiet: float | None = None) -> list[str]:
    """Why this process may not exit now; empty = fully idle."""
    now = time.monotonic() if now is None else now
    quiet = quiet_seconds() if quiet is None else quiet
    out = []
    with _gate:
        if _in_flight:
            out.append(f"{_in_flight} MCP request(s) in flight")
        elif now - _last_activity < quiet:
            out.append(f"last MCP request {now - _last_activity:.0f}s ago")
    checks = [lambda: _runtime_reasons(quiet), _task_reasons, _completion_reasons, *[p for _, p in _probes]]
    for fn in checks:
        try:
            out.extend(fn())
        except Exception as exc:  # an unreadable state is never "idle"
            out.append(f"idle check failed ({type(exc).__name__})")
    return out


# ---------------------------------------------------------------------------
# Settings and status
# ---------------------------------------------------------------------------

def _env_float(name: str, default: float) -> float:
    try:
        return max(0.05, float(os.environ[name]))
    except (KeyError, ValueError):
        return default


def check_interval() -> float:
    return _env_float(ENV_INTERVAL, CHECK_INTERVAL_SECONDS)


def quiet_seconds() -> float:
    return _env_float(ENV_QUIET, QUIET_SECONDS)


def enabled() -> bool | None:
    """True/False, or None when the setting can't be read (skip this round).
    Reads defaults.json directly: settings.load_defaults() treats a corrupt
    file as empty (= on) and can time out on its lock."""
    env = os.environ.get(ENV_SWITCH, "").strip().lower()
    if env in ("0", "off", "false", "no"):
        return False
    if env in ("1", "on", "true", "yes"):
        return True
    try:
        from claude_squared import settings
        path = settings.defaults_path()
        if not path.exists():
            return True
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data.get("auto_update") is not False


def armed() -> bool:
    """Whether the connected host is one measured to restart this server."""
    return _client["name"] in RESTARTING_CLIENTS


class _State:
    def __init__(self) -> None:
        self.root: Path | None = None
        self.loaded_version: str | None = None
        self.baseline_stat: str | None = None
        self.loaded_content: str | None = None
        self.last_seen_stat: str | None = None   # settle: same value twice
        self.hashed: tuple[str, str] | None = None  # (stat fp, content fp)
        self.outdated: str | None = None          # disk content fp when newer
        self.new_version: str | None = None
        self.import_checked: dict[str, bool] = {}  # definitive results only
        self.import_logged: set[str] = set()
        self.status: str | None = None


_state = _State()
_stop = threading.Event()
_thread: threading.Thread | None = None
_thread_guard = threading.Lock()


def status_line() -> str | None:
    """One line for pair_runtimes / pair_settings_get, or None when current."""
    return _state.status


def _set_status(text: str | None) -> None:
    _state.status = text


def record_baseline(root: Path | None = None) -> None:
    _state.root = root or package_dir()
    _state.loaded_version = claude_squared.__version__ if root is None else disk_version(root)
    _state.baseline_stat = stat_fingerprint(_state.root)
    _state.loaded_content = content_fingerprint(_state.root)
    _state.last_seen_stat = _state.baseline_stat


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------

# Compile every source (a module imported late, with merge-conflict markers,
# would pass a bare import), then import the server from the same package.
_CHECK_SCRIPT = r"""
import pathlib, sys
root = pathlib.Path(sys.argv[1]).resolve()
for path in sorted(root.rglob("*.py")):
    if "__pycache__" not in path.parts:
        compile(path.read_bytes(), str(path), "exec")
import claude_squared, claude_squared.server
loaded = pathlib.Path(claude_squared.__file__).resolve().parent
if loaded != root:
    sys.exit("imported claude_squared from %s, not %s" % (loaded, root))
"""


def import_check(timeout: float | None = None) -> tuple[bool | None, str]:
    """Compile and import the new code in a child interpreter (same
    executable and environment, run from the package's parent directory so
    nothing in the server's cwd shadows it). Returns (True, "") on success,
    (False, why) for a real compile/import error, (None, why) when the check
    itself could not finish (timeout, start failure): retried next round."""
    root = package_dir()
    env = dict(os.environ)
    env[ENV_IMPORT_CHECK] = "1"
    try:
        proc = subprocess.run([sys.executable, "-c", _CHECK_SCRIPT, str(root)],
                              cwd=str(root.parent), env=env,
                              capture_output=True, text=True, errors="replace",
                              timeout=timeout or IMPORT_CHECK_TIMEOUT_SECONDS,
                              stdin=subprocess.DEVNULL, **_hidden())
    except subprocess.TimeoutExpired:
        return None, "timed out"
    except OSError as exc:
        return None, f"could not start ({exc})"
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-1:] or [f"exit {proc.returncode}"]
        return False, tail[0][:300]
    return True, ""


def _hidden() -> dict:
    try:
        from claude_squared.process_spawn import hidden_process_kwargs
        return hidden_process_kwargs(console=False)
    except Exception:
        return {}


def _log(message: str) -> None:
    # The server's own log is its stderr: the host records it with the MCP
    # server's logs (Claude Code: mcp-logs-<server>). No handler is configured,
    # so write it directly rather than rely on logging's lastResort.
    try:
        sys.stderr.write(f"claude-squared: {message}\n")
        sys.stderr.flush()
    except Exception:
        pass


def check_once() -> str:
    """One pass. Returns what it decided (tests read it): current, settling,
    not-armed, off, unreadable-setting, busy, import-failed, import-unchecked,
    vetoed, exit."""
    st = _state
    if st.root is None:
        record_baseline()
    disk_stat = stat_fingerprint(st.root)
    if disk_stat == st.baseline_stat:
        st.last_seen_stat = disk_stat
        st.outdated = None
        _set_status(None)
        return "current"
    if disk_stat != st.last_seen_stat:
        st.last_seen_stat = disk_stat  # changing right now: wait one interval
        return "settling"
    if st.hashed is None or st.hashed[0] != disk_stat:
        st.hashed = (disk_stat, content_fingerprint(st.root))
    disk_content = st.hashed[1]
    if disk_content == st.loaded_content:
        st.baseline_stat = disk_stat  # touched, same code
        st.outdated = None
        _set_status(None)
        return "current"
    st.outdated = disk_content
    st.new_version = disk_version(st.root)
    change = _change_text()
    if not armed():
        host = _client["name"] or "unknown"
        _set_status(f"update pending ({change}): restart this session to use it "
                    f"(host '{host}' is not known to restart an exited server)")
        return "not-armed"
    on = enabled()
    if on is None:
        return "unreadable-setting"  # keep the last status; try next round
    if not on:
        _set_status(f"update pending ({change}): auto_update is off; restart this session to use it")
        return "off"
    if st.import_checked.get(disk_content) is False:
        # Known not to import: say so whatever is busy. Checked before the
        # busy reasons, or a round during any request (pair_runtimes asking
        # for this very status) reported "waiting for idle" for code that
        # will never load (CI 2026-12-13, Ubuntu).
        _set_status(f"update pending ({change}): the new code does not import; staying up")
        return "import-failed"
    reasons = busy_reasons()
    if reasons:
        _set_status(f"update pending ({change}): waiting for idle — {reasons[0]}"
                    + (f" (+{len(reasons) - 1} more)" if len(reasons) > 1 else ""))
        return "busy"
    if disk_content not in st.import_checked:
        ok, why = import_check()
        if ok is None:
            _set_status(f"update pending ({change}): could not check the new code ({why}); retrying")
            return "import-unchecked"
        st.import_checked[disk_content] = ok
        if not ok and disk_content not in st.import_logged:
            st.import_logged.add(disk_content)
            _log(f"code on disk changed ({change}) but does not import ({why}); "
                 f"staying up on the loaded code")
    if not st.import_checked[disk_content]:
        _set_status(f"update pending ({change}): the new code does not import; staying up")
        return "import-failed"
    return _try_exit(change)


def _change_text() -> str:
    st = _state
    old, new = st.loaded_version or "?", st.new_version or "?"
    # ASCII arrows: the log line goes to stderr, whose encoding may be cp1252.
    ver = f"{old} -> {new}" if old != new else f"{old}, changed in place"
    return f"{ver}; code {(st.loaded_content or '?')[:8]} -> {(st.outdated or '?')[:8]}"


def _try_exit(change: str) -> str:
    global _phase, _vetoed
    quiet = quiet_seconds()
    # Again: the import check took a while, and a self-woken turn or a wake-up
    # opens without any request.
    if busy_reasons(quiet=quiet):
        return "busy"
    with _gate:
        if _phase is not None or _in_flight or time.monotonic() - _last_activity < quiet:
            return "busy"
        _phase, _vetoed = "closing", False
        _phase_over.clear()
        started = time.monotonic()
    committed = False
    try:
        if not _close_idle_runtimes():
            return "vetoed"
        # Requests are fenced by the gate below; the closed runtimes are out
        # of the registry, and a turn one started before its EOF is a task.
        reasons = busy_reasons(quiet=0)
        with _gate:
            if _vetoed or _in_flight or _last_activity > started or reasons:
                return "vetoed"
            from claude_squared import runtime
            runtime._SHUTTING_DOWN.set()  # no spawn from here on (NOT DELIVERED)
            _phase = "committed"
            committed = True
    finally:
        if not committed:
            with _gate:
                _phase = None
            _phase_over.set()
    _set_status(f"exiting for update ({change})")
    _log(f"code updated on disk ({change}); idle, exiting so the next call starts the new code")
    hold = _env_float(ENV_TEST_HOLD, 0.0) if ENV_TEST_HOLD in os.environ else 0.0
    if hold:
        time.sleep(hold)
    _exit()
    return "exit"  # only reached when _exit is replaced (tests)


def _close_idle_runtimes() -> bool:
    """Close each idle warm runtime GRACEFULLY, as a manual restart does:
    out of the registry (a new send spawns a fresh one), stdin closed, and
    the CLI exits by itself. No kill. Its reader stays live, so a turn the
    CLI started just before the EOF is still tracked (a task, which blocks
    the exit), and the reader's EOF with nothing pending records nothing (no
    crash, no loss). False = the exit was vetoed."""
    from claude_squared import runtime
    reg = runtime._REGISTRY
    closed: list[tuple[str, Any, Any]] = []
    if reg is not None:
        with reg._lock:
            runtimes = list(reg._runtimes.items())
        for name, rt in runtimes:
            with _gate:
                if _vetoed or _in_flight:
                    return False
            if _runtime_busy(name, rt, 0):
                return False
            if not reg.retire_if_current(name, rt):
                continue
            proc = rt.close_stdin()
            if proc is not None:
                _closing.append((name, proc))
                closed.append((name, rt, proc))
    deadline = time.monotonic() + RUNTIME_EXIT_WAIT_SECONDS
    for name, rt, proc in closed:
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            return False  # still running: _closing keeps the exit blocked
        reader = getattr(rt, "_reader_thread", None)
        if reader is not None and reader is not threading.current_thread():
            # Its EOF handling settles before the final check; inside the one
            # deadline, so the close stays under the middleware's hold.
            reader.join(timeout=max(0.0, deadline - time.monotonic()))
            if reader.is_alive():
                return False
    return True


def _exit() -> None:
    """The normal exit handlers, then exit 0. The registry is empty, so
    _shutdown_runtimes publishes nothing and goes straight to the activity
    files. The own-task sweep is skipped: the gate proved this process owns
    no task, and the sweep re-reads every task file."""
    from claude_squared import async_tasks, completion
    done = threading.Event()

    def handlers() -> None:
        try:
            completion.shutdown()
        except Exception:
            pass
        try:
            atexit.unregister(async_tasks._cleanup_orphaned_running_tasks)
            atexit._run_exitfuncs()
        except Exception:
            pass
        done.set()

    threading.Thread(target=handlers, daemon=True, name="self-update-exit").start()
    done.wait(EXIT_HANDLERS_BUDGET_SECONDS)
    time.sleep(REPLY_GRACE_SECONDS)
    try:
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(0)


def _loop() -> None:
    while not _stop.wait(check_interval()):
        try:
            check_once()
        except Exception as exc:
            logger.debug("self-update check failed: %s", exc)


def start() -> threading.Thread | None:
    """Start the background check (the baseline was recorded at import)."""
    global _thread
    if not _supported[0]:
        return None
    with _thread_guard:
        if _thread is not None and _thread.is_alive():
            return _thread
        _stop.clear()
        _thread = threading.Thread(target=_loop, daemon=True, name="self-update-check")
        _thread.start()
        return _thread


def stop() -> None:
    _stop.set()


atexit.register(stop)
