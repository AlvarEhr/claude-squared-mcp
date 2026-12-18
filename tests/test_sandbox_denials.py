"""v0.31: a Codex command the OS refused inside the sandbox (an OS
permission error on a write) is shown as "sandbox blocked a write to
<path>" with a hint, apart from approval and guardian denials, which keep
"retry needs the USER's explicit authorization" — in pair_send/pair_poll,
the continuation lines, pair_status, wait.py, the hook notice and the Codex
callback. Offline, no model calls, all package state in a fresh home."""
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

    def block(self, cmd, output):
        return CX.sandbox_block(self.spec, cmd, output, CX._OS_DENIED_RE.search(output))

    def test_git_lock_in_a_protected_folder(self):
        b = self.block("git worktree add ../y", LOCK)
        self.assertEqual((b["kind"], b["path"]), ("sandbox", "C:/work/repo/.git/worktrees/x/ORIG_HEAD.lock"))
        self.assertEqual(b["reason"], "sandbox blocked a write to C:/work/repo/.git/worktrees/x/ORIG_HEAD.lock")
        self.assertIn("keeps .git, .codex and .agents read-only", b["hint"])

    def test_powershell_write_outside_and_inside_the_writable_folders(self):
        b = self.block("Set-Content C:/other/out.txt x", PS_WRITE)
        self.assertEqual(b["reason"], "sandbox blocked a write to C:\\other\\out.txt")
        self.assertEqual(b["hint"], "outside the pair's writable folders: add it with extra_dirs")
        inside = str(Path(HOME.name) / "shared" / "f.txt")
        b = self.block("Set-Content f.txt x", f"Set-Content : Access to the path '{inside}' is denied.")
        self.assertIn("inside the pair's writable folders", b["hint"])

    def test_other_tools_name_their_path(self):
        for cmd, output, path, what in (
                ("touch /etc/x", "touch: cannot touch '/etc/x': Permission denied", "/etc/x", "a write"),
                ("mkdir zz", "mkdir: cannot create directory ‘/opt/zz’: Permission denied", "/opt/zz", "a write"),
                ("python w.py", "PermissionError: [Errno 13] Permission denied: '/srv/o.txt'", "/srv/o.txt",
                 "access"),
                ("bash run.sh", "bash: ./run.sh: Permission denied", "./run.sh", "access"),
                ("Get-Content k", "Get-Content : Access to the path 'C:\\s\\k' is denied.", "C:\\s\\k", "access")):
            with self.subTest(cmd=cmd):
                b = self.block(cmd, output)
                self.assertEqual(b["path"], path)
                self.assertEqual(b["reason"], f"sandbox blocked {what} to {path}")

    def test_no_path(self):
        b = self.block("cmd /c x", "Access is denied.")
        self.assertIsNone(b["path"])
        self.assertEqual(b["reason"], "sandbox blocked access (OS permission error)")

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


class DisplayTests(unittest.TestCase):
    SANDBOX = PermissionDenial(tool_name="exec", tool_input={"command": "git worktree add ../y",
                                                             "detail": "Permission denied"},
                               kind="sandbox", path="C:/r/.git/x.lock", reason="sandbox blocked a write to C:/r/.git/x.lock",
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
        self.assertIn("⛔ the Codex sandbox blocked 1 write(s) (an OS permission error, not an approval) — "
                      "keep-out hint:", out)
        self.assertIn("exec: git worktree add ../y — sandbox blocked a write to C:/r/.git/x.lock", out)
        only = S._fmt_send_result(self.result(self.SANDBOX))
        self.assertNotIn(AUTH, only)
        self.assertNotIn("PAIR HANDOFF", only)

    def test_verbose_reply_explains_the_sandbox_apart(self):
        out = S._fmt_send_result(self.result(self.SANDBOX), verbose=True)
        self.assertIn("• sandbox: the Codex sandbox blocked 1 write(s)", out)
        self.assertIn("no authorization or approval would let it through", out)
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
        self.assertIn(f"⛔ in the latest task {state.task_id[:8]} [done], the Codex sandbox blocked 1 write(s)", status)
        script = W.install_wait_script(Path(HOME.name) / f"wait-{uuid.uuid4().hex[:8]}.py")
        ns = runpy.run_path(str(script))
        view = {"window_turns": [{"task_id": state.task_id, "kind": "send", "status": "done",
                                  "ended_at": "2026-12-18T00:00:00Z"}]}
        summary = ns["_summary"](self.name, view, [], time.time(), "2026-12-18T00:00:00Z", "idle")
        self.assertIn(f"blocked actions: 1 — {AUTH}:", summary)
        self.assertIn("sandbox blocks: the Codex sandbox blocked 1 write(s)", summary)
        notice = H._notice(R.pairs_dir(), self.name, 0, "", ns)
        self.assertIn(f"⛔ 1 blocked action(s); {AUTH}: guardian-review", notice)
        self.assertIn("⛔ the Codex sandbox blocked 1 write(s) (an OS permission error, not an approval) — "
                      "keep-out hint: exec: git worktree add ../y — sandbox blocked a write to C:/r/.git/x.lock",
                      notice)
        text = N._notice({"id": "n1", "pair": self.name, "tasks": [state.task_id]}, [state], {}, "")
        self.assertIn("(1 blocked action(s); pair_poll lists them)", text)
        self.assertIn("(1 blocked by the Codex sandbox, not approvals: no authorization needed", text)


if __name__ == "__main__":
    unittest.main()
