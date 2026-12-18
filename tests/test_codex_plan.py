"""v0.31: the Codex account's last-seen plan usage (codex_plan) — stored
from the exec rollout and the app-server, shown by pair_status and
pair_list for Codex pairs, a warning on Codex sends at 85% or above.
Offline, no model calls, all package state in a fresh home."""
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = ROOT / ".test-homes"
SCRATCH.mkdir(exist_ok=True)
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="plan-", ignore_cleanup_errors=True)
# Isolation BEFORE importing the package: the import runs an orphan sweep.
os.environ["CLAUDE_HOME"] = str(Path(HOME.name) / "claude")
os.environ["CODEX_HOME"] = str(Path(HOME.name) / "codex")
os.environ.pop("CLAUDE_CONFIG_DIR", None)
sys.path.insert(0, str(ROOT / "src"))
from claude_squared import async_tasks as A  # noqa: E402
from claude_squared import codex_plan as P  # noqa: E402
from claude_squared import manager_messages as MM  # noqa: E402
from claude_squared import registry as R  # noqa: E402
from claude_squared import server as S  # noqa: E402
from claude_squared.adapters import codex as CX  # noqa: E402
from claude_squared.models import PairSpec, SendResult  # noqa: E402

WEEK = 10080
NOW = 1_797_000_000.0  # 2026-12-11, before the resets below


def tool(value):
    return getattr(value, "fn", value)


def exec_limits(used, mins=WEEK, resets=NOW + 4 * 86400, **extra):
    """A rollout's ``rate_limits`` as codex-cli 0.177 writes it (2026-12-18)."""
    return dict({"limit_id": "codex", "limit_name": None, "secondary": None, "plan_type": "prolite",
                 "rate_limit_reached_type": None,
                 "primary": {"used_percent": used, "window_minutes": mins, "resets_at": resets}}, **extra)


