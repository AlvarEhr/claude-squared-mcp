"""Launch and per-thread configuration for native Codex app-server."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from claude_squared import connectors
from claude_squared.adapters import codex as cx
from claude_squared.models import PairSpec, normalize_permission


def initialize_params() -> dict:
    from claude_squared import __version__
    return {"clientInfo": {"name": "claude-squared", "version": __version__},
            "capabilities": {"experimentalApi": True}}


@dataclass
class AppServerConfig:
    cwd: str
    directories: list[str]
    plan: cx.SandboxPlan = field(repr=False)
    startup: list[str] = field(repr=False)
    thread: dict = field(repr=False)
    options: dict[str, str]
    # Learned only after startup. Keep the requested config stable for
    # warm-runtime comparisons and the sandbox evidence marker.
    skip_git_env: bool = field(default=False, compare=False)


def _config_file(path: Path) -> dict:
    try:
        with path.open("rb") as stream:
            return cx._toml.load(stream)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError("Cannot verify Codex config isolation. Check config.toml.") from exc


def _check_layer(layer, selected, *, project=False):
    servers = layer.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ValueError("app-server cannot verify MCP server settings")
    if project and (servers or cx.PROFILE_NAME in layer.get("permissions", {})):
        raise ValueError("app-server cannot isolate project MCP servers or a conflicting permission profile")
    if "project_root_markers" in layer and layer["project_root_markers"] != [".git"]:
        raise ValueError("app-server cannot verify custom project_root_markers. Use runtime exec.")
    for name in selected:
        server = servers.get(name, {})
        if not isinstance(server, dict) or server.get("tools"):
            raise ValueError(f"app-server cannot isolate per-tool approvals for connector {name!r}. Use runtime exec.")


def _project_paths(root: str):
    """Cover both spellings of the workspace and linked worktree trust roots."""
    for start in dict.fromkeys((Path(root), Path(root).resolve(strict=True))):
        for folder in (start, *start.parents):
            yield folder
            git = folder / ".git"
            if git.is_dir():
                if (git / "HEAD").is_file():
                    break
            elif git.is_file():
                prefix, _, dest = git.read_text(encoding="utf-8").partition(":")
                if prefix != "gitdir" or not dest.strip():
                    raise ValueError("app-server cannot verify the project's gitdir")
                target = (folder / dest.strip()).resolve(strict=True)
                if target.parent.name == "worktrees":
                    yield target.parents[2]
                break


def validate_layers(response: dict, config: AppServerConfig):
    """Check every layer reported by config/read, including disabled projects.
    Trust can change between this preflight and a later thread operation."""
    layers, effective = response.get("layers"), response.get("config")
    if not isinstance(layers, list) or not layers or not isinstance(effective, dict):
        raise ValueError("app-server cannot verify Codex configuration layers")
    servers = config.thread["mcp_servers"]
    selected = {name for name, entry in servers.items() if entry.get("enabled")}
    for layer in layers:
        kind = layer["name"]["type"]
        raw = layer["config"]
        _check_layer(raw, selected, project=kind == "project")
        if kind != "sessionFlags" and cx.PROFILE_NAME in raw.get("permissions", {}):
            raise ValueError("app-server cannot isolate a conflicting permission profile")
        if kind not in ("user", "sessionFlags") and raw.get("mcp_servers"):
            raise ValueError(f"app-server cannot isolate inherited MCP servers in {kind} configuration")
    _check_layer(effective, selected)
    if config.plan.git_env:
        # Some responses expose the shell policy only in the raw layers.
        # Disabled projects must not suppress the pair's defaults.
        active = [effective, *(layer["config"] for layer in layers if not layer.get("disabledReason"))]
        for settings in active:
            policy = settings.get("shell_environment_policy") or settings.get("shellEnvironmentPolicy") or {}
            if any(cx.git_config_variable(k) for k in policy.get("set") or {}):
                config.skip_git_env = True
                break
    features = effective.get("features") or {}
    if any(features.get(k) is not False for k in ("hooks", "plugins", "apps")):
        raise ValueError("app-server could not disable inherited hooks, plugins and apps")
    for name, entry in effective.get("mcp_servers", {}).items():
        if name not in servers or entry.get("enabled") is not False:
            raise ValueError(f"app-server cannot isolate inherited connector {name!r}")


def _isolation() -> tuple[list[str], dict, dict]:
    # Empty -c tables merge with user settings. Disable inherited servers explicitly.
    user_path = cx._user_config_path().resolve()
    user = _config_file(user_path)
    if cx.PROFILE_NAME in user.get("permissions", {}):
        raise ValueError("Codex config already defines the reserved claude_squared permission profile")
    _check_layer(user, ())
    args = ["-c", "features.hooks=false", "-c", "features.plugins=false", "-c", "features.apps=false"]
    disabled = {name: {"enabled": False} for name in user.get("mcp_servers", {})}
    if disabled:
        args += ["-c", "mcp_servers=" + connectors._toml(disabled)]
    return args, disabled, user


def _apply_config(target: dict, args: list[str]) -> None:
    """Decode exec's filtered -c leaves. Preserve literal keys in inline tables."""
    for flag, assignment in zip(args[::2], args[1::2], strict=True):
        if flag != "-c":
            raise ValueError("Expected a Codex config assignment")
        key, _, raw = assignment.partition("=")
        value = cx._toml.loads("value = " + raw)["value"]
        *parents, leaf = key.split(".")
        table = target
        for parent in parents:
            table = table.setdefault(parent, {})
        table[leaf] = value


