"""Long-running stream-json subprocess per pair.

Avoids the ~3s cold-start + --resume overhead on every send by keeping a single
`claude --print --input-format stream-json` process alive across turns. The first
send to a pair pays the resume cost once; subsequent sends are just stdin/stdout.

Lifecycle:
- Lazy spawn on first use
- Idle eviction after IDLE_TIMEOUT_SECONDS (default 10 minutes)
- Persistent pairs (spec.persistent=True) are exempt from eviction
- atexit graceful shutdown

Logging layout (per pair):
- ~/.claude/pairs/logs/<pair_name>/main.log     ← pair's own thinking/tool_use/text
- ~/.claude/pairs/logs/<pair_name>/subagent-N-<type>.log  ← extracted post-completion

Sub-agent extraction is one-shot at tool_result time (NOT live tail) to avoid
spawning a thread per Agent invocation.
"""

from __future__ import annotations

import atexit
import io
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol, TYPE_CHECKING

from claude_squared.cli_paths import encode_cwd_for_project as _encode_cwd_for_project
from claude_squared.errors import CLIError, CommandTimeout, ServerShuttingDown, TaskStopped
from claude_squared import activity as _activity
from claude_squared import async_tasks as _async_tasks
from claude_squared import claude_handoff, manager_messages, process_identity, settings
from claude_squared import self_update as _self_update
from claude_squared.models import SPAWN_PINNED_FIELDS, AsyncTaskState, PairSpec
from claude_squared.registry import claude_home, logs_dir
from claude_squared.process_spawn import hidden_process_kwargs
from claude_squared.registry import get_pair as _reg_get_pair, update_pair as _reg_update_pair

if TYPE_CHECKING:
    from claude_squared.adapters.claude import ClaudeAdapter


IDLE_TIMEOUT_SECONDS = 600  # 10 minutes
EVICTOR_INTERVAL_SECONDS = 60
INIT_TIMEOUT_SECONDS = 30
STEER_BACKGROUND_ACK_SECONDS = 1.0
# v0.16.0: a runtime with background work pending is never idle-evicted
# (evicting tree-kills the work, silently). Past this much log silence it is
# evicted anyway and the work recorded as lost — the completion event may
# simply have been missed.
BACKGROUND_EVICT_CEILING_SECONDS = 24 * 3600

# v0.9.8: error message prefix used when the pair runtime subprocess
# (claude.exe) exits mid-turn. Parallel to async_tasks.ORPHAN_ERROR_PREFIX
# (which fires when the OWNING MCP server dies). wait.py recognizes both
# prefixes and exits with distinct codes (4=orphan, 6=crash). The constant
# is duplicated in async_tasks.py and _wait_script.py rather than centralized
# in models.py so wait.py — which is stdlib-only by design — can stay
# self-contained. Any change must be made in all three places in sync.
CRASHED_ERROR_PREFIX = "CRASHED: "

# Windows STATUS_CONTROL_C_EXIT: a console process's exit code when its
# console is closed, the user logs off or the machine shuts down (or on
# Ctrl+C, which a pair's own hidden console never receives). 2026-12-11: a
# crash report read this code as a pair failure when it was the machine
# restarting, so it is named wherever an exit code is reported.
STATUS_CONTROL_C_EXIT = 0xC000013A


def describe_exit_code(code: int | None, unknown: str = "?") -> str:
    """``exit code N`` for a runtime's exit, naming 0xC000013A (unsigned, as
    Popen reports it on Windows, or the signed DWORD -1073741510) as a
    console close, logoff or shutdown event. ``unknown`` stands in for None."""
    if code is None:
        return f"exit code {unknown}"
    if code in (STATUS_CONTROL_C_EXIT, STATUS_CONTROL_C_EXIT - (1 << 32)):
        return "exit code 0xC000013A (console close, logoff or shutdown event)"
    return f"exit code {code}"

# Which session-JSONL rows a foreign turn writes. A pair's own CLI appends
# bookkeeping rows between turns while background sub-agents run: ``tools-used``
# (CLI 2.1.322) and, from 2.1.332, ``data-flow-records`` after each sub-agent API
# response, plus ``derived-from`` and ``data-flow-incomplete``. v0.23.1 absorbed
# only a fixed list of bookkeeping types, so 2.1.332's new ones respawned the
# runtime and killed the sub-agents again (three pairs, 2026-11-27/28).
# v0.23.4 tells them apart by structure instead: a turn always writes
# conversation rows, and those carry the history chain (``uuid`` /
# ``parentUuid``) or a ``message``. None of the bookkeeping types has any of
# these fields.
#
# ``last-prompt`` is bookkeeping too (v0.25.1). CLI 2.1.339 re-appends a block
# of session-detail rows while a pair is idle with background work out:
# ``last-prompt``, ``mode``, ``session-owner``, ``atis-latch`` and
# ``api-request-route``, interleaved with ``data-flow-records``, ``tools-used``,
# ``derived-from`` and ``data-flow-incomplete``. Counting ``last-prompt`` (and
# its ``leafUuid``) as a turn respawned three pairs over their background work
# on 2026-12-10. The old premise, that it is also a rewind checkpoint
# (``rewound: true``), was false: none of 118,788 ``last-prompt`` rows in the
# local transcripts (2026-12-11) has a ``rewound`` key. Their shapes are
# {lastPrompt, leafUuid, sessionId, type}, {lastPrompt, sessionId, type} and
# {leafUuid, sessionId, type}, and ``leafUuid`` need not point at the latest
# message. Among rows written today it was the only type carrying
# ``leafUuid`` without ``uuid`` / ``parentUuid`` / ``message`` (400 recent
# transcripts), so ``leafUuid`` no longer counts as a chain field.
# ``summary`` (an old title row, also a bare ``leafUuid``) stays a turn type by
# its type; no local transcript has one any more (2026-12-11). What this gives
# up: an external rewind with no follow-up message is not detected.
# pair_rewind evicts its own runtime, and one run by another process rewrites
# the file, which the size watermark sees as a shrink (foreign).
_JSONL_CONVERSATION_FIELDS = ("uuid", "parentUuid", "message")
# Rows a turn writes WITHOUT those fields (2.1.332): never absorbed.
# ``queue-operation`` is NOT (v0.23.5): 2.1.332 routes a sub-agent's
# background-task notification through the parent's queue between turns
# (``enqueue`` then ``remove``, no user row), and counting it as a turn
# respawned a pair over its sub-agents (2026-12-03). A turn always writes a
# ``user`` row.
JSONL_TURN_TYPES = frozenset({
    "user", "assistant", "system", "attachment", "summary",
    "file-history-snapshot", "file-history-delta",
    "api-request", "api-request-blob", "api-request-shape",
})


def is_bookkeeping_row(row: object) -> bool:
    """True for a session-JSONL row that is not part of a turn (see above)."""
    if not isinstance(row, dict):
        return False
    kind = row.get("type")
    if not isinstance(kind, str) or not kind or kind in JSONL_TURN_TYPES:
        return False
    return not any(field in row for field in _JSONL_CONVERSATION_FIELDS)


# Rows only a turn writes, never the pair's own CLI between turns: a
# top-level message (not ``queue-operation`` or ``last-prompt``: see above).
_JSONL_CONVERSATION_TYPES = frozenset({
    "user", "assistant", "system", "attachment", "summary",
})


def is_conversation_row(row: object) -> bool:
    """v0.23.4: a row that proves a turn was written: a message type or a
    history-chain field (``uuid`` / ``parentUuid`` / ``message``; a bare
    ``leafUuid`` is not one, see above). Sub-agent rows never reach the
    parent file."""
    if not isinstance(row, dict):
        return True
    return (row.get("type") in _JSONL_CONVERSATION_TYPES
            or any(field in row for field in _JSONL_CONVERSATION_FIELDS))


# Larger appends are not inspected (treated as foreign). Bookkeeping rows are
# a few hundred bytes each, but background sub-agents write one per API
# response (CLI 2.1.332), so hours of them between two sends add up.
_BOOKKEEPING_SCAN_LIMIT = 8 * 1024 * 1024

# Self-woken turn causes from the session file (2026-12-11, transcripts of
# CLI 2.1.33x): a turn the CLI starts for a background completion begins with
# a top-level ``user`` row, ``origin.kind == "task-notification"``, whose
# string content is a ``<task-notification>`` block naming ``<task-id>`` and
# ``<status>``. Several can start one turn (each dequeued notification writes
# its own row; a peer message's row may sit beside them). A completion folded
# into a RUNNING turn is written differently, as an ``attachment`` row
# (``queued_command``, ``commandMode == "task-notification"``) between that
# turn's tool rounds, so it is never read as a cause. The rows land after
# the previous turn's result, and a completion that arrives while a turn is
# finishing is still dequeued as the NEXT turn's row: the reader sees it
# with a turn open and leaves woken_by empty, so the turn's close reads it
# from here (PairRuntime._complete_woken_by).
_FINISHED_LINKS_MAX = 256
_TASK_ID_RE = re.compile(r"<task-id>\s*([^<\s]+)\s*</task-id>")
_TASK_STATUS_RE = re.compile(r"<status>\s*([^<]*?)\s*</status>")


def woken_turn_notifications(path: Path, start: int,
                             limit: int = _BOOKKEEPING_SCAN_LIMIT) -> list[str] | None:
    """Task ids of the completion notifications that started the first turn
    written after byte ``start`` of a session JSONL: the ``task-notification``
    user rows of that turn's opening run of user rows, up to its first
    assistant row. Rows before the run (the previous turn's last assistant
    row, its folded ``attachment`` notifications) don't count, nor a
    notification whose status doesn't wake the pair (a "stopped" resume
    notice, a kill). None when the file can't be read or the part to read is
    larger than ``limit``; never raises."""
    ids: list[str] = []
    started = False
    try:
        with path.open("rb") as fh:
            fh.seek(start)
            budget = limit
            for raw in fh:
                budget -= len(raw)
                if budget < 0:
                    return None
                if not raw.endswith(b"\n"):
                    break  # a row still being written
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue  # also the tail of a row cut by ``start``
                if (not isinstance(row, dict) or row.get("isSidechain")
                        or row.get("parent_tool_use_id")):
                    continue
                kind = row.get("type")
                if kind == "assistant":
                    if started:
                        break
                    continue  # the previous turn's, written after its result
                if kind != "user":
                    continue
                content = (row.get("message") or {}).get("content")
                if isinstance(content, list):
                    if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                        continue  # inside a turn
                    content = "\n".join(str(b.get("text") or "") for b in content
                                        if isinstance(b, dict) and b.get("type") == "text")
                started = True
                origin = row.get("origin")
                if (not isinstance(origin, dict) or origin.get("kind") != "task-notification"
                        or not isinstance(content, str)):
                    continue
                status = _TASK_STATUS_RE.search(content)
                if status and status.group(1).lower() not in _activity.WAKING_STATUSES:
                    continue
                # The first <task-id> is the notification's own (it leads the
                # block). Later ones can be quoted text inside its <result>:
                # a bogus id there would leave continues_task unset and
                # cost a task-file scan.
                own = _TASK_ID_RE.search(content)
                if own and own.group(1) not in ids:
                    ids.append(own.group(1))
    except (OSError, ValueError):
        return None
    return ids


# 2026-12-06: how long a send that finds the session file changed waits for
# this runtime's reader to announce a self-woken turn before treating the
# write as foreign (PairRuntime.await_own_wake). A peer message wakes an idle
# pair with a JSONL row that lands before the turn's first stdout event.
PEER_WAKE_GRACE_S = 2.0
_PEER_WAKE_POLL_S = 0.05
# A result refused as not the send's own while the send's frame read "queued"
# is handed to the send after all once the frame is still queued and the CLI
# has emitted nothing for this long (PairRuntime._release_quiet_hold). Probe
# 2026-12-06: a queued frame starts within ~1 s of the previous result.
HELD_QUIET_RELEASE_S = 30.0
# Put on a send's result (SendResult.notes) whenever its reply may be another
# turn's: a held result released to it, or a result that consumed only its
# steer while its own message was still queued.
ATTRIBUTION_NOTE = ("This reply may belong to another turn: {reason}. This send's own message "
                    "may still run, and its reply would then arrive as a self-woken turn.")


def _claude_executable() -> str:
    env = os.environ.get("CLAUDE_PAIR_CLI_PATH")
    if env:
        return env
    found = shutil.which("claude")
    if found:
        return found
    for c in (Path.home() / ".local" / "bin" / "claude.exe",
              Path.home() / ".local" / "bin" / "claude"):
        if c.exists():
            return str(c)
    return "claude"


def _api_key_fingerprint(key: str | None) -> str | None:
    from claude_squared.adapters.claude import api_key_fingerprint
    return api_key_fingerprint(key)


def _current_key_fingerprint() -> str | None:
    from claude_squared.adapters.claude import current_key_fingerprint
    return current_key_fingerprint()


def _book_cost(name: str, cost: float, billing: str) -> None:
    from claude_squared.adapters.claude import book_cost
    book_cost(name, cost, billing)


class SteerNotDelivered(CLIError):
    """The turn ended before steer() wrote a user frame. The default
    pair_send_async may safely queue it. "Delivery uncertain" stays a
    plain CLIError: queueing after a partial write could deliver twice."""


def _runtime_cli_error(spec: PairSpec, fallback: str, stderr: str,
                       exit_code: int | None = None, cls: type[CLIError] = CLIError) -> CLIError:
    from claude_squared.adapters.claude import claude_failure_message
    message = claude_failure_message(spec, "", stderr, fallback, preserve_headline=True)
    # Keep the supervisor prefix at position zero for wait.py exit-code dispatch.
    if fallback.startswith(CRASHED_ERROR_PREFIX) and not message.startswith(CRASHED_ERROR_PREFIX):
        message = CRASHED_ERROR_PREFIX + message
    return cls(message, exit_code=exit_code)


# ---------- Event-to-text formatting (shared between main + sub-agent logs) ----------

class ToolCounter:
    """Per-log tool_use counter that assigns sequential T-N IDs and persists the mapping.

    Caller calls `next_id_for(tool_use_id, tool_name)` when a tool_use is observed →
    returns 'T-N' AND appends to `<index_path>` so pair_tool_detail can resolve the
    canonical tool_use_id later (robust against the JSONL not containing some live
    events — e.g. cancelled/failed sub-agent calls or retries).
    Caller calls `id_for(tool_use_id)` when the matching tool_result arrives →
    returns 'T-N' (look-up only; doesn't bump counter).

    Index file format (JSON dict):
        {"T-1": {"tool_use_id": "toolu_xxx", "tool_name": "Read", "ts": "10:39:01"}, ...}
    """

    def __init__(self, index_path: Path | None = None) -> None:
        self.counter = 0
        self.id_map: dict[str, int] = {}  # tool_use_id -> N
        self.index_path = index_path
        self._load_from_disk()

    def _load_from_disk(self) -> None:
        """Restore counter + id_map from the index file (no-op if no path or no file)."""
        if self.index_path is None or not self.index_path.exists():
            return
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            for k, v in data.items():
                if k.startswith("T-") and isinstance(v, dict):
                    n = int(k[2:])
                    self.counter = max(self.counter, n)
                    tu_id = v.get("tool_use_id")
                    if tu_id:
                        self.id_map[tu_id] = n
        except Exception:
            pass

    def reload(self) -> None:
        """Re-read the index from disk and reset in-memory state to match.

        Critical for cross-process correctness: when MCP subprocess A's runtime
        already wrote T-N entries while subprocess B's runtime had a stale
        in-memory counter, B must resync before assigning new T-N or it'll
        collide with A's tags. Call at the start of every send under lock.
        """
        # Reset before reload so deletions (rare but possible) propagate.
        self.counter = 0
        self.id_map = {}
        self._load_from_disk()

    def next_id_for(self, tool_use_id: str, tool_name: str = "?") -> str:
        self.counter += 1
        n = self.counter
        if tool_use_id:
            self.id_map[tool_use_id] = n
        if self.index_path is not None:
            self._persist(n, tool_use_id, tool_name)
        return f"T-{n}"

    def id_for(self, tool_use_id: str) -> str:
        n = self.id_map.get(tool_use_id)
        return f"T-{n}" if n is not None else "T-?"

    def _persist(self, n: int, tool_use_id: str, tool_name: str) -> None:
        try:
            data: dict = {}
            if self.index_path.exists():
                try:
                    data = json.loads(self.index_path.read_text(encoding="utf-8"))
                except Exception:
                    data = {}
            data[f"T-{n}"] = {
                "tool_use_id": tool_use_id,
                "tool_name": tool_name,
                "ts": datetime.now().strftime("%H:%M:%S"),
            }
            tmp = self.index_path.with_suffix(self.index_path.suffix + ".tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, self.index_path)
        except Exception:
            pass


def lookup_tool_in_index(index_path: Path, tool_id: str) -> dict | None:
    """Resolve 'T-N' (or '12') from the index file. Returns the metadata dict or None."""
    if not index_path.exists():
        return None
    n_str = tool_id[2:] if tool_id.upper().startswith("T-") else tool_id
    key = f"T-{n_str}"
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            entry = data.get(key)
            if isinstance(entry, dict):
                return entry
    except Exception:
        return None
    return None


def find_tool_use_in_jsonl(jsonl_path: Path, tool_use_id: str) -> tuple[dict | None, dict | None, bool]:
    """Walk a session JSONL looking for the tool_use with the given id and its tool_result.

    Returns (tool_use_block, tool_result_content_block, is_error).
    Either may be None if not found.
    """
    tool_use: dict | None = None
    tool_result_block: dict | None = None
    if not jsonl_path.exists():
        return None, None, False
    for raw in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            ev = json.loads(raw)
        except Exception:
            continue
        if tool_use is None and ev.get("type") == "assistant":
            msg = ev.get("message") or {}
            for block in msg.get("content") or []:
                if (isinstance(block, dict) and block.get("type") == "tool_use"
                        and block.get("id") == tool_use_id):
                    tool_use = block
                    break
        if tool_result_block is None and ev.get("type") == "user":
            msg = ev.get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if (isinstance(block, dict) and block.get("type") == "tool_result"
                            and block.get("tool_use_id") == tool_use_id):
                        tool_result_block = block
                        break
        if tool_use is not None and tool_result_block is not None:
            break
    is_err = bool(tool_result_block.get("is_error")) if tool_result_block else False
    return tool_use, tool_result_block, is_err


SEND_PREVIEW_CHARS = 300
# v0.24: a steer's line keeps far more than a send's (its only full record in
# main.log) but stays well inside the Pairs pane's 8 KiB log tail, where one
# longer line used to be the cut first line and blanked the activity list.
STEER_LOG_CHARS = 2000
# A follow-up's preview where a task's earlier reply names it
# (SendResult.earlier_responses): enough to recognise the message.
STEER_PREVIEW_CHARS = 120


def _log_preview(message: str | None, limit: int | None = None) -> str:
    """One physical main.log line of ``message`` that can never read as a
    turn's closing marker. v0.24: shared by the ``[send]`` and ``[steer]``
    lines.

    Line ranges count newlines (``TurnLogScope``), so the message's own
    newlines become " / " and every other whitespace run (Unicode line
    separators included) one space. A preview ending in ``===`` is defused —
    pair_poll slices turns on lines ending ``=== TURN … ===``. ``limit``
    caps the preview (an ellipsis marks the cut); None keeps it whole.
    """
    text = (message or "").replace("\r\n", "\n").replace("\r", "\n").replace("\n", " / ")
    preview = " ".join(text.split())
    if limit is not None and len(preview) > limit:
        preview = preview[:limit].rstrip() + "…"
    if preview.endswith("==="):
        preview = preview[:-3] + "= = ="
    return preview


def send_log_line(task_id: str | None, message: str, started: datetime | None = None) -> str:
    """v0.24: the one main.log line a delivered send writes,
    ``[HH:MM:SS] [send <task_id>] <preview>`` — the Pairs pane's activity list
    shows what was sent from it. Shared by every delivery path (warm Claude
    runtime, one-shot Claude override, Codex exec) so the format is pinned in
    one place. The stamp is always the write time. A one-shot send logs once
    its process has run (subprocess.run has no post-spawn hook), so it passes
    ``started`` and the line reads
    ``[HH:MM:SS] [send <task_id>] (one-shot, started HH:MM:SS) <preview>``.
    Until 2026-12-11 it was stamped with the spawn time instead, which put an
    earlier stamp after later lines and confused readers.
    """
    # A send with no task id (a direct adapter call outside the task runner)
    # still logs, under the same placeholder the self-woken marker uses.
    origin = f"(one-shot, started {started.strftime('%H:%M:%S')}) " if started is not None else ""
    return (f"[{datetime.now().strftime('%H:%M:%S')}] [send {task_id or 'untracked'}] "
            f"{origin}{_log_preview(message, SEND_PREVIEW_CHARS)}")


def queue_edit_log_line(task_id: str, message: str) -> str:
    """``[HH:MM:SS] [queue-edit <task_id>] <preview>``: pair_queue replaced a
    queued send's text (the preview is the new text). Not ``[send …]``: the
    Pairs pane reads that as a delivered send; the send's own ``[send]``
    line follows at delivery, with the text it delivered."""
    return (f"[{datetime.now().strftime('%H:%M:%S')}] [queue-edit {task_id}] "
            f"{_log_preview(message, SEND_PREVIEW_CHARS)}")


def queue_cancel_log_line(task_id: str) -> str:
    """``[HH:MM:SS] [queue-cancel <task_id>]``: pair_queue dropped a queued
    send before it was delivered; it never gets a ``[send]`` line."""
    return f"[{datetime.now().strftime('%H:%M:%S')}] [queue-cancel {task_id}]"


def queue_send_now_log_line(task_id: str, joined: str) -> str:
    """``[HH:MM:SS] [queue-send-now <task_id> -> <joined>]`` (v0.31):
    pair_queue sent a queued send now as a steer into the running task
    ``joined``; the steer's own line follows the usual ``[steer]`` form,
    and the queued send never gets a ``[send]`` line."""
    return f"[{datetime.now().strftime('%H:%M:%S')}] [queue-send-now {task_id} -> {joined}]"


SEND_FAILED_REASON_CHARS = 200


def _first_line(error: BaseException | str) -> str:
    """An error's first non-blank line as one capped log preview."""
    first = next((l for l in str(error).splitlines() if l.strip()), "") or type(error).__name__
    return _log_preview(first, SEND_FAILED_REASON_CHARS)


def send_failed_log_line(task_id: str | None, error: BaseException | str) -> str:
    """``[HH:MM:SS] [error] send <task_id> failed: <reason>`` — follows a
    delivered send's ``[send]`` line when its one-shot process then failed
    (2026-12-11; it used to log the send alone, as if it had worked). The
    reason is the error's first line. ``[error]`` first, not ``[send …]``:
    the Pairs pane reads a line opening ``[send <id>]`` as another send's
    preview, and ``[error]`` as an error entry."""
    return (f"[{datetime.now().strftime('%H:%M:%S')}] [error] send {task_id or 'untracked'} "
            f"failed: {_first_line(error)}")


def send_stopped_log_line(task_id: str | None, error: BaseException | str | None = None) -> str:
    """``[HH:MM:SS] [stopped] send <task_id> stopped by pair_stop…``: follows
    a delivered one-shot send's ``[send]`` line when pair_stop stopped its
    task, so the log says what the task says ("stopped"), not that it
    failed. ``error``: how the process ended, when it failed; None when it
    ran to the end (pair_stop cannot interrupt a one-shot process: it has
    no stdin channel and is never killed). Same ``[kind]``-first shape as
    ``[error]``, for the same reason (the Pairs pane reads ``[send <id>]``
    as a send)."""
    how = (f": {_first_line(error)}" if error is not None else
           " (its one-shot process had already run to the end; the reply is kept on the task)")
    return (f"[{datetime.now().strftime('%H:%M:%S')}] [stopped] send {task_id or 'untracked'} "
            f"stopped by pair_stop{how}")


# ---------- main.log dates ----------

_DATE_LINE_RE = re.compile(r"^\[\d\d:\d\d:\d\d\] === DATE \d{4}-\d\d-\d\d ===$")


def date_log_line(now: datetime | None = None) -> str:
    """``[HH:MM:SS] === DATE YYYY-MM-DD ===`` (2026-12-11). main.log stamps
    only a time, and a crash at "14:16" was once reported three weeks off.
    One opens every runtime start (each Codex exec too) and precedes the
    first line written after local midnight (day_change_line). Readers skip
    it: the Pairs pane hides "===" lines other than the self-woken banner,
    and pair_poll slices turns on ``=== TURN `` markers only."""
    now = now or datetime.now()
    return f"[{now:%H:%M:%S}] === DATE {now:%Y-%m-%d} ==="


def day_change_line(mtime: float | None, first_line: str = "") -> str | None:
    """The DATE line an append must write first, or None. Stateless so every
    writer in every process agrees without coordination: a main.log that
    exists (``mtime`` not None) and was last written on an earlier local day
    gets one; a new file gets none, nor an append (``first_line``) that
    already opens with one. Two processes racing the first append after
    midnight may each write one — harmless."""
    if mtime is None or _DATE_LINE_RE.match(first_line.split("\n", 1)[0]):
        return None
    now = datetime.now()
    if datetime.fromtimestamp(mtime).date() >= now.date():
        return None
    return date_log_line(now)


def append_main_log(path: Path, text: str) -> int:
    """Append ``text`` (one entry, possibly several physical lines) and a
    newline to a main.log, after a DATE line if the day changed since its
    last write. Returns the physical lines written, so a caller's line
    counter stays exact. The check is an fstat of the handle this append
    opens anyway — cheaper than the open, so no per-path cache (one would
    also go stale if the file were replaced). A file this open creates has
    a fresh mtime: no DATE line. Raises OSError."""
    return _append_main_log_sized(path, text)[0]


def _append_main_log_sized(path: Path, text: str) -> tuple[int, int, int]:
    """append_main_log, also returning the file's byte size before and after
    this append (one fstat each on the open handle), so a runtime can tell
    when another process appended (PairRuntime._resync_main_log_locked)."""
    with open(path, "a", encoding="utf-8") as f:
        before = os.fstat(f.fileno())
        marker = day_change_line(before.st_mtime, text)
        if marker is not None:
            text = f"{marker}\n{text}"
        f.write(text + "\n")
        f.flush()
        after = os.fstat(f.fileno()).st_size
    return text.count("\n") + 1, before.st_size, after


def _label_log_line(line: str, label: str) -> str:
    """Insert ``label`` after a main.log line's ``[HH:MM:SS]`` stamp."""
    if line.startswith("[") and line[9:11] == "] ":
        return f"{line[:11]}{label} {line[11:]}"
    return f"{label} {line}"


def format_event(ev: dict, *, label_prefix: str = "",
                 tool_counter: ToolCounter | None = None,
                 skip_tool_names: set[str] | None = None,
                 skip_user_tool_results: bool = False) -> list[str]:
    """Convert a stream-json or session-JSONL event into formatted log lines.

    `label_prefix`: optional string prepended to non-tool labels (e.g. "sub-").
    `tool_counter`: per-log counter; when provided, tool_use lines get [T-N] tags
        and matching tool_result lines reuse the same N. When None, no T-N tags.
    `skip_tool_names`: set of tool names to skip in tool_use blocks (caller will
        handle them, e.g. for Agent special-casing in main.log).
    `skip_user_tool_results`: if True, skip tool_result blocks in user events
        (caller will handle them).
    Returns a list of full log lines (each already includes timestamp).
    """
    skip_tool_names = skip_tool_names or set()
    ts = datetime.now().strftime("%H:%M:%S")
    out: list[str] = []
    t = ev.get("type")
    msg = ev.get("message") or {}
    if t == "system":
        sub = ev.get("subtype")
        if sub == "init":
            tools_n = len(ev.get("tools") or [])
            out.append(f"[{ts}] === SESSION INIT (model={ev.get('model')}, tools={tools_n}) ===")
        elif sub == "post_turn_summary":
            detail = (ev.get("status_detail") or "").strip()
            if detail:
                out.append(f"[{ts}] [{label_prefix}summary] {detail[:200]}")
        elif sub == "compact_boundary":
            meta = ev.get("compact_metadata", {})
            out.append(f"[{ts}] === COMPACTED {meta.get('pre_tokens', '?')} -> "
                       f"{meta.get('post_tokens', '?')} tokens ({meta.get('trigger', '?')}) ===")
        elif sub == "status":
            status = ev.get("status")
            if status:
                out.append(f"[{ts}] [{label_prefix}status] {status}")
    elif t == "assistant":
        for block in msg.get("content") or []:
            if not isinstance(block, dict):
                continue
            bt = block.get("type")
            if bt == "text":
                txt = (block.get("text") or "").strip()
                if txt:
                    out.append(f"[{ts}] [{label_prefix}text] {txt[:400]}")
            elif bt == "thinking":
                th = (block.get("thinking") or "").strip()
                if th:
                    out.append(f"[{ts}] [{label_prefix}thinking] {th[:300]}")
            elif bt == "tool_use":
                tool = block.get("name") or "?"
                if tool in skip_tool_names:
                    continue
                inp = block.get("input") or {}
                inp_preview = json.dumps(inp, default=str)[:120]
                if tool_counter is not None:
                    tag = tool_counter.next_id_for(block.get("id") or "", tool_name=tool)
                    out.append(f"[{ts}] [{tag}] [{label_prefix}tool_use] {tool}({inp_preview})")
                else:
                    out.append(f"[{ts}] [{label_prefix}tool_use] {tool}({inp_preview})")
    elif t == "user":
        content = msg.get("content")
        if isinstance(content, str):
            out.append(f"[{ts}] [{label_prefix}user] {content[:400]}")
        elif isinstance(content, list) and not skip_user_tool_results:
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    res = block.get("content")
                    preview = (str(res) if not isinstance(res, list)
                               else json.dumps(res, default=str))[:120]
                    is_err = block.get("is_error")
                    err_tag = " ERR" if is_err else ""
                    if tool_counter is not None:
                        tag = tool_counter.id_for(block.get("tool_use_id") or "")
                        out.append(f"[{ts}] [{tag}] [{label_prefix}tool_result{err_tag}] {preview}")
                    else:
                        out.append(f"[{ts}] [{label_prefix}tool_result{err_tag}] {preview}")
    elif t == "result":
        # One line per denied call, ahead of the TURN marker so it falls in
        # the turn's log range. The CLI reports denials only in the result
        # (sub-agents' and PreToolUse hook refusals included); the tool's own
        # "[tool_result ERR]" text differs by source (classifier, safety
        # check, hook), so this one line is what a reader (the Pairs pane)
        # can mark. The tag is the denied call's [T-N] when the tool_use
        # was logged.
        for d in ev.get("permission_denials") or []:
            if not isinstance(d, dict):
                continue
            tag = d.get("tag")
            if not tag and tool_counter is not None and d.get("tool_use_id"):
                tag = tool_counter.id_for(str(d.get("tool_use_id")))
            tag_s = f"[{tag}] " if tag and tag != "T-?" else ""
            # Input as the tool_use line shows it (same json.dumps, same cut).
            inp = json.dumps(d.get("tool_input") or {}, default=str)[:120]
            tool = " ".join(str(d.get("tool_name") or "?").split())
            reason = " ".join(str(d.get("reason") or "").split())[:160]
            out.append(f"[{ts}] {tag_s}[denied] {tool}({inp})"
                       + (f" — reason: {reason}" if reason else ""))
        sub = ev.get("subtype")
        if sub:
            dur = ev.get("duration_ms", 0)
            out.append(f"[{ts}] === TURN {sub.upper()} ({dur}ms) ===")
    return out


def extract_subagent_jsonl_to_log(
    jsonl_path: Path,
    log_path: Path,
    label_prefix: str = "",
    index_path: Path | None = None,
) -> int:
    """Parse a sub-agent's session JSONL one-shot and append to a log file.

    Each sub-agent log has its own T-N counter (separate from main.log's). The optional
    `index_path` persists the T-N → tool_use_id mapping for later pair_tool_detail lookups.
    Returns number of lines written.
    """
    if not jsonl_path.exists():
        return 0
    log_path.parent.mkdir(parents=True, exist_ok=True)
    counter = ToolCounter(index_path=index_path)
    written = 0
    with open(log_path, "a", encoding="utf-8") as out:
        for raw in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw)
            except Exception:
                continue
            for line in format_event(ev, label_prefix=label_prefix, tool_counter=counter):
                out.write(line + "\n")
                written += 1
    return written


