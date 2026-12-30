"""Antigravity (`agy acp`) adapter: Gemini pairs through Google's official CLI.

Shape copied from the Codex app-server adapter (not shared): ``_operation``
claims the pair's warm runtime, starting or replacing it when its
conversation, level or configuration changed. Every conversation operation
goes through it: send, steer (on the runtime), compact and fork.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import re
import time

from claude_squared import activity, agy_media, agy_permissions as policy, agy_writer, async_tasks, runtime
from claude_squared.adapters.base import BackendCapabilities, PairAdapter
from claude_squared.agy_runtime import (GATED_VERSIONS, AgyConfig, AgyRuntime, command_refusal,
                                       leading_command, preamble_text)
from claude_squared.agy_turn import Turn
from claude_squared.errors import CLIError, CommandTimeout, PairError, TaskStopped, UnsupportedForBackend
from claude_squared.models import CompactResult, ContextReport, CreateResult, normalize_permission
from claude_squared.registry import logs_dir, pairs_dir, profiles_dir

DEFAULT_MODEL = "gemini-4-neon"
EFFORTS = ("low", "medium", "high", "xhigh")
DEFAULT_EFFORT = "high"
CONSTRAINED = ("read-only", "plan", "workspace")
AUTO_DISCLOSURE = (
    "Antigravity auto can write outside the workspace without asking, including additive changes and "
    "edits in other version-controlled projects. It can approve commands outside its sandbox and read "
    "outside the workspace. We flag visible outside file edits and explicit sandbox bypasses. Sub-agent "
    "tool calls and the filesystem effects of commands are not fully observable, so those flags are not "
    "a complete audit.")
WORKSPACE_READABLE = ("Everything inside the workspace (cwd and extra_dirs), .env files included, is "
                      "readable by the pair at every level: agy reads there without asking.")
WORKSPACE_NOTE = ("workspace on agy: edits inside the workspace are approved; commands run in agy's "
                  "sandbox, which blocks writes and network, so builds and tests that write files fail.")


def _entry_key(entry) -> list:
    return [entry.size, entry.mtime_ns, list(entry.file_id)]


def agy_home() -> Path:
    """agy's own folder. Only settings.json's ``permissions.allow`` and the
    pair's own conversation folder are ever read; sign-in files never."""
    return Path(os.path.expanduser("~")) / ".gemini" / "antigravity-cli"


def allow_rules_problem() -> str | None:
    """D11: why the constrained levels can't run, or None. Fails closed on a
    file that can't be read or parsed, or that isn't a JSON object whose
    permissions.allow (when present) is a list; a missing file has no rules. The
    contents are never logged."""
    path = agy_home() / "settings.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return f"agy's settings ({path}) can't be read"
    try:
        data = json.loads(raw)
        permissions = data.get("permissions", {})
        allow = permissions.get("allow", [])
        if not isinstance(allow, list):
            raise ValueError("permissions.allow is not a list")
    except (ValueError, AttributeError):
        # Not a JSON object, or a permissions / allow of the wrong shape.
        return f"agy's settings ({path}) can't be parsed"
    if allow:
        return (f"agy's settings ({path}) have permissions.allow entries, which could approve calls before "
                "claude-squared sees them")
    return None


def split_model(model: str | None, effort: str | None, inherited: str | None = None
                ) -> tuple[str, str | None, list[str]]:
    """Base model plus effort; an effort-suffixed slug (gemini-4-neon-high)
    is split. Effort is agy's thought_level: an explicit ``effort`` first,
    then the slug's suffix, then the pair's ``inherited`` effort."""
    notes = []
    m = (model or DEFAULT_MODEL).strip()
    e = (effort or "").strip().lower() or None
    match = re.fullmatch(r"(.+)-(low|medium|high|xhigh)", m)
    if match:
        if e and e != match[2]:
            notes.append(f"model {m!r} names effort {match[2]!r}; effort={e!r} wins.")
        m, e = match[1], e or match[2]
    e = e or (inherited or "").strip().lower() or None
    if e is not None and e not in EFFORTS:
        raise PairError(f"agy effort must be one of {list(EFFORTS)} (got {e!r})")
    return m, e or DEFAULT_EFFORT, notes


