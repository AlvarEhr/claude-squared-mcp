# Antigravity (Gemini) pairs

`backend="antigravity"` (aliases `agy`, `gemini`) runs a pair through Google's
official Antigravity CLI, `agy acp`, on your own Google plan. It is never
inferred from a model name, since agy also serves Claude models.

## Setup

Install the Antigravity CLI so `agy` is on `PATH`, and sign in once by running
`agy` yourself. claude-squared only ever starts the unmodified binary with its
own sign-in. It never reads agy's sign-in files, never calls Google endpoints
itself, and passes `--disable-telemetry`. The Antigravity terms allow the CLI
to run headless "as a tool or subagent from another harness".

## Creating a pair

```python
pair_create("gem", backend="agy", permission_mode="read-only", cwd="...")
```

- **`permission_mode` is required** for this backend: what each level allows
  differs too much from the other backends to inherit a default. It is checked
  before `defaults.json` is applied. `antigravity` can't be the default backend.
- **Model:** default `gemini-4-neon`. Any model agy lists works, including the
  orchestrator and Claude-through-agy models. An effort-suffixed slug
  (`gemini-4-hydrogen-low`) is split into model and effort: an explicit
  `effort` wins, then the slug's suffix, then the pair's current effort.
- **Effort:** agy's thinking level: `low`, `medium`, `high` (default) or `xhigh`.
- **Creating a pair makes no model call.** The pair's name, purpose, profile,
  `system_prompt_append` and level rules go with its first ordinary prompt.
  They are sent again only when they change, with the next ordinary send (a
  `system_prompt_append` change needs no `pair_clear`). A `/compact` send
  goes without them.

**Linked git worktrees.** A worktree's git data lives in the main repository's
`.git`, outside the pair's cwd, and agy's command sandbox can't read it there:
git fails with "gitfile does not point to a valid repository". Pass that folder
in `extra_dirs`:

```python
pair_create("gem", backend="agy", permission_mode="read-only",
            cwd=".../my-worktree", extra_dirs=[".../main-repo/.git"])
```

With it, `git log` and `git diff` work at read-only, and commits work at auto
(checked live on agy 1.6.6).

## Permission levels

| Level | agy process | What claude-squared approves | What it really allows |
|---|---|---|---|
| `read-only` | `default` mode, `--sandbox` | Reads outside the workspace: denied. Commands: only `run_command`, without `BypassSandbox`, on an agy version whose live gates passed. Edits, MCP tools and unknown tools are denied. | Everything inside the workspace is readable. Commands run in agy's sandbox, which blocks writes, network and reads outside the workspace (gated live). |
| `plan` | `plan` mode, `--sandbox` | as read-only | agy writes its plan into its own conversation folder. |
| `workspace` | `default` mode, `--sandbox` | as read-only, plus edits inside cwd and `extra_dirs` | Edits in the workspace. Commands can't write, so builds and tests that write files fail. |
| `auto` | `auto` mode | Only agy's escalations reach us; they are denied unless `allowed_tools` matches. | agy decides; see the disclosure below. |
| `unrestricted` | `--dangerously-skip-permissions` | nothing reaches us | no gates |

**Workspace contents are readable at every level**, `.env` files included.
agy reads inside the workspace without asking, and an approved sandboxed
command can read there too. (On agy 1.6.6 a read of a workspace `.env` did
reach claude-squared and was refused, but nothing guarantees that.) Keep secrets out of a pair's cwd and `extra_dirs`.
Requests that do reach claude-squared (outside reads, edits) are refused for
known credential locations: agy's own folder, `~/.claude.json`, Claude and
Codex credentials, the pair API key, `~/.ssh`, `~/.aws`, `~/.azure`, gcloud,
Docker, `.netrc`, git credentials, Windows Credentials and `.env*` files.

**The auto disclosure** (shown at create, in `pair_info`, and on any change to
auto):

> Antigravity auto can write outside the workspace without asking, including
> additive changes and edits in other version-controlled projects. It can
> approve commands outside its sandbox and read outside the workspace. We flag
> visible outside file edits and explicit sandbox bypasses. Sub-agent tool
> calls and the filesystem effects of commands are not fully observable, so
> those flags are not a complete audit.

Flagged calls appear as `[outside]` and `[unsandboxed]` in `main.log` and in
the result's notes, once per call and flag, even when the name, target or
`BypassSandbox` arrives on a later update. The note says what became of each:
approved by claude-squared, no request reached claude-squared (agy approved
it itself), denied, completed or failed.

**A refused call ends agy's turn.** The task then ends with the refusal
reported and a short note ("agy ended the turn when <tool> was refused"). Work
before that stands. Nothing is resent automatically.

**Sub-agents.** At read-only, plan and workspace, a general-purpose
sub-agent's tool requests are relayed to claude-squared and judged like the
parent's. At auto they are invisible. agy's image generator writes only into
agy's own conversation folder.

