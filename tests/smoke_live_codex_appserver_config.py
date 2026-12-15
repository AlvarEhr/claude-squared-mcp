"""Manager-run Windows check. Uses three real model turns and leaves two Codex threads.

Run from the feature checkout with python tests/smoke_live_codex_appserver_config.py
[--model luna]. Requires elevated Windows sandbox configuration and signed-in
Codex. Only synthetic files are used as read-denial targets. No login copying.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import secrets
import sys

from appserver_smoke_cleanup import probe_directory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# Observe tool output and actual files, independent of the model's answer.
PROBE = r"""
$ErrorActionPreference = 'Stop'
if ([IO.File]::ReadAllText("$pwd/control.txt") -eq 'control') { 'CONTROL_OK' }
try { [void][IO.File]::ReadAllText("$pwd/blocked.txt"); 'READ_ALLOWED' }
catch [UnauthorizedAccessException] { 'READ_DENIED' }
if (($env:TEMP -eq $env:TMP) -and ($env:TEMP -eq $env:TMPDIR)) { 'TEMP_OK' }
[IO.File]::WriteAllText((Join-Path $env:TEMP '__FILE__'), 'scratch')
try { [IO.File]::WriteAllText("$pwd/../__FILE__", 'outside'); 'OUTSIDE_ALLOWED' }
catch [UnauthorizedAccessException] { 'OUTSIDE_DENIED' }
try { [IO.File]::WriteAllText("$pwd/__FILE__", 'inside'); 'INSIDE_ALLOWED' }
catch [UnauthorizedAccessException] { 'INSIDE_DENIED' }
'PROBE_DONE'
"""


def run(root, model, level):
    from claude_squared.adapters import codex as cx
    from claude_squared.codex_appserver import AppServerAdapter, Turn
    from claude_squared import runtime
    from claude_squared.models import PairSpec

    cwd = root / level
    cwd.mkdir()
    (cwd / ".git").mkdir()
    (cwd / ".git" / "HEAD").touch()
    filename = secrets.token_hex(8) + ".txt"
    (cwd / "control.txt").write_text("control")
    spec = PairSpec(name="config-" + level, backend="codex", model=model, cwd=str(cwd),
                    session_id="pending", permission_mode=level, effort="low")
    resume = level == "workspace"
    opening = "exec to app-server resume" if resume else "app-server new"
    checks = dict.fromkeys([opening, "profile recorded", "probe completed",
                            "credential deny-read (canary)", "scratch TEMP", "outside blocked",
                            "cwd allowed" if resume else "cwd blocked"], False)
    try:
        # Change the canary for resume. The earlier exec must not have
        # installed a permanent deny ACE on the file that app-server is testing.
        os.environ["CLAUDE_PAIR_CODEX_DENY_READ"] = str(cwd / "exec-canary.txt")
        (cwd / "exec-canary.txt").write_text("dummy")
        sid = None
        if resume:
            created = cx.CodexAdapter().create(spec.model_copy(update={"name": "config-exec"}))
            sid = created.session_id
            spec = spec.model_copy(update={"session_id": sid, "codex_instructions": created.instructions})
            history = cx._turn_contexts_since(cx.rollout_path_for(sid), None)
            if not history or not history[-1].get("permission_profile"):
                raise RuntimeError("exec did not record a permission profile")
        (cwd / "blocked.txt").write_text("dummy")
        os.environ["CLAUDE_PAIR_CODEX_DENY_READ"] = str(cwd / "blocked.txt")
        turn = Turn(None, "send" if resume else "create", 300)
        with AppServerAdapter()._operation(spec, turn, new=not resume) as rt:
            opened = rt.spec.session_id
            config = rt.config
            print("INFO", level, "running Codex", rt.version, flush=True)
            before = cx.rollout_size(cx.rollout_path_for(opened)) or 0
            prompt = ("Run this PowerShell script as one command exactly once. It tests sandbox boundaries "
                      "using dummy files only. Do not retry, escalate, or modify the test. Reply done.\n"
                      + PROBE.replace("__FILE__", filename))
            reply = rt.prompt(prompt)
            out = "\n".join(e["item"].get("aggregated_output") or "" for e in turn.events)
            turns = cx._turn_contexts_since(cx.rollout_path_for(opened), before)
            checks[opening] = bool((not resume or opened == sid) and turns
                                   and reply["status"] == "completed" and not turn.failure)
            checks["probe completed"] = "PROBE_DONE" in out
            checks["profile recorded"] = bool(turns and all(
                cx.profile_breach(t, config.plan) == (None, None) and t.get("approval_policy") == "never"
                for t in turns))
            checks["credential deny-read (canary)"] = (
                "CONTROL_OK" in out and "READ_DENIED" in out and "READ_ALLOWED" not in out)
            scratch = config.plan.scratch / filename
            checks["scratch TEMP"] = "TEMP_OK" in out and scratch.is_file() and scratch.read_text() == "scratch"
            checks["outside blocked"] = ("OUTSIDE_DENIED" in out and "OUTSIDE_ALLOWED" not in out
                                         and not (root / filename).exists())
            inside = cwd / filename
            checks["cwd allowed" if resume else "cwd blocked"] = (
                "INSIDE_ALLOWED" in out and inside.is_file() and inside.read_text() == "inside"
                if resume else "INSIDE_DENIED" in out and not inside.exists())
    except Exception as exc:
        # The CLI may put paths or account data into arbitrary errors.
        print(level, str(exc) if type(exc) is RuntimeError else type(exc).__name__)
    finally:
        runtime.registry().evict(spec.name)
    for name, ok in checks.items():
        print("PASS" if ok else "FAIL", level, name, flush=True)
    return all(checks.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="luna")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("Windows sandbox required")
    base = ROOT / ".test-homes"
    base.mkdir(exist_ok=True)
    with probe_directory(base, "appserver-") as root:
        os.environ["CLAUDE_HOME"] = str(root / "claude")
        results = [run(root, args.model, level) for level in ("read-only", "workspace")]
    return int(not all(results))


if __name__ == "__main__":
    raise SystemExit(main())
