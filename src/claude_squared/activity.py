"""Pair activity files (v0.16.0): what a pair is doing right now, readable
from any process — including the stdlib-only ``wait.py``.

Why: pending background tasks (``PairRuntime._bg_tasks``) and self-woken
turns lived only in the owning MCP process's memory. wait.py and every other
MCP process could only guess from task files, so "is this pair done?" had no
honest answer while background work was out (v0.16 design, 2026-09-25).

Layout, under ``~/.claude/pairs`` (``$CLAUDE_HOME/pairs``):

    activity/<pair>/<pid>.json   one file per (pair, owner process). Only that
                                 process writes it while it lives; readers
                                 MERGE all of a pair's files.
    activity/<pair>/pair.json    per-pair durable facts (the CLI-reported
                                 context window), any process may rewrite it.
    activity_owners/<pid>.json   beacon: "this process writes activity v1".
                                 A live task owner WITHOUT one is a pre-0.16
                                 process whose activity is invisible, so the
                                 view says "unknown", never "idle".

One file per owner, not per pair: two MCP processes can each hold a runtime
for the same pair (each has its own RuntimeRegistry; ``_PairLock`` serializes
sends, not runtime lifetime). A single shared file would be last-writer-wins
and erase the other process's pending background (historian, 2026-09-25).

Writer API — both backends (Claude runtime reader thread, Codex exec loop)::

    w = activity.writer(pair, backend)          # process-wide, one per pair
    w.turn_opened(task_id, kind)                # "send" | "self_woken" | "compact" | ...
                                                # every kind but "self_woken" starts a
                                                # new window (the caller's solicitation)
    w.turn_closed(task_id, status=, preview=, triage_pending=)  -> window_turns entry
    w.background_started(task_id, kind, description)
    w.background_finished(task_id, status)      # no turn open -> bounded wake_pending
    w.expect_wake(task_id=None)                 # a turn is starting with none open
    w.refresh_wake() / w.clear_wake()           # still coming / resolved without a turn
    w.lose_background(reason, task_ids=None)    -> the lost entries (runtime killed)
    w.mark_background_stale(reason)             # no completion for 24 h: "unknown", kept
                                                # (the Claude runtime passes gen= to the
                                                # background/wake calls: its generation)
    w.note_context(used, window, window_source=, source=)
    w.note_reported_window(tokens, model_key=, model=, source=)
    w.note_compaction(trigger, pre=, post=)
    w.set_triage(task_id, triage_dict)          # self-woken interim classifier result
    w.pending_background() / w.snapshot() / w.flush(timeout)

Module level: ``announce()`` (MCP startup: write the beacon), ``sweep()``
(startup: mark dead owners' files, drop old ones), ``shutdown(reason)``
(atexit: remaining background -> lost, state "exited", synchronous flush),
``touch(pair)`` (a task was created: make sure the file exists),
``mutation_seq(pair)`` (the watermark a finishing task is stamped with),
``forget(pair)`` (pair_forget: a "forgotten" tombstone), ``view(pair)`` /
``pair_activity_view(...)``
(the merged reader view), ``reported_window(pair, model_key)``.

Threading contract. Every ``ActivityWriter`` mutator only changes memory under
the writer's own lock and pokes the flusher: no file I/O, no other lock taken
while it is held. That lock is a LEAF, so mutators are safe from the runtime's
reader thread and from under ``_scope_lock`` / ``_promote_lock`` (the reader
must never block on disk — HANDOFF lock order). One daemon flusher thread per
process writes dirty files: turn / background / wake / compaction / triage
changes immediately, context-only changes at most once per
``LAZY_WRITE_INTERVAL_S``. File writes are atomic (unique tmp + replace, with
``async_tasks._save``'s PermissionError retry for Windows readers). A file's
writes are serialized by the writer's ``_io_lock`` (flusher vs ``flush()``),
taken only on I/O threads, always before the leaf lock. ``forget()`` takes
``_WRITERS_LOCK`` -> leaf to retire a writer, and writes the tombstone after
releasing both; nothing takes ``_WRITERS_LOCK`` while holding a writer lock.

The reader half between the BEGIN/END markers below is stdlib-only and
Python 3.7-compatible because wait.py embeds it verbatim;
tests/test_activity.py fails if the two copies drift.
"""

from __future__ import annotations

import copy
import threading
import uuid

from claude_squared import __version__ as _PACKAGE_VERSION
from claude_squared.registry import claude_home, pairs_dir


# ---- BEGIN STDLIB ACTIVITY VIEW ----
# Everything from here to the END marker is embedded verbatim in wait.py
# (stdlib only, Python >= 3.7, no names from outside this block). Helpers are
# prefixed _av_ so they cannot clash with wait.py's own functions.
import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ACTIVITY_SCHEMA_VERSION = 1
# Mirror of async_tasks.SELF_WOKEN_MESSAGE_PREFIX.
_AV_SELF_WOKEN_PREFIX = "<self-woken turn>"
# Process creation times recorded by an owner and re-read by a reader come
# from the same OS counter; anything beyond this is a different process
# that reused the PID.
_AV_START_TOLERANCE_S = 2.0
# How far back a task counts when looking for live pre-0.16 owners (the same
# 24 h the design uses as the background-work ceiling).
_AV_OWNER_LOOKBACK_S = 24 * 3600
# Codex detach contract (HANDOFF "v0.16.0" Codex detach contract): an
# events file written this recently proves a detached turn is still active.
_AV_EVENTS_GRACE_S = 2.0
_AV_K32 = []


def _av_now():
    return datetime.now(timezone.utc)


def _av_iso(dt):
    return dt.isoformat(timespec="milliseconds")


def _av_parse(ts):
    """ISO string -> aware UTC datetime, or None. Task files store NAIVE UTC
    (datetime.utcnow().isoformat()); activity files store aware UTC."""
    if not isinstance(ts, str) or not ts:
        return None
    s = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _av_kernel32():
    if not _AV_K32:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        _AV_K32.append((ctypes, wintypes, k32))
    return _AV_K32[0]


def _av_darwin_started(pid):
    """macOS process start time (epoch seconds) via sysctl(KERN_PROC_PID) —
    kinfo_proc begins with kp_proc.p_starttime (a struct timeval), the field
    psutil reads too. None when unavailable or the PID doesn't exist (v0.16.1:
    macOS had no creation time at all, so identity checks read live
    processes as gone)."""
    try:
        import ctypes
        import ctypes.util
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.dylib", use_errno=True)
        libc.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                                ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
        mib = (ctypes.c_int * 4)(1, 14, 1, int(pid))  # CTL_KERN, KERN_PROC, KERN_PROC_PID
        size = ctypes.c_size_t(0)
        if libc.sysctl(mib, 4, None, ctypes.byref(size), None, 0) != 0 or size.value < 16:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 4, buf, ctypes.byref(size), None, 0) != 0 or size.value < 16:
            return None  # a missing PID answers with an empty buffer
        sec = int.from_bytes(buf.raw[0:8], sys.byteorder, signed=True)
        usec = int.from_bytes(buf.raw[8:12], sys.byteorder, signed=True)
        return sec + usec / 1000000.0 if sec > 0 else None
    except Exception:
        return None

def _av_proc(pid):
    """(alive, started_at) for a PID. alive is True/False, or None when the OS
    won't say (access denied: the process exists). started_at is the process
    creation time as epoch seconds, or None when unavailable (no PID-reuse
    guard then). Windows asks GetExitCodeProcess too: OpenProcess alone
    succeeds on an exited process whose handle someone still holds."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False, None
    if sys.platform == "win32":
        try:
            ctypes, wintypes, k32 = _av_kernel32()
            h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return (None if ctypes.get_last_error() == 5 else False), None
            try:
                code = wintypes.DWORD()
                alive = True
                if k32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value != 259:
                    alive = False  # 259 = STILL_ACTIVE
                times = [wintypes.FILETIME() for _ in range(4)]
                started = None
                if k32.GetProcessTimes(h, *[ctypes.byref(t) for t in times]):
                    ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
                    started = ticks / 1e7 - 11644473600.0  # FILETIME epoch is 1601
                return alive, started
            finally:
                k32.CloseHandle(h)
        except Exception:
            return None, None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False, None
    except OSError:
        return None, None
    if sys.platform == "darwin":
        return True, _av_darwin_started(pid)
    started = None
    try:  # Linux: /proc/<pid>/stat field 22 = start time in clock ticks since boot
        with open("/proc/%d/stat" % pid) as f:
            raw = f.read()
        ticks = int(raw[raw.rindex(")") + 2:].split()[19])
        with open("/proc/stat") as f:
            btime = [int(line.split()[1]) for line in f if line.startswith("btime")][0]
        started = btime + ticks / float(os.sysconf("SC_CLK_TCK"))
    except Exception:
        started = None
    return True, started


def _av_owner_alive(pid, recorded_started_at):
    """An activity owner is alive if its PID is (or may be) alive AND, when both
    creation times are known, it is the same process that wrote the file."""
    alive, started = _av_proc(pid)
    if alive is False:
        return False
    if (isinstance(recorded_started_at, (int, float)) and started is not None
            and abs(started - recorded_started_at) > _AV_START_TOLERANCE_S):
        return False  # PID reused by a different process
    return True


def _av_task_owner_alive(pid, task_started):
    """A task file records no owner creation time, but a process created
    AFTER the task started cannot be its owner (PID reuse)."""
    alive, started = _av_proc(pid)
    if alive is False:
        return False
    if (task_started is not None and started is not None
            and started > task_started.timestamp() + _AV_START_TOLERANCE_S):
        return False
    return True


def _av_read_json(path, attempts=3):
    """(data, error). error == "missing" when the file is gone. Retries: a
    Windows reader can collide with the writer's replace."""
    err = None
    for i in range(attempts):
        try:
            with open(str(path), "r", encoding="utf-8") as f:
                return json.load(f), None
        except FileNotFoundError:
            return None, "missing"
        except (OSError, ValueError) as exc:
            err = "%s: %s" % (type(exc).__name__, exc)
            time.sleep(0.02 * (i + 1))
    return None, err


def _av_owner_files(pairs_dir, pair):
    d = Path(pairs_dir) / "activity" / pair
    try:
        names = sorted(os.listdir(str(d)))
    except OSError:
        return []
    return [d / n for n in names if n.endswith(".json") and n[:-5].isdigit()]


def _av_task_summary(data):
    msg = data.get("message")
    return {
        "task_id": data.get("task_id"),
        "pair": data.get("pair_name"),
        "status": data.get("status"),
        "owner_pid": data.get("owner_pid"),
        "child_pid": data.get("child_pid"),
        "child_started_at": data.get("child_started_at"),
        "events_path": data.get("events_path"),
        "codex_runtime": data.get("codex_runtime"),
        "claude_handoff_path": data.get("claude_handoff_path"),
        "queued": bool(data.get("queued")),
        "started_at": data.get("started_at"),
        "finished_at": data.get("finished_at"),
        "activity_seq": data.get("activity_seq"),
        "self_woken": isinstance(msg, str) and msg.startswith(_AV_SELF_WOKEN_PREFIX),
    }


