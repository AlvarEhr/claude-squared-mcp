"""Async task store for pair_send_async / pair_poll.

Tasks are persisted to ~/.claude/pairs/async/<task_id>.json so polls survive process restart.
The send itself runs in a daemon thread.

In v0.7.1 sync ``pair_send`` is implemented as ``start_task`` + ``wait_for_task`` so
the same machinery powers both sync and async; if the sync wait times out, the agent
gets back a running task_id to poll/wait on (graceful degradation, no lost work).

v0.7.5 adds an atexit handler that walks the async dir on MCP shutdown and marks any
remaining ``status="running"`` tasks as ``failed`` so they don't orphan forever when
Claude Desktop hot-restarts the MCP server (which happens on its own RPC-timeout
watchdog and on .mcpb reinstall).
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from filelock import FileLock, Timeout as FileLockTimeout

from claude_squared.models import AsyncTaskState, QueueEdit, SendResult
from claude_squared.errors import (CANCELLED_WHILE_QUEUED, NOT_DELIVERED_MESSAGE, NOT_DELIVERED_PREFIX,
                                   SEND_NOW_UNCERTAIN, InterruptFailed, TaskStopped)
from claude_squared.registry import async_dir
from claude_squared import process_identity, reports


logger = logging.getLogger(__name__)
_control_locks: dict[str, FileLock] = {}
_control_locks_guard = threading.Lock()
_local_states: dict[str, AsyncTaskState] = {}
_unsaved_results: dict[str, AsyncTaskState] = {}
_states_guard = threading.Lock()


def control_lock(pair_name: str) -> FileLock:
    """Short stop/promotion lock; never acquire the pair's send lock under it.

    Cache by absolute path so nested request_task_stop/mark_task_executing
    calls are reentrant in one thread, without mixing temporary test homes.
    """
    directory = async_dir() / "control"
    directory.mkdir(parents=True, exist_ok=True)
    path = str((directory / f"{pair_name}.lock").absolute())
    with _control_locks_guard:
        if path not in _control_locks:
            _control_locks[path] = FileLock(path, timeout=30)
        return _control_locks[path]


def local_running_tasks(pair_name: str) -> dict[str, AsyncTaskState]:
    """Local identities remain available for stopping when task-file reads fail."""
    with _states_guard:
        return {tid: state.model_copy() for tid, state in _local_states.items()
                if state.pair_name == pair_name and state.owner_pid == os.getpid()
                and state.status == "running"}


def local_task_entries() -> list[tuple[str, str, str]]:
    """(task id, pair, status) of every task this process still holds, for
    the self-update idle gate (v0.27). Whatever the status: _finish_task flips
    it before the record is saved and drops the entry only afterwards."""
    with _states_guard:
        return [(tid, state.pair_name, state.status) for tid, state in _local_states.items()
                if state.owner_pid == os.getpid()]


def _is_pid_alive(pid: int) -> bool:
    """Cross-platform PID liveness check using stdlib only.

    Returns True if the PID currently maps to a live process on this machine.
    False if the process is gone OR if we can't tell (treat unknown as dead
    so the startup-sweep prefers cleaning over leaving orphans — false-negative
    is recoverable, false-positive leaves a stale running task forever).

    PID reuse caveat: PIDs are reused by the OS over time, so a long-dead
    task whose original owner crashed and whose PID has since been assigned
    to an unrelated process will look "alive" here. Real-world risk for this
    MCP is essentially zero (task durations are minutes-to-hours, not days)
    but worth knowing exists.
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel.WaitForSingleObject.restype = wintypes.DWORD
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle.restype = wintypes.BOOL
            # 2026-09-25: OpenProcess succeeds on an EXITED process while a
            # Popen/observer still holds its handle. Test the signaled state,
            # not object existence; HANDLE types also avoid 64-bit truncation.
            SYNCHRONIZE = 0x00100000
            WAIT_TIMEOUT = 258
            handle = kernel.OpenProcess(SYNCHRONIZE, False, pid)
            if handle:
                try:
                    return kernel.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
                finally:
                    kernel.CloseHandle(handle)
            return False
        except Exception:
            return False
    # POSIX: os.kill with signal 0 raises ProcessLookupError if dead,
    # PermissionError if alive but inaccessible (treat as alive),
    # OSError on other failures (treat as alive for safety).
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


# Marker prefix on the error of a task that was finalized NOT because the work
# errored, but because its owning MCP server process died mid-turn (killed or
# restarted — e.g. by the host's MCP watchdog during a long/heavy turn). The
# status is still "failed" (it's a terminal non-success from the state-machine's
# view), but this prefix lets pair_poll / wait.py render it honestly as a
# supervision event rather than a work error. We control both ends of this
# string, so prefix-matching it is reliable (not fragile text-scraping).
ORPHAN_ERROR_PREFIX = "ORPHANED: "

# v0.9.8: parallel of ORPHAN_ERROR_PREFIX for the OTHER mid-turn failure mode —
# the pair's claude.exe subprocess died (claude.exe crash, or pre-v0.9.8 our
# own evictor taskkill). The MCP server stayed alive in this case (otherwise
# we'd be in the orphan path), so the error is the in-process CLIError raised
# by ``runtime.PairRuntime.send`` and surfaced verbatim through start_task's
# exception handler. wait.py dispatches this to exit code 6. The constant is
# duplicated in runtime.py and _wait_script.py — see runtime.py's comment for
# why, and keep all three in sync if you change it.
CRASHED_ERROR_PREFIX = "CRASHED: "

# Both supervision-class prefixes — used by ``_format_task_error`` to decide
# whether to pass an error through bare (so the prefix stays at position 0 for
# wait.py's ``startswith`` dispatch) or wrap it with the exception class name.
# v0.18.0: NOT DELIVERED (a send that never started because the server was
# shutting down) is passed through bare as well.
_SUPERVISION_PREFIXES = (ORPHAN_ERROR_PREFIX, CRASHED_ERROR_PREFIX, NOT_DELIVERED_PREFIX)


def _format_task_error(e: BaseException) -> str:
    """Format a task error for storage.

    Supervision-class errors (ORPHANED/CRASHED) are stored with their bare
    prefix so wait.py can dispatch via ``startswith`` to a distinct exit code.
    All other errors get the conventional ``"<TypeName>: <message>"`` format.
    """
    err_str = str(e)
    for prefix in _SUPERVISION_PREFIXES:
        if err_str.startswith(prefix):
            return err_str
    return f"{type(e).__name__}: {e}"

_ORPHAN_MESSAGE = (
    ORPHAN_ERROR_PREFIX
    + "the owning MCP server process died mid-turn (killed or restarted — e.g. by "
    "the host's MCP watchdog during a long/heavy turn). This is a SUPERVISION event, "
    "NOT a work error: the pair's claude subprocess runs in its own process group and "
    "often runs to completion (committing files, writing docs) even after the server "
    "is gone — but the turn's final report text was not captured. To recover: inspect "
    "pair_transcript and your git/file state to see what actually landed, then pair_send "
    "to resume (the session JSONL persisted, so the pair continues from where it left off)."
)


