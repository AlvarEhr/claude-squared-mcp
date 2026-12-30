"""CodexAdapter: wraps the OpenAI Codex CLI (``codex exec``) as a pair backend.

Phase 1 = one-shot subprocess per turn (no warm runtime, no self-woken
machinery): every send is ``codex exec --json … resume <thread-id> <message>``
with stdin at EOF (exec blocks on an open pipe even with a prompt argument),
options BEFORE the subcommand, and ``--skip-git-repo-check -C <cwd>`` on every
call. Model + effort + sandbox are per-invocation in Codex (never inherited
from the thread), so they are re-passed every time — same discipline as
``claude --model``.

Everything empirical here was verified against codex-cli 0.153.4 on Windows
with ChatGPT-plan auth on 2026-09-07 — see HANDOFF.md "Codex backend".
"""

from __future__ import annotations

import glob
import json
import logging
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from claude_squared.adapters.base import BackendCapabilities, PairAdapter
from claude_squared import codex_plan, connectors
from claude_squared.adapters.appserver import AppServerClient, error_kind
from claude_squared.codex_models import (
    CODEX_1M_CONFIG,
    codex_home,
    context_windows,
    resolve_codex_model,
)
from claude_squared.errors import CLIError, CommandTimeout, SessionMissing, TaskStopped
from claude_squared.models import (
    CODEX_PERMISSION_MAP,
    CompactResult,
    ContextReport,
    ContextStatus,
    CreateResult,
    PairSpec,
    PermissionDenial,
    SendResult,
    normalize_permission,
)
from claude_squared.registry import logs_dir
from claude_squared.process_spawn import hidden_process_kwargs
from claude_squared.runtime import ToolCounter, append_main_log, date_log_line, send_log_line
from claude_squared.tool_details import save_codex_item


WARNING_THRESHOLD = 0.60
STRONG_WARNING_THRESHOLD = 0.85
THREAD_SOURCE = "claude-squared"   # tags our threads in ~/.codex sqlite + the Desktop UI
PROBE_PROMPT = "Reply with exactly: pair-ready"
CONTEXT_POLL_SECONDS = 10.0
logger = logging.getLogger(__name__)


class _NoCodexActivity:
    """Activity publication is optional; an unavailable writer cannot block exec."""

    def __init__(self, spec: PairSpec):
        self.spec = spec
        self.limit = None
        self.status, self.preview = "failed", ""

    def observe(self, event: dict, *, position: int | None = None) -> None:
        pass

    def poll(self, *, force: bool = False) -> None:
        pass

    def close(self) -> None:
        pass


def _new_codex_activity(spec: PairSpec, task_id: str | None):
    try:
        from claude_squared import activity

        # Short-lived CLI observers can publish recovery activity without ever
        # entering server.run(). Install before creating their owner file —
        # the process's single exit handler (runtimes first, then activity),
        # never a separate activity.shutdown that could run ahead of the
        # runtimes' own loss records (atexit is LIFO; critic, 2026-09-25).
        from claude_squared import runtime
        runtime.install_exit_handler()
        return _CodexActivity(spec, task_id)
    except Exception:
        return _NoCodexActivity(spec)


def _configured_compact_limit(args: list[str]) -> int | None:
    """Last CLI config assignment wins, including backend_options.args overrides."""
    value = None
    for index, arg in enumerate(args):
        assignment = (args[index + 1] if arg in ("-c", "--config") and index + 1 < len(args)
                      else arg[len("--config="):] if arg.startswith("--config=")
                      else arg[2:].lstrip("=") if arg.startswith("-c") else "")
        key, sep, raw = assignment.partition("=")
        if sep and key.strip() == "model_auto_compact_token_limit":
            try:
                value = int(raw.strip())
            except ValueError:
                value = None
    return value if value is not None and value > 0 else None


class _CodexActivity:
    """One send's activity; rollout I/O stays on the exec supervisor thread.

    The event reader only enqueues compaction notices. Sampling and activity
    mutations are best-effort and must never turn a useful reply into an error.
    """

    def __init__(self, spec: PairSpec, task_id: str | None):
        from claude_squared import activity

        self.spec, self.task_id = spec, task_id
        self.writer = activity.writer(spec.name, "codex")
        self.writer.turn_opened(task_id, "send")
        self.status, self.preview = "failed", ""
        self.limit: int | None = None
        self.used: int | None = None
        self._rollout: Path | None = None
        self._next_sample = 0.0
        self._events: queue.SimpleQueue = queue.SimpleQueue()
        self._pre: dict[str, int | None] = {}
        self._completed: set[object] = set()
        self._seen_positions: set[int] = set()
        self._anonymous_pre: list[int | None] = []

    def observe(self, event: dict, *, position: int | None = None) -> None:
        """Reader hot path: memory only; capture the most recent known fill."""
        item = event.get("item")
        if (isinstance(item, dict) and item.get("type") in ("contextCompaction", "context_compaction")
                and event.get("type") in ("item.started", "item.completed")):
            self._events.put((event, self.used, position))

    def _sample(self, force: bool) -> None:
        from claude_squared import activity

        now = time.monotonic()
        if not force and now < self._next_sample:
            return
        self._next_sample = now + CONTEXT_POLL_SECONDS
        if self._rollout is None or is_compressed_rollout(self._rollout):
            # Never keep a compressed path: Codex restores the plain .jsonl
            # as the turn starts and deletes the .zst, so re-resolve until
            # the plain file is back (2026-10-25).
            self._rollout = rollout_path_for(self.spec.session_id)
        # Codex 0.155, 2026-09-25 live probe: token_count may be flushed only
        # after the tool call it launched finishes. This is the latest REPORTED
        # fill; an alert can arrive one tool call late, including just after exit.
        payload = read_last_token_count(self._rollout) or {}
        info = payload.get("info") or {}
        window = int(info.get("model_context_window") or 0)
        if window <= 0:
            return
        limit = activity.compaction_point(window, "codex", self.limit)
        self.writer.note_reported_window(window, model_key=f"{self.spec.model}|{self.spec.context_window}",
                                          model=self.spec.model, source="rollout",
                                          auto_compact_token_limit=limit)
        # Match the SendResult footer: current model-call input, never the
        # rollout's cumulative total_token_usage (design revision E). Whether
        # native auto-compaction counts output too is unmeasured; this proxy
        # and the default 90% compaction point are alerting estimates.
        used = live_context_tokens(info)
        if used is None:
            return
        self.used = used
        self.writer.note_context(self.used, window, window_source="rollout", source="rollout",
                                  auto_compact_token_limit=limit, session_id=self.spec.session_id)

    def poll(self, *, force: bool = False) -> None:
        try:
            completed = []
            while True:
                try:
                    event, sampled_pre, position = self._events.get_nowait()
                except queue.Empty:
                    break
                if position is not None:
                    if position in self._seen_positions:
                        continue
                    self._seen_positions.add(position)
                item = event["item"]
                item_id = item.get("id")
                key = ("id", str(item_id)) if item_id else (
                    "offset", position if position is not None else len(self._completed))
                if key in self._completed:
                    continue
                pre = item.get("pre_tokens", item.get("preTokens", sampled_pre))
                if event["type"] == "item.started":
                    if item_id:
                        self._pre[key] = pre
                    else:
                        self._anonymous_pre.append(pre)
                else:
                    self._completed.add(key)
                    pre = (self._pre.pop(key, pre) if item_id else
                           self._anonymous_pre.pop(0) if self._anonymous_pre else pre)
                    completed.append((pre, item.get("post_tokens", item.get("postTokens"))))
            try:
                self._sample(force or bool(completed))
            except Exception:
                pass  # a missing/half-written rollout must not hide compaction events
            for pre, post in completed:
                # A newer, smaller sample is evidence of the post-compaction
                # fill; an unchanged old token_count isn't a measured post.
                if post is None and pre is not None and self.used is not None and self.used < pre:
                    post = self.used
                self.writer.note_compaction("auto", pre, post, session_id=self.spec.session_id)
        except Exception:
            pass

    def close(self) -> None:
        try:
            self.writer.turn_closed(self.task_id, status=self.status, preview=self.preview)
        except Exception:
            pass


def record_recovered_activity(state) -> None:
    """After terminal task persistence, publish under the recovering owner's PID.

    The dead owner's file is left untouched. A fresh window excludes its
    synthesized owner_died turn; the terminal task file remains authoritative.
    """
    from claude_squared import codex_turns, registry

    try:
        current = registry.get_pair(state.pair_name)
    except Exception:
        return  # forgotten/quarantined pair: its task result is still recoverable
    if current.backend != "codex":
        return
    try:
        path = Path(state.events_path)
        receipt = codex_turns.read_receipt(path)
        spec = PairSpec.model_validate(receipt["spec"])
    except Exception:
        spec = current
        receipt = {}
    if spec.session_id != current.session_id:
        return  # do not replace a newer session's activity with an old task
    turn = _new_codex_activity(spec, state.task_id)
    try:
        turn.limit = receipt.get("auto_compact_token_limit")
        if state.recovered_at:
            try:
                for position, event in codex_turns.read_events(Path(state.events_path)):
                    turn.observe(event, position=position)
            except OSError:
                pass
        turn.poll(force=True)
        turn.status = state.status
        if state.status == "failed":
            from claude_squared.async_tasks import ORPHAN_ERROR_PREFIX, CRASHED_ERROR_PREFIX
            if (state.error or "").startswith(ORPHAN_ERROR_PREFIX):
                turn.status = "owner_died"
            elif (state.error or "").startswith(CRASHED_ERROR_PREFIX):
                turn.status = "crashed"
        turn.preview = getattr(state.result, "response", None) or state.error or ""
    finally:
        turn.close()

# User-config keys re-added under ``--ignore-user-config``. The flag is
# required (the user's config mounts claude-squared itself as an MCP server →
# recursion; plus Desktop plugins/hooks a pair shouldn't inherit), but it also
# drops settings the sandbox NEEDS: on Windows, without ``windows.sandbox =
# "elevated"`` a ``-s workspace-write`` run silently degrades to a READ-ONLY
# sandbox (verified: "writing is blocked by read-only sandbox"). Whitelist, not
# blanket: each key is re-passed as ``-c dotted.key=<toml literal>``.
CONFIG_READD_KEYS: tuple[str, ...] = (
    "windows",                    # windows.sandbox = "elevated"
    "sandbox_workspace_write",    # network_access etc.
    "model_provider",
    "model_providers",
    "web_search",
    "shell_environment_policy",
)

# stderr lines that mean "the sandbox / approval policy blocked an action".
# There is NO denial event in the --json stream — the model just sees a
# failed tool call — so this is the only structured signal.
_DENIAL_RE = re.compile(
    r"rejected by user approval settings|blocked by read-only sandbox|"
    r"writing outside of the project|sandbox.*denied|approval.*denied|"
    r"blocked by policy|approval policy is never",
    re.IGNORECASE,
)
# v0.19: refusals BEFORE a command runs, at approval policy never (the
# 'workspace' level) — stderr only, no command_execution item. Verified
# 2026-10-25 (0.164.0-alpha.11.1):
#   ERROR codex_core::tools::router: error=exec_command failed: CreateProcess {
#     message: "Rejected(\"`…powershell.exe\" -Command 'Remove-Item -Force x'` rejected: blocked by policy\")" }
#   ERROR codex_core::tools::router: error=approval policy is Never; reject command — you
#     cannot ask for escalated permissions if the approval policy is Never
# Matched loosely (R15); reported as denials, the turn itself is not failed.
_POLICY_BLOCKED_RE = re.compile(r"blocked by policy", re.IGNORECASE)
_APPROVAL_NEVER_RE = re.compile(r"approval policy is never", re.IGNORECASE)
_REJECTED_CMD_RE = re.compile(r"-Command '([^']*)'")
_READONLY_DEGRADE_RE = re.compile(r"blocked by read-only sandbox", re.IGNORECASE)
# PowerShell can join diagnostics with spaces. Stop the path at the first
# "': " delimiter while allowing apostrophes inside directory names.
_GIT_IGNORE_WARNING_RE = re.compile(
    r"warning: unable to access '(?:(?:(?!': )[^\r\n])*[/\\])?git[/\\]ignore': Permission denied")
_OS_DENIED_RE = re.compile(
    r"Access to the path '[^']*' is denied|Access is denied|PermissionDenied|"
    r"Permission denied|Operation not permitted|EACCES|EPERM",
)
# v0.31: the path an OS permission error names, searched in the one
# output line that matched _OS_DENIED_RE (the first pattern that matches
# wins): PowerShell/.NET, git's config lock, any quoted path (git, coreutils
# — whose quotes are ‘…’ — Python), Python's unquoted Errno form, a shell's
# "<shell>: <path>: Permission denied", then a bare path. Paths keep their
# spaces ("C:\Program Files\x").
_DENIED_PATH_RES = (
    re.compile(r"Access to the path '(?P<p>[^'\r\n]+)' is denied"),
    re.compile(r"could not lock config file (?P<p>.+?): (?:Permission denied|Operation not permitted)"),
    re.compile(r"[‘'\"](?P<p>[^’'\"\r\n]+)[’'\"]\s*:?\s*(?:Permission denied|Operation not permitted)"),
    re.compile(r"\[Errno (?:1|13)\] (?:Permission denied|Operation not permitted): '(?P<p>[^'\r\n]+)'"),
    re.compile(r"^\s*(?:\S*/)?(?:bash|sh|zsh|dash)(?:: line \d+)?: (?P<p>[^:\r\n]+): "
               r"(?:Permission denied|Operation not permitted)"),
    # A drive path may hold spaces ("C:\Program Files\x"); any other bare
    # path is the one token before the error, kept whole with a leading
    # relative segment ("src/foo.txt", resolved against the cwd) — a word
    # with a slash earlier in the line ("read/write failed for /data/x")
    # can't take over (0.31 review).
    re.compile(r"(?P<p>[A-Za-z]:[\\/][^:'\"\r\n]*?)\s*:\s*(?:Permission denied|Operation not permitted)"),
    re.compile(r"(?:^|\s)(?P<p>[^\s:'\"]*[\\/][^\s:'\"]*):\s*(?:Permission denied|Operation not permitted)"),
)
# Folders Codex's sandbox keeps read-only even inside a writable root
# (measured 2026-10-25 on Windows, codex-cli 0.164: no profile key or
# --add-dir reaches them).
_PROTECTED_PARTS = (".git", ".codex", ".agents")


def _norm_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path)).rstrip("\\/")


def sandbox_block(spec: PairSpec, output: str, match: "re.Match[str]", level: str) -> dict[str, Any]:
    """v0.31: how to show a command the OS refused inside the Codex sandbox.
    ``match``: _OS_DENIED_RE's hit in the command's output; ``level``: the
    turn's permission level. Returns the PermissionDenial fields: the
    ``path`` the matching line names (None when it names none), ``reason``
    "sandbox blocked access to <path>" and a ``hint`` chosen by level and
    path (no guess at write vs read: the 0.31 review found every keyword
    rule mislabels some command):

    - a read-only sandbox (read-only, plan): ``kind`` "read-only" — more
      access is the USER's decision, so it is listed with the denials that
      need authorization, as in 0.30;
    - otherwise ``kind`` "sandbox": a .git, .codex or .agents folder, which
      Codex keeps read-only even inside writable folders, needs auto mode
      (not extra_dirs); a path outside the pair's cwd, extra_dirs and
      scratch folder needs extra_dirs; one inside them was refused by the
      file's own permissions."""
    start = output.rfind("\n", 0, match.start()) + 1
    end = output.find("\n", match.end())
    line = (output[start:] if end < 0 else output[start:end]).rstrip("\r")
    path = None
    for rx in _DENIED_PATH_RES:
        m = rx.search(line)
        if m and m.group("p").strip():
            path = m.group("p").strip().rstrip(".")
            break
    if sandbox_kind(level, spec.backend_options) == "read-only":
        reason = (f"sandbox blocked access to {path} (read-only pair)" if path
                  else "sandbox blocked access (OS permission error, read-only pair)")
        return {"kind": "read-only", "path": path, "reason": reason,
                "hint": (f"the pair is read-only (permission level '{level}'): giving it more access is the "
                         "USER's decision")}
    reason = f"sandbox blocked access to {path}" if path else "sandbox blocked access (OS permission error)"
    hint = "if the path is outside the pair's writable folders, add it with extra_dirs"
    if path:
        parts = {p.lower() for p in re.split(r"[\\/]+", path)}
        roots = [r for r in [spec.cwd, *(spec.extra_dirs or [])] if r]
        try:
            roots.append(str(scratch_dir(spec.name, create=False)))
        except Exception:
            pass
        key = _norm_key(path if os.path.isabs(path) or not spec.cwd else os.path.join(spec.cwd, path))
        inside = any(key == _norm_key(r) or key.startswith(_norm_key(r) + os.sep) for r in roots)
        if parts & set(_PROTECTED_PARTS):
            hint = ("Codex's sandbox keeps .git, .codex and .agents read-only even inside writable folders "
                    "(extra_dirs doesn't lift it); at permission_mode='auto' the pair can ask to run the "
                    "command outside the sandbox, or run that git step yourself")
        elif inside:
            hint = ("inside the pair's writable folders, so the file's own permissions (or a file in use) "
                    "refused it, not the folder list")
        else:
            # Hedged (0.31 review): the block may have been a read, which
            # extra_dirs would not change.
            hint = ("outside the pair's writable folders: if it was a write, add the folder with extra_dirs; "
                    "a refused read there is the OS's own permission")
    return {"kind": "sandbox", "path": path, "reason": reason, "hint": hint}


_MODEL_UNSUPPORTED_RE = re.compile(
    r"model is not supported|Model metadata for .* not found|invalid_request_error",
    re.IGNORECASE,
)
_RATE_LIMIT_RE = re.compile(r"rate.?limit|usage limit|quota", re.IGNORECASE)


# In-flight one-shot processes, so pair_stop / pair_status can reach them
# (there is no PairRuntime for codex). name → {"proc": Popen, "task_id": str,
# "started_at": datetime, "last_activity": datetime}.
_INFLIGHT: dict[str, dict[str, Any]] = {}
_INFLIGHT_LOCK = threading.Lock()


def inflight_info(name: str) -> dict[str, Any] | None:
    with _INFLIGHT_LOCK:
        info = _INFLIGHT.get(name)
        return dict(info) if info else None


def _tree_kill(proc: subprocess.Popen) -> str:
    """Kill the codex process AND its command grandchildren (PowerShell
    wrappers); ``proc.kill()`` alone would orphan a running command."""
    if proc.poll() is not None:
        return "already-exited"
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10, check=False,
                           **hidden_process_kwargs(console=False))
        else:
            import signal
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                proc.kill()
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        return "tree-killed"
    except Exception:
        try:
            proc.kill()
            return "fallback-kill"
        except Exception:
            return "kill-failed"


def stop_inflight(name: str) -> str | None:
    """Tree-kill the pair's in-flight codex turn (pair_stop path). Returns an
    outcome string, or None when nothing was in flight in this process."""
    with _INFLIGHT_LOCK:
        info = _INFLIGHT.get(name)
    if not info:
        return None
    proc = info.get("proc")
    if proc is None:
        return None
    return _tree_kill(proc)


def stop_detached(state) -> str | None:
    """Stop exactly a persisted detached child, never the former owner PID.

    Caller holds the control lock, so task selection and cancellation agree.
    Do not acquire the pair lock here: sends take pair -> control.
    """
    from claude_squared import async_tasks

    current = async_tasks.load_task(state.task_id)
    if (current is None or not async_tasks.is_detached(current)
            or current.child_pid != state.child_pid or not current.child_pid
            or not async_tasks._is_pid_alive(current.child_pid)):
        return None
    from claude_squared import process_identity
    pid = current.child_pid
    try:
        with process_identity.matching_process(pid, current.child_started_at) as matches:
            if not matches:
                return "identity-unverified (child exited or PID was reused; no process killed)"
            if os.name == "nt":
                result = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                                        capture_output=True, timeout=10, check=False,
                                        **hidden_process_kwargs(console=False))
                return "tree-killed" if result.returncode == 0 else "kill-failed"
            import signal
            os.killpg(pid, signal.SIGKILL)  # exec starts its own session/process group
            return "tree-killed"
    except ProcessLookupError:
        return "already-exited"
    except (OSError, subprocess.TimeoutExpired):
        return "kill-failed"