def _wait_for_file_stable(path: Path, max_wait_s: float = 10.0, stable_s: float = 1.5,
                          poll_interval_s: float = 0.25) -> None:
    """Block until `path`'s size+mtime hasn't changed for `stable_s`, or `max_wait_s` total."""
    deadline = time.monotonic() + max_wait_s
    last_sig: tuple | None = None
    last_change_at = time.monotonic()
    while time.monotonic() < deadline:
        try:
            st = path.stat()
            sig = (st.st_size, int(st.st_mtime * 1000))
        except OSError:
            sig = None
        now = time.monotonic()
        if sig != last_sig:
            last_sig = sig
            last_change_at = now
        elif now - last_change_at >= stable_s:
            return
        time.sleep(poll_interval_s)


def find_subagent_jsonls_after(
    parent_cwd: str | None,
    parent_session_id: str,
    after_ts: float,
    seen: set[str],
) -> list[Path]:
    """Find sub-agent JSONL files for the parent session that appeared/grew after a timestamp.

    Looks in `~/.claude/projects/<encoded-cwd>/<parent_session_id>/subagents/`.
    Returns sorted list of paths, excluding any names already in `seen`.
    """
    cwd = Path(parent_cwd) if parent_cwd else Path.cwd()
    encoded = _encode_cwd_for_project(cwd)
    sub_dir = claude_home() / "projects" / encoded / parent_session_id / "subagents"
    if not sub_dir.exists():
        return []
    fresh: list[Path] = []
    for p in sub_dir.glob("agent-*.jsonl"):
        if p.name in seen:
            continue
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if mtime >= after_ts:
            fresh.append(p)
    return sorted(fresh, key=lambda p: p.stat().st_mtime)