class StoreTests(unittest.TestCase):
    def setUp(self):
        P.path().unlink(missing_ok=True)
        P._recent.clear()

    def test_exec_figure_reads_back_with_its_age(self):
        P.record(exec_limits(90.0), camel=False, seen_at=NOW - 7200)
        when = datetime.fromtimestamp(NOW + 4 * 86400).strftime("%b %d %H:%M")
        self.assertEqual(P.summary(NOW), f"Codex plan: 90% of 7-day limit, resets {when}, seen 2 h ago")

    def test_rollout_timestamp_dates_the_figure(self):
        iso = datetime.fromtimestamp(NOW - 600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123Z")
        P.record(exec_limits(10.0), camel=False, seen_at=iso)
        self.assertTrue(P.summary(NOW).endswith("seen 10 min ago"), P.summary(NOW))

    def test_app_server_shape_and_both_windows_longest_first(self):
        P.record({"primary": {"usedPercent": 19, "windowDurationMins": 300},
                  "secondary": {"usedPercent": 40.4, "windowDurationMins": WEEK}}, camel=True, seen_at=NOW)
        self.assertEqual(P.summary(NOW), "Codex plan: 40% of 7-day limit; 19% of 5h limit, seen just now")

    def test_an_older_figure_never_replaces_a_newer_one(self):
        P.record(exec_limits(50.0), camel=False, seen_at=NOW)
        P.record(exec_limits(20.0), camel=False, seen_at=NOW - 60)
        self.assertIn("50% of 7-day", P.summary(NOW))
        P.record(exec_limits(55.0), camel=False, seen_at=NOW + 1)
        self.assertIn("55% of 7-day", P.summary(NOW + 1))

    def test_unchanged_figure_is_not_rewritten_on_every_update(self):
        P.record(exec_limits(50.0), camel=False, seen_at=NOW)
        with patch.object(P.os, "replace") as replace:
            P.record(exec_limits(50.0), camel=False, seen_at=NOW + 10)
            replace.assert_not_called()
            P.record(exec_limits(51.0), camel=False, seen_at=NOW + 20)
            replace.assert_called_once()

    def test_warning_threshold_and_a_passed_reset(self):
        P.record(exec_limits(84.0), camel=False, seen_at=NOW)
        self.assertIsNone(P.warning(NOW))
        P.record(exec_limits(85.0), camel=False, seen_at=NOW + 1)
        self.assertIn("⚠ Codex plan usage is high: 85% of 7-day limit", P.warning(NOW + 1))
        self.assertIn("the send was not blocked", P.warning(NOW + 1))
        later = NOW + 5 * 86400
        self.assertIsNone(P.warning(later))
        self.assertIn("reset since", P.summary(later))

    def test_reached_limit_is_named(self):
        P.record(exec_limits(100.0, rate_limit_reached_type="primary"), camel=False, seen_at=NOW)
        self.assertIn("LIMIT REACHED (primary)", P.summary(NOW))

    def test_junk_is_ignored_and_never_raises(self):
        for junk in (None, "x", {}, {"primary": None}, {"primary": {"used_percent": "high"}}):
            P.record(junk, camel=False)
        self.assertIsNone(P.summary())
        P.path().parent.mkdir(parents=True, exist_ok=True)
        P.path().write_text("{broken", encoding="utf-8")
        self.assertIsNone(P.summary())
        self.assertIsNone(P.warning())

    def test_odd_times_never_break_summary_or_warning(self):
        # 0.31 review: an out-of-range resets_at made fromtimestamp raise
        # (OSError on Windows), which took pair_list and pair_status down.
        P.record(exec_limits(90.0, resets=1e300), camel=False, seen_at=NOW)
        self.assertIn("90% of 7-day limit, seen", P.summary(NOW))
        self.assertNotIn("resets", P.summary(NOW))
        P.path().write_text(json.dumps({"buckets": {"codex": {"seen_at": NOW, "windows": [
            {"used_percent": 90, "window_minutes": "x", "resets_at": -5},
            {"used_percent": True, "window_minutes": 300, "resets_at": 1e300}]}}}), encoding="utf-8")
        self.assertEqual(P.summary(NOW), "Codex plan: 90% of limit, seen just now")
        self.assertIn("90% of limit", P.warning(NOW))
        with patch.object(P, "_summary", side_effect=OSError("boom")), \
                patch.object(P, "_warning", side_effect=ValueError("boom")):
            self.assertIsNone(P.summary(NOW))
            self.assertIsNone(P.warning(NOW))

    def test_record_runs_under_a_file_lock_and_skips_when_busy(self):
        P.record(exec_limits(10.0), camel=False, seen_at=NOW)
        lock = P.FileLock(str(P.path()) + ".lock")
        with lock, patch.object(P, "_LOCK_TIMEOUT_S", 0.05):
            P._recent.clear()
            P.record(exec_limits(20.0), camel=False, seen_at=NOW + 10)  # skipped, never raises
        self.assertIn("10% of 7-day", P.summary(NOW + 10))
        P.record(exec_limits(20.0), camel=False, seen_at=NOW + 10)
        self.assertIn("20% of 7-day", P.summary(NOW + 10))

    def test_replace_retries_while_a_reader_holds_the_file(self):
        calls = []
        real = P.os.replace

        def flaky(src, dst):
            calls.append(dst)
            if len(calls) < 3:
                raise PermissionError("in use")
            real(src, dst)

        with patch.object(P.os, "replace", flaky), patch.object(P.time, "sleep"):
            P.record(exec_limits(33.0), camel=False, seen_at=NOW)
        self.assertEqual(len(calls), 3)
        self.assertIn("33% of 7-day", P.summary(NOW))

    def test_rollout_record_carries_its_timestamp(self):
        rollout = Path(HOME.name) / f"rollout-{uuid.uuid4().hex}.jsonl"
        line = {"timestamp": "2026-12-18T11:31:48.841Z", "type": "event_msg",
                "payload": {"type": "token_count", "info": None, "rate_limits": exec_limits(93.0)}}
        rollout.write_text(json.dumps(line) + "\n", encoding="utf-8")
        record = CX.read_last_token_count_record(rollout)
        self.assertEqual(record["timestamp"], "2026-12-18T11:31:48.841Z")
        self.assertEqual(CX.read_last_token_count(rollout), line["payload"])


class FakeAdapter:
    def send(self, current, message, **kwargs):
        return SendResult(name=current.name, session_id=current.session_id, response="ok",
                          model_used="m", cost_usd=0, duration_ms=1)


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        P.path().unlink(missing_ok=True)
        P._recent.clear()
        cwd = Path(HOME.name) / "work"
        cwd.mkdir(exist_ok=True)
        tag = uuid.uuid4().hex[:6]
        self.codex, self.claude = f"cx-{tag}", f"cl-{tag}"
        R.add_pair(PairSpec(name=self.codex, session_id=str(uuid.uuid4()), cwd=str(cwd), backend="codex",
                            model="gpt-5.5"))
        R.add_pair(PairSpec(name=self.claude, session_id=str(uuid.uuid4()), cwd=str(cwd)))
        self.stack.enter_context(patch.object(S, "_adapter_for", return_value=FakeAdapter()))
        self.stack.enter_context(patch.object(S.runtime_mod, "registry", return_value=SimpleNamespace(
            get_or_none=lambda name: None, evict=lambda *a, **k: [])))
        self.stack.enter_context(patch.object(MM, "manager_peer", return_value=None))

    def tearDown(self):
        for name in (self.codex, self.claude):
            for tid in A.list_running_task_ids_for_pair(name):
                A.wait_for_task(tid, 5)

    def test_status_and_list_show_the_account_figure_once(self):
        self.assertNotIn("Codex plan", tool(S.pair_list)())
        P.record(exec_limits(90.0, resets=time.time() + 86400), camel=False)
        listing = tool(S.pair_list)(prefix=self.codex[:3])
        self.assertEqual(listing.count("Codex plan: 90% of 7-day limit"), 1, listing)
        self.assertIn("(account-wide: every Codex pair)", listing)
        self.assertNotIn("Codex plan", tool(S.pair_list)(prefix=self.claude))
        self.assertIn("  Codex plan: 90% of 7-day limit", tool(S.pair_status)(self.codex))
        self.assertNotIn("Codex plan", tool(S.pair_status)(self.claude))

    def test_codex_sends_warn_at_85_percent_and_are_not_blocked(self):
        P.record(exec_limits(88.0, resets=time.time() + 86400), camel=False)
        out = tool(S.pair_send_async)(self.codex, "go")
        self.assertIn("Async task:", out)
        self.assertIn("⚠ Codex plan usage is high: 88% of 7-day limit", out)
        self.assertNotIn("Codex plan", tool(S.pair_send_async)(self.claude, "go"))
        P._recent.clear()
        P.record(exec_limits(40.0, resets=time.time() + 86400), camel=False, seen_at=time.time() + 1)
        self.assertNotIn("Codex plan", tool(S.pair_send_async)(self.codex, "go"))

    def test_the_warning_is_computed_before_the_send_starts_and_cannot_fail_it(self):
        # 0.31 review: computed after start_task, a raising warning made a
        # running send read as an error a manager might resend.
        seen = []

        def spy():
            seen.append(len(A.list_running_task_ids_for_pair(self.codex)))
            raise RuntimeError("boom")

        with patch.object(S.codex_plan, "warning", spy):
            out = tool(S.pair_send_async)(self.codex, "go")
            self.assertIn("Async task:", out)
            self.assertNotIn("boom", out)
        self.assertEqual(seen, [0])


if __name__ == "__main__":
    unittest.main()