def build_config(spec: PairSpec, *, new: bool, permission_mode: str | None = None,
                 model: str | None = None, effort: str | None = None,
                 history_only: bool = False) -> AppServerConfig:
    cwd = os.path.abspath(spec.cwd or os.getcwd())
    level = normalize_permission(permission_mode or spec.permission_mode)
    bo = spec.backend_options
    cx.CodexAdapter.validate_backend_options(level, bo, spawn=True)
    startup, disabled, user = _isolation()
    plan = cx.sandbox_plan(level, bo, pair_name=spec.name, cwd=cwd,
                           extra_dirs=spec.extra_dirs, require_profile=True)
    slug = cx.CodexAdapter._model_for(spec, model)
    options = {"model": slug}
    if effort or spec.effort:
        options["reasoning_effort"] = effort or spec.effort
    thread = {}
    if spec.context_window == "1m":
        thread.update(cx.CODEX_1M_CONFIG)
        windows = cx.context_windows(slug)
        if windows and windows[1]:
            thread["model_auto_compact_token_limit"] = int(windows[1] * .9)
    _apply_config(thread, plan.config_args)
    reserved = {"permissions", "default_permissions", "mcp_servers", "plugins", "hooks",
                "projects", "project_root_markers", "developer_instructions", *cx._SANDBOX_SHAPING_CONFIG}
    if reserved.intersection(thread):
        raise ValueError("app-server manages sandbox, connector and instruction configuration")
    cx.validate_codex_args(plan.extra_args)
    args = iter(plan.extra_args)
    for arg in args:
        flag, sep, value = arg.partition("=")
        if not sep:
            value = next(args)
        if history_only and flag in ("--color", "--output-schema"):
            continue
        if flag not in ("--enable", "--disable"):
            raise ValueError(f"{flag} is exec-only and cannot be applied by app-server")
        thread.setdefault("features", {})[value] = flag == "--enable"
    if history_only:
        # Valid feature switches are already represented in thread.features.
        plan.extra_args = []
    thread.setdefault("features", {}).update(hooks=False, plugins=False, apps=False)
    # Keep wrapper threads in their original mode until clear. Never append
    # the same instructions again through developer_instructions.
    text = cx.instructions_text(spec) if new or (spec.codex_instructions or {}).get("mode") == "developer" else None
    thread["developer_instructions"] = text or ""
    directories = []
    args = iter(plan.args)
    auto = False
    for flag in args:
        if flag == "--approve-for-me":
            auto = True
        elif flag == "--add-dir":
            directories.append(os.path.abspath(os.path.join(cwd, next(args))))
        elif flag == "-c":
            assignment = next(args)
            if assignment.startswith(("permissions.", "default_permissions=")):
                startup += ["-c", assignment]
            elif assignment.startswith("shell_environment_policy."):
                # Keep environment values in the thread RPC only.
                _apply_config(thread, ["-c", assignment])
            elif assignment != "sandbox_workspace_write.network_access=true":
                raise ValueError("Unmapped sandbox config assignment")
        elif flag == "-s":
            next(args)  # replaced with a named profile below
        elif flag != "--dangerously-bypass-approvals-and-sandbox":
            raise ValueError(f"Unmapped sandbox flag {flag}")
    if plan.mode == "profile" and plan.kind == "workspace":
        plan.writes = (cwd, *directories)
    profile = cx.PROFILE_NAME
    if plan.mode != "profile":
        # Native platforms have no Windows scratch/deny overlay. Define the
        # saved name even on a transition to unrestricted, for thread/resume.
        base = ":workspace" if plan.kind == "workspace" else ":read-only"
        default = ":danger-full-access" if plan.kind == "none" else profile
        startup += ["-c", f'permissions.{profile}.extends="{base}"',
                    "-c", f'default_permissions="{default}"']
        if plan.network:
            startup += ["-c", f"permissions.{profile}.network.enabled=true"]
    policy, reviewer = ("on-request", "auto_review") if auto else ("never", "user")
    startup += ["-c", f'approval_policy="{policy}"', "-c", f'approvals_reviewer="{reviewer}"']
    options.update(permissions=":danger-full-access" if plan.kind == "none" else profile,
                   approvalPolicy=policy, approvalsReviewer=reviewer,
                   collaboration_mode="plan" if level == "plan" else "default")
    if options.get("reasoning_effort"):
        thread["model_reasoning_effort"] = options["reasoning_effort"]
    user_path = cx._user_config_path().resolve()
    for root in (cwd, *directories):
        try:
            for folder in _project_paths(root):
                path = folder / ".codex" / "config.toml"
                if path.resolve() != user_path:
                    _check_layer(_config_file(path), (), project=True)
        except OSError as exc:
            raise ValueError(f"app-server cannot verify project configuration for {root}. Check the directory or use exec.") from exc
    selected, notes = connectors.select(spec.mcp_whitelist, "codex", cwd)
    _check_layer(user, {server.name for server in selected})
    plan.spawn_notes.extend(notes)
    # A thread-level table replaces the startup flag before Codex merges
    # user config. An empty table here would reactivate inherited servers.
    thread["mcp_servers"] = disabled | {
        server.name: dict(server.definition, enabled=True,
                          default_tools_approval_mode=connectors.connector_access(level, "codex"))
        for server in selected
    }
    return AppServerConfig(cwd, directories, plan, startup, thread, options)


