"""v0.31: a Codex command the OS refused inside the sandbox (an OS
permission error) is shown as "sandbox blocked access to <path>". On a
pair that can write it gets a hint by path and is listed apart from
approval and guardian denials, which keep "retry needs the USER's explicit
authorization"; on a read-only or plan pair it stays with them (more
access is the user's decision) — in pair_send/pair_poll, the continuation
lines, pair_status, wait.py, the hook notice and the Codex callback.
Offline, no model calls, all package state in a fresh home."""
import os
from pathlib import Path
import runpy
import sys
import tempfile
import time
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = ROOT / ".test-homes"
SCRATCH.mkdir(exist_ok=True)
HOME = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="sandbox-denials-", ignore_cleanup_errors=True)
# Isolation BEFORE importing the package: the import runs an orphan sweep.
os.environ["CLAUDE_HOME"] = str(Path(HOME.name) / "claude")
os.environ["CODEX_HOME"] = str(Path(HOME.name) / "codex")
os.environ.pop("CLAUDE_CONFIG_DIR", None)
sys.path.insert(0, str(ROOT / "src"))
from claude_squared import _auto_watch as H  # noqa: E402
from claude_squared import _wait_script as W  # noqa: E402
from claude_squared import activity as AV  # noqa: E402
from claude_squared import async_tasks as A  # noqa: E402
from claude_squared import completion as N  # noqa: E402
from claude_squared import registry as R  # noqa: E402
from claude_squared import server as S  # noqa: E402
from claude_squared.adapters import codex as CX  # noqa: E402
from claude_squared.models import AsyncTaskState, PairSpec, PermissionDenial, SendResult  # noqa: E402

AUTH = "retry needs the USER's explicit authorization"
LOCK = "fatal: Unable to create 'C:/work/repo/.git/worktrees/x/ORIG_HEAD.lock': Permission denied"
PS_WRITE = "Set-Content : Access to the path 'C:\\other\\out.txt' is denied."


def tool(value):
    return getattr(value, "fn", value)


def command(cmd, output):
    return {"type": "item.completed", "item": {"type": "command_execution", "command": cmd,
                                               "exit_code": 1, "status": "failed", "aggregated_output": output}}


MSG = {"type": "item.completed", "item": {"type": "agent_message", "text": "Done."}}
TURN = {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}}


