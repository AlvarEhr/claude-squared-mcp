"""Own the native Codex process and its descendants for a single runtime."""
from __future__ import annotations

import os
import re
import signal
import subprocess

from claude_squared.adapters import codex as cx


def installed_version():
    try:
        version = cx.run_codex([cx.codex_executable(), "--version"], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=5, text=True).stdout.strip()
        return version if re.fullmatch(r"codex-cli [\w.+-]+", version) else "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unavailable"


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


class AppServerProcess:
    def __init__(self, config):
        # Codex loads user configuration itself. Never put provider headers
        # or inherited environment values on a long-lived command line.
        args = [cx.codex_executable(), "app-server", *config.startup]
        self.job = None
        self.proc = cx.popen_codex(
            args, cwd=config.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=os.name != "nt")
        if os.name == "nt":
            try:
                self.job = _Job(self.proc)
            except BaseException:
                self.close()
                raise

    def close(self):
        if self.job:
            self.job.close()
        elif os.name != "nt":
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=10)
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                pipe.close()
            except OSError:
                pass