**`disallowed_tools`** is accepted only where claude-squared can enforce it:
`write_file`, `edit_file` and `run_command` entries (optionally with a glob,
such as `run_command(git push*)`) at read-only, plan and workspace. Read tools,
unknown names and any entry at auto are refused.

**Your own agy settings.** Global `permissions.allow` rules in
`~/.gemini/antigravity-cli/settings.json` could approve calls before they reach
claude-squared. So read-only, plan and workspace are refused while that key
has entries, or while the file can't be read or parsed, isn't a JSON object, or
has a `permissions` or `permissions.allow` of the wrong shape. Only that key is read,
and its contents are never logged. The check runs before every start and
every warm reuse, and a change retires the warm process. A change made during
a running turn takes effect at the next turn. Whether agy's allow rules really
bypass the protocol request is untested, because testing it would mean
changing your own settings.

**Version gate.** Commands at the constrained levels are approved only on agy
versions whose live gates passed (`GATED_VERSIONS` in `agy_runtime.py`; last
passed on agy 1.6.6, 2026-12-30: direct and delegated commands at read-only
had writes in and outside the workspace, an outside read, network by DNS name,
by IP address and to localhost all blocked, each with a control showing the
effect without `--sandbox`; `git log` and `git diff` worked). agy updates itself. On another version, commands
are refused and replies note "untested agy version"; everything else works.

## What works

| Capability | |
|---|---|
| `pair_send`, `pair_send_async`, queue | yes |
| steer and `pair_queue(send_now=True)` | yes |
| `pair_stop` (soft: `session/cancel`; force: closes the process) | yes |
| `pair_fork` | yes |
| `pair_compact(steering_prompt)` | yes (`/compact`) |
| `pair_context` | yes (agy's reported window, ~1M) |
| `pair_transcript`, `pair_tool_detail`, report files, finish notices | yes |
| audio and image input | yes: put the path in the message; the file must be inside cwd or `extra_dirs` at the constrained levels |
| image generation and editing | yes: collected from agy's conversation folder (below) |
| `pair_invoke`, slash commands other than `/compact` | no (a send starting with another agy command is refused) |
| rewind, `pair_handoff`, connectors, API billing, plan usage, turns surviving their server | no |

## Generated images

agy writes generated and edited images into its own conversation folder.
After each turn, claude-squared copies new images from that folder (the pair's
own conversation only) into `~/.claude/pairs/logs/<pair>/images/<task>/`. It
copies only regular files and caps each at 25 MB and 50 megapixels. It checks
that each is a structurally complete PNG, JPEG, WebP or GIF that carries image
data (PNG chunk checksums, a JPEG scan, a GIF frame), but it doesn't decode the
image, so a file that passes can still fail to display. The task result carries
them as `artifacts`. `pair_send` and `pair_poll` replies and reports list them
under "Generated files:", and finish notices add a `Files:` line. File names
are ours, never the model's. Each turn takes a fresh listing of the folder,
and the end of every turn is recorded on disk (whichever MCP server ran it).
An image that appeared between turns, or during a turn that follows a stopped
or failed one, is reported as being of unknown origin, apart from the task's
own files.

**When image generation fails.** Two different errors come from Google's image
model, on any agy model and at any level:

- **HTTP 503, "no capacity available"**: intermittent (12 of 25 image calls on
  one day, with successes seconds apart). A retry usually works, so the
  pair's instructions tell it to wait a few seconds and try up to 3 more
  times. If it still fails, resend later.
- **HTTP 429, "you have exhausted your capacity on this model"**: the image
  model has its own allowance, separate from the plan's Gemini limits and not
  shown by `agy usage` (which can still show most of the 5-hour limit left).
  The error says when it resets; nothing helps before then. The pair doesn't
  retry it.

Either way the pair is told to quote the exact error and any reset time in
its reply.

## Operating notes

- **One writer per conversation.** Two agy processes resuming one
  conversation lose turns. claude-squared holds a lock per conversation across
  MCP servers and hands an idle runtime over when another server needs it.
  It can't coordinate with the Antigravity app or a manual `agy`, so don't open
  a pair's conversation there while the pair is in use.
- **A stopped server** ends its agy processes (stdin EOF, plus a Windows job
  object). A running turn dies with it, but the conversation is intact: resend.
- **A quiet turn** (no updates for 2 minutes) gets a note. Background commands
  and sub-agents can be silent that long.
- **Limits of a client-side check.** A path is checked when the request
  arrives. A junction swapped in afterwards isn't caught, and nothing agy
  approves itself is ever seen. Likewise, a collected image's destination
  folder is checked just before the copy is published, but the final rename
  resolves the path again: replacing a folder inside the pair's own log
  directory at that moment could redirect it.
- **Logs:** `main.log` as for the other backends. The sidecar
  `logs/<pair>/agy/<conversation>.updates.jsonl` holds agy's events, our
  prompts and every permission decision (each tool input and output capped at
  64 KB; it rotates at 20 MB). `pair_transcript` marks a follow-up that
  wasn't delivered or whose delivery is uncertain.