def version_note(level: str, version: str | None) -> str | None:
    if not version or version in GATED_VERSIONS or version == "starting":
        return None
    return (f"untested agy version {version}: the live sandbox gates haven't passed on it"
            + (", so commands are refused at this level." if level in CONSTRAINED else "."))


def level_notes(level: str, version: str | None = None) -> list[str]:
    notes = []
    if level == "auto":
        notes.append(AUTO_DISCLOSURE)
    elif level == "workspace":
        notes.append(WORKSPACE_NOTE)
    if level != "unrestricted":
        notes.append(WORKSPACE_READABLE)
    note = version_note(level, version)
    if note:
        notes.append(note)
    return notes


def _profile(spec) -> str | None:
    if not spec.profile_name:
        return None
    try:
        return (profiles_dir() / f"{spec.profile_name}.md").read_text(encoding="utf-8")
    except OSError:
        return None


def build_config(spec, *, model=None, effort=None, permission_mode=None) -> AgyConfig:
    level = normalize_permission(permission_mode or spec.permission_mode)
    m, e, _ = split_model(model or spec.model, effort, inherited=spec.effort)
    if level in CONSTRAINED:
        problem = allow_rules_problem()
        if problem:
            raise CLIError(f"Refused at {level}: {problem}. Remove them, or use auto or unrestricted.")
    bad = policy.check_disallowed(level, spec.disallowed_tools or ())
    if bad:
        raise CLIError(f"disallowed_tools {bad} can't be enforced on agy at {level}.")
    cwd = os.path.abspath(spec.cwd or os.getcwd())
    own = (str(logs_dir() / spec.name), str(pairs_dir() / "reports" / spec.name))
    return AgyConfig(level=level, cwd=cwd, model=m, effort=e,
                     extra_dirs=tuple(os.path.abspath(d) for d in spec.extra_dirs or ()),
                     allowed_tools=tuple(spec.allowed_tools or ()),
                     disallowed_tools=tuple(spec.disallowed_tools or ()), own_dirs=own,
                     preamble=preamble_text(spec, level, _profile(spec)))


