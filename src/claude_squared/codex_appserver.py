"""Opt-in Codex app-server adapter. Pair-locked operations own a single warm thread.

The worker owns the prompt response. A concurrent steer reserves _input_lock
until its acknowledgement so the worker cannot seal the task or yield the
pair lock to another prompt first. The reader never needs that lock.
"""
from __future__ import annotations

from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import uuid
import threading
import time

from claude_squared import activity, async_tasks, codex_plan, runtime, codex_appserver_writer, codex_appserver_evidence as evidence
from claude_squared.adapters import codex as cx
from claude_squared.adapters.base import BackendCapabilities
from claude_squared.codex_appserver_config import build_config, initialize_params, open_thread, turn_policy, validate_layers, validate_settings
from claude_squared.codex_appserver_events import Turn, DECLINE, quota_text
from claude_squared.codex_appserver_process import AppServerProcess
from claude_squared.registry import pairs_dir
from claude_squared.codex_appserver_rpc import AppServerConnection, PromptFuture, WriterConflict, SteerRejected
from claude_squared.errors import CLIError, CommandTimeout, InterruptFailed, TaskStopped
from claude_squared.models import ContextReport, CreateResult, normalize_permission

FIX = 'Check your Codex installation or switch the pair to runtime "exec".'
CANCEL_GRACE = 2.0
SETUP_TIMEOUT = 60.0
STEER_TIMEOUT = 10.0


def _stamp(spec):
    """Another MCP owner, rewind or Desktop may have advanced the rollout."""
    path = cx.rollout_path_for(spec.session_id)
    if path:
        try:
            st = path.stat()
            return path, st.st_size, st.st_mtime_ns
        except OSError:
            pass
    return None


def _block_path(config):
    # A per-policy marker shared by owners. Never persist the configuration,
    # connector definitions or the paths of denied files in the marker.
    key = json.dumps([config.cwd, config.directories, config.startup,
                      config.thread.get("shell_environment_policy")], sort_keys=True)
    return pairs_dir() / "appserver-blocked" / (hashlib.sha256(key.encode()).hexdigest() + ".blocked")


def _require_unblocked(config, *, inspect_pending=True):
    if config.plan.mode == "profile":
        marker = _block_path(config)
        if inspect_pending:
            evidence.settle_policy(marker)
        try:
            marker.stat()
        except FileNotFoundError:
            return
        raise CLIError("app-server blocked after a recorded sandbox breach. Correct the sandbox configuration "
                       f"or installation before explicitly removing {marker}.")


def prepare_external_writer(spec, should_stop=None, timeout=None):
    """Under the pair lock, before an exec or history mutation."""
    started = time.monotonic()
    evidence.settle(spec, should_stop, deadline=evidence.deadline(timeout))
    remaining = None if timeout is None else timeout - (time.monotonic() - started)
    codex_appserver_writer.handover(spec, should_stop, remaining)