class ClassifyTests(unittest.TestCase):
    def setUp(self):
        self.spec = PairSpec(name="p-" + uuid.uuid4().hex[:6], session_id=str(uuid.uuid4()), backend="codex",
                             model="gpt-5.5", cwd=str(Path(HOME.name) / "repo-wt-x"),
                             extra_dirs=[str(Path(HOME.name) / "shared")])

    def block(self, output, level="workspace"):
        return CX.sandbox_block(self.spec, output, CX._OS_DENIED_RE.search(output), level)

    def test_git_lock_in_a_protected_folder(self):
        b = self.block(LOCK)
        self.assertEqual((b["kind"], b["path"]), ("sandbox", "C:/work/repo/.git/worktrees/x/ORIG_HEAD.lock"))
        self.assertEqual(b["reason"], "sandbox blocked access to C:/work/repo/.git/worktrees/x/ORIG_HEAD.lock")
        self.assertIn("keeps .git, .codex and .agents read-only", b["hint"])
        self.assertIn("permission_mode='auto'", b["hint"])

    def test_outside_and_inside_the_writable_folders(self):
        # An absolute path outside the cwd on this OS ("C:\\other" is relative on POSIX).
        outside = "C:\\other\\out.txt" if os.name == "nt" else "/other/out.txt"
        b = self.block(f"Set-Content : Access to the path '{outside}' is denied.")
        self.assertEqual(b["reason"], f"sandbox blocked access to {outside}")
        # Hedged (round 2): the block may have been a read.
        self.assertEqual(b["hint"], "outside the pair's writable folders: if it was a write, add the folder "
                                    "with extra_dirs; a refused read there is the OS's own permission")
        inside = str(Path(HOME.name) / "shared" / "f.txt")
        b = self.block(f"Set-Content : Access to the path '{inside}' is denied.")
        self.assertIn("inside the pair's writable folders", b["hint"])

    def test_every_block_reads_access_whatever_the_command(self):
        # 0.31 review: no write-vs-read guess (".lock" reads, git read forms,
        # compound commands all fooled it).
        for output in ("Get-Content : Access to the path 'C:\\r\\Cargo.lock' is denied.",
                       "touch: cannot touch '/etc/x': Permission denied"):
            with self.subTest(output=output):
                self.assertTrue(self.block(output)["reason"].startswith("sandbox blocked access to "))

    def test_paths_by_tool(self):
        for output, path in (
                ("touch: cannot touch '/etc/x': Permission denied", "/etc/x"),
                ("mkdir: cannot create directory \u2018/opt/zz\u2019: Permission denied", "/opt/zz"),
                ("PermissionError: [Errno 13] Permission denied: '/srv/o.txt'", "/srv/o.txt"),
                ("PermissionError: [Errno 1] Operation not permitted: '/srv/a b'", "/srv/a b"),
                ("bash: ./run.sh: Permission denied", "./run.sh"),
                ("/usr/bin/bash: line 3: /opt/a b: Permission denied", "/opt/a b"),
                ("error: open C:\\Program Files\\x\\y.txt: Permission denied", "C:\\Program Files\\x\\y.txt"),
                ("error: could not lock config file C:/u/.gitconfig: Permission denied", "C:/u/.gitconfig"),
                ("Get-Content : Access to the path 'C:\\s\\k' is denied.", "C:\\s\\k")):
            with self.subTest(output=output):
                b = self.block(output)
                self.assertEqual(b["path"], path)
                self.assertEqual(b["reason"], f"sandbox blocked access to {path}")

    def test_the_path_comes_from_the_line_that_matched(self):
        output = "first: Permission denied\nlater: cannot touch '/elsewhere/x': Permission denied"
        b = self.block(output)
        self.assertIsNone(b["path"])

    def test_no_path(self):
        b = self.block("Access is denied.")
        self.assertIsNone(b["path"])
        self.assertEqual(b["reason"], "sandbox blocked access (OS permission error)")
        self.assertIn("add it with extra_dirs", b["hint"])

    def test_read_only_and_plan_pairs_are_the_users_decision(self):
        inside = str(Path(HOME.name) / "repo-wt-x" / "notes.md")
        for level in ("read-only", "plan"):
            with self.subTest(level=level):
                b = self.block(f"Set-Content : Access to the path '{inside}' is denied.", level)
                self.assertEqual(b["kind"], "read-only")
                self.assertEqual(b["reason"], f"sandbox blocked access to {inside} (read-only pair)")
                self.assertIn("giving it more access is the USER's decision", b["hint"])
                self.assertNotIn("writable folders", b["hint"])
                self.assertNotIn("extra_dirs", b["hint"])
                self.assertFalse(AV.denial_is_sandbox(dict(b, tool_name="exec",
                                                           tool_input={"command": "x", "detail": "d"})))

    def test_exec_result_labels_os_errors_and_keeps_router_denials_as_authorization(self):
        res = CX.CodexAdapter()._build_send_result(  # noqa: SLF001
            self.spec, [command("git worktree add ../y", LOCK), MSG, TURN],
            "ERROR codex_core::tools::router: error=patch rejected: writing outside of the project; rejected by "
            "user approval settings\n", 0, 1, time.time(), model_used="gpt-5.5", permission_level="workspace")
        by_kind = {d.kind: d for d in res.permission_denials}
        self.assertEqual(set(by_kind), {None, "sandbox"})
        self.assertEqual(by_kind["sandbox"].tool_input["detail"], "Permission denied")
        self.assertIn("ORIG_HEAD.lock", by_kind["sandbox"].reason)
        self.assertEqual(by_kind[None].tool_name, "apply_patch")

    def test_a_read_only_result_reads_as_a_handoff(self):
        res = CX.CodexAdapter()._build_send_result(  # noqa: SLF001
            self.spec, [command("Set-Content x", PS_WRITE), MSG, TURN], "", 0, 1, time.time(),
            model_used="gpt-5.5", permission_level="read-only")
        out = S._fmt_send_result(res)
        self.assertIn(f"⛔ PAIR HANDOFF: 1 blocked action(s); {AUTH}", out)
        self.assertIn("(read-only pair)", out)
        self.assertNotIn("the Codex sandbox blocked", out)
        verbose = S._fmt_send_result(res, verbose=True)
        self.assertNotIn("• sandbox:", verbose)
        self.assertIn("To retry, the USER must explicitly authorize", verbose)
        # Round 2: extra_dirs is dropped at read-only; the remedy is a level change.
        self.assertIn(f"pair_update('{self.spec.name}', permission_mode='workspace')", verbose)
        self.assertNotIn("adds writable roots", verbose)

    def test_relative_paths_stay_whole_and_earlier_slash_words_dont_win(self):
        b = self.block("error: unable to create file src/foo.txt: Permission denied")
        self.assertEqual(b["path"], "src/foo.txt")
        self.assertIn("inside the pair's writable folders", b["hint"])  # resolved against the cwd
        self.assertEqual(self.block("read/write failed for /data/x: Permission denied")["path"], "/data/x")
        self.assertEqual(self.block("error: open C:\\Program Files\\x\\y.txt: Permission denied")["path"],
                         "C:\\Program Files\\x\\y.txt")

    def test_no_path_read_only_reason_has_one_parenthetical(self):
        self.assertEqual(self.block("Access is denied.", "read-only")["reason"],
                         "sandbox blocked access (OS permission error, read-only pair)")

    def test_no_sandbox_means_no_sandbox_block(self):
        spec = self.spec.model_copy(update={"backend_options": {"sandbox": "danger-full-access"}})
        res = CX.CodexAdapter()._build_send_result(  # noqa: SLF001
            spec, [command("Set-Content x", PS_WRITE), MSG, TURN], "", 0, 1, time.time(),
            model_used="gpt-5.5", permission_level="workspace")
        self.assertEqual(res.permission_denials, [])
        res = CX.CodexAdapter()._build_send_result(  # noqa: SLF001
            self.spec, [command("Set-Content x", PS_WRITE), MSG, TURN], "", 0, 1, time.time(),
            model_used="gpt-5.5", permission_level="workspace")
        self.assertEqual([d.kind for d in res.permission_denials], ["sandbox"])


