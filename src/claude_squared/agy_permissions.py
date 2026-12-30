"""The antigravity permission-level policy: a pure decision per ACP permission request."""
from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatch
import re

from claude_squared.agy_paths import PathRejected, within, canonical, is_credential

CONSTRAINED = ("read-only", "plan", "workspace")
PATH_TOOLS = ("read_file", "write_file", "edit_file")
EDIT_TOOLS = ("write_file", "edit_file")
ENFORCEABLE = ("write_file", "edit_file", "run_command")
PATH_KEYS = ("Path", "TargetFile", "AbsolutePath", "FilePath")
_ENTRY = re.compile(r"([A-Za-z_][\w.-]*)(?:\((.*)\))?", re.S)


@dataclass(frozen=True)
class Facts:
    level: str
    cwd: str
    extra_dirs: tuple[str, ...] = ()
    own_dirs: tuple[str, ...] = ()
    sandboxed: bool = False
    gated_version: bool = False
    version: str = "unknown"
    allowed_tools: tuple[str, ...] = ()
    disallowed_tools: tuple[str, ...] = ()
    home: str = ""
    appdata: str | None = None


@dataclass(frozen=True)
class Decision:
    allow: bool
    reason: str
    tool: str
    target: str | None
    outside: bool = False
    unsandboxed: bool = False


def _name(tool_call: dict) -> str:
    name = tool_call.get("name") if isinstance(tool_call, dict) else None
    return name if isinstance(name, str) and name else "?"


def _raw(tool_call: dict) -> dict:
    raw = tool_call.get("rawInput") if isinstance(tool_call, dict) else None
    return raw if isinstance(raw, dict) else {}


def _mcp_subject(raw: dict) -> str | None:
    server, tool = raw.get("ServerName"), raw.get("ToolName")
    return f"{server}/{tool}" if isinstance(server, str) and isinstance(tool, str) else None


def describe(tool_call: dict) -> tuple[str, str | None]:
    name, raw = _name(tool_call), _raw(tool_call)
    if name == "run_command":
        target = raw.get("CommandLine")
    elif name == "call_mcp_tool":
        target = _mcp_subject(raw)
    else:
        target = next((raw[k] for k in PATH_KEYS if isinstance(raw.get(k), str)), None)
        locations = tool_call.get("locations") if isinstance(tool_call, dict) else None
        if target is None and isinstance(locations, list) and locations and isinstance(locations[0], dict):
            target = locations[0].get("path")
    return name, target[:200] if isinstance(target, str) else None


def _arguments(tool_call: dict, keys) -> dict:
    """The authoritative arguments: ``rawInput``, a dict. Live frames
    (agy 1.6.6) repeat them as ``args``; when present it must be a dict
    that agrees on every key the policy reads. Else PathRejected."""
    raw = tool_call.get("rawInput")
    if not isinstance(raw, dict):
        raise PathRejected("missing or malformed arguments")
    if "args" in tool_call:
        args = tool_call["args"]
        if not isinstance(args, dict) or any(args.get(k) != raw.get(k) for k in keys):
            raise PathRejected("arguments and args disagree")
    return raw


def _target(tool_call: dict) -> str:
    """The one canonical file a path tool names, or PathRejected. Exactly
    one path argument, a non-empty string; ``locations`` and diff content,
    when present, must name the same file."""
    raw = _arguments(tool_call, PATH_KEYS)
    named = [k for k in PATH_KEYS if k in raw]
    if len(named) != 1:
        raise PathRejected("no target path" if not named else "more than one path argument")
    if not isinstance(raw[named[0]], str) or not raw[named[0]].strip():
        raise PathRejected(f"malformed {named[0]}")
    candidates = [raw[named[0]]]
    locations = tool_call.get("locations") or []
    content = tool_call.get("content") or []
    if not isinstance(locations, list) or not isinstance(content, list):
        raise PathRejected("malformed locations")
    for loc in locations:
        if not isinstance(loc, dict) or not isinstance(loc.get("path"), str):
            raise PathRejected("malformed locations")
        candidates.append(loc["path"])
    for item in content:
        if isinstance(item, dict) and item.get("type") == "diff":
            if not isinstance(item.get("path"), str):
                raise PathRejected("malformed diff content")
            candidates.append(item["path"])
    found = {canonical(c) for c in candidates}
    if len(found) > 1:
        raise PathRejected("locations and arguments name different files")
    return found.pop()