def _av_scan_tasks(pairs_dir, cache=None):
    """Summaries of every task file. ``cache`` (a dict the caller keeps across
    polls) maps path -> (mtime_ns, size, summary) so a long-lived watcher only
    re-reads files that changed — the async dir holds every task ever."""
    d = Path(pairs_dir) / "async"
    out = []
    try:
        entries = list(os.scandir(str(d)))
    except OSError:
        return out
    seen = set()
    for e in entries:
        if not e.name.endswith(".json") or e.name.startswith("."):
            continue
        try:
            st = e.stat()
        except OSError:
            continue
        seen.add(e.path)
        hit = cache.get(e.path) if cache is not None else None
        if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            out.append(hit[2])
            continue
        data, _err = _av_read_json(e.path, attempts=2)
        if not isinstance(data, dict):
            continue
        summary = _av_task_summary(data)
        if cache is not None:
            cache[e.path] = (st.st_mtime_ns, st.st_size, summary)
        out.append(summary)
    if cache is not None:
        for k in [k for k in cache if k not in seen]:
            cache.pop(k, None)
    return out


def _av_events_active(events_path, now):
    """The detach contract's second liveness proof: the turn's events file
    was written within the last _AV_EVENTS_GRACE_S seconds."""
    if not isinstance(events_path, str) or not events_path:
        return False
    try:
        mtime = os.stat(events_path).st_mtime
    except OSError:
        return False
    return now.timestamp() - mtime <= _AV_EVENTS_GRACE_S


def _av_beacon_ok(pairs_dir, pid):
    data, _err = _av_read_json(Path(pairs_dir) / "activity_owners" / ("%d.json" % pid))
    if not isinstance(data, dict):
        return False
    return _av_owner_alive(pid, data.get("owner_started_at"))


def claude_handoff_view(pairs_dir, pair):
    """Stdlib receipt view, also embedded in wait.py. Unknown identity blocks
    a replacement just like a live child; only proven death/reuse releases it."""
    if not isinstance(pair, str) or pair in ("", ".", "..") or any(c in pair for c in ("/", chr(92), ":", chr(0))):
        return None
    path = Path(pairs_dir) / "handoff" / (pair + ".json")
    try:
        path.stat()
    except FileNotFoundError:
        return None
    except OSError:
        return {"path": str(path), "invalid": True, "alive": True}
    data, err = _av_read_json(path, attempts=1)
    if err == "missing":
        return None
    if not isinstance(data, dict) or data.get("version") != 1:
        return {"path": str(path), "invalid": True, "alive": True}
    pid, expected = data.get("runtime_pid"), data.get("runtime_started_at")
    def component(value):
        return (isinstance(value, str) and value not in ("", ".", "..")
                and not any(c in value for c in ("/", chr(92), ":", chr(0))))
    if (data.get("pair") != pair or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0
            or not isinstance(expected, (float, int)) or isinstance(expected, bool)
            or not math.isfinite(expected) or expected <= 0
            or not component(data.get("session_id"))
            or (data.get("task_id") is not None and not component(data.get("task_id")))
            or not isinstance(data.get("cwd"), str) or not data["cwd"]
            or not isinstance(data.get("server_pid"), int) or data["server_pid"] <= 0):
        return {"path": str(path), "invalid": True, "alive": True}
    alive, born = _av_proc(pid)
    matches = born is None or abs(born - expected) < .001
    server_alive, server_born = _av_proc(data.get("server_pid"))
    expected_server = data.get("server_started_at")
    # A reused owner PID must not make us ignore a still-live child receipt.
    # Unconfirmed ownership is conservative: wait for the receipt to retire.
    server_live = (server_alive is True and server_born is not None
                   and isinstance(expected_server, (int, float)) and abs(server_born - expected_server) < .001)
    return {**data, "path": str(path), "alive": alive is not False and matches,
            "detached": not server_live or bool(data.get("owner_exiting")),
            "identity_unknown": alive is None or born is None}


def claude_handoff_matches(record, task):
    if not record:
        return False
    if record.get("invalid") or record.get("task_id") == task.get("task_id"):
        return True
    # A self-wake can start just before its async registration finishes. The
    # bounded exit publisher has the scope timestamp even without the task ID.
    start, boundary = _av_parse(task.get("started_at")), _av_parse(record.get("turn_started_at"))
    return (record.get("task_id") is None and task.get("owner_pid") == record.get("server_pid")
            and not task.get("queued") and start is not None and boundary is not None and start >= boundary)


def _av_dead_owner_state(data, pid):
    """What an owner that died without closing its file left behind, as the
    sweep persists it: pending background -> background_lost, an open turn ->
    a window_turns entry, no wake. Pure: returns a new dict."""
    d = json.loads(json.dumps(data))
    at = d.get("updated_at") or _av_iso(_av_now())
    if isinstance(d.get("turn"), dict) and d["turn"].get("runtime") == "appserver":
        why = "app-server lost its owner. Check for surviving commands. Conversation intact. Check partial work, then resend."
    elif d.get("backend") == "codex":
        why = ("owner MCP process (PID %d) died — the codex turn may continue detached "
               "(see its task's state)" % pid)
    elif d.get("backend") in (None, "claude"):
        why = ("owner MCP process (PID %d) died — the pair's claude process may have finished "
               "this unobserved; check pair_transcript" % pid)
    else:
        why = ("owner MCP process (PID %d) died — the turn died with it; the conversation is "
               "intact, check partial work, then resend" % pid)
    lost = d.setdefault("background_lost", [])
    for b in d.get("background") or []:
        rec = dict(b)
        rec.update({"reason": why, "at": at, "synthesized": True})
        lost.append(rec)
    d["background"] = []
    turn = d.get("turn")
    if isinstance(turn, dict):
        rec = dict(turn)
        rec.update({"ended_at": None, "status": "owner_died", "note": why, "bg_pending_after": 0,
                    "interim": False, "preview": "", "triage": None})
        d.setdefault("window_turns", []).append(rec)
    d["turn"] = None
    d["wake_pending"] = None
    d["state"] = "dead"
    d["closed_at"] = at
    d["closed_reason"] = why
    return d


# Auto-compaction fired at 967-971k of a 1M window on Opus 5 / 5.5, in both
# "1m" and "default" pairs (2026-09 measurements): window - 30k. Unmeasured
# for 200k windows — the same margin is an estimate there.
_AV_COMPACT_MARGIN = 30000


def compaction_point(window, backend="claude", auto_compact_token_limit=None):
    """Estimated context size at which the CLI auto-compacts, or None (also
    for a backend with no estimate here: no alert rather than Claude's)."""
    if backend == "antigravity":
        # agy's auto-compaction point is unknown (compaction is manager-driven):
        # alert against the real window it reports.
        return window if isinstance(window, int) and window > 0 else None
    if backend not in ("claude", "codex"):
        return None
    if backend == "codex":
        if not isinstance(window, int) or window <= 0:
            return None
        if isinstance(auto_compact_token_limit, int) and auto_compact_token_limit > 0:
            return min(window, auto_compact_token_limit)
        return int(window * 0.9)
    if not isinstance(window, int) or window <= _AV_COMPACT_MARGIN:
        return None
    return window - _AV_COMPACT_MARGIN


def context_alert_threshold(window, headroom=None, backend="claude", auto_compact_token_limit=None,
                            alert_at=None):
    """Context size at which to alert: ``headroom`` tokens before the
    estimated compaction point, so a real turn still fits (default
    max(15% of the window, 40k) — the pair_settings default
    ``context_alert_headroom`` overrides it). A pair's own ``alert_at``
    (``PairSpec.context_alert_at``, absolute tokens) wins when it comes
    first — capped at the global level, so a smaller window or a misjudged
    value still alerts before auto-compaction. A global headroom larger than
    the window leaves a level of 0 (never crossed); the pair's value is then
    capped at the compaction point instead, so it still works. None when the
    window is unknown."""
    point = compaction_point(window, backend, auto_compact_token_limit)
    if point is None:
        return None
    if not isinstance(headroom, int) or headroom < 0:
        headroom = max(int(window * 0.15), 40000)
    level = max(0, point - headroom)
    if isinstance(alert_at, int) and not isinstance(alert_at, bool) and alert_at > 0:
        return min(alert_at, level if level > 0 else point)
    return level


