"""Read-only, stdlib snapshot for the Pairs pane. Never imports the package.

Use the installed wait.py's merged activity view and OS PID checks verbatim:
the pane must not call a queued task, pending background or expected wake idle.
No process is stopped, and no registry/task/activity/watch file is changed.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import heapq
import html
import json
import os
from pathlib import Path
import re
import runpy
import sys
import sqlite3
import time

JSON_LIMIT = 128 * 1024
TASK_LIMIT = 64 * 1024
BYTE_BUDGET = 4 * 1024 * 1024
FILE_BUDGET = 128
SCAN_BUDGET = 2048
TASK_BUDGET = 128
ROW_BUDGET = 64
WATCH_BUDGET = 24
TASK_READ_BUDGET = 48
ASYNC_SCAN_SECONDS = .15
ASYNC_POSIX_SCAN_CAP = 50000
# The server writes task files with task_id then pair_name first
# (AsyncTaskState field order, indent=2): ~100 bytes name the owner.
TASK_HEAD = 512
TASK_HEAD_PAIR = re.compile(rb'"pair_name"\s*:\s*"((?:[^"\\]|\\.)*)"')
RECENT_SECONDS = 2 * 60 * 60
WATCH_MAX_AGE = 7 * 24 * 3600


class Reads:
    """Hard I/O limits, including races where a file grows after stat()."""
    def __init__(self):
        self.bytes = 0
        self.files = 0
        self.partial = False
        self.memo = {}
        self.issues = set()
        self.budget_limited = False
        self.task_discovery_limited = False
        self.heads = 0
        self.log_bytes = 0  # main.log windows (log_window), outside BYTE_BUDGET
        self.stats = 0  # task files stat-ed for a date only (task_stamps), never opened

    def json(self, path, limit=JSON_LIMIT):
        path = Path(path)
        if path in self.memo:
            return self.memo[path]
        value = None
        try:
            size = path.stat().st_size
            if size > limit or size > BYTE_BUDGET - self.bytes or self.files >= FILE_BUDGET:
                self.partial = True
                self.budget_limited = True
                self.issues.add(str(path))
                self.memo[path] = None
                return None
            self.files += 1
            with path.open("rb") as stream:
                data = stream.read(min(limit, BYTE_BUDGET - self.bytes))
            self.bytes += len(data)
            value = json.loads(data)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            self.partial = True
            self.issues.add(str(path))
        self.memo[path] = value
        return value

    def head(self, path, size=TASK_HEAD):
        """The first bytes of a file, counted against the byte budget only: a
        name check, not a JSON read (v0.24 ``current``)."""
        if self.bytes + size > BYTE_BUDGET:
            self.partial = self.budget_limited = True
            return None
        try:
            with Path(path).open("rb") as stream:
                data = stream.read(size)
        except OSError:
            return None
        self.bytes += len(data)
        self.heads += 1
        return data

    def entries(self, directory, limit=SCAN_BUDGET):
        try:
            with os.scandir(directory) as entries:
                for index, entry in enumerate(entries):
                    if index >= limit:
                        self.partial = True
                        self.budget_limited = True
                        self.issues.add(str(directory))
                        break
                    yield entry
        except FileNotFoundError:
            pass
        except OSError:
            self.partial = True
            self.issues.add(str(directory))

    def task_entries(self, directory):
        # Windows DirEntry caches stat metadata from enumeration. A 2,048-entry
        # ceiling hid current tasks behind old history; bound elapsed work instead.
        deadline = time.monotonic() + ASYNC_SCAN_SECONDS
        try:
            with os.scandir(directory) as entries:
                for index, entry in enumerate(entries):
                    if time.monotonic() >= deadline or (os.name != "nt" and index >= ASYNC_POSIX_SCAN_CAP):
                        self.partial = self.budget_limited = self.task_discovery_limited = True
                        self.issues.add(str(directory))
                        break
                    yield entry
        except FileNotFoundError:
            pass
        except OSError:
            self.partial = self.task_discovery_limited = True
            self.issues.add(str(directory))


def foreign_task(path, only, previous, reads):
    """v0.24 ``current``: True when a discovered task file belongs to a pair
    other than ``only``, known without parsing it. A task's pair never
    changes, so a cached summary decides it whatever the file's mtime; else
    its first bytes do. A head that does not name a pair reads in full."""
    old = previous.get(path.name)
    pair = old.get("summary", {}).get("pair") if isinstance(old, dict) and isinstance(old.get("summary"), dict) else None
    if isinstance(pair, str):
        return pair != only
    match = TASK_HEAD_PAIR.search(reads.head(path) or b"")
    if not match:
        return False
    try:
        return json.loads(b'"' + match.group(1) + b'"') != only
    except ValueError:
        return False


def task_summaries(pairs, names, references, reader, reads, now, cache, show_all, only=None):
    """Recent metadata plus known-running task IDs; never retain result/prompt blobs."""
    folder = pairs / "async"
    previous = cache.get("tasks", {}) if isinstance(cache, dict) else {}
    if not isinstance(previous, dict):
        previous = {}
    candidates = {}
    # Active activity records and the prior refresh keep long-running tasks
    # eligible even when their file has not changed within the recent window.
    references = set(references)
    for filename, old in previous.items():
        summary = old.get("summary", {}) if isinstance(old, dict) else {}
        if summary.get("status") == "running" and (show_all or summary.get("pair") in names):
            references.add(filename[:-5] if filename.endswith(".json") else filename)
    if len(references) > TASK_BUDGET:
        reads.partial = True
        reads.budget_limited = True
        reads.task_discovery_limited = True
    for task_id in list(references)[:TASK_BUDGET]:
        if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
            continue
        path = folder / (task_id + ".json")
        try:
            candidates[path.name] = (path.stat(), path)
        except OSError:
            pass
    referenced = set(candidates)  # activity/cache references, before discovery adds recent files
    recent = []
    for entry in reads.task_entries(folder):
        if not entry.name.endswith(".json") or entry.name.startswith("."):
            continue
        try:
            stat = entry.stat()
        except OSError:
            reads.partial = True
            continue
        if entry.name in candidates:
            continue
        if stat.st_mtime < now.timestamp() - RECENT_SECONDS:
            continue
        recent.append((stat, Path(entry.path)))
    if str(folder) in reads.issues:
        reads.task_discovery_limited = True
    room = max(0, TASK_BUDGET - len(candidates))
    if len(recent) > room:
        reads.partial = True
        reads.budget_limited = True
        reads.task_discovery_limited = True
    for stat, path in heapq.nlargest(room, recent, key=lambda item: item[0].st_mtime_ns):
        candidates[path.name] = (stat, path)
    summaries, saved = [], {}
    cache_bytes = 0
    initial_reads = reads.files
    for filename, (stat, path) in candidates.items():
        old = previous.get(filename)
        if (isinstance(old, dict) and old.get("mtime") == str(stat.st_mtime_ns) and old.get("size") == stat.st_size
                and isinstance(old.get("summary"), dict)
                and (not old["summary"].get("self_woken") or "continues_task" in old["summary"])
                and ("denials" in old["summary"] or old["summary"].get("status") == "running")):
            summary = old["summary"]
        elif only is not None and filename not in referenced and foreign_task(path, only, previous, reads):
            continue  # another pair's task: never parsed for a one-pair check
        else:
            # Leave capacity for the selected pairs' activity and window data.
            if reads.files - initial_reads >= TASK_READ_BUDGET or reads.files >= FILE_BUDGET - 32:
                reads.budget_limited = True
                reads.task_discovery_limited = True
                continue
            data = reads.json(path, TASK_LIMIT)
            if not isinstance(data, dict):
                reads.task_discovery_limited = True
                continue
            summary = summarize_task(data, filename, reader)
        # Nanosecond timestamps exceed JavaScript's exact integer range; the
        # cache crosses the mod's JSON boundary between refreshes.
        saved_item = {"mtime": str(stat.st_mtime_ns), "size": stat.st_size, "summary": summary}
        item_bytes = len(json.dumps(saved_item).encode("utf-8"))
        if item_bytes > 8192:
            reads.partial = True
            continue
        if cache_bytes + item_bytes <= 256 * 1024:
            saved[filename] = saved_item
            cache_bytes += item_bytes
        if show_all or summary.get("pair") in names:
            summaries.append(summary)
    return summaries, {"tasks": saved}


def task_by_id(pairs, task_id, reads, reader, cache, saved, budget=None):
    """One task's summary by its full id: the previous refresh's cached
    summary while the file's size and mtime still match (a stat, no read),
    else one bounded read, cached for the next refresh. None when the id is
    unsafe, the file is missing or unreadable, or ``budget`` (a file count)
    is spent."""
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
        return None
    path = pairs / "async" / (task_id + ".json")
    try:
        stat = path.stat()
    except OSError:
        return None
    previous = cache.get("tasks", {}) if isinstance(cache, dict) else {}
    old = previous.get(path.name) if isinstance(previous, dict) else None
    if (isinstance(old, dict) and old.get("mtime") == str(stat.st_mtime_ns) and old.get("size") == stat.st_size
            and isinstance(old.get("summary"), dict)
            and ("denials" in old["summary"] or old["summary"].get("status") == "running")):
        summary = old["summary"]
    else:
        if budget is not None and reads.files >= budget:
            reads.budget_limited = True
            return None
        data = reads.json(path, TASK_LIMIT)
        if not isinstance(data, dict):
            return None
        summary = summarize_task(data, path.name, reader)
    item = {"mtime": str(stat.st_mtime_ns), "size": stat.st_size, "summary": summary}
    if len(json.dumps(saved).encode("utf-8")) + len(json.dumps(item).encode("utf-8")) < 256 * 1024:
        saved.setdefault("tasks", {})[path.name] = item
    return summary


# The full task id of a [send] line ("[HH:MM:SS] [send <uuid>] …").
SEND_FULL_ID = re.compile(r"^(?:\[[^\]\n]{0,40}\] )?\[send ([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\]", re.M)
LOGGED_TASKS = 2  # the newest sends a log window names, looked up when the task scan missed them


def logged_tasks(pairs, name, text, known, reads, reader, cache, saved):
    """The newest LOGGED_TASKS sends that ``text`` (a main.log window) names
    in full and ``known`` lacks: their task files are older than the recent
    scan's window (a pair idle for hours, or busy after a long gap), yet the
    newest finished one is the card's latest reply. At most LOGGED_TASKS
    bounded reads per row, none while the cached summaries still match."""
    have = {task.get("task_id") for task in known}
    ids = []
    for ident in reversed(SEND_FULL_ID.findall(text or "")):
        if ident not in ids:
            ids.append(ident)
        if len(ids) >= LOGGED_TASKS:
            break
    found = []
    for ident in ids:
        if ident in have:
            continue
        summary = task_by_id(pairs, ident, reads, reader, cache, saved, FILE_BUDGET - 32)
        if summary is not None and summary.get("pair") == name and summary.get("task_id") == ident:
            found.append(summary)
    return found


DATE_LINE = re.compile(r"^(?:\[[^\]\n]*\] ?)?=== DATE \d{4}-\d\d-\d\d ===", re.M)
STAMPED_TASKS = 8  # task files stat-ed per expanded row to date the turns before a log's first DATE line


def task_stamps(pairs, text, known, reads, cache=None, saved=None):
    """{task id[:8]: what dates it} for the sends named in full before the
    window's first DATE line (where dates are inferred) whose task the
    summaries lack: a summary this refresh or the last one already holds
    (``saved``, ``cache``: its started_at/finished_at), else, for the newest
    STAMPED_TASKS, the task file's mtime from one stat, no open. The mtime is
    the task's last write, at or after its finish, and maybe long after (a
    pair_poll rewrite): _stamp_anchor, bounded in _assign_dates."""
    marker = DATE_LINE.search(text or "")
    have = {task["task_id"][:8] for task in known if isinstance(task.get("task_id"), str)}
    held = {}
    for store in (cache, saved):
        items = store.get("tasks") if isinstance(store, dict) else None
        for item in (items.values() if isinstance(items, dict) else ()):
            summary = item.get("summary") if isinstance(item, dict) else None
            if isinstance(summary, dict) and isinstance(summary.get("task_id"), str) and summary.get("started_at"):
                held[summary["task_id"]] = summary
    stamps, stated = {}, 0
    for ident in reversed(SEND_FULL_ID.findall((text or "")[:marker.start() if marker else None])):
        if ident[:8] in have or ident[:8] in stamps:
            continue
        if ident in held:
            stamps[ident[:8]] = held[ident]
            continue
        if stated >= STAMPED_TASKS:
            continue
        stated += 1
        reads.stats += 1
        try:
            stamps[ident[:8]] = (pairs / "async" / (ident + ".json")).stat().st_mtime
        except OSError:
            stamps[ident[:8]] = None
    return {key: value for key, value in stamps.items() if value is not None}


def summarize_task(data, filename, reader):
    summary = reader["_av_task_summary"](data)
    summary.update(filename=filename, outcome=task_outcome(data))
    result = data.get("result")
    if isinstance(result, dict) and isinstance(result.get("model_used"), str):
        summary["model_used"] = result["model_used"][:160]
    context = result.get("context") if isinstance(result, dict) else None
    if isinstance(context, dict):
        summary["result_context"] = {key: context.get(key) for key in ("tokens_used", "tokens_max")}
    # The CLI's permission_denials (the pair's and its sub-agents' denied
    # calls): the turn divider's "n blocked" when higher than the log's count.
    # Always set (0 without a result), so a cached summary from a reader
    # before 0.4.1, without the key, is re-read once (task_summaries).
    denials = result.get("permission_denials") if isinstance(result, dict) else None
    summary["denials"] = len(denials) if isinstance(denials, list) else 0
    # 0.4.0 pane: a self-woken task names the send it continues; the key is
    # always set on self-woken summaries so a cached one from an older reader
    # (without it) is re-read once (task_summaries).
    continues = data.get("continues_task")
    if summary.get("self_woken") or isinstance(continues, str):
        summary["continues_task"] = continues[:64] if isinstance(continues, str) else None
    # pair_compact's task: its message is "/compact" or "/compact (steering: …)"
    # (server.py pair_compact); it writes no [send] line and has no reply.
    if isinstance(data.get("message"), str) and COMPACT_SEND.match(data["message"]):
        summary["compaction"] = True
    # 0.5.0: a queued send pair_queue(send_now=True) steered into a running
    # task reads done with no result; the reply comes on that task. Its
    # record is rewritten when it goes done, so no cached summary lacks this.
    into = data.get("sent_now_into")
    if isinstance(into, str) and into:
        summary["sent_now_into"] = into[:64]
    woken = data.get("woken_by")
    if isinstance(woken, list):
        summary["woken_by"] = [item[:64] for item in woken if isinstance(item, str)][:8]
    return summary


def compact_row(name, spec, watches=(), skipped=False, busy=False, undecided=False):
    return {"name": name, "backend": spec.get("backend") or "unknown", "model": spec.get("model") or "unknown",
            "status": "busy" if busy else "unknown" if undecided else "idle", "elapsed_s": None,
            "finished_at": None, "finished_ago_s": None, "outcome": None, "detail": None,
            "context": {"used": None, "window": None, "percent": None, "alert_at": None, "above_alert": False},
            "watches": list(watches), "partial": skipped, "details_skipped": skipped, "compact": True}


def activity_hints(pairs, names, reads):
    """Bounded stat-only pass; old idle owners never consume JSON read slots."""
    hints, paths = {}, {}
    remaining = SCAN_BUDGET
    for index, name in enumerate(names):
        files = []
        if remaining <= 0 or index >= SCAN_BUDGET:
            reads.budget_limited = True
            continue
        for entry in reads.entries(pairs / "activity" / name, min(16, remaining)):
            remaining -= 1
            if entry.name == "pair.json" or (entry.name.endswith(".json") and entry.name[:-5].isdigit()):
                try:
                    stat = entry.stat()
                except OSError:
                    continue
                files.append((stat.st_mtime, Path(entry.path)))
        files.sort(key=lambda item: item[0], reverse=True)
        paths[name] = [path for _, path in files if path.name != "pair.json"]
        hints[name] = max((at for at, _ in files), default=0)
    return hints, paths


def safe_pair(name):
    return (isinstance(name, str) and bool(name) and name not in (".", "..")
            and not any(c in name for c in "/\\:\0"))


def tail(path, size=8192):
    """Physical tail only: HH:MM:SS labels cannot order lines across days.

    A log entry can span lines (a multi-line tool result); continuation lines
    are folded into their entry with " / ", as single-line entries already are.
    """
    try:
        with path.open("rb") as stream:
            stream.seek(0, 2)
            offset = max(0, stream.tell() - size)
            stream.seek(offset)
            data = stream.read(size)
        lines = data.decode("utf-8", "replace").splitlines()
        cut = lines.pop(0) if offset and lines else None
        entries = []
        for line in lines:
            line = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line).rstrip()
            line = "".join(c if c.isprintable() else " " for c in line)
            # v0.24: the self-woken marker is the only "===" line the pane shows
            # (a turn with no pair_send behind it); other markers are bookkeeping.
            marker = re.match(r"^(?:\[\d{2}:\d{2}:\d{2}\]\s*)?=== (SELF-WOKEN TURN \()?", line)
            if not line.strip() or (marker and not marker.group(1)):
                continue
            if line.startswith("["):
                entries.append(line)
            elif entries:  # a continuation; one before the first entry was cut by the tail
                entries[-1] += " / " + line.strip()
        if not entries and cut is not None:
            # v0.24: one line longer than the window (a long tool result or
            # steer) left only its cut end, and dropping it blanked the list.
            # Keep that end, behind the line's own head when it is near enough.
            head = _line_head(path, offset)
            end = cut.strip()[-LONG_LINE_END:]
            entries.append(f"{head} … {end}" if head else f"… {end}")
        return entries
    except OSError:
        return []


LONG_LINE_END = 2000
LONG_LINE_SEARCH = 64 * 1024


def _line_head(path, offset):
    """The start of the line holding ``offset`` (its time and kind tags), if
    it begins within LONG_LINE_SEARCH bytes before it; else ''."""
    try:
        with path.open("rb") as stream:
            start = max(0, offset - LONG_LINE_SEARCH)
            stream.seek(start)
            before = stream.read(offset - start)
            newline = before.rfind(b"\n")
            if newline < 0 and start > 0:
                return ""
            stream.seek(start + newline + 1)
            head = stream.read(200).decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    head = head[0].rstrip() if head else ""
    return head if head.startswith("[") else ""


# 0.23.1: a sub-agent's own events carry "[sub-agent #N] " after the time
# (nested launches included).
SUB_LABEL = r"(?:\[sub-agent(?: #\d+)?\] )?"
SUB_LAUNCH = re.compile(r"^\[(\d\d:\d\d):\d\d\] " + SUB_LABEL + r"\[T-\d+\] \[-> sub-agent #(\d+): ([^\]]+)\] launching: ?(.*)$")
SUB_RETURN = re.compile(r"^\[\d\d:\d\d:\d\d\] " + SUB_LABEL + r"\[T-\d+\] \[<- sub-agent #(\d+) returned\](.*)$")
SUB_STARTED = re.compile(r"^\[\d\d:\d\d:\d\d\] " + SUB_LABEL + r"\[system:task_started\] local_agent (?:\(\w+\) )?([0-9a-f]{6,}): ?(.*)$")
SUB_ENDED = re.compile(r"^\[\d\d:\d\d:\d\d\] " + SUB_LABEL + r"\[system:task_notification\] task ([0-9a-f]{6,}) (?:completed|failed|stopped|killed)")
SUB_SCAN = 256 * 1024


def _project_dir(root, spec):
    cwd = spec.get("cwd")
    return root / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", cwd) if isinstance(cwd, str) else None


def subagents(root, name, text=None):
    """A Claude pair's sub-agents, running first then newest: launches and
    returns from the main log's recent tail, finished ones from their logs.
    ``text`` is that tail when the caller already read it (log_window);
    otherwise the last SUB_SCAN bytes are read here."""
    logs = root / "pairs" / "logs" / name
    found = {}
    try:
        names = [entry.name for entry in os.scandir(logs)]
    except OSError:
        names = []
    for filename in names:
        match = re.fullmatch(r"subagent-(\d+)-(.+)\.log", filename)
        if match:
            ident = int(match.group(1))
            found[ident] = {"id": ident, "type": match.group(2), "description": "", "status": "done", "at": None}
    if text is None:
        try:
            with (logs / "main.log").open("rb") as stream:
                size = stream.seek(0, 2)
                stream.seek(max(0, size - SUB_SCAN))
                text = stream.read(SUB_SCAN).decode("utf-8", "replace")
        except OSError:
            text = ""
    waiting = []  # launches whose task_started line has not been seen yet
    for line in text.splitlines():
        launch = SUB_LAUNCH.match(line)
        if launch:
            # Numbers restart when a pair is cleared: the newest launch wins.
            ident = int(launch.group(2))
            entry = {"id": ident, "type": launch.group(3), "description": launch.group(4).strip(),
                     "status": "running", "at": launch.group(1)}
            if (logs / f"subagent-{ident}-{entry['type']}.log").is_file() and ident in found:
                entry["status"] = found[ident]["status"]
            found[ident] = entry
            waiting.append(entry)
            continue
        started = SUB_STARTED.match(line)
        if started and waiting:
            # Parallel launches can log their starts out of order; match by description.
            entry = next((e for e in waiting if e["description"] == started.group(2).strip()), waiting[0])
            entry["agent"] = started.group(1)
            waiting.remove(entry)
            continue
        returned = SUB_RETURN.match(line)
        # A background launch "returns" at once; it ends with its task notification.
        if returned and int(returned.group(1)) in found and "Async agent launched" not in returned.group(2):
            found[int(returned.group(1))]["status"] = "done"
            continue
        ended = SUB_ENDED.match(line)
        if ended:
            for entry in found.values():
                if entry.get("agent") == ended.group(1):
                    entry["status"] = "done"
    rows = sorted(found.values(), key=lambda e: (e["status"] != "running", -e["id"]))
    return [{k: v for k, v in e.items() if k != "agent"} for e in rows[:12]], found


def _local(stamp):
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone().strftime("%H:%M:%S")
    except (TypeError, ValueError):
        return "--:--:--"


def sub_transcript(root, name, spec, ident, found):
    """The sub-agent's own transcript, named in its extracted log's header or
    found by the agent id its launch reported. Only paths inside the pair's
    own project folder's subagents directories are accepted."""
    entry = found.get(ident) or {}
    project = _project_dir(root, spec)
    agent = entry.get("agent")
    extracted = root / "pairs" / "logs" / name / f"subagent-{ident}-{entry.get('type', '')}.log"
    if extracted.is_file():
        try:
            with extracted.open("r", encoding="utf-8", errors="replace") as stream:
                head = stream.read(4096)
            match = re.search(r"=== source jsonl: (.+?\.jsonl) ===", head)
            path = Path(match.group(1)) if match else None
        except OSError:
            path = None
        # Numbers restart after a clear: an extracted log of an earlier run
        # with the same number names another agent's transcript.
        if path is not None and isinstance(agent, str) and not path.name.startswith(f"agent-{agent}"):
            extracted = None
        elif (path is not None and project is not None and path.parent.name == "subagents"
                and path.parent.parent.parent.resolve() == project.resolve()):
            return path, extracted
    else:
        extracted = None
    if project is not None and isinstance(agent, str):
        # The pair's session may have rotated since the launch: any session's folder.
        matches = sorted(project.glob(f"*/subagents/agent-{agent}*.jsonl"))
        if matches:
            return matches[0], extracted
    return None, extracted


