"""ClaudeAdapter: wraps the `claude` CLI for create / send / compact / context / invoke_skill."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from claude_squared.adapters.base import BackendCapabilities, PairAdapter
from claude_squared import connectors, manager_messages
from claude_squared.cli_paths import encode_cwd_for_project as _encode_cwd_for_project
from claude_squared.errors import BillingError, CLIError, CommandTimeout, PairError, SessionMissing
from claude_squared.models import (
    CLAUDE_PERMISSION_MAP,
    HEADLESS_INCOMPATIBLE_TOOLS,
    CompactResult,
    ContextReport,
    ContextStatus,
    CreateResult,
    PairSpec,
    PermissionDenial,
    SendResult,
    model_substitution_note,
    normalize_model_id,
    normalize_permission,
    parse_model_id,
    split_model_tier,
)
from claude_squared.registry import claude_home, pairs_dir, profiles_dir
from claude_squared.process_spawn import hidden_process_kwargs


WARNING_THRESHOLD = 0.60
STRONG_WARNING_THRESHOLD = 0.85
# v0.11.0: the CLI's exact phrasing when a model is pulled / access lost. The
# turn emits this both as stderr (on the non-stream --output-format json path,
# with exit 1 AND a valid result JSON on STDOUT carrying is_error/api_error 404)
# and as the result event's `result` text (on the stream-json runtime path,
# is_error + api_error_status 404, modelUsage empty). Single source of truth so
# the create path (_run_print) and the send path (_build_send_result) detect it
# identically. Verified against CLI 2.1.170 the day Fable 5 was pulled.
MODEL_UNAVAILABLE_MARKER = "issue with the selected model"
_MODEL_UNAVAILABLE_HELP = (
    "the selected model is unavailable — it may have been pulled, or you may have "
    "lost access to it (e.g. a subscription/trial-flagged model). Switch the pair "
    "with pair_update(name, model=\"<available-model>\"), or set a fallback via "
    "pair_update(name, fallback_model=\"<model>\") so future sends auto-fall-back."
)
# _encode_cwd_for_project: kept as a local alias for backward compat within this
# module (multiple call sites). Source of truth: cli_paths.encode_cwd_for_project.

# v0.17.0: flags a raw ``backend_options.args`` entry may not carry. Principle:
# anything that loosens a pair must stay visible in its permission_mode /
# allowed_tools / extra_dirs / mcp_whitelist, and nothing may break the spawn.
# (1) Flags the pair sets from its own fields, or that a field covers — a
# second ``--settings`` would replace the merged JSON, not add to it; the
# tool set stays visible in disallowed_tools. Value = the field to use instead.
_MANAGED_FLAGS: dict[str, str] = {
    "--settings": "backend_options.settings",
    "--disallowed-tools": "disallowed_tools", "--disallowedTools": "disallowed_tools",
    "--allowed-tools": "allowed_tools", "--allowedTools": "allowed_tools",
    "--model": "model", "--fallback-model": "fallback_model", "--effort": "effort",
    "--permission-mode": "permission_mode",
    "--dangerously-skip-permissions": "permission_mode",
    "--allow-dangerously-skip-permissions": "permission_mode",
    "--append-system-prompt": "system_prompt_append / profile_name",
    "--append-system-prompt-file": "system_prompt_append / profile_name",
    "--mcp-config": "mcp_whitelist", "--strict-mcp-config": "mcp_whitelist",
    "--add-dir": "extra_dirs",
    "--inherit-permission-mode": "permission_mode", "--enable-auto-mode": "permission_mode",
    "--tools": "disallowed_tools",
}
# (2) Flags refused outright. Value = why. Flag list read from ``claude
# --help`` on CLI 2.1.295 (2026-10-09), then every option the root command
# defines in the 2.1.295 binary, hidden ones included (second review of
# b07509e found --managed-settings and --plugin-dir-no-mcp there). The
# hidden flags' reasons come from their own descriptions, not from probes.
# The third review added --chrome and --disable-slash-commands, plus the
# flags the CLI acts on BEFORE its option parser (--routine with --bg;
# --exec, -m, --handle-uri), which a sweep of option definitions can't see.
_PROTOCOL = "every spawn path sets the stream protocol the runtime reads itself"
_STREAM = "it adds to or reshapes the messages the runtime reads"
_OTHER_SESSION = "it starts or attaches a different kind of session than the pair's own"
_DISPATCH = "it hands the command line to another session instead of starting the pair's"
_PLUGINS = "plugins bring MCP servers, hooks and agents past the mcp_whitelist opt-in"
_AGENT = "an agent definition can carry its own permissionMode and tools"
_MOVED = "the session would move to another directory, where the pair can't find its transcript"
_TRUNCATED = "it cuts the resumed session short"
_TEAMMATE = "it makes the pair a team member whose permission requests go to a team lead"
_REFUSED_FLAGS: dict[str, str] = {
    "--print": _PROTOCOL, "-p": _PROTOCOL, "--resume": _PROTOCOL, "-r": _PROTOCOL,
    "--continue": _PROTOCOL, "-c": _PROTOCOL, "--session-id": _PROTOCOL,
    "--fork-session": _PROTOCOL, "--input-format": _PROTOCOL, "--output-format": _PROTOCOL,
    "--replay-user-messages": _PROTOCOL, "--include-partial-messages": _PROTOCOL,
    "--forward-subagent-text": _PROTOCOL, "--include-hook-events": _PROTOCOL,
    "--sdk-url": _PROTOCOL, "--await-claim": "it waits for a host's claim the pair never sends",
    "--await-initialize": "it waits for an initialize request the pair never sends",
    "--session-mirror": _STREAM, "--json-schema": _STREAM, "--enable-auth-status": _STREAM,
    "--prompt-suggestions": _STREAM,
    "--setting-sources": "it would stop loading your settings files, and with them their deny "
                         "rules and hooks",
    "--restricted": "it ignores your settings files, and with them their deny rules and hooks",
    "--safe-mode": "it switches off hooks, CLAUDE.md and other customizations",
    "--bare": "it skips keychain auth (a subscription login can't start) and your hooks",
    "--managed-settings": "it is a second settings channel (policy tier) that nothing here checks",
    "--client-data-url": "it loads a remote configuration document that nothing here checks",
    "--project-config-root": "it reads another directory's project settings, .mcp.json and agents",
    "--permission-prompt-tool": "approvals are the pair's permission_mode (stdio hangs a headless "
                                "pair; an MCP tool would take approvals over)",
    "--permission-prompts": "approvals are the pair's permission_mode",
    "--plugin-dir": _PLUGINS, "--plugin-url": _PLUGINS,
    "--plugin-dir-no-mcp": "it still loads the plugin's hooks and agents (only its MCP servers "
                           "stay out)",
    "--dangerously-load-development-channels": "it loads channel servers that are not on the "
                                               "approved list",
    "--agent": _AGENT, "--agents": _AGENT, "--agent-type": _AGENT,
    # Together they make the session a team member, and the binary routes a
    # team member's permission requests to the team lead over a mailbox.
    "--agent-id": _TEAMMATE, "--agent-name": _TEAMMATE, "--team-name": _TEAMMATE,
    "--no-session-persistence": "the session would not be saved, so the next respawn would lose "
                                "the conversation",
    "--resume-session-at": _TRUNCATED, "--resume-drops-turn": _TRUNCATED,
    "--reply-on-resume": "it can start a turn on its own when the pair respawns",
    "--rewind-files": "it restores files to an earlier state and exits",
    "--worktree": _MOVED, "-w": _MOVED, "--deep-link-cwd-b64": _MOVED,
    "--tmux": "it needs --worktree",
    "--bg": _OTHER_SESSION, "--background": _OTHER_SESSION, "--cloud": _OTHER_SESSION,
    "--remote": _OTHER_SESSION, "--desktop": _OTHER_SESSION, "--environment": _OTHER_SESSION,
    "--pool": _OTHER_SESSION, "--attach-serve": _OTHER_SESSION,
    "--remote-control": _OTHER_SESSION, "--rc": _OTHER_SESSION, "--teleport": _OTHER_SESSION,
    "--from-pr": _OTHER_SESSION, "--ide": _OTHER_SESSION, "--routine": _OTHER_SESSION,
    "--exec": _DISPATCH, "-m": _DISPATCH, "--handle-uri": _DISPATCH,
    "--chrome": "it connects Claude in Chrome — your real, signed-in browser, in visible "
                "windows — past the mcp_whitelist opt-in",
    "--disable-slash-commands": "it disables skills, and with them /compact, /context and "
                                "pair_invoke",
    "--init-only": "it runs setup hooks and exits — the pair would never start",
    "--version": "it prints and exits — the pair would never start", "-v": "it prints and exits",
    "--help": "it prints and exits — the pair would never start", "-h": "it prints and exits",
    "--": "it ends option parsing, so everything after it would become the prompt",
    "-": "it ends option parsing, so everything after it would become the prompt",
}
# ``backend_options.settings`` is an ALLOWLIST (second review of b07509e,
# P2). The denylist it replaces missed ``autoMode``, whose allow / soft_deny
# / hard_deny lists replace the auto-mode classifier's rules (--settings is
# one of the sources the classifier reads) while pair_info still says
# ``auto``; the 2.1.295 schema also has command helpers that run outside the
# permission system (apiKeyHelper, awsAuthRefresh, awsCredentialExport,
# otelHeadersHelper, processWrapper …), cleanupPeriodDays (the retention of
# ALL your transcripts), statusLine, claudeMd, autoMemoryDirectory … Each key
# below was read from that schema (2026-10-09) and can't loosen the pair or
# change what it loads: model is inert (every spawn passes --model), the rest
# shape replies, commit text and Bash output size. permissions and env are
# checked one level down.
_ALLOWED_SETTINGS = ("permissions", "env", "model", "outputStyle", "language",
                     "alwaysThinkingEnabled", "attribution", "includeCoAuthoredBy",
                     "includeGitInstructions", "bashOutputMaxChars")
# Tightening only: blockReadsOutsideWorkingDirectories refuses file-tool reads
# outside the working directories, and only ``true`` passes — the schema says
# true in any settings source wins, but a ``false`` has no use here either.
# (disableBypassPermissionsMode / disableAutoMode would contradict an
# unrestricted / auto pair, so they stay out too.)
_ALLOWED_PERMISSIONS = ("deny", "ask", "blockReadsOutsideWorkingDirectories")
# settings.env reaches the CLI and every command the pair runs, so the names
# are an allowlist too: CLAUDE_CODE_SHELL_PREFIX wraps every command,
# CLAUDE_CODE_PROCESS_WRAPPER / NODE_OPTIONS / PATH / BASH_ENV / GIT_SSH_COMMAND
# change what an approved command runs, CLAUDE_CONFIG_DIR swaps the whole
# config, ANTHROPIC_* swap the credentials or the endpoint. What passes:
# Claude Code's own timeouts, output limits and telemetry switches (each name
# found in the 2.1.295 binary).
_ALLOWED_ENV = ("BASH_DEFAULT_TIMEOUT_MS", "BASH_MAX_TIMEOUT_MS", "BASH_MAX_OUTPUT_LENGTH",
                "MAX_THINKING_TOKENS", "CLAUDE_CODE_MAX_OUTPUT_TOKENS", "MCP_TIMEOUT",
                "MCP_TOOL_TIMEOUT", "MAX_MCP_OUTPUT_TOKENS", "DISABLE_TELEMETRY",
                "DISABLE_ERROR_REPORTING", "DISABLE_AUTOUPDATER",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
                "CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR")
# Refused keys a pair field covers: the refusal names the field.
_SETTINGS_FIELDS: dict[str, str] = {
    "fallbackModel": "fallback_model", "effortLevel": "effort",
    "enableAllProjectMcpServers": "mcp_whitelist", "enabledMcpjsonServers": "mcp_whitelist",
}
_PERMISSION_FIELDS: dict[str, str] = {
    "allow": "allowed_tools", "defaultMode": "permission_mode",
    "additionalDirectories": "extra_dirs",
}
CLAUDE_BACKEND_OPTION_KEYS = ("settings", "args")


def _check_settings(settings: dict[str, Any]) -> None:
    """Raise ValueError unless every key of ``settings`` is on the allowlist."""
    if "ultracode" in settings:
        raise ValueError("set Ultracode with the ultracode parameter, not backend_options.settings "
                         "— both go into the same --settings JSON")
    for key in settings:
        if key in _SETTINGS_FIELDS:
            raise ValueError(f"backend_options.settings may not contain {key!r}: set it with "
                             f"{_SETTINGS_FIELDS[key]} instead.")
        if key not in _ALLOWED_SETTINGS:
            raise ValueError(
                f"backend_options.settings may not contain {key!r}: only {', '.join(_ALLOWED_SETTINGS)} "
                f"pass. Other keys can loosen the pair or reach past it (hooks, autoMode, command "
                f"helpers such as apiKeyHelper, cleanupPeriodDays …); keep those in your own settings files.")
    perms = settings.get("permissions")
    if perms is not None and not isinstance(perms, dict):
        raise ValueError("backend_options.settings.permissions must be a JSON object")
    for key in perms or {}:
        if key in _PERMISSION_FIELDS:
            raise ValueError(f"backend_options.settings may not contain permissions.{key}: set it with "
                             f"{_PERMISSION_FIELDS[key]} instead. Tightening rules (permissions.deny / "
                             f"ask) are fine.")
        if key not in _ALLOWED_PERMISSIONS:
            raise ValueError(f"backend_options.settings may not contain permissions.{key}: only "
                             f"{' / '.join(_ALLOWED_PERMISSIONS)} pass.")
        if key == "blockReadsOutsideWorkingDirectories" and perms[key] is not True:
            raise ValueError(f"backend_options.settings.permissions.{key} may only be true (got "
                             f"{json.dumps(perms[key])}): it is here to tighten, never to loosen.")
    env = settings.get("env")
    if env is not None and not isinstance(env, dict):
        raise ValueError("backend_options.settings.env must be a JSON object")
    for name in env or {}:
        if name not in _ALLOWED_ENV:
            raise ValueError(
                f"backend_options.settings.env may not set {name!r}: only Claude Code's own timeout, "
                f"output-limit and telemetry variables pass ({', '.join(_ALLOWED_ENV)}). Others can "
                f"change what the pair's commands run or where it connects (CLAUDE_CODE_SHELL_PREFIX, "
                f"CLAUDE_CONFIG_DIR, ANTHROPIC_*, PATH …).")


def _refused_arg(token: str) -> str | None:
    """Why a raw ``args`` token is refused, or None. Checks ``--flag=value``
    and combined short flags (``-cp`` = ``-c -p``)."""
    flag = token.split("=", 1)[0]
    if flag in _MANAGED_FLAGS:
        return f"set it with {_MANAGED_FLAGS[flag]} instead"
    if flag in _REFUSED_FLAGS:
        return _REFUSED_FLAGS[flag]
    if len(flag) > 2 and flag[0] == "-" and flag[1] != "-":
        for ch in flag[1:]:
            if f"-{ch}" in _REFUSED_FLAGS:
                return f"-{ch}: {_REFUSED_FLAGS['-' + ch]}"
    return None


# ---- v0.18.0: API-key billing ------------------------------------------------
# Measured on CLI 2.1.296, Windows, 2026-10-11 (HANDOFF "API-key billing for
# pairs"): a pair inherits CLAUDE_CODE_ENTRYPOINT=claude-desktop from a desktop
# session, and with it the CLI IGNORES ANTHROPIC_API_KEY (a fake key still got
# an answer, on the plan); dropping only that variable made the key win
# ("Invalid API key"). ANTHROPIC_AUTH_TOKEN outranks the key (docs).
API_KEY_FILE = "api_key"
# Any Console API key: personal (sk-ant-usr…), service-account, legacy
# workspace (sk-ant-api…). Verified 2026-10-11 by the manager: a personal key
# in ANTHROPIC_API_KEY answered a direct `claude -p` Haiku turn, covered by
# the credits. The known NON-API kinds are refused by prefix.
API_KEY_PREFIX = "sk-ant-"
_NON_API_KEYS = (
    ("sk-ant-oat", "an OAuth access token (from a claude.ai login or setup-token)"),
    ("sk-ant-ort", "an OAuth refresh token"),
    ("sk-ant-admin", "an Admin API key (it manages the org; it can't run requests)"),
)
OFFICIAL_BASE_URL = "https://api.anthropic.com"
_API_DROP_ENV = ("CLAUDE_CODE_ENTRYPOINT", "ANTHROPIC_AUTH_TOKEN")
_CLOUD_PROVIDER_ENV = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
# Docs text when credits run out: "Your credit balance is too low to access the
# Anthropic API…" (API) / "Credit balance too low · Add funds…" (Claude Code).
# Not reproducible while credits remain. Matched only on an error result
# (is_error / api_error_status) of an API-billed pair, never on an answer.
_CREDIT_RE = re.compile(r"credit balance (is )?too low", re.IGNORECASE)
# A rejected key or org: "Invalid API key · Fix external API key" (fake-key
# probe through the warm runtime, 2.1.296, 2026-10-11: subtype success,
# is_error true, api_error_status 401) and the API's 403 texts for a key or
# org that was switched off. Same gating as _CREDIT_RE.
_INVALID_KEY_RE = re.compile(r"invalid api key|api key authentication is disabled"
                             r"|organization has been disabled", re.IGNORECASE)
# Docs: a personal or service-account key not scoped to one workspace gets a
# 400 invalid_request_error "anthropic-workspace-id is required when
# authenticating with an identity-linked API key…". Same gating.
_WORKSPACE_REQUIRED_RE = re.compile(r"anthropic-workspace-id is required", re.IGNORECASE)


def api_key_path() -> Path:
    """``<CLAUDE_HOME>/pairs/api_key``: the one place the key lives."""
    return pairs_dir() / API_KEY_FILE


def read_api_key() -> str:
    """The key for billing="api" pairs, read fresh at every spawn. Raises
    BillingError — whose text never includes any of the file's content."""
    path = api_key_path()
    try:
        key = path.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        raise BillingError(
            f"the API key file {path} does not exist. Write an API key of the Console org "
            f"linked to your plan there (one line, starting with {API_KEY_PREFIX}), or move "
            f"the pair back to the plan with pair_update(name, billing=\"plan\").") from None
    except (OSError, UnicodeError) as e:
        # Only the type: a decode error's text quotes the file's bytes.
        raise BillingError(f"the API key file {path} could not be read ({type(e).__name__}).") from None
    if not key.startswith(API_KEY_PREFIX) or any(ch.isspace() for ch in key):
        raise BillingError(f"the API key file {path} must hold exactly one API key (a single line "
                           f"starting with {API_KEY_PREFIX}).")
    for prefix, kind in _NON_API_KEYS:
        if key.startswith(prefix):
            raise BillingError(f"the API key file {path} holds {kind}, not an API key. Create a "
                               f"personal or service-account API key in the Console of the org "
                               f"linked to your plan.")
    return key