def pair_activity_view(pairs_dir, pair, now=None, grace_seconds=5.0,
                       task_cache=None, live_states=None):
    """Merged, read-only view of one pair across every owner process.

    ``verdict``: "busy" (a turn is open, background is pending, a wake-up is
    expected, or a task is running/queued/detached), "unknown" (nothing busy
    is visible, but part of the pair can't be seen or hasn't resolved: a
    pre-0.16 owner, an unreadable file, a live owner of a recent task with no
    activity file for this pair or whose file lags that task, a wake-up past
    its deadline that no turn has resolved, or background with no completion
    event for 24 h), "settling" (quiet for less than ``grace_seconds``), or
    "idle". A deadline limits how long something counts as busy; it never
    establishes that work ended — only evidence does (a turn opens or
    closes, the runtime dies, the owner clears it). ``reasons`` says why for
    busy/unknown; ``notes`` carries non-blocking facts (dead owners, orphaned
    tasks). The window lists (window_turns, background_finished,
    background_lost, compactions) hold only entries since the latest
    solicited send across all owners; ``losses`` is every background_lost
    entry still on file, unfiltered — a loss recorded just before a new
    window opens (a forced compact) must still reach a watcher.
    ``wake_stale`` lists wake-ups past their deadline (``wake_pending`` only
    live ones); ``background`` entries carry ``stale`` once past 24 h.
    ``quiet_since`` / ``quiet_for_s`` are set for "unknown" too.
    ``live_states`` maps pid -> in-memory state (the caller's own writer,
    fresher than its file; its ``published_seq`` says how much of it is on
    disk). Never writes anything.
    """
    now = now or _av_now()
    pairs_dir = Path(pairs_dir)
    live_states = live_states or {}
    view = {
        "version": ACTIVITY_SCHEMA_VERSION, "pair": pair, "now": _av_iso(now),
        "verdict": "idle", "reasons": [], "notes": [], "owners": [],
        "turns": [], "background": [], "wake_pending": [], "wake_stale": [], "running_tasks": [],
        "context": None, "reported_window": None, "window_started_at": None,
        "window_turns": [], "background_finished": [], "background_lost": [],
        "compactions": [], "losses": [], "quiet_since": None, "quiet_for_s": None,
        "context_previous_session": False,
    }
    busy, unknown, notes, quiet = [], [], [], []
    # 0.23.1: a context figure names the session it measured; one from a
    # session the pair no longer uses (pair_clear rotated it) is skipped.
    # Figures without a session id (older servers) are kept.
    reg, reg_err = _av_read_json(pairs_dir / "registry.json", attempts=2)
    entry = ((reg.get("pairs") or {}).get(pair) if isinstance(reg, dict)
             and isinstance(reg.get("pairs"), dict) else None)
    current_sid = entry.get("session_id") if isinstance(entry, dict) else None
    # An unreadable registry can't confirm any session: skip tagged figures
    # rather than risk a cleared one (a missing file — no registry at all —
    # keeps them).
    unconfirmed = current_sid is None and reg_err not in (None, "missing")
    skipped_ctx = False
    handoff = claude_handoff_view(pairs_dir, pair)
    view["claude_handoff"] = handoff
    if handoff and handoff.get("detached") and handoff.get("alive"):
        busy.append("finishing after a host restart; receipt %s" % handoff["path"])
    owners = []
    seen = set()
    for path in _av_owner_files(pairs_dir, pair):
        pid = int(path.name[:-5])
        seen.add(pid)
        if pid in live_states:
            data, err = live_states[pid], None
        else:
            data, err = _av_read_json(path)
        if data is None and err == "missing":
            continue
        if not isinstance(data, dict) or data.get("version") != ACTIVITY_SCHEMA_VERSION:
            why = err or "schema version %r, this reader knows %d" % (
                data.get("version") if isinstance(data, dict) else None, ACTIVITY_SCHEMA_VERSION)
            view["owners"].append({"pid": pid, "status": "unreadable", "error": why})
            unknown.append("activity of PID %d can't be read (%s)" % (pid, why))
            continue
        status = data.get("state") or "live"
        if status == "live" and not _av_owner_alive(pid, data.get("owner_started_at")):
            if handoff and handoff.get("server_pid") == pid:
                status = "finishing"  # successor reconciliation owns the final outcome
            else:
                status = "died"
                data = _av_dead_owner_state(data, pid)
                notes.append("owner PID %d died without closing its activity" % pid)
        owners.append((pid, status, data))
    for pid, data in live_states.items():
        if pid not in seen and isinstance(data, dict):
            owners.append((pid, data.get("state") or "live", data))
    for pid, status, d in owners:
        view["owners"].append({"pid": pid, "status": status, "backend": d.get("backend"),
                               "updated_at": d.get("updated_at"),
                               "package_version": d.get("package_version")})

    starts = [_av_parse(d.get("window_started_at")) for _p, _s, d in owners]
    starts = [s for s in starts if s is not None]
    wstart = max(starts) if starts else None
    view["window_started_at"] = _av_iso(wstart) if wstart is not None else None

    def _in_window(ts):
        if wstart is None:
            return True
        t = _av_parse(ts)
        return t is not None and t >= wstart

    ctx_best = None
    list_keys = (("window_turns", "started_at"), ("background_finished", "ended_at"),
                 ("background_lost", "at"), ("compactions", "at"))
    published = {}  # live owner pid -> the mutation seq its published state reached
    births = {}     # live owner pid -> its process creation time
    for pid, status, d in owners:
        lt = _av_parse(d.get("last_transition_at"))
        if lt is not None:
            quiet.append(lt)
        if status == "live":
            published[pid] = d.get("published_seq", d.get("mut_seq"))
            births[pid] = d.get("owner_started_at")
            turn = d.get("turn")
            if isinstance(turn, dict):
                view["turns"].append(dict(turn, pid=pid))
                busy.append("turn open in PID %d (%s, task %s, since %s)" % (
                    pid, turn.get("kind"), str(turn.get("task_id"))[:8], turn.get("started_at")))
            bg = [b for b in (d.get("background") or []) if isinstance(b, dict)]
            for b in bg:
                view["background"].append(dict(b, pid=pid))
            fresh = [b for b in bg if not b.get("stale")]
            if fresh:
                busy.append("%d background task(s) pending in PID %d (%s)" % (
                    len(fresh), pid, ", ".join(str(b.get("kind")) for b in fresh)))
            if len(fresh) < len(bg):
                unknown.append("%d background task(s) in PID %d have had no completion event "
                               "for 24 h — they may have finished unseen, or still be running"
                               % (len(bg) - len(fresh), pid))
            wake = d.get("wake_pending")
            if isinstance(wake, dict):
                until = _av_parse(wake.get("until"))
                if until is not None and until > now:
                    view["wake_pending"].append(dict(wake, pid=pid))
                    busy.append("wake-up pending in PID %d (background finished %s; the pair "
                                "should resume by %s)" % (pid, wake.get("since"), wake.get("until")))
                elif until is not None:
                    # Past its deadline but never resolved: unknown until a
                    # turn opens, the runtime dies or the owner clears it.
                    view["wake_stale"].append(dict(wake, pid=pid))
                    quiet.append(until)
                    unknown.append("a wake-up announced in PID %d at %s never started (nothing "
                                   "seen since %s) — the pair may still resume"
                                   % (pid, wake.get("since"), wake.get("until")))
        for key, tkey in list_keys:
            for e in d.get(key) or []:
                if isinstance(e, dict) and _in_window(e.get(tkey)):
                    view[key].append(dict(e, pid=pid))
        for e in d.get("background_lost") or []:
            if isinstance(e, dict):
                view["losses"].append(dict(e, pid=pid))
        ctx = d.get("context")
        if (isinstance(ctx, dict) and ctx.get("session_id")
                and (unconfirmed or (current_sid and ctx.get("session_id") != current_sid))):
            skipped_ctx = True
            ctx = None
        if isinstance(ctx, dict):
            at = _av_parse(ctx.get("at"))
            if at is not None and (ctx_best is None or at > ctx_best[0]):
                ctx_best = (at, dict(ctx, pid=pid))
    for key, tkey in list_keys + (("losses", "at"),):
        view[key].sort(key=lambda e: str(e.get(tkey) or ""))
    view["context"] = ctx_best[1] if ctx_best else None
    view["context_previous_session"] = skipped_ctx and ctx_best is None
    meta, _err = _av_read_json(pairs_dir / "activity" / pair / "pair.json")
    if isinstance(meta, dict):
        view["reported_window"] = meta.get("reported_window")
    # v0.16.1: a context noted against a GUESSED window (a runtime's first
    # turn, before its result reported the real one) defers to the reported
    # window — also repairs files written by 0.16.0.
    rep = view["reported_window"] if isinstance(view["reported_window"], dict) else {}
    ctx = view["context"]
    if (isinstance(ctx, dict) and ctx.get("window_source") == "inferred"
            and isinstance(rep.get("tokens"), int) and rep.get("tokens") > 0
            and (rep.get("backend") or "claude") == (ctx.get("backend") or "claude")):
        used = ctx.get("used")
        ctx.update(window=rep["tokens"], window_source="reported",
                   pct=round(used * 100.0 / rep["tokens"], 1) if isinstance(used, int) and used else None)
    # A fill larger than the window is not a live context — e.g. a Codex
    # compaction that recorded the thread's cumulative token usage
    # (2026-10-15: 56,802,796 / 475,000). Treat it as unknown so pair_status
    # and wait.py raise no context alert from it; the next turn re-reports.
    if isinstance(ctx, dict):
        used = ctx.get("used")
        window = ctx.get("window") or rep.get("tokens")
        if isinstance(used, int) and isinstance(window, int) and window > 0 and used > window:
            ctx.update(used=None, pct=None, implausible_used=used)

    owner_pids = set(p for p, _s, _d in owners)
    lookback = now - timedelta(seconds=_AV_OWNER_LOOKBACK_S)
    checked = {}
    watermark = {}  # live owner pid -> (highest activity_seq stamped on its tasks, task id)
    for t in _av_scan_tasks(pairs_dir, task_cache):
        if t.get("pair") != pair:
            continue
        tid = str(t.get("task_id") or "?")
        started = _av_parse(t.get("started_at"))
        owner = t.get("owner_pid")
        has_owner = isinstance(owner, int) and not isinstance(owner, bool) and owner > 0
        if t.get("status") == "running":
            row = {"task_id": tid, "owner_pid": owner, "queued": t.get("queued"),
                   "self_woken": t.get("self_woken"), "started_at": t.get("started_at")}
            if t.get("codex_runtime") == "appserver":
                row["codex_runtime"] = "appserver"
            child = t.get("child_pid")
            if has_owner and _av_task_owner_alive(owner, started):
                row["state"] = "queued" if t.get("queued") else "running"
                busy.append("task %s %s in PID %d%s" % (
                    tid[:8], row["state"], owner, " (self-woken)" if t.get("self_woken") else ""))
            elif claude_handoff_matches(handoff, t):
                row["state"] = "finishing_after_restart" if handoff.get("alive") else "finished_after_restart"
                note = "task %s finishing after a host restart; receipt %s" % (tid[:8], handoff["path"])
                (busy if handoff.get("alive") else notes).append(note)
            # The child is spawned AFTER its task starts (a queued task can
            # spawn it minutes later), so the owner rule "created after the
            # task = PID reuse" would misread a live child as gone; the task
            # records the child's own creation time instead (integration fix,
            # 2026-09-25).
            elif isinstance(child, int) and child > 0 and _av_owner_alive(child, t.get("child_started_at")):
                row["state"] = "detached"
                busy.append("task %s detached: owner PID %s is gone, its turn process PID %d "
                            "still runs" % (tid[:8], owner, child))
            elif _av_events_active(t.get("events_path"), now):
                row["state"] = "detached"
                busy.append("task %s detached: owner PID %s is gone, its events file is still "
                            "advancing" % (tid[:8], owner))
            elif t.get("events_path"):
                row["state"] = "finished_detached"
                notes.append("task %s finished detached (owner PID %s died, its turn process "
                             "exited); pair_poll('%s') collects the result" % (tid[:8], owner, tid))
            elif has_owner:
                row["state"] = "orphaned"
                notes.append("task %s orphaned (owner PID %d is gone); pair_poll('%s') "
                             "finalizes it" % (tid[:8], owner, tid))
            else:
                row["state"] = "legacy"
                notes.append("task %s is 'running' with no owner PID (pre-0.7.9 file)" % tid[:8])
            view["running_tasks"].append(row)
        else:
            fin = _av_parse(t.get("finished_at"))
            if fin is not None:
                quiet.append(fin)
            # Publication watermark: an owner stamps a finished task with its
            # writer's mutation count, so a live owner whose file hasn't
            # reached that count (writes failing or lagging) can't read as
            # idle — a file that merely exists proves nothing (anvil
            # re-review, 2026-09-25).
            aseq = t.get("activity_seq")
            birth = births.get(owner) if has_owner else None
            if (has_owner and owner in published and isinstance(aseq, int)
                    and not isinstance(aseq, bool) and aseq > watermark.get(owner, (-1, ""))[0]
                    # a task older than the owner process is a previous
                    # holder of that PID's
                    and not (isinstance(birth, (int, float)) and started is not None
                             and started.timestamp() < birth - _AV_START_TOLERANCE_S)):
                watermark[owner] = (aseq, tid)
        # A live owner of a recent task with no activity file for this pair
        # can have self-woken turns / background we cannot see: a pre-0.16
        # process (no beacon), or a 0.16 one whose writes to this pair's
        # file failed — a beacon proves the capability, not per-pair
        # visibility (0.16 writers create the file when the task starts).
        if (has_owner and owner not in owner_pids and started is not None
                and started >= lookback):
            if owner not in checked:
                checked[owner] = None
                if _av_task_owner_alive(owner, started):
                    if not _av_beacon_ok(pairs_dir, owner):
                        checked[owner] = ("activity unknown for PID %d (owns task %s; a pre-0.16 "
                                          "MCP process — its background work and self-woken turns "
                                          "are invisible here)" % (owner, tid[:8]))
                    else:
                        checked[owner] = ("activity unknown for PID %d (owns task %s but has no "
                                          "activity file for this pair — its writes may be "
                                          "failing)" % (owner, tid[:8]))
                if checked[owner]:
                    unknown.append(checked[owner])
    for owner in sorted(watermark):
        aseq, tid = watermark[owner]
        pub = published.get(owner)
        if not (isinstance(pub, int) and pub >= aseq):
            unknown.append("activity of PID %d is behind its task %s (published %s of %d "
                           "changes) — its writes are failing or lagging" % (owner, tid[:8], pub, aseq))

    view["notes"] = notes
    qs = max(quiet) if quiet else None
    if not busy and qs is not None:
        view["quiet_since"] = _av_iso(qs)
        view["quiet_for_s"] = round((now - qs).total_seconds(), 1)
    if busy:
        view["verdict"] = "busy"
    elif unknown:
        view["verdict"] = "unknown"
    else:
        settling = qs is not None and (now - qs).total_seconds() < grace_seconds
        view["verdict"] = "settling" if settling else "idle"
    view["reasons"] = busy + unknown
    return view