def _jsonl_lines(path, size=64 * 1024):
    """A running sub-agent's transcript tail as main.log-style lines, tagged by
    tool-use id so an entry can be opened in full."""
    try:
        with path.open("rb") as stream:
            end = stream.seek(0, 2)
            stream.seek(max(0, end - size))
            data = stream.read(size)
    except OSError:
        return []
    lines = []
    for raw in data.splitlines()[1 if end > size else 0:]:
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        message = event.get("message") if isinstance(event, dict) else None
        if not isinstance(message, dict):
            continue
        at = _local(event.get("timestamp"))
        content = message.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text" and block.get("text"):
                role = "text" if message.get("role") == "assistant" else "sub-user"
                lines.append(f"[{at}] [{role}] " + " / ".join(block["text"].splitlines())[:400])
            elif kind == "tool_use":
                args = json.dumps(block.get("input"), ensure_ascii=False)[:300]
                lines.append(f"[{at}] [{block.get('id')}] [tool_use] {block.get('name')}({args})")
            elif kind == "tool_result":
                result = block.get("content")
                text = result if isinstance(result, str) else " ".join(
                    part.get("text", "") for part in result or [] if isinstance(part, dict))
                flag = " ERR" if block.get("is_error") else ""
                lines.append(f"[{at}] [{block.get('tool_use_id')}] [tool_result{flag}] "
                             + " / ".join(str(text).splitlines())[:300])
    return lines[-120:]


def subagent_activity(root, name, spec, ident, text=None):
    rows, found = subagents(root, name, text)
    if ident not in found:
        return None
    path, extracted = sub_transcript(root, name, spec, ident, found)
    entry = found[ident]
    # The sub-agent's own transcript has real times and covers background
    # sub-agents, which never get an extracted log; the log is the fallback.
    if path is not None and path.is_file():
        lines = _jsonl_lines(path)
    elif extracted is not None:
        lines = tail(extracted, 32 * 1024)
    else:
        lines = []
    return {"id": ident, "type": entry.get("type"), "description": entry.get("description", ""),
            "status": entry["status"], "logs": _mark_denials(lines)}


def task_outcome(data):
    status = data.get("status")
    if status == "failed":
        error = data.get("error") or ""
        if isinstance(error, str):
            if error.startswith("ORPHANED: "):
                return "orphaned"
            if error.startswith("CRASHED: "):
                return "crashed"
    return status


def latest_task(tasks, parse):
    """The pair's latest finished task summary (its reply is the latest reply)."""
    # A send that went into a running turn as a steer (sent_now_into) has no
    # reply of its own: the joined task's reply, when it ends, is the latest.
    completed = [t for t in tasks if t.get("status") != "running" and not t.get("sent_now_into")
                 and parse(t.get("finished_at"))]
    return max(completed, key=lambda t: parse(t["finished_at"])) if completed else None


def task_detail(pairs, tasks, reads, parse, window_turns=()):
    latest = latest_task(tasks, parse)
    filename = latest.get("filename") if latest else None
    data = None
    if isinstance(filename, str) and re.fullmatch(r"[A-Za-z0-9_-]+\.json", filename):
        data = reads.json(pairs / "async" / filename, TASK_LIMIT)
    data = data if isinstance(data, dict) else {}
    outcome = (latest.get("outcome") or latest.get("status")) if latest else None
    result = data.get("result")
    reply = result.get("response") if isinstance(result, dict) else None
    if not isinstance(reply, str) or outcome in ("orphaned", "failed", "stopped", "crashed"):
        reply = None  # supervision/error text is never a model reply
    at = parse(latest.get("finished_at")) if latest else None
    # v0.24: a turn that ended with background still pending is an interim
    # reply in a self-woken chain, not the previous task's final answer.
    interim = latest is not None and any(
        item.get("interim") for item in window_turns
        if isinstance(item, dict) and item.get("task_id") == latest.get("task_id"))
    # A compaction has no reply to show (summary flag, or its file when a
    # summary cached by an older reader lacks the flag).
    compaction = latest is not None and bool(latest.get("compaction") or (
        isinstance(data.get("message"), str) and COMPACT_SEND.match(data["message"])))
    return {"reply": reply, "reply_at": at.isoformat() if at else None, "outcome": outcome,
            "reply_interim": interim, "_compaction": compaction,
            "logs": [], "note": None if reply is not None or compaction
            or outcome in ("orphaned", "failed", "stopped", "crashed")
            else "Latest reply unavailable within the read limits."}


# 0.4.0 pane: one bounded main.log read per expanded row feeds the
# conversation, the pair's own tool activity and the sub-agent list.
LOG_CHUNK = 256 * 1024
LOG_READ = 1024 * 1024
LOG_TURNS = 6
# Per refresh, across every expanded row: three rows at the full 1 MiB (a
# typical row stops at 256-512 KiB, so 6-12 rows fit). Parsing runs at about
# 30 ms per 256 KiB, so a capped refresh stays well inside the reader timeout.
LOG_TOTAL = 3 * 1024 * 1024
CONV_ITEMS = 80
CONTINUED_LIST = 3  # a send divider's self-woken continuations listed; a count beyond
CONV_TEXT = 2000
LOG_LINES = 60
LOG_LINE_CHARS = 4000
TEXT_PREVIEW = 400  # the server's [text] cap: an older reply at this length was cut
HALF_DAY = 12 * 3600
# A log's creation time bounds its dates only when it is clearly before the
# last write (see conversation()): equal means the mtime was set, not earned.
BORN_MARGIN_S = 2.0
TURN_START = re.compile(rb"\n(?:\[[^\]\n]{0,40}\] )?(?:\[send |=== SELF-WOKEN TURN \()")
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
STAMP = re.compile(r"^\[(?:(\d{4}-\d\d-\d\d)[ T])?(\d\d):(\d\d):(\d\d)(?:\.\d+)?\] ?")
# A log entry's first line; anything else continues the entry before it
# (a multi-line tool result or text). Real lines are stamped; "[T-n] " and
# the kind labels also open one so stamp-less fixtures parse.
ENTRY_START = re.compile(r"^(?:\[(?:\d{4}-\d\d-\d\d[ T])?\d\d:\d\d:\d\d(?:\.\d+)?\]|\[T-\d+\] |\[sub-agent\b"
                         r"|\[(?:text|thinking|summary|user|status|error|system:[^\]]*)\]|\[(?:send|steer) )")
# The server cuts these previews before writing, newlines kept (runtime.py
# format_event: tool result 120, text 400, thinking 300, user 400, summary
# 200 chars), so a multi-line one spans lines up to that total. A stamped line
# inside that span with an earlier time is a quoted log line (a pair reading
# main.log), not an entry; a real next line is never earlier, bar a midnight
# wrap (> 12 h) or an override send stamped with its spawn time.
BUDGET_HEAD = re.compile(r"^(?:\[[^\]]*\] )?(?:\[sub-agent(?: #\d+)?\] )?"
                         r"(?:\[T-\d+\] \[(tool_result)(?: ERR)?\]|\[(text|thinking|user|summary)\]) ?")
PREVIEW_CAPS = {"tool_result": 120, "text": 400, "thinking": 300, "user": 400, "summary": 200}
TURN_LINE = re.compile(r"^(?:\[[^\]]*\] )?\[(?:send|steer) ")
DATE_MARK = re.compile(r"^(?:\[[^\]]*\] ?)?=== DATE (\d{4}-\d\d-\d\d) ===")
# The server dates these markers right after the kind (0.26, 2026-12-11):
# "=== RUNTIME START 2026-12-11 (…", "=== BACKGROUND LOST 2026-12-11 (kinds):
# why ===", "=== SELF-WOKEN TURN FAILED: 2026-12-11 — reason ===". Only a date
# in that place counts; an older, undated marker may hold one in its text.
DATED_MARK = re.compile(r"^=== (?:RUNTIME START|BACKGROUND LOST|SELF-WOKEN TURN (?:FAILED|STOPPED):) "
                        r"(\d{4}-\d\d-\d\d)(?=[\s:]|$)")
