"""Per-task turn state for an agy ACP runtime (copied in shape from
codex_appserver_events.Turn, not shared).

A task's turn is one or more ``session/prompt`` requests: the send and any
accepted steers. The *tail* is the prompt whose response ends the turn.
Every prompt id stays outstanding until its response arrives or the
connection closes. ``state`` is sticky once terminal: ``stopping``,
``denied``, ``done`` or ``failed``; after it is set no request is granted
and no new prompt is written.

``lock`` is the one boundary: every prompt admission (``admit``), every
permission answer (``answer``) and every terminal transition (``settle``)
runs under it, and the RPC submission (queueing the prompt or the reply
for the writer) happens inside it. So a grant or a prompt is either queued
before a terminal state is set, or not at all.
"""
from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import datetime
import json
import threading
import time
from typing import Callable
import uuid

from claude_squared import runtime
from claude_squared.models import PermissionDenial, SendResult

OUTPUT_CAP = 64 * 1024
STOPPING = "the task is being stopped"
TIMED_OUT = "the turn's hard timeout has passed"
BOUNDED = ("rawInput", "args", "rawOutput", "content")  # every retained copy of tool input or output


def normalise_output(raw) -> dict:
    """``rawOutput`` arrives as an object ``{output, exit_code}``, a string,
    or nothing; unknown shapes are kept as JSON text, never fatal."""
    if raw is None:
        return {"text": ""}
    if isinstance(raw, str):
        return {"text": raw}
    if isinstance(raw, dict):
        out = {"text": raw.get("output") if isinstance(raw.get("output"), str) else
               ("" if not raw else json.dumps(raw, ensure_ascii=False))}
        code = raw.get("exit_code", raw.get("exitCode"))
        if type(code) is int:
            out["exit_code"] = code
        return out
    return {"text": json.dumps(raw, ensure_ascii=False, default=str)}


