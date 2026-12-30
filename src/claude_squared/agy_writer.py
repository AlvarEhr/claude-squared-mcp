"""One writer per agy conversation across MCP processes.

Two processes resuming one conversation lose turns (probed), so the process
that will resume it first takes the project's file lock for the
conversation and holds it for the runtime's life; the OS releases it if the
MCP process dies. A child receipt, written after spawn and before resume,
lets a successor wait for a child still draining after its server died.
Hand-over keeps the app-server writer's generation-scoped shape: a requester
touches ``.retire``; the owner's monitor retires its runtime when idle,
never mid-turn. The requester already holds the pair lock, so the owner
never takes it.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time

from filelock import FileLock, Timeout as FileLockTimeout

from claude_squared import process_identity
from claude_squared.errors import CLIError, TaskStopped
from claude_squared.registry import pairs_dir

HANDOVER_SECONDS = 6.0
CHILD_EXIT_SECONDS = 5.0


def _base(session_id: str):
    directory = pairs_dir() / "agy-writers"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / hashlib.sha256(session_id.encode()).hexdigest()


def _sibling(base, suffix):
    return base.with_name(base.name + suffix)


def _read(path):
    try:
        record = json.loads(path.read_bytes())
        return record if isinstance(record, dict) else None
    except (OSError, ValueError):
        return None


def _write(path, record):
    tmp = _sibling(path, f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(record), encoding="utf-8")
    tmp.replace(path)


def acquire(spec, should_stop=None, timeout=None) -> FileLock:
    """Take the conversation's writer lock, asking a foreign owner to retire
    when idle. Raises CLIError naming the owner after the hand-over window."""
    base = _base(spec.session_id)
    lock = FileLock(str(_sibling(base, ".lock")), thread_local=False)
    retire = _sibling(base, ".retire")
    window = HANDOVER_SECONDS if timeout is None else max(0.0, min(timeout, HANDOVER_SECONDS))
    deadline = time.monotonic() + window
    requested = False
    try:
        while True:
            try:
                lock.acquire(timeout=0)
                break
            except FileLockTimeout:
                pass
            if not requested:
                retire.touch()
                requested = True
            if should_stop and should_stop():
                raise TaskStopped("Stopped while waiting for the agy writer hand-over")
            if time.monotonic() >= deadline:
                owner = (_read(_sibling(base, ".owner")) or {}).get("pid", "unknown")
                raise CLIError(
                    f"agy conversation {spec.session_id} is in use by another MCP server (PID {owner}). "
                    f"Wait for its turn to finish, or run pair_stop('{spec.name}', force=True) in that "
                    "session. No prompt was sent.")
            time.sleep(.05)
    finally:
        if requested:
            retire.unlink(missing_ok=True)
    try:
        # A predecessor's child may still be draining after its server died.
        child = _read(_sibling(base, ".child"))
        if child:
            until = time.monotonic() + CHILD_EXIT_SECONDS
            while not process_identity.exited(child.get("pid"), child.get("started")):
                if time.monotonic() >= until:
                    raise CLIError(f"agy process {child.get('pid')} from an earlier owner is still running "
                                   "on this conversation. No prompt was sent.")
                time.sleep(.05)
            _sibling(base, ".child").unlink(missing_ok=True)
        _write(_sibling(base, ".owner"), dict(pid=os.getpid(), started=process_identity.started_at(os.getpid())))
    except BaseException:
        lock.release()
        raise
    return lock


def publish_child(session_id: str, proc) -> None:
    """After spawn, before the child is given the conversation."""
    _write(_sibling(_base(session_id), ".child"),
           dict(pid=proc.pid, started=process_identity.started_at(proc.pid)))


def release(session_id: str, lock: FileLock, proc) -> None:
    """Only once the child's exit is confirmed."""
    if proc is not None and proc.poll() is None:
        return
    base = _base(session_id)
    child = _read(_sibling(base, ".child"))
    if child and proc is not None and child.get("pid") == proc.pid:
        _sibling(base, ".child").unlink(missing_ok=True)
    try:
        lock.release(force=True)
    except Exception:
        pass


def handover(spec, should_stop=None, timeout=None) -> None:
    """Make sure no other MCP process holds the conversation (before a clear,
    respawn or hard stop outside a runtime this process owns)."""
    lock = acquire(spec, should_stop, timeout)
    lock.release(force=True)


def monitor(rt, registry) -> None:
    """The owner's side: retire an idle runtime when someone asks, and
    release the lock once the child has exited."""
    retire = _sibling(_base(rt.spec.session_id), ".retire")

    def watch():
        while not rt.rpc._exited.wait(.2):
            if retire.exists() and not rt.busy and registry.retire_if_current(rt.spec.name, rt, idle_only=True):
                rt.stop("handed over to another MCP server")
        try:
            rt.proc.wait(timeout=15)
        except Exception:
            pass
        rt.release_writer()

    threading.Thread(target=watch, name="agy-writer-" + rt.spec.name, daemon=True).start()
