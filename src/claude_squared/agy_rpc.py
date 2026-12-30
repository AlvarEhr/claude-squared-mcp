"""Concurrent JSON-RPC 2.0 over `agy acp` stdio (ACP protocolVersion 1).

Copied from codex_appserver_rpc (not shared, by design). One reader orders
updates, replies and agent->client requests; one writer drains a queue, so
a blocked pipe write never stops the owner from enforcing a timeout or a
stop. Agent->client requests (``session/request_permission``) are answered
on the reader thread by a handler that never takes the runtime's locks; it
submits its own reply (``respond``) inside the turn's lock, or returns a
result for the reader to send, or ``NO_REPLY``. Only the writer closes
stdin (a close on another thread could wait behind a blocked write).
"""
from __future__ import annotations

from concurrent.futures import Future
import itertools
import json
import queue
import threading
from typing import Callable

from claude_squared.agy_process import EOF_GRACE
from claude_squared.async_tasks import CRASHED_ERROR_PREFIX
from claude_squared.errors import CLIError

PERMISSION_PENDING = "waiting for a permission or question answer"
NO_REPLY = object()  # the handler replied itself, or the request gets no reply


class PromptFuture(Future):
    """``delivery_possible`` is set before a complete request can reach agy
    (the closing brace is withheld until then); ``written`` once the whole
    line is flushed."""
    delivery_possible = False

    def __init__(self):
        super().__init__()
        self.written = threading.Event()


class PermissionPending(CLIError):
    """agy refused a prompt because the running one awaits a permission answer."""


def rpc_error(method, error):
    error = error if isinstance(error, dict) else {}
    code = error.get("code")
    message = str(error.get("message", ""))
    if method == "session/prompt" and code == -32603 and PERMISSION_PENDING in message:
        return PermissionPending("agy is waiting for a permission answer")
    code = code if type(code) is int else "unknown"
    reason = {-32601: "method unavailable", -32602: "invalid parameters",
              -32600: "invalid request"}.get(code, "request rejected")
    # agy's messages can quote prompts and paths: keep only a short excerpt.
    return CLIError(f"agy {method} failed ({code}): {reason}: {message[:200]}")


class AgyConnection:
    def __init__(self, process, receive: Callable, request_handler: Callable):
        self.process = process
        self.proc = process.proc
        self.receive = receive
        self.request_handler = request_handler
        self._out = queue.SimpleQueue()
        self._pending = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self.closed = False
        self._exited = threading.Event()
        process.stdin_owned = True
        self.reader = threading.Thread(target=self._read, name="agy-reader", daemon=True)
        for target in (self._write, self._drain):
            threading.Thread(target=target, name="agy-" + target.__name__, daemon=True).start()
        self.reader.start()

    def request(self, method: str, params: dict, *, future: Future | None = None) -> Future:
        future = future or Future()
        with self._lock:
            if self.closed:
                raise CLIError("agy connection closed before delivery")
            key = next(self._ids)
            future.request_id = key
            self._pending[key] = (method, future)
            self._out.put(dict(id=key, method=method, params=params))
        return future

    def notify(self, method: str, params: dict):
        with self._lock:
            if not self.closed:
                self._out.put(dict(method=method, params=params))

    def respond(self, request_id, result) -> bool:
        """Queue our reply to an agent->client request; False once closed."""
        with self._lock:
            if self.closed:
                return False
            self._out.put(dict(id=request_id, result=result))
            return True

    def _write(self):
        try:
            while (frame := self._out.get()) is not None:
                line = json.dumps(dict(jsonrpc="2.0", **frame), ensure_ascii=False)
                future = None
                if frame.get("method") == "session/prompt":
                    # Withhold the closing brace: a broken pipe during the
                    # first write cannot have delivered a valid prompt.
                    self.proc.stdin.write(line[:-1].encode())
                    self.proc.stdin.flush()
                    with self._lock:
                        if self.closed:
                            return
                        future = self._pending.get(frame["id"], (None, None))[1]
                        if isinstance(future, PromptFuture):
                            future.delivery_possible = True
                    line = "}"
                self.proc.stdin.write((line + "\n").encode())
                self.proc.stdin.flush()
                if isinstance(future, PromptFuture):
                    future.written.set()
        except (OSError, ValueError, TypeError):
            self.close()
        finally:
            try:
                self.proc.stdin.close()  # EOF: agy's graceful exit
            except (OSError, ValueError):
                pass

    def _drain(self):
        # Diagnostics can contain prompts or account data: never kept.
        try:
            while self.proc.stderr.read(8192):
                pass
        except (OSError, ValueError):
            pass

    def _read(self):
        try:
            for raw in self.proc.stdout:
                try:
                    frame = json.loads(raw)
                except ValueError:
                    continue  # agy may print a non-JSON line; never fatal
                if not isinstance(frame, dict):
                    continue
                if "method" in frame:
                    params = frame.get("params") or {}
                    if "id" in frame:
                        try:
                            result = self.request_handler(frame["method"], params, frame["id"])
                        except Exception:
                            result = None
                        if result is NO_REPLY:
                            continue
                        response = (dict(result=result) if result is not None else
                                    dict(error={"code": -32601, "message": "Unsupported client method"}))
                        with self._lock:
                            if not self.closed:
                                self._out.put(dict(id=frame["id"], **response))
                    else:
                        self.receive(frame["method"], params)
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
        with self._lock:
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
            if threading.current_thread() is not self.reader:
                self._exited.wait(10)
            return
        try:
            for method, future in pending.values():
                prefix = CRASHED_ERROR_PREFIX if method == "session/prompt" else ""
                detail = ("No prompt was delivered." if isinstance(future, PromptFuture) and not future.delivery_possible
                          else "Check partial work before resending.")
                future.set_exception(CLIError(f"{prefix}agy exited during {method}. {detail}"))
            self.process.close(grace=EOF_GRACE)
        finally:
            self._exited.set()
