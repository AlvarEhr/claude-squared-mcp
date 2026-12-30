"""A warm `agy acp` child per pair, on the Codex app-server runtime's shape
(copied and adapted, not shared).

The worker owns the turn: it writes the send, waits for the tail prompt's
response and seals the result under ``_input_lock``. A steer holds
``_input_lock`` from its write to its outcome (2 s at most), so the worker
can't seal the turn or yield the pair lock while a steer is provisional.
The permission handler runs on the reader thread and takes neither
``_input_lock`` nor the control lock, only the turn's own small lock, the
boundary every prompt admission, permission answer and terminal transition
passes through (agy_turn.Turn).
"""
from __future__ import annotations

from concurrent.futures import Future, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import os
import re
import threading
import time
import uuid

from claude_squared import activity, agy_permissions as policy, agy_writer, async_tasks, runtime
from claude_squared.agy_process import AgyProcess
from claude_squared.agy_rpc import NO_REPLY, AgyConnection, PermissionPending, PromptFuture
from claude_squared.agy_turn import BOUNDED, STOPPING, TIMED_OUT, Turn, bound
from claude_squared.errors import CLIError, CommandTimeout, TaskStopped
from claude_squared.models import ContextStatus
from claude_squared.registry import logs_dir

PROTOCOL_VERSION = 1
# agy versions on which the live sandbox gates (tests/smoke_live_agy.py)
# last passed. Commands are refused at the constrained levels on any other.
GATED_VERSIONS: frozenset[str] = frozenset({"1.6.6"})
SETUP_TIMEOUT = 60.0
STEER_DEADLINE = 2.0
CANCEL_SETTLE = 3.0
CANCEL_GRACE = 2.0
HUNG_SECONDS = 120.0
SIDECAR_ROTATE = 20 * 1024 * 1024
MODE = {"read-only": "default", "plan": "plan", "workspace": "default", "auto": "auto",
        "unrestricted": "default"}
# Set once at session/new; resume can't change it, so it holds no identity.
APPEND = ("A manager session drives you through claude-squared and reads your replies. Keep reports "
          "concise; end a substantial report with a <summary> block. A refused tool call ends your "
          "turn: don't try to work around a refusal; say what you needed instead.")
# Google's image model answers 503 intermittently (12 of 25 calls on
# 2026-12-30, both models, any level) and has its own allowance (429).
IMAGE_RETRY = ("If image generation fails with HTTP 503 or \"no capacity\", wait a few seconds and try again, "
               "up to 3 more times. On HTTP 429 or an exhausted quota, don't retry. Either way, give the exact "
               "error and any reset time in your reply.")
LEVEL_RULES = {
    "read-only": "You are read-only: don't edit files. Commands run in a sandbox that blocks writes and "
                 "network; reads outside the workspace are refused.",
    "plan": "You are in plan mode and read-only: plan, don't edit files.",
    "workspace": "You may edit files inside the workspace only. Commands run in a sandbox that blocks "
                 "writes and network, so builds and tests that write files fail.",
    "auto": "agy's auto mode approves most actions itself.",
    "unrestricted": "No permission gates apply.",
}


@dataclass(frozen=True)
class AgyConfig:
    level: str
    cwd: str
    model: str
    effort: str | None
    extra_dirs: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    disallowed_tools: tuple[str, ...] = ()
    own_dirs: tuple[str, ...] = ()
    preamble: str = field(default="", compare=False)

    @property
    def mode(self):
        return MODE[self.level]


def context_status(used, size):
    pct = 100 * used / size
    return ContextStatus(tokens_used=used, tokens_max=size, percent=round(pct, 1), window_source="reported")


