"""v0.25: tell a Claude pair how to message its manager mid-turn.

The claude CLI gives every session the SendMessage tool and registers it as a
messaging peer in ``<claude home>/sessions/<pid>.json``. A pair only lacks its
manager's address. This server's nearest ``claude`` ancestor IS the manager
(the CLI that started this MCP server), so ``manager_peer`` reads that
session's file, and the send runner appends ``note_text`` as a trailer to a
``pair_send_async`` message whenever the pair hasn't been told about this
manager in its current history (``PairSpec.manager_note_key``).

Stdlib and cheap: one ancestor walk per server process (re-verified by PID
and creation time on each use) plus a scan of the sessions directory per
eligible send. Never raises into a send.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys

from claude_squared import process_identity
from claude_squared.process_identity import claude_ancestor
from claude_squared.registry import claude_home
from claude_squared.transcript import MANAGER_NOTE_CLOSE, MANAGER_NOTE_OPEN

# Windows FILETIME (100 ns ticks since 1601) of the Unix epoch.
_FILETIME_EPOCH = 116444736000000000
# A sessions file's ``procStart`` is a string holding the process's Windows
# FILETIME: (int(procStart) - epoch) / 1e7 equals process_identity.started_at
# exactly (probed 2026-12-06 on 5 live sessions, CLI 2.1.332/2.1.335, diff
# 0 / 2e-7 s). Its format on other platforms is unverified, so there it is not
# read: identity is unknown and liveness decides, as process_identity.matches
# does for any unknown identity. Tests patch this flag.
_PROCSTART_IS_FILETIME = sys.platform == "win32"
# Sessions files are a few hundred bytes; never read a huge one.
_MAX_ENTRY_BYTES = 256 * 1024
# A session name goes into SendMessage(to="…") only when it is plain: word
# characters, spaces, dots and hyphens (a name with spaces was delivered by
# name, 2026-12-06; an apostrophe is unverified). A Desktop title can hold
# quotes or line breaks, which would break the quoted instruction; such a
# session is addressed by its ``uds:`` socket instead. (``_text`` already
# strips leading and trailing whitespace.)
_SAFE_NAME = re.compile(r"[\w .-]+")
# (pid, creation time) of this server's claude ancestor, once found. The
# server's ancestry doesn't change, but the ancestor can exit and its PID be
# reused, so each use re-checks it with process_identity.matches. A failed
# walk is not cached: it may have been transient.
_ANCESTOR: tuple[int, float | None] | None = None


@dataclass(frozen=True)
class ManagerPeer:
    name: str  # the session's display name (cwd-derived, or a Desktop title)
    address: str  # what SendMessage(to=...) takes: the name when unique, else ``uds``
    uds: str  # ``uds:`` + messagingSocketPath — the form a peer reply's ``from=`` uses
    session_id: str | None


def _read_entry(path: Path) -> dict | None:
    try:
        if path.stat().st_size > _MAX_ENTRY_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _expected_start(entry: dict) -> float | None:
    """The recorded creation time (epoch seconds), or None when unknown."""
    if not _PROCSTART_IS_FILETIME:
        return None
    try:
        return (int(str(entry["procStart"])) - _FILETIME_EPOCH) / 1e7
    except (KeyError, TypeError, ValueError):
        return None


def _entry_pid(entry: dict) -> int | None:
    pid = entry.get("pid")
    return pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None


def _is_live(entry: dict, pid: int) -> bool:
    """The process the entry describes is still running: same creation time
    where it can be read (a crashed session's file can outlive it and its PID
    be reused), else plain liveness."""
    try:
        return process_identity.matches(pid, _expected_start(entry))
    except Exception:
        return False


def _text(value) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _name_is_unique(sessions: Path, own: Path, name: str) -> bool:
    """No other LIVE session uses ``name`` (case-insensitively — how the CLI
    resolves a name is unverified, so a near-collision counts as one)."""
    wanted = name.casefold()
    try:
        files = list(sessions.glob("*.json"))
    except OSError:
        return False
    for path in files:
        if path.name == own.name:
            continue
        entry = _read_entry(path)
        if entry is None or (_text(entry.get("name")) or "").casefold() != wanted:
            continue
        pid = _entry_pid(entry)
        if pid is not None and _is_live(entry, pid):
            return False
    return True


def _sessions_dir() -> Path:
    """The CLI's sessions directory. The server inherits the manager CLI's
    environment, so a manager started with CLAUDE_CONFIG_DIR registers its
    session there, not under the pairs' claude home (the same lookup as
    _auto_watch_script.auto_watch_configured)."""
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(configured) if configured else claude_home()) / "sessions"


def _manager_pid() -> int | None:
    """The nearest claude ancestor's PID, walked once per process: on macOS
    the walk is a ``ps`` call per level, and it ran on every eligible send
    under the pair lock."""
    global _ANCESTOR
    cached = _ANCESTOR
    if cached is not None:
        try:
            if process_identity.matches(*cached):
                return cached[0]
        except Exception:
            pass
        _ANCESTOR = None
    pid = claude_ancestor()
    if pid is not None:
        _ANCESTOR = (pid, process_identity.started_at(pid))
    return pid


def _resolve() -> ManagerPeer | None:
    pid = _manager_pid()
    if pid is None:
        return None
    sessions = _sessions_dir()
    own = sessions / f"{pid}.json"
    entry = _read_entry(own)
    if entry is None or _entry_pid(entry) not in (None, pid):
        return None
    if not _is_live(entry, pid):
        return None  # a stale file from an earlier process with this PID
    socket = _text(entry.get("messagingSocketPath"))  # absent: an old CLI or a Codex Desktop host
    name = _text(entry.get("name"))
    if socket is None or name is None:
        return None
    uds = "uds:" + socket
    plain = _SAFE_NAME.fullmatch(name) is not None
    address = name if plain and _name_is_unique(sessions, own, name) else uds
    return ManagerPeer(name=name, address=address, uds=uds, session_id=_text(entry.get("sessionId")))


def manager_peer() -> ManagerPeer | None:
    """The manager session's messaging identity, or None when it can't be
    established (no claude ancestor, no or unreadable sessions file, a
    procStart that doesn't match the live process, no socket or name)."""
    try:
        return _resolve()
    except Exception:
        return None


def enabled() -> bool:
    """The ``manager_messages`` setting: None (unset) means on."""
    try:
        from claude_squared import settings as settings_mod
        return settings_mod.load_defaults().manager_messages is not False
    except Exception:
        return True


def note_text(pair_name: str, peer: ManagerPeer) -> str:
    # Quotes or line breaks in a Desktop session title would break the
    # quoted name below; the address is passed through verbatim.
    manager = " ".join(peer.name.replace('"', "'").split())
    return (f'{MANAGER_NOTE_OPEN}You are pair "{pair_name}"; your manager is session "{manager}". '
            f'To tell it something mid-turn, use SendMessage(to="{peer.address}") and start the '
            f'message with "[pair {pair_name}]". At most one message per turn, only for a finding '
            "that changes the plan. It is fire-and-forget: a question you can't work around still "
            f"ends your turn as usual. Your final reply still returns as normal.{MANAGER_NOTE_CLOSE}")


def pending_note(spec) -> tuple[str | None, list[str] | None]:
    """``(note, key)`` when the pair's next send should carry the note, else
    ``(None, None)``. The key — the pair's session, the manager's session
    and its address — is stored on the spec once the send is delivered; the
    note repeats only when one of them changes or the pair's history lost it
    (pair_clear, pair_rewind, compaction reset the stored key). Whether the
    delivered text can carry it is ``with_note``'s call, not this one's: a
    queued send's text can still change (pair_queue) after this decision.

    No gate on the pair's permission level: SendMessage was delivered from a
    headless stream-json pair at ``--permission-mode`` manual and plan with no
    ``--allowedTools``, with no denials (probed 2026-12-06, CLI 2.1.332)."""
    try:
        if getattr(spec, "backend", "claude") != "claude" or not enabled():
            return None, None
        peer = manager_peer()
        if peer is None:
            return None, None
        key = [str(spec.session_id), peer.session_id or "", peer.address]
        if list(getattr(spec, "manager_note_key", None) or []) == key:
            return None, None
        return note_text(spec.name, peer), key
    except Exception:
        return None, None  # never fail a send over the note


def is_command(message: str) -> bool:
    """A slash command runs as a command in the stream-json runtime: a note
    would become its arguments (``/model x``, ``/compact …``, a skill), and
    for a local command the model never sees it."""
    return str(message).lstrip().startswith("/")


def with_note(message: str, note: str | None) -> str:
    """The text the CLI receives: the caller's message, then the note after a
    blank line. Logs and previews use the caller's message alone. A slash
    command never carries it (is_command); the runner then stores no key, so
    the next plain message is told. Decided here, on the delivered text,
    because a pair_queue edit can turn a plain message into a command, or a
    command into one, after the runner decided on the note."""
    return f"{message}\n\n{note}" if note and not is_command(message) else message
