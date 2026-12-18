"""Offline read-only pane snapshots from isolated on-disk pair fixtures."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
import re
from pathlib import Path
import subprocess
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = ROOT / ".test-homes"
SCRATCH.mkdir(exist_ok=True)
# Owner PIDs for planted idle activity files: above every OS's PID limit
# (Linux pid_max <= 4194304, macOS < 100000), so they are never live. Low
# numbers like 1000 can be real processes on a macOS runner (CI, 2026-11-11).
DEAD_PID_BASE = 2_000_000_000
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="pane-tests-", ignore_cleanup_errors=True)
os.environ["CLAUDE_HOME"] = str(Path(HOME.name) / "claude")
os.environ["CODEX_HOME"] = str(Path(HOME.name) / "codex")
sys.path.insert(0, str(ROOT / "src"))
from claude_squared import _wait_script as W

spec = importlib.util.spec_from_file_location("pane_reader", ROOT / "mods/pairs-pane/read_pairs.py")
P = importlib.util.module_from_spec(spec)
spec.loader.exec_module(P)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="pane-case-", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.pairs = self.home / "pairs"
        W.install_wait_script(self.pairs / "wait.py")
        self.now = datetime.now(timezone.utc)
        self.started = (self.now - timedelta(seconds=120)).isoformat()
        self.write("registry.json", {"pairs": {
            "scout": {"backend": "codex", "model": "luna"}}})

    def write(self, relative, data):
        path = self.pairs / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def activity(self, **changes):
        data = {"version": 1, "pair": "scout", "owner_pid": os.getpid(), "state": "live",
                "backend": "codex", "window_started_at": self.started,
                "updated_at": self.now.isoformat(), "published_seq": 1,
                "turn": {"task_id": "task", "kind": "send", "started_at": self.started},
                "context": {"used": 50000, "window": 200000, "at": self.now.isoformat()}}
        data.update(changes)
        return self.write(f"activity/scout/{os.getpid()}.json", data)

    def watch(self, name="one", **changes):
        data = {"version": 1, "pair": "scout", "session_id": "manager", "cwd": "/project",
                "hook_pid": os.getpid(), "started_at": self.now.isoformat()}
        data.update(changes)
        return self.write(f"watches/{name}.json", data)

    def test_open_turn_context_log_and_read_only(self):
        self.activity()
        self.watch()
        log = self.pairs / "logs/scout/main.log"
        log.parent.mkdir(parents=True)
        log.write_text("old\n" * 10000 + "\x1b[31m[T-9] Running tests ✓\x1b[0m\n", encoding="utf-8")
        before = {str(p): p.read_bytes() for p in self.pairs.rglob("*") if p.is_file()}
        data = P.snapshot(self.home, expanded=["scout"])
        self.assertEqual(len(data["rows"]), 1)
        row = data["rows"][0]
        self.assertEqual((row["name"], row["backend"], row["model"], row["status"]), ("scout", "codex", "luna", "busy"))
        self.assertGreaterEqual(row["elapsed_s"], 120)
        self.assertEqual(row["context"]["percent"], 25)
        self.assertEqual(row["detail"]["logs"][-1], "[T-9] Running tests ✓")
        self.assertEqual(row["watches"][0]["session_id"], "manager")
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.pairs.rglob("*") if p.is_file()})

    def test_queued_task_without_activity_is_visible(self):
        self.write("async/task.json", {"task_id": "task", "pair_name": "scout", "status": "running",
            "owner_pid": os.getpid(), "queued": True, "started_at": self.now.isoformat()})
        row = P.snapshot(self.home)["rows"][0]
        self.assertEqual(row["status"], "queued")  # v0.24: visible, but not busy before delivery
        self.assertEqual(row["watches"], [])

    def test_background_and_pending_wake_are_not_idle(self):
        self.activity(turn=None, background=[{"task_id": "bg", "kind": "Bash", "started_at": self.started}])
        self.assertEqual(P.snapshot(self.home)["rows"][0]["status"], "busy")
        self.activity(turn=None, wake_pending={"since": self.started,
            "until": (self.now + timedelta(seconds=60)).isoformat()})
        self.assertEqual(P.snapshot(self.home)["rows"][0]["status"], "busy")
        self.activity(turn=None, wake_pending={"since": self.started, "until": self.started})
        self.assertEqual(P.snapshot(self.home)["rows"][0]["status"], "unknown")

    def test_dead_and_reused_watcher_pids_are_hidden(self):
        self.watch("dead", hook_pid=999999999)
        self.watch("reused", started_at="2000-01-01T00:00:00+00:00")
        self.assertEqual(P.snapshot(self.home)["rows"][0]["watches"], [])
        self.assertEqual(len(list((self.pairs / "watches").glob("*.json"))), 2)
        self.watch("alive")
        self.watch("another-session", session_id="another-manager")
        row = P.snapshot(self.home)["rows"][0]
        self.assertEqual(len(row["watches"]), 2)
        self.assertEqual(row["status"], "idle")  # the watcher is still reporting/settling

    def test_orphaned_task_is_attention_not_a_live_turn(self):
        self.write("async/task.json", {"task_id": "task", "pair_name": "scout", "status": "running",
            "owner_pid": 999999999, "started_at": self.started})
        self.assertEqual(P.snapshot(self.home)["rows"][0]["status"], "orphaned")

    def test_invalid_records_and_registry_do_not_claim_idle(self):
        self.write("watches/invalid.json", {"version": 1, "pair": "../escape"})
        (self.pairs / "registry.json").write_text("broken", encoding="utf-8")
        self.activity()
        data = P.snapshot(self.home)
        self.assertIn("registry unavailable", data["error"])
        self.assertEqual(data["rows"][0]["status"], "busy")

    def test_standalone_without_package_and_missing_install(self):
        result = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "mods/pairs-pane/read_pairs.py"),
                                 "--home", str(self.home)], capture_output=True, encoding="utf-8",
                                stdin=subprocess.DEVNULL, timeout=30)
        # stdin=DEVNULL: the reader reads its request from stdin; an inherited,
        # still-open pipe (how the runner was launched) made it wait forever.
        self.assertEqual(result.returncode, 0, result.stderr)
        row = json.loads(result.stdout)["rows"][0]
        self.assertEqual((row["name"], row["status"]), ("scout", "idle"))
        self.assertIsNone(row["context"]["percent"])
        (self.pairs / "wait.py").unlink()
        self.assertIn("install wait.py", P.snapshot(self.home)["error"])

    def test_context_alert_matches_claude_and_codex_thresholds(self):
        cases = (
            ("claude", 1_000_000, 819_999, None, None, None, 820_000, False),
            ("claude", 1_000_000, 820_000, None, None, None, 820_000, True),
            ("claude", 1_000_000, 350_000, None, None, 350_000, 350_000, True),
            ("claude", 1_000_000, 770_000, None, 200_000, None, 770_000, True),
            ("claude", 1_000_000, 400_000, None, 2_000_000, 350_000, 350_000, True),
            ("codex", 200_000, 110_000, 150_000, None, None, 110_000, True),
            ("codex", 200_000, 139_999, None, None, 0, 140_000, False),
            ("codex", 200_000, 50_000, 150_000, None, 50_000, 50_000, True),
        )
        for backend, window, used, limit, headroom, override, expected, above in cases:
            with self.subTest(backend=backend, used=used, headroom=headroom, override=override):
                self.write("registry.json", {"pairs": {"scout": {"backend": backend,
                    "model": "test", "context_alert_at": override}}})
                self.write("defaults.json", {"context_alert_headroom": headroom})
                self.activity(context={"backend": backend, "used": used, "window": window,
                    "auto_compact_token_limit": limit, "at": self.now.isoformat()})
                fill = P.snapshot(self.home)["rows"][0]["context"]
                self.assertEqual(fill["alert_at"], expected)
                self.assertEqual(fill["above_alert"], above)
                self.assertEqual(fill["used"], used)
                self.assertEqual(fill["window"], window)

    def test_reported_window_and_codex_limit_supply_missing_context_fields(self):
        self.activity(context={"backend": "codex", "used": 110_000, "at": self.now.isoformat()})
        self.write("activity/scout/pair.json", {"reported_window": {
            "backend": "codex", "tokens": 200_000, "auto_compact_token_limit": 150_000}})
        fill = P.snapshot(self.home)["rows"][0]["context"]
        self.assertEqual(fill["window"], 200_000)
        self.assertEqual(fill["alert_at"], 110_000)
        self.assertTrue(fill["above_alert"])

    def test_idle_missing_context_and_invalid_fill_are_unknown_not_zero(self):
        row = P.snapshot(self.home)["rows"][0]
        self.assertEqual(row["status"], "idle")
        self.assertIsNone(row["context"]["used"])
        self.assertIsNone(row["context"]["percent"])
        self.assertFalse(row["context"]["above_alert"])
        for used in (None, True, -1, 300_000):
            self.activity(turn=None, context={"used": used, "window": 200_000, "at": self.now.isoformat()})
            fill = P.snapshot(self.home)["rows"][0]["context"]
            self.assertIsNone(fill["used"])
            self.assertEqual(fill["window"], 200_000)
            self.assertIsNone(fill["percent"])
            self.assertFalse(fill["above_alert"])
        self.activity(turn=None, context={"used": 0, "window": 200_000, "at": self.now.isoformat()})
        self.assertEqual(P.snapshot(self.home)["rows"][0]["context"]["percent"], 0)

    def test_large_history_is_skipped_before_opening_and_recent_files_are_capped(self):
        folder = self.pairs / "async"
        folder.mkdir()
        large = json.dumps({"pair_name": "scout", "status": "done", "result": {"response": "x" * (8 * 1024 * 1024)}})
        for i in range(10):
            path = folder / f"old-{i}.json"
            path.write_text(large, encoding="utf-8")
            os.utime(path, (1, 1))
        (folder / "recent-large.json").write_text(large, encoding="utf-8")
        original = Path.open
        opened = []
        def track(path, *args, **kwargs):
            opened.append(path)
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", track):
            data = P.snapshot(self.home)
        self.assertFalse(any(path.parent == folder for path in opened))
        self.assertLess(data["io"]["bytes"], 10000)
        self.assertIn("budget", data["notice"])
        self.assertEqual(data["rows"][0]["status"], "unknown")
        self.assertTrue(data["rows"][0]["details_skipped"])

    def test_task_count_budget_and_warm_summary_cache(self):
        for i in range(P.TASK_BUDGET + 20):
            self.write(f"async/task-{i}.json", {"task_id": f"task-{i}", "pair_name": "scout",
                "status": "running", "owner_pid": os.getpid(), "started_at": self.now.isoformat()})
        cold = P.snapshot(self.home)
        self.assertLessEqual(cold["io"]["bytes"], P.BYTE_BUDGET)
        self.assertLessEqual(cold["io"]["files"], P.FILE_BUDGET)
        self.assertLessEqual(len(cold["cache"]["tasks"]), P.TASK_BUDGET)
        self.assertTrue(all(isinstance(item["mtime"], str) for item in cold["cache"]["tasks"].values()))
        original = Path.open
        opened = []
        def track(path, *args, **kwargs):
            opened.append(path.name)
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", track):
            warm = P.snapshot(self.home, cache=cold["cache"])
        # Cached summaries are not re-read; v0.24 reads the current turn's
        # message on every refresh by design (no prompt bodies in the cache).
        turn = warm["rows"][0]["turn"]["task_id"] + ".json"
        self.assertFalse((set(opened) & set(cold["cache"]["tasks"])) - {turn})
        self.assertIn("budget", warm["notice"])

    def test_filter_precedes_activity_reads_and_detail_requires_expansion(self):
        self.activity()
        self.watch()
        self.write("registry.json", {"pairs": {"scout": {}, "hidden": {}}})
        self.write(f"activity/hidden/{os.getpid()}.json", {"version": 1})
        original = P.Reads.json
        read_paths = []
        def track(reader, path, *args, **kwargs):
            read_paths.append(Path(path))
            return original(reader, path, *args, **kwargs)
        with patch.object(P.Reads, "json", track), patch.object(P, "log_window", return_value=None) as detail:
            collapsed = P.snapshot(self.home, session="manager", show_all=False)
            detail.assert_not_called()
            self.assertEqual([r["name"] for r in collapsed["rows"]], ["scout"])
            self.assertIsNone(collapsed["rows"][0]["detail"])
            self.assertFalse(any("hidden" in path.parts for path in read_paths))
            P.snapshot(self.home, session="manager", show_all=False, expanded=["hidden", "scout"])
            detail.assert_called_once()  # 0.4.0: one bounded log read per expanded row
            self.assertEqual(detail.call_args[0][0], self.pairs / "logs/scout/main.log")

    def test_activity_reference_keeps_an_old_running_task_eligible(self):
        self.activity()
        path = self.write("async/task.json", {"task_id": "task", "pair_name": "scout",
            "status": "running", "owner_pid": os.getpid(), "started_at": self.now.isoformat()})
        os.utime(path, (1, 1))
        data = P.snapshot(self.home)
        self.assertEqual(data["cache"]["tasks"]["task.json"]["summary"]["status"], "running")
        self.assertEqual(data["rows"][0]["status"], "busy")

    def test_completed_receipt_hides_watch_even_while_pid_is_alive(self):
        path = self.watch()
        record = json.loads(path.read_text(encoding="utf-8"))
        path.with_suffix(".done").write_text(json.dumps({"state": "done", "hook_pid": record["hook_pid"],
            "started_at": record["started_at"]}), encoding="utf-8")
        self.assertEqual(P.snapshot(self.home, session="manager", show_all=False)["rows"], [])

    def test_recent_completion_and_last_claude_result_context(self):
        self.write("registry.json", {"pairs": {"scout": {"backend": "claude", "model": "claude-opus-5-5"}}})
        finished = (self.now - timedelta(minutes=90)).isoformat()
        path = self.write("async/result.json", {"task_id": "result", "pair_name": "scout", "status": "done",
            "finished_at": finished, "result": {"context": {"tokens_used": 123000, "tokens_max": 1000000},
                                                "response": "not retained"}})
        os.utime(path, (self.now.timestamp() - 5400,) * 2)
        data = P.snapshot(self.home)
        row = data["rows"][0]
        self.assertEqual(row["finished_at"], finished)
        self.assertAlmostEqual(row["finished_ago_s"], 5400, delta=5)
        self.assertEqual(row["context"]["used"], 123000)
        self.assertNotIn("not retained", json.dumps(data["cache"]))
        self.assertEqual(P.snapshot(self.home, cache=data["cache"])["rows"][0]["context"], row["context"])
        self.activity(backend="claude", turn=None, context=None, compactions=[{"at": self.now.isoformat()}])
        self.assertIsNone(P.snapshot(self.home)["rows"][0]["context"]["used"])

    def test_a_send_sent_now_is_not_the_latest_reply_or_the_rows_finish(self):
        # pair_queue(send_now=True) closes the queued send's task as done with
        # no result while the task it joined runs on: the card keeps the
        # previous reply, and the row's finish isn't the send's.
        self.activity()
        older = self.ago(100, naive=True)
        self.task("older", "Earlier work", status="done", finished_at=older, result={"response": "The earlier reply."})
        self.task("task", "Run the tests")
        self.task("sentnow", "Also the docs", status="done", finished_at=self.ago(10, naive=True),
                  sent_now_into="task", sent_now_at=self.ago(10, naive=True))
        row = P.snapshot(self.home, expanded=["scout"])["rows"][0]
        self.assertEqual(row["status"], "busy")
        self.assertEqual(row["detail"]["reply"], "The earlier reply.")
        self.assertIsNone(row["detail"]["note"])
        self.assertEqual(_parse(row["finished_at"]), _parse(older))

    def test_idle_owner_context_and_failed_status_come_from_activity(self):
        self.activity(turn=None, window_turns=[{"started_at": self.started, "ended_at": self.now.isoformat(),
                                               "status": "failed"}])
        row = P.snapshot(self.home)["rows"][0]
        self.assertEqual(row["outcome"], "failed")
        self.assertEqual(row["context"]["used"], 50000)
        self.assertAlmostEqual(row["finished_ago_s"], 0, delta=5)

    def test_idle_claude_keeps_last_known_owner_context(self):
        self.write("registry.json", {"pairs": {"scout": {"backend": "claude"}}})
        self.activity(backend="claude", turn=None,
                      context={"used": None, "window": 1000000, "at": self.now.isoformat()})
        self.write("activity/scout/999999999.json", {"version": 1, "state": "closed", "backend": "claude",
            "context": {"used": 75000, "window": 200000, "window_source": "inferred", "at": self.started}})
        self.write("activity/scout/pair.json", {"reported_window": {"tokens": 1000000, "backend": "claude"}})
        fill = P.snapshot(self.home)["rows"][0]["context"]
        self.assertEqual((fill["used"], fill["window"], fill["percent"]), (75000, 1000000, 7.5))

    def test_detail_skips_turn_bookkeeping(self):
        self.activity()
        log = self.pairs / "logs/scout/main.log"
        log.parent.mkdir(parents=True)
        woke = ("[19:45:00] === SELF-WOKEN TURN (task abcd1234) — the pair resumed on its own after "
                "background work completed; no pair_send behind this turn ===")
        log.write_text("[19:44:21] [T-9] Tests passed\n"
                       "[19:44:22] === TURN COMPLETED (in 36,632,455 / cached 36,319,616) ===\n"
                       + woke + "\n", encoding="utf-8")
        # 0.4.0: markers leave the tool activity; the self-woken one is a
        # conversation divider instead (v0.24 kept it in the log lines).
        detail = P.snapshot(self.home, expanded=["scout"])["rows"][0]["detail"]
        self.assertEqual(detail["logs"], ["[19:44:21] [T-9] Tests passed"])
        self.assertEqual([(item["kind"], item.get("start"), item.get("task")) for item in detail["conversation"]],
                         [("turn", "self_woken", "abcd1234")])

    def test_row_aging_into_idle_group_stops_detail_reads(self):
        self.activity(turn=None, window_turns=[{"started_at": self.started,
            "ended_at": (self.now - timedelta(hours=3)).isoformat(), "status": "done"}])
        with patch.object(P, "log_window") as detail:
            self.assertIsNone(P.snapshot(self.home, expanded=["scout"])["rows"][0]["detail"])
            detail.assert_not_called()

    def test_owner_pid_alone_does_not_guess_manager_session(self):
        self.activity()
        self.write("async/task.json", {"task_id": "task", "pair_name": "scout", "status": "running",
            "owner_pid": os.getpid(), "started_at": self.now.isoformat()})
        self.assertEqual(P.snapshot(self.home, session="manager", show_all=False)["rows"], [])
        self.assertEqual(P.snapshot(self.home)["rows"][0]["status"], "busy")

    def test_floating_model_uses_latest_matching_report_without_extra_reads(self):
        self.write("registry.json", {"pairs": {"scout": {"backend": "codex", "model": "sol"}}})
        self.assertEqual(P.snapshot(self.home)["rows"][0]["model"], "sol")
        self.write("activity/scout/pair.json", {"reported_window": {"tokens": 200000,
            "model_key": "sol|default", "model": "gpt-6-sol", "at": self.started}})
        self.assertEqual(P.snapshot(self.home)["rows"][0]["model"], "gpt-6-sol")
        self.write("async/result.json", {"task_id": "result", "pair_name": "scout", "status": "done",
            "finished_at": self.now.isoformat(), "result": {"model_used": "gpt-6.1-sol"}})
        data = P.snapshot(self.home)
        self.assertEqual(data["rows"][0]["model"], "gpt-6.1-sol")
        self.assertEqual(P.snapshot(self.home, cache=data["cache"])["rows"][0]["model"], "gpt-6.1-sol")
        self.write("registry.json", {"pairs": {"scout": {"backend": "codex", "model": "astra"}}})
        self.assertEqual(P.snapshot(self.home)["rows"][0]["model"], "astra")
        self.write("registry.json", {"pairs": {"scout": {"backend": "codex", "model": "gpt-6-sol"}}})
        self.assertEqual(P.snapshot(self.home)["rows"][0]["model"], "gpt-6-sol")

    def test_claude_alias_uses_resolved_model_metadata(self):
        self.write("registry.json", {"pairs": {"scout": {"backend": "claude", "model": "fable"}}})
        self.write("activity/scout/pair.json", {"reported_window": {"tokens": 1000000,
            "model_key": "fable|default", "model": "claude-fable-5-1", "at": self.now.isoformat()}})
        self.assertEqual(P.snapshot(self.home)["rows"][0]["model"], "claude-fable-5-1")

    def test_expanded_detail_keeps_reply_and_log_lines_whole_without_caching_bodies(self):
        reply = "A complete reply " * 100 + "\nlast line"
        self.activity(window_turns=[{"task_id": "previous", "started_at": self.started,
                                    "ended_at": self.started, "status": "done"}])
        previous = self.write("async/previous.json", {"task_id": "previous", "pair_name": "scout", "status": "done",
            "finished_at": self.started, "result": {"response": reply}})
        os.utime(previous, (1, 1))  # activity reference makes an older reply eligible
        self.write("async/task.json", {"task_id": "task", "pair_name": "scout", "status": "running",
            "owner_pid": os.getpid(), "started_at": self.now.isoformat(), "message": "Investigate the failure\nMore instructions"})
        log = self.pairs / "logs/scout/main.log"
        log.parent.mkdir(parents=True)
        long_line = "[21:30:00] " + "whole word " * 60
        log.write_text("\n".join([f"[21:29:00] line {i}" for i in range(20)] + [long_line]), encoding="utf-8")
        snapshot = P.snapshot(self.home, expanded=["scout"])
        detail = snapshot["rows"][0]["detail"]
        self.assertEqual(detail["reply"], reply)
        self.assertNotIn("working_on", detail)
        self.assertFalse(detail["reply_interim"])
        self.assertEqual(snapshot["rows"][0]["turn"]["message"], "Investigate the failure\nMore instructions")
        self.assertEqual(len(detail["logs"]), 21)
        self.assertEqual(detail["logs"][-1], long_line.strip())
        self.assertNotIn(reply, json.dumps(snapshot["cache"]))
        self.assertEqual(P.snapshot(self.home, expanded=["scout"], cache=snapshot["cache"])["rows"][0]["detail"], detail)
        self.assertIsNone(P.snapshot(self.home, cache=snapshot["cache"])["rows"][0]["detail"])

    def test_finished_status_and_notice_ignore_unrelated_old_history(self):
        self.activity(turn=None, window_turns=[{"started_at": self.started, "ended_at": self.now.isoformat(), "status": "done"}])
        old = self.write("async/old.json", {"status": "done", "pair_name": "other"})
        os.utime(old, (1, 1))
        data = P.snapshot(self.home)
        self.assertEqual(data["rows"][0]["status"], "idle")
        self.assertIsNone(data["notice"])
        self.activity()
        self.write("async/task.json", {"message": "x" * P.TASK_LIMIT})
        data = P.snapshot(self.home)
        self.assertEqual(data["rows"][0]["status"], "busy")
        self.assertTrue(data["rows"][0]["partial"])
        self.assertIn("budget", data["notice"])

    def transcript(self, records, trailing=""):
        self.write("registry.json", {"pairs": {"scout": {"backend": "claude", "cwd": "/fixture", "session_id": "thread"}}})
        path = self.home / "projects/-fixture/thread.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(record) + "\n" for record in records) + trailing, encoding="utf-8")
        return path

    def said(self, role, text, **extra):
        return dict({"type": role, "message": {"role": role, "content": [{"type": "text", "text": text}]},
                     "timestamp": self.now.isoformat()}, **extra)

    def tool_stretch(self, count):
        records = []
        for i in range(count):
            records.append({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": f"toolu_{i}", "name": "Bash", "input": {"command": "x" * 400}}]}})
            records.append({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": f"toolu_{i}", "content": "y" * 400}]}})
        return records

    def test_transcript_opens_at_the_end_and_pages_back_without_gaps(self):
        records = []
        for i in range(100):
            records.append(self.said("assistant", f"message {i} " + "words " * 200))
            if i == 50:
                records += self.tool_stretch(200)  # ~200 KiB with no message: skipped, not counted
        path = self.transcript(records)
        data = path.read_bytes()
        with patch.object(P, "transcript_page", side_effect=AssertionError("implicit transcript read")):
            P.snapshot(self.home)
        page = P.transcript_page(self.home, "scout")
        self.assertEqual((page["end"], page["size"], page["newer"]), (len(data), len(data), False))
        self.assertEqual([line["text"].split()[1] for line in page["lines"]], [str(i) for i in range(90, 100)])
        seen, end = [], None
        while True:
            page = P.transcript_page(self.home, "scout", end)
            self.assertTrue(page["start"] == 0 or data[page["start"] - 1:page["start"]] == b"\n")
            self.assertEqual(data[page["end"] - 1:page["end"]], b"\n")
            self.assertLessEqual(len(page["lines"]), P.TRANSCRIPT_MESSAGES)
            seen = page["lines"] + seen
            if page["older"] is None:
                break
            self.assertEqual(page["older"], page["start"])
            end = page["older"]
        self.assertEqual(page["start"], 0)
        self.assertEqual([line["text"] for line in seen], [r["message"]["content"][0]["text"] for r in records
                                                           if r["message"]["content"][0]["type"] == "text"])
        self.assertTrue(all(line["role"] == "assistant" for line in seen))
        self.assertEqual(path.read_bytes(), data)

    def test_transcript_excludes_a_trailing_partial_line(self):
        partial = json.dumps(self.said("assistant", "still being written"))[:40]
        path = self.transcript([self.said("user", "Do the thing"), self.said("assistant", "Done")], partial)
        page = P.transcript_page(self.home, "scout")
        self.assertEqual([line["text"] for line in page["lines"]], ["Do the thing", "Done"])
        self.assertEqual((page["end"], page["size"]), (path.stat().st_size - len(partial), path.stat().st_size))
        self.assertTrue(page["newer"])
        self.assertIsNone(page["older"])

    def test_transcript_previews_an_oversized_record_and_skips_a_huge_tool_result(self):
        big = "B" * (200 * 1024)
        # Claude writes "timestamp" after "message": the preview finds it in the tail.
        oversized = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": big}]},
                     "timestamp": "2026-12-04T10:00:00Z"}
        huge_result = {"type": "user", "message": {"role": "user", "content": [
            {"tool_use_id": "toolu_1", "type": "tool_result", "content": [{"type": "text", "text": "R" * 300 * 1024}]}]}}
        self.transcript([self.said("user", "before"), oversized, huge_result, self.said("assistant", "after")])
        page = P.transcript_page(self.home, "scout")
        self.assertEqual([line["role"] for line in page["lines"]], ["user", "assistant", "assistant"])
        first, preview, last = page["lines"]
        self.assertEqual((first["text"], last["text"]), ("before", "after"))
        self.assertTrue(preview["text"].startswith("B" * 1000))
        self.assertIn("more characters", preview["text"])
        self.assertEqual(preview["note"], "Preview of a 200 KiB record")
        self.assertEqual(preview["at"], "2026-12-04T10:00:00Z")
        self.assertNotIn("note", first)
        self.assertIsNone(page["older"])

    def test_transcript_labels_injected_user_rows_as_notifications(self):
        self.transcript([
            self.said("user", "<task-notification>\n<task-id>b1</task-id></task-notification>"),
            self.said("user", "<system-reminder>Use the tools.</system-reminder>"),
            self.said("user", "Another Claude session sent a message: status?"),
            self.said("user", "Plain words, but injected", isMeta=True),
            {"type": "user", "message": {"role": "user", "content": "Build the parser"}, "timestamp": "t"},
            self.said("assistant", "<thinking-out-loud> is still the pair"),
        ])
        roles = [line["role"] for line in P.transcript_page(self.home, "scout")["lines"]]
        self.assertEqual(roles, ["notification"] * 4 + ["user", "assistant"])

    def peer_block(self, name, body):
        return (f'<cross-session-message from="uds:\\\\.\\pipe\\LOCAL\\cc-msg-0ab1da857c99779c" from-name="{name}" '
                f'from-mode="prompting">\n{body}\n</cross-session-message>')

    def test_transcript_labels_another_sessions_message_busy_and_idle(self):
        # Shapes as the CLI wrote them in the 2026-12-06 probe (2.1.332/2.1.335).
        busy = self.peer_block("builder", "Mid-turn: rerun the suite.")
        origin = {"kind": "peer", "name": "builder", "fromMode": "prompting", "verifiedLocal": True}
        idle = self.peer_block("reviewer", "Idle: reply WOKE.")
        self.transcript([
            self.said("user", "Build the parser"),
            {"type": "attachment", "attachment": {"type": "queued_command", "prompt": busy, "commandMode": "prompt",
                                                  "origin": dict(origin, body="Mid-turn: rerun the suite."),
                                                  "timestamp": "2026-12-06T11:37:27.279Z", "isMeta": True},
             "timestamp": "2026-12-06T11:37:27.279Z"},
            # A task notification queued mid-turn stays hidden, as before.
            {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "task-notification",
                                                  "prompt": "<task-notification>\n<task-id>b1</task-id>\n</task-notification>"},
             "timestamp": "t"},
            {"type": "user", "isMeta": True, "origin": dict(origin, name="reviewer", body="Idle: reply WOKE."),
             "message": {"role": "user", "content": "Another Claude session sent a message:\n" + idle
                         + "\n\nThis came from another Claude session, not typed by your user."},
             "timestamp": "2026-12-06T12:17:21.431Z"},
            self.said("user", "<task-notification>\n<task-id>b2</task-id></task-notification>"),
            self.said("assistant", "WOKE"),
        ])
        lines = P.transcript_page(self.home, "scout")["lines"]
        self.assertEqual([(line["role"], line.get("label")) for line in lines], [
            ("user", None),
            ("notification", "message from another session (builder)"),
            ("notification", "message from another session (reviewer)"),
            ("notification", None),
            ("assistant", None)])
        self.assertEqual(lines[1]["text"], busy)
        self.assertEqual(lines[1]["at"], "2026-12-06T11:37:27.279Z")
        self.assertTrue(lines[2]["text"].startswith("Another Claude session sent a message:\n<cross-session-message"))

    def test_transcript_shows_a_mid_turn_peer_message_once_and_keeps_request_blobs(self):
        # 2026-12-06 probe: the attachment comes first; the next api-request-blob
        # row (role user, no timestamp) repeats it inside a system reminder.
        body = "Mid-turn: rerun the suite."
        block = self.peer_block("builder", body)
        attachment = {"type": "attachment", "timestamp": "2026-12-06T12:10:29.272Z",
                      "attachment": {"type": "queued_command", "prompt": block, "commandMode": "prompt", "isMeta": True}}

        def blob(text):
            return {"type": "api-request-blob", "hash": "h", "message": {"role": "user", "content": [
                {"tool_use_id": "toolu_1", "type": "tool_result", "content": "A"}, {"type": "text", "text": text}]}}
        reminder = ('<system-reminder id="374e226e8dbb6827">\nAnother Claude session sent a message while you were working:\n'
                    + block + '\n\nThis came from another Claude session.\n</system-reminder id="374e226e8dbb6827">')
        self.transcript([
            blob("<system-reminder>\nCodebase and user instructions are shown below.\n</system-reminder>"),
            self.said("user", "Build the parser"),
            attachment,
            blob(reminder),
            # Same sender, another message: not a copy.
            blob(reminder.replace(body, "A second note.")),
            self.said("assistant", "Done"),
        ])
        lines = P.transcript_page(self.home, "scout")["lines"]
        self.assertEqual([(line["role"], line.get("label")) for line in lines], [
            ("notification", None),
            ("user", None),
            ("notification", "message from another session (builder)"),
            ("notification", "message from another session (builder)"),
            ("assistant", None)])
        self.assertTrue(lines[0]["text"].startswith("<system-reminder>\nCodebase"))
        self.assertEqual(lines[2]["text"], block)  # the earlier copy, the attachment, is kept
        self.assertIn("A second note.", lines[3]["text"])
        self.assertTrue(all(not key.startswith("_") for line in lines for key in line))
        # The blob alone (attachment read on another page or absent) is still labelled.
        self.transcript([self.said("user", "Build the parser"), blob(reminder)])
        lines = P.transcript_page(self.home, "scout")["lines"]
        self.assertEqual(lines[1].get("label"), "message from another session (builder)")

    def peer_rows(self, body):
        block = self.peer_block("builder", body)
        attachment = {"type": "attachment", "timestamp": "t",
                      "attachment": {"type": "queued_command", "prompt": block, "commandMode": "prompt"}}
        # The closing tag repeats the id, as in the 2026-12-06 probe.
        reminder = ('<system-reminder id="r1">\nAnother Claude session sent a message while you were working:\n'
                    + block + '\n\nThis came from another Claude session.\n</system-reminder id="r1">')
        return block, attachment, reminder

    def blob(self, *texts):
        return {"type": "api-request-blob", "hash": "h", "message": {"role": "user", "content": [
            {"tool_use_id": "toolu_1", "type": "tool_result", "content": "A"}]
            + [{"type": "text", "text": text} for text in texts]}}

    def test_transcript_pairs_each_peer_attachment_with_one_blob_copy_only(self):
        block, attachment, reminder = self.peer_rows("status?")
        idle = {"type": "user", "isMeta": True, "timestamp": "t", "message": {"role": "user", "content":
                "Another Claude session sent a message:\n" + block}}
        self.transcript([
            # Sent twice: each attachment takes its own blob copy.
            attachment, self.blob(reminder), attachment, self.blob(reminder), self.said("assistant", "two"),
            # Never paired: two blob rows, two attachments, or a user row.
            self.blob(reminder), self.blob(reminder),
            attachment, attachment,
            idle, attachment,
        ])
        page = P.transcript_page(self.home, "scout")
        self.assertIsNone(page["older"])
        texts = [line["text"] if line["role"] == "assistant" else
                 "attachment" if line["text"] == block else
                 "user row" if line["text"].startswith("Another Claude session sent a message:") else
                 "blob" if line["text"] == reminder else line["text"] for line in page["lines"]]
        self.assertEqual(texts, ["attachment", "attachment", "two", "blob", "blob",
                                 "attachment", "attachment", "user row", "attachment"])
        self.assertTrue(all(line.get("label") == "message from another session (builder)"
                            for line in page["lines"] if line["role"] == "notification"))

    def test_transcript_keeps_other_reminder_text_in_a_blob_that_carried_a_peer_message(self):
        block, attachment, reminder = self.peer_rows("status?")
        other = "<system-reminder>\nThe date has changed.\n</system-reminder>"
        self.transcript([attachment, self.blob(other, reminder), self.blob(reminder + "\n" + other), self.said("assistant", "ok")])
        lines = P.transcript_page(self.home, "scout")["lines"]
        # The first blob's copy pairs with the attachment and only it goes;
        # the second blob is not paired, so it stays whole and labelled.
        self.assertEqual([line["text"] for line in lines], [block, other, reminder + "\n" + other, "ok"])
        self.assertEqual([line.get("label") for line in lines], [
            "message from another session (builder)", None, "message from another session (builder)", None])

    def test_transcript_skips_a_request_blobs_copy_of_the_reply(self):
        # The CLI's next api-request-blob row repeats the reply just written
        # (role assistant, no timestamp); shown, it sat on top of the newest
        # page as an undated duplicate. Its user rows (reminders) stay.
        reply = "Checked: the suite passes."
        copy = {"type": "api-request-blob", "hash": "h", "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "t"}, {"type": "text", "text": reply},
            {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}]}}
        big = "B" * (100 * 1024)
        big_copy = {"type": "api-request-blob", "hash": "h2", "message": {"role": "assistant", "content": [
            {"type": "text", "text": big}]}}
        reminder = "<system-reminder>\nThe date has changed.\n</system-reminder>"
        self.transcript([self.said("user", "Run the suite"), self.said("assistant", reply), copy, self.blob(reminder),
                         self.said("assistant", big), big_copy])
        lines = P.transcript_page(self.home, "scout")["lines"]
        self.assertEqual([(line["role"], line["text"][:40]) for line in lines], [
            ("user", "Run the suite"), ("assistant", reply), ("notification", reminder[:40]), ("assistant", "B" * 40)])
        self.assertTrue(all(line["at"] for line in lines if line["role"] == "assistant"))

    def tool_calls(self, count, at="2026-12-13T10:05:00Z"):
        records = []
        for i in range(count):
            records.append({"type": "assistant", "timestamp": at, "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": f"toolu_{i}", "name": "Bash", "input": {"command": "x"}}]}})
            records.append({"type": "user", "timestamp": at, "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": f"toolu_{i}", "content": "y"}]}})
        return records

    def test_transcript_latest_page_says_how_fresh_the_pair_is(self):
        # A tool-only stretch adds no message; the Latest page still says the
        # pair works past its newest one: the calls since and the last record's time.
        said = dict(self.said("assistant", "Running the suite now."), timestamp="2026-12-13T10:00:00Z")
        blob = {"type": "api-request-blob", "hash": "h", "message": {"role": "user", "content": [
            {"tool_use_id": "toolu_6", "type": "tool_result", "content": "A"}, {"type": "text", "text": "Tool loaded."}]}}
        copy = {"type": "api-request-blob", "hash": "h2", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_6", "name": "Bash", "input": {}}]}}
        tail = self.tool_calls(7) + [blob, copy, {"type": "last-prompt", "lastPrompt": "x"},
                                     {"type": "api-request", "timestamp": "2026-12-13T10:06:30Z"}]
        def fresh():
            activity = P.transcript_page(self.home, "scout")["activity"]
            return {"at": activity["at"], "tools": activity["tools"]}

        self.transcript([self.said("user", "Run it"), said] + tail)
        page = P.transcript_page(self.home, "scout")
        self.assertEqual(fresh(), {"at": "2026-12-13T10:06:30Z", "tools": 7})
        # The request's "Tool loaded." row is the harness's, not the manager's, and does not stop the count.
        self.assertEqual([line["role"] for line in page["lines"]], ["user", "assistant", "notification"])
        # Nothing since the newest message: its own time, no calls.
        self.transcript([self.said("user", "Run it"), said])
        self.assertEqual(fresh(), {"at": "2026-12-13T10:00:00Z", "tools": 0})
        # Counted to the cap, and records past it are not parsed again; an older page carries none.
        self.transcript([said] + self.tool_calls(150))
        with patch.object(P, "_activity", wraps=P._activity) as parsed:
            page = P.transcript_page(self.home, "scout")
        self.assertEqual(page["activity"]["tools"], P.TRANSCRIPT_TOOLS)
        self.assertLessEqual(parsed.call_count, 2 * P.TRANSCRIPT_TOOLS)  # a call and its result each
        self.assertIsNone(P.transcript_page(self.home, "scout", page["end"])["activity"])

    def test_transcript_freshness_counts_an_oversized_call_in_the_clis_key_order(self):
        # The CLI writes message keys as model, id, type, role, content
        # (2026-12); keys between role and content must not hide the call.
        said = dict(self.said("assistant", "Writing it."), timestamp="2026-12-13T10:00:00Z")
        call = {"type": "tool_use", "id": "toolu_big", "name": "Write", "input": {"content": "z" * (100 * 1024)}}
        orders = [{"model": "m", "id": "msg_1", "type": "message", "role": "assistant", "content": [call]},
                  {"role": "assistant", "model": "m", "content": [call]},
                  {"role": "assistant", "content": [call]}]
        for message in orders:
            self.transcript([said, {"parentUuid": "p", "isSidechain": False, "message": message, "type": "assistant",
                                    "timestamp": "2026-12-13T10:09:00Z"}])
            activity = P.transcript_page(self.home, "scout")["activity"]
            self.assertEqual((activity["at"], activity["tools"]), ("2026-12-13T10:09:00Z", 1), list(message))
        # An oversized reply that is text is a message, not a call.
        self.transcript([said, {"message": {"model": "m", "role": "assistant", "content": [
            {"type": "text", "text": "t" * (100 * 1024)}]}, "type": "assistant", "timestamp": "2026-12-13T10:09:00Z"}])
        self.assertEqual(P.transcript_page(self.home, "scout")["activity"]["tools"], 0)

    def test_transcript_freshness_carries_the_pairs_status(self):
        # "working" is the pane's word only while the pair is busy: the
        # snapshot's own status for the pair rides with the activity.
        said = dict(self.said("assistant", "Running the suite now."), timestamp="2026-12-13T10:00:00Z")
        self.transcript([said] + self.tool_calls(3))
        self.assertEqual(P.transcript_page(self.home, "scout")["activity"]["status"], "idle")
        self.activity(backend="claude")
        self.assertEqual(P.transcript_page(self.home, "scout")["activity"]["status"], "busy")
        with patch.object(P, "current_turn", side_effect=OSError("unreadable")):
            activity = P.transcript_page(self.home, "scout")["activity"]
        self.assertEqual((activity["tools"], activity["status"]), (3, None))

    def test_transcript_follows_the_registry_after_a_clear_and_a_cwd_move(self):
        # pair_clear rotates session_id; pair_update cwd moves the JSONL to the
        # new project folder. Each read takes both from the registry afresh.
        self.transcript([self.said("assistant", "old session")])
        self.assertEqual(P.transcript_page(self.home, "scout")["lines"][0]["text"], "old session")
        self.write("registry.json", {"pairs": {"scout": {"backend": "claude", "cwd": "/fixture", "session_id": "cleared"}}})
        (self.home / "projects/-fixture/cleared.jsonl").write_text(json.dumps(self.said("assistant", "new session")) + "\n",
                                                                   encoding="utf-8")
        self.assertEqual(P.transcript_page(self.home, "scout")["lines"][0]["text"], "new session")
        moved = self.home / "projects/C--work-moved/cleared.jsonl"
        moved.parent.mkdir(parents=True)
        (self.home / "projects/-fixture/cleared.jsonl").replace(moved)
        self.write("registry.json", {"pairs": {"scout": {"backend": "claude", "cwd": "C:/work/moved", "session_id": "cleared"}}})
        self.assertEqual(P.transcript_page(self.home, "scout")["lines"][0]["text"], "new session")

    def test_transcript_strips_only_a_trailing_claude_squared_note(self):
        middle = "Read <claude-squared-note>this stays</claude-squared-note> and go on."
        self.transcript([
            self.said("user", "Build the parser.\n\n<claude-squared-note>Reply via the pair tools.</claude-squared-note>\n"),
            self.said("user", middle),
            self.said("user", middle + "\n\n<claude-squared-note>a\nb</claude-squared-note>"),
            self.said("user", "Plain words"),
            self.said("assistant", "Ends <claude-squared-note>x</claude-squared-note>"),
        ])
        lines = P.transcript_page(self.home, "scout")["lines"]
        self.assertEqual([line["text"] for line in lines],
                         ["Build the parser.", middle, middle, "Plain words",
                          "Ends <claude-squared-note>x</claude-squared-note>"])
        self.assertEqual([line["role"] for line in lines], ["user"] * 4 + ["assistant"])
        self.assertTrue(all("label" not in line for line in lines))

    def ago(self, seconds, naive=False):
        at = self.now - timedelta(seconds=seconds)
        return at.replace(tzinfo=None).isoformat() if naive else at.isoformat()  # task files store naive UTC

    def task(self, task_id, message, status="running", **extra):
        data = {"task_id": task_id, "pair_name": "scout", "status": status, "owner_pid": os.getpid(),
                "started_at": self.ago(0, naive=True), "message": message}
        data.update(extra)
        return self.write(f"async/{task_id}.json", data)

    def test_send_turn_keeps_its_whole_message_on_a_collapsed_row(self):
        self.activity()
        message = "Investigate the failure.\nThen fix it.\n" + "x" * 2500
        self.task("task", message)
        row = P.snapshot(self.home)["rows"][0]
        self.assertIsNone(row["detail"])
        turn = row["turn"]
        self.assertEqual((turn["task_id"], turn["kind"]), ("task", "send"))
        self.assertEqual(turn["message"], message[:2000] + "…")
        self.assertEqual((turn["steer_count"], turn["last_steer"]), (0, None))
        self.assertEqual((row["queued"], row["queued_count"]), ([], 0))

    def test_steered_turn_carries_its_latest_steer(self):
        self.activity(turn={"task_id": "task", "kind": "send", "started_at": self.started, "steer_count": 2,
                            "last_steer": {"message_id": "m2", "at": self.ago(10), "preview": "Use the other API"}})
        self.task("task", "Build the client")
        turn = P.snapshot(self.home)["rows"][0]["turn"]
        self.assertEqual(turn["message"], "Build the client")
        self.assertEqual(turn["steer_count"], 2)
        self.assertEqual(turn["last_steer"], {"at": self.ago(10), "preview": "Use the other API"})

    def test_self_woken_turn_names_the_finished_background_and_the_last_send(self):
        turn_start = self.ago(30)
        self.activity(turn={"task_id": "woke", "kind": "self_woken", "started_at": turn_start},
                      window_turns=[{"task_id": "send", "kind": "send", "started_at": self.ago(110),
                                     "ended_at": self.ago(90), "status": "done", "interim": True}],
                      background_finished=[
                          {"task_id": f"bg{i}", "kind": "Bash", "description": f"suite {i}", "status": "completed",
                           "started_at": self.ago(100), "ended_at": self.ago(ago)}
                          for i, ago in enumerate((70, 60, 50, 40, 20))])
        self.task("send", "Run every suite " + "y" * 700, status="done", started_at=self.ago(110, naive=True),
                  finished_at=self.ago(90, naive=True), result={"response": "Started them; back when they end."})
        # Live tasks start after this test process did, or their owner reads as a reused PID.
        self.task("woke", "<self-woken turn> the pair resumed on its own")
        self.task("later", "Not delivered yet", queued=True, started_at=self.ago(-5, naive=True))
        row = P.snapshot(self.home, expanded=["scout"])["rows"][0]
        turn = row["turn"]
        self.assertEqual((turn["task_id"], turn["kind"], row["status"]), ("woke", "self_woken", "busy"))
        self.assertNotIn("message", turn)
        # Ended at/before the turn start (+2 s), newest first, at most 3; bg4 ended after it began.
        self.assertEqual([item["description"] for item in turn["woke_after"]], ["suite 3", "suite 2", "suite 1"])
        self.assertEqual(set(turn["woke_after"][0]), {"kind", "description", "status", "ended_at"})
        self.assertEqual(turn["last_send"]["task_id"], "send")  # not the queued one, not the self-woken one
        self.assertEqual(turn["last_send"]["message"], ("Run every suite " + "y" * 700)[:600] + "…")
        self.assertTrue(row["detail"]["reply_interim"])
        self.assertEqual([item["task_id"] for item in row["queued"]], ["later"])

    def self_woken(self, **changes):
        return self.activity(turn={"task_id": "woke", "kind": "self_woken", "started_at": self.ago(30)}, **changes)

    def test_last_send_message_is_none_when_its_task_file_cannot_be_read(self):
        # v0.24: a finished send's file holds its reply and can pass the task
        # read limit. The send that opened the window still names last_send,
        # over an older readable send, with message None and no budget notice.
        self.self_woken(window_task_id="opener", window_started_at=self.ago(100))
        self.task("earlier", "An older send", status="done", started_at=self.ago(200, naive=True),
                  finished_at=self.ago(150, naive=True))
        opener = self.task("opener", "Run the suites", status="done", started_at=self.ago(100, naive=True),
                           result={"response": "x" * P.TASK_LIMIT})
        os.utime(opener, (self.now.timestamp() - P.RECENT_SECONDS - 60,) * 2)  # a long self-woken chain
        data = P.snapshot(self.home)
        row = data["rows"][0]
        self.assertEqual(row["status"], "busy")
        self.assertEqual(row["turn"]["last_send"], {"task_id": "opener", "message": None, "at": None})
        self.assertIsNone(data["notice"])
        self.assertFalse(data["budget_limited"])
        # Recently written, the discovery scan meets it first: its notice is
        # the scan's, and the row and last_send still render.
        os.utime(opener, None)
        row = P.snapshot(self.home)["rows"][0]
        self.assertEqual(row["turn"]["last_send"], {"task_id": "opener", "message": None, "at": None})
        # The window's opener is gone and no send is readable.
        opener.unlink()
        (self.pairs / "async/earlier.json").unlink()
        self.self_woken(window_task_id="gone")
        data = P.snapshot(self.home)
        self.assertEqual(data["rows"][0]["turn"]["last_send"], {"task_id": "gone", "message": None, "at": None})
        self.assertIsNone(data["notice"])

    def test_queued_task_without_an_id_reports_null_not_a_string(self):
        # v0.24 review: str(None) reached the pane as the task id "None".
        self.activity()
        self.write("async/noid.json", {"pair_name": "scout", "status": "running", "queued": True,
                                       "owner_pid": os.getpid(), "started_at": self.ago(0, naive=True),
                                       "message": "Waiting its turn"})
        row = P.snapshot(self.home)["rows"][0]
        self.assertEqual([(item["task_id"], item["preview"]) for item in row["queued"]], [(None, "")])

    def test_one_line_longer_than_the_log_tail_keeps_its_head_and_end(self):
        # v0.24 review: a line longer than the 8 KiB window was the cut first
        # line, so it was dropped and the activity list went blank.
        log = self.pairs / "logs/scout/main.log"
        log.parent.mkdir(parents=True)
        head = "[19:44:21] [steer 0f0e0d0c-0b0a-0908-0706-050403020100] "
        body = "".join(f"word{i} " for i in range(4000)).strip()
        log.write_text("[19:44:20] [T-1] earlier\n" + head + body + "\n", encoding="utf-8")
        entries = P.tail(log)
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0].startswith(head.rstrip()), entries[0][:120])
        self.assertTrue(entries[0].endswith(body[-2000:]))
        self.assertIn(" … ", entries[0])
        # Its start beyond the 64 KiB search: only the end, marked as cut.
        log.write_text("[19:44:20] [T-1] earlier\n" + head + "x" * (80 * 1024) + " tail-end\n", encoding="utf-8")
        entries = P.tail(log)
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0].startswith("… ") and entries[0].endswith("tail-end"), entries[0][:40])
        # Normal case unchanged: a complete line after the cut one wins.
        log.write_text(head + body + "\n[19:45:00] [T-2] next\n", encoding="utf-8")
        self.assertEqual(P.tail(log), ["[19:45:00] [T-2] next"])

    def test_malformed_activity_and_task_fields_keep_their_types(self):
        junk = {"kind": 5, "description": ["d"], "status": None, "ended_at": self.ago(40), "outlived_turn": "yes"}
        self.activity(turn={"task_id": 7, "kind": "send", "started_at": "not a time", "steer_count": "3",
                            "last_steer": {"at": 12, "preview": {"text": "x"}}})
        self.task("queued", {"not": "a string"}, queued=True, started_at="garbage")
        data = P.snapshot(self.home)
        row = data["rows"][0]
        self.assertEqual(row["turn"], {"task_id": None, "kind": "send", "started_at": None, "steer_count": 0,
                                       "last_steer": {"at": None, "preview": ""}, "message": None})
        self.assertEqual(row["queued"], [{"task_id": "queued", "preview": "", "at": None, "editable": False}])
        self.self_woken(background_finished=[junk], window_task_id=["x"])
        turn = P.snapshot(self.home)["rows"][0]["turn"]
        self.assertEqual(turn["woke_after"], [{"kind": "unknown", "description": "", "status": "",
                                               "ended_at": junk["ended_at"]}])
        self.assertIsNone(turn["last_send"])
        json.dumps(data, allow_nan=False)

    def test_woke_after_prefers_work_that_outlived_a_turn(self):
        def finished(name, ago, outlived):
            return {"task_id": name, "kind": "Bash", "description": name, "status": "completed",
                    "ended_at": self.ago(ago), "outlived_turn": outlived}
        self.self_woken(background_finished=[finished("a", 60, True), finished("b", 40, False),
                                             finished("c", 50, True)])
        self.assertEqual([item["description"] for item in P.snapshot(self.home)["rows"][0]["turn"]["woke_after"]],
                         ["c", "a"])
        # None outlived a turn (an older writer, or the flag lost): all qualify.
        self.self_woken(background_finished=[finished("a", 60, False), finished("b", 40, False)])
        self.assertEqual([item["description"] for item in P.snapshot(self.home)["rows"][0]["turn"]["woke_after"]],
                         ["b", "a"])

    def test_last_send_started_before_the_self_woken_turn(self):
        self.self_woken()
        self.task("before", "Run the suites", status="done", started_at=self.ago(110, naive=True),
                  finished_at=self.ago(90, naive=True))
        # Sent after the turn began, then stopped before delivery: not what it continues.
        self.task("after", "A later send", status="stopped", started_at=self.ago(10, naive=True),
                  finished_at=self.ago(5, naive=True))
        last = P.snapshot(self.home)["rows"][0]["turn"]["last_send"]
        self.assertEqual((last["task_id"], last["message"]), ("before", "Run the suites"))

    def test_queued_only_pair_is_queued_not_busy(self):
        for i in range(4):
            # Editable only when the record says so (a server from before
            # pair_queue writes no flag).
            self.task(f"q{i}", f"Queued send {i}\nsecond   line", queued=True, started_at=self.ago(-i, naive=True),
                      **({"queue_editable": True, "original_message": "First text",
                          "message_edits": [{"at": self.ago(0, naive=True), "message": "Queued send 0"}]}
                         if i == 0 else {}))
        original = Path.open
        read = []

        def track(path, *args, **kwargs):
            read.append(path.name)
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", track):
            data = P.snapshot(self.home)
        row = data["rows"][0]
        self.assertEqual([item["editable"] for item in row["queued"]], [True, False, False])
        self.assertEqual(read.count("q0.json"), 1)  # one open: editable costs no read of its own
        cached = json.dumps(data["cache"])
        self.assertNotIn("First text", cached)
        self.assertNotIn("message_edits", cached)
        self.assertEqual(row["status"], "queued")
        self.assertIsNone(row["turn"])
        self.assertEqual(row["queued_count"], 4)
        self.assertEqual([item["task_id"] for item in row["queued"]], ["q0", "q1", "q2"])
        self.assertEqual(row["queued"][0]["preview"], "Queued send 0 / second line")
        self.assertTrue(row["queued"][0]["at"].endswith("+00:00"))

    def test_queued_send_with_large_message_edits_stays_under_the_task_cap(self):
        # pair_queue keeps original_message and every edit in the record: a
        # file past 64 KiB is never read (as a huge prompt never was). The
        # row stays listed, undecided, with the budget notice.
        edits = [{"at": self.ago(0, naive=True), "message": "e" * 20000} for _ in range(3)]
        path = self.task("big", "Current text", queued=True, queue_editable=True,
                         original_message="o" * 20000, message_edits=edits)
        self.assertGreater(path.stat().st_size, P.TASK_LIMIT)
        data = P.snapshot(self.home)
        row = data["rows"][0]
        self.assertEqual((row["name"], row["status"], row["details_skipped"]), ("scout", "unknown", True))
        self.assertIn("budget", data["notice"])
        self.assertLess(data["io"]["bytes"], P.TASK_LIMIT)
        self.assertEqual(P.queued_message(self.home, "scout", "big"),
                         {"message": None, "note": "its text is over the 64 KiB the pane reads", "editable": False})

    def test_busy_pair_with_a_queued_send_shows_the_executing_turn(self):
        self.task("task", "Executing work")
        self.task("waiting", "Later work", queued=True, started_at=self.ago(-10, naive=True))
        for activity in (False, True):  # no activity turn: the newest executing task
            with self.subTest(activity=activity):
                if activity:
                    self.activity()
                row = P.snapshot(self.home)["rows"][0]
                self.assertEqual(row["status"], "busy")
                self.assertEqual((row["turn"]["task_id"], row["turn"]["message"]), ("task", "Executing work"))
                self.assertEqual(row["turn"]["kind"], "send" if activity else "task")
                self.assertEqual([item["preview"] for item in row["queued"]], ["Later work"])

    def test_appserver_fallback_without_activity_record(self):
        self.task("task", "Executing work", codex_runtime="appserver")
        turn = P.snapshot(self.home)["rows"][0]["turn"]
        self.assertEqual((turn["kind"], turn["runtime"]), ("task", "appserver"))

    def test_current_mode_returns_the_pairs_turn(self):
        self.activity()
        self.task("task", "Executing work")
        self.assertEqual(P.current_turn(self.home, "scout")["turn"]["task_id"], "task")
        self.assertEqual(P.current_turn(self.home, "missing"), {"status": None, "turn": None})
        result = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "mods/pairs-pane/read_pairs.py"),
                                 "--home", str(self.home)], capture_output=True, encoding="utf-8",
                                input=json.dumps({"current": {"pair": "scout"}}), timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        current = json.loads(result.stdout)["current"]
        self.assertEqual((current["status"], current["turn"]["task_id"]), ("busy", "task"))

    def test_queued_mode_returns_a_queued_sends_full_text_or_why_not(self):
        # 0.4.0 Edit: the whole message (the card's preview is cut and
        # flattened), with a trailing claude-squared note stripped.
        prefix = "[From the user via the Pairs pane, not your manager] "
        text = "Check the parser\n\n" + "and then the lexer, " * 40 + "in full"
        self.task("q1", prefix + text + "\n\n<claude-squared-note>You are pair \"scout\".</claude-squared-note>",
                  queued=True, queue_editable=True)
        self.assertEqual(P.queued_message(self.home, "scout", "q1"),
                         {"message": prefix + text, "note": None, "editable": True})
        result = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "mods/pairs-pane/read_pairs.py"),
                                 "--home", str(self.home)], capture_output=True, encoding="utf-8",
                                input=json.dumps({"queued": {"pair": "scout", "task_id": "q1"}}), timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"queued": {"message": prefix + text, "note": None, "editable": True}})
        # Not editable: a record from a server before pair_queue (no flag), or
        # one whose owner server has exited; the text still comes back.
        self.task("old", "From an older server", queued=True)
        self.task("orphan", "Owner gone", queued=True, queue_editable=True, owner_pid=DEAD_PID_BASE)
        self.assertEqual(P.queued_message(self.home, "scout", "old"),
                         {"message": "From an older server", "note": "not an editable send", "editable": False})
        self.assertEqual(P.queued_message(self.home, "scout", "orphan"),
                         {"message": "Owner gone", "note": "its MCP server has exited", "editable": False})
        # Refused: ids outside the reader's filename rules, another pair's
        # task, a send no longer queued, a file over the task cap, none at all.
        self.write("secret.json", {"pair_name": "scout", "status": "running", "queued": True, "message": "no"})
        self.task("other", "Not scout's", queued=True, pair_name="builder")
        self.task("started", "Running now", queued=False)
        self.task("done", "Finished", status="stopped", queued=True)
        self.task("large", "x" * P.TASK_LIMIT, queued=True)
        gone = {"message": None, "note": "no queued send by that id", "editable": False}
        for pair, task_id in [("scout", "../secret"), ("scout", "..\\secret"), ("scout", "q1.json"), ("scout", ""),
                              ("scout", None), ("scout", 7), ("scout", "missing"), ("builder", "q1"),
                              ("../pairs", "q1"), ("scout", "other")]:
            with self.subTest(pair=pair, task_id=task_id):
                self.assertEqual(P.queued_message(self.home, pair, task_id), gone)
        self.assertEqual(P.queued_message(self.home, "scout", "started"),
                         {"message": None, "note": "it was already delivered", "editable": False})
        self.assertEqual(P.queued_message(self.home, "scout", "done"),
                         {"message": None, "note": "it already ended (stopped)", "editable": False})
        self.assertEqual(P.queued_message(self.home, "scout", "large"),
                         {"message": None, "note": "its text is over the 64 KiB the pane reads", "editable": False})
        (self.pairs / "async/broken.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(P.queued_message(self.home, "scout", "broken"),
                         {"message": None, "note": "its task file could not be read", "editable": False})

    def test_current_matches_the_snapshot_and_reads_only_that_pair(self):
        pid = os.getpid()
        names = ["builder", "waiter", "resting"] + [f"other-{i}" for i in range(6)]
        self.write("registry.json", {"pairs": {name: {"backend": "claude", "model": "opus"} for name in names}})

        def task(task_id, pair, **extra):
            data = {"task_id": task_id, "pair_name": pair, "status": "running", "owner_pid": pid,
                    "started_at": self.ago(0, naive=True), "message": f"Work for {pair}"}
            self.write(f"async/{task_id}.json", dict(data, **extra))

        for name in ["builder"] + names[3:]:
            self.write(f"activity/{name}/{pid}.json", {"version": 1, "pair": name, "owner_pid": pid, "state": "live",
                "window_started_at": self.started, "updated_at": self.now.isoformat(),
                "turn": {"task_id": f"{name}-task", "kind": "send", "started_at": self.started}})
            task(f"{name}-task", name)
        task("waiter-q1", "waiter", queued=True)
        task("waiter-q2", "waiter", queued=True, started_at=self.ago(-1, naive=True))
        full = P.snapshot(self.home)
        rows = {row["name"]: row for row in full["rows"]}
        self.assertEqual([rows[name]["status"] for name in names[:3]], ["busy", "queued", "idle"])
        for name in names[:3]:
            with self.subTest(pair=name):
                self.assertEqual(P.current_turn(self.home, name),
                                 {"status": rows[name]["status"], "turn": rows[name].get("turn")})
        others = set(names) - {"builder"}
        original_open, original_json = Path.open, P.Reads.json
        for cache in (None, full["cache"]):
            opened, parsed = [], []

            def track_open(path, *args, **kwargs):
                opened.append(Path(path))
                return original_open(path, *args, **kwargs)

            def track_json(reader, path, *args, **kwargs):
                parsed.append(Path(path))
                return original_json(reader, path, *args, **kwargs)

            with self.subTest(cache=cache is not None), patch.object(Path, "open", track_open), \
                    patch.object(P.Reads, "json", track_json):
                self.assertEqual(P.current_turn(self.home, "builder", cache)["turn"]["task_id"], "builder-task")
                foreign = [path for path in opened if others & set(path.parts) or any(
                    path.name.startswith(other + "-") for other in others)]
                activity = [path for path in foreign if "activity" in path.parts]
                self.assertEqual(activity, [])
                self.assertFalse([path for path in parsed if path in foreign])  # task files: a name check only
                if cache is not None:
                    self.assertEqual(foreign, [])  # the snapshot's cache names their pairs
        scoped = P.snapshot(self.home, only="builder")
        self.assertLess(scoped["io"]["files"], full["io"]["files"])
        self.assertLessEqual(scoped["io"]["heads"], len(names) + 1)

    def test_codex_transcript_lookup_is_read_only_and_does_not_restore_compressed_files(self):
        codex = self.home / "codex"
        codex.mkdir()
        path = codex / "rollout-thread.jsonl"
        path.write_text(json.dumps({"payload": {"role": "assistant", "content": [{"type": "output_text", "text": "Reply"}]}}) + "\n", encoding="utf-8")
        database = codex / "state_5.sqlite"
        con = sqlite3.connect(database)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT)")
        con.execute("INSERT INTO threads VALUES (?, ?)", ("thread", str(path)))
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()
        self.write("registry.json", {"pairs": {"scout": {"backend": "codex", "session_id": "thread"}}})
        before = database.read_bytes()
        files_before = {file.name for file in codex.iterdir()}
        with patch.dict(os.environ, {"CODEX_HOME": str(codex)}):
            self.assertEqual(P.transcript_page(self.home, "scout")["lines"][0]["text"], "Reply")
            self.assertEqual({file.name for file in codex.iterdir()}, files_before)
            path.rename(path.with_suffix(".jsonl.zst"))
            self.assertIn("compressed", P.transcript_page(self.home, "scout")["note"])
            self.assertFalse(path.exists())
        self.assertEqual(database.read_bytes(), before)

    def test_codex_transcript_lookup_sees_a_thread_still_in_the_wal(self):
        # A thread Codex made since its last checkpoint (a new pair, pair_clear)
        # is only in state_N.sqlite-wal while Codex runs; immutable=1 missed it.
        codex = self.home / "codex"
        codex.mkdir()
        path = codex / "rollout-thread.jsonl"
        path.write_text(json.dumps({"payload": {"role": "assistant", "content": [{"type": "output_text", "text": "Reply"}]}}) + "\n", encoding="utf-8")
        database = codex / "state_5.sqlite"
        writer = sqlite3.connect(database)
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT)")
            writer.commit()
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            writer.execute("INSERT INTO threads VALUES (?, ?)", ("thread", str(path)))
            writer.commit()
            self.assertTrue((codex / "state_5.sqlite-wal").stat().st_size)
            self.write("registry.json", {"pairs": {"scout": {"backend": "codex", "session_id": "thread"}}})
            before = database.read_bytes()
            with patch.dict(os.environ, {"CODEX_HOME": str(codex)}):
                self.assertEqual(P.transcript_page(self.home, "scout")["lines"][0]["text"], "Reply")
            self.assertEqual(database.read_bytes(), before)
        finally:
            writer.close()

    def test_sixty_pairs_busy_last_is_prioritized_and_idle_uses_only_registry(self):
        names = [f"idle-{i:02}" for i in range(59)] + ["zz-busy"]
        self.write("registry.json", {"pairs": {name: {"backend": "claude", "model": "opus"} for name in names}})
        for name in names[:-1]:
            for owner in range(3):
                path = self.write(f"activity/{name}/{DEAD_PID_BASE + owner}.json", {"version": 1, "state": "closed"})
                os.utime(path, (1, 1))
        self.write(f"activity/zz-busy/{os.getpid()}.json", {"version": 1, "state": "live", "owner_pid": os.getpid(),
            "turn": {"task_id": "busy", "started_at": self.started},
            "context": {"used": 50000, "window": 1000000, "at": self.now.isoformat()}})
        self.write("async/busy.json", {"task_id": "busy", "pair_name": "zz-busy", "status": "running",
            "owner_pid": os.getpid(), "started_at": self.now.isoformat(), "message": "Work on this"})
        self.write("async/previous.json", {"task_id": "previous", "pair_name": "zz-busy", "status": "done",
            "finished_at": self.started, "result": {"response": "Previous reply"}})
        original = Path.open
        opened = []
        def track(path, *args, **kwargs):
            opened.append(path)
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", track):
            data = P.snapshot(self.home, expanded=["zz-busy"])
        self.assertEqual(len(data["rows"]), 60)
        self.assertEqual(data["rows"][0]["name"], "zz-busy")
        row = data["rows"][0]
        self.assertEqual(row["status"], "busy")
        self.assertEqual(row["context"]["used"], 50000)
        self.assertEqual(row["detail"]["reply"], "Previous reply")
        self.assertEqual(row["turn"]["message"], "Work on this")
        self.assertFalse(any("activity" in path.parts and any(part.startswith("idle-") for part in path.parts) for path in opened))
        self.assertTrue(all(row["compact"] for row in data["rows"][1:]))

    def test_exhausted_detail_budget_keeps_every_registry_pair_visible(self):
        names = [f"recent-{i:02}" for i in range(70)]
        self.write("registry.json", {"pairs": {name: {} for name in names}})
        for name in names:
            for owner in range(3):
                self.write(f"activity/{name}/{DEAD_PID_BASE + owner}.json", {"version": 1, "state": "closed"})
        data = P.snapshot(self.home)
        self.assertEqual({row["name"] for row in data["rows"]}, set(names))
        self.assertLessEqual(data["io"]["files"], P.FILE_BUDGET)
        self.assertTrue(any(row.get("details_skipped") for row in data["rows"]))
        self.assertTrue(data["budget_limited"])
        self.assertIn("budget", data["notice"])

    def test_elapsed_scan_budget_marks_unconfirmed_idle_rows(self):
        for name in ("old-a", "old-b"):
            path = self.write(f"async/{name}.json", {"status": "done"})
            os.utime(path, (1, 1))
        with patch.object(P, "ASYNC_SCAN_SECONDS", 0):
            data = P.snapshot(self.home)
        self.assertEqual([row["name"] for row in data["rows"]], ["scout"])
        self.assertTrue(data["rows"][0]["details_skipped"])
        self.assertTrue(data["budget_limited"])

    def test_expired_watch_records_are_skipped_by_mtime_without_reading(self):
        old = self.watch("expired")
        old.write_text("not JSON" * 100000, encoding="utf-8")
        os.utime(old, (self.now.timestamp() - P.WATCH_MAX_AGE - 1,) * 2)
        self.watch("current")
        original = Path.open
        def checked(path, *args, **kwargs):
            self.assertNotEqual(path, old)
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", checked):
            data = P.snapshot(self.home)
        self.assertEqual(len(data["rows"][0]["watches"]), 1)
        self.assertFalse(data["budget_limited"])
        self.assertTrue(old.exists())  # the pane stays read-only

    def test_registry_only_idle_rows_survive_unrelated_history_limits_without_unknowns(self):
        registered = [f"registered-{i:02}" for i in range(52)]
        forgotten = [f"forgotten-{i:02}" for i in range(37)]
        self.write("registry.json", {"pairs": {name: {"backend": "claude", "model": "opus"} for name in registered}})
        for name in registered + forgotten:
            # A PID no OS assigns (macOS caps at 99,999; Linux at 4,194,304): PID 123
            # was a live system process on macOS runners, so its file was read.
            path = self.write(f"activity/{name}/99999999.json", {"version": 1, "state": "closed"})
            os.utime(path, (1, 1))
        self.write("async/oversized.json", {"result": "x" * P.TASK_LIMIT})
        original = Path.open
        def checked(path, *args, **kwargs):
            self.assertNotIn("activity", path.parts, "idle rows must not load activity JSON")
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", checked):
            data = P.snapshot(self.home)
        self.assertEqual({row["name"] for row in data["rows"]}, set(registered))
        self.assertTrue(all(row["status"] == "idle" and row["compact"] for row in data["rows"]))
        self.assertTrue(data["budget_limited"])

    def test_nonregistry_rows_require_busy_or_recent_completion_evidence(self):
        for name in ("forgotten-old", "forgotten-touched"):
            path = self.write(f"activity/{name}/123.json", {"version": 1, "state": "closed"})
            if name == "forgotten-old":
                os.utime(path, (1, 1))
        self.write("async/running.json", {"task_id": "running", "pair_name": "forgotten-busy", "status": "running",
            "owner_pid": os.getpid(), "started_at": self.now.isoformat()})
        self.write("async/finished.json", {"task_id": "finished", "pair_name": "forgotten-recent", "status": "done",
            "finished_at": self.started, "result": {"response": "Done"}})
        data = P.snapshot(self.home)
        self.assertEqual({row["name"] for row in data["rows"]}, {"scout", "forgotten-busy", "forgotten-recent"})
        self.assertEqual(next(row for row in data["rows"] if row["name"] == "forgotten-busy")["status"], "busy")

    def test_skipped_compact_details_do_not_change_an_established_idle_status(self):
        completed = self.write("async/finished.json", {"task_id": "finished", "pair_name": "scout", "status": "done",
            "finished_at": self.started})
        with patch.object(P, "ROW_BUDGET", 0):
            row = P.snapshot(self.home)["rows"][0]
        self.assertTrue(row["details_skipped"])
        self.assertEqual(row["status"], "idle")
        completed.unlink()
        self.activity()  # the primary activity pass establishes busy before detail reads
        with patch.object(P, "ROW_BUDGET", 0):
            row = P.snapshot(self.home)["rows"][0]
        self.assertTrue(row["details_skipped"])
        self.assertEqual(row["status"], "busy")

    def test_large_old_task_directory_does_not_hide_late_pair_or_make_others_unknown(self):
        names = [f"idle-{i:02}" for i in range(51)] + ["zz-working"]
        self.write("registry.json", {"pairs": {name: {} for name in names}})
        folder = self.pairs / "async"
        folder.mkdir()
        for i in range(10000):
            path = folder / f"old-{i:05}.json"
            path.write_text('{"status":"done"}', encoding="utf-8")
            os.utime(path, (1, 1))
        self.write(f"activity/zz-working/{os.getpid()}.json", {"version": 1, "state": "live",
            "owner_pid": os.getpid(), "turn": {"task_id": "zzz-running", "started_at": self.now.isoformat()}})
        self.write("async/zzz-running.json", {"task_id": "zzz-running", "pair_name": "zz-working", "status": "running",
            "owner_pid": os.getpid(), "started_at": self.now.isoformat()})
        original = Path.open
        def checked(path, *args, **kwargs):
            self.assertFalse(path.name.startswith("old-"), "old history must be filtered before opening")
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", checked):
            data = P.snapshot(self.home)
        self.assertEqual(len(data["rows"]), 52)
        self.assertEqual(data["rows"][0]["name"], "zz-working")
        self.assertEqual(data["rows"][0]["status"], "busy")
        self.assertTrue(all(row["status"] == "idle" for row in data["rows"][1:]), data["notice"])
        self.assertFalse(data["budget_limited"], data["io"])
        (self.pairs / "activity/zz-working" / f"{os.getpid()}.json").unlink()
        with patch.object(Path, "open", checked):
            cold = P.snapshot(self.home)  # no activity reference or previous cache
        self.assertEqual(cold["rows"][0]["status"], "busy")
        self.assertTrue(all(row["status"] == "idle" for row in cold["rows"][1:]), cold["notice"])

    def test_activity_primary_finds_an_old_task_even_when_supplement_scan_times_out(self):
        self.activity()
        task = self.write("async/task.json", {"task_id": "task", "pair_name": "scout", "status": "running",
            "owner_pid": os.getpid(), "started_at": self.now.isoformat()})
        os.utime(task, (1, 1))
        with patch.object(P, "ASYNC_SCAN_SECONDS", 0):
            data = P.snapshot(self.home)
        self.assertEqual(data["rows"][0]["status"], "busy")
        self.assertIn("task.json", data["cache"]["tasks"])

    def test_interrupted_turns_are_not_replies_and_naive_utc_is_normalized(self):
        for status, error, expected in [("failed", "ORPHANED: owner exited", "orphaned"),
                ("failed", "CRASHED: runtime exited", "crashed"), ("failed", "CLIError: failure", "failed"),
                ("stopped", "user stopped the turn", "stopped")]:
            at = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
            self.write("async/task.json", {"task_id": "task", "pair_name": "scout", "status": status,
                "finished_at": at, "error": error})
            data = P.snapshot(self.home, expanded=["scout"])
            with self.subTest(expected=expected):
                row = data["rows"][0]
                self.assertEqual(row["status"], expected)
                self.assertEqual(row["outcome"], expected)
                self.assertEqual(row["detail"]["outcome"], expected)
                self.assertIsNone(row["detail"]["reply"])
                self.assertEqual(row["detail"]["reply_at"], row["finished_at"])
                self.assertTrue(row["finished_at"].endswith("+00:00"))
                self.assertNotIn(error, json.dumps(row))

    def test_latest_physical_log_tail_crosses_days_and_refreshes_with_warm_task_cache(self):
        self.activity()
        self.write("async/task.json", {"task_id": "task", "pair_name": "scout", "status": "running",
            "owner_pid": os.getpid(), "started_at": self.started})
        log = self.pairs / "logs/scout/main.log"
        log.parent.mkdir(parents=True)
        log.write_text("[21:53:00] [T-561] older day\n[21:53:01] [T-562] older day\n", encoding="utf-8")
        old = P.snapshot(self.home, expanded=["scout"])
        with log.open("a", encoding="utf-8") as stream:
            stream.write("[14:10:00] [T-566] latest day\n[14:10:01] [T-567] latest day\n")
        new = P.snapshot(self.home, expanded=["scout"], cache=old["cache"])
        self.assertEqual(new["rows"][0]["detail"]["logs"][-2:],
            ["[14:10:00] [T-566] latest day", "[14:10:01] [T-567] latest day"])

    def test_successful_reply_quoting_orphan_error_is_not_an_orphan(self):
        self.write("async/task.json", {"task_id": "task", "pair_name": "scout", "status": "done",
            "finished_at": self.started, "result": {"response": "ORPHANED: example error text"}})
        row = P.snapshot(self.home, expanded=["scout"])["rows"][0]
        self.assertEqual(row["status"], "idle")
        self.assertEqual(row["detail"]["reply"], "ORPHANED: example error text")

    def test_tool_detail_reads_codex_items_and_claude_transcripts_on_request(self):
        self.write("logs/scout/codex-tool-items/T-7.json", {"tag": "T-7", "tool_name": "command_execution",
            "completed": {"type": "command_execution", "command": "pytest -q", "aggregated_output": "1 failed",
                          "exit_code": 1}})
        detail = P.tool_detail(self.home, "scout", "T-7")
        self.assertEqual((detail["input"], detail["output"], detail["status"]), ("pytest -q", "1 failed", "exit 1"))
        self.write("registry.json", {"pairs": {"helper": {"backend": "claude", "session_id": "s1", "cwd": "C:/w"}}})
        self.write("logs/helper/main.idx.json", {"T-3": {"tool_use_id": "toolu_9"}})
        transcript = self.home / "projects" / "C--w" / "s1.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("\n".join(json.dumps(line) for line in [
            {"message": {"content": [{"type": "tool_use", "id": "toolu_9", "name": "Bash", "input": {"command": "ls"}}]}},
            {"message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_9", "content": "a.py"}]}},
        ]), encoding="utf-8")
        detail = P.tool_detail(self.home, "helper", "T-3")
        self.assertEqual((detail["input"], detail["language"], detail["output"]), ("ls", "bash", "a.py"))
        self.write("logs/helper/main.idx.json", {"T-3": {"tool_use_id": "toolu_9"}, "T-5": {"tool_use_id": "toolu_sub"}})
        sub = transcript.parent / "s1" / "subagents" / "agent-1.jsonl"
        sub.parent.mkdir(parents=True)
        sub.write_text(json.dumps({"message": {"content": [{"type": "tool_use", "id": "toolu_sub", "name": "Read",
                                                           "input": {"file_path": "x.py"}}]}}), encoding="utf-8")
        self.assertIn("x.py", P.tool_detail(self.home, "helper", "T-5")["input"])
        self.assertIn("note", P.tool_detail(self.home, "helper", "T-4"))
        self.assertIn("note", P.tool_detail(self.home, "../x", "T-3"))

    def test_subagents_listed_running_first_with_live_and_extracted_activity(self):
        self.write("registry.json", {"pairs": {"helper": {"backend": "claude", "session_id": "s1", "cwd": "C:/w"}}})
        logs = self.pairs / "logs" / "helper"
        logs.mkdir(parents=True)
        subs = self.home / "projects" / "C--w" / "s1" / "subagents"
        subs.mkdir(parents=True)
        done = subs / "agent-aaa111.jsonl"
        (logs / "subagent-1-scout.log").write_text(
            "=== sub-agent #1 (scout) ===\n=== source jsonl: " + str(done) + " ===\n"
            "[10:00:01] [T-1] [sub-tool_use] Read({\"file_path\": \"a.py\"})\n"
            "[10:00:01] [T-1] [sub-tool_result] line one\nline two\n", encoding="utf-8")
        (logs / "subagent-1-scout.idx.json").write_text(json.dumps({"T-1": {"tool_use_id": "toolu_done"}}), encoding="utf-8")
        done.write_text(json.dumps({"message": {"content": [{"type": "tool_use", "id": "toolu_done", "name": "Read",
                                                            "input": {"file_path": "a.py"}}]}}), encoding="utf-8")
        (logs / "main.log").write_text(
            "[09:59:00] [T-5] [-> sub-agent #1: scout] launching: Look around\n"
            "[09:59:01] [system:task_started] local_agent (background) aaa111: Look around\n"
            "[10:00:02] [T-5] [<- sub-agent #1 returned] done\n"
            "[10:01:00] [T-6] [-> sub-agent #2: coder] launching: Fix it\n"
            "[10:01:00] [T-7] [-> sub-agent #3: scout] launching: Map it\n"
            "[10:01:01] [system:task_started] local_agent ccc333: Map it\n"
            "[10:01:01] [system:task_started] local_agent (background) bbb222: Fix it\n"
            "[10:01:01] [T-6] [<- sub-agent #2 returned] Async agent launched successfully.\n"
            "[10:01:09] [system:task_notification] task ccc333 completed: done\n"
            "[10:01:10] [sub-agent #2] [T-8] [-> sub-agent #4: scout] launching: Nested\n", encoding="utf-8")
        (subs / "agent-bbb222xyz.jsonl").write_text(json.dumps({"timestamp": "2026-10-29T10:01:05Z", "message": {
            "role": "assistant", "content": [{"type": "tool_use", "id": "toolu_live", "name": "Bash",
                                              "input": {"command": "pytest"}}]}}), encoding="utf-8")
        rows, _ = P.subagents(self.home, "helper")
        # A background launch's immediate return leaves it running; starts
        # logged out of order are matched by description.
        self.assertEqual([(r["id"], r["status"]) for r in rows], [(4, "running"), (2, "running"), (3, "done"), (1, "done")])
        spec = {"backend": "claude", "session_id": "s1", "cwd": "C:/w"}
        live = P.subagent_activity(self.home, "helper", spec, 2)
        self.assertIn("[toolu_live] [tool_use] Bash", live["logs"][-1])
        finished = P.subagent_activity(self.home, "helper", spec, 1)
        self.assertIn("[toolu_done] [tool_use] Read", finished["logs"][-1])
        saved = done.read_text(encoding="utf-8")
        done.unlink()  # without its transcript, the extracted log is the fallback
        finished = P.subagent_activity(self.home, "helper", spec, 1)
        self.assertEqual(finished["logs"][-1], "[10:00:01] [T-1] [sub-tool_result] line one / line two")
        done.write_text(saved, encoding="utf-8")
        self.assertIn("a.py", P.tool_detail(self.home, "helper", "T-1", 1)["input"])
        self.assertIn("note", P.tool_detail(self.home, "helper", "T-1", 9))

    def test_nested_subagent_lifecycle_lines_carry_the_label(self):
        # 0.23.2: a sub-agent's own task_started / task_notification lines are
        # labelled too; a nested launch still finds its start and its end.
        self.write("registry.json", {"pairs": {"helper": {"backend": "claude", "session_id": "s1", "cwd": "C:/w"}}})
        logs = self.pairs / "logs" / "helper"
        logs.mkdir(parents=True)
        (logs / "main.log").write_text(
            "[10:01:00] [T-6] [-> sub-agent #1: coder] launching: Fix it\n"
            "[10:01:01] [system:task_started] local_agent (background) bbb222: Fix it\n"
            "[10:01:01] [T-6] [<- sub-agent #1 returned] Async agent launched successfully.\n"
            "[10:01:10] [sub-agent #1] [T-8] [-> sub-agent #2: scout] launching: Nested\n"
            "[10:01:11] [sub-agent #1] [system:task_started] local_agent (background) ddd444: Nested\n"
            "[10:01:20] [sub-agent #1] [system:task_notification] task ddd444 completed: ok\n", encoding="utf-8")
        rows, found = P.subagents(self.home, "helper")
        self.assertEqual({r["id"]: r["status"] for r in rows}, {1: "running", 2: "done"})
        self.assertEqual(found[2].get("agent"), "ddd444")

    def test_conversation_from_a_mixed_log(self):
        # 0.4.0: the Details conversation, built from main.log plus the task
        # records, in physical order (the UI shows it newest first).
        self.write("registry.json", {"pairs": {"builder": {"backend": "claude", "model": "opus"}}})
        ids = {n: f"{n * 8}-aaaa-bbbb-cccc-00000000000{n}" for n in "12345"}

        def record(n, status, ago, **extra):
            data = {"task_id": ids[n], "pair_name": "builder", "status": status, "owner_pid": DEAD_PID_BASE,
                    "started_at": self.ago(ago + 60, naive=True), "finished_at": self.ago(ago, naive=True),
                    "message": f"send {n}"}
            data.update(extra)
            self.write(f"async/{ids[n]}.json", data)

        record("1", "done", 500, result={"response": "The parser is built.\nTwo files changed."})
        record("2", "failed", 400, error="CRASHED: runtime exited")
        record("3", "stopped", 300, message="<self-woken turn> resumed", continues_task=ids["2"])
        record("5", "stopped", 200)
        reply = "Final answer text.\nSecond line\n\nMore detail."
        record("4", "done", 100, result={"response": reply})
        log = self.pairs / "logs/builder/main.log"
        log.parent.mkdir(parents=True)
        log.write_text("\n".join([
            "[10:00:00] === RUNTIME START (pair=builder, model=opus) ===",
            "[10:00:01] === SESSION INIT (model=claude-opus-5-5, tools=26) ===",
            f"[10:00:02] [send {ids['1']}] Build the parser",
            "[10:00:03] [thinking] Let me think",
            "[10:00:04] [text] Reading the code first.",
            '[10:00:05] [T-1] [tool_use] Read({"file_path": "a.py"})',
            "[10:00:05] [T-1] [tool_result] line one", "line two",
            '[10:00:06] [sub-agent #1] [T-2] [tool_use] Bash({"command": "ls"})',
            "[10:00:06] [sub-agent] [system:task_started] local_bash (foreground) b1: ls",
            "[10:00:07] [sub-agent #1] [text] sub-agent words",
            "[10:00:07] [sub-agent #1] [send 99999999-0000] not a divider",
            '[10:00:08] [T-3] [tool_use] SendMessage({"to": "uds:\\\\\\\\.\\\\pipe\\\\LOCAL\\\\cc-msg-f10b", '
            '"summary": "Warn about the build", "message": "The build is red on)',
            '[10:00:09] [T-4] [tool_use] SendMessage({"to": "ab43bc9017442c2c9", "summary": "Rerun", "message": "x"})',
            '[10:00:09] [T-8] [tool_use] SendMessage({"to": "Release Manager", "message": "Ready to ship"})',
            "[10:00:10] [T-5] [-> sub-agent #2: coder] launching: Fix it",
            '[10:00:10] [T-5] [<- sub-agent #2 returned] [{"type": "text", "text": "Async agent launched successfully.',
            "[10:00:10] [T-5] [background launch: agent] runs past the end of this turn",
            "[10:00:11] [summary] Parser built",
            "[10:00:12] [text] The parser is built.", "Two files changed.",
            "[10:00:13] === TURN SUCCESS (11000ms) ===",
            f"[10:01:00] [send {ids['2']}] Run the suites",
            "[10:01:01] [steer 0f0e0d0c-0b0a-0908-0706-050403020100] Only the fast ones",
            "[10:01:02] [text] Running them now.",
            '[10:01:03] [T-6] [tool_use] Bash({"command": "pytest"})',
            "[10:02:00] === RUNTIME START (pair=builder, model=opus) ===",
            "[10:02:01] === SELF-WOKEN TURN (task 33333333) — the pair resumed on its own after background work "
            "completed; no pair_send behind this turn ===",
            "[10:02:02] [text] Background done.",
            "[10:02:03] === SELF-WOKEN TURN STOPPED: runtime stopped while a self-woken turn was in progress ===",
            "[10:02:04] === BACKGROUND LOST (local_bash): the pair's runtime was stopped (process tree killed) ===",
            f"[10:02:30] [send {ids['5']}] Try again",
            "[10:02:31] === TURN STOPPED (500ms) ===",
            f"[10:03:00] [send {ids['4']}] Summarize",
            "[10:03:01] [text] Checking one thing.",
            '[10:03:02] [T-7] [tool_use] Read({"file_path": "b.py"})',
            "[10:03:03] [text] Final answer text.", "Second line",
            "[10:03:04] === TURN SUCCESS (4000ms) ===", ""]), encoding="utf-8")
        os.utime(log, (datetime(2026, 12, 9, 12, 0).timestamp(),) * 2)  # local noon: every line that day
        detail = P.snapshot(self.home, expanded=["builder"])["rows"][0]["detail"]
        conv = detail["conversation"]
        shape = [(item["kind"], item["turn"], item.get("label") or item.get("start") or item.get("to")) for item in conv]
        self.assertEqual(shape, [
            ("turn", 1, "send"), ("send", 1, None), ("text", 1, None), ("to_session", 1, "session"),
            ("to_session", 1, "Release Manager"), ("reply", 1, None),
            ("turn", 2, "send"), ("send", 2, None), ("steer", 2, None), ("text", 2, None), ("event", 2, "crashed"),
            ("turn", 3, "self_woken"), ("text", 3, None), ("event", 3, "self-woken turn stopped"),
            ("event", 3, "background lost"),
            ("turn", 4, "send"), ("send", 4, None), ("event", 4, "stopped"),
            ("turn", 5, "send"), ("send", 5, None), ("text", 5, None), ("reply", 5, None)])
        self.assertEqual([item["task"] for item in conv if item["kind"] == "turn"],
                         ["11111111", "22222222", "33333333", "55555555", "44444444"])
        self.assertEqual(conv[11]["continues"], "22222222")
        self.assertEqual((conv[1]["text"], conv[1]["at"], conv[1]["date"]), ("Build the parser", "10:00:02", "2026-12-09"))
        self.assertEqual(conv[3]["text"], "Warn about the build — The build is red on…")
        self.assertEqual((conv[3]["tag"], conv[4]["text"]), ("T-3", "Ready to ship"))
        self.assertEqual(conv[5], {"kind": "reply", "turn": 1, "at": "10:00:12", "date": "2026-12-09",
                                   "text": "The parser is built. / Two files changed.", "latest": False, "truncated": False})
        self.assertEqual(conv[8]["text"], "Only the fast ones")
        self.assertEqual(conv[14]["text"], "the pair's runtime was stopped (process tree killed)")
        self.assertEqual(conv[13]["text"], "runtime stopped while a self-woken turn was in progress")
        # The latest reply ends its own turn: text null (detail.reply holds it),
        # replacing that turn's final-text reply; other text stays.
        self.assertEqual(conv[20]["text"], "Checking one thing.")
        self.assertEqual({key: conv[21][key] for key in ("kind", "text", "latest")}, {"kind": "reply", "text": None, "latest": True})
        self.assertEqual(detail["reply"], reply)
        words = json.dumps(conv)
        for hidden in ("Let me think", "Parser built", "sub-agent words", "not a divider", "Rerun", "Async agent"):
            self.assertNotIn(hidden, words)
        # The same window feeds the tool activity and the sub-agent list.
        self.assertEqual(detail["logs"], [
            '[10:00:05] [T-1] [tool_use] Read({"file_path": "a.py"})',
            "[10:00:05] [T-1] [tool_result] line one / line two",
            '[10:00:08] [T-3] [tool_use] SendMessage({"to": "uds:\\\\\\\\.\\\\pipe\\\\LOCAL\\\\cc-msg-f10b", '
            '"summary": "Warn about the build", "message": "The build is red on)',
            '[10:00:09] [T-4] [tool_use] SendMessage({"to": "ab43bc9017442c2c9", "summary": "Rerun", "message": "x"})',
            '[10:00:09] [T-8] [tool_use] SendMessage({"to": "Release Manager", "message": "Ready to ship"})',
            "[10:00:10] [T-5] [-> sub-agent #2: coder] launching: Fix it",
            '[10:01:03] [T-6] [tool_use] Bash({"command": "pytest"})',
            '[10:03:02] [T-7] [tool_use] Read({"file_path": "b.py"})'])
        self.assertEqual([(row["id"], row["status"]) for row in detail["subagents"]], [(2, "running")])

    def test_latest_reply_from_a_send_the_log_names_when_its_task_file_is_old(self):
        # A busy pair after a long gap: the previous send's task file is older
        # than the recent-task scan's window, but the log names it in full.
        self.write("registry.json", {"pairs": {"builder": {"backend": "claude", "model": "opus"}}})
        old, new = "1a2b3c4d-aaaa-bbbb-cccc-000000000001", "5e6f7a8b-aaaa-bbbb-cccc-000000000002"
        path = self.write(f"async/{old}.json", {
            "task_id": old, "pair_name": "builder", "status": "done", "owner_pid": DEAD_PID_BASE,
            "started_at": self.ago(3 * 86400 + 60, naive=True), "finished_at": self.ago(3 * 86400, naive=True),
            "message": "Build it", "result": {"response": "Built and committed."}})
        stale = (self.now - timedelta(days=3)).timestamp()
        os.utime(path, (stale, stale))
        self.write(f"async/{new}.json", {"task_id": new, "pair_name": "builder", "status": "running",
                                         "owner_pid": os.getpid(), "started_at": self.ago(0, naive=True),
                                         "message": "Now the docs"})
        self.write(f"activity/builder/{os.getpid()}.json", {
            "version": 1, "pair": "builder", "owner_pid": os.getpid(), "state": "live", "backend": "claude",
            "window_started_at": self.ago(60), "updated_at": self.now.isoformat(), "published_seq": 1,
            "turn": {"task_id": new, "kind": "send", "started_at": self.ago(60)}})
        log = self.pairs / "logs/builder/main.log"
        log.parent.mkdir(parents=True)
        log.write_text("\n".join([f"[10:00:00] [send {old}] Build it", "[10:00:05] [text] Built and committed.",
                                   "[10:00:06] === TURN SUCCESS (6000ms) ===",
                                   f"[10:05:00] [send {new}] Now the docs", "[10:05:01] [text] Reading."]) + "\n",
                       encoding="utf-8")
        reads = []
        original = P.summarize_task

        def counted(data, filename, reader):
            reads.append(filename)
            return original(data, filename, reader)

        with patch.object(P, "summarize_task", counted):
            first = P.snapshot(self.home, expanded=["builder"])
            row = first["rows"][0]
            self.assertEqual((row["status"], row["detail"]["reply"], row["detail"]["note"]),
                             ("busy", "Built and committed.", None))
            self.assertEqual(reads.count(f"{old}.json"), 1)
            latest = [item for item in row["detail"]["conversation"] if item.get("latest")]
            self.assertEqual(len(latest), 1)
            # The next refresh takes it from the cache while the file is unchanged: a stat, no read.
            reads.clear()
            again = P.snapshot(self.home, expanded=["builder"], cache=first["cache"])
            self.assertEqual(again["rows"][0]["detail"]["reply"], "Built and committed.")
            self.assertNotIn(f"{old}.json", reads)
        # Another pair's task, or one the log names only by an 8-char prefix, is not taken.
        self.assertEqual(P.logged_tasks(self.pairs, "other", f"[10:00:00] [send {old}] x", [], P.Reads(),
                                        {"_av_task_summary": lambda data: {"task_id": data["task_id"],
                                                                           "pair": data["pair_name"]}}, {}, {}), [])
        self.assertEqual(P.SEND_FULL_ID.findall("[10:00:00] [send 1a2b3c4d] x\n[10:00:01] [send untracked] y"), [])

    def test_turns_before_the_first_date_line_are_dated_by_their_task_files_mtime(self):
        # Sends named in full before the first DATE line whose tasks the scan
        # missed: one stat each (counted), newest first, at most STAMPED_TASKS, no open.
        ids = [f"{n}{n}{n}{n}{n}{n}{n}{n}-aaaa-bbbb-cccc-00000000000{n}" for n in "123456789"]
        lines = [f"[0{n}:00:00] [send {ident}] go" for n, ident in enumerate(ids)]
        text = "\n".join(lines + ["[10:00:00] === DATE 2026-12-10 ===", "[10:00:01] [send aaaaaaaa-aaaa-bbbb-cccc-000000000000] x"])
        for ident in ids[:3]:
            self.write(f"async/{ident}.json", {"task_id": ident})
        reads = P.Reads()
        with patch.object(P.Reads, "json", side_effect=AssertionError("opened")):
            stamps = P.task_stamps(self.pairs, text, [{"task_id": ids[8]}], reads)
        self.assertEqual(reads.stats, P.STAMPED_TASKS)  # 8 newest (the summary's one skipped), none after the DATE line
        self.assertEqual(sorted(stamps), sorted(ident[:8] for ident in ids[:3]))
        self.assertEqual(P.task_stamps(self.pairs, "", [], P.Reads()), {})

    def test_a_cached_summary_from_an_older_reader_is_read_again_for_its_denials(self):
        ident = "1a2b3c4d-aaaa-bbbb-cccc-000000000001"
        path = self.write(f"async/{ident}.json", {"task_id": ident, "pair_name": "scout", "status": "done",
                                                  "started_at": "2026-12-09T09:59:00", "finished_at": "2026-12-09T10:01:00",
                                                  "result": {"permission_denials": [{"tool_name": "Bash"}] * 2}})
        stat = path.stat()
        old = {"tasks": {path.name: {"mtime": str(stat.st_mtime_ns), "size": stat.st_size,
                                     "summary": {"task_id": ident, "pair": "scout", "status": "done"}}}}
        reader = {"_av_task_summary": lambda data: {"task_id": data["task_id"], "pair": data["pair_name"],
                                                    "status": data["status"], "started_at": data.get("started_at"),
                                                    "finished_at": data.get("finished_at")}}
        reads, saved = P.Reads(), {}
        self.assertEqual(P.task_by_id(self.pairs, ident, reads, reader, old, saved)["denials"], 2)
        self.assertEqual(reads.files, 1)
        # Its new summary then comes from the cache.
        reads = P.Reads()
        self.assertEqual(P.task_by_id(self.pairs, ident, reads, reader, saved, {})["denials"], 2)
        self.assertEqual(reads.files, 0)
        # task_stamps takes a held summary's own times, with no stat.
        text = f"[10:00:00] [send {ident}] go"
        reads = P.Reads()
        stamps = P.task_stamps(self.pairs, text, [], reads, saved, {})
        self.assertEqual(reads.stats, 0)
        self.assertEqual(stamps["1a2b3c4d"]["finished_at"], "2026-12-09T10:01:00")

    def test_a_finished_compaction_is_no_missing_reply(self):
        self.write("async/compact.json", {"task_id": "compact", "pair_name": "scout", "status": "done",
            "message": "/compact (steering: keep the test notes)", "finished_at": self.started,
            "result": {"pre_tokens": 150000, "post_tokens": 20000}})
        data = P.snapshot(self.home, expanded=["scout"])
        detail = data["rows"][0]["detail"]
        self.assertIsNone(detail["note"])
        self.assertNotIn("_compaction", detail)
        self.assertEqual([(item["kind"], item.get("start"), item.get("compaction")) for item in detail["conversation"]],
                         [("turn", "compaction", None), ("reply", None, True)])
        self.assertTrue(data["cache"]["tasks"]["compact.json"]["summary"]["compaction"])
        # A summary cached by an older reader (no flag): the task file says it.
        del data["cache"]["tasks"]["compact.json"]["summary"]["compaction"]
        detail = P.snapshot(self.home, expanded=["scout"], cache=data["cache"])["rows"][0]["detail"]
        self.assertIsNone(detail["note"])
        self.assertTrue(detail["conversation"][-1]["compaction"])

    def test_unreadable_log_still_shows_the_latest_reply(self):
        self.write("async/task.json", {"task_id": "task", "pair_name": "scout", "status": "done",
            "finished_at": self.started, "result": {"response": "Done"}})
        detail = P.snapshot(self.home, expanded=["scout"])["rows"][0]["detail"]
        self.assertEqual(detail["logs"], [])
        # 0.4.0: a latest task with no divider in view gets a turn of its own.
        self.assertEqual([(item["kind"], item.get("latest"), item["text"], item.get("task"))
                          for item in detail["conversation"]], [("turn", None, None, None), ("reply", True, None, None)])

    def test_conversation_log_read_is_bounded(self):
        # 0.4.0: backward in 256 KiB chunks, at most 1 MiB, stopping at 6 turn starts.
        self.write("registry.json", {"pairs": {"builder": {"backend": "claude"}}})
        self.write("async/task.json", {"task_id": "task", "pair_name": "builder", "status": "done",
            "finished_at": self.started, "result": {"response": "Done"}})
        log = self.pairs / "logs/builder/main.log"
        log.parent.mkdir(parents=True)
        filler = "".join(f"[09:00:00] [T-{i}] [tool_result] {'x' * 90}\n" for i in range(15000))  # ~1.6 MiB
        log.write_text("[08:59:59] [T-0] HEAD-MARKER\n" + filler, encoding="utf-8")
        window = P.log_window(log)
        self.assertEqual((window["read"], window["chunks"]), (P.LOG_READ, 4))
        self.assertEqual(window["start"], log.stat().st_size - P.LOG_READ)
        self.assertNotIn("HEAD-MARKER", window["text"])
        self.assertTrue(window["text"].startswith("[09:00:00] [T-"))  # the cut first line is dropped
        data = P.snapshot(self.home, expanded=["builder"])
        self.assertEqual(data["io"]["log_bytes"], P.LOG_READ)
        self.assertEqual(len(data["rows"][0]["detail"]["logs"]), P.LOG_LINES)
        # Six turn starts inside the newest chunk: one chunk is read.
        sends = "".join(f"[10:00:0{i}] [send {i}{i}{i}{i}-x] go\n[10:00:0{i}] === TURN SUCCESS (1ms) ===\n"
                        for i in range(6))
        log.write_text(filler + sends, encoding="utf-8")
        window = P.log_window(log)
        self.assertEqual((window["read"], window["chunks"]), (P.LOG_CHUNK, 1))
        # Five there and one further back: the read goes on until it holds six.
        log.write_text("[09:59:59] [send 9999-x] early\n" + "y" * (300 * 1024) + "\n" + sends[sends.index("[10:00:01]"):]
                       + filler[:100 * 1024], encoding="utf-8")
        window = P.log_window(log)
        self.assertEqual(window["chunks"], 2)
        self.assertIn("[send 9999-x]", window["text"])
        # A small log is read whole, from its first line.
        log.write_text("[10:00:00] [T-1] [tool_use] Read({})\n", encoding="utf-8")
        window = P.log_window(log)
        self.assertEqual((window["start"], window["chunks"], window["text"].splitlines()),
                         (0, 1, ["[10:00:00] [T-1] [tool_use] Read({})"]))
        self.assertIsNone(P.log_window(log.with_name("missing.log")))

    def test_log_reads_share_a_per_refresh_total(self):
        # LOG_TOTAL bounds main.log bytes across every expanded row; a row
        # whose read would pass it gets the "collapse another row" note.
        self.write("registry.json", {"pairs": {name: {"backend": "claude"} for name in ("alpha", "beta")}})
        for name, task in (("alpha", "11111111-a"), ("beta", "22222222-b")):
            self.write(f"async/{task}.json", {"task_id": task, "pair_name": name, "status": "done",
                "finished_at": self.started, "result": {"response": "Done"}})
            (self.pairs / f"logs/{name}").mkdir(parents=True)
        (self.pairs / "logs/alpha/main.log").write_text(
            "[10:00:00] [send 11111111-a] Go\n[10:00:01] [T-1] [tool_use] Read({})\n", encoding="utf-8")
        (self.pairs / "logs/beta/main.log").write_text(
            "".join(f"[09:00:00] [T-{i}] [tool_result] {'x' * 90}\n" for i in range(15000)), encoding="utf-8")
        with patch.object(P, "LOG_TOTAL", 512 * 1024):
            data = P.snapshot(self.home, expanded=["alpha", "beta"])
        rows = {row["name"]: row for row in data["rows"]}
        self.assertEqual([item["kind"] for item in rows["alpha"]["detail"]["conversation"]], ["turn", "send", "reply"])
        # The capped row keeps its latest reply, in a turn of its own.
        beta = rows["beta"]["detail"]
        self.assertEqual((beta["note"], beta["logs"], beta["reply"], beta["outcome"], beta["reply_interim"]),
                         ("Collapse another expanded row to load these details.", [], "Done", "done", False))
        self.assertEqual([(item["kind"], item.get("task"), item.get("latest")) for item in beta["conversation"]],
                         [("turn", "22222222", None), ("reply", None, True)])
        self.assertIsNotNone(beta["reply_at"])
        self.assertLessEqual(data["io"]["log_bytes"], 512 * 1024)
        # Nothing left: no read at all; an empty log is never capped.
        window = P.log_window(self.pairs / "logs/beta/main.log", limit=0)
        self.assertEqual((window["read"], window["capped"]), (0, True))
        self.assertFalse(P.log_window(self.pairs / "logs/beta/main.log", limit=4 * 1024 * 1024)["capped"])


def _parse(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc) if isinstance(value, str) else None


def _utc(hour, minute, second):
    """A task-file time (naive UTC) for 2026-12-09 at this LOCAL time."""
    return datetime(2026, 12, 9, hour, minute, second).astimezone(timezone.utc).replace(tzinfo=None).isoformat()


class ConversationTests(unittest.TestCase):
    """The 0.4.0 conversation builder on its own (no pair home)."""

    def window(self, lines, mtime=None):
        return {"text": "\n".join(lines) + "\n",
                "mtime": mtime if mtime is not None else datetime(2026, 12, 9, 12, 0).timestamp()}

    def build(self, lines, tasks=(), latest=None, reply=None, mtime=None):
        return P.conversation(self.window(lines, mtime), list(tasks), latest, reply, _parse)

    TURNS = ["[10:00:00] [send 11111111-a] First", "[10:00:01] [text] " + "w" * 400,
             "[10:00:02] === TURN SUCCESS (2000ms) ===",
             "[10:01:00] [send 66666666-b] Second", "[10:01:01] [text] Working on it.",
             '[10:01:02] [T-1] [tool_use] Bash({"command": "pytest"})']

    def test_latest_reply_placement(self):
        # Its own turn while a newer one runs: the final-text reply is replaced.
        latest = {"task_id": "11111111-a", "finished_at": _utc(10, 0, 3)}
        conv = self.build(self.TURNS, [latest], latest, "w" * 600)
        self.assertEqual([(item["kind"], item["turn"], item.get("latest")) for item in conv], [
            ("turn", 1, None), ("send", 1, None), ("reply", 1, True),
            ("turn", 2, None), ("send", 2, None), ("text", 2, None)])
        # No divider for it (a failed delivery writes no [send] line): a turn of
        # its own, before the first divider that started after it finished.
        latest = {"task_id": "99999999-c", "started_at": _utc(10, 0, 20), "finished_at": _utc(10, 0, 30),
                  "status": "failed"}
        conv = self.build(self.TURNS, [latest], latest, None)
        self.assertEqual([(item["kind"], item["turn"], item.get("latest")) for item in conv], [
            ("turn", 1, None), ("send", 1, None), ("reply", 1, False),
            ("turn", 2, None), ("reply", 2, True),
            ("turn", 3, None), ("send", 3, None), ("text", 3, None)])
        self.assertTrue(conv[2]["truncated"])  # the 400-char preview was hit
        self.assertEqual({key: conv[3][key] for key in ("start", "task", "at", "date")},
                         {"start": "send", "task": "99999999", "at": "10:00:20", "date": "2026-12-09"})
        # The latest reply's time is its task's finish, in local time.
        self.assertEqual((conv[4]["at"], conv[4]["date"]), ("10:00:30", "2026-12-09"))
        # Newer than every divider: last. A self-woken task's divider says so.
        latest = {"task_id": "77777777-d", "finished_at": _utc(10, 5, 0), "self_woken": True,
                  "continues_task": "66666666-b"}
        conv = self.build(self.TURNS, [latest], latest, "Done")
        self.assertEqual([(item["kind"], item["turn"]) for item in conv][-2:], [("turn", 3), ("reply", 3)])
        self.assertEqual((conv[-2]["start"], conv[-2]["task"], conv[-2]["continues"]),
                         ("self_woken", "77777777", "66666666"))
        # Items before the window's first divider are turn 0; no latest task, no reply item.
        conv = self.build(["[09:59:00] [text] Earlier words"] + self.TURNS[3:])
        self.assertEqual([(item["kind"], item["turn"]) for item in conv],
                         [("text", 0), ("turn", 1), ("send", 1), ("text", 1)])

    def test_latest_reply_drops_text_it_contains(self):
        lines = ["[10:00:00] [send 11111111-a] Go", "[10:00:01] [text] Part one", "of the answer.",
                 '[10:00:02] [T-1] [tool_use] Read({})', "[10:00:03] [text] Something else.",
                 '[10:00:04] [T-2] [tool_use] Read({})', "[10:00:05] === TURN SUCCESS (5ms) ==="]
        latest = {"task_id": "11111111-a", "finished_at": "2026-12-09T09:00:05"}
        conv = self.build(lines, [latest], latest, "Part one of the\nanswer. And more.")
        self.assertEqual([(item["kind"], item["text"]) for item in conv],
                         [("turn", None), ("send", "Go"), ("text", "Something else."), ("reply", None)])
        # A crashed latest turn (no reply readable) still gets its item, after the event.
        latest = dict(latest, status="failed", outcome="crashed")
        conv = self.build(lines[:4], [latest], latest, None)
        self.assertEqual([(item["kind"], item.get("label")) for item in conv][-2:], [("event", "crashed"), ("reply", None)])

    def test_dates_from_markers_and_wraps(self):
        lines = ["[23:58:00] [send 11111111-a] Before the marker",
                 "[00:00:01] === DATE 2026-12-10 ===",
                 "[00:00:02] [text] After it",
                 "[23:58:00] [text] Late that day",
                 "[00:01:00] [text] Past midnight, no marker",
                 "[09:00:00] === DATE 2026-12-20 ===",
                 "[09:00:00] [text] Bare marker",
                 "[2026-12-21 10:00:00] === RUNTIME START (pair=builder, model=opus) ===",
                 "[10:00:01] [text] Dated stamp",
                 # An older, undated marker with a date in its text sets none.
                 "[11:00:00] === BACKGROUND LOST (local_bash): runtime stopped 2026-12-22 ===",
                 "[11:00:01] [text] Still the stamp's day"]
        conv = self.build(lines)
        self.assertEqual([(item["kind"], item["date"]) for item in conv], [
            ("turn", "2026-12-09"), ("send", "2026-12-09"), ("text", "2026-12-10"), ("text", "2026-12-10"),
            ("text", "2026-12-11"), ("text", "2026-12-20"), ("text", "2026-12-21"), ("event", "2026-12-21"),
            ("text", "2026-12-21")])
        self.assertEqual(conv[7]["text"], "runtime stopped 2026-12-22")
        # The server's dated markers (date right after the kind): the first
        # date counts, and none reaches an event's text.
        conv = self.build(["[12:00:00] === DATE 2026-12-23 ===",
                           "[12:00:00] === RUNTIME START 2026-12-23 (pair=b, model=opus, cwd=C:/w 2025-03-01) ===",
                           "[12:00:01] [text] Started",
                           "[12:00:02] === BACKGROUND LOST 2026-12-23 (local_agent, local_bash): the runtime was stopped ===",
                           "[12:00:03] === SELF-WOKEN TURN (task 33333333) — the pair resumed on its own ===",
                           "[12:00:04] === SELF-WOKEN TURN FAILED: 2026-12-23 — the runtime exited ===",
                           "[12:00:05] === SELF-WOKEN TURN (task 44444444) — the pair resumed on its own ===",
                           "[12:00:06] === SELF-WOKEN TURN STOPPED: 2026-12-23 — runtime stopped or evicted ==="])
        self.assertEqual([(item["kind"], item["date"], item.get("label"), item["text"]) for item in conv
                          if item["kind"] != "turn"], [
            ("text", "2026-12-23", None, "Started"),
            ("event", "2026-12-23", "background lost", "the runtime was stopped"),
            ("event", "2026-12-23", "self-woken turn failed", "the runtime exited"),
            ("event", "2026-12-23", "self-woken turn stopped", "runtime stopped or evicted")])
        # A date inside a path is not a marker date: the mtime anchors these.
        conv = self.build(["[10:00:00] === RUNTIME START (pair=b, cwd=C:/w/2026-01-01) ===",
                           "[10:00:01] [text] Inferred day"])
        self.assertEqual(conv[0]["date"], "2026-12-09")

    def test_dates_inferred_from_the_log_mtime(self):
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="pane-conv-", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        log = Path(tmp.name) / "main.log"
        log.write_text("[22:00:00] [send 11111111-a] Evening\n[23:30:00] [text] Late\n[01:00:00] [text] After midnight\n",
                       encoding="utf-8")
        at = datetime(2026, 12, 9, 1, 30).timestamp()  # local time
        os.utime(log, (at, at))
        conv = P.conversation(P.log_window(log), [], None, None, _parse)
        self.assertEqual([item["date"] for item in conv], ["2026-12-08", "2026-12-08", "2026-12-08", "2026-12-09"])
        # A line stamped just before midnight, written (mtime) just after it.
        log.write_text("[23:59:58] [text] Edge\n", encoding="utf-8")
        at = datetime(2026, 12, 9, 0, 0, 2).timestamp()
        os.utime(log, (at, at))
        self.assertEqual(P.conversation(P.log_window(log), [], None, None, _parse)[0]["date"], "2026-12-08")

    def test_self_woken_divider_names_the_send_it_continues(self):
        line = ("[10:00:00] === SELF-WOKEN TURN (task 33333333) — the pair resumed on its own after background "
                "work completed; no pair_send behind this turn ===")
        task = {"task_id": "33333333-a", "self_woken": True, "continues_task": "22222222-bbbb-cccc"}
        self.assertEqual(self.build([line], [task])[0], {
            "kind": "turn", "turn": 1, "at": "10:00:00", "date": "2026-12-09", "text": None,
            "start": "self_woken", "task": "33333333", "continues": "22222222"})
        self.assertIsNone(self.build([line], [dict(task, continues_task=None)])[0]["continues"])
        self.assertIsNone(self.build([line])[0]["continues"])
        # The task summary keeps the new fields when the record has them, bounded.
        reader = {"_av_task_summary": lambda data: {"task_id": data.get("task_id"), "self_woken": True}}
        summary = P.summarize_task({"task_id": "t", "status": "done", "continues_task": "c" * 100,
                                    "woken_by": ["x" * 100] + [f"b{i}" for i in range(10)] + [5]}, "t.json", reader)
        self.assertEqual((len(summary["continues_task"]), len(summary["woken_by"]), len(summary["woken_by"][0])),
                         (64, 8, 64))
        summary = P.summarize_task({"task_id": "t", "status": "done"}, "t.json", reader)
        self.assertIsNone(summary["continues_task"])
        self.assertNotIn("woken_by", summary)
        reader = {"_av_task_summary": lambda data: {"task_id": data.get("task_id"), "self_woken": False}}
        self.assertNotIn("continues_task", P.summarize_task({"task_id": "t", "status": "done"}, "t.json", reader))

    def test_logs_are_the_pairs_own_tool_and_system_lines(self):
        lines = [f"[10:00:{i % 60:02}] [T-{i}] [tool_use] Read({{}})" for i in range(70)] + [
            "[10:02:00] [T-80] [-> sub-agent #3: coder] launching: Fix it",
            '[10:02:00] [T-80] [<- sub-agent #3 returned] [{"type": "text", "text": "Async agent launched successfully.',
            "[10:02:00] [T-80] [background launch: agent] runs past the end of this turn",
            "[10:02:01] [T-81] [background launch: bash] runs past the end of this turn",
            "[10:02:02] [T-82] [<- sub-agent #4 returned] done: the fix is in",
            "[10:02:03] [sub-agent #3] [T-83] [tool_use] Bash({})",
            "[10:02:03] [sub-agent] [system:task_started] local_bash b2: ls",
            "[10:02:04] [system:task_notification] task b1 completed: ok",
            "[10:02:05] [text] Words", "[10:02:05] [thinking] Hmm", "[10:02:05] [summary] Sum",
            "[10:02:06] [send 1-a] go", "[10:02:06] [steer 2-b] stop", "[10:02:06] [user] hi",
            "[10:02:07] === TURN SUCCESS (1ms) ===", "=== DATE 2026-12-10 ===",
            "[10:02:08] [T-84] [tool_result] grep output:",
            "[09:00:00] [text] quoted from another log",
            "[10:02:09] [error] stream disconnected"]
        logs = P.own_logs(P._entries("\n".join(lines)))
        self.assertEqual(len(logs), P.LOG_LINES)
        self.assertEqual(logs[0], "[10:00:16] [T-16] [tool_use] Read({})")  # 76 own lines: the newest 60
        self.assertEqual(logs[-6:], [
            "[10:02:00] [T-80] [-> sub-agent #3: coder] launching: Fix it",
            "[10:02:01] [T-81] [background launch: bash] runs past the end of this turn",
            "[10:02:02] [T-82] [<- sub-agent #4 returned] done: the fix is in",
            "[10:02:04] [system:task_notification] task b1 completed: ok",
            "[10:02:08] [T-84] [tool_result] grep output: / [09:00:00] [text] quoted from another log",
            "[10:02:09] [error] stream disconnected"])
        # The quoted log line inside the tool result is no conversation text.
        conv = self.build(lines)
        self.assertNotIn("quoted from another log", json.dumps(conv))
        # Lenient: an incoming peer message line (none is logged today).
        conv = self.build(['[10:00:00] [user] <cross-session-message from="uds:x" from-name="reviewer">',
                           "Looks good", "</cross-session-message>", "[10:00:01] [user] plain words"])
        self.assertEqual([(item["kind"], item["label"], item["text"]) for item in conv],
                         [("from_session", "reviewer", "Looks good")])
        # A long line is cut, not dropped.
        logs = P.own_logs(P._entries("[10:00:00] [T-1] [tool_result] " + "z" * 9000))
        self.assertEqual(len(logs[0]), P.LOG_LINE_CHARS + 1)

    def test_trim_keeps_the_latest_reply_and_its_divider(self):
        # A long running turn after the latest reply's turn: the newest 80
        # items would drop it; it and its divider stay, the rest are newest.
        # The running turn keeps its own divider too (0.4.1): without it the
        # pane drew that turn's texts under the turn before.
        running = [f"[10:{1 + i // 60:02}:{i % 60:02}] [text] step {i}" for i in range(100)]
        latest = {"task_id": "11111111-a", "finished_at": _utc(10, 0, 3)}
        conv = self.build(self.TURNS[:3] + ["[10:01:00] [send 66666666-b] Second"] + running, [latest], latest, "Done")
        self.assertEqual(len(conv), P.CONV_ITEMS)
        self.assertEqual([(item["kind"], item["turn"], item.get("latest")) for item in conv[:4]],
                         [("turn", 1, None), ("reply", 1, True), ("turn", 2, None), ("text", 2, None)])
        self.assertEqual((conv[3]["text"], conv[-1]["text"]), ("step 23", "step 99"))
        # Without a latest task the newest 80 are kept, the turn's divider first.
        conv = self.build(self.TURNS[:3] + ["[10:01:00] [send 66666666-b] Second"] + running)
        self.assertEqual((len(conv), conv[0]["kind"], conv[0]["task"], conv[1]["text"]),
                         (P.CONV_ITEMS, "turn", "66666666", "step 21"))

    def test_task_record_relabels_the_turns_end_event(self):
        def turn(end, outcome=None, woken=False):
            first = ("[10:00:00] === SELF-WOKEN TURN (task 11111111) — resumed ===" if woken
                     else "[10:00:00] [send 11111111-a] Go")
            task = {"task_id": "11111111-a", "status": outcome, "outcome": outcome} if outcome else None
            return [(item["label"], item["text"]) for item in self.build([first, end], [task] if task else [])
                    if item["kind"] == "event"]
        interrupted = "[10:00:05] === TURN ERROR_DURING_EXECUTION (5000ms) ==="
        # A soft interrupt: one "stopped", not "failed" then "stopped".
        self.assertEqual(turn(interrupted, "stopped"), [("stopped", None)])
        self.assertEqual(turn(interrupted, "orphaned"), [("orphaned", None)])
        self.assertEqual(turn(interrupted, "crashed"), [("crashed", None)])
        self.assertEqual(turn(interrupted, "failed"), [("failed", None)])
        self.assertEqual(turn(interrupted), [("failed", None)])
        self.assertEqual(turn("[10:00:05] === TURN FAILED: model at capacity ===", "failed"),
                         [("failed", "model at capacity")])
        self.assertEqual(turn("[10:00:05] === SELF-WOKEN TURN FAILED: 2026-12-09 — exited ===", "stopped", True),
                         [("self-woken turn stopped", "exited")])
        # No end line: the record adds the event.
        self.assertEqual(turn("[10:00:05] [text] Working", "stopped"), [("stopped", None)])

    def test_quoted_log_lines_stay_inside_their_entry(self):
        lines = ["[10:00:00] [send 11111111-a] Go",
                 "[10:00:01] [text] The log said:",
                 "[09:59:00] [send 22222222-b] quoted send",  # earlier, inside the 400-char text
                 "[09:59:01] [text] quoted text",
                 "[10:00:02] [thinking] Checking:",
                 "[09:58:00] [steer 0f0e-a] quoted steer",
                 '[10:00:03] [T-1] [tool_result] ok',
                 "[10:00:02] [send 33333333-c] Override",  # spawn-stamped override send: a real turn
                 "[10:00:04] [T-2] [tool_result] ok",
                 "[10:00:03] [steer 4444-d] Real steer",
                 "[10:00:05] [text] Short.",
                 "[10:00:05] === TURN SUCCESS (5ms) ==="]
        entries = P._entries("\n".join(lines))
        self.assertEqual([parts[0] for parts in entries], [lines[i] for i in (0, 1, 4, 6, 7, 8, 9, 10, 11)])
        conv = self.build(lines)
        self.assertEqual([item.get("task") for item in conv if item["kind"] == "turn"], ["11111111", "33333333"])
        self.assertEqual(conv[2]["text"], "The log said: / [09:59:00] [send 22222222-b] quoted send / "
                                          "[09:59:01] [text] quoted text")
        # A line that no longer fits the preview starts an entry, whatever its time.
        lines = ["[10:00:00] [text] " + "a" * 390, "[09:00:00] [send 55555555-e] after a full text"]
        self.assertEqual(len(P._entries("\n".join(lines))), 2)

    def test_send_failure_and_queue_lines(self):
        # Server lines of 2026-12-11: a one-shot send that ran and failed
        # follows its [send] line; pair_queue's edit / cancel join the
        # current turn. None of them is tool activity.
        lines = ["[10:00:00] [send 11111111-aaaa] Build it",
                 "[10:00:00] [queue-edit 22222222-bbbb] Then / the docs",
                 "[10:00:30] [error] send 11111111-aaaa failed: CLIError: fixture failure",
                 "[10:01:00] [queue-cancel 22222222-bbbb]",
                 "[10:02:00] [error] send 33333333-cccc failed: auto-killed after 5s",  # its [send] is cut off
                 "[10:03:00] [error] send untracked failed: no task id",
                 "[10:03:01] [error] stream disconnected"]
        latest = {"task_id": "33333333-cccc", "status": "failed", "outcome": "failed", "finished_at": _utc(10, 2, 0)}
        conv = self.build(lines, [latest], latest, None)
        self.assertEqual([(item["kind"], item["turn"], item.get("label"), item.get("task"), item["text"])
                          for item in conv], [
            ("turn", 1, None, "11111111", None), ("send", 1, None, None, "Build it"),
            ("event", 1, "queued send edited", "22222222", "Then / the docs"),
            ("event", 1, "failed", None, "CLIError: fixture failure"),
            ("event", 1, "queued send cancelled", "22222222", None),
            ("turn", 2, None, "33333333", None), ("event", 2, "failed", None, "auto-killed after 5s"),
            ("reply", 2, None, None, None),  # the latest task's own turn: no second divider or event
            ("turn", 3, None, None, None), ("event", 3, "failed", None, "no task id")])
        self.assertEqual(P.own_logs(P._entries("\n".join(lines))), ["[10:03:01] [error] stream disconnected"])

    def test_send_now_line_is_a_quiet_event_in_the_joined_turn(self):
        # runtime.queue_send_now_log_line (v0.31): the steer's [steer] line, then
        # [queue-send-now <task> -> <joined>]. Neither is tool activity.
        lines = ["[10:00:00] [send 11111111-aaaa] Build it",
                 "[10:00:05] [steer m-1] Also the docs",
                 "[10:00:05] [queue-send-now 22222222-bbbb -> 11111111-aaaa]",
                 '[10:00:06] [T-1] [tool_use] Bash({"command": "pytest"})']
        conv = self.build(lines)
        self.assertEqual([(item["kind"], item["turn"], item.get("label"), item.get("task"), item.get("into"), item["text"])
                          for item in conv], [
            ("turn", 1, None, "11111111", None, None), ("send", 1, None, None, None, "Build it"),
            ("steer", 1, None, None, None, "Also the docs"),
            ("event", 1, "queued send sent now", "22222222", "11111111", None)])
        self.assertEqual(P.own_logs(P._entries("\n".join(lines))), ['[10:00:06] [T-1] [tool_use] Bash({"command": "pytest"})'])

    def test_latest_task_skips_a_send_that_went_into_a_running_turn(self):
        older = {"task_id": "older", "status": "done", "finished_at": _utc(10, 0, 0)}
        sent = {"task_id": "sent", "status": "done", "finished_at": _utc(10, 5, 0), "sent_now_into": "joined"}
        self.assertIs(P.latest_task([older, sent], _parse), older)
        self.assertIsNone(P.latest_task([sent], _parse))

    def test_dates_in_the_servers_formats(self):
        # The lines as the server writes them (its main.log tests): a DATE line
        # opens every runtime start and precedes the first line after local
        # midnight; RUNTIME START, BACKGROUND LOST and SELF-WOKEN TURN <STATUS>
        # carry the date after the kind.
        console = "exit code 0xC000013A (console close, logoff or shutdown event)"
        lines = ["[23:59:58] [text] yesterday's line",
                 "[00:00:01] === DATE 2026-12-11 ===",
                 "[00:00:01] [text] today's first line",
                 "[09:00:00] === DATE 2026-12-11 ===",
                 "[09:00:00] === RUNTIME START 2026-12-11 (pair=builder, model=haiku, cwd=C:/w) ===",
                 "[09:00:05] === SELF-WOKEN TURN (task 44444444) — the pair resumed on its own after background "
                 "work completed; no pair_send behind this turn ===",
                 f"[09:01:00] === SELF-WOKEN TURN FAILED: 2026-12-11 — CRASHED: pair runtime exited mid "
                 f"self-woken turn ({console}) ===",
                 f"[09:01:00] === BACKGROUND LOST 2026-12-11 (local_bash): the pair's claude process exited "
                 f"({console}) — its background work died with it ===",
                 # A one-shot send logs once its process runs, stamped with its
                 # spawn time: after midnight's DATE line, it is the day before.
                 "[00:05:00] === DATE 2026-12-12 ===",
                 "[23:59:50] [send 55555555-eeee] spawned before midnight",
                 "[00:05:01] [text] after"]
        conv = self.build(lines)
        self.assertEqual([(item["kind"], item["date"], item.get("label"), item["text"]) for item in conv], [
            ("text", "2026-12-10", None, "yesterday's line"),
            ("text", "2026-12-11", None, "today's first line"),
            ("turn", "2026-12-11", None, None),
            ("event", "2026-12-11", "self-woken turn failed",
             f"CRASHED: pair runtime exited mid self-woken turn ({console})"),
            ("event", "2026-12-11", "background lost",
             f"the pair's claude process exited ({console}) — its background work died with it"),
            ("turn", "2026-12-11", None, None), ("send", "2026-12-11", None, "spawned before midnight"),
            ("text", "2026-12-12", None, "after")])

    def dividers(self, lines, sends):
        entries = P._entries("\n".join(lines), sends)
        tasks = [{"task_id": send + "-x"} for send in sends]
        conv = P.conversation(self.window(lines), tasks, None, None, _parse, entries)
        return [item["task"] for item in conv if item["kind"] == "turn"], conv

    def test_one_shot_send_lines_stamped_with_their_spawn_time(self):
        lines = ["[10:00:00] [send 11111111-a] First",
                 "[10:00:05] [text] Short note.",
                 "[10:00:01] [send 22222222-b] One-shot send, logged when its process ended",
                 "[10:00:06] [text] Another.",
                 "[10:00:02] [send 33333333-c] not one of this pair's tasks",
                 "[10:00:07] [T-1] [tool_result] ok",
                 "[10:00:03] [steer 4444-d] after a tool result"]
        # (b) No DATE marker (a pre-0.26 log): a [send] naming one of the
        # pair's tasks is real after any entry; an unknown one is quoted;
        # a send/steer after a tool result is real as before.
        tasks, conv = self.dividers(lines, ["11111111", "22222222"])
        self.assertEqual(tasks, ["11111111", "22222222"])
        self.assertIn("[10:00:02] [send 33333333-c]", json.dumps(conv))  # inside the text
        self.assertEqual(conv[-1]["kind"], "steer")
        # (a) After a DATE marker (0.26+ writes stamps when it writes): an
        # earlier-stamped send/steer inside an entry's span is quoted.
        tasks, conv = self.dividers(["[09:59:59] === DATE 2026-12-09 ==="] + lines, ["11111111", "22222222"])
        self.assertEqual(tasks, ["11111111"])
        self.assertFalse(any(item["kind"] == "steer" for item in conv))
        # 0.26 one-shot form: the stamp is the write time, the body starts
        # "(one-shot, started HH:MM:SS)". The start time is the divider's and
        # the send's time (the day before when started before midnight), and
        # the prefix leaves the text. Only that exact form counts.
        conv = self.build(["[00:05:00] === DATE 2026-12-12 ===",
                           "[00:05:00] [send 55555555-e] (one-shot, started 23:59:50) Build it",
                           "[00:06:00] [send 66666666-f] (one-shot, started 00:05:30) Test it",
                           "[00:07:00] [send 77777777-a] (spawned 00:06:30) Ship it"])
        self.assertEqual([(item["kind"], item["at"], item["date"], item["text"]) for item in conv], [
            ("turn", "23:59:50", "2026-12-11", None), ("send", "23:59:50", "2026-12-11", "Build it"),
            ("turn", "00:05:30", "2026-12-12", None), ("send", "00:05:30", "2026-12-12", "Test it"),
            ("turn", "00:07:00", "2026-12-12", None), ("send", "00:07:00", "2026-12-12", "(spawned 00:06:30) Ship it")])
        # A one-shot send stopped by pair_stop (the server's [stopped] line).
        conv = self.build(["[10:00:00] [send 11111111-a] Go",
                           "[10:00:09] [stopped] send 11111111-a stopped by pair_stop (its one-shot process had "
                           "already run to the end; the reply is kept on the task)"])
        self.assertEqual((conv[-1]["label"], conv[-1]["text"]),
                         ("stopped", "its one-shot process had already run to the end; the reply is kept on the task"))
        self.assertEqual(P.own_logs(P._entries("[10:00:09] [stopped] send 1-a stopped by pair_stop: boom")), [])

    def test_compactions(self):
        # pair_compact's task message is "/compact" or "/compact (steering: …)"
        # and it writes no [send] line; a /compact send (pair_invoke) does.
        latest = {"task_id": "88888888-b", "compaction": True, "finished_at": _utc(10, 5, 0)}
        conv = self.build(["[10:00:00] [send 77777777-a] /compact (steering: keep the test notes)",
                           "[10:00:30] === COMPACTED 150000 -> 20000 tokens (manual) ===",
                           "[10:01:00] === COMPACTED 150,000 -> 20,000 tokens (manual, codex app-server) ==="],
                          [latest], latest, None)
        self.assertEqual([(item["kind"], item.get("start") or item.get("label"), item["text"]) for item in conv], [
            ("turn", "compaction", None), ("send", None, "/compact (steering: keep the test notes)"),
            ("event", "compacted", "150000 → 20000 tokens (manual)"),
            ("event", "compacted", "150,000 → 20,000 tokens (manual, codex app-server)"),
            ("turn", "compaction", None), ("reply", None, None)])
        self.assertTrue(conv[-1]["compaction"])
        self.assertEqual(P.own_logs(P._entries("[10:00:30] === COMPACTED 1 -> 2 tokens (auto) ===")), [])

    def test_untracked_turns_have_no_task(self):
        conv = self.build(["[10:00:00] [send untracked] Hello",
                           "[10:01:00] === SELF-WOKEN TURN (task untracked) — the pair resumed on its own ==="])
        self.assertEqual([(item["kind"], item.get("task")) for item in conv],
                         [("turn", None), ("send", None), ("turn", None)])

    # The line shapes of a busy Claude pair's main.log (synthetic words).
    BUSY = ["[12:15:00] [send 11111111-a] Build the contract",
            "[12:15:02] [thinking] Planning the order",
            "[12:15:03] [text] Reading the spec first.",
            '[12:15:03] [T-1] [tool_use] Read({"file_path": "spec.md"})',
            "[12:15:04] [T-1] [tool_result] # Spec",
            "[12:15:05] [T-2] [-> sub-agent #5: scout] launching: Survey the tests",
            "[12:15:06] [sub-agent #5] [text] Scanning the test folder.",
            "[12:15:07] [sub-agent #5] [T-3] [tool_use] Grep({\"pattern\": \"def test_\"})",
            "[12:15:20] [text] Now writing the contract:",
            "- one entry per call", "- dated markers",
            '[12:15:21] [T-4] [tool_use] Write({"file_path": "contract.md"})',
            "[12:15:22] [T-4] [tool_result] ok",
            "[12:15:25] [sub-agent #5] [text] Found 12 tests.",
            "[12:15:31] [text] The contract is written.",
            "[12:15:31] [summary] The contract is written.",
            "[12:15:31] === TURN SUCCESS (31000ms) ==="]

    def test_mid_turn_texts_show_and_sub_agent_texts_do_not(self):
        latest = {"task_id": "11111111-a", "finished_at": _utc(12, 15, 32)}
        for tasks, reply in (((), None), ([latest], "The contract is written.")):
            conv = self.build(self.BUSY, tasks, tasks[0] if tasks else None, reply)
            said = [(item["kind"], item["text"]) for item in conv if item["kind"] in ("text", "reply")]
            self.assertEqual(said[:2], [("text", "Reading the spec first."),
                                        ("text", "Now writing the contract: / - one entry per call / - dated markers")])
            # The final text is the reply: the log's preview, or the task's reply in its place.
            self.assertEqual(said[2:], [("reply", None if tasks else "The contract is written.")])
            self.assertNotIn("Scanning", json.dumps(conv))
            self.assertNotIn("Found 12", json.dumps(conv))

    def test_latest_reply_keeps_text_folded_by_an_earlier_result_in_its_turn(self):
        # One task, two CLI results: the pair woke on its background work inside
        # the same turn. The first result's text is mid-turn output, not a
        # copy of the latest reply: before 0.4.1 every folded reply of the
        # latest turn was dropped.
        lines = self.BUSY[:5] + [
            "[12:15:10] [text] Waiting on the scout.",
            "[12:15:10] [summary] Waiting on the scout.",
            "[12:15:10] === TURN SUCCESS (10000ms) ===",
            "[12:16:00] [system:task_notification] task a1b2c3d4 completed: done",
            '[12:16:01] [T-9] [tool_use] Read({"file_path": "scout.md"})',
            "[12:16:02] [text] All done.", "[12:16:02] [summary] All done.",
            "[12:16:02] === TURN SUCCESS (1000ms) ==="]
        latest = {"task_id": "11111111-a", "finished_at": _utc(12, 16, 3)}
        conv = self.build(lines, [latest], latest, "All done.")
        self.assertEqual([(item["kind"], item["text"]) for item in conv if item["kind"] in ("text", "reply")],
                         [("text", "Reading the spec first."), ("reply", "Waiting on the scout."), ("reply", None)])
        self.assertTrue(conv[-1]["latest"])

    def test_denied_calls_in_tool_activity_and_on_the_turn_divider(self):
        lines = ["[12:00:00] [send 11111111-a] Ship it",
                 '[12:00:01] [T-1] [tool_use] Bash({"command": "git push origin main", "description": "Push"})',
                 "[12:00:01] [T-1] [tool_result ERR] This command requires approval",
                 '[12:00:02] [T-2] [tool_use] Bash({"command": "cd repo && git status"})',
                 "[12:00:02] [T-2] [tool_result ERR] This Bash command contains multiple operations. The following part requires approval: cd re",
                 '[12:00:03] [T-3] [tool_use] Read({"file_path": "a.py"})',
                 "[12:00:03] [T-3] [tool_result ERR] File does not exist.",
                 '[12:00:04] [sub-agent #2] [T-4] [tool_use] Bash({"command": "git grep x"})',
                 "[12:00:04] [sub-agent #2] [T-4] [tool_result ERR] PreToolUse:Bash hook error: guard: git grep is refused",
                 "[12:00:05] [T-5] [denied] Edit({\"file_path\": \"b.py\"}) — Permission for this action was denied",
                 "[12:00:06] === TURN SUCCESS (6000ms) ===",
                 "[12:01:00] [send 22222222-b] Again",
                 "[12:01:01] [T-6] [tool_result ERR] exit 1 failed"]
        logs = P.own_logs(P._entries("\n".join(lines)))
        # Each denied call is one line with its call; the call line it answered goes.
        self.assertEqual(logs, [
            '[12:00:01] [T-1] [denied] Bash({"command": "git push origin main", "description": "Push"}) — This command requires approval',
            '[12:00:02] [T-2] [denied] Bash({"command": "cd repo && git status"}) — This Bash command contains multiple '
            "operations. The following part requires approval: cd re",
            '[12:00:03] [T-3] [tool_use] Read({"file_path": "a.py"})',
            "[12:00:03] [T-3] [tool_result ERR] File does not exist.",
            "[12:00:05] [T-5] [denied] Edit({\"file_path\": \"b.py\"}) — Permission for this action was denied",
            "[12:01:01] [T-6] [tool_result ERR] exit 1 failed"])
        # The turn's divider counts its denials, the sub-agent's too; a turn with none has no count.
        conv = self.build(lines)
        dividers = [item for item in conv if item["kind"] == "turn"]
        self.assertEqual([item.get("denied") for item in dividers], [4, None])
        # The task record's count (the CLI's permission_denials) when higher.
        tasks = [{"task_id": "11111111-a", "denials": 6}, {"task_id": "22222222-b", "denials": 1}]
        conv = self.build(lines, tasks)
        self.assertEqual([item.get("denied") for item in conv if item["kind"] == "turn"], [6, 1])
        # A latest task with no divider in the window gets its record's count.
        latest = {"task_id": "33333333-c", "started_at": _utc(12, 2, 0), "finished_at": _utc(12, 3, 0), "denials": 2}
        conv = self.build(lines, [latest], latest, "Done")
        self.assertEqual([item.get("denied") for item in conv if item["kind"] == "turn"], [4, None, 2])
        # A sub-agent's own activity list marks its denials the same way.
        self.assertEqual(P._mark_denials([
            '[12:00:04] [toolu_01] [tool_use] Bash({"command": "rm -rf build"})',
            "[12:00:04] [toolu_01] [tool_result ERR] Claude requested permissions to write to build, but you haven't granted it yet."]),
            ['[12:00:04] [toolu_01] [denied] Bash({"command": "rm -rf build"}) — Claude requested permissions to write '
             "to build, but you haven't granted it yet."])
        # A call logged both ways (a dedicated line and its refused result) is one line and counts once.
        both = ["[12:00:00] [send 11111111-a] Ship it",
                '[12:00:01] [T-1] [tool_use] Bash({"command": "git push"})',
                "[12:00:01] [T-1] [tool_result ERR] This command requires approval",
                '[12:00:01] [T-1] [denied] Bash({"command": "git push"}) — blocked by policy',
                "[12:00:02] [denied] Write({\"file_path\": \"c.py\"})"]
        self.assertEqual(P.own_logs(P._entries("\n".join(both))), [
            '[12:00:01] [T-1] [denied] Bash({"command": "git push"}) — blocked by policy',
            "[12:00:02] [denied] Write({\"file_path\": \"c.py\"})"])
        self.assertEqual(self.build(both)[0]["denied"], 2)
        # The server's line (0.27+): written just before the turn's end line, with
        # " — reason: " when the CLI gave one and no tag when the call wasn't
        # logged. It merges into the call's own place, its reason without "reason: ".
        server = ["[12:00:00] [send 11111111-a] Ship it",
                  '[12:00:01] [T-1] [tool_use] Bash({"command": "git push origin main"})',
                  "[12:00:01] [T-1] [tool_result ERR] This command requires approval",
                  '[12:00:02] [T-2] [tool_use] Read({"file_path": "a.py"})',
                  "[12:00:02] [T-2] [tool_result] ok",
                  '[12:00:09] [T-1] [denied] Bash({"command": "git push origin main"}) — reason: This command requires approval',
                  '[12:00:09] [denied] Write({"file_path": "c.py"})',
                  "[12:00:09] === TURN SUCCESS (9000ms) ==="]
        denied_line = re.compile(r"^\[(\d\d:\d\d:\d\d)\] (?:\[(T-\d+)\] )?\[denied\] (\S+)\((.*?)\)(?: — reason: (.*))?$")
        self.assertTrue(all(denied_line.match(line) for line in server[5:7]))  # the fixtures are in its exact form
        self.assertEqual(P.own_logs(P._entries("\n".join(server))), [
            '[12:00:01] [T-1] [denied] Bash({"command": "git push origin main"}) — This command requires approval',
            '[12:00:02] [T-2] [tool_use] Read({"file_path": "a.py"})',
            "[12:00:02] [T-2] [tool_result] ok",
            '[12:00:09] [denied] Write({"file_path": "c.py"})'])
        self.assertEqual(P.denial('[T-1] [denied] Bash({"command": "x"}) — reason: blocked'),
                         ("T-1", 'Bash({"command": "x"})', "blocked"))
        self.assertEqual(self.build(server)[0]["denied"], 2)
        # The summary keeps the record's count only.
        reader = {"_av_task_summary": lambda data: {"task_id": data.get("task_id")}}
        summary = P.summarize_task({"task_id": "t", "status": "done", "result": {"permission_denials": [
            {"tool_name": "Bash", "tool_input": {"command": "x"}, "tool_use_id": "toolu_1"}] * 3}}, "t.json", reader)
        self.assertEqual(summary["denials"], 3)
        self.assertEqual(P.summarize_task({"task_id": "t", "status": "done", "result": {
            "permission_denials": []}}, "t.json", reader)["denials"], 0)
        self.assertEqual(P.summarize_task({"task_id": "t", "status": "failed"}, "t.json", reader)["denials"], 0)


    def test_send_divider_names_the_self_woken_turns_that_continued_it(self):
        send = "11111111-aaaa-bbbb-cccc-000000000001"
        lines = [f"[10:00:00] [send {send}] Review it", "[10:00:05] === TURN SUCCESS (5000ms) ===",
                 "[10:10:00] === SELF-WOKEN TURN (task 22222222) — the pair resumed on its own ===",
                 "[10:10:05] === TURN SUCCESS (5000ms) ==="]
        woken = [{"task_id": f"{n * 8}-x", "self_woken": True, "continues_task": send,
                  "started_at": _utc(10, 10 * int(n), 0)} for n in "2345"]
        # In the window, from its task summary.
        conv = self.build(lines, woken[:1])
        self.assertEqual(conv[0]["continued"], ["22222222"])
        self.assertNotIn("continued_count", conv[0])
        # Summaries of self-woken turns outside the window count too: three listed, then the count.
        conv = self.build(lines, woken)
        self.assertEqual((conv[0]["continued"], conv[0]["continued_count"]), (["22222222", "33333333", "44444444"], 4))
        # A send nothing continued says nothing.
        self.assertNotIn("continued", self.build(lines[:2])[0])

    def test_dates_before_any_marker_anchor_on_the_turns_task_records(self):
        # No DATE line; yesterday's turns in the afternoon, today's before that
        # time of day (a gap under 12 h of clock); the log written today.
        # Without anchors every line is dated today.
        lines = ["[15:02:11] [send 11111111-a] One", "[15:05:00] [text] Looking.",
                 '[15:05:01] [T-1] [tool_use] Read({})', "[15:10:00] === TURN SUCCESS (1ms) ===",
                 "[15:32:31] [send 22222222-b] Two", "[15:40:00] [text] Still on it.",
                 '[15:40:01] [T-2] [tool_use] Read({})', "[15:50:00] === TURN SUCCESS (1ms) ===",
                 "[14:10:36] [send 33333333-c] Three", "[14:12:00] [text] Today's words.",
                 '[14:12:01] [T-3] [tool_use] Read({})']
        mtime = datetime(2026, 12, 10, 14, 30).timestamp()

        def dates(tasks):
            return [(item["kind"], item["at"], item["date"]) for item in self.build(lines, tasks, mtime=mtime)
                    if item["kind"] in ("turn", "text")]
        self.assertEqual({date for _, _, date in dates([])}, {"2026-12-10"})
        utc = lambda day, h, m, s: datetime(2026, 12, day, h, m, s).astimezone(timezone.utc).replace(tzinfo=None).isoformat()
        tasks = [{"task_id": "11111111-a", "started_at": utc(9, 15, 2, 0), "finished_at": utc(9, 15, 10, 1)},
                 {"task_id": "22222222-b", "started_at": utc(9, 15, 30, 0), "finished_at": utc(9, 15, 50, 1)}]
        self.assertEqual(dates(tasks), [
            ("turn", "15:02:11", "2026-12-09"), ("text", "15:05:00", "2026-12-09"),
            ("turn", "15:32:31", "2026-12-09"), ("text", "15:40:00", "2026-12-09"),
            ("turn", "14:10:36", "2026-12-10"), ("text", "14:12:00", "2026-12-10")])
        # One anchor is enough: the day changes at the longest pause after it.
        self.assertEqual([date for _, _, date in dates(tasks[:1])],
                         ["2026-12-09", "2026-12-09", "2026-12-09", "2026-12-09", "2026-12-10", "2026-12-10"])
        # A record whose run the stamp does not fall in anchors nothing.
        wrong = [{"task_id": "22222222-b", "started_at": utc(9, 9, 0, 0), "finished_at": utc(9, 9, 5, 0)}]
        self.assertEqual({date for _, _, date in dates(wrong)}, {"2026-12-10"})
        # With no record in the summaries, a send's task file mtime anchors it
        # (task_stamps: a stat): the one date of the mtime's day and the day
        # before that puts the stamp within 12 h before the mtime.
        stamps = {"11111111": datetime(2026, 12, 9, 15, 10, 30).timestamp(),
                  "22222222": datetime(2026, 12, 9, 15, 51).timestamp()}
        conv = P.conversation(self.window(lines, mtime), [], None, None, _parse, stamps=stamps)
        self.assertEqual([item["date"] for item in conv if item["kind"] == "turn"],
                         ["2026-12-09", "2026-12-09", "2026-12-10"])
        self.assertEqual(P._stamp_anchor(23 * 3600, datetime(2026, 12, 10, 8, 0).timestamp()), datetime(2026, 12, 9).date())
        self.assertEqual(P._stamp_anchor(7 * 3600, datetime(2026, 12, 10, 8, 0).timestamp()), datetime(2026, 12, 10).date())
        # A file last written long after its send (here 18 h) anchors nothing.
        self.assertIsNone(P._stamp_anchor(15 * 3600, datetime(2026, 12, 10, 9, 0).timestamp()))
        # The log's creation date bounds the inference from below.
        window = dict(self.window(lines, mtime), born=datetime(2026, 12, 10, 0, 5).timestamp())
        conv = P.conversation(dict(window, text="[23:00:00] [text] Early\n[09:00:00] [text] Later\n"), [], None, None, _parse)
        self.assertEqual([item["date"] for item in conv], ["2026-12-10", "2026-12-10"])
        # ...but not a creation time equal to the last write: macOS lowers
        # st_birthtime to an mtime set before it (a restore, `cp -p`, a test's
        # os.utime; CI 2026-12-13), so it says nothing about when lines began.
        later = datetime(2026, 12, 10, 9, 30).timestamp()
        for born in (later, later - 1):
            conv = P.conversation(dict(window, mtime=later, born=born,
                                       text="[23:00:00] [text] Early\n[09:00:00] [text] Later\n"),
                                  [], None, None, _parse)
            self.assertEqual([item["date"] for item in conv], ["2026-12-09", "2026-12-10"])

    def test_an_anchor_past_the_first_marker_or_before_the_log_began_dates_nothing(self):
        # A task file rewritten later (pair_poll's continuation index) has an
        # mtime days after its send: an anchor after the first DATE line's
        # date, or after the log's last write with none, is dropped.
        lines = ["[15:02:11] [send 11111111-a] One", "[15:05:00] [text] Looking.",
                 '[15:05:01] [T-1] [tool_use] Read({})',
                 "[02:00:00] === DATE 2026-12-10 ===", "[02:00:01] [send 22222222-b] Two"]
        rewritten = {"11111111": datetime(2026, 12, 11, 15, 30).timestamp()}
        conv = P.conversation(self.window(lines, datetime(2026, 12, 10, 2, 5).timestamp()), [], None, None, _parse,
                              stamps=rewritten)
        self.assertEqual([item["date"] for item in conv if item["kind"] == "turn"], ["2026-12-09", "2026-12-10"])
        conv = P.conversation(self.window(lines[:3], datetime(2026, 12, 10, 16, 0).timestamp()), [], None, None, _parse,
                              stamps=rewritten)
        self.assertEqual(conv[0]["date"], "2026-12-10")
        # A record anchor before the log's creation date dates nothing either.
        utc = lambda day, h, m: datetime(2026, 12, day, h, m).astimezone(timezone.utc).replace(tzinfo=None).isoformat()
        task = {"task_id": "11111111-a", "started_at": utc(8, 15, 0), "finished_at": utc(8, 15, 10)}
        window = dict(self.window(lines[:3], datetime(2026, 12, 10, 16, 0).timestamp()),
                      born=datetime(2026, 12, 9, 0, 5).timestamp())
        self.assertEqual(P.conversation(window, [task], None, None, _parse)[0]["date"], "2026-12-10")
        # A summary the reader already holds dates it by its own times, not the file's mtime.
        held = {"11111111": {"task_id": "11111111-a", "started_at": utc(9, 15, 0), "finished_at": utc(9, 15, 10)}}
        conv = P.conversation(self.window(lines[:3], datetime(2026, 12, 10, 16, 0).timestamp()), [], None, None, _parse,
                              stamps=held)
        self.assertEqual(conv[0]["date"], "2026-12-09")

    def test_refusals_match_the_clis_words_at_the_start_and_an_interrupt_is_no_denial(self):
        lines = ["[12:00:00] [send 11111111-a] Run it",
                 '[12:00:01] [T-1] [tool_use] Bash({"command": "pytest"})',
                 "[12:00:02] [T-1] [tool_result ERR] exit 1 FAILED test_gate: the deploy requires approval from the owner",
                 '[12:00:03] [T-2] [tool_use] Bash({"command": "gh pr merge"})',
                 "[12:00:04] [T-2] [tool_result ERR] Exit code 1 / auto mode classifier said no in the fixture",
                 '[12:00:05] [T-3] [tool_use] Edit({"file_path": "a.py"})',
                 "[12:00:06] [T-3] [tool_result ERR] The user doesn't want to proceed with this tool use. The tool use was rejected",
                 "[12:00:07] === TURN ERROR_DURING_EXECUTION (7000ms) ===",
                 "[12:01:00] [send 22222222-b] Go on",
                 '[12:01:01] [T-4] [tool_use] Edit({"file_path": "b.py"})',
                 "[12:01:02] [T-4] [tool_result ERR] The user doesn't want to proceed with this tool use. The tool use was rejected",
                 '[12:01:03] [T-5] [tool_use] Read({"file_path": "b.py"})',
                 "[12:01:04] === TURN SUCCESS (4000ms) ==="]
        logs = P.own_logs(P._entries("\n".join(lines)))
        self.assertFalse(any("[denied]" in line for line in logs[:6]), logs)
        self.assertEqual(sum("[denied]" in line for line in logs), 1)
        self.assertIn("[T-4] [denied] Edit", "".join(logs))
        conv = self.build(lines)
        self.assertEqual([item.get("denied") for item in conv if item["kind"] == "turn"], [None, 1])
        # A record saying the second turn was stopped makes its refusal an interrupt too.
        conv = self.build(lines, [{"task_id": "22222222-b", "status": "stopped", "outcome": "stopped"}])
        self.assertEqual([item.get("denied") for item in conv if item["kind"] == "turn"], [None, None])
        # The CLI's refusal forms, whole or as the start of the result.
        for text in ("This command requires approval",
                     "This Bash command contains multiple operations. The following part requires approval: cd x",
                     "Claude requested permissions to read from x, but you haven't granted it yet.",
                     "Permission for this action was denied by the Claude Code auto mode classifier.",
                     "PreToolUse:Bash hook error: guard: refused",
                     "A variable in this command can't be checked before it runs",
                     "grep reads a file by a relative path after a cd in a compound command; which"):
            self.assertIsNotNone(P.denial(f"[T-9] [tool_result ERR] {text}"), text)
        for text in ("exit 1 This command requires approval", "File does not exist.",
                     "Get-ChildItem : Access to the path is denied."):
            self.assertIsNone(P.denial(f"[T-9] [tool_result ERR] {text}"), text)

    def test_latest_reply_drops_an_earlier_folded_reply_holding_its_words(self):
        # The task's reply was folded at an earlier result; a tool call and a
        # phantom result followed with no reply: that folded reply is the copy.
        lines = ["[10:00:00] [send 11111111-a] Go", "[10:00:01] [text] All done here.",
                 "[10:00:02] === TURN SUCCESS (2000ms) ===", '[10:00:03] [T-1] [tool_use] Read({})',
                 "[10:00:04] === SESSION INIT (model=m, tools=1) ===", "[10:00:04] === TURN SUCCESS (9ms) ==="]
        latest = {"task_id": "11111111-a", "finished_at": _utc(10, 0, 5)}
        conv = self.build(lines, [latest], latest, "All done here.")
        self.assertEqual([(item["kind"], item.get("latest")) for item in conv], [("turn", None), ("send", None), ("reply", True)])


class ItemTextTests(unittest.TestCase):
    """0.5.0: an older conversation item's full text, read when the pane opens it."""

    SEND = "Build the parser contract.\n" + "It handles nested quotes and escapes. " * 20 + "\nThen report."
    REPLY = "The contract is written. " * 40 + "Tests pass."
    EARLIER = "First I read the spec; " * 30 + "then I began."
    STEER = "Also cover the unicode escapes. " * 80 + "That is all."

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="pane-item-", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.pairs = self.home / "pairs"
        (self.pairs / "async").mkdir(parents=True)
        (self.pairs / "registry.json").write_text(json.dumps({"pairs": {
            "scout": {"backend": "claude", "cwd": "/fixture", "session_id": "thread"}}}), encoding="utf-8")

    def task(self, task_id, pair="scout", **extra):
        data = {"task_id": task_id, "pair_name": pair, "status": "completed", "message": self.SEND + (
            "\n\n<claude-squared-note>Reply via the pair tools.</claude-squared-note>"),
            "result": {"response": self.REPLY, "earlier_responses": [{"response": self.EARLIER}]}}
        data.update(extra)
        (self.pairs / "async" / f"{task_id}.json").write_text(json.dumps(data), encoding="utf-8")

    def transcript(self, *records):
        path = self.home / "projects/-fixture/thread.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

    def conv(self):
        # main.log as the server writes it: a send's 300-character preview,
        # [text] lines' first 400 characters, a steer's first 2000.
        sys.path.insert(0, str(ROOT / "src"))
        from claude_squared.runtime import _log_preview, SEND_PREVIEW_CHARS, STEER_LOG_CHARS
        self.assertEqual((SEND_PREVIEW_CHARS, STEER_LOG_CHARS), (P.SEND_LOG_CAP, P.STEER_LOG_CAP))
        lines = [f"[10:00:00] [send 1a2b3c4d-0000-4000-8000-000000000001] {_log_preview(self.SEND, SEND_PREVIEW_CHARS)}",
                 f"[10:00:01] [text] {self.EARLIER[:400]}",
                 f"[10:00:02] [steer m-1] {_log_preview(self.STEER, STEER_LOG_CHARS)}",
                 "[10:00:03] [steer m-2] Short steer",
                 "[10:00:04] [text] Short narration",
                 '[10:00:05] [T-1] [tool_use] Bash({"command": "pytest"})',
                 f"[10:00:06] [text] {self.REPLY[:400]}",
                 "[10:00:07] === TURN SUCCESS (2000ms) ===",
                 "[10:01:00] [send 5e6f7a8b-0000-4000-8000-000000000002] A short send"]
        window = {"text": "\n".join(lines) + "\n", "mtime": datetime(2026, 12, 9, 12, 0).timestamp()}
        return P.conversation(window, [], None, None, _parse)

    def test_cut_items_are_marked_with_their_turns_task_and_short_ones_are_not(self):
        conv = self.conv()
        marked = [(item["kind"], item.get("more"), item.get("ref")) for item in conv if item["kind"] != "turn"]
        self.assertEqual(marked, [("send", True, "1a2b3c4d"), ("text", True, "1a2b3c4d"), ("steer", True, "1a2b3c4d"),
                                  ("steer", None, None), ("text", None, None), ("reply", True, "1a2b3c4d"),
                                  ("send", None, None)])

    def test_full_text_from_the_task_record(self):
        self.task("1a2b3c4d-0000-4000-8000-000000000001")
        conv = self.conv()
        send, earlier, reply = (next(item for item in conv if item["kind"] == kind and item.get("more"))
                                for kind in ("send", "text", "reply"))
        got = P.item_text(self.home, "scout", "send", send["ref"], send["text"])
        # The send's message without the server's trailing note.
        self.assertEqual(got, {"text": self.SEND, "source": "task"})
        self.assertEqual(P.item_text(self.home, "scout", "reply", reply["ref"], reply["text"]),
                         {"text": self.REPLY, "source": "task"})
        # Mid-turn text the task kept as an earlier reply.
        self.assertEqual(P.item_text(self.home, "scout", "text", earlier["ref"], earlier["text"]),
                         {"text": self.EARLIER, "source": "task"})

    def test_another_pairs_task_or_a_different_text_is_not_taken(self):
        self.task("1a2b3c4d-0000-4000-8000-000000000001", pair="other")
        send = next(item for item in self.conv() if item["kind"] == "send")
        got = P.item_text(self.home, "scout", "send", send["ref"], send["text"])
        self.assertIsNone(got["text"])
        self.assertIn("only a preview was logged", got["note"])
        self.task("1a2b3c4d-0000-4000-8000-000000000001", message="Something else entirely. " * 20)
        self.assertIsNone(P.item_text(self.home, "scout", "send", send["ref"], send["text"])["text"])

    def test_full_text_from_the_transcript_when_the_task_has_none(self):
        steer = next(item for item in self.conv() if item["kind"] == "steer" and item.get("more"))
        said = lambda role, text: {"type": role, "message": {"role": role, "content": [{"type": "text", "text": text}]}}
        self.transcript(said("user", self.STEER[:100]),  # a shorter message with the same start: not it
                        said("user", self.STEER + "\n\n<claude-squared-note>x</claude-squared-note>"),
                        said("assistant", self.STEER + " (quoted back)"),  # the other role: not it
                        {"type": "user", "message": {"role": "user", "content": [
                            {"type": "tool_result", "tool_use_id": "t", "content": self.STEER}]}})
        self.assertEqual(P.item_text(self.home, "scout", "steer", steer["ref"], steer["text"]),
                         {"text": self.STEER, "source": "transcript"})

    def test_nothing_found_says_why_and_bad_requests_read_nothing(self):
        steer = next(item for item in self.conv() if item["kind"] == "steer" and item.get("more"))
        got = P.item_text(self.home, "scout", "steer", steer["ref"], steer["text"])
        self.assertIsNone(got["text"])
        self.assertIn("only a preview was logged, and transcript unavailable", got["note"])
        self.transcript({"type": "user", "message": {"role": "user", "content": "Unrelated"}})
        self.assertIn("isn't in its task record or the part of the transcript", P.item_text(
            self.home, "scout", "steer", steer["ref"], steer["text"])["note"])
        for args in (("../x", "send", None, "text"), ("scout", "event", None, "text"), ("scout", "send", None, " "),
                     ("scout", "send", "../../x", "Some text")):
            self.assertIsNone(P.item_text(self.home, *args)["text"], args)

    def test_a_long_text_is_clipped_and_the_request_goes_through_stdin(self):
        self.task("1a2b3c4d-0000-4000-8000-000000000001", message=self.SEND + "x" * (P.ITEM_CHARS + 50))
        send = next(item for item in self.conv() if item["kind"] == "send")
        request = json.dumps({"item": {"pair": "scout", "kind": "send", "ref": send["ref"], "text": send["text"]}})
        out = subprocess.run([sys.executable, "-B", str(ROOT / "mods/pairs-pane/read_pairs.py"), "--home", str(self.home)],
                             input=request.encode("utf-8"), capture_output=True, check=True)
        got = json.loads(out.stdout)["item"]
        self.assertEqual(got["source"], "task")
        self.assertTrue(got["text"].startswith(self.SEND[:100]))
        self.assertTrue(got["text"].endswith(f"… ({len(self.SEND) + P.ITEM_CHARS + 50 - P.ITEM_CHARS:,} more characters)"))


if __name__ == "__main__":
    unittest.main()