def recover_turn(state) -> SendResult | None:
    """Collect an exited exec under the pair lock; reuse the live result builder."""
    from claude_squared import codex_turns

    events_path = Path(state.events_path)
    try:
        rows = codex_turns.read_events(events_path)
    except FileNotFoundError:
        return None
    events = [event for _, event in rows]
    completed = any(e.get("type") == "turn.completed" for e in events)
    failed = any(e.get("type") == "turn.failed" for e in events)
    # A store conflict can fail before turn.started/turn.failed. Preserve it
    # as a work error instead of disguising it as supervision loss.
    conflict = any(e.get("type") == "error" and "thread-store conflict" in str(e.get("message", "")).lower()
                   for e in events)
    stderr_path = events_path.parent / events_path.name.replace(".events.jsonl", ".stderr.log")
    stderr = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.exists() else ""
    conflict |= "thread-store conflict" in stderr.lower()
    if not completed and not failed and not conflict:
        return None
    receipt = codex_turns.read_receipt(events_path)
    spec = PairSpec.model_validate(receipt["spec"])
    adapter = CodexAdapter()
    codex_turns.finish_pending_log(events_path, receipt)
    result_data = receipt.get("recovery_result")
    if result_data:
        result = SendResult.model_validate(result_data)
    else:
        log_dir = logs_dir() / spec.name
        main_log = Path(receipt["log_path"])
        # Persist the replay scope before appending; a recovering process may
        # itself die. The append receipt prevents duplicate replay on retry.
        if "replay_start" not in receipt:
            receipt["replay_start"] = adapter._count_lines(main_log) + 1
            codex_turns.save_receipt(events_path, receipt)
        adapter._replay_events(events_path, receipt, rows, recovered=True)
        events.append({"type": "_log_scope", "log_path": str(main_log),
                       "start_line": receipt["replay_start"],
                       "end_line": adapter._count_lines(main_log)})
        dur_ms = int(max(0, events_path.stat().st_mtime - receipt["started_epoch"]) * 1000)
        result = adapter._build_send_result(
            spec, events, stderr, 0 if completed else 1, dur_ms, receipt["started_epoch"],
            model_used=receipt["model_used"], permission_level=receipt["permission_level"],
        )
        result.notes.append("recovered after owner death")
        receipt["recovery_result"] = result.model_dump(mode="json")
        codex_turns.save_receipt(events_path, receipt)
    codex_turns.bookkeep_send(events_path, result)
    return result


# ---------------------------------------------------------------------------
# Binary + config resolution
# ---------------------------------------------------------------------------

_EXE_CACHE: dict[str, Any] = {}


def _codex_version(exe: str) -> tuple[int, ...]:
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True,
                             timeout=15, stdin=subprocess.DEVNULL,
                             **hidden_process_kwargs(console=False)).stdout
        m = re.search(r"(\d+)\.(\d+)\.(\d+)", out or "")
        return tuple(int(x) for x in m.groups()) if m else ()
    except Exception:
        return ()


def _user_config_path() -> Path:
    return codex_home() / "config.toml"


try:  # py3.11+ stdlib; ``tomli`` (declared for <3.11 in pyproject) is API-compatible
    import tomllib as _toml
except ImportError:  # pragma: no cover
    try:
        import tomli as _toml  # type: ignore[no-redef]
    except ImportError:
        _toml = None  # type: ignore[assignment]


def _load_user_config() -> dict[str, Any]:
    """Parsed ``~/.codex/config.toml`` or {} when missing/unreadable. Without a
    TOML parser (Python 3.10 with no ``tomli``) this silently returns {} —
    which drops the ``windows.sandbox`` re-add; ``sandbox_support_note`` says so."""
    p = _user_config_path()
    if _toml is None:
        return {}
    try:
        with open(p, "rb") as f:
            return _toml.load(f)
    except Exception:
        return {}


def codex_executable(*, refresh: bool = False) -> str:
    """Locate the codex binary. Order: ``CLAUDE_PAIR_CODEX_PATH`` env →
    ``CODEX_CLI_PATH`` recorded in the user's config.toml (the Desktop-managed
    build, which is the only one whose updater works) → newest
    ``%LOCALAPPDATA%/OpenAI/Codex/bin/<hash>/codex.exe`` by ``--version`` →
    ``codex`` on PATH.

    The first two are read on EVERY call: the Codex app's updater installs a
    new ``bin/<hash>/``, rewrites CODEX_CLI_PATH and deletes the old folder,
    and a long-lived MCP process must follow it (it once cached the old path,
    and every Codex spawn failed with WinError 2 until a restart). A config
    path counts only once the file exists (the config may be rewritten before
    the new binary is in place). The scan's answer (``--version`` of every
    candidate) is cached only while its file exists and the set of candidate
    folders is unchanged — a new ``bin/<hash>/`` triggers a rescan even if the
    old one survives; ``refresh=True`` rescans."""
    env = os.environ.get("CLAUDE_PAIR_CODEX_PATH")
    if env and Path(env).exists():
        return env
    cfg = _load_user_config()
    # The Desktop writes CODEX_CLI_PATH into an MCP server's env block; scan
    # every [mcp_servers.*.env] for it rather than assuming a server name.
    for srv in (cfg.get("mcp_servers") or {}).values():
        envblk = (srv or {}).get("env") if isinstance(srv, dict) else None
        cand = (envblk or {}).get("CODEX_CLI_PATH") if isinstance(envblk, dict) else None
        if cand and os.path.isfile(str(cand)):
            return str(cand)
    local = os.environ.get("LOCALAPPDATA")
    candidates = tuple(sorted(glob.glob(os.path.join(local, "OpenAI", "Codex", "bin", "*", "codex.exe")))) \
        if local else ()
    cached = _EXE_CACHE.get("exe")
    if (cached and not refresh and _EXE_CACHE.get("candidates") == candidates
            and os.path.isfile(cached)):
        return cached
    _EXE_CACHE.clear()
    best: tuple[tuple[int, ...], str] | None = None
    for cand in candidates:
        v = _codex_version(cand)
        if best is None or v > best[0]:
            best = (v, cand)
    found = best[1] if best else shutil.which("codex")
    if found:
        _EXE_CACHE.update(exe=found, candidates=candidates)
        return found
    return "codex"


def _with_fresh_codex(spawn: Callable, args: list[str], **kwargs: Any):
    """Run ``spawn(args, …)`` for a command whose ``args[0]`` came from
    :func:`codex_executable`. The updater can delete the binary between
    resolution and spawn, so a binary that is gone is re-resolved once and the
    spawn retried; ``args[0]`` is updated in place so callers report the
    binary that ran (or was last tried)."""
    try:
        return spawn(args, **kwargs)
    except FileNotFoundError:
        if os.path.isfile(args[0]):
            raise  # the binary is there; something else is missing (the cwd)
        fresh = codex_executable(refresh=True)
        if fresh == args[0]:
            raise
        args[0] = fresh
        return spawn(args, **kwargs)


def popen_codex(args: list[str], **kwargs: Any) -> subprocess.Popen:
    """``subprocess.Popen`` with :func:`_with_fresh_codex`'s one retry."""
    return _with_fresh_codex(subprocess.Popen, args, **hidden_process_kwargs(kwargs))