LEAD_DATE = re.compile(r"^\d{4}-\d\d-\d\d\s*(?:—|-{1,2})?\s*")
SEND_ID = re.compile(r"^(?:\[[^\]]*\] )?\[send ([^\]\s]*)\]")
# 0.26: a one-shot [send] line is stamped with its write time (when the
# process has run) and carries its start time first in the body:
# "[HH:MM:SS] [send <task>] (one-shot, started HH:MM:SS) <preview>".
# Warm and Codex sends have no such prefix.
ONE_SHOT = re.compile(r"^\(one-shot, started (\d\d:\d\d:\d\d)\)\s*")
COMPACT_SEND = re.compile(r"^/compact\b")
CONV_COMPACTED = re.compile(r"^=== COMPACTED (\S+) -> (\S+) tokens(?: \(([^)]*)\))? ===")
SUB_LINE = re.compile(r"^\[sub-agent(?: #\d+)?\]")
CONV_SEND = re.compile(r"^\[send ([^\]\s]*)\] ?(.*)$")
CONV_STEER = re.compile(r"^\[steer [^\]\s]*\] ?(.*)$")
CONV_TEXT_LINE = re.compile(r"^\[text\] ?(.*)$")
CONV_USER = re.compile(r"^\[user\] ?(.*)$")
CONV_WOKE = re.compile(r"^=== SELF-WOKEN TURN \(task ([^)\s]*)\)")
CONV_WOKE_END = re.compile(r"^=== SELF-WOKEN TURN (STOPPED|FAILED)\b[^:]*:? ?(.*?)(?: ===)?$")
CONV_TURN_END = re.compile(r"^=== TURN ([A-Z_]+)\b:? ?(.*?)(?: ===)?$")
CONV_LOST = re.compile(r"^=== BACKGROUND LOST\b[^:]*:? ?(.*?)(?: ===)?$")
OWN_TOOL = re.compile(r"^\[T-\d+\] ")
OWN_CALL = re.compile(r"^\[T-\d+\] \[(?:tool_use\]|-> sub-agent )")
SEND_MESSAGE = re.compile(r"^\[(T-\d+)\] \[tool_use\] SendMessage\((.*)$")
SUB_AGENT_ID = re.compile(r"^a[0-9a-f]{16}$")
# Server lines of 2026-12-11 (runtime.py send_failed_log_line, queue_edit_log_line,
# queue_cancel_log_line): a one-shot send that ran and failed, and pair_queue's
# edit / cancel of a queued send (never a [send] line: it isn't delivered).
CONV_SEND_FAILED = re.compile(r"^\[(error|stopped)\] send (\S+) (?:failed: ?|stopped by pair_stop:? ?)(.*)$")
CONV_QUEUE_EDIT = re.compile(r"^\[queue-edit ([^\]\s]*)\] ?(.*)$")
CONV_QUEUE_CANCEL = re.compile(r"^\[queue-cancel ([^\]\s]*)\]")
# 0.5.0: pair_queue(send_now=True) steered a queued send into a running task
# (runtime.queue_send_now_log_line; its text is the [steer] line before it).
CONV_QUEUE_SEND_NOW = re.compile(r"^\[queue-send-now ([^\]\s]*) -> ([^\]\s]*)\]")
CONV_KINDS = re.compile(r"^(?:===|\[(?:text|thinking|summary|user)\]|\[(?:send|steer|queue-edit|queue-cancel|queue-send-now) "
                        r"|\[error\] send \S+ failed:|\[stopped\] send \S+ stopped by pair_stop)")
LOG_NOISE = re.compile(r"^\[T-\d+\] (?:\[<- sub-agent #\d+ returned\].*Async agent launched|\[background launch: agent\])")
# Denied tool calls: the one place that recognises them (denial()). Tool
# activity shows each as the canonical "[T-n] [denied] Tool(args) — reason"
# (_mark_denials), which the pane parses; a turn's divider counts them by tag.
# DENIED_LINE (groups: tag, body) and DENIED_BODY (groups: call, reason) read
# the server's dedicated per-call line (0.27+, Claude pairs; written just
# before the turn's "=== TURN" line):
#   [HH:MM:SS] [T-N] [denied] Tool({input, first 120 chars})[ — reason: <160>]
# with "[T-N] " absent when the call wasn't logged. Without it (older servers,
# Codex) a denial is a "[T-n] [tool_result ERR]" whose text starts with a
# refusal of the permission system, a safety check or a PreToolUse hook, in
# the CLI's own words (DENIED_REASON, matched at the start: a command's own
# error output starts "exit N" or "Exit code N"). REJECTED is also the CLI's
# text for an interrupt: a denial only when the turn did not then end as an
# interrupt or stop (_interrupted, and a stopped task record).
DENIED_LINE = re.compile(r"^(?:\[(T-\d+|toolu_\w+)\] )?\[denied\] ?(.*)$")
DENIED_RESULT = re.compile(r"^\[(T-\d+|toolu_\w+)\] \[tool_result ERR\] ?(.*)$")
DENIED_REASON = re.compile(
    r"This (?:Bash |PowerShell )?command requires approval"
    r"|This (?:Bash|PowerShell) command contains multiple operations\. The following parts? requires? approval"
    r"|This command changes directory before running a version-control command"
    r"|Commands that change directories and write via output redirection require explicit approval"
    r"|Claude requested permissions to \w+"
    r"|Permission for this \w+ (?:was|has been) denied"
    r"|PreToolUse:\S* hook error"
    r"|The server-side auto mode classifier gave no verdict"
    r"|[\w ]+ in this command can't be checked before it runs"
    r"|\S+ (?:reads a file by a relative path after a cd in a compound command"
    r"|uses a parameter or complex path expression|may receive a path from an upstream pipeline"
    r"|receives its path from a pipeline expression|appears inside a control-flow or chain statement)"
    r"|Glob patterns in paths cannot be statically validated|UNC network paths require manual approval"
    r"|Command name is a dynamic expression which cannot be statically validated"
    r"|The user doesn't want to proceed with this tool use")
REJECTED = re.compile(r"The user doesn't want to proceed with this tool use")
INTERRUPT_ENDS = ("ERROR_DURING_EXECUTION", "STOPPED")
TOOL_CALL = re.compile(r"^\[(T-\d+|toolu_\w+)\] \[tool_use\] ?(.*)$")
# A DENIED_LINE body: "Tool(args)", then " — reason: why" (the server's
# form; a bare " — why" is the pane's canonical line); either may be missing.
DENIED_BODY = re.compile(r"^(?:([\w.-]+\(.*?\))(?: — (?:reason: )?|$))?(.*)$", re.DOTALL)
TASK_REF =re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F-]*)?$")  # not "untracked"
TURN_END_LABELS = ("stopped", "failed", "self-woken turn stopped", "self-woken turn failed")


def log_window(path, reads=None, limit=None):
    """main.log's tail, read backward in LOG_CHUNK steps up to LOG_READ bytes,
    stopping once it holds LOG_TURNS turn starts (or reaches the file start);
    a cut first line is dropped. None when the log can't be read. ``limit``
    (the refresh's remaining LOG_TOTAL) bounds the read further: a window it
    stopped short is marked ``capped`` (the caller shows no details)."""
    most = LOG_READ if limit is None else max(0, min(LOG_READ, limit))
    data, chunks, turns = b"", 0, 0
    try:
        with path.open("rb") as stream:
            size = position = stream.seek(0, 2)
            stat = os.fstat(stream.fileno())
            mtime = stat.st_mtime
            # Its creation time: st_birthtime where the platform has it, else
            # st_ctime on Windows (elsewhere st_ctime is the last change).
            born = getattr(stat, "st_birthtime", None) or (stat.st_ctime if os.name == "nt" else None)
            while position > 0 and size - position < most:
                at = max(0, position - LOG_CHUNK, size - most)
                stream.seek(at)
                data = stream.read(position - at) + data
                position, chunks = at, chunks + 1
                turns = len(TURN_START.findall((b"" if position else b"\n") + data))
                if turns >= LOG_TURNS:
                    break
    except OSError:
        return None
    if reads is not None:
        reads.log_bytes += len(data)
    capped = most < LOG_READ and position > 0 and turns < LOG_TURNS
    text = data.decode("utf-8", "replace")
    if position > 0:
        cut = text.find("\n")
        text = text[cut + 1:] if cut >= 0 else ""
    return {"text": text, "mtime": mtime, "born": born, "start": position, "size": size, "read": len(data),
            "chunks": chunks, "capped": capped}


def _clean(line):
    line = ANSI.sub("", line)
    return "".join(c if c.isprintable() else " " for c in line)


def _secs(stamp):
    return int(stamp.group(2)) * 3600 + int(stamp.group(3)) * 60 + int(stamp.group(4)) if stamp else None


def _spawn_stamped(line, kind, dated, sends):
    """True when ``line``, stamped earlier than the open entry ``kind`` and
    inside its preview span, is still a real entry: a one-shot send's [send]
    line, which servers before 0.26 write when its process ends but stamp
    with its spawn time. A window with a DATE marker comes from 0.26+, which
    stamps lines when written: nothing is exempt after one (``dated``).
    Before it, a [send] naming one of the pair's tasks (``sends``, id[:8])
    is real after any entry, and a send/steer after a tool result as before.
    Remove once 0.25 logs no longer matter."""
    if dated:
        return False
    send = SEND_ID.match(line)
    if send and _divider_task(send.group(1)) in sends:
        return True
    return kind == "tool_result" and bool(TURN_LINE.match(line))


def _entries(text, sends=()):
    """Log entries in physical order, each [head line, continuation lines…]
    (folded with " / " for display, as tail() does). ``sends``: the first
    8 chars of the pair's task ids (_spawn_stamped)."""
    entries, budget, head, kind, dated = [], 0, None, None, False
    sends = {send for send in sends if send}
    for line in text.splitlines():
        line = _clean(line)
        start = bool(ENTRY_START.match(line) or DATE_MARK.match(line))
        if start and len(line) < budget:  # it fits in the open preview: quoted?
            stamp = STAMP.match(line)
            if stamp is None:
                start = bool(DATE_MARK.match(line))  # real lines are stamped (a bare DATE marker aside)
            elif head is not None and 0 < head - _secs(stamp) <= HALF_DAY:
                start = _spawn_stamped(line, kind, dated, sends)  # earlier than its entry: quoted?
        if start:
            dated = dated or bool(DATE_MARK.match(line))
            entries.append([line.rstrip()])
            preview = BUDGET_HEAD.match(line)
            kind = (preview.group(1) or preview.group(2)) if preview else None
            budget = PREVIEW_CAPS[kind] - len(line) + preview.end() if preview else 0
            head = _secs(STAMP.match(line))
        elif entries:  # one before the first entry belongs to a cut entry
            entries[-1].append(line)
            budget -= len(line) + 1
    return entries


def _folded(parts):
    return parts[0] + "".join(" / " + part.strip() for part in parts[1:] if part.strip())


def own_logs(entries):
    """The pair's own tool/system lines, newest LOG_LINES: no sub-agent lines,
    no conversation kinds, no background-launch bookkeeping."""
    lines, plain, interrupted = [], set(), _interrupted(entries)
    for index, parts in enumerate(entries):
        stamp = STAMP.match(parts[0])
        rest = parts[0][stamp.end():] if stamp else parts[0]
        if SUB_LINE.match(rest) or CONV_KINDS.match(rest) or DATE_MARK.match(parts[0]):
            continue
        if LOG_NOISE.match(rest):
            continue
        if index in interrupted:
            plain.add(len(lines))
        lines.append(_cut(_folded(parts), LOG_LINE_CHARS))
    return _mark_denials(lines, plain)[-LOG_LINES:]


def _interrupted(entries):
    """Indices of the entries whose refused result is REJECTED text in a turn
    that then ended as an interrupt or stop (INTERRUPT_ENDS, a self-woken
    turn stopped): the CLI's interrupt, not a denial."""
    found, pending = set(), []
    for index, parts in enumerate(entries):
        rest = _unlabelled(parts[0])[1]
        result = DENIED_RESULT.match(rest)
        if result and REJECTED.match(result.group(2)):
            pending.append(index)
            continue
        if CONV_SEND.match(rest) or CONV_WOKE.match(rest):
            pending = []
            continue
        ended, woke = CONV_TURN_END.match(rest), CONV_WOKE_END.match(rest)
        if ended or woke:
            if (ended and ended.group(1) in INTERRUPT_ENDS) or (woke and woke.group(1) == "STOPPED"):
                found.update(pending)
            pending = []
    return found


def _unlabelled(line):
    """``line`` without its stamp and sub-agent label: (prefix, rest)."""
    stamp = STAMP.match(line)
    rest = line[stamp.end():] if stamp else line
    label = re.match(r"\[sub-agent(?: #\d+)?\] ", rest)
    cut = len(line) - len(rest) + (label.end() if label else 0)
    return line[:cut], line[cut:]


def denial(rest):
    """(tag, call, reason) when ``rest`` (a log entry without its stamp and
    sub-agent label) records a denied tool call, else None. ``tag`` (T-n or
    a tool-use id) and ``call`` ("Tool(args)") may be None."""
    line = DENIED_LINE.match(rest)
    if line:
        body = DENIED_BODY.match(line.group(2))
        return line.group(1), body.group(1), body.group(2) or ""
    result = DENIED_RESULT.match(rest)
    if result and DENIED_REASON.match(result.group(2)):
        return result.group(1), None, result.group(2)
    return None


def _mark_denials(lines, plain=()):
    """Tool activity lines with each denied call as one canonical
    "[T-n] [denied] Tool(args) — reason" line: the call line it answers
    (same tag, when still listed) goes, and a call logged both ways (a
    dedicated line and a refused result) shows once. Lines at the indices
    ``plain`` (an interrupt's refusal, _interrupted) stay as they are."""
    out, calls, shown = [], {}, {}
    for number, line in enumerate(lines):
        if number in plain:
            out.append(line)
            continue
        prefix, rest = _unlabelled(line)
        call = TOOL_CALL.match(rest)
        if call:
            calls[call.group(1)] = len(out)
        denied = denial(rest)
        if denied:
            tag, said, reason = denied
            at = calls.pop(tag, None) if tag else None
            if at is not None:
                if said is None and out[at] is not None:
                    said = TOOL_CALL.match(_unlabelled(out[at])[1]).group(2)
                out[at] = None
            merged = tag in shown
            if merged:  # the same call again (the server's line comes at turn end): one
                index, before, why, first = shown[tag]  # line, where the call was, with what each said
                said, reason, prefix = said or before, reason or why, first
            line = prefix + (f"[{tag}] " if tag else "") + "[denied] " + " — ".join(
                part for part in (said, reason) if part)
            if merged:
                out[index] = line
                shown[tag] = (index, said, reason, prefix)
                continue
            if tag:
                shown[tag] = (len(out), said, reason, prefix)
        out.append(line)
    return [line for line in out if line is not None]


def _valid_date(text):
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _assign_dates(rows, mtime, born=None):
    """Each row's local date: set by a DATE marker (or a dated stamp/marker),
    carried forward with a day added on a > 12 h backward clock jump; rows
    before the first one are inferred backward from it, or from the log's
    mtime when there is none (a > 12 h forward jump = the day before).
    Before the first marker (_anchored_dates) a row's ``anchor``, its turn's
    date from the task record, is a reference too, and ``born`` (the log's
    creation date, when known) is the earliest date inferred."""
    first = next((index for index, row in enumerate(rows) if row["set"]), None)
    # An anchor can't fall after the first marker's date (or the last write's,
    # with none) nor before the log was created: such a record or mtime (a
    # task file rewritten days later) dates nothing.
    latest = rows[first]["set"] if first is not None else datetime.fromtimestamp(mtime).date()
    for row in rows[:first]:
        if row.get("anchor") and (row["anchor"] > latest or (born is not None and row["anchor"] < born)):
            row["anchor"] = None
    if first is not None:
        current, previous, marker = None, None, False
        for row in rows[first:]:
            if row["set"]:
                current = row["set"]
            elif (marker and row["secs"] is not None and previous is not None
                    and row["secs"] > previous + HALF_DAY):
                # Written just after the first write of a day, stamped before
                # midnight: a one-shot send carries its spawn time (runtime.py
                # send_log_line ``at``) and the DATE line is the append's own.
                row["date"] = current - timedelta(days=1)
                continue
            elif row["secs"] is not None and previous is not None and row["secs"] < previous - HALF_DAY:
                current += timedelta(days=1)
            row["date"] = current
            marker = bool(row["set"]) and bool(DATE_MARK.match(row["parts"][0]))
            if row["secs"] is not None:
                previous = row["secs"]
        date = rows[first]["set"]
        following = next((row["secs"] for row in rows[first:] if row["secs"] is not None and row["date"] == date), None)
        end = first
    else:
        local = datetime.fromtimestamp(mtime)
        date, following, end = local.date(), local.hour * 3600 + local.minute * 60 + local.second, len(rows)
    _anchored_dates(rows[:end], date, following, born)