def _roots(facts: Facts) -> list[str]:
    roots = []
    for root in (facts.cwd, *facts.extra_dirs, *facts.own_dirs):
        try:
            roots.append(canonical(root))
        except PathRejected:
            pass  # a root we can't canonicalise contains nothing
    return roots


def flags(facts: Facts, tool_call: dict) -> tuple[bool, bool]:
    name, raw = _name(tool_call), _raw(tool_call)
    outside = False
    if name in EDIT_TOOLS:
        try:
            target = _target(tool_call)
            outside = not any(within(root, target) for root in _roots(facts))
        except PathRejected:
            outside = True  # an edit we can't place is flagged, not trusted
    # Anything but an explicit False (or absence) counts: the flag errs towards showing.
    unsandboxed = name == "run_command" and raw.get("BypassSandbox", False) is not False
    return outside, unsandboxed


def _parse(entry) -> tuple[str, str | None] | None:
    m = _ENTRY.fullmatch(entry.strip()) if isinstance(entry, str) else None
    return (m[1], m[2]) if m else None


def _matching(entries, name: str, tool_call: dict, path: str | None, auto: bool) -> str | None:
    """The first `name` or `name(glob)` entry that matches this call."""
    raw = _raw(tool_call)
    subject = {"run_command": raw.get("CommandLine"), "call_mcp_tool": _mcp_subject(raw)}.get(name, path)
    for entry in entries:
        parsed = _parse(entry)
        if not parsed or parsed[0] != name:
            continue
        glob = parsed[1]
        if glob is None:
            if not (auto and name == "call_mcp_tool"):  # MCP needs server/tool named in auto
                return entry
        elif isinstance(subject, str) and fnmatch(subject, glob):  # fnmatch: case-insensitive on Windows
            return entry
    return None


def decide(facts: Facts, tool_call: dict) -> Decision:
    tool_call = tool_call if isinstance(tool_call, dict) else {}
    name, shown = describe(tool_call)
    outside, unsandboxed = flags(facts, tool_call)

    def verdict(allow: bool, reason: str) -> Decision:
        return Decision(allow, reason, name, shown, outside, unsandboxed)

    level = facts.level
    if level == "unrestricted":
        return verdict(True, "unrestricted level")
    path = None
    if name in PATH_TOOLS:
        try:
            path = _target(tool_call)
        except PathRejected as e:
            if level != "auto":
                return verdict(False, str(e))
    if level == "auto":
        entry = _matching(facts.allowed_tools, name, tool_call, path, auto=True)
        if entry and (name not in PATH_TOOLS or path):
            return verdict(True, f"allowed_tools: {entry}")
        return verdict(False, "escalated by agy's auto mode; not in allowed_tools")
    if level not in CONSTRAINED:
        return verdict(False, f"unknown level {level!r}")
    if name not in (*PATH_TOOLS, "run_command", "call_mcp_tool"):
        return verdict(False, "unknown tool")
    entry = _matching(facts.disallowed_tools, name, tool_call, path, auto=False)
    if entry:
        return verdict(False, f"disallowed_tools: {entry}")
    if name == "call_mcp_tool":
        return verdict(False, f"MCP tools are denied at {level}")
    if name == "run_command":
        try:
            raw = _arguments(tool_call, ("CommandLine", "BypassSandbox"))
        except PathRejected as e:
            return verdict(False, f"malformed command arguments ({e})")
        return verdict(*_command(facts, raw))
    if is_credential(path, facts.home, facts.appdata):
        return verdict(False, "credential location")
    if name in EDIT_TOOLS and level != "workspace":
        return verdict(False, "read-only level")
    if any(within(root, path) for root in _roots(facts)):
        return verdict(True, "inside the workspace")
    return verdict(False, "outside the workspace")


def _command(facts: Facts, raw) -> tuple[bool, str]:
    line = raw.get("CommandLine") if isinstance(raw, dict) else None
    if not isinstance(line, str) or not line.strip():
        return False, "malformed command arguments"
    bypass = raw.get("BypassSandbox", False)
    if bypass is True:
        return False, "BypassSandbox requested"
    if bypass is not False:
        return False, "malformed command arguments"
    if not facts.sandboxed:
        return False, "not a sandboxed process"
    if not facts.gated_version:
        return False, f"agy {facts.version} hasn't passed the sandbox gates"
    return True, "sandboxed command"


def check_disallowed(level: str, entries) -> list[str]:
    entries = [e if isinstance(e, str) else repr(e) for e in entries]
    if level not in CONSTRAINED:
        return entries
    return [e for e in entries if (_parse(e) or ("",))[0] not in ENFORCEABLE]