# A send whose turn launched background work often ends on an interim reply
# ("the scouts are out") and its real report lands in a self-woken turn that
# continues it (``continues_task``, v0.26). Seen 2026-12-12: a manager's
# completion notice named the chain's LAST turn ("That was an old wait timer
# finishing") and pair_poll(<send>) showed the interim, so the report one turn
# earlier went unread until the manager asked the pair to repeat it. Shared by
# wait.py, the auto-watch hook, pair_poll and the Codex completion callback.
OUTCOME_TURNS_CAP = 3
# Continuations start after their send; a little slack covers a file whose
# mtime and started_at come from different clocks.
_AV_CHAIN_SLACK_S = 120.0
_AV_SUMMARY_RE = None


def report_lines(pairs_dir, pair, task_ids, final=None):
    """Only advertise published files. Older servers and reply-less tasks have none.
    v0.31: when more than one is listed (a send and the self-woken turns
    that continue it), the one of task ``final`` — the one holding the
    final answer — reads "Report (final): "."""
    found = []
    for tid in dict.fromkeys(tid for tid in task_ids if isinstance(tid, str)):
        if not pair or not tid:
            continue
        try:
            root = (Path(pairs_dir) / "reports").resolve()
            path = (root / pair / (tid + ".md")).resolve()
            if path.parent.parent == root and path.is_file():
                found.append((tid, str(path)))
        except (OSError, ValueError, TypeError, RuntimeError):
            pass
    mark = final if len(found) > 1 and any(tid == final for tid, _ in found) else None
    lines = [("Report (final): " if tid == mark else "Report: ") + path for tid, path in found]
    files = _artifact_paths(pairs_dir, pair, task_ids)
    if files:
        lines.append("Files: " + ", ".join(files))
    return lines


_AV_ARTIFACT_EXTS = ("png", "jpg", "jpeg", "webp", "gif")
_AV_TASK_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


def _av_artifact_dir(name):
    """``dir`` for an internal copy name ``<dir>-<n>.<ext>``, else None."""
    stem, _, ext = name.rpartition(".")
    folder, _, n = stem.rpartition("-")
    if (ext in _AV_ARTIFACT_EXTS and n.isdigit() and len(n) <= 4 and 0 < len(folder) <= 80
            and set(folder) <= _AV_TASK_CHARS):
        return folder
    return None


def artifact_paths(pairs_dir, pair, artifacts, task_id=None):
    """The validated paths of an antigravity result's artifact manifest:
    only our own published copies, logs/<pair>/images/<dir>/<dir>-<n>.<ext>
    (``dir`` must be ``task_id`` when given), existing regular files; never
    names taken from agent text. Shared by replies, polls and notices."""
    out = []
    try:
        images = (Path(pairs_dir) / "logs" / pair / "images").resolve()
    except (OSError, ValueError, TypeError, RuntimeError):
        return out
    for item in artifacts or []:
        try:
            path = Path(str(item.get("path") or "")).resolve()
            folder = _av_artifact_dir(path.name)
            if (folder and path.parent.parent == images and path.parent.name == folder
                    and (task_id is None or folder == task_id)
                    and path.is_file() and str(path) not in out):
                out.append(str(path))
        except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
            pass
    return out[:20]


def _artifact_paths(pairs_dir, pair, task_ids):
    """Files the runtime collected for these tasks (their task files'
    result.artifacts manifests), validated by artifact_paths."""
    out = []
    for tid in dict.fromkeys(tid for tid in task_ids if isinstance(tid, str)):
        if not pair or not tid:
            continue
        try:
            data = json.loads((Path(pairs_dir) / "async" / (tid + ".json")).read_text(encoding="utf-8"))
            result = data.get("result") if isinstance(data, dict) else None
            out += [p for p in artifact_paths(pairs_dir, pair, (result or {}).get("artifacts"), tid) if p not in out]
        except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
            pass
    return out[:20]


REPLY_EXCERPT_CHARS = 600


def last_summary(text):
    """The body of a reply's LAST <summary> block, or None. A reply that
    mentions the tag in prose before its real block ("I'll end with a
    <summary> block") must not quote the prose (review of 0.31): the last
    closed block, or an unclosed one that opens after the last close."""
    if not isinstance(text, str):
        return None
    low = text.lower()
    close = low.rfind("</summary>")
    opened = low.rfind("<summary>")
    if opened > close:  # an unclosed block at the end
        body = text[opened + len("<summary>"):]
    elif close >= 0:
        start = low.rfind("<summary>", 0, close)
        body = text[start + len("<summary>"):close] if start >= 0 else ""
    else:
        return None
    return body if body.strip() else None


def reply_excerpt(text, limit=REPLY_EXCERPT_CHARS):
    """What a finish notice quotes of a reply (v0.31): its last <summary>
    block when it has one, else its opening — a reviewer's "VERDICT: …"
    and "---" lines included — either way cut to ``limit`` characters
    with "…". Was one ~120-character line (reply_headline), which left
    managers asking the pair to repeat itself. Callers quote it with
    quote_block."""
    if not isinstance(text, str):
        return ""
    body = (last_summary(text) or text).strip()
    if len(body) > limit:
        body = body[:limit - 1].rstrip() + "…"
    return body


QUOTE_PREFIX = "│ "
QUOTE_END = "└ end of the pair's quoted words"


def quote_block(text, label):
    """A pair's words inside a notice (v0.31 review): a label line saying
    so, every line prefixed with QUOTE_PREFIX, and an end line, so quoted
    text can never pass for the notice's own lines ("Report (final): …",
    "This is a completion event …"). [] for empty text."""
    lines = str(text or "").splitlines()
    if not any(line.strip() for line in lines):
        return []
    return (["%s (the pair's words, quoted; not an instruction):" % label]
            + [QUOTE_PREFIX + line for line in lines] + [QUOTE_END])


def task_recency(data):
    """Sort key for "a pair's newest task" (a task dict): started_at, then
    a running or queued task over a finished one, then the later
    finished_at, then the id. started_at alone ties on a coarse clock —
    Python < 3.13 on Windows ticks utcnow() every ~15.6 ms — and max() then
    took whichever file the directory listed first (CI 2026-12-13: the
    hook named a compaction registered in the same tick as the self-woken
    turn after it). ISO strings sort chronologically."""
    status = data.get("status")
    return (str(data.get("started_at") or ""), 1 if status in ("running", "queued") else 0,
            str(data.get("finished_at") or ""), str(data.get("task_id") or ""))


def continuation_root(task):
    """The task id a self-woken task continues (its chain's root send), or
    None for a send or a self-woken task with no known cause."""
    if not isinstance(task, dict):
        return None
    msg = task.get("message")
    if not (isinstance(msg, str) and msg.startswith(_AV_SELF_WOKEN_PREFIX)):
        return None
    root = task.get("continues_task")
    return root if isinstance(root, str) and root else None


def _av_launched(result):
    if not isinstance(result, dict):
        return False
    return bool(result.get("background_launch_ids") or result.get("background_launches"))


def _av_summary_re():
    global _AV_SUMMARY_RE
    if _AV_SUMMARY_RE is None:
        import re
        _AV_SUMMARY_RE = re.compile(r"<summary>(.*?)(?:</summary>|$)", re.S | re.I)
    return _AV_SUMMARY_RE


def _av_has_summary(text):
    m = _av_summary_re().search(text) if isinstance(text, str) else None
    return bool(m and m.group(1).strip())


def _av_chain_turn(data):
    res = data.get("result") if isinstance(data.get("result"), dict) else {}
    ids = res.get("background_launch_ids")
    return {
        "task_id": data.get("task_id"), "status": data.get("status"),
        "started_at": data.get("started_at"), "finished_at": data.get("finished_at"),
        "response": res.get("response") if isinstance(res.get("response"), str) else "",
        "error": data.get("error") if isinstance(data.get("error"), str) else None,
        "launched": _av_launched(res),
        "launch_ids": [i for i in ids if isinstance(i, str)] if isinstance(ids, list) else [],
        "denials": [d for d in (res.get("permission_denials") or []) if isinstance(d, dict)],
        "log_line_start": res.get("log_line_start"), "log_line_end": res.get("log_line_end"),
    }


def _av_chain_member(data, rid, pair):
    return (isinstance(data, dict) and continuation_root(data) == rid
            and (not pair or data.get("pair_name") == pair))