def _anchored_dates(rows, date, following, born):
    """Dates for the rows before the first marker, which have no written date:
    inferred backward from the marker (``date``, ``following``: its date and
    the time of the first row on it) or the log's mtime, restarting at each
    anchored row. After an anchor the date is also carried forward from it;
    where the two disagree a day went by unlogged in between, and it is
    placed at the longest pause between rows there."""
    back = []
    for row in reversed(rows):
        if row.get("anchor"):
            date, following = row["anchor"], row["secs"]
        elif row["secs"] is not None:
            if following is not None and row["secs"] > following + HALF_DAY:
                date -= timedelta(days=1)
            following = row["secs"]
        back.append(date)
    back.reverse()
    current, previous, segment = None, None, []
    for index, row in enumerate(rows + [None]):
        if row is None or row.get("anchor"):
            if segment and any(forward != back[at] for at, forward, _ in segment):
                # Before the longest pause: carried forward; from it on: inferred backward.
                pause = max(range(len(segment)), key=lambda n: segment[n][2])
                for n, (at, forward, _) in enumerate(segment):
                    back[at] = forward if n < pause else back[at]
            if row is None:
                break
            current, previous, segment = row["anchor"], row["secs"], []
        elif current is not None:
            gap = (row["secs"] - previous) % 86400 if row["secs"] is not None and previous is not None else 0
            if row["secs"] is not None and previous is not None and row["secs"] < previous - HALF_DAY:
                current += timedelta(days=1)
            segment.append((index, current, gap))
            if row["secs"] is not None:
                previous = row["secs"]
    for row, date in zip(rows, back):
        row["date"] = max(date, born) if born is not None and not row.get("anchor") else date


def _norm(text):
    return " ".join(text.split())


def _send_message(payload):
    """(to, text) from a SendMessage tool_use preview (JSON cut at 120 chars,
    then ")"); to is None when it can't be recovered."""
    raw = payload[:-1] if payload.endswith(")") else payload
    try:
        args = json.loads(raw)
    except ValueError:
        args = None
    if isinstance(args, dict):
        to = args.get("to") if isinstance(args.get("to"), str) else None
        parts = [args.get(key) for key in ("summary", "message") if isinstance(args.get(key), str) and args.get(key)]
        return to, " — ".join(parts) or raw
    to = re.search(r'"to"\s*:\s*"((?:[^"\\]|\\.)*)"', raw)
    parts = []
    for key in ("summary", "message"):
        found = re.search(r'"' + key + r'"\s*:\s*"((?:[^"\\]|\\.)*)(")?', raw)
        if found and found.group(1):
            parts.append(_json_fragment(found.group(1)) + ("" if found.group(2) else "…"))
    return (_json_fragment(to.group(1)) if to else None), " — ".join(parts) or raw


def _local_stamp(value, parse):
    at = parse(value) if value is not None else None
    if at is None:
        return None, None
    at = at.astimezone()
    return at.strftime("%H:%M:%S"), at.date()


def _anchor(task, secs, parse):
    """The local date on which a divider stamped ``secs`` (seconds into its
    day) falls inside its task's run (started_at to finished_at, or now when
    still running, a minute's slack each side), or None when no single date
    fits or the record lacks the times."""
    start = parse(task.get("started_at")) if task and secs is not None else None
    if start is None:
        return None
    end = parse(task.get("finished_at")) if task.get("finished_at") else datetime.now(timezone.utc)
    if end is None or end < start:
        return None
    start, end = start.astimezone() - timedelta(minutes=1), end.astimezone() + timedelta(minutes=1)
    fits, day = [], start.date()
    while day <= end.date() and len(fits) < 2:
        at = (datetime.combine(day, datetime.min.time()) + timedelta(seconds=secs)).astimezone()
        if start <= at <= end:
            fits.append(day)
        day += timedelta(days=1)
    return fits[0] if len(fits) == 1 else None


def _stamp_anchor(secs, mtime):
    """The local date of a [send] divider stamped ``secs`` into its day whose
    task file was last written at ``mtime`` (epoch). The send was written
    before its task's last write and, for a turn, within 12 h of it: of the
    mtime's date and the day before, the one date that puts the stamp in
    [mtime - 12 h, mtime + 1 min] (the two candidates are 24 h apart, so at
    most one fits). None when neither fits (a file rewritten long after)."""
    if secs is None or mtime is None:
        return None
    last = datetime.fromtimestamp(mtime)
    for day in (last.date(), last.date() - timedelta(days=1)):
        at = datetime.combine(day, datetime.min.time()) + timedelta(seconds=secs)
        if last - timedelta(seconds=HALF_DAY) <= at <= last + timedelta(minutes=1):
            return day
    return None


def _divider_task(raw):
    """A divider's task: the id's first 8 chars, None for "untracked" etc."""
    return raw[:8] if TASK_REF.match(raw or "") else None


def conversation(window, tasks, latest, reply, parse, entries=None, stamps=None):
    """The 0.4.0 Details conversation (oldest first, ≤ CONV_ITEMS) from one
    log window (``entries``: its _entries, when already split) plus the
    latest finished task (``latest``, its ``reply``). An unreadable log
    still yields the latest reply item."""
    if entries is None:
        entries = _entries(window["text"]) if window else []
    by_prefix = {}
    for task in tasks:
        if isinstance(task.get("task_id"), str) and task["task_id"]:
            by_prefix.setdefault(task["task_id"][:8], task)
    rows = []
    for parts in entries:
        stamp = STAMP.match(parts[0])
        rest = parts[0][stamp.end():] if stamp else parts[0]
        marker = DATE_MARK.match(parts[0])
        dated = _valid_date(marker.group(1)) if marker else _valid_date(stamp.group(1)) if stamp else None
        if dated is None and DATED_MARK.match(rest):
            dated = _valid_date(DATED_MARK.match(rest).group(1))
        # A divider naming a task the reader has: that task's run dates it.
        named = CONV_SEND.match(rest) or CONV_WOKE.match(rest)
        key = _divider_task(named.group(1)) if named and not dated else None
        task = by_prefix.get(key) if key else None
        anchor = _anchor(task, _secs(stamp), parse) if task else None
        held = (stamps or {}).get(key) if key and not task and CONV_SEND.match(rest) else None
        if anchor is None and held:
            # A summary held from an earlier read, else its task file's mtime (task_stamps).
            anchor = _anchor(held, _secs(stamp), parse) if isinstance(held, dict) else _stamp_anchor(_secs(stamp), held)
        rows.append({"parts": parts, "rest": rest, "set": dated, "date": None,
                     "at": "{}:{}:{}".format(*stamp.groups()[1:]) if stamp else None,
                     "secs": _secs(stamp), "anchor": anchor})
    if rows:
        # A creation time at or after the last write is no bound: a copied
        # file (Windows, Linux), or one whose mtime was set back (macOS, like
        # BSD utimes(2), lowers st_birthtime to an mtime set before it — a
        # restore or `cp -p`; seen on CI 2026-12-13 as born == mtime).
        born = window.get("born")
        _assign_dates(rows, window["mtime"], datetime.fromtimestamp(born).date()
                      if born and born < window["mtime"] - BORN_MARGIN_S else None)
    groups = [[]]  # groups[n]: turn n's items; groups[n][0] is its divider for n > 0
    events = [[]]  # each turn's turn-end event items
    last_text, tool_after = None, False
    denied = {}  # turn number: tags of the denied tool calls logged in it (the pair's and its sub-agents')
    last_call = {}  # turn number: the index in its group just after its latest own tool call

    def add(kind, text, row, **extra):
        item = {"kind": kind, "turn": len(groups) - 1, "at": row["at"],
                "date": row["date"].isoformat() if row["date"] else None,
                "text": _cut(text, CONV_TEXT) if isinstance(text, str) else None}
        item.update(extra)
        groups[-1].append(item)
        return item

    def turn_task():
        """The 8-char task of the turn being read (None before the first divider)."""
        return groups[-1][0].get("task") if len(groups) > 1 and groups[-1] else None

    def event(label, text, row):
        item = add("event", text or None, row, label=label)
        if label in TURN_END_LABELS:
            events[-1].append(item)

    interrupted = _interrupted(entries)
    rejected = {}  # turn number: tags of REJECTED refusals counted, dropped if its record says stopped
    for index, row in enumerate(rows):
        rest, parts = row["rest"], row["parts"]
        bare = _unlabelled(parts[0])[1]
        found = denial(bare) if index not in interrupted else None
        if found:  # by tag: a call logged both ways counts once
            seen = denied.setdefault(len(groups) - 1, [])
            if found[0] is None or found[0] not in seen:
                seen.append(found[0])
            if DENIED_RESULT.match(bare) and REJECTED.match(found[2]):
                rejected.setdefault(len(groups) - 1, []).append(found[0])
        if SUB_LINE.match(rest) or DATE_MARK.match(parts[0]):
            continue
        send, woke = CONV_SEND.match(rest), CONV_WOKE.match(rest)
        if send or woke:
            groups.append([])
            events.append([])
            last_text, tool_after = None, False
            if send:
                body, spawned = send.group(2), None
                found = ONE_SHOT.match(body)
                if found:
                    spawned = found.group(1)
                    body = body[found.end():]
                at_row = row
                if spawned:
                    # Started before midnight, written after it: the day before.
                    secs = int(spawned[:2]) * 3600 + int(spawned[3:5]) * 60 + int(spawned[6:])
                    late = row["date"] and row["secs"] is not None and secs > row["secs"] + HALF_DAY
                    at_row = dict(row, at=spawned, date=row["date"] - timedelta(days=1) if late else row["date"])
                compact = bool(COMPACT_SEND.match(body.strip()))
                add("turn", None, at_row, start="compaction" if compact else "send",
                    task=_divider_task(send.group(1)))
                said = add("send", _one_line(body, CONV_TEXT), at_row)
                if _capped(body, SEND_LOG_CAP):
                    said.update(more=True, ref=_divider_task(send.group(1)))
            else:
                task = _divider_task(woke.group(1))
                continues = (by_prefix.get(task) or {}).get("continues_task") if task else None
                add("turn", None, row, start="self_woken", task=task,
                    continues=continues[:8] if isinstance(continues, str) and continues else None)
            continue
        steer = CONV_STEER.match(rest)
        if steer:
            said = add("steer", _one_line(steer.group(1), CONV_TEXT), row)
            if _capped(steer.group(1), STEER_LOG_CAP):
                said.update(more=True, ref=turn_task())
            continue
        failed = CONV_SEND_FAILED.match(rest)
        if failed:
            # It follows its send's [send] line; that send's turn takes it. A
            # window that cut the [send] off gets a divider for it here.
            task = _divider_task(failed.group(2))
            number = next((n for n in range(len(groups) - 1, 0, -1) if groups[n][0].get("start") in
                           ("send", "compaction") and groups[n][0].get("task") == task), None)
            if number is None:
                groups.append([])
                events.append([])
                last_text, tool_after = None, False
                add("turn", None, row, start="send", task=task)
                number = len(groups) - 1
            item = {"kind": "event", "turn": number, "at": row["at"],
                    "date": row["date"].isoformat() if row["date"] else None,
                    "text": _one_line(failed.group(3).strip("() "), CONV_TEXT) or None,
                    "label": "failed" if failed.group(1) == "error" else "stopped"}
            groups[number].append(item)
            events[number].append(item)
            if number == len(groups) - 1:
                last_text = None
            continue
        sent_now = CONV_QUEUE_SEND_NOW.match(rest)
        if sent_now:
            add("event", None, row, label="queued send sent now", task=_divider_task(sent_now.group(1)),
                into=_divider_task(sent_now.group(2)))
            continue
        edited = CONV_QUEUE_EDIT.match(rest)
        cancelled = CONV_QUEUE_CANCEL.match(rest) if not edited else None
        if edited or cancelled:
            add("event", _one_line(edited.group(2), CONV_TEXT) if edited else None, row,
                label="queued send edited" if edited else "queued send cancelled",
                task=_divider_task((edited or cancelled).group(1)))
            continue
        text = CONV_TEXT_LINE.match(rest)
        if text:
            raw = "\n".join([text.group(1)] + parts[1:])
            last_text = add("text", _one_line(raw, CONV_TEXT), row)
            last_text["_norm"], last_text["_cut"] = _norm(raw), len(raw.rstrip()) >= TEXT_PREVIEW
            # The log line's trailing whitespace is gone (_entries), so a cut
            # at a space or a paragraph break reads up to two characters short.
            if len(raw.rstrip()) >= TEXT_PREVIEW - 2:
                last_text.update(more=True, ref=turn_task())
            tool_after = False
            continue
        user = CONV_USER.match(rest)
        if user:
            body = "\n".join([user.group(1)] + parts[1:])
            tag = PEER_TAG.search(body)
            if tag:
                name = _peer_name(tag)
                end = body.find(PEER_END, tag.end())
                # Lenient and optional: incoming peer messages are not in
                # main.log today. label = the sender's name (the UI's "from …").
                add("from_session", _one_line(body[tag.end():end if end >= 0 else None], CONV_TEXT), row,
                    label=name or "session")
            continue
        if OWN_TOOL.match(rest):
            if OWN_CALL.match(rest):
                tool_after = tool_after or last_text is not None
                last_call[len(groups) - 1] = len(groups[-1])
            message = SEND_MESSAGE.match(rest)
            if message:
                to, said = _send_message(_folded([message.group(2)] + parts[1:]))
                if to is not None and not SUB_AGENT_ID.match(to):
                    add("to_session", _one_line(said, CONV_TEXT), row,
                        to="session" if to.startswith("uds:") else _cut(to, 80), tag=message.group(1))
            continue
        ended = CONV_WOKE_END.match(rest)
        if ended:
            event("self-woken turn " + ended.group(1).lower(),
                  _one_line(LEAD_DATE.sub("", ended.group(2)), CONV_TEXT), row)
            last_text = None
            continue
        ended = CONV_TURN_END.match(rest)
        if ended:
            kind = ended.group(1)
            if kind in ("SUCCESS", "COMPLETED"):
                if last_text is not None and not tool_after:
                    last_text.update(kind="reply", latest=False, truncated=last_text["_cut"])
            else:
                detail = re.sub(r"^\(\d+ms\)\s*", "", ended.group(2)).strip()
                event("stopped" if kind == "STOPPED" else "failed", _one_line(detail, CONV_TEXT), row)
            last_text = None
            continue
        compacted = CONV_COMPACTED.match(rest)
        if compacted:
            how = f" ({compacted.group(3)})" if compacted.group(3) else ""
            add("event", f"{compacted.group(1)} → {compacted.group(2)} tokens{how}", row, label="compacted")
            continue
        lost = CONV_LOST.match(rest)
        if lost:
            event("background lost", _one_line(lost.group(1), CONV_TEXT), row)
    # main.log has no crash line: a turn's task record says how it ended. A
    # stopped/orphaned/crashed record relabels the turn's own end event (a
    # soft interrupt logs TURN ERROR_DURING_EXECUTION); a failed one keeps it.
    for number in range(1, len(groups)):
        task = by_prefix.get(groups[number][0].get("task")) if groups[number][0].get("task") else None
        outcome = (task.get("outcome") or task.get("status")) if task else None
        if outcome not in ("stopped", "orphaned", "crashed", "failed"):
            continue
        if events[number]:
            ended = events[number][-1]
            if outcome == "stopped":
                ended["label"] = ("self-woken turn stopped" if ended["label"].startswith("self-woken")
                                  else "stopped")
            elif outcome != "failed":
                ended["label"] = outcome
            continue
        at, date = _local_stamp(task.get("finished_at"), parse)
        groups[number].append({"kind": "event", "turn": number, "at": at,
                               "date": date.isoformat() if date else None, "text": None, "label": outcome})
    # Denied calls per turn, on its divider: those logged in it, or the task
    # record's count (the CLI's permission_denials) when that is higher.
    for number in range(1, len(groups)):
        task = by_prefix.get(groups[number][0].get("task")) if groups[number][0].get("task") else None
        recorded = task.get("denials") if task else None
        logged = denied.get(number, [])
        if task and (task.get("outcome") or task.get("status")) == "stopped":
            logged = [tag for tag in logged if tag not in rejected.get(number, ())]  # an interrupt's words
        total = max(len(logged), recorded if type(recorded) is int else 0)
        if total:
            groups[number][0]["denied"] = total
    latest_item = None
    if latest is not None:
        key = _divider_task(latest.get("task_id") if isinstance(latest.get("task_id"), str) else None)
        at, date = _local_stamp(latest.get("finished_at"), parse)
        latest_item = {"kind": "reply", "turn": 0, "at": at, "date": date.isoformat() if date else None,
                       "text": None, "latest": True}
        compaction = bool(latest.get("compaction"))
        if compaction:
            latest_item["compaction"] = True
        number = next((n for n in range(len(groups) - 1, 0, -1) if key and groups[n][0].get("task") == key), None)
        if number is not None:
            # The log's copy of this reply goes: the reply folded from the
            # turn's final message (after its last own tool call), and texts
            # the reply holds. A turn can log more than one result (a wake on
            # background work inside the same task, a phantom one at a session
            # init): a reply folded before a later tool call is mid-turn text
            # the pair wrote, and stays.
            said = _norm(reply) if isinstance(reply, str) else None
            tail = last_call.get(number, 0)
            final = next((index for index in range(len(groups[number]) - 1, tail - 1, -1)
                          if groups[number][index]["kind"] == "reply"), None)
            # A reply folded before a later tool call holding the reply's words
            # (no reply followed that call) is a copy too.
            groups[number] = [entry for index, entry in enumerate(groups[number]) if index != final and not (
                said and entry["kind"] in ("text", "reply") and entry.get("_norm") and entry["_norm"] in said)]
            if compaction:
                groups[number][0]["start"] = "compaction"
            groups[number].append(latest_item)
        else:
            # No divider in the window (a failed delivery writes no [send]
            # line, or it scrolled out): a turn of its own, before the first
            # divider that started after the task finished, else last.
            start_at, start_date = _local_stamp(latest.get("started_at"), parse)
            woken = bool(latest.get("self_woken"))
            divider = {"kind": "turn", "turn": 0, "at": start_at or at,
                       "date": (start_date or date).isoformat() if (start_date or date) else None, "text": None,
                       "start": "self_woken" if woken else "compaction" if compaction else "send", "task": key}
            if woken:
                continues = latest.get("continues_task")
                divider["continues"] = continues[:8] if isinstance(continues, str) and continues else None
            if type(latest.get("denials")) is int and latest["denials"] > 0:
                divider["denied"] = latest["denials"]
            finished = (latest_item["date"], at) if at and latest_item["date"] else None
            number = next((n for n in range(1, len(groups)) if finished and groups[n][0]["date"]
                           and groups[n][0]["at"] and (groups[n][0]["date"], groups[n][0]["at"]) > finished),
                          len(groups))
            groups.insert(number, [divider, latest_item])
    # A send's divider names the self-woken turns that continued it (its
    # report may be there): self-woken dividers in the window, and self-woken
    # task summaries the reader has, whose divider may be out of the window.
    woken = {}
    for group in groups[1:]:
        head = group[0]
        if head.get("start") == "self_woken" and head.get("continues") and head.get("task"):
            woken.setdefault(head["continues"], {})[head["task"]] = f"{head['date'] or ''}T{head['at'] or ''}"
    for task in tasks:
        continues, ident = task.get("continues_task"), task.get("task_id")
        if task.get("self_woken") and isinstance(continues, str) and continues and isinstance(ident, str) and ident:
            at, day = _local_stamp(task.get("started_at"), parse)
            woken.setdefault(continues[:8], {}).setdefault(ident[:8], f"{day.isoformat() if day else ''}T{at or ''}")
    for group in groups[1:]:
        head = group[0]
        later = woken.get(head.get("task")) if head.get("start") == "send" and head.get("task") else None
        if later:
            ordered = sorted(later, key=lambda ident: (later[ident], ident))
            head["continued"] = ordered[:CONTINUED_LIST]
            if len(ordered) > CONTINUED_LIST:
                head["continued_count"] = len(ordered)
    items, pinned = [], set()
    for number, group in enumerate(groups):
        holds_latest = any(entry is latest_item for entry in group)
        for entry in group:
            entry["turn"] = number
            entry.pop("_norm", None)
            entry.pop("_cut", None)
            if holds_latest and (entry is latest_item or (number and entry is group[0])):
                pinned.add(len(items))  # the latest reply and its divider survive the trim
            items.append(entry)
    # Trimmed to CONV_ITEMS, newest kept, plus the pinned items and the
    # divider of every turn that keeps an item: without its divider a turn's
    # items would be drawn under the turn before.
    dividers = {entry["turn"]: index for index, entry in enumerate(items) if entry["kind"] == "turn"}
    for room in range(CONV_ITEMS, 0, -1):
        keep = pinned | set(range(max(0, len(items) - room), len(items)))
        keep |= {dividers[items[index]["turn"]] for index in list(keep) if items[index]["turn"] in dividers}
        if len(keep) <= max(CONV_ITEMS, len(pinned)):
            break
    return [entry for index, entry in enumerate(items) if index in keep]


