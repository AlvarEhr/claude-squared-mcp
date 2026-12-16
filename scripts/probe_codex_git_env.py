"""Manager-run Windows probe. Two fresh app-servers, one low-effort Luna turn each.

Run python scripts/probe_codex_git_env.py from a signed-in checkout. The raw
command output includes all GIT_CONFIG_* values. Review before sharing.
No global or repository Git config changes.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]
from appserver_smoke_cleanup import probe_directory, remove_probe_thread


# Both sessions run the same command. Capture what actually reached the
# shell, including any entries Codex added or replaced at launch.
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


def configure(config, cwd, extra, *, inject):
    env = config.thread.setdefault("shell_environment_policy", {}).setdefault("set", {})
    if any(key.upper() == "GIT_CONFIG_COUNT" for key in env):
        raise RuntimeError("The generated config already sets GIT_CONFIG_COUNT")
    if inject:
        env.update(GIT_CONFIG_COUNT="3",
                   GIT_CONFIG_KEY_0="core.excludesFile", GIT_CONFIG_VALUE_0="",
                   GIT_CONFIG_KEY_1="safe.directory", GIT_CONFIG_VALUE_1=cwd.as_posix(),
                   GIT_CONFIG_KEY_2="safe.directory", GIT_CONFIG_VALUE_2=extra.as_posix())
    return config


def session(cwd, extra, *, inject):
    from claude_squared import codex_appserver as app, runtime
    from claude_squared.models import PairSpec

    label = "configured" if inject else "control"
    print(f"\n=== {label} session ===", flush=True)
    spec = PairSpec(name="git-probe-" + label, session_id="pending", backend="codex", model="luna",
                    effort="low", cwd=str(cwd), extra_dirs=[str(extra)], permission_mode="workspace")
    config = configure(app.build_config(spec, new=True), cwd, extra, inject=inject)
    turn = app.Turn(None, "create", 300)
    created = None
    try:
        with patch.object(app, "build_config", return_value=config), \
                app.AppServerAdapter()._operation(spec, turn, new=True) as rt:
            created = rt.spec
            print("Codex", rt.version, config.options["model"], "cwd", cwd, "extra", extra, flush=True)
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
    markers = ("cwd status exit=", "safe.directory exit=", "excludesFile exit=", "extra status exit=", "PROBE_DONE")
    return (reply.get("status") == "completed" and len(outputs) == 1
            and all(marker in outputs[0] for marker in markers))


def run(root):
    from claude_squared.adapters import codex

    if "GIT_CONFIG_COUNT" in os.environ or codex._git_env_conflict({}):
        raise RuntimeError("GIT_CONFIG_COUNT is already in use. Run in a clean environment.")
    cwd, extra = repositories(root)
    control = session(cwd, extra, inject=False)
    configured = session(cwd, extra, inject=True)
    return control and configured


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
