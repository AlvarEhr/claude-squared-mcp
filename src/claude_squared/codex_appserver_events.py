"""Per-prompt app-server event translation for Codex logs, activity and results."""
from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Callable
from datetime import datetime
import re
import time
import uuid

from claude_squared import activity, runtime, codex_appserver_evidence as evidence
from claude_squared.adapters import codex as cx
from claude_squared.adapters.appserver import error_kind
from claude_squared.models import PermissionDenial


def quota_text(snapshot: dict) -> str | None:
    parts = []
    for key in ("primary", "secondary"):
        meter = snapshot.get(key) or {}
        percent = meter.get("usedPercent")
        if isinstance(percent, (float, int)):
            minutes = meter.get("windowDurationMins")
            label = {300: "5h", 10080: "weekly"}.get(minutes, f"{minutes}m" if minutes else key)
            reset = meter.get("resetsAt")
            when = datetime.fromtimestamp(reset).strftime("%b %d %H:%M") if reset else None
            parts.append(f"{percent:g}% of {label} used" + (f", resets {when}" if when else ""))
    return ", ".join(parts) or None


# auto_review handles its own decisions. Never approve a request for the user.
DECLINE = {
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "item/permissions/requestApproval": {"permissions": {}, "scope": "turn"},
    "execCommandApproval": {"decision": "abort"},
    "applyPatchApproval": {"decision": "abort"},
}