@dataclass
class _ForegroundCall:
    started: float
    name: str
    unread: dict[str, float] = field(default_factory=dict)  # steer UUID -> due time
    timer: threading.Timer | None = None
    due: float = 0
    in_flight: bool = False

    def cancel_timer(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None


@dataclass
class _BackgroundRequest:
    gen: int
    use_id: str
    call: _ForegroundCall
    label: str
    timeout: threading.Timer


class TurnLogScope:
    """Tracks which lines in main.log a single turn produced + the sub-agent logs it created."""

    def __init__(self, main_log_path: Path, start_line: int):
        self.main_log_path = main_log_path
        self.started_at = datetime.utcnow()
        self.start_line = start_line
        self.end_line = start_line
        self.subagent_logs: list[str] = []  # paths to sub-agent log files this turn produced
        # v0.12.0: background launches observed in this turn ("agent" / "bash" /
        # "workflow") — the turn may end before they finish (placeholder reply).
        self.background_launches: list[str] = []
        # The CLI task ids of the pair's own background launches in this turn
        # (task_started), persisted on its task record so a later wake can be
        # linked back to it from disk (async_tasks.resolve_launches).
        self.background_launch_ids: list[str] = []
        # Self-woken scopes only: the task this turn continues (its record's
        # continues_task), so launches made in it map to the chain's root.
        self.root_task_id: str | None = None
        # Self-woken scopes only: the launches the reader saw wake it, with
        # their resolved links, and the session-file size at the previous
        # result, where the close looks for the rows that started this turn
        # (woken_turn_notifications).
        self.woken: list[tuple[str, tuple[str, str] | None]] = []
        self.jsonl_start: int | None = None
        # v0.12.0: reader-side snapshot taken the instant this turn's result
        # event was attributed (exact end_line). send() prefers it over the
        # live fields, which a self-woken continuation may already have moved.
        self.result_snapshot: dict[str, Any] | None = None
        # v0.14.0: the async task this solicited turn executes (None for an
        # untracked send) and whether an in-band interrupt was already written
        # for it. pair_stop's direct interrupt and the worker's should_stop
        # poll both go through ``PairRuntime._claim_interrupt`` so a turn is
        # interrupted at most once, and never after its result was attributed.
        self.task_id: str | None = None
        self.interrupt_sent: bool = False
        self.input_sent = False
        # The send's hard timeout (send()'s timeout_seconds; None: no kill
        # ceiling). A default follow-up queues instead of joining a turn that
        # has one: it would run under that ceiling, and the kill takes the
        # pair's background work with it.
        self.hard_timeout_s: int | None = None
        self.pending_steers: set[str] = set()
        # A CLI turn can end before this scope does. Cancel its checks even
        # on an intermediate result. pending_steers still needs result UUIDs.
        self.foreground: dict[str, _ForegroundCall] = {}
        self.background_requests: dict[str, _BackgroundRequest] = {}
        self.stopping = False
        # Each steer's one-line preview, in write order: an earlier reply
        # names the follow-ups that ran as their own turn after it.
        self.steer_previews: dict[str, str] = {}
        # The replies of turns this send ran before its final one: a result
        # that left a follow-up pending (the CLI finished the original turn,
        # then ran the follow-up as a turn of its own). Without them the
        # task would keep only the last reply.
        self.earlier_responses: list[dict[str, Any]] = []
        self.steer_count = 0
        self.steer_cost_usd = 0.0
        self.steer_duration_ms = 0
        self.steer_denials: list[dict] = []
        self.steer_error: str | None = None
        self.steer_stop_done = threading.Event()
        self.steer_stop_outcome: str | None = None
        # v0.25 result attribution (the "millisecond race at send entry"): a
        # self-woken turn the CLI started just before it took our frame ends
        # FIRST, and its result used to be taken as this send's reply. The
        # uuid of the frame send() wrote (None for a scope no send() opened:
        # no check then), every uuid written into this turn (that one plus
        # its steers), the latest command_lifecycle state of the send's own
        # frame, and the latest result judged NOT this turn's, kept so the
        # lifecycle "completed" safety net can still hand send() a reply.
        self.payload_uuid: str | None = None
        self.own_uuids: set[str] = set()
        self.payload_state: str | None = None
        self.held_result: dict[str, Any] | None = None
        self.held_at: float | None = None  # monotonic, when held_result was set
        # A top-level init/assistant/user event arrived since the hold: a
        # turn is running ahead of our frame, so the quiet release waits for
        # its result (which re-holds) instead of firing on its silence.
        self.turn_seen_since_hold = False

    def cancel_check(self, message_id: str) -> None:
        """Caller holds _scope_lock. Other unread steers can still need this call."""
        for call in self.foreground.values():
            if call.unread.pop(message_id, None) is not None and not call.unread:
                call.cancel_timer()

    def forget_call(self, use_id: str) -> None:
        call = self.foreground.pop(use_id, None)
        if call is not None:
            call.cancel_timer()

    def clear_foreground(self) -> None:
        for call in self.foreground.values():
            call.cancel_timer()
        self.foreground.clear()
        for request in self.background_requests.values():
            request.timeout.cancel()
        # A fresh mapping also distinguishes successive CLI turns in one scope.
        self.background_requests = {}

    def begin_stop(self) -> None:
        if not self.stopping:
            self.stopping = True
            self.clear_foreground()


class WarmRuntime(Protocol):
    """What the server, the runtime registry (evictor, stop_all) and
    self-update may use on ANY warm runtime (backend seam, 2026-12-30).
    Taken from what the Claude ``PairRuntime`` and the Codex
    ``AppServerRuntime`` really share; a third backend's runtime implements
    the same and registers in ``RuntimeRegistry`` (claim_turn, under the
    map lock). Anything else on a runtime is that backend's own business:
    code outside it reaches further only behind ``isinstance(rt,
    PairRuntime)`` (Claude's handoff, self-woken turns, background ceiling).

    ``stop(reason)`` is the force stop (tree kill; the conversation resumes
    at the next send). The soft stop is not shared: Claude interrupts
    in-band (``send_interrupt``), the app-server's worker polls its task's
    ``.cancel`` file (``async_tasks.request_task_stop``)."""

    spec: PairSpec
    kind: str                 # "claude", "appserver", …: pair_runtimes, logs
    started_at: datetime | None
    last_activity: datetime
    log_dir: Path
    proc: Any                 # the child process (Popen-like), None before start

    @property
    def busy(self) -> bool: ...                  # a turn is open (or closing)
    @property
    def turn_phase(self) -> str | None: ...      # None, "open" or "closing"
    @property
    def implicit_turn_open(self) -> bool: ...    # a self-woken turn (Claude only so far)
    @property
    def background_pending(self) -> bool: ...    # background work or a pending wake
    @property
    def wake_at(self) -> datetime | None: ...
    @property
    def last_log_activity_at(self) -> datetime | None: ...
    @property
    def input_in_use(self) -> bool: ...          # its stdin is being written
    def begin_turn(self, turn: Any) -> None: ... # RuntimeRegistry.claim_turn, under the map lock
    def is_alive(self) -> bool: ...
    def pending_work(self) -> list[dict[str, Any]]: ...
    def pending_background_tasks(self) -> list[dict[str, Any]]: ...
    def active_task_ids(self) -> set[str]: ...
    def has_untracked_turn(self) -> bool: ...
    def steer(self, message: str, *, join_hard_timeout: bool = True,
              queued_ahead: Iterable[str] = ()) -> tuple[str | None, str]: ...
    def stop(self, reason: str | None = None) -> Any: ...
    def close_stdin(self) -> Any: ...            # the process to wait on, or None (self-update)


WARM_RUNTIME_MEMBERS = (
    "spec", "kind", "started_at", "last_activity", "log_dir", "proc", "busy", "turn_phase",
    "implicit_turn_open", "background_pending", "wake_at", "last_log_activity_at", "input_in_use", "begin_turn",
    "is_alive", "pending_work", "pending_background_tasks", "active_task_ids", "has_untracked_turn",
    "steer", "stop", "close_stdin")


def is_claude_runtime(rt: Any) -> bool:
    """Claude's PairRuntime (its handoff, self-woken turns and background
    ceiling apply), as opposed to another backend's WarmRuntime. By ``kind``,
    as the registry always told the app-server apart: an object without one
    counts as Claude."""
    return getattr(rt, "kind", "claude") == "claude"


class WarmRuntimeState:
    """The protocol's read-only properties over the private turn state both
    runtimes keep (``_current_scope``, ``_implicit_scope``, ``_bg_tasks``,
    ``_wake_at``, ``_last_log_activity_at``, ``_input_lock``). GIL-atomic
    attribute reads, as the evictor always did; no lock is taken."""

    @property
    def busy(self) -> bool:
        return self._current_scope is not None

    @property
    def turn_phase(self) -> str | None:
        scope = self._current_scope
        if scope is None:
            return None
        return "open" if scope.result_snapshot is None else "closing"

    @property
    def implicit_turn_open(self) -> bool:
        return self._implicit_scope is not None

    @property
    def background_pending(self) -> bool:
        return bool(self._bg_tasks or self._wake_at is not None)

    @property
    def wake_at(self) -> datetime | None:
        return self._wake_at

    @property
    def last_log_activity_at(self) -> datetime | None:
        return self._last_log_activity_at

    @property
    def input_in_use(self) -> bool:
        return self._input_lock.locked()

    def begin_turn(self, turn: Any) -> None:
        self._current_scope = turn


class PairRuntime(WarmRuntimeState):
    """A single long-running stream-json subprocess for a specific pair."""

    kind = "claude"

    def __init__(self, spec: PairSpec, adapter: "ClaudeAdapter"):
        self.spec = spec
        self.adapter = adapter
        self.proc: subprocess.Popen | None = None
        self._process_started_at: float | None = None
        self._handoff_record: dict | None = None
        self._handed_off = False
        self._server_started_at = process_identity.started_at(os.getpid())
        # v0.18.0: hash of the API key this process was spawned with (None on
        # the plan) — get_or_start respawns when the key file changes.
        self.key_fingerprint: str | None = None
        # v0.18.0: the CLI's total_cost_usd is a running total; the reader
        # keeps the last one to hand each turn its share. v0.23.3: it continues
        # the session's earlier processes, so start() seeds it from the
        # session's last cost-state row.
        self._cost_seen = 0.0
        self.last_activity: datetime = datetime.utcnow()
        self.send_lock = threading.Lock()
        # Serialize stdin frames, not whole turns. Never hold _scope_lock
        # across a pipe write: a large message must not block the reader.
        self._input_lock = threading.Lock()
        self._steer_supported = False
        self._last_steer_stop_scope: TurnLogScope | None = None
        self.started_at: datetime | None = None
        self._stdout_q: queue.Queue[str] = queue.Queue()
        self._stderr_buf: list[str] = []
        self._stderr_lock = threading.Lock()
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._init_event: dict | None = None

        # JSONL stale-mtime tracking — used to detect when ANOTHER process wrote
        # to the underlying session JSONL while this runtime was warm but idle.
        # Without this, a warm subprocess holds a stale in-memory view of the
        # session and would write a turn against memory that doesn't reflect the
        # other writer's appended turn → JSONL turn-lineage divergence.
        self._jsonl_path: Path = self._compute_jsonl_path(spec)
        self._last_seen_jsonl_mtime: float | None = None
        # Byte size at the same moment, so is_stale can read exactly what was
        # appended since and tell CLI bookkeeping from a foreign turn.
        self._last_seen_jsonl_size: int | None = None

        # Per-pair log folder layout
        self.log_dir: Path = logs_dir() / spec.name
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.main_log_path: Path = self.log_dir / "main.log"

        # Total lines written to main.log so far (for line-range tracking).
        # ``_main_log_size``: the file's byte size after this runtime's last
        # append, and ``_main_log_foreign``: an append of ours found the file
        # grown past that size. Both say another process appended (a
        # pair_queue line, a one-shot send's line from another server), so
        # the next turn's open recounts (_resync_main_log_locked).
        self._main_log_lines, self._main_log_size = self._count_lines_and_size(self.main_log_path)
        self._main_log_foreign = False
        self._main_log_lock = threading.Lock()
        # When was the last log line written? Fed to ``pair_status`` so an
        # observing agent can tell "actively working" (recent activity) vs
        # "potentially hung" (no log activity for minutes despite alive runtime).
        self._last_log_activity_at: datetime | None = None

        # Sub-agent tracking. v0.12.0: the counter resumes from the highest
        # existing subagent-N-*.log in this pair's log dir, so a respawn (idle
        # eviction, pair_update, stale-JSONL respawn) no longer restarts the
        # numbering at 1 and appends a second "#1" onto an older file.
        self._subagent_counter = 0
        try:
            for _p in self.log_dir.glob("subagent-*-*.log"):
                _n = _p.name.split("-", 2)[1]
                if _n.isdigit():
                    self._subagent_counter = max(self._subagent_counter, int(_n))
        except Exception:
            pass
        # tool_use_id -> {"n": int, "type": str, "started_ts": float, "description": str}
        self._pending_subagents: dict[str, dict] = {}
        # tool_use_id -> its error result's text, until the turn's result
        # claims it for a permission denial (v0.28; bounded at 200).
        self._error_texts: dict[str, str] = {}
        # Agent tool_use_id -> sub-agent number, kept after the launch's
        # tool_result (a background agent's arrives at once) so its streamed
        # events can be labelled in main.log.
        self._subagent_numbers: dict[str, int] = {}
        self._subagent_seen_jsonls: set[str] = set()

        # Tool-use ID counter for main.log (each tool_use gets a sequential T-N tag).
        # Persisted to <log_dir>/main.idx.json so pair_tool_detail can resolve T-N → tool_use_id
        # robustly across MCP restarts and even when the JSONL doesn't contain a live event
        # (e.g. cancelled/failed sub-agents).
        self._main_index_path = self.log_dir / "main.idx.json"
        self._main_tool_counter = ToolCounter(index_path=self._main_index_path)

        # Per-turn scope (set on send entry; updated as events arrive; consumed at result)
        self._current_scope: TurnLogScope | None = None

        # v0.11.0 "newer model available" drift check: gate the parent-JSONL read
        # to ONCE per runtime spawn (first send after a cold start), not per send.
        # The server's send runner flips this true after checking; a respawn (new
        # PairRuntime) resets it. Anti-nag dedup across spawns lives in the
        # persisted spec.last_drift_notice, not here.
        self._drift_checked: bool = False

        # v0.12.0 self-woken turns. The pair can resume ON ITS OWN after
        # background work it launched (Agent run_in_background / Bash
        # run_in_background / Workflow) completes — Claude Code's
        # notify-and-resume fires because this persistent runtime keeps stdin
        # open. Those turns have no send() behind them; the reader thread
        # tracks them as an "implicit" scope + an on-disk async task so every
        # consumer (pair_status, pair_poll, wait.py, pair_stop, orphan reaping,
        # other MCP processes) sees them unchanged.
        #
        # ``_scope_lock`` guards scope pointers, turn bookkeeping (including
        # foreground calls and pending control replies) and wake state. It is never
        # held across I/O: the reader thread takes it constantly, and stop()
        # (called from any thread) takes it too. Lock order where both are
        # needed: _scope_lock → _main_log_lock, never the reverse. Full chain
        # (v0.16.0): _PairLock → registry FileLock → _promote_lock → control
        # FileLock → _scope_lock → _main_log_lock; RuntimeRegistry._lock is
        # taken alone (map lookups only — runtimes are stopped outside it,
        # v0.16.0) and the activity writer's lock is a leaf under any of them.
        self._scope_lock = threading.Lock()
        # v0.14.0: serializes the reader opening a self-woken turn against
        # send() promoting a queued task and opening its solicited scope
        # (check-then-set across task-file I/O). In-process on purpose — the
        # reader must never wait on the cross-process control FileLock (see
        # _open_implicit_turn). Order: _promote_lock → control FileLock (send
        # thread only, inside mark_task_executing) → _scope_lock.
        self._promote_lock = threading.Lock()
        self._implicit_scope: TurnLogScope | None = None
        self._implicit_task: AsyncTaskState | None = None
        self._implicit_done = threading.Event()
        # set == no self-woken turn in progress (v0.16.0: nor a wake-up about
        # to start one — see _wake_at)
        self._implicit_done.set()
        # Completed self-woken turns are NOT kept here — they're parked on the
        # spec (PairSpec.self_woken_pending) via _record_self_woken, because the
        # next send respawns this runtime (see is_stale) and the records must
        # survive that, and because another MCP process should see them too.
        # Bumped by the reader on EVERY result event (solicited or not) — the
        # ack signal send_interrupt waits for. Log growth alone is ambiguous
        # during a self-woken turn, which produces log lines continuously.
        self._result_seq: int = 0
        # v0.12.1: background tasks the CLI has told us about and not yet
        # reported finished (task_started → task_notification/task_updated).
        # task_id → {kind, description, started_at}. Lets pair_status say
        # "idle, but N background tasks may still be running" and lets a
        # by-name pair_poll wait for the wake-up. Guarded by _scope_lock.
        self._bg_tasks: dict[str, dict[str, Any]] = {}
        # v0.16.0: every task id this runtime saw start (background or not).
        # Foreground Bash and blocking Agent calls emit task_started too, with
        # is_backgrounded=false (verified CLI 2.1.280) — they never count as
        # pending background. A notification for a task NOT in here was
        # started by a previous runtime (see _is_stale_resume_result).
        self._known_tasks: dict[str, tuple[str, str]] = {}  # task_id -> (kind, description)
        # v0.23.2: task_id -> its tool_use_id (an Agent task's maps to the
        # sub-agent number) and the "[sub-agent #N]" label its lines carry.
        self._task_tool_use_ids: dict[str, str] = {}
        self._task_labels: dict[str, str] = {}
        # v0.23.5: tasks a sub-agent started (its background commands). They
        # stay tracked as pending background (a respawn kills them, and a
        # background agent "completes" while it waits on one: "has not
        # reported yet"), but their end never wakes the pair: the CLI tells the
        # sub-agent, and a wake noted for it never came, so sends waited out
        # the wake bound (2026-12-03).
        self._subagent_tasks: set[str] = set()
        # Self-woken turn links. launch task id -> (the task whose turn
        # launched it, the root of its chain): the open send's task (root =
        # itself), or the open self-woken task (root = its continues_task, or
        # itself when its own wake had no known cause). Filled at task_started
        # (or a move to the background) with a turn open, dropped when the
        # task ends. Guarded by _scope_lock.
        self._launch_links: dict[str, tuple[str, str]] = {}
        # (launch id, its link or None) for each waking completion that
        # announced or joined the pending wake with no turn open; the
        # self-woken turn that opens next takes them as its woken_by. Emptied
        # with the wake: a turn opening, any result, a solicited turn
        # opening, a wake cleared or lost, and a new wake sign after the old
        # one went stale (_note_wake). A completion folded into an open turn
        # never lands here: it wakes nothing. Guarded by _scope_lock.
        self._wake_launches: list[tuple[str, tuple[str, str] | None]] = []
        # Links of launches that ended (newest _FINISHED_LINKS_MAX), kept for
        # a turn whose close finds their notification in the session file: a
        # completion that arrived with a turn open can still start the next
        # turn (woken_turn_notifications). Guarded by _scope_lock.
        self._finished_links: dict[str, tuple[str, str]] = {}
        # Reader thread only: the session-file size when it handled the
        # latest result (the turn boundary a self-woken scope starts from).
        self._result_jsonl_size: int | None = None
        # v0.23.4: one entry per "stopped" resume notice, in order. The CLI
        # answers EACH with its own empty result (two killed agents gave two
        # on 2026-11-28); a single slot absorbed the first and the send took
        # the second as its reply.
        self._stale_notices: list[str] = []
        self._assistant_since_result = False
        # Monotonic time of the reader's latest stdout line, whatever it was:
        # the quiet clock for a refused result (_release_quiet_hold).
        self._last_event_at = 0.0
        # v0.16.0: monotonic time of the latest sign that a self-woken turn is
        # starting with no scope open yet — a background completion, or a
        # system:init after this runtime's first result (CLI 2.1.280 emits
        # one ahead of every queued turn; the first assistant event can be
        # tens of seconds later at xhigh). A send promoted in that gap had
        # its scope open first, and the continuation's result was taken as
        # its reply (anvil review, 2026-09-25) — so send() waits for it like
        # an open self-woken turn. Bounded by activity.WAKE_PENDING_SECONDS
        # since the latest sign for WAITING only: past that a send proceeds,
        # but the wake stays pending — protected, and "unknown" in the view —
        # until evidence resolves it (a turn opens or ends, the runtime dies,
        # it is cleared): a timeout limits waiting, it doesn't establish that
        # work ended (anvil re-review, 2026-09-25). Guarded by _scope_lock.
        self._wake_at: float | None = None
        # This runtime OBJECT's identity in the pair's process-wide activity
        # writer, which a replacement runtime shares: background and wakes
        # are tagged with it, and cleanup only ever touches its own — a late
        # reader-EOF cleanup of a stopped runtime once reported its
        # replacement's background as lost (anvil re-review, 2026-09-25).
        self._gen = uuid.uuid4().hex[:12]
        # Bumped by start() and stop(): a reader thread serves only the
        # generation it was started for. A retired reader (stop()) drains its
        # pipe and acts on nothing — no late turn, wake or loss.
        self._reader_gen = 0
        # v0.16.0 activity file (pair_status / pair_poll / wait.py read it from
        # any process). Mutators touch memory only — safe on this reader thread.
        self._activity = _activity.writer(spec.name, "claude")
        self._model_key = f"{spec.model}|{spec.context_window}"
        _rw = _activity.reported_window(spec.name, self._model_key)
        self._reported_window: int | None = int(_rw["tokens"]) if _rw else None
        self._last_turn_summary: dict[str, Any] | None = None
        # interim_triage setting, cached HERE (tool thread) and refreshed at
        # each send: the reader thread must never read settings from disk.
        from claude_squared import triage as _triage
        self._triage_mode = _triage.current_mode()
        # Filled by stop(): the background work it killed (callers report it).
        self.last_lost_background: list[dict[str, Any]] = []

    def pending_background_tasks(self) -> list[dict[str, Any]]:
        """Background tasks started and not yet reported finished (v0.12.1)."""
        with self._scope_lock:
            return [dict(v, task_id=k) for k, v in self._bg_tasks.items()]

    def pending_work(self) -> list[dict[str, Any]]:
        """What killing this runtime or rewriting its JSONL would destroy
        (v0.16.0): pending background tasks, an open self-woken turn, or a
        wake-up about to start one. A completion removes the last background
        entry BEFORE the turn opens, so background alone let pair_clear &
        co. through in that gap (anvil review, 2026-09-25)."""
        with self._scope_lock:
            items = [dict(v, task_id=k) for k, v in self._bg_tasks.items()]
            for item in items:
                if item.get("stale"):
                    item["description"] = (f"{item.get('description') or ''} — stale: no "
                                           f"completion event for 24 h").lstrip(" —")
            if self._implicit_scope is not None:
                task = self._implicit_task
                items.append({"kind": "self-woken turn",
                              "task_id": task.task_id if task is not None else None,
                              "description": "the pair is working on its own"})
            elif self._wake_at is not None:
                items.append({"kind": "wake-up", "task_id": None, "description": (
                    "background finished; the pair is about to resume" if self._wake_live_locked()
                    else f"announced {time.monotonic() - self._wake_at:.0f}s ago and not started "
                         f"yet — unconfirmed; the pair may still resume")})
        return items

    def live_background_work(self) -> list[str]:
        """v0.23.4: background work a respawn would kill: background tasks out
        (not 24 h-stale) or a wake-up within its bound. The adapter keeps the
        runtime over a stale check only while this is non-empty AND the
        append holds no conversation row (appended_conversation). Short
        descriptions, for main.log."""
        with self._scope_lock:
            out = [f"{v.get('kind') or 'task'} {k[:12]}" for k, v in self._bg_tasks.items()
                   if not v.get("stale")]
            if self._implicit_scope is None and self._wake_live_locked():
                out.append("wake-up")
        return out

    def note_kept_on_stale(self, work: list[str]) -> None:
        """Log that a stale check was overruled to keep background work alive."""
        ts = datetime.now().strftime("%H:%M:%S")
        self._append_main_log_line(
            f"[{ts}] === SESSION FILE CHANGED WHILE BACKGROUND WORK RUNS ({', '.join(work)}): "
            f"rows of a type this check doesn't know, but no conversation rows, so no other "
            f"turn was written; runtime kept, since a restart would kill that work ===")

    def _wake_live_locked(self) -> bool:
        """Caller holds _scope_lock. A wake within its waiting bound: sends
        wait for it. Past the bound it is still pending (``_wake_at`` stays
        set: pending_work, the evictor) — only waiting stops."""
        return (self._wake_at is not None
                and time.monotonic() - self._wake_at < _activity.WAKE_PENDING_SECONDS)

    def _no_turn_locked(self) -> bool:
        """Caller holds _scope_lock. No turn in progress: no self-woken scope,
        and no solicited one — or only one whose result is already in (send()
        clears it a moment later; a completion or init landing in between
        still announces a wake)."""
        scope = self._current_scope
        return self._implicit_scope is None and (scope is None or scope.result_snapshot is not None)

    def _note_wake(self, launch: tuple[str, tuple[str, str] | None] | None = None) -> bool:
        """Reader thread: a self-woken turn is starting with no turn open.
        False (and nothing recorded) while one is. ``launch``: the completed
        background launch (id, link) that announced it, kept for the turn's
        woken_by."""
        with self._scope_lock:
            if not self._no_turn_locked():
                return False
            if not self._wake_live_locked():
                # A fresh wake: what an earlier, expired one collected is not
                # this turn's cause (a peer message an hour later).
                self._wake_launches.clear()
            if launch is not None and all(launch[0] != lid for lid, _ in self._wake_launches):
                self._wake_launches.append(launch)
            self._wake_at = time.monotonic()
            self._implicit_done.clear()
        return True

    def _turn_opened(self, task_id: str | None, kind: str) -> None:
        if self.proc is not None and self._process_started_at is not None:
            record = {"version": 1, "pair": self.spec.name, "runtime_pid": self.proc.pid,
                      "runtime_started_at": self._process_started_at, "server_pid": os.getpid(),
                      "server_started_at": self._server_started_at,
                      "session_id": self.spec.session_id, "cwd": self.spec.cwd or str(Path.cwd()),
                      "model": self.spec.model, "task_id": task_id,
                      "turn_started_at": datetime.utcnow().isoformat(), "kind": kind}
            self._handoff_record = record
            receipt = claude_handoff.publish(record)
            if kind == "send":
                _async_tasks.note_claude_handoff(task_id, str(receipt))
            self._activity.note_handoff(str(receipt))
        self._activity.turn_opened(task_id, kind, gen=self._gen)

    def _turn_closed(self, task_id: str | None, **kwargs: Any) -> dict | None:
        """Close THIS runtime's activity turn only — never "whatever is open"
        in the pair's shared writer (an untracked turn has task_id None)."""
        return self._activity.turn_closed(task_id, gen=self._gen, **kwargs)

    def _clear_wake(self) -> None:
        with self._scope_lock:
            self._wake_at = None
            self._wake_launches.clear()
            if self._implicit_scope is None:
                self._implicit_done.set()
        self._activity.clear_wake(gen=self._gen)

    @staticmethod
    def _count_existing_lines(p: Path) -> int:
        return PairRuntime._count_lines_and_size(p)[0]

    @staticmethod
    def _count_lines_and_size(p: Path) -> tuple[int, int | None]:
        """(physical lines, bytes) of a main.log from ONE read, so the pair
        agrees even while another process appends; a last line without its
        newline counts, as iterating the file would count it. (0, None)
        when it can't be read: the size is then unknown and the next turn's
        open recounts."""
        if not p.exists():
            return 0, 0
        lines = size = 0
        last = b""
        try:
            with open(p, "rb") as f:
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    lines += chunk.count(b"\n")
                    size += len(chunk)
                    last = chunk[-1:]
        except OSError:
            return 0, None
        return lines + (1 if size and last != b"\n" else 0), size

    def _resync_main_log_locked(self) -> None:
        """Caller holds ``_main_log_lock``, at a turn's open. Recount the
        line counter when another process appended to main.log since this
        runtime's last append (a pair_queue edit or cancel line written by
        another MCP server, which has no handle on this counter): without
        it every later turn's range is off by those lines. A line that lands
        while a turn of ours is already open still shifts that one turn's
        range; the next open corrects it."""
        try:
            size = self.main_log_path.stat().st_size
        except FileNotFoundError:
            size = 0
        except OSError:
            return
        if size == self._main_log_size and not self._main_log_foreign:
            return
        self._main_log_lines, self._main_log_size = self._count_lines_and_size(self.main_log_path)
        self._main_log_foreign = False

    @staticmethod
    def _compute_jsonl_path(spec: PairSpec) -> Path:
        """Mirror ClaudeAdapter's path computation so the runtime knows which
        file to mtime-check for cross-process write detection."""
        cwd = Path(spec.cwd) if spec.cwd else Path.cwd()
        encoded = _encode_cwd_for_project(cwd)
        return claude_home() / "projects" / encoded / f"{spec.session_id}.jsonl"

    def _current_jsonl_mtime(self) -> float | None:
        """Return current mtime of the session JSONL, or None if missing."""
        try:
            return self._jsonl_path.stat().st_mtime
        except OSError:
            return None

    def is_stale(self) -> bool:
        """True if the session JSONL has been written by another process since
        our last successful send. Triggers eviction + respawn so the next send
        starts from a fresh ``--resume`` that reads the up-to-date file.

        Returns False on the first send (no prior mtime to compare against) and
        when the file is missing (degenerate; let normal flow surface the issue).
        """
        # v0.12.0: a self-woken turn IN PROGRESS is writing the JSONL right now
        # — that's us, not another process. Pre-v0.12.0 this returned True
        # here, the adapter evicted, and evict's tree-kill (/T) took the pair's
        # in-flight background work with it. The adapter now waits for the turn
        # BEFORE calling this (wait_for_implicit_idle); this guard is the belt.
        #
        # The watermark IS refreshed when a self-woken turn finalizes, so the
        # warm runtime survives (a respawn would tree-kill background
        # sub-agents still running). That would swallow a coexisting MCP
        # process's write made DURING the turn — so the server makes that
        # impossible instead: another process's send waits for our on-disk
        # self-woken task before it spawns on the JSONL
        # (server._wait_for_foreign_self_woken). The sequential case this
        # check exists for (idle runtime, other process writes, we resume
        # later) is unchanged. Historian-caught, 2026-08-22.
        if self._implicit_scope is not None:
            return False
        if self._last_seen_jsonl_mtime is None:
            return False
        try:
            st = self._jsonl_path.stat()
        except OSError:
            return False
        # Use a small epsilon to tolerate filesystem mtime resolution (Windows ~10ms,
        # most Linux ~1ns, macOS HFS+ ~1s). A size change counts even inside it.
        if (st.st_mtime <= self._last_seen_jsonl_mtime + 0.001
                and self._last_seen_jsonl_size in (None, st.st_size)):
            return False
        # v0.23.1: our own CLI appends bookkeeping rows between turns while
        # background sub-agents run (``tools-used`` on 2.1.322, also
        # ``data-flow-records`` per sub-agent API response on 2.1.332).
        # Treating that as a foreign write respawned the runtime and killed
        # the very work that wrote it. A foreign turn always appends
        # conversation rows, so only an append made ENTIRELY of bookkeeping
        # rows is ours to absorb (is_bookkeeping_row; by structure since
        # v0.23.4). The adapter also never respawns while this runtime has
        # background work out (ClaudeAdapter.send).
        # Advance only to the snapshot inspected: bytes appended after this
        # stat are checked next time, never absorbed unseen (quench review).
        if self._appended_only_bookkeeping(st.st_size):
            self._last_seen_jsonl_mtime, self._last_seen_jsonl_size = st.st_mtime, st.st_size
            return False
        return True

    def _mark_jsonl_seen(self) -> None:
        """Record the JSONL's current mtime and size as our own state (one
        stat call, so the two describe the same moment)."""
        try:
            st = self._jsonl_path.stat()
        except OSError:
            self._last_seen_jsonl_mtime = self._last_seen_jsonl_size = None
            return
        self._last_seen_jsonl_mtime, self._last_seen_jsonl_size = st.st_mtime, st.st_size

    def _appended_only_bookkeeping(self, end: int) -> bool:
        """True when every row in bytes [size watermark, ``end``) is a
        non-conversation CLI bookkeeping row (see is_bookkeeping_row).
        Anything unreadable, partial, shrunk or unknown counts as foreign."""
        rows = self._appended_rows(end)
        return bool(rows) and all(is_bookkeeping_row(row) for row in rows)

    def _appended_rows(self, end: int) -> list | None:
        """The rows in bytes [size watermark, ``end``), parsed; None when they
        can't all be read: no size watermark, shrunk, too large, a row still
        being written, or a line that isn't JSON."""
        start = self._last_seen_jsonl_size
        if start is None or end <= start or end - start > _BOOKKEEPING_SCAN_LIMIT:
            return None
        try:
            with open(self._jsonl_path, "rb") as f:
                f.seek(start)
                added = f.read(end - start)
        except OSError:
            return None
        if len(added) != end - start:
            return None  # shrank since the stat
        if not added.endswith(b"\n"):
            return None  # a writer is mid-row: not provably ours
        rows = []
        for ln in added.split(b"\n"):
            if not ln.strip():
                continue
            try:
                rows.append(json.loads(ln))
            except ValueError:
                return None
        return rows

    def appended_cli_wake(self) -> bool:
        """True when the rows appended since the watermark include a user row
        the CLI injected itself (claude_handoff._is_cli_injected: origin.kind
        ``peer`` or ``task-notification``, the shapes seen in real transcripts
        on 2026-12-06), the row an idle pair's self-woken turn starts with.
        Decides only WHETHER a send waits for this runtime's reader to
        announce that turn (ClaudeAdapter.send, PEER_WAKE_GRACE_S), never
        whether the runtime is kept: an unreadable or unknown shape answers
        False and the send respawns at once, as before."""
        try:
            rows = self._appended_rows(self._jsonl_path.stat().st_size)
        except OSError:
            return False
        for row in rows or ():
            if isinstance(row, dict) and row.get("type") == "user":
                message = row.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if claude_handoff._is_cli_injected(row, content):  # noqa: SLF001
                    return True
        return False

    def appended_conversation(self) -> bool:
        """v0.23.4: True when what was appended since the watermark holds a
        turn (is_conversation_row) or can't be read in full. A turn written
        by ANY other process (another MCP server, an override send's one-shot
        ``--resume`` from this same one, a manual resume) appends
        conversation rows; the pair's own CLI writes none between turns."""
        try:
            end = self._jsonl_path.stat().st_size
        except OSError:
            return True
        rows = self._appended_rows(end)
        return rows is None or any(is_conversation_row(row) for row in rows)

    # ---- lifecycle ----

    def start(self) -> None:
        # v0.18.0 (fix A): the exit handler has begun — a runtime spawned now
        # would die with this process before its message is delivered.
        refuse_if_shutting_down()
        claude_handoff.guard(self.spec.name)
        # Built first: an API pair with no usable key refuses here, before
        # anything is spawned (never a silent fall back to the plan).
        env = self.adapter._spawn_env(self.spec)  # noqa: SLF001
        self._init_event = None
        self._steer_supported = False
        self._stale_notices.clear()  # a previous process's notices are not this one's
        # v0.23.3: --resume restores the session's running cost (the last
        # cost-state row); start the per-turn step from it, or the first turn
        # after every respawn re-books the whole session (Alvar's ~4x on the API).
        from claude_squared.adapters.claude import session_cost_baseline
        try:
            self._cost_seen = session_cost_baseline(self.adapter.transcript_path(self.spec))
        except Exception:  # bookkeeping never blocks a spawn
            self._cost_seen = 0.0
        cli = _claude_executable()
        args = [cli] + self.adapter._common_create_args(self.spec)  # noqa: SLF001
        args += [
            "--print", "--verbose",
            "--resume", self.spec.session_id,
            # v0.13.0: neutral spec → native flags via the adapter (``[1m]``
            # from context_window; permission level → --permission-mode).
            "--model", self.adapter.cli_model(self.spec),
        ]
        # Skip --effort for Haiku 4.5 (no effort knob) or any spec where effort
        # was coerced to None for the model's capability.
        if self.spec.effort is not None:
            args += ["--effort", self.spec.effort]
        args += [
            "--permission-mode", self.adapter.native_permission(self.spec.permission_mode),
            "--input-format", "stream-json",
            "--output-format", "stream-json",
        ]
        # v0.17.0: the pair's raw backend_options.args end the argv.
        args += self.adapter._extra_args(self.spec)  # noqa: SLF001
        # POSIX tree-kill uses a separate session. Windows uses exact-PID
        # taskkill /F /T; a hidden console lets command children inherit it.
        popen_kwargs: dict = {
            "cwd": self.spec.cwd,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "bufsize": 0,
        }
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        popen_kwargs["env"] = env
        self.proc = subprocess.Popen(args, **hidden_process_kwargs(popen_kwargs))
        pid = getattr(self.proc, "pid", None)
        self._process_started_at = process_identity.started_at(pid) if isinstance(pid, int) and pid > 0 else None
        if isinstance(pid, int) and pid > 0 and self._process_started_at is None:
            proc, self.proc = self.proc, None
            if proc.stdin is not None:
                proc.stdin.close()
            raise CLIError("Could not record Claude runtime creation time; no message was delivered.")
        self._handed_off = False
        self.key_fingerprint = _api_key_fingerprint(env.get("ANTHROPIC_API_KEY")) \
            if self.spec.billing == "api" else None
        # (_cost_seen was seeded above, before the spawn: never reset it here.)
        self.started_at = datetime.utcnow()
        self._reader_gen += 1
        self._reader_thread = threading.Thread(target=self._stdout_reader, args=(self._reader_gen,),
                                               daemon=True)
        self._reader_thread.start()
        self._stderr_thread = threading.Thread(target=self._stderr_reader, daemon=True)
        self._stderr_thread.start()
        # Seed an init banner manually so users tailing know a fresh runtime started
        billing = ", billing=api" if self.spec.billing == "api" else ""
        # 2026-12-11: every runtime start is dated (a DATE line, and the date
        # in the banner), whatever day the file was last written.
        now = datetime.now()
        self._append_main_log_line(
            f"{date_log_line(now)}\n"
            f"[{now:%H:%M:%S}] === RUNTIME START {now:%Y-%m-%d} "
            f"(pair={self.spec.name}, model={self.spec.model}, cwd={self.spec.cwd}{billing}) ==="
        )

    def _stdout_reader(self, gen: int | None = None) -> None:
        proc = self.proc
        gen = self._reader_gen if gen is None else gen
        assert proc is not None and proc.stdout is not None
        for raw in iter(proc.stdout.readline, b""):
            if self._handed_off:
                continue  # drain only; the successor owns outcome publication now
            if self._reader_gen != gen:
                continue  # retired by stop(): drain, act on nothing
            try:
                line = raw.decode("utf-8", errors="replace")
                # v0.12.0: attribute/log FIRST, queue SECOND. Otherwise send()
                # can pull a result off the queue, return, and clear
                # _current_scope before the reader has attributed that same
                # line — manufacturing a phantom "self-woken" completion.
                # Processing first means every queued line is already
                # attributed to the scope that was open when it arrived.
                queue_ok = True
                try:
                    queue_ok = self._on_event_for_log(line) is not False
                except Exception:
                    pass
                # Only a SOLICITED turn has a consumer for the queue. Lines
                # arriving with no send() scope open belong to self-woken turns
                # (already logged + tracked above); queueing them would grow
                # memory without bound on a pair that wakes itself for hours,
                # and send() would only drain them at entry anyway.
                with self._scope_lock:
                    wanted = self._current_scope is not None
                if wanted and queue_ok:
                    self._stdout_q.put(line)
            except Exception:
                pass
        if self._reader_gen != gen:
            return  # stop() retired this reader and recorded its own losses
        try:
            self._on_reader_eof(proc)
        except Exception:
            pass

    def _on_reader_eof(self, proc: Any) -> None:
        """Reader thread, stdout closed: the claude process is gone (crash,
        kill, or its own exit after stdin EOF). v0.16.0: background work dies
        with it (M2: the CLI kills it ~5 s after EOF), so it is recorded lost
        HERE, not only when something evicts the runtime — a persistent
        runtime is never idle-evicted, and its background read "busy"
        forever (anvil review, 2026-09-25). After stop() this finds nothing
        left: stop() records its own, more specific losses before the kill."""
        if self._handed_off:
            return  # the successor owns this turn's outcome and background losses
        code: Any = None
        try:
            code = proc.wait(timeout=2)
        except Exception:
            code = None
        if self.proc is not None and self.proc is not proc:
            return  # already respawned (send() after a crash): not ours to clear
        exit_code = describe_exit_code(code)
        why = f"the pair's claude process exited ({exit_code}) — its background work died with it"
        self._abort_implicit_turn(
            f"{CRASHED_ERROR_PREFIX}pair runtime exited mid self-woken turn ({exit_code})",
            status="failed")
        self._record_lost_background(why)

    def _record_lost_background(self, why: str) -> list[dict[str, Any]]:
        """Pending background work (and a pending wake-up) is gone with the
        process: activity file, a ⏮ note for the next send, a main.log line.
        Returns the new lost records ([] when nothing was pending)."""
        with self._scope_lock:
            self._bg_tasks.clear()
            self._launch_links.clear()
            self._wake_at = None
            self._wake_launches.clear()
            if self._implicit_scope is None:
                self._implicit_done.set()
        lost = self._activity.lose_background(why, gen=self._gen)
        if lost:
            kinds = ", ".join(str(b.get("kind")) for b in lost)
            self._record_self_woken({
                "task_id": None, "status": "background_lost",
                "log_line_start": self._main_log_lines, "log_line_end": self._main_log_lines,
                "response_preview": "", "cost_usd": 0.0, "subtype": None,
                "note": f"{len(lost)} background task(s) lost ({kinds}): {why}",
            })
            try:
                now = datetime.now()  # dated: a loss is read days later
                self._append_main_log_line(
                    f"[{now:%H:%M:%S}] === BACKGROUND LOST {now:%Y-%m-%d} ({kinds}): {why} ===")
            except Exception:
                pass
        return lost

    def mark_background_stale(self, why: str) -> list[dict[str, Any]]:
        """A runtime kept alive past the 24 h ceiling (persistent): its
        background has had no completion event for a day. It stays tracked
        and protected — the work may be real and still wake the pair — but
        is flagged stale, which the view reports as "unknown" (anvil
        re-review, 2026-09-25: dropping it let foreign sends and mutations
        through). Idempotent; returns the newly flagged entries."""
        with self._scope_lock:
            for entry in self._bg_tasks.values():
                entry["stale"] = True
        return self._activity.mark_background_stale(why, gen=self._gen)

    def _stderr_reader(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        for raw in iter(self.proc.stderr.readline, b""):
            try:
                with self._stderr_lock:
                    if len(self._stderr_buf) >= 200:
                        self._stderr_buf.pop(0)
                    self._stderr_buf.append(raw.decode("utf-8", errors="replace"))
            except Exception:
                pass

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    @staticmethod
    def _control_id(kind: str) -> str:
        return f"req_{kind}_{int(time.time())}_{os.urandom(3).hex()}"

    @staticmethod
    def _write_control(proc, request_id: str, subtype: str, **fields) -> None:
        """Caller holds _input_lock. The reader must be free to drain stdout."""
        payload = json.dumps({"type": "control_request", "request_id": request_id,
                              "request": {"subtype": subtype, **fields}}) + "\n"
        proc.stdin.write(payload.encode("utf-8"))
        proc.stdin.flush()

    def send_interrupt(self, *, wait_for_result_seconds: float = 2.5) -> bool | str:
        """Send the claude CLI's in-band ``control_request: interrupt`` over stdin.

        This is the equivalent of pressing the UI stop button: the CLI cancels the
        current turn (any in-flight tool_use, e.g. a Bash sleep), emits a result
        event with ``subtype: "error_during_execution"``, AND **stays alive** for
        the next send. No process kill, no orphan children — claude.exe cleans up
        its own tool subprocesses (verified empirically with a python sleep(30)
        Bash task: the orphan disappeared the moment interrupt was acknowledged).

        Wire format (from claude-agent-sdk-python):
            {"type": "control_request", "request_id": "req_<n>_<hex>",
             "request": {"subtype": "interrupt"}}

        Returns True if the CLI emitted a ``result`` event within
        ``wait_for_result_seconds`` of the request (interrupt acknowledged).
        Returns False if no result event arrived in time — caller should escalate
        to ``stop()`` for a tree-kill.
        Returns a descriptive string if unconsumed steering input requires a
        hard stop. The caller must report it instead of claiming the pair survived.

        Must be called WHILE the runtime is alive and (typically) mid-turn.
        Caller is responsible for task selection. The short input lock keeps
        the interrupt frame separate from sends and steering messages.
        """
        if not self.is_alive() or self.proc is None or self.proc.stdin is None:
            return False
        with self._scope_lock:
            selected = self._current_scope or self._implicit_scope
            if selected is not None:
                selected.begin_stop()
        if selected is None:
            return True
        seq0 = self._result_seq
        with self._input_lock:
            proc = self.proc
            if proc is None or proc.stdin is None:
                return False
            claim = self._claim_interrupt(expected_scope=selected)
            if claim:
                try:
                    self._write_control(proc, self._control_id("int"), "interrupt")
                except (BrokenPipeError, OSError, ValueError):
                    return False
        deadline = time.monotonic() + wait_for_result_seconds
        # If the worker's should_stop poll already wrote the interrupt for
        # this turn, don't write a second one. Just wait for the ack below.
        # Wait for a RESULT event (any subtype — typically error_during_execution).
        # v0.12.0: the reader bumps ``_result_seq`` on every result, solicited
        # or self-woken, so we don't have to fight send() for the stdout queue.
        # The pre-v0.12.0 heuristic — "main.log grew by a line" — returned True
        # unconditionally during a self-woken turn (which logs continuously),
        # so pair_stop reported "interrupt acked" even when the CLI dropped it.
        while True:
            with self._scope_lock:
                snap = selected.result_snapshot
                discarding = bool((snap or {}).get("steer_abort") or selected.steer_error is not None)
            if discarding:
                # The reader publishes the decision before the worker kills.
                # A result ACK alone must never claim background work survived.
                selected.steer_stop_done.wait(max(0, deadline - time.monotonic()))
                return self._steer_stop_description(selected)
            if claim is None:
                return True  # selected turn ended while stdin was busy
            if not self.is_alive():
                # Subprocess died — interrupt may have triggered crash, not graceful
                return False
            if self._result_seq > seq0 and (not selected.steer_count or snap is not None):
                # The ack result arrived; let it settle one tick so the turn
                # marker / task finalization land before the caller reports.
                time.sleep(0.3)
                return True
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        # Timed out waiting for a result — interrupt may not have been received
        # OR the runtime is in a non-responsive state (true wedge).
        return False

    @staticmethod
    def _steer_stop_description(scope: TurnLogScope) -> str:
        return scope.steer_stop_outcome or (
            "hard stop in progress to discard unconsumed steering input; "
            "the runtime and its background work are being terminated")

    def steer_stop_report(self, task_ids: set[str]) -> str | None:
        """Selected-task outcome, including a worker that stopped before pair_stop inspected it."""
        with self._scope_lock:
            scope = self._last_steer_stop_scope
            if scope is None or scope.task_id not in task_ids:
                return None
            return self._steer_stop_description(scope)

    def _stop_for_steer(self, scope: TurnLogScope, reason: str) -> None:
        with self._scope_lock:
            self._last_steer_stop_scope = scope
        try:
            outcome = self.stop(reason=reason)
            scope.steer_stop_outcome = (
                f"hard stop: {outcome} runtime to discard unconsumed steering input; "
                f"{len(self.last_lost_background)} background task(s) lost")
        except Exception as exc:
            scope.steer_stop_outcome = f"hard stop failed while discarding steering input: {exc}"
            raise
        finally:
            scope.steer_stop_done.set()

    def close_stdin(self) -> Any:
        """v0.27 self-update: the graceful close a manual restart gives an
        idle runtime (stop_all(graceful=True) minus the handoff): EOF on stdin,
        no kill, and the CLI exits by itself. Unlike that path the reader is
        NOT told to stand down (_handed_off): nobody succeeds this process's
        bookkeeping, so the reader keeps attributing whatever the CLI still
        prints, and its EOF handling (_on_reader_eof) records nothing when
        nothing is pending. Returns the process, or None."""
        proc = self.proc
        if proc is not None and proc.stdin is not None:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass
        return proc

    def stop(self, reason: str | None = None) -> str:
        """Tear down the runtime subprocess. Tree-kills descendants so the pair's
        Bash tool subprocesses (which would otherwise orphan when claude.exe dies)
        get cleaned up too.

        This is the HARD termination path, used by RuntimeRegistry.evict and by
        ``pair_stop(force=True)``. For the soft, UI-stop-button-equivalent path
        that keeps the runtime alive, use ``send_interrupt()`` instead.

        v0.16.0: background work still pending dies with the tree and is
        recorded as lost (activity file + a ⏮ note for the next send) with
        ``reason``; ``last_lost_background`` lists it for the caller. The
        next ``--resume`` then reports each killed shell as "didn't finish
        before the previous session ended" (see _is_stale_resume_result).

        Returns a short outcome string for telemetry.
        """
        why = reason or "the pair's runtime was stopped (process tree killed)"
        # v0.16.0: retire the reader before anything else — whatever it would
        # still read belongs to the process being killed.
        with self._scope_lock:
            self._reader_gen += 1
            if self._current_scope is not None:
                self._current_scope.begin_stop()
        # v0.12.0: finalize any self-woken turn FIRST — after the tree-kill no
        # result event will ever arrive to close it, and its task would sit
        # "running" forever (owner alive → orphan reaping never touches it).
        # Before the proc check on purpose: a runtime whose proc already died
        # can still hold an open implicit scope.
        self._abort_implicit_turn(
            "runtime stopped/evicted while a self-woken turn was in progress — "
            "its background work was tree-killed with it"
        )
        with self._scope_lock:
            solicited = self._current_scope
        if solicited is not None and solicited.result_snapshot is None:
            self._turn_closed(solicited.task_id, status="stopped", preview=f"({why})")
        self.last_lost_background = self._record_lost_background(why)
        if self.proc is None:
            self._settle_retired_reader(why)
            return "no runtime"
        pid = self.proc.pid
        # Polite stdin close — gives claude.exe an EOF signal before we tree-kill.
        # In practice claude.exe won't shut down on EOF mid-turn (it's writing,
        # not reading), but this is harmless and may let it flush state.
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except Exception:
            pass
        outcome = "tree-killed"
        if os.name == "nt":
            try:
                # /F = force, /T = tree. Critical: the pair's Bash tool spawns
                # multiple wrapper shells + child commands; without /T those
                # orphan when claude.exe is TerminateProcess'd alone. Empirically
                # observed: a python time.sleep(300) survived a `Stop-Process
                # -Force` on its claude.exe parent. /T prevents this.
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True, timeout=10, check=False,
                    **hidden_process_kwargs(console=False),
                )
            except Exception:
                try:
                    self.proc.kill()
                    outcome = "fallback-kill"
                except Exception:
                    outcome = "kill-failed"
        else:
            try:
                pgid = os.getpgid(pid)
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    self.proc.kill()
                    outcome = "fallback-kill"
                except Exception:
                    outcome = "kill-failed"
        try:
            self.proc.wait(timeout=3)
        except Exception:
            pass
        self.proc = None
        self._settle_retired_reader(why)
        return outcome

    def _settle_retired_reader(self, why: str) -> None:
        """stop(), after the kill. An event that passed the reader's
        generation check just before stop() retired it can finish AFTER the
        cleanup above — opening a self-woken scope (and registering its task)
        or tracking a background entry with this generation — and the retired
        reader never runs its EOF cleanup (critic, 2026-09-25). So wait for
        it (bounded: it can be stuck behind _promote_lock) and sweep again,
        generation-scoped only."""
        reader = self._reader_thread
        if reader is not None and reader is not threading.current_thread() and reader.is_alive():
            reader.join(timeout=2.0)
        self._abort_implicit_turn(
            "runtime stopped/evicted while a self-woken turn was starting — its background "
            "work was tree-killed with it")
        late = self._record_lost_background(why)
        if late:
            self.last_lost_background = list(self.last_lost_background or []) + late

    # ---- log writing ----

    def _append_main_log_line(self, line: str, *, background_origin: tuple[
            TurnLogScope, int, dict[str, _BackgroundRequest]] | None = None) -> None:
        """Write one line to main.log and increment the line counter (thread-safe).

        Stamps BOTH timestamps:
          - ``_last_log_activity_at`` — used by ``pair_status``'s active/slow/
            likely-hung heuristic.
          - ``last_activity`` — used by the idle evictor AND ``pair_runtimes()``
            display. v0.9.8: bumping per-log-line — not just at send entry /
            result — is defense-in-depth for the mid-turn eviction fix
            (Crack 3 from the v0.9.8 design pass). The primary protection is
            ``_evict_idle``'s ``_current_scope`` skip, but if the scope is ever
            stale for any reason (a leaked turn, an unhandled exception in
            send before the try/finally cleanup), a runtime that's still
            producing log lines is observably alive and shouldn't be killed.
            Side benefit: ``pair_runtimes`` now reports an accurate "last
            activity" mid-turn instead of a stale send-entry timestamp.
        """
        with self._main_log_lock:
            if background_origin is not None:
                # Recheck at append, after any wait for the log lock. A new
                # turn takes this same lock to establish its start line.
                scope, gen, requests = background_origin
                if (scope is not self._current_scope or gen != self._reader_gen
                        or scope.background_requests is not requests or scope.result_snapshot is not None):
                    return
            try:
                # Count PHYSICAL lines: a multi-line text/thinking preview is
                # several lines on disk, and pair_poll slices by line number.
                # The count includes a DATE line the append adds after
                # midnight, so it lands inside the open turn's range.
                written, before, after = _append_main_log_sized(self.main_log_path, line)
                self._main_log_lines += written
                if before != self._main_log_size:
                    self._main_log_foreign = True  # another process appended
                self._main_log_size = after
                now = datetime.utcnow()
                self._last_log_activity_at = now
                self.last_activity = now
                if self._current_scope is not None:
                    self._current_scope.end_line = self._main_log_lines
                # v0.12.0: a self-woken turn's scope tracks its range the same way.
                if self._implicit_scope is not None:
                    self._implicit_scope.end_line = self._main_log_lines
            except Exception:
                pass

    def _track_foreground(self, ev: dict) -> None:
        """Reader, top-level events only. Time from tool_use, since the CLI's
        task_started can lag several seconds or never arrive."""
        with self._scope_lock:
            scope = self._current_scope
            if scope is None or scope.result_snapshot is not None or scope.stopping:
                return
            if ev["type"] == "result":
                scope.clear_foreground()
                return
            if scope.foreground:
                if ev["type"] == "user" and isinstance(ev.get("uuid"), str):
                    scope.cancel_check(ev["uuid"])
                if isinstance(ev.get("user_message_uuids"), list):
                    for mid in ev["user_message_uuids"]:
                        if isinstance(mid, str):
                            scope.cancel_check(mid)
            content = (ev.get("message") or {}).get("content")
            if not isinstance(content, list):
                return
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_result":
                    scope.forget_call(block.get("tool_use_id"))
                elif block.get("type") == "tool_use" and ev["type"] == "assistant":
                    use_id = block.get("id")
                    inp = block.get("input") or {}
                    if (not isinstance(use_id, str) or not use_id or not isinstance(inp, dict)
                            or inp.get("run_in_background")):
                        continue
                    name = block.get("name")
                    if not isinstance(name, str) or not re.fullmatch(r"[\w.-]{1,80}", name):
                        name = "tool"
                    scope.foreground.setdefault(use_id, _ForegroundCall(time.monotonic(), name))

    def _on_event_for_log(self, raw_line: str) -> bool | None:
        """Parse a stream-json line; write user-friendly lines to main.log; manage sub-agents.

        Returns False when the line must NOT reach send()'s queue (a stale
        resume result — see _is_stale_resume_result)."""
        line = raw_line.strip()
        if not line:
            return None
        self._last_event_at = time.monotonic()
        try:
            ev = json.loads(line)
        except Exception:
            return None

        # v0.12.0 self-woken turn tracking. Only the PAIR's OWN events count:
        # events produced inside a sub-agent stream through with
        # parent_tool_use_id set (verified CLI 2.1.224) and must NOT open a
        # turn — they arrive between turns constantly and have no result of
        # their own (→ a phantom task that never closes, forever in-flight).
        # system.init is deliberately NOT part of the predicate: a self-woken
        # continuation doesn't necessarily start with one (a real pair's log: the parent
        # kept working for 10 min after a result with no init in between).
        ev_type = ev.get("type")
        top_level = not ev.get("parent_tool_use_id")
        if ev_type == "control_response" and isinstance(ev.get("response"), dict):
            response = ev["response"]
            rid = response.get("request_id")
            if isinstance(rid, str) and rid.startswith("req_bg_"):
                self._background_outcome(rid, response)
                return False
        if top_level and ev_type in ("assistant", "user", "result"):
            self._track_foreground(ev)
        if top_level and (ev_type in ("assistant", "user")
                          or (ev_type == "system" and ev.get("subtype") == "init")):
            with self._scope_lock:
                scope = self._current_scope
                if scope is not None and scope.held_result is not None:
                    scope.turn_seen_since_hold = True
        if top_level:
            served = ((ev.get("message") or {}).get("model") if ev_type == "assistant"
                      else ev.get("model") if ev_type == "system" and ev.get("subtype") == "init" else None)
            if isinstance(served, str) and served != "<synthetic>":
                self._resolved_model = served
            if ev_type == "result" and getattr(self, "_resolved_model", None):
                ev["_resolved_model"] = self._resolved_model
        # CLI schema inspected 2026-10-29: these are the client UUIDs actually
        # consumed, including follow-ups folded in between tool rounds. Older
        # CLIs cannot safely distinguish a late steer from the original reply.
        if top_level and ev_type in ("assistant", "result") and isinstance(ev.get("user_message_uuids"), list):
            self._steer_supported = True
        if ev_type == "system" and ev.get("subtype") == "init" and top_level:
            self._init_event = ev
            # v0.16.0: CLI 2.1.280 emits an init ahead of every queued turn,
            # 20-80 ms after the completion that queued it, while the first
            # assistant event can be tens of seconds away at xhigh. With no
            # scope open that is a self-wake starting: say so, bounded —
            # except the init of the stale resume notice (armed by its
            # task_notification just before) and anything before this
            # runtime's first result (a fresh runtime has no work of its own
            # that could wake it).
            if not self._stale_notices and self._result_seq > 0 and self._note_wake():
                self._activity.expect_wake(gen=self._gen)
        elif top_level and ev_type not in ("assistant", "user", "result"):
            # Anything else the CLI says while a wake is pending (e.g.
            # system:thinking_tokens during a long think) means the turn is
            # still coming: push the deadline out — also one already past it.
            with self._scope_lock:
                waking = self._no_turn_locked() and self._wake_at is not None
                if waking:
                    self._wake_at = time.monotonic()
            if waking:
                self._activity.refresh_wake(gen=self._gen)
        if ev_type in ("assistant", "user") and top_level:
            with self._scope_lock:
                needs_open = self._current_scope is None and self._implicit_scope is None
            if needs_open:
                self._open_implicit_turn()
            if ev_type == "assistant":
                self._assistant_since_result = True
                self._note_live_context(ev)
        elif ev_type == "system" and top_level and ev.get("subtype") == "compact_boundary":
            meta = ev.get("compact_metadata") or {}
            self._activity.note_compaction(meta.get("trigger"), meta.get("pre_tokens"),
                                           meta.get("post_tokens"), session_id=self.spec.session_id)
            self._forget_manager_note()
        elif ev_type == "system" and top_level and ev.get("subtype") == "post_turn_summary":
            # v0.16.0: the CLI's own per-turn classification (status_category,
            # status_detail, needs_action) — the primary interim-triage input.
            self._last_turn_summary = {k: ev.get(k) for k in
                                       ("status_category", "status_detail", "needs_action")}
        elif ev_type == "system" and ev.get("subtype") in (
            "task_started", "task_notification", "task_updated",
        ):
            # Structured background-task lifecycle events (CLI 2.1.224). Logged
            # so main.log shows WHY a pair woke up, and tracked so pair_status
            # knows what's still out. Best-effort field reads — the shape isn't
            # contractual.
            self._log_task_lifecycle_event(ev)
        elif ev_type == "command_lifecycle":
            # Result attribution and steer delivery, no main.log line.
            self._note_command_lifecycle(ev)

        if ev_type == "result" and self._is_stale_resume_result(ev):
            ts = datetime.now().strftime("%H:%M:%S")
            # Deliberately NOT a "=== TURN ... ===" marker: pair_poll slices
            # turns on those, and this is no turn.
            self._append_main_log_line(
                f"[{ts}] === STALE RESUME NOTICE: the CLI reported background work of a "
                f"previous runtime ({self._stale_notices.pop(0)[:12]}) as unfinished; not a reply ===")
            self._assistant_since_result = False
            # Only ever a wake — a send's turn may be open right now, and
            # this result is not its end (anvil review, 2026-09-25).
            self._clear_wake()
            return False

        # v0.23.1: sub-agent events (parent_tool_use_id set) stream into
        # main.log too. Label them, or a background agent's tool calls between
        # turns read as the pair itself still working in the foreground.
        if top_level:
            log_line = self._append_main_log_line
        else:
            num = self._subagent_numbers.get(ev.get("parent_tool_use_id") or "")
            sub_label = f"[sub-agent #{num}]" if num else "[sub-agent]"

            def log_line(text: str) -> None:
                self._append_main_log_line(_label_log_line(text, sub_label))

        # Detect sub-agent SPAWN (assistant.tool_use of Agent) — special-cased for the
        # bookend label + log extraction. The T-N tag still gets assigned (so main.log
        # carries the unified ID for all tool uses including Agent).
        if ev.get("type") == "assistant":
            msg = ev.get("message") or {}
            for block in msg.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Agent":
                    tool_use_id = block.get("id") or ""
                    inp = block.get("input") or {}
                    self._subagent_counter += 1
                    n = self._subagent_counter
                    if tool_use_id:
                        self._subagent_numbers[tool_use_id] = n
                    sub_type = (inp.get("subagent_type") or "general-purpose")
                    desc = (inp.get("description") or "")[:200]
                    self._pending_subagents[tool_use_id] = {
                        "n": n,
                        "type": sub_type,
                        "started_ts": time.time(),
                        "description": desc,
                    }
                    sub_log_path = self.log_dir / f"subagent-{n}-{sub_type}.log"
                    if self._current_scope is not None:
                        self._current_scope.subagent_logs.append(str(sub_log_path))
                    ts = datetime.now().strftime("%H:%M:%S")
                    # Reserve a T-N for the Agent invocation itself (so it has the same
                    # tag in main.log as any other tool_use). Persisted to the index file.
                    tag = self._main_tool_counter.next_id_for(tool_use_id, tool_name="Agent")
                    log_line(
                        f"[{ts}] [{tag}] [-> sub-agent #{n}: {sub_type}] launching: {desc}"
                    )
                    log_line(
                        f"           live log will be written to: {sub_log_path}"
                    )

        # Detect sub-agent RETURN (user.tool_result for an Agent tool_use_id)
        if ev.get("type") == "user":
            msg = ev.get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    use_id = block.get("tool_use_id") or ""
                    if use_id in self._pending_subagents:
                        info = self._pending_subagents.pop(use_id)
                        n = info["n"]
                        sub_type = info["type"]
                        started_ts = info["started_ts"]
                        res = block.get("content")
                        preview = (str(res) if not isinstance(res, list)
                                   else json.dumps(res, default=str))[:200]
                        ts = datetime.now().strftime("%H:%M:%S")
                        tag = self._main_tool_counter.id_for(use_id)
                        log_line(
                            f"[{ts}] [{tag}] [<- sub-agent #{n} returned] {preview}"
                        )
                        self._note_background_launch(res, tag, "" if top_level else sub_label)
                        try:
                            self._extract_subagent_log(n, sub_type, started_ts)
                        except Exception as e:
                            log_line(
                                f"           (sub-agent log extraction failed: {e})"
                            )
                        continue
                    # Non-Agent tool_result: tag with T-N if we have it
                    res = block.get("content")
                    preview = (str(res) if not isinstance(res, list)
                               else json.dumps(res, default=str))[:120]
                    is_err = block.get("is_error")
                    err_tag = " ERR" if is_err else ""
                    ts = datetime.now().strftime("%H:%M:%S")
                    tag = self._main_tool_counter.id_for(use_id)
                    log_line(
                        f"[{ts}] [{tag}] [tool_result{err_tag}] {preview}"
                    )
                    if is_err and use_id:
                        # v0.28: the only place a denial's reason appears (the
                        # result's permission_denials carry none); stamped on
                        # the denial at the result. Bounded: errors that are
                        # not denials are never claimed.
                        self._error_texts[use_id] = " ".join(
                            (str(res) if not isinstance(res, list)
                             else json.dumps(res, default=str, ensure_ascii=False))[:400].split())
                        while len(self._error_texts) > 200:
                            self._error_texts.pop(next(iter(self._error_texts)))
                    self._note_background_launch(res, tag, "" if top_level else sub_label)
                return

        if ev_type == "result":
            # Stamp each denial with its [T-N] tag: the result's dicts travel
            # on to the task record (send snapshot / self-woken close), so
            # pair_poll can name the call pair_tool_detail resolves.
            for d in ev.get("permission_denials") or []:
                if not (isinstance(d, dict) and d.get("tool_use_id")):
                    continue
                use_id = str(d["tool_use_id"])
                if not d.get("tag"):
                    tag = self._main_tool_counter.id_for(use_id)
                    if tag != "T-?":
                        d["tag"] = tag
                reason = self._error_texts.pop(use_id, None)
                if reason and not d.get("reason"):
                    d["reason"] = reason
        # Default formatting for everything else (Agent tool_uses + their tool_results
        # are handled above; tell format_event to skip them so we don't double-log).
        for line_out in format_event(
            ev, tool_counter=self._main_tool_counter,
            skip_tool_names={"Agent"}, skip_user_tool_results=True,
        ):
            log_line(line_out)

        # v0.12.0: attribute the result AFTER its TURN marker has been written,
        # so a self-woken turn's recorded log range includes the marker.
        if ev_type == "result":
            return self._after_result(ev)
        return None

    def _extract_subagent_log(self, n: int, sub_type: str, started_ts: float) -> None:
        """Find the sub-agent's JSONL and schedule deferred extraction.

        Deferred (background thread, polling for write-stability) handles the race where
        the parent's tool_result event arrives before the sub-agent's JSONL is fully
        flushed to disk. We wait for the file's mtime to stop changing, then extract.
        """
        candidates = find_subagent_jsonls_after(
            self.spec.cwd, self.spec.session_id, started_ts - 1.0,
            self._subagent_seen_jsonls,
        )
        if not candidates:
            return
        jsonl = candidates[-1]
        self._subagent_seen_jsonls.add(jsonl.name)
        sub_log_path = self.log_dir / f"subagent-{n}-{sub_type}.log"

        # Write the header immediately so users tailing see the sub-agent invocation appeared
        try:
            with open(sub_log_path, "a", encoding="utf-8") as f:
                f.write(f"=== sub-agent #{n} ({sub_type}) ===\n")
                f.write(f"=== source jsonl: {jsonl} ===\n")
        except Exception:
            pass

        # Per-subagent index file: subagent-N-<type>.idx.json
        sub_idx_path = self.log_dir / f"subagent-{n}-{sub_type}.idx.json"

        # Background extraction: poll until the JSONL stabilizes, then dump
        def _bg_extract() -> None:
            try:
                _wait_for_file_stable(jsonl, max_wait_s=10.0, stable_s=1.5)
                extract_subagent_jsonl_to_log(jsonl, sub_log_path,
                                              label_prefix="sub-",
                                              index_path=sub_idx_path)
            except Exception as e:
                try:
                    with open(sub_log_path, "a", encoding="utf-8") as f:
                        f.write(f"=== extraction error: {e} ===\n")
                except Exception:
                    pass

        threading.Thread(target=_bg_extract, daemon=True,
                         name=f"subagent-extract-{self.spec.name}-{n}").start()

    # ---- v0.12.0 self-woken turns ----

    _BG_LAUNCH_MARKERS = (
        # (lowercased tool_result text marker, kind). Verbatim CLI text in
        # the first 400 chars, including background_tasks on CLI 2.1.339.
        ("async agent launched successfully", "agent"),
        ("command running in background with id", "bash"),
        ("command was manually backgrounded by user with id", "bash"),
        ("workflow launched in background", "workflow"),
    )

    def _note_background_launch(self, res: Any, tag: str, sub_label: str = "") -> None:
        """Reader thread. Record a background launch on whichever scope is
        open and say so in main.log — this is the turn that will end with a
        placeholder reply. A sub-agent's own launch (``sub_label`` set) is
        only logged, under its label: it neither outlives the agent's tracked
        task nor wakes the pair (v0.23.5)."""
        try:
            raw = res if isinstance(res, str) else json.dumps(res, default=str)
        except Exception:
            return
        head = raw[:400].lower()
        kind = next((k for marker, k in self._BG_LAUNCH_MARKERS if marker in head), None)
        if kind is None:
            return
        ts = datetime.now().strftime("%H:%M:%S")
        if sub_label:
            self._append_main_log_line(_label_log_line(
                f"[{ts}] [{tag}] [background launch: {kind}] by the sub-agent; its own work", sub_label))
            return
        with self._scope_lock:
            scope = self._current_scope or self._implicit_scope
            if scope is not None:
                scope.background_launches.append(kind)
        self._append_main_log_line(
            f"[{ts}] [{tag}] [background launch: {kind}] runs past the end of this "
            f"turn — the pair will wake itself when it completes"
        )

    _AGENT_WAITING = "has not reported yet"
    _TASK_TERMINAL_STATUSES = ("completed", "failed", "killed", "cancelled", "canceled", "stopped", "error")

    def _log_task_lifecycle_event(self, ev: dict) -> None:
        """Reader thread. One main.log line per background-task lifecycle
        event (CLI 2.1.224 ``system`` sub-events) + pending-task tracking;
        best-effort field reads."""
        ts = datetime.now().strftime("%H:%M:%S")
        full_tid = str(ev.get("task_id") or "")
        tid = (full_tid or "?")[:12]
        sub = ev.get("subtype")
        label = self._task_owner_label(ev, full_tid)
        patch = ev.get("patch") if isinstance(ev.get("patch"), dict) else {}
        use_id = ev.get("tool_use_id") or self._task_tool_use_ids.get(full_tid)
        if use_id and (ev.get("is_backgrounded") is True or patch.get("is_backgrounded") is True
                       or sub == "task_notification" or patch.get("status") in self._TASK_TERMINAL_STATUSES):
            with self._scope_lock:
                if self._current_scope is not None:
                    self._current_scope.forget_call(use_id)

        def log_line(text: str) -> None:
            self._append_main_log_line(_label_log_line(text, label) if label else text)

        if sub == "task_started":
            kind = ev.get("task_type") or ev.get("subagent_type") or "task"
            desc = str(ev.get("description") or "")[:120].replace("\n", " ")
            # v0.16.0: only BACKGROUNDED work is pending background. A missing
            # field (pre-2.1.280 CLIs) keeps the old count-everything behavior.
            backgrounded = ev.get("is_backgrounded") is not False
            if full_tid:
                self._known_tasks[full_tid] = (str(kind), desc)
                if ev.get("tool_use_id"):
                    self._task_tool_use_ids[full_tid] = str(ev.get("tool_use_id"))
                if label:
                    self._task_labels[full_tid] = label
                if ev.get("owned_by_subagent") or ev.get("parent_task_id"):
                    self._subagent_tasks.add(full_tid)
                if backgrounded:
                    self._track_background(full_tid, str(kind), desc)
                    self._note_launch(full_tid)
            fg = "" if backgrounded else " (foreground)"
            log_line(f"[{ts}] [system:task_started] {kind}{fg} {tid}: {desc}")
            return
        if sub == "task_updated":
            # Quiet bookkeeping only (no log line — these are frequent).
            if (full_tid and patch.get("is_backgrounded") is True
                    and full_tid in self._known_tasks):
                # The CLI moved a call to the background (timeout or steer).
                self._track_background(full_tid, *self._known_tasks[full_tid])
                self._note_launch(full_tid)
            end = str(patch.get("status") or "").lower()
            if (full_tid and end in self._TASK_TERMINAL_STATUSES
                    and not (end == "completed"
                             and self._known_tasks.get(full_tid, ("",))[0] == "local_agent")):
                # v0.23.5: an agent's "completed" is decided by its
                # task_notification alone, which says whether it really
                # finished or "has not reported yet" (either event may come
                # first). A kill/stop/failure untracks it here as before.
                self._untrack_background(full_tid, str(patch.get("status")))
            return
        # task_notification
        status = ev.get("status") or "?"
        if (full_tid and str(status).lower() == "completed"
                and self._AGENT_WAITING in str(ev.get("summary") or "")):
            # v0.23.5: a background agent waiting on its own background work
            # (CLI 2.1.33x: "This agent has not reported yet: it is waiting on
            # its own background work ..."). It is resumed when that ends and
            # reports later: keep it pending, no wake. Keyed on the CLI's
            # wording: if a later CLI rewords it, such an agent is untracked
            # here as before 0.23.5 (its commands stay tracked).
            if full_tid in self._known_tasks:
                self._track_background(full_tid, *self._known_tasks[full_tid])
        elif full_tid and str(status).lower() in self._TASK_TERMINAL_STATUSES:
            self._untrack_background(full_tid, str(status))
            if full_tid not in self._known_tasks and str(status).lower() == "stopped":
                # Started by a previous runtime of this session: the CLI's
                # resume report ("didn't finish before the previous session
                # ended", status "stopped" — the only shape measured). Arms
                # the stale-result guard.
                self._stale_notices.append(full_tid)
        summary = str(ev.get("summary") or "")[:160].replace("\n", " ")
        # No "the pair will now resume" claim here: this fires for blocking
        # sub-agents too. A self-woken turn announces itself with its own
        # SELF-WOKEN marker line.
        log_line(
            f"[{ts}] [system:task_notification] task {tid} {status}"
            f"{': ' + summary if summary else ''}"
        )

    def _task_owner_label(self, ev: dict, task_id: str) -> str:
        """``[sub-agent #N]`` for a task a sub-agent started, else "".
        A sub-agent's task events carry ``owned_by_subagent`` and the agent's
        own ``parent_task_id`` but no ``parent_tool_use_id`` (CLI 2.1.322);
        the agent's task_started mapped that task id to its Agent tool_use id,
        which ``_subagent_numbers`` maps to the number. A later event without
        the fields (a notification) reuses the label from its start."""
        parent = str(ev.get("parent_task_id") or "")
        if not parent and not ev.get("owned_by_subagent"):
            return self._task_labels.get(task_id, "")
        num = self._subagent_numbers.get(self._task_tool_use_ids.get(parent, ""))
        return f"[sub-agent #{num}]" if num else "[sub-agent]"

    def _note_launch(self, task_id: str) -> None:
        """Reader thread: the pair's own background task started (or moved to
        the background). Put its id on the open turn's record and map it to
        that turn's task and chain root (``_launch_links``), so the turn its
        completion wakes can name the send it continues. A sub-agent's own
        task is never a launch: its end goes to the sub-agent and wakes
        nothing (v0.23.5). No open turn, or one with no task: no mapping."""
        if task_id in self._subagent_tasks:
            return
        with self._scope_lock:
            scope = self._current_scope or self._implicit_scope
            if scope is None:
                return
            if task_id not in scope.background_launch_ids:
                scope.background_launch_ids.append(task_id)
            if scope is self._current_scope:
                launcher = root = scope.task_id
            else:
                task = self._implicit_task
                launcher = task.task_id if task is not None else None
                root = scope.root_task_id or launcher
            if launcher and root:
                self._launch_links[task_id] = (launcher, root)

    def _track_background(self, task_id: str, kind: str, desc: str) -> None:
        with self._scope_lock:
            if task_id in self._bg_tasks:
                return
            self._bg_tasks[task_id] = {
                "kind": kind, "description": desc,
                "started_at": datetime.utcnow().isoformat(),
            }
        self._activity.background_started(task_id, kind, desc, gen=self._gen)

    def _untrack_background(self, task_id: str, status: str) -> None:
        # task_updated(terminal) and task_notification both arrive for one
        # completion (same millisecond, CLI 2.1.280): report it once.
        with self._scope_lock:
            was_bg = self._bg_tasks.pop(task_id, None) is not None
            link = self._launch_links.pop(task_id, None) if was_bg else None
            if link is not None:
                self._finished_links[task_id] = link
                while len(self._finished_links) > _FINISHED_LINKS_MAX:
                    self._finished_links.pop(next(iter(self._finished_links)))
        if was_bg:
            # With no turn open the CLI queues a wake-up turn for a
            # completion or a failure (both observed). A kill/stop/cancel —
            # usually our own — is not measured to wake the pair and needs
            # no wake; if the CLI does queue a turn, its system:init still
            # announces it (critic, 2026-09-25). The activity writer applies
            # the same rule to its own wake_pending.
            # v0.23.5: a sub-agent's own task never wakes the pair.
            wakes = task_id not in self._subagent_tasks
            if wakes and str(status).lower() in _activity.WAKING_STATUSES:
                # Its id joins the pending wake's woken_by; with a turn open
                # the completion folds into that turn and the link is dropped.
                self._note_wake((task_id, link))
            self._activity.background_finished(task_id, status, gen=self._gen, wakes=wakes)

    def _is_stale_resume_result(self, ev: dict) -> bool:
        """v0.16.0: the phantom result of a resume. When a runtime ends with a
        background shell still running (tree-kill evict, stdin EOF, crash),
        the NEXT ``--resume`` emits, on its own and before reading stdin
        (0.74 s after spawn in the 2026-09-25 probe): task_notification
        "stopped" for that shell ("didn't finish before the previous session
        ended"), system:init, and a ~50 ms empty ``result`` with no
        ``terminal_reason``. send() took that result as its reply and the
        real reply then ran as a phantom "self-woken" turn. Structural test,
        ALL required, so a real reply or a real failure can't match (anvil
        review, 2026-09-25: an immediate API error before any assistant event
        must still reach send()): a "stopped" notification for a task this
        runtime never saw start, no top-level assistant event since, no
        terminal_reason (real turns report "completed", "aborted_tools",
        ...), and exactly the measured shape — subtype success, not
        is_error, empty result text, under 2 s (measured: 52 ms)."""
        if not self._stale_notices or self._assistant_since_result:
            return False
        if ev.get("terminal_reason") or ev.get("is_error") or ev.get("subtype") != "success":
            return False
        if str(ev.get("result") or "").strip():
            return False
        dur = ev.get("duration_ms")
        return isinstance(dur, (int, float)) and dur < 2000

    def _note_live_context(self, ev: dict) -> None:
        """Reader thread: live context fill from a TOP-LEVEL assistant event —
        input + cache_read + cache_creation, the same number
        ``_read_last_turn_context_fill`` computes after the turn (verified
        equal, CLI 2.1.280). Sub-agent events carry their own, smaller
        contexts; the caller skips them."""
        usage = (ev.get("message") or {}).get("usage")
        if not isinstance(usage, dict):
            return
        used = (int(usage.get("input_tokens") or 0)
                + int(usage.get("cache_read_input_tokens") or 0)
                + int(usage.get("cache_creation_input_tokens") or 0))
        if used <= 0:
            return
        if self._reported_window:
            window, source = self._reported_window, "reported"
        else:
            # Nothing reported yet — a new pair, or the first turn after a
            # model change / upgrade. _note_reported_window corrects it at the
            # turn's result (v0.16.1).
            from claude_squared.models import default_claude_window
            window = default_claude_window(self.spec.model, self.spec.context_window)
            source = "inferred"
        self._activity.note_context(used, window, window_source=source, source="stream",
                                    session_id=self.spec.session_id)

    def _note_reported_window(self, ev: dict) -> None:
        mu = ev.get("modelUsage")
        if not isinstance(mu, dict) or not mu:
            return
        try:
            from claude_squared.adapters.claude import _select_primary_model
            model = _select_primary_model(mu, self.spec.model)
            window = (mu.get(model) or {}).get("contextWindow")
        except Exception:
            return
        if window:
            self._reported_window = int(window)
            self._activity.note_reported_window(int(window), model_key=self._model_key,
                                                model=model, source="result")

    def _open_implicit_turn(self) -> None:
        """Reader thread. Open a self-woken turn: log scope + on-disk async task.

        Serialized against ``_prepare_solicited_turn`` by the IN-PROCESS
        ``_promote_lock`` only. The reader must never wait on the cross-process
        control FileLock: ``pair_stop`` holds that lock while waiting for an
        interrupt ack that only this thread can deliver (v0.14.0 review; the
        v0.12 rule that reader-side scope transitions take no I/O locks).
        """
        # Resolve the wake's launches first, outside _promote_lock: a map
        # miss reads task files, and a queued send's promotion waits on that
        # lock. Only this thread adds launches, so the turn takes no id not
        # resolved here (a send clearing the list meanwhile only makes the
        # answer unused).
        with self._scope_lock:
            pending = list(self._wake_launches)
        resolved = dict(self._resolve_links(pending))
        with self._promote_lock:
            self._open_implicit_turn_locked(resolved)

    def _open_implicit_turn_locked(self, resolved: dict[str, tuple[str, str] | None]) -> None:
        with self._scope_lock:
            if self._current_scope is not None or self._implicit_scope is not None:
                return
            with self._main_log_lock:
                self._resync_main_log_locked()
                start_line = self._main_log_lines + 1
            scope = TurnLogScope(self.main_log_path, start_line)
            scope.jsonl_start = self._result_jsonl_size
            self._implicit_scope = scope
            self._implicit_task = None
            self._wake_at = None  # the wake became this turn
            woken, self._wake_launches = self._wake_launches, []
            self._implicit_done.clear()
        # Links were resolved before _promote_lock (_open_implicit_turn);
        # registration is file I/O outside _scope_lock (see __init__ note).
        woken = [(launch_id, link if link is not None else resolved.get(launch_id))
                 for launch_id, link in woken]
        woken_by, continues = self._woken_by_root(woken)
        task: AsyncTaskState | None = None
        try:
            handoff = ({"claude_handoff_path": str(claude_handoff.path_for(self.spec.name))}
                       if self.proc is not None and self._process_started_at is not None else {})
            task = _async_tasks.register_external_task(
                self.spec.name, _async_tasks.SELF_WOKEN_MESSAGE, **handoff,
                woken_by=woken_by, continues_task=continues,
            )
        except Exception:
            task = None
        with self._scope_lock:
            still_ours = self._implicit_scope is scope
            if still_ours:
                self._implicit_task = task
                scope.root_task_id = continues
                scope.woken = woken
        if not still_ours:
            # stop()/abort raced us between the pointer flip and registration.
            if task is not None:
                try:
                    _async_tasks.finalize_external_task(
                        task, status="stopped",
                        error="stopped: runtime stopped while the self-woken turn was starting",
                    )
                except Exception:
                    pass
            return
        self._last_turn_summary = None
        self._turn_opened(task.task_id if task is not None else None, "self_woken")
        ts = datetime.now().strftime("%H:%M:%S")
        tid = task.task_id[:8] if task is not None else "untracked"
        # Deliberately does NOT match the ``=== TURN <x> (Nms) ===`` regex that
        # slices turns for pair_poll — this line OPENS a turn, the result's
        # marker closes it.
        self._append_main_log_line(
            f"[{ts}] === SELF-WOKEN TURN (task {tid}) — the pair resumed on its own "
            f"after background work completed; no pair_send behind this turn ==="
        )

    def _resolve_links(
        self, woken: list[tuple[str, tuple[str, str] | None]],
    ) -> list[tuple[str, tuple[str, str] | None]]:
        """Reader thread, outside _scope_lock and _promote_lock: fill each
        missing link from the launch maps (a launch still tracked, or one
        that ended), else from this pair's task files — one scan for every
        id the maps miss (async_tasks.resolve_launches). None stays for an
        id found nowhere."""
        missing = [launch_id for launch_id, link in woken if link is None]
        if not missing:
            return list(woken)
        with self._scope_lock:
            known = {launch_id: self._launch_links.get(launch_id) or self._finished_links.get(launch_id)
                     for launch_id in missing}
        unknown = [launch_id for launch_id in missing if known.get(launch_id) is None]
        if unknown:
            try:
                known.update(_async_tasks.resolve_launches(self.spec.name, unknown))
            except Exception:
                pass
        return [(launch_id, link if link is not None else known.get(launch_id))
                for launch_id, link in woken]

    @staticmethod
    def _woken_by_root(
        woken: list[tuple[str, tuple[str, str] | None]],
    ) -> tuple[list[str], str | None]:
        """(woken_by, continues_task) of a self-woken turn from its resolved
        launches. The turn continues a task only when EVERY launch that woke
        it resolves to the same root: launches from two different sends
        completing together, or one of unknown origin, leave continues_task
        unset (woken_by still lists them all) — naming one of two roots would
        hide the other."""
        roots = {link[1] for _, link in woken if link is not None}
        unresolved = any(link is None for _, link in woken)
        continues = next(iter(roots)) if len(roots) == 1 and not unresolved else None
        return [launch_id for launch_id, _ in woken], continues

    def _complete_woken_by(self, scope: TurnLogScope, task: AsyncTaskState) -> None:
        """Reader thread, at the self-woken turn's close, outside _scope_lock:
        add the completions the session file says started this turn
        (woken_turn_notifications) that the stream could not attribute — one
        that arrived while the previous turn was still open is dequeued as
        this turn's first row, but the reader saw it with a turn open. Ids
        the stream already gave come first and are never removed; the root
        is recomputed over all of them by the same single-root rule, and the
        turn's own launches are re-pointed to it. A file that can't be read
        leaves the registration-time fields as they are."""
        if scope.jsonl_start is None:
            return
        found = woken_turn_notifications(self._jsonl_path, scope.jsonl_start,
                                         limit=_BOOKKEEPING_SCAN_LIMIT)
        known = {launch_id for launch_id, _ in scope.woken}
        extra = [(launch_id, None) for launch_id in found or [] if launch_id not in known]
        if not extra:
            return
        woken = list(scope.woken) + self._resolve_links(extra)
        woken_by, continues = self._woken_by_root(woken)
        task.woken_by, task.continues_task = woken_by, continues
        scope.woken = woken
        root = continues or task.task_id
        with self._scope_lock:
            for links in (self._launch_links, self._finished_links):
                for launch_id, (launcher, _) in list(links.items()):
                    if launcher == task.task_id:
                        links[launch_id] = (launcher, root)

    def _forget_manager_note(self) -> None:
        """v0.25: a compaction may have summarized the manager note away, so
        the next eligible send repeats it. A registry write from the reader
        thread with no runtime lock held, like _record_self_woken. A
        solicited send's runner stores its key only after the turn's result
        and sees this compaction itself (``_compacted``), so it stores none.
        Never raises."""
        try:
            if getattr(_reg_get_pair(self.spec.name), "manager_note_key", None) is not None:
                _reg_update_pair(self.spec.name, manager_note_key=None)
        except Exception:
            pass

    def _record_self_woken(self, record: dict[str, Any]) -> None:
        """Park a completed/aborted self-woken turn on the spec for the next
        send's ⏮ footer. Registry RMW under its filelock; newest 25 kept.
        Never raises (reader thread / stop path)."""
        try:
            cur = _reg_get_pair(self.spec.name)
            pending = list(cur.self_woken_pending or []) + [record]
            _reg_update_pair(self.spec.name, self_woken_pending=pending[-25:])
        except Exception:
            pass

    def _abort_implicit_turn(self, reason: str, *, status: str = "stopped") -> bool:
        """Finalize an open self-woken turn WITHOUT a result event (stop/evict,
        or the reaper). Safe from any thread. Returns True if there was one."""
        with self._scope_lock:
            scope, task = self._implicit_scope, self._implicit_task
            if scope is None:
                return False
            self._implicit_scope = None
            self._implicit_task = None
        if task is not None:
            try:
                task.activity_seq = self._activity.mutation_seq()
                _async_tasks.finalize_external_task(task, status=status, error=reason)
            except Exception:
                pass
        self._turn_closed(task.task_id if task is not None else None,
                                   status=status, preview=f"({reason})")
        self._record_self_woken({
            "task_id": task.task_id if task is not None else None,
            "status": status,
            "log_line_start": scope.start_line,
            "log_line_end": scope.end_line,
            "response_preview": "",
            "cost_usd": 0.0,
            "subtype": None,
            "note": reason,
        })
        self._implicit_done.set()
        try:
            # Dated after the colon: the Pairs pane matches the opening
            # banner's literal "=== SELF-WOKEN TURN (".
            now = datetime.now()
            self._append_main_log_line(
                f"[{now:%H:%M:%S}] === SELF-WOKEN TURN {status.upper()}: {now:%Y-%m-%d} — {reason} ==="
            )
        except Exception:
            pass
        return True

    def _after_result(self, ev: dict) -> bool | None:
        """Reader thread, on EVERY result event. Solicited → snapshot the exact
        log range for send(). Otherwise → close the self-woken turn (or record
        an unattributed completion). Never CREATES state on the result path.
        v0.25: a result the open send provably did not cause (see
        _foreign_result_reason_locked) is recorded as unattributed and
        returns False, like a result held open for a late steer."""
        if self.spec.mcp_whitelist:
            ev["_mcp_servers"] = (self._init_event or {}).get("mcp_servers")
        # The turn boundary for the next self-woken turn's session-file read
        # (woken_turn_notifications): the CLI dequeues the next turn's
        # notifications after this result, and this turn's opening rows are
        # long written. Its last assistant row may still land after the
        # stat; the read skips an assistant row that precedes any user row.
        try:
            self._result_jsonl_size = self._jsonl_path.stat().st_size
        except OSError:
            self._result_jsonl_size = None
        self._result_seq += 1
        self._stale_notices.clear()
        self._assistant_since_result = False
        self._note_reported_window(ev)
        # v0.18.0: total_cost_usd counts every turn since this process started
        # (Haiku probe: 0.0078 → 0.0105 → 0.0119); usage is per turn. Every
        # result passes here once, in order, so this turn's share is the step.
        # A missing or non-positive total says nothing (a result 1.0, none, 0,
        # 1.25 must book 1.25, not 2.25); only a POSITIVE lower total means the
        # counter restarted, and then all of it is this turn's.
        try:
            total = float(ev.get("total_cost_usd") or 0.0)
        except (TypeError, ValueError):
            total = 0.0
        if total <= 0:
            ev["_turn_cost_usd"] = 0.0
        else:
            ev["_turn_cost_usd"] = total - self._cost_seen if total >= self._cost_seen else total
            self._cost_seen = total
        foreign: str | None = None
        late = False
        with self._scope_lock:
            self._wake_at = None  # any result ends what a wake announced
            self._wake_launches.clear()
            solicited = self._current_scope
            if solicited is not None and solicited.result_snapshot is not None:
                # The send's reply is already taken (send() is about to
                # return it, e.g. a released held result still on the
                # queue): never overwrite its snapshot or re-close its
                # activity turn. Recorded like a refusal, nothing held.
                foreign, late = "this send's reply was already taken", True
            elif solicited is not None:
                foreign = self._foreign_result_reason_locked(solicited, ev)
                if foreign is not None:
                    # A copy: _close_implicit_turn below books its cost.
                    solicited.held_result = dict(ev)
                    solicited.held_at = time.monotonic()
                    solicited.turn_seen_since_hold = False
                else:
                    solicited.held_result = None
                    if not self._accept_solicited_locked(
                            solicited, ev, note=self._steer_only_note_locked(solicited, ev)):
                        return False
            else:
                scope, task = self._implicit_scope, self._implicit_task
                self._implicit_scope = None
                self._implicit_task = None
        if foreign is not None:
            # Another turn's end inside this send's scope: record it the way a
            # self-woken turn's result is recorded when no turn is open
            # (unattributed: its events already ran inside this scope, so
            # there is no implicit task to finalize), and keep the scope open
            # for the send's own result — False keeps the line from send().
            self._last_turn_summary = None
            try:
                ts = datetime.now().strftime("%H:%M:%S")
                self._append_main_log_line(
                    f"[{ts}] === ANOTHER TURN ENDED INSIDE A SEND: the result above is not the "
                    f"send's reply ({foreign}); recorded as an unattributed self-woken turn"
                    + ("" if late else ", still waiting for the send's own result") + " ===")
            except Exception:
                pass
            self._close_implicit_turn(ev, None, None)
            return False
        if solicited is not None:
            self._close_solicited_activity(solicited, ev)
            return None
        self._close_implicit_turn(ev, scope, task)
        return None

    @staticmethod
    def _foreign_result_reason_locked(scope: TurnLogScope, ev: dict) -> str | None:
        """Caller holds _scope_lock. Why this result is NOT the open send's
        own, or None when it is. Probe 2026-12-06 (CLI 2.1.332): a result
        that consumed our frame always lists its uuid in
        ``user_message_uuids`` (normal turns, slash commands, hook-blocked
        prompts, a frame folded into a woken turn's tool round), while a
        peer-message or task-notification wake's result has no such key; in
        the race the wake's result comes first while our frame's
        command_lifecycle still reads "queued". Anything less certain keeps
        the old answer (the result is the send's): a CLI with neither lists
        nor lifecycle events behaves exactly as before."""
        if scope.payload_uuid is None or scope.interrupt_sent:
            # No send() frame to match; or a stop is under way, and its ack
            # ends the send as it always did (a held result must not turn a
            # stop into waiting for a queued message to run).
            return None
        listed = ev.get("user_message_uuids")
        if isinstance(listed, list) and listed:
            if any(isinstance(v, str) and v in scope.own_uuids for v in listed):
                return None
            return "it consumed none of this send's messages (user_message_uuids)"
        if scope.payload_state == "queued":
            return "this send's message was still queued (command_lifecycle) and the result consumed none"
        return None

    @staticmethod
    def _steer_only_note_locked(scope: TurnLogScope, ev: dict) -> str | None:
        """Caller holds _scope_lock. The accepted result lists only steer
        uuids while the send's own frame still reads "queued": the CLI took
        the follow-up without the message (never seen in the 2026-12-06
        probe, where both started together; accepted, but flagged)."""
        listed = ev.get("user_message_uuids")
        if (scope.payload_uuid is None or scope.payload_state != "queued"
                or not isinstance(listed, list) or not listed or scope.payload_uuid in listed):
            return None
        return ATTRIBUTION_NOTE.format(reason=(
            "the result consumed only this send's follow-up (steer) while its original "
            "message was still queued"))

    def _accept_solicited_locked(self, solicited: TurnLogScope, ev: dict, *,
                                 force: bool = False, note: str | None = None) -> bool:
        """Caller holds _scope_lock. ``ev`` is the open send's result: fold
        steer accounting and publish the snapshot send() reads. False when a
        late steer is still pending and the scope stays open (never with
        ``force``: the lifecycle safety net must release the send).
        ``note``: ATTRIBUTION_NOTE text send() puts on its result."""
        if solicited.steer_count:
            consumed = ev.get("user_message_uuids") or []
            solicited.pending_steers.difference_update(
                value for value in consumed if isinstance(value, str))
            solicited.steer_cost_usd += ev["_turn_cost_usd"]
            solicited.steer_duration_ms += ev.get("duration_ms") or 0
            solicited.steer_denials.extend(ev.get("permission_denials") or [])
            if solicited.pending_steers and not (
                    force or solicited.interrupt_sent or ev.get("is_error")
                    or ev.get("subtype") != "success"):
                # The CLI may finish its original turn before taking a
                # late follow-up. Keep the SAME task/activity open until
                # a result accounts for every message we wrote, and keep
                # this reply: the task's response becomes the follow-up's.
                solicited.earlier_responses.append(self._earlier_reply_locked(solicited, ev))
                return False
            ev["_turn_cost_usd"] = solicited.steer_cost_usd
            ev["duration_ms"] = solicited.steer_duration_ms
            ev["permission_denials"] = solicited.steer_denials
        solicited.result_snapshot = {
            "_resolved_model": ev.get("_resolved_model"),
            "turn_cost_usd": ev["_turn_cost_usd"],
            "duration_ms": ev.get("duration_ms"),
            "permission_denials": ev.get("permission_denials"),
            "steer_abort": bool(solicited.pending_steers),
            "end_line": solicited.end_line,
            "subagent_logs": list(solicited.subagent_logs),
            "background_launches": list(solicited.background_launches),
            "background_launch_ids": list(solicited.background_launch_ids),
            "attribution_note": note,
            "earlier_responses": list(solicited.earlier_responses),
        }
        if solicited.pending_steers:
            self._last_steer_stop_scope = solicited
        return True

    @staticmethod
    def _earlier_reply_locked(solicited: TurnLogScope, ev: dict) -> dict[str, Any]:
        """Caller holds _scope_lock. One reply the send's task keeps when a
        result leaves a follow-up pending (SendResult.earlier_responses).
        Its log range runs from the scope's start, or the line after the
        previous earlier reply, to this result's TURN marker (written before
        _after_result runs). Data only: no I/O under the lock."""
        earlier = solicited.earlier_responses
        start = earlier[-1]["log_line_end"] + 1 if earlier else solicited.start_line
        return {
            "response": str(ev.get("result") or ""),
            "duration_ms": ev.get("duration_ms") or 0,
            "cost_usd": ev.get("_turn_cost_usd"),
            "log_line_start": start,
            "log_line_end": solicited.end_line,
            "followups": [preview for message_id, preview in solicited.steer_previews.items()
                          if message_id in solicited.pending_steers],
            "finished_at": datetime.utcnow().isoformat(),
        }

    def _close_solicited_activity(self, solicited: TurnLogScope, ev: dict) -> None:
        """Reader thread, after _accept_solicited_locked: close the send's
        activity turn (outside _scope_lock)."""
        subtype = ev.get("subtype") or ""
        self._turn_closed(
            solicited.task_id, preview=str(ev.get("result") or ""),
            status=("stopped" if solicited.interrupt_sent else "failed")
            if solicited.pending_steers else (
                "done" if subtype == "success" else (
                    "stopped" if solicited.interrupt_sent else subtype or "failed")))
        self._last_turn_summary = None

    def _note_command_lifecycle(self, ev: dict) -> None:
        """Reader thread. Track the open send's own frame through the CLI's
        ``command_lifecycle`` events (probe 2026-12-06, CLI 2.1.332: queued
        and started ~0.7 s after the write, completed right after the
        frame's result; a frame folded into a running turn reads started
        mid-turn). A steer leaving queued cancels its background check.
        Safety net, so no send can hang on a misjudged result: when
        the send's frame leaves the queued/started states (completed, or a
        state the probe never saw: dropped, cancelled, failed, ...) and no
        result was accepted since the last one judged foreign, that one
        becomes the send's reply. Before this release existed, the same
        unprobed CLI behaviour gave a misattributed reply, never a hang."""
        cmd, state = ev.get("command_uuid"), ev.get("state")
        if not isinstance(cmd, str) or not isinstance(state, str):
            return
        with self._scope_lock:
            scope = self._current_scope
            if scope is not None and state != "queued":
                scope.cancel_check(cmd)
            if scope is None or scope.payload_uuid is None or cmd != scope.payload_uuid:
                return
            if state == "queued" and scope.payload_state is not None:
                return  # never back to "queued" once it moved on
            scope.payload_state = state
            why = (f"the CLI reported this send's message as {state!r} with no result of its "
                   f"own, so the result of a turn that ended while it waited is returned instead")
            held = (self._release_held_locked(scope, why)
                    if state not in ("queued", "started") else None)
        if held is not None:
            # The reader queues this lifecycle line after the held result,
            # so the send returns on the held result.
            self._deliver_released(scope, held, why)

    def _release_held_locked(self, scope: TurnLogScope, why: str) -> dict[str, Any] | None:
        """Caller holds _scope_lock. Hand the scope's held (refused) result
        to the send: forced accept, so neither a pending steer nor anything
        else can keep it open; ``why`` goes on the send's result as an
        ATTRIBUTION_NOTE. None when nothing is held or a result was accepted
        already."""
        held = scope.held_result
        if held is None or scope.result_snapshot is not None:
            return None
        scope.held_result = None
        # Its cost was booked with the unattributed record already.
        held["_turn_cost_usd"] = 0.0
        self._accept_solicited_locked(scope, held, force=True,
                                      note=ATTRIBUTION_NOTE.format(reason=why))
        return held

    def _deliver_released(self, scope: TurnLogScope, held: dict[str, Any], why: str) -> None:
        """After _release_held_locked, outside _scope_lock: log it, close the
        send's activity turn, and queue the result — send() reads results
        only off the queue."""
        try:
            ts = datetime.now().strftime("%H:%M:%S")
            self._append_main_log_line(
                f"[{ts}] === HELD RESULT RELEASED TO THE SEND: {why}; the result recorded "
                f"above as unattributed is taken as the send's reply after all ===")
        except Exception:
            pass
        self._close_solicited_activity(scope, held)
        self._stdout_q.put(json.dumps(held, default=str) + "\n")

    def _release_quiet_hold(self) -> None:
        """send()'s read loop, on an empty poll. A result was refused, the
        send's frame has not started (lifecycle "queued", or no lifecycle
        event at all on a CLI that lists uuids without them), no turn has
        begun since the hold (no top-level init/assistant/user event), and
        the CLI has emitted nothing at all for HELD_QUIET_RELEASE_S (any
        stdout line resets the clock, via _last_event_at): release the held
        result rather than wait on a frame the CLI may have dropped (probe
        2026-12-06: a queued frame starts within ~1 s of the previous
        result). A turn begun since the hold — a second wake running ahead
        of our frame, or our own frame on a CLI without lifecycle events —
        may go quiet for long (a long tool call): wait for its result, which
        re-holds and restarts the clock, or is ours. Decided under
        _scope_lock; log, activity and queue I/O outside."""
        with self._scope_lock:
            scope = self._current_scope
            if (scope is None or scope.held_result is None or scope.result_snapshot is not None
                    or scope.payload_state not in (None, "queued") or scope.turn_seen_since_hold):
                return
            quiet_since = max(scope.held_at or 0.0, self._last_event_at)
            if time.monotonic() - quiet_since < HELD_QUIET_RELEASE_S:
                return
            why = (f"this send's message was still waiting in the CLI's queue after "
                   f"{HELD_QUIET_RELEASE_S:.0f}s with no output, so the result of a turn that "
                   f"ended while it waited is returned instead")
            held = self._release_held_locked(scope, why)
        if held is not None:
            self._deliver_released(scope, held, why)

    def _close_implicit_turn(
        self, ev: dict, scope: TurnLogScope | None, task: AsyncTaskState | None,
    ) -> None:
        # The pair wrote its OWN session JSONL during this turn. Refresh the
        # stale-mtime watermark so the next send keeps the warm runtime (its
        # in-memory view IS current — same claude.exe) instead of evicting,
        # which would tree-kill any background sub-agents still running.
        # Sound because another MCP process can't have written meanwhile: its
        # send waits for our on-disk self-woken task first
        # (server._wait_for_foreign_self_woken). See is_stale().
        self._mark_jsonl_seen()
        self.last_activity = datetime.utcnow()
        cost = float(ev.get("_turn_cost_usd") or 0.0)
        subtype = ev.get("subtype") or ""
        record: dict[str, Any] = {
            "task_id": task.task_id if task is not None else None,
            # A result with no open scope at all: a turn that produced no
            # top-level content (nothing to finalize). Recorded so the next
            # send's footer still mentions it.
            "status": "unattributed",
            "log_line_start": scope.start_line if scope is not None else self._main_log_lines,
            "log_line_end": scope.end_line if scope is not None else self._main_log_lines,
            "response_preview": str(ev.get("result") or "")[:200],
            "cost_usd": cost,
            "subtype": subtype,
        }
        if scope is not None:
            ev["_log_scope"] = {
                "log_path": str(scope.main_log_path),
                "start_line": scope.start_line,
                "end_line": scope.end_line,
                "subagent_logs": list(scope.subagent_logs),
                "background_launches": list(scope.background_launches),
                "background_launch_ids": list(scope.background_launch_ids),
            }
            result = None
            error: str | None = None
            try:
                result = self.adapter._build_send_result(self.spec, ev)  # noqa: SLF001
            except Exception as e:
                error = f"{type(e).__name__}: {e}"
            if result is not None:
                cost = float(result.cost_usd or 0.0)  # 0 for a refused request
                record["cost_usd"] = cost
            status = "done"
            if (task is not None and _async_tasks.was_stopped(task.task_id)
                    and subtype == "error_during_execution"):
                # pair_stop interrupted THIS turn (the CLI acked with
                # error_during_execution). A stop marker on a turn that still
                # completed normally (drain_queue racing a fresh wake) stays
                # "done" — the work happened.
                status, error = "stopped", "stopped by pair_stop"
            elif error is not None:
                status = "failed"
            if task is not None:
                try:
                    self._complete_woken_by(scope, task)
                except Exception:
                    pass
                try:
                    # Publication watermark (see AsyncTaskState.activity_seq).
                    task.activity_seq = self._activity.mutation_seq()
                    _async_tasks.finalize_external_task(
                        task, status=status, result=result, error=error,
                    )
                except Exception:
                    pass
            record["status"] = status
            self._close_activity_turn_with_triage(
                task.task_id if task is not None else None, status,
                str(ev.get("result") or ""))
            # Registry totals — the server's send runner does this for
            # solicited turns; nobody else will for this one. A self-woken
            # turn can't overlap a solicited turn's read-modify-write (send()
            # queues behind it), so the plain RMW is safe in practice.
            try:
                cur = _reg_get_pair(self.spec.name)
                totals: dict[str, Any] = {"total_cost_usd": cur.total_cost_usd + cost}
                if self.spec.billing == "api":  # the billing this process runs on
                    totals["api_cost_usd"] = cur.api_cost_usd + cost
                _reg_update_pair(
                    self.spec.name,
                    turn_count=cur.turn_count + 1,
                    last_active_at=datetime.utcnow(),
                    **totals,
                )
            except Exception:
                pass
        else:
            # A result with no turn open: resolves a wake its init announced
            # (never "whatever turn is open" — a one-shot send's could be).
            self._activity.clear_wake(gen=self._gen)
            # Its spend still happened (v0.18.0, review round 1).
            _book_cost(self.spec.name, cost, self.spec.billing)
        self._record_self_woken(record)
        self._implicit_done.set()

    def _close_activity_turn_with_triage(self, task_id: str | None, status: str,
                                         reply: str) -> None:
        """Reader thread. Close the self-woken turn in the activity file; an
        INTERIM one (background still pending) gets triaged — from the CLI's
        own post_turn_summary when usable, else a queued Haiku call on the
        triage worker (never this thread). Solicited replies are read by the
        parent directly and are never triaged (design rev. C)."""
        summary, self._last_turn_summary = self._last_turn_summary, None
        with self._scope_lock:
            interim = bool(self._bg_tasks)
        from claude_squared import triage as _triage
        pending = interim and status == "done" and self._triage_mode != "off"
        entry = self._turn_closed(task_id, status=status, preview=reply,
                                           triage_pending=pending)
        if pending and entry is not None:
            _triage.submit(self._activity, entry.get("task_id"), summary, reply,
                           mode=self._triage_mode)

    def wait_for_implicit_idle(
        self, timeout_seconds: int | None, should_stop: "Callable[[], bool] | None",
    ) -> float:
        """Block until no self-woken turn is in progress. Returns seconds waited.

        Called by the adapter BEFORE its stale check (so a self-woken turn is
        never evicted mid-flight) and again at send() entry as the belt. Bounded
        exactly like the read loop: timeout_seconds → CommandTimeout, should_stop
        → cancel this waiting send (leave the implicit turn alone), proc death →
        the implicit task is finalized CRASHED and CLIError is raised.

        Why wait rather than interleave: a message written while the CLI is
        mid self-woken turn is processed AFTER that turn, and its result would
        arrive after the self-woken turn's — send() would return the wrong one
        (the original placeholder handback, inverted). v0.16.0: the same holds
        for a wake-up whose turn has not produced its first event yet
        (``_wake_at``), so that gap is waited out too.
        """
        t0 = time.monotonic()
        end = (t0 + timeout_seconds) if timeout_seconds is not None else None
        last_stop_check = 0.0
        while True:
            refuse_if_shutting_down()
            with self._scope_lock:
                open_now = self._implicit_scope is not None or self._wake_live_locked()
            if not open_now:
                return time.monotonic() - t0
            if end is not None and time.monotonic() >= end:
                raise CommandTimeout(self.spec.name, timeout_seconds)
            if not self.is_alive():
                self._abort_implicit_turn(
                    f"{CRASHED_ERROR_PREFIX}pair runtime exited mid self-woken turn",
                    status="failed",
                )
                self._record_lost_background(
                    "the pair's claude process exited while a self-woken turn was starting")
                raise _runtime_cli_error(self.spec,
                    f"{CRASHED_ERROR_PREFIX}pair runtime exited during a self-woken turn "
                    f"(before this message was written)",
                    stderr=self._collect_stderr(),
                )
            if should_stop is not None:
                now_m = time.monotonic()
                if now_m - last_stop_check >= 1.0:
                    last_stop_check = now_m
                    try:
                        cancelled = should_stop()
                    except Exception:
                        cancelled = False
                    if cancelled:
                        raise TaskStopped("send cancelled while waiting for a self-woken turn")
            self._implicit_done.wait(timeout=1.0)

    def await_own_wake(self, bound_s: float | None = None) -> bool:
        """Wait up to ``bound_s`` (default PEER_WAKE_GRACE_S) for this
        runtime's reader to show a self-woken turn: one open, a wake within
        its bound, or a result (a turn that opened and closed in between).
        True when it did — the caller waits that turn out and re-checks
        is_stale; False when nothing came or the process is gone. Polls,
        taking _scope_lock only for each look, so the reader, which needs that
        lock to open the turn, is never held up."""
        deadline = time.monotonic() + (PEER_WAKE_GRACE_S if bound_s is None else bound_s)
        seq = self._result_seq
        while True:
            if not self.is_alive():
                return False
            with self._scope_lock:
                if self._implicit_scope is not None or self._wake_live_locked():
                    return True
            if self._result_seq != seq:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(_PEER_WAKE_POLL_S)

    def _prepare_solicited_turn(
        self, timeout_seconds: int | None, should_stop: "Callable[[], bool] | None",
        task_id: str | None = None,
    ) -> float:
        """send() entry. Wait out any self-woken turn (belt — the adapter
        already did), then drain stale stdout and open this turn's scope
        atomically w.r.t. the reader's scope transitions. Returns seconds
        waited. Loops because a new self-woken turn can open between the
        wait returning and the lock being taken."""
        waited = 0.0
        promoted = False
        while True:
            waited += self.wait_for_implicit_idle(timeout_seconds, should_stop)
            # Same order as implicit opening: promote -> scope. Never hold
            # scope across task-file I/O. ``mark_task_executing`` takes the
            # cross-process control lock itself (stop-vs-promotion), so the
            # order is promote -> control -> scope on this thread; the reader
            # never takes control: stop can hold it while awaiting a reader ACK.
            with self._promote_lock:
                with self._scope_lock:
                    if self._implicit_scope is not None or self._wake_live_locked():
                        continue  # opened (or announced) in the gap — wait again
                if not promoted:
                    # v0.18.0 (fix A): the wait above may have ended because the
                    # exit handler stopped this runtime's self-woken turn.
                    refuse_if_shutting_down()
                    _async_tasks.mark_task_executing(task_id)
                    promoted = True
                # Belt: every queued line was attributed by the reader before
                # it was queued (and lines with no scope open aren't queued at
                # all), so anything here belongs to a finished turn.
                while True:
                    try:
                        self._stdout_q.get_nowait()
                    except queue.Empty:
                        break
                with self._main_log_lock:
                    self._resync_main_log_locked()
                    scope = TurnLogScope(self.main_log_path, self._main_log_lines + 1)
                with self._scope_lock:
                    # v0.16.0: revalidate at the commit. The reader publishes a
                    # wake under _scope_lock alone (it never waits on the
                    # control FileLock mark_task_executing takes), so one can
                    # land during the promotion above; committing anyway sent
                    # this message behind the queued wake, and the wake's
                    # reply came back as ours (anvil re-review, 2026-09-25).
                    blocked = self._implicit_scope is not None or self._wake_live_locked()
                    if not blocked:
                        scope.task_id = task_id
                        self._current_scope = scope
                        # A completion that arrives from here on folds into
                        # this turn, and what an earlier wake collected never
                        # opened a turn: neither may name a later wake's cause.
                        self._wake_launches.clear()
                if blocked:
                    # Waiting again: the task must read QUEUED meanwhile, or a
                    # default pair_stop aimed at the self-woken turn cancels
                    # this send instead (critic, 2026-09-25). Task-file I/O —
                    # outside _scope_lock; promote -> control as above.
                    _async_tasks.mark_task_queued(task_id)
                    promoted = False
                    continue
                self._last_turn_summary = None
                self._turn_opened(task_id, "send")
                return waited

    def active_task_ids(self) -> set[str]:
        """Task identities still executing in this runtime (not an old result)."""
        with self._scope_lock:
            ids = set()
            if self._implicit_task is not None:
                ids.add(self._implicit_task.task_id)
            scope = self._current_scope
            if scope is not None and scope.result_snapshot is None:
                task_id = getattr(scope, "task_id", None)
                if task_id:
                    ids.add(task_id)
            return ids

    def has_untracked_turn(self) -> bool:
        """A scope is open with no task identity behind it: a self-woken turn
        whose task registration failed, or a send without a task id. No id can
        select such a turn, so ``pair_stop(force=True)`` must still be allowed
        to tear the runtime down (v0.14.0 review catch)."""
        with self._scope_lock:
            if self._implicit_scope is not None and self._implicit_task is None:
                return True
            scope = self._current_scope
            return (scope is not None and scope.result_snapshot is None
                    and not getattr(scope, "task_id", None))

    def begin_stop(self, task_ids: set[str]) -> None:
        """Cancel background checks on the selected send before stop-file I/O."""
        with self._scope_lock:
            scope = self._current_scope
            if scope is not None and scope.task_id in task_ids:
                scope.begin_stop()

    def _claim_interrupt(self, expected_scope: TurnLogScope | None = None) -> bool | None:
        """Decide whether an interrupt may be written for the turn in progress.

        Returns True when the caller should write it (first claim on a live
        turn), False when one was already written for this turn (the ack is on
        its way — just wait for it), and None when there is nothing left to
        interrupt: no open scope, or the scope's result is already attributed
        and only waiting for send() to consume it. v0.14.0 review catch: the
        worker's should_stop poll and pair_stop's direct interrupt used to both
        write, and a write landing after the result could cancel the NEXT
        self-woken turn instead of this one.
        """
        with self._scope_lock:
            scope = self._current_scope if self._current_scope is not None else self._implicit_scope
            if expected_scope is not None and scope is not expected_scope:
                return None  # a queued successor opened while stdin was busy
            if scope is None or scope.result_snapshot is not None:
                return None
            if getattr(scope, "interrupt_sent", False):
                return False
            scope.begin_stop()
            scope.interrupt_sent = True
            return True

    # ---- send ----

    @staticmethod
    def _user_frame(message_id: str, content: str) -> bytes:
        """One stream-json user frame, as send() and steer() write it."""
        return (json.dumps({"type": "user", "uuid": message_id,
                            "message": {"role": "user", "content": content}}) + "\n").encode("utf-8")

    def _record_steer(self, task_id: str, message_id: str, message: str) -> None:
        """The steer's activity note and its main.log line, written once its
        frame is on the pipe (or possibly is: an uncertain write keeps the
        record pair_log is pointed at). Never for a follow-up that was not
        delivered: the default send then queues it, and its [send] line
        would follow a [steer] line for the same message (review P3.1)."""
        self._activity.note_steer(task_id, message_id, message, gen=self._gen)
        # v0.24: one physical line, never a turn marker (_log_preview) —
        # a raw multi-line steer shifted pair_poll's line ranges and a
        # last line "=== TURN … ===" ended the turn early. Kept whole, not
        # capped like a send's: the send's full text is in its task file,
        # but this line is the steer's only full record outside the
        # session transcript (pair_log / pair_poll read it here).
        self._append_main_log_line(
            f"[{datetime.now().strftime('%H:%M:%S')}] [steer {message_id}] {_log_preview(message, STEER_LOG_CHARS)}")

    def _background_outcome(self, rid: str, response: dict | None = None, *,
                            failure: str = "timed out") -> None:
        """Reader, timeout or write failure. Only the first outcome wins."""
        recheck = None
        with self._scope_lock:
            scope = self._current_scope
            if scope is None or scope.result_snapshot is not None or self._handed_off:
                return
            requests = scope.background_requests
            request = requests.pop(rid, None)
            if request is None:
                return
            request.timeout.cancel()
            if request.gen != self._reader_gen:
                return
            call = request.call
            call.in_flight = False
            if response is not None:
                body = response.get("response")
                ok = body.get("backgrounded") if isinstance(body, dict) else None
                if response.get("subtype") == "success" and "error" not in response and isinstance(ok, bool):
                    action = "backgrounded" if ok else "not backgrounded"
                    if ok and scope.foreground.get(request.use_id) is call:
                        scope.forget_call(request.use_id)
                else:
                    # An error may echo tool input. Don't forward CLI text.
                    failure = "CLI error" if response.get("subtype") == "error" else "invalid reply"
                    action = f"background unconfirmed ({failure})"
            else:
                action = f"background unconfirmed ({failure})"
            # A later steer may have a longer threshold. Keep the reader
            # off stdin even if its deadline passed while awaiting this reply.
            if call.unread and scope.foreground.get(request.use_id) is call:
                recheck = self._recheck_timer(scope, self.proc, request.gen, request.use_id, call)
        age = int(time.monotonic() - call.started)
        self._append_main_log_line(
            f"[{datetime.now():%H:%M:%S}] [steer-bg] {action} {request.label} after {age} s",
            background_origin=(scope, request.gen, requests))
        if recheck is not None:
            self._start_background_timer(call, recheck)

    def _recheck_timer(self, scope: TurnLogScope, proc, gen: int, use_id: str,
                       call: _ForegroundCall) -> threading.Timer:
        """Under _scope_lock. Start only after releasing the locks."""
        call.cancel_timer()
        call.due = min(call.unread.values())
        call.timer = threading.Timer(max(0, call.due - time.monotonic()), self._background_call,
                                     args=(scope, proc, gen, use_id, call))
        return call.timer

    def _background_call(self, scope: TurnLogScope, proc, gen: int, use_id: str,
                         call: _ForegroundCall) -> str | None:
        """One check per call. Revalidate after acquiring stdin, including
        when a timer wakes while an interrupt or delivery is in progress."""
        rid = None
        failed = False
        with self._input_lock:
            with self._scope_lock:
                if (scope is not self._current_scope or scope.stopping or scope.interrupt_sent
                        or scope.result_snapshot is not None or self._handed_off
                        or gen != self._reader_gen or proc is not self.proc
                        or scope.foreground.get(use_id) is not call or not call.unread or call.in_flight):
                    return None
                label = f"{self._main_tool_counter.id_for(use_id)} {call.name}"
                due = min(call.unread.values())
                now = time.monotonic()
                if due > now:
                    note = f"will recheck {label} at {round(due - call.started)} s if unread"
                    # A setting change can bring the deadline forward. If
                    # the earliest steer was read, its timer can wake early
                    # and reschedule for the remaining unread steer(s).
                    if call.timer and call.timer is not threading.current_thread() and call.due <= due:
                        return note
                    timer = self._recheck_timer(scope, proc, gen, use_id, call)
                else:
                    call.cancel_timer()
                    call.unread = {mid: deadline for mid, deadline in call.unread.items() if deadline > now}
                    call.in_flight = True
                    rid = self._control_id("bg")
                    timer = threading.Timer(STEER_BACKGROUND_ACK_SECONDS, self._background_outcome, args=(rid,))
                    scope.background_requests[rid] = _BackgroundRequest(gen, use_id, call, label, timer)
                    note = f"background requested for {label}"
            if rid is not None:
                try:
                    self._write_control(proc, rid, "background_tasks", tool_use_id=use_id)
                except (OSError, ValueError):
                    failed = True

        # No logging, thread startup or acknowledgement waits under stdin.
        if failed:
            self._background_outcome(rid, failure="control write failed")
            return f"background request failed for {label}"
        if not self._start_background_timer(call, timer, rid):
            return f"foreground recheck unavailable for {label}"
        return note

    def _start_background_timer(self, call: _ForegroundCall, timer: threading.Timer,
                                rid: str | None = None) -> bool:
        if not timer.finished.is_set():
            timer.daemon = True
            try:
                timer.start()
            except RuntimeError:
                if rid is not None:
                    self._background_outcome(rid, failure="timeout unavailable")
                else:
                    with self._scope_lock:
                        if call.timer is timer:
                            call.timer = None
                    return False
        return True

    def steer(self, message: str, *, join_hard_timeout: bool = True,
              queued_ahead: Iterable[str] = ()) -> tuple[str | None, str]:
        """Write into a solicited turn, returning its existing task ID.

        A None ID means no user frame was written; the caller may use normal FIFO.
        No pair/send/promote lock: those are held for the turn's lifetime.
        Reserve the UUID under scope before writing so a racing result cannot
        finish the task and let a queued send steal the follow-up's reply.

        ``join_hard_timeout=False`` (pair_send_async's default mode): refuse
        a turn whose send has a hard timeout. ``queued_ahead``: task ids of
        this pair's sends still queued; any but the running one's refuses,
        so a follow-up never overtakes a send queued before it.
        """
        queued_ahead = set(queued_ahead)
        # Settings I/O must not block the reader or own stdin.
        try:
            after = settings.load_defaults().steer_background_after_seconds
        except Exception:
            after = 0  # keep steering available if settings are locked
        if after is None:
            after = settings.DEFAULT_STEER_BACKGROUND_SECONDS
        with self._input_lock:
            with self._scope_lock:
                scope = self._current_scope
                if (scope is None or scope.result_snapshot is not None
                        or not scope.input_sent or not scope.task_id):
                    return None, ("no send from this MCP server is running on the pair: it is idle, or in a "
                                  "self-woken turn (one it started itself when background work finished)")
                if scope.stopping or scope.interrupt_sent:
                    return None, "the running turn is being stopped"
                if not self._steer_supported:
                    return None, ("this runtime has not confirmed steering support yet (the first turn after "
                                  "each start cannot be steered)")
                if not join_hard_timeout and scope.hard_timeout_s is not None:
                    return None, (f"the running send has hard_timeout_seconds={scope.hard_timeout_s}, and a "
                                  "follow-up would run under its kill ceiling")
                if queued_ahead - {scope.task_id}:
                    return None, ("a send queued earlier for this pair has not run yet, and this one keeps "
                                  "its place behind it")
                if scope.steer_count >= 63:
                    return None, ("the running turn already holds the CLI's maximum of 64 messages "
                                  "(the original plus 63 follow-ups)")
                proc = self.proc
                if proc is None or proc.poll() is not None or proc.stdin is None:
                    return None, "the pair's runtime is no longer alive"
                task_id = scope.task_id
                reader_gen = self._reader_gen
            message_id = str(uuid.uuid4())
            payload = self._user_frame(message_id, message)
            preview = _log_preview(message, STEER_PREVIEW_CHARS)

            def withdraw() -> None:
                # Nothing was written: forget the reservation, so no result
                # waits for it and the turn's steer count stays true.
                with self._scope_lock:
                    scope.pending_steers.discard(message_id)
                    scope.cancel_check(message_id)
                    scope.own_uuids.discard(message_id)
                    scope.steer_previews.pop(message_id, None)
                    scope.steer_count -= 1

            # Finish preparing the frame before reserving the UUID. From
            # reservation to write there is no control I/O or ack wait.
            closed = proc.poll() is not None or getattr(proc.stdin, "closed", False) is True
            with self._scope_lock:
                ended = (closed or reader_gen != self._reader_gen or self.proc is not proc
                         or self._current_scope is not scope or scope.result_snapshot is not None
                         or scope.stopping or scope.interrupt_sent)
                if not ended:
                    calls = [(key, call, call.started + after)
                             for key, call in scope.foreground.items() if after]
                    scope.pending_steers.add(message_id)
                    scope.own_uuids.add(message_id)
                    scope.steer_previews[message_id] = preview
                    scope.steer_count += 1
                    # Delivery can race flush(). A check cannot run until
                    # this writer releases stdin and only sees unread UUIDs.
                    for _, call, due in calls:
                        if not call.in_flight or due > time.monotonic():
                            call.unread[message_id] = due
            if ended:
                raise _runtime_cli_error(self.spec,
                    "Turn ended before the follow-up was delivered; send it normally.",
                    stderr=self._collect_stderr(), cls=SteerNotDelivered)
            # The record follows the write. A reply cannot close the activity
            # turn or the log range first: the reserved uuid keeps every
            # result that has not consumed it from ending the send, and one
            # that has needs a model round trip.
            wrote = False
            try:
                proc.stdin.write(payload)
                wrote = True
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                if not wrote and (reader_gen != self._reader_gen or self.proc is not proc
                                  or proc.poll() is not None or getattr(proc.stdin, "closed", False) is True):
                    withdraw()
                    raise _runtime_cli_error(self.spec,
                        "Turn ended before the follow-up was delivered; send it normally.",
                        stderr=self._collect_stderr(), cls=SteerNotDelivered) from exc
                # A partial write is ambiguous. Never silently queue/retry it;
                # log it, since pair_log is where the caller is sent to look.
                self._record_steer(task_id, message_id, message)
                with self._scope_lock:
                    scope.steer_error = str(exc)
                    scope.cancel_check(message_id)
                    self._last_steer_stop_scope = scope
                raise _runtime_cli_error(self.spec,
                    f"Steer delivery uncertain: {exc}. Inspect pair_log before retrying.",
                    stderr=self._collect_stderr()) from exc
            self._record_steer(task_id, message_id, message)
            if reader_gen != self._reader_gen and message_id in scope.pending_steers:
                raise _runtime_cli_error(self.spec,
                    "Turn ended while delivering the follow-up; delivery uncertain. Inspect pair_log before retrying.",
                    stderr=self._collect_stderr())
        # Release stdin between frames, including between parallel calls.
        # The pane parses the first phrase. Confirmation goes to main.log.
        notes = ["Follow-up written to the running Claude turn"]
        for use_id, call, _ in calls:
            note = self._background_call(scope, proc, reader_gen, use_id, call)
            if note:
                notes.append(note)
        return task_id, "; ".join(notes)

    def _write_interrupt_nowait(self) -> None:
        """Write the CLI's in-band ``control_request: interrupt`` to stdin and
        return IMMEDIATELY — do NOT wait for the ack.

        v0.10.0 (terminal stop). Unlike ``send_interrupt`` (called from a
        DIFFERENT thread, with a wait loop), this is called from the read-loop
        thread itself; the loop that follows catches the resulting
        ``error_during_execution`` result. Waiting here would deadlock (the same
        thread can't both wait for the ack AND be the one draining stdout for
        it) — Crack A from the v0.10.0 stop-design review. A tiny stdin write
        never blocks (pipe buffer), so there's no deadlock the other way."""
        if not self.is_alive() or self.proc is None or self.proc.stdin is None:
            return
        with self._scope_lock:
            selected = self._current_scope or self._implicit_scope
            if selected is not None:
                selected.begin_stop()
        if selected is None:
            return
        with self._input_lock:
            proc = self.proc
            if proc is None or proc.stdin is None:
                return
            if self._claim_interrupt(expected_scope=selected) is not True:
                return  # already interrupted, or the result is already in
            try:
                self._write_control(proc, self._control_id("int"), "interrupt")
            except (BrokenPipeError, OSError, ValueError):
                pass

    def send(self, message: str, timeout_seconds: int | None = 300,
             on_event: Callable[[dict], None] | None = None,
             should_stop: "Callable[[], bool] | None" = None,
             task_id: str | None = None, note: str | None = None) -> dict[str, Any]:
        """Push a user message; return the result event dict (mirrors --print JSON).

        Augments the result dict with `_log_scope` containing this turn's main.log
        line range and sub-agent log paths — adapter peels those out into SendResult.

        Args:
            timeout_seconds: Hard ceiling on how long to wait for a result event.
                ``None`` means no auto-kill — the read loop will wait indefinitely
                (use ``pair_stop`` for manual cancellation). When set and hit, raises
                ``CommandTimeout`` AND the registry should evict the runtime so we
                don't carry stale stdout into the next turn.
            should_stop: Optional callback polled ~once/sec during the turn
                (v0.10.0 terminal stop). When it returns True (the server's
                marker-check closure found a fresh stop request and has already
                marked the task stopped), we write an in-band interrupt and let
                the loop catch the ack. Default None = no stop polling (zero
                behavior change to existing sends).
            note: v0.25 manager note, appended to what the CLI receives
                (manager_messages.with_note) but not to the main.log line.
        """
        with self.send_lock:
            if not self.is_alive():
                self.start()
            self.last_activity = datetime.utcnow()
            assert self.proc is not None and self.proc.stdin is not None

            # Cross-process correctness: another MCP subprocess may have written T-N
            # entries to main.idx.json since we last touched it. Resync from disk
            # under the (caller's) cross-process file lock so our T-N assignments
            # don't collide with theirs.
            self._main_tool_counter.reload()
            from claude_squared import triage as _triage
            self._triage_mode = _triage.current_mode()

            # v0.12.0: queue FIFO behind any self-woken turn in progress, drain
            # stale stdout, then open this turn's scope atomically w.r.t. the
            # reader's scope transitions. Returns how long we waited + the
            # self-woken turns that completed since the previous send (footer).
            waited_s = self._prepare_solicited_turn(timeout_seconds, should_stop, task_id)
            # pair_queue may have replaced the text while the send waited;
            # the promotion above adopted the record under the control lock
            # and edits are refused from here on. The payload and the [send]
            # line both carry what is delivered.
            delivered = _async_tasks.delivery_message(task_id, message)

            payload_uuid = str(uuid.uuid4())
            payload = self._user_frame(payload_uuid, manager_messages.with_note(delivered, note))
            # Before the write: the CLI's "queued" lifecycle event for this
            # frame can be read before the write call returns.
            with self._scope_lock:
                self._current_scope.payload_uuid = payload_uuid
                self._current_scope.own_uuids.add(payload_uuid)
                self._current_scope.hard_timeout_s = timeout_seconds
            # v0.25: an auto-compaction during this turn may drop a note this
            # send delivered; the runner then stores no "told" key.
            compacted = False
            # Scope cleanup is via the outer try/finally below — every exit path
            # (normal return, CLIError, CommandTimeout, any unhandled exception)
            # is guaranteed to clear ``_current_scope``. Without this, an
            # uncaught exception would leave the scope dangling, and the
            # v0.9.8 evictor (which skips runtimes whose scope is set) would
            # permanently protect a zombie runtime from idle eviction. Crack 1
            # from the v0.9.8 design pass.
            try:
                try:
                    with self._input_lock:
                        self.proc.stdin.write(payload)
                        self.proc.stdin.flush()
                        # v0.24: the send's line, only once the payload is
                        # on the pipe — a failed write raises below and
                        # leaves none. The scope was published before the
                        # write and only this thread's finally clears it, so
                        # the append extends this turn's end_line. Before
                        # input_sent: no steer (which needs it) can log ahead
                        # of it; the reader may already have logged the CLI's
                        # first events, which is harmless. Lock order:
                        # _input_lock -> _main_log_lock, as steer() takes it.
                        self._append_main_log_line(send_log_line(task_id, delivered))
                        with self._scope_lock:
                            self._current_scope.input_sent = True
                except (BrokenPipeError, OSError, ValueError) as e:  # ValueError: a closed file
                    raise _runtime_cli_error(self.spec,
                        f"pair runtime stdin closed: {e}",
                        stderr=self._collect_stderr(),
                    )

                # timeout_seconds=None → no auto-kill ceiling. The read loop still polls
                # every second via the inner queue.get(timeout=1) for liveness; if the
                # subprocess dies we'll detect it. The pair just runs as long as it
                # needs (or until pair_stop is called).
                end: float | None = (time.monotonic() + timeout_seconds) if timeout_seconds is not None else None
                _last_stop_check = 0.0
                while end is None or time.monotonic() < end:
                    with self._scope_lock:
                        steer_error = self._current_scope.steer_error
                    if steer_error is not None:
                        self._stop_for_steer(self._current_scope, "steer stdin write failed; delivery uncertain")
                        raise _runtime_cli_error(self.spec,
                            "Steer delivery uncertain; runtime stopped to discard partial input. "
                            "Inspect pair_log before retrying.", stderr=self._collect_stderr())
                    # v0.10.0 terminal stop: poll the should_stop marker check at
                    # most ~once/sec. On a hit, write the interrupt without
                    # waiting (the loop below catches the ack). should_stop has
                    # already marked the task stopped server-side, so the worker
                    # reports "stopped". Any exception here must NEVER kill the
                    # turn — swallow and keep looping.
                    if should_stop is not None:
                        _now_m = time.monotonic()
                        if _now_m - _last_stop_check >= 1.0:
                            _last_stop_check = _now_m
                            try:
                                if should_stop():
                                    self._write_interrupt_nowait()
                            except Exception:
                                pass
                    try:
                        line = self._stdout_q.get(timeout=1)
                    except queue.Empty:
                        if not self.is_alive():
                            # Race-safe snapshot: a concurrent ``stop()`` / ``evict``
                            # in another thread can null ``self.proc`` between
                            # is_alive returning False and our error construction
                            # (the source of the pre-v0.9.8 opaque "(code ?)"
                            # reports). Capture proc + stderr ONCE here so the
                            # error always carries a concrete code when one exists.
                            proc_snapshot = self.proc
                            returncode = (
                                proc_snapshot.returncode
                                if proc_snapshot is not None else None
                            )
                            stderr_snapshot = self._collect_stderr()
                            code_str = describe_exit_code(
                                returncode, unknown="unknown — runtime cleaned up concurrently")
                            # CRASHED: prefix is the parallel of ORPHANED: —
                            # lets wait.py dispatch "claude.exe died mid-turn"
                            # to exit code 6, distinct from generic work errors
                            # (exit 1). v0.9.8 Bug 4 + Bug 5 fix. No exit_code=
                            # (2026-12-11): the headline names the code, and
                            # CLIError's "(exit N)" suffix would repeat it.
                            raise _runtime_cli_error(self.spec,
                                f"{CRASHED_ERROR_PREFIX}pair runtime exited mid-turn ({code_str})",
                                stderr=stderr_snapshot,
                            )
                        # A refused result must never wait forever on a
                        # frame the CLI went quiet on (the queue is empty,
                        # so nothing else will release it).
                        self._release_quiet_hold()
                        continue
                    try:
                        ev = json.loads(line.strip())
                    except Exception:
                        continue
                    if on_event is not None:
                        try:
                            on_event(ev)
                        except Exception:
                            pass
                    if ev.get("type") == "system" and ev.get("subtype") == "compact_boundary":
                        compacted = True
                    if ev.get("type") == "result":
                        if self.spec.mcp_whitelist:
                            ev["_mcp_servers"] = (self._init_event or {}).get("mcp_servers")
                        self.last_activity = datetime.utcnow()
                        # Record the JSONL mtime AFTER our own write completed —
                        # any future mtime greater than this means SOMEONE ELSE wrote.
                        self._mark_jsonl_seen()
                        # Capture scope BEFORE the finally clears it (we need it
                        # for ev["_log_scope"]).
                        scope = self._current_scope
                        if scope is not None:
                            # Prefer the reader's snapshot (taken the instant the
                            # result was attributed) — by now a self-woken
                            # continuation may already have moved the live fields.
                            snap = scope.result_snapshot or {}
                            if snap.get("_resolved_model"):
                                ev["_resolved_model"] = snap["_resolved_model"]
                            if snap.get("steer_abort"):
                                # An interrupt/error need not consume queued CLI
                                # input. Discard it before releasing the pair lock
                                # so it cannot run as an untracked later turn.
                                self._stop_for_steer(scope, "turn ended before consuming all steers")
                                # The task fails and keeps no reply: point at
                                # any complete one it gave before the follow-up.
                                earlier = "".join(
                                    f" A reply this task gave before is in main.log:"
                                    f"{e['log_line_start']}-{e['log_line_end']}."
                                    for e in snap.get("earlier_responses") or [])
                                raise _runtime_cli_error(self.spec,
                                    "Turn stopped/failed before all steers were consumed; "
                                    "runtime stopped to discard pending input (including background work). "
                                    "Inspect pair_log before retrying." + earlier, stderr=self._collect_stderr())
                            ev["_turn_cost_usd"] = snap.get("turn_cost_usd")
                            if snap.get("attribution_note"):
                                # adapters/claude.py puts it in SendResult.notes.
                                ev["_attribution_note"] = snap["attribution_note"]
                            if snap.get("earlier_responses"):
                                # adapters/claude.py: SendResult.earlier_responses.
                                ev["_earlier_responses"] = snap["earlier_responses"]
                            if scope.steer_count:
                                ev["duration_ms"] = snap.get("duration_ms")
                                ev["permission_denials"] = snap.get("permission_denials")
                            elif snap.get("permission_denials"):
                                # The reader's copy: the same entries as this
                                # line's, stamped with tag and reason (v0.28).
                                ev["permission_denials"] = snap["permission_denials"]
                            ev["_log_scope"] = {
                                "log_path": str(scope.main_log_path),
                                "start_line": scope.start_line,
                                "end_line": snap.get("end_line", scope.end_line),
                                "subagent_logs": list(snap.get("subagent_logs", scope.subagent_logs)),
                                "background_launches": list(
                                    snap.get("background_launches", scope.background_launches)
                                ),
                                "background_launch_ids": list(
                                    snap.get("background_launch_ids", scope.background_launch_ids)
                                ),
                            }
                        # Completed self-woken turns are popped from the spec by
                        # the server's send runner, not carried here (respawn-safe).
                        ev["_self_woken"] = {"waited_s": waited_s}
                        if compacted:
                            ev["_compacted"] = True
                        return ev
                raise CommandTimeout(self.spec.name, timeout_seconds)
            finally:
                # Defensive scope cleanup: clear ``_current_scope`` on EVERY
                # exit path. The v0.9.8 evictor skips runtimes whose scope is
                # set; without this finally, an unhandled exception escaping
                # the read loop would leave the scope dangling and permanently
                # protect a zombie runtime from idle eviction.
                with self._scope_lock:
                    scope, self._current_scope = self._current_scope, None
                    if scope is not None:
                        scope.clear_foreground()
                if scope is not None and scope.result_snapshot is None:
                    # No result reached the reader (timeout, crash, closed
                    # stdin): the activity turn must not stay open forever.
                    exc = sys.exc_info()[1]
                    self._turn_closed(scope.task_id, preview=str(exc or "")[:200], status=(
                        "timeout" if isinstance(exc, CommandTimeout) else
                        "crashed" if str(exc or "").startswith(CRASHED_ERROR_PREFIX) else "failed"))

    def _collect_stderr(self) -> str:
        with self._stderr_lock:
            return "".join(self._stderr_buf[-50:])


class RuntimeRegistry:
    """Process-wide map pair name -> warm runtime.

    v0.16.0: ``_lock`` guards ONLY the map. Stopping a runtime (taskkill up to
    10 s, proc.wait 3 s, activity + registry bookkeeping) happens OUTSIDE it:
    pop under the lock, stop after — every pair's send used to stall behind
    one slow teardown. Lock order: ``_lock`` is a leaf w.r.t. the runtime
    locks (nothing is acquired while it is held).
    """

    def __init__(self, idle_timeout_seconds: int = IDLE_TIMEOUT_SECONDS):
        self._runtimes: dict[str, PairRuntime] = {}
        self._lock = threading.Lock()
        self._idle_timeout = idle_timeout_seconds
        self._evictor: threading.Thread | None = None
        self._stop_evictor = threading.Event()

    def get_or_start(self, spec: PairSpec, adapter: "ClaudeAdapter") -> PairRuntime:
        refuse_if_shutting_down()
        claude_handoff.guard(spec.name)
        # v0.27 belt (the pair lock waits for it): never resume a second CLI
        # while one this process closed for an update is still running.
        if _self_update.closed_runtime_alive(spec.name):
            _self_update.wait_for_closed_runtime(spec.name, 0)
        # v0.18.0: an API pair's key is re-read at every send: a rotated or
        # removed key file respawns the runtime, and the respawn reads the
        # file again (a missing key then refuses the send). Not while work is
        # pending — a respawn would kill it; the new key applies once idle.
        # Decided outside the map lock: pending_work() takes _scope_lock, and
        # _lock is a leaf.
        rotated: PairRuntime | None = None
        if spec.billing == "api":
            with self._lock:
                candidate = self._runtimes.get(spec.name)
            if (candidate is not None and candidate.is_alive()
                    and candidate.key_fingerprint != _current_key_fingerprint()
                    and not candidate.pending_work()):
                rotated = candidate
        old: PairRuntime | None = None
        with self._lock:
            rt = self._runtimes.get(spec.name)
            if rt is not None and rt.is_alive():
                # pair_update evicts only its own process's runtime; a warm one
                # in another process notices a changed spawn field here. Both
                # specs come from the registry, so an unchanged value compares
                # equal (a shape mismatch would respawn — and kill background
                # work — on every send).
                if (any(getattr(rt.spec, f, None) != getattr(spec, f, None)
                        for f in ("session_id",) + SPAWN_PINNED_FIELDS)
                        or rt is rotated):
                    old = self._runtimes.pop(spec.name)
                    rt = None
            if rt is None or not rt.is_alive():
                rt = PairRuntime(spec, adapter)
                self._runtimes[spec.name] = rt
        if old is not None:
            # Stop the old claude before the new one resumes the same session.
            old.stop("the pair's spawn-pinned settings changed (runtime respawned)")
        if not rt.is_alive():
            rt.start()
        return rt

    def claim_turn(self, rt: "WarmRuntime", turn: Any, *, started: bool) -> bool:
        """Reserve a turn on a warm runtime under the map lock (the Codex
        app-server's, or another backend's; Claude's PairRuntime opens its
        own scopes). ``started``: the runtime is already running, so it must
        still be the pair's entry; otherwise no runtime may be registered
        for the pair yet. On success ``rt.begin_turn(turn)`` takes the turn
        and ``rt`` is (re)registered. The caller holds the pair lock and has
        checked its own config and conversation freshness outside this lock."""
        with self._lock:
            refuse_if_shutting_down()
            current = self._runtimes.get(rt.spec.name)
            if current is not (rt if started else None) or rt.busy:
                return False
            rt.begin_turn(turn)
            self._runtimes[rt.spec.name] = rt
            return True

    def get_or_none(self, name: str) -> "PairRuntime | None":
        """Return the existing runtime for ``name`` without spawning one.

        Used by ``pair_stop`` and ``pair_status`` to inspect/operate on a live
        runtime without paying the spawn cost when there isn't one.
        """
        with self._lock:
            return self._runtimes.get(name)

    @staticmethod
    def _stop(rt: "PairRuntime", reason: str | None) -> None:
        # No reason: the plain call (stop()'s own default wording).
        rt.stop(reason) if reason is not None else rt.stop()

    def evict(self, name: str, reason: str | None = None) -> list[dict[str, Any]]:
        """Stop the pair's runtime. Returns the background work that died
        with it (also recorded as lost in the activity file)."""
        with self._lock:
            rt = self._runtimes.pop(name, None)
        if rt is None:
            return []
        self._stop(rt, reason)
        return list(getattr(rt, "last_lost_background", None) or [])

    def retire_if_current(self, name: str, expected: PairRuntime, *, idle_only: bool = False) -> bool:
        """v0.27 self-update: take ``expected`` out of the map WITHOUT stopping
        it (the caller closes its stdin; see PairRuntime.close_stdin). A later
        send for the pair spawns a fresh runtime. app-server handover checks idle
        under the same lock as claim_turn so a busy owner can never retire."""
        with self._lock:
            if self._runtimes.get(name) is not expected:
                return False
            if idle_only and (expected.busy or expected.input_in_use):
                return False
            self._runtimes.pop(name)
        return True

    def evict_if_current(self, name: str, expected: PairRuntime, reason: str | None = None) -> bool:
        """Stop only the runtime selected by the caller, never its replacement."""
        with self._lock:
            if self._runtimes.get(name) is not expected:
                return False
            self._runtimes.pop(name)
        self._stop(expected, reason)
        return True

    def stop_all(self, reason: str | None = None, *, graceful: bool = False) -> bool:
        if graceful:
            # GIL snapshot; never wait for a map lock held by runtime construction.
            # Normal receipts precede delivery; the exit refresh shares one
            # bounded budget and never waits for registry/activity bookkeeping.
            runtimes = list(self._runtimes.values())
            self._stop_evictor.set()
            publishers = []
            deadline = time.monotonic() + .1
            for rt in runtimes:
                if not is_claude_runtime(rt):
                    # No Claude handoff (app-server: Windows closes the job
                    # on exit; POSIX descendants can survive abrupt owner
                    # death).
                    rt.close_stdin()
                    continue
                rt._handed_off = True
                proc = rt.proc
                scope = rt._current_scope
                if scope is None or scope.result_snapshot is not None:
                    scope = rt._implicit_scope
                background = bool(rt._bg_tasks or rt._wake_at is not None)
                if proc is not None and (scope is not None or background):
                    record = rt._handoff_record
                    task_id = scope.task_id if scope is not None else (record or {}).get("task_id")
                    if scope is rt._implicit_scope and rt._implicit_task is not None:
                        task_id = rt._implicit_task.task_id
                    if record is None or record.get("task_id") != task_id:
                        record = {"version": 1, "pair": rt.spec.name, "runtime_pid": proc.pid,
                                  "runtime_started_at": rt._process_started_at,
                                  "server_pid": os.getpid(), "server_started_at": rt._server_started_at,
                                  "session_id": rt.spec.session_id, "cwd": rt.spec.cwd or str(Path.cwd()),
                                  "model": rt.spec.model, "task_id": task_id,
                                  "turn_started_at": (scope.started_at if scope is not None else
                                                      rt.started_at or datetime.utcnow()).isoformat()}
                    if record.get("runtime_started_at") is not None and time.monotonic() < deadline:
                        record = {**record, "owner_exiting": True}
                        def publish(record=record, publisher=claude_handoff.publish):
                            try:
                                publisher(record)
                            except Exception:
                                pass  # the pre-delivery receipt remains usable
                        worker = threading.Thread(target=publish, daemon=True, name="claude-handoff-exit")
                        try:
                            worker.start()
                        except RuntimeError:
                            # Python 3.12+ forbids starting threads in atexit.
                            # The pre-delivery receipt still protects this turn.
                            pass
                        else:
                            publishers.append(worker)
            # Parallel filesystem writes get one shared budget, not N budgets.
            # Normal turns already have a durable receipt; this also covers the
            # narrow self-wake/registration window without delaying host exit.
            for worker in publishers:
                worker.join(timeout=max(0, deadline - time.monotonic()))
            for rt in runtimes:
                if not is_claude_runtime(rt):
                    continue
                proc = rt.proc
                if proc is not None and proc.stdin is not None:
                    try:
                        proc.stdin.close()  # unbuffered FileIO; no wait/tree kill
                    except (OSError, ValueError):
                        pass
            return bool(runtimes)
        with self._lock:
            runtimes = list(self._runtimes.values())
            self._runtimes.clear()
        for rt in runtimes:
            try:
                self._stop(rt, reason)
            except Exception:
                pass
        self._stop_evictor.set()
        return False

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                name: {
                    "alive": rt.is_alive(),
                    "started_at": rt.started_at.isoformat() if rt.started_at else None,
                    "last_activity": rt.last_activity.isoformat(),
                    "persistent": rt.spec.persistent,
                    "model": rt.spec.model,
                    "log_dir": str(rt.log_dir),
                    "kind": rt.kind,
                    "version": getattr(rt, "version", None),
                }
                for name, rt in self._runtimes.items()
            }

    def start_evictor(self) -> None:
        if self._evictor is not None and self._evictor.is_alive():
            return

        def _loop() -> None:
            while not self._stop_evictor.wait(EVICTOR_INTERVAL_SECONDS):
                try:
                    self._evict_idle()
                except Exception:
                    pass

        self._evictor = threading.Thread(target=_loop, daemon=True, name="pair-runtime-evictor")
        self._evictor.start()

    def _evict_idle(self) -> None:
        now = datetime.utcnow()
        cutoff = now - timedelta(seconds=self._idle_timeout)
        ceiling = now - timedelta(seconds=BACKGROUND_EVICT_CEILING_SECONDS)
        to_evict: list[tuple[PairRuntime, str | None]] = []
        with self._lock:
            runtimes = list(self._runtimes.items())
        for name, rt in runtimes:
            # v0.12.0 reaper: a self-woken turn with no log line for a full
            # idle period is finalized as ABANDONED. Its task would
            # otherwise sit "running" forever — the owner is alive, so
            # orphan reaping never touches it — and pair_status would show
            # it in flight indefinitely. Persistent runtimes too. The abort
            # does NOT kill the runtime: if the background work resumes
            # later, a fresh self-woken turn simply opens.
            if (is_claude_runtime(rt) and rt._implicit_scope is not None  # noqa: SLF001
                    and rt._last_log_activity_at is not None  # noqa: SLF001
                    and rt._last_log_activity_at < cutoff):  # noqa: SLF001
                rt._abort_implicit_turn(  # noqa: SLF001
                    f"{_async_tasks.ABANDONED_ERROR_PREFIX}no log activity for "
                    f"{self._idle_timeout}s during a self-woken turn — finalized by "
                    f"the reaper; the pair's background work may still be running",
                    status="failed",
                )
            # v0.9.8: skip runtimes that are mid-turn. The pre-v0.9.8
            # evictor was the root cause of the "exited mid-turn (code ?)"
            # cluster — ``last_activity`` was only bumped at send entry
            # and result, so a turn lasting >10 min looked idle and got
            # taskkill'd. Four real failures observed in one week, all
            # between 10:21 and 10:54 (matching IDLE_TIMEOUT_SECONDS=600s
            # + the 60s evictor cycle).
            #
            # Two protections, belt-and-suspenders:
            #   1. ``_current_scope`` is set for the duration of any turn
            #      (cleared by send's try/finally on EVERY exit path) →
            #      this is the primary signal. GIL makes the attribute
            #      read atomic; worst case is one cycle of lag.
            #   2. ``last_activity`` is now also bumped on every log line
            #      via ``_append_main_log_line``, so a turn that produces
            #      log activity won't look idle even if scope is somehow
            #      stale. Defense in depth (Crack 3 from design pass).
            #
            # Trade-off: a genuinely wedged turn (claude.exe stuck in an
            # infinite loop with no output) will no longer be auto-rescued
            # at 10 min. ``hard_timeout_seconds`` (None by default) or
            # explicit ``pair_stop`` are the intended recovery paths;
            # ``pair_status`` reports likely-hung at 120s+.
            if rt.busy:
                continue
            # v0.16.0: death and the background ceiling are checked BEFORE the
            # persistence exemption — a crashed persistent runtime used to
            # keep its background "pending" forever (anvil review,
            # 2026-09-25; the reader's EOF records the loss too).
            if not rt.is_alive():
                to_evict.append((rt, "the pair's claude process had already exited"))
                continue
            if rt.pending_work():
                # v0.16.0: evicting tree-kills the background work (and the
                # pair would never wake for it) — never. After a full day
                # with no log line at all the completion event was probably
                # missed, but a timeout doesn't establish that the work
                # ended: the entries are flagged stale ("unknown" to every
                # reader) and stay protected, persistent or not (critic,
                # 2026-09-25). A persistent runtime with nothing pending is
                # never idle-evicted either.
                if (is_claude_runtime(rt) and rt.pending_background_tasks()
                        and rt.last_activity < ceiling):
                    rt.mark_background_stale(
                        f"no log activity for {BACKGROUND_EVICT_CEILING_SECONDS // 3600} h with "
                        f"background work still pending — it may already have finished (no "
                        f"completion event seen)")
                continue
            if rt.spec.persistent:
                continue
            if rt.last_activity < cutoff:
                to_evict.append((rt, None))
        for rt, reason in to_evict:
            if not is_claude_runtime(rt):
                with self._lock:
                    if (self._runtimes.get(rt.spec.name) is not rt or rt.busy
                            or (rt.is_alive() and (rt.spec.persistent or rt.last_activity >= cutoff))):
                        continue
                    self._runtimes.pop(rt.spec.name)
                rt.stop()
            else:
                self.evict_if_current(rt.spec.name, rt, reason)


