"""Offline native app-server integration through the MCP server's tool functions."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
SCRATCH = ROOT / ".test-homes"
SCRATCH.mkdir(exist_ok=True)
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, ignore_cleanup_errors=True)
(Path(HOME.name) / ".git").mkdir()
(Path(HOME.name) / ".git/HEAD").touch()
os.environ.update(CLAUDE_HOME=str(Path(HOME.name) / "claude"), CODEX_HOME=str(Path(HOME.name) / "codex"),
                  CLAUDE_PAIR_CODEX_COMPLETION="off", CLAUDE_PAIR_CODEX_DENY_READ="")
from claude_squared import activity, async_tasks as tasks, codex_appserver as appserver, completion
from claude_squared import registry, runtime, self_update, server as server, settings
from claude_squared.adapters import codex as cx
from claude_squared.errors import CLIError, PairError
from claude_squared.models import PairSpec

from fake_appserver_mcp import FakeProcess
import appserver_smoke_cleanup as cleanup


def call(name, *args, **kwargs):
    f = getattr(server, "pair_" + name)
    return getattr(f, "fn", f)(*args, **kwargs)


def task_id(handle):
    return re.search(r"Async task: (\S+)", handle)[1]


class AppServerTests(unittest.TestCase):
    def setUp(self):
        self.name = "test-" + uuid.uuid4().hex[:8]
        self.spec = PairSpec(name=self.name, backend="codex", model="gpt-6-sol", effort="low",
                             cwd=HOME.name, session_id=str(uuid.uuid4()), permission_mode="workspace",
                             backend_options={"runtime": "appserver"})
        registry.add_pair(self.spec)
        self.reg = runtime.RuntimeRegistry()
        for p in (patch.object(runtime, "_REGISTRY", self.reg), patch.object(appserver, "AppServerProcess", FakeProcess),
                  patch.object(server.codex_appserver_process, "installed_version", return_value="codex-cli 1.2.4-test"),
                  patch.object(cx, "codex_executable", side_effect=AssertionError("unexpected exec fallback"))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.reg.stop_all)
        self.addCleanup(settings.reset_defaults)

    @property
    def rt(self):
        return self.reg.get_or_none(self.name)

    def send(self, message, **kwargs):
        return call("send_async", self.name, message, **kwargs)

    def wait(self, tid, status="done"):
        state = tasks.wait_for_task(tid, 8)
        self.assertEqual(state.status, status, state.error)
        return state

    def hold(self, message="hold", **kwargs):
        tid = task_id(self.send(message, **kwargs))
        end = time.monotonic() + 5
        while time.monotonic() < end:
            turn = self.rt and self.rt._current_scope
            if turn and turn.task_id == tid and turn.tools:
                return tid
            time.sleep(.02)
        self.fail(str(tasks.load_task(tid)))

    def test_create_reuse_and_detail(self):
        registry.remove_pair(self.name)
        call("create", self.name, model=self.spec.model, backend="codex", cwd=HOME.name,
             permission_mode="workspace", effort="low", backend_options={"runtime": "appserver"})
        rt = self.rt
        self.assertEqual(rt.spec.session_id, registry.get_pair(self.name).session_id)
        state = self.wait(task_id(self.send("failed-tool")))
        self.assertIs(rt, self.rt)
        self.assertEqual(state.result.response, "reply failed-tool")
        self.assertEqual(state.result.context.tokens_used, 555)
        self.assertIn("19%", state.result.plan_usage)
        self.assertIn("testplan", state.result.plan_usage)
        self.assertEqual(state.result.cache_read_tokens, 100)
        self.assertEqual(state.result.permission_denials[0].tool_name, "exec")
        # v0.31: an OS permission error is the sandbox's block, not an approval.
        self.assertEqual(state.result.permission_denials[0].kind, "sandbox")
        self.assertIn("Permission denied", call("tool_detail", self.name, "T-1"))
        log = rt.log_path.read_text(encoding="utf-8")
        self.assertIn("[T-1] [tool_result ERR] exit 5", log)
        self.assertIn("Permission denied", log)
        self.assertNotIn("never-log-this", log)
        for tool in (call("info", self.name), call("runtimes")):
            self.assertIn("1.2.3-test", tool)
            self.assertIn("1.2.4-test", tool)
        self.assertIn("warm codex app-server", call("status", self.name))
        # v0.31: account/rateLimits/updated is stored account-wide.
        self.assertIn("Codex plan: 19% of 5h limit, seen just now (account-wide)", call("status", self.name))
        self.assertEqual(self.rt.writer._state["context"]["used"], 555)
        self.assertEqual(registry.get_pair(self.name).turn_count, 1)
        self.assertIsNone(state.events_path)
        self.assertIsNone(state.child_pid)

    def test_literal_adapter_commands_and_queued_steer(self):
        for message in ("/logout", " \t/ StAtUs\n", "\ufeff /PLAN", "/compact", "\u00a0/goal clear"):
            result = self.wait(task_id(self.send(message))).result
            self.assertEqual(result.response, ("reply " + message).strip())
        tid = self.hold()
        handle = self.send(" / LoGoUt")
        self.assertIn("no active turn to steer", handle)
        self.wait(tid)
        state = self.wait(task_id(handle))
        self.assertEqual(state.result.response, "reply  / LoGoUt")

    def test_provider_failure_and_terminal_error_event(self):
        for prompt in ("provider", "error-event"):
            state = self.wait(task_id(self.send(prompt)), "failed")
            self.assertEqual(state.result.safety_kind, "error")
            self.assertIn("Provider unavailable", state.error)
            self.assertIn("failed", call("poll", state.task_id))
            self.assertEqual(self.wait_exit(state.task_id), 1)

        state = self.wait(task_id(self.send("quota-error")), "failed")
        self.assertEqual(state.result.safety_kind, "usage_limit")
        self.assertIn("usageLimitExceeded", state.error)

    def test_warning_after_answer_is_not_the_answer(self):
        state = self.wait(task_id(self.send("warnings")))
        self.assertEqual(state.result.response, "real answer")
        self.assertIn("Configuration warning", state.result.notes)
        self.assertIn("Configuration warning: check config", state.result.notes)
        self.assertIn("Codex warning: check settings", state.result.notes)
        self.assertEqual(state.result.notes.count("Codex auto-review warning: review unavailable"), 1)
        self.assertIn("Codex auto-review warning: second review", state.result.notes)
        self.assertNotIn("private-probe-value", state.model_dump_json())

    def test_dropped_steer_keeps_original_answer_and_never_resends(self):
        for message in ("dropped", "silent-drop"):
            # Earlier history contains the same user text. It cannot prove insertion.
            self.wait(task_id(self.send(message)))
            tid = self.hold()
            self.assertEqual(task_id(self.send(message)), tid)
            state = self.wait(tid, "failed")
            self.assertIn("uncertain", state.error)
            self.assertIn("before", state.result.response)
            self.assertIn("before", call("poll", tid))
            self.assertFalse(state.result.earlier_responses)
            self.assertEqual(tasks.latest_task_id_for_pair(self.name), tid)
            self.assertFalse(tasks.list_running_task_ids_for_pair(self.name))

    def test_steer_streamed_text_ranges_are_disjoint(self):
        tid = self.hold("hold-stream")
        self.assertEqual(task_id(self.send("more")), tid)
        self.assertEqual(task_id(self.send("finish")), tid)
        result = self.wait(tid).result
        first, second = result.earlier_responses
        lines = Path(result.log_path).read_text(encoding="utf-8").splitlines()
        for earlier, expected in ((first, "streaming"), (second, "middle")):
            self.assertLessEqual(earlier["log_line_start"], earlier["log_line_end"])
            segment = lines[earlier["log_line_start"] - 1:earlier["log_line_end"]]
            self.assertTrue(any(expected in line for line in segment), segment)
        self.assertLess(first["log_line_end"], second["log_line_start"])

    def test_shell_read_search_list_denials(self):
        state = self.wait(task_id(self.send("shell-reads")))
        self.assertEqual([d.tool_use_id for d in state.result.permission_denials], ["s", "l"])
        self.assertIn("Unclassified failed read", " ".join(state.result.notes))
        self.assertIn("Unclassified failed read", call("tool_detail", self.name, "T-1"))

    def test_late_completions_after_two_cancellations(self):
        for suffix in ("one", "two"):
            tid = self.hold("hold-late-" + suffix)
            call("stop", self.name)
            self.wait(tid, "stopped")
        self.wait(task_id(self.send("release-late")))
        for tag, suffix in (("T-1", "one"), ("T-2", "two")):
            detail = call("tool_detail", self.name, tag)
            self.assertIn("finished hold-late-" + suffix, detail)
        self.assertFalse(self.rt.cancelled_tools)

    def test_plan_collaboration_uses_native_plan_item(self):
        call("update", self.name, permission_mode="plan")
        result = self.wait(task_id(self.send("plan-review"))).result
        self.assertFalse(result.permission_denials)
        self.assertEqual(result.response, "Proposed plan")

    def test_project_git_environment_wins_at_preflight_and_on_warm_reuse(self):
        with patch.object(cx, "_windows_sandbox", return_value=True), patch.dict(os.environ, FAKE_SCENARIO="project-git"):
            for key in list(os.environ):
                if key.upper().startswith("GIT_CONFIG_"):
                    del os.environ[key]
            spec = registry.update_pair(self.name, backend_options={
                "runtime": "appserver", "config": {"shell_environment_policy.set.OTHER": "keep"}})
            requested = appserver.build_config(spec, new=False)
            self.assertTrue(requested.plan.git_env)
            first = self.wait(task_id(self.send("first")))
            rt = self.rt
            second = self.wait(task_id(self.send("second")))
            self.assertIs(rt, self.rt)
            self.assertEqual(appserver._block_path(rt.config), appserver._block_path(requested))
            for state in (first, second):
                self.assertEqual(sum("GIT_CONFIG_*" in note for note in state.result.notes), 1)

    def test_profile_breach_persists_for_create_and_send(self):
        with patch.object(cx, "_windows_sandbox", return_value=True):
            for creating in (True, False):
                cfg = appserver.build_config(self.spec, new=creating)
                marker = appserver._block_path(cfg)
                if creating:
                    with patch.dict(os.environ, FAKE_SCENARIO="breach"), self.assertRaisesRegex(CLIError, "breach"):
                        appserver.AppServerAdapter().create(self.spec)
                else:
                    state = self.wait(task_id(self.send("breach")), "failed")
                    self.assertIn("breach", state.error)
                self.assertIsNone(self.rt)
                self.assertTrue(marker.exists())
                changed = appserver.build_config(self.spec, new=creating, permission_mode="read-only")
                self.assertNotEqual(appserver._block_path(changed), marker)
                with patch.object(appserver, "AppServerProcess", side_effect=AssertionError("relaunched blocked profile")):
                    with self.assertRaisesRegex(CLIError, "blocked"):
                        appserver.AppServerAdapter().send(self.spec, "no")
                marker.unlink()

    def test_likely_hung_force_guidance(self):
        tid = self.hold()
        # Move the observer forward. The reader can still be logging the
        # tool whose arrival released hold(), updating last_activity.
        with patch.object(server, "datetime", wraps=datetime) as clock:
            clock.utcnow.return_value = datetime.utcnow() + timedelta(minutes=5)
            self.assertIn("pair_stop(force=True)", call("status", self.name))
        call("stop", self.name)
        self.wait(tid, "stopped")

    def wait_exit(self, tid):
        return subprocess.run([sys.executable, str(server._WAIT_SCRIPT_PATH), tid], timeout=10,
                              capture_output=True).returncode

    def test_mcp_client_default_steer(self):
        import asyncio
        from fastmcp import Client

        async def exercise():
            async with Client(server.mcp) as client:
                async def submit(message):
                    result = await client.call_tool("pair_send_async", {"name": self.name, "message": message},
                                                    timeout=20)
                    return result.content[0].text
                tid = task_id(await submit("hold"))
                for _ in range(120):
                    turn = self.rt and self.rt._current_scope
                    if turn and turn.tools:
                        break
                    await asyncio.sleep(.025)
                self.assertTrue(turn and turn.tools, str(tasks.load_task(tid)))
                handle = await submit("MCP")
                self.assertEqual(task_id(handle), tid, handle)
                state = await asyncio.to_thread(self.wait, tid)
                self.assertEqual(state.result.response, "after MCP")

        asyncio.run(exercise())

    def test_metadata_during_turn_and_mixed_update_timeout(self):
        tid = self.hold()
        rt = self.rt
        lock = server._with_pair_lock
        with patch.object(server, "_with_pair_lock", side_effect=lambda name: lock(name, timeout_s=0)):
            call("update", self.name, purpose="writing", context_alert_at=100000)
            with self.assertRaisesRegex(PairError, "this or another process.*idle"):
                call("update", self.name, purpose="changed", effort="high")
        self.assertIs(self.rt, rt)
        self.assertEqual(task_id(self.send("change")), tid)
        self.wait(tid)
        spec = registry.get_pair(self.name)
        self.assertEqual((spec.purpose, spec.context_alert_at, spec.turn_count), ("writing", 100000, 1))

    def test_injected_even_when_prompt_response_arrives_first(self):
        tid = self.hold()
        self.assertTrue(self_update._runtime_busy(self.name, self.rt, 0))
        self.assertEqual(json.loads(call("context", self.name, verbose=True))["tokens_used"], 555)
        handle = self.send("change")
        self.assertIn("Follow-up written to the running Codex turn", handle)
        self.assertEqual(task_id(handle), tid)
        state = self.wait(tid)
        self.assertEqual(state.result.response, "after change")
        self.assertEqual(state.result.earlier_responses[0]["response"], "before")
        report = registry.pairs_dir() / "reports" / self.name / (tid + ".md")
        content = report.read_bytes()
        self.assertIn(b"before steering", content)
        self.assertIn(b"after change", content)
        self.assertIn(str(report), call("poll", tid, summary=True))
        self.assertEqual(report.read_bytes(), content)
        self.assertIn("before steering", call("poll", tid))
        self.assertNotIn("2 turns", completion._turns_note(state))
        self.assertEqual(self.rt.writer._state["window_turns"][-1]["steer_count"], 1)
        self.assertIn("[steer ", self.rt.log_path.read_text(encoding="utf-8"))
        self.assertEqual(registry.get_pair(self.name).turn_count, 1)

    def test_steer_fallbacks(self):
        for outcome in ("ended", " /compact"):
            tid = self.hold()
            handle = self.send(outcome)
            self.assertIn("Instead it was queued", handle)
            self.assertNotEqual(tid, task_id(handle))
            self.wait(tid)
            self.assertEqual(self.wait(task_id(handle)).result.response, "reply " + outcome)

    def test_no_retry_if_steer_delivery_uncertain(self):
        tid = self.hold()
        with self.assertRaisesRegex(CLIError, "uncertain"):
            self.send("uncertain")
        self.wait(tid, "failed")
        self.assertFalse(tasks.list_running_task_ids_for_pair(self.name))

    def delayed_stop(self, message):
        task = task_id(self.send(message))
        until = time.monotonic() + 5
        while time.monotonic() < until:
            path = cx.rollout_path_for(self.spec.session_id)
            if path and path.with_suffix(".pending").exists():
                break
            time.sleep(.02)
        else:
            self.fail("fake did not receive turn/start")
        turn = self.rt._current_scope
        call("stop", self.name)
        while not turn.cancelled and time.monotonic() < until:
            time.sleep(.02)
        self.assertTrue(turn.cancelled)
        self.assertIsNone(turn.turn_id)
        path.with_suffix(".release").touch()
        self.wait(task, "stopped")
        self.assertEqual(path.with_suffix(".interrupts").read_text().splitlines(), [turn.turn_id])
        self.assertTrue(self.rt.is_alive())

    def test_stop_before_start_ack(self):
        self.delayed_stop("delayed-ack")

    def test_stop_before_started_notification(self):
        self.delayed_stop("delayed-started")

    def test_failed_interrupt_is_visible_to_poll(self):
        tid = self.hold("hold-reject-interrupt")
        call("stop", self.name)
        state = self.wait(tid, "failed")
        self.assertIn("turn/interrupt failed", state.error)
        self.assertIn("turn/interrupt failed", call("poll", tid))
        self.assertNotIn("private-probe-value", state.error)
        self.assertIsNone(self.rt)

    def test_settings_buffer_checks_only_opened_thread(self):
        adapter = appserver.AppServerAdapter()
        with patch.dict(os.environ, FAKE_SCENARIO="foreign-settings"):
            created = adapter.create(self.spec, "created")
            source = self.spec.model_copy(update={"session_id": created.session_id})
            self.assertNotEqual(adapter.fork(source), source.session_id)
            self.assertTrue(self.rt.is_alive())
        with patch.dict(os.environ, FAKE_SCENARIO="early-drift"):
            with self.assertRaisesRegex(CLIError, "thread/settings/updated"):
                adapter.fork(source)
            with self.assertRaisesRegex(CLIError, "thread/settings/updated"):
                adapter.create(self.spec, "must never run")

    def test_settings_change_during_terminal_wait_is_not_a_crash(self):
        state = self.wait(task_id(self.send("terminal-drift")), "failed")
        self.assertIn("thread/settings/updated", state.error)
        self.assertNotIn(tasks.CRASHED_ERROR_PREFIX, state.error)
        self.assertIsNone(self.rt)

    def test_create_and_compact_retain_only_safe_error_categories(self):
        adapter = appserver.AppServerAdapter()
        self.wait(task_id(self.send("seed")))
        self.reg.evict(self.name)
        for category in ("usageLimitExceeded", "modelNotFound", "unauthorized"):
            with self.subTest(category=category):
                with self.assertRaisesRegex(CLIError, category) as create_error:
                    adapter.create(self.spec, "create-error-" + category)
                self.assertNotIn("private-probe-value", str(create_error.exception))
                with patch.dict(os.environ, FAKE_SCENARIO="compact-error-" + category):
                    with self.assertRaisesRegex(CLIError, category) as compact_error:
                        adapter.compact(self.spec)
                self.assertNotIn("private-probe-value", str(compact_error.exception))

    def test_settings_change_during_revert_closes_writer(self):
        with patch.dict(os.environ, FAKE_SCENARIO="settings-drift"):
            self.wait(task_id(self.send("first")))
            self.wait(task_id(self.send("second")))
            with self.assertRaisesRegex(CLIError, "thread/settings/updated"):
                call("rewind", self.name, 2, archive=False)
        self.assertIsNone(self.rt)

    def test_late_sidecar_failure_does_not_crash_successor(self):
        tid = self.hold("hold-late-write")
        rt = self.rt
        call("stop", self.name)
        self.wait(tid, "stopped")
        with patch.object(cx, "save_codex_item", side_effect=PermissionError("busy")) as save:
            result = self.wait(task_id(self.send("release-late"))).result
            self.assertTrue(save.called)
        self.assertEqual(result.response, "reply release-late")
        self.assertIs(rt, self.rt)
        self.assertTrue(rt.is_alive())
        self.assertIn("late tool detail unavailable", rt.log_path.read_text(encoding="utf-8"))

    def test_canonical_completion_fills_missing_delta(self):
        result = self.wait(task_id(self.send("partial-stream"))).result
        self.assertEqual(result.response, "partial and complete")
        self.assertIn("partial and complete", self.rt.log_path.read_text(encoding="utf-8"))

    def test_native_diagnostics_are_sanitized(self):
        from claude_squared.codex_appserver_rpc import rpc_error
        private = "private-probe-value"
        for method in ("thread/resume", "config/read", "turn/start", "thread/fork"):
            for reason in ("other", "thread_active_writer"):
                error = rpc_error(method, dict(message=private, code=-32603, data=dict(reason=reason, value=private)))
                self.assertNotIn(private, str(error))
        state = self.wait(task_id(self.send("unsafe-error")), "failed")
        self.assertNotIn(private, state.model_dump_json())
        self.assertNotIn(private, call("poll", state.task_id))
        self.assertNotIn(private, self.rt.log_path.read_text(encoding="utf-8"))

    def test_reverted_turns_are_hidden_after_switch_to_exec(self):
        self.wait(task_id(self.send("retained")))
        self.wait(task_id(self.send("discarded")))
        call("rewind", self.name, 2, archive=False)
        path = cx.rollout_path_for(self.spec.session_id)
        self.assertIn("discarded", path.read_text())
        for backend in ("appserver", "exec"):
            if backend == "exec":
                call("update", self.name, backend_options={"runtime": "exec"})
            text = call("transcript", self.name)
            self.assertIn("retained", text)
            self.assertNotIn("discarded", text)
            points = json.loads(call("rewind_points", self.name, verbose=True))
            self.assertEqual([p["preview"] for p in points], ["retained"])
        before = len(path.read_text().splitlines())
        with path.open("a") as out:
            for kind, body in (("turn_context", {}), ("response_item", dict(
                    type="message", role="user", content="new work"))):
                print(json.dumps(dict(type=kind, payload=body)), file=out)
        self.assertEqual(cx.list_turn_points_codex(path)[1]["raw_line_index"], before)
        self.assertIn("new work", call("transcript", self.name))
        call("rewind", self.name, 2, archive=False)
        self.assertNotIn("discarded", call("transcript", self.name))

    def test_rewind_refuses_archive_on_transient_metadata_read_failure(self):
        for prompt in ("first", "retained"):
            self.wait(task_id(self.send(prompt)))
        path = cx.rollout_path_for(self.spec.session_id)
        path.write_text(json.dumps({"type": "session_meta", "payload": {
            "history_base": {"thread_id": self.spec.session_id, "end_ordinal_exclusive": 10}}}) + "\n")
        original_open = Path.open
        failures = []

        def busy_once(target, mode="r", *args, **kwargs):
            if target == path and mode == "rb" and not failures:
                failures.append(target)
                raise PermissionError("sharing violation")
            return original_open(target, mode, *args, **kwargs)

        with patch.object(Path, "open", busy_once):
            with self.assertRaisesRegex(PairError, "metadata.*retry"):
                call("rewind", self.name, 2)
        self.assertEqual(failures, [path])
        self.assertTrue(cx.has_history_base(path))
        self.assertFalse(list(registry.archive_dir().glob(f"{self.name}-*-prerewind.jsonl")))
        self.assertIn("retained", call("transcript", self.name))
        failures.clear()
        with patch.object(Path, "open", busy_once):
            call("rewind", self.name, 2, archive=False)
        self.assertEqual(failures, [path])
        self.assertNotIn("retained", call("transcript", self.name))

    def test_inherited_history_on_exec_switch_without_a_warm_writer(self):
        for prompt in ("first", "retained", "discarded"):
            self.wait(task_id(self.send(prompt)))
        first = json.loads(call("rewind", self.name, 3, verbose=True))
        backup = Path(first["archived_to"])
        self.assertIn("discarded", backup.read_text())
        call("update", self.name, backend_options={"runtime": "exec",
             "args": ["--color", "never", "--output-schema=schema.json"]})
        # Some Codex builds store only a delta over history_base on disk.
        path = cx.rollout_path_for(self.spec.session_id)
        path.write_text(json.dumps({"type": "session_meta", "payload": {
            "history_base": {"thread_id": self.spec.session_id, "end_ordinal_exclusive": 10}}}) + "\n")
        text = call("transcript", self.name)
        self.assertIn("retained", text)
        self.assertNotIn("discarded", text)
        points = json.loads(call("rewind_points", self.name, verbose=True))
        self.assertEqual([p["preview"] for p in points], ["first", "retained"])
        self.assertIsNone(self.rt)
        archives = set(backup.parent.glob("*-prerewind.jsonl"))
        with patch.object(appserver.AppServerAdapter, "revert", side_effect=AssertionError("unexpected mutation")):
            with self.assertRaisesRegex(PairError, "history_base.*archive=False"):
                call("rewind", self.name, 2)
        self.assertEqual(set(backup.parent.glob("*-prerewind.jsonl")), archives)
        self.assertIn("discarded", backup.read_text())
        self.assertIn("retained", call("transcript", self.name))
        with patch.object(cx, "truncate_rollout_before_line", side_effect=AssertionError("no local cut index")):
            call("rewind", self.name, 2, archive=False)
        self.assertNotIn("retained", call("transcript", self.name))
        self.assertIsNone(self.rt)

    def test_soft_stop_keeps_runtime_and_routes_late_update_to_original_tool(self):
        tid = self.hold()
        rt = self.rt
        self.assertIn("may still finish", call("stop", self.name))
        self.wait(tid, "stopped")
        self.assertTrue(rt.is_alive())
        self.wait(task_id(self.send("next")))
        self.assertIs(rt, self.rt)
        self.assertNotIn("late output", rt.log_path.read_text(encoding="utf-8"))
        self.assertIn("late output", call("tool_detail", self.name, "T-1"))

    @unittest.skipUnless(os.name == "nt", "Windows sharing violation")
    def test_stop_waiter_during_task_replace(self):
        tid = self.hold()
        call("stop", self.name, force=True)
        state = self.wait(tid, "stopped")
        with patch.object(Path, "read_text", side_effect=[PermissionError(), state.model_dump_json()]):
            self.assertEqual(tasks.load_task(tid).status, "stopped")

    def test_force_then_resume_and_crash(self):
        tid = self.hold()
        rt = self.rt
        call("stop", self.name, force=True)
        self.wait(tid, "stopped")
        self.assertFalse(rt.is_alive())
        resumed = self.wait(task_id(self.send("again")))
        self.assertEqual(resumed.result.session_id, self.spec.session_id)
        self.assertIsNot(rt, self.rt)
        for message in ("crash",):
            tid = task_id(self.send(message))
            self.assertTrue(self.wait(tid, "failed").error.startswith(tasks.CRASHED_ERROR_PREFIX))
            self.assertEqual(self.wait_exit(tid), 6)
            headline = call("poll", tid)
            self.assertIn("CRASHED", headline)
            self.assertIn("Codex", headline)
            self.assertNotIn("claude.exe", headline)
        with patch.dict(os.environ, FAKE_SCENARIO="startup-crash"):
            state = self.wait(task_id(self.send("hello")), "failed")
            self.assertIn("failed to start", state.error)
            self.assertEqual(self.wait_exit(state.task_id), 1)

    def test_foreign_stop(self):
        for force in (False, True):
            tid = self.hold()
            rt = self.rt
            # A different server process sees task files only.
            result = subprocess.run([sys.executable, "-c",
                "from claude_squared.server import pair_stop as f; "
                f"print(getattr(f, 'fn', f)({self.name!r}, force={force}))"],
                env=dict(os.environ, PYTHONPATH=str(ROOT / "src")), timeout=20,
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("stop marker", result.stdout)
            self.wait(tid, "stopped")
            self.assertEqual(rt.is_alive(), not force)
            if not force:
                result = subprocess.run([sys.executable, "-c",
                    "from claude_squared.server import pair_stop as f; "
                    f"print(getattr(f, 'fn', f)({self.name!r}, force=True))"],
                    env=dict(os.environ, PYTHONPATH=str(ROOT / "src")), timeout=20,
                    capture_output=True, text=True, encoding="utf-8", errors="replace")
                self.assertIn("owning MCP session", result.stdout)
                self.assertIn(str(os.getpid()), result.stdout)
                self.assertTrue(rt.is_alive())

    def test_timeout_and_queued_followup(self):
        with patch.object(appserver, "CANCEL_GRACE", .1):
            tid = self.hold("hold-wedged", hard_timeout_seconds=2)
            rt = self.rt
            handle = self.send("queue")
            self.assertIn("Not steered", handle)
            self.assertIn("timeout", self.wait(tid, "failed").error)
            self.assertFalse(rt.is_alive())
            self.wait(task_id(handle))

    def test_queue_and_override(self):
        tid = self.hold()
        queued = task_id(self.send("second", steer=False))
        third = self.send("third")
        self.assertIn("queued earlier", third)
        call("stop", self.name)
        self.wait(tid, "stopped")
        self.wait(queued)
        self.wait(task_id(third))
        rt = self.rt
        self.wait(task_id(self.send("override", override_permission_mode="read-only")))
        self.assertEqual(self.rt.level, "read-only")
        self.assertFalse(rt.is_alive())
        self.wait(task_id(self.send("normal")))
        self.assertEqual(self.rt.level, "workspace")

    def test_permission_requests(self):
        for level, answer in (("auto", "reviewed"), ("read-only", "decline"), ("workspace", "decline")):
            state = self.wait(task_id(self.send("permission", override_permission_mode=level)))
            self.assertEqual(state.result.response, answer)
            self.assertEqual(bool(state.result.permission_denials), level != "auto")
            self.assertIn("[auto review]" if level == "auto" else "[denied]", self.rt.log_path.read_text())
        self.assertEqual(self.wait(task_id(self.send("unknown-request"))).result.response, "rejected")

    def test_guardian_denial_and_explicit_permission_requests(self):
        result = self.wait(task_id(self.send("guardian-deny", override_permission_mode="auto"))).result
        self.assertEqual(result.guardian_notes, ["denied"])
        self.assertEqual([d.tool_name for d in result.permission_denials], ["guardian-review"])
        for prompt in ("edit", "extra-access"):
            result = self.wait(task_id(self.send(prompt))).result
            self.assertEqual(result.response, "decline")
            self.assertTrue(result.permission_denials)

    def test_resume_error_and_orphan(self):
        with patch.dict(os.environ, FAKE_SCENARIO="bad-resume"):
            state = self.wait(task_id(self.send("hello")), "failed")
        self.assertIn("saved permission profile", state.error)
        self.assertIn('runtime "exec"', state.error)
        self.assertIsNone(self.rt)
        self.assertIn("Conversation intact", tasks._orphan_message(state))
        self.assertFalse(tasks.is_detached(state))

    def test_smoke_cleanup_releases_old_writer_before_delete_and_warns(self):
        self.wait(task_id(self.send("seed")))
        rt = self.rt
        registry.update_pair(self.name, session_id=str(uuid.uuid4()))
        seen = []

        def delete(sid):
            seen.append((sid, rt.is_alive()))
            raise CLIError("failed to delete session")

        with patch.object(cx, "delete_thread", side_effect=delete), patch("builtins.print") as output:
            cleanup.remove_probe_thread(self.spec)
            self.assertEqual(seen, [(self.spec.session_id, False)])
            self.assertIn("WARN retained probe thread", output.call_args.args[0])
            self.assertIn("failed to delete session", output.call_args.args[0])
            cleanup.remove_probe_thread(registry.get_pair(self.name))
            self.assertEqual(len(seen), 1)

    def test_smoke_cleanup_deletes_fork_before_source(self):
        parent = self.spec.session_id
        child = str(uuid.uuid4())
        probes = {sid: self.spec.model_copy(update={"session_id": sid}) for sid in (parent, child)}
        registry.update_pair(self.name, session_id=str(uuid.uuid4()))
        deleted = []

        def delete(sid):
            if sid == parent and child not in deleted:
                raise CLIError("failed to delete session")
            deleted.append(sid)

        with patch.object(cx, "delete_thread", side_effect=delete):
            cleanup.remove_probe_threads(probes)
        self.assertEqual(deleted, [child, parent])

    def test_smoke_directory_retries_then_warns_without_masking_exit(self):
        remove = cleanup.shutil.rmtree
        with patch.object(cleanup, "time"), patch("builtins.print") as output:
            with patch.object(cleanup.shutil, "rmtree", side_effect=[PermissionError("busy"), None]) as retry:
                with cleanup.probe_directory(HOME.name, "retry-") as root:
                    pass
                self.assertEqual(retry.call_count, 2)
                output.assert_not_called()
            remove(root)
            with patch.object(cleanup.shutil, "rmtree", side_effect=PermissionError("busy")):
                with self.assertRaises(SystemExit) as exit_status:
                    with cleanup.probe_directory(HOME.name, "leftover-") as root:
                        raise SystemExit(0)
                self.assertEqual(exit_status.exception.code, 0)
                self.assertIn("WARN leftover probe directory", output.call_args.args[0])
                self.assertIn(str(root), output.call_args.args[0])
            remove(root)

    def test_two_stdio_mcp_owners_and_exec_switch(self):
        import asyncio
        from fastmcp import Client
        from fastmcp.client.transports import StdioTransport

        registry.update_pair(self.name, persistent=True)

        def client():
            return Client(StdioTransport(sys.executable, [str(Path(__file__).with_name("fake_appserver_mcp.py"))],
                                         cwd=HOME.name, env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
                                         keep_alive=False))

        async def rpc(owner, method, **kwargs):
            result = await owner.call_tool("pair_" + method, dict(name=self.name, verbose=True, **kwargs), timeout=30)
            return json.loads(result.content[0].text)

        async def exercise():
            async with client() as a, client() as b:
                for source, target in ((a, b), (b, a)):
                    result = await rpc(source, "send", message="hello")
                    self.assertEqual(result["response"], "reply hello")
                    self.assertEqual(result["session_id"], self.spec.session_id)
                    self.assertTrue((await rpc(source, "status"))["runtime_alive"])
                    self.assertFalse((await rpc(target, "status"))["runtime_alive"])
                await rpc(a, "update", backend_options={"runtime": "exec"})
                self.assertFalse((await rpc(b, "status"))["runtime_alive"])
                switched = await rpc(a, "send", message="after")
                self.assertEqual(switched["response"], "exec after")
                self.assertEqual(switched["session_id"], self.spec.session_id)

        asyncio.run(exercise())

    def test_native_writer_conflict_preserves_guidance(self):
        from filelock import FileLock
        root = Path(os.environ["CODEX_HOME"]) / "sessions/2000/01/01"
        root.mkdir(parents=True, exist_ok=True)
        with FileLock(str(root / f"rollout-{self.spec.session_id}.jsonl.writer")):
            state = self.wait(task_id(self.send("conflict")), "failed")
        self.assertIn("in use by another Codex client", state.error)
        self.assertIn("Close the session there", state.error)

    def test_writer_handover_never_touches_busy_or_successor(self):
        from claude_squared import codex_appserver_writer as writers
        from claude_squared.errors import TaskStopped
        tid = self.hold()
        rt = self.rt
        directory = writers._directory(self.spec.session_id)
        receipt, = directory.glob("*.writer")
        with self.assertRaisesRegex(CLIError, f"MCP PID {os.getpid()}"):
            writers.handover(self.spec, timeout=.35)
        self.assertTrue(rt.is_alive())
        self.assertFalse(receipt.with_suffix(".retire").exists())
        with self.assertRaises(TaskStopped):
            writers.handover(self.spec, should_stop=receipt.with_suffix(".retire").exists)
        self.assertFalse(receipt.with_suffix(".retire").exists())
        call("stop", self.name, force=True)
        self.wait(tid, "stopped")
        self.wait(task_id(self.send("next")))
        stale = receipt.with_suffix(".retire")
        stale.touch()
        time.sleep(.4)
        self.assertTrue(self.rt.is_alive())
        stale.unlink()

    def test_writer_exits_while_waiting_with_open_observer_handle(self):
        writers = appserver.codex_appserver_writer
        directory = writers._directory(self.spec.session_id)
        directory.mkdir(parents=True)
        owner = directory / (uuid.uuid4().hex + ".writer")
        with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as child:
            started = writers.process_identity.started_at(child.pid)
            owner.write_text(json.dumps(dict(pid=child.pid, started=started, child=child.pid,
                                             child_started=started)))
            def release():
                if owner.with_suffix(".retire").exists() and child.poll() is None:
                    child.communicate(b"exit\n", timeout=3)
                return False

            writers.handover(self.spec, should_stop=release, timeout=1)
            self.assertEqual(child.returncode, 0)
            self.assertFalse(owner.exists())
            # Recheck with the Popen handle still open on an already dead owner.
            owner.write_text(json.dumps(dict(pid=child.pid, started=started, child=child.pid,
                                             child_started=started)))
            writers.handover(self.spec, timeout=.1)
            self.assertFalse(owner.exists())

    def test_reclaim_after_monitor_exhausts_unlink_retries(self):
        writers = appserver.codex_appserver_writer
        self.wait(task_id(self.send("seed")))
        owner, = writers._directory(self.spec.session_id).glob("*.writer")
        unlink = Path.unlink
        attempts = []

        def deny(path, **kw):
            if path == owner:
                attempts.append(path)
                raise PermissionError("busy")
            return unlink(path, **kw)

        with patch.object(Path, "unlink", deny):
            self.reg.evict(self.name)
            until = time.monotonic() + 2
            while len(attempts) < 5 and time.monotonic() < until:
                time.sleep(.02)
        self.assertEqual(len(attempts), 5)
        self.assertTrue(owner.exists())
        writers.handover(self.spec, timeout=.2)
        self.assertFalse(owner.exists())
        self.wait(task_id(self.send("after")))

    def test_late_breach_on_create_and_send(self):
        with patch.object(cx, "_windows_sandbox", return_value=True):
            for creating in (True, False):
                marker = appserver._block_path(appserver.build_config(self.spec, new=creating))
                if creating:
                    with patch.dict(os.environ, FAKE_SCENARIO="late-breach"), self.assertRaisesRegex(CLIError, "breach"):
                        appserver.AppServerAdapter().create(self.spec)
                else:
                    state = self.wait(task_id(self.send("late-breach")), "failed")
                    self.assertIn("breach", state.error)
                self.assertTrue(marker.exists())
                marker.unlink()

    def test_unverified_cursor_survives_eviction_and_blocks_next_delivery(self):
        with patch.object(cx, "_windows_sandbox", return_value=True), patch.object(appserver.evidence, "WAIT_SECONDS", .25):
            self.wait(task_id(self.send("first")))
            path = cx.rollout_path_for(self.spec.session_id)
            before = path.stat().st_size
            failed = self.wait(task_id(self.send("missing-profile")), "failed")
            self.assertIn("unverified", failed.error)
            receipt = appserver.evidence.pending_path(self.spec.session_id)
            self.assertEqual(json.loads(receipt.read_bytes())["offset"], before)
            self.reg.evict(self.name)
            blocked = self.wait(task_id(self.send("not delivered")), "failed")
            self.assertIn("unverified", blocked.error)
            self.assertNotIn("not delivered", path.read_text())
            with path.open("a") as stream:
                stream.write(json.dumps({"type": "turn_context", "payload": {"permission_profile": {
                    "network": "enabled", "file_system": {"entries": []}}}}) + "\n")
            blocked = self.wait(task_id(self.send("still blocked")), "failed")
            self.assertIn("breach", blocked.error)
            self.assertNotIn("still blocked", path.read_text())
            self.assertFalse(receipt.exists())

    def test_cancel_before_queue_with_receipt_does_not_block(self):
        from claude_squared.errors import TaskStopped
        receipt = appserver.evidence.pending_path(self.spec.session_id)
        with patch.object(cx, "_windows_sandbox", return_value=True):
            with self.assertRaisesRegex(TaskStopped, "before delivery"):
                appserver.AppServerAdapter().send(self.spec, "no delivery", should_stop=receipt.exists)
            self.assertFalse(receipt.exists())
            self.wait(task_id(self.send("next")))
            self.assertNotIn("no delivery", cx.rollout_path_for(self.spec.session_id).read_text())

    def test_immediate_transport_failure_vs_lost_reply(self):
        receipt = appserver.evidence.pending_path(self.spec.session_id)
        with patch.object(cx, "_windows_sandbox", return_value=True):
            self.wait(task_id(self.send("seed")))
            with patch.object(self.rt.rpc, "request", side_effect=CLIError("closed before delivery")):
                self.wait(task_id(self.send("never queued")), "failed")
            self.assertFalse(receipt.exists())
            self.wait(task_id(self.send("next")))
            with patch.object(self.rt.proc.stdin, "write", side_effect=BrokenPipeError()):
                failed = self.wait(task_id(self.send("never written")), "failed")
                self.assertIn("No prompt was delivered", failed.error)
            self.assertFalse(receipt.exists())
            self.wait(task_id(self.send("disconnect-before-ack")), "failed")
            self.assertTrue(receipt.exists())
            self.assertNotIn("never", cx.rollout_path_for(self.spec.session_id).read_text())

    def test_adapter_cancel_before_turn_start_requires_explicit_recovery(self):
        # A turn can be interrupted before its first item is committed.
        receipt = appserver.evidence.pending_path(self.spec.session_id)
        with patch.object(cx, "_windows_sandbox", return_value=True), patch.object(appserver.evidence, "WAIT_SECONDS", .15):
            self.wait(task_id(self.send("seed")))
            rollout = cx.rollout_path_for(self.spec.session_id)
            before = rollout.read_bytes()
            tid = task_id(self.send("cancel-before-start"))
            waiting = rollout.with_suffix(".waiting")
            until = time.monotonic() + 3
            while not waiting.exists() and time.monotonic() < until:
                time.sleep(.02)
            self.assertTrue(waiting.exists())
            call("stop", self.name)
            self.wait(tid, "stopped")
            self.assertTrue(receipt.exists())
            failed = self.wait(task_id(self.send("not delivered")), "failed")
            self.assertIn(str(receipt), failed.error)
            self.assertIn(str(rollout), failed.error)
            self.assertIn(f"byte {len(before)}", failed.error)
            self.assertIn("recover_appserver", failed.error)
            rt = self.rt
            with self.assertRaisesRegex(PairError, "current Codex thread ID"):
                call("stop", self.name, recover_appserver=str(uuid.uuid4()))
            self.assertTrue(receipt.exists())
            result = call("stop", self.name, recover_appserver=self.spec.session_id)
            self.assertIn("Delivery remains uncertain", result)
            self.assertFalse(rt.is_alive())
            self.assertIn("[recovery]", rt.log_path.read_text(encoding="utf-8"))
            self.assertFalse(receipt.exists())
            self.assertEqual(rollout.read_bytes(), before)
            self.wait(task_id(self.send("recovered")))

    def test_recovery_refuses_executed_turn_without_profile(self):
        sid = self.spec.session_id
        with patch.object(cx, "_windows_sandbox", return_value=True), patch.object(appserver.evidence, "WAIT_SECONDS", .15):
            self.wait(task_id(self.send("seed")))
            rollout = cx.rollout_path_for(sid)
            offset = rollout.stat().st_size
            self.wait(task_id(self.send("missing-profile")), "failed")
            tail = rollout.read_bytes()[offset:]
            self.assertIn(b'"user_message"', tail)
            self.assertIn(b'"task_complete"', tail)
            self.assertNotIn(b'"turn_context"', tail)
            rt = self.rt
            receipt = appserver.evidence.pending_path(sid)
            before = receipt.read_bytes()
            with self.assertRaisesRegex(appserver.evidence.UnverifiedProfile, "turn activity") as error:
                call("stop", self.name, recover_appserver=sid)
            self.assertIn(str(rollout), str(error.exception))
            self.assertIn(f"byte {offset}", str(error.exception))
            self.assertEqual(receipt.read_bytes(), before)
            self.assertNotIn("[recovery]", rt.log_path.read_text(encoding="utf-8"))

    def test_recovery_refuses_busy_pair(self):
        sid = self.spec.session_id
        with patch.object(cx, "_windows_sandbox", return_value=True):
            tid = self.hold()
            try:
                with self.assertRaisesRegex(PairError, "busy|pending tasks"):
                    call("stop", self.name, recover_appserver=sid)
                self.assertTrue(self.rt.is_alive())
                self.assertTrue(appserver.evidence.pending_path(sid).exists())
                self.assertEqual(tasks.load_task(tid).status, "running")
            finally:
                call("stop", self.name, force=True)
                self.wait(tid, "stopped")

    def test_recovery_refuses_shared_thread_before_retiring_writer(self):
        sid = self.spec.session_id
        alias = self.name + "-alias"
        with patch.object(cx, "_windows_sandbox", return_value=True), patch.object(appserver.evidence, "WAIT_SECONDS", .15):
            self.wait(task_id(self.send("missing-profile")), "failed")
            rt = self.rt
            self.append_profile(sid, breach=False)
            registry.add_pair(self.spec.model_copy(update={"name": alias}))
            for alias_id in (sid, sid.upper()):
                registry.update_pair(alias, session_id=alias_id)
                for name, thread_id, other in ((alias, alias_id, self.name), (self.name, sid, alias)):
                    with self.assertRaisesRegex(PairError, f"also registered as '{other}'"):
                        call("stop", name, recover_appserver=thread_id)
                    self.assertTrue(rt.is_alive())
                    self.assertTrue(appserver.evidence.pending_path(sid).exists())

    def test_missing_evidence_survives_forget_only_for_original_thread(self):
        receipt = appserver.evidence.pending_path(self.spec.session_id)
        with patch.object(cx, "_windows_sandbox", return_value=True), patch.object(appserver.evidence, "WAIT_SECONDS", .15):
            self.wait(task_id(self.send("missing-profile")), "failed")
            with self.assertRaises(appserver.evidence.UnverifiedProfile):
                appserver.prepare_external_writer(self.spec)
            call("forget", self.name, archive=False)
            replacement = self.spec.model_copy(update={"session_id": str(uuid.uuid4())})
            registry.add_pair(replacement)
            self.wait(task_id(self.send("replacement")))
            self.assertTrue(receipt.exists())
            with self.assertRaises(appserver.evidence.UnverifiedProfile):
                appserver.evidence.settle(self.spec)
            legacy = appserver.evidence.pending_path(self.name, legacy=True)
            receipt.rename(legacy)
            appserver.evidence.settle(replacement)
            with self.assertRaises(appserver.evidence.UnverifiedProfile):
                appserver.evidence.settle(self.spec)

    def append_profile(self, thread_id, *, breach):
        profile = {"network": "enabled" if breach else "restricted", "file_system": {"entries": []}}
        with cx.rollout_path_for(thread_id).open("a") as stream:
            stream.write(json.dumps({"type": "turn_context", "payload": {"permission_profile": profile}}) + "\n")

    def test_late_breach_before_forget_blocks_same_policy_recreation(self):
        with patch.object(cx, "_windows_sandbox", return_value=True), patch.object(appserver.evidence, "WAIT_SECONDS", .15):
            self.wait(task_id(self.send("missing-profile")), "failed")
            marker = appserver._block_path(self.rt.config)
            self.append_profile(self.spec.session_id, breach=True)
            self.assertIn("sandbox breach", call("forget", self.name, archive=False))
            self.assertTrue(marker.exists())
            self.assertNotIn(self.name, registry.load().pairs)
            with patch.object(appserver, "AppServerProcess", side_effect=AssertionError("blocked launch")):
                with self.assertRaisesRegex(CLIError, "blocked"):
                    appserver.AppServerAdapter().create(self.spec)
            marker.unlink()

    def test_late_breach_after_forget_checked_before_new_launch(self):
        with patch.object(cx, "_windows_sandbox", return_value=True), patch.object(appserver.evidence, "WAIT_SECONDS", .15):
            self.wait(task_id(self.send("missing-profile")), "failed")
            marker = appserver._block_path(self.rt.config)
            call("forget", self.name, archive=False)
            self.assertFalse(marker.exists())
            self.append_profile(self.spec.session_id, breach=True)
            with patch.object(appserver, "AppServerProcess", side_effect=AssertionError("blocked launch")):
                with self.assertRaisesRegex(CLIError, "sandbox breach"):
                    appserver.AppServerAdapter().create(self.spec)
            self.assertTrue(marker.exists())
            marker.unlink()

    def test_persistent_create_without_evidence_evicts_and_keeps_receipt(self):
        name = self.name + "-new"
        started = []

        def capture(*args, **kwargs):
            process = FakeProcess(*args, **kwargs)
            started.append(process.proc)
            return process

        with patch.object(cx, "_windows_sandbox", return_value=True), patch.object(appserver.evidence, "WAIT_SECONDS", .15), \
                patch.object(appserver, "AppServerProcess", side_effect=capture), patch.dict(os.environ, FAKE_SCENARIO="missing-profile"), \
                patch.object(cx, "profile_support", return_value=True), patch.object(cx, "codex_executable", return_value=sys.executable):
            with self.assertRaisesRegex(PairError, "sandbox unverified") as error:
                call("create", name, cwd=HOME.name, model=self.spec.model, backend="codex",
                     permission_mode="workspace", backend_options={"runtime": "appserver"}, persistent=True)
        sid = re.search(r"unverified for thread ([0-9a-f-]+)", str(error.exception))[1]
        self.assertNotIn(name, registry.load().pairs)
        self.assertIsNone(self.reg.get_or_none(name))
        self.assertEqual(len(started), 1)
        self.assertIsNotNone(started[0].poll())
        self.assertTrue(appserver.evidence.pending_path(sid).exists())

    def test_recovery_rechecks_clean_and_breached_evidence(self):
        sid = self.spec.session_id
        receipt = appserver.evidence.pending_path(sid)
        with patch.object(cx, "_windows_sandbox", return_value=True), patch.object(appserver.evidence, "WAIT_SECONDS", .15):
            for breach in (False, True):
                self.wait(task_id(self.send("missing-profile")), "failed")
                rt = self.rt
                self.append_profile(sid, breach=breach)
                if breach:
                    with self.assertRaisesRegex(CLIError, "sandbox breach"):
                        call("stop", self.name, recover_appserver=sid)
                    marker = appserver._block_path(rt.config)
                    self.assertTrue(marker.exists())
                    marker.unlink()
                else:
                    self.assertIn("verified", call("stop", self.name, recover_appserver=sid))
                self.assertFalse(receipt.exists())
                self.assertFalse(rt.is_alive())
                self.assertNotIn("[recovery]", rt.log_path.read_text(encoding="utf-8"))

    def test_recovery_refuses_incomplete_rollout(self):
        sid = self.spec.session_id
        with patch.object(cx, "_windows_sandbox", return_value=True), patch.object(appserver.evidence, "WAIT_SECONDS", .15):
            self.wait(task_id(self.send("seed")))
            self.wait(task_id(self.send("missing-profile")), "failed")
            rollout = cx.rollout_path_for(sid)
            saved = rollout.read_bytes()
            receipt = appserver.evidence.pending_path(sid)
            for unavailable in (None, rollout.with_suffix(".jsonl.zst")):
                with patch.object(cx, "rollout_path_for", return_value=unavailable):
                    with self.assertRaisesRegex(CLIError, "Receipt retained"):
                        call("stop", self.name, recover_appserver=sid)
                self.assertTrue(receipt.exists())
            for invalid in (b"", saved + b'{"type":"turn_context"'):
                rollout.write_bytes(invalid)
                with self.assertRaisesRegex(CLIError, "Receipt retained"):
                    call("stop", self.name, recover_appserver=sid)
                self.assertTrue(receipt.exists())
            rollout.write_bytes(saved)
            self.append_profile(sid, breach=True)
            with rollout.open("ab") as stream:
                stream.write(b'{"type":')
            marker = appserver._block_path(appserver.build_config(self.spec, new=False))
            with self.assertRaisesRegex(CLIError, "sandbox breach"):
                call("stop", self.name, recover_appserver=sid)
            self.assertTrue(marker.exists())
            marker.unlink()

    def test_breach_persists_if_request_cannot_be_written(self):
        with patch.object(cx, "_windows_sandbox", return_value=True), patch.object(
                appserver.codex_appserver_writer, "retire_breached", side_effect=PermissionError("busy")):
            marker = appserver._block_path(appserver.build_config(self.spec, new=False))
            failed = self.wait(task_id(self.send("breach")), "failed")
            self.assertIn("sandbox breach", failed.error)
            self.assertIn("Retirement", failed.error)
            self.assertTrue(marker.exists())
            self.assertTrue(appserver.evidence.pending_path(self.spec.session_id).exists())
            marker.unlink()

    def test_foreign_breach_retires_surviving_writer(self):
        with patch.object(cx, "_windows_sandbox", return_value=True), patch.object(appserver.evidence, "WAIT_SECONDS", .15):
            self.wait(task_id(self.send("missing-profile")), "failed")
            rt = self.rt
            marker = appserver._block_path(rt.config)
            self.assertTrue(rt.is_alive())
            with cx.rollout_path_for(self.spec.session_id).open("a") as stream:
                stream.write(json.dumps({"type": "turn_context", "payload": {"permission_profile": {
                    "network": "enabled", "file_system": {"entries": []}}}}) + "\n")
            probe = """import sys