APPSERVER_ORPHAN = (ORPHAN_ERROR_PREFIX + "the app-server lost its MCP owner. Check for surviving commands. "
              "Conversation intact. Check pair_transcript and any partial file changes, then resend.")


WARM_ORPHAN = (ORPHAN_ERROR_PREFIX + "the pair's runtime died with its MCP owner. Conversation intact. "
               "Check pair_transcript and any partial file changes, then resend.")


def _orphan_message(state: AsyncTaskState) -> str:
    from claude_squared import registry
    if state.queued:
        # v0.18.0 (Incident 2026-10-04): still queued when its server died —
        # the message was never written, so nothing "may have completed".
        return NOT_DELIVERED_MESSAGE
    if getattr(state, "codex_runtime", "exec") == "appserver":
        return APPSERVER_ORPHAN
    if getattr(state, "execution", None) == "warm":
        return WARM_ORPHAN
    try:
        backend = registry.get_pair(state.pair_name).backend
    except Exception:
        backend = "codex" if state.events_path else None
    if backend == "claude":
        return _ORPHAN_MESSAGE
    explanation = "The backend's completion is unknown. "
    if backend == "codex":
        explanation = "No completed Codex result could be recovered. "
        explanation += ("Compaction uses PIPE-backed app-server RPC; its result is not recoverable. "
                        if state.message.startswith("/compact") else
                        "Inspect the exec events file if present; PIPE-backed exec output cannot survive owner death. ")
    return (ORPHAN_ERROR_PREFIX + "the owning MCP server died mid-turn. " + explanation
            + "Inspect pair_transcript and your git/file state before resuming; "
            "partial work may have landed.")


# An advancing file is additional evidence when PID queries fail. A recent
# mtime grants a short grace on first observation; silence alone never defeats
# a live PID (Astra high+ can reason silently for minutes, 2026-09-19).
_event_observations: dict[str, tuple[int, float]] = {}
_recovery_failures: dict[str, int] = {}


def owner_alive(state: AsyncTaskState) -> bool:
    if not state.owner_pid or not _is_pid_alive(state.owner_pid):
        return False
    created = process_identity.started_at(state.owner_pid)
    started = state.started_at
    task_epoch = (started.replace(tzinfo=timezone.utc) if started.tzinfo is None else started).timestamp()
    return created is None or created <= task_epoch


def codex_child_alive(state: AsyncTaskState) -> bool:
    if (state.child_pid and _is_pid_alive(state.child_pid)
            and process_identity.matches(state.child_pid, state.child_started_at)):
        return True
    if not state.events_path:
        return False
    try:
        stat = Path(state.events_path).stat()
    except OSError:
        return False
    now = time.monotonic()
    previous = _event_observations.get(state.events_path)
    if previous is None:
        advanced = now if time.time() - stat.st_mtime < 2 else now - 3
    else:
        advanced = now if stat.st_mtime_ns != previous[0] else previous[1]
    _event_observations[state.events_path] = (stat.st_mtime_ns, advanced)
    return now - advanced < 2


def is_detached(state: AsyncTaskState) -> bool:
    return bool(state.status == "running" and state.events_path and state.owner_pid
                and not owner_alive(state))


def mark_codex_child(task_id: str | None, child_pid: int, events_path: str,
                     child_started_at: float | None = None) -> None:
    """Publish immediately after spawn; mutate the worker's local object too."""
    if task_id is None:
        return
    with _states_guard:
        state = _local_states.get(task_id)
    state = state or load_task(task_id)
    if state is None or state.status != "running":
        raise TaskStopped("task disappeared before Codex child publication")
    with control_lock(state.pair_name):
        state.child_pid = child_pid
        state.child_started_at = child_started_at
        state.events_path = events_path
        _save(state)


def _task_path(task_id: str) -> Path:
    return async_dir() / f"{task_id}.json"


def note_claude_handoff(task_id: str | None, receipt: str) -> None:
    """Worker-side metadata update. Reader-side tasks get this in their initial
    registration: a stop can hold control while waiting for the reader's ACK."""
    if not task_id:
        return
    with _states_guard:
        state = _local_states.get(task_id)
    state = state or load_task(task_id)
    if state is None or state.status != "running":
        return
    with control_lock(state.pair_name):
        state.claude_handoff_path = receipt
        state.owner_note = "On host exit, the runtime finishes its turn; receipt: " + receipt
        _save(state)


def note_continuation_index(task_id: str, index: dict) -> bool:
    """Save a closed chain's index on its root's record (v0.28,
    AsyncTaskState.continuation_index). Best-effort and non-blocking: a
    poll never waits for the control lock, and only a finished record is
    rewritten. Only that key changes, in the record's raw JSON: a round
    trip through this version's model would drop fields a newer server
    wrote. True when saved."""
    with _states_guard:
        if task_id in _unsaved_results:
            return False  # the record on disk is not this task's latest
    path = _task_path(task_id)
    lock = None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("status") not in ("done", "stopped", "failed"):
            return False
        if data.get("continuation_index") == index:
            return True
        lock = control_lock(str(data.get("pair_name")))
        lock.acquire(timeout=0)
    except Exception:
        return False
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))  # re-read under the lock
        if not isinstance(data, dict) or data.get("status") not in ("done", "stopped", "failed"):
            return False
        data["continuation_index"] = index
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        for attempt in range(4):
            try:
                tmp.replace(path)
                return True
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.02 * (attempt + 1))  # a Windows reader holds the file
        return False
    except Exception:
        return False
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        lock.release()