@dataclass
class Turn:
    task_id: str | None
    kind: str
    timeout: float | None
    should_stop: Callable[[], bool] | None = None
    on_event: Callable[[dict], None] | None = None
    override: bool = False
    started_at: datetime = field(default_factory=datetime.utcnow)
    started: float = field(default_factory=time.monotonic)
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    result_snapshot: object = None
    prompt: Future | None = None
    cancelled: bool = False
    context: tuple[int, int] | None = None
    earlier: list = field(default_factory=list)
    steers: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    reviews: list[str] = field(default_factory=list)
    failure: str | None = None
    error_kind: str | None = None
    turn_id: str | None = None
    interrupt: Future | None = None
    interrupt_deadline: float = 0
    confirmed: set[str] = field(default_factory=set)
    usage: dict = field(default_factory=dict)
    uncertain: str | None = None
    segment_start: int = 0
    events: list = field(default_factory=list)
    denials: list = field(default_factory=list)
    tags: dict = field(default_factory=dict)
    tools: dict = field(default_factory=dict)
    chunks: list = field(default_factory=list)
    text_start: int = 0
    logged: int = 0
    log_start: int = 0
    compacted: bool = False

    def remaining(self):
        return None if self.timeout is None else self.started + self.timeout - time.monotonic()

    def text(self, start: int, end: int | None = None, *, last=False) -> str:
        # Only model blocks reach this list. Group by message ID and
        # keep the last message as the answer, as exec does.
        messages = {}
        for key, text in self.chunks[start:end]:
            messages.setdefault(key, []).append(text)
        if last and messages:
            return "".join(next(reversed(messages.values()))).strip()
        return "\n\n".join("".join(parts) for parts in messages.values()).strip()

    def injected(self, rt, message, boundary, mid):
        count, line, stamp = boundary
        self.steers.append(mid)
        before = self.text(self.text_start, count)
        preview = runtime._log_preview(message, runtime.STEER_LOG_CHARS)
        if before:
            self.earlier.append(dict(response=before, log_line_start=self.segment_start or self.log_start,
                                     log_line_end=line, finished_at=stamp.isoformat(),
                                     followups=[preview], same_turn=True))
        elif self.earlier:
            self.earlier[-1]["followups"].append(preview)
        self.text_start = count
        rt.log(f"[steer {mid}] {preview}")
        # Text and tool events can have been logged while awaiting the ack.
        self.segment_start = line + 1
        rt.writer.note_steer(self.task_id, mid, message, gen=self.run_id)

    def event(self, rt, event):
        event["appserver"] = True
        lines = cx.CodexAdapter._safe_format_event(event, rt.counter, self.tags,
                                                   detail_dir=rt.log_dir, run_id=self.run_id)
        for line in lines:
            rt._append_main_log_line(line)
        if self.on_event:
            try:
                self.on_event(event)
            except Exception:
                pass

    def flush_text(self, rt, end=None):
        end = len(self.chunks) if end is None else end
        if end > self.logged:
            content = self.text(self.logged, end)
            self.logged = end
            self.event(rt, {"type": "item.completed", "item": {"type": "agent_message", "text": content}})

    def denied(self, rt, method, params):
        title = str(params.get("command") or params.get("reason") or method)[:200]
        rt.log(f"[denied] {title}")
        self.denials.append(PermissionDenial(tool_name=method.split("/")[1] if "/" in method else method,
                                             tool_use_id=params.get("itemId"),
                                             tool_input={"detail": title},
                                             reason="Codex approval request declined"))

    def failed(self, error):
        self.error_kind = error_kind(error) or self.error_kind
        self.failure = ("Provider unavailable" if self.error_kind == "serverOverloaded"
                        else "Codex turn failed")

    @property
    def failure_description(self):
        return f"{self.error_kind}: {self.failure}" if self.error_kind else self.failure

    def complete_text(self, key, text):
        """Use canonical completion text while preserving any steer boundaries."""
        indices = [i for i, (k, _) in enumerate(self.chunks) if k == key]
        streamed = "".join(self.chunks[i][1] for i in indices)
        if text.startswith(streamed):
            if len(text) > len(streamed):
                self.chunks.append((key, text[len(streamed):]))
            return
        # A correction can replace several chunks. Preserve slots already
        # counted in text_start and logged, even if the answer got shorter.
        offset = 0
        for i in indices:
            end = len(text) if i == indices[-1] else offset + len(self.chunks[i][1])
            self.chunks[i] = key, text[offset:end]
            offset = end

    def update(self, rt, method, params):
        item = params.get("item") or {}
        kind = item.get("type")
        key = item.get("id") or params.get("itemId")
        if method == "error":
            error = params.get("error") or {}
            if params.get("willRetry"):
                self.notes.append("Codex retrying: " + (error_kind(error) or "transient error"))
            else:
                self.failed(error)
        elif method in ("warning", "configWarning", "guardianWarning"):
            label = {"warning": "Codex warning", "configWarning": "Configuration warning",
                     "guardianWarning": "Codex auto-review warning"}[method]
            message = str(params.get("message") or "").strip()
            note = f"{label}: {message}" if message else label
            if note not in self.notes:
                self.notes.append(note)
        elif method == "thread/tokenUsage/updated":
            usage = params["tokenUsage"]
            last = usage["last"]
            used, size = last.get("totalTokens"), usage.get("modelContextWindow")
            # Totals include prior turns. Difference successive snapshots,
            # falling back to last for the first update on a cold thread.
            total = usage.get("total") or {}
            for name in ("inputTokens", "cachedInputTokens", "outputTokens", "reasoningOutputTokens"):
                delta = total.get(name, 0) - rt.total.get(name, 0)
                value = delta if name in rt.total and delta >= 0 else last.get(name, 0)
                self.usage[name] = self.usage.get(name, 0) + value
            rt.total = total
            if isinstance(used, int) and isinstance(size, int) and 0 <= used <= size and size:
                self.context = (used, size)
                limit = activity.compaction_point(size, "codex", rt.config.thread.get("model_auto_compact_token_limit"))
                rt.writer.note_reported_window(size, model=rt.config.options["model"],
                                               model_key=f"{rt.spec.model}|{rt.spec.context_window}",
                                               source="appserver", auto_compact_token_limit=limit)
                rt.writer.note_context(used, size, source="appserver", window_source="reported",
                                       auto_compact_token_limit=limit, session_id=rt.spec.session_id)
        elif method == "item/agentMessage/delta" and key:
            if self.chunks and key != self.chunks[-1][0]:
                self.flush_text(rt)
            self.chunks.append((key, params["delta"]))
        elif method == "item/commandExecution/outputDelta" and key in self.tools:
            self.tools[key][1].append(params["delta"])
        elif method == "item/autoApprovalReview/completed":
            review = params.get("review") or {}
            decision = review.get("status", "unknown")
            risk = review.get("riskLevel")
            rationale = str(review.get("rationale") or "")[:200]
            self.reviews.append(decision + (f" (risk {risk})" if risk else "")
                                + (f" — {rationale}" if rationale else ""))
            rt.log(f"[auto review] {decision}")
            if decision == "denied":
                self.denied(rt, "guardian-review", dict(itemId=params.get("targetItemId"), reason=rationale))
        elif method in ("item/started", "item/completed"):
            if kind == "userMessage":
                if item.get("clientId"):
                    self.confirmed.add(item["clientId"])
            elif kind in ("agentMessage", "plan"):
                if method == "item/completed" and key and isinstance(item.get("text"), str):
                    self.complete_text(key, item["text"])
                    self.flush_text(rt)
            elif kind == "contextCompaction":
                if method == "item/completed":
                    self.compacted = True
                    if self.kind == "send":
                        rt.writer.note_compaction("auto", self.context[0] if self.context else None,
                                                  session_id=rt.spec.session_id)
                        self.context = None
            elif kind == "reasoning":
                if method == "item/completed" and item.get("summary"):
                    self.event(rt, {"type": "item.completed", "item": item})
            else:
                self.flush_text(rt)
                self.tool(rt, method, item)

    def tool(self, rt, method, item, *, late=False):
        key = item.get("id")
        if not key:
            return
        tool = dict(item)
        if tool.get("error"):
            tool["error"] = error_kind(tool["error"]) or "Codex tool failed"
        tool["type"] = re.sub(r"(?<!^)([A-Z])", r"_\1", item["type"]).lower()
        if method == "item/started":
            self.tools[key] = (tool, [])
            self.event(rt, {"type": "item.started", "item": tool})
            return
        _, output = self.tools.pop(key, (None, []))
        if tool["type"] == "command_execution":
            tool["exit_code"] = item.get("exitCode")
            tool["aggregated_output"] = item.get("aggregatedOutput") or "".join(output)
            if (not tool["aggregated_output"] and item.get("status") == "failed"
                    and any(a.get("type") == "read" for a in item.get("commandActions") or [])):
                tool["diagnostic"] = f"Unclassified failed read: {item.get('command', '')[:160]}"
                self.notes.append(tool["diagnostic"])
        if late:
            if key in self.tags:
                cx.save_codex_item(rt.log_dir, self.tags[key], tool, completed=True, run_id=self.run_id)
            return
        event = {"type": "item.completed", "item": tool}
        self.event(rt, event)
        self.events.append(event)

    def verify_end(self, response, should_stop, deadline):
        error = response.get("error")
        if error or response.get("status") == "failed":
            self.failed(error or {})
        elif response.get("status") != "completed":
            self.uncertain = "Unrecognized Codex turn status"
        if self.steers:
            if not evidence.wait_for(lambda: all(mid in self.confirmed for mid in self.steers),
                                     should_stop, deadline):
                self.uncertain = "Steer insertion not confirmed by userMessage.clientId"
            if not self.text(self.text_start, last=True):
                self.uncertain = self.uncertain or "No reply after acknowledged steer"
        if self.kind != "compact" and not self.text(0, last=True) and not self.failure:
            self.uncertain = self.uncertain or "No identifiable model reply"
        if self.uncertain:
            self.failure = ((self.failure + ". ") if self.failure else "") + (
                f"app-server outcome uncertain. {self.uncertain}. Check pair_transcript before resending.")

    def finish(self, rt, response):
        usage = self.usage
        tokens = {name: usage.get(key) or 0 for name, key in (
            ("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"),
            ("cached_input_tokens", "cachedInputTokens"), ("reasoning_output_tokens", "reasoningOutputTokens"))}
        answer = self.text(0) if self.uncertain else self.text(self.text_start, last=True)
        text = {"type": "item.completed", "item": {"type": "agent_message", "text": answer}}
        self.flush_text(rt)
        done = ({"type": "turn.failed", "error": {"message": self.failure}}
                if self.failure else {"type": "turn.completed", "usage": tokens})
        self.event(rt, done)
        scope = {"type": "_log_scope", "log_path": str(rt.log_path),
                 "start_line": self.log_start, "end_line": rt.lines()}
        result = cx.CodexAdapter()._build_send_result(
            rt.spec, [scope, *self.events, text, done], "", int(bool(self.failure)), int((time.monotonic() - self.started) * 1000),
            time.time() - (time.monotonic() - self.started), model_used=rt.config.options["model"],
            permission_level=rt.level, live_context=self.context)
        if self.reviews:
            # Prefer the turn-scoped native reviews to the rollout fallback.
            result.guardian_notes = self.reviews
            result.permission_denials = [d for d in result.permission_denials if d.tool_name != "guardian-review"]
        result.permission_denials.extend(self.denials)
        result.earlier_responses = None if self.uncertain else self.earlier or None
        if self.failure:
            result.terminal_reason = "appserver_uncertain" if self.uncertain else "appserver_failed"
            if self.error_kind in ("usageLimitExceeded", "rateLimitExceeded", "sessionBudgetExceeded"):
                result.safety_kind = "usage_limit"
            elif self.error_kind == "modelNotFound":
                result.safety_kind = "model_unavailable"
            result.safety_signal = self.failure_description
        result.notes.extend(self.notes)
        if rt.quota:
            result.plan_usage = rt.quota + (f" (plan {rt.plan_label})" if rt.plan_label else "")
        elif rt.plan_label and not result.plan_usage:
            result.plan_usage = f"plan {rt.plan_label}"
        result.notes.extend(rt.config.plan.spawn_notes)
        result.compacted = self.compacted
        return result