class AgyRuntime(runtime.WarmRuntimeState):
    kind = "antigravity"
    version = "starting"
    _implicit_scope = _wake_at = _last_log_activity_at = None
    _bg_tasks = ()
    _handed_off = False
    last_lost_background = ()

    def __init__(self, spec, config: AgyConfig):
        self.spec, self.config, self.level = spec, config, config.level
        self.proc = self.rpc = self.process = None
        self._lock = None
        self._closed = threading.Event()
        self._policy_error = None
        self._configured = False
        self._input_lock = threading.Lock()
        self._sidecar_lock = threading.Lock()
        self._current_scope = None
        self.sandboxed = False
        self.started_at = None
        self.last_activity = datetime.utcnow()
        self.log_dir = logs_dir() / spec.name
        self.log_path = self.log_dir / "main.log"
        self.counter = runtime.ToolCounter(index_path=self.log_dir / "main.idx.json")
        self.writer = activity.writer(spec.name, "antigravity")
        self.commands: set[str] = set()
        self.context = None
        self.decisions: dict[str, bool] = {}
        self.hung_note = None
        self.generation = uuid.uuid4().hex[:12]  # request ids restart with each connection

    # WarmRuntime -------------------------------------------------------

    def is_alive(self):
        return bool(self.rpc and not self.rpc.closed and not self._closed.is_set() and self.proc.poll() is None)

    def pending_work(self):
        return []

    pending_background_tasks = pending_work

    def active_task_ids(self):
        turn = self._current_scope
        return {turn.task_id} if turn and turn.task_id else set()

    def has_untracked_turn(self):
        turn = self._current_scope
        return bool(turn and not turn.task_id)

    def close_stdin(self):
        return self.rpc.close_stdin() if self.rpc else None

    def stop(self, reason=None):
        self._closed.set()
        if self.rpc:
            self.rpc.close()
        elif self.process:
            self.process.close()
        self.release_writer()

    def release_writer(self):
        lock, self._lock = self._lock, None
        if lock is not None:
            agy_writer.release(self.spec.session_id, lock, self.proc)
            if self.proc is not None and self.proc.poll() is None:
                self._lock = lock  # still running: the monitor releases it after exit

    # Logging -----------------------------------------------------------

    def lines(self):
        try:
            with open(self.log_path, "rb") as f:
                return sum(1 for _ in f)
        except OSError:
            return 0

    def _append_main_log_line(self, line):
        self.last_activity = self._last_log_activity_at = datetime.utcnow()
        try:
            runtime.append_main_log(self.log_path, line.replace("\r", "").replace("\n", " / "))
        except OSError:
            pass

    def log(self, text):
        self._append_main_log_line(f"[{datetime.now():%H:%M:%S}] {text}")

    def sidecar(self, record):
        """Original events, our prompts, decisions and turn ends (§6)."""
        if not self.spec.session_id or self.spec.session_id.startswith("pending"):
            return
        path = self.log_dir / "agy" / f"{self.spec.session_id}.updates.jsonl"
        line = json.dumps(dict(t=round(time.time(), 3), **record), ensure_ascii=False, default=str)
        with self._sidecar_lock:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.exists() and path.stat().st_size > SIDECAR_ROTATE:
                    os.replace(path, path.with_name(path.name.replace(".jsonl", ".1.jsonl")))
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass

    def save_tool(self, tag, run_id, item):
        directory = self.log_dir / "agy-tool-items"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            tmp = directory / f"{tag}.tmp"
            tmp.write_text(json.dumps(dict(tag=tag, run_id=run_id, item=item), ensure_ascii=False, default=str),
                           encoding="utf-8")
            tmp.replace(directory / f"{tag}.json")
        except OSError:
            pass

    def note_context(self, used, size):
        self.context = (used, size)
        self.writer.note_reported_window(size, model=self.config.model, model_key=f"{self.spec.model}|default",
                                         source="acp")
        self.writer.note_context(used, size, source="acp", window_source="reported",
                                 session_id=self.spec.session_id)

    def context_status(self, context):
        return context_status(*context)

    def facts(self):
        return policy.Facts(
            level=self.level, cwd=self.config.cwd, extra_dirs=self.config.extra_dirs,
            own_dirs=self.config.own_dirs, sandboxed=self.sandboxed,
            gated_version=self.version in GATED_VERSIONS, version=self.version,
            allowed_tools=self.config.allowed_tools, disallowed_tools=self.config.disallowed_tools,
            home=os.path.expanduser("~"), appdata=os.environ.get("APPDATA"))

    def decision_for(self, tool_call_id):
        return self.decisions.get(tool_call_id)

    # Start -------------------------------------------------------------

    def call(self, method, params, future=None):
        self._check_stop(self._current_scope)
        return self._wait(self.rpc.request(method, params, future=future), SETUP_TIMEOUT)

    def start(self, new, *, should_stop=None, timeout=None):
        """Spawn, initialise and open the conversation. Returns the session id."""
        runtime.refuse_if_shutting_down()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        if not new:
            self._lock = agy_writer.acquire(self.spec, should_stop, timeout)
        self.started_at = self.last_activity = datetime.utcnow()
        self.process = AgyProcess(self.config.cwd, self.level)
        self.proc, self.sandboxed = self.process.proc, self.process.sandboxed
        if not new:
            agy_writer.publish_child(self.spec.session_id, self.proc)
        try:
            self.rpc = AgyConnection(self.process, self._receive, self._request)
        except BaseException:
            self.process.close()
            raise
        if not new:
            agy_writer.monitor(self, runtime.registry())
        self._append_main_log_line(runtime.date_log_line())
        from claude_squared import __version__
        hello = self.call("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "claude-squared", "version": __version__}})
        if hello.get("protocolVersion") != PROTOCOL_VERSION:
            raise CLIError(f"agy speaks ACP protocol {hello.get('protocolVersion')!r}; this server needs "
                           f"{PROTOCOL_VERSION}. Update claude-squared or agy.")
        self.version = str((hello.get("agentInfo") or {}).get("version") or "unknown")[:40]
        self.log(f"=== AGY RUNTIME START ({self.version}, {self.level}) ===")
        dirs = {"additionalDirectories": list(self.config.extra_dirs)} if self.config.extra_dirs else {}
        base = {"cwd": self.config.cwd, "mcpServers": [], **dirs}
        if new:
            reply = self.call("session/new", {**base, "_meta": {"antigravity": {"systemPrompt": {"append": APPEND}}}})
            sid = reply.get("sessionId")
            if not isinstance(sid, str) or not sid:
                raise CLIError("agy session/new returned no session id")
            self.spec = self.spec.model_copy(update={"session_id": sid})
            self._lock = agy_writer.acquire(self.spec, should_stop, 0)
            agy_writer.publish_child(sid, self.proc)
            agy_writer.monitor(self, runtime.registry())
        else:
            self.call("session/resume", {"sessionId": self.spec.session_id, **base})
            sid = self.spec.session_id
        self._configure(sid)
        self.sidecar(dict(kind="start", version=self.version, level=self.level, new=new))
        return sid

    def _configure(self, sid):
        """Set model, effort and mode, then check the whole effective set in
        the final reply. Until this returns the runtime admits no prompt and
        grants nothing, and an interrupted start retires it (the adapter)."""
        expected = {k: v for k, v in self.expected().items() if v is not None}

        def options(reply):
            return {o.get("id"): o.get("currentValue") for o in reply.get("configOptions") or [] if isinstance(o, dict)}

        def settled(future):
            # On the reader thread, in frame order: every notification after
            # the final reply is checked against the configuration (before
            # this, intermediate ones are expected), and admission opens only
            # if that reply shows the whole configuration.
            try:
                if not future.cancelled() and future.exception() is None and options(future.result()) == {
                        **options(future.result()), **expected}:
                    self._configured = True
            finally:
                configured.set()  # futures wake waiters before running callbacks
        configured = threading.Event()
        current = {}
        for i, (key, value) in enumerate(expected.items()):
            future = Future()
            if i == len(expected) - 1:
                future.add_done_callback(settled)
            reply = self.call("session/set_config_option", {"sessionId": sid, "configId": key, "value": value},
                              future=future)
            current = options(reply)
            if current.get(key) != value:
                raise CLIError(f"agy did not apply {key}={value!r} (it reports {current.get(key)!r}).")
        for key, value in expected.items():
            if current.get(key) != value:
                raise CLIError(f"agy reports {key}={current.get(key)!r} after configuration (expected {value!r}).")
        self._check_stop(self._current_scope)
        configured.wait(SETUP_TIMEOUT)
        if self._policy_error or not self._configured:
            raise CLIError(self._policy_error or "agy configuration could not be confirmed")

    def expected(self):
        return {"model": self.config.model, "thought_level": self.config.effort, "mode": self.config.mode}

    def _settings_changed(self, update):
        """agy repeats config notifications after a prompt: matching repeats
        are fine, a contradicting value retires the runtime."""
        if not self._configured:
            return
        expected = self.expected()
        if update.get("sessionUpdate") == "current_mode_update":
            seen = {"mode": update.get("currentModeId")}
        else:
            seen = {o.get("id"): o.get("currentValue") for o in update.get("configOptions") or []
                    if isinstance(o, dict)}
        for key, value in seen.items():
            if key in expected and expected[key] is not None and value != expected[key]:
                self._policy_error = (f"agy changed {key} to {value!r} outside claude-squared "
                                      f"(expected {expected[key]!r}). Runtime closed.")
                self.log("[blocked] " + self._policy_error)
                self.rpc.close()
                return

    # Reader-thread callbacks --------------------------------------------

    def _receive(self, method, params):
        if method != "session/update" or params.get("sessionId") != self.spec.session_id:
            return
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        self.last_activity = self._last_log_activity_at = datetime.utcnow()
        if kind in ("current_mode_update", "config_option_update"):
            self._settings_changed(update)
            return
        if kind == "available_commands_update":
            self.commands = {c.get("name") for c in update.get("availableCommands") or [] if isinstance(c, dict)}
            return
        turn = self._current_scope
        if kind == "usage_update" and turn is None:
            used, size = update.get("used"), update.get("size")
            if type(used) is int and type(size) is int and 0 <= used <= size and size:
                self.note_context(used, size)
            return
        record = {k: bound(v) if k in BOUNDED else v for k, v in update.items()}
        self.sidecar(dict(kind="update", task=turn.task_id if turn else None, update=record))
        if turn is None:
            return
        try:
            turn.update(self, update)
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
            self.log(f"[agy update skipped] {type(exc).__name__}")

    def _stop_requested(self, turn):
        """Sticky stop detection. ``should_stop`` is one-shot (the server's
        checker reports a stop once), so whichever thread sees it first
        records it on the turn; the task's persistent stop flag counts too.
        The worker's _check_stop then always owns the cancel deadline."""
        if not turn.stop_seen and ((turn.should_stop and turn.should_stop()) or (turn.task_id and (
                async_tasks.was_stopped(turn.task_id) or async_tasks.force_requested(turn.task_id)))):
            turn.stop_seen = True
        return turn.stop_seen

    def _blocker(self, turn, grant=False):
        """Why nothing may be prompted (or, with ``grant``, granted) in
        ``turn`` now, or None. Runs inside the turn's boundary."""
        if self._policy_error:
            return self._policy_error
        if not self._configured:
            return "the agy runtime is not configured yet"
        if not self.is_alive():
            return "the agy runtime is closed"
        if self._stop_requested(turn):
            return STOPPING
        remaining = turn.remaining()
        if turn.timed_out or (remaining is not None and remaining <= 0):
            # Recorded while a prompt is unfinished: the worker reports a
            # timeout, never a success. A follow-up refused after every prompt
            # has answered must not discard that answer.
            if any(not f.done() for f in turn.outstanding):
                turn.timed_out = True
            return TIMED_OUT
        # A grant needs a prompt agy can actually be running: unfinished and
        # at least partly written, not merely queued behind the writer.
        if grant and not any(not f.done() and f.delivery_possible for f in turn.outstanding):
            return "no prompt is running"
        return None

    def _request(self, method, params, request_id):
        """Agent->client requests. Only permission requests are answered
        (the reply is queued inside the turn's boundary); anything else gets
        an error reply (the reader sends -32601)."""
        if method != "session/request_permission":
            self.log(f"[agy] unsupported client method {str(method)[:60]}")
            return None
        call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        meta = ((params.get("_meta") or call.get("_meta") or {}).get("antigravity") or {}).get("autoReview") or {}
        trigger = (meta.get("trigger") or {}).get("type") if isinstance(meta, dict) else None
        turn = self._current_scope
        if params.get("sessionId") != self.spec.session_id:
            decision = policy.Decision(False, "another conversation", *policy.describe(call))
        else:
            try:
                decision = policy.decide(self.facts(), call)
            except Exception as exc:
                decision = policy.Decision(False, f"policy error ({type(exc).__name__})", *policy.describe(call))

        def respond(allowed):
            self.rpc.respond(request_id, {"outcome": {"outcome": "selected",
                                                      "optionId": "allow" if allowed else "deny"}})
        if turn is None:
            allowed, why, ended = False, "no turn is running", False
            respond(False)
        else:
            fingerprint = json.dumps([call.get("toolCallId"), call.get("name"), call.get("title"),
                                      call.get("rawInput")], sort_keys=True, default=str)
            allowed, why, ended = turn.answer(request_id, fingerprint, decision.allow,
                                              lambda: self._blocker(turn, grant=True), respond)
            if why == "duplicate":
                self.log(f"[agy] repeated permission request {str(request_id)[:40]}: already answered")
                return NO_REPLY
        if why:
            decision = policy.Decision(False, why, decision.tool, decision.target)
        if ended and turn.state == "denied":
            turn.denied(self, decision, request_id, trigger)
        elif not allowed:
            self.log(f"[denied] {decision.tool}: {decision.reason}")
        if isinstance(call.get("toolCallId"), str):
            self.decisions[call["toolCallId"]] = allowed
            if len(self.decisions) > 512:
                self.decisions.pop(next(iter(self.decisions)))
        self.sidecar(dict(kind="decision", request=request_id, tool=decision.tool, target=decision.target,
                          decision="allow" if allowed else "deny", reason=decision.reason, trigger=trigger,
                          toolCallId=call.get("toolCallId")))
        return NO_REPLY

    # Stop and wait ------------------------------------------------------

    def cancel(self, turn):
        """Soft stop: session/cancel written directly, independent of any
        prompt future. Every outstanding prompt must settle within 3 s."""
        if turn.cancel_deadline is not None:
            return
        turn.cancel_deadline = time.monotonic() + CANCEL_SETTLE
        self.log("[stop] session/cancel")
        self.sidecar(dict(kind="cancel", task=turn.task_id))
        turn.settle("stopping", lambda: self.rpc and self.rpc.notify(
            "session/cancel", {"sessionId": self.spec.session_id}))

    def _check_stop(self, turn):
        if self._policy_error:
            raise CLIError(self._policy_error)
        if turn is None:
            return
        if self._closed.is_set() or (turn.task_id and async_tasks.force_requested(turn.task_id)):
            self.stop()
            raise TaskStopped("agy runtime stopped")
        if self._stop_requested(turn):
            if turn.tail is None:
                raise TaskStopped("agy stopped before delivery")
            self.cancel(turn)
        if turn.cancel_deadline is not None:
            if all(f.done() for f in turn.outstanding):
                raise TaskStopped("agy turn cancelled")
            if time.monotonic() >= turn.cancel_deadline:
                self.log("[stop] prompts did not settle after session/cancel; closing the runtime")
                self.stop()
                raise TaskStopped("agy turn cancelled; runtime closed")
        remaining = turn.remaining()
        if remaining is not None and remaining <= 0:
            self.cancel(turn)
            deadline = time.monotonic() + CANCEL_GRACE
            while not all(f.done() for f in turn.outstanding) and time.monotonic() < deadline:
                time.sleep(.05)
            self.stop()  # a cancelled command may still be finishing
            raise CommandTimeout(self.spec.name, int(turn.timeout), appserver=True)

    def _hung_check(self, turn):
        silent = time.monotonic() - turn.last_update
        if silent < HUNG_SECONDS or self.hung_note == turn.run_id:
            return
        self.hung_note = turn.run_id
        open_tools = [t.get("title") or t.get("name") for t in turn.tools.values()
                      if t.get("status") in ("pending", "in_progress")]
        age = time.monotonic() - turn.started
        note = (f"no agy updates for {int(silent)} s while a prompt has been outstanding for {int(age)} s"
                + (f"; last open tool: {str(open_tools[-1])[:80]}" if open_tools else "")
                + ". Background work (a command or sub-agent) can be silent this long.")
        self.log("[quiet] " + note)
        turn.notes.append(note)

    def _wait(self, future, limit):
        deadline = time.monotonic() + limit if limit is not None else None
        turn = self._current_scope
        while True:
            self._check_stop(turn)
            if deadline is not None and time.monotonic() >= deadline:
                raise CLIError("agy request timed out")
            try:
                result = future.result(timeout=.1)
                if self._policy_error:
                    raise CLIError(self._policy_error)
                return result
            except CLIError:
                if self._policy_error:
                    raise CLIError(self._policy_error) from None
                raise
            except FutureTimeout:
                if self.rpc.closed and not future.done():
                    raise CLIError(async_tasks.CRASHED_ERROR_PREFIX +
                                   "agy exited during the turn. The conversation is intact; resend.")
                if turn is not None and turn.tail is future:
                    self._hung_check(turn)

    # Turns -------------------------------------------------------------

    def _submit(self, turn, future, text, *, primary=False):
        """Queue one prompt (inside the turn's boundary: Turn.admit)."""
        self.rpc.request("session/prompt", {"sessionId": self.spec.session_id,
                                            "prompt": [{"type": "text", "text": text}]}, future=future)
        turn.outstanding.append(future)
        if primary:
            turn.tail = future
        else:
            turn.provisional = future

    def prompt(self, message, *, preamble=None):
        """One turn: write the send, follow the tail through accepted steers,
        and return the tail's response. Raises TaskStopped on a stop. An
        accepted steer that then fails makes the turn uncertain (its earlier
        text is kept) rather than failing it."""
        turn = self._current_scope
        self._check_stop(turn)
        text = f"{preamble}\n\n{message}" if preamble else message
        with self._input_lock:
            turn.log_start = self.lines() + 1
            if turn.kind == "send":
                self._append_main_log_line(runtime.send_log_line(turn.task_id, message))
            self.log(f"=== AGY TURN START ({turn.kind}) ===")
            self._check_stop(turn)
            future = PromptFuture()
            why = turn.admit(lambda: self._blocker(turn), lambda: self._submit(turn, future, text, primary=True))
            if why == STOPPING or turn.state == "stopping":
                raise TaskStopped("agy stopped before delivery")
            if why == TIMED_OUT:
                raise CommandTimeout(self.spec.name, int(turn.timeout), appserver=True)
            if why:
                raise CLIError(f"agy prompt not sent: {why}")
            self.sidecar(dict(kind="prompt", task=turn.task_id, role="send", id=future.request_id, gen=self.generation,
                              text=message, turn_kind=turn.kind))
        failed = None
        try:
            while True:
                tail = turn.tail
                try:
                    reply = self._wait(tail, None)
                except CLIError as exc:
                    if turn.cancel_deadline is not None and tail.done():
                        raise TaskStopped("agy turn cancelled") from None
                    with self._input_lock:  # a steer in progress settles its outcome first
                        moved = turn.tail is not tail
                        others = [f for f in turn.outstanding if f is not tail]
                    if moved:
                        continue  # a steer was accepted on its own response: follow it
                    if tail is future and not others:
                        raise  # the send itself, with nothing written on top of it
                    failed, reply = exc, {}
                with self._input_lock:
                    if turn.tail is not tail:
                        continue  # a steer was accepted meanwhile
                    # An uncertain steer stays outstanding: wait for it too.
                    while not all(f.done() for f in turn.outstanding):
                        self._input_lock.release()
                        try:
                            self._check_stop(turn)
                            time.sleep(.05)
                        finally:
                            self._input_lock.acquire()
                    for f in turn.outstanding:
                        if f.done() and not f.exception():
                            turn.add_usage(f.result().get("usage"))
                    # Every admitted prompt is reconciled before success: an
                    # earlier one that failed makes the result uncertain.
                    earlier = next((f.exception() for f in turn.outstanding if f is not tail and f.done()
                                    and f.exception() is not None), None)
                    turn.result_snapshot = reply
                    turn.settle("failed" if failed else "done")  # no steer is admitted after this
                    break
        except BaseException:
            if turn.result_snapshot is None:
                turn.settle("failed")
            raise
        if failed is not None:
            why = (f"agy's prompt failed ({str(failed)[:200]}) while a follow-up was outstanding"
                   if turn.tail is future else f"agy accepted a follow-up that then failed ({str(failed)[:200]})")
            turn.uncertain = f"{turn.uncertain}; {why}" if turn.uncertain else why
            self.log("=== AGY TURN FAILED AFTER A STEER ===")
            self.sidecar(dict(kind="turn_end", task=turn.task_id, stopReason=None, state="uncertain"))
            return reply
        if turn.timed_out:
            self.log("=== AGY TURN TIMED OUT ===")
            raise CommandTimeout(self.spec.name, int(turn.timeout), appserver=True)
        if earlier is not None:
            why = f"an earlier prompt of this task failed ({str(earlier)[:200]})"
            turn.uncertain = f"{turn.uncertain}; {why}" if turn.uncertain else why
        turn.stop_reason = reply.get("stopReason")
        if turn.stop_reason == "cancelled" or turn.cancel_deadline is not None:
            self.log("=== AGY TURN STOPPED ===")
            raise TaskStopped("agy turn cancelled")
        if turn.stop_reason not in ("end_turn", None):
            turn.notes.append(f"agy stop reason: {turn.stop_reason}")
        self.log(f"=== AGY TURN END ({turn.stop_reason}) ===")
        self.sidecar(dict(kind="turn_end", task=turn.task_id, stopReason=turn.stop_reason,
                          state=turn.state, usage=reply.get("usage")))
        return reply

    def steer(self, message: str, *, join_hard_timeout=True, queued_ahead=()):
        """Write a follow-up into the running turn. Returns (task_id, note)
        when accepted, (None, why) when positively not delivered; raises
        CLIError when delivery is uncertain (the caller withdraws a queued
        send). Admission is final only inside the turn's boundary."""
        with self._input_lock:
            turn = self._current_scope
            if (not turn or turn.kind != "send" or not turn.task_id or turn.tail is None
                    or turn.result_snapshot is not None or not self.is_alive()
                    or async_tasks.was_stopped(turn.task_id)):
                return None, "no agy send from this MCP server is running"
            if turn.terminal:
                why = {"denied": "agy ended the turn on a refused tool call",
                       "stopping": "the turn is being stopped"}.get(turn.state, "the turn has ended")
                return None, why
            if turn.override:
                return None, "the running agy send uses per-call overrides"
            if not join_hard_timeout and turn.timeout is not None:
                return None, f"the running send has hard_timeout_seconds={turn.timeout}"
            if set(queued_ahead) - {turn.task_id}:
                return None, "a send queued earlier for this pair has not run yet"
            refusal = command_refusal(self.commands, message)
            if refusal:
                return None, refusal
            count = len(turn.chunks)
            turn.flush_text(self, count)
            boundary = count, self.lines(), datetime.utcnow()
            prev = turn.tail
            deadline = time.monotonic() + STEER_DEADLINE
            mid = uuid.uuid4().hex
            for attempt in (0, 1):
                seen = turn.last_permission
                turn.permission_seen.clear()
                future = PromptFuture()
                try:
                    why = turn.admit(lambda: self._blocker(turn), lambda: self._submit(turn, future, message))
                except CLIError:
                    return None, "the agy connection closed before delivery"
                if why:
                    return None, ("agy is waiting for a permission answer and the turn ended on it" if attempt
                                  else f"not delivered: {why}")
                self.sidecar(dict(kind="prompt", task=turn.task_id, role="steer", id=future.request_id, gen=self.generation,
                                  text=message, attempt=attempt))
                outcome, continuation = self._steer_outcome(turn, prev, future, deadline)
                turn.provisional = None
                if outcome == "pending" and attempt == 0 and self._granted_since(turn, seen, deadline):
                    self.sidecar(dict(kind="steer", task=turn.task_id, id=future.request_id, gen=self.generation, outcome="retried"))
                    continue  # retry once, after our grant was queued ahead of it
                if outcome in ("pending", "rejected"):
                    self.sidecar(dict(kind="steer", task=turn.task_id, id=future.request_id, gen=self.generation, outcome="rejected"))
                    return None, ("agy is waiting for a permission answer and the turn ended on it"
                                  if outcome == "pending" else "agy refused the follow-up before delivery")
                self.sidecar(dict(kind="steer", task=turn.task_id, id=future.request_id, gen=self.generation, outcome=outcome))
                if outcome == "accepted":
                    turn.tail = future
                    try:
                        turn.injected(self, message, boundary, mid, continuation)
                    except Exception:
                        turn.uncertain = "Failed to record the steer"
                        self.log("[steer bookkeeping unavailable]")
                    if continuation:
                        return turn.task_id, ("Follow-up arrived after the agy turn finished; it runs as a "
                                              "continuation of the same task")
                    return turn.task_id, "Follow-up written to the running agy turn"
                turn.uncertain = "Steer delivery uncertain"
                self.log("[steer] delivery uncertain")
                raise CLIError("agy steer delivery uncertain. Check pair_poll before resending.")
            return None, "agy refused the follow-up before delivery"

    @staticmethod
    def _granted_since(turn, seen, deadline):
        """Our handler queued an allow after ``seen`` (before the deadline)."""
        answer = turn.last_permission
        while (answer is None or answer == seen) and time.monotonic() < deadline:
            turn.permission_seen.wait(.02)
            answer = turn.last_permission
        return answer is not None and answer != seen and answer[1] and time.monotonic() < deadline

    def _steer_outcome(self, turn, prev, future, deadline):
        """("accepted" | "rejected" | "pending" | "uncertain", continuation).
        Rejected only on positive evidence that agy never got the prompt (a
        write that failed before the closing brace) or refused it before
        acceptance (-32603 permission pending). Any other error after the
        write, a closed connection after it, or the deadline: uncertain."""
        finished_before = None
        while True:
            if future.done() and future.exception() is not None:
                if isinstance(future.exception(), PermissionPending):
                    turn.outstanding.remove(future)
                    return "pending", False
                if not future.delivery_possible:
                    turn.outstanding.remove(future)
                    return "rejected", False
                return "uncertain", False
            if future.written.is_set():
                if finished_before is None:
                    finished_before = prev.done()
                if future.done():
                    if future.exception() is not None:
                        continue
                    return "accepted", bool(finished_before)  # its own response
                if prev.done():
                    # The predecessor's response after the flush (71-92 ms in
                    # probes), or before it: a continuation of the task. A
                    # failed predecessor proves nothing about the steer.
                    if prev.exception() is not None:
                        return "uncertain", False
                    return "accepted", bool(finished_before)
            if self.rpc.closed:
                # delivery_possible is only set while open, under the RPC lock.
                if future.delivery_possible:
                    return "uncertain", False
                turn.outstanding.remove(future)
                return "rejected", False
            if time.monotonic() >= deadline:
                return "uncertain", False  # still queued: it may yet be written
            time.sleep(.005)

    # Preamble ----------------------------------------------------------

    def preamble_due(self, text):
        """The hashed preamble: sent when it differs from the last one this
        conversation received (§5)."""
        if not text:
            return None
        digest = hashlib.sha256(text.encode()).hexdigest()
        path = self.log_dir / "agy" / f"{self.spec.session_id}.preamble"
        try:
            if path.read_text(encoding="utf-8").strip() == digest:
                return None
        except OSError:
            pass
        return text

    def preamble_sent(self, text):
        path = self.log_dir / "agy" / f"{self.spec.session_id}.preamble"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(hashlib.sha256(text.encode()).hexdigest(), encoding="utf-8")
        except OSError:
            pass


# Commands agy advertised in probes; the live list (available_commands_update)
# replaces it once a runtime has started.
KNOWN_COMMANDS = frozenset("goal compact schedule browser plan grill-me usage teamwork swarm learn boost".split())


def leading_command(commands, message) -> str | None:
    """The agy slash command ``message`` starts with, or None."""
    match = re.match(r"\s*/([\w-]+)", message or "")
    return match[1] if match and match[1] in (commands or KNOWN_COMMANDS) else None


def command_refusal(commands, message) -> str | None:
    """Why ``message`` can't be sent (an agy slash command other than
    /compact, which agy pairs don't run in v1), or None. Every prompt entry
    point checks it: send, steer and queue promotion."""
    name = leading_command(commands, message)
    if name and name != "compact":
        return (f"/{name} is an agy slash command, which agy pairs don't run in v1. "
                "Rephrase without the leading slash.")
    return None


def preamble_text(spec, level: str, profile: str | None) -> str:
    parts = [f"You are pair '{spec.name}'.", f"Permission level: {level}. {LEVEL_RULES[level]}", IMAGE_RETRY]
    if spec.purpose:
        parts.append(f"Purpose: {spec.purpose}")
    if profile:
        parts.append(profile.strip())
    if spec.system_prompt_append:
        parts.append(spec.system_prompt_append.strip())
    return "[claude-squared]\n" + "\n".join(parts) + "\n[/claude-squared]"