class DisplayTests(unittest.TestCase):
    SANDBOX = PermissionDenial(tool_name="exec", tool_input={"command": "git worktree add ../y",
                                                             "detail": "Permission denied"},
                               kind="sandbox", path="C:/r/.git/x.lock", reason="sandbox blocked access to C:/r/.git/x.lock",
                               hint="keep-out hint")
    GUARDIAN = PermissionDenial(tool_name="guardian-review", tool_input={"rationale": "too risky"})

    def setUp(self):
        self.name = "sd-" + uuid.uuid4().hex[:6]
        R.add_pair(PairSpec(name=self.name, session_id=str(uuid.uuid4()), backend="codex", model="gpt-5.5",
                            cwd=str(Path(HOME.name))))

    def result(self, *denials):
        return SendResult(name=self.name, session_id="s", response="Done.", model_used="m", cost_usd=0,
                          duration_ms=1, backend="codex", permission_denials=list(denials))

    def task(self, *denials):
        now = __import__("datetime").datetime.utcnow()
        state = AsyncTaskState(task_id=str(uuid.uuid4()), pair_name=self.name, message="go", status="done",
                               started_at=now, finished_at=now, owner_pid=os.getpid(),
                               result=self.result(*denials))
        A._save(state)
        return state

    def test_send_result_splits_the_groups(self):
        out = S._fmt_send_result(self.result(self.SANDBOX, self.GUARDIAN))
        self.assertIn(f"⛔ PAIR HANDOFF: 1 blocked action(s); {AUTH}", out)
        self.assertIn("⛔ the Codex sandbox blocked 1 action(s) (an OS permission error, not an approval) — "
                      "keep-out hint:", out)
        self.assertIn("exec: git worktree add ../y — sandbox blocked access to C:/r/.git/x.lock", out)
        only = S._fmt_send_result(self.result(self.SANDBOX))
        self.assertNotIn(AUTH, only)
        self.assertNotIn("PAIR HANDOFF", only)

    def test_verbose_reply_explains_the_sandbox_apart(self):
        out = S._fmt_send_result(self.result(self.SANDBOX), verbose=True)
        self.assertIn("• sandbox: the Codex sandbox blocked 1 action(s)", out)
        self.assertIn("no approval was asked or refused", out)
        self.assertIn("raising the level is the USER's decision", out)
        self.assertNotIn("To retry, the USER must explicitly authorize", out)

    def test_old_record_with_an_os_error_counts_as_a_sandbox_block(self):
        old = {"tool_name": "exec", "tool_input": {"command": "Set-Content x", "detail": "Access to the path 'x' is denied"}}
        self.assertTrue(AV.denial_is_sandbox(old))
        self.assertIn("sandbox blocked the command (OS permission error)", AV.denial_lines([old])[0])
        self.assertFalse(AV.denial_is_sandbox({"tool_name": "exec", "tool_input": {"detail": "approval denied"}}))
        self.assertFalse(AV.denial_is_sandbox({"tool_name": "commandExecution", "tool_input": {"detail": "x"},
                                               "reason": "Codex approval request declined"}))

    def test_pair_status_wait_hook_and_callback(self):
        state = self.task(self.SANDBOX, self.GUARDIAN)
        status = tool(S.pair_status)(self.name)
        self.assertIn(f"⛔ 1 blocked action(s) in the latest task {state.task_id[:8]} [done]; {AUTH}", status)
        self.assertIn(f"⛔ in the latest task {state.task_id[:8]} [done], the Codex sandbox blocked 1 action(s)", status)
        script = W.install_wait_script(Path(HOME.name) / f"wait-{uuid.uuid4().hex[:8]}.py")
        ns = runpy.run_path(str(script))
        view = {"window_turns": [{"task_id": state.task_id, "kind": "send", "status": "done",
                                  "ended_at": "2026-12-18T00:00:00Z"}]}
        summary = ns["_summary"](self.name, view, [], time.time(), "2026-12-18T00:00:00Z", "idle")
        self.assertIn(f"blocked actions: 1 — {AUTH}:", summary)
        self.assertIn("sandbox blocks: the Codex sandbox blocked 1 action(s)", summary)
        notice = H._notice(R.pairs_dir(), self.name, 0, "", ns)
        self.assertIn(f"⛔ 1 blocked action(s); {AUTH}: guardian-review", notice)
        self.assertIn("⛔ the Codex sandbox blocked 1 action(s) (an OS permission error, not an approval) — "
                      "keep-out hint: exec: git worktree add ../y — sandbox blocked access to C:/r/.git/x.lock",
                      notice)
        text = N._notice({"id": "n1", "pair": self.name, "tasks": [state.task_id]}, [state], {}, "")
        self.assertIn("(1 blocked action(s); pair_poll lists them)", text)
        self.assertIn("(1 blocked by the Codex sandbox, not approvals: no authorization needed", text)


if __name__ == "__main__":
    unittest.main()