_REGISTRY: RuntimeRegistry | None = None


def handoff_work_pending(name: str) -> bool:
    """Lock-free, conservative snapshot for receipt retention on task completion.
    The reader also finalizes tasks, so this must not take a lock held by stop
    while awaiting that reader. Shutdown rechecks the same pending-work fields.
    """
    rt = _REGISTRY._runtimes.get(name) if _REGISTRY is not None else None
    return rt is not None and (rt.background_pending or rt.implicit_turn_open)


# v0.18.0 (Incident 2026-10-04, fix A): set FIRST by the exit handler. Stopping
# the runtimes releases a send queued behind a self-woken turn; it used to
# spawn a fresh runtime inside the exiting server (which died before the
# message was written) and the successor reaped the task as ORPHANED "may have
# completed". Now every spawn refuses and the send fails as NOT DELIVERED.
_SHUTTING_DOWN = threading.Event()
_FAST_CLAUDE_SHUTDOWN = threading.Event()


def shutting_down() -> bool:
    return _SHUTTING_DOWN.is_set()


def refuse_if_shutting_down() -> None:
    """Raise ServerShuttingDown (NOT DELIVERED) once the exit handler began."""
    if _SHUTTING_DOWN.is_set():
        raise ServerShuttingDown()


def _shutdown_runtimes() -> None:
    """2026-11-10 probes: a busy runtime finishes after parent death, but the
    host kills the whole tree if this server lingers 300 ms after stdin EOF.
    Durable receipts precede delivery; leave slow reconciliation to successors.
    """
    _SHUTTING_DOWN.set()
    if _REGISTRY is not None:
        if _REGISTRY.stop_all("the owning MCP process exited", graceful=True):
            _FAST_CLAUDE_SHUTDOWN.set()
            return
    _activity.shutdown()


