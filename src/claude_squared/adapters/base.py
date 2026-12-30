"""Abstract adapter — implement per CLI backend."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from claude_squared.models import (
    CompactResult,
    ContextReport,
    CreateResult,
    PairSpec,
    SendResult,
)


@dataclass(frozen=True)
class BackendCapabilities:
    """What a backend supports beyond the abstract methods below (backend
    seam, 2026-12-30). The server checks these instead of asking "is this
    Codex?", so a third backend gets a clear ``UnsupportedForBackend`` for
    anything it leaves off rather than a Claude or Codex code path. Every
    flag defaults to False: a new adapter fails closed.

    steer: a follow-up can join a running turn (``pair_send_async``).
    fork / rewind: ``pair_fork`` / ``pair_rewind_points`` + ``pair_rewind``.
    handoff_source: ``pair_handoff`` from this backend.
    connectors: per-pair ``mcp_whitelist``.
    api_billing: ``pair_billing(billing="api")``.
    invoke: ``pair_invoke`` (a slash command or skill as a turn).
    native_context: ``pair_context`` reads the backend's own figure.
    warm_runtime: turns run in a long-lived process registered with the
        runtime registry (``runtime.WarmRuntime``).

    Informational only — nothing dispatches on these yet, so setting one
    grants no behavior (review 2026-12-30); a server that starts relying on
    one must add the check:
    soft_stop: ``pair_stop`` can cancel a turn and keep the process.
    handoff_target: ``pair_handoff`` to this backend (the handoff code
        still names Codex as the only target).
    shutdown_survival: a running turn outlives its MCP server."""

    steer: bool = False
    soft_stop: bool = False
    fork: bool = False
    rewind: bool = False
    handoff_source: bool = False
    handoff_target: bool = False
    connectors: bool = False
    api_billing: bool = False
    invoke: bool = False
    native_context: bool = False
    shutdown_survival: bool = False
    warm_runtime: bool = False


class PairAdapter(ABC):
    """Abstraction over a CLI backend that supports session resume."""

    backend_name: str
    # Shown in replies ("<label> pairs cannot be steered yet").
    label: ClassVar[str] = ""
    capabilities: ClassVar[BackendCapabilities] = BackendCapabilities()

    @classmethod
    def prepare_exclusive_writer(cls, spec: PairSpec, should_stop=None, timeout=None) -> None:
        """Called before the server writes the pair's conversation outside a
        warm runtime this process owns (a one-shot turn, clear, rewind,
        compaction, a respawn with new settings, a hard reset): make this
        process the conversation's only writer across MCP processes. No-op
        by default; Codex retires a foreign app-server runtime here. A warm
        runtime hands over at its own start."""

    def fork(self, spec: PairSpec, sentinel: str | None = None, timeout_seconds: int = 300) -> str:
        """``pair_fork`` (capability ``fork``): a new conversation copied from
        the pair's; returns its id. ``sentinel`` is the prompt a backend
        without a promptless fork may send (Claude), truncated afterwards."""
        from claude_squared.errors import UnsupportedForBackend
        raise UnsupportedForBackend("pair_fork", self.backend_name, spec.name)

    @abstractmethod
    def create(self, spec: PairSpec, initial_message: str | None = None) -> CreateResult:
        ...

    @abstractmethod
    def send(self, spec: PairSpec, message: str, *, model: str | None = None,
             effort: str | None = None, permission_mode: str | None = None,
             timeout_seconds: int = 300) -> SendResult:
        ...

    @abstractmethod
    def compact(self, spec: PairSpec, steering_prompt: str | None = None,
                timeout_seconds: int = 600, should_stop=None) -> CompactResult:
        ...

    @abstractmethod
    def context(self, spec: PairSpec, timeout_seconds: int = 60) -> ContextReport:
        ...

    @abstractmethod
    def invoke_skill(self, spec: PairSpec, skill_name: str, args: str | None = None,
                     timeout_seconds: int = 300) -> SendResult:
        ...

    @abstractmethod
    def transcript_path(self, spec: PairSpec) -> Path | None:
        ...

    @abstractmethod
    def session_exists(self, spec: PairSpec) -> bool:
        ...