from claude_squared import registry, codex_appserver
from claude_squared.errors import CLIError
try:
    codex_appserver.prepare_external_writer(registry.get_pair(sys.argv[1]))
except CLIError as exc:
    print(exc)
"""
            result = subprocess.run([sys.executable, "-c", probe, self.name], cwd=HOME.name,
                                    env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("sandbox breach", result.stdout)
            self.assertTrue(rt.rpc._exited.wait(4))
            self.assertIsNone(self.rt)
            self.assertTrue(marker.exists())
            marker.unlink()

    def test_delayed_identical_steers_by_client_id(self):
        tid = self.hold()
        for _ in range(2):
            self.assertEqual(task_id(self.send("repeat")), tid)
        result = self.wait(tid).result
        self.assertEqual(result.response, "after repeat")
        self.assertEqual(len(result.earlier_responses), 2)

    def test_correlated_confirmation_can_trail_turn_completion(self):
        tid = self.hold()
        self.assertEqual(task_id(self.send("late-confirmation")), tid)
        self.assertEqual(self.wait(tid).result.response, "confirmed")

    def test_stop_interrupts_rollout_wait(self):
        tid = self.hold()
        self.send("dropped")
        until = time.monotonic() + 2
        while self.rt._current_scope.result_snapshot is None and time.monotonic() < until:
            time.sleep(.02)
        call("stop", self.name)
        self.assertEqual(tasks.wait_for_task(tid, 1).status, "stopped")

    def test_rollout_changed_under_idle_owner(self):
        self.wait(task_id(self.send("first")))
        stale = self.rt
        with cx.rollout_path_for(self.spec.session_id).open("a") as stream:
            stream.write("{}\n")
        self.wait(task_id(self.send("again")))
        self.assertIsNot(self.rt, stale)
        self.assertFalse(stale.is_alive())

    def test_terminal_marker_cancels_but_cannot_hit_successor(self):
        tid = self.hold()
        server._write_stop_marker(self.name)
        self.wait(tid, "stopped")
        self.wait(task_id(self.send("next")))

    def test_acked_cancel_after_timeout_still_kills_runtime(self):
        tid = self.hold(hard_timeout_seconds=2)
        rt = self.rt
        self.wait(tid, "failed")
        self.assertIsNotNone(rt.proc.returncode)
        self.assertIsNone(self.rt)

    def test_eviction_and_self_update(self):
        self.wait(task_id(self.send("one")))
        rt = self.rt
        call("persist", self.name, True)
        rt.last_activity -= timedelta(days=2)
        self.reg._evict_idle()
        self.assertIs(self.rt, rt)
        call("persist", self.name, False)
        self.reg._evict_idle()
        self.assertIsNone(self.rt)
        self.wait(task_id(self.send("two")))
        rt = self.rt
        self.assertTrue(self_update._close_idle_runtimes())
        self.assertFalse(rt.is_alive())
        self.assertIsNone(self.rt)

    def test_compact_fork_rewind_clear(self):
        self.wait(task_id(self.send("first")))
        rt = self.rt
        compact = json.loads(call("compact", self.name, verbose=True))
        self.assertIn("app-server", compact["trigger"])
        child = json.loads(call("fork", self.name, verbose=True))
        self.assertNotEqual(child["session_id"], self.spec.session_id)
        handle = call("send_async", child["name"], "first child turn")
        self.assertEqual(self.wait(task_id(handle)).result.session_id, child["session_id"])
        self.assertIs(self.rt, rt)
        self.assertTrue(rt.is_alive())
        self.wait(task_id(self.send("second")))
        points = json.loads(call("rewind_points", self.name, verbose=True))
        self.assertEqual([p["preview"] for p in points], ["first", "second"])
        with patch.object(cx, "truncate_rollout_before_line", side_effect=AssertionError("exec rewind")):
            call("rewind", self.name, 2, archive=False)
        self.assertEqual(len(json.loads(call("rewind_points", self.name, verbose=True))), 1)
        self.assertFalse(rt.is_alive())
        call("clear", self.name)
        self.assertNotEqual(self.rt.spec.session_id, self.spec.session_id)

    def test_unconfirmed_compaction_fails(self):
        with patch.dict(os.environ, FAKE_SCENARIO="no-compact"):
            self.wait(task_id(self.send("seed")))
        with self.assertRaisesRegex(PairError, "did not confirm"):
            call("compact", self.name)

    def test_defaults_pins_and_exec_wording(self):
        call("update", self.name, backend_options={})
        self.assertEqual(type(server._adapter_for(registry.get_pair(self.name))), cx.CodexAdapter)
        call("settings_set", codex_runtime="appserver")
        self.assertIn("codex_runtime", call("settings_get"))
        tid = self.hold()
        call("settings_set", codex_runtime="exec")
        self.assertEqual(task_id(self.send("change")), tid)
        self.wait(tid)
        call("update", self.name, backend_options={"runtime": "exec"})
        call("settings_set", codex_runtime="appserver")
        with patch.object(cx.CodexAdapter, "send", side_effect=CLIError("synthetic exec")):
            handle = self.send("exec", steer=True)
            self.assertIn("Codex pairs cannot be steered yet", handle)
            self.wait(task_id(handle), "failed")
        with self.assertRaises(PairError):
            call("settings_set", codex_runtime="other")
        with self.assertRaises(PairError):
            call("update", self.name, backend_options={"runtime": "other"})
