"""Quiet self-update (v0.27): an outdated server exits while idle.

The installed server is usually an editable install, so a merge or reinstall
changes the code on disk while every running server keeps what it imported.
Probed 2026-12-11 (CLI 2.1.332 and Desktop's bundled 2.1.345, headless
stream-json): when a stdio MCP server exits cleanly (code 0) after answering
a call, the CLI starts a fresh server at the NEXT tool call for it; that call
succeeds normally (no error, no retry). So a server that sees new code on disk
and exits at a fully idle moment comes back on the new code at the next call.

Detection is cheap: a stat fingerprint (relative path, size, mtime_ns of every
``.py`` file in the package) every ``CHECK_INTERVAL_SECONDS``; contents are
hashed only when that changes, and a touch with identical contents just moves
the baseline. A new tree must also hold still for one interval (a merge or
install in progress is not acted on) and import in a child interpreter.

The exit is gated on this process being fully idle (``busy_reasons``) and on
the request gate: every MCP message passes ``GateMiddleware`` and every stdin
read calls ``note_input``, both under ``_gate``. The decision, the eviction of
idle runtimes and the commit are fenced by that gate; what remains is a
request the host writes after the commit (it gets a closed connection, and the
host's next call starts the new server). Exit runs the process's normal
atexit handlers (runtimes, activity files, own-task sweep) and then
``os._exit(0)``: no runtime is left to hand off, so no receipt, loss or crash
bookkeeping is written.
"""
from __future__ import annotations

import atexit
import hashlib
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Callable

import claude_squared

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 60.0
# No MCP message (nor stdin byte) for this long before an exit is considered.
QUIET_SECONDS = 30.0
IMPORT_CHECK_TIMEOUT_SECONDS = 60.0
# Bound on atexit handlers during the exit; past it the process exits anyway
# (a hung handler must not leave a server that parks every request).
EXIT_HANDLERS_BUDGET_SECONDS = 5.0
# A request that arrives while idle runtimes are being closed waits at most
# this long for that phase to end, then proceeds (the exit is vetoed).
EVICT_PHASE_WAIT_SECONDS = 30.0

ENV_SWITCH = "CLAUDE_SQUARED_AUTO_UPDATE"            # on|off: overrides the setting
ENV_INTERVAL = "CLAUDE_SQUARED_AUTO_UPDATE_INTERVAL"  # seconds (tests, live checks)
ENV_QUIET = "CLAUDE_SQUARED_AUTO_UPDATE_QUIET"        # seconds (tests, live checks)

_VERSION_RE = re.compile(r"""^__version__\s*=\s*['"]([^'"]+)['"]""", re.M)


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
_phase: str | None = None          # None | "evicting" | "committed"
_vetoed = False
_phase_over = threading.Event()
_phase_over.set()
_supported = [False]               # set when the middleware is installed


def note_input() -> None:
    """Called by the stdin reader for every chunk read: covers a request that
    has been read but not yet dispatched to the middleware."""
    global _last_activity, _vetoed
    with _gate:
        _last_activity = time.monotonic()
        if _phase == "evicting":
            _vetoed = True


def _enter() -> str | None:
    """Count a message in. Returns the phase it met (None = proceed)."""
    global _in_flight, _last_activity, _vetoed
    with _gate:
        _last_activity = time.monotonic()
        if _phase == "evicting":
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


def _make_middleware():
    try:
        from fastmcp.server.middleware import Middleware
    except ImportError:  # fastmcp < 2.9: no middleware, so no self-update
        return None
    import anyio
    from anyio import to_thread

    class GateMiddleware(Middleware):
        """Counts every MCP message in flight for the self-update gate."""

        async def on_message(self, context, call_next):
            phase = _enter()
            if phase == "committed":
                # The process is exiting; this message lost the race. Park it
                # rather than start work that os._exit would cut short.
                await anyio.sleep_forever()
            try:
                if phase == "evicting":
                    # Idle runtimes are being closed; the exit is vetoed. Let
                    # that finish before touching them (bounded).
                    await to_thread.run_sync(_phase_over.wait, EVICT_PHASE_WAIT_SECONDS)
                return await call_next(context)
            finally:
                _leave()

    return GateMiddleware()


def install(mcp) -> bool:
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


def add_busy_probe(name: str, probe: Callable[[], list[str]]) -> None:
    """server.py registers what self_update cannot import (its pair locks)."""
    _probes.append((name, probe))