class _EofInput(io.RawIOBase):
    def __init__(self, raw):
        self.raw = raw

    def readable(self):
        return True

    def fileno(self):
        return self.raw.fileno()

    def readinto(self, buffer):
        count = self.raw.readinto(buffer)
        if count:
            # v0.27: a request read but not yet dispatched still counts as
            # activity for the self-update exit gate.
            _self_update.note_input()
        if count == 0 and len(buffer):
            _shutdown_runtimes()
            if _FAST_CLAUDE_SHUTDOWN.is_set():
                # Async tool/executor teardown and other atexit hooks may wait
                # for the very turn we are handing off. No model work is killed.
                os._exit(0)
        return count

    def close(self):
        self.raw.close()
        super().close()


def install_stdin_eof_exit():
    """Own a duplicate of stdin before FastMCP wraps it (works with SDK 1/2).
    The SDK sees a non-standard fd and cannot bypass our EOF reader by duping 0.
    """
    original = sys.stdin
    raw = os.fdopen(os.dup(original.fileno()), "rb", buffering=0)
    # SDK 2 normally diverts fd 0 itself. Our private stream bypasses that
    # claim, so retain its protection: unrelated child commands inherit EOF,
    # never the manager's JSON-RPC pipe.
    null = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(null, original.fileno())
    finally:
        os.close(null)
    def rebind():
        if os.name == "nt":
            import ctypes
            import msvcrt
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.SetStdHandle.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
            kernel.SetStdHandle(-10 & 0xffffffff, msvcrt.get_osfhandle(original.fileno()))
    rebind()
    wrapped = io.TextIOWrapper(io.BufferedReader(_EofInput(raw)), encoding="utf-8")
    sys.stdin = wrapped
    def restore():
        # SDK 1's temporary TextIOWrapper can close our buffer during teardown.
        # EOF has already arrived; restoring a closed descriptor must not turn
        # an otherwise clean server exit into an exception.
        if not raw.closed:
            os.dup2(raw.fileno(), original.fileno())
            rebind()
        sys.stdin = original
        try:
            wrapped.close()
        except (OSError, ValueError):
            pass
    return restore