class AntigravityAdapter(PairAdapter):
    backend_name = "antigravity"
    label = "Antigravity"
    capabilities = BackendCapabilities(steer=True, soft_stop=True, fork=True, native_context=True,
                                       warm_runtime=True)

    @classmethod
    def prepare_exclusive_writer(cls, spec, should_stop=None, timeout=None):
        """A locally owned live runtime is kept (fork runs on it); otherwise
        make sure no other MCP process holds the conversation."""
        if not spec.session_id or spec.session_id.startswith("pending"):
            return
        rt = runtime.registry().get_or_none(spec.name)
        if isinstance(rt, AgyRuntime) and rt.spec.session_id == spec.session_id and rt.is_alive():
            return
        agy_writer.handover(spec, should_stop, timeout)

    @contextmanager
    def _operation(self, spec, turn, *, new=False, model=None, effort=None, permission_mode=None):
        registry = runtime.registry()
        runtime.refuse_if_shutting_down()
        rt = registry.get_or_none(spec.name)
        try:
            config = build_config(spec, model=model, effort=effort, permission_mode=permission_mode)
        except CLIError:
            # D11 rechecked on warm reuse: a change retires the runtime.
            if isinstance(rt, AgyRuntime):
                registry.evict_if_current(spec.name, rt)
            raise
        if rt is not None and (new or not isinstance(rt, AgyRuntime) or not rt.is_alive() or not rt._configured
                               or rt.spec.session_id != spec.session_id or rt.config != config):
            registry.evict_if_current(spec.name, rt)
            rt = None
        if rt is None:
            rt = AgyRuntime(spec, config)
        if not registry.claim_turn(rt, turn, started=rt.rpc is not None):
            rt = AgyRuntime(spec, config)
            if not registry.claim_turn(rt, turn, started=False):
                raise CLIError("agy runtime changed while starting")
        ready = False
        try:
            if not rt.rpc:
                try:
                    rt.start(new, should_stop=lambda: rt._closed.is_set() or rt._stop_requested(turn),
                             timeout=turn.remaining())
                except (TaskStopped, CommandTimeout):
                    raise
                except CLIError:
                    raise
                except Exception as exc:
                    raise CLIError(f"Cannot start agy: {type(exc).__name__}: {exc}") from exc
            else:
                rt.spec = spec
                rt.config = config
            rt.counter.reload()
            ready = True
            yield rt
            if not rt.is_alive():
                self._retire(registry, spec.name, rt)
        except TaskStopped:
            # Keep a started runtime whose prompts all settled after the
            # cancel; an interrupted start is never reused.
            if not ready or not rt.is_alive() or any(not f.done() for f in turn.outstanding):
                self._retire(registry, spec.name, rt)
            raise
        except BaseException as exc:
            rt.log(f"=== AGY TURN FAILED ({type(exc).__name__}) ===")
            self._retire(registry, spec.name, rt)
            raise
        finally:
            rt.last_activity = datetime.utcnow()
            rt._current_scope = None

    @staticmethod
    def _retire(registry, name, rt):
        """Stop ``rt`` whether or not it is still the pair's entry."""
        if not registry.evict_if_current(name, rt):
            rt.stop()

    # Create / send -----------------------------------------------------

    def create(self, spec, initial_message=None):
        """Open a conversation without a model call; the first send carries
        the preamble (the server sends ``initial_message`` as a task)."""
        turn = Turn(task_id=None, kind="create", timeout=120)
        with self._operation(spec, turn, new=True) as rt:
            rt.log("=== AGY CONVERSATION CREATED ===")
            path = self.transcript_path(rt.spec)
            return CreateResult(name=spec.name, session_id=rt.spec.session_id,
                                transcript_path=str(path) if path else None,
                                notes=[f"agy {rt.version}", *level_notes(rt.level, rt.version)])

    @staticmethod
    def _refuse_command(rt, message):
        refusal = command_refusal(rt.commands, message)
        if refusal:
            raise PairError(refusal)

    def send(self, spec, message, *, model=None, effort=None, permission_mode=None,
             timeout_seconds=300, on_event=None, should_stop=None, task_id=None):
        turn = Turn(task_id=task_id, kind="send", timeout=timeout_seconds, should_stop=should_stop, on_event=on_event,
                    override=any(arg is not None for arg in (model, effort, permission_mode)))
        writer = activity.writer(spec.name, "antigravity")
        writer.turn_opened(task_id, "send", gen=turn.run_id)
        status, preview = "failed", ""
        try:
            with self._operation(spec, turn, model=model, effort=effort, permission_mode=permission_mode) as rt:
                self._refuse_command(rt, message)
                result = self._turn(rt, turn, message)
                status, preview = ("failed" if result.terminal_reason else "done"), result.response
                if rt.level == "auto" and normalize_permission(spec.permission_mode) != "auto":
                    result.notes.insert(0, AUTO_DISCLOSURE)  # a per-call change to auto
                note = version_note(rt.level, rt.version)
                if note:
                    result.notes.append(note)
                return result
        except CLIError as exc:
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
            if task_id and async_tasks.was_stopped(task_id):
                status = "stopped"
            writer.turn_closed(task_id, status=status, preview=preview, gen=turn.run_id)

    def _turn(self, rt, turn, message):
        # A fresh image baseline each turn, under the conversation's writer
        # lock (another MCP process may have run the last turn). The mark
        # left by the last turn spots late files: anything present now that
        # wasn't when that turn ended, or new after an unclean turn, is
        # reported as unattributed.
        collector = self._collector(rt)
        before = collector.snapshot() if collector is not None else {}
        mark = self._image_mark(rt)
        late = {n for n, e in before.items() if mark is not None and mark["known"].get(n) != _entry_key(e)}
        dirty = bool(mark and not mark["clean"])
        if collector is not None:
            self._save_image_mark(rt, False, before)  # unclean until this turn positively ends clean
        # A recognised command (/compact) must lead the prompt to dispatch:
        # the preamble waits for the next ordinary send.
        preamble = None if leading_command(rt.commands, message) else rt.preamble_due(rt.config.preamble)
        clean = False
        try:
            try:
                rt.prompt(message, preamble=preamble)
            finally:
                if preamble and turn.outstanding and turn.outstanding[0].delivery_possible:
                    rt.preamble_sent(preamble)
            clean = turn.uncertain is None  # an uncertain result is not a clean turn
        finally:
            if collector is not None:
                budget = {}  # one per-turn file, byte and time budget for both passes
                self._collect(rt, turn, collector, before, attributed=clean and not dirty, budget=budget)
                after = collector.snapshot()
                if late:
                    self._collect(rt, turn, collector, {n: e for n, e in after.items() if n not in late},
                                  attributed=False, budget=budget)
                    after = collector.snapshot()
                self._save_image_mark(rt, clean, after)
        return turn.finish(rt)

    @staticmethod
    def _mark_path(rt):
        return logs_dir() / rt.spec.name / "agy" / f"{rt.spec.session_id}.images.json"

    def _image_mark(self, rt):
        """{"clean": bool, "known": {name: key}} from the last turn, or None."""
        try:
            mark = json.loads(self._mark_path(rt).read_text(encoding="utf-8"))
            if isinstance(mark, dict) and isinstance(mark.get("known"), dict) and isinstance(mark.get("clean"), bool):
                return mark
        except (OSError, ValueError):
            pass
        return None

    def _save_image_mark(self, rt, clean, entries):
        path = self._mark_path(rt)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"clean": clean, "known": {n: _entry_key(e) for n, e in entries.items()}}),
                           encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    @staticmethod
    def _collector(rt):
        try:
            return agy_media.Collector(agy_home() / "brain", rt.spec.session_id,
                                       logs_dir() / rt.spec.name / "images", pairs_dir())
        except ValueError:
            return None

    @staticmethod
    def _collect(rt, turn, collector, before, *, attributed, budget=None):
        try:
            found = collector.collect(before, turn.task_id or turn.run_id, attributed=attributed, budget=budget)
        except Exception as exc:
            turn.notes.append(f"image collection failed ({type(exc).__name__})")
            return
        turn.artifacts.extend(found.artifacts)
        turn.unattributed.extend(found.unattributed)
        turn.notes.extend(found.notes)
        for item in [*found.artifacts, *found.unattributed]:
            rt.log(f"[image] {item['path']} ({item['kind']}, {item['bytes']:,} bytes)")

    # Compact / context / fork -------------------------------------------

    def compact(self, spec, steering_prompt=None, timeout_seconds=600, should_stop=None, task_id=None):
        turn = Turn(task_id=task_id, kind="compact", timeout=timeout_seconds, should_stop=should_stop)
        with self._operation(spec, turn) as rt:
            pre = rt.context[0] if rt.context else 0
            rt.prompt("/compact" + (f" {steering_prompt.strip()}" if steering_prompt and steering_prompt.strip() else ""))
            post = turn.context[0] if turn.context else pre
            rt.writer.note_compaction("manual", pre or None, session_id=rt.spec.session_id)
            return CompactResult(name=spec.name, session_id=spec.session_id, pre_tokens=pre, post_tokens=post,
                                 duration_ms=int((time.monotonic() - turn.started) * 1000),
                                 trigger="manual (agy /compact)",
                                 summary_preview=turn.text(0)[:300] or None)

    def context(self, spec, timeout_seconds=60):
        rt = runtime.registry().get_or_none(spec.name)
        used_size = rt.context if isinstance(rt, AgyRuntime) and rt.spec.session_id == spec.session_id else None
        if not used_size:
            used_size = self._sidecar_context(spec)
        if not used_size:
            raise PairError(f"No agy context figure for '{spec.name}' yet: it arrives with the first turn.")
        used, size = used_size
        pct = 100 * used / size
        return ContextReport(name=spec.name, session_id=spec.session_id, model=spec.model, tokens_used=used,
                             tokens_max=size, percent=round(pct, 1),
                             raw_markdown=f"**agy context** {used:,} / {size:,} tokens ({pct:.1f}%)")

    def _sidecar_context(self, spec):
        last = None
        for record in self._sidecar(spec):
            update = record.get("update") or {}
            if update.get("sessionUpdate") == "usage_update":
                used, size = update.get("used"), update.get("size")
                if type(used) is int and type(size) is int and 0 <= used <= size and size:
                    last = (used, size)
        return last

    def fork(self, spec, sentinel=None, timeout_seconds=300):
        """On the source's current owner: this process's live runtime, or a
        process that takes the source's writer lock. The fork is closed
        there before the new pair's runtime resumes it."""
        turn = Turn(task_id=None, kind="fork", timeout=timeout_seconds)
        with self._operation(spec, turn) as rt:
            base = {"cwd": rt.config.cwd, "mcpServers": []}
            if rt.config.extra_dirs:
                base["additionalDirectories"] = list(rt.config.extra_dirs)
            forked = rt.call("session/fork", {"sessionId": spec.session_id, **base}).get("sessionId")
            if not isinstance(forked, str) or not forked or forked == spec.session_id:
                raise CLIError("agy session/fork did not return a new conversation id")
            try:
                rt.call("session/close", {"sessionId": forked})
            except CLIError as exc:
                # The fork is still open in this process: retire it, and
                # publish the fork only once the process has exited.
                rt.log(f"[fork] session/close failed ({str(exc)[:120]}); retiring the source runtime")
                self._retire(runtime.registry(), spec.name, rt)
                try:
                    rt.proc.wait(timeout=10)
                except Exception:
                    raise CLIError("agy fork could not be closed and its process did not exit; the fork "
                                   "was not created. Retry pair_fork.") from exc
                rt.release_writer()
            rt.log(f"=== AGY FORK {forked} ===")
            return forked

    def invoke_skill(self, spec, skill_name, args=None, timeout_seconds=300):
        raise UnsupportedForBackend("pair_invoke", self.backend_name, spec.name, "use pair_compact for compaction")

    # Transcript ---------------------------------------------------------

    def transcript_path(self, spec):
        if not spec.session_id or spec.session_id.startswith("pending"):
            return None
        return logs_dir() / spec.name / "agy" / f"{spec.session_id}.updates.jsonl"

    def session_exists(self, spec):
        return bool(spec.session_id) and not spec.session_id.startswith("pending")

    def _sidecar(self, spec):
        path = self.transcript_path(spec)
        if path is None:
            return
        for candidate in (path.with_name(path.name.replace(".jsonl", ".1.jsonl")), path):
            try:
                with open(candidate, encoding="utf-8") as f:
                    for line in f:
                        try:
                            record = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(record, dict):
                            yield record
            except OSError:
                continue

    def transcript(self, spec, last_n):
        turns, current, tools = [], None, []
        records = list(self._sidecar(spec))
        # A steer's disposition is recorded after its prompt (by request id).
        # Request ids restart with each connection: key by runtime generation too.
        fate = {(r.get("gen"), r.get("id")): r.get("outcome") for r in records if r.get("kind") == "steer"}
        marks = {"rejected": "[follow-up not delivered] ", "uncertain": "[follow-up delivery uncertain] "}
        for record in records:
            kind = record.get("kind")
            stamp = datetime.utcfromtimestamp(record["t"]).isoformat() + "Z" if record.get("t") else None
            if kind == "prompt":
                outcome = fate.get((record.get("gen"), record.get("id"))) if record.get("role") == "steer" else None
                if outcome == "retried":
                    continue  # the same text follows as the retry
                current = None
                turns.append(dict(role="user", content=marks.get(outcome, "") + (record.get("text") or ""),
                                  timestamp=stamp))
            elif kind == "update":
                update = record.get("update") or {}
                what = update.get("sessionUpdate")
                if what == "agent_message_chunk":
                    text = (update.get("content") or {}).get("text")
                    if isinstance(text, str):
                        if current is None:
                            current = dict(role="assistant", content="", timestamp=stamp)
                            if tools:
                                current["tool_uses"], tools = tools, []
                            turns.append(current)
                        current["content"] += text
                elif what == "tool_call":
                    current = None
                    tools.append(dict(name=update.get("name") or update.get("kind"), id=update.get("toolCallId"),
                                      input=update.get("rawInput")))
        turns = [t for t in turns if t["content"].strip() or t["role"] == "user"]
        return turns[-last_n:] if last_n > 0 else turns


def tool_detail(log_dir: Path, tool_id: str, *, max_chars: int = 50_000) -> str:
    match = re.fullmatch(r"(?:T-)?(\d+)", tool_id.strip(), re.IGNORECASE)
    if not match:
        raise PairError("tool_id must be a T-N tag or its numeric part")
    tag = f"T-{int(match[1])}"
    path = log_dir / "agy-tool-items" / f"{tag}.json"
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise PairError(f"No agy tool detail recorded for {tag} (it may still be running).") from None
    except (OSError, ValueError) as exc:
        raise PairError(f"Cannot read agy tool detail for {tag}: {exc}") from exc
    text = json.dumps(record.get("item"), indent=2, ensure_ascii=False)
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n... [truncated; full record at {path}]"
    return f"=== {tag} (agy) ===\n{text}"