def _runtime_reasons() -> list[str]:
    from claude_squared import runtime
    reg = runtime._REGISTRY
    if reg is None:
        return []
    out = []
    with reg._lock:
        runtimes = list(reg._runtimes.items())
    for name, rt in runtimes:
        scope = rt._current_scope
        if scope is not None and scope.result_snapshot is None:
            out.append(f"{name}: turn open")
        elif scope is not None:
            out.append(f"{name}: turn closing")
        for item in rt.pending_work():
            out.append(f"{name}: {item.get('kind') or 'background'} pending")
        if rt._input_lock.locked():
            out.append(f"{name}: input in use")
    return out


def _task_reasons() -> list[str]:
    from claude_squared import async_tasks
    out = [f"task {tid} ({pair}) running" for tid, pair in async_tasks.local_running_task_ids()]
    if async_tasks._unsaved_results:
        out.append(f"{len(async_tasks._unsaved_results)} task result(s) not yet saved")
    return out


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
    for fn in (_runtime_reasons, _task_reasons, *[p for _, p in _probes]):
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


def enabled() -> bool:
    env = os.environ.get(ENV_SWITCH, "").strip().lower()
    if env in ("0", "off", "false", "no"):
        return False
    if env in ("1", "on", "true", "yes"):
        return True
    try:
        from claude_squared import settings
        value = settings.load_defaults().auto_update
    except Exception:
        value = None
    return value is not False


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
        self.import_checked: dict[str, bool] = {}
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

def import_check(timeout: float | None = None) -> tuple[bool, str]:
    """Import the new code in a child interpreter (same executable, env)."""
    try:
        proc = subprocess.run([sys.executable, "-c", "import claude_squared.server"],
                              capture_output=True, text=True, errors="replace",
                              timeout=timeout or IMPORT_CHECK_TIMEOUT_SECONDS,
                              stdin=subprocess.DEVNULL, **_hidden())
    except subprocess.TimeoutExpired:
        return False, "timed out"
    except OSError as exc:
        return False, f"could not start ({exc})"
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
    off, busy, import-failed, vetoed, exit."""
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
    if not enabled():
        _set_status(f"update pending ({change}): auto_update is off; restart to switch")
        return "off"
    reasons = busy_reasons()
    if reasons:
        _set_status(f"update pending ({change}): waiting for idle — {reasons[0]}"
                    + (f" (+{len(reasons) - 1} more)" if len(reasons) > 1 else ""))
        return "busy"
    if disk_content not in st.import_checked:
        ok, why = import_check()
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
        _phase, _vetoed = "evicting", False
        _phase_over.clear()
        started = time.monotonic()
    committed = False
    try:
        if not _close_idle_runtimes():
            return "vetoed"
        reasons = busy_reasons(quiet=0)  # requests are fenced by the gate below
        with _gate:
            if (_vetoed or _in_flight or _last_activity > started or reasons):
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
    _exit()
    return "exit"  # only reached when _exit is replaced (tests)


def _close_idle_runtimes() -> bool:
    """Evict each idle warm runtime the way the idle evictor does (reader
    retired first, then the tree). False = the exit was vetoed."""
    from claude_squared import runtime
    reg = runtime._REGISTRY
    if reg is None:
        return True
    with reg._lock:
        runtimes = list(reg._runtimes.items())
    for name, rt in runtimes:
        with _gate:
            if _vetoed or _in_flight:
                return False
        scope = rt._current_scope
        if scope is not None or rt.pending_work() or rt._input_lock.locked():
            return False
        reg.evict_if_current(name, rt, "the MCP server exited to load updated code (idle)")
    return True


def _exit() -> None:
    """The normal exit handlers, then exit 0. No runtime is left, so
    _shutdown_runtimes publishes nothing and goes straight to the activity
    files; the own-task sweep finds nothing running."""
    from claude_squared import completion
    done = threading.Event()

    def handlers() -> None:
        try:
            completion.shutdown()
        except Exception:
            pass
        try:
            atexit._run_exitfuncs()
        except Exception:
            pass
        done.set()

    threading.Thread(target=handlers, daemon=True, name="self-update-exit").start()
    done.wait(EXIT_HANDLERS_BUDGET_SECONDS)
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
    """Record what this process loaded and start the background check."""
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