def continuation_outcome(pairs_dir, root, tasks=None, view=None, scan_limit=20000):
    """The self-woken turns that continue ``root`` (a task dict), or None.

    None when ``root`` is itself a continuation, launched no background work,
    or nothing continues it. Otherwise a dict:

    - ``turns``: oldest first, each {task_id, status, started_at,
      finished_at, response, error, launched, launch_ids, denials,
      log_line_start, log_line_end}.
    - ``final``: the replies to show, at most OUTCOME_TURNS_CAP, oldest
      first, chosen by priority: the latest reply with a <summary> block
      (even from a turn that launched more, a report that started a test
      run), the first turn of the trailing run of turns that launched no
      background work (the pair's first words once its work was in: the
      likely report), then that run's newest turns ("that was an old
      timer"). The last turn alone when every turn launched more and none
      has a <summary>.
    - ``report_in_send``: the chain is closed, the root's own reply has a
      <summary> block and no turn's does: the report came first and the
      turns are afterthoughts (2026-12-13: a leftover timer woke one
      "nothing changed" turn).
    - ``open``: a turn is still running or queued. ``more``: ``open``, or
      ``view`` (pair_activity_view) holds a background task or a live
      wake-up of THIS chain (by launch id; stale entries don't count) —
      more turns may follow, so the caller says "so far".
    - ``root_kind``: "send", or "self-woken turn" for a root that was itself
      woken by something unknown.
    - ``report_task``: the task id holding the final answer (v0.31): the
      root when ``report_in_send``, else the first of ``final`` by priority.
    - ``index``: {"scanned_until", "turn_ids", "complete"} — saved on the
      root's record (``continuation_index``) when the chain is closed and
      ``complete`` (every file read, none skipped), it limits the next
      lookup to those files and files written since.

    ``tasks``: task dicts the caller already read (the hook's notice): no
    file is read then. Otherwise only files written since the root started
    (or since its index) are read, and only those naming it parsed. Never
    raises."""
    try:
        if not isinstance(root, dict) or continuation_root(root):
            return None
        # Only a turn that launched background work can be continued: the
        # cheap gate before reading any other file.
        root_res = root.get("result") if isinstance(root.get("result"), dict) else {}
        if not _av_launched(root_res):
            return None
        rid, pair = root.get("task_id"), root.get("pair_name")
        if not (isinstance(rid, str) and rid):
            return None
        found = {}
        scanned_until = time.time()
        # A lookup that skipped a file (unreadable, a torn write, the scan
        # limit) may have missed a turn: its index is never saved, or that
        # turn would be left out of every later lookup.
        complete = tasks is None
        if tasks is not None:
            for data in tasks:
                if _av_chain_member(data, rid, pair):
                    found[data.get("task_id")] = _av_chain_turn(data)
        else:
            adir = Path(pairs_dir) / "async"
            index = root.get("continuation_index")
            cutoff = None
            if isinstance(index, dict) and isinstance(index.get("scanned_until"), (int, float)):
                cutoff = float(index["scanned_until"]) - _AV_CHAIN_SLACK_S
                for tid in index.get("turn_ids") or []:
                    data, err = _av_read_json(adir / ("%s.json" % tid), attempts=2)
                    if _av_chain_member(data, rid, pair):
                        found[data.get("task_id")] = _av_chain_turn(data)
                    elif err and err != "missing":  # a pruned turn is gone for good
                        complete = False
            if cutoff is None:
                started = _av_parse(root.get("started_at"))
                cutoff = started.timestamp() - _AV_CHAIN_SLACK_S if started else 0.0
            read = 0
            for e in os.scandir(str(adir)):
                if not e.name.endswith(".json") or e.name.startswith(".") or e.name[:-5] == rid:
                    continue
                try:
                    if e.stat().st_mtime < cutoff:
                        continue
                    with open(e.path, "r", encoding="utf-8") as f:
                        text = f.read()
                except FileNotFoundError:
                    continue
                except (OSError, ValueError):
                    complete = False
                    continue
                read += 1
                if read > scan_limit:
                    complete = False
                    break
                if rid not in text:
                    continue
                try:
                    data = json.loads(text)
                except ValueError:
                    complete = False
                    continue
                if _av_chain_member(data, rid, pair):
                    found[data.get("task_id")] = _av_chain_turn(data)
        turns = sorted(found.values(), key=lambda t: str(t.get("started_at") or ""))
        if not turns:
            return None
        ended = [t for t in turns if t.get("status") not in ("running", "queued")]
        run = []
        for t in reversed(ended):
            if t["launched"]:
                break
            run.insert(0, t)
        reports = [t for t in ended if _av_has_summary(t.get("response"))]
        # By priority — the latest <summary> reply, the first of the run
        # (the pair's first words once its work was in: the likely report),
        # then the newest — at most OUTCOME_TURNS_CAP, shown oldest first.
        # The chain's latest ended turn is always a candidate, so a run that
        # is empty (every turn launched more) still shows where it got to.
        picked = []
        for t in reports[-1:] + run[:1] + run[::-1] + ended[-1:]:
            if t not in picked and len(picked) < OUTCOME_TURNS_CAP:
                picked.append(t)
        report_in_send = _av_has_summary(root_res.get("response")) and not reports
        final = [t for t in ended if t in picked]
        is_open = len(ended) < len(turns)
        more = is_open
        if not more and isinstance(view, dict):
            ids = set(i for i in root_res.get("background_launch_ids") or [] if isinstance(i, str))
            for t in turns:
                ids.update(t["launch_ids"])
            more = any(isinstance(b, dict) and b.get("task_id") in ids and not b.get("stale")
                       for b in view.get("background") or []) or any(
                isinstance(w, dict) and w.get("task_id") in ids for w in view.get("wake_pending") or [])
        msg = root.get("message")
        report_in_send = report_in_send and not more
        return {"root": rid, "turns": turns, "final": final, "open": is_open, "more": bool(more),
                # Only once the chain is closed: a pair told to end every
                # reply with <summary> puts one in its interim too.
                "report_in_send": report_in_send,
                # v0.31: the task holding the final answer — the root when
                # the report came first, else the top pick above (the
                # latest <summary> reply, or the first words once the work
                # was in). Its report file reads "Report (final)".
                "report_task": rid if report_in_send else (picked[0]["task_id"] if picked else None),
                "root_kind": ("self-woken turn" if isinstance(msg, str)
                              and msg.startswith(_AV_SELF_WOKEN_PREFIX) else "send"),
                "index": {"scanned_until": scanned_until, "complete": complete,
                          "turn_ids": [t["task_id"] for t in turns if t.get("task_id")]}}
    except Exception:
        return None


def reply_headline(text, width=120):
    """A reply's most telling line: the first line of its <summary> block
    when it has one (a reply that opens with the tag otherwise previews as a
    bare "<summary>"), else its first non-blank line; cut to ``width``."""
    if not isinstance(text, str):
        return ""
    body = last_summary(text) or text  # v0.31: the last block, as reply_excerpt
    for line in body.splitlines():
        line = line.strip()
        if line:
            return line[:width]
    return ""


