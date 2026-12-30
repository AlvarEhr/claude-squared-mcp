"""Canonical path checks for the antigravity permission handler."""
from __future__ import annotations

import os
from pathlib import PurePath
import re

WINDOWS = os.name == "nt"
_SEPS = r"[/\\]" if WINDOWS else "/"
_SHORT = re.compile(r"~\d")


class PathRejected(ValueError):
    """A path we refuse to reason about; the message is the reason."""


def _split(path: str) -> list[str]:
    return [part for part in re.split(_SEPS, path) if part]


def canonical(path: str) -> str:
    if not isinstance(path, str) or not path.strip():
        raise PathRejected("empty path")
    if "\x00" in path:
        raise PathRejected("NUL in path")
    if WINDOWS and re.match(r"[/\\][A-Za-z]:([/\\]|$)", path):
        path = path[1:]  # agy's /C:/x/y form
    if re.match(r"[/\\]{2}", path):
        raise PathRejected("UNC or device path")
    parts = _split(path)
    if ".." in parts:
        raise PathRejected("'..' component")
    if WINDOWS:
        drive, rest = os.path.splitdrive(path)
        if ":" in rest:
            raise PathRejected("alternate data stream")
        if not drive or rest[:1] not in ("\\", "/"):
            raise PathRejected("relative path")
        # Windows drops trailing dots and spaces, so "x." names x: refuse rather than guess.
        if any(part != "." and part[-1] in ". " for part in parts[1:]):
            raise PathRejected("trailing dot or space in a component")
    elif not path.startswith("/"):
        raise PathRejected("relative path")
    # realpath resolves junctions/symlinks on the existing prefix and keeps the missing tail.
    resolved = os.path.realpath(os.path.normpath(path))
    if WINDOWS and any(_SHORT.search(part) for part in parts):
        long_parts = {part.lower() for part in _split(resolved)}
        if any(_SHORT.search(part) and part.lower() not in long_parts for part in parts):
            raise PathRejected("8.3 short name")
    return os.path.normcase(os.path.normpath(resolved))


def _parts(canon: str) -> tuple[str, ...]:
    return PurePath(canon).parts


def within(root: str, path: str) -> bool:
    """Both already canonical; compares whole components, so C:\\ab isn't inside C:\\a."""
    r, p = _parts(root), _parts(path)
    return p[:len(r)] == r


def contains(root: str, path: str) -> bool:
    try:
        return within(canonical(root), canonical(path))
    except PathRejected:
        return False


def inside_any(roots, path: str) -> bool:
    return any(contains(root, path) for root in roots)


_HOME_TREES = (".gemini", ".claude.json", ".claude/pairs/api_key", ".codex/auth.json", ".ssh", ".aws",
               ".azure", ".config/gcloud", ".docker/config.json", ".netrc", ".git-credentials")


def is_credential(path: str, home: str, appdata: str | None) -> bool:
    """Raises PathRejected if `path` itself is rejected."""
    canon = canonical(path)
    if os.path.basename(canon).lower().startswith(".env"):
        return True
    trees = []
    if home:
        trees += [os.path.join(home, *sub.split("/")) for sub in _HOME_TREES]
        claude = _canonical_or_none(os.path.join(home, ".claude"))
        if claude:
            c, p = _parts(claude), _parts(canon)
            if len(p) > len(c) and p[:len(c)] == c and p[len(c)].lower().startswith(".credentials"):
                return True
    if appdata:
        trees.append(os.path.join(appdata, "Microsoft", "Credentials"))
    return any(within(root, canon) for root in filter(None, map(_canonical_or_none, trees)))


def _canonical_or_none(path: str) -> str | None:
    try:
        return canonical(path)
    except PathRejected:
        return None
