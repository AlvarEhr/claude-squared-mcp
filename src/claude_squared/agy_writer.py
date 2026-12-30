"""One writer per agy conversation across MCP processes.

Two processes resuming one conversation lose turns (probed), so the process
that will resume it first takes the project's file lock for the
conversation and holds it for the runtime's life; the OS releases it if the
MCP process dies. A child receipt, written after spawn and before resume,
lets a successor wait for a child still draining after its server died.
Hand-over keeps the app-server writer's generation-scoped shape: each owner
publishes a generation, a requester touches that generation's ``.retire``,
and the owner's monitor retires its runtime when idle, never mid-turn. A
request left by a requester that died names a generation no later owner
has. The requester already holds the pair lock, so the owner never takes it.
An unreadable or malformed child receipt is refused, never read as absent.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid

from filelock import FileLock, Timeout as FileLockTimeout

from claude_squared import process_identity
from claude_squared.errors import CLIError, TaskStopped
from claude_squared.registry import pairs_dir

HANDOVER_SECONDS = 6.0
CHILD_EXIT_SECONDS = 5.0
_GENERATIONS = {}  # session id -> generation this process last acquired


def _base(session_id: str):
    directory = pairs_dir() / "agy-writers"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / hashlib.sha256(session_id.encode()).hexdigest()


def _sibling(base, suffix):
    return base.with_name(base.name + suffix)


def _load(path):
    """The record, or None if absent. Raises OSError or ValueError when it is
    unreadable or malformed: callers must not take that for absence."""
    try:
        record = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    if not (isinstance(record, dict) and type(record.get("pid")) is int
            and isinstance(record.get("started"), (int, float, type(None)))):
        raise ValueError("malformed record")
    return record


def _read(path):
    try:
        return _load(path)
    except (OSError, ValueError):
        return None


def _write(path, record):
    tmp = _sibling(path, f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(record), encoding="utf-8")
    for attempt in range(8):  # a concurrent Windows reader briefly blocks replace
        try:
            return tmp.replace(path)
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(.02 * (attempt + 1))


def _request(base, generation):
    return _sibling(base, f".{generation}.retire")


def _discard(path):
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass  # a concurrent Windows opener; a stale request is harmless


def acquire(spec, should_stop=None, timeout=None) -> FileLock:
    """Take the conversation's writer lock, asking a foreign owner to retire
    when idle. Raises CLIError naming the owner after the hand-over window."""
    base = _base(spec.session_id)
    lock = FileLock(str(_sibling(base, ".lock")), thread_local=False)
    window = HANDOVER_SECONDS if timeout is None else max(0.0, min(timeout, HANDOVER_SECONDS))
    deadline = time.monotonic() + window
    requested = None
    try:
        while True:
            try:
                lock.acquire(timeout=0)
                break
            except FileLockTimeout:
                pass
            # Ask the current generation; re-ask if the owner changes.
            generation = (_read(_sibling(base, ".owner")) or {}).get("generation")
            if generation and generation != requested:
                if requested:
                    _discard(_request(base, requested))
                try:
                    _request(base, generation).touch()
                    requested = generation
                except OSError:
                    pass  # retried on the next pass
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
            _discard(_request(base, requested))
    try:
        # A predecessor's child may still be draining after its server died.
        receipt = _sibling(base, ".child")
        until = time.monotonic() + CHILD_EXIT_SECONDS
        while True:
            try:
                child = _load(receipt)
                if child is None or process_identity.exited(child["pid"], child["started"]):
                    break
                problem = f"agy process {child['pid']} from an earlier owner is still running on this conversation"
            except (OSError, ValueError) as exc:
                problem = (f"the receipt of an earlier owner's agy process ({receipt}) is unreadable ({exc}). "
                           "Once no agy process is running on this conversation, delete that file")
            if time.monotonic() >= until:
                raise CLIError(problem + ". No prompt was sent.")
            time.sleep(.05)
        receipt.unlink(missing_ok=True)
        for stale in base.parent.glob(base.name + ".*.retire"):  # left by requesters that died
            _discard(stale)
        generation = _GENERATIONS[spec.session_id] = uuid.uuid4().hex
        _write(_sibling(base, ".owner"), dict(pid=os.getpid(), started=process_identity.started_at(os.getpid()),
                                              generation=generation))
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
    """The owner's side: retire an idle runtime when someone asks this
    generation (the one acquire just published), and release the lock once
    the child has exited."""
    retire = _request(_base(rt.spec.session_id), _GENERATIONS[rt.spec.session_id])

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