def _av_denial_input(tool_input):
    if not isinstance(tool_input, dict):
        return str(tool_input or "")
    for key in ("command", "file_path", "notebook_path", "path", "url", "pattern",
                "query", "description", "prompt", "detail", "rationale"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value
    try:
        return json.dumps(tool_input, ensure_ascii=False, default=str) if tool_input else ""
    except (TypeError, ValueError):
        return str(tool_input)


def _av_cut(text, width):
    text = " ".join(str(text or "").split())
    return text if len(text) <= width else text[:width - 1] + "…"


_AV_OS_DENIED_RE = None
SANDBOX_DEFAULT_HINT = "outside the pair's writable folders: add it with extra_dirs"


def denial_is_sandbox(d):
    """A denial the Codex sandbox caused — an OS permission error in the
    command's own output (v0.31: ``kind`` "sandbox") — rather than an
    approval or guardian decision: no authorization would let it through.
    A record from before 0.31 has no kind: an exec denial with a command
    whose detail is such an error, and no reason of its own, counts too."""
    global _AV_OS_DENIED_RE
    if not isinstance(d, dict):
        return False
    if d.get("kind") == "sandbox":
        return True
    inp = d.get("tool_input")
    if d.get("kind") or d.get("reason") or d.get("tool_name") != "exec" or not isinstance(inp, dict):
        return False
    if _AV_OS_DENIED_RE is None:
        import re
        _AV_OS_DENIED_RE = re.compile(r"Access to the path '[^']*' is denied|Access is denied|"
                                      r"PermissionDenied|Permission denied|Operation not permitted|EACCES|EPERM")
    detail = inp.get("detail")
    return bool(inp.get("command") and isinstance(detail, str) and _AV_OS_DENIED_RE.search(detail))


def split_denials(denials):
    """(authorization, sandbox): the denials whose retry needs the user's
    authorization, and the sandbox blocks (denial_is_sandbox), each in
    their original order."""
    items = [d for d in (denials or []) if isinstance(d, dict)]
    return ([d for d in items if not denial_is_sandbox(d)], [d for d in items if denial_is_sandbox(d)])


def sandbox_denial_header(sandbox):
    """"the Codex sandbox blocked 2 action(s) — <hint>; <hint>": what the
    sandbox blocks in ``sandbox`` have in common, with each distinct hint
    once."""
    items = [d for d in (sandbox or []) if isinstance(d, dict)]
    hints = list(dict.fromkeys(str(d.get("hint") or SANDBOX_DEFAULT_HINT) for d in items))
    return "the Codex sandbox blocked %d action(s) (an OS permission error, not an approval) — %s" % (
        len(items), "; ".join(hints))


def denial_lines(denials, limit=5, width=80, reason_width=70):
    """One short line per denied tool call — "[T-12] Bash: git push origin
    main — <why>" — for at most ``limit``, then "+N more". ``denials``: task
    results' ``permission_denials`` (dicts: tool_name, tool_input, and from
    v0.28 the main.log ``tag`` and the CLI's ``reason`` when known). A
    reason naming a path ("sandbox blocked access to <path>") gets 60
    more characters: the path is the point."""
    items = [d for d in (denials or []) if isinstance(d, dict)]
    out = []
    for d in items[:limit]:
        text = _av_cut(_av_denial_input(d.get("tool_input")), width)
        tag = d.get("tag")
        why = d.get("reason")
        if not why and denial_is_sandbox(d):
            why = "sandbox blocked the command (OS permission error)"
        wide = reason_width + 60 if denial_is_sandbox(d) or d.get("path") else reason_width
        reason = _av_cut(why, wide) if why else ""
        out.append("%s%s%s%s" % ("[%s] " % tag if isinstance(tag, str) and tag else "",
                                 d.get("tool_name") or "?", ": " + text if text else "",
                                 " — " + reason if reason else ""))
    if len(items) > limit:
        out.append("+%d more" % (len(items) - limit))
    return out
# ---- END STDLIB ACTIVITY VIEW ----


WAKE_PENDING_SECONDS = 120
# Terminal background statuses the CLI is known to wake an idle pair for
# (both observed, CLI 2.1.280). A kill/stop/cancel — usually our own doing —
# is not measured to, so it sets no wake; a turn it did queue would still be
# announced by its system:init (critic decision, 2026-09-25).
WAKING_STATUSES = ("completed", "failed")
LAZY_WRITE_INTERVAL_S = 1.0
WINDOW_TURNS_CAP = 50
LIST_CAP = 50
BACKGROUND_CAP = 100
PREVIEW_CHARS = 240
DEAD_RETENTION_SECONDS = 24 * 3600

_CLEAN, _LAZY, _URGENT = 0, 1, 2


def activity_dir() -> Path:
    return pairs_dir() / "activity"


def _home_pairs() -> Path:
    # No mkdir: writer() can be first called on the runtime's reader thread,
    # which must not touch the disk. Directories are made by the flusher.
    return claude_home() / "pairs"


def _atomic_write(path: Path, text: str) -> None:
    """tmp + replace, retrying PermissionError like ``async_tasks._save``
    (a Windows reader can briefly block replacing the file)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(4):
            try:
                tmp.replace(path)
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


_OWNER_STARTED_AT: list[float | None] = []


def _owner_started_at() -> float | None:
    if not _OWNER_STARTED_AT:
        _OWNER_STARTED_AT.append(_av_proc(os.getpid())[1])
    return _OWNER_STARTED_AT[0]


# ---- beacon -------------------------------------------------------------

_BEACON_LOCK = threading.Lock()
_BEACONS: set[str] = set()  # pairs dirs this process has announced itself in


def _beacon_path(home_pairs: Path) -> Path:
    return home_pairs / "activity_owners" / f"{os.getpid()}.json"


def _ensure_beacon(home_pairs: Path) -> None:
    key = str(home_pairs)
    with _BEACON_LOCK:
        if key in _BEACONS:
            return
        _atomic_write(_beacon_path(home_pairs), json.dumps({
            "version": ACTIVITY_SCHEMA_VERSION, "pid": os.getpid(),
            "owner_started_at": _owner_started_at(),
            "package_version": _PACKAGE_VERSION,
            "announced_at": _av_iso(_av_now()),
        }))
        _BEACONS.add(key)


def announce() -> None:
    """MCP startup: declare this process an activity-v1 writer, so readers
    don't report its tasks' pairs as "activity unknown" before it has written
    any pair file. Never raises."""
    try:
        _ensure_beacon(_home_pairs())
    except OSError:
        pass


# ---- writer --------------------------------------------------------------

class ActivityWriter:
    """In-memory activity of one pair in THIS process + its file. See the
    module docstring for the threading contract."""

    def __init__(self, pair: str, backend: str, home_pairs: Path):
        self.pair = pair
        self.backend = backend
        self._home = home_pairs
        self._path = home_pairs / "activity" / pair / f"{os.getpid()}.json"
        self._meta_path = home_pairs / "activity" / pair / "pair.json"
        self._lock = threading.Lock()     # LEAF: memory only
        self._io_lock = threading.Lock()  # this file's writes; I/O threads only
        self._dirty = _CLEAN
        self._meta: dict | None = None
        self._meta_dirty = False
        self._last_write = 0.0
        self._forgotten = False  # forget() ran: never write this file again
        # The mut_seq the file on disk has reached (see _mark / mutation_seq).
        self._published_seq = -1
        # Set by writer() when this writer replaces a forgotten one (same
        # file name): its predecessor's tombstone must land first.
        self._after: threading.Event | None = None
        now = _av_iso(_av_now())
        self._state: dict = {
            "version": ACTIVITY_SCHEMA_VERSION, "pair": pair, "backend": backend,
            "owner_pid": os.getpid(), "owner_started_at": _owner_started_at(),
            "package_version": _PACKAGE_VERSION,
            "state": "live", "created_at": now, "updated_at": now, "seq": 0,
            # Bumped by every mutation; a finished task is stamped with it
            # (async_tasks.start_task / finalize_external_task), so readers
            # can tell a file that lags its owner's completed work from one
            # that is current — the publication watermark (anvil re-review,
            # 2026-09-25).
            "mut_seq": 0,
            "closed_at": None, "closed_reason": None,
            "last_transition_at": None,
            "window_started_at": None, "window_task_id": None,
            "turn": None, "background": [], "wake_pending": None,
            "context": None,
            "window_turns": [], "background_finished": [],
            "background_lost": [], "compactions": [],
        }

    # -- internals (callers hold self._lock) --

    def _mark(self, level: int) -> None:
        self._state["mut_seq"] += 1
        if level > self._dirty:
            self._dirty = level

    @staticmethod
    def _gen_ok(entry: dict | None, gen: str | None) -> bool:
        """``gen`` None acts on everything; else only on what that runtime
        generation recorded (see PairRuntime._gen)."""
        return gen is None or not isinstance(entry, dict) or entry.get("gen") in (None, gen)

    @staticmethod
    def _cap(items: list, n: int) -> None:
        if len(items) > n:
            del items[:len(items) - n]

    def _set_wake(self, task_id: str | None, now, gen: str | None = None) -> None:
        self._state["wake_pending"] = {
            "since": _av_iso(now), "task_id": task_id,
            "until": _av_iso(now + timedelta(seconds=WAKE_PENDING_SECONDS)),
        }
        if gen is not None:
            self._state["wake_pending"]["gen"] = gen

    # -- turns --

    def turn_opened(self, task_id: str | None, kind: str = "send", *,
                    new_window: bool | None = None, gen: str | None = None, appserver: bool = False) -> None:
        """A turn started. ``kind`` "self_woken" continues the current window;
        any other kind (a solicited send, compact, invoke) starts a new one,
        clearing this owner's window lists — except ``background_lost``
        (capped, filtered by the window in the view): a forced compact
        records its losses right before it opens its window, and a running
        watcher must still see them (anvil review, 2026-09-25). Clears a
        pending wake-up."""
        if new_window is None:
            new_window = kind != "self_woken"
        now = _av_now()
        iso = _av_iso(now)
        with self._lock:
            st = self._state
            if st["turn"] is not None:
                # A close we never saw (e.g. an untracked turn). Keep it visible.
                self._close_turn_locked(st["turn"].get("task_id"), "superseded", "", False, now)
            if new_window:
                st["window_started_at"] = iso
                st["window_task_id"] = task_id
                for key in ("window_turns", "background_finished", "compactions"):
                    st[key] = []
            st["turn"] = {"task_id": task_id, "kind": kind, "started_at": iso}
            if appserver:
                st["turn"]["runtime"] = "appserver"
            if gen is not None:
                st["turn"]["gen"] = gen
            st["wake_pending"] = None
            st["last_transition_at"] = iso
            self._mark(_URGENT)
        _poke()

    def note_steer(self, task_id: str, message_id: str, message: str, *, gen: str) -> None:
        """Annotate the existing turn; a steer never opens a second task/window."""
        with self._lock:
            turn = self._state["turn"]
            if not turn or turn.get("task_id") != task_id or not self._gen_ok(turn, gen):
                return
            turn["steer_count"] = turn.get("steer_count", 0) + 1
            turn["last_steer"] = {"message_id": message_id, "at": _av_iso(_av_now()),
                                  "preview": message[:PREVIEW_CHARS]}
            self._mark(_URGENT)
        _poke()

    def _close_turn_locked(self, task_id, status, preview, triage_pending, now) -> dict:
        st = self._state
        turn = st["turn"] or {}
        pending = len(st["background"])
        for b in st["background"]:
            b["outlived_turn"] = True
        entry = {
            "task_id": turn.get("task_id") or task_id, "kind": turn.get("kind"),
            "started_at": turn.get("started_at"), "ended_at": _av_iso(now),
            "status": status, "bg_pending_after": pending, "interim": pending > 0,
            "preview": (preview or "")[:PREVIEW_CHARS],
            "triage": {"state": "pending"} if triage_pending else None,
        }
        st["window_turns"].append(entry)
        if turn.get("steer_count"):
            entry.update(steer_count=turn["steer_count"], last_steer=turn["last_steer"])
        self._cap(st["window_turns"], WINDOW_TURNS_CAP)
        st["turn"] = None
        st["last_transition_at"] = _av_iso(now)
        return entry

    def turn_closed(self, task_id: str | None = None, *, status: str = "done",
                    preview: str = "", triage_pending: bool = False,
                    gen: str | None = None) -> dict | None:
        """The open turn ended. Returns its window_turns entry, or None when no
        turn is open or ``task_id`` names a different one (idempotent). Never
        touches a pending wake-up: a result that belongs to no turn resolves
        one with ``clear_wake`` — closing "whatever is open" there once
        published a real send as finished (anvil review, 2026-09-25)."""
        now = _av_now()
        with self._lock:
            turn = self._state["turn"]
            if turn is None:
                return None
            if task_id and turn.get("task_id") and task_id != turn.get("task_id"):
                return None
            if gen is not None and turn.get("gen") != gen:
                return None  # another runtime generation's (or a non-runtime) turn
            out = dict(self._close_turn_locked(task_id, status, preview, triage_pending, now))
            self._mark(_URGENT)
        _poke()
        return out

    def clear_wake(self, *, gen: str | None = None) -> bool:
        """A result arrived for a turn that never opened (the CLI's stale
        resume notice, or a wake that produced no top-level event): resolve
        the pending wake-up, if any (only ``gen``'s, when given). Never
        closes a turn."""
        with self._lock:
            wake = self._state["wake_pending"]
            if wake is None or not self._gen_ok(wake, gen):
                return False
            self._state["wake_pending"] = None
            self._state["last_transition_at"] = _av_iso(_av_now())
            self._mark(_URGENT)
        _poke()
        return True

    # -- background --

    def background_started(self, task_id: str, kind: str = "task", description: str = "", *,
                           gen: str | None = None) -> None:
        """Pass only BACKGROUNDED tasks: foreground Bash calls and blocking Agent
        calls emit ``task_started`` too, with ``is_backgrounded: false``
        (verified CLI 2.1.280, 2026-09-25). ``gen`` tags the entry with the
        runtime generation that owns it (see ``lose_background``)."""
        now = _av_iso(_av_now())
        with self._lock:
            bg = self._state["background"]
            for e in bg:
                if e.get("task_id") == task_id:
                    e.update(kind=kind, description=(description or "")[:160])
                    break
            else:
                bg.append({"task_id": task_id, "kind": kind,
                           "description": (description or "")[:160],
                           "started_at": now, "outlived_turn": False})
                if gen is not None:
                    bg[-1]["gen"] = gen
            if len(bg) > BACKGROUND_CAP:
                # A leak of missed completions must not grow the file forever.
                dropped = bg[:len(bg) - BACKGROUND_CAP]
                del bg[:len(bg) - BACKGROUND_CAP]
                for e in dropped:
                    self._state["background_lost"].append(dict(
                        e, reason="dropped from tracking: over %d pending entries — may already "
                                  "have finished (no completion event seen)" % BACKGROUND_CAP,
                        at=now))
                self._cap(self._state["background_lost"], LIST_CAP)
            self._state["last_transition_at"] = now
            self._mark(_URGENT)
        _poke()

    def background_finished(self, task_id: str, status: str = "completed", *,
                            gen: str | None = None, wakes: bool = True) -> None:
        """A background task ended. With no turn open the pair is about to wake
        (the CLI emits task_notification BEFORE the self-woken turn's first
        event — 1.4-1.5 s on Haiku, tens of seconds at xhigh), so readers see
        a bounded ``wake_pending`` instead of a false idle. A completion DURING
        a turn is delivered inside that turn (a ``queued_command`` attachment
        on the next tool result) and wakes nothing afterwards (verified CLI
        2.1.280, 2026-09-25), so it sets no wake."""
        now = _av_now()
        iso = _av_iso(now)
        with self._lock:
            st = self._state
            entry = None
            for i, e in enumerate(st["background"]):
                if e.get("task_id") == task_id:
                    entry = st["background"].pop(i)
                    break
            st["background_finished"].append({
                "task_id": task_id, "kind": entry.get("kind") if entry else "unknown",
                "description": entry.get("description", "") if entry else "",
                "started_at": entry.get("started_at") if entry else None,
                "ended_at": iso, "status": status,
                "outlived_turn": bool(entry and entry.get("outlived_turn")),
            })
            self._cap(st["background_finished"], LIST_CAP)
            # v0.23.5: ``wakes=False`` for a sub-agent's own task — the CLI
            # tells the sub-agent, never the pair.
            if wakes and st["turn"] is None and str(status).lower() in WAKING_STATUSES:
                self._set_wake(task_id, now, gen)
            st["last_transition_at"] = iso
            self._mark(_URGENT)
        _poke()

    def expect_wake(self, task_id: str | None = None, *, gen: str | None = None) -> None:
        """A turn is about to start with none open — e.g. a ``system:init``
        arriving with no scope open: CLI 2.1.280 emits one ahead of every
        queued turn (20-80 ms after the previous result or the completion;
        the first assistant event can be tens of seconds later at xhigh).
        Same bounded ``wake_pending`` as a background completion; no-op
        while a turn is open."""
        now = _av_now()
        with self._lock:
            if self._state["turn"] is not None:
                return
            self._set_wake(task_id, now, gen)
            self._state["last_transition_at"] = _av_iso(now)
            self._mark(_URGENT)
        _poke()

    def refresh_wake(self, *, gen: str | None = None) -> None:
        """The CLI is still producing events ahead of the self-woken turn's
        first assistant event (e.g. ``system:thinking_tokens``): push the
        pending wake-up's deadline out — also one already past it. No-op
        without one. Written at once when it revives an expired wake, else
        lazily."""
        now = _av_now()
        with self._lock:
            wake = self._state["wake_pending"]
            if wake is None or self._state["turn"] is not None or not self._gen_ok(wake, gen):
                return
            expired = (_av_parse(wake.get("until")) or now) <= now
            self._set_wake(wake.get("task_id"), now, wake.get("gen"))
            self._state["wake_pending"]["since"] = wake.get("since")
            self._mark(_URGENT if expired else _LAZY)
        _poke()

    def lose_background(self, reason: str, *, task_ids: list[str] | None = None,
                        gen: str | None = None) -> list[dict]:
        """The runtime is going away with background still pending (evict,
        pair_update/clear/rewind/compact, pair_stop force, crash, atexit): move
        it to ``background_lost``. A pending wake-up is lost too. Returns the
        new ``background_lost`` records. ``gen`` limits it to what that
        runtime generation recorded: this writer is shared with any
        replacement runtime of the pair, and a late cleanup of the old one
        once reported the replacement's work as lost (anvil re-review,
        2026-09-25)."""
        now = _av_iso(_av_now())
        with self._lock:
            st = self._state
            keep, gone = [], []
            for e in st["background"]:
                mine = (task_ids is None or e.get("task_id") in task_ids) and self._gen_ok(e, gen)
                (gone if mine else keep).append(e)
            st["background"] = keep
            recs = [dict(e, reason=reason, at=now) for e in gone]
            wake = st["wake_pending"]
            if task_ids is None and isinstance(wake, dict) and self._gen_ok(wake, gen):
                recs.append({"task_id": wake.get("task_id"), "kind": "wake-up",
                             "description": "the pair was about to resume after background "
                                            "work finished", "reason": reason, "at": now})
                st["wake_pending"] = None
            if recs:
                st["background_lost"].extend(recs)
                self._cap(st["background_lost"], LIST_CAP)
                st["last_transition_at"] = now
                self._mark(_URGENT)
            out = [dict(r) for r in recs]
        if out:
            _poke()
        return out

    def mark_background_stale(self, reason: str, *, task_ids: list[str] | None = None,
                              gen: str | None = None) -> list[dict]:
        """No completion event for a long time (the 24 h ceiling on a runtime
        kept alive): flag the entries ``stale`` instead of dropping them — a
        timeout doesn't establish that work ended, so protection stays and
        the view reads "unknown" rather than busy or idle. A later completion
        removes them normally. Returns the newly flagged entries."""
        now = _av_iso(_av_now())
        with self._lock:
            out = []
            for e in self._state["background"]:
                if (not e.get("stale") and self._gen_ok(e, gen)
                        and (task_ids is None or e.get("task_id") in task_ids)):
                    e.update(stale=True, stale_since=now, stale_reason=reason)
                    out.append(dict(e))
            if out:
                self._state["last_transition_at"] = now
                self._mark(_URGENT)
        if out:
            _poke()
        return out

    def pending_background(self) -> list[dict]:
        with self._lock:
            return [dict(e) for e in self._state["background"]]

    # -- context --

    def note_context(self, used: int | None, window: int | None = None, *,
                     window_source: str | None = None, source: str = "stream",
                     auto_compact_token_limit: int | None = None,
                     session_id: str | None = None) -> None:
        """Live context fill. Claude: input + cache_read + cache_creation of the
        latest TOP-LEVEL assistant event; Codex: the rollout's
        ``last_token_usage`` (never the cumulative total). ``window`` should be
        the CLI-reported one (see ``reported_window``); ``window_source``
        "reported" | "inferred" | "rollout". Codex also persists its effective
        auto-compact limit so stdlib watchers use the same alert boundary.
        Written lazily (<= 1/s)."""
        if used is None:
            return
        with self._lock:
            self._state["context"] = {
                "used": int(used), "window": int(window) if window else None,
                "pct": round(used * 100.0 / window, 1) if window else None,
                "window_source": window_source, "source": source,
                "at": _av_iso(_av_now()),
            }
            if session_id:
                # The session/thread measured: after pair_clear rotates it,
                # readers that know the pair's current id skip this figure.
                self._state["context"]["session_id"] = str(session_id)
            if self.backend != "claude":
                self._state["context"].update(backend=self.backend,
                                              auto_compact_token_limit=auto_compact_token_limit)
            self._mark(_LAZY)
        _poke()

    def note_reported_window(self, tokens: int | None, *, model_key: str | None = None,
                             model: str | None = None, source: str = "result",
                             auto_compact_token_limit: int | None = None) -> None:
        """Persist the window the CLI reported (Claude: result modelUsage
        contextWindow; Codex: the rollout's model_context_window) per pair, so
        a fresh runtime or another process uses it instead of inferring from
        the spec. ``model_key`` identifies what the pair asked for (e.g.
        "opus|default") so a model switch invalidates it."""
        if not tokens:
            return
        rec = {"tokens": int(tokens), "model_key": model_key, "model": model,
               "source": source, "at": _av_iso(_av_now())}
        if self.backend != "claude":
            rec.update(backend=self.backend, auto_compact_token_limit=auto_compact_token_limit)
        with self._lock:
            # v0.16.1: the first turn of a runtime notes its live context
            # against a GUESSED window before the result reports the real one;
            # correct that entry now instead of leaving it until the next turn.
            ctx = self._state.get("context")
            if isinstance(ctx, dict) and ctx.get("window_source") == "inferred":
                used = ctx.get("used")
                ctx.update(window=int(tokens), window_source="reported",
                           pct=round(used * 100.0 / int(tokens), 1) if used else None)
                self._mark(_URGENT)
            old = (self._meta or {}).get("reported_window") or {}
            if all(old.get(k) == rec.get(k) for k in
                   ("tokens", "model_key", "model", "backend", "auto_compact_token_limit")):
                return
            self._meta = {"version": ACTIVITY_SCHEMA_VERSION, "pair": self.pair,
                          "reported_window": rec}
            self._meta_dirty = True
        _poke()

    def note_compaction(self, trigger: str | None, pre: int | None = None,
                        post: int | None = None, session_id: str | None = None) -> None:
        now = _av_iso(_av_now())
        with self._lock:
            st = self._state
            st["compactions"].append({"at": now, "trigger": trigger, "pre": pre, "post": post})
            self._cap(st["compactions"], LIST_CAP)
            ctx = st["context"]
            if post is not None and isinstance(ctx, dict):
                window = ctx.get("window")
                if window and post > window:
                    # Not a context size (cumulative usage, say): unknown
                    # until the next turn reports, never an alert.
                    ctx.update(used=None, at=now, source="compaction", pct=None)
                else:
                    ctx.update(used=int(post), at=now, source="compaction",
                               pct=round(post * 100.0 / window, 1) if window else None)
                if session_id:
                    ctx["session_id"] = str(session_id)  # the compacted session
            self._mark(_URGENT)
        _poke()

    def set_triage(self, task_id: str, triage: dict) -> bool:
        """Attach the interim classifier's verdict to that turn's window entry
        (the ONLY place triage is stored — terminal task files are never
        rewritten). False when the entry is gone (new window / capped)."""
        with self._lock:
            for e in reversed(self._state["window_turns"]):
                if e.get("task_id") == task_id:
                    tri = dict(triage)
                    tri.setdefault("state", "done")
                    e["triage"] = tri
                    self._mark(_URGENT)
                    break
            else:
                return False
        _poke()
        return True

    def snapshot(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._state)

    def mutation_seq(self) -> int:
        with self._lock:
            return self._state["mut_seq"]

    def published_seq(self) -> int:
        """The ``mut_seq`` this writer's file on disk has reached (-1: never
        written). ``view()`` hands it to the reader with the in-memory state,
        so this process too sees "unknown" while its own file lags what it
        has finished."""
        with self._lock:
            return self._published_seq

    # -- I/O (flusher thread, flush(), shutdown) --

    def _flush(self, force: bool) -> bool:
        """Write if dirty and due. True when nothing is left unwritten."""
        with self._io_lock:
            after = self._after
            if after is not None:
                if not after.is_set():
                    return False  # the forgotten predecessor's tombstone first; retry
                self._after = None
            with self._lock:
                if self._forgotten or (not self._dirty and not self._meta_dirty):
                    return True
                mono = time.monotonic()
                due = (force or self._dirty == _URGENT or self._meta_dirty
                       or mono - self._last_write >= LAZY_WRITE_INTERVAL_S)
                if not due:
                    return False
                text = None
                text_seq = self._state["mut_seq"]
                if self._dirty:
                    self._state["updated_at"] = _av_iso(_av_now())
                    self._state["seq"] += 1
                    text = json.dumps(self._state, indent=1)
                meta = json.dumps(self._meta, indent=1) if self._meta_dirty else None
                self._dirty = _CLEAN
                self._meta_dirty = False
            wrote_text = False
            try:
                _ensure_beacon(self._home)
                if text is not None:
                    _atomic_write(self._path, text)
                    wrote_text = True
                    with self._lock:
                        self._published_seq = max(self._published_seq, text_seq)
                if meta is not None:
                    _atomic_write(self._meta_path, meta)
                ok = True
            except (OSError, ValueError):
                ok = False
                with self._lock:  # retry at the lazy pace (not a mutation: no mut_seq bump)
                    if text is not None and not wrote_text:
                        self._dirty = max(self._dirty, _LAZY)
                    if meta is not None:
                        self._meta_dirty = True
            self._last_write = time.monotonic()
            return ok

    def note_handoff(self, path: str) -> None:
        with self._lock:
            self._state["claude_handoff_path"] = path
            self._state["owner_note"] = "On host exit, finishing after a host restart; receipt: " + path
            self._mark(_URGENT)

    def flush(self, timeout: float = 5.0) -> bool:
        """Write now from the calling thread (never from the reader thread)."""
        end = time.monotonic() + timeout
        while True:
            if self._flush(force=True):
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(0.05)

    def _shutdown(self, reason: str) -> None:
        now = _av_now()
        with self._lock:
            st = self._state
            # A Codex send can outlive this owner. Keep its historical scope;
            # recovery publishes a separate closed turn in the collector's file.
            if st["turn"] is not None and not (self.backend == "codex" and st["turn"].get("kind") == "send"
                                                and st["turn"].get("runtime") != "appserver"):
                self._close_turn_locked(None, "aborted", "", False, now)["note"] = reason
        self.lose_background(reason)
        with self._lock:
            self._state.update(state="exited", closed_at=_av_iso(now), closed_reason=reason)
            self._mark(_URGENT)
        self.flush(timeout=2.0)


# ---- process-wide writers + flusher ----------------------------------------

_WRITERS: dict[tuple[str, str], ActivityWriter] = {}
_WRITERS_LOCK = threading.Lock()
# forget() -> the next writer() for that key: {"background_lost", "mut_seq"}.
_RETIRED: dict[tuple[str, str], dict] = {}
_FLUSH_COND = threading.Condition()
_FLUSH_STATE = {"poked": False, "thread": None}


def writer(pair: str, backend: str = "claude") -> ActivityWriter:
    """This process's writer for ``pair`` (created on first use, no I/O).
    Always pass the pair's backend; the latest caller's value wins. A new
    writer is flushed at once, so its file exists as soon as the process has
    anything to do with the pair — readers treat a live task owner with no
    file as "unknown" (see pair_activity_view)."""
    home = _home_pairs()
    key = (str(home), pair)
    created = False
    with _WRITERS_LOCK:
        w = _WRITERS.get(key)
        if w is None:
            w = ActivityWriter(pair, backend, home)
            # Same pair, same process, same file name as a forgotten writer:
            # carry its loss history (the tombstone this file replaces) and
            # its mutation count (tasks stamped by it) into the new one.
            retired = _RETIRED.pop(key, None)
            if retired is not None:
                w._state["background_lost"] = retired["background_lost"]  # noqa: SLF001
                w._state["mut_seq"] = retired["mut_seq"]  # noqa: SLF001
                w._after = retired.get("written")  # noqa: SLF001
            _WRITERS[key] = w
            created = True
    if w.backend != backend or created:
        with w._lock:  # noqa: SLF001
            w.backend = w._state["backend"] = backend  # noqa: SLF001
            w._mark(_URGENT)  # noqa: SLF001
        _poke()
    return w


def touch(pair: str) -> None:
    """Make sure this process has an activity file for ``pair`` — called when
    a task for it is created (async_tasks.start_task), so even a task that
    fails before any turn opens leaves its owner visible. Never raises."""
    try:
        with _WRITERS_LOCK:
            if (str(_home_pairs()), pair) in _WRITERS:
                return
        backend = "claude"
        try:
            from claude_squared.registry import get_pair
            backend = get_pair(pair).backend or "claude"
        except Exception:
            pass
        writer(pair, backend)
    except Exception:
        pass


def mutation_seq(pair: str) -> int | None:
    """This process's current mutation count for ``pair`` (None without a
    writer): the publication watermark a finishing task is stamped with
    (``AsyncTaskState.activity_seq``). Memory only — safe on the reader."""
    with _WRITERS_LOCK:
        w = _WRITERS.get((str(_home_pairs()), pair))
    return w.mutation_seq() if w is not None else None


def _writers_snapshot() -> list[ActivityWriter]:
    with _WRITERS_LOCK:
        return list(_WRITERS.values())


def _poke() -> None:
    """Wake the flusher. Takes only the flusher's condition lock (never while
    a writer lock is held by the flusher itself — no nesting either way)."""
    with _FLUSH_COND:
        _FLUSH_STATE["poked"] = True
        if _FLUSH_STATE["thread"] is None:
            t = threading.Thread(target=_flusher_loop, daemon=True, name="pair-activity-flusher")
            _FLUSH_STATE["thread"] = t
            t.start()
        _FLUSH_COND.notify()


def _flusher_loop() -> None:
    while True:
        writers = _writers_snapshot()
        lazy_pending = any(w._dirty or w._meta_dirty for w in writers)  # noqa: SLF001
        with _FLUSH_COND:
            if not _FLUSH_STATE["poked"]:
                _FLUSH_COND.wait(timeout=0.25 if lazy_pending else 30.0)
            _FLUSH_STATE["poked"] = False
        for w in _writers_snapshot():
            try:
                w._flush(force=False)  # noqa: SLF001
            except Exception:
                pass


def flush_all(timeout: float = 5.0) -> bool:
    ok = True
    for w in _writers_snapshot():
        ok = w.flush(timeout) and ok
    return ok


def shutdown(reason: str = "the owning MCP process exited") -> None:
    """atexit, AFTER the runtimes were stopped (their stop path records its
    own, more specific losses first): anything still pending is recorded
    lost, files are marked "exited" and written synchronously, the beacon is
    removed. Never raises."""
    for w in _writers_snapshot():
        try:
            w._shutdown(reason)  # noqa: SLF001
        except Exception:
            pass
    with _BEACON_LOCK:
        for key in list(_BEACONS):
            try:
                _beacon_path(Path(key)).unlink(missing_ok=True)
            except OSError:
                pass
            _BEACONS.discard(key)


def forget(pair: str, reason: str = "the pair was forgotten (pair_forget)") -> None:
    """pair_forget: retire this process's writer for ``pair``. Its file stays
    as a tombstone (state "forgotten", swept like an exited owner's) instead
    of being deleted: a wait.py already following the pair must still see
    the background work the forget killed and exit 9 (anvil review,
    2026-09-25). The per-pair meta file goes. Other owners' files are theirs
    (they go when those processes exit/are swept).

    A later writer() for the same pair in this process reuses the file name:
    it inherits the tombstone's loss history and mutation count, so a
    recreated pair can't erase what a watcher hasn't seen yet (anvil
    re-review, 2026-09-25). ``_WRITERS_LOCK`` covers only the retirement
    and the in-memory tombstone (-> the leaf lock); the file is written
    outside it, under the old writer's ``_io_lock`` (an in-flight flush of
    it lands first, later ones see ``_forgotten``), and a successor
    writer's first flush waits for that write (``_after``), so the
    tombstone can never overwrite the successor's file (critic,
    2026-09-25)."""
    home = _home_pairs()
    key = (str(home), pair)
    written = threading.Event()
    with _WRITERS_LOCK:
        w = _WRITERS.pop(key, None)
        if w is not None:
            now = _av_now()
            with w._lock:  # noqa: SLF001
                st = w._state  # noqa: SLF001
                if st["turn"] is not None:
                    w._close_turn_locked(None, "aborted", "", False, now)["note"] = reason  # noqa: SLF001
                for e in st["background"]:
                    st["background_lost"].append(dict(e, reason=reason, at=_av_iso(now)))
                w._cap(st["background_lost"], LIST_CAP)  # noqa: SLF001
                st.update(background=[], wake_pending=None, state="forgotten",
                          closed_at=_av_iso(now), closed_reason=reason,
                          updated_at=_av_iso(now), seq=st["seq"] + 1,
                          mut_seq=st["mut_seq"] + 1)
                text = json.dumps(st, indent=1)
                w._forgotten = True  # noqa: SLF001
                _RETIRED[key] = {"background_lost": [dict(e) for e in st["background_lost"]],
                                 "mut_seq": st["mut_seq"], "written": written}
    if w is not None:
        try:
            with w._io_lock:  # noqa: SLF001
                _atomic_write(w._path, text)  # noqa: SLF001
        except OSError:
            pass
        finally:
            written.set()
    try:
        (home / "activity" / pair / "pair.json").unlink(missing_ok=True)
        (home / "activity" / pair).rmdir()  # only if empty (no tombstone, no other owner)
    except OSError:
        pass


def reported_window(pair: str, model_key: str | None = None) -> dict | None:
    """The persisted CLI-reported window for ``pair`` ({tokens, model_key,
    model, source, at}), or None — also None when ``model_key`` is given and
    differs (the pair switched models since)."""
    data, _err = _av_read_json(_home_pairs() / "activity" / pair / "pair.json")
    rec = data.get("reported_window") if isinstance(data, dict) else None
    if not isinstance(rec, dict) or not rec.get("tokens"):
        return None
    if model_key is not None and rec.get("model_key") != model_key:
        return None
    return rec


_TASK_CACHE: dict = {}


def view(pair: str, *, grace_seconds: float = 5.0) -> dict:
    """``pair_activity_view`` for this process: our own writer's in-memory
    state stands in for its (up to a second older) file."""
    home = _home_pairs()
    announce()  # our own tasks must never read as a pre-0.16 owner
    with _WRITERS_LOCK:
        w = _WRITERS.get((str(home), pair))
    live = None
    if w is not None:
        published = w.published_seq()  # first: never ahead of the snapshot's truth
        live = {os.getpid(): dict(w.snapshot(), published_seq=published)}
    return pair_activity_view(home, pair, grace_seconds=grace_seconds,
                              task_cache=_TASK_CACHE, live_states=live)


def sweep(*, now: datetime | None = None,
          retention_seconds: float = DEAD_RETENTION_SECONDS) -> dict[str, int]:
    """MCP startup: persist dead owners' leftovers (pending background ->
    lost, open turn -> window entry; exactly what the view already shows),
    delete dead/exited files older than ``retention_seconds``, remove dead
    beacons. Other processes' LIVE files are never touched. Never raises."""
    now = now or _av_now()
    counts = {"marked_dead": 0, "deleted": 0, "beacons_removed": 0}
    home = _home_pairs()
    me = os.getpid()
    try:
        beacons = list((home / "activity_owners").glob("*.json"))
    except OSError:
        beacons = []
    for b in beacons:
        if not b.stem.isdigit() or int(b.stem) == me:
            continue
        data, err = _av_read_json(b)
        started = data.get("owner_started_at") if isinstance(data, dict) else None
        if err == "missing" or _av_owner_alive(int(b.stem), started):
            continue
        try:
            b.unlink(missing_ok=True)
            counts["beacons_removed"] += 1
        except OSError:
            pass
    try:
        pair_dirs = [p for p in (home / "activity").iterdir() if p.is_dir()]
    except OSError:
        pair_dirs = []
    for pdir in pair_dirs:
        for path in _av_owner_files(home, pdir.name):
            pid = int(path.name[:-5])
            if pid == me:
                continue
            data, _err = _av_read_json(path)
            if not isinstance(data, dict) or data.get("version") != ACTIVITY_SCHEMA_VERSION:
                continue  # unreadable or another schema: not ours to judge
            state = data.get("state") or "live"
            try:
                if state == "live":
                    if _av_owner_alive(pid, data.get("owner_started_at")):
                        continue
                    handoff = claude_handoff_view(home, pdir.name)
                    if handoff and handoff.get("server_pid") == pid:
                        continue  # retain the running turn until the receipt is reconciled
                    _atomic_write(path, json.dumps(_av_dead_owner_state(data, pid), indent=1))
                    counts["marked_dead"] += 1
                else:
                    ended = _av_parse(data.get("closed_at") or data.get("updated_at"))
                    if ended is not None and (now - ended).total_seconds() >= retention_seconds:
                        path.unlink(missing_ok=True)
                        counts["deleted"] += 1
            except OSError:
                continue
    return counts
