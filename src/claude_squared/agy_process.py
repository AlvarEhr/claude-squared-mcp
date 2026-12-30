"""Own one `agy acp` process and its descendants for a single runtime.

Copied from codex_appserver_process (not shared, by design): a hidden child
in a Windows job object with KILL_ON_JOB_CLOSE, or a POSIX process group.
The graceful close is stdin EOF, sent by the connection's writer thread
(agy exits within 0.2 s and kills its command tree); the job / killpg is
the backstop once the grace period is over.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess

from claude_squared.errors import CLIError
from claude_squared.process_spawn import hidden_process_kwargs

EOF_GRACE = 3.0
# The only flags that differ by level: --sandbox confines approved commands
# at read-only, plan and workspace; unrestricted skips agy's own prompts.
LEVEL_FLAGS = {"read-only": ("--sandbox",), "plan": ("--sandbox",), "workspace": ("--sandbox",),
               "auto": (), "unrestricted": ("--dangerously-skip-permissions",)}


def agy_command() -> list[str]:
    """The agy executable (tests replace this with a fake ACP agent)."""
    exe = shutil.which("agy")
    if not exe:
        raise CLIError("agy not found on PATH. Install the Antigravity CLI and sign in with `agy` once.")
    return [exe]


class _Job:
    """Non-inheritable Windows job. Close the last handle to kill descendants."""

    def __init__(self, process: subprocess.Popen):
        import ctypes as c
        from ctypes import wintypes as w

        class Limits(c.Structure):
            _fields_ = [
                ("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", w.DWORD),
                ("min_ws", c.c_size_t), ("max_ws", c.c_size_t), ("active", w.DWORD),
                ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD),
            ]

        class Extended(c.Structure):
            _fields_ = [("limits", Limits), ("io", c.c_uint64 * 6), ("memory", c.c_size_t * 4)]

        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [w.LPVOID, w.LPCWSTR]
        kernel.CreateJobObjectW.restype = w.HANDLE
        kernel.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        kernel.CloseHandle.argtypes = [w.HANDLE]
        self.kernel = kernel
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        info = Extended()
        info.limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not (kernel.SetInformationJobObject(self.handle, 9, c.byref(info), c.sizeof(info))
                and kernel.AssignProcessToJobObject(self.handle, process._handle)):
            error = c.WinError(c.get_last_error())
            self.close()
            raise error

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


class AgyProcess:
    def __init__(self, cwd: str, level: str):
        # Nothing user-supplied goes on the command line: cwd, extra dirs,
        # model and instructions travel over ACP.
        self.sandboxed = level in ("read-only", "plan", "workspace")
        args = [*agy_command(), "acp", "--disable-telemetry", *LEVEL_FLAGS[level]]
        self.job = None
        self.stdin_owned = False  # set when a connection's writer owns stdin
        try:
            self.proc = subprocess.Popen(args, **hidden_process_kwargs(dict(
                cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=os.name != "nt")))
        except OSError as exc:
            where = f" in {cwd}" if cwd and not os.path.isdir(cwd) else ""
            raise CLIError(f"could not start agy{where}: {exc}") from exc
        if os.name == "nt":
            try:
                self.job = _Job(self.proc)
            except BaseException:
                self.close()
                raise

    def close(self, grace: float = 0.0):
        """Wait up to ``grace`` for the exit the writer's stdin EOF asks for,
        then kill the owned tree. Never closes stdin while a writer owns it:
        that close can wait forever behind a write blocked on a full pipe."""
        if grace and self.proc.poll() is None:
            try:
                self.proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                pass
        if self.job:
            self.job.close()
        elif os.name != "nt":
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        elif self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=10)
        pipes = (self.proc.stdout, self.proc.stderr) if self.stdin_owned else             (self.proc.stdin, self.proc.stdout, self.proc.stderr)
        for pipe in pipes:
            try:
                pipe.close()
            except (OSError, ValueError):
                pass
