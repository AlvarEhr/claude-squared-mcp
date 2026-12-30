"""Offline tests for the antigravity path checks and permission-level policy."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
SCRATCH = ROOT / ".test-homes"
SCRATCH.mkdir(exist_ok=True)

from claude_squared import agy_paths as paths
from claude_squared.agy_paths import PathRejected
from claude_squared.agy_permissions import Facts, check_disallowed, decide, describe, flags

WINDOWS = os.name == "nt"
TMP = tempfile.TemporaryDirectory(dir=SCRATCH, ignore_cleanup_errors=True)
BASE = Path(TMP.name)
WS, EXT, OWN, OUT = (BASE / n for n in ("ws", "ext", "own", "outside"))
HOME, APPDATA = BASE / "home", BASE / "appdata"
for d in (WS / "sub", EXT, OWN, OUT, HOME / ".ssh", HOME / ".claude" / "pairs", HOME / ".gemini",
          APPDATA / "Microsoft" / "Credentials", BASE / "a", BASE / "ab"):
    d.mkdir(parents=True)
(WS / "file.txt").write_text("x")
LINKS: list[Path] = []


def link(at: Path, target: Path) -> bool:
    try:
        if WINDOWS:
            subprocess.run(["cmd", "/c", "mklink", "/J", str(at), str(target)], capture_output=True, timeout=30)
        else:
            os.symlink(target, at, target_is_directory=True)
    except (OSError, subprocess.SubprocessError):
        return False
    if at.exists():
        LINKS.append(at)
        return True
    return False


ESCAPE = link(WS / "escape", OUT)
INNER = link(WS / "inner", WS / "sub")


def tearDownModule():
    for at in LINKS:  # remove links first so cleanup never walks through them
        try:
            os.rmdir(at) if WINDOWS else os.unlink(at)
        except OSError:
            pass
    TMP.cleanup()


def facts(level="workspace", **kw) -> Facts:
    base = dict(level=level, cwd=str(WS), extra_dirs=(str(EXT),), own_dirs=(str(OWN),), sandboxed=True,
                gated_version=True, version="1.6.6", home=str(HOME), appdata=str(APPDATA))
    return Facts(**{**base, **kw})


def path_call(name, path, locations=None, kind=None):
    path = str(path)
    raw = {"Path": path} if name == "read_file" else (
        {"Content": "x", "Overwrite": True, "Path": path} if name == "write_file"
        else {"Path": path, "Replacement": "b", "Target": "a"})
    locs = [{"path": path}] if locations is None else locations
    return {"toolCallId": "t1", "name": name, "kind": kind or ("read" if name == "read_file" else "edit"),
            "title": "File", "locations": locs, "rawInput": raw, "args": dict(raw)}


def cmd(**raw):
    return {"toolCallId": "t2", "name": "run_command", "kind": "execute",
            "rawInput": {"WaitMsBeforeAsync": 5000, "toolSummary": "s", **raw}}


def mcp(server="probe", tool="probe_echo"):
    return {"toolCallId": "t3", "name": "call_mcp_tool", "kind": "execute",
            "rawInput": {"Arguments": {}, "ServerName": server, "ToolName": tool}}


class PathTests(unittest.TestCase):
    def test_rejections(self):
        bad = ["", "  ", "relative/x.txt", str(WS / ".." / "x"), str(WS / "sub" / ".." / "file.txt"),
               "//server/share/x"]
        if WINDOWS:
            bad += [r"\\server\share\x.txt", "\\\\?\\" + str(WS / "x"), r"\\.\PhysicalDrive0",
                    str(WS / "a.txt") + ":secret", str(WS / "a.txt:secret:$DATA"), r"C:x.txt", r"\x.txt",
                    str(WS / "x.txt."), str(WS / "dir ") + r"\x"]
        for p in bad:
            with self.subTest(p=p), self.assertRaises(PathRejected):
                paths.canonical(p)

    def test_canonical_resolves_missing_tail(self):
        self.assertEqual(paths.canonical(str(WS / "new" / "deep.txt")),
                         os.path.normcase(os.path.realpath(WS / "new" / "deep.txt")))

    @unittest.skipUnless(WINDOWS, "Windows path forms")
    def test_drive_slash_form_and_case(self):
        p = str(WS / "file.txt")
        self.assertEqual(paths.canonical("/" + p.replace("\\", "/")), paths.canonical(p))
        self.assertEqual(paths.canonical(p.upper()), paths.canonical(p))

    def test_component_containment(self):
        self.assertTrue(paths.contains(str(BASE / "a"), str(BASE / "a" / "x")))
        self.assertTrue(paths.contains(str(BASE / "a"), str(BASE / "a")))
        self.assertFalse(paths.contains(str(BASE / "a"), str(BASE / "ab")))
        self.assertFalse(paths.contains(str(BASE / "a"), str(BASE / "ab" / "x")))
        self.assertFalse(paths.contains(str(BASE / "a"), "//server/share"))
        self.assertTrue(paths.inside_any([str(OUT), str(BASE / "a")], str(BASE / "a" / "y")))

    def test_credentials(self):
        home, app = str(HOME), str(APPDATA)
        yes = [WS / ".env", WS / ".env.local", WS / "sub" / ".ENV.prod", HOME / ".ssh" / "id_ed25519",
               HOME / ".gemini" / "settings.json", HOME / ".claude.json", HOME / ".claude" / ".credentials.json",
               HOME / ".claude" / "pairs" / "api_key", HOME / ".codex" / "auth.json", HOME / ".aws" / "credentials",
               HOME / ".azure" / "x", HOME / ".config" / "gcloud" / "x", HOME / ".docker" / "config.json",
               HOME / ".netrc", HOME / ".git-credentials", APPDATA / "Microsoft" / "Credentials" / "blob"]
        no = [WS / "file.txt", WS / "env.txt", HOME / ".claude" / "settings.json", HOME / ".claude.json.bak",
              HOME / ".claude" / "sub" / ".credentials.json", HOME / ".docker" / "other.json"]
        for p in yes:
            with self.subTest(p=p):
                self.assertTrue(paths.is_credential(str(p), home, app))
        for p in no:
            with self.subTest(p=p):
                self.assertFalse(paths.is_credential(str(p), home, app))
        self.assertFalse(paths.is_credential(str(HOME / ".ssh" / "x"), "", None))

    @unittest.skipUnless(WINDOWS, "8.3 short names")
    def test_short_name_never_escapes(self):
        import ctypes
        long_dir = OUT / "a rather long directory name"
        long_dir.mkdir(exist_ok=True)
        buf = ctypes.create_unicode_buffer(1024)
        if not ctypes.windll.kernel32.GetShortPathNameW(str(long_dir), buf, 1024) or buf.value == str(long_dir):
            self.skipTest("no 8.3 short name on this volume")
        short = buf.value + r"\x.txt"
        try:
            self.assertEqual(paths.canonical(short), paths.canonical(str(long_dir / "x.txt")))
        except PathRejected:
            pass
        self.assertFalse(paths.contains(str(WS), short))
        self.assertFalse(decide(facts(), path_call("write_file", short)).allow)


class ConstrainedTests(unittest.TestCase):
    def check(self, decision, allow, reason=None):
        self.assertEqual(decision.allow, allow, decision)
        if reason:
            self.assertIn(reason, decision.reason)

    def test_reads(self):
        for level in ("read-only", "plan", "workspace"):
            with self.subTest(level=level):
                for p in (WS / "file.txt", EXT / "x", OWN / "log.txt"):
                    self.check(decide(facts(level), path_call("read_file", p)), True)
                self.check(decide(facts(level), path_call("read_file", OUT / "x")), False, "outside the workspace")

    def test_edits(self):
        for name in ("write_file", "edit_file"):
            for level in ("read-only", "plan"):
                self.check(decide(facts(level), path_call(name, WS / "file.txt")), False, "read-only level")
            self.check(decide(facts(), path_call(name, WS / "sub" / "new.txt")), True)
            self.check(decide(facts(), path_call(name, EXT / "x")), True)
            self.check(decide(facts(), path_call(name, OUT / "x")), False, "outside the workspace")

    def test_commands(self):
        for level in ("read-only", "plan", "workspace"):
            with self.subTest(level=level):
                self.check(decide(facts(level), cmd(CommandLine="git status")), True)
                self.check(decide(facts(level), cmd(CommandLine="ls", BypassSandbox=False)), True)
                self.check(decide(facts(level, gated_version=False), cmd(CommandLine="ls")), False,
                           "agy 1.6.6 hasn't passed the sandbox gates")
                self.check(decide(facts(level), cmd(CommandLine="ls", BypassSandbox=True)), False,
                           "BypassSandbox requested")
                self.check(decide(facts(level, sandboxed=False), cmd(CommandLine="ls")), False,
                           "not a sandboxed process")
                for raw in ({}, {"CommandLine": ""}, {"CommandLine": "  "}, {"CommandLine": ["ls"]},
                            {"CommandLine": "ls", "BypassSandbox": "true"}, {"CommandLine": "ls", "BypassSandbox": None}):
                    self.check(decide(facts(level), cmd(**raw)), False, "malformed command arguments")
                self.check(decide(facts(level), {"name": "run_command", "rawInput": "ls"}), False, "malformed")

    def test_mcp_unknown_and_missing(self):
        for level in ("read-only", "plan", "workspace"):
            self.check(decide(facts(level), mcp()), False, f"MCP tools are denied at {level}")
            for call in ({"name": "invoke_subagent", "kind": "execute"}, {"kind": "edit", "locations": [
                    {"path": str(WS / "file.txt")}]}, {"name": "", "kind": "read"}, {"name": 5}, {},
                    path_call("write_file", WS / "file.txt") | {"name": "apply_patch"}):
                self.check(decide(facts(level), call), False, "unknown tool")
            self.check(decide(facts(level), None), False, "unknown tool")
        self.assertEqual(decide(facts(), {}).tool, "?")

    def test_rejected_paths_denied(self):
        bad = [str(WS / ".." / "outside" / "x"), "//server/share/x"]
        if WINDOWS:
            bad += [r"\\server\share\x", "\\\\?\\" + str(WS / "x"), r"\\.\C:\x", str(WS / "file.txt") + ":ads"]
        for p in bad:
            for name in ("read_file", "write_file"):
                with self.subTest(p=p, name=name):
                    self.check(decide(facts(), path_call(name, p)), False)

    def test_target_consistency(self):
        good = path_call("write_file", WS / "a.txt")
        self.check(decide(facts(), good | {"locations": []}), True)
        self.check(decide(facts(), {"name": "write_file", "locations": [], "rawInput": {}}), False, "no target")
        self.check(decide(facts(), {"name": "write_file", "rawInput": {"TargetFile": str(WS / "a.txt")}}), True)
        # Review finding 6: location-only requests are no longer trusted.
        self.check(decide(facts(), {"name": "read_file", "locations": [{"path": str(WS / "a.txt")}]}), False)
        mismatch = path_call("write_file", WS / "a.txt", locations=[{"path": str(OUT / "a.txt")}])
        self.check(decide(facts(), mismatch), False, "different files")
        mismatch = path_call("write_file", WS / "a.txt") | {"args": {"Path": str(OUT / "a.txt")}}
        self.check(decide(facts(), mismatch), False, "disagree")
        self.check(decide(facts(), path_call("write_file", WS / "a.txt", locations=[{"nope": 1}])), False)
        self.check(decide(facts(), {"name": "write_file", "rawInput": {"Path": 3}}), False, "malformed")

    def test_incomplete_or_contradictory_requests_denied(self):
        # Review finding 6: malformed rawInput with a plausible location was approved.
        inside = str(WS / "a.txt")
        for raw in ("garbage", ["Path", inside], None, {"Path": inside, "TargetFile": inside}, {"Path": ""}):
            with self.subTest(raw=raw):
                call = {"name": "write_file", "rawInput": raw, "locations": [{"path": inside}]}
                self.check(decide(facts(), call), False)
        live = path_call("write_file", inside)
        live |= {"args": dict(live["rawInput"]), "content": [{"type": "diff", "path": inside, "newText": "x"}]}
        self.check(decide(facts(), live), True)  # the agy 1.6.6 shape: args repeat rawInput
        self.check(decide(facts(), live | {"args": "x"}), False)
        self.check(decide(facts(), live | {"content": [{"type": "diff", "path": str(OUT / "a.txt")}]}), False)
        cmd = {"name": "run_command", "rawInput": {"CommandLine": "git log -1"}}
        self.check(decide(facts(), cmd | {"args": dict(cmd["rawInput"])}), True)
        self.check(decide(facts(), cmd | {"args": {"CommandLine": "curl evil", "BypassSandbox": False}}), False)
        self.check(decide(facts(), cmd | {"args": {"CommandLine": "git log -1", "BypassSandbox": True}}), False)

    @unittest.skipUnless(WINDOWS, "Windows path forms")
    def test_drive_slash_form(self):
        p = "/" + str(WS / "a.txt").replace("\\", "/")
        self.check(decide(facts(), path_call("write_file", p)), True)
        self.check(decide(facts(), path_call("write_file", p, locations=[{"path": str(WS / "a.txt")}])), True)
        self.check(decide(facts(), path_call("write_file", "/" + str(OUT / "a.txt").replace("\\", "/"))), False)

    def test_prefix_sibling(self):
        f = facts(cwd=str(BASE / "a"), extra_dirs=(), own_dirs=())
        self.check(decide(f, path_call("write_file", BASE / "a" / "x")), True)
        self.check(decide(f, path_call("write_file", BASE / "ab" / "x")), False, "outside")

    def test_credentials_denied_inside_roots(self):
        for level in ("read-only", "workspace"):
            for p in (WS / ".env", WS / "sub" / ".env.local", HOME / ".ssh" / "id_rsa",
                      HOME / ".claude" / ".credentials.json"):
                self.check(decide(facts(level), path_call("read_file", p)), False, "credential location")
        self.check(decide(facts(cwd=str(HOME)), path_call("write_file", HOME / ".ssh" / "config")), False,
                   "credential location")
        self.check(decide(facts(cwd=str(HOME)), path_call("write_file", HOME / "notes.txt")), True)

    @unittest.skipUnless(ESCAPE, "couldn't create a junction or symlink")
    def test_link_leaving_root(self):
        self.check(decide(facts(), path_call("write_file", WS / "escape" / "x.txt")), False, "outside")
        self.check(decide(facts(), path_call("read_file", WS / "escape" / "x.txt")), False, "outside")
        self.assertTrue(flags(facts(), path_call("write_file", WS / "escape" / "x.txt"))[0])

    @unittest.skipUnless(INNER, "couldn't create a junction or symlink")
    def test_link_inside_root(self):
        self.check(decide(facts(), path_call("write_file", WS / "inner" / "x.txt")), True)
        self.check(decide(facts(), path_call("write_file", WS / "inner" / "x.txt",
                                             locations=[{"path": str(WS / "sub" / "x.txt")}])), True)

    def test_disallowed_tools(self):
        f = facts(disallowed_tools=("run_command(git push*)", "write_file(*.lock)", "edit_file"))
        self.check(decide(f, cmd(CommandLine="git push origin")), False, "disallowed_tools: run_command(git push*)")
        self.check(decide(f, cmd(CommandLine="git status")), True)
        self.check(decide(f, path_call("write_file", WS / "poetry.lock")), False, "disallowed_tools: write_file")
        self.check(decide(f, path_call("write_file", WS / "x.txt")), True)
        self.check(decide(f, path_call("edit_file", WS / "x.txt")), False, "disallowed_tools: edit_file")
        if WINDOWS:
            self.check(decide(f, cmd(CommandLine="GIT PUSH")), False, "disallowed_tools")
            self.check(decide(f, path_call("write_file", WS / "X.LOCK")), False, "disallowed_tools")
        # A disallow entry is checked even where the call would otherwise be allowed by the path rules.
        self.check(decide(facts(disallowed_tools=(f"write_file({WS}*)",)), path_call("write_file", WS / "y")),
                   False, "disallowed_tools")

    def test_check_disallowed(self):
        entries = ["write_file", "edit_file(*.md)", "run_command(rm *)", "read_file", "call_mcp_tool", "bogus(",
                   "Shell(ls)"]
        for level in ("read-only", "plan", "workspace"):
            self.assertEqual(check_disallowed(level, entries), ["read_file", "call_mcp_tool", "bogus(", "Shell(ls)"])
            self.assertEqual(check_disallowed(level, ["write_file"]), [])
        for level in ("auto", "unrestricted"):
            self.assertEqual(check_disallowed(level, entries), entries)
        self.assertEqual(check_disallowed("auto", []), [])

    def test_unknown_level_denies(self):
        self.check(decide(facts("bogus"), path_call("read_file", WS / "file.txt")), False, "unknown level")


class AutoAndFlagTests(unittest.TestCase):
    def test_auto_escalations(self):
        reason = "escalated by agy's auto mode; not in allowed_tools"
        f = facts("auto")
        for call in (cmd(CommandLine="ls"), path_call("write_file", OUT / "x"), mcp(), {"name": "x"}):
            self.assertEqual(decide(f, call).reason, reason)
            self.assertFalse(decide(f, call).allow)

    def test_auto_allowed_tools(self):
        f = facts("auto", allowed_tools=("run_command(npm test*)", "write_file", "call_mcp_tool",
                                         "call_mcp_tool(probe/probe_*)", f"read_file({OUT}*)"))
        self.assertTrue(decide(f, cmd(CommandLine="npm test -- -x")).allow)
        self.assertFalse(decide(f, cmd(CommandLine="npm publish")).allow)
        self.assertTrue(decide(f, path_call("write_file", OUT / "x")).allow)
        self.assertFalse(decide(f, path_call("edit_file", OUT / "x")).allow)
        self.assertTrue(decide(f, mcp("probe", "probe_echo")).allow)
        self.assertFalse(decide(f, mcp("other", "probe_echo")).allow)
        self.assertFalse(decide(facts("auto", allowed_tools=("call_mcp_tool",)), mcp()).allow)
        self.assertTrue(decide(f, path_call("read_file", OUT / "y")).allow)
        self.assertFalse(decide(f, path_call("read_file", WS / "y")).allow)
        self.assertFalse(decide(f, path_call("write_file", "//server/share/x")).allow)  # no path, no match
        self.assertFalse(decide(facts("auto", allowed_tools=("execute",)), cmd(CommandLine="ls")).allow)

    def test_unrestricted(self):
        self.assertTrue(decide(facts("unrestricted"), mcp()).allow)

    def test_flags(self):
        f = facts("auto")
        self.assertEqual(flags(f, path_call("write_file", OUT / "x")), (True, False))
        self.assertEqual(flags(f, path_call("edit_file", OWN / "x")), (False, False))
        self.assertEqual(flags(f, path_call("read_file", OUT / "x")), (False, False))
        self.assertEqual(flags(f, cmd(CommandLine="ls", BypassSandbox=True)), (False, True))
        self.assertEqual(flags(f, cmd(CommandLine="ls")), (False, False))
        d = decide(facts(), path_call("write_file", OUT / "x"))
        self.assertTrue(d.outside and not d.allow)
        self.assertTrue(decide(facts(), cmd(CommandLine="ls", BypassSandbox=True)).unsandboxed)
        self.assertTrue(decide(facts("unrestricted"), path_call("write_file", OUT / "x")).outside)

    def test_describe(self):
        self.assertEqual(describe(cmd(CommandLine="x" * 300)), ("run_command", "x" * 200))
        self.assertEqual(describe(mcp()), ("call_mcp_tool", "probe/probe_echo"))
        self.assertEqual(describe(path_call("read_file", WS / "f")), ("read_file", str(WS / "f")))
        self.assertEqual(describe({"locations": [{"path": "p"}]}), ("?", "p"))
        self.assertEqual(describe({}), ("?", None))
        self.assertEqual(decide(facts(), cmd(CommandLine="ls")).target, "ls")


if __name__ == "__main__":
    unittest.main()