TURN_MESSAGE_CHARS = 2000
LAST_SEND_CHARS = 600
QUEUED_PREVIEW_CHARS = 300
QUEUED_LIST = 3
WOKE_AFTER_LIST = 3
WOKE_SLACK_SECONDS = 2
# Task states whose turn is (or may still be) executing; queued ones wait,
# the others are finished or dead and are reported as attention instead.
EXECUTING_STATES = ("running", "detached", "finishing_after_restart", "legacy")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
FAR_FUTURE = datetime(9999, 1, 1, tzinfo=timezone.utc)


def _cut(text, limit):
    return text if len(text) <= limit else text[:limit] + "…"


def _task_ref(value):
    """A task id for the pane, or None: wait.py's merged view names a task
    file without one "?" (activity.py), and the pane's type is string | null."""
    return value if isinstance(value, str) and value and value != "?" else None


def _one_line(text, limit):
    return _cut(re.sub(r"\s+", " ", " / ".join(part.strip() for part in text.splitlines() if part.strip())), limit)


def task_message(pairs, task_id, reads):
    """A task's raw message within the shared read budget; None, never an error."""
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
        return None
    path = pairs / "async" / (task_id + ".json")
    if path not in reads.memo:
        try:
            if path.stat().st_size > TASK_LIMIT:
                return None  # a huge prompt only costs the message, not a budget notice
        except OSError:
            return None
    data = reads.json(path, TASK_LIMIT)
    message = data.get("message") if isinstance(data, dict) else None
    return message if isinstance(message, str) else None


def queued_message(home, name, task_id):
    """0.4.0 ``queued``: _queued_message, with ``editable`` always set
    (False whenever there is no editable queued send)."""
    result = _queued_message(home, name, task_id)
    result.setdefault("editable", False)
    return result


def _queued_message(home, name, task_id):
    """0.4.0 ``queued``: a queued send's full text, for the pane's Edit, or
    why there is none. A send's task file stores its message as the caller
    wrote it (a pane send with its prefix); the server adds any
    claude-squared note at delivery, but a trailing one is stripped all the
    same, so an edit never carries it back. Same rules as the snapshot's task
    reads: a task id of [A-Za-z0-9_-] only, under the 64 KiB task cap, and
    only a still-queued send of this pair."""
    gone = {"message": None, "note": "no queued send by that id"}
    if not safe_pair(name) or not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
        return gone
    pairs = Path(home).expanduser().resolve() / "pairs"
    path = pairs / "async" / (task_id + ".json")
    try:
        if path.stat().st_size > TASK_LIMIT:
            return {"message": None, "note": f"its text is over the {TASK_LIMIT // 1024} KiB the pane reads"}
    except OSError:
        return gone
    reads = Reads()
    data = reads.json(path, TASK_LIMIT)
    if not isinstance(data, dict):
        return {"message": None, "note": "its task file could not be read"}
    if data.get("pair_name") != name:
        return gone
    status = data.get("status")
    if status != "running":
        return {"message": None, "note": f"it already ended ({status})" if isinstance(status, str) and
                re.fullmatch(r"[a-z_]{1,32}", status) else "it already ended"}
    if data.get("queued") is not True:
        return {"message": None, "note": "it was already delivered"}
    message = task_message(pairs, task_id, reads)
    if not isinstance(message, str) or not message.strip():
        return {"message": None, "note": "its text could not be read"}
    editable, note = queue_editable(pairs, data)
    return {"message": _strip_note(message), "note": note, "editable": editable}


def queue_editable(pairs, data):
    """(editable, note) for a queued send's record, as pair_queue decides:
    the record says ``queue_editable`` (servers from before pair_queue never
    do) and its owner server is alive, by wait.py's task-owner check (alive
    unless known dead or a later process on its PID)."""
    if data.get("queue_editable") is not True:
        return False, "not an editable send"
    script = pairs / "wait.py"
    try:
        reader = runpy.run_path(str(script)) if script.is_file() else {}
    except Exception:
        reader = {}
    check, parse = reader.get("_av_task_owner_alive"), reader.get("_av_parse")
    owner = data.get("owner_pid")
    if not callable(check) or not callable(parse):
        return True, None  # liveness unknown
    if not isinstance(owner, int) or isinstance(owner, bool) or owner <= 0:
        return False, "its MCP server has exited"
    try:
        alive = check(owner, parse(data.get("started_at")))
    except Exception:
        return True, None
    return (True, None) if alive else (False, "its MCP server has exited")


def _text(value, limit):
    """A display string from activity data: malformed (non-string) values
    read as "" rather than a repr, and the writer's caps are re-applied."""
    return _cut(value, limit) if isinstance(value, str) else ""


def turn_info(pairs, view, tasks, owners, reads, parse):
    """v0.24: what a busy pair is doing now — the open activity turn (not the
    oldest running task, which may be a queued send), plus its queued sends.

    Every string field stays a string and every nullable one is None (never a
    raw non-string) whatever a malformed activity or task file holds."""
    def iso(stamp):
        at = parse(stamp)
        return at.isoformat() if at else None

    def newest(items):
        return max(items, key=lambda item: parse(item.get("started_at")) or EPOCH) if items else None

    ident = _task_ref

    summaries = {task.get("task_id"): task for task in tasks}
    running = [item for item in view["running_tasks"] if isinstance(item, dict)]
    turns = [item for item in view["turns"] if isinstance(item, dict)]
    open_turn = newest(turns)
    turn = None
    if open_turn is not None:
        kind = open_turn.get("kind")
        kind = "self_woken" if kind == "self_woken" else "send" if kind in ("send", None) else "task"
        count = open_turn.get("steer_count")
        turn = {"task_id": ident(open_turn.get("task_id")), "kind": kind,
                "started_at": iso(open_turn.get("started_at")),
                "steer_count": count if type(count) is int and count > 0 else 0, "last_steer": None}
        if open_turn.get("runtime") == "appserver":
            turn["runtime"] = "appserver"
        steer = open_turn.get("last_steer")
        if isinstance(steer, dict):
            turn["last_steer"] = {"at": iso(steer.get("at")), "preview": _text(steer.get("preview"), QUEUED_PREVIEW_CHARS)}
    else:
        executing = newest([item for item in running if item.get("state") in EXECUTING_STATES])
        if executing is not None:
            # A self-woken task with no activity turn still needs the
            # self-woken treatment: its message is boilerplate.
            woken = executing.get("self_woken") or (summaries.get(executing.get("task_id")) or {}).get("self_woken")
            turn = {"task_id": ident(executing.get("task_id")), "kind": "self_woken" if woken else "task",
                    "started_at": iso(executing.get("started_at"))}
            if executing.get("codex_runtime") == "appserver":
                turn["runtime"] = "appserver"
    if turn is not None and turn["kind"] == "self_woken":
        start = parse(turn["started_at"])
        finished = [(parse(item.get("ended_at")), item) for item in view["background_finished"]
                    if isinstance(item, dict)]
        finished = sorted(((at, item) for at, item in finished if at is not None and (
            start is None or (at - start).total_seconds() <= WOKE_SLACK_SECONDS)),
            key=lambda entry: entry[0], reverse=True)
        # v0.24: work that outlived a turn is what wakes the pair; a completion
        # inside a turn is delivered there. Sub-agent-owned work that never
        # wakes it (v0.23.5 wakes=False) is not marked in the activity file,
        # so it cannot be told apart here.
        finished = [entry for entry in finished if entry[1].get("outlived_turn") is True] or finished
        turn["woke_after"] = [{"kind": _text(item.get("kind"), 80) or "unknown",
                               "description": _text(item.get("description"), 160),
                               "status": _text(item.get("status"), 40), "ended_at": at.isoformat()}
                              for at, item in finished[:WOKE_AFTER_LIST]]
        # v0.24: only a send that existed when the turn began preceded it; a
        # later one is queued behind it, not what it continues.
        sends = [task for task in tasks if not task.get("self_woken") and ident(task.get("task_id"))
                 and not (task.get("status") == "running" and task.get("queued"))
                 and (start is None or (parse(task.get("started_at")) or FAR_FUTURE) <= start)]
        last = newest(sends)
        activity = owners.get(open_turn.get("pid")) if open_turn is not None else None
        opener = ident(activity.get("window_task_id")) if isinstance(activity, dict) else None
        opened = parse(activity.get("window_started_at")) if isinstance(activity, dict) else None
        if opener is not None and (last is None or (opener not in summaries and opened is not None
                                                    and (parse(last.get("started_at")) or EPOCH) < opened)):
            # The send that opened this window, when its task file could not
            # be summarized (a finished send holds its reply and can exceed
            # the task read limit) or the 2-hour scan aged it out of a long
            # self-woken chain; an older readable send is not the last one.
            last = {"task_id": opener}
        task_id = last.get("task_id") if last else None
        if task_id is not None:
            message = task_message(pairs, task_id, reads)
            turn["last_send"] = {"task_id": task_id,
                                 "message": _cut(message, LAST_SEND_CHARS) if message is not None else None,
                                 "at": iso(last.get("started_at"))}
        else:
            turn["last_send"] = None
    elif turn is not None:
        message = task_message(pairs, turn["task_id"], reads)
        turn["message"] = _cut(message, TURN_MESSAGE_CHARS) if message is not None else None
    waiting = sorted((item for item in running if item.get("state") == "queued"),
                     key=lambda item: parse(item.get("started_at")) or FAR_FUTURE)
    queued = []
    for item in waiting[:QUEUED_LIST]:
        message = task_message(pairs, item.get("task_id"), reads)
        # The view's "queued" state already means its owner server is alive
        # (or not known dead): wait.py's task-owner check. The record was
        # read for the message (reads.memo), so this costs no read.
        record = reads.memo.get(pairs / "async" / (str(item.get("task_id")) + ".json"))
        queued.append({"task_id": _task_ref(item.get("task_id")),
                       "preview": _one_line(message, QUEUED_PREVIEW_CHARS) if message is not None else "",
                       "at": iso(item.get("started_at")),
                       "editable": isinstance(record, dict) and record.get("queue_editable") is True})
    return turn, queued, len(waiting)


def queued_only(view):
    """v0.24: busy solely because sends wait in the queue — nothing executes."""
    handoff = view.get("claude_handoff")
    return (view["verdict"] == "busy" and not view["turns"] and not view["background"]
            and not view["wake_pending"] and bool(view["running_tasks"])
            and all(item.get("state") == "queued" for item in view["running_tasks"])
            and not (isinstance(handoff, dict) and handoff.get("detached") and handoff.get("alive")))


def context_fill(reader, view, spec, defaults):
    """Last activity-file fill and the watcher's threshold, without a model call."""
    context = view.get("context") or {}
    reported = view.get("reported_window") or {}
    window = context.get("window") or reported.get("tokens")
    if (context.get("window_source") == "inferred" and type(reported.get("tokens")) is int
            and reported["tokens"] > 0
            and (reported.get("backend") or "claude") == (context.get("backend") or "claude")):
        window = reported["tokens"]
    used = context.get("used")
    if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
        window = None
    if (not isinstance(used, int) or isinstance(used, bool) or used < 0
            or (window is not None and used > window)):
        used = None
    headroom = defaults.get("context_alert_headroom")
    if not isinstance(headroom, int) or isinstance(headroom, bool) or headroom < 0:
        headroom = None
    # Match pair_status and wait.py's Alert.level, including the persisted
    # Codex compaction limit and per-pair override. The pane marks the current
    # level; unlike wait.py's exit 8 it need not observe a crossing first.
    threshold = reader["context_alert_threshold"](
        window, headroom, context.get("backend") or reported.get("backend") or "claude",
        context.get("auto_compact_token_limit") or reported.get("auto_compact_token_limit"),
        reader["_alert_at"](spec))
    return {"used": used, "window": window,
            "percent": used * 100 / window if used is not None and window else None,
            "alert_at": threshold, "above_alert": bool(threshold and used is not None and used >= threshold)}