def turn_policy(config):
    """Use the same explicit policy for thread setup and every turn/start."""
    return dict(permissions=config.options["permissions"],
                approvalPolicy=config.options["approvalPolicy"],
                approvalsReviewer=config.options["approvalsReviewer"],
                runtimeWorkspaceRoots=[config.cwd, *config.directories])


def validate_settings(config, settings, method):
    expected = turn_policy(config)
    profile = settings.get("activePermissionProfile") or {}
    if profile.get("id") != expected["permissions"]:
        raise RuntimeError(f"{method} did not confirm the requested permission profile")
    if expected["permissions"] == cx.PROFILE_NAME:
        base = ":workspace" if config.plan.kind == "workspace" else ":read-only"
        if profile.get("extends") != base:
            raise RuntimeError(f"{method} did not confirm permission profile base {base}")
        # A read-only base with a writable TEMP projects to workspaceWrite.
        # Check for explicit widening without inferring the base from that label.
        writable = {cx._norm_path(config.plan.scratch)} if config.plan.scratch else set()
        if config.plan.kind == "workspace":
            writable.update(cx._norm_path(p) for p in expected["runtimeWorkspaceRoots"])
        for field in ("sandbox", "sandboxPolicy"):
            if field not in settings:
                continue
            sandbox = settings[field]
            if (not isinstance(sandbox, dict) or sandbox.get("type") == "dangerFullAccess"
                    or (sandbox.get("networkAccess") is True and not config.plan.network)):
                raise RuntimeError(f"{method} widened the requested sandbox")
            explicit = sandbox.get("writableRoots", [])
            if not isinstance(explicit, list) or any(
                    not isinstance(root, str) or not os.path.isabs(root) or cx._norm_path(root) not in writable
                    for root in explicit):
                raise RuntimeError(f"{method} reported an unexpected writable root")
    for key in ("model", "approvalPolicy", "approvalsReviewer"):
        if settings.get(key) != config.options[key]:
            raise RuntimeError(f"{method} did not apply {key}")
    if settings.get("cwd") and cx._norm_path(settings["cwd"]) != cx._norm_path(config.cwd):
        raise RuntimeError(f"{method} changed the working directory")
    # Open replies expose the roots directly. Newer settings notifications
    # carry them inside environments. Older notifications omit them entirely.
    roots = expected["runtimeWorkspaceRoots"]
    sources = []
    if "runtimeWorkspaceRoots" in settings or method != "thread/settings/updated":
        sources.append(settings)
    if "environments" in settings:
        environments = settings["environments"]
        if not isinstance(environments, list) or len(environments) != 1:
            raise RuntimeError(f"{method} changed workspace environments")
        sources.extend(environments)
    for source in sources:
        if source.get("cwd") and cx._norm_path(source["cwd"]) != cx._norm_path(config.cwd):
            raise RuntimeError(f"{method} changed the workspace directory")
        actual = source.get("runtimeWorkspaceRoots") or []
        if {cx._norm_path(p) for p in actual} != {cx._norm_path(p) for p in roots}:
            raise RuntimeError(f"{method} did not confirm workspace roots")


def open_thread(call: Callable, config: AppServerConfig, thread_id=None, *, fork=False):
    """Apply the same policy on start, resume and fork. Never accept a silent downgrade."""
    thread = config.thread
    if config.skip_git_env:
        policy = thread["shell_environment_policy"]
        env = {k: v for k, v in policy["set"].items() if not cx.git_config_variable(k)}
        thread = {**thread, "shell_environment_policy": {**policy, "set": env}}
    params = dict(turn_policy(config), model=config.options["model"], cwd=config.cwd, config=thread)
    if thread_id:
        params["threadId"] = thread_id
        params["excludeTurns"] = True
    if not thread_id or fork:
        params["threadSource"] = cx.THREAD_SOURCE
    method = "thread/fork" if fork else "thread/resume" if thread_id else "thread/start"
    reply = call(method, params)
    sid = reply["thread"]["id"]
    if not sid or (fork and sid == thread_id) or (thread_id and not fork and sid != thread_id):
        raise RuntimeError(f"{method} returned an unexpected thread ID")
    validate_settings(config, reply, method)
    return sid
