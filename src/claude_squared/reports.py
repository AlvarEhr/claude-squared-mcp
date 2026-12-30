"""Full task replies, published before completion and refreshed by summary polls."""
from pathlib import Path
import uuid

from claude_squared import registry
from claude_squared.errors import PairError
from claude_squared.models import AsyncTaskState, SendResult


def earlier_reply_lines(r: SendResult) -> list[str]:
    """The replies a task gave before its final one (SendResult.earlier_responses),
    shown ahead of it: a follow-up that reached the pair after it had finished
    ran as its own turn, and its reply became the task's response."""
    earlier = r.earlier_responses or []
    if not earlier:
        return []
    n = len(earlier) + 1
    if earlier[0].get("same_turn"):
        out = []
        for e in earlier:
            out.extend(["Earlier in this turn, before steering", e.get("response") or "(empty)"])
        return [*out, "After steering"]

    def follow(e: dict) -> str:
        quoted = [f'"{p}"' for p in e.get("followups") or []]
        if not quoted:
            return "a follow-up"
        return ("the follow-up " if len(quoted) == 1 else "the follow-ups ") + ", ".join(quoted)

    def where(e: dict) -> str:
        a, b = e.get("log_line_start"), e.get("log_line_end")
        return f" (main.log:{a}-{b})" if a is not None and b is not None else ""

    if n == 2:
        e = earlier[0]
        return [f"⏪ This task ran 2 turns: {follow(e)} arrived after the pair had finished, so it "
                f"ran as its own turn. Its first reply{where(e)} was:",
                str(e.get("response") or "(empty)"),
                "━━━ reply to the follow-up ━━━"]
    out = [f"⏪ This task ran {n} turns: follow-ups arrived after the pair had finished, so each "
           f"ran as its own turn. Its earlier replies:"]
    for i, e in enumerate(earlier, 1):
        out += [f"── reply {i} of {n}{where(e)}, before {follow(e)} ──", str(e.get("response") or "(empty)")]
    out.append(f"━━━ reply {n} of {n}, to the last follow-up ━━━")
    return out


def write_report(state: AsyncTaskState, lead=(), tail=()) -> tuple[Path, int]:
    result = state.result
    # Antigravity: the runtime's artifact manifest, never names from agent text.
    files = [f"- {a.get('path')} ({a.get('kind')}, {a.get('bytes') or 0:,} bytes)"
             for a in getattr(result, "artifacts", None) or [] if isinstance(a, dict) and a.get("path")]
    if files:
        tail = (*tail, "", "Generated files:", *files)
    reply ="\n".join([*lead, *earlier_reply_lines(result), result.response, *tail])
    root = registry.pairs_dir() / "reports"
    target = root / state.pair_name / (state.task_id + ".md")
    if not target.resolve().is_relative_to(root.resolve()):
        raise PairError("Invalid report path in task state.")
    content = reply.encode("utf-8")
    # A manager can already have the published file open on Windows.
    # Avoid replacing it unless a continuation actually changed the text.
    try:
        if target.stat().st_size == len(content) and target.read_bytes() == content:
            return target.resolve(), len(content)
    except OSError:
        pass  # missing or temporarily unreadable, try the atomic write
    target.parent.mkdir(parents=True, exist_ok=True)
    scratch = target.with_name(target.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        scratch.write_bytes(content)
        registry._replace_retrying(scratch, target)
    finally:
        scratch.unlink(missing_ok=True)
    return target.resolve(), len(content)