_EXIT_HOOK_LOCK = threading.Lock()
_EXIT_HOOKED = [False]


def install_exit_handler() -> None:
    """Register THE owner-exit handler. Explicit stops/evictions remain hard
    stops; graceful Claude handoff defers bookkeeping to the successor."""
    with _EXIT_HOOK_LOCK:
        if not _EXIT_HOOKED[0]:
            _EXIT_HOOKED[0] = True
            atexit.register(_shutdown_runtimes)


def append_send_log_line(pair_name: str, task_id: str | None, message: str,
                         started: datetime | None = None) -> None:
    """v0.24: log a send delivered OUTSIDE the warm runtime (a Claude per-call
    override's one-shot process). If this process holds a runtime for the
    pair, write through it: it counts main.log's lines once at start and
    slices every later turn's range from that counter, so a bare append would
    shift the ranges of its next turns by one. Never creates a registry (no
    registry, no runtime to keep in step). Best-effort, never raises."""
    _append_pair_log_line(pair_name, lambda: send_log_line(task_id, message, started))


def append_main_log_line(pair_name: str, line: str) -> None:
    """Append one ready-made line to a pair's main.log (pair_queue's
    ``[queue-edit …]`` / ``[queue-cancel …]``); same path and guarantees as
    append_send_log_line. Through this process's runtime when it holds one,
    so its counter stays exact; a runtime in another process recounts at its
    next turn's open (PairRuntime._resync_main_log_locked)."""
    _append_pair_log_line(pair_name, lambda: line)