class AppServerRuntime(runtime.WarmRuntimeState):
    kind = "appserver"
    version = "starting"
    # RuntimeRegistry and self_update inspect these under the map lock.
    _implicit_scope = _wake_at = _last_log_activity_at = None
    _bg_tasks = ()
    _handed_off = False
    last_lost_background = ()

    def __init__(self, spec, config, level):
        self.spec, self.config, self.level = spec, config, level
        self.proc = self.rpc = self._reader_thread = None
        self._closed = threading.Event()
        self._policy_error = None
        self._settings_lock = threading.Lock()
        self._opening_settings = None
        self._interrupt_lock = threading.Lock()
        self._input_lock = threading.Lock()
        self._current_scope = None
        self.started_at = None
        self.last_activity = datetime.utcnow()
        self.log_dir = cx.logs_dir() / spec.name
        self.log_path = self.log_dir / "main.log"
        self.counter = runtime.ToolCounter(index_path=self.log_dir / "main.idx.json")
        self.writer = activity.writer(spec.name, "codex")
        self.total = {}
        # Keyed by call ID and prompt generation. Late exits belong only to
        # their original sidecars, even after another cancellation.
        self.cancelled_tools = {}
        self.quota = self.plan_label = None
        self.stamp = None

    def is_alive(self):
        return bool(self.rpc and not self.rpc.closed and not self._closed.is_set()
                    and self.proc.poll() is None)

    def pending_work(self):
        return []

    pending_background_tasks = pending_work

    def active_task_ids(self):
        turn = self._current_scope
        return {turn.task_id} if turn and turn.task_id else set()

    def has_untracked_turn(self):
        turn = self._current_scope
        return bool(turn and not turn.task_id)

    def lines(self):
        return cx.CodexAdapter._count_lines(self.log_path)

    def _append_main_log_line(self, line):
        self.last_activity = self._last_log_activity_at = datetime.utcnow()
        try:
            runtime.append_main_log(self.log_path, line.replace("\r", "").replace("\n", " / "))
        except OSError:
            pass

    def log(self, text):
        self._append_main_log_line(f"[{datetime.now():%H:%M:%S}] {text}")

    def close_stdin(self):
        return self.rpc.close_stdin() if self.rpc else None

    def stop(self, reason=None):
        self._closed.set()
        self.cancelled_tools.clear()
        if self.rpc:
            self.rpc.close()

    def connect(self):
        runtime.refuse_if_shutting_down()
        self._check_stop(self._current_scope)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.started_at = self.last_activity = datetime.utcnow()
        process = AppServerProcess(self.config)
        self.proc = process.proc
        try:
            self.rpc = AppServerConnection(process, self._receive)
        except BaseException:
            process.close()
            raise
        self._reader_thread = self.rpc.reader
        self._append_main_log_line(runtime.date_log_line())
        hello = self.call("initialize", initialize_params())
        agent = hello.get("userAgent", "").split(" ", 1)[0]
        self.version = agent.partition("/")[2] or "unknown"
        self.log(f"=== CODEX APP-SERVER RUNTIME START ({self.version}) ===")
        self.rpc.notify("initialized", {})
        for cwd in dict.fromkeys([self.config.cwd, *self.config.directories]):
            layers = self.call("config/read", {"cwd": cwd, "includeLayers": True})
            validate_layers(layers, self.config)

    def start(self, new, *, fork=False):
        # The fork source is not the new writer. Buffer updates until the
        # reply identifies the child, then check every matching change.
        if new or fork:
            self._opening_settings = []
        self.connect()
        sid = open_thread(self.call, self.config, None if new else self.spec.session_id, fork=fork)
        with self._settings_lock:
            self.spec = self.spec.model_copy(update={"session_id": sid})
            pending, self._opening_settings = self._opening_settings, None
        for update in pending or ():
            self._settings_updated(update)
        if self._policy_error:
            raise CLIError(self._policy_error)
        if not fork:
            self.generation = codex_appserver_writer.publish(self, runtime.registry())
        return sid

    def _settings_updated(self, params):
        with self._settings_lock:
            if self._opening_settings is not None:
                self._opening_settings.append(params)
                return
            if params.get("threadId") != self.spec.session_id:
                return
        try:
            validate_settings(self.config, params["threadSettings"], "thread/settings/updated")
        except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError):
            self._policy_error = "Codex thread/settings/updated contradicted the managed settings. Runtime closed."
            self.log("[blocked] " + self._policy_error)
            self.rpc.close()

    def _receive(self, method, params, request):
        turn = self._current_scope
        sid = params.get("threadId")
        tid = params.get("turnId") or (params.get("turn") or {}).get("id")
        active = bool(turn and turn.prompt and sid == self.spec.session_id)
        if request:
            answer = DECLINE.get(method)
            if answer is not None:
                if active and tid == turn.turn_id and not turn.prompt.done():
                    turn.denied(self, method, params)
                else:
                    self.log(f"[denied] {method}")
            return answer
        if method == "account/updated":
            self.plan_label = params.get("planType")
            return
        if method == "account/rateLimits/updated":
            self.quota = quota_text(params.get("rateLimits") or {}) or self.quota
            # v0.31: the account-wide figure pair_status/pair_list show (one
            # small file write, skipped while the figure is unchanged).
            codex_plan.record(params.get("rateLimits"), camel=True)
            return
        if method == "thread/settings/updated":
            self._settings_updated(params)
            return
        if sid and sid != self.spec.session_id:
            return
        if method == "item/completed" and self.cancelled_tools:
            item = params["item"]
            late = self.cancelled_tools.pop((tid, item.get("id")), None)
            if late:
                try:
                    late.tool(self, method, item, late=True)
                except Exception as exc:
                    self.log(f"[late tool detail unavailable] {type(exc).__name__}")
                return
        if method == "thread/tokenUsage/updated" and (not active or turn.prompt.done() or tid != turn.turn_id):
            if not active or turn.prompt.done() or not turn.turn_id:
                self.total = params["tokenUsage"].get("total") or {}
            return
        if not active:
            return
        if turn.prompt.done():
            # Only a matching user item can settle outstanding insertion
            # evidence after completion. Never reopen output for this turn.
            if tid and tid == turn.turn_id and method in ("item/started", "item/completed"):
                item = params.get("item") or {}
                if item.get("type") == "userMessage" and item.get("clientId"):
                    turn.confirmed.add(item["clientId"])
            return
        if method == "turn/started":
            self._bind_turn(turn, tid)
        if tid != turn.turn_id and (tid or method not in ("warning", "configWarning", "guardianWarning", "error")):
            return
        self.last_activity = self._last_log_activity_at = datetime.utcnow()
        if method == "turn/completed" and tid:
            turn.prompt.set_result(params["turn"])
            return
        try:
            turn.update(self, method, params)
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
            self.log(f"[app-server update skipped] {type(exc).__name__}")
            if method == "error":
                turn.uncertain = "Unrecognized error notification"

    def _bind_turn(self, turn, tid):
        if tid and not turn.turn_id:
            turn.turn_id = tid
        self._interrupt_if_ready(turn)

    def _interrupt_if_ready(self, turn):
        # The stop checker is edge-triggered. Either the reader (start
        # reply or notification) or the worker can complete this handshake.
        with self._interrupt_lock:
            if (not turn.cancelled or not turn.turn_id or not turn.prompt
                    or turn.prompt.done() or turn.interrupt is not None):
                return
            turn.interrupt_deadline = time.monotonic() + 10
            try:
                turn.interrupt = self.rpc.request(
                    "turn/interrupt", {"threadId": self.spec.session_id, "turnId": turn.turn_id})
            except CLIError as exc:
                turn.interrupt = Future()
                turn.interrupt.set_exception(exc)

    def _check_interrupt(self, turn):
        pending = turn.interrupt
        if pending is None:
            return
        if pending.done():
            if pending.exception() is None:
                return
            why = "failed"
        elif time.monotonic() >= turn.interrupt_deadline:
            why = "timed out"
        else:
            return
        self.log(f"[stop] turn/interrupt {why}")
        raise InterruptFailed(f"Codex turn/interrupt {why}. Closing the runtime. Check partial work.")

    def _cancel(self, turn):
        if not turn.cancelled:
            turn.cancelled = True
            for key, tool in tuple(turn.tools.items()):
                self.cancelled_tools[turn.turn_id, key] = Turn(
                    turn.task_id, "late", None, run_id=turn.run_id,
                    tags=turn.tags, tools={key: tool})
                if len(self.cancelled_tools) > 64:
                    self.cancelled_tools.pop(next(iter(self.cancelled_tools)))
        self._interrupt_if_ready(turn)

    def _check_stop(self, turn):
        if self._policy_error:
            raise CLIError(self._policy_error)
        if self._closed.is_set() or async_tasks.force_requested(turn.task_id):
            self.stop()
            raise TaskStopped("app-server runtime stopped")
        if turn.should_stop and turn.should_stop():
            self._cancel(turn)
            if not turn.prompt:
                raise TaskStopped("app-server stopped before delivery")
        self._check_interrupt(turn)
        remaining = turn.remaining()
        if remaining is not None and remaining <= 0:
            self._cancel(turn)
            if turn.prompt:
                try:
                    turn.prompt.result(timeout=CANCEL_GRACE)
                except Exception:
                    pass
            # Even a successful cancellation may leave a command running.
            self.stop()
            raise CommandTimeout(self.spec.name, turn.timeout, appserver=True)

    def _wait(self, future, limit):
        deadline = time.monotonic() + limit if limit is not None else None
        turn = self._current_scope
        while True:
            self._check_stop(turn)
            if deadline is not None and time.monotonic() >= deadline:
                raise CLIError("app-server request timed out")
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
                    if self._policy_error:
                        raise CLIError(self._policy_error)
                    raise CLIError(async_tasks.CRASHED_ERROR_PREFIX +
                                   "Codex app-server exited during the turn. Check partial work before resending.")

    def call(self, method, params):
        self._check_stop(self._current_scope)
        return self._wait(self.rpc.request(method, params), SETUP_TIMEOUT)

    def prompt(self, message):
        turn = self._current_scope
        self._check_stop(turn)
        verify = turn.kind in ("create", "send") and self.config.plan.mode == "profile"
        receipt = None
        start = PromptFuture()
        try:
            with self._input_lock:
                turn.log_start = self.lines() + 1
                if turn.kind == "send":
                    self._append_main_log_line(runtime.send_log_line(turn.task_id, message))
                self.log(f"=== CODEX APP-SERVER TURN START ({turn.kind}) ===")
                if verify:
                    offset = cx.rollout_size(cx.rollout_path_for(self.spec.session_id))
                    if offset is None and turn.kind == "send":
                        raise CLIError("Cannot establish a safe Codex rollout offset. No prompt was sent.")
                    receipt = evidence.begin(self.spec, self.config.plan, offset, _block_path(self.config),
                                             self.generation)
                self._check_stop(turn)
                turn.prompt = Future()  # terminal notification, separate from the start reply
                params = {"threadId": self.spec.session_id}
                method = "thread/compact/start"
                if turn.kind != "compact":
                    method = "turn/start"
                    # Bind on the reader before it dispatches the next frame,
                    # even if the worker has not resumed from _wait yet.
                    def bind_id(future):
                        if not future.exception():
                            self._bind_turn(turn, (future.result().get("turn") or {}).get("id"))

                    start.add_done_callback(bind_id)
                    params.update(turn_policy(self.config))
                    params.update(input=[{"type": "text", "text": message}], clientUserMessageId=turn.run_id)
                    effort = self.config.options.get("reasoning_effort")
                    if effort:
                        params["effort"] = effort
                    if self.level == "plan":
                        params["collaborationMode"] = {"mode": "plan", "settings": {
                            "model": self.config.options["model"], "reasoning_effort": effort,
                            "developer_instructions": None}}
                self.rpc.request(method, params, future=start)
            ack = self._wait(start, SETUP_TIMEOUT)
            if method == "turn/start":
                tid = ack["turn"]["id"]
                if not tid or turn.turn_id not in (None, tid):
                    raise CLIError("Codex returned a conflicting turn ID. Check partial work.")
                self._bind_turn(turn, tid)
            reply = self._wait(turn.prompt, None)
            # Some versions acknowledge interrupt after turn/completed.
            while turn.interrupt is not None and not turn.interrupt.done():
                self._check_stop(turn)
                time.sleep(.025)
            self._check_interrupt(turn)
        except BaseException:
            self.rpc.close()
            if receipt and not start.delivery_possible:
                receipt.unlink(missing_ok=True)
            raise
        with self._input_lock:
            turn.result_snapshot = reply
        deadline = evidence.deadline(turn.remaining())

        def interrupted():
            self._check_stop(turn)
            return turn.cancelled

        if verify:
            evidence.settle(self.spec, interrupted, deadline=deadline, notes=turn.notes)
        self._check_stop(turn)
        if reply.get("status") == "interrupted" or turn.cancelled:
            self.log("=== TURN STOPPED (a running command may still finish) ===")
            raise TaskStopped("Codex turn interrupted")
        turn.verify_end(reply, interrupted, deadline)
        if turn.failure and turn.kind != "send":
            raise CLIError(turn.failure_description)
        return reply

    def steer(self, message: str, *, join_hard_timeout=True, queued_ahead=()):
        with self._input_lock:
            turn = self._current_scope
            if (not turn or turn.kind != "send" or not turn.task_id or not turn.prompt or not turn.turn_id
                    or turn.prompt.done() or turn.cancelled or async_tasks.was_stopped(turn.task_id)
                    or not self.is_alive()):
                return None, "no Codex app-server send from this MCP server is running"
            if turn.override:
                return None, "the running Codex send uses per-call overrides"
            if not join_hard_timeout and turn.timeout is not None:
                return None, f"the running send has hard_timeout_seconds={turn.timeout}"
            if set(queued_ahead) - {turn.task_id}:
                return None, "a send queued earlier for this pair has not run yet"
            count = len(turn.chunks)
            turn.flush_text(self, count)
            boundary = count, self.lines(), datetime.utcnow()
            mid = uuid.uuid4().hex
            try:
                reply = self.rpc.request("turn/steer", {
                    "threadId": self.spec.session_id, "expectedTurnId": turn.turn_id,
                    "clientUserMessageId": mid, "input": [{"type": "text", "text": message}],
                }).result(timeout=STEER_TIMEOUT)
                if reply.get("turnId") != turn.turn_id:
                    raise CLIError("Unexpected turn ID")
            except SteerRejected:
                return None, "no active turn to steer"
            except (CLIError, FutureTimeout) as exc:
                turn.uncertain = "Steer acknowledgement lost"
                raise CLIError("Codex steer delivery uncertain. Check pair_poll before resending.") from exc
            try:
                turn.injected(self, message, boundary, mid)
            except Exception:
                turn.uncertain = "Failed to record steer"
                self.log("[steer bookkeeping unavailable]")
            return turn.task_id, "Follow-up written to the running Codex turn"