def display_model(spec, view, tasks, parse):
    """Resolve floating aliases only from already-read, same-family evidence."""
    requested = spec.get("model") or "unknown"
    if not isinstance(requested, str) or re.search(r"\d", requested) or spec.get("backend") not in (None, "claude", "codex"):
        return requested
    alias = re.escape(re.sub(r"^claude-", "", requested))
    pattern = (r"gpt-\d+(?:\.\d+)?-" + alias + r"(?:-|$)" if spec.get("backend") == "codex"
               else r"claude-" + alias + r"-\d")
    reported = view.get("reported_window") or {}
    key = reported.get("model_key")
    candidates = []
    if not key or (isinstance(key, str) and key.split("|", 1)[0] == requested):
        candidates.append((parse(reported.get("at")), reported.get("model")))
    candidates.extend((parse(task.get("finished_at")), task.get("model_used")) for task in tasks)
    candidates = [(at, model) for at, model in candidates
                  if at is not None and isinstance(model, str) and re.match(pattern, model)]
    return max(candidates, key=lambda item: item[0])[1] if candidates else requested


def snapshot(home, session=None, show_all=True, expanded=(), cache=None, focus=None, only=None):
    """``only`` (v0.24 ``current``): one pair by the same rules, opening no
    other pair's activity or task file (task files are told apart by a
    cached summary or their first bytes), so the interrupt's re-check is short."""
    pairs = Path(home).expanduser().resolve() / "pairs"
    script = pairs / "wait.py"
    if not script.is_file():
        return {"rows": [], "error": "Start the pair MCP server to install wait.py in this Claude home."}
    reader = runpy.run_path(str(script))
    view_fn = reader["pair_activity_view"]
    parse = reader["_av_parse"]
    now = reader["_av_now"]()
    reads = Reads()
    def view_read(path, **kwargs):
        value = reads.json(path)
        return (value, None) if value is not None else (None, "missing or bounded read")

    view_fn.__globals__["_av_read_json"] = view_read
    proc = reader["_av_proc"]
    pids = {}

    def process(pid):
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return False, None
        if pid not in pids:
            pids[pid] = proc(pid)
        return pids[pid]

    view_fn.__globals__["_av_proc"] = process
    registry = reads.json(pairs / "registry.json", 2 * 1024 * 1024)
    specs = registry.get("pairs") if isinstance(registry, dict) else None
    error = None
    if not isinstance(specs, dict):
        specs = {}
        error = "Pair registry unavailable; showing observable work only."
    defaults = reads.json(pairs / "defaults.json")
    if not isinstance(defaults, dict):
        defaults = {}
    watches = {}
    watch_paths = []
    for entry in reads.entries(pairs / "watches"):
        path = Path(entry.path)
        if path.suffix != ".json":
            continue
        try:
            modified = entry.stat().st_mtime
            if modified >= now.timestamp() - WATCH_MAX_AGE:
                watch_paths.append((modified, path))
        except OSError:
            pass
    if len(watch_paths) > WATCH_BUDGET:
        reads.budget_limited = True
    for _, path in sorted(watch_paths, reverse=True)[:WATCH_BUDGET]:
        record = reads.json(path, 8192)
        if not isinstance(record, dict) or record.get("version") != 1 or not safe_pair(record.get("pair")):
            continue
        if only is not None and record["pair"] != only:
            continue
        if not show_all and record.get("session_id") != session:
            continue
        done = reads.json(path.with_suffix(".done"), 8192)
        if record.get("state") == "done" or (isinstance(done, dict) and done.get("state") == "done"
                and done.get("hook_pid") == record.get("hook_pid") and done.get("started_at") == record.get("started_at")):
            continue
        started = parse(record.get("started_at"))
        manager_session = record.get("session_id")
        if started is None or not isinstance(manager_session, str) or not manager_session:
            continue
        alive, born = process(record.get("hook_pid"))
        if alive is False or (born is not None and born > started.timestamp() + 2):
            continue  # gone, or another process reused the watcher PID
        watches.setdefault(record["pair"], []).append({
            "session_id": manager_session, "cwd": record.get("cwd"), "hook_pid": record["hook_pid"],
            "started_at": record["started_at"], "elapsed_s": max(0, (now - started).total_seconds()),
            "verified": alive is True,
        })
    names = set(specs) | set(watches) if show_all else set(watches)
    if only is not None:
        # Kept even with no registry entry or activity directory: a forgotten
        # pair's running task makes it a row in the full snapshot too.
        names = {only} if safe_pair(only) else set()
    elif show_all:
        names.update(e.name for e in reads.entries(pairs / "activity") if e.is_dir())
    names = sorted(n for n in names if safe_pair(n))
    # Task summaries and stat hints rank work before we spend the shared file
    # budget on activity. Registry-only rows survive every detail limit.
    hints, candidates = activity_hints(pairs, names, reads)
    cutoff = now.timestamp() - RECENT_SECONDS
    activity_busy, activity_references = set(), set()
    primary = sorted(names, key=lambda name: (name not in watches, -hints.get(name, 0), name))
    for name in primary:
        for path in candidates.get(name, []):
            pid = int(path.stem)
            alive, born = process(pid)
            if alive is False or (born is not None and born > hints.get(name, 0) + 2):
                continue
            if reads.files >= FILE_BUDGET - TASK_READ_BUDGET:
                reads.budget_limited = True
                break
            data = reads.json(path)
            if not isinstance(data, dict) or data.get("state", "live") != "live":
                continue
            turn = data.get("turn")
            if turn or data.get("background") or data.get("wake_pending"):
                activity_busy.add(name)
            if isinstance(turn, dict) and isinstance(turn.get("task_id"), str):
                activity_references.add(turn["task_id"])
    tasks, saved = task_summaries(pairs, set(names), activity_references, reader, reads, now, cache,
                                  show_all and only is None, only) if names else ([], {})
    tasks_by_pair = {}
    for task in tasks:
        if safe_pair(task.get("pair")):
            tasks_by_pair.setdefault(task["pair"], []).append(task)
    busy = activity_busy | {name for name, items in tasks_by_pair.items() if any(t.get("status") == "running" for t in items)}
    recent_tasks = {name for name, items in tasks_by_pair.items()
                    if any(parse(t.get("finished_at")) and parse(t["finished_at"]).timestamp() >= cutoff for t in items)}
    if show_all:
        names = list(set(names) | busy | recent_tasks)
    selected = busy | set(watches) | recent_tasks | {name for name in names if hints.get(name, 0) >= cutoff}
    names.sort(key=lambda name: (0 if name in busy else 1 if name in watches else 2 if name in selected else 3,
                                  -hints.get(name, 0), name))
    owner_files = {}
    view_fn.__globals__["_av_scan_tasks"] = lambda *args, **kwargs: tasks
    view_fn.__globals__["_av_owner_files"] = lambda root, name: owner_files.get(name, [])
    rows = []
    detail_bytes = 0
    detailed = 0
    for name in names:
        spec = specs.get(name) if isinstance(specs.get(name), dict) else {}
        waiting = watches.get(name, [])
        if name not in selected:
            if name not in specs:
                continue  # forgotten pairs' old activity directories are not idle pairs
            # A global task-history cap does not invalidate a complete, old
            # per-pair activity scan. With no such evidence, retain unknown.
            undecided = (name not in hints or (reads.task_discovery_limited and not candidates.get(name))
                       or str(pairs / "activity" / name) in reads.issues)
            rows.append(compact_row(name, spec, waiting, skipped=undecided, undecided=undecided))
            continue
        nonregistry_work = name in busy or name in recent_tasks
        paths = candidates.get(name, [])
        meta = pairs / "activity" / name / "pair.json"
        required = sum(1 for path in paths + [meta] if path not in reads.memo and path.is_file())
        if (detailed >= ROW_BUDGET or reads.files + required > FILE_BUDGET or reads.bytes >= BYTE_BUDGET
                or str(pairs / "activity" / name) in reads.issues):
            reads.budget_limited = True
            if name in specs or nonregistry_work:
                rows.append(compact_row(name, spec, waiting, skipped=True, busy=name in busy,
                                        undecided=name not in recent_tasks or reads.task_discovery_limited))
            continue
        detailed += 1
        owner_files[name] = paths
        reads.json(meta)
        references = set()
        for path in paths:
            activity = reads.json(path)
            turn = activity.get("turn") if isinstance(activity, dict) else None
            if isinstance(turn, dict) and isinstance(turn.get("task_id"), str):
                references.add(turn["task_id"])
            if name in expanded and isinstance(activity, dict):
                finished_turns = [item for item in activity.get("window_turns", []) if isinstance(item, dict)
                                  and item.get("ended_at") and isinstance(item.get("task_id"), str)]
                if finished_turns:
                    references.add(max(finished_turns, key=lambda item: str(item["ended_at"]))["task_id"])
        known_ids = {task.get("task_id") for task in tasks}
        for task_id in sorted(references - known_ids):
            if len(tasks) >= TASK_BUDGET:
                reads.budget_limited = True
                break
            summary = task_by_id(pairs, task_id, reads, reader, cache, saved)
            if summary is not None:
                tasks.append(summary)
        if any(reads.memo.get(path) is None and str(path) in reads.issues for path in paths + [meta]):
            if name in specs or nonregistry_work:
                rows.append(compact_row(name, spec, waiting, skipped=True, busy=name in busy, undecided=True))
            continue
        view = view_fn(pairs, name, now=now)
        attention = any(t.get("state") in ("orphaned", "finished_detached") for t in view["running_tasks"])
        starts = [parse(item.get("started_at")) for key in ("turns", "running_tasks", "background")
                  for item in view[key]]
        starts += [parse(item.get("since")) for item in view["wake_pending"]]
        starts = [start for start in starts if start is not None]
        started = min(starts) if starts else parse(view.get("window_started_at"))
        context = view.get("context") or {}
        pair_tasks = [task for task in tasks if task.get("pair") == name]
        completions = [(parse(item.get("ended_at") or item.get("finished_at")), item.get("outcome") or item.get("status"))
                       for item in view["window_turns"] + view["background_finished"] + pair_tasks
                       if item.get("status") != "running" and not item.get("sent_now_into")]
        completions = [(at, status) for at, status in completions if at is not None]
        finished, outcome = max(completions, key=lambda item: (item[0], item[1] in ("orphaned", "crashed"))) if completions else (None, None)
        if name not in specs and view["verdict"] != "busy" and not (finished and finished.timestamp() >= cutoff):
            continue
        orphaned = any(t.get("state") == "orphaned" for t in view["running_tasks"])
        status = "orphaned" if orphaned else "needs attention" if attention else view["verdict"]
        if status in ("idle", "settling") and outcome in ("orphaned", "failed", "stopped", "crashed"):
            status = outcome
        if status == "busy" and queued_only(view):
            status = "queued"  # v0.24: an undelivered send is not work in progress
        # Idle Claude runtimes can have no current context record. Reuse a
        # bounded stored SendResult, but never restore pre-compaction usage or
        # Codex cumulative usage. The merged view already keeps old owner reports.
        if (spec.get("backend", "claude") == "claude" and view["verdict"] == "idle"
                and context.get("used") is None and "implausible_used" not in context):
            after = [parse(item.get("at")) for item in view["compactions"]]
            after = [at for at in after if at is not None]
            results = []
            for path in owner_files[name]:
                activity = reads.json(path)
                ctx = activity.get("context") if isinstance(activity, dict) else None
                if isinstance(ctx, dict):
                    results.append((parse(ctx.get("at")), ctx))
            for task in pair_tasks:
                ctx = task.get("result_context")
                if isinstance(ctx, dict):
                    results.append((parse(task.get("finished_at")),
                                    {"used": ctx.get("tokens_used"), "window": ctx.get("tokens_max")}))
            results = [(at, ctx) for at, ctx in results if at is not None and (not after or at >= max(after))
                       and type(ctx.get("used")) is int and type(ctx.get("window")) is int
                       and 0 <= ctx["used"] <= ctx["window"] and ctx["window"] > 0]
            if results:
                at, ctx = max(results, key=lambda item: item[0])
                view["context"] = dict(ctx, backend="claude", at=at.isoformat())
        fill = context_fill(reader, view, spec, defaults)
        # A formerly expanded row may have aged into the collapsed Idle group
        # since the UI's previous snapshot. Gate detail using this snapshot too.
        detail = name in expanded and (not show_all or waiting or attention or view["verdict"] == "busy"
                                      or status in ("orphaned", "crashed")
                                      or (finished and (now - finished).total_seconds() <= RECENT_SECONDS))
        window, capped = None, False
        if detail:
            # 0.4.0: one bounded log read feeds the conversation, the pair's
            # own tool activity and the sub-agent list.
            window = log_window(pairs / "logs" / name / "main.log", reads, LOG_TOTAL - reads.log_bytes)
            capped = window is not None and window["capped"]
            if capped:
                # This refresh's LOG_TOTAL is spent: no log, but the latest
                # reply stays (a turn of its own, as for an unreadable log).
                window = None
            # 0.4.1: sends the window names whose task files the recent scan missed.
            logged = logged_tasks(pairs, name, window["text"] if window else "", pair_tasks, reads, reader, cache, saved)
            tasks.extend(logged)
            pair_tasks += logged
        details = task_detail(pairs, pair_tasks, reads, parse, view["window_turns"]) if detail else None
        if details is not None:
            if orphaned:
                details.update(reply=None, outcome="orphaned", note=None)
            latest = latest_task(pair_tasks, parse)
            if details.pop("_compaction", False) and latest is not None:
                latest = dict(latest, compaction=True)
            sends = [task["task_id"][:8] for task in pair_tasks if isinstance(task.get("task_id"), str)]
            entries = _entries(window["text"], sends) if window else []
            details["logs"] = own_logs(entries)
            stamps = task_stamps(pairs, window["text"], pair_tasks, reads, cache, saved) if window else {}
            details["conversation"] = conversation(window, pair_tasks, latest, details.get("reply"), parse, entries,
                                                   stamps)
            if capped:
                details["note"] = "Collapse another expanded row to load these details."
            elif (spec.get("backend") or "claude") == "claude":
                text = window["text"] if window else ""
                details["subagents"] = subagents(pairs.parent, name, text)[0]
                ident = (focus or {}).get(name) if isinstance(focus, dict) else None
                sub = subagent_activity(pairs.parent, name, spec, ident, text) if type(ident) is int else None
                if sub is not None:
                    details["logs"] = sub.pop("logs")
                    details["focus"] = sub
            size = len(json.dumps(details).encode("utf-8"))
            if detail_bytes + size > 1024 * 1024:
                details = {"reply": None, "reply_at": None, "reply_interim": False, "logs": [], "conversation": [],
                           "note": "Collapse another expanded row to load these details."}
            else:
                detail_bytes += size
        # v0.24: every busy/queued row, expanded or not, says what runs now.
        work = {}
        if status in ("busy", "queued"):
            owners = {int(path.stem): reads.memo.get(path) for path in owner_files[name]}
            turn, queued, queued_count = turn_info(pairs, view, pair_tasks, owners, reads, parse)
            work = {"turn": turn, "queued": queued, "queued_count": queued_count}
        activity_path = str(pairs / "activity" / name)
        affected = any(issue == activity_path or issue.startswith(activity_path + os.sep) for issue in reads.issues)
        affected = affected or any(str(pairs / "async" / (str(item.get("task_id")) + ".json")) in reads.issues
                                   for key in ("turns", "running_tasks") for item in view[key])
        affected = affected or bool(details and details["note"])
        rows.append({
            "name": name, "backend": spec.get("backend") or context.get("backend") or "unknown",
            "model": display_model(spec, view, pair_tasks, parse), "status": status,
            "elapsed_s": max(0, (now - started).total_seconds()) if started else None,
            "finished_at": finished.isoformat() if finished else None,
            "finished_ago_s": max(0, (now - finished).total_seconds()) if finished else None,
            "outcome": outcome,
            "detail": details, "context": fill, "watches": waiting,
            "partial": bool(affected and (view["verdict"] == "busy" or waiting
                             or (finished and (now - finished).total_seconds() <= RECENT_SECONDS))),
            "turn": work.get("turn"), **{key: value for key, value in work.items() if key != "turn"},
        })
    return {"rows": rows, "error": error, "updated_at": now.isoformat(), "cache": saved,
            "budget_limited": reads.budget_limited,
            "notice": "Details skipped (budget); all known registry pairs are still listed." if reads.budget_limited else
                      "Some working/recent pair details are unavailable within the read limits." if any(r["partial"] for r in rows) else None,
            "io": {"bytes": reads.bytes, "files": reads.files, "heads": reads.heads, "log_bytes": reads.log_bytes,
                   "stats": reads.stats}}


