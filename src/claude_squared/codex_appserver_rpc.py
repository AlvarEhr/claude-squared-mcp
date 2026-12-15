"""Concurrent JSON-RPC requests over native Codex app-server stdio."""
from __future__ import annotations

from concurrent.futures import Future
import itertools
import json
import queue
import threading
from typing import Callable

from claude_squared.adapters.appserver import rpc_diagnostic
from claude_squared.async_tasks import CRASHED_ERROR_PREFIX
from claude_squared.codex_appserver_process import AppServerProcess
from claude_squared.errors import CLIError


class WriterConflict(CLIError):
    """The thread is owned by a client outside our handover protocol."""


class PromptFuture(Future):
    """Set by the writer before a complete JSON request can reach app-server."""
    delivery_possible = False


class SteerRejected(CLIError):
    """The server refused input because the original turn is no longer active."""


def rpc_error(method, error):
    error = error if isinstance(error, dict) else {}
    code = error.get("code")
    message = str(error.get("message", ""))[:400]
    data = error.get("data") or {}
    if method == "turn/steer" and code == -32600 and message.lower().startswith("no active turn to steer"):
        return SteerRejected("no active turn to steer")
    if ((isinstance(data, dict) and data.get("reason") == "thread_active_writer")
            or "active writer" in message.lower() or "in use by another codex client" in message.lower()):
        return WriterConflict("This Codex session is in use by another Codex client. Close the session there.")
    return CLIError(rpc_diagnostic(method, error))


class AppServerConnection:
    """One reader orders updates and replies. A blocked pipe write must never
    prevent the owner from enforcing a timeout or answering a stop request.
    """

    def __init__(self, process: AppServerProcess, receive: Callable):
        self.process = process
        self.proc = process.proc
        self.receive = receive
        self._out = queue.SimpleQueue()
        self._pending = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self.closed = False
        self._exited = threading.Event()
        self.reader = threading.Thread(target=self._read, name="appserver-reader", daemon=True)
        for target in (self._write, self._drain):
            threading.Thread(target=target, name="appserver-" + target.__name__, daemon=True).start()
        self.reader.start()

    def request(self, method: str, params: dict, *, future: Future | None = None) -> Future:
        future = future or Future()
        with self._lock:
            if self.closed:
                raise CLIError("app-server connection closed before delivery")
            key = next(self._ids)
            self._pending[key] = (method, future)
            self._out.put(dict(id=key, method=method, params=params))
        return future

    def notify(self, method: str, params: dict):
        self._out.put(dict(method=method, params=params))

    def _write(self):
        try:
            while (frame := self._out.get()) is not None:
                line = json.dumps(dict(jsonrpc="2.0", **frame), ensure_ascii=False)
                if frame.get("method") == "turn/start":
                    # Withhold the closing brace. A broken pipe during the
                    # first write cannot have delivered a valid prompt, even
                    # if the peer parses its final line at EOF.
                    self.proc.stdin.write(line[:-1].encode())
                    self.proc.stdin.flush()
                    with self._lock:
                        if self.closed:
                            return
                        self._pending[frame["id"]][1].delivery_possible = True
                    line = "}"
                self.proc.stdin.write((line + "\n").encode())
                self.proc.stdin.flush()
            self.proc.stdin.close()
        except (OSError, ValueError, TypeError):
            self.close()

    def _drain(self):
        # Diagnostics can contain prompts, launch configuration or account data.
        try:
            while self.proc.stderr.read(8192):
                pass
        except (OSError, ValueError):
            pass

    def _read(self):
        try:
            for raw in self.proc.stdout:
                frame = json.loads(raw)
                if "method" in frame:
                    request = "id" in frame
                    result = self.receive(frame["method"], frame.get("params") or {}, request)
                    if request:
                        response = (dict(result=result) if result is not None else
                                    dict(error={"code": -32601, "message": "Unsupported client method"}))
                        self._out.put(dict(id=frame["id"], **response))
                    continue
                with self._lock:
                    pending = self._pending.pop(frame.get("id"), None)
                if not pending:
                    continue
                method, future = pending
                if "error" in frame:
                    future.set_exception(rpc_error(method, frame["error"] or {}))
                else:
                    future.set_result(frame.get("result") or {})
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
        finally:
            self.close()

    def close_stdin(self):
        self._out.put(None)
        return self.proc

    def close(self):
        with self._lock:
            owner = not self.closed
            if owner:
                self.closed = True
                pending, self._pending = self._pending, {}
                self._out.put(None)
        if not owner:
            # A worker evicting this connection cannot start its successor
            # while the old process still owns the thread.
            if threading.current_thread() is not self.reader:
                self._exited.wait(10)
            return
        try:
            for method, future in pending.values():
                prefix = CRASHED_ERROR_PREFIX if method == "turn/start" else ""
                detail = ("No prompt was delivered." if isinstance(future, PromptFuture) and not future.delivery_possible
                          else "Check partial work before resending.")
                future.set_exception(CLIError(f"{prefix}codex app-server exited during {method}. {detail}"))
            self.process.close()
        finally:
            self._exited.set()
