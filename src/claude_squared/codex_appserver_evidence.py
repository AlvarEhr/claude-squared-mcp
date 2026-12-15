"""Rollout evidence can trail the prompt reply. Keep the original cursor
and expected profile across cancellation, process death and owner changes."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time
import uuid

from claude_squared import codex_appserver_writer
from claude_squared.adapters import codex as cx
from claude_squared.errors import CLIError, TaskStopped
from claude_squared.registry import pairs_dir

WAIT_SECONDS = 4.0


class UnverifiedProfile(CLIError):
    """The writer may still be flushing. Do not lose the saved cursor."""


class SandboxBreach(CLIError):
    """A positive finding, already recorded against the original policy."""


def deadline(timeout=None):
    return time.monotonic() + (WAIT_SECONDS if timeout is None else min(WAIT_SECONDS, timeout))


def wait_for(read, should_stop, deadline):
    while True:
        evidence = read()
        if evidence:
            return evidence
        if should_stop and should_stop():
            raise TaskStopped("Stopped while waiting for Codex rollout evidence")
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        time.sleep(min(.1, left))


def pending_path(thread_id, *, legacy=False):
    key = hashlib.sha256((thread_id if legacy else "thread:" + thread_id).encode()).hexdigest()
    return pairs_dir() / "appserver-pending" / (key + ".json")


def begin(spec, plan, offset, marker, generation):
    """Called under the pair lock, before putting a prompt on the wire."""
    path = pending_path(spec.session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = dict(thread=spec.session_id, generation=generation, offset=offset or 0, marker=marker.name,
                kind=plan.kind, network=plan.network, writes=plan.writes,
                scratch=str(plan.scratch), deny=plan.deny)
    tmp = path.with_suffix("." + uuid.uuid4().hex)
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)
        return path
    finally:
        tmp.unlink(missing_ok=True)


def _pending(spec):
    path = pending_path(spec.session_id)
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        # Honour receipts from older hosts only for the recorded thread.
        path = pending_path(spec.name, legacy=True)
        try:
            data = json.loads(path.read_bytes())
        except FileNotFoundError:
            return
        if data["thread"] != spec.session_id:
            return
    if data["thread"] != spec.session_id:
        raise UnverifiedProfile(f"app-server verification receipt mismatch. Inspect {path}.")
    return path, data


def _records(data, *, strict=False):
    return cx._turn_contexts_since(cx.rollout_path_for(data["thread"]), data["offset"], strict=strict)


def settle_policy(marker):
    """Revisit abandoned threads, including rolled-back creates. Missing
    evidence blocks only its own thread. A finding blocks the whole policy.
    """
    for path in (pairs_dir() / "appserver-pending").glob("*.json"):
        try:
            data = json.loads(path.read_bytes())
        except FileNotFoundError:
            continue
        if data["marker"] == marker.name:
            records = _records(data)
            if records:
                _verify(path, data, records)


def before_forget(spec):
    """Retire first so the final inspection includes the writer's last flush."""
    codex_appserver_writer.handover(spec)
    pending = _pending(spec)
    if pending:
        path, data = pending
        records = _records(data)
        if records:
            try:
                _verify(path, data, records)
            except SandboxBreach as exc:
                # The durable policy block survives removal of this pair.
                return f"\nWARNING: {exc}"
    return ""


def recover(spec):
    """Explicit, pair-locked recovery. Never equate a failed read with absence."""
    from claude_squared import runtime

    pending = _pending(spec)
    if not pending:
        return "No pending app-server sandbox verification for this thread."
    path, data = pending
    codex_appserver_writer.handover(spec)
    try:
        records = _records(data, strict=True)
    except (OSError, ValueError) as exc:
        # A partial last line cannot hide a breach already present in an
        # earlier complete record. Do not clear the receipt on a clean prefix.
        _verify(path, data, _records(data), consume=False)
        raise UnverifiedProfile(f"Cannot safely inspect the rollout ({exc}). Receipt retained.") from exc
    if records:
        _verify(path, data, records)
        return "app-server sandbox verified from the recorded turn_context."
    marker = pairs_dir() / "appserver-blocked" / Path(data["marker"]).name
    if marker.exists():
        raise CLIError(f"app-server blocked after a recorded sandbox breach. Check {marker}.")
    log = cx.logs_dir() / spec.name / "main.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    runtime.append_main_log(log, f"[recovery] Releasing pending app-server verification for thread {spec.session_id} "
                                 f"at byte {data['offset']}. No turn_context after writer retirement.")
    path.unlink()
    return ("Released pending app-server verification without a turn_context. Delivery remains uncertain. "
            "Check partial work before resending.")


def settle(spec, should_stop=None, *, deadline=None, notes=None):
    """A missing record is never permission to start at a newer offset."""
    pending = _pending(spec)
    if not pending:
        return
    path, data = pending
    if deadline is None:
        deadline = time.monotonic() + WAIT_SECONDS
    records = wait_for(lambda: _records(data), should_stop, deadline)
    if not records:
        rollout = cx.rollout_path_for(data["thread"]) or "the thread's Codex rollout"
        raise UnverifiedProfile(
            f"app-server sandbox unverified for thread {data['thread']}. Delivery uncertain. Further turns blocked. "
            f"Waiting for turn_context in {rollout} from byte {data['offset']} (receipt {path}). "
            f"For an idle registered thread use pair_stop('{spec.name}', recover_appserver='{data['thread']}') "
            "to recheck a uniquely registered thread. Activity without a profile prevents release. "
            "A failed creation has already stopped. Check partial work before resending.")
    _verify(path, data, records, notes)


def _verify(path, data, records, notes=None, *, consume=True):
    plan = cx.SandboxPlan([], data["kind"], "profile", scratch=Path(data["scratch"]),
                          writes=tuple(data["writes"]), deny=tuple(data["deny"]), network=data["network"])
    for record in records:
        breach, warning = cx.profile_breach(record, plan)
        if breach or (warning and "credential read-denial" in warning):
            marker = pairs_dir() / "appserver-blocked" / Path(data["marker"]).name
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
            # Publish the block first. A failed request must not suppress the
            # breach or discard the evidence needed to retry retirement.
            detail = ""
            try:
                codex_appserver_writer.retire_breached(data["thread"], data.get("generation"))
                path.unlink()
            except (OSError, ValueError) as exc:
                detail = f" Retirement or receipt cleanup failed ({exc}). Check the owning runtime."
            raise SandboxBreach(f"app-server sandbox breach: {breach or warning}. Further launches blocked. "
                                f"Check partial work and correct the sandbox before removing {marker}.{detail}")
        if warning and notes is not None:
            notes.append(f"SANDBOX: {warning}")
    if consume:
        path.unlink()
