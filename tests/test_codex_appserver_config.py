"""Model-free app-server configuration tests. No real app-server is launched."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
(ROOT / ".test-homes").mkdir(exist_ok=True)
HOME = tempfile.TemporaryDirectory(dir=ROOT / ".test-homes")
# Bound discovery for sibling extra_dirs even in standalone unittest runs.
(Path(HOME.name) / ".git").mkdir()
(Path(HOME.name) / ".git/HEAD").touch()
os.environ.update(CLAUDE_HOME=str(Path(HOME.name) / "claude"), CODEX_HOME=str(Path(HOME.name) / "codex"))

from claude_squared import connectors
from claude_squared.adapters import codex as cx
from claude_squared.codex_appserver_config import build_config, open_thread, validate_layers
from claude_squared import codex_appserver_process as ap
from claude_squared.models import PairSpec


def startup(config):
    args = config.startup
    return {entry.partition("=")[0]: cx._toml.loads("v=" + entry.partition("=")[2])["v"]
            for entry in args[1::2]}


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=HOME.name)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cwd = self.root / "work"
        self.cwd.mkdir()
        (self.cwd / ".git").mkdir()
        (self.cwd / ".git/HEAD").touch()
        (self.cwd / "extra2").mkdir()
        (self.root / "extra").mkdir()
        self.canary = self.root / "dummy file"
        self.canary.write_text("test")
        env = patch.dict(os.environ, CLAUDE_HOME=str(self.root / "claude"), CODEX_HOME=str(self.root),
                         CLAUDE_PAIR_CODEX_DENY_READ=str(self.canary))
        env.start()
        self.addCleanup(env.stop)
        for key in list(os.environ):
            if key.upper().startswith("GIT_CONFIG_"):
                del os.environ[key]
        self.extra = str(self.root / "extra")
        self.user = self.root / "config.toml"
        self.spec = PairSpec(name="test", session_id="existing", backend="codex", model="gpt-6-sol",
                             permission_mode="workspace", extra_dirs=[self.extra], cwd=str(self.cwd),
                             system_prompt_append="Extra instructions")
        self.windows = patch.object(cx, "_windows_sandbox", return_value=True)
        self.windows.start()
        self.addCleanup(self.windows.stop)

    def build(self, **fields):
        return build_config(self.spec.model_copy(update=fields), new=True)

    def test_exec_parity(self):
        self.user.write_text('[sandbox_workspace_write]\nwritable_roots=["extra2"]\nnetwork_access=true')
        for level in ("read-only", "plan", "workspace", "auto"):
            with self.subTest(level=level), patch.object(cx, "profile_support", return_value=True), \
                    patch.object(cx, "codex_executable", return_value="exec"):
                plan = cx.sandbox_plan(level, {}, pair_name=self.spec.name, cwd=str(self.cwd),
                                       extra_dirs=self.spec.extra_dirs)
                cfg = self.build(permission_mode=level)
                self.assertEqual(cfg.plan.args, plan.args)
                self.assertEqual(cfg.plan.deny, plan.deny)
                self.assertEqual(cfg.plan.writes, tuple(os.path.abspath(os.path.join(self.cwd, root))
                                                         for root in plan.writes))
                self.assertEqual(cfg.options["permissions"], cx.PROFILE_NAME)
                self.assertEqual(cfg.options["collaboration_mode"], "plan" if level == "plan" else "default")
                args = startup(cfg)
                self.assertEqual(args["default_permissions"], cx.PROFILE_NAME)
                self.assertEqual(args["approval_policy"], "on-request" if level == "auto" else "never")
                self.assertEqual(args["approvals_reviewer"], "auto_review" if level == "auto" else "user")
                fs = args["permissions.claude_squared.filesystem"]
                self.assertEqual(fs[str(plan.scratch)], "write")
                self.assertEqual(fs.get(str(self.canary)), None if level == "auto" else "deny")
                env = cfg.thread["shell_environment_policy"]["set"]
                for var in ("TEMP", "TMP", "TMPDIR"):
                    self.assertEqual(env[var], str(plan.scratch))
                readonly = level in ("read-only", "plan")
                self.assertEqual(args["permissions.claude_squared.extends"],
                                 ":read-only" if readonly else ":workspace")
                self.assertEqual(cfg.directories, [] if readonly else [self.extra, str(self.cwd / "extra2")])
                self.assertEqual(args.get("permissions.claude_squared.network.enabled", False), not readonly)
                expected = [] if readonly else [("http.sslBackend", "openssl")]
                expected += [("core.excludesFile", ""), ("safe.directory", self.cwd.as_posix()),
                             ("safe.directory", Path(self.extra).as_posix())]
                self.assertEqual([(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
                                  for i in range(int(env["GIT_CONFIG_COUNT"]))], expected)
                self.assertFalse(any("GIT_CONFIG_" in arg for arg in cfg.startup))

    def test_relative_extra_and_carried_root_match_recorded_profile(self):
        self.user.write_text('[sandbox_workspace_write]\nwritable_roots=["extra2"]')
        cfg = self.build(extra_dirs=["../extra"])
        self.assertNotEqual(self.cwd, Path.cwd())
        self.assertEqual(cfg.directories, [self.extra, str(self.cwd / "extra2")])
        entries = [{"access": "write", "path": {"type": "path", "path": directory}}
                   for directory in [str(self.cwd), *cfg.directories]]
        entries.append({"access": "deny", "path": {"type": "path", "path": str(self.canary)}})
        recorded = {"permission_profile": {"network": "restricted", "file_system": {"entries": entries}}}
        self.assertEqual(cx.profile_breach(recorded, cfg.plan), (None, None))

    def test_git_probe_checks_both_statuses_and_empty_excludes_file(self):
        import runpy
        probe = runpy.run_path(str(ROOT / "scripts" / "probe_codex_git_env.py"))
        extra = Path(self.extra)
        output = "\r\n".join(["cwd status exit=0", self.cwd.as_posix(), extra.as_posix(),
                              "safe.directory exit=0", "", "excludesFile exit=0",
                              "extra status exit=0", "PROBE_DONE"])
        self.assertTrue(probe["passed"](output, self.cwd, extra))
        for bad in (output.replace("extra status exit=0", "extra status exit=128"),
                    output.replace("\r\n\r\n", "\r\nignore\r\n"),
                    "warning: unable to access 'ignore'\n" + output):
            self.assertFalse(probe["passed"](bad, self.cwd, extra))
        self.assertTrue(probe["PROBE"].lstrip().startswith("Get-ChildItem -Path Env:GIT_CONFIG_*"))
        self.assertIn("git -C '../extra repository' status", probe["PROBE"])
        self.assertNotIn("git -c", probe["PROBE"])
        self.assertNotIn("$env:", probe["PROBE"])

    def test_existing_git_environment_is_preserved(self):
        os.environ["GIT_CONFIG_COUNT"] = "1"
        cfg = self.build(backend_options={"network": True})
        self.assertNotIn("GIT_CONFIG_COUNT", cfg.thread["shell_environment_policy"]["set"])
        self.assertTrue(any("GIT_CONFIG_" in n for n in cfg.plan.notes))

    def test_git_preflight_respects_active_layers_and_effective_policy(self):
        project = {"name": {"type": "project"}, "disabledReason": "untrusted",
                   "config": {"shell_environment_policy": {"set": {"GIT_CONFIG_KEY_1": "user.name"}}}}
        effective = {"features": dict.fromkeys(("hooks", "plugins", "apps"), False)}
        response = {"config": effective, "layers": [project]}
        cfg = self.build()
        validate_layers(response, cfg)
        self.assertFalse(cfg.skip_git_env)
        effective["shellEnvironmentPolicy"] = {"set": {"git_config_count": "1"}}
        validate_layers(response, cfg)
        self.assertTrue(cfg.skip_git_env)
        del effective["shellEnvironmentPolicy"]
        del project["disabledReason"]
        cfg = self.build()
        validate_layers(response, cfg)
        self.assertTrue(cfg.skip_git_env)

    def test_pair_git_key_without_count_prevents_injection(self):
        cfg = self.build(backend_options={"config": {"shell_environment_policy.set.GIT_CONFIG_KEY_0": "user.name"}})
        env = cfg.thread["shell_environment_policy"]["set"]
        self.assertEqual({k: v for k, v in env.items() if k.startswith("GIT_CONFIG_")},
                         {"GIT_CONFIG_KEY_0": "user.name"})
        self.assertTrue(any("GIT_CONFIG_" in n for n in cfg.plan.notes))

    def test_override_and_instructions(self):
        with patch.object(cx, "profile_support", side_effect=AssertionError("exec probe")):
            cfg = build_config(self.spec, new=True, permission_mode="read-only", effort="low")
        self.assertIn("Extra instructions", cfg.thread["developer_instructions"])
        self.assertIn(cx.SANDBOX_NOTE, cfg.thread["developer_instructions"])
        self.assertEqual(cfg.options["reasoning_effort"], "low")
        self.assertEqual(cfg.directories, [])
        self.assertNotIn("Extra instructions", repr(cfg))
        for mode in ("wrapper", "developer"):
            spec = self.spec.model_copy(update={"codex_instructions": {"mode": mode}})
            text = build_config(spec, new=False).thread["developer_instructions"]
            self.assertEqual(text, cx.instructions_text(spec) if mode == "developer" else "")

    def test_config_and_isolation(self):
        self.user.write_text('[mcp_servers."a.b"]\ncommand="dummy"\n[mcp_servers.pair]\ncommand="dummy"')
        connector = connectors.Connector("a.b", {"command": "dummy"})
        with patch.object(connectors, "inventory", return_value=[connector]), \
                patch.object(cx, "context_windows", return_value=(200, 800)):
            cfg = self.build(context_window="1m", mcp_whitelist=["a.b", "pair"],
                             backend_options={"config": {"shell_environment_policy.set.OTHER": "x"},
                                              "args": ["--enable", "test_feature"]})
        self.assertEqual(startup(cfg)["mcp_servers"], {"a.b": {"enabled": False}, "pair": {"enabled": False}})
        self.assertEqual(cfg.thread["mcp_servers"]["pair"], {"enabled": False})
        self.assertTrue(cfg.thread["mcp_servers"]["a.b"]["enabled"])
        self.assertFalse(startup(cfg)["features.plugins"])
        self.assertFalse(startup(cfg)["features.hooks"])
        self.assertEqual(cfg.thread["shell_environment_policy"]["set"]["OTHER"], "x")
        self.assertEqual(cfg.thread["model_auto_compact_token_limit"], 720)
        self.assertTrue(cfg.thread["features"]["test_feature"])

    def test_empty_whitelist_keeps_explicit_denials_on_thread(self):
        self.user.write_text('[mcp_servers.pair]\ncommand="dummy"')
        cfg = self.build()
        self.assertEqual(cfg.thread["mcp_servers"], {"pair": {"enabled": False}})
        self.assertEqual(startup(cfg)["mcp_servers"], cfg.thread["mcp_servers"])

    def test_refuse_collisions(self):
        self.user.write_text('[permissions.claude_squared]\nextends=":workspace"')
        with self.assertRaisesRegex(ValueError, "reserved"):
            self.build()
        self.user.write_text("")
        (self.cwd / ".codex").mkdir()
        (self.cwd / ".codex/config.toml").write_text("[mcp_servers.other]")
        with self.assertRaisesRegex(ValueError, "project"):
            self.build()

    def test_custom_parent_marker_above_nested_git_is_refused(self):
        (self.root / ".root").touch()
        (self.root / ".codex").mkdir()
        (self.root / ".codex/config.toml").write_text("[mcp_servers.unselected]")
        self.user.write_text('project_root_markers=[".root"]')
        with self.assertRaisesRegex(ValueError, "project_root_markers"):
            self.build()
        self.user.write_text("")
        with self.assertRaisesRegex(ValueError, "app-server manages"):
            self.build(backend_options={"config": {"project_root_markers": [".root"]}})

    def test_worktree_and_additional_trust_candidates(self):
        # .git indirection as resolved by projectTrustPaths in codex app-server.
        worktree = self.root / "linked"
        worktree.mkdir()
        (worktree / ".git").write_text("gitdir: ../work/.git/worktrees/linked")
        (self.cwd / ".git/worktrees/linked").mkdir(parents=True)
        for folder in (self.cwd, Path(self.extra)):
            (folder / ".codex").mkdir()
            cfg = folder / ".codex/config.toml"
            cfg.write_text("[mcp_servers.inherited]")
            with self.assertRaisesRegex(ValueError, "project"):
                self.build(cwd=str(worktree))
            cfg.unlink()

    def test_canonical_root_cannot_hide_a_project_config(self):
        real = self.root / "canonical"
        (real / ".codex").mkdir(parents=True)
        (real / ".codex/config.toml").write_text("[mcp_servers.canary]")
        resolve = Path.resolve
        # Model a Windows junction without requiring link creation rights.
        def canonical(path, **kwargs):
            return real if path == self.cwd else resolve(path, **kwargs)
        with patch.object(Path, "resolve", canonical), self.assertRaisesRegex(ValueError, "project"):
            self.build()

    def test_disabled_project_and_merged_tool_approvals(self):
        self.user.write_text('[mcp_servers.local]\ncommand="dummy"')
        connector = connectors.Connector("local", {"command": "dummy"})
        with patch.object(connectors, "inventory", return_value=[connector]):
            cfg = self.build(mcp_whitelist=["local"])
            features = dict.fromkeys(("plugins", "apps", "hooks"), False)
            entry = {"command": "dummy", "enabled": False}
            response = {"config": {"mcp_servers": {"local": entry}, "features": features},
                        "layers": [{"name": {"type": "user"}, "config": {}}]}
            validate_layers(response, cfg)
            response["layers"].append({"name": {"type": "project"}, "disabledReason": "add as trusted",
                                       "config": {"mcp_servers": {"canary": {"command": "dummy"}}}})
            with self.assertRaisesRegex(ValueError, "project"):
                validate_layers(response, cfg)
            response["layers"].pop()
            entry["tools"] = {"change": {"approval_mode": "approve"}}
            with self.assertRaisesRegex(ValueError, "per-tool"):
                validate_layers(response, cfg)
            self.user.write_text('[mcp_servers.local.tools.change]\napproval_mode="approve"')
            with self.assertRaisesRegex(ValueError, "per-tool"):
                self.build(mcp_whitelist=["local"])
            with self.assertRaisesRegex(ValueError, "layers"):
                validate_layers({"config": {}}, cfg)

    def test_native_and_unrestricted(self):
        with patch.object(cx, "_windows_sandbox", return_value=False):
            cfg = self.build(backend_options={"network": True})
            self.assertNotIn("shell_environment_policy", cfg.thread)
            self.assertIsNone(cfg.plan.scratch)
            self.assertTrue(startup(cfg)["permissions.claude_squared.network.enabled"])
        cfg = self.build(permission_mode="unrestricted")
        self.assertNotIn("shell_environment_policy", cfg.thread)
        self.assertEqual(cfg.options["permissions"], ":danger-full-access")
        self.assertEqual(startup(cfg)["default_permissions"], ":danger-full-access")
        self.assertIsNone(cfg.plan.scratch)

    def test_no_silent_fallback(self):
        with self.assertRaisesRegex(ValueError, "exec-only"):
            self.build(backend_options={"args": ["--output-schema", "schema"]})
        cfg = self.build()
        with self.assertRaisesRegex(RuntimeError, "permission profile"):
            open_thread(lambda m, p: {"thread": {"id": "test"}}, cfg)

    def test_native_thread_settings_must_match(self):
        cfg = self.build()
        for method, source, expected in (("thread/start", None, "new"), ("thread/resume", "old", "old"),
                                         ("thread/fork", "old", "child")):
            def call(name, params):
                self.assertEqual(name, method)
                self.assertNotIn("sandbox", params)
                self.assertEqual(params.get("threadId"), source)
                self.assertEqual(params["permissions"], cx.PROFILE_NAME)
                self.assertEqual(params["config"], cfg.thread)
                return dict(thread={"id": expected}, activePermissionProfile={"id": cx.PROFILE_NAME, "extends": ":workspace"},
                            **{k: params[k] for k in ("approvalPolicy", "approvalsReviewer", "runtimeWorkspaceRoots", "model")})
            fork = method == "thread/fork"
            self.assertEqual(open_thread(call, cfg, source, fork=fork), expected)
            for key, bad in (("model", "other"), ("approvalPolicy", "on-request"),
                             ("approvalsReviewer", "auto_review"), ("runtimeWorkspaceRoots", [])):
                with self.assertRaises(RuntimeError):
                    open_thread(lambda m, p: {**call(m, p), key: bad}, cfg, source, fork=fork)

    def test_reject_contradictory_or_missing_base(self):
        for level, wrong in (("read-only", ":workspace"), ("plan", None), ("workspace", ":read-only")):
            cfg = self.build(permission_mode=level)
            def call(method, params):
                return dict(params, thread={"id": "test"},
                            activePermissionProfile={"id": cx.PROFILE_NAME, "extends": wrong})
            with self.assertRaisesRegex(RuntimeError, "profile base"):
                open_thread(call, cfg)

    def test_settings_notification_validates_nested_roots_and_approval(self):
        from claude_squared.codex_appserver_config import validate_settings
        cfg = self.build(permission_mode="read-only")
        method = "thread/settings/updated"
        settings = dict(activePermissionProfile=dict(id=cx.PROFILE_NAME, extends=":read-only"),
                        approvalPolicy="never", approvalsReviewer="user", model=cfg.options["model"],
                        sandboxPolicy=dict(type="workspaceWrite", networkAccess=False),
                        environments=[dict(cwd=cfg.cwd, runtimeWorkspaceRoots=[cfg.cwd])])
        validate_settings(cfg, settings, method)
        for override in (dict(approvalsReviewer="auto_review"), dict(approvalPolicy="on-request"),
                         dict(sandboxPolicy=dict(type="dangerFullAccess")),
                         dict(sandboxPolicy=dict(type="workspaceWrite", networkAccess=True)),
                         dict(environments=[dict(cwd=cfg.cwd, runtimeWorkspaceRoots=[cfg.cwd, self.extra])])):
            with self.assertRaises(RuntimeError):
                validate_settings(cfg, settings | override, method)

    def test_explicit_writable_roots_must_match_profile(self):
        from claude_squared.codex_appserver_config import validate_settings
        for level in ("read-only", "workspace"):
            cfg = self.build(permission_mode=level)
            scratch = str(cfg.plan.scratch)
            roots = [cfg.cwd, *cfg.directories]
            projection = dict(type="workspaceWrite", writableRoots=[scratch], networkAccess=False,
                              excludeTmpdirEnvVar=True, excludeSlashTmp=True)
            settings = dict(activePermissionProfile=dict(id=cx.PROFILE_NAME, extends=":" + level),
                            approvalPolicy="never", approvalsReviewer="user", model=cfg.options["model"],
                            runtimeWorkspaceRoots=roots)
            for field, method in (("sandbox", "thread/start"), ("sandboxPolicy", "thread/settings/updated")):
                settings[field] = projection
                projection["writableRoots"] = [scratch]
                validate_settings(cfg, settings, method)
                if level == "workspace":
                    projection["writableRoots"] = [scratch, *roots]
                    validate_settings(cfg, settings, method)
                for foreign in [str(self.root / "foreign")] + (roots if level == "read-only" else []):
                    projection["writableRoots"] = [scratch, foreign]
                    with self.assertRaisesRegex(RuntimeError, "writable root"):
                        validate_settings(cfg, settings, method)
                del settings[field]

    def test_history_only_omits_exec_generation_options(self):
        for args in (["--color", "never", "--output-schema=schema.json"],
                     ["--output-schema", "schema.json", "--color=never"]):
            spec = self.spec.model_copy(update={"backend_options": {"args": args}})
            cfg = build_config(spec, new=False, history_only=True)
            self.assertEqual(cfg.plan.extra_args, [])
            self.assertNotIn("schema.json", str((cfg.startup, cfg.thread)))
            with self.assertRaisesRegex(ValueError, "exec-only"):
                build_config(spec, new=False)

    def test_launcher_and_all_preflight_roots(self):
        from claude_squared.codex_appserver import AppServerRuntime, Turn
        self.user.write_text('[model_providers.demo.http_headers]\nHeader="private-probe-value"\n'
                             '[shell_environment_policy.set]\nTEST="private-probe-value"')
        cfg = self.build()
        native = cx.popen_codex
        fake = Path(__file__).with_name("fake_codex_appserver.py")

        def spawn(args, **kw):
            self.assertNotIn("private-probe-value", " ".join(args))
            self.assertEqual(args[2:], cfg.startup)
            self.assertEqual(args[:2], ["selected", "app-server"])
            self.assertIn("default_permissions", " ".join(args))
            self.assertNotIn("shell_environment_policy", " ".join(args))
            self.assertEqual(cfg.thread["shell_environment_policy"]["set"]["TEMP"], str(cfg.plan.scratch))
            self.assertNotIn("Extra instructions", " ".join(args))
            return native([sys.executable, "-u", str(fake)], env=dict(os.environ, FAKE_MODE=cx.PROFILE_NAME), **kw)

        rt = AppServerRuntime(self.spec, cfg, "workspace")
        rt._current_scope = Turn(None, "send", 10)
        try:
            with patch.object(cx, "codex_executable", return_value="selected"), patch.object(cx, "popen_codex", spawn), \
                    patch.object(rt, "call", wraps=rt.call) as rpc:
                rt.connect()
                roots = [c.args[1]["cwd"] for c in rpc.call_args_list if c.args[0] == "config/read"]
                self.assertEqual(roots, [cfg.cwd, *cfg.directories])
                self.assertEqual(rt.version, "1.2.3-test")
        finally:
            rt.stop()

    def test_cold_preflight_respects_turn_deadline_cancel_and_force(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        import time
        from claude_squared.codex_appserver import AppServerRuntime, Turn
        from claude_squared.errors import CommandTimeout, TaskStopped, CLIError

        cfg = self.build()
        native = cx.popen_codex
        fake = Path(__file__).with_name("fake_codex_appserver.py")

        def spawn(args, **kwargs):
            return native([sys.executable, "-u", str(fake)], **kwargs,
                          env=dict(os.environ, FAKE_MODE=cx.PROFILE_NAME, FAKE_SCENARIO="stalled"))

        with patch.object(cx, "codex_executable", return_value="selected"), \
                patch.object(cx, "popen_codex", spawn), ThreadPoolExecutor(max_workers=1) as pool:
            for action in ("timeout", "cancel", "force"):
                rt = AppServerRuntime(self.spec, cfg, "workspace")
                cancel = threading.Event()
                rt._current_scope = Turn(None, "send", 1.5 if action == "timeout" else 10, cancel.is_set)
                future = pool.submit(rt.connect)
                try:
                    deadline = time.monotonic() + 3
                    while rt.version == "starting" and not future.done() and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertNotEqual(rt.version, "starting")
                    child = rt.proc
                    if action == "force":
                        rt.stop()
                    elif action == "cancel":
                        cancel.set()
                    expected = {"timeout": CommandTimeout, "cancel": TaskStopped, "force": (CLIError, TaskStopped)}
                    with self.assertRaises(expected[action]):
                        future.result(timeout=3)
                finally:
                    rt.stop()
                self.assertIsNotNone(child.poll())

    @unittest.skipUnless(os.name == "nt", "Windows job object")
    def test_job_closes_descendants(self):
        import time
        from claude_squared.async_tasks import _is_pid_alive

        native = cx.popen_codex
        script = ("import sys,subprocess; input(); "
                  "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)']); "
                  "print(child.pid,flush=True); input()")

        def spawn(args, **kwargs):
            return native([sys.executable, "-u", "-c", script], **kwargs)

        with patch.object(cx, "codex_executable", return_value="selected"), patch.object(cx, "popen_codex", spawn):
            process = ap.AppServerProcess(self.build())
        try:
            process.proc.stdin.write(b"start\n")
            process.proc.stdin.flush()
            pid = int(process.proc.stdout.readline())
            self.assertTrue(_is_pid_alive(pid))
        finally:
            process.close()
        deadline = time.monotonic() + 3
        while _is_pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertFalse(_is_pid_alive(pid))


if __name__ == "__main__":
    unittest.main()
