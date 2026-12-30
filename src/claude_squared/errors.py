"""Custom exceptions raised by the pair MCP. All map to actionable error messages."""


class PairError(Exception):
    """Base for all pair MCP errors."""


class TaskStopped(PairError):
    """A queued operation was cancelled before backend execution."""


# v0.18.0 (Incident 2026-10-04, fix A): a send that had not started when the
# MCP server began shutting down. Stored bare (async_tasks supervision
# prefixes) so every reader shows the same words.
NOT_DELIVERED_PREFIX = "NOT DELIVERED — "
NOT_DELIVERED_MESSAGE = (NOT_DELIVERED_PREFIX
                         + "the MCP server shut down before this send ran; re-send it.")


# pair_queue(cancel=True): the error of a queued send dropped before it was
# delivered. Status "stopped", so wait.py and the auto-watch hook report it
# like any stop.
CANCELLED_WHILE_QUEUED = "cancelled while queued"

# v0.31 pair_queue(send_now=True) whose steer write may have partly reached
# the pair: the queued send is withdrawn (status "stopped") so it can never
# be delivered twice.
SEND_NOW_UNCERTAIN = ("withdrawn from the queue: pair_queue(send_now=True) could not confirm its steer "
                      "was delivered; check pair_log before resending")


class ServerShuttingDown(PairError):
    """The MCP server is exiting: nothing new may spawn (v0.18.0, fix A)."""

    def __init__(self, message: str = NOT_DELIVERED_MESSAGE):
        super().__init__(message)


class BillingError(PairError):
    """An API-billed pair can't spawn: key file missing / malformed, or an
    environment the key must not be mixed with (v0.18.0). Never carries the
    key itself."""


class UnsupportedForBackend(PairError):
    """A tool or option the pair's backend does not support (backend seam,
    release 1 of the Antigravity design). Raised instead of letting a third
    backend fall into a Claude or Codex path; the message names the tool, the
    backend and, when known, the pair and why."""

    def __init__(self, tool: str, backend: str, name: str | None = None, why: str | None = None):
        where = f"{backend} pair '{name}'" if name else f"the {backend} backend"
        super().__init__(f"{tool} is not available for {where}" + (f": {why}" if why else "."))
        self.tool, self.backend, self.name = tool, backend, name


class PairNotFound(PairError):
    def __init__(self, name: str):
        super().__init__(
            f"No pair named '{name}' in registry. "
            f"Use pair_list to see available pairs, or pair_create to make one."
        )
        self.name = name


class PairAlreadyExists(PairError):
    def __init__(self, name: str):
        super().__init__(
            f"A pair named '{name}' already exists. "
            f"Use pair_update to modify it, pair_forget then pair_create to recreate, "
            f"or pick a different name."
        )
        self.name = name


class SessionMissing(PairError):
    def __init__(self, name: str, session_id: str, *, backend: str = "claude", where: str | None = None):
        if backend == "codex":
            # A rollout compressed by the Codex app (.jsonl.zst) or moved by
            # `codex archive` still resolves, so missing means gone.
            body = (f"Pair '{name}' references Codex thread '{session_id}' but its rollout was not found "
                    f"under {where or '~/.codex/sessions'} nor where Codex's state database records it. "
                    f"The thread may have been deleted (codex delete, or in the Codex app).")
            sid = "thread id"
        elif backend != "claude":
            body = (f"Pair '{name}' references {backend} conversation '{session_id}' but it was not found"
                    + (f" under {where}." if where else "."))
            sid = "conversation id"
        else:
            body = (f"Pair '{name}' references session '{session_id}' but its transcript was not found "
                    f"under {where or '~/.claude/projects/'}. The session may have been deleted manually.")
            sid = "session_id"
        super().__init__(
            f"{body} Run pair_forget('{name}') and pair_create to start fresh, or pair_adopt with a valid {sid}."
        )
        self.name = name
        self.session_id = session_id


class CLIError(PairError):
    def __init__(self, message: str, stderr: str | None = None, exit_code: int | None = None):
        body = message
        if exit_code is not None:
            body += f" (exit {exit_code})"
        if stderr:
            body += f"\nstderr: {stderr.strip()[:1000]}"
        super().__init__(body)


class InterruptFailed(CLIError):
    """The native interrupt failed even though cancellation was requested."""


class CommandTimeout(PairError):
    """Raised when ``hard_timeout_seconds`` auto-kills the underlying claude
    operation. NOT raised by sync-wait expiration — that path returns an async
    handle ("still running") rather than failing.

    By the time an agent reads this error, the work IS gone (the subprocess was
    killed). Recovery is to re-fire the same send with a larger or no ceiling.
    """

    def __init__(self, name: str, seconds: int, *, appserver: bool = False):
        if appserver:
            super().__init__(f"Pair '{name}' hit its {seconds}s timeout. The Codex app-server runtime was "
                             "stopped. Check partial work before resending. The next send resumes the thread.")
            self.name, self.seconds = name, seconds
            return
        super().__init__(
            f"Pair '{name}' was auto-killed after {seconds}s by the "
            f"hard_timeout_seconds ceiling — the underlying claude operation "
            f"didn't finish in time. The pair runtime itself is still healthy; "
            f"only this turn was killed. To recover: re-fire the same send with "
            f"a larger hard_timeout_seconds (or omit it / pass None for no "
            f"ceiling — recommended for most uses; long Opus + sub-agent runs "
            f"can legitimately take 30+ minutes)."
        )
        self.name = name
        self.seconds = seconds
