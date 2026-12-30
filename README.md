# claude-squared

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE.txt)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![CI](https://github.com/AlvarEhr/claude-squared-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/AlvarEhr/claude-squared-mcp/actions/workflows/ci.yml)
[![MCP](https://img.shields.io/badge/MCP-server-green.svg)](https://modelcontextprotocol.io/)

A local MCP server that exposes long-running coding-agent CLI sub-sessions as addressable "pairs" — **Claude Code** sessions and, since v0.13.0, **OpenAI Codex** threads, behind the same tools and one backend-neutral vocabulary. Gives the calling Claude session true recursion (children can spawn their own sub-agents), persistent context across turns, per-pair specialization (system prompt, allowed tools, MCP scope), and native slash-command support via stream-json (Claude).

## Why

Claude Code's built-in `Agent` tool spawns single-shot sub-agents that can't recurse, can't be addressed by name across turns, and can't have specialized configs. `Agent Teams` adds named teammates but those still can't spawn their own sub-agents (no `Agent` tool inside them).

A pair is a `claude --print --resume <uuid>` session (or a Codex thread) that you address by name. The MCP wraps the lifecycle so a pair becomes a first-class teammate that:
- Spawns its own sub-agents (it has the full `Agent` tool by default)
- Survives across your context compactions (registry on disk)
- Has its own per-pair config (system prompt, allowed tools, MCP scope)
- Supports native `/compact`, `/context`, `/skill-name` via stream-json (Claude)
- Auto-tracks token usage and warns at ≥60% context fill
- Can run on either backend — mixed fleets (a Claude reviewer next to a Codex implementer) use one set of tools and one vocabulary

## Install

```bash
pip install -e .
```

Requires Python ≥3.10 and at least one backend CLI: `claude` (Claude Code 2.1.117+ for `--session-id` support) and/or `codex` (the Codex CLI, 0.153+; the Desktop-managed build under `%LOCALAPPDATA%/OpenAI/Codex/bin/` is found automatically and followed across the Codex app's updates, or set `CLAUDE_PAIR_CODEX_PATH`).

If a plan-billed Claude pair reports that the CLI is not logged in, the user
must run `claude auth login` in a terminal. Pairs cannot sign in themselves.
Expired OAuth failures include the CLI's explanation, rather than a truncated
JSON blob. API-billed pairs retain their separate API-key/credit guidance.

## Install — two paths

### As a Claude Code CLI MCP server

```bash
claude mcp add --scope user pair --transport stdio -- python -m claude_squared
claude mcp list   # should show: pair: python -m claude_squared - ✓ Connected
```

In a fresh Claude Code session, you'll see `mcp__pair__*` tools available. A user-scope registration propagates to Claude Desktop sessions too.

### As a Claude Desktop extension (MCPB bundle)

Download `claude-squared-<version>.mcpb` from the
[Releases page](https://github.com/AlvarEhr/claude-squared-mcp/releases) and open
it with Claude Desktop, or build and install it yourself:

```bash
python scripts/build_and_install_extension.py --install
```

This packs an `.mcpb` to `dist/claude-squared-<version>.mcpb` (verified
byte-for-byte against `src/`; `--verify BUNDLE` checks an existing one) and
extracts it into your platform's Claude Extensions directory:
- Windows: `%APPDATA%\Claude\Claude Extensions\local.claude-squared\`
- macOS: `~/Library/Application Support/Claude/Claude Extensions/local.claude-squared/`
- Linux: `~/.config/Claude/Claude Extensions/local.claude-squared/`

Restart Claude Desktop after installing. (Don't install both paths — you'd get duplicate tools.)

> **Upgrading**: **restart every open Claude and Codex session after installing** any version. v0.13.0 migrated the registry in place to the backend-neutral vocabulary (a `registry.v2.backup.json` is kept) and a pre-0.13 process would drop the new spellings; v0.14.0 changed the cancellation protocol (per-task `<task_id>.cancel` files) and a pre-0.14 process only understands the compatibility stop marker. An MCP process keeps the code it loaded until it exits; from 0.27, under Claude Code, it exits by itself once idle (see Updates).

### Updates (0.27)

Each Claude session runs its own claude-squared server, which keeps the code it
loaded. From 0.27 a server notices when the installed code changes on disk (a
`git pull` or merge into an editable install, a `pip install`) and, under
Claude Code, switches by itself:

- About once a minute it compares the package files' sizes and modification
  times with what it loaded; contents are hashed only when those change (a
  touch with identical contents is ignored), and a tree that is still changing
  is left alone for another check.
- It exits only at a fully idle moment: nothing for 5 minutes (no MCP request,
  no output from any of its warm pairs), no request in flight, no warm runtime
  with a turn open, background work, a pending wake-up or a self-woken turn,
  no async task owned by this server (running, queued or finishing), no pair
  lock held. Busy, it keeps checking.
- Before exiting it compiles every source file and imports the new code in a
  child Python. If that fails it stays up on the old code, logs the error once
  (to its stderr, which Claude Code keeps with the server's MCP logs) and
  checks again when the code changes again.
- It closes its idle warm runtimes the way a manual restart does: their stdin
  is closed and each Claude CLI exits by itself; nothing is killed. Persistent
  pairs are closed too and start again at their next send. As with a manual
  restart, schedules held inside a pair's CLI (`/loop` wake-ups, session-only
  crons) end with it. If a closed CLI is still finishing (a turn it started
  as it closed, or an update attempt called off midway), sends to that pair
  wait for it, then fail NOT DELIVERED with "retry". It logs `code
  updated on disk (old -> new …); idle, exiting so the next call starts the new
  code` and exits with code 0. Nothing is lost or handed off, so no restart
  receipts or loss notes are written. Claude Code starts a fresh server, on
  the new code, at the next pair tool call (measured on CLI 2.1.332–2.1.345);
  that call answers normally.

Only Claude Code is known to restart a server that exited, so the server
switches by itself only when the connected host identifies as Claude Code.
Under any other host (Codex Desktop, Claude Desktop's chat app) it keeps
running and reports `update pending (…): restart this session to use it`. The
Desktop extension (`.mcpb`) does not self-update: Claude Desktop installs
extension updates and restarts their servers itself.

While a server waits, `pair_runtimes` and `pair_settings_get` end with `This
server: update pending (…)` and the reason.

The first version with this needs one manual restart of each session (an older
server never exits by itself). Turn it off with
`pair_settings_set(auto_update=False)`: every server then keeps its code until
restarted. `CLAUDE_SQUARED_AUTO_UPDATE=off|on` in the server's environment
overrides the setting. A pre-0.27 server that writes the settings
(`pair_settings_set`) drops `auto_update` from `defaults.json`, which turns it
back on; set it again after the last old server is gone.

A tool call that reaches a server just as it exits is refused with "claude-squared
is restarting to load updated code; this call was not run. Call again", and
nothing ran. A call cut off without a reply ends with `Connection closed`.
Either way, calling again starts the new server (measured on CLI 2.1.339).

**Maintainers:** with an editable install, anything that changes the files in
the checkout deploys to every idle server within a few minutes: switching
branches, stashing, rebasing, bisecting. Do that work in a separate worktree.

## Quick start

```python
# In a Claude Code session with this MCP loaded:

# Create a Claude pair
pair_create(name="reviewer", purpose="Reviews diffs",
            system_prompt_append="You are a senior code reviewer focusing on security.",
            allowed_tools=["Read", "Glob", "Grep", "Bash(git diff*)"])

# Create a Codex pair (model alias picks the current-generation Sol; 1m window for big repos)
pair_create(name="impl", backend="codex", model="sol", context_window="1m",
            permission_mode="workspace", cwd="/path/to/repo")

# Send a message — the reply comes back with a footer (ctx %, model, duration, log range)
pair_send(name="reviewer", message="Review the changes in src/auth.py")

# When context fills up (≥60% triggers a warning in the footer — or context_alert_at, if the pair sets one)
pair_compact(name="reviewer")  # native /compact via stream-json (Claude only)
pair_compact(name="reviewer", steering_prompt="Focus on what was reviewed and any unresolved findings.")
```

## Backends: Claude Code, Codex and Antigravity

On Windows, tool-capable CLI processes start with a hidden console that ordinary
console children can inherit. Short version/help queries and cancellation
helpers run without a console. Redirected output and cancellation behavior are
preserved. A command that explicitly creates or shows another window can still
display it. See [Windows launch verification](docs/windows-hidden-spawn.md).

| | Claude (`backend="claude"`, default) | Codex (`backend="codex"`) |
|---|---|---|
| Session | `claude --print --resume <uuid>` with a warm stream-json runtime | Codex thread, one `codex exec` process per turn by default or a warm `codex app-server` runtime |
| Models | any alias/id the CLI accepts (`opus`, `claude-opus-5`, `fable` …) | slugs from `~/.codex/models_cache.json` (`gpt-5.6-sol` …) or tier aliases `sol` / `terra` / `luna` / `astra` |
| Default model | `opus` (floating alias → the CLI's current Opus; 1M window) | current generation, **Sol > Terra > Luna**, read live from the cache |
| Never a default | Fable (plan-gated; warns, sticks once set) | Astra (plan-gated; warns, sticks once set) |
| Effort | low/medium/high/xhigh/max — default `high` | low/medium/high/xhigh/max + `ultra` (multi-agent; where the cache lists it) — default `high` |
| Context window | `default` (1M on Opus 5 / Fable already) or `1m` (`[1m]` tier) | `default` ≈ 258k usable, `1m` ≈ 828k usable (server clamps the marketing 1M) |
| Compact / skills / `/context` | native via stream-json | `pair_compact` uses `thread/compact/start`. `pair_context` uses live app-server counts or the rollout. `pair_invoke` is unavailable. |
| Sub-agents | Agent tool; self-woken turns tracked | Codex's own delegation (`ultra`); no self-woken machinery |
| Permission enforcement | permission-mode classifier | OS sandbox (`read-only` / `workspace-write`) + the `codex-auto-review` "guardian" for escalations at `auto` |
| Footer extras | cost in USD | `📊 plan usage` (weekly quota %), `🛡 guardian review` verdicts |

**Codex plan usage (0.31).** The plan's rate-limit position belongs to the
whole account, so the server keeps the newest figure any Codex pair reported
(exec rollouts and the app-server's rate-limit updates) in
`~/.claude/pairs/codex_plan.json`, with its reset time and when it was seen.
`pair_status` and `pair_list` show it for Codex pairs, e.g. `Codex plan: 90%
of 7-day limit, resets Dec 22 14:14, seen 2 h ago`. At 85% or above of a
window that has not reset yet, `pair_send_async` and `pair_send` to a Codex
pair add a warning line; the send is never blocked.

**Floating vs pinned models.** A family/tier alias (`opus`, `sol`) follows whatever generation the backend currently resolves it to — a 5.6 → 5.7 bump upgrades the pair automatically. A numbered id (`claude-opus-5`, `gpt-5.6-sol`) stays pinned; you get a one-time `🆕` nudge when a newer generation of that tier is listed. Codex deprecation notices from the cache (e.g. `gpt-5.4-mini` retiring) surface the same way.

**Context window for Codex.** The default window is what Codex itself uses (~258k usable tokens). `context_window="1m"` passes `model_context_window=1000000` (what the Codex app writes); the server clamps it to the model's ceiling — 828,400 usable on the 5.6 family — and the auto-compact threshold is set to 90% of that effective window (the documented 900,000 would sit above the clamp and never fire). It costs more tokens per turn. **If the pair will scour large files or whole repos, pick `1m`** — a compaction (manual or automatic) costs a full-context turn and loses detail, so the window is the budget. `pair_create` says so when a Codex pair is created with the default window.

**`backend_options` on Claude (0.17.0).** Two keys, both re-applied at every spawn: `settings`, a settings JSON object merged with the `ultracode` key into the pair's one `--settings` flag (set Ultracode with its parameter, not here), and `args`, raw CLI tokens that end every spawn's command line (the list starts with a flag). Anything that would loosen the pair outside its `permission_mode` / `allowed_tools` / `extra_dirs` / `mcp_whitelist` is refused. `settings` is an allowlist: `permissions` with only `deny`, `ask` and `blockReadsOutsideWorkingDirectories: true`; `env` with Claude Code's own timeout, output-limit and telemetry variables only (`BASH_DEFAULT_TIMEOUT_MS`, `BASH_MAX_TIMEOUT_MS`, `BASH_MAX_OUTPUT_LENGTH`, `MAX_THINKING_TOKENS`, `CLAUDE_CODE_MAX_OUTPUT_TOKENS`, `MCP_TIMEOUT`, `MCP_TOOL_TIMEOUT`, `MAX_MCP_OUTPUT_TOKENS`, `DISABLE_TELEMETRY`, `DISABLE_ERROR_REPORTING`, `DISABLE_AUTOUPDATER`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, `CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR`); and `model` (inert: every spawn passes `--model`), `outputStyle`, `language`, `alwaysThinkingEnabled`, `attribution`, `includeCoAuthoredBy`, `includeGitInstructions` and `bashOutputMaxChars`. Everything else is refused, notably `permissions.allow` / `defaultMode` / `additionalDirectories`, `autoMode` (its rules replace the auto-mode classifier's), `hooks`, the command helpers (`apiKeyHelper`, `awsAuthRefresh`, `otelHeadersHelper` …), `enabledPlugins`, `sandbox` and `cleanupPeriodDays` (it governs all your transcripts); an `env` variable can change what the pair's commands run or where it connects (`CLAUDE_CODE_SHELL_PREFIX`, `CLAUDE_CONFIG_DIR`, `ANTHROPIC_*`, `PATH` …), hence the list. In `args`, `--setting-sources`, `--managed-settings`, `--restricted`, `--safe-mode`, `--bare`, `--permission-prompt-tool`, `--plugin-dir` / `--plugin-dir-no-mcp`, `--project-config-root`, `--agent(s)`, the team-member flags (`--team-name` …, whose permission requests go to a team lead), `--chrome` (your real browser, past `mcp_whitelist`), `--disable-slash-commands` (it takes `/compact`, `/context` and `pair_invoke` with it) and the flags that would lose, cut, move, hand off or never start the session (`--no-session-persistence`, `--resume-session-at`, `--worktree`, `--bg`, `--routine`, `--exec`, `--version`, `--` …) are refused. Flags the pair sets itself or a field covers (`--settings`, `--model`, `--permission-mode`, `--disallowed-tools`, `--tools`, `--output-format`, `--resume` …) are refused too, and the refusal names the field to use instead. Other keys are refused on Claude, and `settings` on Codex (Codex takes `config`). A stored value that can't be used refuses the spawn rather than silently dropping, say, a deny rule in `settings`. **Keep secrets out of both:** they travel on the claude command line (visible in a process listing) and sit in `registry.json`; tool results mask `settings.env` values, but that is display only.

### Antigravity (Gemini) pairs

`backend="antigravity"` (aliases `agy`, `gemini`; never inferred from a model)
runs Gemini, or any other model agy offers, through Google's official
Antigravity CLI over ACP, on your own Google plan. Each pair gets one warm
`agy acp` process. The pair supports send, steer and `send_now`, stop, fork,
`pair_compact`, `pair_context`, transcript and tool detail. Audio and image
files can be sent by putting their path in the message, and generated images
are collected into the task's report. `permission_mode` is required at create,
and the default model is `gemini-4-neon` (effort: agy's thinking level, default
`high`). Not supported: `pair_invoke`, rewind, handoff, connectors, API
billing and plan usage. Setup, the level table, the auto disclosure and the
operating rules are in [docs/antigravity.md](docs/antigravity.md).

### Permission levels (one vocabulary, translated per backend)

| Level | Meaning | Claude `--permission-mode` | Codex `exec` | Antigravity (`agy acp`) |
|---|---|---|---|---|
| `read-only` | reads only; every write/exec is denied **and reported back to you** (agy: approved commands run in its write- and network-blocking sandbox) | `manual` (`default` on older CLIs) | `-s read-only` | `default` + `--sandbox`; sandboxed `run_command` only |
| `plan` | Claude's planning workflow (reads + a written plan) | `plan` | `-s read-only` (nearest) | `plan` + `--sandbox` |
| `workspace` | edits + commands inside cwd/`extra_dirs` without review; outside → denied and reported | `acceptEdits` | `-s workspace-write` | `default` + `--sandbox`; edits inside the workspace, commands can't write |
| `auto` (default) | in-workspace work auto-approved; escalations judged by the backend's own reviewer | `auto` | `--approve-for-me` (workspace-write sandbox + guardian review) | `auto`: agy decides (disclosed at create) |
| `unrestricted` | no gates at all (Codex: no sandbox, network included) | `bypassPermissions` | `--dangerously-bypass-approvals-and-sandbox` | `--dangerously-skip-permissions` |

Antigravity pairs need an explicit `permission_mode`, and their workspace contents are readable at every level; see [docs/antigravity.md](docs/antigravity.md).

Old spellings (`default`, `dontAsk`, `acceptEdits`, `bypassPermissions`, `workspace-write`, `approve-for-me` …) are accepted as input aliases forever; outputs and the registry use the neutral names. Nuances: Claude's `plan` still allows Bash, so it is looser than `read-only`; Claude's `workspace` auto-accepts edits but Bash still needs permission (denied and reported headless), while Codex's `workspace-write` allows sandboxed commands. On Windows, Codex needs `[windows] sandbox = "elevated"` in `~/.codex/config.toml` for `workspace-write` (the Codex app writes it; without it the sandbox silently runs read-only — the pair's footer says so).

A denied action produces a one-line `⛔ PAIR HANDOFF` notice requiring the USER's explicit authorization before retrying. `pair_poll(..., verbose=True)` includes the full block with the pair's level, blocked actions and remedies. At `auto`, a Codex escalation is judged by the guardian model; its verdict and rationale appear as `🛡 guardian review: allow|deny — …`.

### Choosing a Codex runtime

**Exec is the default.** Choose `appserver` for mid-turn follow-ups, streaming
context updates and a warm process. Both runtimes use the same installed Codex
binary and signed-in account. No additional installation is needed.

```python
pair_create(name="scout", backend="codex", model="luna", effort="low",
            backend_options={"runtime": "appserver"})
pair_send_async("scout", "Run the tests and explain any failures.")
pair_send_async("scout", "Focus on the parser first.")
```

Use `pair_update(name, backend_options={"runtime": "exec"})` to switch back.
Include any other backend options you want to keep. Switching preserves the
thread ID. A pair's explicit choice wins over `pair_settings_set(codex_runtime="appserver")`
or `"exec"`. The global setting applies to unpinned pairs at their next spawn.
An active turn keeps its owner and runtime. A detached exec finishes before
a new send can resume its thread.

The warm runtime starts `codex app-server` over stdio. Each launch uses exec's
binary discovery, including the Codex app's managed updates. `pair_info` and
`pair_runtimes` show the installed and running versions. At startup the client
checks configuration layers in the working directory and extra roots. It
requires confirmation of the model, approval route, workspace roots and named
permission profile. A failed launch surfaces the error without retrying on exec.

- Idle app-server processes expire after ten minutes unless `persistent=True`.
  A send from another MCP server requests the idle writer's retirement,
  even for persistent pairs. The request names one runtime generation.
  A busy writer stays in place. If release times out, check the owning PID
  in the error. The next send resumes the same thread. Windows job objects
  stop the process tree when the MCP owner exits. On POSIX, explicit force
  stop kills the process group. After abrupt owner death, a command or
  descendant may survive. Check for running work before resending an orphaned task.
- `pair_stop` cancels the app-server prompt. **A running shell command can still finish.**
  A stop requested before the turn ID arrives is sent as soon as Codex
  assigns the ID. If the interrupt RPC fails, the task reports failure and
  the runtime closes. Use `force=True` to kill the tree and resume on the next send.
  Once the task has stopped, only the owning MCP session can force-stop
  its idle runtime. A hard timeout cancels, allows a short grace period,
  then tears down the tree.
  `hard=True` also rotates the thread and discards its context.
- `pair_compact` uses `thread/compact/start`. `pair_fork` uses `thread/fork`.
  Rewind lists native turns and sends `thread/revert` with the selected
  `beforeTurnId`. A follow-up belongs to the original turn. Rewinding that
  turn also removes its follow-ups. Exec uses rollback-aware rollout
  boundaries. If Codex stores retained history in a separate base after a
  revert, both runtimes use native history and rewind for that thread.
  The local file then contains only changes since the base. Rewind refuses
  to create an incomplete backup. Use `archive=False` only if you accept
  rewinding without a backup.
- The warm runtime passes the same Windows sandbox profiles, scratch environment
  and developer instructions as exec. Plan uses native plan collaboration mode.
  App-server reads user configuration. The bridge disables inherited MCP
  servers, plugins, apps and hooks, then enables selected connectors.
  The client refuses unverifiable configuration, including custom project root
  markers, project MCP servers, conflicting permission profiles and inherited
  per-tool overrides on selected connectors. Exec-only `--color` and
  `--output-schema` options are also refused.
- A recorded sandbox breach on creation or send stops app-server and blocks that
  policy across server restarts. Inspect partial work and fix the configuration.
  The error identifies the specific marker in `pairs/appserver-blocked/` for manual
  removal after verification. A server that discovers a late breach requests
  retirement of the original writer, even in another MCP process. Exec uses
  separate breach records.
- **Pending sandbox verification.** A stop or pipe failure before a complete
  prompt can be delivered releases its receipt automatically. When delivery
  is uncertain, the thread stays blocked until its rollout contains the
  expected `turn_context`. Reusing the pair name for a new thread is safe.
  If the record never arrives, wait for the pair to become idle and call
  `pair_stop(name, recover_appserver="<full thread ID>")` with the ID from the error.
  Use this option alone. Recovery refuses busy pairs and threads registered
  under multiple names. It retires the idle writer and rereads the rollout
  under the pair lock. A breach blocks the policy. A clean record completes
  verification. Turn activity without a profile keeps the receipt in place.
  Inspect the rollout from the byte offset in the error and check for partial
  work. Only a readable tail with no turn activity allows release without a
  profile. Recovery logs that release as `[recovery]` in `main.log`.
  Delivery remains uncertain. Recovery never resends a prompt or removes
  a breach marker.
  Failed creation stops its runtime automatically. Forgetting a pair and
  reusing a policy both recheck late evidence. Leave receipt files in place.
- Send and steer text beginning with a slash is literal, including `/status`
  and `/logout`. The client sends them as text inputs to the native API.
- Auto uses Codex's `auto_review` reviewer. Approval requests that reach
  the client are declined and logged as `[denied]`. Unknown requests are
  rejected. Failed reads without diagnostics are reported as unclassified.
- Live context comes from `thread/tokenUsage/updated`. Plan percentages use
  `account/rateLimits/updated` notifications, with the rollout as a fallback. Tool details use the same
  `T-N` IDs and files as exec.

### Codex exec specifics

- **Which `codex` runs.** Re-resolved on every spawn: `CLAUDE_PAIR_CODEX_PATH`, else the `CODEX_CLI_PATH` the Codex app records in `~/.codex/config.toml`, else the newest `%LOCALAPPDATA%/OpenAI/Codex/bin/<hash>/codex.exe`, else `codex` on `PATH`. The app's updater replaces that folder and rewrites the path, so open sessions follow an update without a restart (0.16.2); each turn's `CODEX TURN START` line in `main.log` names the binary it ran.
- **Config isolation.** Pairs run with `--ignore-user-config` (your `~/.codex/config.toml` mounts MCP servers, Desktop plugins and hooks a pair shouldn't inherit — including this MCP itself) and re-add a whitelist of keys the sandbox needs: `windows.sandbox`, `sandbox_workspace_write`, `model_provider(s)`, `web_search`, `shell_environment_policy`. Extra `-c key=value` overrides go through `backend_options={"config": {...}}`.
- **Per-call model + effort + sandbox.** Codex never inherits them from the thread; the adapter re-passes them on every send, exactly like `claude --model`.
- **System prompt.** `codex exec` has no system-prompt flag; since 0.19 `system_prompt_append` / `profile_name` (and, on Windows, the sandbox note below) go in as `developer_instructions` — re-sent on every turn and to `pair_compact`, because Codex rebuilds a thread's instructions at every compaction from the current settings and drops them if they aren't passed. A change (`pair_update(system_prompt_append=…)`, an edited profile file) takes effect at the thread's next compaction or `pair_clear`; `pair_info` says when the text changed. Threads created before 0.19, adopted or handed-off threads, and instructions over ~28K command-line characters keep the older form: the thread's first user message (persisted in history, but a long thread's compaction may summarise it away) — `pair_clear` moves such a pair to developer instructions.
- **Skills and `AGENTS.md`.** Pairs load skills from `<workspace>/.codex/skills` and `<workspace>/.agents/skills` (and Codex's bundled `~/.codex/skills/.system`), not from your `~/.codex/skills` (that comes with the user config pairs ignore). Repo and user `AGENTS.md` files are read.
- **Threads are tagged** `thread_source = claude-squared` in Codex's own store, so they're distinguishable in the Codex app.
- **`pair_rewind` works** (Codex resumes from the rollout JSONL); the adapter re-syncs Codex's sqlite history projection so `pair_fork` keeps working afterwards.
- **`pair_compact` works** through `codex app-server` (stdio JSON-RPC: `thread/resume` → `thread/compact/start`); `codex exec` itself has no compaction command (a literal `/compact` is just text to the model). The daemon starts the Desktop's plugin MCP servers first (~10 s); this MCP is excluded so nothing recurses. Codex compaction takes no steering text, and its post-compaction size is an estimate until the next reply's footer.
- **`pair_stop`** tree-kills the in-flight turn (the thread resumes cleanly on the next send). From another MCP process it writes the task's `<task_id>.cancel` file (the owner's turn polls it ~1/s and tree-kills itself) plus the per-pair marker the terminal `stop` command uses, for owners still on pre-0.14 code.
- **A turn survives its MCP server** (0.16.0). `codex exec` writes its events to files under `logs/<pair>/turns/`, so if the MCP process that launched a turn dies (a crash, a restart, a stray `taskkill`), the turn keeps running: `pair_poll` shows it as DETACHED, and when it finishes the next observer recovers the result exactly once ("recovered after owner death"). Sends wait behind it; `pair_stop` still stops it. `wait.py` exits 7 when a detached turn has finished and its result is waiting to be collected.
- **Live context and the context alert** (0.16.0) come from the rollout's latest `token_count`. The rollout can lag one tool call (the count for a call that starts a long command lands after the command finishes), and Codex's own compaction point is estimated unless `model_auto_compact_token_limit` is set.
- **`pair_tool_detail` works** for turns run since 0.14.0: each item's full started/completed events are kept under `logs/<pair>/codex-tool-items/T-N.json`. Older turns only have the log previews and say so.
- **Unavailable models** (not on your ChatGPT plan) are refused by the API with HTTP 400 — `pair_create` warns when a slug isn't listed in the cache, and a failed turn is labeled `⛔ MODEL UNAVAILABLE`.

### The Codex sandbox on Windows (0.19)

Sandboxed commands run as a separate local user (`CodexSandboxOffline`, or `…Online` with network) in the `CodexSandboxUsers` group. Measured on codex-cli 0.164 (alpha); what claude-squared does about each limit:

| | What happens in the sandbox | What claude-squared does / what you do |
|---|---|---|
| Temp files | The whole user Temp used to be writable at `workspace`/`auto`, and nothing at `read-only` (pytest, vitest and PowerShell broke there) | Each pair gets its own scratch folder, `~/.claude/pairs/scratch/<pair>`, as `TEMP`/`TMP`/`TMPDIR`, writable at every sandboxed level; the shared Temp is not writable. Created at the first spawn, kept across `pair_clear`/`pair_rewind`, removed by `pair_forget` |
| Sandbox mode | — | Every sandboxed level runs on a Codex permission profile (`:read-only` or `:workspace` + the scratch folder) when the Codex build supports profiles (checked once per binary, no model call). Without them: plain `-s read-only` (no scratch) or `-s workspace-write`. A read-only level never passes `--approve-for-me` (which implies workspace-write), whatever `backend_options` says. After every turn the profile Codex recorded is checked; if a turn at **any** level was less confined than asked (an unexpected writable root, network on), the build is marked and **every** Codex pair falls back to the plain flags. A false mark (the result names it with `⚠ SANDBOX`) is cleared by deleting `~/.claude/pairs/codex_profile_unsupported.json`; a Codex update starts fresh anyway, since the mark is per binary |
| Credentials | `~/.claude` and `~/.codex` are readable by the sandbox group, so a sandboxed command could read your Claude login, API key and Codex login | On a profile-capable build `workspace`, `read-only` and `plan` deny reads of `~/.claude/.credentials.json`, `~/.claude/pairs/api_key`, `~/.codex/auth.json` and `~/.claude.json` — a partial list: other secrets the sandbox group can read stay readable. Codex implements the denial as a **permanent** `CodexSandboxUsers:(DENY)(R)` entry on each file: it stays after the pair is gone and applies to every Codex sandbox on the machine, existing pairs included (you and the unsandboxed codex process are unaffected; a `claude` or `codex` CLI run *inside* a Codex sandbox can no longer log in). Undo per file: `icacls <file> /remove:d CodexSandboxUsers`. Escalation-capable profiles (`auto`, including native approval overrides) omit the deny-read entries because they break Codex's escalation setup (`setup refresh had errors`); existing permanent entries still protect sandboxed reads by auto pairs. Auto does not install entries on new files. A program that replaces a file atomically (a token refresh) drops the entry until the next `workspace`/`read-only`/`plan` turn re-applies it, and a command already running in the sandbox can read a file replaced under it. `CLAUDE_PAIR_CODEX_DENY_READ` (paths separated by `;`, empty for none) replaces the list. Verified with `[windows] sandbox = "elevated"` (commands run as `CodexSandboxOffline`, a group member); another sandbox mode may run them as you with a restricted token, where the group deny doesn't apply — the create result says so. Without profiles, no new deny entries are applied; existing permanent entries still take effect. Whether Codex re-applies the entry before each command or once per turn is not verified |
| Deletes | Plain `Remove-Item` works; `Remove-Item -Force` is refused before it runs at `workspace` | Reported as a denial ("never ran") with the remedies: rephrase, or `auto` |
| Git ownership | Git can reject repositories owned by your account and warn about your global ignore file | On Windows, sandboxed app-server and exec pairs (including `read-only` and `plan`) set `safe.directory` for the exact `cwd` and `extra_dirs` paths and clear `core.excludesFile` for their shell commands. Existing Git configuration variables take precedence. Check `pair_info` for conflicts or the turn notes for project settings detected at app-server startup. Unrestricted pairs keep your settings. |
| Git commits | `.git` is write-protected by Codex itself (no setting changes it) | At `auto` the model can request escalation (the auto-reviewer judges it); at `workspace` an escalation request is refused before it runs — commit as the manager, or use `auto` |
| Sibling worktrees | Writes outside the pair's roots fail | Add them with `extra_dirs` (writable at `workspace`/`auto`; never at `read-only`) |
| Network | Off at `workspace` and `auto` | `backend_options={"network": true}` turns it on. HTTPS from PowerShell (`Invoke-WebRequest`) and `curl.exe` fails in the sandbox (Schannel); Python works, and git works because the pair's env sets `http.sslBackend=openssl` through `GIT_CONFIG_*` (skipped with a note if you already use those variables). Refused at `read-only` |
| Python | A Python installed under `%LOCALAPPDATA%\Programs` isn't readable by the sandbox user | `pair_create` checks that `python` on `PATH` runs in the sandbox and, if not, names the fix you run yourself: `icacls "<python dir>" /grant "CodexSandboxUsers:(OI)(CI)RX" /T` — or give the pair a Python inside its workspace |
| Processes | `Get-Process`, `Stop-Process -Id` and Python's `Popen.terminate` work; `tasklist`, `taskkill` and CIM queries are denied | — |
| Headless Chrome/Edge | Exits at once without `--no-sandbox` | — |

The scratch folder, the sandbox note and the credential denial apply on Windows only; on other platforms exec uses native flags and app-server uses named permission profiles. Every sandboxed Codex pair created on Windows also gets a short **sandbox note** in its instructions summarising the rows above for the model (`backend_options={"sandbox_note": false}` leaves it out). On Windows `backend_options.config` can no longer set the keys these features manage (`default_permissions`, `permissions.*`, `sandbox_workspace_write.*`, `TEMP`/`TMP`/`TMPDIR`, whole-table `shell_environment_policy`) or that shape the sandbox around `permission_mode` (`sandbox_mode`, `approval_policy`, `approvals_reviewer`, `sandbox_permissions`, `profile(s)`); `developer_instructions` is refused on every platform. `backend_options.args` (new values) takes only `--enable`, `--disable`, `--color` and `--output-schema`, each with one value — an allowlist, because the exec CLI has hidden aliases (0.164: `--yolo` = `--dangerously-bypass-approvals-and-sandbox`, `--not-so-yolo` = `--approve-for-me`; older CLIs: `--full-auto`); the refusal names the field for the rest (`permission_mode`, `config`, `extra_dirs`, `model`, `cwd`). Features that touch the sandbox, approvals or how commands run (by name: `*sandbox*`, landlock/bwrap, `*proxy*`, `guardian*`, `*approval*`, `*permission*`, `*rule*`, `*exec*`, `shell_*`, `hooks`, `code_mode*`, `*repl*`, `browser_use*`, `computer_use`, `in_app_browser`, `prefer_mxc`) can't be switched either way, through `--enable`/`--disable` or `features.<name>` in `config` (nor the whole `features` table). Values stored before 0.19 keep working; in profile mode the ones that would override the profile are left out of the spawn, with a note on the reply. A permission profile ignores `sandbox_workspace_write.network_access` / `writable_roots` (from your config.toml or a stored value), so profile mode carries them over itself (network on, extra writable roots). If the Codex binary is a script (`codex.cmd` from npm), the instructions go in the thread's first message rather than through cmd.exe. Codex also writes permanent ACL entries for every writable root it is given (one per root per run), which is why the scratch path is stable.

### Handing a Claude pair to Codex (`pair_handoff`, 0.15.0)

A pair's backend is fixed, so "switching" a Claude pair to Codex means creating a **new** Codex pair from it — a cross-backend fork; the source is untouched. `pair_handoff(name)` imports a snapshot of the source conversation through Codex's own importer (the same feature as the Codex CLI's `/import`; no model turn), registers it as `<name>-codex`, and runs a first turn made of a handoff notice, your optional `briefing`, and a `probe` question about the prior work, returning the answer so you can check the new pair understood.

What carries over: every user message and reply, and each tool call with its result as a marked record (`[external_agent_tool_call]` / `[external_agent_tool_result]`) of the previous agent's work. What doesn't: the model's reasoning (signed on Claude, encrypted on Codex — it never crosses providers), the content of written or edited files (recorded by path only; the files are on disk), sub-agent internals (description + final report only), and the pairing of parallel tool calls. The pair's pinned instructions arrive as a user message rather than a system instruction. The result lists all of this and asks the calling agent to tell you unless you already know.

Gates: a busy source is refused; a source with a Claude tool allow-list needs an explicit `permission_mode` (Codex can't enforce the allow-list); and the imported history is measured after import and refused at ≥70% of the chosen window, with the numbers for both windows and three remedies — compact the source first, start a fresh Codex pair, or pass `context_window="1m"`. Claude-only settings (`disallowed_tools`, `backend_options`) are dropped and listed as omitted; `context_alert_at` carries over. Codex → Claude is not supported yet.

## Tools

### Lifecycle
- `pair_create(name, purpose, model?, effort?, permission_mode?, backend?, context_window?, system_prompt_append?, profile_name?, allowed_tools?, mcp_whitelist?, cwd?, extra_dirs?, persistent?, ultracode?, fallback_model?, allowed_invocations?, backend_options?, disallowed_tools?, context_alert_at?, initial_message?, session_id?, parent_model?)`
- `pair_adopt(name, session_id, model?, effort?, permission_mode?, cwd?, backend?, context_window?)` — register an existing claude session / codex thread
- `pair_handoff(name, new_name?, model?, effort?, permission_mode?, context_window?, briefing?, probe?)` — hand a Claude pair's conversation to a NEW Codex pair (source untouched; see "Handing a Claude pair to Codex")
- `pair_forget(name, archive=True)` — remove from registry; optionally archives transcript

### Communication
- `pair_send(name, message, timeout_seconds=45, hard_timeout_seconds?, override_model?, override_effort?, override_permission_mode?)` — sync, FIFO-queued: a send to a pair mid-turn waits for that turn to end
- `pair_send_async(name, message, hard_timeout_seconds?, steer?, cwd?, extra_dirs?, ...)` — returns task_id, model and watch status immediately; by default joins a running send from this server as a follow-up, else queues (see "Steering a running pair")
- `pair_poll(task_id_or_name, with_turn_log?, wait_seconds?, summary?, verbose?)` — check async status; summary mode saves the full reply to a report file
- `pair_queue(name, task_id?, message?, cancel?, send_now?)` — list a pair's queued (not yet delivered) sends, replace one's text, cancel it, or steer it into the running turn now (see "Editing or cancelling queued sends")

### Inspection
- `pair_list(cwd?, prefix?, verbose?)` — one line per pair with its working folder (shortened; full in verbose); filter by cwd subtree (case-insensitive on Windows) and name prefix; purposes limited to 80 characters unless verbose
- `pair_info(name)` — full details + transcript path (Claude: billing and cost too)
- `pair_transcript(name, last_n=10)` — tail recent turns (Claude JSONL or Codex rollout)
- `pair_status(name)` — liveness (active / slow / likely-hung; Codex: in-flight process)
- `pair_actions(name?)` — discoverability: curated commands + (if name) pair-installed skills (Claude)
- `pair_tool_detail(name, tool_id, subagent?, max_chars?)` — full input + output of one `[T-N]` log line (Claude: from the session JSONL, sub-agents too; Codex: from the per-turn item sidecar, turns since 0.14.0)

### Mutation
- `pair_stop(name, force?, hard?, drain_queue?, recover_appserver?)` — cancel the executing turn (Claude: in-band interrupt, the pair stays alive; Codex exec stops its process tree, app-server cancels its prompt). Works across MCP processes (per-task cancel file; foreign self-woken turns must be stopped by their owner). `force` tree-kills a wedged runtime, `hard` also rotates the session (context gone), `drain_queue` cancels queued sends too (default: they still run)
- `pair_update(name, model?, effort?, permission_mode?, context_window?, backend_options?, disallowed_tools?, context_alert_at?, mcp_whitelist?, allowed_tools?, allowed_invocations?, cwd?, extra_dirs?, ultracode?, fallback_model?, purpose?, billing?, force?)` — the backend is fixed; a model from the other backend is refused; `billing` takes only `"plan"`
- `pair_billing(name, billing, force?)` — move a Claude pair between plan and API-key billing (see [API-key billing](#api-key-billing-claude-0180)); the only way onto the API
- `pair_clear(name, archive_old=True)` — rotate to a fresh session/thread; pinned config preserved
- `pair_compact(name, steering_prompt?, timeout_seconds=45, compact_timeout_seconds=600)` — Claude: native /compact via stream-json; Codex uses app-server compaction (steering ignored). Async-wrapped, degrades gracefully to an async handle past the sync cap.
- `pair_fork(name, new_name?)` — branch a pair into a new independent pair, keeping both (Claude: native `--fork-session`; Codex uses `exec fork` or native `thread/fork`). A fork starts on the plan
- `pair_rewind_points(name, last_n?)` — list user-message boundaries to rewind to, with after-context
- `pair_rewind(name, to_point, archive?)` — rewind the conversation to before a chosen user message (conversation-only, pre-rewind transcript archived)

### Skills / commands
- `pair_invoke(name, skill_name, args?)` — invoke a slash command via stream-json (Claude). Server-side allow-list enforcement (`PairSpec.allowed_invocations`) — see "Per-pair invocation allow-list" below.
- `pair_context(name)` — rich token-usage breakdown: Claude via /context (one inference), Codex from the rollout (zero inference)
- `pair_actions(name?)` — list curated MCP-level actions; if `name` given also probes the pair's installed slash commands and marks each ✓/✗ against the current allow-list

### Per-user defaults
- `pair_settings_get()` — show writable defaults + file paths + read-only env knobs + the permission-level table + Codex models listed for your plan
- `pair_settings_set(model?, effort?, permission_mode?, backend?, codex_runtime?, context_window?, persistent?, ultracode?, fallback_model?, extra_dirs?, allowed_invocations?, steer_background_after_seconds?)` — fill defaults for new pairs. The server-wide `auto_update` (Updates, above) and the all-pairs triage, context, steering and `manager_messages` settings are set here too.
- `pair_settings_reset()` — delete defaults file → fall back to hardcoded fallbacks (claude / `opus`, high, auto, default window)

> **Ultracode (v0.9.10+, Claude)**: Anthropic's "Ultracode" mode (xhigh effort + dynamic workflows) is surfaced via `--settings '{"ultracode": true}'`, **not** `--effort ultracode` — merged with any `backend_options.settings` into one `--settings` flag and passed on every spawn path (0.17.0). Use `pair_create(ultracode=True)` or `pair_settings_set(ultracode=True)`. On Codex the equivalent opt-in is `effort="ultra"` (maximum reasoning + automatic task delegation).

> **Model-handling hardening (v0.11.0+)**: Anthropic silently downgrades a session's model when a conversation trips a cyber/bio safety classifier, and flags subscription/trial model access as revocable. The `pair_send` reply footer surfaces both: **`🔄 MODEL CHANGED`** when the model that actually ran differs from what the pair requested, and **`⚠ SAFETY/BLOCK SIGNAL`** on a content-safety refusal (`⚠ TURN ENDED ABNORMALLY` for transient API errors). Set **`fallback_model`** (Claude) so a send whose primary is unavailable transparently continues on the fallback. A **`🆕 newer model available`** notice fires when a newer generation of the pair's family/tier is available (Claude: compared against your parent session; Codex: against the models cache). *Limitation*: a hard **pause** that returns no result at all looks like a slow turn (an async handle), not a flagged signal.

### Custom agents (global)
- `pair_agent_define(name, description, prompt, tools?, model?)` — write `~/.claude/agents/<name>.md`
- `pair_agent_list()` — list defined agents

## Terminal commands (run them yourself — no agent, no inference)

The tools above are **agent-facing** — Claude calls them. These are **for you**:
read-only subcommands on the `python -m claude_squared` entry point that read
`~/.claude/pairs/` directly and **never involve the agent or cost an inference**.

```bash
python -m claude_squared list                # all pairs: name, model, turns, last active, purpose
python -m claude_squared info <pair>         # full config + zero-inference context fill %
python -m claude_squared context <pair>      # just the context fill % (zero inference)
python -m claude_squared poll <task|pair>    # async task status (resolves id / pair name / prefix)
python -m claude_squared transcript <pair> [N]  # tail the last N conversation turns
python -m claude_squared status <pair>       # liveness from task files + main.log recency
python -m claude_squared log <pair> [N]      # tail the last N main.log activity lines
python -m claude_squared wait <task|pair>    # block until an async task finishes (background watcher)
python -m claude_squared stop <pair> [-y]    # interrupt a pair's current turn (asks Y/N; the one mutating cmd)
python -m claude_squared --help              # list these commands
python -m claude_squared                     # (no args) run the MCP server — what host configs invoke
```

The terminal `stop` command writes a marker for the executing turn only.
Claude interrupts in band, Codex app-server cancels the prompt, and Codex exec
stops its process tree. Queued sends still run. The command confirms with
Y/N unless you pass `-y`.

`list` / `info` / `context` are disk reads (the context % comes from the
session JSONL's last turn or the Codex rollout's last `token_count`, so it's
free; the only write any of them can do is the one-time in-place registry
migration after a version bump). For Claude pairs the window is labelled an
estimate unless a backend-reported window was captured for that session's
latest turn. The full categorized `/context` breakdown is only available
through the MCP `pair_context` tool (a small inference on a Claude pair; free
on Codex).

> **Why not an in-chat `/pair-info` slash command?** A Claude Code plugin
> *can't* add a true client-side, model-free slash command like the built-in
> `/usage` — every plugin `/command` is a skill that renders into a prompt and
> triggers a model turn, and MCP prompts/resources feed the model too. The
> terminal subcommands above are the clean model-free path. (See CHANGELOG
> v0.9.11.)

## State on disk

| Path | Purpose |
|---|---|
| `~/.claude/pairs/registry.json` | Pair registry (filelock-protected; v3 since 0.13.0, `registry.v2.backup.json` kept at migration) |
| `~/.claude/pairs/defaults.json` | Per-user defaults for new pairs |
| `~/.claude/pairs/profiles/<name>.md` | Reusable system-prompt profiles for `pair_create(profile_name=...)`; combined with `system_prompt_append` (profile first, then the append) |
| `~/.claude/pairs/archive/<name>-<ts>.jsonl` | Archived transcripts on `pair_forget(archive=True)`, `pair_clear`, `pair_rewind` |
| `~/.claude/pairs/async/<task_id>.json` | Async task state (poll-able across process restarts); `<task_id>.cancel` next to it = a stop request any process can honor (0.14.0) |
| `~/.claude/pairs/async/control/<name>.lock` | Short per-pair control lock: stop selection vs. queued-task promotion (0.14.0) |
| `~/.claude/pairs/registry.corrupt-<sha>.json` | Verbatim copy of a registry whose root could not be read (writes refused until repaired) |
| `~/.claude/pairs/activity/<name>/<pid>.json` | What the pair is doing right now, one file per MCP process that owns work for it: open turn, pending background, expected wake-up, live context, this window's turns / compactions / lost background (0.16.0; read by `wait.py`, `pair_status`, `pair_poll`) |
| `~/.claude/pairs/activity/<name>/pair.json` | The context window the CLI last reported for the pair (0.16.0) |
| `~/.claude/pairs/activity_owners/<pid>.json` | "This MCP process writes activity files" — a live task owner without one is an older process whose activity can't be seen (0.16.0) |
| `~/.claude/pairs/logs/<name>/main.log` | The pair's activity log (both backends) + `main.idx.json` T-N index |
| `~/.claude/pairs/logs/<name>/codex-tool-items/T-N.json` | Full Codex item events behind each T-N (`pair_tool_detail`, 0.14.0) |
| `~/.claude/agents/<name>.md` | Custom agent definitions (visible to all Claude sessions globally) |
| `~/.claude/projects/<encoded-cwd>/<uuid>.jsonl` | Claude session transcripts (managed by the claude CLI, not us) |
| `~/.codex/sessions/YYYY/MM/DD/rollout-*-<thread-id>.jsonl` | Codex thread rollouts (managed by the codex CLI; what `exec resume` reads) |
| `~/.codex/state_*.sqlite`, `thread_history_*.sqlite` | Codex's thread index + history projection (read for paths/verdicts; written only by `pair_rewind`'s re-sync) |
| `~/.codex/models_cache.json` | Codex model availability for your plan (read on every create/send) |

## Async handles

**Codex Desktop:** the completion adapter automatically arms for a verified local
Desktop manager already using full access and approval policy `never`. Detection
is per caller; Claude sessions and CLI/unverified callers retain their existing
auto-watch hook or wait.py guidance. `CLAUDE_PAIR_CODEX_COMPLETION=off` disables
callbacks; `=desktop` remains an explicit opt-in with refusal diagnostics.
The returned handle says when a callback is armed. A steer that reuses a running
task does not arm another notification. A terminal watcher alone does not wake
an idle Codex chat. The adapter handles large transcripts with bounded inspection
memory and validates the live protocol across app updates. See
[setup, restrictions and tested behavior](docs/codex-completion-adapter-2026-10.md).

**Retiring `codex_squared`:** use the unified `pair` Codex entry. Put
`CLAUDE_PAIR_CODEX_COMPLETION=desktop` (or `off`) in its existing env table if
wanted; unset means auto-detection. Remove the separate `codex_squared` entry
and start fresh Codex chats. Existing chats keep their loaded servers.

### Steering a running pair (0.22.0; the default since 0.26.0)

`pair_send_async(name="scout", message="Focus on the failing test first")`
checks for a **Claude or Codex app-server send owned by this MCP process**.
An accepted follow-up returns the existing task ID. Its activity window and
watchers stay open. The client saves text received before injection in
`result.earlier_responses` with `same_turn=true`. If app-server reports that the
turn ended before injection, the follow-up queues under a new task ID.
After acknowledgement the client matches the follow-up's unique ID to a
`userMessage.clientId` on the same thread and turn. An unconfirmed
insertion or ambiguous terminal result fails the task with an uncertainty
notice and preserves available reply text. Check the transcript before
resending. There is no automatic resend.

On Claude, the server writes the steer exactly as supplied, including a
leading slash command. The CLI takes it at its next input boundary.
If a foreground call such as a Bash wait has already run for **60 seconds**,
the server asks Claude to move it to the background so the pair can read the
steer. A younger call gets the same check at 60 seconds of runtime if the
steer is still unread. Backgrounded work keeps running and reports back.
The handle reports a request (`background requested for T-1 Bash`) or a
planned check. Look for `[steer-bg]` in `main.log` for confirmation.
The CLI's tool result tells the pair about the move. If the CLI declines
or times out, the steer is already on stdin and may have to wait.
Set `pair_settings_set(steer_background_after_seconds=0)` to disable this
for all Claude pairs, or pass 1 to 3600 seconds to change the
threshold. Queued sends and Codex are unaffected.

If the pair is already writing its final answer, there is no boundary left: the
CLI ends the original turn and runs the follow-up as a turn of its own. The same
task waits for that result, and its reply becomes the task's response. The first
reply is kept on the task (`result.earlier_responses`). That list is oldest
first and the final reply is always `result.response`; each entry's
`finished_at` and `log_line_start` increase down the list, and each entry's
`followups` previews the follow-ups that ran after it. `pair_poll` shows it
first ("This task ran 2 turns: the follow-up "…" arrived after the pair had
finished, so it ran as its own turn. Its first reply (main.log:a-b) was:"),
then the follow-up's reply. Summary mode's report file holds both in full. The
auto-watch notice and `wait.py` add a line saying there is an earlier reply.

"This MCP server" includes your session's sub-agents and Workflow agents, which
share it. Their default sends join each other's running sends, sharing one task
ID and one reply. Pass `steer=False` for independent work.

Otherwise the message is **queued as a normal send** with a new task ID. It runs
as its own turn, right away if the pair is idle, otherwise after the current
turn. It never interrupts running work, and the pair's background sub-agents
keep running. When the pair is busy, the reply includes `Not steered:` and the
reason: its turn is self-woken (it resumed on its own when background work
finished, so no send owns it); another session's MCP server runs it; the running
send is a one-shot override send; the running send has a `hard_timeout_seconds`
(a follow-up would run under its kill ceiling); a send queued earlier for the
pair hasn't run yet (a follow-up would overtake it), the pair uses Codex
exec (no live input channel), the runtime has not yet confirmed
steering support; or the call passes per-call overrides or
`hard_timeout_seconds`, which cannot join a running turn. A send that can't join
is queued instead of failing. Two cases still fail: a `cwd`/`extra_dirs` send
to a busy pair is refused (see below), and a follow-up whose write may have
partly reached the pair raises "delivery uncertain", because queueing it could
deliver it twice.

The `steer` argument picks the behaviour:

- `steer` omitted (`None`): join a running send from this server, else queue, as above.
- `steer=False`: queue for after this turn. Always its own turn, never written into a running one.
- `steer=True`: strict. Per-call overrides, `hard_timeout_seconds`, `cwd`/`extra_dirs`
  and an empty message are refused instead of queued, and the reply always says
  `Not steered:` and why when the message is queued. It joins a running send even
  when that send has a hard timeout or another send is queued behind it.

Steering cannot change the running model, effort, permissions or timeout, so a
send with overrides or `hard_timeout_seconds` queues (refused with `steer=True`).
On the verified Claude CLI (2.1.296), the first turn after each spawn/respawn
cannot be steered: correlation support is learned from its first result, so
follow-ups during that turn queue normally. Steering does not restart or extend
the original send's hard timeout; that deadline still bounds the whole task.
The synchronous `timeout_seconds` remains only a wait limit.

Steering messages appear as `[steer <message-id>]` in `main.log`. Activity files
annotate the existing `turn` with `steer_count` and
`last_steer: {message_id, at, preview}` (also retained in `window_turns`). No second
task is created. If interrupted or failed before all steering input is consumed,
the runtime is stopped to discard that input; this also ends its background work.
`pair_stop` reports the hard stop and recorded background losses (or says the
hard stop is still in progress), rather than claiming the runtime stays alive.
An uncertain stdin write fails explicitly and is never automatically retried.

### Pairs messaging their manager mid-turn (Claude)

Claude Code gives every session, pairs included, a `SendMessage` tool for
messaging other sessions on the machine. A pair just doesn't know which one is
its manager. So when `pair_send_async` sends to a Claude pair that hasn't been
told yet, the server adds a short `<claude-squared-note>` after the message. The
note gives the pair's name, the manager session's name and its `SendMessage`
address. The address is the session name when that is unique, else its `uds:`
address. The note tells the pair to send at most one message per turn, and only
for a finding that changes the plan. The message arrives in your session as a
`<cross-session-message>` starting `[pair <name>]`. If your session is idle,
it starts a new turn there. It is fire-and-forget: the pair's final reply still
comes back as usual. `SendMessage` was probed at the `manual` (read-only) and
`plan` permission levels and was delivered at both. To answer a pair, use `pair_send_async`, not
`SendMessage`: while its turn runs, your reply joins it as a tracked follow-up,
while a `SendMessage` into a pair skips the send queue and no task tracks it.
One exception: during the first turn after the pair's runtime starts, which
includes `pair_create`'s briefing turn (where the pair first learns your
address), a reply can't join. It queues and runs as the next turn.

`pair_create`'s initial message carries the note too. After that it is repeated
only when the manager session, the pair's session, or the pair's history
changes (`pair_clear`, `pair_rewind`, any compaction). It is added only to a
send that is queued, never to a follow-up written into a running turn, nor to
blocking `pair_send`, slash commands or Codex pairs. Logs, rewind points
and the Pairs pane show your message without it. Your server must run under a
`claude` CLI that registers sessions for messaging; otherwise no note is added.
Turn it off for all pairs with `pair_settings_set(manager_messages=False)`.

### Editing or cancelling queued sends

A send that waits behind a running turn is *queued*: its task exists, but its
message has not reached the pair. `pair_queue(name)` lists a pair's queued
sends with their task id, age, owning MCP server and a preview.
`pair_queue(name, task_id, message="…")` replaces one's text.
`pair_queue(name, task_id, cancel=True)` drops it: its task ends `stopped`
with the error "cancelled while queued", and `wait.py` and the auto-watch hook
treat it like any stop. Edits work across MCP processes. The owning server
re-reads the message from the task record at delivery, under the same lock
the edit takes, so an edit is either delivered whole or refused as too late.
The record keeps `original_message` and the current `message` in full, and
each edit's time, first 200 characters and length (`message_edits`). `main.log` gets `[queue-edit <task>]` or `[queue-cancel
<task>]`, and the `[send]` line shows the text actually delivered. The manager
note follows the delivered text, so an edit to a slash command gets none. Once
a send has started, `pair_queue` refuses it: add to the running turn with
`pair_send_async` instead. It also refuses compactions, self-woken turns, and
sends queued by a server older than this feature. Codex pairs work the same
way.

`pair_queue(name, task_id, send_now=True)` (0.31) takes a queued send out of
the queue and steers it into the running turn, exactly as
`pair_send_async(steer=True)` would — long foreground calls are moved to the
background the same way. The reply starts `Sent now:` and names the running
task the message joined; that task's reply carries the answer. The queued task
ends `done` with `sent_now_into` set and no result of its own, so `wait.py`,
the auto-watch hook and `pair_poll` point at the joined task instead of
waiting on it; `main.log` gets `[queue-send-now <task> -> <joined>]` next to
the usual `[steer]` line. Claude pairs and Codex app-server pairs can take it.
A refusal starts `Not sent:` with the reason and leaves the send queued: a
Codex exec pair, no steerable turn running in this MCP server (the pair is
idle, in a self-woken turn or its first turn after a start, being stopped, or
run by another session's server), a send queued with per-call overrides or by
a server older than 0.31, or a turn that ended just then. A steer write that
may have partly reached the pair withdraws the queued send (so it is never
delivered twice) and raises "Delivery uncertain"; check `pair_log`.

### Host restarts

Since 0.23, a busy **Claude warm stream-json runtime** can finish its current
turn after its MCP server closes. A receipt at
`~/.claude/pairs/handoff/<pair>.json` records the runtime PID and creation time,
session, cwd, task ID, turn start and server PID. It is prepared before message
delivery; graceful shutdown refreshes it within one shared 100 ms budget,
closes stdin, and exits promptly. Idle runtimes also receive EOF without a tree
kill. Explicit stops and evictions retain their existing behavior.

Receipts remain after placeholder replies when background work or a pending
wake-up can still write to the session. Shutdown also covers that state when
no turn scope is open; a successor waits for the old process to exit.

`pair_status`, `pair_poll` and the waiter's activity view show **finishing after
a host restart** while that process is alive. New sends queue behind it;
clear/compact/update and one-shot spawn paths refuse. A PID reused by another
process does not keep the old runtime alive; an unknown identity conservatively
blocks a replacement. Once it exits, the next observer or queued send recovers
the last final assistant text after the recorded turn boundary and removes the
receipt. No final assistant text means an `ORPHANED` failure, not invented
success. Recovery preserves the reply; live tool logs and cost accounting may
be incomplete. A waiter can exit 7 when collection by `pair_poll` is needed.

**Background work does not survive the runtime's eventual exit.** This is turn
completion, not a permanent detached Claude session. One-shot override sends
do not gain this survival guarantee. Codex exec keeps its file-backed
recovery path. Codex app-server retains the thread. See the [runtime
notes](#choosing-a-codex-runtime) for process cleanup on Windows and POSIX.

The opt-in `python tests/smoke_live_host_shutdown.py --live` harness uses Haiku
and a private registry. It closes a real stdio server during a foreground
20-second sleep, starts a successor and checks the recovered canary reply.
It spends usage and is separate from the offline runner.

### Task retention and waiting

The server checks task-result retention at startup and at most once daily
across server processes. Unreferenced terminal task JSON older than **14 days**
(both completion time and file mtime) may be pruned. Running, queued, unresolved
detached tasks, live/unknown children, and activity-referenced tasks are retained.
Cleanup is best-effort and logged; pair logs and transcripts are untouched.
After pruning, an old task ID may no longer resolve through `pair_poll`.

Every `pair_send` goes through async-task machinery internally. If your wait
expires (`timeout_seconds` exceeded, or > server's RPC-hold cap of
`CLAUDE_PAIR_SYNC_CAP_SECONDS`, default 45s), the response is a "still running,
here's the task_id" handle — work continues, no second turn is queued.

**With the optional [auto-watch hook](#automatic-wake-up-opt-in-claude-code-hook),
the manager needs no Bash watcher step.** When the response says
"auto-watch hook armed", finish independent work or end
your turn. The hook wakes you with the watcher outcome; read the result with
`pair_poll(name, with_turn_log=True)`. Without the hook, use the pattern below.

**The hook does not keep the manager's session alive.** The Claude desktop app
treats a session with no turn running and no background task of its own as
idle: under memory pressure it pauses it, and with an update staged it restarts
the app after about ten minutes of idleness. The pair MCP server goes with the
session, so a pair's background sub-agents stop about ten minutes later and a
Codex app-server turn loses its owner. On Windows the job closes at once. An `asyncRewake` hook doesn't count as a background
task; a background Bash command does. While pairs work for long, keep one
running, for example `wait.py <pair>` for the longest job (its exit also wakes
you, so that pair reports twice). Observed with Claude Desktop 5.11492,
November 2026.

Three ways to consume the handle:

1. **Notification-driven (without the optional hook)**: background-run the
   watcher; the harness fires you a notification when it exits.

   ```python
   pair_send_async(name="scout", message="long task...")
   Bash(run_in_background=True, command="python ~/.claude/pairs/wait.py scout")
   ```

   The MCP server installs `~/.claude/pairs/wait.py` on startup — a
   stdlib-only script (Python ≥ 3.7) that reads the on-disk task and activity
   files, so it works whether or not `claude_squared` is importable from the
   agent's `python`. Three modes (0.16.0):

   | Command | Returns when |
   |---|---|
   | `wait.py <pair>` | the pair is **idle**: no turn open, no task running or queued, no background work pending, no wake-up expected — quiet for 5 s. Background work and the self-woken turns it causes are followed through. Prints a summary of the window (since the last send): duration; turns (sends / self-woken / interims); interims flagged by triage with `pair_poll('<id>')`; background started / finished / lost; auto-compactions; context now; where to read the final reply |
   | `wait.py <pair> --each-turn` | the next turn ends — including an interim self-woken turn — with that turn's summary |
   | `wait.py <task_id or prefix>` | that one task ends (as before 0.16) |

   Options: `--timeout SECS` (default 6 h), `--poll SECS`, `--context-alert PCT`,
   `--no-context-alert`. Exit codes:

   | Code | Meaning |
   |---|---|
   | 0 | done / idle |
   | 1 | failed (work error, on stderr). **Exit 1 with empty output = the watcher itself was killed** |
   | 2 | not found / ambiguous prefix |
   | 3 | the watcher gave up (timeout) — the pair is still working; the message has the exact re-arm command |
   | 4 | the owning MCP server died (supervision event, not a work failure): mid-turn = orphaned, the work may have completed; still queued = not delivered, re-send it |
   | 5 | stopped by `pair_stop` |
   | 6 | crashed: the pair's claude process died mid-turn |
   | 7 | finished detached (Codex), or a handed-off Claude runtime exited — `pair_poll` collects its result |
   | 8 | context alert (below) |
   | 9 | background work was killed while the watcher ran — the pair will not wake for it |
   | 10 | idle as far as can be seen, but part of the pair is invisible or unresolved (a pre-0.16 MCP process, an activity file that is unreadable or behind, a wake-up that never started, background with no completion event for 24 h) — check `pair_status` |
   | 64 | usage error |

   **Context alert (exit 8).** Auto-compaction fires mid-turn at about the
   window minus 30k tokens (measured at 967–971k of a 1M window on Opus 5 /
   5.5, in both `1m` and `default` pairs) and summarizes with no steering. The
   watcher exits 8 when the context **crosses** an alert level while it runs —
   never at start, so re-arming is safe — with the numbers, the clean recipe
   (`pair_stop` → `pair_compact` with a steering prompt → `pair_send("continue")`)
   and the exact re-arm line (`--context-alert <next %>` or `--no-context-alert`).
   The default level is the compaction point minus a headroom of max(15% of the
   window, 40k) tokens — 820k on a 1M window, 130k on 200k (where the
   compaction point is an estimate). `pair_settings_set(context_alert_headroom=N)`
   changes the headroom; the window is the one the CLI last reported for the
   pair. A pair's own `context_alert_at` (tokens, on `pair_create` /
   `pair_update`; `0` clears it; 0.17.0) sets its level: the alert fires at
   this or the global level, whichever comes first, so a smaller window than
   expected still alerts before auto-compaction — e.g. `context_alert_at=350000`
   on a 1M-window pair. It also replaces that pair's 60%/85% footer warnings
   with one at the same level (other pairs keep the bands). No respawn: a
   running watcher re-reads it every poll and exits 8 at once if a lowered
   level is already behind the pair's context. If a large global headroom
   leaves no global level at all (headroom bigger than the window), the
   pair's value is capped at the compaction point instead. `--context-alert PCT`
   overrides both. `pair_status` and a running `pair_poll` show the live
   context and whether it is past the alert.

2. **Manual quick status**: `pair_poll(task_id)` returns one-line status; if
   `status="done"` includes the full response text. **You can poll by pair
   name** — `pair_poll("scout")` resolves to that pair's most-recent task, so
   you don't have to copy the UUID (the output names the concrete task it
   picked). Pass an explicit id only when you need an older task.

3. **Live or just-completed turn content**:
   `pair_poll(name_or_task_id, with_turn_log=True)` shows the in-flight turn
   (running) or the just-completed turn (terminal status), with `[T-N]` tags
   drillable via `pair_tool_detail`. Use this for ALL statuses —
   `pair_transcript` is the broader conversation browser, not task-bound.

**Orphaned tasks** (`status` shows `⚠ ORPHANED`): the owning MCP server died
mid-turn (host watchdog / crash). This is a supervision event, *not* a work
error — the pair's `claude` subprocess runs in its own process group and usually
completes the work anyway. Verify via `pair_transcript` + your git/file state,
then `pair_send` to resume from the persisted session JSONL. `wait.py` reports
this with exit code 4.

**Mixed versions.** A pair whose tasks belong to a still-running pre-0.16 MCP
process has no activity file there: `wait.py <pair>` falls back to the task
files, says "activity unknown for PID X" and exits 10 instead of calling the
pair idle (exit 0). Restart every session after installing.

**Universal fallback** (when `python` isn't on the agent's shell PATH):

```bash
until grep -q '"status": "done"\|"status": "failed"' \
    ~/.claude/pairs/async/<task_id>.json 2>/dev/null; do sleep 5; done
```

Same on-disk state file (`~/.claude/pairs/async/<task_id>.json`); the MCP writes
atomically so a watcher in a different process (different MCP install) sees the
result.

### Smaller tool responses (0.23)

`pair_send_async` acknowledges with the task ID, model and watch status in two
lines. Claude reports the last observed served ID from init/assistant events
or the session JSONL; a fresh or changed model says `resolution pending` until
it has been observed. Codex reports its resolved slug. Reply footers always
show the served ID, including the version. A floating Claude alias resolving
behind the newest family ID known from registered pins, observed replies or
the manager's transcript gets a note; this is local evidence, not an online
model catalogue.

Self-woken, background-work and permission-handoff notices default to one line
each. `pair_poll(..., verbose=True)` and `pair_send(..., verbose=True)` include
the full blocks in `formatted_reply` alongside structured data. A blocked
action still needs the USER's explicit authorization before retrying.

**Blocked actions are named (0.28).** Under the `⛔ PAIR HANDOFF` line,
`pair_poll` (normal and summary mode) lists up to five denied calls, then
"+N more"; the verbose block lists up to 50. Each is shown as
`[T-N] Tool: <command, path or input> — <reason>`. On Claude pairs the
reason is the error text the CLI returned for the call (the auto-mode
classifier, a built-in safety check or a hook), and `[T-N]` is the tag that
`pair_tool_detail` resolves. `pair_status` lists those of the pair's latest
task, or of a send and every self-woken turn continuing it. The auto-watch
notice and `wait.py <pair>`'s summary list them too. Each
`result.permission_denials` entry holds `tool_name`, `tool_input`,
`tool_use_id`, and on Claude `tag` and `reason`. In `main.log`, each denied
call gets one line just before the turn's `=== TURN … ===` marker (Claude):

```
[HH:MM:SS] [T-N] [denied] Tool({json input, first 120 chars}) — reason: <first 160 chars>
```

The `[T-N] ` part is missing when the call was never logged, and the
` — reason: …` part when the CLI gave no error text. The input is cut
exactly as on the call's `[T-N] [tool_use]` line.

**Sandbox blocks (0.31).** A Codex command that fails with an OS permission
error inside the sandbox (`Unable to create '…/ORIG_HEAD.lock': Permission
denied`, `Access to the path '…' is denied`) reads `sandbox blocked access to
<path>`, the path taken from the error line itself. On a pair that can write
(workspace, auto) it is no approval decision, so it is listed apart from the
`⛔ PAIR HANDOFF` group: `⛔ the Codex sandbox blocked N action(s) (an OS
permission error, not an approval) — <hint>`. The hint depends on the path:
outside the pair's writable folders, "add it with extra_dirs"; a `.git`,
`.codex` or `.agents` folder, which Codex keeps read-only even inside writable
folders, needs `permission_mode='auto'` (the pair can ask to run the command
outside the sandbox; raising the level is the user's decision) or you running
that step; inside the writable folders, the file's own permissions refused it.
On a read-only or plan pair the same error stays in the `⛔ PAIR HANDOFF` group
("retry needs the USER's explicit authorization", `… (read-only pair)`):
giving the pair more access is the user's decision. `pair_poll`, `pair_status`,
`wait.py`, the auto-watch notice and the Codex completion callback all split
the groups the same way. The `permission_denials` entry carries `kind`
(`"sandbox"` or `"read-only"`), `path`, `reason` and `hint`; records from
older servers are recognised by their error text.
`pair_update` lists changed fields only; premium warnings appear once per
server process per pair/model.

`pair_list(cwd="/repo", prefix="build-")` selects pairs at or below that path
and matching that name prefix. Paths are compared resolved, and on Windows
case-insensitively; a sibling that only shares the prefix (`/repo-wt-x` next to
`/repo`) does not match, so `cwd="/repo-wt-x"` lists the pairs working in one
worktree. Each line shows the pair's working folder (`~` for your home folder,
only the last two folders when long; `verbose=True` has the full `cwd`).
Purposes are limited to 80 characters unless `verbose=True`. Adopted pairs
without a cwd do not match a cwd filter. When a Codex pair is listed, one more
line shows the Codex plan usage last seen (see "Codex plan usage").
`pair_send_async(..., cwd="/repo/worktree", extra_dirs=["/repo"])`
applies `pair_update` semantics for either or both path arguments, then enqueues
the send under one lock. `extra_dirs` replaces the existing list; `[]` clears it.
It refuses busy pairs or pending background work, even for unchanged values,
whatever `steer` says. Path arguments can't be combined with `steer=True`. On an
idle pair the send is queued as its own turn.
Give read-only Claude reviewers the parent code folder in `extra_dirs` so they can read sibling worktrees.

Async acks and completion notices add a short clearing/compaction advisory
when reported context exceeds 40% of the window. Configure the fraction with
`pair_settings_set(context_advisory_at=0.40)`; `0` disables it. This applies to
all pairs when their next ack/notice is rendered. It is separate from the
existing per-pair `context_alert_at`, which remains unchanged.

For long replies, ask a pair to **end with a `<summary>…</summary>` block**.
`pair_poll(name_or_task, summary=True)` returns that block (or the first 20
lines if absent), refreshes the full reply with any continuations at
`~/.claude/pairs/reports/<pair>/<task>.md`, and prints its absolute path and UTF-8
byte size. If a reader blocks a refresh, the summary warns that the file may be stale.
Each task with a reply writes its file before publishing completion.
Auto-watch, wait.py and Codex completion notices include the path; when they
list several (a send and the self-woken turns continuing it), the file holding
the final answer reads `Report (final): …` (0.31). Another
pair or sub-agent with access can read the file. Reports
remain until removed by the user; normal polling still returns the full reply.
Summary mode takes precedence over verbose output and turn-log inclusion.

### Automatic wake-up (opt-in Claude Code hook)

Claude Code's `asyncRewake` command hook runs in the background and wakes an
idle manager when it exits with code 2. claude-squared installs a stdlib-only
`~/.claude/pairs/auto_watch.py` beside `wait.py` at server startup. Installing
the scripts does **not** enable the feature or change your settings.

To opt in:

1. Start a new pair MCP server after upgrading so both scripts are installed.
2. Merge [docs/auto-watch.settings.json](docs/auto-watch.settings.json) into
   your Claude Code user settings (`~/.claude/settings.json`, or the settings
   directory selected by `CLAUDE_CONFIG_DIR`). Add its `SessionStart` entry and
   use its single `PostToolUse` command, with the matcher including `pair_poll`. Keep other
   hooks; replace an older auto-watch entry rather than duplicating it.
3. Replace `/absolute/path/to/.claude/pairs/auto_watch.py` with the installed
   script's absolute path. Use a working Python interpreter (Python ≥ 3.7);
   if `python` is not on the hook shell's PATH, quote its absolute path too.
   On Windows use forward slashes, for example:
   `"command": "python \"C:/Users/YOU/.claude/pairs/auto_watch.py\""`.
4. Start a new Claude Code session to load the settings. Keep the hook's
   `timeout` at **604800 seconds (seven days)** or longer. The script gives
   `wait.py` 604740 seconds, leaving one minute to report a timeout and wake
   the manager. The host silently kills an expired hook; lowering only the
   settings timeout can therefore lose the notification.

The snippet is:

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "^mcp__(?:pair|Claude_Squared)__(?:pair_send|pair_send_async|pair_compact|pair_create|pair_handoff|pair_poll)$",
        "hooks": [
          {
            "type": "command",
            "command": "python \"/absolute/path/to/.claude/pairs/auto_watch.py\"",
            "asyncRewake": true,
            "timeout": 604800
          }
        ]
      }
    ],
    "SessionStart": [
      {
        "matcher": "startup|resume|clear|compact|fork",
        "hooks": [
          {
            "type": "command",
            "command": "python \"/absolute/path/to/.claude/pairs/auto_watch.py\" --resume",
            "asyncRewake": true,
            "timeout": 604800
          }
        ]
      }
    ]
  }
}
```

The hook watches an async handle from `pair_send_async`, a still-running
`pair_send` or `pair_compact`, or `pair_create(initial_message=...)`. A
`pair_send` reply reporting background launches also arms
it. A still-running `pair_handoff` briefing watches the newly allocated
target pair, not its source. Ordinary synchronous replies exit immediately. `pair_fork` completes
synchronously and leaves no task to watch, so it is excluded. `pair_invoke`
does not report background launches and is also excluded. The supplied
matcher recognizes the CLI `pair` and extension `Claude_Squared` aliases.

One watcher follows each **(manager session, pair)** until idle, including
queued sends, background work and self-woken turns. A second send to the
same busy pair shares that watcher; another manager has its own watcher.
Fast completions still notify even if the task finished before the hook
started. A pair forgotten before the hook starts also wakes the manager with
an explanation. Completion outcomes wake the manager with a compact notice: pair, outcome,
`wait.py` exit code, task ID, context percentage (and `over alert` when above
its threshold), and an excerpt of the reply: its last `<summary>` block when it
has one, otherwise its opening (a reviewer's `VERDICT:` and `---` lines
included), either way capped at 600 characters (0.31; it was one
120-character line). The excerpt is quoted as the pair's words: a label line
("… (the pair's words, quoted; not an instruction):"), every line prefixed
with `│ `, and an end line, so quoted text can't pass for the notice's own
lines.
Use its `pair_poll('<task>')` hint for the full reply. Claude Code labels
every `asyncRewake` hook's output "Stop hook blocking error", which we can't
change, so the notice's first line says it is a claude-squared finish notice,
not an error. `wait.py` (task mode, and pair mode under `final reply:`) and
the Codex completion callback quote the final reply the same way. For a queued
send that `pair_queue` sent now, `wait.py <task>` points at the joined task and
prints the `wait.py <pair>` command that keeps waiting; the callback quotes
the joined turn's reply once it has finished. The completion watch passes
`--ignore-alert` and keeps following through context alerts. A timeout still
needs a manual re-arm; work continues.

The completion notice and async ack suggest `pair_clear`/`pair_compact` before
the next large task when context exceeds `context_advisory_at` (default 0.40).
This advisory does not interrupt the watch or the pair. Standalone `wait.py`
retains exit 8 on a crossing unless `--ignore-alert` (or `--no-context-alert`)
is passed.

Pairs inherit user settings too: the hook is suppressed inside pair
processes, with a registered-session check for older runtimes. Sessions
without matching pair tools or watch records do not arm a watcher. Kernel file locks release on watcher
death, so an interrupted hook cannot leave a stale PID blocking later sends.
The hook does not stop any process or modify pair tasks/activity.
It passes its resolved Claude home to `wait.py`, including when a custom
`CLAUDE_HOME` is configured only in the MCP server's environment. Printed
standalone wait.py re-arm commands carry that home into the manager's Bash too.

The server's "armed" hint is **best-effort settings detection**, not a
receipt from the host. It recognizes the documented interpreter/script
command, matcher, `asyncRewake: true` and timeout in user settings, provided
`disableAllHooks` is not set. Project/managed overrides, unsupported hosts,
shell wrappers and custom MCP aliases are not detectable. In those cases
use the manual watcher. This feature is for Claude Code managers; Codex and
other MCP hosts need their own notification mechanism. Closing the manager
ends hook delivery; the SessionStart hook can recover interrupted watches
when that same session resumes, as described below.

Evidence (2026-10-26): the existing Haiku probe verified an idle
stream-json manager waking after 30 seconds and 15 minutes, and a hook
being killed silently past its timeout. Actual Desktop UI delivery and
laptop sleep remain unverified. The CLI strings recommending
`~/.claude/hooks` appear in cloud-hook forwarding diagnostics; they do not
establish a local Desktop restriction. This implementation keeps the hook
beside `wait.py`. Maintainers can run
`python tests/smoke_live_auto_watch.py --live` for a real Haiku pair and
stream-json manager; it keeps isolated evidence under `.test-homes` and
does not edit user settings.

### Recovering waits after a restart

`auto_watch.py --resume` handles `SessionStart`. It finds this session's watch
records whose hook PID is dead (including detected PID reuse), or whose
identified Claude host is gone. It rechecks each
record under the existing dedupe lock, and resumes `wait.py` with the same
Claude home. Work finished while the manager was down produces an immediate
outcome; a forgotten pair produces an explanation and removes its stale record.
Healthy live watchers are left alone, including on repeated `clear` or `compact`
events. Recovery never re-sends or stops pair work.

**Several recovered pairs:** a hook process can deliver only one exit wake.
Recovery waits concurrently and wakes on the first outcome, so a completed
pair is not hidden behind a long-running one. Unfinished records are retained
and still-unwatched pairs are named in the wake message.
Read the reported result with `pair_poll`; its updated PostToolUse hook then
automatically re-arms the remaining records. This requires both entries in
the updated settings snippet. Until that poll, the unfinished recovery records
are pending, not live watches. Normal PostToolUse watchers remain independent.

Normal `--resume <id>` reuses the original session ID; `--fork-session` creates
a new one. This is stated in the [CLI reference](https://code.claude.com/docs/en/cli-reference#cli-flags)
and confirmed in the installed CLI's help strings (2026-10-26). Thus Desktop
launching `--resume=<id>` without forking preserves ownership. A new chat,
fork, or Desktop rewind that creates a new ID does not inherit another
session's watches. The [hooks reference](https://code.claude.com/docs/en/hooks#sessionstart)
and the copied 2.1.308 type declarations list `startup`, `resume`, `clear`,
`compact`, and `fork`; recovery handles all five but always requires an exact
session-ID match.

The main session verified this on **2026-10-26 with Desktop's CLI 2.1.308**:
`--resume` retained the session ID and SessionStart `asyncRewake` woke the idle
stream-json manager. The opt-in probe costs three short Haiku turns and records
the hook's `source`, resumed `session_id`, and wake timing:

```bash
python tests/smoke_live_sessionstart.py --live
```

To test an immediate completion wake with **no user message after resume**:

```bash
python tests/smoke_live_sessionstart.py --live --immediate --claude /path/to/desktop/claude
```

This mode uses an already-completed work fixture and two small Haiku turns.
It requires WOKEN within 30 seconds of resume (adjust with `--wake-seconds`).
The manager verified this mode with Desktop's CLI **2.1.308**: it woke after
**5.39 seconds**, with no user message after resume. A newly armed watcher records its native
Claude ancestor when identifiable; if that PID exits or is reused, the watcher
exits quietly, releases its lock and leaves its record for recovery. Old records
or unidentifiable ancestry retain PID-only detection. Records older than seven
days are skipped by mtime; recovery may clean them; the pane never does.
In the Desktop real-MCP check, verify the record's `host_pid` identifies the
session CLI process, not the Desktop application process.

Use `--claude /path/to/claude.exe` to select Desktop's bundled CLI. Evidence
stays under `.test-homes`; the probe does not edit user settings. Interrupted
watches retain records, but there is no acknowledgement protocol: an app killed
after a completed hook removes its record but before it delivers the wake may
still lose that notification.

## Pairs pane (optional Claude Code mod)

The **Pairs** pane restores the visible list of waits that background Bash
watchers used to provide. Open it with `/pairs`; it also opens at session
start when a pane surface is available. It defaults to pairs **this session
is waiting on**. The **Waiting on | All** buttons mark the active view. **All**
shows working pairs first, then completions from the last two hours (newest
first), then a collapsed **Idle (N)** group with compact rows. Other managers'
waits and work with no auto-watch attached are included.

Rows show a short model label, work elapsed time or completion time, and
context with **51% used** on the left and abbreviated counts such as
**512.6k / 1M** on the right. Desktop uses a thin bar underneath; terminal
uses a text bar. The bar and filling-circle indicator beside the name are blue,
yellow from 80% of the pair's alert level, and red at/above that level.
Compact Idle rows keep the coloured indicator and counts without the full bar.
Watch badges appear only when a watch exists, with elapsed time and the
manager session (your own is marked **this session**).
Model labels retain versions, such as **Opus 5.5** and **6.1 Sol**. Floating
aliases use the latest matching resolved ID in available activity/turn metadata;
without that evidence, the alias stays unversioned (for example, **Sol**).
A working card shows what the pair is on now. That is the running send's
message (a few lines, expandable). For a self-woken turn it is the background
work that woke it and the last real send. When a follow-up was steered in, it
shows **steered ×N** with the latest one, and queued sends are listed
separately. A pair with only queued sends shows as **queued**, not working.
**Details** has three sections. **Conversation** (open, newest first) lists
what was said: sends and steers to the pair (from its manager or this pane),
the pair's own written messages, its `SendMessage` calls to other sessions,
replies, and the turn events that matter (stopped, failed, crashed, orphaned,
background lost). Each turn's group starts with a thin divider such as
`── turn · 14:02 · send 8288a030 ──` or `── self-woken · 14:02 ──` (with
`continues send …` when the server records which send a self-woken turn
continues), and items from older turns are dimmed. The latest reply is an
item there, expanded, marked interim or as the latest reply while a newer turn
runs; other items show a few lines and expand on click. **All | Messages**
(per pair, remembered) hides the pair's mid-turn text and events. Messages
from other sessions *to* the pair are not in its log; the Transcript shows
them. **Tool activity (N)** (collapsed) lists the pair's own tool calls and
system events, never its sub-agents' lines; clicking a call opens its full
input and output. A denied call (a command that needed approval, or was
blocked by the auto-mode classifier or a hook) shows as a red **denied**
entry with its command, and the turn's divider says **n blocked**. **Sub-agents** opens by itself while one runs; picking one
shows its calls in Tool activity. Replies initially show 12 lines; dates
appear only for items not from today. Timestamps use the local time zone for each
date, including DST; naive task timestamps are interpreted as UTC. Interrupted
turns show **orphaned**, **failed**, **stopped**, or **crashed** and **No reply**,
instead of treating an error message as a reply. Log lines follow physical file
order across days. **Transcript** shows the newest messages first (the
latest on top). **Older** continues further back, and **Newer** / **Latest**
return toward the newest. Tool-only stretches are skipped,
oversized records are previewed, and injected notifications are labelled. At
**Latest** it keeps refreshing, and a line above the newest message says how
many tool calls the pair has made since and when it was last active
(`working · 7 tool calls since · last activity 14:02`). Compressed/unavailable transcripts are
reported, never restored.
Background tasks and pending self-wakes count as active. Unresolved activity
is labelled `unknown`; orphaned tasks needing recovery stay visible as
`needs attention`. Filtering, refreshing and closing the pane never stop or
send work. It does not replace the completion hook.

Three controls act on a pair, through this session's own `pair` server.
**Message** sends your text with `pair_send_async(steer=True)`, prefixed
`[From the user via the Pairs pane, not your manager]`. It joins a running
send from this session or queues as a normal send, and the pane shows which
(with the task id and, when queued, why it wasn't steered). While the pair
is busy, a dimmer **Queue after this turn** sends the same text with
`steer=False`, so it waits for the running turn to end instead of joining it. **Interrupt** is a soft `pair_stop` and needs a confirming second
click within 3 s. It can still end in a hard stop. On a Claude pair, an
interrupt the runtime doesn't acknowledge within 3 s becomes a tree-kill, and
so does one while a follow-up has not been taken in yet (the confirm warns
then). On Codex, Interrupt stops exec or cancels an app-server prompt. Either
keeps the thread. A command started through app-server may still finish.
It refuses if the pair has moved on to another turn, or taken a new
follow-up, since the first click.
Each queued send listed on a card has **Edit** and **Cancel** (claude-squared
0.26+, `pair_queue`). **Edit** opens the message box on the send's full text;
saving replaces it, sent as from the user via the pane even when the manager
wrote the original. **Cancel** needs a confirming second click within 3 s and
ends the task `stopped`. Both are refused once delivery has started, and the
card then says the send was already delivered. On a pair another session
manages, they warn that the send is likely that session's. On an older server
the buttons are hidden, or the first Edit or Cancel click says the server
needs 0.26.
After any of these actions the pane adds a note to this session's next model request
(it never starts a turn), so the manager knows. For a pair another session
drives, that session's manager gets no note, and a message sent here queues
behind its turn. The pane never clears, forgets, rewinds,
force-stops or drains a pair.

Context is the last activity-file report, including for idle pairs. Idle
Claude pairs can also use a bounded stored result when activity has no fill;
pre-compaction measurements are excluded. Missing or implausible measurements
show **context —** with no bar, never an empty/zero context.
No transcript is read or compressed Codex thread restored to obtain a value;
an older usable activity record remains a last-reported measurement. **ALERT**
marks fill at or above the same threshold as `pair_status` / `wait.py` exit 8:
global `context_alert_headroom`, per-pair `context_alert_at`, and Codex's
reported auto-compaction limit all apply. The pane marks the current level;
the watcher additionally requires observing a threshold crossing before waking.

Older servers without watch records cannot reliably attribute tasks to a
manager session: task owner PIDs identify the MCP process, not the session.
The empty **Waiting on** view explains how to see running work in **All** and
enable tracking with auto-watch on a current server.

Install from a release of this repository that includes the mod:

```text
/plugin install pairs-pane --marketplace AlvarEhr/claude-squared-mcp
```

Confirm adding the marketplace and choose the desired scope. For a local
development checkout, use:

```bash
claude --plugin-dir /absolute/path/to/claude-squared/mods/pairs-pane
```

Desktop hosts without a CLI flag can load that same absolute directory via
`CLAUDE_CODE_PLUGIN_DIRS` in the host's environment. Alternatively add the
checkout as a local plugin marketplace, install `pairs-pane` from it, then
use `/reload-plugins`. The mod never changes user settings itself.

After upgrading the server, start a fresh pair MCP server so it installs the
updated hook script. **New** hook invocations publish small records under
`<CLAUDE_HOME>/pairs/watches/`; watchers already running from an older script
will not appear as waits. Completion is recorded in a separate `.done` receipt
before cleanup. A held Windows file cannot cause the completed watch to recover
and wake again; a new watch of that pair has a different PID/start identity.
Dead watcher PIDs and detected PID reuse are also hidden.

The pane checks visibility every five seconds and starts a reader only while
placed and shown. A bundled stdlib Python reader reuses `wait.py`'s activity
rules and PID checks with a bounded input set. Session/all filtering happens
before activity reads. Collapsed and filtered-out rows never read log detail;
an expanded row reads its log backward in 256 KiB chunks until it holds six
turn starts (at most 1 MiB), plus its reply payload within the task-file cap. View switches and expand/collapse redraw cached content immediately;
reads run in the background, with at most one reader at a time. More controls
do no I/O. Transcripts are read only while open: on a page request, and every five seconds at **Latest**.

Activity records are the primary busy signal and supply task IDs before the
supplemental async-directory scan. That scan uses an approximately **150 ms**
deadline, plus a **50,000-entry cap on POSIX**; Windows enumeration supplies
cached mtimes. Old history is filtered by mtime without opening its JSON.
Each refresh considers at most 128 tasks: files modified in the last two hours, plus task IDs referenced by
selected activity or known-running cached summaries. Task JSON is capped at
64 KiB per file; metadata at 128 KiB (registry: 2 MiB), with a combined 4 MiB /
128-file JSON-read budget. A stat-only pass, live activity records and task/watch
metadata prioritize busy and recent pairs. At most 64 pairs get detailed
snapshots; every pair in the bounded registry remains listed. Old idle pairs use
registry-only compact rows. Pairs whose detail reads cannot fit stay visible as
**details skipped (budget)**, and budget exhaustion always shows a notice.
Compact task summaries
are cached in the mod across refreshes; this metadata cache contains no
prompt/reply bodies. Expanded detail is cached separately for instant redraw,
with a combined 1 MiB detail-output cap per snapshot. Oversized/unavailable
replies show an explanation. Old-history omissions alone do not change idle
status; other read-limit notes appear only for affected working/recent rows. This pane
is an overview, not an exhaustive substitute for `pair_status`/`pair_poll`.
Old unreferenced queued work may be omitted by the bounded task scan.

The reader makes no model calls and writes no pair state; only the two controls above write, through the MCP server. Closing the pane
cancels future refreshes. A failed read clears the display and shows an error
instead of presenting an old wait as live. Implementation and validation notes
for maintainers are in [docs/pairs-pane-notes.md](docs/pairs-pane-notes.md).

Python 3.7+ must be available to the host. In `/config`, the plugin exposes
`pairs-pane.python` (an executable path, no shell arguments),
`pairs-pane.claudeHome` (optional absolute home override), and
`pairs-pane.openOnStart`. Home resolution is the override, then the host's
`CLAUDE_HOME`, then `~/.claude`. If only the MCP server has a custom
`CLAUDE_HOME`, set the same directory in the plugin's option.

The mod API is early access. The maintainer confirmed the pane loads and renders in
Desktop; automated checks use the local CLI's function-hook test harness.
The API has no direct PID-liveness query, so the pane uses the read-only
Python helper through `$.process.run`. A host that refuses that call cannot
provide the pane's live view. Without an attached surface, `/pairs` reports
that no pane is available and does not start polling.
The current `$.process.spawn` API closes stdin after one input string, so a
long-lived request/response reader is not supported; the pane uses serial,
background one-shot reads instead.

Maintainer checks (local, no model calls):

```bash
claude plugin validate mods/pairs-pane
claude plugin test mods/pairs-pane
python scripts/run_offline_tests.py
```

## Self-woken turns (v0.12.0, Claude)

A pair that launches background work — `Agent(run_in_background=True)`, a
background `Bash`, or a `Workflow` — ends its turn with a **placeholder** reply
("recon's out, I'll synthesize when it lands"). Claude Code's notify-and-resume
then fires (the persistent runtime keeps stdin open) and the pair **resumes on
its own** with the real deliverable. claude-squared tracks that continuation as
its own async task, so nothing about it is hidden:

- the placeholder reply's footer says `⏳ BACKGROUND WORK LAUNCHED (…)` — don't
  re-send; the continuation is coming;
- `pair_status(name)` says *idle — but N background tasks from the last turn
  are still running* while the work is out, then **self-woken turn in
  progress** (the active / slow / likely-hung gradient applies) once the pair
  wakes;
- `pair_poll(name, wait_seconds=30)` waits for the wake-up — even before the
  self-woken task exists — and shows its reply; `pair_poll(name)` resolves to
  the *latest* task, which may be the self-woken one: it's labeled, and the
  latest `pair_send` task is named next to it; `wait.py <name>` follows the
  whole thing until the pair is idle;
- your **next** `pair_send` queues behind an in-progress continuation (FIFO — its
  result is never mistaken for your answer; a send from *another* MCP process
  queues behind it too) and its footer gives the self-woken count with a
  `pair_info` pointer. Verbose send/poll includes task ids, log ranges and cost;
- `main.log` shows `=== SELF-WOKEN TURN (task …) ===`, `[background launch: …]`
  and the CLI's `task_notification` so the wake-up has a visible cause;
- the self-woken task's record links back to the send it continues. In
  `async/<task>.json`, `continues_task` is the id of the original send whose
  turn launched the background work, and `woken_by` lists the CLI's background
  task ids whose completion woke it. A chain of self-woken turns, where one
  launches more work that wakes another, points at the original send.
  `continues_task` is set only when every `woken_by` id traces back to one send.
  A turn woken by anything else, such as a message from another session, has
  neither field. Each send's and self-woken turn's `result.background_launch_ids`
  lists the background task ids its turn launched. `pair_poll` on a self-woken
  task shows `continues send <id> (woken by …)` and points back to the send;
- **the send's watcher gets the report** (0.28). `pair_poll(<send>)` leads
  with `⏩ CONTINUED`: the final replies of the self-woken turns that continue
  it, each headed `continued in self-woken task <id>`, then the send's own
  reply, headed "it ended while background work was still out". At most
  three final replies are shown, oldest first, chosen in this order: the
  latest reply with a `<summary>` block (even from a turn that launched more
  work), the first of the trailing turns that launched no more background
  work (the pair's first words once its work was in: the likely report),
  then the newest of those (an "old timer finished" afterthought). If every
  turn launched more and none has a `<summary>`, the last one. While this
  chain still has a turn running, or background work or a wake-up of its
  own launches (stale entries aside), it says `⏩ CONTINUING` and labels
  them "so far"; other work on the pair doesn't count. Once the chain is
  closed, if the send's own reply has a `<summary>` and no continuing turn
  does, the report came first: the send's reply
  leads and the turns follow it under `⏩ CONTINUED AFTER THIS REPLY`. A
  root that was itself a self-woken turn with no known cause is called
  "this self-woken turn". The same layout appears for a stopped send and in
  summary mode (each reply's `<summary>`; the report file holds every reply
  in full, the send's earlier replies included) and verbose mode (plus a
  `continuation` object). The auto-watch notice names the send rather than
  the chain's last task, with each final reply's first line, and adds up to
  two other tasks of the pair that finished meanwhile (a compaction named as
  such, a send continued in its own self-woken turns marked so). `wait.py <pair>`
  ends its summary with `final reply: send <id> continued in N self-woken
  turn(s)`. The Codex completion callback counts the turns. All of them
  point at `pair_poll(<send>)`, so the report never has to be asked for
  again. Once the chain is closed and every file was read, its turn ids are
  saved on the send's record (`continuation_index`, refreshed hourly), so
  later lookups read only those files and newer ones.

**Background protection (0.16.0).** Killing a runtime kills its background work,
and the pair never wakes for it. So:

- the idle evictor never evicts a runtime with background work pending; after
  24 h with no log activity at all the work is marked *stale* ("may already
  have finished, no completion event seen") and stays protected. A runtime
  whose claude process dies records its background work as lost at once;
- a deadline only limits **waiting**, it never proves work ended: a wake-up
  that doesn't start within 2 min, or background with no completion event for
  24 h, stays protected and reads as *unknown* (`wait.py` exit 10) until
  something resolves it — a turn opens or ends, the runtime ends, or it is
  killed with `force=True`;
- `pair_clear`, `pair_rewind`, `pair_compact` and a `pair_update` that
  actually changes a spawn-pinned setting (model, effort, permission level,
  window, cwd, extra_dirs, allowed_tools, disallowed_tools, connectors,
  ultracode, backend_options, fallback model) **refuse** while work is
  pending — background work, a self-woken turn, or the wake-up between a
  completion and that turn — unless
  `force=True`, which kills it and records the loss; other `pair_update`
  fields, and re-sending a setting's current value, apply without a respawn;
- `force=True` only reaches **this** MCP process's runtime: while another
  process has work pending for the pair, those operations (and
  `pair_stop(hard=True)`'s session rotation) refuse even with `force` — stop it
  from the session that owns it, or wait. Only that process's *unconfirmed*
  work (a wake-up that never started, stale background) can be overridden
  with `force`;
- `pair_forget` and `pair_stop(force=True)` / `hard=True` kill and report what
  was lost; a soft `pair_stop` interrupts only the in-flight turn — background
  Bash and agents survive it (verified) and still wake the pair, and the result
  says so;
- a send from another MCP process waits (up to 30 min in all, or its hard
  timeout if shorter) while the process that owns the runtime has background
  work, a wake-up or a self-woken turn pending — otherwise that process's later
  wake-up would write a divergent history; a send in the owning process waits
  for its own wake-up the same way, so it never takes the self-woken reply.
  For unresolved work (a wake-up that never started, stale background) the
  send waits up to a minute, then goes ahead and says so in its result;
- every loss is recorded (activity file, the next send's footer, `pair_status`,
  and `wait.py` exit 9).

**Interim triage (0.16.0).** A self-woken turn that ends while background work
is still pending is an *interim*: progress, or a problem. Each one is triaged so
`wait.py <pair>` can flag the ones that need you. The source is the CLI's own
per-turn summary (`post_turn_summary`: status category, detail, needed action —
free), falling back to an isolated Haiku call (~$0.002, no tools, no MCP, no
settings, replaced system prompt) when that is missing, then a heuristic.
`pair_settings_set(interim_triage="auto" | "haiku" | "off")`. Replies to your
own sends are never triaged — you read those.

Sub-agent use is **not** gated — blocking fan-out stays the recommended shape,
and background launches are simply tracked. One caveat: a continuation that goes
silent for a full idle period (10 min) is finalized as `ABANDONED:` by a reaper so
it can't sit in flight forever; if the work later resumes, a fresh self-woken
turn opens. Neither Codex runtime has self-woken machinery.

## Connectors (MCP servers) per pair

A pair gets **no** MCP tools unless you name the servers — `mcp_whitelist=[...]` on `pair_create` or `pair_update`, on either backend. That includes Claude in Chrome (0.17.0): every Claude spawn passes `--no-chrome` unless the list names `claude-in-chrome`, and naming it only drops that flag — in a headless pair the CLI then connects Chrome only when `CLAUDE_CODE_ENABLE_CFC=1` is in the MCP server's environment. It's a deliberate per-pair choice: there is no global default for it, and this MCP's own `pair` server can never be selected (recursion). Claude pairs can use local servers from your Claude config (user, local, or the project's `.mcp.json`) and your claude.ai connectors (names as `claude mcp list` shows them, e.g. `"claude.ai Gmail"`, or `claude_ai_Gmail`); Codex pairs can use servers from `~/.codex/config.toml` (`codex mcp list`).

How a selection is applied differs, and it matters for what runs in the background. With no selection, or only local servers selected, a Claude pair starts in strict mode with exactly those servers' definitions — nothing else starts. Selecting a claude.ai connector or a plugin server requires dropping strict mode: then **every server in your Claude config starts** for that pair (this MCP's `pair` server included), and only the selected servers' tools are exposed to the model — the rest are hidden, not stopped. Codex pairs only ever start the selected servers.

Neither backend sandboxes a connector's own process — once a call is allowed, the connector acts with its own privileges, even from a read-only pair. So **the pair's permission level decides which connector tools run**:

| Pair's level | Codex | Claude |
|---|---|---|
| `read-only`, `plan`, `workspace` | only tools the server marks read-only | none run; each blocked call is reported back (pre-approve individual tools with `allowed_tools`) |
| `auto` | all tools; Codex's reviewer judges each write | all tools of the selected connectors, pre-approved |
| `unrestricted` | all tools | all tools |

A selected connector the backend can't see is stored and reported as "not available and not activated" — never an error — and each turn notes a selected connector that failed to start or needs authentication. `pair_fork` keeps the selection; `pair_handoff` carries over the connectors Codex can see and warns about the rest. Connectors are heavy (one can add dozens of tool definitions to a pair's context), so select only what the pair needs.

## Trimming a pair's fixed context (Claude, 0.17.0)

Tool definitions are part of the fixed context a pair carries on every turn. `disallowed_tools=[...]` on `pair_create` / `pair_update` passes each entry as `--disallowed-tools`. Per Claude Code's docs, a bare tool name (`"Artifact"`) removes that tool's schema from the model's context; a rule (`"Bash(git push *)"`) only denies matching calls and leaves the tool in context. Good candidates are tools a headless pair rarely needs, such as `Artifact` or the plugin- and skill-suggestion tools; `pair_context` shows the effect. (`AskUserQuestion` is always removed — it can't work headless.)

The list is re-applied at every spawn — warm runtime, per-send override, compaction, fork, `/context`, `pair_invoke` — so a `pair_update` applies at the next send without a `pair_clear`, and every path sends the same tool list, which keeps compaction and override sends on the prompt cache. Changing the list costs one uncached turn on the next send. `[]` clears it, `pair_fork` keeps it, `pair_handoff` drops it, and Codex pairs refuse it (limit a Codex pair with its permission level).

## API-key billing (Claude, 0.18.0)

Since October 2026 Max and Team plans include monthly API credits for one linked Console org ([support article](https://support.claude.com/en/articles/17154008-monthly-api-credits-for-max-and-team-plans)). They cover `claude -p` runs made with an API key from that org — not runs signed in with your plan. A Claude pair can be moved onto that key, one pair at a time. Every pair starts on the plan.

**Who decides.** Only you. `pair_billing`'s tool description tells agents to switch a pair to the API only when you have asked for it in your own message — never on their own, not to get past a usage limit. Switching back to the plan is always allowed. To be asked yourself every time, add `"ask": ["mcp__pair__pair_billing"]` to `permissions` in your Claude Code settings: the host then prompts before each call (an `ask` rule holds in auto, acceptEdits and bypass modes).

**Setup.** Restart every Claude Code session (every MCP server process) after installing 0.18.0, before the first `pair_billing`: a still-running 0.17 server forking an API-billed pair would copy `billing: api` into the fork. Then write the key to `~/.claude/pairs/api_key` — one line. Any Console API key works: a personal key (`sk-ant-usr…`), a service-account key or a legacy workspace key (`sk-ant-api…`). A personal or service-account key must be created scoped to a single workspace (otherwise the API answers "anthropic-workspace-id is required…", shown as `API KEY REJECTED` with that fix). OAuth tokens (`sk-ant-oat…`, `sk-ant-ort…`) and Admin API keys (`sk-ant-admin…`) are refused. The MCP reads it at every spawn and keeps it out of the registry, command lines, logs and tool results; `pair_info` shows its last four characters. A rotated key respawns the pair at its next send (once no background work is pending — a respawn would kill it). A missing or malformed file refuses the send (never a silent fall back to the plan), and `pair_billing(name, "api")` refuses while the file is missing.

**Switching.** `pair_billing(name, "api")`, and back with `pair_update(name, billing="plan")` or `pair_billing(name, "plan")`. Either respawns the pair at its next send, costs one uncached turn (prompt caches are per org), and refuses while background work is pending unless `force=True`. `pair_clear`, `pair_rewind` and `pair_stop(hard=True)` keep the billing; `pair_fork` and `pair_adopt` start on the plan; `pair_handoff` to Codex drops it. There is no default for it.

**What an API pair runs with.** `ANTHROPIC_API_KEY` from the file, without `CLAUDE_CODE_ENTRYPOINT` (a pair started from a desktop session inherits `claude-desktop`, and with it the CLI ignores the key — measured) and `ANTHROPIC_AUTH_TOKEN` (it outranks the key). The prompt-cache TTL is set to 1 h (an API key otherwise gets 5 min). **The pair's own processes — its Bash commands, hooks and MCP servers — can see the key in their environment.** (`CLAUDE_CODE_SUBPROCESS_ENV_SCRUB` would hide it, but on CLI 2.1.296 it forces every pair's permission mode to `default`, and Bash could read the key file anyway.) Bound what the key can spend in the Console instead: an expiry on the key, no payment method on the org (then only the monthly credits can be spent), or a workspace spend limit. The switch refuses when the MCP server's environment points the CLI at Bedrock, Vertex, Foundry or a non-Anthropic `ANTHROPIC_BASE_URL`. claude.ai connectors don't load on an API key; `pair_billing` warns when the pair's `mcp_whitelist` names one.

**Plan pairs are plan by construction.** In `-p`, an API key in the environment beats your login, so a key set where the MCP server starts would silently bill every pair. Every Claude spawn (pairs, triage, `claude mcp list`) now drops an inherited `ANTHROPIC_API_KEY` unless the pair is on API billing.

**Cost.** An API pair's reply footer shows what the turn cost and the pair's API total; `pair_info` shows this session's cost at list prices and what the pair has billed to the key since it began (that figure survives `pair_clear`). Compaction and `pair_invoke` spend count too. The CLI reports a running total that a resumed session continues from its earlier processes; claude-squared books each turn only its step over that restored total (fixed in 0.23.3: every runtime restart used to re-book the whole session, overstating API spend about fourfold); a request the API refused (no credits, rejected key) counts as $0. When the credits run out the turns fail — rendered as `API CREDITS EXHAUSTED` with the way back — and nothing is charged to the plan. A rejected key, or a key or org that was switched off, shows `API KEY REJECTED`. Both banners appear only on an error result, never on an answer that quotes the text.

**The key file and the pair.** Every Claude spawn carries a deny rule for reading the key file with the Read tool (probed on Windows), so the key can't end up in a transcript that way. It does **not** cover shell commands: a pair allowed to run `cat` can still read the file. Keep it readable by your account only.

## Mid-flight config changes

`pair_update` propagation depends on the field category — three buckets:

| Category | Fields | When change takes effect |
|---|---|---|
| Per-send | `model`, `effort`, `permission_mode`, `context_window`, `backend_options`, `ultracode`, `fallback_model`, `mcp_whitelist`, `allowed_tools`, `disallowed_tools`, `billing` (0.18.0; `pair_billing` for the API) | Next `pair_send` (registry write + runtime eviction → respawn with new values) |
| Server-side | `allowed_invocations`, `context_alert_at` | No eviction needed (MCP-layer, not pinned to the CLI subprocess). `allowed_invocations`: next `pair_invoke`. `context_alert_at`: next send's result, `pair_status`, and running `wait.py` watchers at their next poll (exit 8 at once if the new level is already behind the context). Mutable freely. |
| Pinned-at-create | `system_prompt_append` | **Only after `pair_clear`** — the Claude CLI keeps a session's first appended system prompt; rotation creates a fresh session with the new pinned config. Codex threads created by 0.19+ also pick up a new `system_prompt_append` at their next compaction |
| Pinned-at-spawn | `cwd`, `extra_dirs` | Next spawn after eviction. A Claude `cwd` change ALSO moves the session JSONL across project dirs (rejected with recovery hint if the move fails); Codex threads aren't cwd-keyed |

Since 0.16.0 only an *actual* change evicts the runtime — a `pair_update` that sends the current values is a no-op (restart a warm runtime with `pair_stop(name, force=True)`), and a change to a spawn-pinned field refuses while the pair has background work pending unless you pass `force=True` (the work is killed and recorded).

## Per-pair invocation allow-list (v0.8.1+)

`PairSpec.allowed_invocations: list[str] | None` gates which slash commands the calling agent may run via `pair_invoke`. Patterns use `fnmatch` glob syntax (stdlib).

| Value | Meaning |
|---|---|
| `None` (default) | Allow all (backward-compat with pre-v0.8.1) |
| `["clear", "compact", "mcp__claude_ai_*"]` | Allow only matching skills |
| `[]` | Deny all (explicit lockdown) |

Mutable via `pair_update(allowed_invocations=...)` **without runtime eviction** (server-side check, not pinned to the CLI subprocess). Settable as a per-user default via `pair_settings_set` — but `[]` (deny-all) is **refused** as a global default since it would silently break every fresh pair (same foot-gun guard as `unrestricted`).

**Threat model**: this is **safety rails, not enforcement**. `pair_invoke(name, "clear")` is blocked when `clear` isn't in the list, but `pair_send(name, "please clear yourself")` can still cause the pair to self-invoke `/clear` via natural language. The value is preventing **accidental** main-agent missteps on first-class commands like `/clear`, NOT adversarial protection.

## Design notes

- **One vocabulary, translated per backend.** Permission levels, effort names, `context_window` and model aliases are backend-neutral on the tool surface; each adapter maps them to native flags. The old Claude spellings stay accepted as input aliases so nothing an agent learned before 0.13.0 breaks.
- **`--model` and `--effort` re-passed every call** because they don't persist on resume in either CLI.
- **`--append-system-prompt` pinned at create** because the Claude CLI keeps a session's first one. MCP flags are re-applied on every spawn instead (verified: a resumed session uses the new ones), which is what lets `pair_update(mcp_whitelist=…)` take effect without a `pair_clear`. `--allowed-tools` (re-verified 2.1.322: a resumed session uses the new rules, widening and narrowing), `--disallowed-tools`, `--settings` and Claude `backend_options.args` are re-applied the same way.
- **Per-pair FIFO lock** in the server: concurrent `pair_send` to the same pair queue automatically (cross-process too; Codex's own thread-store lock is the belt).
- **Claude** uses a warm stream-json runtime for normal sends and one-shot processes for slash commands. **Codex** defaults to one `codex exec` process per turn. The optional `appserver` runtime keeps a native `codex app-server` process warm and supports steering.
- **Auto is the default permission level** — `unrestricted` is refused as a global default.
- **Dynamic model availability.** The Claude CLI is the authority for Claude ids (unknown families pass through); `~/.codex/models_cache.json` is the authority for Codex (default choice, aliases, effort levels, windows, deprecations) — nothing model-specific is hardcoded beyond the never-default policy.
- **Path encoding** for `~/.claude/projects/<encoded-cwd>/<uuid>.jsonl` lookups uses a single source: `cli_paths.encode_cwd_for_project()`.
- **CCD/Cowork users**: this MCP is intended to be loaded by vanilla `claude` CLI sessions. The CCD harness loads MCPs differently and may or may not surface these tools.
- **Further reading**: `docs/design-2026-05.md` (the original design plan, historical), `docs/codex-maintenance-2026-09-08.md` (the 0.14.0 maintenance branch and Desktop-callback prototype), and [Codex completion-adapter work record](docs/codex-completion-adapter-2026-10.md) (implementation, pinned clone setup and October 7 native lifecycle findings/fixes).

## Limits / known issues

- **Idle Claude pairs expire: the Claude CLI deletes old session transcripts.** Claude Code runs a transcript-retention cleanup governed by `cleanupPeriodDays` in `~/.claude/settings.json` (unset → 30 days). It deletes exactly the session JSONLs a pair resumes from. **If you rely on long-lived pairs, set `cleanupPeriodDays` to a large value** (e.g. `36500`) — this MCP never writes your `settings.json`. It cannot be disabled (`0` is a trap: it fails validation and historically disabled transcript *writing*). The sweep runs on interactive/desktop startup, not on the headless calls pairs use. Recovery: the pair's own `main.log` survives; `pair_clear(name)` rotates onto a fresh session with all pinned config.
- **Premium models warn, they don't block.** Plan-gated models (Claude Fable — own weekly limit, faster burn; Codex Astra — frontier tier, most usage-hungry) raise a `💳 PREMIUM MODEL` notice when a pair is switched onto one, at most once per server process per pair/model. They are never chosen as defaults, but stick once set. The table encodes commercial terms and is dated in-source; verify before trusting it.
- **Codex has no slash-command channel** (`pair_invoke` hard-errors with the reason); `pair_compact` works via the app-server but costs a full-context turn and loses detail — pick `context_window="1m"` for large work.
- **Registry damage is preserved, never overwritten.** An entry that fails validation (an unknown permission spelling, a missing field, something a newer version wrote) is quarantined: kept verbatim on disk, hidden from the tools, listed by `pair_list` as `UNREADABLE`, and carried through every save while the other pairs keep working — repair or delete it by hand. If the file's root is unreadable (invalid JSON, non-object root, a bad or newer `version`) it reads as empty, a copy is kept as `registry.corrupt-<sha>.json`, and every mutation raises until the file is fixed or restored.
- **Codex `pair_tool_detail` covers turns run since 0.14.0** (the item sidecar); older turns only have the main.log previews.
- **Mixed-version MCP processes are unsupported — restart every session after installing.** This protects data, not just behavior: a pre-0.14 process still drops registry entries it can't parse when it next writes the file (a quarantined entry survives only while every writer knows to preserve it); it can only be stopped through the compatibility marker (per-pair, so it stops whatever that process is executing on the pair); and a pre-0.13 process can't read the neutral vocabulary at all.
- **Codex `queue`** (Codex's native message queue) is deliberately not exposed: a message queued by one MCP process would be consumed by another process's send.
- Gemini adapter not implemented (Gemini's `--resume` uses index, not UUID — needs more design work).
- Permission denials are surfaced but not retried automatically; the calling agent decides what to do.
- No automatic compaction on Claude; the warning at ≥60% is informational. Caller must invoke `pair_compact`.

## License

MIT (see LICENSE.txt).
