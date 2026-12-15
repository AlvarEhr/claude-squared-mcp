"""Generation-scoped handover of a Codex thread's exclusive writer.

The requester already holds the pair lock. The owner must therefore never
try to take that lock. Its registry lock serializes idle retirement with
local turn reservation. Only the owner stops its own process tree.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid

from claude_squared import process_identity
from claude_squared.errors import CLIError, TaskStopped
from claude_squared.registry import pairs_dir

HANDOVER_SECONDS = 6.0


def _directory(thread_id):
    return pairs_dir() / "appserver-writers" / hashlib.sha256(thread_id.encode()).hexdigest()


def publish(rt, registry):
    directory = _directory(rt.spec.session_id)
    directory.mkdir(parents=True, exist_ok=True)
    owner = directory / (uuid.uuid4().hex + ".writer")
    request = owner.with_suffix(".retire")
    record = dict(pid=os.getpid(), started=process_identity.started_at(os.getpid()),
                  child=rt.proc.pid, child_started=process_identity.started_at(rt.proc.pid))
    tmp = owner.with_suffix(".tmp")
    tmp.write_text(json.dumps(record), encoding="utf-8")
    tmp.replace(owner)

    def monitor():
        while not rt.rpc._exited.wait(.2):
            if not request.exists() or rt._current_scope is not None:
                continue
            if registry.retire_if_current(rt.spec.name, rt, idle_only=True):
                try:
                    rt.rpc.request("thread/unsubscribe", {"threadId": rt.spec.session_id}).result(2)
                except Exception:
                    pass  # unsubscribe alone doesn't reliably release the writer
                finally:
                    rt.stop()
        # Withdrawing this generation's receipt is the acknowledgement.
        if rt.proc.poll() is not None:
            _withdraw(owner)
            request.unlink(missing_ok=True)

    threading.Thread(target=monitor, name="appserver-writer-" + rt.spec.name, daemon=True).start()
    return owner.stem


def _withdraw(owner):
    # A simultaneous Windows reader can briefly block deletion. A stale
    # receipt is harmless once the requester can prove the child exited.
    for attempt in range(5):
        try:
            owner.unlink(missing_ok=True)
            return
        except PermissionError:
            time.sleep(.025 * (attempt + 1))


def retire_breached(thread_id, generation):
    """Leave a request for the owning monitor, even if discovery is remote.
    Never wait here: the discovering thread may itself own the active turn.
    """
    directory = _directory(thread_id)
    # Older pending receipts lacked a generation. Under the pair lock an
    # unsettled receipt prevents a successor from resuming this thread.
    owners = ([directory / (uuid.UUID(generation).hex + ".writer")]
              if generation else directory.glob("*.writer"))
    for owner in owners:
        if owner.exists():
            owner.with_suffix(".retire").touch()


def handover(spec, should_stop=None, timeout=None):
    """Wait for release, including a concurrent idle eviction or self-update."""
    deadline = time.monotonic() + (HANDOVER_SECONDS if timeout is None else min(timeout, HANDOVER_SECONDS))
    for owner in _directory(spec.session_id).glob("*.writer"):
        try:
            record = json.loads(owner.read_bytes())
        except FileNotFoundError:
            continue
        pid = record["pid"]
        request = owner.with_suffix(".retire")
        requested = False
        try:
            while owner.exists():
                if should_stop and should_stop():
                    raise TaskStopped("Stopped while waiting for app-server writer handover")
                # The child owns this generation. The MCP host may outlive
                # many children, or die before its child has finished exiting.
                if process_identity.exited(record["child"], record["child_started"]):
                    _withdraw(owner)
                    break
                if not requested and not request.exists():
                    request.touch()
                    requested = True
                if time.monotonic() >= deadline:
                    raise CLIError(
                        f"app-server writer for thread {spec.session_id} still held by MCP PID {pid}. "
                        f"Wait for its turn to finish, then run pair_stop('{spec.name}', force=True) "
                        "in that owning session or restart its server. No prompt was sent.")
                time.sleep(.05)
        finally:
            if requested or not owner.exists():
                request.unlink(missing_ok=True)