def current_turn(home, name, cache=None):
    """v0.24: one pair's status and turn, by the snapshot's own code, so the
    pane's interrupt can refuse when the running task changed since a click.
    Scoped to that pair (``only``); ``cache`` (the last snapshot's) lets it
    skip other pairs' task files without opening them."""
    if not safe_pair(name):
        return {"status": None, "turn": None}
    data = snapshot(home, show_all=True, cache=cache, only=name)
    row = next((row for row in data.get("rows", []) if row.get("name") == name), None)
    return {"status": row.get("status") if row else None, "turn": row.get("turn") if row else None}


TRANSCRIPT_CHUNK = 64 * 1024
TRANSCRIPT_MESSAGES = 10
TRANSCRIPT_TEXT = 64 * 1024
TRANSCRIPT_SCAN = 2 * 1024 * 1024
TRANSCRIPT_RECORD_EXTRA = 4 * 1024 * 1024
TRANSCRIPT_CHARS = 8000
TEXT_BLOCKS = ("text", "input_text", "output_text")
# v0.24: text the harness injects as a "user" turn (task notifications, system
# reminders, other sessions' messages, Codex context) is not the manager speaking.
INJECTED = re.compile(r"<[a-z][\w:-]*[\s/>]|Another Claude session sent a message|\[Request interrupted|Caveat:")
# Another session's SendMessage (probed 2026-12-06, CLI 2.1.332/2.1.335): to a
# busy pair it is an ``attachment`` row (queued_command) whose prompt is the
# <cross-session-message from-name="…"> block; to an idle pair an isMeta
# ``user`` row, "Another Claude session sent a message:" then the same block.
# The busy case is also in the next ``api-request-blob`` row (role user), in a
# <system-reminder> "...sent a message while you were working:" (same probe).
PEER = re.compile(r"Another Claude session sent a message")
PEER_TAG = re.compile(r"<cross-session-message\b[^>]*>")
PEER_END = "</cross-session-message>"
# The probe's closing tag repeats the id: </system-reminder id="…">.
REMINDER_OPEN, REMINDER_CLOSE = "<system-reminder", "</system-reminder"
PEER_NAME = re.compile(r'\bfrom-name="([^"]*)"')
# The server may end a message it sends with this trailer for the pair; the
# pane shows the caller's words only.
NOTE_OPEN, NOTE_CLOSE = "<claude-squared-note>", "</claude-squared-note>"


def _transcript_path(home, name):
    reads = Reads()
    root = Path(home).expanduser().resolve()
    registry = reads.json(root / "pairs" / "registry.json", 2 * 1024 * 1024) or {}
    spec = registry.get("pairs", {}).get(name, {}) if safe_pair(name) else {}
    session = spec.get("session_id")
    path = None
    if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", session):
        return None, "No transcript is recorded for this pair."
    if spec.get("backend") == "antigravity":
        # The runtime's sidecar (prompts and reply text, design §6).
        if safe_pair(name):
            path = root / "pairs" / "logs" / name / "agy" / (session + ".updates.jsonl")
    elif spec.get("backend") == "codex":
        codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        databases = sorted(Path(e.path) for e in reads.entries(codex) if re.fullmatch(r"state_\d+\.sqlite", e.name))
        if databases:
            database = databases[-1].resolve()
            # Codex keeps the database in WAL mode: a thread made or moved since
            # its last checkpoint (a new pair, pair_clear) is only in the -wal,
            # which immutable=1 ignores. While a -wal exists, read through it
            # (as the server does); without one, immutable creates no files.
            modes = (["?mode=ro"] if database.with_name(database.name + "-wal").is_file() else []) \
                + ["?mode=ro&immutable=1"]
            for mode in modes:
                try:
                    con = sqlite3.connect(database.as_uri() + mode, uri=True, timeout=1)
                    try:
                        record = con.execute("SELECT rollout_path FROM threads WHERE id=?", (session,)).fetchone()
                        path = Path(record[0]) if record and record[0] else None
                    finally:
                        con.close()
                    break
                except (OSError, sqlite3.Error):
                    pass
    elif isinstance(spec.get("cwd"), str):
        path = root / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", spec["cwd"]) / (session + ".jsonl")
    if path is None or path.suffix != ".jsonl" or not path.is_file():
        return None, "Transcript unavailable (it may be archived or compressed)."
    return path, None


def _strip_note(text):
    """``text`` without a trailing claude-squared-note block (and the space
    before it); a note anywhere else, or one with nothing before it, stays."""
    body = text.rstrip()
    at = body.rfind(NOTE_OPEN)
    if at < 0 or body.find(NOTE_CLOSE, at) != len(body) - len(NOTE_CLOSE):
        return text
    head = body[:at].rstrip()
    return head or text


def _peer_name(tag):
    name = PEER_NAME.search(tag.group(0))
    return _one_line(html.unescape(name.group(1)), 80) if name and name.group(1).strip() else None


def _peer_label(text):
    """The label for a notification holding another session's message;
    None for any other notification."""
    tag = PEER_TAG.search(text)
    if not tag:
        return "message from another session" if PEER.match(text.lstrip()) else None
    name = _peer_name(tag)
    return f"message from another session ({name})" if name else "message from another session"


def _peer_parts(text):
    """Each complete peer message in ``text`` as ((sender, message), part):
    the part is its enclosing <system-reminder> when there is one, else the
    <cross-session-message> block itself."""
    parts = []
    for tag in PEER_TAG.finditer(text):
        end = text.find(PEER_END, tag.end())
        if end < 0:
            continue
        first, last = tag.start(), end + len(PEER_END)
        opened = text.rfind(REMINDER_OPEN, 0, first)
        closed = text.find(REMINDER_CLOSE, last)
        closed = text.find(">", closed) if closed >= 0 else -1
        if opened >= 0 and text.rfind(REMINDER_CLOSE, opened, first) < 0 and closed >= 0 \
                and text.find(REMINDER_OPEN, last, closed) < 0:
            first, last = opened, closed + 1
        parts.append(((_peer_name(tag), text[tag.end():end].strip()), text[first:last]))
    return parts


def _shown(text):
    if len(text) > TRANSCRIPT_CHARS:
        text = text[:TRANSCRIPT_CHARS] + f"\n… ({len(text) - TRANSCRIPT_CHARS:,} more characters)"
    return text


def _transcript_line(role, at, text, meta, note=None):
    if role == "user":
        text = _strip_note(text)
        if meta is True or INJECTED.match(text.strip()):
            role = "notification"
    label = _peer_label(text) if role == "notification" else None
    line = {"role": role, "at": at if isinstance(at, str) and at else None, "text": _shown(text)}
    if label:
        line["label"] = label
    if note:
        line["note"] = note
    return line


def _joined_text(content):
    return content if isinstance(content, str) else "\n".join(
        block.get("text", "") for block in (content if isinstance(content, list) else [])
        if isinstance(block, dict) and block.get("type") in TEXT_BLOCKS and isinstance(block.get("text"), str))


def _transcript_record(raw):
    """A message record as a line; None for tool use/results and metadata."""
    event = json.loads(raw)
    if isinstance(event, dict) and event.get("kind") in ("prompt", "text") and isinstance(event.get("text"), str):
        # An antigravity sidecar record: our prompt, or a flushed reply segment.
        at = event.get("t")
        at = datetime.fromtimestamp(at, timezone.utc).isoformat() if isinstance(at, (int, float)) else None
        return _transcript_line("user" if event["kind"] == "prompt" else "assistant", at, event["text"], None)             if event["text"].strip() else None
    if isinstance(event, dict) and event.get("type") == "attachment":
        # Only another session's message is shown from an attachment: it is
        # the one record of a message delivered while the pair was busy.
        attachment = event.get("attachment")
        if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
            return None
        text = _joined_text(attachment.get("prompt"))
        if not text.lstrip().startswith("<cross-session-message"):
            return None
        line = _transcript_line("notification", event.get("timestamp") or attachment.get("timestamp"), text, True)
        parts = _peer_parts(text)
        if parts:
            line["_queued"] = parts[0][0]  # internal: removed by the page
        return line
    message = (event.get("message") or event.get("payload") or event) if isinstance(event, dict) else None
    if not isinstance(message, dict) or message.get("role") not in ("user", "assistant"):
        return None
    if event.get("type") == "api-request-blob" and message["role"] == "assistant":
        return None  # the next request's copy of the reply just written: shown once, from its own row
    text = _joined_text(message.get("content"))
    if not text.strip():
        return None
    # A request's user row is harness text ("Tool loaded.", reminders), never
    # the manager's words, which have their own row.
    blob = event.get("type") == "api-request-blob"
    line = _transcript_line(message["role"], event.get("timestamp"), text, True if blob else event.get("isMeta"))
    if blob and line["role"] == "notification":
        full = _strip_note(text) if message["role"] == "user" else text
        parts = _peer_parts(full)
        if parts:
            line["_blob"], line["_full"] = parts, full  # internal: removed by the page
    return line


def _json_fragment(raw):
    raw = re.sub(r"\\(?:u[0-9a-fA-F]{0,3})?$", "", raw)  # an escape cut by the head
    try:
        return json.loads('"' + raw + '"')
    except ValueError:
        return raw