def api_key_fingerprint(key: str | None) -> str | None:
    """A short hash to notice a rotated key without keeping the key around."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16] if key else None


def current_key_fingerprint() -> str | None:
    try:
        return api_key_fingerprint(read_api_key())
    except BillingError:
        return None


def api_key_status() -> str:
    """For pair_info and pair_billing: ``key …abcd`` (the last four characters
    only) or why there is no usable key."""
    try:
        key = read_api_key()
    except BillingError:
        path = api_key_path()
        return f"key file missing: {path}" if not path.exists() else f"key file unusable: {path}"
    return f"key …{key[-4:]}"


_COST_STATE_RE = re.compile(rb'"type"\s*:\s*"cost-state"')


def session_cost_baseline(path: Path | None) -> float:
    """The running cost a ``--resume`` of this session starts from.

    v0.23.3: the CLI restores the session's cost on resume. Every process
    writes a ``cost-state`` row (``totalCostUSD``) when it ends, even when
    stdin closes and a tree-kill follows at once, and the next ``--resume``
    loads the last valid one ("last-wins" in the binary) and keeps counting.
    Probes, CLI 2.1.326 (Haiku):
    - three processes on one session reported 0.00994, then 0.01037, then 0.01081;
    - editing the last row to 5.0 made the next resume report 5.0004;
    - a ``--fork-session`` process continues the source's total and writes
      its own row into the fork's file;
    - ``/compact`` keeps the total.
    Read the same row before spawning, so a turn is billed only its own share.
    Never raises (0.0 when there is no row or it can't be read): bookkeeping
    must not block a spawn. Scans backwards once, then only what was appended."""
    try:
        return _baseline_from(path)
    except Exception:
        cached = _BASELINE_CACHE.get(str(path))   # a read error mid-session keeps the last good value
        return cached[1] if cached else 0.0


def _file_size(path: Path | None) -> int | None:
    try:
        return path.stat().st_size if path is not None else None
    except OSError:
        return None


def compacted_since(path: Path | None, offset: int | None) -> bool:
    """A ``compact_boundary`` row was appended to the session JSONL past
    ``offset``: a one-shot override send's ``--output-format json`` reports
    only the final result, so an auto-compaction during its turn shows only
    here (the JSONL keeps one such row per compaction, as pair_compact's
    recovery relies on). Used to re-arm the manager note. Never raises; True
    when the file can't be read, since repeating the note is harmless and
    losing it is silent."""
    if path is None or offset is None:
        return False
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            for line in f:
                if b"compact_boundary" not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("subtype") == "compact_boundary":
                    return True
    except OSError:
        return True
    return False


# str(path) -> (offset just past the last complete line scanned, value found up to there,
#               the 64 bytes before that offset: a rewind elsewhere that regrew the file changes them)
_BASELINE_CACHE: dict[str, tuple[int, float, bytes]] = {}
_FINGERPRINT = 64


def _last_cost_row(lines) -> float | None:
    for line in reversed(lines):
        if not _COST_STATE_RE.search(line):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("type") != "cost-state":
            continue
        total = row.get("totalCostUSD")
        if isinstance(total, (int, float)) and not isinstance(total, bool) and 0 <= total <= 1e9:
            return float(total)
    return None


def _baseline_from(path: Path | None) -> float:
    if path is None:
        return 0.0
    key = str(path)
    with open(path, "rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        cached = _BASELINE_CACHE.get(key)
        if cached is not None and cached[0] <= size:
            done, value, tail = cached
            stream.seek(max(0, done - _FINGERPRINT))
            if stream.read(min(done, _FINGERPRINT)) == tail:     # same prefix: read only what's new
                appended = stream.read(size - done)
                complete = appended.rfind(b"\n") + 1          # only whole lines; a torn tail waits
                found = _last_cost_row(appended[:complete].split(b"\n"))
                value = value if found is None else found
                _remember(stream, key, done + complete, value)
                return value
        # First call, or the file shrank or was rewritten (rewind): scan backwards from the end.
        pos, carry, value, done = size, b"", None, None
        while pos > 0 and value is None:
            step = min(1 << 18, pos)
            pos -= step
            stream.seek(pos)
            chunk = stream.read(step) + carry
            if done is None:                                 # the end of the last complete line
                done = pos + chunk.rfind(b"\n") + 1 if b"\n" in chunk else None
            lines = chunk.split(b"\n")
            carry = lines.pop(0) if pos > 0 else b""        # may be the tail of an earlier line
            value = _last_cost_row(lines)
        value = 0.0 if value is None else value
        _remember(stream, key, done if done is not None else 0, value)
        return value


def _remember(stream, key: str, done: int, value: float) -> None:
    stream.seek(max(0, done - _FINGERPRINT))
    _BASELINE_CACHE[key] = (done, value, stream.read(min(done, _FINGERPRINT)))


def cost_share(total: float, baseline: float) -> float:
    """This process's spend from the CLI's running ``total_cost_usd``: the
    step over the restored baseline. A total below the baseline means the CLI
    did not restore it (a fresh count): then all of it is this process's."""
    total = float(total or 0.0)
    if total <= 0:
        return 0.0
    return total - baseline if total >= baseline else total


def book_cost(name: str, cost: float, billing: str) -> None:
    """Add spend outside a send (compaction, pair_invoke, a result with no
    turn open) to the pair's totals — and to api_cost_usd on API billing.
    Best effort: bookkeeping never fails the operation."""
    if not cost:
        return
    try:
        from claude_squared.registry import get_pair, update_pair
        cur = get_pair(name)
        fields: dict[str, Any] = {"total_cost_usd": cur.total_cost_usd + cost}
        if billing == "api":
            fields["api_cost_usd"] = cur.api_cost_usd + cost
        update_pair(name, **fields)
    except Exception:
        pass


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def claude_env(billing: str = "plan") -> dict[str, str]:
    """The environment of a claude spawn — the ONE builder every Claude spawn
    site uses (warm runtime, one-shot --print, stream-json, triage, ``claude
    mcp list``, ``--help``).

    ``plan``: this process's environment minus ``ANTHROPIC_API_KEY``. In -p a
    key always beats the claude.ai login (docs), so a key in the server's
    environment would silently bill every pair; plan is plan by construction.

    ``api``: the key file's key, without ``CLAUDE_CODE_ENTRYPOINT`` (with it
    the CLI ignores the key) and ``ANTHROPIC_AUTH_TOKEN`` (it outranks the
    key). Refuses an environment that would send the key elsewhere — a cloud
    provider switch or a non-official ``ANTHROPIC_BASE_URL`` (the official one,
    which the desktop app sets, is dropped). Sets
    ``CLAUDE_CODE_PROMPT_CACHE_TTL=1h`` (an API key otherwise gets 5 min).
    The key never enters ``os.environ`` — but the pair's own processes (its
    Bash, hooks, MCP servers) inherit it. No CLAUDE_CODE_SUBPROCESS_ENV_SCRUB:
    on 2.1.296 it forces the permission mode to ``default`` ("allowed_non_write_users
    hardening"; review round 1, 2026-10-11), and Bash could read the key file anyway."""
    env = dict(os.environ)
    # User hooks are inherited by pairs too. They must not arm manager
    # watchers recursively (also covers create/fork before registration).
    env["CLAUDE_SQUARED_PAIR"] = "1"
    env.pop("ANTHROPIC_API_KEY", None)
    if billing != "api":
        return env
    for var in _CLOUD_PROVIDER_ENV:
        if _truthy(env.get(var)):
            raise BillingError(f"{var} is set in the MCP server's environment: the pair would run "
                               f"on that cloud provider, not on the API key.")
    base_url = (env.get("ANTHROPIC_BASE_URL") or "").strip().rstrip("/")
    if base_url and base_url.lower() != OFFICIAL_BASE_URL:
        raise BillingError("ANTHROPIC_BASE_URL in the MCP server's environment points somewhere other "
                           f"than {OFFICIAL_BASE_URL}; an API-billed pair won't send the key there.")
    env.pop("ANTHROPIC_BASE_URL", None)
    for var in _API_DROP_ENV:
        env.pop(var, None)
    env["ANTHROPIC_API_KEY"] = read_api_key()
    env["CLAUDE_CODE_PROMPT_CACHE_TTL"] = "1h"
    return env


def key_file_deny_rule() -> str:
    """``Read(//c/Users/…/pairs/api_key)``: a scoped deny rule for the key file,
    passed on every Claude spawn so the key can't land in a transcript through
    the Read tool. Absolute rule paths are POSIX with the drive letter as the
    first segment on Windows. Probed 2026-10-11 (2.1.296, Haiku, a canary
    file): this form, ``~/…``, ``//C/…``, ``C:/…`` and ``C:\\…`` all denied the
    Read; with no rule the turn read the canary. ``cat`` in Bash is not covered."""
    path = Path(os.path.abspath(api_key_path()))
    posix = path.as_posix()
    if path.drive:
        posix = "/" + path.drive.rstrip(":").lower() + posix[len(path.drive):]
    return f"Read(/{posix})"


def _workspace_help(name: str) -> str:
    return (f"the API wants a workspace for this key: a personal or service-account key must be "
            f"created scoped to a single workspace (Console → API keys). Replace the key in "
            f"{api_key_path()}, or move '{name}' back to the plan with pair_update('{name}', "
            f"billing=\"plan\").")


def _key_rejected_help(name: str) -> str:
    return (f"the API rejected the key in {api_key_path()} (or its org is switched off). Fix the "
            f"key file (the next spawn reads "
            f"it again), or move '{name}' back to the plan with pair_update('{name}', "
            f"billing=\"plan\").")


def _billing_failure(spec: "PairSpec | None", text: str) -> str | None:
    """The clear message for a failed process of an API-billed pair whose
    output says the credits ran out or the key was rejected, else None.
    Only for a failed process or an explicit CLI error result."""
    if spec is None or spec.billing != "api":
        return None
    if _CREDIT_RE.search(text):
        return _credit_help(spec.name)
    if _WORKSPACE_REQUIRED_RE.search(text):
        return _workspace_help(spec.name)
    if _INVALID_KEY_RE.search(text):
        return _key_rejected_help(spec.name)
    return None


def _failure_result(output: str) -> dict | None:
    """Only terminal CLI envelopes, never assistant/tool text quoting an error."""
    def terminal(value):
        return (isinstance(value, dict) and not value.get("parent_tool_use_id")
                and (value.get("type") == "result" or (not value.get("type") and
                     ("loggedIn" in value or ("result" in value and
                      ("is_error" in value or "terminal_reason" in value))))))
    try:
        whole = json.loads(output)
    except ValueError:
        whole = None
    if terminal(whole):
        return whole
    for line in reversed(output.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if terminal(event):
            return event
    return None


CLI_DIAGNOSTIC_LIMIT = 1500


def _authentication_error(result: dict) -> bool:
    error = result.get("error")
    return (result.get("api_error_status") in (401, "401")
            or (isinstance(error, dict) and error.get("type") == "authentication_error")
            or result.get("error_type") == "authentication_error")


def _failed_result(result: dict) -> bool:
    return bool(result.get("is_error") or result.get("api_error_status") or result.get("loggedIn") is False
                or str(result.get("subtype") or "").startswith("error")
                or result.get("terminal_reason") == "api_error" or _authentication_error(result))


def _result_text(event: dict) -> str:
    if isinstance(event.get("result"), str) and event["result"].strip():
        return event["result"].strip()[:CLI_DIAGNOSTIC_LIMIT]
    if event.get("loggedIn") is False:
        return "loggedIn: false"
    errors = event.get("errors")
    if isinstance(errors, list) and errors:
        return "\n".join(error[:CLI_DIAGNOSTIC_LIMIT] for error in errors[:10] if isinstance(error, str))[:CLI_DIAGNOSTIC_LIMIT]
    error = event.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error.get("type") or "")[:CLI_DIAGNOSTIC_LIMIT]
    if _authentication_error(event):
        return "authentication_error (HTTP 401)"
    return str(event.get("subtype") or event.get("terminal_reason") or "")[:CLI_DIAGNOSTIC_LIMIT]


def _failure_text(stdout: str, stderr: str) -> str:
    """What a failed process said about itself: the LAST result event's text
    (``--output-format json`` or stream-json), else plain diagnostic text.
    Never other JSON events — tool results there may quote anything (review: an
    error_max_turns run that had quoted the key error read as a rejected key)."""
    event = _failure_result(stdout)
    if event is None:
        event = _failure_result(stderr)
    if event is not None:
        return _result_text(event)
    # A raw JSON/JSONL stream is not an error headline. In particular, never
    # search assistant/tool output for auth text (billing review, v0.18).
    plain = []
    for line in stderr.splitlines():
        line = line.strip()
        if not line or line.startswith(("{", "[{", '["')):
            continue
        try:
            json.loads(line)
        except ValueError:
            plain.append(line[:CLI_DIAGNOSTIC_LIMIT])  # retain ordinary [tag] diagnostics
            if sum(len(item) for item in plain) >= CLI_DIAGNOSTIC_LIMIT:
                break
    if plain:
        return "\n".join(plain)[:CLI_DIAGNOSTIC_LIMIT]
    return stdout.strip()[:CLI_DIAGNOSTIC_LIMIT] if not any(line.lstrip().startswith(("{", "[")) for line in stdout.splitlines()) else ""


def _login_failure(spec: PairSpec | None, result: dict | None) -> str | None:
    if spec is not None and spec.billing == "api":
        return None
    if not result or result.get("parent_tool_use_id") or not _failed_result(result):
        return None
    text = _result_text(result).strip()
    auth = r"(?:failed to authenticate|oauth (?:session|token)(?: has)? expired|invalid api key|not logged in)\b"
    usage = result.get("usage")
    zero_usage = (isinstance(usage, dict) and bool(usage)
                  and all(isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0
                          for key, value in usage.items() if key.endswith("tokens"))
                  and any(key.endswith("tokens") for key in usage))
    # MCP diagnostics can contain the exact same phrases. Only the CLI's own
    # failed terminal envelope is evidence; a nonzero process exit alone isn't.
    if re.match(r"(?:\[?MCP\b|\[?tool\b|the tool\b)", text, re.IGNORECASE):
        return None
    if (result.get("loggedIn") is False or _authentication_error(result)
            or (result.get("is_error") is True and re.match(auth, text, re.IGNORECASE))
            or (result.get("terminal_reason") == "api_error" and zero_usage
                and re.search(auth, text, re.IGNORECASE))):
        return (f"the claude CLI is not logged in ({text.strip()}) — the user must run "
                "`claude auth login` in a terminal; pairs can't sign in themselves.")
    return None


def claude_failure_message(spec: PairSpec | None, stdout: str, stderr: str,
                           fallback: str = "claude CLI failed without a result message", *,
                           preserve_headline: bool = False) -> str:
    """Human result first, shared by one-shots and runtime transport failures.

    2026-10-29: manager verified expired OAuth returns exit 1 + api_error,
    zero usage, and the actionable explanation in result, after long metadata.
    """
    text = _failure_text(stdout, stderr)
    result = _failure_result(stdout)
    if result is None:
        result = _failure_result(stderr)
    billing = _billing_failure(spec, text) if result is None or _failed_result(result) else None
    if billing:
        return f"{billing} The CLI said: {text}"
    login = _login_failure(spec, result)
    if login:
        return login
    if (result is None or _failed_result(result)) and MODEL_UNAVAILABLE_MARKER in text.lower():
        return f"{text}\n{_MODEL_UNAVAILABLE_HELP}"
    if preserve_headline and text:
        return f"{fallback}\nCLI diagnostic: {text}"
    return text or fallback


def _credit_help(name: str) -> str:
    return (f"the API rejected the turn: the Console org's credits are used up. Move '{name}' back "
            f"to the plan with pair_update('{name}', billing=\"plan\") and re-send, or wait for "
            f"next month's credits.")


def _claude_executable() -> str:
    """Locate the claude CLI."""
    env = os.environ.get("CLAUDE_PAIR_CLI_PATH")
    if env:
        return env
    found = shutil.which("claude")
    if found:
        return found
    candidates = [
        Path.home() / ".local" / "bin" / "claude.exe",
        Path.home() / ".local" / "bin" / "claude",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return "claude"


_PERM_CHOICES_CACHE: dict[str, tuple[str, ...]] = {}


def _cli_permission_choices() -> tuple[str, ...]:
    """The ``--permission-mode`` choices the installed CLI advertises in
    ``--help`` (e.g. acceptEdits, auto, bypassPermissions, manual, dontAsk,
    plan on 2.1.258). Empty tuple when it can't be read — callers then fall
    back to the static map. One subprocess per MCP process lifetime."""
    if "choices" in _PERM_CHOICES_CACHE:
        return _PERM_CHOICES_CACHE["choices"]
    choices: tuple[str, ...] = ()
    try:
        out = subprocess.run([_claude_executable(), "--help"], capture_output=True, text=True,
                             timeout=20, stdin=subprocess.DEVNULL, env=claude_env(),
                             **hidden_process_kwargs(console=False)).stdout
        i = out.find("--permission-mode")
        seg = out[i:i + 600] if i >= 0 else ""
        m = re.search(r"choices:\s*(.*?)\)", seg, re.S)
        if m:
            choices = tuple(re.findall(r'"([A-Za-z]+)"', m.group(1)))
    except Exception:
        choices = ()
    _PERM_CHOICES_CACHE["choices"] = choices
    return choices


def _extract_stop_details(result_json: dict) -> dict | None:
    """Find a ``stop_details`` object across plausible envelope locations.

    The CLI's exact passthrough of the API's ``stop_details`` (carrying the
    refusal ``category`` — cyber/bio) isn't repro-verified, so we don't assume
    it's hoisted to the top level. Checks ``stop_details`` at the top, under a
    ``message`` object, and under ``result_meta`` (defensive). Returns the first
    dict found, else ``None`` — callers treat ``None`` as "category unknown",
    which is a clean degrade from the ``stop_reason`` boolean floor.
    """
    for path in (("stop_details",), ("message", "stop_details"),
                 ("result_meta", "stop_details")):
        cur: Any = result_json
        for key in path:
            cur = cur.get(key) if isinstance(cur, dict) else None
            if cur is None:
                break
        if isinstance(cur, dict):
            return cur
    return None


def _select_primary_model(model_usage: dict, requested: str) -> str:
    """Pick the model the turn actually ran on from a multi-key ``modelUsage``.

    The CLI's ``modelUsage`` routinely carries the lightweight helper model
    (``claude-haiku-4-5-*``, used for summaries/titles) alongside the real one,
    and their order is insertion-order — NOT guaranteed to put the main model
    first (verified: the non-stream ``--output-format json`` path listed haiku
    first). ``next(iter(...))`` would mislabel the turn AND read the helper's
    200k context window. Tie-break: (1) the key whose family matches the
    requested family, (2) the key with the largest contextWindow (the real work
    model; the helper has the small window), (3) first key. Falls back to the
    requested id when ``modelUsage`` is empty.
    """
    keys = list(model_usage.keys())
    if not keys:
        return requested
    rf, _ = parse_model_id(requested)
    if rf:
        for k in keys:
            kf, _ = parse_model_id(k)
            if kf == rf:
                return k

    def _cw(k: str) -> int:
        try:
            return int((model_usage.get(k) or {}).get("contextWindow") or 0)
        except (TypeError, ValueError):
            return 0

    return max(keys, key=_cw)


class ClaudeAdapter(PairAdapter):
    backend_name = "claude"
    label = "Claude"
    capabilities = BackendCapabilities(
        steer=True, soft_stop=True, fork=True, rewind=True, handoff_source=True,
        connectors=True, api_billing=True, invoke=True, native_context=True,
        shutdown_survival=True, warm_runtime=True)

    # ---- neutral → native translation ----------------------------------

    @staticmethod
    def cli_model(spec: PairSpec, override: str | None = None) -> str:
        """The ``--model`` value: the bare id plus ``[1m]`` when the pair's
        ``context_window`` is ``"1m"`` (or the override itself carries a
        suffix). v0.13.0: the suffix lives in ``context_window``, never in
        ``spec.model`` — the registry validator strips it on load. Redundant
        on Opus 5 / Fable (1M bare, verified 2026-08-07) and harmless."""
        bare, cw = split_model_tier(override or spec.model)
        if cw == "1m" or spec.context_window == "1m":
            return f"{bare}[1m]"
        return bare

    @staticmethod
    def validate_backend_options(backend_options: dict[str, Any] | None, *,
                                 allow_unknown: bool = False) -> dict[str, Any]:
        """Check (and normalize) a Claude pair's ``backend_options``; raises
        ValueError. ``settings``: a JSON object (dict or JSON string), merged
        with the ultracode key into the one ``--settings`` flag, holding only
        the keys ``_check_settings`` allows. ``args``: a list of raw CLI
        tokens, none of them in ``_MANAGED_FLAGS`` / ``_REFUSED_FLAGS``.

        ``allow_unknown`` is the spawn-time mode: before v0.17.0 a Claude pair
        accepted any keys and ignored them, so a stored unknown key must not
        stop the pair from starting — only the two keys it reads are checked.
        """
        bo = dict(backend_options or {})
        unknown = sorted(set(bo) - set(CLAUDE_BACKEND_OPTION_KEYS))
        if unknown and not allow_unknown:
            raise ValueError(
                f"backend_options {unknown} are not Claude options. Claude takes 'settings' (a "
                f"settings JSON object, passed as --settings) and 'args' (a list of raw CLI args); "
                f"'config' / 'sandbox' / 'approval' / 'network' / 'sandbox_note' are Codex-only "
                f"(a Claude pair already has network access).")
        if "settings" in bo:
            settings = bo["settings"]
            if isinstance(settings, str):
                try:
                    settings = json.loads(settings)
                except ValueError as e:
                    raise ValueError(f"backend_options.settings must be a JSON object: {e}") from None
            if not isinstance(settings, dict):
                raise ValueError("backend_options.settings must be a JSON object (a dict)")
            _check_settings(settings)
            bo["settings"] = settings
        if "args" in bo:
            raw = bo["args"]
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    raw = None
            if not isinstance(raw, list) or not all(isinstance(a, str) for a in raw):
                raise ValueError("backend_options.args must be a list of strings, one CLI token each "
                                 "(e.g. [\"--max-budget-usd\", \"5\"])")
            if raw and not raw[0].startswith("-"):
                # They end every argv: a leading value would become a second
                # prompt (or the prompt, on the stream-json paths).
                raise ValueError(f"backend_options.args must start with a flag (got {raw[0]!r})")
            for token in raw:
                why = _refused_arg(token)
                if why:
                    raise ValueError(f"backend_options.args may not contain {token.split('=', 1)[0]}: {why}.")
            bo["args"] = raw
        return bo

    @staticmethod
    def native_permission(level: str | None) -> str:
        """Neutral level (or any accepted alias) → ``--permission-mode`` value.

        The CLI renamed ``default`` to ``manual`` in 2.1.258 (``--help`` lists
        manual; ``default`` is still accepted but undocumented — verified
        2026-09-07). The installed CLI's own ``--help`` decides which spelling
        we emit for ``read-only``, so neither an older nor a future CLI
        breaks read-only pairs. Cached per process.
        """
        native = CLAUDE_PERMISSION_MAP[normalize_permission(level)]
        if native in ("manual", "default"):
            choices = _cli_permission_choices()
            if choices:
                if "manual" in choices:
                    return "manual"
                if "default" in choices:
                    return "default"
        return native

    # ---- public surface ------------------------------------------------

    def create(self, spec: PairSpec, initial_message: str | None = None) -> CreateResult:
        """Create a new session with pinned config; optionally send the first message.

        Connector selection is a deliberate per-pair opt-in, default none;
        its flags are re-applied on resume. System instructions remain pinned.
        """
        if not spec.session_id:
            spec.session_id = str(uuid.uuid4())

        args = self._common_create_args(spec)
        # Use --print + initial message (or a no-op probe) to actually create the session on disk.
        prompt = initial_message or "Reply with exactly: pair-ready"
        args += ["--print", "--output-format", "json",
                 "--session-id", spec.session_id,
                 "--model", self.cli_model(spec),
                 "--permission-mode", self.native_permission(spec.permission_mode),
                 "-p", prompt]
        args += self._extra_args(spec)

        result_json = self._run_print(args, timeout_seconds=300, pair_name=spec.name, cwd=spec.cwd,
                                      env_spec=spec,
                                      **({"connector_spec": spec} if connectors.effective(spec.mcp_whitelist) else {}))
        return CreateResult(
            name=spec.name,
            session_id=result_json.get("session_id", spec.session_id),
            transcript_path=str(self.transcript_path(spec)) if self.transcript_path(spec) else None,
            initial_response=result_json.get("result"),
            notes=connectors.claude_init_notes(spec.mcp_whitelist, result_json.get("_mcp_servers")),
        )

    def send(self, spec: PairSpec, message: str, *, model: str | None = None,
             effort: str | None = None, permission_mode: str | None = None,
             timeout_seconds: int | None = 300,
             on_event: "callable | None" = None,
             should_stop: "callable | None" = None,
             task_id: str | None = None, note: str | None = None) -> SendResult:
        # v0.25: ``note`` (the manager note) reaches the CLI after the message;
        # the main.log [send] line keeps the caller's text alone.
        # Warm sends are promoted by the runtime only after implicit work ends.
        if not self.session_exists(spec):
            raise SessionMissing(spec.name, spec.session_id)

        # If the caller passed any per-call overrides, fall back to one-shot subprocess
        # (the persistent runtime fixes model/effort/permission_mode at process start).
        # Otherwise use the long-running runtime for the ~3s startup speedup.
        if model is None and effort is None and permission_mode is None:
            from claude_squared.runtime import registry as _runtime_registry
            reg = _runtime_registry()
            rt = reg.get_or_start(spec, self)
            # Cross-process correctness: another MCP subprocess may have written
            # to the session JSONL since we last touched it. A warm runtime holds
            # stale in-memory session state — re-resume it from the up-to-date file.
            # Caller must hold the cross-process pair lock when invoking this path,
            # otherwise the stale-check itself races.
            # v0.12.0: wait out any self-woken turn BEFORE the stale check —
            # the turn is writing the JSONL, which would otherwise read as
            # stale and evict (tree-kill) the pair's in-flight background work.
            # The self-woken turn's close refreshes the watermark (our own
            # write), so the warm runtime is kept; only a genuine foreign write
            # respawns it here. Between turns, background sub-agents can make
            # the CLI append bookkeeping rows (``tools-used``); is_stale absorbs
            # those, since a respawn would kill that same work (v0.23.1).
            # v0.23.4: CLI 2.1.332 added row types the old list didn't know
            # and the respawn killed sub-agents again. is_stale now decides by
            # structure; as a second line, while this runtime has background
            # work out, an append with no conversation row (no turn by anyone)
            # keeps the runtime. A deliberate hedge: today that only covers
            # turn-side rows without chain fields (``api-request*``,
            # ``file-history-*``), which a future CLI might start writing
            # between turns as 2.1.332 did with ``data-flow-records``. Any turn written by another process — another
            # MCP server, an override send's one-shot from this one, a manual
            # resume — still respawns: history must not fork.
            pre_wait_s = rt.wait_for_implicit_idle(timeout_seconds, should_stop)
            # 2026-12-06: an idle pair woken by another session's SendMessage
            # (a peer message) gets the CLI's user row in its JSONL before our
            # reader sees the self-woken turn start on stdout, so a send in
            # that gap read the pair's own turn as a foreign write and the
            # respawn killed its background work. Give our reader a short
            # bound to announce a turn; if it does, wait that turn out — its
            # close takes the rows as ours — and check again. The rows'
            # structure is not trusted (another CLI resuming the same session
            # writes identical ones): only our own reader's word keeps the
            # runtime, and with no announcement the write is foreign. The
            # rows only gate the wait: with no CLI-injected user row among
            # them (appended_cli_wake) there is no wake to wait for, so a
            # plain foreign write respawns at once.
            if rt.is_stale() and rt.appended_cli_wake() and rt.await_own_wake():
                pre_wait_s += rt.wait_for_implicit_idle(timeout_seconds, should_stop)
            if rt.is_stale():
                live = rt.live_background_work()
                if live and not rt.appended_conversation():
                    rt.note_kept_on_stale(live)
                else:
                    reg.evict(spec.name, "the pair's session file was changed outside this "
                                         "runtime (another session or MCP server wrote to it); "
                                         "the runtime was restarted to reload it")
                    rt = reg.get_or_start(spec, self)
            result_json = rt.send(message, timeout_seconds=timeout_seconds,
                                  on_event=on_event, should_stop=should_stop, task_id=task_id,
                                  **({"note": note} if note else {}))
            if pre_wait_s:
                sw = result_json.setdefault("_self_woken", {})
                sw["waited_s"] = float(sw.get("waited_s") or 0.0) + pre_wait_s
            return self._build_send_result(spec, result_json)

        # Resolve the effective effort for this one-shot send: per-call override
        # wins, else fall back to the pinned spec value. Pass --effort only if
        # the resolved value is non-None (haiku has no effort knob).
        eff = effort if effort is not None else spec.effort
        env = self._spawn_env(spec)  # a missing key refuses before the task starts
        from claude_squared.async_tasks import delivery_message, mark_task_executing, was_stopped
        from claude_squared.runtime import (append_send_failed_log_line, append_send_log_line,
                                            append_send_stopped_log_line, refuse_if_shutting_down)
        refuse_if_shutting_down()
        mark_task_executing(task_id)
        # Promoted before the argv is built: pair_queue may have replaced
        # the text while the send waited, and edits are refused from here on.
        delivered = delivery_message(task_id, message)
        args = [
            "--print", "--output-format", "json",
            "--resume", spec.session_id,
            "--model", self.cli_model(spec, model),
        ]
        args += self._fallback_args(spec)
        args += self._mcp_args(spec, permission_mode)
        args += self._settings_args(spec)
        if eff is not None:
            args += ["--effort", eff]
        args += [
            "--permission-mode", self.native_permission(permission_mode or spec.permission_mode),
            "-p", manager_messages.with_note(delivered, note),
        ]
        args += self._extra_args(spec)
        baseline = session_cost_baseline(self.transcript_path(spec))  # what --resume restores
        jsonl_start = _file_size(self.transcript_path(spec))
        # v0.24: the send's main.log line, like the warm runtime's, written
        # only once the --print process ran (a refused or failed spawn
        # delivered nothing). It is stamped with its write time and names the
        # spawn time in its body ("(one-shot, started HH:MM:SS)", 2026-12-11:
        # a spawn-time stamp put an earlier time after later lines). A one-shot turn has
        # no log range of its own (its process writes no main.log), so the
        # line only feeds the Pairs pane's activity list.
        logged: list[datetime] = []

        def _log_send(at: datetime) -> None:
            logged.append(at)
            append_send_log_line(spec.name, task_id, delivered, started=at)
        try:
            result_json = self._run_print(args, timeout_seconds=timeout_seconds,
                                          pair_name=spec.name, cwd=spec.cwd, env_spec=spec, env=env,
                                          on_started=_log_send,
                                          **({"connector_spec": spec} if connectors.effective(spec.mcp_whitelist) else {}))
        except Exception as exc:
            # 2026-12-11: the process ran but failed (CLI error, timeout,
            # unreadable output). The delivered send keeps its line, as a
            # warm send that later fails keeps its own, and one more says it
            # failed — the log no longer reads as if it had worked. A spawn
            # that never ran logged nothing and adds nothing.
            # A stop requested meanwhile makes the task "stopped" (the async
            # worker's rule), so the line says so rather than "failed".
            if logged and task_id and was_stopped(task_id):
                append_send_stopped_log_line(spec.name, task_id, exc)
            elif logged:
                append_send_failed_log_line(spec.name, task_id, exc)
            raise
        if task_id and was_stopped(task_id):
            # The turn ran to its end; the task still reads "stopped", with
            # this reply kept on it (send_stopped_log_line).
            append_send_stopped_log_line(spec.name, task_id)
        if isinstance(result_json, dict) and result_json.get("total_cost_usd") is not None:
            # v0.23.3: a resumed one-shot process reports the session's running total.
            result_json["_turn_cost_usd"] = cost_share(result_json.get("total_cost_usd"), baseline)
        if isinstance(result_json, dict) and compacted_since(self.transcript_path(spec), jsonl_start):
            # A manager note from this or an earlier send may be summarized
            # away: the runner then resets the "told" key (manager_messages).
            result_json["_compacted"] = True
        return self._build_send_result(spec, result_json)

    def compact(self, spec: PairSpec, steering_prompt: str | None = None,
                timeout_seconds: int = 600, should_stop: "callable | None" = None) -> CompactResult:
        """Run /compact natively via stream-json. Returns pre/post token counts.
        ``should_stop`` is accepted for parity with CodexAdapter (a one-shot
        subprocess.run can't be interrupted mid-way here)."""
        cmd = "/compact" if not steering_prompt else f"/compact {steering_prompt}"
        events = self._run_stream_json(spec, [cmd], timeout_seconds=timeout_seconds)

        for ev in events:
            if ev.get("subtype") == "compact_boundary":
                meta = ev.get("compact_metadata", {})
                return CompactResult(
                    name=spec.name,
                    session_id=spec.session_id,
                    pre_tokens=meta.get("pre_tokens", 0),
                    post_tokens=meta.get("post_tokens", 0),
                    duration_ms=meta.get("duration_ms", 0),
                    trigger=meta.get("trigger", "manual"),
                )
        raise CLIError("Compaction did not produce a compact_boundary event")

    def fork(self, spec: PairSpec, sentinel: str, timeout_seconds: int = 300) -> str:
        """Fork the pair's session via native ``--fork-session``; return the new
        session_id. (v0.10.0)

        ``--fork-session`` resumes the existing session but writes to a NEW
        session id, leaving the original untouched, and correctly rewrites the
        copied history's internal id references (verified empirically — far
        safer than hand-copying the JSONL, and future-proof against schema
        drift). ``--print`` requires a turn, so we send one ``sentinel`` turn;
        the caller truncates it back off the new JSONL's tip afterward (see
        ``transcript.find_sentinel_line`` + ``truncate_jsonl_before_line``).
        """
        args = [
            "--print", "--output-format", "json",
            "--resume", spec.session_id, "--fork-session",
            "--model", self.cli_model(spec),
            *self._fallback_args(spec),
            "--permission-mode", self.native_permission(spec.permission_mode),
            "-p", sentinel,
        ]
        args += self._mcp_args(spec)
        args += self._option_args(spec)  # raw args last
        result_json = self._run_print(
            args, timeout_seconds=timeout_seconds, pair_name=spec.name, cwd=spec.cwd, env_spec=spec,
            **({"connector_spec": spec} if connectors.effective(spec.mcp_whitelist) else {})
        )
        new_sid = result_json.get("session_id")
        if not new_sid or new_sid == spec.session_id:
            raise CLIError(
                f"--fork-session did not produce a new session id (got {new_sid!r}); "
                f"the pair's original session is unchanged."
            )
        return new_sid

    def context(self, spec: PairSpec, timeout_seconds: int = 60) -> ContextReport:
        """Invoke /context and parse the markdown response."""
        events = self._run_stream_json(spec, ["/context"], timeout_seconds=timeout_seconds)
        result_text = ""
        model = spec.model
        for ev in events:
            if ev.get("type") == "result" and ev.get("subtype") == "success":
                result_text = ev.get("result", "") or result_text
            if ev.get("type") == "system" and ev.get("subtype") == "init":
                model = ev.get("model", model)
        if not result_text:
            raise CLIError("/context returned no result text")

        used, mx, pct = _parse_context_markdown(result_text)
        return ContextReport(
            name=spec.name,
            session_id=spec.session_id,
            model=model,
            tokens_used=used,
            tokens_max=mx,
            percent=pct,
            raw_markdown=result_text,
        )

    def invoke_skill(self, spec: PairSpec, skill_name: str, args: str | None = None,
                     timeout_seconds: int = 300) -> SendResult:
        """Invoke a skill via /skill-name (works in stream-json)."""
        cmd = f"/{skill_name}"
        if args:
            cmd += f" {args}"
        events = self._run_stream_json(spec, [cmd], timeout_seconds=timeout_seconds)
        # Find the last result event
        result_event = None
        for ev in reversed(events):
            if ev.get("type") == "result":
                result_event = ev
                break
        if not result_event:
            raise CLIError(f"Skill '/{skill_name}' produced no result event")
        return self._build_send_result(spec, result_event)

    def transcript_path(self, spec: PairSpec) -> Path | None:
        cwd = Path(spec.cwd) if spec.cwd else Path.cwd()
        encoded = _encode_cwd_for_project(cwd)
        return claude_home() / "projects" / encoded / f"{spec.session_id}.jsonl"

    def session_exists(self, spec: PairSpec) -> bool:
        p = self.transcript_path(spec)
        return p is not None and p.exists()

    # ---- internals -----------------------------------------------------

    @staticmethod
    def _fallback_args(spec: PairSpec) -> list[str]:
        """``--fallback-model`` args when the pair has one configured, else []."""
        fb = (spec.fallback_model or "").strip()
        return ["--fallback-model", fb] if fb else []

    def _common_create_args(self, spec: PairSpec) -> list[str]:
        """Spawn args for create and the warm runtime. Only --append-system-prompt
        is kept by a resumed session; everything else is re-applied per spawn."""
        args: list[str] = []

        args += self._mcp_args(spec)
        # v0.9.10: Ultracode mode. Anthropic's mechanism is a session settings
        # key (--settings), NOT a --effort value. The CLI rejects --effort
        # ultracode with a warning ("Unknown --effort value 'ultracode'") but
        # silently accepts --settings '{"ultracode": true}'. Verified against
        # CLI 2.1.165 via direct probe; binary strings document the design
        # ("ultracode (xhigh effort plus standing dynamic-workflow
        # orchestration) is active for the session. Set per session via the
        # 'ultracode' settings key"). Pass it alongside any --effort value —
        # ultracode and effort are independent fields in the CLI's data model
        # (binary: ``effortValue:_,ultracode:f``). v0.17.0: merged with
        # backend_options.settings into ONE --settings JSON (_settings_args).
        args += self._settings_args(spec)

        # v0.11.0: automatic fallback when the primary model is overloaded or
        # unavailable (e.g. a subscription/trial-flagged model loses access).
        # ``--fallback-model`` is print-only (all our spawn paths are --print)
        # and re-tries the primary at the start of each user turn. Pinned here
        # so both create() and the persistent runtime (runtime.start, which also
        # calls _common_create_args) inherit it.
        args += self._fallback_args(spec)

        # Workspace dirs → --add-dir (the spawned subprocess's cwd defines the workspace
        # root; --add-dir whitelists additional paths for the auto-mode classifier).
        if spec.cwd:
            args += ["--add-dir", spec.cwd]
        for d in spec.extra_dirs or []:
            args += ["--add-dir", d]

        # System prompt: profile file overrides inline append; both can be combined if profile is full system prompt
        sp_text = self._resolve_system_prompt(spec)
        if sp_text:
            args += ["--append-system-prompt", sp_text]


        # v0.17.0: backend_options.args are NOT here — both callers append
        # more flags, which a raw flag missing its value would swallow
        # (["--system-prompt"] eating --print). They end every argv instead.
        return args

    def _mcp_args(self, spec: PairSpec, permission_mode: str | None = None) -> list[str]:
        args = connectors.claude_args(
            spec.mcp_whitelist, permission_mode or spec.permission_mode, spec.cwd, spec.allowed_tools,
        )
        # Reapplying disallow flags on resume must retain headless exclusions.
        for tool in HEADLESS_INCOMPATIBLE_TOOLS:
            args += ["--disallowed-tools", tool]
        # Claude in Chrome drives the user's real, signed-in Chrome, and
        # --strict-mcp-config doesn't stop it. The 2.1.295 binary decides it
        # from --chrome / --no-chrome first, then CLAUDE_CODE_ENABLE_CFC in the
        # environment a pair inherits, then (interactive sessions only)
        # claudeInChromeDefaultEnabled — so --no-chrome settles it for every
        # pair whose mcp_whitelist doesn't name it (third review of ac6d2c4).
        # The flag is in the 2.1.258 and 2.1.280 binaries too.
        if not connectors.chrome_selected(spec.mcp_whitelist):
            args.append("--no-chrome")
        # v0.18.0: the API key file is never readable through the Read tool,
        # on any pair. A scoped rule leaves the tool list (and with it the
        # prompt cache) unchanged.
        args += ["--disallowed-tools", key_file_deny_rule()]
        # v0.17.0: the pair's own removals ride with the connector flags, so
        # every spawn path (runtime, override send, compact, fork, /context)
        # sends the same tool list — a different list on one path would miss
        # the prompt cache for the whole context — and a pair_update applies
        # at the next spawn without a pair_clear.
        for tool in self.disallowed_tools(spec):
            args += ["--disallowed-tools", tool]
        return args

    @staticmethod
    def disallowed_tools(spec: PairSpec) -> list[str]:
        """The pair's ``disallowed_tools``: stripped, de-duplicated in order,
        minus the headless exclusions ``_mcp_args`` already passes."""
        out: list[str] = []
        for tool in spec.disallowed_tools or []:
            tool = str(tool).strip()
            if tool and tool not in out and tool not in HEADLESS_INCOMPATIBLE_TOOLS:
                out.append(tool)
        return out

    @classmethod
    def _claude_options(cls, spec: PairSpec) -> dict[str, Any]:
        """The pair's validated ``backend_options`` (spawn-time mode). A
        malformed ``settings`` / ``args`` refuses the spawn: silently dropping
        them could drop a permission rule the user put in ``settings``."""
        try:
            return cls.validate_backend_options(spec.backend_options, allow_unknown=True)
        except ValueError as e:
            raise PairError(f"pair '{spec.name}' has unusable backend_options: {e}. "
                           f"Fix it with pair_update(name='{spec.name}', backend_options=...).") from None

    def _settings_args(self, spec: PairSpec) -> list[str]:
        """ONE ``--settings`` JSON: backend_options.settings plus the ultracode
        key. Keys sorted so the same config always yields the same argument
        (ultracode alone is still ``{"ultracode": true}``, as before v0.17)."""
        merged = dict(self._claude_options(spec).get("settings") or {})
        if spec.ultracode:
            merged["ultracode"] = True
        return ["--settings", json.dumps(merged, sort_keys=True)] if merged else []

    def _extra_args(self, spec: PairSpec) -> list[str]:
        """backend_options.args, verbatim. Every spawn path puts them LAST, so
        a raw flag missing its value can't consume one of the pair's own."""
        return list(self._claude_options(spec).get("args") or [])

    def _option_args(self, spec: PairSpec) -> list[str]:
        """Settings + raw args, for the fork and stream-json paths whose argv
        ends with the tool scope. v0.17.0: ultracode used to reach only
        create and the runtime."""
        return self._settings_args(spec) + self._extra_args(spec)

    def _resolve_system_prompt(self, spec: PairSpec) -> str | None:
        parts = []
        if spec.profile_name:
            profile_path = profiles_dir() / f"{spec.profile_name}.md"
            if profile_path.exists():
                parts.append(profile_path.read_text(encoding="utf-8").strip())
        if spec.system_prompt_append:
            parts.append(spec.system_prompt_append.strip())
        return "\n\n".join(parts) if parts else None

    @staticmethod
    def _spawn_env(spec: PairSpec | None) -> dict[str, str]:
        """claude_env for this pair's billing (plan when there's no spec)."""
        return claude_env(spec.billing if spec is not None else "plan")

    def _run_print(self, args: list[str], *, timeout_seconds: int, pair_name: str,
                   cwd: str | None = None, connector_spec: PairSpec | None = None,
                   env_spec: PairSpec | None = None, env: dict[str, str] | None = None,
                   on_started: Callable[[datetime], None] | None = None) -> dict:
        """``on_started(spawned_at)`` (v0.24) runs once the child has run —
        subprocess.run returned or timed out — and never when the spawn
        failed. subprocess.run has no post-spawn hook, so it runs after the
        child; ``spawned_at`` keeps the moment it started. Must not raise."""
        from claude_squared.claude_handoff import guard
        guard(pair_name)
        cli = _claude_executable()
        if env is None:
            env = self._spawn_env(env_spec)
        if connector_spec is not None and connectors.effective(connector_spec.mcp_whitelist):
            args = list(args)
            i = args.index("--output-format")
            args[i + 1] = "stream-json"
            args.insert(i + 2, "--verbose")  # not appended: raw args stay last
        full = [cli] + args
        spawned_at = datetime.now()
        try:
            proc = subprocess.run(
                full,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout_seconds,
                check=False,
                cwd=cwd,
                env=env,
                **hidden_process_kwargs(),
            )
        except subprocess.TimeoutExpired as e:
            if on_started is not None:
                on_started(spawned_at)  # it ran (and was killed): the prompt was delivered
            raise CommandTimeout(pair_name, timeout_seconds) from e
        if on_started is not None:
            on_started(spawned_at)

        stdout_txt = proc.stdout.decode("utf-8", errors="replace")
        stderr_txt = proc.stderr.decode("utf-8", errors="replace")
        terminal = _failure_result(stdout_txt) or _failure_result(stderr_txt)
        if proc.returncode != 0 or (terminal is not None and _failed_result(terminal)):
            raise CLIError(claude_failure_message(env_spec, stdout_txt, stderr_txt), exit_code=proc.returncode)
        try:
            if connector_spec is not None and connectors.effective(connector_spec.mcp_whitelist):
                events = []
                for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        events.append(event)
                self._attach_mcp_init(events)
                for event in reversed(events):
                    if event.get("type") == "result":
                        return event
                raise CLIError("claude CLI stream contained no result event")
            return json.loads(proc.stdout.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as e:
            raise CLIError(
                f"could not parse claude CLI JSON output: {e}",
                stderr=_failure_text(stdout_txt, stderr_txt),
                exit_code=proc.returncode,
            )

    def _run_stream_json(self, spec: PairSpec, messages: list[str], *,
                         timeout_seconds: int) -> list[dict]:
        """Run a stream-json subprocess that pushes the given user messages in order."""
        from claude_squared.claude_handoff import guard
        guard(spec.name)
        baseline = session_cost_baseline(self.transcript_path(spec))  # what --resume restores
        cli = _claude_executable()
        args = [cli, "--print", "--verbose",
                "--resume", spec.session_id,
                "--model", self.cli_model(spec),
                *self._fallback_args(spec),
                "--permission-mode", self.native_permission(spec.permission_mode),
                "--input-format", "stream-json",
                "--output-format", "stream-json"]
        args += self._mcp_args(spec)
        args += self._option_args(spec)  # raw args last

        stdin_payload = "\n".join(
            json.dumps({"type": "user", "message": {"role": "user", "content": m}})
            for m in messages
        ) + "\n"

        env = self._spawn_env(spec)
        try:
            proc = subprocess.run(
                args,
                input=stdin_payload.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout_seconds,
                check=False,
                cwd=spec.cwd,
                env=env,
                **hidden_process_kwargs(),
            )
        except subprocess.TimeoutExpired as e:
            raise CommandTimeout(spec.name, timeout_seconds) from e

        stdout_txt = proc.stdout.decode("utf-8", errors="replace")
        stderr_txt = proc.stderr.decode("utf-8", errors="replace")
        terminal = _failure_result(stdout_txt) or _failure_result(stderr_txt)
        if proc.returncode != 0 or (terminal is not None and _failed_result(terminal)):
            raise CLIError(claude_failure_message(spec, stdout_txt, stderr_txt), exit_code=proc.returncode)

        events: list[dict] = []
        for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        if connectors.effective(spec.mcp_whitelist):
            self._attach_mcp_init(events)
        # v0.18.0: compaction and pair_invoke spend counts too. v0.23.3: the
        # last result's total includes every earlier process of the session
        # (restored on --resume), so book only the step over the baseline.
        booked, running = 0.0, baseline
        for event in events:
            if event.get("type") != "result":
                continue
            try:
                total = float(event.get("total_cost_usd") or 0.0)
            except (TypeError, ValueError):
                total = 0.0
            # Each result's own step, so a reply built from it (pair_invoke)
            # shows its cost, not the session's running total.
            event["_turn_cost_usd"] = step = cost_share(total, running)
            booked += step
            if total > 0:
                running = total
        if booked > 0:
            book_cost(spec.name, booked, spec.billing)
        return events

    @staticmethod
    def _attach_mcp_init(events: list[dict]) -> None:
        init = next((event for event in reversed(events)
                     if event.get("type") == "system" and event.get("subtype") == "init"
                     and not event.get("parent_tool_use_id")), {})
        for event in events:
            if event.get("type") == "result":
                event["_mcp_servers"] = init.get("mcp_servers")

    def _read_last_turn_context_fill(self, spec: PairSpec) -> int | None:
        """Compute true 'context fill' by reading the LAST assistant message's
        ``usage`` field from the session JSONL.

        Why: the stream-json ``result`` event's usage sums every sub-call within
        a multi-step agentic turn (thinking → tool_use → tool_result → thinking …),
        so a 3-step turn at ~40k each reports 120k cumulatively. That's correct
        for billing but wrong as a "% of context window used" indicator — the
        prompt never actually exceeded 40k.

        Returns ``input_tokens + cache_creation_input_tokens + cache_read_input_tokens``
        for the last assistant message that has a usage block, or ``None`` if the
        JSONL is missing or has no parseable usage (e.g. brand-new session).
        Caller falls back to the result-event sum on None.
        """
        try:
            p = self.transcript_path(spec)
        except Exception:
            return None
        if not p or not p.exists():
            return None
        last_total: int | None = None
        try:
            with open(p, "r", encoding="utf-8") as f:
                for raw in f:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        ev = json.loads(raw)
                    except Exception:
                        continue
                    if ev.get("type") != "assistant":
                        continue
                    u = (ev.get("message") or {}).get("usage")
                    if not isinstance(u, dict):
                        continue
                    last_total = (u.get("input_tokens", 0)
                                  + u.get("cache_creation_input_tokens", 0)
                                  + u.get("cache_read_input_tokens", 0))
        except Exception:
            return None
        return last_total

    def read_resolved_model(self, spec: PairSpec) -> str | None:
        path = self.transcript_path(spec)
        last = None
        try:
            if path is None:
                return None
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict) or event.get("parent_tool_use_id"):
                        continue
                    message = event.get("message") or {}
                    model = message.get("model") if isinstance(message, dict) else None
                    if event.get("type") == "assistant" and isinstance(model, str) and model != "<synthetic>":
                        last = model
                    elif event.get("type") == "system" and event.get("subtype") == "init":
                        last = event.get("model") or last
        except OSError:
            pass
        return last

    def _build_send_result(self, spec: PairSpec, result_json: dict) -> SendResult:
        usage = result_json.get("usage", {}) or {}
        denials = [PermissionDenial(**d) for d in result_json.get("permission_denials", []) or []]
        model_usage = result_json.get("modelUsage", {}) or {}
        # Robust primary-model pick (NOT next(iter(...)) — modelUsage carries the
        # haiku helper too, in nondeterministic order). See _select_primary_model.
        model_used = result_json.get("_resolved_model") or _select_primary_model(model_usage, spec.model)
        if not model_usage and not result_json.get("_resolved_model"):
            # One-shot sends do not use the runtime's event reader. The session
            # transcript records the served model even when modelUsage is absent.
            model_used = self.read_resolved_model(spec) or model_used
        # Prefer the CLI-reported window (authoritative — correctly reports 1M
        # for million-context models). Fall back only when it's absent: infer 1M
        # for 1m-variant model names (substring), else the standard 200k. Keeps
        # the context-fill % honest on million-context pairs even if a future
        # CLI omits contextWindow from modelUsage.
        ctx_window = model_usage.get(model_used, {}).get("contextWindow")
        window_source = "reported" if ctx_window else "estimated"
        if not ctx_window:
            from claude_squared.models import default_claude_window
            ctx_window = default_claude_window(model_used or spec.model, spec.context_window)
        # True context fill = the LAST assistant sub-call's prompt size, NOT the
        # cumulative across the agentic loop. The stream-json `result` event's
        # usage block sums every sub-call's input — useful for billing but
        # misleading as "context fill" (a turn with 3 tool_uses sums to 3× the
        # actual context size). Read the last assistant block's usage from the
        # JSONL for the accurate "how close to overflow" number.
        true_fill = self._read_last_turn_context_fill(spec)
        if true_fill is not None:
            used = true_fill
        else:
            used = (usage.get("input_tokens", 0)
                    + usage.get("cache_creation_input_tokens", 0)
                    + usage.get("cache_read_input_tokens", 0))
        pct = (used / ctx_window * 100) if ctx_window else 0.0
        warning = None
        if pct >= STRONG_WARNING_THRESHOLD * 100:
            warning = (f"{_fmt_tokens(used)}/{_fmt_tokens(ctx_window)} ({pct:.0f}%). "
                       f"STRONGLY consider pair_compact('{spec.name}') — context near limit.")
        elif pct >= WARNING_THRESHOLD * 100:
            warning = (f"{_fmt_tokens(used)}/{_fmt_tokens(ctx_window)} ({pct:.0f}%). "
                       f"Consider pair_compact('{spec.name}') to free context. "
                       f"Optionally pass a custom steering prompt focused on conversation "
                       f"arc + binding rules + in-flight state.")

        scope = result_json.get("_log_scope") or {}
        # v0.12.0: injected by runtime.send() — self-woken turns that completed
        # since the previous send + how long this send queued behind one.
        self_woken = result_json.get("_self_woken") or {}
        waited = self_woken.get("waited_s")
        waited_s = float(waited) if (waited and float(waited) >= 0.5) else None

        # v0.11.0 model-handling hardening — all three are None on a normal turn.
        #
        # (a) Silent model substitution: the CLI served a different model than the
        #     pair requested. This is the UNIFYING signal for "the model changed
        #     under you" — a safety downgrade (fable → opus-4-8 on a cyber/bio
        #     classifier trip), --fallback-model kicking in on overload/trial-loss,
        #     or a capacity fallback. Detected purely from served-vs-requested, so
        #     it catches all three regardless of cause. The haiku helper in
        #     modelUsage does NOT false-trigger: _select_primary_model already
        #     resolved model_used to the requested family when present.
        model_substitution = model_substitution_note(spec.model, model_used)
        #
        # (b) Content-safety block/refusal. The documented signal (Anthropic API)
        #     is stop_reason=='refusal' with stop_details.category in {cyber, bio}
        #     — exactly the classifier in play. Displayed generically; the exact
        #     CLI passthrough of stop_details isn't repro-verified (reproducing a
        #     real cyber/bio block is off-limits), so we surface what's present
        #     and let the human interpret rather than hard-matching values.
        stop_reason = result_json.get("stop_reason")
        api_err = result_json.get("api_error_status")
        login_failure = _login_failure(spec, result_json)
        safety_signal: str | None = None
        safety_kind: str | None = None
        if stop_reason == "refusal":
            # The ONLY genuine safety event of the three — earns the safety
            # banner. stop_details location isn't repro-verified, so probe a few
            # plausible spots rather than only the top level (else the cyber/bio
            # category enrichment would be silently unreachable wherever the CLI
            # nests it). The stop_reason boolean is the floor; category is bonus.
            details = _extract_stop_details(result_json)
            cat = details.get("category") if isinstance(details, dict) else None
            expl = details.get("explanation") if isinstance(details, dict) else None
            parts = ["content-safety REFUSAL (stop_reason='refusal')"]
            if cat:
                parts.append(f"category={cat}")
            if expl:
                parts.append(str(expl)[:240])
            safety_signal = " — ".join(parts)
            safety_kind = "refusal"
        elif (spec.billing == "api" and (result_json.get("is_error") or api_err)
              and _CREDIT_RE.search(result_json.get("result") or "")):
            # v0.18.0: the Console org's credits ran out. Only an ERROR of an
            # API-billed pair — an answer quoting the text must not read as one.
            safety_signal = (f"{_credit_help(spec.name)} The API said: "
                             f"{(result_json.get('result') or '').strip()[:160]!r}")
            safety_kind = "credit_exhausted"
        elif (spec.billing == "api" and (result_json.get("is_error") or api_err)
              and _WORKSPACE_REQUIRED_RE.search(result_json.get("result") or "")):
            safety_signal = (f"{_workspace_help(spec.name)} The API said: "
                             f"{(result_json.get('result') or '').strip()[:160]!r}")
            safety_kind = "api_key_rejected"
        elif (spec.billing == "api" and (result_json.get("is_error") or api_err)
              and _INVALID_KEY_RE.search(result_json.get("result") or "")):
            # Otherwise it reads as a transient API error ("retry usually
            # resolves it") — a bad key never does.
            safety_signal = (f"{_key_rejected_help(spec.name)} The API said: "
                             f"{(result_json.get('result') or '').strip()[:160]!r}")
            safety_kind = "api_key_rejected"
        elif login_failure:
            safety_signal = login_failure
            safety_kind = "error"
        elif _USAGE_LIMIT_RE.search(result_json.get("result") or ""):
            # v0.12.0: the CLI reports a usage-limit hit as subtype SUCCESS with
            # the limit notice as the result text (observed on par6, 2026-08-22:
            # each background sub-agent completion woke the pair, which hit the
            # limit and "succeeded" with "You've hit your session limit · resets
            # 2pm"). Nobody was told. Labeled distinctly — it's neither a safety
            # event nor transient in the retry-now sense.
            safety_signal = (
                f"usage limit reached — the CLI returned the limit notice as this "
                f"turn's result: {(result_json.get('result') or '').strip()[:160]!r}"
            )
            safety_kind = "usage_limit"
        elif MODEL_UNAVAILABLE_MARKER in (result_json.get("result") or "").lower():
            # PERMANENT, not transient: the model was pulled / access lost (the
            # stream-json path returns this as a result event with api_error_status
            # 404 + this text + empty modelUsage). Must NOT read as "retry resolves
            # it" (it won't) — give the switch-model / set-fallback guidance.
            safety_signal = _MODEL_UNAVAILABLE_HELP
            safety_kind = "model_unavailable"
        elif api_err:
            # NOT a safety event — a transient API error (overload/rate-limit).
            # Labeled "error" so _fmt_send_result renders it as abnormal-not-block.
            safety_signal = (
                f"API error status ({api_err}) — most likely a transient overload "
                f"or rate-limit; retry usually resolves it (not a safety block)"
            )
            safety_kind = "error"
        elif result_json.get("is_error") and stop_reason not in (
            None, "end_turn", "tool_use", "stop_sequence", "max_tokens"
        ):
            safety_signal = (
                f"the turn ended with is_error and stop_reason={stop_reason!r} "
                f"(abnormal completion; not necessarily a safety block)"
            )
            safety_kind = "error"
        # Keep the raw stop_reason for transparency when it's not a normal finish.
        stop_reason_kept = stop_reason if stop_reason not in (None, "end_turn") else None
        try:
            api_calls = int(result_json.get("num_turns") or 0)
        except (TypeError, ValueError):
            api_calls = 0
        refused_outright = (safety_kind in ("credit_exhausted", "api_key_rejected")
                            and api_calls <= 1)

        return SendResult(
            name=spec.name,
            response=login_failure or result_json.get("result", ""),
            session_id=result_json.get("session_id", spec.session_id),
            model_used=model_used,
            # v0.18.0: a warm runtime's total_cost_usd is a running total for
            # the process; its reader puts this turn's share in _turn_cost_usd.
            # A one-shot process reports its own (single-turn) total.
            # A turn the API refused outright (no credits, rejected key) costs
            # nothing; one that ran out partway keeps what it spent before.
            cost_usd=(0.0 if refused_outright
                      else result_json["_turn_cost_usd"] if result_json.get("_turn_cost_usd") is not None
                      else result_json.get("total_cost_usd", 0.0)),
            duration_ms=result_json.get("duration_ms", 0),
            permission_denials=denials,
            context=ContextStatus(tokens_used=used, tokens_max=ctx_window, percent=pct,
                                  warning=warning, window_source=window_source),
            cache_read_tokens=usage.get("cache_read_input_tokens", 0),
            log_path=scope.get("log_path"),
            log_line_start=scope.get("start_line"),
            log_line_end=scope.get("end_line"),
            subagent_logs=scope.get("subagent_logs") or [],
            model_substitution=model_substitution,
            safety_signal=safety_signal,
            safety_kind=safety_kind,
            stop_reason=stop_reason_kept,
            background_launches=list(scope.get("background_launches") or []),
            background_launch_ids=list(scope.get("background_launch_ids") or []) or None,
            earlier_responses=list(result_json.get("_earlier_responses") or []) or None,
            self_woken_completed=list(self_woken.get("completed") or []),
            self_woken_waited_s=waited_s,
            terminal_reason=result_json.get("terminal_reason"),
            backend="claude",
            billing=spec.billing,  # v0.18.0: self-woken turns' footers show API cost too
            notes=connectors.claude_init_notes(spec.mcp_whitelist, result_json.get("_mcp_servers"))
            # v0.25: the reply may be another turn's (runtime.ATTRIBUTION_NOTE).
            + ([result_json["_attribution_note"]] if result_json.get("_attribution_note") else []),
            compacted=bool(result_json.get("_compacted")),
        )


def _fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}k"
    return str(n)


# v0.12.0: the CLI's usage-limit notice, returned as a SUCCESS result's text.
# Observed: "You've hit your session limit · resets 2pm (Europe/London)". The
# middle is left loose ("weekly", "usage", ...) — the exact wording isn't
# contractual. Case-insensitive; tolerates a straight or curly apostrophe.
_USAGE_LIMIT_RE = re.compile(r"you[’']?ve hit your [a-z ]{0,30}limit", re.IGNORECASE)

CONTEXT_TOKEN_RE = re.compile(r"\*\*Tokens:\*\*\s*([\d.]+)([kKmM]?)\s*/\s*([\d.]+)([kKmM]?)\s*\((\d+)%\)")


def _parse_context_markdown(text: str) -> tuple[int, int, float]:
    """Parse '**Tokens:** 36.6k / 200k (18%)' from /context output."""
    m = CONTEXT_TOKEN_RE.search(text)
    if not m:
        return (0, 200_000, 0.0)
    used = _parse_number(m.group(1), m.group(2))
    mx = _parse_number(m.group(3), m.group(4))
    pct = float(m.group(5))
    return (used, mx, pct)


def _parse_number(num_str: str, suffix: str) -> int:
    n = float(num_str)
    if suffix.lower() == "k":
        n *= 1_000
    elif suffix.lower() == "m":
        n *= 1_000_000
    return int(n)
