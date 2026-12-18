"""The Codex account's last-seen plan usage (v0.31).

Codex reports the plan's rate-limit position with every token count: the
exec rollout's ``token_count`` payload carries ``rate_limits`` (snake_case:
``used_percent``, ``window_minutes``, ``resets_at``) and the app-server
sends ``account/rateLimits/updated`` (camelCase: ``usedPercent``,
``windowDurationMins``, ``resetsAt``). The figure belongs to the whole
account, not to a pair, so one file holds the newest one seen by any pair
in any MCP process: ``~/.claude/pairs/codex_plan.json``. pair_status and
pair_list show it for Codex pairs; sends to a Codex pair warn at
``WARN_AT`` percent or above and never block.

Seen in real rollouts (2026-12-18, codex-cli 0.177): one bucket,
``limit_id: "codex"``, whose ``primary`` window is the 7-day limit
(``window_minutes: 10080``) and ``secondary`` is null; the fake app-server
sends a 5-hour primary. Every window present is kept, keyed by bucket.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import time
from typing import Any
import uuid

from filelock import FileLock, Timeout as FileLockTimeout

from claude_squared.registry import pairs_dir

logger = logging.getLogger(__name__)

WARN_AT = 85.0
FILE_NAME = "codex_plan.json"
# The app-server reports rate limits after every token-usage update, on
# its reader thread: an unchanged figure is rewritten at most this often.
REWRITE_UNCHANGED_S = 300.0
_recent: dict[str, tuple[Any, float]] = {}
# Epoch seconds accepted as a time: datetime.fromtimestamp raises (OSError
# on Windows) far outside this range, and a bad value must not break
# pair_list (0.31 review).
_EPOCH_MAX = 32_503_680_000.0  # 3000-01-01
# Short: the app-server records from its reader thread, and each holder
# keeps the lock for one small read and write.
_LOCK_TIMEOUT_S = 0.5
_REPLACE_TRIES = 5


def path() -> Path:
    return pairs_dir() / FILE_NAME


def _epoch(value: Any) -> float | None:
    """``value`` as epoch seconds when it is a plausible time, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if 0 < value < _EPOCH_MAX else None


def _windows(snapshot: dict, camel: bool) -> list[dict[str, Any]]:
    used_k, mins_k, reset_k = (("usedPercent", "windowDurationMins", "resetsAt") if camel
                               else ("used_percent", "window_minutes", "resets_at"))
    out = []
    for key in ("primary", "secondary"):
        win = snapshot.get(key)
        if not isinstance(win, dict):
            continue
        used = win.get(used_k)
        if not isinstance(used, (int, float)) or isinstance(used, bool):
            continue
        mins, reset = win.get(mins_k), win.get(reset_k)
        mins_ok = isinstance(mins, (int, float)) and not isinstance(mins, bool) and 0 < mins < 10 ** 7
        out.append({"used_percent": float(used),
                    "window_minutes": int(mins) if mins_ok else None,
                    "resets_at": _epoch(reset)})
    return out


def _parse_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def record(snapshot: Any, *, camel: bool, seen_at: float | str | None = None) -> None:
    """Store ``snapshot`` (a rollout's ``rate_limits`` or the app-server's
    ``rateLimits``) as its bucket's latest, unless a newer one is on file.
    ``seen_at``: epoch seconds or the rollout record's ISO timestamp
    (default now). Never raises: the figure is advisory."""
    try:
        if not isinstance(snapshot, dict):
            return
        windows = _windows(snapshot, camel)
        if not windows:
            return
        seen = _epoch(_parse_ts(seen_at) if isinstance(seen_at, str) else seen_at) or time.time()
        bucket = snapshot.get("limitId" if camel else "limit_id") or "codex"
        key = json.dumps(windows, sort_keys=True)
        last = _recent.get(bucket)
        if last is not None and last[0] == key and abs(seen - last[1]) < REWRITE_UNCHANGED_S:
            return
        entry = {"windows": windows, "seen_at": seen,
                 "plan_type": snapshot.get("planType" if camel else "plan_type"),
                 "reached": snapshot.get("rateLimitReachedType" if camel else "rate_limit_reached_type")}
        target = path()
        target.parent.mkdir(parents=True, exist_ok=True)
        # The read-modify-write runs under a file lock: two processes
        # recording at once would otherwise drop each other's bucket or let
        # an older figure win (0.31 review). A busy lock skips this figure;
        # the next update brings a newer one.
        try:
            with FileLock(str(target) + ".lock", timeout=_LOCK_TIMEOUT_S):
                data = load() or {}
                buckets = data.get("buckets") if isinstance(data.get("buckets"), dict) else {}
                old = buckets.get(bucket)
                if isinstance(old, dict) and (_epoch(old.get("seen_at")) or 0) > seen:
                    return
                buckets[bucket] = entry
                _replace(target, json.dumps({"buckets": buckets}))
                _recent[bucket] = (key, seen)
        except FileLockTimeout:
            logger.debug("Codex plan usage not recorded: its lock is busy")
    except Exception as exc:
        logger.debug("Codex plan usage not recorded: %s", exc)