def run_codex(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """``subprocess.run`` with :func:`_with_fresh_codex`'s one retry."""
    return _with_fresh_codex(subprocess.run, args, **hidden_process_kwargs(kwargs))


def codex_spawn_error(args: list[str], exc: OSError, cwd: str | None, what: str = "codex") -> str:
    """Error text for a codex process that could not be started, naming the
    likely cause: a missing working directory (Windows reports it as WinError
    3/267, much like a missing binary) or no Codex binary at all."""
    msg = f"could not start {what} ({args[0]}): {exc}"
    if cwd and not os.path.isdir(cwd):
        return msg + f" — the working directory does not exist: {cwd} (pair_update(cwd=…) to move the pair)"
    if not os.path.isfile(args[0]) and not shutil.which(args[0]):
        msg += (" — no Codex binary found (CLAUDE_PAIR_CODEX_PATH, CODEX_CLI_PATH in the Codex "
                "config.toml, the Codex app's bin folder and PATH are re-read on every spawn). "
                "Install or repair Codex, or set CLAUDE_PAIR_CODEX_PATH.")
    return msg


def _toml_literal(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        # TOML basic strings share JSON's escapes, except that an astral
        # character must not become a surrogate-pair escape (TOML rejects
        # those — codex would then take the whole value as a raw literal,
        # quotes included), so ensure_ascii=False keeps it as itself; and
        # TOML also requires DEL (U+007F) escaped, which JSON leaves raw.
        # JSON already escapes the C0 controls.
        return json.dumps(v, ensure_ascii=False).replace("\x7f", "\\u007f")
    if isinstance(v, list):
        return "[" + ", ".join(_toml_literal(x) for x in v) + "]"
    return json.dumps(str(v))


def _flatten(prefix: str, obj: Any, out: list[tuple[str, str]]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            _flatten(f"{prefix}.{k}" if prefix else str(k), v, out)
    else:
        out.append((prefix, _toml_literal(obj)))


def config_readd_args() -> list[str]:
    """``-c key=value`` for every whitelisted top-level key present in the
    user's config (flattened to dotted paths)."""
    cfg = _load_user_config()
    pairs: list[tuple[str, str]] = []
    for key in CONFIG_READD_KEYS:
        if key in cfg:
            _flatten(key, cfg[key], pairs)
    args: list[str] = []
    for k, v in pairs:
        args += ["-c", f"{k}={v}"]
    return args


def sandbox_support_note() -> str | None:
    """Windows without ``windows.sandbox`` configured → workspace-write can't
    be enforced (degrades to read-only). Surfaced at create."""
    if os.name != "nt":
        return None
    if _toml is None:
        return ("this Python has no TOML parser (3.10 without `tomli`), so ~/.codex/config.toml "
                "cannot be read and `[windows] sandbox` is NOT re-added under --ignore-user-config — "
                "'workspace'/'auto' levels will run READ-ONLY. Install `tomli` or use Python 3.11+.")
    cfg = _load_user_config()
    if isinstance(cfg.get("windows"), dict) and cfg["windows"].get("sandbox"):
        return None
    return (
        "Codex on Windows needs `[windows] sandbox = \"elevated\"` in ~/.codex/config.toml "
        "for the workspace-write sandbox; without it 'workspace'/'auto' levels silently "
        "run READ-ONLY. Open the Codex app once (it writes the key) or add it by hand."
    )


# ---------------------------------------------------------------------------
# Windows sandbox ergonomics (v0.19) — scratch TEMP, permission profiles,
# credential read-denial, network, the sandbox note, the Python check.
# Measured on codex-cli 0.164.0-alpha.11.1, 2026-10-25 (HANDOFF "Codex
# Windows sandbox limits"). Everything here is Windows-only; POSIX argv is
# unchanged.
# ---------------------------------------------------------------------------

PROFILE_NAME = "claude_squared"
# Windows' command line is ~32K characters; leave room for quoting slack.
ARGV_BUDGET = 28_000
_TEMP_VARS = ("TEMP", "TMP", "TMPDIR")
# Keys the v0.19 features set on every spawn — refused in
# backend_options.config (codex -c is last-wins, so a user value would
# silently lose or, for a whole-table spelling, replace ours). Windows only,
# where the features exist, except developer_instructions (every platform).
_MANAGED_CONFIG = {
    "default_permissions": "the sandbox permission profile (Windows, v0.19)",
    "permissions": "the sandbox permission profile (Windows, v0.19)",
    "sandbox_workspace_write": "the scratch folder, extra_dirs and backend_options.network",
    "developer_instructions": "system_prompt_append / profile_name",
    "shell_environment_policy": "the scratch folder (pass dotted leaves, e.g. shell_environment_policy.set.FOO)",
    "shell_environment_policy.set": "the scratch folder (pass dotted leaves, e.g. shell_environment_policy.set.FOO)",
}
# Config keys that shape the sandbox or approvals themselves — permission_mode
# owns those. Verified 2026-10-26 (0.164): sandbox_mode="danger-full-access"
# and approval_policy="on-request" next to the read-only profile left the
# profile in force (the key alone does switch the sandbox — positive
# control). Refused for new values on Windows and dropped at spawn in
# profile mode anyway, rather than trusted to stay inert in a later build.
_SANDBOX_SHAPING_CONFIG = ("sandbox_mode", "approval_policy", "approvals_reviewer", "sandbox_permissions",
                           "profile", "profiles")
# backend_options.args takes only these exec flags (each with one value) for
# NEW values: an allowlist, because the exec CLI is an alpha with hidden
# aliases — on 0.164, --yolo is --dangerously-bypass-approvals-and-sandbox and
# --not-so-yolo is --approve-for-me (verified 2026-10-26 from clap's
# "cannot be used multiple times" / "cannot be used with" errors).
# -i/--image is left out: it takes several values and could swallow the
# trailing "-" / "resume <sid> -" (temper, round 3).
_ALLOWED_ARGS = ("--enable", "--disable", "--color", "--output-schema")
# Features (``--enable``/``--disable`` X, ``features.X`` in config) that touch
# the sandbox, approvals or how commands execute, matched by name against
# ``codex features list`` on 0.164 (2026-10-26): *sandbox*,
# use_legacy_landlock / use_linux_sandbox_bwrap, network_proxy /
# respect_system_proxy / system_proxy_fallback, guardian*,
# exec_permission_approvals, request_permissions_tool, request_rule,
# write_stdin_approval, unified_exec*, shell_* , executor_*, hooks /
# plugin_hooks, code_mode*, js_repl*, browser_use*, computer_use,
# in_app_browser, prefer_mxc. Either direction is refused for new values and
# stripped from stored ones where the sandbox must hold.
_RISKY_FEATURE_WORDS = ("sandbox", "landlock", "bwrap", "proxy", "approval", "guardian", "permission", "rule",
                        "exec", "shell", "hook", "code_mode", "repl", "browser_use", "computer_use",
                        "in_app_browser", "mxc")
# Where a refused flag's job is done instead (the refusal names it).
_ARG_FIELDS = {
    "-s": "permission_mode (or backend_options.sandbox)",
    "--sandbox": "permission_mode (or backend_options.sandbox)",
    "--approve-for-me": "permission_mode='auto'", "--not-so-yolo": "permission_mode='auto'",
    "--full-auto": "permission_mode",
    "--dangerously-bypass-approvals-and-sandbox": "permission_mode='unrestricted'",
    "--yolo": "permission_mode='unrestricted'",
    "-c": "backend_options.config", "--config": "backend_options.config",
    "--add-dir": "extra_dirs", "-m": "model", "--model": "model", "-C": "cwd", "--cd": "cwd",
}
_VALUE_FLAGS = {"-s", "--sandbox", "-p", "--profile", "-c", "--config", "--add-dir", "-m", "--model", "-C", "--cd",
                "--enable", "--disable", "-i", "--image", "--color", "--output-schema"}
# The ones a stored (pre-0.19) value may still carry; dropped at spawn in
# profile mode, where they would override the profile, and at read-only in
# every mode (fail closed).
# --full-auto: gone from 0.164's exec, but older CLIs accept it and it beats -s.
_SANDBOX_SHAPING_ARGS = {"-s", "--sandbox", "-p", "--profile", "--approve-for-me", "--not-so-yolo",
                         "--dangerously-bypass-approvals-and-sandbox", "--yolo", "--full-auto"}


def _risky_feature(name: Any) -> bool:
    n = str(name or "").strip().lower()
    return any(word in n for word in _RISKY_FEATURE_WORDS)


def _risky_feature_key(key: str) -> bool:
    """A ``backend_options.config`` key that sets a risky feature (or the
    whole ``features`` table, which could hold one)."""
    k = key.strip()
    return k == "features" or (k.startswith("features.") and _risky_feature(k.split(".", 1)[1]))


def _managed_config_feature(key: str) -> str | None:
    """The v0.19 feature that owns a ``backend_options.config`` key, if any.
    Dotted ``shell_environment_policy`` leaves other than TEMP/TMP/TMPDIR
    merge with ours (verified), so they stay allowed."""
    k = key.strip()
    if k == "developer_instructions" or k.startswith("developer_instructions."):
        return _MANAGED_CONFIG["developer_instructions"]
    if not _windows_sandbox():
        return None
    if k in ("shell_environment_policy", "shell_environment_policy.set"):
        return _MANAGED_CONFIG[k]
    if k.startswith("shell_environment_policy.set."):
        return _MANAGED_CONFIG["shell_environment_policy.set"] if k.rsplit(".", 1)[-1].upper() in _TEMP_VARS else None
    if k.startswith("shell_environment_policy."):
        return None
    for managed in ("default_permissions", "permissions", "sandbox_workspace_write"):
        if k == managed or k.startswith(managed + "."):
            return _MANAGED_CONFIG[managed]
    for shaping in _SANDBOX_SHAPING_CONFIG:
        if k == shaping or k.startswith(shaping + "."):
            return "permission_mode"
    return None


def _arg_flag(token: str) -> str | None:
    """The flag a raw token spells (``--x=v`` and ``-cVALUE`` forms too)."""
    if token.startswith("--"):
        return token.split("=", 1)[0]
    if token.startswith("-") and len(token) >= 2:
        return token[:2]
    return None


def validate_codex_args(args: Any) -> None:
    """``backend_options.args`` (create/update): only :data:`_ALLOWED_ARGS`,
    each followed by its value (or ``--flag=value``). Anything else could
    bypass permission_mode, a field or ``backend_options.config``'s checks —
    or, as a bare token, become exec's prompt."""
    if args is None:
        return
    if not isinstance(args, list):
        raise ValueError("backend_options.args must be a list of strings")
    tokens = [str(t) for t in args]
    i = 0
    while i < len(tokens):
        token = tokens[i]
        flag = _arg_flag(token)
        # A short flag must stand alone (no attached "-ifile" spellings).
        if flag not in _ALLOWED_ARGS or (not token.startswith("--") and token != flag):
            hint = _ARG_FIELDS.get(flag or "")
            raise ValueError(
                f"backend_options.args may not contain {token!r}"
                + (f": use {hint} instead" if hint else "")
                + f". Allowed: {', '.join(_ALLOWED_ARGS)}, each with its value.")
        if "=" in token:
            value, step = token.split("=", 1)[1], 1
        elif i + 1 < len(tokens):
            value, step = tokens[i + 1], 2
        else:
            raise ValueError(f"backend_options.args: {token} needs a value")
        if flag in ("--enable", "--disable") and _risky_feature(value):
            raise ValueError(f"backend_options.args can't {flag[2:]} the {value!r} feature: it touches the "
                             f"sandbox, approvals or how commands run (permission_mode decides those).")
        i += step


def _strip_sandbox_args(args: list[Any]) -> tuple[list[str], list[str]]:
    """Spawn time, profile mode: drop stored sandbox-shaping flags (and their
    values) and ``-c`` assignments of keys the profile owns."""
    kept: list[str] = []
    dropped: list[str] = []
    tokens = [str(t) for t in args]
    i = 0
    while i < len(tokens):
        token = tokens[i]
        flag = _arg_flag(token)
        takes_value = flag in _VALUE_FLAGS and token == flag
        value = tokens[i + 1] if takes_value and i + 1 < len(tokens) else None
        assignment = None
        if flag in ("-c", "--config"):
            if takes_value:
                assignment = value
            elif flag == "--config" and "=" in token:
                assignment = token.split("=", 1)[1]   # --config=key=value
            elif flag == "-c":
                assignment = token[2:]                # -ckey=value
        feature = None
        if flag in ("--enable", "--disable"):
            feature = value if takes_value else (token.split("=", 1)[1] if "=" in token else None)
        shaping = flag in _SANDBOX_SHAPING_ARGS or (feature is not None and _risky_feature(feature))
        if assignment is not None:
            key = assignment.split("=", 1)[0]
            shaping = shaping or _managed_config_feature(key) is not None or _risky_feature_key(key)
        if shaping:
            dropped.append(" ".join([token] + ([value] if value is not None else [])))
        else:
            kept.append(token)
            if value is not None:
                kept.append(value)
        i += 2 if takes_value else 1
    return kept, dropped


# The fixed note for sandboxed Codex pairs on Windows (point 5). It is part
# of the thread's instructions, which Codex pins per thread and rebuilds only
# at a compaction, so it is written state-neutrally: no scratch path, no
# level name, the network line conditional.
SANDBOX_NOTE = (
    "Windows sandbox notes (from claude-squared; they apply whenever your commands run in the Codex sandbox):\n"
    "- TEMP/TMP point to a private scratch folder for this pair; the shared user Temp folder is not writable.\n"
    "- Stop processes you started with Stop-Process -Id <pid> or from Python (Popen.terminate / psutil); "
    "tasklist, taskkill and CIM/WMI queries are denied.\n"
    "- Headless Chrome/Edge needs --no-sandbox.\n"
    "- When the approval policy is never, Remove-Item -Force and requests for escalated permissions are refused "
    "before they run: use plain Remove-Item. The .git folder is write-protected, so leave git commits to the "
    "manager unless you can request escalation.\n"
    "- If network access is on, HTTPS works from Python and git but not from PowerShell (Invoke-WebRequest) or curl.exe.\n"
    "- Never read or print credential files (Claude/Codex logins, API keys); the sandbox may block them, so the "
    "claude and codex CLIs can't log in from inside it."
)


def _windows_sandbox() -> bool:
    """The v0.19 sandbox features apply on Windows only (POSIX workspace-write
    already scopes TMPDIR and /tmp; not probed there)."""
    return os.name == "nt"


def _elevated_sandbox() -> bool:
    """``[windows] sandbox = "elevated"`` in the user's config (re-added for
    pairs): the mode the credential deny was verified in."""
    windows = _load_user_config().get("windows")
    return isinstance(windows, dict) and str(windows.get("sandbox") or "") == "elevated"


def _text_argv_ok(exe: str) -> bool:
    """Free text (developer instructions) may go on argv only for a real
    executable. A ``codex.cmd`` (the npm shim on PATH) runs through
    cmd.exe, which re-parses the command line (``%VAR%``, ``&``, quotes) and
    caps it at 8191 characters — instructions there go in the first message."""
    return os.name != "nt" or str(exe).lower().endswith(".exe")


def scratch_dir(pair_name: str, *, create: bool = True) -> Path:
    """``<pairs_dir>/scratch/<pair>``: the pair's TEMP/TMP/TMPDIR inside the
    sandbox. ONE stable path per pair — Codex writes permanent ACEs for every
    writable root it is given (Modify for a capability SID per run plus
    ``CodexSandboxUsers:(M)``, verified 2026-10-25), so a fresh path per turn
    would pile them up. Kept across clear/rewind (test caches); removed by
    pair_forget."""
    from claude_squared.registry import pairs_dir
    p = pairs_dir() / "scratch" / pair_name
    if create:
        p.mkdir(parents=True, exist_ok=True)
    return p


def remove_scratch(pair_name: str) -> str | None:
    """Best-effort removal at pair_forget; a leftover is reported, never fatal."""
    p = scratch_dir(pair_name, create=False)
    if not p.exists():
        return None
    shutil.rmtree(p, ignore_errors=True)
    if p.exists():
        return f"scratch folder {p} could not be fully removed (a file may still be open); delete it by hand"
    return None


def secret_read_denials() -> list[str]:
    """Credential files sandboxed commands must not read (R16).

    Verified 2026-10-25: as CodexSandboxOffline, ``~/.claude/.credentials.json``,
    ``~/.claude/pairs/api_key`` and ``~/.codex/auth.json`` were readable
    (``~/.claude`` and ``~/.codex`` grant CodexSandboxUsers RX), and
    ``~/.claude.json`` (MCP server env blocks can hold keys) grants it RX
    explicitly. A profile ``"deny"`` entry blocks the read — Codex implements
    it as a PERMANENT ``CodexSandboxUsers:(DENY)(R)`` ACE on the path, so the
    denial applies to every Codex sandbox on the machine from then on; the
    user (not a member) and the unsandboxed codex process are unaffected.
    An atomic replace of the file drops the ACE until the next spawn that
    carries the deny re-applies it, and a process already running in the
    sandbox can read a file replaced under it (verified 2026-10-26).
    Escalation-capable spawns omit these entries: deny-read entries break
    Codex's escalation setup (2026-10-26 bisect). Workspace/read-only spawns
    still apply them; their permanent ACEs also protect subsequent auto runs.
    Files only, never a directory: a directory deny is inherited by
    everything below it (scratch folders, a pair working under ~/.claude).
    Not exhaustive: other secrets readable by the sandbox group stay so.
    Existing files only (a missing path is harmless but noise).
    ``CLAUDE_PAIR_CODEX_DENY_READ`` (os.pathsep-separated; empty = none)
    replaces the list — the live harness points it at canaries."""
    override = os.environ.get("CLAUDE_PAIR_CODEX_DENY_READ")
    if override is not None:
        candidates = [Path(p) for p in override.split(os.pathsep) if p.strip()]
    else:
        from claude_squared.registry import claude_home, pairs_dir
        candidates = [claude_home() / ".credentials.json", pairs_dir() / "api_key",
                      codex_home() / "auth.json", Path.home() / ".claude.json"]
    out: list[str] = []
    for p in candidates:
        try:
            if p.is_file() and str(p) not in out:
                out.append(str(p))
        except OSError:
            continue
    return out


def _exe_key(exe: str) -> str | None:
    """(path, mtime, size): a Codex update installs a new ``bin/<hash>/`` — a
    changed binary is a new key, so every capability answer is re-earned."""
    try:
        st = os.stat(exe)
    except OSError:
        return None
    return f"{os.path.normcase(os.path.abspath(exe))}|{st.st_mtime_ns}|{st.st_size}"


_PROFILE_CACHE: dict[str, bool] = {}


def _unsupported_path() -> Path:
    from claude_squared.registry import pairs_dir
    return pairs_dir() / "codex_profile_unsupported.json"


def _unsupported_marks() -> dict[str, str]:
    try:
        data = json.loads(_unsupported_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def mark_profile_unsupported(exe_key: str, reason: str) -> bool:
    """The post-turn check saw a profile run that wasn't confined as asked:
    every process stops using profiles for this binary (fail closed).
    Read-modify-write under a file lock (two processes can mark at once);
    a failed write is logged and returned, the in-process answer is set
    either way."""
    from filelock import FileLock, Timeout
    _PROFILE_CACHE[exe_key] = False
    path = _unsupported_path()
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with FileLock(str(path) + ".lock", timeout=10):
            marks = _unsupported_marks()
            marks[exe_key] = f"{datetime.now().isoformat(timespec='seconds')}: {reason}"[:500]
            tmp.write_text(json.dumps(marks, indent=1), encoding="utf-8")
            os.replace(tmp, path)
        return True
    except (OSError, Timeout) as exc:
        tmp.unlink(missing_ok=True)
        logger.warning("could not record unsupported Codex permission profiles in %s: %s", path, exc)
        return False


def profile_support(exe: str, *, probe: bool = True) -> bool | None:
    """Does this binary take permission profiles (``default_permissions`` +
    ``[permissions.<n>]``) together with the re-added user config? The keys
    come from an alpha build and the binary is re-resolved per spawn, so it
    is checked per (exe, mtime, size). ``probe=False`` (pair_info) answers
    from what is known and returns None instead of spawning.

    Fail closed: without ``--strict-config`` an unknown key is silently
    ignored and exec would run its default — workspace-write — at the
    read-only level (verified: an unknown -c key ran normally). With it,
    exec rejects unknown top-level keys and type errors before any model
    call; empty stdin then stops it at "No prompt provided via stdin."
    (0.1 s), which is the only answer that counts as support. A spawn
    failure or timeout is not cached (the updater may be mid-swap)."""
    key = _exe_key(exe)
    if key is None:
        return False if probe else None
    # Read on every call: another process's post-turn check may have marked
    # this binary since our own answer was cached.
    if key in _unsupported_marks():
        _PROFILE_CACHE[key] = False
        return False
    if key in _PROFILE_CACHE:
        return _PROFILE_CACHE[key]
    if not probe:
        return None
    from claude_squared.registry import pairs_dir
    root = pairs_dir() / "scratch"
    q = _toml_literal
    try:
        root.mkdir(parents=True, exist_ok=True)
        args = ([exe, "exec", "--strict-config", "--ignore-user-config", "--skip-git-repo-check",
                 "-C", str(root)] + config_readd_args() + [
                "-c", f"default_permissions={q(PROFILE_NAME)}",
                "-c", f"permissions.{PROFILE_NAME}.extends={q(':read-only')}",
                "-c", f"permissions.{PROFILE_NAME}_ws.extends={q(':workspace')}",
                "-c", f"permissions.{PROFILE_NAME}.filesystem="
                      f"{{{q(str(root))}={q('write')}, {q(str(root / 'deny-check'))}={q('deny')}}}",
                "-c", f"permissions.{PROFILE_NAME}.network.enabled=false", "-"])
        r = run_codex(args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                      encoding="utf-8", errors="replace", timeout=20, cwd=str(root))
    except Exception:
        return False
    ok = "No prompt provided" in f"{r.stderr or ''}{r.stdout or ''}"
    _PROFILE_CACHE[key] = ok
    return ok


def _q_env(var: str, value: str) -> list[str]:
    # Dotted leaves only: an inline ``set={…}`` would replace the user's
    # re-added table (verified: dotted leaves merge with it).
    return ["-c", f"shell_environment_policy.set.{var}={_toml_literal(value)}"]


def git_config_variable(name: str) -> bool:
    key = name.upper()
    return key == "GIT_CONFIG_COUNT" or key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))


def _git_env_conflict(backend_options: dict[str, Any]) -> bool:
    """Leave an existing Git environment intact, including partial tables."""
    policy = _load_user_config().get("shell_environment_policy")
    policy = policy if isinstance(policy, dict) else {}
    user_set = policy.get("set") if isinstance(policy.get("set"), dict) else {}
    inherit = str(policy.get("inherit") or "all")
    if any(git_config_variable(k) for k in user_set):
        return True
    for k, v in ((backend_options or {}).get("config") or {}).items():
        key = str(k).strip()
        if key.startswith("shell_environment_policy.set.") and git_config_variable(key.rsplit(".", 1)[-1]):
            return True
        if key == "shell_environment_policy.inherit":
            inherit = str(v)
    return inherit == "all" and any(git_config_variable(k) for k in os.environ)


def _git_env_args(cwd: str | None, extra_dirs: list[str] | None, network: bool) -> list[str]:
    """Git runs as the Windows sandbox user. Trust only explicit pair paths,
    independent of which directories the sandbox lets that user write."""
    base = os.path.abspath(cwd or os.getcwd())
    paths = [base, *(os.path.abspath(os.path.join(base, d)) for d in extra_dirs or [])]
    entries = [("http.sslBackend", "openssl")] if network else []
    entries.append(("core.excludesFile", ""))
    entries.extend(("safe.directory", Path(p).as_posix()) for p in dict.fromkeys(paths) if "*" not in p)
    args = _q_env("GIT_CONFIG_COUNT", str(len(entries)))
    for i, (key, value) in enumerate(entries):
        args += _q_env(f"GIT_CONFIG_KEY_{i}", key)
        args += _q_env(f"GIT_CONFIG_VALUE_{i}", value)
    return args


def _workspace_write_settings(backend_options: dict[str, Any]) -> tuple[bool, list[str], list[str]]:
    """``sandbox_workspace_write.network_access`` / ``writable_roots`` from
    the user's config.toml (re-added) and a stored backend_options.config,
    the latter winning. A permission profile IGNORES them (verified
    2026-10-26: network stayed restricted and the root unwritable, while the
    same keys with ``-s workspace-write`` applied both), so profile mode
    carries them over itself. Returns (network, roots, where-from)."""
    table: dict[str, Any] = {}
    sources: list[str] = []
    user = _load_user_config().get("sandbox_workspace_write")
    if isinstance(user, dict) and (user.get("network_access") or user.get("writable_roots")):
        table.update(user)
        sources.append("config.toml")
    stored: dict[str, Any] = {}
    for k, v in ((backend_options or {}).get("config") or {}).items():
        key = str(k).strip()
        if key == "sandbox_workspace_write" and isinstance(v, dict):
            stored.update(v)
        elif key.startswith("sandbox_workspace_write."):
            stored[key.split(".", 1)[1]] = v
    if stored.get("network_access") is not None or stored.get("writable_roots"):
        table.update({k: v for k, v in stored.items() if k in ("network_access", "writable_roots")})
        sources.append("backend_options.config")
    roots = table.get("writable_roots")
    roots = [str(r) for r in roots] if isinstance(roots, list) else []
    return table.get("network_access") is True, roots, sources


@dataclass
class SandboxPlan:
    """What one spawn's sandbox looks like. ``kind``: read-only | workspace |
    none (no sandbox). ``mode``: profile (permission profile) | legacy
    (``-s``/``--approve-for-me`` + scratch) | native (plain flags: POSIX, no
    pair, or no sandbox) | unchecked (pair_info before any spawn checked the
    binary). ``config_args`` / ``extra_args`` are backend_options.config /
    .args as this spawn passes them; ``spawn_notes`` go on the turn's
    result; ``writes`` are the roots the recorded profile may write besides
    the scratch folder."""
    args: list[str]
    kind: str
    mode: str
    scratch: Path | None = None
    deny: tuple[str, ...] = ()
    network: bool = False
    exe_key: str | None = None
    git_env: bool = False
    notes: list[str] = field(default_factory=list)
    spawn_notes: list[str] = field(default_factory=list)
    writes: tuple[str, ...] = ()
    config_args: list[str] = field(default_factory=list)
    extra_args: list[str] = field(default_factory=list)


def _effective(level: str, backend_options: dict[str, Any] | None) -> tuple[str | None, str | None]:
    """(sandbox, approval) after the native overrides."""
    sandbox, approval = CODEX_PERMISSION_MAP[normalize_permission(level)]
    bo = backend_options or {}
    if bo.get("sandbox"):
        sandbox = str(bo["sandbox"])
    if bo.get("approval"):
        a = str(bo["approval"]).lower()
        approval = None if a in ("none", "never") else a
    return sandbox, approval


def sandbox_kind(level: str, backend_options: dict[str, Any] | None) -> str:
    sandbox, approval = _effective(level, backend_options)
    if approval == "bypass" or sandbox == "danger-full-access":
        return "none"
    return "read-only" if sandbox == "read-only" else "workspace"


def _known_exe() -> str | None:
    """The Codex binary without scanning (pair_info must not spawn)."""
    env = os.environ.get("CLAUDE_PAIR_CODEX_PATH")
    if env and Path(env).exists():
        return env
    for srv in (_load_user_config().get("mcp_servers") or {}).values():
        envblk = (srv or {}).get("env") if isinstance(srv, dict) else None
        cand = (envblk or {}).get("CODEX_CLI_PATH") if isinstance(envblk, dict) else None
        if cand and os.path.isfile(str(cand)):
            return str(cand)
    cached = _EXE_CACHE.get("exe")
    return cached if cached and os.path.isfile(cached) else None


def sandbox_plan(level: str, backend_options: dict[str, Any] | None = None, *,
                 pair_name: str | None = None, exe: str | None = None,
                 create: bool = True, cwd: str | None = None,
                 extra_dirs: list[str] | None = None, probe: bool = True,
                 require_profile: bool = False) -> SandboxPlan:
    """The ONE place a spawn's sandbox is decided (R5), from the EFFECTIVE
    level — so a per-send override and the native sandbox/approval overrides
    follow automatically.

    Windows with a pair: TEMP/TMP/TMPDIR → the pair's scratch folder. When
    the binary passes :func:`profile_support`, the sandbox is a permission
    profile (``:read-only`` / ``:workspace`` + scratch write + credential
    read-denial) — WITHOUT ``-s``, which beats ``default_permissions``
    (verified: profile + ``-s read-only`` ran plain read-only).
    ``--approve-for-me`` coexists with a profile, but must omit deny-read
    entries: they break escalation setup (2026-10-26 bisect). Existing
    permanent deny ACEs still apply to sandboxed commands. Otherwise the legacy
    flags: read-only stays plain ``-s read-only`` (no scratch — ``--add-dir`` is ignored
    there), workspace adds ``--add-dir <scratch>`` +
    ``exclude_tmpdir_env_var`` (verified: GetTempPath follows TEMP, the
    shared Temp becomes denied).

    ``extra_dirs`` become ``--add-dir`` except at read-only, where they
    were never writable (verified 2026-10-26 under the read-only profile
    too); under the workspace profile ``--add-dir`` still makes them
    writable (verified 2026-10-25). ``.git`` / ``.codex`` / ``.agents`` /
    ``.aws`` inside a root stay write-protected under the profile as in
    legacy mode (verified 2026-10-26), though the recorded profile no
    longer lists them."""
    sandbox, approval = _effective(level, backend_options)
    bo = backend_options or {}
    kind = sandbox_kind(level, backend_options)
    network = bool(bo.get("network")) and kind == "workspace"
    raw_config = dict(bo.get("config") or {})
    raw_args = list(bo.get("args") or [])
    extra = [str(d) for d in (extra_dirs or [])] if kind != "read-only" else []
    add_dirs = [a for d in extra for a in ("--add-dir", d)]

    def _cfg(items: dict[str, Any]) -> list[str]:
        return [a for k, v in items.items() for a in ("-c", f"{k}={_toml_literal(v)}")]

    if approval == "bypass":
        return SandboxPlan(["--dangerously-bypass-approvals-and-sandbox"] + add_dirs, "none", "native",
                           config_args=_cfg(raw_config), extra_args=[str(a) for a in raw_args])
    spawn_notes: list[str] = []
    if kind == "read-only":
        # Fail closed in EVERY mode (legacy, POSIX, after a breach mark):
        # without a profile --approve-for-me implies workspace-write, so a
        # stored approval='approve-for-me' — or a stored sandbox-shaping arg —
        # must never reach a read-only spawn.
        if approval == "approve-for-me":
            spawn_notes.append("backend_options.approval='approve-for-me' is ignored at read-only; "
                               "use permission_mode='auto' for reviewed escalations")
            approval = None
        raw_args, dropped = _strip_sandbox_args(raw_args)
        for d in dropped:
            spawn_notes.append(f"backend_options.args {d!r} was not passed: a read-only pair runs "
                               f"plain read-only (remove it with pair_update(backend_options=…))")
        for k in [k for k in raw_config if _risky_feature_key(str(k))]:
            raw_config.pop(k)
            spawn_notes.append(f"backend_options.config {str(k).strip()!r} was not passed: a read-only pair "
                               f"runs with Codex's default features (remove it with pair_update(backend_options=…))")
    flags = ["--approve-for-me"] if approval == "approve-for-me" else (["-s", sandbox] if sandbox else [])
    net_legacy = ["-c", "sandbox_workspace_write.network_access=true"] if network else []
    if pair_name is None or kind == "none" or not _windows_sandbox():
        return SandboxPlan(flags + net_legacy + add_dirs, kind, "native", network=network,
                           spawn_notes=spawn_notes, config_args=_cfg(raw_config),
                           extra_args=[str(a) for a in raw_args])
    scratch = scratch_dir(pair_name, create=create)
    if require_profile:
        # Direct app-server confirms the active profile in the thread reply.
        # Do not silently downgrade or mark exec unsupported on this path.
        key, supported = None, True
    else:
        exe = exe or (codex_executable() if probe else _known_exe())
        key = _exe_key(exe) if exe else None
        supported = profile_support(exe, probe=probe) if exe else (False if probe else None)
    notes: list[str] = []
    roots: list[str] = []
    if supported:
        # Settings a profile ignores are carried over, the rest dropped.
        sww_net, sww_roots, sources = _workspace_write_settings(bo)
        if kind == "workspace" and (sww_net or sww_roots):
            network = network or sww_net
            roots = [r for r in sww_roots if r not in extra]
            notes.append(f"sandbox_workspace_write settings from {' and '.join(sources)} are applied through "
                         f"the permission profile (network: {'on' if sww_net else 'unchanged'}"
                         f"{', writable roots: ' + ', '.join(roots) if roots else ''})")
        kept: dict[str, Any] = {}
        for k, v in raw_config.items():
            key_s = str(k).strip()
            if key_s.startswith("sandbox_workspace_write") or _managed_config_feature(key_s) \
                    or _risky_feature_key(key_s):
                spawn_notes.append(f"backend_options.config {key_s!r} was not passed: the sandbox permission "
                                   f"profile decides it (remove it with pair_update(backend_options=…))")
            else:
                kept[k] = v
        raw_config = kept
        kept_args, dropped = _strip_sandbox_args(raw_args)
        for d in dropped:
            spawn_notes.append(f"backend_options.args {d!r} was not passed: it would override the sandbox "
                               f"permission profile (remove it with pair_update(backend_options=…))")
        raw_args = kept_args
    env: list[str] = []
    if supported or kind != "read-only":
        for var in _TEMP_VARS:
            env += _q_env(var, str(scratch))
    git_env = not _git_env_conflict(bo)
    if git_env:
        env += _git_env_args(cwd, extra_dirs, network)
    else:
        notes.append("your GIT_CONFIG_* variables are already in use, so the pair skipped safe.directory "
                     "and core.excludesFile" + (" and the Git HTTPS setting http.sslBackend=openssl" if network else ""))
    if supported is None:
        return SandboxPlan([], kind, "unchecked", scratch, (), network, key, git_env, notes)
    if supported:
        # 2026-10-26 live bisect: deny entries cause "setup refresh had errors"
        # on escalation. Keep them on approval-never profiles, whose permanent
        # ACEs persist for auto too. Use effective approval after the read-only
        # guard above, so native overrides and per-send levels follow suit.
        deny = [] if approval == "approve-for-me" else secret_read_denials()
        q = _toml_literal
        entries = ", ".join([f"{q(str(scratch))}={q('write')}"] + [f"{q(d)}={q('deny')}" for d in deny])
        args = (["--approve-for-me"] if approval == "approve-for-me" else []) + [
            "-c", f"default_permissions={q(PROFILE_NAME)}",
            "-c", f"permissions.{PROFILE_NAME}.extends={q(':read-only' if kind == 'read-only' else ':workspace')}",
            "-c", f"permissions.{PROFILE_NAME}.filesystem={{{entries}}}",
        ]
        if network:
            args += ["-c", f"permissions.{PROFILE_NAME}.network.enabled=true"]
        args += env + add_dirs + [a for r in roots for a in ("--add-dir", r)]
        writes = tuple(([cwd] if cwd and kind == "workspace" else []) + extra + roots)
        return SandboxPlan(args, kind, "profile", scratch, tuple(deny), network, key, git_env, notes,
                           spawn_notes, writes, _cfg(raw_config), [str(a) for a in raw_args])
    if kind == "read-only":
        return SandboxPlan(flags + env, kind, "legacy", None, (), False, key, git_env, notes, spawn_notes,
                           config_args=_cfg(raw_config), extra_args=[str(a) for a in raw_args])
    args = flags + ["--add-dir", str(scratch), "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true"]
    return SandboxPlan(args + env + net_legacy + add_dirs, kind, "legacy", scratch, (), network, key, git_env,
                       notes, spawn_notes, config_args=_cfg(raw_config), extra_args=[str(a) for a in raw_args])


def sandbox_notes(spec: PairSpec, *, python_check: bool = False, detail: bool = False,
                  probe: bool = True, appserver: bool = False) -> list[str]:
    """One-line summaries of a Codex pair's sandbox for create (``detail``:
    what the credential denial does to the machine) / update / info
    (``probe=False``: no spawn, no directories). Advisory: never raises."""
    try:
        kind = sandbox_kind(spec.permission_mode, spec.backend_options)
        bo = spec.backend_options or {}
        notes: list[str] = []
        if kind == "none":
            if bo.get("network"):
                notes.append("network: this level has no sandbox, so network is already on")
            return notes
        if not _windows_sandbox():
            if bo.get("network"):
                notes.append("network on (sandbox_workspace_write.network_access)")
            return notes
        plan = sandbox_plan(spec.permission_mode, bo, pair_name=spec.name, create=False, cwd=spec.cwd,
                            extra_dirs=spec.extra_dirs, probe=probe, require_profile=appserver)
        if plan.mode == "profile" and "--approve-for-me" in plan.args:
            denied = ("credential files protected by existing deny entries where already installed; "
                      "not re-applied at auto because they break escalation")
            if not _elevated_sandbox():
                denied += '; existing entries were verified only with `[windows] sandbox = "elevated"`'
        elif plan.deny and not _elevated_sandbox():
            # Verified only with the elevated sandbox (commands run as the
            # CodexSandboxOffline user, a member of the group the deny entry
            # names). Another mode may run them as you with a restricted
            # token, which a group deny doesn't reach — not probed.
            denied = ("credential read-denial requested, but it was verified only with `[windows] sandbox = "
                      "\"elevated\"`, which this config doesn't set: with another sandbox mode commands may run "
                      "as you, and the files stay readable")
        elif plan.deny and detail:
            denied = (f"{len(plan.deny)} credential file(s) unreadable to sandboxed commands — Codex enforces "
                      f"this with a PERMANENT deny entry on each file for every Codex sandbox on this machine "
                      f"(undo: icacls <file> /remove:d CodexSandboxUsers); a claude or codex CLI run inside the "
                      f"sandbox can't log in")
        elif plan.deny:
            denied = "credential files unreadable to sandboxed commands"
        else:
            denied = "no credential files to protect were found"
        if plan.mode == "profile":
            notes.append(f"sandbox: {kind} permission profile; TEMP/TMP → {plan.scratch}; {denied}")
        elif plan.mode == "unchecked":
            notes.append(f"sandbox: {kind}; TEMP/TMP → {plan.scratch}; whether this Codex build takes "
                         f"permission profiles is checked at the next spawn")
        elif kind == "read-only":
            notes.append("sandbox: plain read-only (this Codex build has no usable permission profiles): "
                         "nothing is writable, not even TEMP, and credential files stay readable to "
                         "sandboxed commands")
        else:
            notes.append(f"sandbox: workspace via plain flags (no permission profiles on this Codex build); "
                         f"TEMP/TMP → {plan.scratch}; credential files stay readable to sandboxed commands")
        if plan.network:
            notes.append("network on — HTTPS works from Python and git"
                         + (" (http.sslBackend=openssl is set for git)" if plan.git_env else "")
                         + ", not from PowerShell (Invoke-WebRequest) or curl.exe (Schannel fails in the sandbox)")
        elif bo.get("network") and kind == "read-only":
            notes.append("network: off at read-only (backend_options.network applies at workspace/auto)")
        notes.extend(plan.notes)
        notes.extend(plan.spawn_notes)
        if python_check:
            py = python_sandbox_note(spec.name)
            if py:
                notes.append(py)
        return notes
    except Exception:
        return []


_PY_CACHE: dict[tuple[str, str], str | None] = {}


def python_sandbox_note(pair_name: str) -> str | None:
    """Create-time check (Windows): does ``python`` on PATH run as the sandbox
    user? ``codex sandbox -P :read-only -C <scratch> -- python -c …`` runs a
    command in the sandbox without a model (verified: as
    codexsandboxoffline, ~2–3 s). cwd = the scratch folder, never the repo
    — every sandbox run writes permanent ACEs on its cwd's gitdir. Cached
    per (binary, interpreter) for the process; advisory, never fails a
    create. A denied interpreter fails with "CreateProcessAsUserW failed: 5
    (Access is denied.)" (verified on a fixture copy)."""
    if not _windows_sandbox():
        return None
    py = shutil.which("python")
    if not py:
        return None
    exe = codex_executable()
    key = _exe_key(exe)
    if key is None:
        return None
    cache_key = (key, os.path.normcase(py))
    if cache_key in _PY_CACHE:
        return _PY_CACHE[cache_key]
    scratch = scratch_dir(pair_name)
    env: list[str] = []
    for var in _TEMP_VARS:
        env += _q_env(var, str(scratch))
    args = [exe, "sandbox", "-P", ":read-only", "-C", str(scratch)] + env + ["--", py, "-c", "print('PYOK')"]
    try:
        r = run_codex(args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                      encoding="utf-8", errors="replace", timeout=30, cwd=str(scratch))
    except Exception:
        return None  # couldn't check (spawn failure / timeout) — try again next create
    out, err = r.stdout or "", (r.stderr or "").strip()
    reason = err.splitlines()[-1][:200] if err else f"exit {r.returncode}"
    if r.returncode == 0 and "PYOK" in out:
        note = None
    elif r.returncode == 2 and ("Usage:" in err or "unexpected argument" in err):
        note = None  # this Codex build can't run the check
    elif "\\windowsapps\\" in py.lower().replace("/", "\\"):
        # Not os.path.normcase: it's a no-op off Windows, and this is a Windows path.
        note = (f"`python` on PATH ({py}) is the Microsoft Store app alias, which doesn't run inside the "
                f"Codex sandbox ({reason}). Install Python from python.org (or put a real interpreter first "
                f"on PATH) and, if it lives under your user folder, grant the sandbox group read+execute on "
                f"it: icacls \"<python dir>\" /grant \"CodexSandboxUsers:(OI)(CI)RX\" /T — the user runs it. "
                f"Only `python` on PATH was checked.")
    else:
        folder = os.path.dirname(os.path.realpath(py))
        note = (f"`python` on PATH ({py}) does not run inside the Codex sandbox ({reason}). Sandboxed "
                f"commands run as the CodexSandboxUsers group, which needs read+execute on the interpreter's "
                f"folder. Fix (the user runs it): icacls \"{folder}\" /grant \"CodexSandboxUsers:(OI)(CI)RX\" "
                f"/T (for a venv, the base install's folder) — or give the pair a Python inside its workspace. "
                f"Only `python` on PATH was checked.")
    _PY_CACHE[cache_key] = note
    return note


def _iso_epoch(stamp: Any) -> float | None:
    """Epoch of a rollout ``timestamp`` ("2026-10-25T17:55:02.569Z"); None if unparsable."""
    if not isinstance(stamp, str) or not stamp:
        return None
    s = stamp.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        # 3.10's fromisoformat takes only 3- or 6-digit fractions.
        s = re.sub(r"\.\d+", "", s)
        try:
            return datetime.fromisoformat(s).timestamp()
        except ValueError:
            return None


def _turn_contexts_since(rollout: Path | None, offset: int | None, *,
                         not_before: float | None = None, strict: bool = False) -> list[dict[str, Any]]:
    """``turn_context`` payloads appended to a rollout after ``offset`` (None:
    from the start). With ``not_before`` only records stamped at or after it
    count — send passes it whenever the rollout was compressed before the
    turn: the offset is then the frame's recorded size (or unknown), which is
    only right while Codex keeps restoring byte-identically. Explicit app-server
    recovery requires a readable, complete tail with no turn activity
    before treating a missing context as a pre-turn cancellation."""
    if rollout is None or is_compressed_rollout(rollout):
        if strict:
            raise ValueError("the rollout is missing or compressed")
        return []
    out: list[dict[str, Any]] = []
    activity = False
    try:
        with open(rollout, "rb") as f:
            if strict and f.seek(0, 2) < (offset or 0):
                raise ValueError("the rollout is shorter than the saved offset")
            f.seek(max(0, offset or 0))
            for raw in f:
                if not strict and b'"turn_context"' not in raw:
                    continue
                try:
                    d = json.loads(raw.decode("utf-8", errors="strict" if strict else "replace"))
                except ValueError:
                    if strict:
                        raise ValueError("the rollout contains an incomplete or invalid record") from None
                    continue
                if strict and (not isinstance(d, dict) or
                               (d.get("type") == "turn_context" and not isinstance(d.get("payload"), dict))):
                    raise ValueError("the rollout contains a malformed record")
                # Only session metadata is safe to ignore. Read through the
                # tail because the profile can follow the user message.
                if strict and d.get("type") != "session_meta":
                    activity = True
                if not (isinstance(d, dict) and d.get("type") == "turn_context" and isinstance(d.get("payload"), dict)):
                    continue
                if not_before is not None:
                    ts = _iso_epoch(d.get("timestamp"))
                    if ts is None or ts < not_before:
                        continue
                out.append(d["payload"])
    except OSError:
        if strict:
            raise
        return []
    if strict and activity and not out:
        raise ValueError("turn activity without turn_context leaves the sandbox unverifiable. "
                         f"Inspect {rollout} from byte {offset or 0} and check for partial work")
    return out


def _norm_path(p: Any) -> str:
    """Comparable form: ``\\\\?\\`` prefix dropped, junctions/symlinks
    resolved (a home behind a junction must not read as a breach), case
    folded on Windows."""
    s = str(p or "")
    if s.startswith("\\\\?\\"):
        s = s[4:]
    if not s:
        return ""
    try:
        s = os.path.realpath(s)
    except (OSError, ValueError):
        pass
    return os.path.normcase(os.path.normpath(s))


# Special roots the :workspace profile records as writable (verified
# 2026-10-25: tmpdir resolves to the scratch TEMP; slash_tmp is /tmp).
_WORKSPACE_SPECIAL_WRITES = (":tmpdir", ":slash_tmp")


def profile_breach(turn_context: dict[str, Any], plan: SandboxPlan) -> tuple[str | None, str | None]:
    """Post-turn check of what Codex RECORDED for a profile run (the rollout's
    ``turn_context.permission_profile``, written per turn — verified to match
    enforcement). Returns (breach, warning). A breach (fail closed): any
    write besides the scratch folder (read-only) or besides cwd, extra_dirs,
    carried-over writable roots, the scratch folder and the :tmpdir /
    :slash_tmp specials (workspace/auto); or network on although not asked
    for. Missing credential denials, or network asked for but off, warn."""
    prof = turn_context.get("permission_profile")
    fs = prof.get("file_system") if isinstance(prof, dict) else None
    entries = fs.get("entries") if isinstance(fs, dict) else None
    if not isinstance(entries, list):
        return "no permission profile recorded for the turn", None

    def _path(e: dict) -> str:
        path = e.get("path") if isinstance(e, dict) else None
        if isinstance(path, dict) and path.get("type") == "path":
            return _norm_path(path.get("path"))
        return f":{(path or {}).get('value', {}).get('kind', '?')}" if isinstance(path, dict) else "?"

    allowed = {_norm_path(plan.scratch)}
    if plan.kind == "workspace":
        allowed |= {_norm_path(w) for w in plan.writes} | set(_WORKSPACE_SPECIAL_WRITES)
    writes = [_path(e) for e in entries if isinstance(e, dict) and e.get("access") == "write"]
    bad = [w for w in writes if w not in allowed]
    network = prof.get("network")
    breach = None
    if bad or (network != "restricted" and not plan.network):
        breach = (f"{plan.kind} profile not confined as asked (unexpected writable: {', '.join(bad) or 'none'}; "
                  f"network: {network})")
    warnings = []
    denied = {_path(e) for e in entries if isinstance(e, dict) and e.get("access") == "deny"}
    missing = [d for d in plan.deny if _norm_path(d) not in denied]
    if missing:
        warnings.append(f"credential read-denial was not in effect this turn ({len(missing)} file(s) missing "
                        f"from the recorded profile)")
    if plan.network and network == "restricted":
        warnings.append("network was asked for but Codex recorded it as off this turn")
    return breach, "; ".join(warnings) or None


def instructions_text(spec: PairSpec) -> str | None:
    """A Codex thread's instructions: profile + system_prompt_append + (on
    Windows, for a sandboxed level, unless backend_options.sandbox_note is
    false) the sandbox note. The note follows the STORED level, not a
    per-send override, so one override can't change the text a compaction
    rebuilds."""
    parts: list[str] = []
    base = CodexAdapter()._resolve_system_prompt(spec)
    if base:
        parts.append(base)
    bo = spec.backend_options or {}
    try:
        sandboxed = sandbox_kind(spec.permission_mode, bo) != "none"
    except Exception:
        sandboxed = False
    if _windows_sandbox() and sandboxed and bo.get("sandbox_note", True) is not False:
        parts.append(SANDBOX_NOTE)
    return "\n\n".join(parts) if parts else None


def instructions_record(mode: str, text: str | None) -> dict[str, Any]:
    import hashlib
    return {"mode": mode, "sha256": hashlib.sha256((text or "").encode("utf-8")).hexdigest(),
            "chars": len(text or "")}


def instructions_changed(spec: PairSpec) -> bool:
    rec = spec.codex_instructions or {}
    if not rec.get("sha256"):
        return False
    return instructions_record("x", instructions_text(spec))["sha256"] != rec["sha256"]


def _argv_chars(args: list[str]) -> int:
    return len(subprocess.list2cmdline([str(a) for a in args]))


# ---------------------------------------------------------------------------
# Thread store access (read-only)
# ---------------------------------------------------------------------------

def _state_db_path() -> Path | None:
    cands = sorted(codex_home().glob("state_*.sqlite"))
    return cands[-1] if cands else None


def _ro_connect(p: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=5)


def rollout_path_for(thread_id: str) -> Path | None:
    """Authoritative: ``threads.rollout_path`` in the state sqlite; fallback:
    glob the sessions tree for ``rollout-*-<id>.jsonl``. Either may resolve to
    the compressed ``….jsonl.zst`` sibling (see ``is_compressed_rollout``)."""
    db = _state_db_path()
    if db is not None:
        try:
            con = _ro_connect(db)
            try:
                row = con.execute("select rollout_path from threads where id=?",
                                  (thread_id,)).fetchone()
            finally:
                con.close()
            if row and row[0]:
                p = Path(row[0])
                # Plain again last: Codex may restore the file between the
                # first two checks (writing the .jsonl and dropping the .zst).
                for cand in (p, compressed_sibling(p), p):
                    if cand.exists():
                        return cand
        except Exception:
            pass
    pattern = str(codex_home() / "sessions" / "*" / "*" / "*" / f"rollout-*{thread_id}*.jsonl")
    for cand in glob.glob(pattern) or glob.glob(pattern + ZST_SUFFIX):
        return Path(cand)
    return None


# The Codex app (0.16x) recompresses rollouts idle about a week to
# ``rollout-….jsonl.zst`` while ``threads.rollout_path`` keeps naming the
# ``.jsonl`` (its app-server ``rollout/compress``: "best-effort background
# compression pass for cold local rollouts"). Verified 2026-10-25 on 0.164 with
# a .zst made by that method: ``exec resume``, ``exec fork`` and the
# app-server's ``thread/resume`` (so compaction too) all accept a .zst-only
# thread and restore the plain .jsonl first — byte-identical prefix, .zst
# removed. claude-squared has no zstd decoder (stdlib zstd is 3.14+ and the
# fix takes no new dependency), so readers treat a compressed rollout as "not
# readable until Codex restores it" and say so; pair_rewind restores it first.
ZST_SUFFIX = ".zst"
COMPRESSED_NOTE = "the Codex app compressed this idle thread; the next pair_send or pair_compact restores it"


_RESTORE_WAIT_SECONDS = 10.0  # CodexAdapter.restore_rollout: for the plain file after thread/resume


def compressed_sibling(p: Path) -> Path:
    return p.with_name(p.name + ZST_SUFFIX)


def is_compressed_rollout(p: Path | None) -> bool:
    return p is not None and p.name.endswith(".jsonl" + ZST_SUFFIX)


def compressed_rollout_note(spec: PairSpec) -> str | None:
    """``COMPRESSED_NOTE`` when the pair's rollout is currently compressed."""
    if spec.backend != "codex" or not spec.session_id:
        return None
    return COMPRESSED_NOTE if is_compressed_rollout(rollout_path_for(spec.session_id)) else None


_ZSTD_MAGIC = 0xFD2FB528


def zstd_content_size(path: Path) -> int | None:
    """Decompressed size a zstd file's frame headers record (summed over its
    frames), or None when a frame omits it or the file is not zstd. A header
    walk, not a decoder: blocks are skipped by their 3-byte headers (RFC 8878).
    Codex writes one frame with the size recorded (both variants seen
    2026-10-25: single-segment, and windowed on an older file)."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    pos, total = 0, 0
    while pos < len(data):
        if len(data) - pos < 8:
            return None
        magic = int.from_bytes(data[pos:pos + 4], "little")
        if magic & 0xFFFFFFF0 == 0x184D2A50:  # skippable frame
            pos += 8 + int.from_bytes(data[pos + 4:pos + 8], "little")
            continue
        fhd = data[pos + 4]
        if magic != _ZSTD_MAGIC or fhd & 0x08:  # reserved bit must be 0
            return None
        single = (fhd >> 5) & 1
        fcs_len = (1 if single else 0, 2, 4, 8)[fhd >> 6]
        p = pos + 5 + (0 if single else 1) + (0, 1, 2, 4)[fhd & 3]
        if not fcs_len or p + fcs_len > len(data):
            return None
        total += int.from_bytes(data[p:p + fcs_len], "little") + (256 if fcs_len == 2 else 0)
        p += fcs_len
        while True:
            if p + 3 > len(data):
                return None
            header = int.from_bytes(data[p:p + 3], "little")
            block_type = (header >> 1) & 3
            if block_type == 3:
                return None
            p += 3 + (1 if block_type == 1 else header >> 3)  # an RLE block stores one byte
            if header & 1:
                break
        pos = p + (4 if (fhd >> 2) & 1 else 0)
        if pos > len(data):
            return None
    return total if data else None


def rollout_size(path: Path | None) -> int | None:
    """Byte size of the rollout's plain content: the file size, or what a
    compressed rollout's frame header records (Codex restores the plain file
    byte-identical, so it is where the next turn's records start). None when
    unknown."""
    if path is None:
        return None
    if is_compressed_rollout(path):
        return zstd_content_size(path)
    try:
        return path.stat().st_size
    except OSError:
        return None


def guardian_verdicts_since(since_epoch: float, parent_thread_id: str | None = None) -> list[dict[str, Any]]:
    """Verdicts of ``codex-auto-review`` guardian threads created since
    ``since_epoch`` (the ``--approve-for-me`` reviewer). Each: {thread_id,
    outcome, risk_level, rationale}. When ``parent_thread_id`` is given only
    guardian threads whose rollout references it (their ``token_usage_record``
    carries the parent thread as ``session_id``) are returned, so concurrent
    pairs / Desktop activity can't cross-attribute verdicts (Astra catch).
    Best-effort; [] on any failure."""
    db = _state_db_path()
    if db is None:
        return []
    out: list[dict[str, Any]] = []
    try:
        con = _ro_connect(db)
        try:
            rows = con.execute(
                "select id, rollout_path, created_at from threads "
                "where thread_source='guardian_review' and created_at >= ? "
                "order by created_at asc", (int(since_epoch) - 1,),
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return []
    for tid, rp, _ts in rows:
        verdict: dict[str, Any] = {"thread_id": tid}
        matched_parent = parent_thread_id is None
        try:
            p = Path(rp) if rp else rollout_path_for(tid)
            if p and p.exists():
                for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                    if parent_thread_id and parent_thread_id in line:
                        matched_parent = True
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    pl = d.get("payload") or {}
                    if d.get("type") == "event_msg" and pl.get("type") == "agent_message":
                        try:
                            verdict.update(json.loads(pl.get("message") or "{}"))
                        except Exception:
                            verdict["raw"] = str(pl.get("message"))[:200]
        except Exception:
            pass
        # A rollout can already reference its parent before the reviewer
        # has written anything useful. Keep partial diagnostics, too.
        if matched_parent and any(str(verdict.get(k) or "").strip()
                                  for k in ("outcome", "rationale", "risk_level", "raw")):
            out.append(verdict)
    return out


def _reverse_complete_lines(stream, chunk_size: int = 64 * 1024):
    """Read complete JSONL records newest first, without loading the history.

    Keep fragments as a list so a large tool-output line does not cause
    quadratic concatenation. The unterminated EOF fragment is never parsed.
    A fresh EOF snapshot per call also handles rewind/truncate/replacement.
    """
    stream.seek(0, os.SEEK_END)
    position = stream.tell()
    fragments: list[bytes] = []
    trailing = True
    while position:
        start = max(0, position - chunk_size)
        stream.seek(start)
        parts = stream.read(position - start).split(b"\n")
        position = start
        if len(parts) == 1:
            fragments.append(parts[0])
            continue
        if not trailing:
            yield parts[-1] + b"".join(reversed(fragments))
        trailing = False
        fragments = [parts[0]]
        yield from reversed(parts[1:-1])
    if not trailing:
        yield b"".join(reversed(fragments))


def current_context_tokens(info: dict[str, Any]) -> int:
    """Latest context size; thread-lifetime usage is NEVER a context size.

    Codex 0.162 compaction emits input/output=0 but last.total_tokens contains
    the compacted context estimate. Prefer that over the cumulative total.
    """
    last = info.get("last_token_usage") or {}
    return int(last.get("total_tokens") or
               (int(last.get("input_tokens") or 0) + int(last.get("output_tokens") or 0)))


def read_last_token_count(rollout: Path | None) -> dict[str, Any] | None:
    """The LAST ``token_count`` event_msg payload in a rollout: carries
    ``info.total_token_usage``, ``info.last_token_usage``,
    ``info.model_context_window`` (the EFFECTIVE window — 258,400 default,
    828,400 with the 1M config) and ``rate_limits`` (plan quota). Scans backward
    in chunks and returns at the first valid token_count; a long old thread
    must not stall exec supervision on every ten-second sample. None for a
    compressed rollout (unreadable until Codex restores it)."""
    record = read_last_token_count_record(rollout)
    return record["payload"] if record else None


def read_last_token_count_record(rollout: Path | None) -> dict[str, Any] | None:
    """``read_last_token_count``'s whole rollout line: its ``timestamp`` says
    when the payload was written (v0.31: the plan-usage figure's age)."""
    if rollout is None or is_compressed_rollout(rollout):
        return None
    try:
        with open(rollout, "rb") as f:
            for line in _reverse_complete_lines(f):
                if b'"token_count"' not in line:
                    continue
                try:
                    d = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                pl = d.get("payload") if isinstance(d, dict) else None
                if isinstance(pl, dict) and d.get("type") == "event_msg" and pl.get("type") == "token_count":
                    return d
    except OSError:
        pass
    return None


def live_context_tokens(info: dict[str, Any] | None) -> int | None:
    """Live context fill from a ``token_count`` payload's ``info``: the last
    model call's ``input_tokens`` — never ``total_token_usage``, which is the
    thread's cumulative usage across every call (tens of millions on a long
    thread). After a compaction Codex writes a token_count whose
    ``last_token_usage`` has ``input_tokens`` 0 and ``total_tokens`` set to
    its estimate of the new history (verified 2026-10-15: 0 / 27,527 while
    the cumulative total stayed 56,802,796); that estimate is the fill until
    the next model call. None when neither is reported."""
    last = (info or {}).get("last_token_usage") or {}
    inp = last.get("input_tokens")
    if isinstance(inp, int) and inp > 0:
        return inp
    est = last.get("total_tokens")
    if isinstance(est, int) and est > 0:
        return est
    return None


def _post_compaction_tokens(before: dict[str, Any] | None, after: dict[str, Any] | None) -> int | None:
    """Codex's own post-compaction estimate, when compaction wrote a NEW
    token_count with the ``input_tokens`` 0 marker (see
    ``live_context_tokens``); None otherwise — the last token_count may still
    be the pre-compaction one, whose figures describe the old context."""
    if not after or after == before:
        return None
    last = (after.get("info") or {}).get("last_token_usage") or {}
    if last.get("input_tokens"):
        return None
    return live_context_tokens(after.get("info"))


def _estimate_compacted_tokens(rollout: Path | None) -> int:
    """Rough size of the LAST ``compacted`` record's replacement history
    (chars / 4). 0 when there is none."""
    if rollout is None or is_compressed_rollout(rollout) or not rollout.exists():
        return 0
    last: dict[str, Any] | None = None
    try:
        with open(rollout, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"compacted"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("type") == "compacted":
                    last = d.get("payload") or {}
    except Exception:
        return 0
    if not last:
        return 0
    text = json.dumps(last.get("replacement_history") or last.get("message") or "", default=str)
    return max(0, len(text) // 4)


def _pre_compaction_token_count(rollout: Path | None, limit: int | None) -> dict[str, Any] | None:
    """The pre-compaction ``token_count`` payload for a compaction whose
    rollout was compressed beforehand (unreadable then): the last one within
    the first ``limit`` bytes — Codex restored the file byte-identical first,
    so that is what the plain file said, even if the compaction wrote no
    record. With ``limit`` None (the frame did not record its size): the last
    one before the LAST ``compacted`` record. None when there is none."""
    if rollout is None or is_compressed_rollout(rollout):
        return None
    last: dict[str, Any] | None = None
    before: dict[str, Any] | None = None
    pos = 0
    try:
        with open(rollout, "rb") as f:
            for raw in f:
                start, pos = pos, pos + len(raw)
                if limit is not None and start >= limit:
                    break
                is_tc = b'"token_count"' in raw
                if not is_tc and b'"compacted"' not in raw:
                    continue
                try:
                    d = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                pl = d.get("payload") if isinstance(d, dict) else None
                if not isinstance(pl, dict):
                    continue
                if d.get("type") == "compacted":
                    before = last
                elif is_tc and d.get("type") == "event_msg" and pl.get("type") == "token_count":
                    last = pl
    except OSError:
        return None
    return last if limit is not None else before


def plan_usage_text(rate_limits: dict[str, Any] | None) -> str | None:
    if not isinstance(rate_limits, dict):
        return None
    parts: list[str] = []
    for key, label in (("primary", ""), ("secondary", "secondary ")):
        win = rate_limits.get(key)
        if not isinstance(win, dict):
            continue
        used = win.get("used_percent")
        mins = win.get("window_minutes")
        resets = win.get("resets_at")
        if used is None:
            continue
        span = ""
        if isinstance(mins, (int, float)) and mins:
            days = mins / 1440
            span = (f"{int(days)}-day" if days >= 1 and float(days).is_integer()
                    else f"{int(mins/60)}h" if mins >= 60 else f"{int(mins)}min")
        when = ""
        if isinstance(resets, (int, float)) and resets:
            try:
                when = ", resets " + datetime.fromtimestamp(resets).astimezone().strftime("%Y-%m-%d %H:%M")
            except Exception:
                when = ""
        parts.append(f"{label}{used:.0f}% of the {span} limit used{when}")
    plan = rate_limits.get("plan_type")
    reached = rate_limits.get("rate_limit_reached_type")
    s = "; ".join(parts)
    if plan:
        s = f"{s} (plan {plan})" if s else f"plan {plan}"
    if reached:
        s = f"{s} — LIMIT REACHED ({reached})"
    return s or None


# ---------------------------------------------------------------------------
# Rollout transcript helpers (used by transcript.py + pair_rewind)
# ---------------------------------------------------------------------------

def is_codex_rollout(path: Path) -> bool:
    if is_compressed_rollout(path):
        return True  # by name; never parse its bytes as JSONL (see tail_turns)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            first = f.readline()
        return '"session_meta"' in first
    except Exception:
        return False


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    parts: list[str] = []
    if isinstance(content, list):
        for c in content:
            if isinstance(c, dict) and c.get("type") in ("input_text", "output_text", "text"):
                parts.append(str(c.get("text") or ""))
    return "\n".join(p for p in parts if p)


def has_history_base(path: Path | None) -> bool | None:
    """True for a delta over older history, None if metadata cannot be read."""
    if not path or is_compressed_rollout(path):
        return None
    try:
        with path.open("rb") as stream:
            meta = json.loads(stream.readline())
        return meta.get("type") == "session_meta" and meta["payload"].get("history_base") is not None
    except (OSError, ValueError, KeyError, AttributeError):
        return None


def _effective_rollout(lines):
    """Apply rollback records in order, retaining the physical cut indices.

    A task_started can precede its turn_context. A steer is another user
    message in the same turn and must disappear with that entire turn.
    """
    if not any('"thread_rolled_back"' in line for line in lines):
        return lines, range(len(lines))
    kept, starts = [], []
    awaiting_context = False
    for i, line in enumerate(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        kind = row.get("type")
        payload = row.get("payload") or {}
        event = payload.get("type") if kind == "event_msg" and isinstance(payload, dict) else None
        if event == "thread_rolled_back":
            n = payload.get("num_turns")
            if type(n) is int and n > 0 and starts:
                cut = max(0, len(starts) - n)
                del kept[starts[cut]:]
                del starts[cut:]
            awaiting_context = False
            continue
        if event == "task_started":
            starts.append(len(kept))
            awaiting_context = True
        elif kind == "turn_context":
            if not awaiting_context:
                starts.append(len(kept))
            awaiting_context = False
        elif event in ("task_complete", "turn_aborted"):
            awaiting_context = False
        kept.append(i)
    return [lines[i] for i in kept], kept


def tail_turns_codex(path: Path, last_n: int = 10) -> list[dict[str, Any]]:
    """Last N user/assistant turns from a Codex rollout JSONL, in the same
    shape ``transcript.tail_turns`` returns for Claude sessions. [] for a
    compressed rollout (callers show ``COMPRESSED_NOTE``)."""
    turns: list[dict[str, Any]] = []
    pending_tools: list[dict[str, Any]] = []
    if is_compressed_rollout(path):
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return []
    lines, _ = _effective_rollout(lines)
    for line in lines:
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("type") != "response_item":
            continue
        pl = d.get("payload") or {}
        t = pl.get("type")
        if t == "message":
            role = pl.get("role")
            if role not in ("user", "assistant"):
                continue
            text = _content_text(pl.get("content"))
            # Environment/context injections arrive as user messages wrapped in
            # <environment_context>/<permissions instructions> — skip those.
            if role == "user" and text.lstrip().startswith("<"):
                continue
            if not text:
                continue
            entry: dict[str, Any] = {"role": role, "content": text, "timestamp": d.get("timestamp")}
            if role == "assistant" and pending_tools:
                entry["tool_uses"] = pending_tools
                pending_tools = []
            turns.append(entry)
        elif t in ("custom_tool_call", "function_call", "local_shell_call"):
            pending_tools.append({
                "name": pl.get("name") or t,
                "input": pl.get("input") or pl.get("arguments"),
                "id": pl.get("call_id") or pl.get("id"),
            })
    return turns[-last_n:] if last_n > 0 else turns


def list_turn_points_codex(path: Path) -> list[dict[str, Any]]:
    """Rewind points for a Codex rollout: one per ``turn_context`` line (each
    turn starts with one, followed by the user message). Truncating the file
    just before a ``turn_context`` line drops that turn and everything after —
    verified 2026-09-07: ``exec resume`` reads the rollout JSONL (a truncated
    thread forgot the dropped turn; sqlite still held it, harmlessly). [] for
    a compressed rollout — pair_rewind restores it first."""
    if is_compressed_rollout(path):
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return []
    lines, physical = _effective_rollout(lines)
    points: list[dict[str, Any]] = []
    tc_idx: list[int] = []
    for i, line in enumerate(lines):
        if '"turn_context"' not in line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("type") == "turn_context":
            tc_idx.append(i)
    for n, idx in enumerate(tc_idx):
        end = tc_idx[n + 1] if n + 1 < len(tc_idx) else len(lines)
        preview = ""
        asst = 0
        tools = 0
        files: list[str] = []
        ts = None
        for line in lines[idx:end]:
            try:
                d = json.loads(line)
            except Exception:
                continue
            pl = d.get("payload") or {}
            if d.get("type") == "turn_context" and ts is None:
                ts = d.get("timestamp")
            if d.get("type") == "response_item":
                t = pl.get("type")
                if t == "message" and pl.get("role") == "user" and not preview:
                    txt = _content_text(pl.get("content")).strip()
                    if txt and not txt.startswith("<"):
                        preview = txt.replace("\n", " ")[:100]
                elif t == "message" and pl.get("role") == "assistant":
                    asst += 1
                elif t in ("custom_tool_call", "function_call", "local_shell_call"):
                    tools += 1
                    inp = str(pl.get("input") or pl.get("arguments") or "")
                    if "apply_patch" in inp:
                        for mm in re.finditer(r"\*\*\* (?:Add|Update|Delete) File: ([^\n\\]+)", inp):
                            fp = mm.group(1).strip()
                            if fp not in files:
                                files.append(fp)
        points.append({
            "point": n + 1, "raw_line_index": physical[idx], "timestamp": ts, "preview": preview,
            "after_assistant_turns": asst, "after_tool_calls": tools, "after_files": files,
        })
    return points


def _history_db_path() -> Path | None:
    cands = sorted(codex_home().glob("thread_history_*.sqlite"))
    return cands[-1] if cands else None


def resync_history_after_truncate(thread_id: str, cut_ordinal: int, path: Path) -> str:
    """Bring Codex's sqlite history PROJECTION back in step with a truncated
    rollout. Codex keeps ``thread_history_projection_state(next_rollout_ordinal,
    next_rollout_byte_offset)`` + projected ``thread_turns`` / ``thread_items``
    rows; ``exec resume`` reads the rollout and simply appends, but ``exec
    fork`` (and the Desktop history view) go through the projection, which
    hard-errors once the rollout's ordinals no longer match ("expected ordinal
    23, got 22"). Verified 2026-09-07: deleting the projected rows at/after
    the cut and re-pointing the projection to (cut, new file size) makes fork
    work again and the projector re-projects the resumed turns itself.
    Best-effort: returns a one-line outcome, never raises."""
    db = _history_db_path()
    if db is None:
        return "no codex history sqlite found — projection left as is (fork may fail until Codex rebuilds it)"
    try:
        offset = path.stat().st_size
        con = sqlite3.connect(str(db), timeout=10)
        try:
            with con:
                for table in ("thread_items", "thread_turns", "thread_realtime_items"):
                    exists = con.execute("select 1 from sqlite_master where type='table' and name=?", (table,)).fetchone()
                    if not exists and table == "thread_realtime_items":
                        continue  # optional on older Codex builds
                    # Any incompatible required table/column must roll back
                    # all deletes, without advancing the projection cursor.
                    con.execute(f"delete from {table} where thread_id=? and rollout_ordinal>=?",
                                (thread_id, cut_ordinal))
                n = con.execute(
                    "update thread_history_projection_state set next_rollout_ordinal=?, "
                    "next_rollout_byte_offset=? where thread_id=?",
                    (cut_ordinal, offset, thread_id),
                ).rowcount
        finally:
            con.close()
        if n:
            return f"codex history projection re-synced to ordinal {cut_ordinal} (fork keeps working)"
        return "no projection row for this thread (nothing to re-sync)"
    except Exception as e:  # noqa: BLE001
        return f"codex history projection re-sync failed ({e}); pair_fork may fail on this thread until Codex rebuilds it"


def truncate_rollout_before_line(path: Path, raw_line_index: int,
                                 thread_id: str | None = None) -> tuple[int, str | None]:
    """Keep lines [0, raw_line_index); drop the rest (atomic via tmp +
    replace), then re-sync Codex's sqlite projection when ``thread_id`` is
    given. Returns ``(lines_dropped, resync_note)``."""
    if is_compressed_rollout(path):
        raise CLIError(f"cannot truncate a compressed rollout ({path.name}); restore it first")
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    kept = lines[:raw_line_index]
    dropped = len(lines) - len(kept)
    cut_ordinal = raw_line_index
    try:
        cut_ordinal = int(json.loads(lines[raw_line_index]).get("ordinal", raw_line_index))
    except Exception:
        pass
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(("\n".join(kept) + "\n") if kept else "", encoding="utf-8")
    os.replace(tmp, path)
    note = resync_history_after_truncate(thread_id, cut_ordinal, path) if thread_id else None
    return dropped, note


# ---------------------------------------------------------------------------
# The adapter
# ---------------------------------------------------------------------------

def _fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}k"
    return str(n)


HANDOFF_CODEX_OVERHEAD_TOKENS = 13_000


def delete_thread(thread_id: str) -> None:
    """Delete an imported thread; callers must report failures as orphaned IDs."""
    args = [codex_executable(), "delete", "--force", thread_id]
    try:
        result = run_codex(args, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CLIError(f"could not delete Codex thread {thread_id}: {exc}") from exc
    if result.returncode:
        raise CLIError(f"could not delete Codex thread {thread_id}",
                       stderr=result.stderr or result.stdout, exit_code=result.returncode)


def import_claude_session(path: Path, *, cwd: str, title: str,
                         timeout_seconds: int = 60) -> dict[str, str]:
    """Import exactly one Claude session without inference or config migration."""
    with AppServerClient([codex_executable(), "app-server"] + config_readd_args(),
                         cwd=cwd, timeout_seconds=timeout_seconds, kill=_tree_kill) as client:
        client.initialize()
        result = client.request("externalAgentConfig/import", {
            "migrationItems": [{
                "itemType": "SESSIONS", "description": f"Import Claude pair as {title}",
                "cwd": cwd, "details": {"sessions": [{
                    "cwd": cwd, "path": str(path), "title": title,
                }]},
            }],
        })
        import_id = result.get("importId") if isinstance(result, dict) else None
        if not isinstance(import_id, str) or not import_id:
            client.fail("Codex session import returned no importId")
        while time.monotonic() < client.deadline:
            for message in client.messages():
                if message.get("method") != "externalAgentConfig/import/completed":
                    continue
                params = message.get("params") or {}
                if params.get("importId") != import_id:
                    continue
                targets: list[str] = []
                failures: list = []
                for item in params.get("itemTypeResults") or []:
                    if item.get("itemType") != "SESSIONS":
                        continue
                    failures.extend(item.get("failures") or [])
                    targets.extend(success["target"] for success in item.get("successes") or []
                                   if isinstance(success.get("target"), str) and success["target"])
                if len(targets) != 1 or failures:
                    cleanup: list[str] = []
                    for thread_id in set(targets):
                        try:
                            delete_thread(thread_id)
                        except Exception as exc:
                            cleanup.append(f"orphaned thread {thread_id}: {exc}")
                    client.fail(f"Codex import {import_id} failed: expected one session target; "
                                f"got {len(targets)}, failures={len(failures)}. "
                                + "; ".join(cleanup))
                return {"thread_id": targets[0], "import_id": import_id,
                        "imported_at": datetime.utcnow().isoformat() + "Z"}
            if client.proc.poll() is not None:
                break
            time.sleep(0.2)
        client.fail(f"Codex import {import_id} ended without a completion notification; "
                    "no pair registered. An imported thread may need cleanup if the import completed late.")


def measure_imported_history(thread_id: str, briefing: str) -> int:
    """Estimate imported visible history plus Codex overhead and the first turn."""
    path = rollout_path_for(thread_id)
    if path is None:
        raise CLIError(f"cannot measure imported Codex thread {thread_id}: rollout missing")
    chars = 0
    seeded = 0
    with path.open(encoding="utf-8") as rollout:
        for raw in rollout:
            if not raw.strip():
                continue
            # Fail closed on a partial/corrupt rollout instead of undercounting it.
            event = json.loads(raw)
            payload = event.get("payload") or {}
            if event.get("type") == "event_msg" and payload.get("type") == "token_count":
                # Ignore empty quota-only ticks; retain the last nonzero seed.
                info = payload.get("info") or {}
                for key in ("last_token_usage", "total_token_usage"):
                    usage = info.get(key) or {}
                    count = int(usage.get("total_tokens") or 0)
                    if not count:
                        count = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
                    if count > 0:
                        seeded = count
                        break
            if event.get("type") != "response_item":
                continue
            kind = payload.get("type")
            if kind == "message":
                chars += len(_content_text(payload.get("content")))
            elif kind in ("function_call", "function_call_output", "custom_tool_call",
                          "custom_tool_call_output", "local_shell_call", "tool_call", "tool_result"):
                chars += len(json.dumps(payload, ensure_ascii=False))
    history = seeded if seeded > 0 else (chars + 3) // 4
    return history + HANDOFF_CODEX_OVERHEAD_TOKENS + (len(briefing) + 3) // 4


@dataclass(frozen=True)
class HandoffSize:
    tokens: int
    default_window: int
    max_window: int
    context_window: str

    @property
    def chosen_window(self) -> int:
        return self.max_window if self.context_window == "1m" else self.default_window

    @property
    def refused(self) -> bool:
        return self.tokens * 10 >= self.chosen_window * 7

    @property
    def warning(self) -> bool:
        return self.tokens * 2 >= self.chosen_window

    @property
    def fits_1m(self) -> bool:
        return self.tokens * 10 < self.max_window * 7

    def render(self) -> str:
        used_pct = 100 * self.tokens / self.chosen_window
        return (
            f"≈{self.tokens:,} tokens: {100 * self.tokens / self.default_window:.0f}% of the default "
            f"window (≈{self.default_window / 1000:.0f}k), "
            f"{100 * self.tokens / self.max_window:.0f}% with context_window='1m' "
            f"(≈{self.max_window / 1000:.0f}k). Chosen: {self.context_window}; "
            f"~{max(0.0, 90 - used_pct):.0f}% remains before Codex auto-compacts "
            "(~90% of the window). Includes estimated Codex overhead and the full first message."
        )


class CodexAdapter(PairAdapter):
    backend_name = "codex"
    label = "Codex"
    # codex exec: one process per turn (no steer or soft stop), detached
    # turns survive their server (async_tasks recovery), no slash commands.
    capabilities = BackendCapabilities(
        fork=True, rewind=True, handoff_target=True, connectors=True,
        native_context=True, shutdown_survival=True)

    @classmethod
    def prepare_exclusive_writer(cls, spec: PairSpec, should_stop=None, timeout=None) -> None:
        # An app-server runtime in another MCP process may hold the thread.
        from claude_squared.codex_appserver import prepare_external_writer
        prepare_external_writer(spec, should_stop, timeout)

    # ---- public surface ------------------------------------------------

    def create(self, spec: PairSpec, initial_message: str | None = None) -> CreateResult:
        """Eager create: one tiny probe turn materializes the thread (row +
        rollout) and returns its thread id — Codex names the thread itself at
        ``thread.started``, so the caller MUST take ``session_id`` from the
        result (never a pre-generated id)."""
        prompt = initial_message or PROBE_PROMPT
        sys_text = instructions_text(spec)
        args = self._exec_args(spec, model=None, effort=None, permission_mode=None)
        # v0.19: the instructions are a developer message (``-c
        # developer_instructions``), re-sent on every later exec (see
        # PairSpec.codex_instructions). Over the argv budget (R9) they fall
        # back to the thread's first user message — never truncated.
        mode = "developer"
        notes: list[str] = []
        if sys_text:
            extra = ["-c", f"developer_instructions={_toml_literal(sys_text)}"]
            if not _text_argv_ok(args[0]):
                mode = "wrapper"
                notes.append(f"the Codex binary is a script ({os.path.basename(args[0])}), which runs through "
                             f"cmd.exe, so the instructions were delivered as the thread's first message "
                             f"instead of on its command line (point CLAUDE_PAIR_CODEX_PATH at codex.exe to "
                             f"get developer instructions)")
            elif _argv_chars(args + extra + ["-"]) <= ARGV_BUDGET:
                args += extra
            else:
                mode = "wrapper"
                notes.append(f"the pair's instructions ({len(sys_text):,} chars) are too long for the Codex "
                             f"command line, so they were delivered as the thread's first message instead "
                             f"(a compaction may summarise them away; shorten the profile or "
                             f"system_prompt_append to get developer instructions)")
            if mode == "wrapper":
                prompt = (
                    "<operating instructions for this thread — follow them in every turn>\n"
                    f"{sys_text}\n</operating instructions>\n\n{prompt}"
                )
        # Prompt over stdin ("-"): a long briefing as an argv element would
        # exceed Windows' ~32K command-line limit (Astra catch). Verified:
        # ``exec … -`` reads the prompt from stdin and proceeds on EOF.
        args.append("-")
        events, stderr, code, _dur = self._run(args, spec, timeout_seconds=300,
                                               task_label="create", log=False,
                                               stdin_text=prompt)
        tid = next((e.get("thread_id") for e in events if e.get("type") == "thread.started"), None)
        failed = next((e for e in events if e.get("type") == "turn.failed"), None)
        if not tid:
            raise CLIError("codex exec produced no thread.started event",
                           stderr=stderr or "\n".join(json.dumps(e)[:200] for e in events[-3:]),
                           exit_code=code)
        if failed or code != 0:
            msg = str((failed or {}).get("error", {}).get("message") if failed else "") or stderr
            if _MODEL_UNSUPPORTED_RE.search(msg or ""):
                raise CLIError(
                    f"the Codex model '{self._model_for(spec)}' is not available on this "
                    f"plan/account ({msg.strip()[:200]}). Pick a listed model (see "
                    f"pair_settings_get) — e.g. 'sol', 'terra' or 'luna'.",
                    stderr=stderr, exit_code=code,
                )
            raise CLIError(f"codex create turn failed: {msg.strip()[:300]}",
                           stderr=stderr, exit_code=code)
        reply = ""
        for e in events:
            if e.get("type") == "item.completed" and (e.get("item") or {}).get("type") == "agent_message":
                reply = str(e["item"].get("text") or "")
        new_spec = spec.model_copy(update={"session_id": tid})
        tp = self.transcript_path(new_spec)
        return CreateResult(name=spec.name, session_id=tid,
                            transcript_path=str(tp) if tp else None,
                            initial_response=reply or None,
                            notes=connectors.codex_startup_notes(spec.mcp_whitelist, spec.cwd, stderr, events)
                            + notes,
                            instructions=instructions_record(mode, sys_text))

    def send(self, spec: PairSpec, message: str, *, model: str | None = None,
             effort: str | None = None, permission_mode: str | None = None,
             timeout_seconds: int | None = 300,
             on_event: Callable[[dict], None] | None = None,
             should_stop: Callable[[], bool] | None = None,
             task_id: str | None = None) -> SendResult:
        turn = _new_codex_activity(spec, task_id)
        try:
            if not self.session_exists(spec):
                raise SessionMissing(spec.name, spec.session_id, backend="codex",
                                     where=str(codex_home() / "sessions"))
            plans: list[SandboxPlan] = []
            args = self._exec_args(spec, model=model, effort=effort, permission_mode=permission_mode,
                                   plan_out=plans)
            notes: list[str] = []
            if (spec.codex_instructions or {}).get("mode") == "developer":
                # Re-sent on EVERY exec: Codex ignores it on resume (the
                # thread's initial context already exists) but rebuilds the
                # initial context from it at an auto-compaction — without it
                # the instructions vanish there (verified 2026-10-25, A/B).
                text = instructions_text(spec)
                if text:
                    extra = ["-c", f"developer_instructions={_toml_literal(text)}"]
                    if not _text_argv_ok(args[0]):
                        notes.append(f"the Codex binary is a script ({os.path.basename(args[0])}) that runs "
                                     f"through cmd.exe, so the instructions were not re-sent on its command "
                                     f"line; Codex drops them at the next compaction — point "
                                     f"CLAUDE_PAIR_CODEX_PATH at codex.exe")
                    elif _argv_chars(args + extra + ["resume", spec.session_id, "-"]) <= ARGV_BUDGET:
                        args += extra
                    else:
                        notes.append(f"the pair's instructions ({len(text):,} chars) no longer fit the Codex "
                                     f"command line and were not re-sent; Codex drops them at the next "
                                     f"compaction — shorten the profile or system_prompt_append")
            args += ["resume", spec.session_id, "-"]
            # A compressed rollout's offset is its recorded plain size: Codex
            # restores it byte-identical before appending this turn.
            pre_rollout = self.transcript_path(spec)
            rollout_offset = rollout_size(pre_rollout)
            stamp_filter = rollout_offset is None or is_compressed_rollout(pre_rollout)
            run_spec = spec.model_copy(update={
                "model": self._model_for(spec, model),
                "effort": effort if effort is not None else spec.effort,
                "permission_mode": normalize_permission(permission_mode or spec.permission_mode),
            })
            turn.spec = run_spec
            turn.limit = _configured_compact_limit(args)
            started = time.time()
            events, stderr, code, dur_ms = self._run(
                args, run_spec, timeout_seconds=timeout_seconds, task_label="send", log=True,
                on_event=on_event, should_stop=should_stop, task_id=task_id,
                stdin_text=message, activity_turn=turn,
            )
            result = self._build_send_result(
                spec, events, stderr, code, dur_ms, started,
                model_used=run_spec.model, permission_level=run_spec.permission_mode,
            )
            result.notes.extend(notes)
            plan = plans[-1] if plans else None
            if plan is not None:
                result.notes.extend(plan.spawn_notes)
            if plan is not None and plan.mode == "profile":
                # R1 belt: check what Codex RECORDED for this turn. Only this
                # exec's turn_context lines count (an early failure leaves
                # none, and an older turn's record proves nothing). Resolved
                # again: a compressed rollout is plain by now; its offset is
                # backed by the turn-start stamp in case a restore ever
                # stops being byte-identical (temper, 2026-10-25).
                recorded = _turn_contexts_since(self.transcript_path(spec), rollout_offset,
                                                not_before=started - 2 if stamp_filter else None)[-1:]
                for tc in recorded:
                    breach, warning = profile_breach(tc, plan)
                    if breach:
                        if plan.exe_key:
                            mark_profile_unsupported(plan.exe_key, breach)
                        result.notes.append(
                            f"⚠ SANDBOX: {breach}. claude-squared stops using permission profiles for this "
                            f"Codex build — every Codex pair now runs the plain sandbox flags (read-only: no "
                            f"scratch folder; no credential read-denial). Check what this turn did (pair_log). "
                            f"If this was a false alarm, delete {_unsupported_path()} (a Codex update starts "
                            f"fresh anyway: the mark is per binary).")
                    if warning:
                        result.notes.append(f"⚠ SANDBOX: {warning}")
                if not recorded and any(e.get("type") == "turn.completed" for e in events):
                    result.notes.append("⚠ SANDBOX: Codex recorded no permission profile for this turn, so its "
                                        "sandbox could not be verified")
                    self._log_line(spec, "=== SANDBOX UNVERIFIED: no turn_context recorded for this turn ===")
            completed = any(e.get("type") == "turn.completed" for e in events)
            failed = any(e.get("type") == "turn.failed" for e in events)
            turn.status = "failed" if failed or (code not in (0, None) and not completed) else "done"
            from claude_squared import async_tasks
            if task_id and async_tasks.was_stopped(task_id):
                turn.status = "stopped"
            turn.preview = result.response
            return result
        except CommandTimeout:
            turn.status = "timeout"
            raise
        except TaskStopped:
            turn.status = "stopped"
            raise
        except BaseException:
            from claude_squared import async_tasks
            if task_id and async_tasks.was_stopped(task_id):
                turn.status = "stopped"
            raise
        finally:
            turn.close()

    def fork(self, spec: PairSpec, sentinel: str | None = None, timeout_seconds: int = 300) -> str:
        """Native ``exec fork <thread-id>`` — no prompt needed (verified: a
        promptless fork with stdin closed creates the new thread, 0 tokens,
        no turn). Returns the new thread id; the source is untouched."""
        args = self._exec_args(spec, model=None, effort=None, permission_mode=None)
        args += ["fork", spec.session_id]
        events, stderr, code, _ = self._run(args, spec, timeout_seconds=timeout_seconds,
                                            task_label="fork", log=False)
        tid = next((e.get("thread_id") for e in events if e.get("type") == "thread.started"), None)
        if not tid or tid == spec.session_id:
            raise CLIError(f"codex exec fork did not produce a new thread id (got {tid!r})",
                           stderr=stderr, exit_code=code)
        return tid

    def compact(self, spec: PairSpec, steering_prompt: str | None = None,
                timeout_seconds: int = 600,
                should_stop: Callable[[], bool] | None = None) -> CompactResult:
        """Manual compaction through ``codex app-server`` (stdio JSON-RPC).

        ``codex exec`` has no compaction command (a literal ``/compact`` prompt
        is just text the model answers "Compacted." to — verified), but the
        app-server protocol has ``thread/compact/start``: initialize →
        ``thread/resume`` (with a per-thread ``config`` that blanks
        ``mcp_servers`` so this MCP isn't started recursively; the Desktop's
        plugin servers still start, ~10 s) → ``thread/compact/start`` → wait
        for the ``contextCompaction`` item + ``turn/completed``. The rollout
        gains a ``compacted`` line; a later ``exec resume`` continues from the
        summary (verified 0.153.4: the thread still knew its code word).
        Codex compaction takes no steering text — ``steering_prompt`` is
        ignored with a note.
        """
        if not self.session_exists(spec):
            raise SessionMissing(spec.name, spec.session_id, backend="codex",
                                 where=str(codex_home() / "sessions"))
        rollout = self.transcript_path(spec)
        was_compressed = is_compressed_rollout(rollout)
        restored_size = rollout_size(rollout) if was_compressed else None
        tc0 = read_last_token_count(rollout) or {}
        t0 = time.monotonic()
        outcome = self._appserver_compact(spec, timeout_seconds=timeout_seconds, should_stop=should_stop)
        dur_ms = int((time.monotonic() - t0) * 1000)
        # Resolved again: the app-server restores a compressed rollout to its
        # plain path first (verified 2026-10-25); the pre-compaction figures
        # then come from the restored prefix.
        rollout = self.transcript_path(spec)
        if was_compressed:
            tc0 = _pre_compaction_token_count(rollout, restored_size) or {}
        pre = live_context_tokens(tc0.get("info")) or 0
        tc1 = read_last_token_count(rollout) or {}
        # Never total_token_usage: it is cumulative thread usage, not the
        # context (2026-10-15: reported 318,367 -> 56,802,796 and tripped the
        # context alert). Codex's post-compaction token_count carries its own
        # estimate of the new history in last_token_usage.total_tokens.
        post = _post_compaction_tokens(tc0, tc1) or 0
        notes: list[str] = []
        if post:
            notes.append("post-compaction size is Codex's estimate of the compacted history; "
                         "the next reply's footer shows the real context fill")
        else:
            # Older Codex wrote all zeros here (verified on a 164k thread);
            # estimate from the compaction record's replacement history
            # instead — the next reply's footer shows the real fill.
            est = _estimate_compacted_tokens(rollout)
            if est:
                post = est
                notes.append("post-compaction size is an estimate from the summary (~chars/4); "
                             "the next reply's footer shows the real context fill")
        if steering_prompt:
            notes.append("steering_prompt ignored: Codex compaction takes no steering text")
        if outcome:
            notes.append(outcome)
        note = "; ".join(notes) if notes else None
        try:
            log_dir = logs_dir() / spec.name
            log_dir.mkdir(parents=True, exist_ok=True)
            append_main_log(log_dir / "main.log",
                            f"[{datetime.now().strftime('%H:%M:%S')}] === COMPACTED {pre:,} -> {post:,} "
                            f"tokens (manual, codex app-server) ===")
        except Exception:
            pass
        return CompactResult(name=spec.name, session_id=spec.session_id, pre_tokens=pre,
                             post_tokens=post, duration_ms=dur_ms, trigger="manual (app-server)",
                             summary_preview=note)

    def _thread_resume_params(self, spec: PairSpec) -> dict[str, Any]:
        """app-server ``thread/resume`` params: a per-thread ``config`` that
        blanks ``mcp_servers`` (this MCP must not start recursively) and drops
        ``developer_instructions`` (compaction passes them as
        ``developerInstructions``), read-only sandbox, no turns echoed back."""
        cfg: dict[str, Any] = {"mcp_servers": {}}
        if spec.effort:
            cfg["model_reasoning_effort"] = spec.effort
        for k, v in (spec.backend_options or {}).get("config", {}).items():
            cfg[k] = v
        cfg.pop("developer_instructions", None)
        return {
            "threadId": spec.session_id, "cwd": spec.cwd or os.getcwd(),
            "model": self._model_for(spec), "sandbox": "read-only",
            "config": cfg, "excludeTurns": True,
        }

    def restore_rollout(self, spec: PairSpec, timeout_seconds: int = 120) -> str:
        """Have Codex restore a rollout the Codex app compressed (see
        ``COMPRESSED_NOTE``) without a model call: app-server ``thread/resume``
        alone. Verified 2026-10-25 on 0.164: the plain .jsonl is back in ~1 s,
        byte-identical, and Codex appends one ``thread_settings_applied``
        record (the same one compaction's resume writes). Returns a one-line
        note; raises CLIError unless the plain file is back AND the .zst is
        gone (a half-finished restore must not be truncated by a rewind)."""
        client = AppServerClient(
            [codex_executable(), "app-server"] + config_readd_args(),
            cwd=spec.cwd or None, timeout_seconds=timeout_seconds, kill=_tree_kill,
        )
        try:
            with client:
                with _INFLIGHT_LOCK:
                    _INFLIGHT[spec.name] = {
                        "proc": client.proc, "task_id": None, "started_at": datetime.utcnow(),
                        "last_activity": datetime.utcnow(), "label": "restore",
                    }
                client.initialize()
                client.request("thread/resume", self._thread_resume_params(spec))
                # The reply can precede the rename; give it a few seconds.
                deadline = time.monotonic() + _RESTORE_WAIT_SECONDS
                while not self._rollout_plain(spec) and time.monotonic() < deadline:
                    time.sleep(0.2)
        finally:
            with _INFLIGHT_LOCK:
                if _INFLIGHT.get(spec.name, {}).get("proc") is client.proc:
                    _INFLIGHT.pop(spec.name, None)
        if not self._rollout_plain(spec):
            p = self.transcript_path(spec)
            state = ("the plain rollout is back but the .zst is still there"
                     if p is not None and p.exists() and not is_compressed_rollout(p) else "no plain rollout")
            raise CLIError(f"codex app-server thread/resume did not finish restoring the compressed rollout of "
                           f"'{spec.name}' (thread {spec.session_id}: {state}); a pair_send restores it too")
        self._log_line(spec, "=== ROLLOUT RESTORED from the Codex app's .zst (app-server thread/resume) ===")
        return ("the Codex app had compressed this idle thread; restored it with codex app-server "
                "thread/resume (no model call; Codex appended one thread_settings_applied record)")

    def _rollout_plain(self, spec: PairSpec) -> bool:
        """Restored: the plain rollout exists and its .zst is gone (only the
        end state was observed, not the order of Codex's write and delete)."""
        p = self.transcript_path(spec)
        return (p is not None and not is_compressed_rollout(p) and p.exists()
                and not compressed_sibling(p).exists())

    def _appserver_compact(self, spec: PairSpec, *, timeout_seconds: int,
                           should_stop: Callable[[], bool] | None = None) -> str | None:
        """Drive compaction through the shared stdio JSON-RPC client."""
        client = AppServerClient(
            [codex_executable(), "app-server"] + config_readd_args(),
            cwd=spec.cwd or None, timeout_seconds=timeout_seconds, kill=_tree_kill,
            should_stop=should_stop,
            stop_message="compaction stopped by pair_stop (codex app-server tree-killed; "
                         "the thread is unchanged unless the compaction record was already written)",
        )
        try:
            with client:
                with _INFLIGHT_LOCK:
                    _INFLIGHT[spec.name] = {
                        "proc": client.proc, "task_id": None, "started_at": datetime.utcnow(),
                        "last_activity": datetime.utcnow(), "label": "compact",
                    }
                client.initialize()
                params = self._thread_resume_params(spec)
                # v0.19: compaction rebuilds the thread's initial context from
                # THIS session's settings — without the instructions here they
                # were gone afterwards (verified 2026-10-25: "NONE" after
                # compacting; with ``developerInstructions`` the code word
                # survived). JSON-RPC over stdin: no argv budget.
                if (spec.codex_instructions or {}).get("mode") == "developer":
                    text = instructions_text(spec)
                    if text:
                        params["developerInstructions"] = text
                client.request("thread/resume", params)
                client.request("thread/compact/start", {"threadId": spec.session_id})
                # Keep the existing compaction notification/status interpretation.
                saw_item = False
                turn_status: str | None = None
                turn_error: str | None = None
                while time.monotonic() < client.deadline and client.proc.poll() is None:
                    client.check_stop()
                    for message in client.messages():
                        method = message.get("method")
                        params = message.get("params") or {}
                        if params.get("threadId") not in (None, spec.session_id):
                            continue
                        if method == "item/completed" and (params.get("item") or {}).get("type") == "contextCompaction":
                            saw_item = True
                        elif method == "thread/compacted":
                            saw_item = True
                        elif method == "turn/completed":
                            turn = params.get("turn") or {}
                            turn_status = str(turn.get("status") or "completed")
                            if turn.get("error"):
                                turn_error = error_kind(turn["error"]) or "Codex turn failed"
                        elif method == "error":
                            turn_error = error_kind(params.get("error")) or "Codex compaction error"
                            turn_status = "failed"
                    if turn_status is not None:
                        break
                    time.sleep(0.3)
                if turn_status is None:
                    _tree_kill(client.proc)
                    raise CommandTimeout(spec.name, int(timeout_seconds))
                if turn_error or (turn_status not in ("completed",) and not saw_item):
                    client.fail(f"codex compaction did not complete (status {turn_status}): "
                                f"{turn_error or 'no contextCompaction item observed'}")
                return None if saw_item else f"turn completed with status {turn_status} but no contextCompaction item was observed"
        finally:
            with _INFLIGHT_LOCK:
                if _INFLIGHT.get(spec.name, {}).get("proc") is client.proc:
                    _INFLIGHT.pop(spec.name, None)

    def context(self, spec: PairSpec, timeout_seconds: int = 60) -> ContextReport:
        """Zero-inference: the rollout's last ``token_count`` event."""
        path = self.transcript_path(spec)
        if is_compressed_rollout(path):
            raise CLIError(f"pair '{spec.name}': {COMPRESSED_NOTE}")
        tc = read_last_token_count(path)
        if not tc:
            raise CLIError(f"no token_count recorded yet for pair '{spec.name}' (send a message first)")
        info = tc.get("info") or {}
        last = info.get("last_token_usage") or {}
        total = info.get("total_token_usage") or {}
        window = int(info.get("model_context_window") or 0)
        used = int(last.get("input_tokens") or 0) + int(last.get("output_tokens") or 0)
        compacted = not last.get("input_tokens") and bool(live_context_tokens(info))
        if compacted:
            used = live_context_tokens(info) or 0
        pct = (used / window * 100) if window else 0.0
        cw = context_windows(spec.model)
        md = [
            f"**Model:** {spec.model}",
            f"**Tokens:** {_fmt_tokens(used)} / {_fmt_tokens(window)} ({pct:.0f}%)"
            + (" — Codex's estimate after compaction; the next reply reports the real fill" if compacted else ""),
            f"- last call: input {last.get('input_tokens', 0):,} (cached {last.get('cached_input_tokens', 0):,}), "
            f"output {last.get('output_tokens', 0):,} (reasoning {last.get('reasoning_output_tokens', 0):,})",
            f"- thread total: input {total.get('input_tokens', 0):,}, output {total.get('output_tokens', 0):,}, "
            f"all {total.get('total_tokens', 0):,}",
            f"- context_window setting: {spec.context_window}"
            + (f" (this model: {cw[0]:,} usable by default, {cw[1]:,} with '1m')" if cw else ""),
        ]
        pu = plan_usage_text(tc.get("rate_limits"))
        if pu:
            md.append(f"- plan usage: {pu}")
        md.append("(zero inference — read from the thread's rollout; Codex has no /context command)")
        return ContextReport(name=spec.name, session_id=spec.session_id, model=spec.model,
                             tokens_used=used, tokens_max=window, percent=pct,
                             raw_markdown="\n".join(md))

    def invoke_skill(self, spec: PairSpec, skill_name: str, args: str | None = None,
                     timeout_seconds: int = 300) -> SendResult:
        raise CLIError(
            f"pair_invoke is not available for Codex pairs ('{spec.name}'): codex exec has "
            f"no slash-command channel. Ask for the behaviour in plain language via "
            f"pair_send instead (Codex loads skills from <workspace>/.codex/skills and "
            f"<workspace>/.agents/skills by name; ~/.codex/skills does not load for pairs)."
        )

    def transcript_path(self, spec: PairSpec) -> Path | None:
        if not spec.session_id:
            return None
        return rollout_path_for(spec.session_id)

    def session_exists(self, spec: PairSpec) -> bool:
        p = self.transcript_path(spec)
        return p is not None and p.exists()

    # ---- arg building --------------------------------------------------

    @staticmethod
    def _model_for(spec: PairSpec, override: str | None = None) -> str:
        slug, _note = resolve_codex_model(override or spec.model)
        return slug

    def _resolve_system_prompt(self, spec: PairSpec) -> str | None:
        from claude_squared.registry import profiles_dir
        parts = []
        if spec.profile_name:
            pp = profiles_dir() / f"{spec.profile_name}.md"
            if pp.exists():
                parts.append(pp.read_text(encoding="utf-8").strip())
        if spec.system_prompt_append:
            parts.append(spec.system_prompt_append.strip())
        return "\n\n".join(parts) if parts else None

    @staticmethod
    def validate_backend_options(level: str, backend_options: dict[str, Any] | None, *,
                                 spawn: bool = False) -> None:
        """Reject combinations the CLI itself refuses. Verified 0.153.4:
        ``--sandbox`` "cannot be used with ``--approve-for-me``" — the
        approve-for-me flag IMPLIES the workspace-write sandbox (help text +
        the recorded sandbox_policy of every auto-level probe thread), so an
        explicit ``backend_options.sandbox`` at the ``auto`` level has no
        legal spelling. Raises ``ValueError`` with the remedy.

        v0.19 (create/update only — ``spawn=True`` skips these, so a value
        stored before them, or a per-send override, never bricks a turn):
        ``network`` / ``sandbox_note`` must be booleans, network needs a
        sandbox that has it (read-only + network is refused, R8; a spawn
        drops the network instead), and ``config`` may not set a key a v0.19
        feature manages (R4)."""
        bo = backend_options or {}
        if not bo:
            return
        if bo.get("runtime", "exec") not in ("exec", "appserver"):
            raise ValueError('backend_options.runtime must be "exec" or "appserver"')
        lvl = normalize_permission(level)
        _sandbox, approval = CODEX_PERMISSION_MAP[lvl]
        if bo.get("approval"):
            a = str(bo["approval"]).lower()
            if a not in ("none", "never", "approve-for-me", "bypass"):
                raise ValueError(
                    f"backend_options.approval must be none|approve-for-me|bypass (got {a!r})")
            approval = None if a in ("none", "never") else a
        sb = bo.get("sandbox")
        if sb and str(sb) not in ("read-only", "workspace-write", "danger-full-access"):
            raise ValueError(
                f"backend_options.sandbox must be read-only|workspace-write|danger-full-access (got {sb!r})")
        if sb and approval == "approve-for-me":
            raise ValueError(
                "backend_options.sandbox cannot be combined with the 'auto' level: codex exec "
                "rejects -s together with --approve-for-me (which already implies the "
                "workspace-write sandbox). Use permission_mode='workspace' (+ sandbox) or set "
                "backend_options.approval='none'."
            )
        if spawn:
            return
        for key in ("network", "sandbox_note"):
            if key in bo and not isinstance(bo[key], bool):
                raise ValueError(f"backend_options.{key} must be true or false (got {bo[key]!r})")
        if bo.get("network") and sandbox_kind(lvl, bo) == "read-only":
            raise ValueError(
                "backend_options.network needs a sandbox with network access: use "
                "permission_mode='workspace' (or 'auto') with network, not a read-only level.")
        if approval == "approve-for-me" and sandbox_kind(lvl, bo) == "read-only":
            # Without a profile --approve-for-me implies workspace-write, so
            # this spelling would quietly make a read-only pair writable.
            raise ValueError(
                "backend_options.approval='approve-for-me' contradicts a read-only level: use "
                "permission_mode='auto' for reviewed escalations.")
        config = bo.get("config") or {}
        if not isinstance(config, dict):
            raise ValueError("backend_options.config must be an object of {toml key: value}")
        for raw in config:
            feature = _managed_config_feature(str(raw))
            if feature:
                raise ValueError(f"backend_options.config can't set {str(raw).strip()!r}: claude-squared "
                                 f"manages it for {feature}.")
            if _risky_feature_key(str(raw)):
                raise ValueError(f"backend_options.config can't set {str(raw).strip()!r}: that feature touches "
                                 f"the sandbox, approvals or how commands run (permission_mode decides those; "
                                 f"set other features as features.<name>).")
        validate_codex_args(bo.get("args"))

    @staticmethod
    def permission_args(level: str, backend_options: dict[str, Any] | None = None, *,
                        pair_name: str | None = None, exe: str | None = None) -> list[str]:
        """Neutral level → exec flags, honoring ``backend_options.sandbox`` /
        ``backend_options.approval`` native overrides.

        ``auto`` emits ``--approve-for-me`` and never ``-s``: the flag implies
        the workspace-write sandbox and the CLI refuses an explicit ``-s``
        next to it (verified 0.153.4). ``unrestricted`` emits only the bypass
        flag. With ``pair_name`` on Windows the scratch folder, the
        permission profile and network come along (:func:`sandbox_plan`).
        """
        CodexAdapter.validate_backend_options(level, backend_options, spawn=True)
        return sandbox_plan(level, backend_options, pair_name=pair_name, exe=exe).args

    def _exec_args(self, spec: PairSpec, *, model: str | None, effort: str | None,
                   permission_mode: str | None, plan_out: list | None = None) -> list[str]:
        exe = codex_executable()
        cwd = spec.cwd or os.getcwd()
        args = [exe, "exec", "--json", "--skip-git-repo-check", "-C", cwd,
                "--ignore-user-config", "--thread-source", THREAD_SOURCE]
        args += config_readd_args()
        args += connectors.codex_args(spec.mcp_whitelist, permission_mode or spec.permission_mode, cwd)
        slug = self._model_for(spec, model)
        args += ["-m", slug]
        eff = effort if effort is not None else spec.effort
        if eff:
            args += ["-c", f"model_reasoning_effort={_toml_literal(str(eff))}"]
        if spec.context_window == "1m":
            # The documented recipe is window=1,000,000 / auto-compact=900,000
            # (what the Codex app writes). The server clamps the window to the
            # model's ceiling (828,400 usable on the 5.6 family), which would
            # leave a 900k compact threshold unreachable — so the threshold is
            # derived from the model's EFFECTIVE max window when the cache is
            # readable (90% of it, reachable whether Codex compares against raw
            # or effective counts — unverified which). Historian catch.
            args += ["-c", f"model_context_window={CODEX_1M_CONFIG['model_context_window']}"]
            cw = context_windows(slug)
            limit = int(cw[1] * 0.9) if cw and cw[1] else CODEX_1M_CONFIG["model_auto_compact_token_limit"]
            args += ["-c", f"model_auto_compact_token_limit={limit}"]
        bo = spec.backend_options or {}
        level = permission_mode or spec.permission_mode
        CodexAdapter.validate_backend_options(level, bo, spawn=True)
        # The plan also filters backend_options.config / .args (profile mode
        # drops what would override the profile) and places extra_dirs.
        plan = sandbox_plan(level, bo, pair_name=spec.name, exe=exe, cwd=cwd, extra_dirs=spec.extra_dirs)
        if plan_out is not None:
            plan_out.append(plan)
        # After backend_options.config: codex -c is last-wins, so the managed
        # sandbox keys can't be overridden by a stored value.
        args += plan.config_args
        args += plan.args
        args += plan.extra_args
        return args

    # ---- subprocess + logging --------------------------------------------

    def _run(self, args: list[str], spec: PairSpec, *, timeout_seconds: int | None,
             task_label: str, log: bool,
             on_event: Callable[[dict], None] | None = None,
             should_stop: Callable[[], bool] | None = None,
             task_id: str | None = None,
             stdin_text: str | None = None,
             activity_turn: _CodexActivity | _NoCodexActivity | None = None,
             ) -> tuple[list[dict], str, int | None, int]:
        """File-backed exec: parent death must not break the child's next write.

        Verified 2026-09-19: Codex dies writing to orphaned PIPEs; ordinary
        files survive. Tail complete lines only, without locking/renaming any
        file inherited by the child. Prompt EOF is supplied by a regular file.
        """
        from claude_squared import async_tasks, codex_turns

        log_dir = (logs_dir() / spec.name).resolve()
        turn_dir = log_dir / "turns"
        turn_dir.mkdir(parents=True, exist_ok=True)
        codex_turns.prune_turns(turn_dir)
        main_log = log_dir / "main.log"
        counter = ToolCounter(index_path=log_dir / "main.idx.json") if log else None
        if log:
            # 2026-12-11: each exec is a Codex process start, dated like the
            # Claude runtime's RUNTIME START — and like that banner, before
            # the turn's range opens, so a send's line still leads its turn.
            # A spawn failure below keeps it: its attempt is logged too.
            try:
                append_main_log(main_log, date_log_line())
            except OSError:
                pass
        start_line = self._count_lines(main_log) + 1
        tags: dict[str, str] = {}
        run_id = task_id or uuid.uuid4().hex
        events_path = turn_dir / f"{run_id}.events.jsonl"
        stderr_path = turn_dir / f"{run_id}.stderr.log"
        stdin_path = turn_dir / f"{run_id}.stdin.txt"
        stdin_path.write_bytes((stdin_text or "").encode("utf-8"))
        started_at = datetime.utcnow()
        # send passes the effective per-call spec, including overrides. Keep
        # the result builder's permission level, even with native bo overrides.
        model_used = args[args.index("-m") + 1] if "-m" in args else self._model_for(spec)
        permission = normalize_permission(spec.permission_mode)
        receipt = {
            "run_id": run_id, "task_id": task_id, "spec": spec.model_dump(mode="json"),
            "model_used": model_used, "permission_level": permission,
            "started_epoch": time.time(), "log_path": str(main_log),
            "logged_offset": 0, "start_line": start_line, "log": log,
            "auto_compact_token_limit": _configured_compact_limit(args),
        }
        codex_turns.save_receipt(events_path, receipt)

        log_available = log
        log_lock = threading.RLock()
        reader_closed = threading.Event()

        def _log(lines: list[str], offset: int | None = None) -> None:
            nonlocal log_available
            with log_lock:
                if reader_closed.is_set() and threading.current_thread() is reader:
                    return
                if log_available and lines:
                    try:
                        codex_turns.append_log(events_path, receipt, lines,
                                               receipt["logged_offset"] if offset is None else offset)
                    except Exception:
                        # Logging was best-effort before file-backed exec too.
                        # Don't kill useful work on a main.log/receipt disk error,
                        # or overwrite a pending append with the next event. The
                        # durable checkpoint lets recovery replay the remainder.
                        log_available = False

        popen_kwargs: dict[str, Any] = {"cwd": spec.cwd or None}
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        t0 = time.monotonic()
        if activity_turn is not None:
            activity_turn.poll(force=True)
        try:
            with open(stdin_path, "rb") as inp, open(events_path, "wb") as out, open(stderr_path, "wb") as err:
                proc = popen_codex(args, stdin=inp, stdout=out, stderr=err, **popen_kwargs)
        except OSError as e:
            msg = codex_spawn_error(args, e, spec.cwd)
            # No child was published, so there is nothing to recover: record
            # the attempt in the pair's own log and drop the run's files.
            if log:
                ts = datetime.now().strftime("%H:%M:%S")
                try:
                    append_main_log(main_log,
                                    f"[{ts}] === CODEX TURN START (pair={spec.name}, model={model_used}, "
                                    f"exe={args[0]}) ===\n"
                                    f"[{ts}] === TURN ERROR: {msg.replace(chr(10), ' / ')[:500]} ===")
                except OSError:
                    pass
            for suffix in ("events.jsonl", "events.receipt.json", "stderr.log", "stdin.txt"):
                (turn_dir / f"{run_id}.{suffix}").unlink(missing_ok=True)
            raise CLIError(msg)
        try:
            from claude_squared import process_identity
            receipt["child_pid"] = proc.pid
            receipt["child_started_at"] = process_identity.started_at(proc.pid, handle=getattr(proc, "_handle", None))
            codex_turns.save_receipt(events_path, receipt)
            async_tasks.mark_codex_child(task_id, proc.pid, str(events_path), receipt["child_started_at"])
        except BaseException:
            # Never leave an unobservable child if publishing its identity fails.
            _tree_kill(proc)
            raise
        with _INFLIGHT_LOCK:
            _INFLIGHT[spec.name] = {"proc": proc, "task_id": task_id, "started_at": started_at,
                                    "last_activity": started_at, "label": task_label, "effort": spec.effort}

        events: list[dict] = []
        stderr_chunks: list[str] = []
        reader_errors: list[Exception] = []

        def _reader() -> None:
            try:
                with open(events_path, "rb") as stdout, open(stderr_path, "rb") as stderr_file:
                    while True:
                        if reader_closed.is_set():
                            return
                        # Poll BEFORE draining: once exit is known, this drain
                        # includes the final writes (no read-EOF/exit race).
                        exited = proc.poll() is not None
                        batch: list[tuple[int, dict]] = []
                        for offset, line in codex_turns.complete_lines(stdout, max_lines=None if exited else 64):
                            try:
                                ev = json.loads(line)
                            except (ValueError, TypeError):
                                continue
                            if isinstance(ev, dict):
                                batch.append((offset, ev))
                        with log_lock:
                            if reader_closed.is_set():
                                return
                            output: list[str] = []
                            for offset, ev in batch:
                                if activity_turn is not None:
                                    activity_turn.observe(ev, position=offset)
                                with _INFLIGHT_LOCK:
                                    info = _INFLIGHT.get(spec.name)
                                    if info is not None and info.get("proc") is proc:
                                        info["last_activity"] = datetime.utcnow()
                                if log:
                                    output.extend(self._safe_format_event(ev, counter, tags,
                                                  detail_dir=log_dir, run_id=run_id))
                            for _, line in codex_turns.complete_lines(stderr_file, max_lines=None if exited else 64):
                                if "Reading additional input from stdin" in line:
                                    continue
                                if _DENIAL_RE.search(line):
                                    ts = datetime.now().strftime("%H:%M:%S")
                                    output.append(f"[{ts}] [sandbox/approval DENIED] {line.strip()[:300]}")
                            _log(output, batch[-1][0] if batch else None)
                        for _, ev in batch:
                            if reader_closed.is_set():
                                return
                            if on_event is not None:
                                try:
                                    on_event(ev)
                                except Exception:
                                    pass
                        if exited:
                            # Stderr can end without a newline; JSONL cannot.
                            stderr_chunks.append(stderr_file.read().decode("utf-8", errors="replace"))
                            return
                        time.sleep(0.1)
            except Exception as exc:
                reader_errors.append(exc)

        deadline = (t0 + timeout_seconds) if timeout_seconds else None
        killed_reason: str | None = None
        last_stop_check = 0.0
        reader = threading.Thread(target=_reader, daemon=True)
        try:
            ts = datetime.now().strftime("%H:%M:%S")
            # v0.24: a send's line leads its turn (the Pairs pane lists what
            # was sent); written only once the child is running — a spawn
            # failure delivered nothing — and through _log, so it sits in the
            # receipt's line range and a crash replays it with the rest.
            sent = [send_log_line(task_id, stdin_text or "")] if task_label == "send" and log else []
            _log(sent + [f"[{ts}] === CODEX TURN START (pair={spec.name}, model={model_used}, "
                         f"thread={spec.session_id[:8] if spec.session_id else 'new'}, exe={args[0]}) ==="])
            reader.start()
            # Keep supervision independent of on_event: a slow consumer must
            # not delay cancellation or the hard timeout (same as PIPE reader).
            while proc.poll() is None:
                now = time.monotonic()
                if reader_errors:
                    raise reader_errors[0]
                if should_stop is not None and now - last_stop_check >= 1.0:
                    last_stop_check = now
                    try:
                        stop = should_stop()
                    except Exception:
                        stop = False
                    if stop:
                        killed_reason = "stopped"
                        if activity_turn is not None:
                            activity_turn.status = "stopped"
                        _tree_kill(proc)
                        break
                if deadline is not None and now >= deadline:
                    killed_reason = "timeout"
                    if activity_turn is not None:
                        activity_turn.status = "timeout"
                    _tree_kill(proc)
                    break
                if activity_turn is not None:
                    activity_turn.poll()
                time.sleep(0.2)
            reader.join(timeout=5)
            if reader_errors:
                raise reader_errors[0]
        except BaseException:
            _tree_kill(proc)
            raise
        finally:
            # A callback may outlast the bounded join. It must not later
            # overwrite the receipt after the send's bookkeeping has started.
            with log_lock:
                reader_closed.set()
            with _INFLIGHT_LOCK:
                if _INFLIGHT.get(spec.name, {}).get("proc") is proc:
                    _INFLIGHT.pop(spec.name, None)
        code = proc.poll()
        dur_ms = int((time.monotonic() - t0) * 1000)
        # A slow callback can outlast join(5). Files, not the observer's
        # in-memory prefix, are authoritative after process exit.
        rows = codex_turns.read_events(events_path)
        events = [event for _, event in rows]
        if activity_turn is not None:
            for position, event in rows:
                activity_turn.observe(event, position=position)
            activity_turn.poll(force=True)
            if killed_reason:
                activity_turn.status = killed_reason
        stderr = stderr_path.read_text(encoding="utf-8", errors="replace")
        try:
            receipt = codex_turns.read_receipt(events_path)
            self._replay_events(events_path, receipt, rows)
            log_available = log
        except Exception as exc:
            events.append({"type": "_log_warning", "message": f"event log replay failed: {exc}; events at {events_path}"})
        if killed_reason:
            _log([f"[{datetime.now().strftime('%H:%M:%S')}] === TURN {killed_reason.upper()} ({dur_ms}ms) ==="])
        elif not any(e.get("type") in ("turn.completed", "turn.failed") for e in events):
            _log([f"[{datetime.now().strftime('%H:%M:%S')}] === TURN ERROR ({dur_ms}ms) exit={code} ==="])
        if killed_reason == "timeout":
            raise CommandTimeout(spec.name, int(timeout_seconds or 0))
        if killed_reason == "stopped":
            raise CLIError("turn stopped by pair_stop (codex process tree-killed; the thread "
                           "resumes cleanly on the next send)", stderr=stderr)
        events.append({"type": "_log_scope", "log_path": str(main_log),
                       "start_line": start_line, "end_line": self._count_lines(main_log)})
        return events, stderr, code, dur_ms

    @staticmethod
    def _safe_format_event(ev: dict, counter: ToolCounter | None, tags: dict[str, str], **kwargs) -> list[str]:
        try:
            return CodexAdapter._format_event(ev, counter, tags, **kwargs)
        except Exception as exc:
            # Formatting is observability, never grounds to kill useful work.
            return [f"[{datetime.now().strftime('%H:%M:%S')}] [event formatting skipped] {type(exc).__name__}: {exc}"]

    def _replay_events(self, events_path: Path, receipt: dict, rows: list[tuple[int, dict]], *,
                       recovered: bool = False) -> None:
        from claude_squared import codex_turns

        codex_turns.finish_pending_log(events_path, receipt)
        if not receipt.get("log", True):
            return
        log_dir = Path(receipt["log_path"]).parent
        counter = ToolCounter(index_path=log_dir / "main.idx.json")
        tags: dict[str, str] = {}
        output = ([f"[{datetime.now().strftime('%H:%M:%S')}] === recovered after owner death ==="]
                  if recovered and not receipt.get("replay_logged") else [])
        offset = receipt["logged_offset"]
        for next_offset, event in rows:
            if next_offset <= offset:
                continue
            output.extend(self._safe_format_event(event, counter, tags, detail_dir=log_dir,
                                                  run_id=receipt["run_id"]))
            offset = next_offset
        if output:
            # The marker flag travels with the pending append, so a crash
            # retries its bytes instead of adding another replay marker.
            if recovered:
                receipt["replay_logged"] = True
            codex_turns.append_log(events_path, receipt, output, offset)

    @staticmethod
    def _log_line(spec: PairSpec, text: str) -> None:
        """One line in the pair's main.log outside a turn's own logging."""
        try:
            log_dir = logs_dir() / spec.name
            log_dir.mkdir(parents=True, exist_ok=True)
            append_main_log(log_dir / "main.log", f"[{datetime.now().strftime('%H:%M:%S')}] {text}")
        except OSError:
            pass

    @staticmethod
    def _count_lines(p: Path) -> int:
        if not p.exists():
            return 0
        try:
            with open(p, "rb") as f:
                return sum(1 for _ in f)
        except OSError:
            return 0

    @staticmethod
    def _format_event(ev: dict, counter: ToolCounter | None, tags: dict[str, str], *,
                      detail_dir: Path | None = None, run_id: str | None = None) -> list[str]:
        """Codex ``--json`` event → main.log lines (T-N tagged like Claude's)."""
        ts = datetime.now().strftime("%H:%M:%S")
        t = ev.get("type")
        out: list[str] = []
        if t == "thread.started":
            out.append(f"[{ts}] === THREAD {str(ev.get('thread_id'))[:8]} ===")
        elif t == "item.started" or t == "item.completed":
            it = ev.get("item") or {}
            ity = it.get("type")
            iid = str(it.get("id") or "")
            # One PHYSICAL line per log line — a multi-line reply would
            # otherwise desync the recorded line ranges (Astra catch).
            if ity == "agent_message":
                if t == "item.completed":
                    txt = (it.get("text") or "").strip().replace("\r", "").replace("\n", " / ")
                    if txt:
                        out.append(f"[{ts}] [text] {txt[:400]}")
            elif ity == "reasoning":
                if t == "item.completed":
                    txt = str(it.get("text") or it.get("summary") or "").replace("\n", " / ")
                    if txt:
                        out.append(f"[{ts}] [thinking] {txt[:300]}")
            elif ity == "error":
                out.append(f"[{ts}] [error] {str(it.get('message')).replace(chr(10), ' / ')[:300]}")
            else:
                # command_execution / file_change / mcp_tool_call / web_search …
                if t == "item.started":
                    tag = counter.next_id_for(iid, tool_name=str(ity)) if counter else "T-?"
                    tags[iid] = tag
                    out.append(f"[{ts}] [{tag}] [tool_use] {ity}({CodexAdapter._item_preview(it)})")
                else:
                    # Codex item IDs can repeat in the next exec invocation.
                    # Only this run's map may correlate a completion.
                    tag = tags.get(iid, "T-?")
                    if tag == "T-?" and counter:
                        tag = counter.next_id_for(iid, tool_name=str(ity))
                        tags[iid] = tag
                        out.append(f"[{ts}] [{tag}] [tool_use] {ity}({CodexAdapter._item_preview(it)})")
                    status = it.get("status")
                    err = " ERR" if (status not in (None, "completed") or (it.get("exit_code") not in (None, 0))) else ""
                    res = it.get("aggregated_output")
                    if res is None:
                        res = json.dumps({k: v for k, v in it.items() if k not in ("id", "type")}, default=str)
                    preview = str(res).replace("\n", " / ")
                    preview = preview[-320:] if err and ev.get("appserver") else preview[:160]
                    exit_s = f"exit {it.get('exit_code')} " if it.get("exit_code") is not None else ""
                    out.append(f"[{ts}] [{tag}] [tool_result{err}] {exit_s}{preview}")
                if detail_dir is not None and tag != "T-?":
                    try:
                        save_codex_item(detail_dir, tag, it, completed=t == "item.completed", run_id=run_id)
                    except (OSError, ValueError, TypeError) as exc:
                        out.append(f"[{ts}] [tool detail unavailable] {type(exc).__name__}")
        elif t == "turn.completed":
            u = ev.get("usage") or {}
            out.append(f"[{ts}] === TURN COMPLETED (in {u.get('input_tokens', 0):,} / cached "
                       f"{u.get('cached_input_tokens', 0):,} / out {u.get('output_tokens', 0):,} "
                       f"/ reasoning {u.get('reasoning_output_tokens', 0):,} tokens) ===")
        elif t == "turn.failed":
            out.append(f"[{ts}] === TURN FAILED: {str((ev.get('error') or {}).get('message'))[:300]} ===")
        return out

    @staticmethod
    def _item_preview(it: dict) -> str:
        ity = it.get("type")
        if ity == "command_execution":
            cmd = str(it.get("command") or "")
            # Drop the PowerShell wrapper prefix (and its quoting) for readability.
            cmd = re.sub(r'^"?[A-Za-z]:\\[^"]*powershell\.exe"?\s+-Command\s+', "", cmd).strip()
            if len(cmd) >= 2 and cmd[0] == cmd[-1] and cmd[0] in ('"', "'"):
                cmd = cmd[1:-1]
            return cmd[:140]
        if ity == "file_change":
            ch = it.get("changes") or []
            return ", ".join(f"{c.get('kind')} {os.path.basename(str(c.get('path') or ''))}" for c in ch)[:140]
        return json.dumps({k: v for k, v in it.items() if k not in ("id", "type", "status")}, default=str)[:140]

    # ---- result assembly -------------------------------------------------

    def _build_send_result(self, spec: PairSpec, events: list[dict], stderr: str,
                           code: int | None, dur_ms: int, started_epoch: float, *,
                           model_used: str, permission_level: str, live_context: tuple[int, int] | None = None) -> SendResult:
        # A malformed optional item must not hide the terminal reply/usage.
        events = [e for e in events if e.get("type") not in ("item.started", "item.completed")
                  or isinstance(e.get("item"), dict)]
        scope = next((e for e in events if e.get("type") == "_log_scope"), {})
        reply = ""
        errors: list[str] = []
        for e in events:
            if e.get("type") == "error":
                errors.append(str(e.get("message") or ""))
            elif e.get("type") == "item.completed":
                it = e.get("item") or {}
                if it.get("type") == "agent_message":
                    reply = str(it.get("text") or "")
                elif it.get("type") == "error":
                    errors.append(str(it.get("message") or ""))
        failed = next((e for e in events if e.get("type") == "turn.failed"), None)
        completed = next((e for e in events if e.get("type") == "turn.completed"), None)
        usage = (completed or {}).get("usage") or {}

        # Context: prefer the rollout's token_count (effective window + last
        # call size); fall back to turn usage vs the cache's window.
        rollout = self.transcript_path(spec)
        tc_record = read_last_token_count_record(rollout)
        tc = tc_record["payload"] if tc_record else None
        # v0.31: the account's plan position, stamped with the rollout line's
        # own time (a turn that wrote no token_count leaves an older one).
        codex_plan.record((tc or {}).get("rate_limits"), camel=False,
                          seen_at=(tc_record or {}).get("timestamp"))
        info = (tc or {}).get("info") or {}
        window = int(info.get("model_context_window") or 0)
        if not window:
            cw = context_windows(model_used)
            window = (cw[1] if spec.context_window == "1m" else cw[0]) if cw else 258_400
        used = live_context_tokens(info) or int(usage.get("input_tokens") or 0)
        if live_context is not None:
            used, window = live_context
        pct = (used / window * 100) if window else 0.0
        warning = None
        if pct >= STRONG_WARNING_THRESHOLD * 100:
            warning = (f"{_fmt_tokens(used)}/{_fmt_tokens(window)} ({pct:.0f}%). Context near "
                       f"limit — STRONGLY consider pair_compact('{spec.name}') (Codex will "
                       f"auto-compact otherwise); or recreate with context_window='1m'.")
        elif pct >= WARNING_THRESHOLD * 100:
            warning = (f"{_fmt_tokens(used)}/{_fmt_tokens(window)} ({pct:.0f}%). Consider "
                       f"pair_compact('{spec.name}') to free context (Codex compaction takes "
                       f"no steering text).")

        notes = connectors.codex_startup_notes(spec.mcp_whitelist, spec.cwd, stderr, events)
        notes.extend(e["message"] for e in events if e.get("type") == "_log_warning")
        denials: list[PermissionDenial] = []
        for line in (stderr or "").splitlines():
            if not _DENIAL_RE.search(line):
                continue
            if _POLICY_BLOCKED_RE.search(line) or _APPROVAL_NEVER_RE.search(line):
                tool_input: dict[str, Any] = {"detail": line.strip()[-300:]}
                m = _REJECTED_CMD_RE.search(line)
                if m:
                    tool_input["command"] = m.group(1)[:200]
                denials.append(PermissionDenial(
                    tool_name="policy-blocked" if _POLICY_BLOCKED_RE.search(line) else "escalation-refused",
                    tool_input=tool_input))
                continue
            tool = "apply_patch" if "patch" in line.lower() else "exec"
            denials.append(PermissionDenial(tool_name=tool,
                                            tool_input={"detail": line.strip()[:300]}))
        # A policy refusal the pair recovered from in the same turn (plain
        # Remove-Item after -Force was refused) is a note, not a handoff: a
        # later successful command carries every non-flag word of the
        # refused one.
        succeeded = [self._item_preview(e["item"]) for e in events
                     if e.get("type") == "item.completed"
                     and (e.get("item") or {}).get("type") == "command_execution"
                     and e["item"].get("exit_code") == 0 and e["item"].get("status") == "completed"]
        kept: list[PermissionDenial] = []
        for d in denials:
            cmd = (d.tool_input or {}).get("command") if d.tool_name == "policy-blocked" else None
            words = [w.strip("'\"").lower() for w in str(cmd or "").split() if not w.startswith("-")]
            ran = next((c for c in succeeded if words and all(w in c.lower() for w in words)), None)
            if ran:
                notes.append(f"Codex refused `{cmd}` before running it (approval policy never); the pair then "
                             f"ran `{ran}` instead")
            else:
                kept.append(d)
        denials = kept
        # A shell command that the SANDBOX blocked fails with an OS
        # permission error in its own output (no router-level "rejected"
        # line): "Access to the path '…' is denied" (PowerShell), "Permission
        # denied" / "Operation not permitted" (POSIX). Inside a workspace-
        # write sandbox that is the sandbox speaking — report it as a denial
        # so the PAIR HANDOFF fires instead of a silent "BLOCKED" reply.
        # No sandbox at all (unrestricted, or backend_options' danger-full-
        # access): an OS error is the OS speaking, not a sandbox block.
        if permission_level != "unrestricted" and sandbox_kind(permission_level, spec.backend_options) != "none":
            for e in events:
                if e.get("type") != "item.completed":
                    continue
                it = e.get("item") or {}
                if it.get("type") != "command_execution":
                    continue
                if it.get("exit_code") in (None, 0) and it.get("status") == "completed":
                    continue
                out = str(it.get("aggregated_output") or "")
                out = _GIT_IGNORE_WARNING_RE.sub("", out)
                if denied := _OS_DENIED_RE.search(out):
                    cmd = self._item_preview(it)
                    # v0.31: labelled as the sandbox's block (path, hint),
                    # not as a call that needs the user's authorization.
                    denials.append(PermissionDenial(
                        tool_name="exec", tool_use_id=str(it.get("id") or "") or None,
                        tool_input={"command": cmd[:200], "detail": denied.group(0)[:200]},
                        **sandbox_block(spec, out, denied, permission_level),
                    ))
        if permission_level in ("workspace", "auto") and _READONLY_DEGRADE_RE.search(stderr or ""):
            notes.append(
                "the Codex sandbox ran READ-ONLY although this pair's level allows workspace "
                "writes — on Windows this means `[windows] sandbox = \"elevated\"` is missing "
                "from ~/.codex/config.toml (open the Codex app once, or add it by hand)."
            )
        guardian: list[str] = []
        if permission_level == "auto":
            for v in guardian_verdicts_since(started_epoch, parent_thread_id=spec.session_id):
                outcome = str(v.get("outcome") or "?")
                rat = str(v.get("rationale") or v.get("raw") or "")[:200]
                risk = v.get("risk_level")
                guardian.append(f"{outcome}" + (f" (risk {risk})" if risk else "") + (f" — {rat}" if rat else ""))
                if outcome.lower() == "deny":
                    denials.append(PermissionDenial(tool_name="guardian-review",
                                                    tool_input={"rationale": rat}))

        safety_signal: str | None = None
        safety_kind: str | None = None
        terminal_error = (failed or {}).get("error") or {}
        terminal_message = str(terminal_error.get("message") or "") if isinstance(terminal_error, dict) else str(terminal_error)
        # Reconnect notices can mention rate limits unrelated to the eventual
        # failure. The terminal message is authoritative for classification.
        err_text = terminal_message or " ".join(errors)
        rl = (tc or {}).get("rate_limits") or {}
        if failed or (code not in (0, None) and not completed):
            if _MODEL_UNSUPPORTED_RE.search(err_text):
                safety_signal = (
                    f"the Codex model '{model_used}' is not available on this plan/account: "
                    f"{err_text.strip()[:200]}. Switch with pair_update(name, model='sol'|'terra'|'luna')."
                )
                safety_kind = "model_unavailable"
            elif _RATE_LIMIT_RE.search(err_text) or (not terminal_message and rl.get("rate_limit_reached_type")):
                safety_signal = f"usage limit reached on the ChatGPT plan: {err_text.strip()[:200]}"
                safety_kind = "usage_limit"
            else:
                safety_signal = f"turn failed: {err_text.strip()[:300] or (stderr or '').strip()[-300:]}"
                safety_kind = "error"
        elif rl.get("rate_limit_reached_type"):
            safety_signal = f"the plan's rate limit is reached ({rl.get('rate_limit_reached_type')})"
            safety_kind = "usage_limit"

        if not reply and safety_signal:
            reply = f"(no reply — {safety_signal})"

        return SendResult(
            name=spec.name,
            response=reply,
            session_id=spec.session_id,
            model_used=model_used,
            cost_usd=None,
            duration_ms=dur_ms,
            permission_denials=denials,
            context=ContextStatus(tokens_used=used, tokens_max=window, percent=pct, warning=warning),
            cache_read_tokens=int(usage.get("cached_input_tokens") or 0),
            log_path=scope.get("log_path"),
            log_line_start=scope.get("start_line"),
            log_line_end=scope.get("end_line"),
            safety_signal=safety_signal,
            safety_kind=safety_kind,
            backend="codex",
            plan_usage=plan_usage_text(rl),
            guardian_notes=guardian,
            notes=notes,
        )