class AppServerAdapter(cx.CodexAdapter):
    # Warm and steerable; the job object ends the runtime with its server.
    capabilities = BackendCapabilities(
        steer=True, soft_stop=True, fork=True, rewind=True, handoff_target=True,
        connectors=True, native_context=True, warm_runtime=True)
    """Keep exec's rollout readers, result formatting and maintenance helpers."""
    appserver = True

    @contextmanager
    def _operation(self, spec, turn, *, new=False, model=None, effort=None, permission_mode=None):
        registry = runtime.registry()
        runtime.refuse_if_shutting_down()
        level = normalize_permission(permission_mode or spec.permission_mode)
        try:
            config = build_config(spec, new=new, model=model, effort=effort, permission_mode=level,
                                  history_only=turn.kind == "revert")
        except (ValueError, OSError, TypeError) as exc:
            raise CLIError(f"Cannot configure app-server: {exc}. {FIX}") from exc
        rt = registry.get_or_none(spec.name)
        try:
            if not new:
                evidence.settle(spec, turn.should_stop, deadline=evidence.deadline(turn.remaining()))
            _require_unblocked(config)
        except (evidence.UnverifiedProfile, TaskStopped):
            raise
        except (CLIError, OSError):
            if isinstance(rt, AppServerRuntime):
                registry.evict_if_current(spec.name, rt)
            raise
        if rt is not None and (new or not isinstance(rt, AppServerRuntime) or not rt.is_alive()
                               or rt.spec.session_id != spec.session_id or rt.config != config
                               or rt.level != level or rt.stamp != _stamp(spec)):
            registry.evict_if_current(spec.name, rt)
            rt = None
        if rt is None:
            rt = AppServerRuntime(spec, config, level)
        if not registry.claim_turn(rt, turn, started=rt.rpc is not None):
            # Idle eviction between the lookup and reservation.
            rt = AppServerRuntime(spec, config, level)
            if not registry.claim_turn(rt, turn, started=False):
                raise CLIError("app-server runtime changed while starting")
        try:
            if not rt.rpc:
                if not new:
                    codex_appserver_writer.handover(
                        spec, lambda: rt._closed.is_set() or (turn.should_stop and turn.should_stop()),
                        turn.remaining())
                try:
                    rt.start(new)
                except (TaskStopped, CommandTimeout, WriterConflict):
                    raise
                except Exception as exc:
                    message = str(exc) if isinstance(exc, (RuntimeError, CLIError)) else type(exc).__name__
                    raise CLIError(f"Cannot start codex app-server: {message}. {FIX}" if FIX not in message else message) from exc
            else:
                rt.spec = spec
            if rt.config.skip_git_env:
                turn.notes.append("Codex already sets GIT_CONFIG_* in its effective configuration. "
                                  "Skipped the pair's Git environment settings.")
            rt.counter.reload()
            yield rt
        except evidence.UnverifiedProfile:
            rt.log("=== TURN FAILED (sandbox evidence pending) ===")
            if new:
                # The caller rolls back registration. Even a persistent
                # runtime would be unreachable by pair_stop after that.
                registry.evict_if_current(spec.name, rt)
            raise
        except TaskStopped:
            # Keep only a prompt that reached a terminal cancellation reply.
            if turn.result_snapshot is None or not rt.is_alive():
                registry.evict_if_current(spec.name, rt)
            raise
        except BaseException as exc:
            rt.log(f"=== TURN FAILED ({type(exc).__name__}) ===")
            registry.evict_if_current(spec.name, rt)
            raise
        finally:
            try:
                rt.stamp = _stamp(rt.spec)
            except Exception:
                # Preserve a delivered answer if the rollout became unreadable.
                rt.stamp = object()
            rt.last_activity = datetime.utcnow()
            rt._current_scope = None

    def create(self, spec, initial_message=None):
        turn = Turn(None, "create", 300)
        with self._operation(spec, turn, new=True) as rt:
            rt.prompt(initial_message or cx.PROBE_PROMPT)
            rt.log("=== TURN COMPLETED (create) ===")
            path = self.transcript_path(rt.spec)
            return CreateResult(name=spec.name, session_id=rt.spec.session_id,
                                transcript_path=str(path) if path else None,
                                initial_response=turn.text(0, last=True),
                                instructions=cx.instructions_record("developer", cx.instructions_text(spec)),
                                notes=[*rt.config.plan.spawn_notes, *turn.notes])

    def send(self, spec, message, *, model=None, effort=None, permission_mode=None,
             timeout_seconds=300, on_event=None, should_stop=None, task_id=None):
        turn = Turn(task_id, "send", timeout_seconds, should_stop, on_event,
                    override=any(arg is not None for arg in (model, effort, permission_mode)))
        writer = activity.writer(spec.name, "codex")
        writer.turn_opened(task_id, "send", gen=turn.run_id, appserver=True)
        status, preview = "failed", ""
        try:
            with self._operation(spec, turn, model=model, effort=effort, permission_mode=permission_mode) as rt:
                result = turn.finish(rt, rt.prompt(message))
                status, preview = ("failed" if turn.failure else "done"), result.response
                return result
        except CLIError as exc:
            if isinstance(exc, InterruptFailed):
                status = "interrupt_failed"
            if str(exc).startswith(async_tasks.CRASHED_ERROR_PREFIX):
                status = "crashed"
            raise
        except TaskStopped:
            status = "stopped"
            raise
        except CommandTimeout:
            status = "timeout"
            raise
        finally:
            if status == "interrupt_failed":
                status = "failed"
            elif task_id and async_tasks.was_stopped(task_id):
                status = "stopped"
            writer.turn_closed(task_id, status=status, preview=preview, gen=turn.run_id)

    def context(self, spec, timeout_seconds=60):
        rt = runtime.registry().get_or_none(spec.name)
        turn = rt._current_scope if isinstance(rt, AppServerRuntime) and rt.spec.session_id == spec.session_id else None
        context = turn.context if turn else None
        if not context:
            return super().context(spec, timeout_seconds)
        used, size = context
        pct = 100 * used / size
        body = f"**Codex app-server live context** {used:,} / {size:,} tokens ({pct:.1f}%)"
        if rt.quota:
            body += f"\n{rt.quota}"
        return ContextReport(name=spec.name, session_id=spec.session_id, model=rt.config.options["model"],
                             tokens_used=used, tokens_max=size, percent=pct, raw_markdown=body)

    def fork(self, spec, sentinel=None, timeout_seconds=300):
        # The child needs an independent writer at its first resume. Keep
        # the source warm and close the short-lived fork process first.
        config = build_config(spec, new=False)
        evidence.settle(spec)
        _require_unblocked(config)
        rt = AppServerRuntime(spec, config, normalize_permission(spec.permission_mode))
        rt._current_scope = Turn(None, "fork", timeout_seconds)
        try:
            return rt.start(new=False, fork=True)
        finally:
            rt.stop()

    def compact(self, spec, steering_prompt=None, timeout_seconds=600, should_stop=None, task_id=None):
        self._compact_task_id = task_id
        result = super().compact(spec, steering_prompt, timeout_seconds, should_stop)
        result.trigger = "manual (app-server thread/compact/start)"
        return result

    def _appserver_compact(self, spec, *, timeout_seconds, should_stop):
        turn = Turn(self._compact_task_id, "compact", timeout_seconds, should_stop)
        with self._operation(spec, turn) as rt:
            rt.prompt(None)
            if not turn.compacted:
                raise CLIError("Codex did not confirm compaction. Check the rollout before retrying.")
            rt.log("=== TURN COMPLETED (compact) ===")

    @staticmethod
    def _history(sid, call, view):
        cursor = None
        while True:
            page = call("thread/turns/list", dict(threadId=sid, itemsView=view,
                                                  sortDirection="asc", limit=100, cursor=cursor))
            yield from page["data"]
            cursor = page.get("nextCursor")
            if not cursor:
                return

    def _read_history(self, spec):
        # A transcript read must not claim a writer, send a prompt or share
        # the running turn's deadline/cancellation state.
        rt = runtime.registry().get_or_none(spec.name)
        if isinstance(rt, AppServerRuntime) and rt.spec.session_id == spec.session_id and rt.is_alive():
            def request(method, params):
                return rt.rpc.request(method, params).result(timeout=15)
            return list(self._history(spec.session_id, request, "full"))
        config = build_config(spec, new=False, history_only=True)
        _require_unblocked(config, inspect_pending=False)
        reader = AppServerRuntime(spec, config, normalize_permission(spec.permission_mode))
        reader._current_scope = Turn(None, "history", 30)
        try:
            reader.connect()
            return list(self._history(spec.session_id, reader.call, "full"))
        finally:
            reader.stop()

    def transcript(self, spec, last_n):
        turns, tools = [], []
        for turn in self._read_history(spec):
            for item in turn.get("items") or []:
                kind = item.get("type")
                if kind == "userMessage":
                    role, text = "user", cx._content_text(item.get("content"))
                elif kind in ("agentMessage", "plan"):
                    role, text = "assistant", item.get("text")
                else:
                    if kind not in ("reasoning", "contextCompaction"):
                        tools.append(dict(name=kind, id=item.get("id"), input=item.get("command") or item.get("arguments")))
                    continue
                if text:
                    stamp = item.get("startedAtMs")
                    seconds = stamp / 1000 if stamp else turn.get("startedAt")
                    entry = dict(role=role, content=text, timestamp=datetime.utcfromtimestamp(seconds).isoformat() + "Z"
                                 if seconds else None)
                    if role == "assistant" and tools:
                        entry["tool_uses"], tools = tools, []
                    turns.append(entry)
        return turns[-last_n:] if last_n > 0 else turns

    def restore_rollout(self, spec, timeout_seconds=120):
        with self._operation(spec, Turn(None, "restore", timeout_seconds)) as rt:
            deadline = time.monotonic() + cx._RESTORE_WAIT_SECONDS
            while not self._rollout_plain(spec):
                rt._check_stop(rt._current_scope)
                if time.monotonic() >= deadline:
                    raise CLIError("Codex did not finish restoring the compressed rollout.")
                time.sleep(.1)
            rt.log("=== ROLLOUT RESTORED (thread/resume) ===")
            return "Codex restored the compressed rollout via thread/resume without a model call."

    def rewind_points(self, spec):
        # Reverted history may still be present in the physical rollout.
        points = []
        for turn in self._read_history(spec):
            items = turn.get("items") or []
            first = next((i for i in items if i["type"] == "userMessage"), None)
            if not first:
                continue
            text = " ".join(block.get("text", "") for block in first["content"])
            files = [c["path"] for i in items if i["type"] == "fileChange" for c in i.get("changes", [])]
            stamp = turn.get("startedAt")
            points.append(dict(point=len(points) + 1, turn_id=turn["id"], preview=" ".join(text.split())[:100],
                               timestamp=datetime.utcfromtimestamp(stamp).isoformat() + "Z" if stamp else None,
                               after_files=files, after_assistant_turns=sum(i["type"] == "agentMessage" for i in items),
                               after_tool_calls=sum(i["type"] not in ("agentMessage", "userMessage", "reasoning")
                                                    for i in items)))
        return points

    def revert(self, spec, before_turn_id):
        with self._operation(spec, Turn(None, "revert", 120)) as rt:
            ids = [t["id"] for t in self._history(spec.session_id, rt.call, "notLoaded")]
            if before_turn_id not in ids:
                raise CLIError("Codex history changed. List rewind points again.")
            keep = ids.index(before_turn_id)
            rt.call("thread/revert", dict(threadId=spec.session_id, beforeTurnId=before_turn_id))
            if [t["id"] for t in self._history(spec.session_id, rt.call, "notLoaded")] != ids[:keep]:
                raise CLIError("Codex returned unexpected history after rewind. Inspect it before retrying.")
            return len(ids) - keep