def _replace(target: Path, text: str) -> None:
    """Write ``text`` whole (a reader never sees half a file). On Windows
    os.replace fails while a reader has the target open: retry briefly."""
    tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(_REPLACE_TRIES):
            try:
                os.replace(tmp, target)
                return
            except PermissionError:
                if attempt == _REPLACE_TRIES - 1:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def load() -> dict | None:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _span(minutes: int | None) -> str:
    if not minutes:
        return ""
    if minutes >= 1440 and minutes % 1440 == 0:
        return f"{minutes // 1440}-day"
    if minutes >= 60 and minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}min"


def _ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 90:
        return "just now"
    if seconds < 5400:
        return f"{round(seconds / 60)} min ago"
    if seconds < 2 * 86400:
        return f"{round(seconds / 3600)} h ago"
    return f"{round(seconds / 86400)} d ago"


def _clock(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%b %d %H:%M")


def _entries(now: float) -> list[tuple[str, dict, list[dict]]]:
    """(bucket, entry, windows) — the "codex" bucket first, each bucket's
    windows longest first. A window whose reset time has passed is kept
    (summary says "reset since"; warning skips it). Values read back are
    checked again: the file may come from another version."""
    data = load() or {}
    buckets = data.get("buckets") if isinstance(data.get("buckets"), dict) else {}
    out = []
    for bucket in sorted(buckets, key=lambda b: (b != "codex", b)):
        entry = buckets[bucket]
        if not isinstance(entry, dict) or _epoch(entry.get("seen_at")) is None:
            continue
        windows = [dict(w, resets_at=_epoch(w.get("resets_at"))) for w in entry.get("windows") or []
                   if isinstance(w, dict) and isinstance(w.get("used_percent"), (int, float))
                   and not isinstance(w.get("used_percent"), bool)]
        for w in windows:
            if not isinstance(w.get("window_minutes"), int) or isinstance(w.get("window_minutes"), bool):
                w["window_minutes"] = None
        # Longest window first: the weekly limit is the one that runs out.
        windows.sort(key=lambda w: -(w.get("window_minutes") or 0))
        out.append((bucket, entry, windows))
    return out


def _window_text(w: dict, now: float) -> str:
    span = _span(w.get("window_minutes"))
    text = f"{w['used_percent']:.0f}% of {span + ' ' if span else ''}limit"
    reset = w.get("resets_at")
    if isinstance(reset, (int, float)):
        text += f", reset since {_clock(reset)}" if reset <= now else f", resets {_clock(reset)}"
    return text


def summary(now: float | None = None) -> str | None:
    """"Codex plan: 90% of 7-day limit, resets Dec 22 14:14, seen 2 h ago"
    (one clause per window and bucket), or None when nothing was seen.
    Never raises: pair_list and pair_status call it."""
    try:
        return _summary(time.time() if now is None else now)
    except Exception as exc:
        logger.debug("Codex plan usage not shown: %s", exc)
        return None


def warning(now: float | None = None) -> str | None:
    """A one-line warning when a window not yet reset is at WARN_AT percent
    or above (or a limit was reached), else None. Never raises and never
    blocks a send."""
    try:
        return _warning(time.time() if now is None else now)
    except Exception as exc:
        logger.debug("Codex plan warning not shown: %s", exc)
        return None


def _summary(now: float) -> str | None:
    parts = []
    for bucket, entry, windows in _entries(now):
        if not windows:
            continue
        label = "" if bucket == "codex" else f"{bucket}: "
        text = label + "; ".join(_window_text(w, now) for w in windows)
        if entry.get("reached"):
            text += f" — LIMIT REACHED ({entry['reached']})"
        parts.append(f"{text}, seen {_ago(now - entry['seen_at'])}")
    return ("Codex plan: " + " | ".join(parts)) if parts else None


def _warning(now: float) -> str | None:
    hits = []
    for bucket, entry, windows in _entries(now):
        live = [w for w in windows if not (isinstance(w.get("resets_at"), (int, float)) and w["resets_at"] <= now)]
        high = [w for w in live if w["used_percent"] >= WARN_AT]
        if high or (entry.get("reached") and live):
            label = "" if bucket == "codex" else f"{bucket}: "
            shown = high or live[:1]
            hits.append(label + "; ".join(_window_text(w, now) for w in shown)
                        + f" (seen {_ago(now - entry['seen_at'])})")
    if not hits:
        return None
    return ("⚠ Codex plan usage is high: " + " | ".join(hits)
            + ". It applies to the whole account (every Codex pair); the send was not blocked.")