def bound(value, cap: int = OUTPUT_CAP):
    """``value`` if its JSON form fits ``cap``, else a truncation marker
    with a preview: every retained copy of tool input or output is bounded."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= cap:
        return value
    return {"truncated": True, "chars": len(text), "preview": text[:2000]}


def _cap(text: str) -> str:
    if len(text) <= OUTPUT_CAP:
        return text
    return text[:OUTPUT_CAP] + f"\n... [truncated: {len(text)} chars]"


@dataclass
class Turn:
    task_id: str | None
    kind: str
    timeout: float | None
    should_stop: Callable[[], bool] | None = None
    on_event: Callable[[dict], None] | None = None
    override: bool = False
    # Observed state, never a constructor argument (round 3, J):
    stop_seen: bool = field(default=False, init=False)  # sticky: should_stop reports a stop once
    timed_out: bool = field(default=False, init=False)  # the hard deadline passed (seen by any thread)
    started_at: datetime = field(default_factory=datetime.utcnow)
    started: float = field(default_factory=time.monotonic)
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    result_snapshot: object = None
    state: str | None = None
    tail: Future | None = None
    outstanding: list = field(default_factory=list)
    provisional: Future | None = None
    cancel_deadline: float | None = None
    last_permission: tuple | None = None        # (request id, allowed)
    answered: dict = field(default_factory=dict)  # request id -> (fingerprint, allowed)
    permission_seen: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    context: tuple[int, int] | None = None
    usage: dict = field(default_factory=dict)
    earlier: list = field(default_factory=list)
    steers: list = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    uncertain: str | None = None
    failure: str | None = None
    stop_reason: str | None = None
    denials: list = field(default_factory=list)
    denied_reply: str | None = None
    flags: list = field(default_factory=list)
    tools: dict = field(default_factory=dict)
    tags: dict = field(default_factory=dict)
    chunks: list = field(default_factory=list)  # (segment, text)
    segment: int = 0
    text_start: int = 0
    logged: int = 0
    log_start: int = 0
    segment_start: int = 0
    artifacts: list = field(default_factory=list)
    unattributed: list = field(default_factory=list)
    last_update: float = field(default_factory=time.monotonic)
    compacted: bool = False

    def remaining(self):
        return None if self.timeout is None else self.started + self.timeout - time.monotonic()

    @property
    def terminal(self) -> bool:
        return self.state is not None

    def settle(self, state: str, then: Callable[[], None] | None = None) -> bool:
        """Set the sticky terminal state once (False if one was already set);
        ``then`` runs inside the boundary either way (cancel's write)."""
        with self.lock:
            first = self.state is None
            if first:
                self.state = state
            if then is not None:
                then()
            return first

    def admit(self, blocker: Callable[[], str | None], submit: Callable[[], None]) -> str | None:
        """Admit one prompt: refused (the reason) once terminal or while
        ``blocker`` names a reason; otherwise ``submit`` queues it."""
        with self.lock:
            why = self.state and f"the turn is {self.state}" or blocker()
            if why:
                return why
            submit()
            return None

    def answer(self, request_id, fingerprint, allow: bool, blocker: Callable[[], str | None],
               respond: Callable[[bool], None]):
        """Answer a permission request exactly once, queueing the reply
        inside the boundary. Returns (allowed, why, ended): why is
        "duplicate" for an identical repeat (no second reply), the blocker's
        reason, a conflicting reuse of the id, or None; ``ended`` when this
        refusal made the turn terminal (``stopping`` for a stop, else
        ``denied``)."""
        with self.lock:
            prior = self.answered.get(request_id)
            if prior is not None and prior[0] == fingerprint:
                return prior[1], "duplicate", False
            reused = prior is not None
            why = ("agy reused a permission request id for another call" if reused
                   else self.state and f"the turn is {self.state}" or blocker())
            allowed = allow and not why
            ended = not allowed and self.state is None
            if ended:
                # A policy refusal ends the turn as denied; a refusal because
                # of a stop, timeout or the runtime's state leaves the
                # reporting to the worker.
                self.state = "denied" if why is None or reused else "stopping"
            self.answered[request_id] = (fingerprint, allowed)
            respond(allowed)
            self.last_permission = (request_id, allowed)
        self.permission_seen.set()
        return allowed, why, ended

    # Text --------------------------------------------------------------

    def text(self, start: int = 0, end: int | None = None, *, last=False) -> str:
        segments = {}
        for seg, piece in self.chunks[start:end]:
            segments.setdefault(seg, []).append(piece)
        if last and segments:
            return "".join(next(reversed(segments.values()))).strip()
        return "\n\n".join("".join(parts) for parts in segments.values()).strip()

    def flush_text(self, rt, end=None):
        end = len(self.chunks) if end is None else end
        if end > self.logged:
            content = self.text(self.logged, end)
            self.logged = end
            if content:
                rt.log("[text] " + runtime._log_preview(content, 2000))
                rt.sidecar(dict(kind="text", task=self.task_id, text=content))

    def injected(self, rt, message, boundary, mid, continuation):
        count, line, stamp = boundary
        self.steers.append(mid)
        before = self.text(self.text_start, count)
        preview = runtime._log_preview(message, runtime.STEER_LOG_CHARS)
        if before:
            self.earlier.append(dict(response=before, log_line_start=self.segment_start or self.log_start,
                                     log_line_end=line, finished_at=stamp.isoformat(),
                                     followups=[preview], same_turn=not continuation))
        elif self.earlier:
            self.earlier[-1]["followups"].append(preview)
        self.text_start = count
        self.segment += 1
        rt.log(f"[steer {mid}] {preview}")
        self.segment_start = line + 1
        rt.writer.note_steer(self.task_id, mid, message, gen=self.run_id)

    # Updates -----------------------------------------------------------

    def update(self, rt, update: dict):
        self.last_update = time.monotonic()
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            if content.get("type") == "text" and isinstance(content.get("text"), str):
                self.chunks.append((self.segment, content["text"]))
        elif kind in ("tool_call", "tool_call_update"):
            self.tool(rt, update)
        elif kind == "usage_update":
            used, size = update.get("used"), update.get("size")
            if type(used) is int and type(size) is int and size > 0 and 0 <= used <= size:
                self.context = (used, size)
                rt.note_context(used, size)

    def tool(self, rt, update: dict):
        from claude_squared import agy_permissions as policy
        key = update.get("toolCallId")
        if not isinstance(key, str):
            return
        record = self.tools.setdefault(key, {})
        for name in ("name", "kind", "title", "status", "locations", "rawInput", "rawOutput", "content", "_meta"):
            if name in update:
                record[name] = update[name]
        status = record.get("status")
        first = key not in self.tags
        if first:
            if self.chunks and self.chunks[-1][0] == self.segment:
                self.flush_text(rt)
                self.segment += 1
            self.tags[key] = rt.counter.next_id_for(key, str(record.get("name") or "?"))
        new = []
        if first or any(k in update for k in ("name", "rawInput", "args", "locations", "content")):
            # Name, target or BypassSandbox can first appear on an update:
            # recomputed each time, noted once per call and flag type.
            done = record.setdefault("_flags", set())
            for kind, hit in zip(("outside", "unsandboxed"), policy.flags(rt.facts(), record)):
                if hit and kind not in done:
                    done.add(kind)
                    new.append(kind)
                    self.flags.append((key, kind))
        name, target = policy.describe(record)
        marks = "".join(f"[{kind}] " for kind in new)
        if first:
            rt.log(f"[{self.tags[key]}] [tool_use] {marks}{name}"
                   f"({runtime._log_preview(target or record.get('title') or '', 300)})")
        elif new:
            rt.log(f"[{self.tags[key]}] {marks}{name}({runtime._log_preview(target or '', 300)})")
        if status in ("completed", "failed") and not record.get("_done"):
            record["_done"] = True
            out = normalise_output(record.get("rawOutput"))
            ours = rt.decision_for(key)
            err = "" if status == "completed" else (" denied" if ours is False else " failed")
            code = f"exit {out['exit_code']}: " if "exit_code" in out else ""
            rt.log(f"[{self.tags[key]}] [tool_result{err}] {code}{runtime._log_preview(out['text'], 300)}")
            kept = {k: bound(v) if k in BOUNDED else v
                    for k, v in record.items() if not k.startswith("_")}
            rt.save_tool(self.tags[key], self.run_id, {**kept, "output": _cap(out["text"]), "exit_code": out.get("exit_code"),
                                                       "decision": None if ours is None else ("allow" if ours else "deny")})
            if self.on_event:
                try:
                    self.on_event({"type": "item.completed", "item": {"type": "tool", "name": record.get("name")}})
                except Exception:
                    pass

    def flag_text(self, rt, key, kind) -> str:
        """One flagged action with what became of it: approved here, by agy
        itself (no request reached us), denied, failed, or only observed."""
        from claude_squared import agy_permissions as policy
        record = self.tools.get(key, {})
        name, target = policy.describe(record)
        what = f"{name} {target or ''}".strip() + (" outside the workspace" if kind == "outside" else
                                                   " with BypassSandbox")
        ours, status = rt.decision_for(key), record.get("status")
        if ours is False:
            fate = "denied by claude-squared"
        else:
            fate = "approved by claude-squared" if ours else "no permission request reached claude-squared"
            fate += {"completed": ", completed", "failed": ", failed"}.get(status, ", not seen to finish")
        return f"{what} ({fate})"

    def denied(self, rt, decision, request_id, trigger: str | None):
        rt.log(f"[denied] {decision.tool}({runtime._log_preview(decision.target or '', 200)}): {decision.reason}"
               + (f" [autoReview {trigger}]" if trigger else ""))
        self.denials.append(PermissionDenial(tool_name=decision.tool, tool_use_id=str(request_id),
                                             tool_input={"target": decision.target} if decision.target else None,
                                             reason=decision.reason))
        if self.denied_reply is None:
            target = f" ({decision.target})" if decision.target else ""
            self.denied_reply = (f"agy ended the turn when {decision.tool} was refused{target}: {decision.reason}. "
                                 "Work before that stands; resend with guidance or a higher level.")

    # Result ------------------------------------------------------------

    def add_usage(self, usage):
        if isinstance(usage, dict):
            for name, value in usage.items():
                if type(value) is int:
                    self.usage[name] = self.usage.get(name, 0) + value

    def finish(self, rt) -> SendResult:
        self.flush_text(rt)
        answer = self.text(0) if self.uncertain else self.text(self.text_start, last=True)
        if self.denied_reply:
            answer = (answer + "\n\n" if answer else "") + self.denied_reply
        if self.uncertain:
            self.failure = ((self.failure + ". ") if self.failure else "") + (
                f"agy outcome uncertain. {self.uncertain}. Check pair_transcript before resending.")
        result = SendResult(
            name=rt.spec.name, response=answer, session_id=rt.spec.session_id, model_used=rt.config.model,
            cost_usd=None, duration_ms=int((time.monotonic() - self.started) * 1000),
            permission_denials=list(self.denials), log_path=str(rt.log_path),
            log_line_start=self.log_start or None, log_line_end=rt.lines(), stop_reason=self.stop_reason,
            backend="antigravity", earlier_responses=None if self.uncertain else self.earlier or None,
            cache_read_tokens=self.usage.get("cachedReadTokens", 0))
        if self.context:
            result.context = rt.context_status(self.context)
        notes = list(self.notes)
        if self.usage:
            notes.append("tokens: " + ", ".join(f"{self.usage.get(k, 0):,} {label}" for k, label in (
                ("inputTokens", "in"), ("cachedReadTokens", "cached"), ("outputTokens", "out"),
                ("thoughtTokens", "thinking"))))
        if self.flags:
            more = len(self.flags) - 10
            notes.append("flagged: " + "; ".join(self.flag_text(rt, key, kind) for key, kind in self.flags[:10])
                         + (f"; and {more} more (see [outside] / [unsandboxed] in main.log)" if more > 0 else ""))
        if self.unattributed:
            notes.append(f"{len(self.unattributed)} image(s) of unknown origin appeared in the conversation "
                         "folder (perhaps from an earlier stopped turn): "
                         + ", ".join(a["path"] for a in self.unattributed))
        result.notes = notes
        result.artifacts = list(self.artifacts) or None
        if self.failure:
            result.terminal_reason = "runtime_uncertain" if self.uncertain else "runtime_failed"
            result.safety_signal = self.failure
        result.compacted = self.compacted
        return result
