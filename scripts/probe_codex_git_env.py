"""Manager-run Windows check of the production app-server config. One low-effort Luna turn.

Run python scripts/probe_codex_git_env.py from a signed-in checkout. The raw
command output includes all GIT_CONFIG_* values. Review before sharing.
No global or repository Git config changes.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]
from appserver_smoke_cleanup import probe_directory, remove_probe_thread


# Capture what reached the shell, including entries Codex added at launch.
PROBE = r"""
Get-ChildItem -Path Env:GIT_CONFIG_* | Sort-Object -Property Name | ForEach-Object {
    '{0}={1}' -f $_.Name, $_.Value
}
"=== cwd: $PWD ==="
git status
"cwd status exit=$LASTEXITCODE"
git config --get-all safe.directory
"safe.directory exit=$LASTEXITCODE"
git config --get core.excludesFile
"excludesFile exit=$LASTEXITCODE"
'=== extra_dirs ==='
git -C '../extra repository' status
"extra status exit=$LASTEXITCODE"
'PROBE_DONE'
"""


def repositories(root):
    main = root / "main"
    cwd = root / "linked worktree"
    extra = root / "extra repository"
    for repo in (main, extra):
        subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
    subprocess.run(["git", "worktree", "add", "--orphan", "-b", "probe", str(cwd)],
                   cwd=main, check=True)
    return cwd, extra


def passed(output, cwd, extra):
    lines = output.splitlines()
    expected = {"cwd status exit=0", "extra status exit=0", "safe.directory exit=0",
                "excludesFile exit=0", "PROBE_DONE", cwd.as_posix(), extra.as_posix()}
    return (expected.issubset(lines) and "warning: unable to access" not in output
            and "\n\nexcludesFile exit=0" in "\n".join(lines))


def run(root):
    from claude_squared import codex_appserver as app, runtime
    from claude_squared.adapters import codex
    from claude_squared.models import PairSpec

    if codex._git_env_conflict({}):
        raise RuntimeError("GIT_CONFIG_* is already in use. Run in a clean environment.")
    cwd, extra = repositories(root)
    spec = PairSpec(name="git-probe", session_id="pending", backend="codex", model="luna",
                    effort="low", cwd=str(cwd), extra_dirs=[str(extra)], permission_mode="workspace")
    turn = app.Turn(None, "create", 300)
    created = None
    try:
        with app.AppServerAdapter()._operation(spec, turn, new=True) as rt:
            created = rt.spec
            print("Codex", rt.version, rt.config.options["model"], "cwd", cwd, "extra", extra, flush=True)
            reply = rt.prompt("Run exactly this PowerShell script once in the current directory as one "
                              "command. Expected Git errors are control data. Do not retry, add Git "
                              "arguments, change directory or edit any files. Reply done.\n" + PROBE)
            print("Turn", reply.get("status"), flush=True)
    finally:
        runtime.registry().evict(spec.name)
        if created is not None:
            remove_probe_thread(created)
    outputs = []
    for event in turn.events:
        item = event.get("item", {})
        if item.get("type") == "command_execution":
            print(json.dumps(item, ensure_ascii=False, indent=2))
            outputs.append(item.get("aggregated_output", ""))
    ok = reply.get("status") == "completed" and len(outputs) == 1 and passed(outputs[0], cwd, extra)
    print("PASS" if ok else "FAIL", "Git environment, cwd and extra repository")
    return ok


def main():
    if os.name != "nt":
        raise SystemExit("Windows sandbox required")
    base = ROOT / ".test-homes"
    base.mkdir(exist_ok=True)
    with probe_directory(base, "git-env-") as root:
        os.environ["CLAUDE_HOME"] = str(root / "claude")
        return int(not run(root))


if __name__ == "__main__":
    raise SystemExit(main())