def _transcript_preview(head, tail, size):
    """A record too large to parse: role, time and first text from its head
    (Claude writes the timestamp last, so the tail is searched too)."""
    text = head.decode("utf-8", "replace")
    role = re.search(r'"role"\s*:\s*"(\w+)"', text)
    if not role or role.group(1) not in ("user", "assistant"):
        return None
    if role.group(1) == "assistant" and re.match(r'\{\s*"type"\s*:\s*"api-request-blob"', text):
        return None  # a request's copy of a reply, as in _transcript_record
    content = re.compile(r'"content"\s*:\s*([\["])').search(text, role.end())
    if not content:
        return None
    if content.group(1) == "[":
        block = re.compile(r'"type"\s*:\s*"(\w+)"').search(text, content.end())
        if not block or block.group(1) not in TEXT_BLOCKS:
            return None  # a tool result or tool call, however large, is not a message
        body = re.compile(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)(")?').search(text, content.end())
    else:
        body = re.compile(r'((?:[^"\\]|\\.)*)(")?').match(text, content.end())
    if not body:
        return None
    value = _json_fragment(body.group(1))
    if not body.group(2) and len(value) <= TRANSCRIPT_CHARS:
        value += "\n…"
    stamp = re.compile(r'"timestamp"\s*:\s*"([^"]+)"')
    first = stamp.search(text)
    last = stamp.findall(tail.decode("utf-8", "replace"))
    meta = bool(re.search(r'"isMeta"\s*:\s*true', text) or re.search(rb'"isMeta"\s*:\s*true', tail))
    return _transcript_line(role.group(1), first.group(1) if first else last[-1] if last else None, value,
                            meta or None, note=f"Preview of a {max(1, round(size / 1024)):,} KiB record")


def _record_start(read, position, budget):
    """The offset just after the newline before ``position`` (0 at the file's
    start), scanning back at most ``budget`` bytes: (offset or None, scanned)."""
    scanned = 0
    while position > 0 and scanned < budget:
        at = max(0, position - TRANSCRIPT_CHUNK)
        chunk = read(at, position - at)
        scanned += len(chunk)
        cut = chunk.rfind(b"\n")
        if cut >= 0:
            return at + cut + 1, scanned
        position = at
    return (0, scanned) if position == 0 else (None, scanned)


def transcript_page(home, name, end=None):
    """An explicit user read, tail-first (v0.24): the messages before ``end``
    (None = the file's end), newest page first, at record boundaries."""
    def empty(note, size=None):
        return {"lines": [], "note": note, "start": None, "end": None, "size": size, "older": None, "newer": False, "activity": None}

    path, note = _transcript_path(home, name)
    if path is None:
        return empty(note)
    try:
        with path.open("rb") as stream:
            def read(at, count):
                stream.seek(at)
                return stream.read(count)
            page = _transcript_page(read, stream.seek(0, 2), end)
    except OSError:
        return empty("Transcript could not be read.")
    if page["activity"]:
        # Whether the calls since are still going: the snapshot's own status
        # for this pair (busy, idle, a crash's unknown), as the interrupt re-checks it.
        try:
            page["activity"]["status"] = current_turn(home, name)["status"]
        except Exception:  # the page stands without it
            page["activity"]["status"] = None
    return page


def _unfound_record():
    return _transcript_line("notification", None, "An oversized transcript record continues before this point; "
                            "Older keeps looking for its start.", None,
                            note="Record start not found within the read limit")


TOOL_BLOCKS = ("tool_use", "function_call", "custom_tool_call", "local_shell_call")
TRANSCRIPT_TOOLS = 100  # counted to here; the pane shows 99+
# The CLI writes "role" then "content" (2026-12, after model, id and type),
# but any keys between them are allowed, as in _transcript_preview.
TOOL_ROLE = re.compile(r'"role"\s*:\s*"assistant"')
TOOL_CONTENT = re.compile(r'"content"\s*:\s*\[\s*\{\s*"type"\s*:\s*"tool_use"')


def _tool_head(head):
    role = TOOL_ROLE.search(head)
    content = re.compile(r'"content"\s*:').search(head, role.end()) if role else None
    return bool(content and TOOL_CONTENT.match(head, content.start()))


def _activity(raw, length, tail):
    """A record's (timestamp, is a tool call) for the Latest page's freshness
    line, from the bytes the page already read; (None, False) when unknown."""
    if length > TRANSCRIPT_CHUNK:  # only the head and tail were read: the preview's view
        head = raw[:TRANSCRIPT_CHUNK].decode("utf-8", "replace")
        stamps = re.findall(r'"timestamp"\s*:\s*"([^"]+)"', (tail or b"").decode("utf-8", "replace"))
        blob = re.match(r'\{\s*"type"\s*:\s*"api-request-blob"', head)
        return (stamps[-1] if stamps else None), bool(not blob and _tool_head(head))
    try:
        event = json.loads(raw)
    except (ValueError, RecursionError):
        return None, False
    if not isinstance(event, dict):
        return None, False
    at = event.get("timestamp") if isinstance(event.get("timestamp"), str) and event.get("timestamp") else None
    if event.get("type") == "api-request-blob":
        return at, False  # a request's copy, not a call
    body = event.get("message") or event.get("payload") or {}
    content = body.get("content") if isinstance(body, dict) else None
    tool = isinstance(body, dict) and (body.get("type") in TOOL_BLOCKS or (
        body.get("role") == "assistant" and isinstance(content, list)
        and any(isinstance(block, dict) and block.get("type") in TOOL_BLOCKS for block in content)))
    return at, bool(tool)


def _transcript_page(read, size, end):
    latest = type(end) is not int
    end = max(0, min(end, size)) if type(end) is int else size
    scanned = 0
    # Latest only: the newest record's time of any kind, and the tool calls
    # after the newest message (a notification, such as a request's "Tool
    # loaded.", does not stop the count), from records this page reads anyway.
    activity_at, tools, said = None, 0, False
    note = None
    lines = []  # newest first
    if end and read(end - 1, 1) != b"\n":
        # A trailing partial line at EOF is still being written; any other
        # end is moved back to the record boundary before it.
        found, scanned = _record_start(read, end, TRANSCRIPT_SCAN + TRANSCRIPT_RECORD_EXTRA)
        if found is None:
            start = end - scanned
            return {"lines": [_unfound_record()], "note": None, "start": start, "end": end, "size": size, "older": start or None,
                    "newer": end < size, "activity": None}
        end = found
    cursor, pending = end, b""  # pending: bytes [cursor, cursor + len) of a record whose start is unknown
    count = text = 0
    start = None
    malformed = False
    # A peer message sent mid-turn is a queued_command attachment and again,
    # in the next api-request-blob row, a system reminder (2026-12-06). Read
    # backwards, a blob's copies wait here until their attachment comes;
    # each attachment takes the nearest one, once. Pages are separate reads,
    # so a pair split across two pages shows both copies.
    copies = {}  # (sender, message) -> [(blob line, part), ...], file order reversed

    def drop_copy(blob, part):
        nonlocal count, text
        full = blob["_full"]
        at = full.find(part)
        if at < 0:
            return
        full = full[:at].rstrip() + ("\n\n" if full[:at].strip() and full[at + len(part):].strip() else "") \
            + full[at + len(part):].lstrip()
        blob["_full"] = full
        text -= len(blob["text"].encode("utf-8"))
        if not full.strip():
            lines[:] = [line for line in lines if line is not blob]
            count -= 1
            return
        blob["text"] = _shown(full)
        text += len(blob["text"].encode("utf-8"))
        label = _peer_label(full)
        if label:
            blob["label"] = label
        else:
            blob.pop("label", None)

    def take(raw, length, tail=None):
        nonlocal count, text, malformed, activity_at, tools, said
        if not raw.strip():
            return False
        # Past the newest message or the cap, only a missing time is still looked for.
        if latest and (activity_at is None or (not said and tools < TRANSCRIPT_TOOLS)):
            at, tool = _activity(raw, length, raw[-4096:] if tail is None else tail)
            activity_at = activity_at or at
            if tool and not said and tools < TRANSCRIPT_TOOLS:
                tools += 1
        try:
            line = (_transcript_preview(raw[:TRANSCRIPT_CHUNK], raw[-4096:] if tail is None else tail, length)
                    if length > TRANSCRIPT_CHUNK else _transcript_record(raw))
        except (ValueError, TypeError, AttributeError, RecursionError):
            # RecursionError: a deeply nested record must cost its line, not the page.
            malformed = True
            return False
        if line is None:
            return False  # tool use/results and metadata are skipped, not counted
        for key, part in reversed(line.pop("_blob", ())):
            copies.setdefault(key, []).append((line, part))
        queued = line.pop("_queued", None)
        if queued is not None and copies.get(queued):
            drop_copy(*copies[queued].pop())
        lines.append(line)
        said = said or line["role"] != "notification"
        count += 1
        text += len(line["text"].encode("utf-8"))
        return count >= TRANSCRIPT_MESSAGES or text >= TRANSCRIPT_TEXT

    while start is None and cursor > 0 and scanned < TRANSCRIPT_SCAN:
        at = max(0, cursor - TRANSCRIPT_CHUNK)
        chunk = read(at, cursor - at)
        scanned += len(chunk)
        cut = chunk.find(b"\n") if at else -1
        if at and cut < 0:
            pending, cursor = chunk + pending, at
            if len(pending) <= TRANSCRIPT_CHUNK:
                continue
            # A record larger than a chunk: find its start within the page's
            # scan budget plus a one-record allowance, then preview its head.
            record_end, tail = cursor + len(pending), pending[-4096:]
            found, used = _record_start(read, cursor, max(0, TRANSCRIPT_SCAN - scanned) + TRANSCRIPT_RECORD_EXTRA)
            scanned += used
            if found is None:
                start = cursor - used
                lines.append(_unfound_record())
                break
            cursor, pending = found, b""
            if take(read(found, TRANSCRIPT_CHUNK), record_end - found, tail):
                start = found
            continue
        body = chunk[cut + 1:] + pending
        base = at + cut + 1
        pending, cursor = (chunk[:cut + 1] if at else b""), at
        records, position = [], base
        for raw in body.split(b"\n")[:-1]:
            records.append((position, raw))
            position += len(raw) + 1
        for offset, raw in reversed(records):
            if take(raw, len(raw) + 1):
                start = offset
                break
    if start is None:
        start = cursor + len(pending)
    if malformed:
        note = "Some transcript records could not be parsed."
    elif not lines and start:
        note = f"No messages in the {scanned // 1024:,} KiB read; Older continues further back."
    for line in lines:
        line.pop("_full", None)
    lines.reverse()
    activity = {"at": activity_at, "tools": tools} if latest and (activity_at or tools) else None
    return {"lines": lines, "note": note, "start": start, "end": end, "size": size,
            "older": start if start > 0 else None, "newer": end < size, "activity": activity}


DETAIL_CHARS = 6000
DETAIL_SCAN = 16 * 1024 * 1024


def _clip(text):
    text = text if isinstance(text, str) else json.dumps(text, indent=2, ensure_ascii=False)
    return text if len(text) <= DETAIL_CHARS else text[:DETAIL_CHARS] + f"\n… ({len(text) - DETAIL_CHARS:,} more characters)"


def tool_detail(home, name, tag, sub=None):
    """One tool call's full input and output, read only when its activity line is opened."""
    root = Path(home).expanduser().resolve()
    if not safe_pair(name) or not isinstance(tag, str) or not re.fullmatch(r"T-\d+|toolu_\w+", tag):
        return {"note": "No tool call to show."}
    reads = Reads()
    logs = root / "pairs" / "logs" / name
    if type(sub) is int:
        # A sub-agent's call: T-n from its extracted index, or (while it runs)
        # the tool-use id itself; searched in that sub-agent's transcript only.
        registry = reads.json(root / "pairs" / "registry.json", 2 * 1024 * 1024) or {}
        spec = registry.get("pairs", {}).get(name, {})
        found = subagents(root, name)[1]
        path = sub_transcript(root, name, spec, sub, found)[0] if isinstance(spec, dict) else None
        tool_id = tag
        if tag.startswith("T-"):
            index = reads.json(logs / f"subagent-{sub}-{(found.get(sub) or {}).get('type', '')}.idx.json",
                               4 * 1024 * 1024)
            entry = index.get(tag) if isinstance(index, dict) else None
            tool_id = entry.get("tool_use_id") if isinstance(entry, dict) else None
        if path is None or not isinstance(tool_id, str):
            return {"note": "Full detail isn't recorded for this call; the activity line is all there is."}
        return _transcript_call([path], tool_id)
    if not tag.startswith("T-"):
        return {"note": "No tool call to show."}
    item = reads.json(logs / "codex-tool-items" / f"{tag}.json", TASK_LIMIT)
    if isinstance(item, dict):
        event = item.get("completed") or item.get("started") or {}
        kind = item.get("tool_name") or event.get("type")
        if kind == "command_execution":
            code = event.get("exit_code")
            return {"input": _clip(event.get("command") or ""), "language": "powershell",
                    "output": _clip(event.get("aggregated_output") or ""),
                    "status": None if code is None else f"exit {code}"}
        if kind == "file_change":
            return {"input": "\n".join(f"{c.get('kind', '?')}  {c.get('path', '?')}" for c in event.get("changes") or []
                                       if isinstance(c, dict)), "output": "", "status": event.get("status")}
        rest = {k: v for k, v in event.items() if k not in ("id", "type", "status")}
        return {"input": _clip(rest), "language": "json", "output": "", "status": event.get("status")}
    index = reads.json(logs / "main.idx.json", 4 * 1024 * 1024)
    entry = index.get(tag) if isinstance(index, dict) else None
    tool_id = entry.get("tool_use_id") if isinstance(entry, dict) else None
    registry = reads.json(root / "pairs" / "registry.json", 2 * 1024 * 1024) or {}
    spec = registry.get("pairs", {}).get(name, {})
    session, cwd = spec.get("session_id"), spec.get("cwd")
    if not isinstance(tool_id, str) or not isinstance(session, str) or not isinstance(cwd, str) \
            or not re.fullmatch(r"[A-Za-z0-9_-]+", session):
        return {"note": "Full detail isn't recorded for this call; the activity line is all there is."}
    path = root / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", cwd) / (session + ".jsonl")
    # The pair's log interleaves its sub-agents' tool calls; theirs live in
    # <session>/subagents/*.jsonl. Search the main transcript, then the
    # sub-agent transcripts newest first, within one byte budget.
    candidates = [path]
    try:
        candidates += sorted((p for p in (path.parent / session / "subagents").glob("*.jsonl")),
                             key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        pass
    return _transcript_call(candidates, tool_id)


def _transcript_call(candidates, tool_id):
    """A Claude tool call's input and result from the first transcript tail holding its id."""
    needle = tool_id.encode("utf-8")
    budget = DETAIL_SCAN * 2
    data = b""
    for candidate in candidates:
        if budget <= 0:
            break
        try:
            with candidate.open("rb") as stream:
                size = stream.seek(0, 2)
                stream.seek(max(0, size - min(budget, DETAIL_SCAN)))
                chunk = stream.read(min(budget, DETAIL_SCAN))
        except OSError:
            continue
        budget -= len(chunk)
        if needle in chunk:
            data = chunk
            break
    found = {}
    for raw in data.splitlines():
        if needle not in raw:
            continue
        try:
            content = (json.loads(raw).get("message") or {}).get("content")
        except ValueError:
            continue
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("id") == tool_id:
                found["input"] = block.get("input")
            elif block.get("type") == "tool_result" and block.get("tool_use_id") == tool_id:
                result = block.get("content")
                found["output"] = result if isinstance(result, str) else "\n".join(
                    part.get("text", "") for part in result or [] if isinstance(part, dict))
                found["status"] = "error" if block.get("is_error") else None
    if not found:
        return {"note": "This call is older than the part of the transcript the pane reads."}
    tool_input = found.get("input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    return {"input": _clip(command if isinstance(command, str) else tool_input or ""),
            "language": "bash" if isinstance(command, str) else "json",
            "output": _clip(found.get("output") or ""), "status": found.get("status")}


# A conversation item's full text, read only when the pane opens it: main.log
# keeps previews (a send's first SEND_LOG_CAP characters, a [text] line's
# TEXT_PREVIEW, a steer's STEER_LOG_CAP), so an older item's expansion needs
# its task record (the send's message, the task's replies) or, failing that,
# the session transcript.
SEND_LOG_CAP = 300  # runtime.SEND_PREVIEW_CHARS
STEER_LOG_CAP = 2000  # runtime.STEER_LOG_CHARS
ITEM_CHARS = 20000
ITEM_TASK_LIMIT = 4 * 1024 * 1024
ITEM_SCAN = 16 * 1024 * 1024
ITEM_PREVIEW = 4000
ITEM_KINDS = {"send": "user", "steer": "user", "text": "assistant", "reply": "assistant"}
ITEM_WORD = re.compile(r"[A-Za-z0-9_]{6,}")


def _capped(text, cap):
    """Whether a logged preview was cut at ``cap`` (the server cuts at the cap,
    strips at most one space and adds "…")."""
    flat = _norm(text)
    return flat.endswith("…") and len(flat) >= cap


def _item_key(text):
    """Text as main.log's previews and the reader's one-line form leave it
    comparable: no whitespace, no " / " line joins, no ellipses."""
    return re.sub(r"[\s/…]+", "", text)


def _item_clip(text):
    return text if len(text) <= ITEM_CHARS else text[:ITEM_CHARS] + f"\n… ({len(text) - ITEM_CHARS:,} more characters)"


def _task_records(pairs, name, ref):
    """The task records of ``name`` whose id starts with ``ref`` (an 8-char divider id)."""
    found = []
    try:
        with os.scandir(pairs / "async") as entries:
            for entry in entries:
                if entry.name.startswith(ref) and entry.name.endswith(".json"):
                    found.append(Path(entry.path))
    except OSError:
        return []
    records = []
    reads = Reads()
    for path in found[:4]:
        data = reads.json(path, ITEM_TASK_LIMIT)
        if isinstance(data, dict) and data.get("pair_name") == name:
            records.append(data)
    return records


def _task_texts(data, kind):
    """What a task record holds in full for an item of ``kind``."""
    if kind == "send":
        return [value for value in (data.get("message"), data.get("original_message")) if isinstance(value, str)]
    if kind in ("text", "reply"):
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        texts = [result.get("response")]
        texts += [entry.get("response") for entry in result.get("earlier_responses") or [] if isinstance(entry, dict)]
        return [value for value in texts if isinstance(value, str)]
    return []


def _transcript_texts(path, role, needle):
    """Message texts of ``role`` in the transcript's last ITEM_SCAN bytes, newest first."""
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, 2)
            stream.seek(max(0, size - ITEM_SCAN))
            data = stream.read(ITEM_SCAN)
    except OSError:
        return
    for raw in reversed(data.split(b"\n")):
        if needle and needle not in raw:
            continue
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        message = (event.get("message") or event.get("payload") or event) if isinstance(event, dict) else None
        if not isinstance(message, dict) or message.get("role") != role:
            continue
        text = _joined_text(message.get("content"))
        if text.strip():
            yield text


def item_text(home, name, kind, ref, preview):
    """0.5.0 ``item``: an older conversation item's full text, or why there is none."""
    role = ITEM_KINDS.get(kind)
    if not safe_pair(name) or role is None or not isinstance(preview, str) or not preview.strip():
        return {"text": None, "note": "no item to read"}
    key = _item_key(preview[:ITEM_PREVIEW])
    if not key:
        return {"text": None, "note": "no item to read"}
    root = Path(home).expanduser().resolve()
    if isinstance(ref, str) and re.fullmatch(r"[0-9A-Za-z_-]{4,64}", ref):
        for data in _task_records(root / "pairs", name, ref):
            for text in _task_texts(data, kind):
                if _item_key(text).startswith(key):
                    return {"text": _item_clip(_strip_note(text) if role == "user" else text), "source": "task"}
    path, note = _transcript_path(home, name)
    if path is None:
        return {"text": None, "note": "only a preview was logged, and " + note[0].lower() + note[1:].rstrip(".")}
    words = ITEM_WORD.findall(preview[:ITEM_PREVIEW])[:12]
    needle = max(words, key=len).encode("ascii") if words else None
    for text in _transcript_texts(path, role, needle):
        if _item_key(text).startswith(key):
            return {"text": _item_clip(_strip_note(text) if role == "user" else text), "source": "transcript"}
    return {"text": None, "note": "only a preview was logged, and the full text isn't in its task record "
            "or the part of the transcript the pane reads"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True)
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        raw = sys.stdin.buffer.read(1024 * 1024 + 1) if not sys.stdin.isatty() else b""
        if len(raw) > 1024 * 1024:
            raise ValueError("snapshot request exceeds 1 MiB")
        request = json.loads(raw) if raw else {}
        if not isinstance(request, dict):
            raise ValueError("snapshot request must be an object")
        if isinstance(request.get("transcript"), dict):
            target = request["transcript"]
            result = {"transcript": transcript_page(args.home, target.get("pair"), target.get("end"))}
        elif isinstance(request.get("current"), dict):
            result = {"current": current_turn(args.home, request["current"].get("pair"), request.get("cache"))}
        elif isinstance(request.get("tool"), dict):
            target = request["tool"]
            result = {"tool": tool_detail(args.home, target.get("pair"), target.get("tag"), target.get("sub"))}
        elif isinstance(request.get("item"), dict):
            target = request["item"]
            result = {"item": item_text(args.home, target.get("pair"), target.get("kind"), target.get("ref"),
                                        target.get("text"))}
        elif isinstance(request.get("queued"), dict):
            target = request["queued"]
            result = {"queued": queued_message(args.home, target.get("pair"), target.get("task_id"))}
        else:
            result = snapshot(args.home, session=request.get("session"), show_all=request.get("all", True),
                              expanded=request.get("expanded", []), cache=request.get("cache"),
                              focus=request.get("focus"))
    except Exception as exc:
        result = {"rows": [], "error": f"Pair state could not be read: {exc}"}
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