def append_send_failed_log_line(pair_name: str, task_id: str | None,
                                error: BaseException | str) -> None:
    """Log that a send whose ``[send]`` line was written then failed
    (send_failed_log_line); same path and guarantees as append_send_log_line."""
    _append_pair_log_line(pair_name, lambda: send_failed_log_line(task_id, error))


def append_send_stopped_log_line(pair_name: str, task_id: str | None,
                                 error: BaseException | str | None = None) -> None:
    """Log that pair_stop stopped a send whose ``[send]`` line was written
    (send_stopped_log_line); same path and guarantees as append_send_log_line."""
    _append_pair_log_line(pair_name, lambda: send_stopped_log_line(task_id, error))


def _append_pair_log_line(pair_name: str, make_line: Callable[[], str]) -> None:
    try:
        line = make_line()
        reg = _REGISTRY
        rt = reg.get_or_none(pair_name) if reg is not None else None
        if rt is not None:
            rt._append_main_log_line(line)
            return
        log_dir = logs_dir() / pair_name
        log_dir.mkdir(parents=True, exist_ok=True)
        append_main_log(log_dir / "main.log", line)
    except Exception:
        pass


def registry() -> RuntimeRegistry:
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = RuntimeRegistry(idle_timeout_seconds=IDLE_TIMEOUT_SECONDS)
        _REGISTRY.start_evictor()
        install_exit_handler()
    return _REGISTRY