def _save(state: AsyncTaskState) -> None:
    p = _task_path(state.task_id)
    tmp = p.with_name(f".{p.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(state.model_dump_json(indent=2, exclude_none=True), encoding="utf-8")
        for attempt in range(4):
            try:
                tmp.replace(p)
                break
            except PermissionError:
                if attempt == 3:
                    raise
                # Windows readers can briefly prevent replacement of the
                # state file. Retry here so file-only watchers still see done.
                time.sleep(0.02 * (attempt + 1))
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def load_task(task_id: str) -> AsyncTaskState | None:
    # A disk failure must not hide a completed local result. Retry persistence
    # on observation; another process cannot see this fallback until it saves.
    with _states_guard:
        pending = _unsaved_results.get(task_id)
    if pending is not None:
        try:
            _save(pending)
        except (OSError, ValueError):
            pass
        else:
            with _states_guard:
                _unsaved_results.pop(task_id, None)
        return pending.model_copy(deep=True)
    p = _task_path(task_id)
    # A waiter can hit Windows' sharing violation while the owner replaces
    # a just-stopped task. Match the bounded retry on the publishing side.
    for attempt in range(4):
        try:
            return AsyncTaskState.model_validate_json(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except PermissionError:
            if os.name != "nt" or attempt == 3:
                raise
            time.sleep(.02 * (attempt + 1))


def reap_orphan(task_id: str, *, pair_locked: bool = False,
                legacy: bool = False) -> AsyncTaskState | None:
    """Recover before declaring an orphan. Observation NEVER waits for a send.

    Recovery appends logs and changes registry totals, so it is not an
    idempotent blind write. The pair's OS file lock excludes both local and
    foreign _PairLock holders (they acquire it before their thread lock).
    Re-read and compare state under that lock. Sends already holding it pass
    pair_locked=True; never call that form under the stop/control lock.
    """
    from claude_squared import registry

    state = load_task(task_id)
    if state is None or state.status != "running":
        return state
    if owner_alive(state):
        return state
    if not state.owner_pid and not legacy:
        return state
    from claude_squared import claude_handoff
    receipt = claude_handoff.view(state.pair_name)
    from claude_squared.activity import claude_handoff_matches
    if claude_handoff_matches(receipt, state.model_dump(mode="json")):
        if receipt.get("alive"):
            return state
        return claude_handoff.reconcile(state.pair_name, pair_locked=pair_locked) or state
    if state.events_path and not pair_locked:
        path = registry.pairs_dir() / "locks" / f"{state.pair_name}.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with FileLock(str(path), timeout=0):
                return reap_orphan(task_id, pair_locked=True, legacy=legacy)
        except FileLockTimeout:
            return state
    # The recursive call re-read the task after acquiring the lock. No other
    # recovery or send can pass this point for the pair until we release it.
    if state.events_path:
        if codex_child_alive(state):
            return state
        if _was_stopped(task_id):
            state.status = "stopped"
            state.error = "stopped by pair_stop"
        else:
            try:
                from claude_squared.adapters.codex import recover_turn
                result = recover_turn(state)
            except Exception as exc:
                from claude_squared import codex_turns
                key = str(_task_path(task_id))
                state.recovery_attempts = max(state.recovery_attempts, _recovery_failures.get(key, 0)) + 1
                try:
                    receipt = codex_turns.read_receipt(Path(state.events_path))
                    state.recovery_attempts = max(state.recovery_attempts, receipt.get("recovery_attempts", 0) + 1)
                    receipt["recovery_attempts"] = state.recovery_attempts
                    codex_turns.save_receipt(Path(state.events_path), receipt)
                except Exception:
                    pass  # the task file still bounds failures of the receipt itself
                _recovery_failures[key] = state.recovery_attempts
                if state.recovery_attempts < 3:
                    try:
                        _save(state)
                    except OSError:
                        pass  # retain the local count even when both stores are unwritable
                    logger.warning("Codex recovery attempt %s failed for %s: %s", state.recovery_attempts, task_id, exc)
                    return state
                state.status = "failed"
                state.error = f"recovery failed: {type(exc).__name__}: {exc}; events at {state.events_path}"
            else:
                if result is not None:
                    state.result = result
                    state.status = "done"
                    state.error = None
                    state.recovered_at = datetime.utcnow()
                    state.recovered_by_pid = os.getpid()
    if state.status == "running":
        state.status = "stopped" if _was_stopped(task_id) else "failed"
        state.error = "stopped by pair_stop" if state.status == "stopped" else _orphan_message(state)
    state.child_pid = None
    _finish_task(state, _get_or_create_event(task_id))
    _recovery_failures.pop(str(_task_path(task_id)), None)
    return state


def wait_for_detached(pair_name: str, should_stop: Callable[[], bool] | None = None,
                      task_id: str | None = None) -> None:
    """Called with the pair lock held, BEFORE promoting the successor send."""
    pending = []
    for tid in list_running_task_ids_for_pair(pair_name):
        state = load_task(tid) if tid != task_id else None
        if state and is_detached(state):
            pending.append(tid)
    while pending:
        if should_stop and should_stop():
            raise TaskStopped("stopped while waiting for a detached Codex turn")
        for tid in pending[:]:
            state = reap_orphan(tid, pair_locked=True)
            if not state or state.status != "running":
                pending.remove(tid)
        if pending:
            time.sleep(1)


# In-memory task-completion events for fast in-process wakeup. These are an
# optimization layer on top of the on-disk state file; cross-process waiters
# (and post-restart waiters) fall back to polling load_task() — see __main__.wait.
_task_events: dict[str, threading.Event] = {}
_task_events_lock = threading.Lock()

# Local flags survive cancellation-file failures. Foreign owners observe the
# matching .cancel file; workers use both to distinguish stopped from failed.
_stopped_task_ids: set[str] = set()
_stopped_task_ids_lock = threading.Lock()


def mark_task_stopped(task_id: str) -> None:
    with _stopped_task_ids_lock:
        _stopped_task_ids.add(task_id)


def _was_stopped(task_id: str) -> bool:
    with _stopped_task_ids_lock:
        local = task_id in _stopped_task_ids
    if local:
        return True
    try:
        return cancellation_requested(task_id)
    except OSError:
        return False


def cancellation_requested(task_id: str) -> bool:
    try:
        return (async_dir() / f"{task_id}.cancel").exists()
    except OSError:
        return False


def force_requested(task_id: str | None) -> bool:
    if not task_id:
        return False
    try:
        return (async_dir() / f"{task_id}.cancel").read_bytes() == b"force"
    except OSError:
        return False


# A warm runtime's SendResult.terminal_reason for a turn that failed or whose
# completion is uncertain: the task fails, keeping the result (any final
# reply) for its readers.
TERMINAL_FAILURE_REASONS = ("appserver_failed", "appserver_uncertain", "runtime_failed", "runtime_uncertain")


def runs_in_warm_runtime(state: Any) -> bool:
    """The task's turn runs in a warm runtime that polls its .cancel file and
    takes a force request: the Codex app-server, or another backend's
    (``AsyncTaskState.execution == "warm"``)."""
    return (getattr(state, "codex_runtime", None) == "appserver"
            or getattr(state, "execution", None) == "warm")


def request_task_stop(task_id: str, *, force: bool = False) -> bool:
    """Request cancellation of exactly one task, including in another process."""
    with _states_guard:
        state = _local_states.get(task_id)
    state = state or load_task(task_id)
    if state is None or state.status != "running":
        return False
    with control_lock(state.pair_name):
        # Recheck after waiting for a promotion or an earlier stop to finish.
        with _states_guard:
            current = _local_states.get(task_id)
        current = current or load_task(task_id)
        if current is None or current.status != "running":
            return False
        if current.owner_pid == os.getpid():
            mark_task_stopped(task_id)  # local cancellation survives write failure
        # Old owners only test for existence. Never downgrade a force request.
        if runs_in_warm_runtime(current) and (force or force_requested(task_id)):
            _publish_cancel(task_id, "force")
        else:
            _publish_cancel(task_id, "stop requested")
        return True


def _publish_cancel(task_id: str, text: str) -> None:
    """Write ``<task_id>.cancel``, the cross-process stop signal every
    worker's stop checks read. Caller holds the pair's control lock. Raises
    OSError."""
    path = async_dir() / f"{task_id}.cancel"
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def raise_if_stopped(task_id: str | None) -> None:
    if task_id and _was_stopped(task_id):
        raise TaskStopped("stopped before backend execution")


def mark_task_executing(task_id: str | None, *, appserver: bool = False, warm: bool = False) -> None:
    """Called under the pair lock immediately before invoking the backend.

    pair_queue edits and cancels a queued send under the same control lock,
    possibly from another MCP process, so an editable send first adopts the
    record on disk: the edit either lands before this promotion and is the
    text delivered (``delivery_message``), or comes after it and is refused
    as already delivered. Never a mix."""
    if task_id:
        with _states_guard:
            state = _local_states.get(task_id)
        state = state or load_task(task_id)
        if state is None:
            raise TaskStopped("task disappeared before backend execution")
        with control_lock(state.pair_name):
            disk_running = _adopt_queue_state(state)
            raise_if_stopped(task_id)
            if state.cancelled_at is not None:
                raise TaskStopped(CANCELLED_WHILE_QUEUED)
            if state.sent_now_at is not None:
                # pair_queue(send_now=True) already delivered it as a steer.
                raise TaskStopped(f"sent now as a steer into task {state.sent_now_into}")
            if state.status != "running" or not disk_running:
                raise TaskStopped("task is already terminal")
            state.queued = False
            if appserver:
                state.codex_runtime = "appserver"
            elif warm:
                state.execution = "warm"
            state.execution_started_at = datetime.utcnow()
            _save(state)


def _adopt_queue_state(state: AsyncTaskState) -> bool:
    """Copy what pair_queue may have changed on disk into the owner's
    in-memory ``state``: the current text, its edit history and a cancel
    (with the stopped status, error and time it recorded). Caller holds the
    pair's control lock, which every pair_queue write takes. Returns False
    when the record on disk is no longer running. Only editable sends: no
    other task can be edited, and they skip the read. A record that can't be
    read keeps the local state (best effort: an edit that could not be read
    here could not have been written either)."""
    if not state.queue_editable:
        return True
    try:
        disk = load_task(state.task_id)
    except (OSError, ValueError) as exc:
        logger.warning("Could not re-read queued task %s: %s", state.task_id, exc)
        return True
    if disk is None:
        return True
    _copy_queue_fields(state, disk)
    return disk.status == "running"


def _copy_queue_fields(dst: AsyncTaskState, src: AsyncTaskState) -> None:
    """The fields pair_queue writes: text, edit history, a cancel and a
    send-now (each with the terminal status, error and time it recorded)."""
    dst.message = src.message
    dst.original_message = src.original_message
    dst.message_edits = list(src.message_edits) if src.message_edits else None
    if src.sent_now_at is not None:
        dst.sent_now_at = src.sent_now_at
        dst.sent_now_into = src.sent_now_into
    if src.cancelled_at is not None or src.sent_now_at is not None:
        dst.cancelled_at = src.cancelled_at
        dst.status = src.status
        dst.error = src.error
        dst.finished_at = src.finished_at


def _publish_to_owner(state: AsyncTaskState) -> None:
    """pair_queue ran in the owner's own process: its worker's in-memory
    object must say what the record says (the listing of local running
    tasks, the stop error ``_go`` records). A foreign owner adopts the
    record at promotion or at its final save instead."""
    with _states_guard:
        local = _local_states.get(state.task_id)
    if local is not None and local is not state:
        _copy_queue_fields(local, state)


def edit_queued_task(state: AsyncTaskState, message: str, at: datetime) -> None:
    """Replace a queued send's text. Caller holds the pair's control lock,
    read ``state`` from disk under it and checked it is an editable send
    still queued (pair_queue). The first edit keeps the original text."""
    if state.original_message is None:
        state.original_message = state.message
    state.message_edits = [*(state.message_edits or []), QueueEdit.of(at, message)]
    state.message = message
    _save(state)
    _publish_to_owner(state)


def cancel_queued_task(state: AsyncTaskState, at: datetime) -> None:
    """Drop a queued send; it ends stopped with CANCELLED_WHILE_QUEUED.
    Caller holds the pair's control lock, as for ``edit_queued_task``. The
    record is the authority (the owner adopts it at promotion, so a cancel
    file that can't be written still stops it there); the cancel file and
    local flag also let the worker leave before it promotes."""
    state.status = "stopped"
    state.error = CANCELLED_WHILE_QUEUED
    state.cancelled_at = at
    state.finished_at = at
    _save(state)
    if state.owner_pid == os.getpid():
        mark_task_stopped(state.task_id)
    _publish_to_owner(state)
    try:
        _publish_cancel(state.task_id, CANCELLED_WHILE_QUEUED)
    except OSError as exc:
        logger.warning("Cancel file for queued task %s not written: %s", state.task_id, exc)


def send_queued_now(state: AsyncTaskState, into: str, at: datetime) -> None:
    """Record that a queued send left the queue as a steer into the running
    task ``into`` (pair_queue send_now): it reads done, with no result of
    its own, so no watcher waits on it. Caller holds the pair's control
    lock, read ``state`` from disk under it and has written the steer. As
    for a cancel, the record is the authority (the owner adopts it at
    promotion or at its final save) and the cancel file lets the worker
    leave its wait for the pair lock now. The steer is already written, so
    the worker is stopped even when the record write fails (it raises):
    a second delivery is worse than a record that reads stopped."""
    state.status = "done"
    state.error = None
    state.sent_now_into = into
    state.sent_now_at = at
    state.finished_at = at
    try:
        _save(state)
    finally:
        _stop_queued_worker(state, "sent now")


def withdraw_queued_task(state: AsyncTaskState, at: datetime, error: str) -> None:
    """A queued send whose send-now steer may have partly reached the pair:
    stop it with ``error`` so it can never be delivered twice. Same rules
    as ``send_queued_now``; ``cancelled_at`` marks it, as for a cancel."""
    state.status = "stopped"
    state.error = error
    state.cancelled_at = at
    state.finished_at = at
    try:
        _save(state)
    finally:
        _stop_queued_worker(state, error)


def _stop_queued_worker(state: AsyncTaskState, text: str) -> None:
    """Stop a queued send's worker wherever it runs: the local flag and the
    owner's in-memory state here, the cancel file for another process."""
    if state.owner_pid == os.getpid():
        mark_task_stopped(state.task_id)
    _publish_to_owner(state)
    try:
        _publish_cancel(state.task_id, text)
    except OSError as exc:
        logger.warning("Cancel file for queued task %s not written: %s", state.task_id, exc)


def delivery_message(task_id: str | None, default: str) -> str:
    """The text a send delivers: its record's current message once a
    pair_queue edit replaced it, else ``default`` (the caller's own text;
    a task description such as a compaction's need not be the payload).
    Read after ``mark_task_executing``, which adopted the record under the
    control lock; edits are refused from then on, so no lock is needed."""
    if not task_id:
        return default
    with _states_guard:
        state = _local_states.get(task_id)
    if state is None:
        try:
            state = load_task(task_id)
        except (OSError, ValueError):
            state = None
    return state.message if state is not None and state.message_edits else default


def stop_error(state: AsyncTaskState) -> str:
    """The error a stopped task records: pair_queue's cancel keeps its own
    words, every other stop reads as pair_stop's."""
    if state.cancelled_at is not None and state.error:
        return state.error
    return "stopped by pair_stop"


def mark_task_queued(task_id: str | None) -> None:
    """Undo ``mark_task_executing``: a promoted Claude send found a self-wake
    starting at its commit and waits again (v0.16.0). While it waits it must
    read queued — a default pair_stop aimed at the self-woken turn would
    otherwise cancel this send instead. No-op once terminal."""
    if task_id:
        with _states_guard:
            state = _local_states.get(task_id)
        state = state or load_task(task_id)
        if state is None:
            return
        with control_lock(state.pair_name):
            if state.status != "running":
                return
            state.queued = True
            state.execution_started_at = None
            _save(state)


def _finish_task(state: AsyncTaskState, event: threading.Event) -> None:
    """Finalize without reading metadata back from disk, and always wake waiters.

    The one exception: an editable send that is still queued (never
    delivered) re-reads its record under the control lock first, so a
    pair_queue edit or cancel from another process is not overwritten by
    this final save (a cancel wins: it is the stopped outcome its caller was
    told)."""
    state.child_pid = None
    state.child_started_at = None
    state.finished_at = datetime.utcnow()
    held = _hold_control_for_queued_finish(state)
    try:
        if held is not None or _merges_queue_changes(state):
            # v0.31 review: without the lock (it timed out) the record is
            # still adopted, so a send-now or cancel written meanwhile is
            # never overwritten by a plain "stopped by pair_stop" save.
            _adopt_queue_state(state)
        # Other processes can observe the terminal JSON immediately. Publish
        # the reply first, even for recovered turns and stopped sends with text.
        if isinstance(state.result, SendResult):
            try:
                reports.write_report(state)
            except Exception as exc:
                # A report failure must never strand a task in "running".
                logger.warning("Could not save report for %s: %s", state.task_id, exc)
        _save(state)
    except (OSError, ValueError) as exc:
        with _states_guard:
            _unsaved_results[state.task_id] = state.model_copy(deep=True)
        logger.warning("Task %s completed but state persistence failed: %s", state.task_id, exc)
        _retry_persist_in_background(state.task_id)
    else:
        runtime = sys.modules.get("claude_squared.runtime")
        exiting = runtime is not None and runtime.shutting_down()
        launched_background = isinstance(state.result, SendResult) and bool(state.result.background_launches)
        pending_background = (state.claude_handoff_path is not None and runtime is not None
                              and runtime.handoff_work_pending(state.pair_name))
        if (state.claude_handoff_path and state.recovered_at is None
                and not exiting and not launched_background and not pending_background):
            from claude_squared import claude_handoff
            try:
                claude_handoff.discard(state.pair_name, state.task_id)
            except OSError:
                pass
    finally:
        if held is not None:
            try:
                held.release()
            except Exception:
                pass
        try:
            if state.events_path and (state.recovered_at or not owner_alive(state)):
                from claude_squared.adapters.codex import record_recovered_activity
                record_recovered_activity(state)
        except Exception as exc:
            logger.warning("Could not publish recovered activity for %s: %s", state.task_id, exc)
        finally:
            with _states_guard:
                _local_states.pop(state.task_id, None)
            event.set()
            _clear_stopped(state.task_id)


_QUEUED_FINISH_LOCK_S = 15.0


def _merges_queue_changes(state: AsyncTaskState) -> bool:
    """This process's own editable send that never left the queue: its final
    save must merge what pair_queue wrote to its record."""
    return bool(state.queued and state.queue_editable and state.owner_pid == os.getpid())


def _hold_control_for_queued_finish(state: AsyncTaskState) -> FileLock | None:
    """The pair's control lock, acquired, when ``_finish_task`` must merge
    pair_queue's changes; else None. Only this process's own editable sends
    that never left the queue: self-woken and external tasks are never
    editable, so the runtime's reader thread never waits here (a pair_stop
    can hold control while it awaits that thread). The wait outlasts a
    pair_queue send-now, which holds control while the Codex app-server
    answers its steer (up to 10 s); a lock that still can't be had leaves
    an unlocked adoption of the record (_finish_task)."""
    if not _merges_queue_changes(state):
        return None
    try:
        lock = control_lock(state.pair_name)
        lock.acquire(timeout=_QUEUED_FINISH_LOCK_S)
        return lock
    except Exception as exc:
        logger.warning("Finalizing queued task %s without its control lock: %s", state.task_id, exc)
        return None


_PERSIST_RETRY_DELAYS = (1, 2, 4, 8, 16, 32, 60, 60, 60, 60)


def _retry_persist_in_background(task_id: str) -> None:
    """Keep trying to publish a finished task whose terminal write failed.

    Without this, observers in OTHER processes (wait.py, pair_poll from another
    MCP process) see the task "running" forever: the owner is alive, so orphan
    reaping never fires, and ``load_task``'s on-observation retry only runs
    when this process reads the task again (v0.14.0 review catch). Bounded
    (~5 min of backoff); the in-memory fallback stays until it succeeds.
    """
    def _go() -> None:
        for delay in _PERSIST_RETRY_DELAYS:
            time.sleep(delay)
            with _states_guard:
                pending = _unsaved_results.get(task_id)
            if pending is None:
                return  # persisted by load_task in the meantime
            try:
                _save(pending)
            except (OSError, ValueError):
                continue
            with _states_guard:
                _unsaved_results.pop(task_id, None)
            return

    threading.Thread(target=_go, daemon=True, name=f"persist-retry-{task_id[:8]}").start()


def _clear_stopped(task_id: str) -> None:
    with _stopped_task_ids_lock:
        _stopped_task_ids.discard(task_id)
    try:
        (async_dir() / f"{task_id}.cancel").unlink(missing_ok=True)
    except OSError:
        pass


def list_running_task_ids_for_pair(pair_name: str) -> list[str]:
    """Find all tasks for a given pair that are currently in the on-disk state
    file with status='running'. Used by pair_stop to know which task IDs to
    mark for the worker thread."""
    return list(running_tasks_queued_for_pair(pair_name))


def running_tasks_queued_for_pair(pair_name: str) -> dict[str, bool]:
    """The pair's running tasks on disk, each mapped to whether it is still
    queued (not yet delivered). One scan serves pair_send_async's default
    mode both ways: a queued send ahead keeps a follow-up from overtaking
    it, and any running task makes the "Not steered" note worth showing."""
    out: dict[str, bool] = {}
    d = async_dir()
    if not d.exists():
        return out
    for p in d.glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if data.get("pair_name") == pair_name and data.get("status") == "running":
                out[data["task_id"]] = bool(data.get("queued"))
        except Exception:
            continue
    return out


def _get_or_create_event(task_id: str) -> threading.Event:
    with _task_events_lock:
        ev = _task_events.get(task_id)
        if ev is None:
            ev = threading.Event()
            _task_events[task_id] = ev
        return ev


def _drop_event(task_id: str) -> None:
    """Free the in-memory event after the task has finished and been observed."""
    with _task_events_lock:
        _task_events.pop(task_id, None)


def start_task(pair_name: str, message: str,
               runner: "Callable[[str], SendResult] | Callable[[], SendResult]",
               *, queued: bool = False, editable: bool = False,
               overrides: Iterable[str] = ()) -> AsyncTaskState:
    """Spawn a daemon thread that runs the runner and writes the result.

    Sets an in-memory threading.Event on completion so ``wait_for_task`` can wake
    up immediately within the same process. Cross-process waiters fall back to
    polling ``load_task``.

    v0.10.0: the runner is invoked as ``runner(task_id)`` so the server's send
    runner can build a should_stop closure bound to THIS task (terminal stop
    marks the correct task stopped). Legacy zero-arg runners are still supported
    via a TypeError fallback.

    ``editable``: pair_queue may replace the text or cancel the send while it
    is queued. Only for a runner whose delivery re-reads the text
    (``delivery_message``), i.e. a ``_build_send_runner`` send.
    ``overrides``: the per-call options that send carries (v0.31,
    ``send_overrides``; pair_queue's send_now refuses such a send, since a
    steer can't keep them).
    """
    task_id = str(uuid.uuid4())
    state = AsyncTaskState(
        task_id=task_id,
        pair_name=pair_name,
        message=message,
        status="running",
        started_at=datetime.utcnow(),
        owner_pid=os.getpid(),
        queued=queued,
        execution_started_at=None if queued else datetime.utcnow(),
        queue_editable=True if editable and queued else None,
        send_overrides=list(overrides) if editable and queued else None,
    )
    _save(state)
    # v0.16.0: the owner of a task must have an activity file for the pair,
    # or readers can't tell "idle" from "invisible" (activity.touch).
    from claude_squared import activity as _activity
    _activity.touch(pair_name)
    event = _get_or_create_event(task_id)
    with _states_guard:
        _local_states[task_id] = state

    def _go() -> None:
        try:
            raise_if_stopped(task_id)
            # v0.10.0: pass the task_id so the runner can bind a should_stop
            # closure to THIS task (terminal stop marks the correct task). All
            # runners (built by _build_send_runner / _build_compact_runner)
            # accept it.
            result = runner(task_id)
            # Preserve a result even when completion races a stop request.
            state.result = result
            # If the task was stopped just before the result came back (the
            # interrupt acknowledged via error_during_execution result event),
            # report "stopped" rather than "done."
            if _was_stopped(task_id):
                state.status = "stopped"
                state.error = stop_error(state)
            elif (runs_in_warm_runtime(state) and isinstance(result, SendResult)
                  and result.terminal_reason in TERMINAL_FAILURE_REASONS):
                # Preserve the actual answer, including a final reply that
                # raced a dropped steer. Waiters must see a failed task.
                state.status = "failed"
                state.error = result.safety_signal or (
                    "app-server completion uncertain" if getattr(state, "codex_runtime", None) == "appserver"
                    else "runtime completion uncertain")
            else:
                state.status = "done"
        except Exception as e:
            # Distinguish deliberate stop (interrupt-induced CLIError, or
            # tree-kill while the worker was waiting) from a real failure.
            if state.sent_now_at is not None:
                # pair_queue(send_now=True) took it out of the queue as a
                # steer (this process's own send: _publish_to_owner set it).
                state.status = "done"
                state.error = None
            elif isinstance(e, InterruptFailed):
                state.status = "failed"
                state.error = str(e)
            elif isinstance(e, TaskStopped) or _was_stopped(task_id):
                state.status = "stopped"
                state.error = stop_error(state)
            else:
                state.status = "failed"
                # v0.9.8: ``_format_task_error`` preserves supervision-class
                # prefixes (ORPHANED/CRASHED) at the start of the error string
                # so wait.py's ``startswith`` dispatch routes them to distinct
                # exit codes (4=orphan, 6=crash). Other errors get the
                # conventional ``"<TypeName>: <message>"`` wrapping for clarity.
                state.error = _format_task_error(e)
        finally:
            # v0.16.0 publication watermark: everything this task did to the
            # pair's activity is at or below this count (see activity.view).
            try:
                state.activity_seq = _activity.mutation_seq(pair_name)
            except Exception:
                pass
            _finish_task(state, event)

    threading.Thread(target=_go, daemon=True).start()
    return state


def wait_for_task(task_id: str, timeout_s: float) -> AsyncTaskState | None:
    """Block up to ``timeout_s`` for the task to finish (status done|failed).

    Returns the final ``AsyncTaskState`` if it finished in time, or the current
    state if still running. Returns None only if the task ID is unknown.

    Uses an in-process Event for immediate wakeup; falls back to a single
    state-file load on Event timeout. Cross-process waiters should call
    ``load_task`` directly in a poll loop or use ``python -m claude_squared wait``.
    """
    state = load_task(task_id)
    deadline = time.monotonic() + max(0.0, timeout_s)
    event = _get_or_create_event(task_id)
    while state is not None and state.status == "running":
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        # Local completion signals instantly; bounded disk checks also see a
        # task completed by a different MCP process, whose Event is private.
        event.wait(min(remaining, 0.5))
        state = reap_orphan(task_id)
    if state is None or state.status != "running":
        _drop_event(task_id)
    return state


# --- v0.12.0 self-woken turns -------------------------------------------------
# A pair can resume ON ITS OWN after background work it launched (Agent
# run_in_background / Bash run_in_background / Workflow) completes — Claude
# Code's notify-and-resume fires because the persistent runtime keeps stdin
# open. Those turns have no pair_send behind them. The runtime's reader thread
# registers each one here as an "external" task with the SAME on-disk shape as
# start_task, so every consumer — pair_status's in-flight list, pair_poll,
# wait.py, pair_stop, orphan reaping, cross-process visibility — sees it with
# zero special-casing. The message prefix is the only discriminator; wait.py
# mirrors it as a literal (stdlib-only, can't import this).
SELF_WOKEN_MESSAGE_PREFIX = "<self-woken turn>"
SELF_WOKEN_MESSAGE = (
    f"{SELF_WOKEN_MESSAGE_PREFIX} the pair resumed on its own after background "
    f"work (sub-agent / background command / workflow) completed — there is no "
    f"pair_send behind this turn"
)
# Error prefix for a self-woken turn the reaper finalized because it produced
# no log activity for a full idle period (its owner is alive, so orphan reaping
# would never touch it; without the reaper it would sit "running" forever).
ABANDONED_ERROR_PREFIX = "ABANDONED: "


def is_self_woken_task(state_or_message: "AsyncTaskState | str | None") -> bool:
    msg = (state_or_message if isinstance(state_or_message, str)
           else getattr(state_or_message, "message", None)) or ""
    return msg.startswith(SELF_WOKEN_MESSAGE_PREFIX)


def register_external_task(pair_name: str, message: str, *, claude_handoff_path: str | None = None,
                           woken_by: list[str] | None = None,
                           continues_task: str | None = None) -> AsyncTaskState:
    """Register a RUNNING task for work this process observes but did not start.

    No worker thread — the observer finalizes it via ``finalize_external_task``.
    Creates the in-process Event so ``wait_for_task`` / ``pair_poll(wait_seconds)``
    wake instantly on completion, exactly like a ``start_task`` task.
    ``woken_by`` / ``continues_task``: a self-woken turn's link back to the
    work that woke it (AsyncTaskState); empty means unknown and is stored as
    absent.
    """
    now = datetime.utcnow()
    if now.microsecond == 0:
        # ``latest_task_id_for_pair`` orders by the ISO string; pydantic drops
        # the fractional part when microsecond == 0, which would sort this task
        # BELOW a same-second sibling that kept its microseconds. Nudge by 1µs.
        now = now.replace(microsecond=1)
    state = AsyncTaskState(
        task_id=str(uuid.uuid4()),
        pair_name=pair_name,
        message=message,
        status="running",
        started_at=now,
        owner_pid=os.getpid(),
        claude_handoff_path=claude_handoff_path,
        owner_note=("On host exit, the runtime finishes its turn; receipt: " + claude_handoff_path
                    if claude_handoff_path else None),
        woken_by=list(woken_by) if woken_by else None,
        continues_task=continues_task,
    )
    _save(state)
    _get_or_create_event(state.task_id)
    with _states_guard:
        _local_states[state.task_id] = state
    return state


# resolve_launches' bounds. A launch's record is recent when its wake comes
# (the work runs minutes to hours). It reads at most this pair's newest
# RESOLVE_LAUNCH_SCAN_LIMIT records, among the newest RESOLVE_LAUNCH_FILE_LIMIT
# task files of all pairs; another pair's file is read but never parsed.
RESOLVE_LAUNCH_SCAN_LIMIT = 400
RESOLVE_LAUNCH_FILE_LIMIT = 4000


def resolve_launches(pair_name: str, launch_ids: Iterable[str], *,
                     limit: int = RESOLVE_LAUNCH_SCAN_LIMIT,
                     file_limit: int = RESOLVE_LAUNCH_FILE_LIMIT) -> dict[str, tuple[str, str]]:
    """launch id -> (launching task id, root task id) for the ids found in
    the persisted ``result.background_launch_ids`` of this pair's newest task
    records; ids found nowhere are absent. The root is the launcher's own
    ``continues_task`` when it has one (a self-woken task in a chain), else
    the launcher itself (a send, or a self-woken task whose wake had no known
    cause). The fallback for a runtime whose in-memory launch map lacks the
    ids: one scan for all of them, stopping once every id is found. A
    launcher still running has no result yet and is not found. Never raises."""
    wanted = {i for i in launch_ids if isinstance(i, str)}
    found: dict[str, tuple[str, str]] = {}
    if not wanted:
        return found
    try:
        files = sorted(async_dir().glob("*.json"), key=_mtime_or_zero, reverse=True)[:file_limit]
    except OSError:
        return found
    # Every record of the pair holds its name as a JSON string; a file
    # without it is another pair's and is skipped unparsed.
    token = json.dumps(pair_name, ensure_ascii=False)
    read = 0
    for p in files:
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            continue
        if token not in text:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("pair_name") != pair_name:
            continue
        read += 1
        result = data.get("result")
        ids = result.get("background_launch_ids") if isinstance(result, dict) else None
        if isinstance(ids, list) and data.get("task_id"):
            launcher = str(data["task_id"])
            for launch_id in wanted.intersection(i for i in ids if isinstance(i, str)):
                found.setdefault(launch_id, (launcher, str(data.get("continues_task") or launcher)))
        if len(found) == len(wanted) or read >= limit:
            break
    return found


def _mtime_or_zero(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def finalize_external_task(
    state: AsyncTaskState,
    *,
    status: str,
    result: "SendResult | None" = None,
    error: str | None = None,
) -> AsyncTaskState:
    """Move an external task to a terminal state. IDEMPOTENT — a task that has
    already left ``running`` is returned unchanged (stop()/evict can race the
    reader's own finalize, and stop() can run twice on the same runtime)."""
    if state.status != "running":
        return state
    state.status = status  # type: ignore[assignment]
    state.result = result
    state.error = error
    _finish_task(state, _get_or_create_event(state.task_id))
    return state


def was_stopped(task_id: str) -> bool:
    """Public read of the in-process pair_stop marker (the runtime's finalize
    path needs it to label an interrupted self-woken turn "stopped")."""
    return _was_stopped(task_id)


def find_task_by_prefix(prefix: str) -> list[str]:
    """Resolve a task_id prefix to all matching task IDs on disk.

    Used by ``pair_poll`` to accept the 8-char prefix shown in ``pair_status``
    output (where full UUIDs are truncated for readability). Returns a list:
        []     — no match (prefix doesn't exist)
        [id]   — unique match (caller can use it directly)
        [a,b]  — ambiguous (caller surfaces all candidates so the agent can pick)
    """
    if not prefix:
        return []
    d = async_dir()
    if not d.exists():
        return []
    out: list[str] = []
    for p in d.glob(f"{prefix}*.json"):
        tid = p.stem  # filename without .json
        if tid.startswith(prefix):
            out.append(tid)
    return out


def latest_task_id_for_pair(pair_name: str, *, solicited_only: bool = False) -> str | None:
    """Return the most-recently-STARTED task id for a pair, or None if it has none.

    ``solicited_only=True`` skips self-woken turns (v0.12.0) — used to name the
    latest *pair_send* task next to a self-woken one so a by-name poll can't be
    mistaken for the answer to the caller's own message.

    Lets ``pair_poll`` accept a pair NAME instead of a UUID — agents fumble the
    long task id, but they always know the pair's name. "Most recent" = max
    ``started_at`` (the task you most likely just kicked off). Malformed/unparseable
    state files are skipped. This does NOT change the canonical id (a pair has
    many tasks over its life); it's purely an ergonomic resolver. A queued
    send that pair_queue sent now as a steer is skipped: it has no reply.
    """
    d = async_dir()
    if not d.exists():
        return None
    from claude_squared.activity import task_recency  # its tie-break, shared with wait.py and the hook
    best_id: str | None = None
    best_key: tuple = ()
    for p in d.glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("pair_name") != pair_name:
            continue
        if solicited_only and is_self_woken_task(str(data.get("message") or "")):
            continue
        if data.get("sent_now_into"):
            # v0.31: sent now as a steer; its reply is on the task it joined.
            continue
        # ISO-8601 strings sort lexicographically in chronological order, so a
        # plain string max gives the latest without datetime parsing.
        key = task_recency(data)
        if best_id is None or key > best_key:
            best_id, best_key = data.get("task_id"), key
    return best_id


def _cleanup_orphaned_running_tasks() -> None:
    """Walk the async dir and mark any ``status="running"`` task **owned by this
    process** as failed.

    Called via ``atexit`` so the MCP server's graceful shutdown (including
    the case where Claude Desktop hot-restarts us due to its RPC watchdog)
    doesn't leave tasks in "running" forever. Without this handler the
    agent's next ``pair_poll`` after a restart sees the task as still running
    indefinitely, blocking recovery and producing misleading ``pair_status``
    in-flight task lists.

    **PID-scoped**: only sweeps tasks where ``owner_pid == os.getpid()``.
    Without this scope, a Desktop-install MCP server shutdown would also
    trash tasks that a coexisting CLI-install MCP server is actively
    working on (both share the same ``~/.claude/pairs/async/`` directory
    cross-process — that's by v0.7 design). The startup-sweep function
    ``_sweep_dead_predecessor_orphans`` handles tasks from a previous
    process whose owner is no longer alive.

    We mark "failed" rather than "stopped" because the worker thread didn't
    receive an explicit interrupt — the MCP process just died, possibly
    mid-flight. From the agent's perspective: the underlying claude.exe
    subprocess may have orphaned but completed its work (visible in the
    session JSONL); the next ``pair_send`` will ``--resume`` from there.
    """
    # Claude's EOF path must exit before the host's 300 ms tree-kill deadline.
    # The successor handles queued tasks and dead-owner activity; no directory
    # scan or terminal-state rewrite belongs on this fast exit path.
    runtime = sys.modules.get("claude_squared.runtime")
    if runtime is not None and runtime._FAST_CLAUDE_SHUTDOWN.is_set():
        return
    _sweep_running_tasks(
        predicate=lambda data: data.get("owner_pid") == os.getpid(),
        message=(
            "MCP server shutdown while task was in-flight — work may have "
            "completed in the session JSONL; check pair_transcript or send "
            "a follow-up pair_send to resume."
        ),
    )


def _sweep_dead_predecessor_orphans() -> None:
    """At MCP server startup, sweep ``status="running"`` tasks whose owner_pid
    is no longer alive (or missing — legacy tasks from before owner_pid was
    added). Recovers the v0.7.5 "first-install orphan cleanup" property
    without trampling tasks being actively worked on by other live MCP
    processes.

    A task with no ``owner_pid`` field came from a pre-v0.7.9 task state
    file; safe to assume its owner is long-gone (the v0.7.9 deploy implies
    the previous server is no longer the same instance).
    """
    def _predicate(data: dict) -> bool:
        pid = data.get("owner_pid")
        if pid is None:
            return True  # legacy task; sweep it
        try:
            try:
                return not owner_alive(AsyncTaskState.model_validate(data))
            except ValueError:
                return not _is_pid_alive(int(pid))
        except Exception:
            return True  # malformed PID; treat as orphan

    _sweep_running_tasks(predicate=_predicate, message=_ORPHAN_MESSAGE)
    from claude_squared import claude_handoff
    for path in (async_dir().parent / "handoff").glob("*.json"):
        try:
            claude_handoff.reconcile(path.stem)
        except (OSError, ValueError):
            pass  # retain a receipt when recovery cannot read/publish its evidence


def _sweep_running_tasks(predicate: Callable[[dict], bool], message: str) -> None:
    """Shared sweep impl used by both atexit and startup paths.

    ``predicate(data)`` decides whether to mark a given running task as failed.
    Best-effort: any exception per-task is logged-and-skipped so a single bad
    file can't prevent the sweep (or, for atexit, can't prevent shutdown).
    """
    try:
        d = async_dir()
        if not d.exists():
            return
        now_iso = datetime.utcnow().isoformat()
        for p in d.glob("*.json"):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data.get("status") != "running":
                    continue
                if not predicate(data):
                    continue
                from claude_squared import claude_handoff
                receipt = claude_handoff.view(data.get("pair_name", ""))
                from claude_squared.activity import claude_handoff_matches
                if claude_handoff_matches(receipt, data):
                    if message == _ORPHAN_MESSAGE:
                        reap_orphan(data["task_id"], legacy=True)
                    continue
                # A file-backed exec is deliberately allowed to outlive this
                # process. Startup/observation performs recovery after death.
                if data.get("events_path"):
                    if message == _ORPHAN_MESSAGE or data.get("owner_pid") != os.getpid():
                        reap_orphan(data["task_id"], legacy=True)
                    continue
                if message == _ORPHAN_MESSAGE:
                    try:
                        reap_orphan(data["task_id"], legacy=True)
                        continue
                    except ValueError:
                        pass  # legacy schema: retain the raw-dict cleanup path
                data["status"] = "failed"
                # v0.18.0: a send still queued never ran — say so, never "may
                # have completed" (Incident 2026-10-04).
                data["error"] = (NOT_DELIVERED_MESSAGE if data.get("queued") else
                                 APPSERVER_ORPHAN if data.get("codex_runtime") == "appserver" else
                                 WARM_ORPHAN if data.get("execution") == "warm" else message)
                data["finished_at"] = now_iso
                tmp = p.with_suffix(".tmp")
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
                tmp.replace(p)
            except Exception:
                continue
    except Exception:
        pass


# Register the atexit (own-PID) sweep at module import time.
atexit.register(_cleanup_orphaned_running_tasks)

# Long detached transcripts must not delay the MCP startup handshake. Polls
# and explicit sweeps can still collect a task synchronously under its lock.
# v0.27: not in the self-update import-check child, which exits right after
# importing and would freeze a recovery mid-way (a real server does it).
if os.environ.get("CLAUDE_SQUARED_IMPORT_CHECK") != "1":
    threading.Thread(target=_sweep_dead_predecessor_orphans, daemon=True,
                     name="codex-orphan-recovery").start()
