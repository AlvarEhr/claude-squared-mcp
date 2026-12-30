# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). This project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.32.0] — 2026-12-30

### Added

- **Antigravity backend** (`backend="antigravity"`, aliases `agy` and
  `gemini`). It runs Gemini and other agy models through Google's official
  `agy acp` CLI on your own plan, with one warm process per pair. Supported:
  send, steer, `pair_queue(send_now=True)`, soft and force stop, fork,
  `pair_compact`, `pair_context`, `pair_transcript`, `pair_tool_detail`, report
  files and finish notices. Audio and images can be sent by putting their path
  in the message. Generated images are collected into the task's `artifacts`;
  reports list them under "Generated files:" and notices add a `Files:` line.
  See [docs/antigravity.md](docs/antigravity.md).
- `pair_create` for an antigravity pair requires an explicit `permission_mode`
  and defaults the model to `gemini-4-neon`. At read-only, plan and workspace,
  agy runs with `--sandbox`. claude-squared approves only sandboxed
  `run_command` calls (never `BypassSandbox`, MCP tools or unknown tools), and
  only on an agy version whose live sandbox gates passed. Workspace edits are
  approved at workspace. Reads outside the workspace are denied. A refused call
  ends agy's turn and is reported. At `auto`, a disclosure of what agy decides
  by itself is shown at create, in `pair_info` and on any change to auto.
- These levels are refused while agy's own `permissions.allow` settings have
  entries or can't be read. This is checked at every start and warm reuse.
- `disallowed_tools` is accepted on antigravity pairs only where it can be
  enforced: `write_file`, `edit_file` and `run_command` entries at read-only,
  plan and workspace.

### Changed

- The pairs pane shows an antigravity pair's transcript from its sidecar, and
  reads any backend's label in steer replies.
- `defaults.json` is read one setting at a time. A value this version can't use
  is ignored and kept on disk, where the whole file used to be dropped.
  `pair_settings_get` lists ignored settings by name.
- `pair_create` refuses when the stored default permission level is invalid
  (unless the call passes one), and when the stored default backend isn't
  available, instead of falling back to another.
- A pair whose backend a server can't run still shows in `pair_list` and
  `pair_info`. Every other tool refuses it and names the backend.
- `pair_create` reads the defaults once, so a change made at that moment can't
  mix two configurations.

## [0.31.0] — 2026-12-18

### Added

- `pair_queue(name, task_id, send_now=True)` steers a queued send into the
  running turn now, as `pair_send_async(steer=True)` would. The reply starts
  `Sent now:` and names the running task it joined; the queued task ends
  `done` with `sent_now_into`, so watchers point at the joined task. Claude
  pairs and Codex app-server pairs; a refusal starts `Not sent:` and the send
  stays queued.
- Codex plan usage is kept account-wide (last figure seen, its reset time and
  age) and shown by `pair_status` and `pair_list` for Codex pairs. Sends to a
  Codex pair warn at 85% or above; they are never blocked.
- `pair_list` lines show each pair's working folder, shortened.

### Changed

- Codex commands the sandbox blocked with an OS permission error read
  "sandbox blocked access to <path>". On a workspace or auto pair they are
  listed apart from approval denials, with a hint (`extra_dirs`, or why it
  won't help for `.git`), instead of "retry needs the USER's explicit
  authorization"; on a read-only or plan pair they keep that wording, since
  more access is the user's decision. This applies in `pair_poll`,
  `pair_status`, `wait.py`, the auto-watch notice and the Codex completion
  callback.
- Finish notices (auto-watch hook, `wait.py`, Codex completion callback)
  quote an excerpt of the final reply: its last `<summary>` block, else its
  opening, capped at 600 characters (was one ~120-character line; the
  callback quoted nothing). The excerpt is framed as the pair's words: a
  label, every line prefixed with `│ `, an end line. The hook notice starts
  with a line saying it is a finish notice, not an error, since Claude Code
  labels every async hook's output "Stop hook blocking error".
- When a notice lists several report files, the one holding the final answer
  reads `Report (final): …`.

### Fixed

- `pair_list(cwd=…)` compares resolved paths case-insensitively on Windows
  explicitly, and the tool description says how the subtree filter matches.

### Pairs pane 0.5.0

- **Fixed: older conversation items now expand to their full text.** `main.log`
  keeps previews (300 characters for a send, 400 for pair text, 2000 for a
  steer), so opening an older item showed the same preview again. The pane now
  reads the full text when the item opens, from its task record (the send's
  message, the task's replies) or else the session transcript. It shows
  "loading…" meanwhile, and a "Preview only" note when the text can't be
  found. Only items with more to show are offered as expandable.
- **Added: Send now on queued sends.** Each queued send gets a button that
  delivers it into the running turn, through `pair_queue(..., send_now=True)`.
  A refusal shows its reason and leaves the send queued. The button appears
  only when the server's `pair_queue` offers `send_now`.

## [0.30.0] — 2026-12-17

### Added

- Steering a running Claude pair asks the CLI to move foreground calls to the
  background after 60 seconds of runtime if the steer is still unread. Work
  keeps running and reports back. The steer goes through unchanged first,
  preserving slash commands. The handle reports the request and `main.log`
  records the outcome. Adjust `steer_background_after_seconds`
  with `pair_settings_set` or set it to zero to disable. Queued sends and
  Codex are unchanged.

## [0.29.1] — 2026-12-16

### Fixed

- Tasks save full replies before publishing completion. Auto-watch, wait.py
  and Codex completion notices include the report path. Summary polls refresh
  the file with any later continuations and warn if a reader blocks the refresh.
  `wait.py --each-turn` reports stops and failures that arrive after activity closes.
- Codex app-server warnings include the message once per turn. Exec skips empty
  guardian reviews. Git's warning about an unreadable global ignore file no longer
  triggers a blocked-action notice, even when another command runs Git.
- Windows sandboxed Codex pairs can run Git in their working directory and
  `extra_dirs` without ownership errors or warnings about the global ignore file.
- `pair_update` accepts purpose and context alert changes during a turn.
  Lock timeouts now explain when to retry, including for local turns.

## [0.29.0] — 2026-12-15

### Added

- Codex pairs can opt into a warm app-server runtime with
  `backend_options={"runtime": "appserver"}` or the global `codex_runtime` setting.
  Exec remains the default. The native runtime supports mid-turn follow-ups, live context,
  soft cancellation, compaction and forks. A shell command may finish after
  cancellation. Force stop tears down the process tree and keeps the thread.
- `pair_info` and `pair_runtimes` report installed and running Codex versions.
  The native runtime uses `thread/revert` for rewind and keeps auto review.
  See [runtime setup and recovery](README.md#choosing-a-codex-runtime).

## [0.28.0] — 2026-12-13

### Fixed

- **"A pair's newest task" no longer depends on directory order.** The
  auto-watch hook, wait.py, `pair_poll(<name>)` and the `wait` command picked
  it by start time alone; tasks registered within one clock tick (about
  15.6 ms on Windows before Python 3.13) tied. Ties now go to a running or
  queued task, then the later finish, then the id.
- **Self-update status:** a server whose new code fails to import says so
  ("does not import") instead of "waiting for idle".
- **Pairs pane dates:** a log whose creation time equals its last write
  (macOS lowers the birth time when a file's mtime is set back) no longer
  pushes earlier turns a day late.

- **A report given in a self-woken turn reaches whoever watches the send.**
  When a send's turn launched background work and ended on an interim reply,
  the real report came in a self-woken turn, but managers were shown the
  interim, or the chain's last turn, and asked the pair to repeat itself.
  - `pair_poll(<send>)` (normal, `summary=True`, `verbose=True`, and a
    stopped send) now leads with `⏩ CONTINUED`: the final replies of the
    self-woken turns that continue the send, each headed "continued in
    self-woken task X", then the send's own reply, headed "it ended while
    background work was still out". At most three final replies, oldest
    first, chosen in this order: the latest `<summary>` reply, the first of
    the trailing turns that launched no more background work (the likely
    report), then the newest of those. While
    this chain still has a turn, background work or a wake-up of its own
    out, `⏩ CONTINUING` labels them "so far". When the send's own reply
    holds the `<summary>` and no turn does (once the chain is closed),
    the send's reply leads and
    the turns follow it. Verbose output adds a `continuation` object;
    summary mode's report file holds every reply in full.
  - The auto-watch notice names the send, not the chain's last task, with
    each final reply's first line and the send's own, and up to two other
    tasks that finished meanwhile (compactions named, continued sends marked). `wait.py <pair>` says `final reply:
    send X continued in N self-woken turn(s)` and lists them. The Codex
    completion callback counts the continuation. Each of these points at
    `pair_poll(<send>)`.
  - A closed chain's turn ids are saved on the send's record
    (`continuation_index`, only after every file was read, refreshed
    hourly, written as that one key), so later lookups read only those
    files and newer ones.
  - A self-woken task's record and render are unchanged; its poll adds a
    line pointing back to the send.
  - Notice previews show a reply's `<summary>` text instead of a bare
    `<summary>` tag.
  - The short `⏮ N SELF-WOKEN TURN(S)` footer line now says these turns ran
    before this send, and points at `verbose=True`. It used to point at
    `pair_info`, which never listed them.
- **Denied tool calls are named, not just counted.** Up to five (then
  "+N more"), as `[T-N] Tool: <command or input> — <reason>`, in
  `pair_poll` (normal and summary), its verbose block (up to 50),
  `pair_status` (the latest task, or the send and its whole self-woken
  chain), the auto-watch notice, `wait.py <pair>`'s summary, and as a count
  in the Codex callback. `result.permission_denials` entries gain `tag` (the
  call's main.log tag) and `reason` (the error text the CLI returned for
  it) on Claude pairs.
- **main.log marks each denied call.** One line per denial, just before the
  turn's `=== TURN … ===` marker, so it falls inside the turn's log range
  (Claude): `[HH:MM:SS] [T-N] [denied] Tool({json input, ≤120 chars})`,
  plus ` — reason: <≤160 chars>` when known. The `[T-N] ` part is omitted
  when the call's tool_use was not logged.

- **Pairs pane 0.4.1.**
  - Conversation:
    - A turn that logs more than one result no longer loses the pair's
      earlier mid-turn text.
    - The 80-item trim keeps each kept turn's divider, so a running turn's
      text is no longer drawn under the previous turn.
  - Transcript:
    - The newest reply no longer appears twice (the CLI's request-copy
      rows are skipped).
    - A Codex thread made since the state database's last checkpoint is
      found.
    - Opening it or paging scrolls to the newest message.
  - Turns written before the log's first DATE line are dated from their task
    records or task files, not a day late.
  - A card whose latest task is older than the reader's recent scan finds it
    through the log's `[send]` line instead of saying "Latest reply
    unavailable".

### Added

- **Pairs pane 0.4.1.**
  - Tool activity shows denied calls (commands needing approval, auto-mode
    or hook blocks) as red **denied** entries with their command, and the
    turn's divider says **n blocked**.
  - A send's turn divider says **continued in self-woken X** when
    self-woken turns carried its work on, so a report that came later isn't
    missed.
  - The Transcript at Latest says how many tool calls the pair has made
    since its newest message and when it was last active.

### Documentation

- `result.earlier_responses` is oldest first, with the final reply in
  `response`; `finished_at` and `log_line_start` increase (README and a
  test).

## [0.27.0] — 2026-12-11

### Added

- **Quiet self-update (Claude Code hosts).** A server whose installed code
  changed on disk (a merge into an editable install, a reinstall) exits by
  itself at its first fully idle moment, and Claude Code starts the new code
  at the next pair tool call (Claude Code restarts a stdio server that exited
  cleanly; measured on CLI 2.1.332–2.1.345).
  - Armed only when the host's initialize handshake names `claude-code`.
    Other hosts (Codex Desktop, Claude Desktop's chat app), never measured to
    restart a server, get `update pending (…): restart this session to use
    it`. The Desktop extension never starts the check.
  - The check runs about once a minute on file sizes and modification times,
    hashing contents only when those change, and waits for a tree that is
    still changing to settle.
  - Idle means nothing for 5 minutes (no MCP message or stdin bytes, no
    runtime log or stdout activity), no request in flight, no warm runtime
    with a turn open, background work, a pending wake-up or a self-woken turn,
    no async task held by the server whatever its status (running, queued,
    finishing; Codex included), no unsaved task result, no pair lock held, and
    no undelivered Codex completion notice while the dispatcher runs.
  - The new code must compile (every file) and import in a child Python run
    from the package's parent directory, without the import's side effects
    (orphan sweep, script installs). A compile or import error keeps the
    server up and is logged once; a timeout is retried.
  - The exit closes idle warm runtimes gracefully, as a manual restart does
    (stdin closed, the CLI exits by itself; no kill), persistent pairs
    included (they start again at their next send); schedules held inside a
    pair's CLI (`/loop` wake-ups, session-only crons) end with it, as on a
    manual restart. While a closed CLI is still finishing, sends to that pair
    wait for it, then fail NOT DELIVERED with "retry". It writes one stderr line
    (`code updated on disk (…); idle, exiting so the next call starts the new
    code`), runs the normal exit handlers without the own-task sweep, and
    exits 0: no restart receipts, no loss, orphan or crash marks.
  - `pair_runtimes` and `pair_settings_get` show `update pending (…)` and
    why. New setting `pair_settings_set(auto_update=False)` (default on);
    `CLAUDE_SQUARED_AUTO_UPDATE=off|on` overrides it. An unreadable
    `defaults.json` skips the round.

### Known issues

- A call that reaches the server after it committed to exit is refused with
  an error asking to call again (nothing ran). One written in the last instant
  before the process ends gets no reply: the call ends with `Connection
  closed` when the server exits, and calling again starts the new server
  (measured on CLI 2.1.339). The commit is fenced by the same gate every stdin
  read and MCP message passes, so that window is the exit handlers plus 0.5 s.
- The first version with self-update needs one manual restart of each
  session: an older server never exits by itself.
- A pre-0.27 server's `pair_settings_set` rewrites `defaults.json` without
  `auto_update`, which turns it back on.
- Maintainers: with an editable install, switching branches, stashing,
  rebasing or bisecting in the installed checkout now deploys to every idle
  server within a few minutes.

### Changed

- **fastmcp pinned below 4.** fastmcp 4.x (on mcp 2.x) is untested here and moves internals the
  server relies on; on it, self-update stays off. Install keeps fastmcp 3.x until 4 is supported.

## [0.26.0] — 2026-12-11

### Added

- **Self-woken turns link back to their send** (Claude). When background work
  a send launched wakes the pair, the self-woken task's record
  (`async/<task>.json`) now has `continues_task` (the original send, also
  through a chain of self-woken turns) and `woken_by` (the CLI background task
  ids whose completion woke it). The runtime learns these from the stream and,
  when the turn closes, from the CLI's task-notification rows in the session
  file. `continues_task` is set only when every waking id traces back to one
  send. A turn woken by anything else has neither field. Each turn's record
  lists the background task ids it launched (`result.background_launch_ids`).
  `pair_poll` on a self-woken task shows `continues send <id> (woken by …)`.
- **`pair_queue`: edit or cancel queued sends.** `pair_queue(name)` lists a
  pair's sends that are queued but not yet delivered. With `task_id` and
  `message` it replaces one's text; with `cancel=True` it drops it (task
  `stopped`, "cancelled while queued"). The owning server, even another MCP
  process, re-reads the text at delivery under the lock the edit takes, so an
  edit is delivered whole or refused. The task record keeps the original and
  current text in full, plus each edit's time, preview and length (so task
  files stay small). `main.log` gets `[queue-edit …]` /
  `[queue-cancel …]` lines, and `[send]` shows the delivered text. Started
  sends, steers, compactions and self-woken turns are refused.
- **Dates in `main.log`.** Lines keep their `[HH:MM:SS]` stamp, so no parser
  changes. A `=== DATE YYYY-MM-DD ===` line is written at each process start
  (a Claude runtime start, and every Codex exec). The same line goes before the
  first line written on a new local day, whichever process writes it. The
  `RUNTIME START`, `BACKGROUND LOST` and self-woken end lines carry the date
  too. The Pairs pane hides DATE lines; `pair_log` and `pair_poll`'s turn log
  show them.

### Changed

- **`pair_send_async` steers by default.** `steer` is now `bool | None`,
  default `None` (auto). If a send from this MCP server is running on a Claude
  pair, a plain `pair_send_async` joins that turn as a follow-up, exactly as
  `steer=True` did. Otherwise it queues as before, and when the pair is busy
  the reply says why (`Not steered: …`). A send that can't join is queued, not
  refused: one with per-call overrides, `hard_timeout_seconds` or an empty
  message. It also queues when the running send has a `hard_timeout_seconds`, so
  the follow-up doesn't run under that kill ceiling. And it queues when a send
  queued earlier for the pair hasn't run yet, so the follow-up doesn't overtake
  it. Two cases still fail. A `cwd`/`extra_dirs` send to a busy pair is refused,
  as before; on an idle pair it is queued. A follow-up whose write may have
  partly reached the pair raises "delivery uncertain", because queueing it
  could deliver it twice. The first turn after a runtime starts can't be
  joined; this includes `pair_create`'s briefing turn. "This MCP server"
  includes the session's sub-agents and Workflow agents, so their default
  sends join each other's running sends; pass `steer=False` for independent
  work. `steer=False` always queues the send for after the current turn.
  `steer=True` stays strict, with its refusals, and joins in the two cases
  above. The manager note now follows the outcome: a send that ends up queued
  gets it, including a `steer=True` fallback, and a steered one never does.
  Blocking `pair_send` is unchanged (it waits behind a running turn).
- **Pairs pane 0.4.0: Details is a conversation.** An expanded card now shows
  three sections. **Conversation** (open, newest first) lists what was said:
  sends and steers to the pair (the manager's or the pane's), the pair's own
  written messages, its `SendMessage` calls to other sessions, replies, and
  the turn events that matter (stopped, failed, crashed, orphaned, background
  lost). A thin divider marks each turn's start (`turn · 14:02 · send
  8288a030`, or `self-woken`), and items from older turns are dimmed, so an
  older reply is never read as the current one. The latest reply is the
  newest item, expanded, with the same interim / background continued / no
  reply wording as before. An **All | Messages** switch per pair hides the
  pair's mid-turn text. **Tool activity (N)** (collapsed) holds only the
  pair's own tool calls and system events: no sub-agent lines, which made up
  about three quarters of the old Activity list on a busy pair.
  **Sub-agents** opens by itself while one runs; picking one shows its calls
  in Tool activity. Incoming messages from other sessions aren't in the pair's
  log, so they stay in the Transcript only.
- **Pairs pane: edit or cancel a queued send.** Each queued send on a card
  gets **Edit** (the message box opens on its full text; saving replaces it
  through `pair_queue`) and **Cancel** (confirm within 3 s; the task ends
  `stopped`). The card shows edited, cancelled or "already delivered", and the
  manager gets a note. On a server without `pair_queue` the buttons are hidden
  or say it needs 0.26.
- **Pairs pane: Queue after this turn.** While a pair is busy, the message
  box has a dimmer second button that sends with `steer=False`, so the message
  waits for the running turn instead of joining it. **Send** still steers
  when it can.
- The pane reads dates from main.log's `=== DATE … ===` markers when a server
  writes them, and otherwise infers each line's day from the log's
  modification time. A self-woken turn's divider names the send it continues
  when the task record says so (`continues_task`).

### Fixed

- **A follow-up no longer replaces the task's first reply.** A follow-up
  written while the pair writes its final answer runs as a turn of its own
  after the original turn ends. The task's response becomes the follow-up's
  reply, and the original reply used to survive only in `pair_log`. The task
  now keeps it in `result.earlier_responses`, with its log range and the
  follow-up's preview. `pair_poll` shows it ahead of the final reply: "This
  task ran 2 turns: the follow-up "…" arrived after the pair had finished, so
  it ran as its own turn. Its first reply (main.log:a-b) was:". Summary mode
  shows both excerpts, and its report file holds both replies in full. The
  auto-watch notice and `wait.py` add a line saying there is an earlier reply.
  Steering since 0.22.0 had the same gap; steering by default made it the usual
  case.
- A follow-up that never reached the pair (the turn ended first, so it was
  queued) used to leave a `[steer]` line and a steer count, and then a `[send]`
  line for the same message. Both are now written only after the write.
- A self-woken turn's link no longer picks up a `<task-id>` quoted inside a
  background task's result text. The task-file fallback for unknown launches
  now scans once per turn. It reads only this pair's records (newest 400, among
  the newest 4000 files), and runs before the lock a queued send's start waits
  on.
- `pair_stop` on a per-call-override (one-shot) send now logs `[stopped] send
  <task> stopped by pair_stop…`, matching the task's status. It used to log
  `[error] send <task> failed` if the process then failed, and nothing if it
  finished. A one-shot process can't be interrupted, so when it ran to the end
  the line says the reply is kept on the task.
- A runtime that exits with 0xC000013A now says so in words ("console close,
  logoff or shutdown event") in its `CRASHED:` task error, `BACKGROUND LOST`
  line and self-woken failure. A self-woken failure also names the exit code
  now.
- A per-send-override (one-shot) Claude send that ran but failed logged only
  its `[send]` line. It is now followed by `[error] send <task> failed:
  <reason>`.
- A one-shot send's `[send]` line, written once its process has run, was
  stamped with the spawn time, so it could land after later lines. It is now
  stamped when written and names the spawn time:
  `[HH:MM:SS] [send <task>] (one-shot, started HH:MM:SS) <preview>`.

## [0.25.1] — 2026-12-11

### Fixed

- A Claude pair could lose its background work on its next send under CLI
  2.1.339. While a pair is idle with background work out, that CLI re-appends a
  block of session-detail rows (`last-prompt`, `mode`, `session-owner`,
  `atis-latch`, `api-request-route` and others) to the session file. The server
  counted `last-prompt` as another session's turn and respawned the runtime,
  which killed the work (three pairs, 2026-12-10). A row now counts as a turn
  only if it has a message type or a `uuid` / `parentUuid` / `message` field.
  `last-prompt` is bookkeeping, and a bare `leafUuid` no longer counts.

## [0.25.0] — 2026-12-06

### Added

- **Pairs can message their manager mid-turn** (Claude). Claude Code already
  gives each pair `SendMessage`. The server now tells the pair its manager's
  address. It adds a short `<claude-squared-note>` after a `pair_send_async`
  message (or `pair_create`'s initial message) when the pair hasn't been told
  yet. The note is repeated after the manager session or the pair's session
  changes, and after `pair_clear`, `pair_rewind` or any compaction. It is never
  added to steers, blocking `pair_send`, slash commands or Codex pairs. The
  address is the manager's session name only when that name is unique and plain,
  else its `uds:` address. `CLAUDE_CONFIG_DIR` is honoured. The note asks for
  at most one message per turn, and only for a plan-changing finding. It
  arrives as a `<cross-session-message>` starting `[pair <name>]`, and it wakes
  an idle manager session (verified live on a Desktop session).
  `main.log`, task records, rewind points and `pair_transcript` show the
  caller's text without the note. Off for all pairs:
  `pair_settings_set(manager_messages=False)`.
- **Pairs pane 0.3.2**: the transcript view labels a message injected by
  another session "message from another session (<name>)", shows a busy
  pair's copy once, and hides the trailing note.

### Fixed

- A send to an idle Claude pair that another session had just woken with
  `SendMessage` could respawn the runtime, which ended its background work.
  When the new rows include a wake row the CLI injected, the send now waits up
  to 2 s for its own runtime to announce the woken turn, then waits that turn
  out. Nothing announced, or any other write, respawns as before.
- A send that reached an idle Claude pair just as it woke on its own (a
  message from another session, or a finished background task) could return
  that turn's reply as its own. Its real reply then showed up as a self-woken
  turn. The send now checks the CLI's `user_message_uuids` and
  `command_lifecycle` for its own message, so the woken turn is recorded as
  unattributed and the send waits for its reply. Where the CLI reports neither,
  sends behave as before.

## [0.24.0] — 2026-12-05

### Added

- **Pairs pane controls** (pane 0.3.1). Each card has a **Message** box that
  sends to the pair with `pair_send_async(steer=True)`, prefixed
  `[From the user via the Pairs pane, not your manager]`. It joins a running
  send from this session as a steer, or else queues as a normal send. The pane
  shows which in one short line: the task id and, when queued, why in a few
  words ("pair idle", "self-woken turn", "busy with a send it cannot join", "Codex",
  "first turn" …). Busy cards also have an **Interrupt**
  (`pair_stop` with no options) that needs a second click within 3 s. The
  confirm says when the stop may become a hard one: on a Claude pair, an
  interrupt not acknowledged within 3 s, or a follow-up not yet taken in; on
  a Codex pair any stop ends the running exec. It refuses if the running turn
  changed since the first click, and re-asks if the turn was steered
  meanwhile. After each action the pane adds a note to the manager session's
  next request (`session.append`). The note gives the task id and whether the
  send was steered or queued (with the server's full reason), and it never
  starts a turn. A pane send fires the session's auto-watch hook like the
  manager's own sends, so a queued send's reply is reported if this session
  has the hook. The pane never
  clears, forgets, rewinds, force-stops, drains a queue or overrides anything.
- The server writes one `[HH:MM:SS] [send <task id>] <preview>` line to the
  pair's main.log for each delivered send (warm runtime, one-shot override and
  Codex), so the pane's activity list shows what was sent. A send that fails
  before delivery writes none. For warm-runtime and Codex sends the line falls
  inside that turn's `pair_poll(with_turn_log=True)` log. A one-shot override
  turn has no log range of its own; its line is written when the process
  ends, stamped with its start time.

### Fixed

- Pairs pane transcripts show the newest messages first, newest at the top
  like the activity list, instead of the file's first page (often the creation
  probe, with the newest message dozens of pages in). **Older** continues
  further back, and **Newer** / **Latest** return toward the newest. Pages
  break on record boundaries, and tool-only
  stretches are skipped instead of showing empty pages. Records larger than a
  page show a preview instead of "could not be displayed". Notifications and
  reminders injected as user rows are labelled as such. The view at
  **Latest** keeps refreshing.
- The pane's "working on" line is accurate. It used to show the oldest running
  task's first sentence, which could be a queued send, the original brief of a
  steered turn, or self-woken boilerplate. It now follows the pair's open turn:
  - a send shows its message, a few lines, expandable;
  - a self-woken turn shows the background work that woke it and the last
    real send;
  - the latest steer shows as "steered ×N";
  - queued sends are listed separately.

  It shows on collapsed cards too, and a card drops detail from a previous
  turn.
- A pair whose only work is queued sends shows as **queued**, not busy.
- A card's status text ("idle · finished 10:59 (just now)") no longer
  truncates the pair's name. The status shrinks and wraps first, and a name is
  cut only below about 16 columns.
- Steers show in the activity list, as do sends and self-woken turn starts.
  They were unparsed or dropped.
- A steer's main.log line is one physical line now, capped at 2,000
  characters. Multi-line steers spread over several lines, and a steer
  ending in `=== TURN … ===` could be read as the end of the turn when
  `pair_poll` sliced turn logs. The pane also keeps the end of a log line
  longer than its 8 KiB tail, which used to leave the activity list blank.
- A busy pair's last reply is labelled as an interim reply or as the latest
  reply while a newer turn runs, not as the "previous task".
- The pane plugin's version is now 0.3.1. 0.2.0 had been reused for two
  different builds, so an install could keep the older cached copy.

## [0.23.5] — 2026-12-03

### Fixed

- A send to a pair whose sub-agents had background commands running could
  still restart its runtime and kill its background agents (0.23.4 missed a
  row type). Claude CLI 2.1.332 passes a sub-agent's background-command
  notification through the pair's own queue, writing `queue-operation` rows
  to the session file between turns; the stale check took them for another
  process's turn. Only conversation rows count as a turn now.
- When a background command started by one of a pair's sub-agents finished,
  claude-squared expected the pair to wake, but the notification goes to the
  sub-agent: sends waited up to two minutes for a wake that never came, and
  `wait.py` showed one pending. Those commands still count as the pair's
  pending work (a restart would kill them) but no longer wake it. A
  background agent that reports "has not reported yet" while it waits on its
  own commands now stays pending until it really finishes.

- Interrupting a pair tool call while it was still running (Esc during
  `pair_clear`, `pair_update`, a blocking send …) crashed the MCP server at
  the next call. Most pair tools run in a worker thread that a cancel can't
  stop; when the tool finished, the mcp SDK tried to answer the cancelled
  request and failed an assertion, which took the server down. A cancelled
  request now gets no answer, however late its tool finishes. Busy pairs
  survived the crash (their runtimes carry on after the server exits), but
  the session lost its pair tools until the reconnect.
- Writing the pair registry could fail on Windows with "[WinError 5] Access
  is denied" while another process had `registry.json` open (a watcher,
  another MCP server, a virus scan), failing the tool that wrote it
  (`pair_update`, `pair_send_async`, `pair_clear`, `pair_billing`). The
  write now retries for about 2.5 s.

## [0.23.4] — 2026-11-28

### Fixed

- A send to a pair that was idle with background sub-agents running could
  restart the pair's runtime and kill those sub-agents again ("BACKGROUND
  LOST … the pair's session file was changed outside this runtime"). Claude
  CLI 2.1.332 writes new row types to the session file whenever a
  background sub-agent gets an API response (`data-flow-records`, also
  `derived-from` and `data-flow-incomplete`), and the stale check only knew
  the 0.23.1 list. It now tells another process's turn by structure: turn
  rows carry the history chain (`uuid` / `parentUuid` / `leafUuid`) or a
  `message`, and bookkeeping rows carry neither. As a second line, while
  the pair has background work out, an appended row the check doesn't know
  no longer restarts the runtime unless a turn was written (a conversation
  row from another process, an override send or a manual resume).
- After a restart that killed several background agents, the send's reply
  could come back empty and the real reply show up as a self-woken turn.
  The CLI answers each "didn't finish before the previous session ended"
  notice with its own empty result, and only the first was recognised. Each
  notice now absorbs its own.

## [0.23.3] — 2026-11-22

### Fixed

- API-billed pairs reported several times what the API actually charged
  (about 4x in real use). The Claude CLI's `total_cost_usd` is a running
  total for the whole session: every process writes it to the session file
  when it ends, and the next `--resume` continues from it (verified on CLI
  2.1.326). claude-squared counted from zero in each new process, so the
  first turn after every runtime restart (idle eviction, a config change,
  a stale-session respawn) re-booked the session's entire earlier cost, and
  every `pair_compact`, `pair_context`, `pair_invoke` and override send
  booked the whole running total. Each spawn now starts from the session's
  last recorded total and books only its own step. Totals booked before
  this release are not recomputed.
- `pair_info` called the pair's API spend a part of the session cost
  ("$9.90 … $70.73 of it billed to the API key"). The API figure covers the
  pair's whole life (it survives `pair_clear`); the line now says so.

### Changed

- `scripts/run_offline_tests.py` takes `--list` and `--only NAME[,glob]`, and
  gives every suite an empty stdin.

## [0.23.2] — 2026-11-17

### Fixed

- A Claude turn recovered after a host shutdown could be reported ORPHANED
  even though its reply was in the session file. The CLI had picked up a
  queued background-completion notice (`<task-notification>`) just before
  it exited; recovery treated that as a new user message and discarded the
  reply before it. User rows the CLI writes itself (background completions,
  peer messages and sub-agent hand-backs) no longer hide the send's final
  reply, also when the CLI went on to run the self-woken turn they started;
  a real user message after it still does.
- A Claude pair's `allowed_tools` reached only the warm runtime: an override
  send, `pair_invoke`, `pair_fork`, `pair_compact` or `pair_context` ran
  with no allow rules (unless a connector was selected). Every spawn path
  now passes them.
- `pair_update(allowed_tools=…)` told you to run `pair_clear` for the new
  rules to apply. They apply at the next send: the CLI uses the allow rules
  of each spawn on resume (widening and narrowing, re-verified on CLI
  2.1.322), and the update already restarts the runtime. The note, the
  `pair_create` / `pair_update` descriptions and the README's mid-flight
  config table no longer list `allowed_tools` as pinned at create.
  `system_prompt_append` still is.
- `pair_status` called a cold runtime with recent log activity "likely a
  recent crash or eviction". It now names the usual causes (clear, compact,
  update, idle eviction, a server restart, a runtime in another MCP
  process); a crash in the same server is still reported as one.

### Changed

- A sub-agent's own background-task lines in `main.log`
  (`[system:task_started]`, `[system:task_notification]`) carry its
  `[sub-agent #N]` label like its other events. The Pairs pane reads the
  labelled lines, including those of a sub-agent's nested launches.
- Repository cleanup: removed six pre-v0.10 smoke scripts that no test run
  used (they made live calls against the real pair registry),
  `scripts/tail_pair.ps1` (it tailed a log path unused since v0.5) and three
  2026-09-08 prototype files under `experiments/` (in git history at
  `f30b1cb`). CONTRIBUTING lists every live harness and describes the
  vendored `extension/server/lib/` correctly.
- The README, and the long send reply shown when the auto-watch hook is
  armed, now say that the hook doesn't keep the manager's Desktop session
  alive. An idle session can be paused under memory pressure or restarted
  for an update, and its pairs' work stops with it. A background Bash task
  (e.g. `wait.py`) prevents that.

## [0.23.1] — 2026-11-11

### Fixed

- A send to an idle Claude pair whose background sub-agents were still
  running could restart the pair's runtime and kill those sub-agents
  ("BACKGROUND LOST … another process wrote the pair's session"). On CLI
  2.1.322 the pair's own CLI appends `tools-used` bookkeeping rows to the
  session file while its sub-agents work; the stale-session check read that
  as another process's write. An append made only of bookkeeping rows now
  keeps the runtime, and only the bytes actually inspected are absorbed. Any
  conversation row, rewind checkpoint (`last-prompt`), unknown row type or
  partial row still counts as a foreign write. A steer that fell back to a
  normal send hit this path too.
- Right after `pair_clear`, send acknowledgements, `pair_status`, `wait.py`
  and auto-watch notices still showed the cleared session's context ("ctx
  58% — consider pair_clear…"). Context figures, compactions included, now
  record the session they measured; the activity view skips a figure from a
  session the registry no longer names, and `pair_status` says the next
  reply will report it. Figures written by older servers carry no session
  and are shown as before.

### Changed

- `main.log` labels sub-agent events `[sub-agent #N]`. A background agent's
  tool calls between turns previously looked like the pair itself working.
  The Pairs pane parses the label (tool details and nested launches).
- A steer that cannot join a running turn now says why in plain terms
  (`Not steered: …`), and that the message was queued as a normal send with
  a new task ID. The respawn reason for a genuinely changed session file is
  reworded too.

## [0.23.0] — 2026-11-10

### Added

- Claude warm runtimes survive graceful MCP host shutdown while a turn or
  post-reply background work remains. Per-turn
  handoff receipts preserve process identity and task ownership; shutdown
  closes stdin without tree-killing and bounds its receipt refresh to 100 ms.
  Successor sends wait, while destructive/one-shot respawns refuse until the
  recorded runtime exits. Recovery collects final assistant text from the
  session JSONL, or retains an honest orphan failure if none was recorded.
  Background work is not preserved. Codex's adapter/recovery path is unchanged.
- Self-woken handoff registration does not block soft-stop acknowledgments on
  the control lock. Completed placeholder receipts keep protecting the session
  while background work or a wake-up is pending.
- Short context advisory on async acks and completion notices above 40% of the
  window. `pair_settings_set(context_advisory_at=0.40)` configures the fraction;
  `0` disables it. Existing per-pair `context_alert_at` is unchanged.
- `pair_list(cwd=..., prefix=...)` filters; purposes limited to 80 characters
  unless verbose. Adopted pairs with no cwd are excluded from cwd-filtered
  lists. `pair_send_async(cwd=..., extra_dirs=...)` applies update
  semantics for either or both path arguments and queues atomically, refusing
  busy pairs and pending background work.
- `pair_poll(summary=True)` returns a marked `<summary>` block or the first
  20 lines, and saves the full UTF-8 reply under `pairs/reports/<pair>/<task>.md`.

### Changed

- Compact completion/recovery notices with outcome, wait exit code, task ID,
  context percentage, first reply line and full-reply pointer. Completion
  watches use `wait.py --ignore-alert` and follow through context alerts;
  standalone wait.py retains exit 8 by default.
- Two-line async acknowledgments and one-line self-woken, background and
  permission-handoff footers. Verbose send/poll includes detailed blocks.
  Permission handoffs retain the USER's explicit authorization requirement.
- Updates report changed fields only; premium model warnings are deduplicated
  per server process and pair/model.
- Resolved model IDs appear in acknowledgments and reply footers. Claude acks
  label last-observed IDs or resolution pending; served IDs come from stream
  events or JSONL. Floating aliases behind a locally known newer ID are noted.

## [0.22.0] — 2026-10-30

### Added

- Pairs pane redesign (plugin 0.2.0): a card per pair grouped Working / Needs
  attention / Recently finished, a context ring, Markdown replies, and activity
  listed newest first, one line per entry (successful tool results folded away,
  failures in red). Click an entry to open the call in full: input and output
  read on demand, from Codex's saved items or the Claude transcript (sub-agent
  transcripts included). A Claude pair's sub-agents are listed (running first);
  picking one swaps the activity to that sub-agent's calls, live while it runs.
  A busy pair's last reply is labelled "previous task done · next task running".

- Unified Codex Desktop completion callbacks and Claude auto-watch in the `pair`
  MCP. With `CLAUDE_PAIR_CODEX_COMPLETION` unset, callbacks arm only for verified
  local Codex Desktop managers already using full access and approval policy
  `never`; other callers keep their hook/wait.py guidance. `off` disables
  callbacks and `desktop` remains explicit opt-in. Successful steers reuse
  existing tasks without arming a second notification. To retire the separate
  `codex_squared` registration, optionally put the env setting on Codex's `pair`
  entry, remove `codex_squared`, and start fresh Codex chats. See the
  [completion adapter notes](docs/codex-completion-adapter-2026-10.md).

- `pair_send_async(..., steer=True)` can deliver follow-ups during a Claude
  warm-runtime send in the same MCP process. It retains the current task ID
  and activity window; UUID correlation keeps a late follow-up's result from
  being attributed to a queued send. Activity includes `steer_count` and
  `last_steer`; logs record each message. Idle pairs send normally. Codex,
  foreign-owned/one-shot/self-woken turns and CLIs without correlation support
  explicitly fall back to normal FIFO. Overrides and timeouts with steering
  are refused. The manager confirmed mid-turn delivery on CLI 2.1.296; an opt-in
  Haiku probe is provided in `scripts/probe_claude_steer.py`. Its `--interrupt`
  mode showed an interrupt leaves a pending steer to run as its own turn, so a stop that must discard unconsumed steering input reports
  the hard stop and background losses; a turn ending before delivery gives an
  explicit resend hint.

### Fixed

- Cancelling a pair tool call (Esc during `pair_status`, `pair_poll`, …) no
  longer disconnects the MCP. The mcp SDK answered `notifications/cancelled`
  with an error response; Claude Code treats a response for a request it already
  dropped as a protocol error and closes the stdio connection, leaving the
  session without pair tools until restart. Cancelled requests now get no
  response, as the MCP specification says.

- The pane opened at session start before a surface attached stayed empty until
  reopened; it now starts reading when first drawn.

- `~/.claude/pairs/auto_watch.py` is shared by every claude-squared server, and
  an older install's server rewrote it at startup (silently dropping watch
  records and restart recovery). Send-type calls now reinstall the current
  script before the hook runs.

## [0.21.0] — 2026-10-29

A Pairs pane for the Claude desktop app, and auto-watch waits that survive a restart.

### Added

- Best-effort server housekeeping prunes unreferenced terminal async task JSON
  older than 14 days, on startup and at most daily across servers. Running,
  queued, unresolved detached tasks and activity references are protected;
  cleanup logs counts and leaves transcripts/logs intact. See
  [retention notes](docs/task-retention.md).

- Optional Claude Code **Pairs** pane (`mods/pairs-pane`), opened by `/pairs`
  or at session start. Shows this session's auto-watch waits by default, with
  a Waiting on / All switch, working pairs first, recent completions newest
  first, and a collapsed compact Idle group. Rows show versioned model labels
  (floating aliases use available last-reported resolution),
  work/completion times, watch badges and expanded meaningful activity. Context
  uses graphical Desktop bars (text on terminal), used/window, a plain unknown
  state, idle Claude last-report fallback, and the shared context-alert threshold
  (including per-pair overrides). A read-only Python helper reuses `wait.py`'s activity and
  PID checks; no model calls. Reads run only while the pane is placed and visible;
  log detail is loaded only for expanded rows, after session filtering.
- Auto-watch publishes a small record while it owns a watch, including the
  manager session/cwd, start time and hook PID. Completion is recorded before cleanup;
  stale PIDs are hidden by the pane. Display-record failures do not prevent
  completion notifications.
- Opt-in SessionStart recovery for interrupted watches belonging to the
  resumed session. Finished or forgotten pairs report promptly; busy pairs
  are watched concurrently until the first outcome. Reading it with `pair_poll`
  re-arms remaining recovery records. Existing live watchers are deduplicated
  across startup/resume/clear/compact/fork. Includes an opt-in stream-json
  SessionStart wake probe. The main session verified on 2026-10-26 with Desktop's
  CLI 2.1.308 that resume preserves the session ID and SessionStart asyncRewake
  wakes an idle stream-json manager.

### Changed

- Explicit `is_error` results with exit code zero now fail one-shot Claude
  operations with the CLI's message, including usage-limit/transient failures.
  This prevents create/clear/fork from reporting a session as ready after a failed
  turn. Warm sends retain labelled `safety_signal` results.
- The offline runner includes local pane plugin validation/tests when `claude`
  is on PATH, and skips them cleanly otherwise; no model calls.
- Pairs pane controls redraw cached content immediately, with serial background
  refreshes every five seconds. Expanded rows show the latest/previous reply,
  current message and wrapped log lines, with local More controls and an explicit
  paged transcript viewer. Context uses a Desktop-style percent/count header,
  thin bar and filling-circle name indicator. Colours follow
  the pair's alert level: blue, yellow from 80%, red at/above the threshold.
- Skipping old task history no longer labels finished pairs unknown. Read-limit
  notices appear as a dim footnote only for affected working/recent rows.

### Fixed

- Runtime crash/stdin-closed headlines survive ordinary stderr; diagnostics are
  capped at 1,500 characters. Only recognized auth/billing/model diagnoses can
  replace the headline. Warm plan 401/authentication errors receive login guidance.
- Auto-watch detects native Claude ancestor death/PID reuse, exits quietly and
  preserves recovery records. Recovery retries registry reads, always collects
  worker exceptions, names waits left unarmed after the first outcome, and skips
  records older than seven days without parsing them. Publication retries transient
  Windows permission failures. The manager verified the immediate/no-user-message
  resume probe with Desktop CLI 2.1.308: wake after 5.39 seconds.
- Recovery stays silent without this session's recoverable records or a pair
  registry. Host identity checks use wait.py's one-sided start-time tolerance,
  avoiding false host-death detection on small/negative wall-clock shifts.
- Pane detail reads prioritize working/recent pairs, so late-alphabet pairs no
  longer lose their reads to idle history. All known registry pairs remain visible
  as compact rows when budgets run out, with an explicit notice. Compact rows keep
  an established idle status; unknown means discovery could not decide. Forgotten
  activity directories appear only with evidence of busy or recently finished work.
- Pane async discovery uses a 150 ms time budget (plus a higher POSIX count cap)
  instead of stopping after 2,048 history entries. Activity turn records supply
  primary busy evidence; old task payloads are skipped without opening them.
- Codex transcript lookup uses immutable SQLite reads to avoid creating WAL/SHM
  files. Claude login guidance requires failed CLI-envelope evidence; MCP auth
  diagnostics and successful replies quoting key errors are not login failures.
- Claude CLI launch failures now lead with the JSON result's message. Expired
  OAuth and other plan-login failures direct the user to `claude auth login`;
  API-billing key/credit guidance is preserved. Covers create, clear, hard stop,
  fork, send, print/stream-json and compaction. See
  [failure-handling notes](docs/claude-cli-errors.md).
- Pane headers and reply times agree across DST changes. Interrupted turns have
  attention status and No reply labels. Physical log-tail ordering is regression
  tested across days; an unavailable requested detail refresh clears cached lines.
- Pane refreshes no longer parse unbounded historical task payloads. Recent
  and known-running metadata has byte/count limits and a compact summary cache;
  omitted data is explicitly partial/unknown.
- A completed watch whose record cannot be unlinked on Windows no longer
  looks interrupted and wakes again on a later poll/restart. A separate terminal
  receipt identifies that watch generation and is honored by recovery and the pane.

## [0.20.0] — 2026-10-26

An optional hook that wakes the manager when a pair's work finishes (no manual
`wait.py`), and Codex `auto` pairs can escalate again.

### Added

- Opt-in Claude Code auto-watch hook: a pair send/create/compact/handoff that returns
  an async handle, or a send reporting background work, can wake its
  manager when `wait.py` exits without a manual Bash watcher. One watcher per
  session and pair follows queued sends and background continuations; every
  outcome, including errors, context alerts and timeouts, wakes the manager.
  The server installs the stdlib script beside `wait.py` and recognizes the
  documented user-settings snippet for its "auto-watch hook armed" hint.
  Pair processes suppress the hook. Settings remain opt-in and untouched.

### Fixed

- **Codex `auto` pairs could not escalate since 0.19.0**, including an approved
  `git commit`: permission-profile deny-read entries caused Codex's Windows
  helper to fail with `setup refresh had errors` before the command launched.
  Profiles using `--approve-for-me` now omit those entries. Workspace and
  read-only profiles still apply the permanent deny ACLs, which continue to
  protect sandboxed reads by auto pairs. Create/update/info explain that auto
  relies on existing entries; new or atomically replaced files need a
  workspace/read-only turn to install or refresh the protection.
- The auto-watch hook passes its resolved Claude home to `wait.py`, so a
  custom home configured only in the MCP server cannot make it watch a
  same-named default-home pair. Printed timeout/alert re-arm commands preserve
  that home too. A pair forgotten between send and hook startup
  wakes the manager with an explanation instead of silently dropping the handle.
- A completed handoff's embedded model reply cannot arm auto-watch by quoting
  an async handle; genuine handles outside the reply still arm it.
- `pair_create(initial_message=..., verbose=True)` now preserves the queued
  task handle in its transparency messages instead of dropping it.

## [0.19.1] — 2026-10-25

Codex threads the Codex app compressed after a week idle (`.jsonl.zst`) work
again, with no new dependency.

### Fixed

- **Codex pairs idle for about a week failed with `SessionMissing`.** The
  Codex app compresses idle rollouts to `rollout-….jsonl.zst` while its
  state database still names the `.jsonl`, and claude-squared looked only for
  the `.jsonl`. A compressed thread now resolves, so `pair_adopt` accepts it,
  and `pair_send`, `pair_compact` and `pair_fork` work as before: Codex
  restores the plain rollout first (measured on codex-cli 0.164.0-alpha.11.1:
  byte-identical, the `.zst` removed). The post-turn sandbox check, the context sampler and the
  compaction sizes read the restored file. No new dependency: claude-squared
  does not decompress rollouts itself.
- `pair_rewind_points` and `pair_rewind` on a compressed thread have Codex
  restore it first (app-server `thread/resume`, no model call; Codex appends
  one `thread_settings_applied` record) and say so in the result.
- `pair_transcript`, `pair_context`, `pair_info`, `pair_status` and the CLI
  `transcript` / `info` / `context` say "the Codex app compressed this idle
  thread; the next pair_send or pair_compact restores it" instead of reporting
  nothing or a missing transcript. `pair_forget` / `pair_clear` archive a
  compressed rollout as-is (`….jsonl.zst`) and say so.
- The `SessionMissing` hint for Codex pairs named `~/.claude/projects`; it
  names the Codex sessions folder and thread id.

## [0.19.0] — 2026-10-25

Codex sandbox ergonomics, Windows first: a private TEMP per pair, a real
read-only sandbox, credential files out of the sandbox's reach, network on
request, and instructions that survive compaction. Measured on codex-cli
0.164.0-alpha.11.1.

**Restart every open session after installing.** The new registry data is
additive (`codex_instructions` on Codex pairs, `network` / `sandbox_note`
inside `backend_options`) and older processes keep it, but a 0.18 process
sending to a Codex pair created by 0.19 doesn't re-send its instructions, so
a compaction during that turn drops them until the next 0.19 compaction.

### Added

- **Per-pair scratch folder as TEMP (Codex, Windows).** `TEMP`/`TMP`/`TMPDIR`
  point at `~/.claude/pairs/scratch/<pair>`, writable at every sandboxed level;
  the shared user Temp is no longer writable from a pair (it used to be a
  writable root at `workspace`/`auto`, and nothing was writable at
  `read-only`). Kept across `pair_clear`/`pair_rewind`, removed by
  `pair_forget` (a leftover is reported).
- **Codex pairs run on a permission profile (Windows)** — `:read-only` or
  `:workspace` plus the scratch folder — when the binary supports profiles,
  checked once per binary with `codex exec --strict-config` and no model call.
  After every turn the profile Codex recorded is checked; one that is less
  confined than asked (an unexpected writable root, network on) marks the
  binary in `~/.claude/pairs/codex_profile_unsupported.json` and every later
  turn of every Codex pair runs the plain flags (read-only: `-s read-only`, no
  scratch folder). Delete that file to clear a false mark; a Codex update
  starts fresh anyway.
- **Credential read-denial (Codex, Windows).** On a profile-capable build every
  sandboxed level denies sandboxed commands reads of
  `~/.claude/.credentials.json`, `~/.claude/pairs/api_key`,
  `~/.codex/auth.json` and `~/.claude.json`, which the sandbox user could read
  before (a partial list: other secrets the sandbox group can read stay
  readable). **This changes ACLs on those files, existing pairs included,
  without asking:** Codex enforces the denial with a permanent
  `CodexSandboxUsers:(DENY)(R)` entry on each file, which stays after the pair
  is gone and applies to every Codex sandbox on the machine — so a `claude` or
  `codex` CLI started inside a Codex sandbox can no longer log in. You and the
  unsandboxed codex process are unaffected. Undo per file:
  `icacls <file> /remove:d CodexSandboxUsers`. A program that replaces the file
  atomically drops the entry until the next pair turn re-applies it. Verified
  with `[windows] sandbox = "elevated"` only; another sandbox mode may run
  commands as you, where the group deny doesn't apply (the create result says so).
  `CLAUDE_PAIR_CODEX_DENY_READ` replaces the list (empty: none).
- **`backend_options={"network": true}`** for Codex pairs: network inside the
  `workspace`/`auto` sandbox, with git's HTTPS fixed for the sandbox
  (`http.sslBackend=openssl` via `GIT_CONFIG_*`, skipped with a note when you
  already use those). Refused at `read-only` and on Claude pairs.
- **A sandbox note** in the instructions of every sandboxed Codex pair created
  on Windows: scratch TEMP, stopping processes, headless Chrome, refused
  `-Force`/escalations, network, credentials. `backend_options={"sandbox_note": false}`
  leaves it out.
- **Create-time Python check (Windows):** `pair_create` runs `python` on PATH
  inside the sandbox (`codex sandbox`, no model) and names the `icacls` fix
  when the sandbox user can't run it.
- **`pair_update(system_prompt_append=…)`** (`""` clears it).

### Changed

- **Codex instructions are developer instructions.** `profile_name` /
  `system_prompt_append` (and the sandbox note) go in as
  `developer_instructions`, re-sent on every turn and to `pair_compact`: Codex
  rebuilds a thread's instructions at each compaction from the current
  settings and silently dropped them otherwise. Older, adopted and handed-off
  threads keep the first-message form until `pair_clear`; instructions over
  ~28K command-line characters fall back to it, with a note.
- `backend_options.config` refuses, on Windows, the keys the new features
  manage (`default_permissions`, `permissions.*`, `sandbox_workspace_write.*`,
  `TEMP`/`TMP`/`TMPDIR`, whole-table `shell_environment_policy`) and the ones that
  would reshape the sandbox around `permission_mode` (`sandbox_mode`,
  `approval_policy`, `approvals_reviewer`, `sandbox_permissions`, `profile(s)`);
  `developer_instructions` on every platform. `backend_options.args` takes only
  `--enable`, `--disable`, `--color` and `--output-schema` (an allowlist: on 0.164
  `--yolo` and `--not-so-yolo` are hidden aliases of the bypass and approve-for-me
  flags; older CLIs have `--full-auto`); features that touch the sandbox,
  approvals or command execution can't be switched through `--enable`/`--disable`
  or `features.*`; and `backend_options.approval='approve-for-me'` is refused at a
  read-only level. A read-only spawn never passes `--approve-for-me`, a stored
  bypass flag or such a feature switch, in any mode.
  Only a NEW value is checked: a stored one keeps working, and in profile mode
  whatever would override the profile is left out of the spawn with a note.
- A permission profile ignores `sandbox_workspace_write.network_access` /
  `writable_roots` (from config.toml or a stored value); profile mode carries
  them over itself.
- `extra_dirs` are no longer passed at read-only (they were never writable
  there).
- A Codex binary that is a script (`codex.cmd`) never gets the instructions on
  its command line (cmd.exe would re-parse them); they go in the first message.
- **Claude:** changing `system_prompt_append` / `profile_name` no longer
  restarts a warm runtime (or refuses while background work runs): the CLI keeps
  a session's first appended system prompt, so the change applies at
  `pair_clear` either way.

### Fixed

- Commands Codex refuses before running them at `workspace`
  (`Remove-Item -Force` "blocked by policy", escalation requests at approval
  policy never) were silent; they are reported as denials that say the
  command never ran, with the remedies.
- The Codex `pair_invoke` error pointed at `~/.codex/skills`, which pairs
  don't load; it names the workspace skill folders.

## [0.18.1] — 2026-10-15

Codex compaction reports the real context size; Windows CLI launches use hidden consoles.

### Fixed

- Windows CLI launchers request hidden consoles for tool-capable roots, so
  ordinary console children can inherit them. Version/help queries, the
  tool-free triage classifier and PID-scoped `taskkill` run without a console.
  This closes missing hide options in Codex version/app-server launches,
  Claude launches and cancellation helpers. Pipes, file-backed Codex turns and
  the detached PID creation-time guard are preserved. Children that explicitly
  create or show other windows can still display them; the source of previously
  reported flashes remains unproven.
- Codex `pair_compact` no longer reports the thread's cumulative token usage
  as the compacted size (seen: `318,367 → 56,802,796`, which `pair_status`
  then showed as 11958% and `wait.py` exited 8 on). The post-compaction size
  is Codex's own estimate from its post-compaction `token_count`
  (`last_token_usage.total_tokens`), falling back to the summary-size
  estimate; live context, `pair_context` and the send footer read the same
  figure until the next model call. A recorded context larger than its window
  now reads as unknown, so `pair_status` and `wait.py` never alert on one.

## [0.18.0] — 2026-10-11

API-key billing for Claude pairs, honest per-turn cost, and a shutdown fix.

**Restart every open Claude and Codex session after installing — before the
first `pair_billing`.** The new registry fields are additive and written only
when used (`billing` only when `"api"`), so a 0.17 process that spawns an
API-billed pair runs it on the plan — the safe direction — but a 0.17 process
that forks one copies `billing: api` into the fork.

### Added

- **API-key billing per Claude pair: `pair_billing(name, billing, force?)`.**
  Max and Team plans now include monthly API credits for one linked Console
  org, covering `claude -p` runs made with that org's API key. `"api"` runs
  the pair on the key in `~/.claude/pairs/api_key` (any Console API key —
  personal `sk-ant-usr…`, service-account or legacy workspace `sk-ant-api…`;
  OAuth tokens and Admin keys are refused; read at every spawn; never
  stored in the registry, a command line, a log or a tool result; `pair_info`
  shows its last four characters; a rotated key respawns the pair at its
  next send once no background work is pending); `"plan"`
  moves it back. The tool's description tells agents to switch to the API
  only when the user has asked for it in their own message. It refuses while
  the key file is missing, warns that claude.ai connectors in `mcp_whitelist`
  don't load on a key, and, like other spawn-pinned changes, refuses while
  background work is pending unless `force=True`. `pair_update(billing="plan")`
  is accepted; `pair_update(billing="api")` refuses and points at
  `pair_billing`. `pair_create` and `pair_settings_set` have no billing
  parameter: pairs start on the plan, and so do forks (their fork-init turn
  too) and adopted pairs; `pair_clear` / `pair_rewind` / `pair_stop(hard)`
  keep the pair's billing; `pair_handoff` lists it as omitted.
- **One environment builder for every Claude spawn** (warm runtime, one-shot
  `--print`, stream-json, triage, `claude mcp list`). On API billing it sets
  the key and drops `CLAUDE_CODE_ENTRYPOINT` — a pair started from a desktop
  session inherits `claude-desktop`, and with it the CLI ignores the key
  (measured on 2.1.296) — and `ANTHROPIC_AUTH_TOKEN` (it outranks the key);
  the official `ANTHROPIC_BASE_URL` is dropped, any other one refuses, and so
  does a Bedrock / Vertex / Foundry switch. It sets
  `CLAUDE_CODE_PROMPT_CACHE_TTL=1h` (an API key otherwise gets 5 min). A
  missing or malformed key file refuses the send; it never falls back to the
  plan. **An API pair's own processes (its Bash, hooks, MCP servers) can see
  the key in their environment:** `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB` would
  hide it, but on CLI 2.1.296 it forces the permission mode to `default`
  (measured: a Write denied on an acceptEdits pair), and Bash could read the
  key file anyway. Bound the spend in the Console — the key's expiry, no
  payment method on the org, a workspace spend limit.
- **A Read deny rule for the key file on every Claude spawn**
  (`--disallowed-tools "Read(//c/Users/…/pairs/api_key)"`, plan pairs too). A
  scoped rule leaves the tool list, and the prompt cache, unchanged. Shell
  commands (`cat`) are not covered.
- **API cost in the reply footer** of an API-billed pair (the turn's cost and
  the pair's API total, new `api_cost_usd`); `pair_info` shows billing and
  cost for Claude pairs, `pair_list` flags API-billed pairs. Compaction and
  `pair_invoke` spend is booked too, and so is a result that arrives with no
  turn open; a request the API refused outright (no credits, rejected key)
  counts $0, a turn that ran out partway keeps what it spent before.
- **Credit and key errors.** On an API-billed pair, a "credit balance (is)
  too low" error is rendered like a usage limit (`⏸ API CREDITS EXHAUSTED`:
  the reply is not an answer; move the pair back to the plan or wait for next
  month's credits), and a rejected key — or a key or org that was switched off
  — as `⛔ API KEY REJECTED` instead of "a transient API error, retry"; a
  personal or service-account key not scoped to one workspace ("anthropic-
  workspace-id is required…") gets the same banner with that fix. Only
  error results (is_error / api_error_status) count, never an answer quoting
  the text — and for a failed process only its last result event, never
  quoted tool output; self-woken turns, compaction, `/context` and
  `pair_invoke` included.
- `tests/test_billing.py` (offline, 54 tests) and
  `tests/smoke_live_billing.py` (fake key by default; `--real` for the key
  file).

### Changed

- **Every Claude spawn drops an inherited `ANTHROPIC_API_KEY`** unless the
  pair is on API billing. In `-p` a key in the environment beats the
  claude.ai login, so a key where the MCP server starts used to bill every
  pair silently. If you relied on that, use `pair_billing` per pair.
- **Every Claude pair's command line gains one flag** — the key file's Read
  deny rule. The tool list is unchanged, so no cache miss is expected.
- **Haiku 5.x takes effort levels** (`low` … `max`, like Opus), so a Haiku
  pair now gets the default `high` and passes `--effort`. Haiku 4.5 and
  older still have none.

### Fixed

- **`total_cost_usd` double-counted on warm runtimes.** The CLI reports a
  running total for the process (Haiku probe: 0.0078 → 0.0105 → 0.0119 over
  three turns), and the registry added it whole after every turn. Each
  result now gets its own step of that total (reset at every spawn); one-shot
  processes still report their own. Stored totals from before are not
  rewritten.
- **A send queued at shutdown was reported as "may have completed".** When
  the server exits during a self-woken turn, stopping the runtimes released a
  send queued behind it; it spawned a fresh runtime inside the exiting
  server, died before its message was written, and the next server reaped
  it as `ORPHANED: … the work may have completed`. The exit handler now sets
  a shutting-down flag first, every spawn refuses after it, and a send that
  hasn't started fails as `NOT DELIVERED — the MCP server shut down before
  this send ran; re-send it.` Both orphan sweeps and both watchers (wait.py,
  `python -m claude_squared wait`) say the same for a task that was still
  queued. (Closing a turn's stdin on shutdown instead of
  tree-killing it is a separate design, not in this release.)

### Known unknowns

- The exact text of the credits-exhausted error can't be provoked while
  credits remain; the match is "credit balance (is) too low" in an error
  result of an API-billed pair (doc wording).
- Whether a run started from a desktop session counts against the monthly
  credits once it runs as `sdk-cli` is Anthropic's billing decision;
  `smoke_live_billing.py --real` shows whether a turn is covered.
- A turn on a rejected key still reports a small `total_cost_usd` (fake-key
  probe: $0.0024, probably a client-side estimate); it is counted as $0.

## [0.17.0] — 2026-10-09

Per-pair tool removal, raw Claude options, and a per-pair context alert.

**Restart every open Claude and Codex session after installing.** The
registry version is unchanged — the new fields are additive and omitted unless
set, and a 0.16 MCP process keeps them when it writes the registry — but a 0.16
process that spawns such a pair runs it without the new flags.

### Added

- **Per-pair tool removal (Claude): `disallowed_tools`** on `pair_create` /
  `pair_update`, passed as `--disallowed-tools` at every spawn (warm runtime,
  per-send override, compaction, fork, `/context`, `pair_invoke`) alongside
  the connector flags, so a `pair_update` applies at the next send without
  `pair_clear`. A bare tool name (e.g. `Artifact`) removes that tool's
  schema from the model's context, cutting the fixed context a pair carries
  (measured below); a rule like `Bash(git push *)` only denies matching
  calls. Every spawn path sends the same tool list, so compaction and override
  sends keep hitting the prompt cache; changing the list costs one uncached
  turn on the next send. `[]` clears it; like the other spawn-pinned settings,
  a change refuses while background work is pending unless `force=True`.
  Codex pairs refuse it.
- **`backend_options` for Claude pairs:** `settings` (a settings JSON object)
  is merged with the `ultracode` key into ONE `--settings` flag; `args` (a
  list of raw CLI tokens, starting with a flag) ends every spawn's command
  line, so a flag missing its value can't consume one of the pair's own. Both
  are re-applied at every spawn. Anything that would loosen the pair outside
  `permission_mode` / `allowed_tools` / `extra_dirs` / `mcp_whitelist` is
  refused. `settings` is an allowlist (keys read from the CLI 2.1.295
  settings schema): `permissions` with `deny` / `ask` /
  `blockReadsOutsideWorkingDirectories` (`true` only); `env` with Claude Code's own
  timeout, output-limit and telemetry variables (`BASH_*_TIMEOUT_MS`,
  `MAX_THINKING_TOKENS`, `MCP_TIMEOUT`, `DISABLE_TELEMETRY` … — 13 names);
  `model` (inert: every spawn passes `--model`), `outputStyle`, `language`,
  `alwaysThinkingEnabled`, `attribution`, `includeCoAuthoredBy`,
  `includeGitInstructions`, `bashOutputMaxChars`. Everything else is
  refused — among them `permissions.allow` / `defaultMode` /
  `additionalDirectories`, `autoMode` (its allow / soft_deny / hard_deny
  lists replace the auto-mode classifier's rules while `pair_info` still
  says `auto`), `hooks`, the command helpers that run outside the
  permission system (`apiKeyHelper`, `awsAuthRefresh`,
  `awsCredentialExport`, `otelHeadersHelper`, `processWrapper` …),
  `enabledPlugins`, `sandbox`, `cleanupPeriodDays` (it governs all your
  transcripts), and in `env` `CLAUDE_CODE_SHELL_PREFIX`, `CLAUDE_CONFIG_DIR`,
  `ANTHROPIC_*`, `PATH`, `NODE_OPTIONS` …. `args` refuses `--setting-sources`,
  `--managed-settings`, `--client-data-url`, `--project-config-root`,
  `--restricted`, `--safe-mode`, `--bare`, `--permission-prompt-tool` /
  `--permission-prompts`, `--plugin-dir` / `--plugin-dir-no-mcp` /
  `--plugin-url`, `--agent` / `--agents` / `--agent-type`, the team-member
  flags (`--agent-id` / `--agent-name` / `--team-name`: a team member's
  permission requests go to a team lead),
  `--dangerously-load-development-channels`, `--chrome` (Claude in Chrome:
  your real, signed-in browser) and `--disable-slash-commands` (it takes
  `/compact`, `/context` and `pair_invoke` with it); flags that would lose,
  cut, rewind, move, hand off or never start the session
  (`--no-session-persistence`, `--resume-session-at`, `--rewind-files`,
  `--worktree`, `--bg`, `--routine`, `--cloud`, `--exec` / `-m` /
  `--handle-uri`, `--init-only`, `--version`, `--help`, `--`, `-` …,
  combined short flags included) or reshape the stream the runtime reads
  (`--sdk-url`, `--json-schema`, `--await-initialize` …); and flags the pair
  sets itself or a field covers (`--settings`, `--model`,
  `--permission-mode`, `--disallowed-tools`, `--tools`, `--output-format`,
  `--resume`, …, with a pointer to the field to use). Every option the
  2.1.295 root command defines (hidden ones included) and the flags it acts
  on before its option parser were reviewed; those that loosen the pair,
  break its session or duplicate its own flags are refused, the rest pass.
  `settings` may not carry
  `ultracode` (use the parameter); `settings` is refused on Codex (Codex uses
  `config`). A malformed stored value refuses the spawn rather than silently
  dropping, e.g., a deny rule. Keep secrets out of both — they travel on the
  claude command line and sit in `registry.json`; `pair_info` /
  `pair_update` results mask `settings.env` values.
- **Per-pair context alert: `context_alert_at`** (tokens) on `pair_create` /
  `pair_update` (`0` clears it). The alert fires at this or the global level
  (`context_alert_headroom`), whichever comes first — so a smaller window
  still alerts before auto-compaction; when a global headroom larger than the
  window leaves no global level, it is capped at the compaction point
  instead. It drives `wait.py`'s exit 8 (a running watcher re-reads it every
  poll — one registry read per poll; a failed read of the registry or of
  `defaults.json` keeps the last good value — and exits at once if a lowered
  level is already behind the context), the send result's context
  warning (replacing the 60%/85% bands for that pair only; other pairs are
  unchanged) and `pair_status`. No respawn. Example: `context_alert_at=350000`
  on a 1M-window pair.

### Changed

- **Claude in Chrome stays off in every Claude pair unless its
  `mcp_whitelist` names `claude-in-chrome`.** Every Claude spawn (and the
  interim-triage call) now passes `--no-chrome`. `--strict-mcp-config`
  doesn't cover Claude in Chrome, and `CLAUDE_CODE_ENABLE_CFC=1` in the
  environment the MCP server started with would connect your real,
  signed-in Chrome to every pair. This adds one token to every Claude
  pair's command line; the tool list, and with it the prompt cache, changes
  only for a pair that had Chrome connected. Naming it in `mcp_whitelist`
  only drops the flag: the CLI then decides, and in a headless pair only
  `CLAUDE_CODE_ENABLE_CFC=1` turns it on.
- **Ultracode's `--settings` now reaches every spawn path** — the per-send
  override, compaction, fork, `/context` and `pair_invoke` spawns as well as
  the warm runtime and create, which were the only ones it reached before.
- **`backend_options` keys a Claude pair doesn't read are refused** at
  `pair_create` / `pair_update` (they used to be stored and ignored). Keys
  stored by an earlier version are still ignored at spawn.
- A warm runtime owned by another MCP process now respawns at its next send
  when ANY spawn field changed — `ultracode`, `backend_options`,
  `disallowed_tools`, `fallback_model`, `extra_dirs`, `allowed_tools`,
  `system_prompt_append`, `profile_name` as well as the model, effort, window,
  cwd, connectors and permission level it already compared. `pair_update` and
  the runtime now read one shared list of these fields; they had drifted.
- `profile_name` and `system_prompt_append` combine: profile text first, then
  the append. This already worked; the docs now say so, and `pair_create`
  notes a `profile_name` with no file (the pair starts without that text).
- `pair_handoff` lists `disallowed_tools` and Claude `backend_options` as
  omitted (no Codex equivalent) and carries `context_alert_at` over.
- `pair_info` shows `disallowed_tools` and the pair's context alert.

### Known issues

- **A per-send `override_permission_mode` (or `override_model` /
  `override_effort`) runs the turn in a one-shot `claude --print --resume`
  process, outside the warm runtime and its background protection.** A
  one-shot `claude -p` has no open stdin to resume on (observed 2026-06-15),
  so background work started in that turn gets no self-woken continuation
  and nothing tracks it until it ends. Nor does the override path wait, as a
  normal send does, for a self-woken turn of the pair's warm runtime in this
  process before it resumes the same session. For coding rounds set the
  level on the pair with `pair_update(permission_mode=...)` (a respawn,
  protected like any other) instead of overriding per send. Fix directions,
  not yet probed: the 2.1.295 binary contains the stream-json
  `control_request` subtypes `set_permission_mode` and `set_model` (found by
  string search), so the warm runtime might switch for one turn and switch
  back; failing that, the override path should wait for
  pending background work first (as the warm send does), and refuse — or
  warn — when the turn launches background work it can't keep.

### Known unknowns

- Whether a `--permission-mode` flag overrides `permissions.defaultMode` from
  `--settings` is unverified; `defaultMode` is refused in `settings` so the
  question can't arise.
- Whether Ultracode (`--settings {"ultracode": true}`, "xhigh effort plus
  workflows") forces xhigh over a per-send `override_effort` on the one-shot
  path is unverified. Before 0.17.0 that path didn't pass the setting at all.
- Verified (live probe, Haiku): a bare built-in tool name in
  `--disallowed-tools` removes the tool's schema — input tokens fell from
  35.3k to 31.6k with `Artifact,Workflow,ScheduleWakeup` removed. That a
  resumed session picks up a CHANGED list was verified for the connector
  flags (0.15.0) and is inferred for this one.

## [0.16.2] — 2026-09-27

### Fixed

- **Codex pairs stopped working after the Codex app updated itself.** The
  app's updater installs a new `bin/<hash>/codex.exe`, rewrites
  `CODEX_CLI_PATH` in `~/.codex/config.toml` and deletes the old folder, but
  an MCP process cached the first binary path it resolved — so every Codex
  send, compaction and handoff in a session that was open during the update
  failed with `could not start codex (…): [WinError 2]` until that session
  restarted. The binary is now re-resolved on every spawn
  (`CLAUDE_PAIR_CODEX_PATH`, then the config's `CODEX_CLI_PATH` once that
  file exists; the fallback scan of the app's `bin` folder is cached only
  while its file exists and no new folder has appeared), and a Codex process
  whose binary vanished between lookup and launch — a turn, compaction,
  handoff import, thread deletion or connector listing — retries once with a
  fresh lookup.
- **A Codex turn that could not start left no trace in the pair's
  `main.log`.** It is now logged (`CODEX TURN START` + `TURN ERROR: could not
  start codex …`), the run's empty turn files are removed, and the error
  names the likely cause — a working directory that no longer exists, or no
  Codex binary found anywhere. Every `CODEX TURN START` line names the binary
  it ran.
- **`pip show` / `importlib.metadata` reported an old version** (0.15.0
  through the 0.16.x releases): an editable install's metadata is written at
  install time and never follows `__version__`. The build script's `--bump`
  now refreshes it, and a build stops when it lags the source.

## [0.16.1] — 2026-09-27

### Fixed

- **False context alerts on a runtime's first turn.** Before the CLI reported
  the context window, a Claude pair's live context was measured against a
  guessed 200k — wrong for Opus 5 / 5.5 / Fable, which run 1M even on the
  `default` window — so the first turn after a restart or a model change
  showed >100% fill and a watcher could exit 8 falsely. The guess now knows
  those models are 1M, the reported window corrects the entry the moment it
  arrives, and readers prefer a reported window over a guess (which also
  repairs activity files 0.16.0 wrote).
- **macOS: process identity.** Process creation times weren't read on macOS
  at all, and "unknown identity" counted as "a different process", so a live
  detached Codex turn read as gone there. Creation times now come from
  `sysctl` on macOS, and where they can't be read the checks fall back to
  plain liveness.
- A CI-only race in one watcher test (every CI job failed on 0.16.0; the
  released code was unaffected).

## [0.16.0] — 2026-09-27

**Restart every open Claude and Codex session after installing** (a running
MCP process keeps the code it loaded; a pre-0.16 process writes no activity
file, so `wait.py` reports its pairs as "unknown", exit 10, until it restarts).

### Added

- **Codex turns survive the death of their MCP server.** `codex exec` now
  writes its events and stderr to files (prompt from a stdin file) instead of
  pipes — a pipe-backed child died at its next event write once its parent
  was gone (verified 2026-09-19, when a blanket `taskkill /IM python.exe` in
  another session killed every MCP server and three Codex turns with them).
  The turn keeps running; `pair_poll` shows it as DETACHED; when it ends, the
  next observer (`pair_poll`, `pair_status`, a later send, or the next MCP
  start) recovers the result exactly once — marked "recovered after owner
  death", counted, and replayed into `main.log`. A send waits behind a live
  detached turn; `pair_stop` kills it by PID (with a creation-time check
  against PID reuse); rewind / fork / clear / forget refuse while one runs.
  Claude runtimes already survived an owner death.
- **Live context for Codex pairs** from the rollout, with the same context
  alert (the compaction point is the configured `model_auto_compact_token_limit`,
  else an estimated 90% of the window; the rollout can lag one tool call).

- **Activity files** (`~/.claude/pairs/activity/<pair>/<pid>.json`): what each
  pair is doing right now — open turn, pending background work, an expected
  wake-up, live context, and this window's turns / compactions / lost
  background — one file per MCP process, merged by every reader.
- **`wait.py <pair>` follows the pair until it is idle**, background work and
  self-woken turns included, and prints a summary of the window;
  `--each-turn` returns at the next turn's end; a task id still waits for that
  task. Default timeout 6 h (the timeout message says the pair is still
  working and gives the re-arm command). New exit codes: 7 finished detached
  (Codex), 8 context alert, 9 background work lost, 10 idle as far as can be
  seen but part of the pair is invisible or unresolved (a pre-0.16 MCP
  process, an activity file that is unreadable or lags its owner's finished
  tasks, a wake-up that never started, background with no completion event
  for 24 h — a deadline limits waiting, it never proves work ended).
- **Context alert**: `wait.py` exits 8 when the context crosses a level set a
  headroom before the estimated auto-compaction point (window − 30k; headroom
  max(15% of the window, 40k), `pair_settings_set(context_alert_headroom=…)`),
  with the clean-compaction recipe and a re-arm line. `pair_status` and a
  running `pair_poll` show the live context.
- **Interim triage**: a self-woken turn that ends with background work still
  pending is triaged from the CLI's own `post_turn_summary`, falling back to
  an isolated Haiku call; `wait.py` lists the ones that need attention.
  `pair_settings_set(interim_triage="auto" | "haiku" | "off")`.

### Fixed

- **Background work is no longer killed silently.** The idle evictor never
  evicts a runtime with background work pending (after 24 h without a
  completion event it is marked stale, still protected); a runtime whose
  claude process dies records its lost work at once, and on exit each
  runtime records what it kills before the activity files close.
  `pair_clear`, `pair_rewind`, `pair_compact` and a `pair_update` that
  actually changes a spawn-pinned setting refuse while background work, a
  self-woken turn or the wake-up before it is pending unless `force=True` —
  never when another MCP process owns that work (force can't reach it),
  unless that work is unconfirmed (a wake-up that never started, stale
  background);
  `pair_forget` and forced stops report what they killed; a soft `pair_stop`
  says which background work survives it.
- **A send no longer takes a self-woken turn's reply** when it arrives between
  a background completion and the first event of the turn it wakes.
- **Empty reply after a runtime restart.** When a runtime ended with a
  background shell still running, the next resume emitted a stale
  notification plus an empty result before reading our message; the send
  returned that empty result and the real reply was logged as a self-woken
  turn. The runtime now recognizes and skips it.
- **Diverging history across MCP processes**: a send from another process now
  waits while the process that owns the pair's runtime has background work
  pending.
- Foreground Bash and blocking sub-agent calls no longer count as "background
  tasks still running" in `pair_status`.
- PID liveness checks (orphan detection, `wait.py`) read a dead process whose
  handle was still held elsewhere as alive; they now check the exit code.
- The runtime registry stops runtimes outside its lock, so one slow teardown no
  longer stalls every other pair's send.
- A denied Bash/PowerShell call on a pair with `allowed_tools` explains that
  rules match the literal command (`Bash(git -C * log*)` for `git -C <dir> log`).

### Changed

- `pair_update` with values equal to the current ones no longer respawns the
  runtime (only an actual change does). To restart a warm runtime without
  losing context, use `pair_stop(name, force=True)`.
- Models: the floating `opus` alias now resolves to Opus 5.5 (Claude CLI
  2.1.280), so new pairs get it by default; Codex tier aliases already follow
  GPT-6 (`sol` → gpt-6-sol, `luna` → gpt-6-luna, `astra` → gpt-6-astra; there
  is no GPT-6 Terra, so `terra` stays on gpt-5.6-terra).
- `pair_compact`: the tool description states up front that Codex compaction
  takes no steering input — the app-server's `thread/compact/start` accepts
  only a thread id (verified against codex-cli 0.153.4's protocol schema) —
  and suggests briefing the pair right after compacting instead.
  `steering_prompt` was already ignored there with a note in the result; the
  description just never said so. The v0.9.x history is gone from the
  description (it lives in the changelog).
- `pair_handoff`: the result's static "Lost context" and "Housekeeping"
  sections are two short paragraphs instead of eight bullets, and the two
  closing instructions are one line — same facts, roughly half the tokens.
  The tool description is tightened as well.

## [0.15.0] — 2026-09-10

Hand a Claude pair's conversation to a new Codex pair, and per-pair MCP
connectors that actually work — on both backends, off by default.

**Restart every open Claude and Codex session after installing** (the fleet
rule: a running MCP process keeps the code it loaded).

### Added

- **`pair_handoff(name, …)` — Claude → Codex.** Imports the source pair's
  conversation into a NEW Codex pair through Codex's own importer (the
  app-server's `externalAgentConfig/import`, the same feature as the Codex
  CLI's `/import`) and leaves the source untouched — a cross-backend fork.
  Default name `<name>-codex` (`-2`, `-3` on collision). The new pair's first
  turn is a generated handoff notice plus the caller's `briefing` and a
  `probe` question about the prior work; the probe's answer comes back in the
  result, and the turn runs through the normal task machinery (pollable,
  stoppable). Model defaults to the Codex default tier; effort, permission
  level, cwd, extra_dirs, pinned instructions and persistence carry over.
  Codex → Claude is not supported yet.
- **Handoff warnings, tiered:** capability changes (a Claude tool allow-list
  Codex can't enforce, connectors not available on Codex, plan → read-only,
  auto → Codex's guardian, pinned instructions arriving as a user message),
  lost context (reasoning; tool calls and results arrive as marked records of
  the previous agent's work; written/edited files by path only; sub-agents as
  description + final report; parallel calls lose their pairing) and
  housekeeping (fresh logs/rewind points/counters, shared cwd, snapshot time).
  The result tells the calling agent to inform the user unless they have
  already acknowledged these limitations — then continue.
- **Handoff gates:** refuses a busy source; refuses a source with a tool
  allow-list unless `permission_mode` is passed explicitly (a capability
  widening must be a conscious choice); measures the imported history after
  import (free, no model turn) and refuses at ≥70% of the chosen Codex window
  — reporting both the default and `1m` windows and the three remedies:
  compact the source first, start a fresh Codex pair, or `context_window='1m'`
  (warns at ≥50%). Refused imports are deleted; a thread that can't be
  deleted is reported as orphaned. Lineage is recorded on the new pair
  (`handoff_from`: source name, backend, session, model, import id, time,
  omissions).
- **Per-pair MCP connectors on both backends** (`mcp_whitelist` on
  `pair_create` / `pair_update`): a pair gets no MCP tools unless it names
  the servers. On Claude, selecting only local servers keeps strict mode (only
  they start); selecting a claude.ai connector or plugin drops strict mode, so
  every configured server starts in the background with only the selected
  ones' tools exposed. Codex pairs start only the selected servers.
  Claude pairs get local servers from your Claude config (user, local and
  project `.mcp.json` scope) and claude.ai cloud connectors; Codex pairs get
  servers from `~/.codex/config.toml`. This MCP's own `pair` server is never
  selectable and its tools are always excluded (recursion); a whitelist saved
  before 0.15.0 that names it is skipped with a note instead of failing.
- **Connector permissions follow the pair's level** (neither backend
  sandboxes a connector's own process, so the level is the guard):
  read-only / plan / workspace — Codex runs only tools the server marks
  read-only, Claude runs none (each blocked call is reported; pre-approve
  individual tools with `allowed_tools`); auto — all tools, Codex's reviewer
  judging each write, Claude pre-approving the pair's connectors;
  unrestricted — all tools.
- **Availability is checked, never fatal:** a selected connector the backend
  can't see is stored and reported ("not available and not activated") at
  create/update, and each turn notes a selected connector that didn't start
  or needs authentication. `pair_fork` keeps the selection; `pair_handoff`
  carries the connectors Codex can see and warns about the rest.

### Fixed

- **`mcp_whitelist` was silently ignored.** Pairs always started with an
  empty MCP config in strict mode: local servers never loaded (their
  definitions were never passed), and cloud connectors stopped loading when
  the Claude CLI began dropping them in strict mode.
- `pair_update(mcp_whitelist=…)` now applies on the next spawn — no
  `pair_clear` (verified: a resumed session uses the new MCP settings).
- A per-send `override_model` from the other backend is refused up front
  (it used to reach the CLI and leave residue in the transcript); the
  `pair_update` refusal points to `pair_handoff` for Claude → Codex.
- `effort=None` (models without effort levels, e.g. Haiku) is persisted
  instead of reloading as `high`.

### Changed

- The Codex app-server JSON-RPC plumbing is a shared client
  (`adapters/appserver.py`) used by compaction and the importer — no
  behavior change for `pair_compact`.

## [0.14.0] — 2026-09-08

Maintenance release. Merges the Codex-app agent's `codex/maintenance-2026-09-08`
branch — registry preservation, a cancellation rework, Codex `pair_tool_detail`,
hermetic offline tests with a CI runner, bundle verification, and a documented
Desktop-callback prototype — after review by the main session, the historian
pair and an independent Astra pass, with the reviews' fixes on top (its own
account: `docs/codex-maintenance-2026-09-08.md`).

**Restart every open Claude and Codex session after installing.** The
cancellation protocol changed (per-task `<task_id>.cancel` files next to the
async task state); a pre-0.14 process only understands the compatibility stop
marker, and mixed fleets are otherwise unsupported.

### Added

- **Codex `pair_tool_detail`.** Every Codex item's started and completed events
  are saved under `logs/<pair>/codex-tool-items/T-N.json`, tagged with the
  run/task id so a repeated CLI item id in a later exec never reuses an
  earlier T-N; `pair_tool_detail(name, "T-N")` renders them. Turns run before
  0.14.0 only have log previews and say so.
- **`pair_stop(drain_queue=True)`** cancels queued sends too; the default stops
  executing work only. Queued tasks show as `queued for Ns (waiting for the
  pair lock)` in `pair_poll`, never borrow another task's live log, and when
  cancelled are reported `stopped` without ever reaching the backend.
- **Cross-process cancellation.** `pair_stop` from any MCP process cancels a
  task owned by another (the owner's turn polls `<task_id>.cancel` ~1/s),
  Claude turns included. Foreign self-woken turns are the exception: their
  owner must stop them, and `pair_stop` says so instead of pretending. For a
  foreign executing task the per-pair stop marker is still written, so a
  pre-0.14 owner stops as well.
- **Results survive races.** A turn that completes while being stopped keeps
  its result (`pair_poll` shows "Result captured around cancellation"); a
  terminal state write that fails is served from memory and retried in the
  background (~5 min of backoff) so other processes and `wait.py` see the
  completion; registry bookkeeping failing after a reply attaches a note to
  the result instead of discarding the reply.
- `scripts/run_offline_tests.py` runs the 17 maintained offline suites plus
  `tests/test_maintenance*.py` (53 tests) in isolated processes with a temp
  `CLAUDE_HOME`; CI runs it on the OS/Python matrix. The offline half of
  `tests/smoke_codex.py` uses synthetic fixtures (no real models cache or
  registry needed); `--live` is unchanged.
- `scripts/build_and_install_extension.py` validates source/manifest version
  agreement, verifies the packed bundle byte-for-byte against `src/` (modulo
  Python CRLF/LF), refuses to replace a bundle with a failed build, and
  `--verify BUNDLE` checks an existing one.
- `experiments/`: an opt-in, isolated prototype of a Codex Desktop completion
  callback over the Desktop's app-tools named pipe (`codex_desktop_bridge.py`)
  plus its smoke results. Not imported by the server; a private,
  version-specific protocol, kept as documentation of what was proven.

### Changed

- **Registry: preserve AND stay available.** An entry that fails validation
  (an unknown permission spelling, a missing session id, a value a newer
  version wrote) is quarantined: kept on disk verbatim, hidden from the
  tools, listed by `pair_list` as `UNREADABLE`, and written back untouched on
  every save — the other pairs keep working. `pair_create` / `get_pair` on a
  quarantined name explain the repair. Root-level damage (unparseable file,
  non-object root, bad or newer `version`) still makes the file read-only for
  that process, and mutating tools preflight writability before spawning any
  work. The corrupt copy is named by content hash
  (`registry.corrupt-<sha>.json`), so many processes keep one copy. Unknown
  permission spellings no longer degrade to `auto`; additive unknown fields
  (including nulls) survive read-modify-write.
- **`pair_stop` identity checks.** Only the runtime or process that was
  executing a *selected* task is interrupted or killed: never a successor
  promoted after the selected turn ended, never an untagged Codex
  create/fork/clear probe. `force=True` still tears down a runtime holding an
  untracked turn (a self-woken turn whose task registration failed). A turn is
  interrupted at most once, and never after its result was attributed — the
  worker's stop poll and `pair_stop` used to both write, and a late interrupt
  could cancel the *next* self-woken turn.
- **Lock discipline.** The reader thread of a Claude runtime never waits on
  the cross-process control lock (self-woken open vs. queued-send promotion is
  serialized in-process); `pair_stop` holds that lock while waiting for an
  interrupt ack that only the reader can deliver. Pair lock → registry lock →
  control lock is the order; nothing acquires a pair lock under the registry
  lock.
- Live turn-log scoping recognizes Codex turn markers (token counts,
  `FAILED:`), not only Claude's `(Nms)`. `pair_rewind(verbose=True)` includes
  the projection-repair note, and a failed sqlite projection repair rolls back
  every delete instead of advancing the cursor after a partial failure.
- `python -m claude_squared info` / `context` label the Claude context window
  as an estimate unless a backend-reported window was captured for the same
  session, model and last usage (`ContextStatus.window_source`); a captured
  window from a turn later rewound away is not reused.
- The root `claude-squared.mcpb` is no longer tracked in git (it was 25 MB per
  release; the bundle is a Releases asset — download it there or build it).
- Docs corrected: Codex compaction works (0.13.0 text said it did not in two
  places), Codex prompts go over a pipe closed after writing (not `DEVNULL`),
  and the inspection commands are read-only except for the one-time registry
  migration on a version bump.

## [0.13.0] — 2026-09-07

A second backend — **OpenAI Codex CLI** pairs — behind the same tools, plus one
backend-neutral vocabulary for everything a caller types. One package: the
adapter, the shared-layer fixes its design review surfaced, and a full
re-verification of the Claude quirks on CLI 2.1.258.

### Added

- **Codex backend** (`pair_create(backend="codex")`, or any `gpt-*` slug /
  `sol` | `terra` | `luna` | `astra` alias). One `codex exec --json … resume
  <thread-id>` process per turn with stdin closed, options before the
  subcommand, `--skip-git-repo-check -C <cwd>` and model/effort/sandbox
  re-passed on every call (Codex never inherits them from the thread).
  Eager create takes the thread id from `thread.started`. Runs under
  `--ignore-user-config` (the user's config mounts this MCP itself → recursion,
  plus Desktop plugins/hooks) and re-adds a whitelist of keys the sandbox needs
  (`windows.sandbox`, `sandbox_workspace_write`, `model_provider(s)`,
  `web_search`, `shell_environment_policy`). Threads are tagged
  `--thread-source claude-squared`. `system_prompt_append` / profiles are
  delivered as the thread's first user message (exec has no system-prompt flag).
- Codex turn parsing: `agent_message` → reply, `command_execution` /
  `file_change` / other items → `[T-N]` main.log lines (`main.idx.json` shared
  with Claude), `turn.completed/failed` → TURN markers; context from the
  rollout's last `token_count` (effective window + last-call size — 258,400
  default, 828,400 with `1m`); `📊 plan usage` footer from the rollout's
  `rate_limits` (weekly quota %, reset time, plan); `⛔ MODEL UNAVAILABLE` on
  the API's HTTP 400 for models not on the plan; sandbox/approval denials from
  stderr AND from commands that failed with an OS permission error → the
  `⛔ PAIR HANDOFF` block; `🛡 guardian review: allow|deny — rationale` from
  the `codex-auto-review` threads the `auto` level spawns.
- Codex lifecycle: native `exec fork` (no sentinel turn needed); `pair_rewind`
  by truncating the rollout at a `turn_context` boundary + re-syncing Codex's
  sqlite history projection (`thread_history_projection_state`, projected
  turns/items) so fork keeps working; `pair_stop` tree-kills the in-flight
  process in this MCP process (thread resumes cleanly) or writes the terminal
  `stop` marker for another process; `pair_status` codex branch (in-flight
  process table); `pair_context` zero-inference from the rollout; `pair_adopt`
  of an existing thread; `pair_transcript` reads rollouts. `pair_compact` /
  `pair_invoke` hard-error with the reason.
- **Dynamic Codex model policy** from `~/.codex/models_cache.json`: default =
  the current numbered generation, Sol > Terra > Luna (Astra never a default,
  retiring models never a default); tier aliases float with generation bumps;
  pinned slugs get a one-time `🆕` nudge; the cache's `upgrade` notices
  surface; per-model effort levels (Luna has no `ultra`; Sol/Terra/Astra do)
  and windows are read live. `pair_settings_get` lists what the plan has.
- **`context_window`** (`default` | `1m`) on pairs, defaults and `pair_update`.
  Claude: `1m` = the `[1m]` tier (already the bare default on Opus 5 / Fable).
  Codex: passes `model_context_window=1000000` (what the Codex app writes; the
  server clamps to the model's ceiling, 828,400 usable on the 5.6 family) with
  `model_auto_compact_token_limit` derived as 90% of that effective window (the
  documented 900,000 would never fire under the clamp). A Codex pair created
  with the default window gets a hint to pick `1m` for large files/repos.
- `backend_options.sandbox` is refused at the `auto` level (the CLI rejects
  `-s` next to `--approve-for-me`, which already implies workspace-write).
- **`backend_options`** escape hatch (dict or JSON string). Codex: `config`
  (extra `-c` overrides), `args`, `sandbox` / `approval` native overrides.
- **`pair_compact` on Codex** via `codex app-server` (stdio JSON-RPC:
  `initialize` → `thread/resume` with a per-thread config that blanks
  `mcp_servers` → `thread/compact/start` → `contextCompaction` item +
  `turn/completed`). `codex exec` has no compaction command (a literal
  `/compact` prompt is answered as text). Steering text is ignored with a
  note; the post-compaction size is estimated from the compaction record
  because Codex's own post-compaction `token_count` reports zeros. Verified
  on a 164k-token Sol thread (→ 17k on the next turn, summary retained).
- **Fixes from the Astra (Codex) pair's review of the diff**: floating model
  aliases are stored as typed (`sol`) and re-resolved at every spawn — the
  first cut stored the resolved slug, silently pinning the pair; prompts are
  delivered to `codex exec` over stdin (`-`) so a long briefing can't exceed
  Windows' ~32K argv limit; an explicit model picks its backend before
  `defaults.backend`; `pair_forget` tree-kills (or marks for stop) a running
  Codex turn before removing the pair; guardian verdicts are matched to the
  parent thread rather than by time alone; multi-line replies count as one
  log line so task-scoped log ranges stay exact (Claude runtime counts
  physical lines too); Codex compaction polls the stop checker; the
  app-server handshake sends `initialized`; `tomli` is declared for Python
  3.10 so `~/.codex/config.toml` (and the Windows sandbox key) can be read.
- **Corrupt `registry.json` can no longer wipe the registry** (caught by the
  first Codex pair's review): a file that isn't valid JSON reads as empty
  (copy kept as `registry.corrupt-<ts>.json`) and every write is refused with
  the remedy until it is fixed or restored — previously the next mutation
  replaced it with the empty view.
- `backend` and `context_window` per-user defaults (`pair_settings_set`).
- `tests/smoke_codex.py` — 75 unit checks + a `--live` half (temp
  CLAUDE_HOME, luna/low) covering create, send, in-workspace write, denial
  handoff, guardian, status/info/transcript/context, rewind (MANGO/PAPAYA),
  fork after rewind, async + stop + resume, clear, update, compact/invoke
  errors, adopt, forget (38 checks).

### Changed

- **Permission levels are backend-neutral**: `read-only` | `plan` |
  `workspace` | `auto` | `unrestricted` (loosest last). Old spellings
  (`default`, `dontAsk`, `acceptEdits`, `bypassPermissions`, and Codex's
  `workspace-write` / `approve-for-me` / `danger-full-access`) are accepted as
  input aliases forever; outputs, footers and the registry use the neutral
  names, with the native mapping shown in `pair_settings_get` and the
  `pair_create` docstring. Claude's `read-only` emits `manual` — CLI 2.1.258
  renamed `default` (still accepted, undocumented) — chosen by reading the
  installed CLI's `--help`, so older CLIs keep getting `default`.
- **Default effort is `high`** on both backends (was xhigh / CLI default).
  Effort is validated per backend + model (nearest supported level, with a
  message) instead of a hard `Literal` — a Codex pair with `ultra` can no
  longer make the whole registry file unparseable.
- **Default model is the floating `opus` alias** (verified: the alias resolves
  to `claude-opus-5` with the 1M window on 2.1.258). Numbered ids stay pinned;
  the drift notice tells you when a newer generation is listed.
- **Registry v3**: the `[1m]` suffix moved out of `model` into
  `context_window`; legacy permission spellings normalized; `backend`
  recorded. Migrated in place on first load, with `registry.v2.backup.json`
  kept. **Restart every open Claude session after installing** — an MCP
  process still running pre-0.13 code cannot parse the neutral spellings and
  would drop those pairs if it wrote the registry back.
- `pair_clear` and `pair_stop(hard=True)` now register the session id the
  backend REPORTS (`CreateResult.session_id`) instead of a pre-generated uuid —
  latent for Claude (which honors `--session-id`), a phantom for Codex.
- `pair_update`: refuses a model from the other backend (the backend is
  fixed), keeps the pair's effort when the new model supports it (only resets
  when it doesn't), takes `context_window` / `backend_options`, evicts on
  effort changes too; Codex cwd changes need no transcript move.
- `SendResult.cost_usd` is nullable (Codex bills by plan quota); footers label
  Codex turns `codex/<tier>`; `pair_list` / `pair_info` / the terminal `list`
  / `info` show backend and window.
- `match-parent`, `ultracode`, `fallback_model` are refused on Codex pairs with
  the reason (Codex's multi-agent opt-in is `effort="ultra"`).

### Claude re-verification (CLI 2.1.258, 2026-09-07)

- Still true and still handled: the 3-second stdin wait (spawn with
  `stdin=DEVNULL`); `--bare` breaks OAuth auth; the "issue with the selected
  model" marker + `api_error_status 404` for a missing model; `--fallback-model`
  serves the fallback; sub-agent events stream through the parent with
  `parent_tool_use_id`; JSONLs record the bare model id; `--fork-session`; bare
  `opus` / `claude-opus-5` / `claude-fable-5-1` all report the 1M window.
- Changed upstream: `--permission-mode` choices are now `acceptEdits`, `auto`,
  `bypassPermissions`, `manual`, `dontAsk`, `plan` (`default` accepted but
  undocumented); `--effort ultracode` is accepted silently (no warning) — the
  `--settings '{"ultracode": true}'` key remains the mechanism; `--print`
  sessions no longer list `AskUserQuestion` or cloud-MCP tools even without the
  disallow flags (ours stay, harmless); a new `task_summary` system event
  accompanies the task lifecycle events; `/compact` on a tiny session emits no
  `compact_boundary` (the adapter reports that as "did not compact").
- Legacy tests that predate the v0.10 string-returning tool API
  (`smoke.py`, `smoke_runtime.py`, `smoke_streamjson.py`, `smoke_v05.py`) fail
  for those unrelated reasons; the maintained suite (`smoke_listparse`,
  `smoke_crossproc_lock`, `smoke_selfwoken`, `smoke_v08`…`smoke_v0120`,
  `smoke_log`, `smoke_v06`, `smoke_codex`) passes.

## [0.12.1] — 2026-08-22

Two gaps the v0.12.0 live test exposed, both in the window between a
placeholder reply and the pair waking itself up.

### Added

- **`pair_status` knows what's still out.** The runtime now tracks the CLI's
  `task_started` / `task_notification` / `task_updated` events, so an idle
  pair whose last turn launched background work reports *"idle — but N
  background task(s) from the last turn are still running (…); the pair will
  wake itself"* instead of a bare `idle`. From another process (or a cold
  runtime) a disk heuristic — latest task is a finished send that launched
  background work, no wake-up task yet — gives a hedged version of the same
  note. Verbose JSON carries `background_pending` + its source.
- **A by-name `pair_poll(name, wait_seconds=N)` waits for the wake-up.** When
  the pair's latest task is already finished but background work is still
  out, the poll waits (within the window) for the self-woken task to *appear*,
  then blocks on it and reports its reply — the "wait for the next turn to
  end" primitive. Nothing in time → a clear "nothing yet" note. Explicit task
  ids keep their exact semantics. Works across processes (the wake-up's task
  file on disk is the signal).

### Changed

- The `⏳ BACKGROUND WORK LAUNCHED` footer now points at the two tools above
  accurately (it previously implied `pair_poll(name, wait_seconds)` could wait
  before the self-woken task existed).

## [0.12.0] — 2026-08-07

Premium-model awareness. Fable 5 is now a *plan-gated* model: it carries its
own separate weekly usage limit, burns usage faster than the standard models,
and is only included on some plans (Max 20x yes; Pro no — there it bills as
extra usage credits). Selecting it is therefore a usage/spending decision the
user should make knowingly. Fable is **not blocked** — instead every switch
point surfaces a confirmation prompt, so an agent can't quietly park a pair on
it. Fully additive — no existing tool's behavior changes.

### Added

- **`💳 PREMIUM MODEL` warning** at every point a pair is *switched* onto a
  premium family: `pair_create` (on the **resolved** model, so it catches a
  premium default from `defaults.json` or a `match-parent` resolution, not just
  an explicit argument), `pair_update(model=...)`, `pair_settings_set(model=...)`
  (loudest case — it would apply to every future pair), and `pair_send` with a
  per-call `override_model` (via the new `SendResult.premium_note`). A pair
  whose spec already sits on a premium model is *not* re-warned every turn —
  that switch was confirmed when it was made.
- **`models.premium_model_note(model)`** — the single source of truth, keyed by
  model *family* via `parse_model_id`, so one table entry covers every spelling
  (`fable`, `claude-fable-5`, `claude-fable-5[1m]`, a future `claude-fable-6`).
  Returns `None` for everything else and never raises on odd inputs
  (`match-parent`, bare aliases, empty strings) — all covered by
  `tests/smoke_v0120.py` (26 assertions).

### Notes

- **The premium table encodes commercial terms, so it rots by nature.** There is
  no "is this premium?" flag to query from the CLI, and `claude auth status`
  exposes `subscriptionType` but not the plan tier — which is the only reason
  it is hardcoded at all. Each entry carries the date it was last confirmed;
  re-verify before trusting an old one.
- **`[1m]` is redundant on Opus 5.** Verified against CLI 2.1.224: bare
  `claude-opus-5` reports `contextWindow=1000000`, i.e. the 1M tier is now the
  default rather than an opt-in suffix. Prefer the bare id — it also sidesteps
  the documented "match-parent can't detect the 1M tier" caveat entirely.

### Added — self-woken turns (the "placeholder hand-back", closed)

A pair that launches background work (`Agent` with `run_in_background`, a
background `Bash`, or a `Workflow`) ends its turn with a placeholder ("recon's
out, I'll synthesize when it lands"). Claude Code's notify-and-resume then
fires — the persistent runtime keeps stdin open — and the pair **resumes on
its own** with the real deliverable. Before v0.12.0 that continuation was
invisible: `pair_status` called the pair idle while it was working hard,
`pair_poll(name)` / `wait.py <name>` resolved to the last send's already-done
task and returned instantly, and a `pair_send` arriving mid-continuation
**tree-killed it** (the stale-JSONL check mistook the pair's own write for
another process's, evicted the runtime, and `/T` took the background
sub-agents with it). Now:

- **Self-woken turns are first-class async tasks.** The runtime's reader
  thread opens an *implicit* turn the moment a top-level event arrives with
  no `pair_send` scope open, registers an on-disk task (message prefixed
  `<self-woken turn>`), and finalizes it on the turn's `result` — with the
  full `SendResult` (reply text, log range, cost) and the registry's
  `turn_count` / `total_cost_usd` updated. Every existing consumer works
  unchanged: `pair_status` shows it in flight (labeled **self-woken turn in
  progress**), `pair_poll(name)` resolves to it (labeled, naming the latest
  `pair_send` task next to it so the two can't be confused),
  `pair_poll(name, wait_seconds=N)` and the `wait.py` watcher wait for it,
  `pair_stop` interrupts it, orphan reaping covers it, other MCP processes
  see it.
- **Sub-agent events can't fake a turn.** Only events with
  `parent_tool_use_id == null` (the pair's own) open one — a sub-agent's
  events stream through with the id set (verified CLI 2.1.224). `system.init`
  is deliberately *not* required: a continuation doesn't always start with
  one (a live log showed 10 minutes of parent work after a result with none).
- **`pair_send` queues FIFO behind an in-progress self-woken turn** instead
  of interleaving (its result would otherwise be mistaken for the answer),
  bounded like the read loop (`timeout_seconds`, `pair_stop`, process death).
  The footer says how long it waited.
- **Footers close the loop.** `⏳ BACKGROUND WORK LAUNCHED (…)` on the
  placeholder turn itself (detected from the CLI's verbatim tool_result
  markers for Agent / Bash / Workflow launches), `⏮ N SELF-WOKEN TURN(S)
  completed since your last send` with task ids + log ranges + cost on the
  next one (the records are parked on the pair's registry entry —
  `PairSpec.self_woken_pending`, newest 25 — so they survive a runtime
  respawn and are visible from any MCP process), and `⏸ USAGE LIMIT` when the CLI returns its limit notice as a
  *success* result (observed live: each background completion woke a pair
  that immediately hit its session limit and "succeeded" with the notice).
- **`main.log` narrates it**: `=== SELF-WOKEN TURN (task …) ===` opens the
  turn, `[background launch: agent]` marks the launches, and the CLI's
  `task_started` / `task_notification` events are logged so the wake-up has a
  visible cause.
- **A reaper finalizes abandoned turns** (no log line for a full idle period)
  as `ABANDONED:` failures instead of leaving a phantom in-flight task, and
  `stop()` / eviction finalize an open one as `stopped`.

### Fixed

- **`is_stale()` no longer tree-kills a pair mid self-woken turn** (see
  above): the adapter waits for an in-progress self-woken turn before the
  stale check, and the turn's own JSONL write refreshes the watermark so the
  warm runtime survives (a respawn would kill background sub-agents still
  running). The cross-process hole that opens — a self-woken turn holds no
  pair lock, so another MCP process's send could spawn on a JSONL mid-write —
  is closed at the source: **a send now waits for any running self-woken task
  owned by another live MCP process** (its on-disk task file is the signal),
  bounded by the send's hard timeout / `pair_stop`. Historian-caught.
- **Lost-update on `turn_count` / `total_cost_usd`**: the send runner now
  re-reads the spec before writing its totals instead of `current + 1`, so
  increments made by self-woken turns in between are not clobbered.
- **Sub-agent log numbering survives a runtime respawn**: the counter resumes
  from the highest existing `subagent-N-*.log` instead of restarting at 1 and
  appending a second "#1" onto an older file.
- **`send_interrupt` acks on a real `result` event** (`_result_seq`), not on
  "main.log grew a line" — which was unconditionally true during a self-woken
  turn, so `pair_stop` reported an ack the CLI had actually dropped.
- **The reader attributes before it queues**: `send()` could previously pull
  a result off the stdout queue and clear its scope before the reader had
  attributed that same line (it only truncated the log range; under the new
  design it would have manufactured a phantom completion). Lines with no
  solicited scope open are no longer queued at all — bounded memory on a pair
  that wakes itself for hours.
- **`wait_for_task` leaked an in-memory event per `pair_stop`** ("stopped" was
  not treated as terminal for event cleanup).
- **`SendResult.terminal_reason`** is now carried from the result envelope
  (shown only when it isn't `completed`).

## [0.11.0] — 2026-06-10

Model-handling hardening. Anthropic now (a) silently downgrades a session's
model to Opus 4.8 when a conversation trips a cyber/bio safety classifier, and
(b) flags subscription/trial model access as revocable. This release surfaces
both clearly when they hit a pair, and lets pairs survive losing access to a
model. Fully additive — no existing tool's behavior changes; the one hot-path
addition is a once-per-runtime-spawn parent-model read (gated, best-effort).

### Added

- **Silent model-substitution detection.** Every `pair_send` reply now flags
  `🔄 MODEL CHANGED` when the model the CLI actually *served* differs from what
  the pair requested — the unifying signal for a safety downgrade (e.g. `fable`
  → `claude-opus-4-8` on a cyber/bio classifier trip), a `--fallback-model`
  kicking in, or a capacity fallback. Detection is served-vs-requested
  (`models.model_substitution_note`), so it catches all three regardless of
  cause. Two correctness details: the comparison is a **full version tuple**
  (`(4,8)` vs `(4,9)`) so the exact opus-4.X downgrade isn't missed, and ids are
  **normalized** (`[1m]` tier suffix + dated `-YYYYMMDD` snapshot stripped) so a
  1M pair doesn't false-fire. The lightweight `claude-haiku-4-5` helper model
  that rides along in `modelUsage` no longer mislabels the turn —
  `_select_primary_model` resolves the real model by family-match → max
  context-window → first (this also fixes a latent footer bug where the helper's
  200K window could be reported for a 1M pair).
- **Content-safety block/refusal signal.** A `pair_send` reply flags
  `⚠ SAFETY/BLOCK SIGNAL` when the turn ended in `stop_reason == "refusal"`
  (with `stop_details.category` — `cyber`/`bio` — when the CLI passes it), or
  carried an `api_error_status`, or `is_error` with an abnormal stop reason.
  Displayed generically (the exact block enum isn't repro-verified — generating
  a real cyber/bio block is off-limits), with an explicit note that a hard
  *pause* with no result would instead look like a slow turn / async handle, not
  this signal.
- **`fallback_model` — survive losing access to a model.** New field on
  `pair_create` / `pair_update` / `pair_settings_set` (+ `PairSpec` /
  `PairDefaults`), passed to the CLI as `--fallback-model` (single id or
  comma-separated list, tried in order; the CLI re-tries the primary at the
  start of each turn). Threaded through every spawn path (create, persistent
  runtime, one-shot send, fork, stream-json). With it set, a send whose primary
  model is unavailable (overloaded, or a trial/subscription model that lost
  access) transparently continues on the fallback instead of hard-erroring, and
  the substitution detector reports which model actually ran. Verified
  end-to-end against CLI 2.1.170. Empty string clears it.
- **"Newer model in your family is available" notice.** Compares the pair's
  model version against the **parent session's** model version in the same
  family — self-healing, no hardcoded "latest" table to rot. Fires at
  `pair_create` (one-shot) and, for long-lived pairs, on the **first send after
  each runtime spawn** — gated by a persisted `last_drift_notice` so it surfaces
  once per *new release* (e.g. the day Opus 4.9 drops), never per send.
  Best-effort: if the parent can't be detected, or it's a different family / not
  newer, it stays silent (never a false notice).
- **Actionable "model unavailable" error, on every path** (hardened against the
  real Fable 5 pull). When a model is pulled / access is lost, the CLI surfaces
  *"There's an issue with the selected model…"* in two different shapes, and both
  now produce a clear `⛔ MODEL UNAVAILABLE` message with concrete next steps
  (`pair_update` the model, or set a `fallback_model`):
  - **Create path** (`--output-format json`): exits 1 with the error as JSON on
    **stdout** and an *empty stderr* — so the detector checks both streams, not
    just stderr (the stderr-only first cut missed it → bare "exited non-zero").
  - **Send path** (stream-json): comes back as a result event with
    `api_error_status: 404` + the marker text + empty `modelUsage`. This is
    distinguished from a *transient* error (529 overload / 429 rate-limit, which
    keep the "retry usually resolves it" wording) — a pulled model is permanent,
    so it must not say "retry." Single shared marker constant
    (`MODEL_UNAVAILABLE_MARKER`) drives both paths.

### Added (earlier, folded into this release)

- **Match-parent detection messages now carry a 1M-tier hint.** Session JSONLs
  record the bare model id only (`claude-fable-5`, `claude-opus-4-8`) — the
  `[1m]` context-tier suffix is not persisted anywhere structural, so
  `model="match-parent"` under a 1M-context parent silently resolves to the
  200K-tier id. The detection transparency message (JSONL-detection steps of
  the ladder) now appends: *pass `parent_model='<model>[1m]'` to keep the
  tier*. Pre-existing behavior for every 1M parent since match-parent shipped
  in v0.8.0; surfaced during Fable 5 verification.

### Verified (no code change)

- **Fable 5 works end-to-end with zero code change** (CLI 2.1.170): headless
  `--print` accepts `claude-fable-5[1m]`, the bare `fable` alias (self-heals
  to `claude-fable-5`), and `--effort xhigh` alongside fable. `pair_create`,
  `pair_update(model=...)`, context-window display (1M) and footers all work
  unmodified — the v0.8.0 unknown-family permissive passthrough behaving as
  designed. Docstrings genericized away from `opus|sonnet|haiku`-only wording.

## [0.10.0] — 2026-06-07

Fork & rewind for pairs (the `/fork` and `/rewind` equivalents — neither is
available headlessly, so we implement them on the session JSONL), more
read-only terminal commands, and a terminal `stop`. No existing tool's behavior
changed and no schema change. The one hot-path addition is an **opt-in
`should_stop` poll** in the runtime send loop — a no-op (single `os.path.exists`
~once/sec) unless a stop-request marker exists, so normal sends are unchanged.

### Added

- **`pair_fork(name, new_name?)`** — branch a pair into a NEW independent pair,
  keeping both. The new pair is an exact copy of the source's conversation at
  fork time and diverges from there; the source is untouched. Uses native
  **`claude --fork-session`** (empirically verified: it rewrites the copied
  history's internal id references and records a forked-from provenance pointer
  — far safer than hand-copying the JSONL, and future-proof against schema
  drift). `--print` requires a turn, so a unique sentinel turn is sent and then
  truncated off the new pair's tip. New `ClaudeAdapter.fork`. Collision-safe
  naming (`<name>-fork`, `-2`, `-3`…).
- **`pair_rewind_points(name, last_n?)`** — read-only. Lists the genuine
  user-message boundaries a pair can be rewound to, each enriched with
  **after-context** (assistant turns / tool calls / files written before the
  next user message) so the caller picks a point WITHOUT reading the transcript.
- **`pair_rewind(name, to_point, archive?)`** — rewind the conversation to
  before a chosen user message. **Conversation-only** (does NOT revert files
  the pair wrote to disk — we don't checkpoint the filesystem). The full
  pre-rewind transcript is archived first (`<name>-<ts>-prerewind.jsonl`) so it
  is reversible, and the result lists any **files written in the discarded
  range** so you can `git revert` them if desired. Truncation snaps to a
  user-message boundary so no dangling `tool_use` is left (which would make the
  next turn invalid).
- **More read-only terminal commands** on `python -m claude_squared` (pure disk
  reads; never interrupt an in-flight pair; deliberately do NOT import
  `async_tasks`, whose module load runs the orphan sweep):
  - `poll <task|pair>` — async task status (resolves id / pair name / prefix).
  - `transcript <pair> [N]` — tail the last N conversation turns.
  - `status <pair>` — liveness from task files + main.log recency (honest that
    a terminal can't see the in-process runtime).
  - `log <pair> [N]` — tail the last N main.log activity lines.
- **`python -m claude_squared stop <pair> [-y]`** — the one MUTATING terminal
  command (confirms with Y/N unless `-y`). A terminal can't reach the server's
  in-process runtime, so it writes a timestamped marker at
  `~/.claude/pairs/stop-requests/<pair>.json`; the runtime's send loop honors it
  on its next ~1s tick with a graceful in-band interrupt (the pair stays alive,
  task reported `stopped`). Design hardened per a 6-point review: **write-only
  interrupt** from the read-loop thread (no reader-thread deadlock), **monotonic
  high-water-mark** (a delete race can't drop a second stop), **epoch-float
  clock on both sides**, **`ts >= turn-start`** so a stale pre-turn marker is
  ignored, **re-check-after-Y** so a turn that finished during the prompt isn't
  falsely "stopped", and **queue disclosure** (stops only the current turn).
  The runner is now invoked as `runner(task_id)` so the stop closure marks the
  correct task. `runtime.send` gains an optional `should_stop` (default None →
  no polling); `adapter.send` threads it through.

### Notes

- **JSONL helpers** added to `transcript.py`: `parse_events`,
  `list_user_turn_points` (genuine user messages; excludes tool_result events
  + the create-probe), `find_sentinel_line`, `truncate_jsonl_before_line`,
  `files_written_in_events`.
- `/fork` and `/rewind` both return *"isn't available in this environment"* in
  headless stream-json — confirming these must be MCP tools operating on the
  JSONL, not `pair_invoke` passthroughs.
- Native `--fork-session` does NOT honor `CLAUDE_HOME`; like all claude.exe
  session storage it writes under the real `~/.claude/projects/`. Our path
  computation already matches that in production (CLAUDE_HOME unset).

### Smoke

`tests/smoke_v0100.py` — 15 functions, ~40 assertions (user-turn-point parsing,
after-context, sentinel finding, truncation + tail invariant, rewind_points /
rewind / fork tools with a mocked adapter, plus the stop mechanism: marker
honor/ignore/high-water/mark-task, epoch-marker write, idle no-op,
runner-receives-task_id). Plus two one-off **real** integration probes:
(1) actual `--fork-session` → our truncation → resume-after-truncate remembers
the codeword; (2) real runtime turn interrupted via `should_stop` from the
read-loop thread — returned at 2.3s instead of a 20s sleep, `error_during_execution`
ack, no deadlock. All 12 prior smoke files green.

## [0.9.11] — 2026-06-07

Read-only **terminal commands** you run yourself — no agent, no inference. This
is the answer to "can I inspect pairs without it costing a turn / flowing
through the agent's context." Investigated whether a Claude Code plugin or MCP
primitive could add a true client-side, model-free slash command (like the
built-in `/usage`): **it can't** — every plugin `/command` is a skill that
renders into a prompt and triggers a model turn, and every MCP prompt/resource
feeds the model too (verified against the MCP spec + Claude Code docs; the only
model-free path is a hooks block-hack with notice-style UX). So the clean
answer is terminal subcommands on the entry point we already ship.

### Added
- **`python -m claude_squared list`** — print all registered pairs (name,
  model, turns, last active, purpose). Pure read of
  `~/.claude/pairs/registry.json`.
- **`python -m claude_squared info <pair>`** — full config + stats for one pair,
  including a **zero-inference context fill %** computed from the session
  JSONL's last assistant-turn usage (reuses `_read_last_turn_context_fill`).
- **`python -m claude_squared context <pair>`** — just the context fill % for
  one pair (zero inference, from JSONL), with a compact-soon hint at ≥60%/≥85%.
- **`python -m claude_squared help` / `--help`** — lists all subcommands.
- README gains a **"Terminal commands"** section documenting these.

These three read on-disk state directly and **never involve the agent or cost
an inference**. The full categorized `/context` breakdown (the big table) is
still only via the MCP `pair_context` tool, which costs a small pair inference.

### Changed
- The `async_tasks` import (whose module load runs a dead-owner orphan sweep —
  a write side effect) was moved from `__main__`'s top level into `_cmd_wait`,
  so the new read-only `list` / `info` / `context` commands are genuinely
  side-effect-free. `wait` behavior is unchanged.
- Unknown subcommands now print usage and exit 64 instead of silently falling
  through to "run the server." The no-arg invocation (`python -m
  claude_squared`) still runs the MCP server — every host config depends on it.

### Smoke
`tests/smoke_v0911.py` — 11 functions, 30 assertions: list (empty + populated),
info (config, zero-inference context fill, not-found→2, no-arg→64), context
(fill %, ≥85% warning, no-turns, helper None case), plus an end-to-end
subprocess check (dispatch, `--help`, unknown→64). All 11 prior smoke files
green.

## [0.9.10] — 2026-06-05

Ultracode support. CLI 2.1.165 added an "Ultracode" mode — Anthropic's framing
is "xhigh effort + dynamic workflows for maximum thoroughness" — surfaced as
a session-level activation in the Desktop UI's effort menu. Users naturally
read it as a new `--effort` value and try `--effort ultracode`. **That's
wrong**: the CLI rejects `--effort ultracode` with
`"Warning: Unknown --effort value 'ultracode' — ignoring it..."`. The
canonical mechanism is `--settings '{"ultracode": true}'` (verified via
direct probe AND binary-string introspection: the relevant strings include
`"ultracode (xhigh effort plus standing dynamic-workflow orchestration) is
active for the session. Set per session via the 'ultracode' settings key
(--settings or apply_flag_settings)"` and the enum
`<low|medium|high|xhigh|max|ultracode|auto>` from a config schema where
`ultracode` is documented as a setting key, not a `--effort` flag value).

### Added

- **`PairSpec.ultracode: bool = False`** — new pinned-at-spawn field. When
  True, ``ClaudeAdapter._common_create_args`` appends
  `["--settings", '{"ultracode": true}']` to every spawn so the CLI
  activates Ultracode at the session level. Compatible with any explicit
  `effort` value — effort and ultracode are independent CLI fields
  (confirmed by the binary's internal data shape: `effortValue:_,ultracode:f`).
  Default False — purely additive, existing pairs unaffected.
- **`PairDefaults.ultracode: bool | None = None`** — defaults-file equivalent.
  Lets a user set `ultracode=True` as a per-user default so every fresh
  `pair_create` activates Ultracode without per-call args. None means "use
  the False hardcoded fallback."
- **`pair_create(ultracode=None)`** — new optional kwarg. Resolution order
  matches the other layerable fields: per-call wins over defaults file
  wins over the False hardcoded fallback.
- **`pair_update(ultracode=None)`** — mutate the flag on an existing pair.
  Listed as a Per-send field (next `pair_send` respawns the runtime so the
  `--settings` flag reflects the new value; eviction triggered by the
  `ultracode` key being in the change set).
- **`pair_settings_set(ultracode=None)`** — set/clear as a default. Not
  guarded as a foot-gun (unlike `bypassPermissions` and
  `allowed_invocations=[]`) — Ultracode doesn't reduce safety, it just biases
  pairs toward higher-effort, workflow-heavier behavior.
- **`pair_settings_get`** display now includes the `ultracode` line in the
  Writable defaults section.
- The `pair_create` headline response adds `, ultracode` after
  `permission_mode` when the flag is True (suppressed when False to avoid
  noise on the default path).

### Notes

- **Common pitfall to expect from users**: `effort="ultracode"` is NOT
  valid — the CLI rejects it. Docstring on the new kwarg + on `effort` in
  `pair_create` notes this. Detailed discovery story in HANDOFF's "Critical
  CLI behaviors we depend on" section.
- **Verification**: ran `claude --settings '{"ultracode": true}' --print
  --model haiku -p "Reply with exactly: pong"` against CLI 2.1.165 — the
  flag was silently accepted (no warning, no error). The opposite probe
  `claude --effort ultracode --print --model haiku -p "Reply with exactly:
  pong"` was rejected with the explicit "Unknown --effort value" warning.
- **`/effort` and `/workflows` slash commands are gated to interactive
  mode** (`"…isn't available in this environment."` in headless stream-json).
  Doesn't affect Ultracode activation — `--settings` works headlessly.

### Smoke

`tests/smoke_v0910.py` — 13 functions, 22 assertions:
- PairSpec / PairDefaults schema (field present, defaults False/None,
  round-trip through JSON, pre-v0.9.10 backward compatibility).
- Adapter wire-up (omits `--settings` when off, appends the exact JSON
  `{"ultracode": true}` when on, coexists with `effort`).
- Public API surface (signature checks for `pair_create`, `pair_update`,
  `pair_settings_set`), hardcoded defaults map, layering resolution.

All prior smoke files green.

## [0.9.9] — 2026-05-31

Ergonomics: the v0.7-era unique-prefix resolution in `pair_poll` was
asymmetric — `wait.py` and `python -m claude_squared wait` required the full
UUID. Copying the 8-char prefix from a `pair_status` listing into the
background watcher silently hit `exit 2` (not-found). Now aligned.

Also fixes a v0.9.8 miss: `_cmd_wait` (the `python -m claude_squared wait`
in-package equivalent of `wait.py`) was never brought up to v0.9.8 exit-code
parity. It still mapped every terminal failure to exit 1, missing the
4=orphan / 5=stopped / 6=crashed dispatch. Anyone hitting the fallback path
(when wait.py install fails at server startup) would silently get the
pre-v0.9.8 codes.

### Changed
- **`wait.py <arg>`** and **`python -m claude_squared wait <arg>`** now share
  `pair_poll`'s exact resolution ladder: exact task id → pair name → unique
  task-id prefix. Ambiguous prefix exits 2 with `"ambiguous: prefix 'X'
  matches N tasks: ..."` (showing up to 5 matches with `+M more` if longer).
  Don't retry an ambiguous prefix in the FS-race loop — adding files in 1s
  won't change multi-match to single-match. Empty prefix returns `[]` so we
  never accidentally match-all.
- The not-found message wording is now uniform across both watchers:
  `"not found: 'X' is not a task id, prefix, or pair name"`.
- Usage strings for both watchers updated to name all three resolution paths
  AND the full exit-code list including 4/5/6 (the v0.9.8 codes that the
  in-package usage message had never been updated for).

### Fixed
- **`_cmd_wait` v0.9.8 exit-code parity** (the miss). Now also returns
  `5` for `status="stopped"`, `4` for `ORPHANED: ` failures, and `6` for
  `CRASHED: ` failures — matching the standalone wait.py behavior shipped
  in v0.9.8. Pre-v0.9.9 fallback-path users would have seen every failure
  bucketed to `1` even when wait.py itself was distinguishing them.

### Smoke
`tests/smoke_v099.py` — 12 functions, 24 assertions:
- wait.py: unique prefix resolves · ambiguous exits 2 with clear message
  · exact id still works · pair name still works · clearer not-found message.
- `python -m claude_squared wait`: unique prefix · stopped→5 · CRASHED→6
  · ORPHANED→4 · generic failed→1 · ambiguous→2.
- Helper: `async_tasks.find_task_by_prefix` semantics.

All prior smoke files green (`smoke_v097` was updated to use a
wording-stable not-found substring since v0.9.9 refactored the message).

## [0.9.8] — 2026-05-31

Five bug-fix clusters from a real-workload report against v0.9.7. The two
biggest were diagnosed against on-disk evidence (4 failed `async/*.json` tasks
all between 10:21 and 10:54 minutes; 10 `compact_boundary` events in webdash's
JSONL across pair_compact `-32001` reports).

### Fixed

- **Idle evictor was killing legitimate long turns** (the source of every
  `failed: CLIError: pair runtime exited mid-turn (code ?)` report observed).
  `last_activity` was only bumped at send entry and result, so a turn lasting
  >10 min looked idle to the evictor and got tree-killed at the next 60s
  cycle. Two protections, belt-and-suspenders:
    1. `_evict_idle` now skips runtimes whose `_current_scope` is set
       (mid-turn). The scope is opened at send-stdin-write and cleared via
       a new outer `try/finally` that fires on every exit path — normal
       return, CLIError, CommandTimeout, any unhandled exception. Without
       the finally, a leaked scope would permanently protect a zombie
       runtime; with it, the signal is reliable.
    2. `_append_main_log_line` now bumps `last_activity` (in addition to
       `_last_log_activity_at`), so a turn producing log lines won't look
       idle even if the scope check were ever bypassed. Side benefit:
       `pair_runtimes` reports an accurate "last activity" mid-turn instead
       of a stale send-entry timestamp.
  **Behavior change**: a genuinely wedged turn (claude.exe stuck with no
  output) is no longer auto-rescued at 10 min. Use `hard_timeout_seconds`
  (None by default) or `pair_stop` for explicit recovery; `pair_status`
  still reports likely-hung at 120s+.

- **`pair_compact` hit host RPC -32001 timeout** even though the compact
  often DID land server-side (verified: 10 `compact_boundary` events in
  webdash's JSONL across the incidents). pair_compact now uses the same
  async-task machinery as `pair_send` (v0.7.1 pattern): graceful sync-cap
  degradation past the RPC-hold cap, work continues in the background,
  caller polls via `pair_poll(name)` or the Bash watcher. New parameter
  layout:
    - `timeout_seconds` (default 45s) is now your **stated patience** —
      the sync wait. Bounded by `CLAUDE_PAIR_SYNC_CAP_SECONDS`.
    - `compact_timeout_seconds` (default 600s) is the **hard ceiling** on
      the compact subprocess — the pre-v0.9.8 `timeout_seconds` semantic.
  `_build_compact_runner` parallels `_build_send_runner`. `AsyncTaskState.result`
  is widened to `SendResult | CompactResult | None` (Pydantic smart-union
  disambiguates via unique fields; pre-v0.9.8 task files deserialize
  unchanged). `pair_poll` dispatches the rendering via `isinstance` to a
  new `_fmt_compact_result` for CompactResult tasks.

- **`pair_status` falsely reported "runtime live in another MCP process"**
  for up to 120s after a local crash, because main.log mtime was still
  fresh from the last pre-crash log line and the in-process lock was no
  longer held. Three-part fix:
    1. **Local-corpse detection**: if our PairRuntime is still in the
       registry but its `.proc.returncode` is set, report it directly as
       "local corpse (claude.exe exited code X); next pair_send will
       respawn from JSONL." No more falling through to cross-process
       inference for a corpse we can identify directly.
    2. **Cross-process activity requires an in-flight task**: pre-v0.9.8
       the branch fired on any recent mtime — now also requires
       `list_running_task_ids_for_pair` to return non-empty.
    3. **Stale-mtime branch**: recent log activity + no inflight work +
       no live runtime is surfaced as "no runtime (cold; last log
       activity Xs ago, no in-flight work — likely a recent crash or
       eviction)" instead of the misleading "live elsewhere" message.

- **`CLIError "(code ?)"`** when the runtime exited mid-turn — root cause
  was a race between `is_alive()` returning False (line 881) and reading
  `self.proc.returncode` (line 887): a concurrent `stop()` could null
  `self.proc` between those two points (pre-v0.9.8 evictor path). Snapshot
  `self.proc` + `self._collect_stderr()` once, up front, before
  constructing the error. The error message now reads
  `(exit <code>)` when an exit code is available, or
  `(exit unknown — runtime cleaned up concurrently)` when it isn't.

- **`wait.py` conflated terminal states** behind a single exit code 1.
  Now distinct codes per state:
    - `0` done · `1` failed (work error) · `2` not-found · `3` timeout
    - `4` orphaned (MCP server died) · **`5` stopped (deliberate cancel
      via `pair_stop`)** · **`6` crashed (claude.exe died mid-turn)**
      · `64` usage
  The `stopped` branch is the genuine bug fix: pre-v0.9.8 `status="stopped"`
  fell through into the polling loop and silently timed out at 1800s
  (3). The `crashed` branch routes via a new `CRASHED: ` prefix on the
  runtime-exit `CLIError` message, parallel to the existing `ORPHANED: `
  prefix. `_format_task_error` preserves both prefixes bare so the
  on-disk error string starts at position 0 for wait.py's `startswith`
  dispatch.

### Added

- `_fmt_compact_result(r: CompactResult)` — formatter parallel to
  `_fmt_send_result`. Shows the pre→post token delta, retention %,
  duration, and trigger source. Used by `pair_poll` when the task's
  result is a CompactResult.
- `_build_compact_runner(name, steering_prompt, *, compact_timeout_seconds, ...)`
  — runner closure parallel to `_build_send_runner`. Holds the
  cross-process pair lock for the whole compact, evicts the warm runtime
  BEFORE invoking compact (compaction rewrites the session JSONL).
- `models.CompactResult` is now a valid type for `AsyncTaskState.result`.
- `CRASHED_ERROR_PREFIX` constant in `runtime.py` and `async_tasks.py`
  (mirrored bare in `_wait_script.py`). Used to distinguish "claude.exe
  died mid-turn" from generic work errors at the wait.py exit-code layer.
- `async_tasks._format_task_error(e)` — preserves supervision-class
  prefixes (ORPHANED/CRASHED) at position 0 of the stored error string;
  wraps other errors with the conventional `<TypeName>: <message>`.
- `pair_poll` now renders `CRASHED` failures distinctly from generic
  failures: "⚠ CRASHED (pair 'X') — the pair's claude.exe subprocess
  exited mid-turn. Partial state may have persisted in the JSONL; the
  runtime will respawn from the persisted session on the next pair_send."
- `pair_status` local-corpse branch: "local corpse (claude.exe exited
  code X ~Ys ago); next pair_send will respawn from JSONL."

### Notes

- **/context display semantics** (Bug 7 from the v0.9.7 batch report):
  the apparent "headline % doesn't match category sum" in
  `pair_context` output is an artifact of /context's own display —
  headline is cache-aware (what's actually re-sent each turn), categories
  show static loadout sizes (cache-blind). We pass `raw_markdown`
  through verbatim from /context; not actionable on our side. Documented
  in HANDOFF "Known caveats."
- **Pair PowerShell sandbox `$env:PATHEXT='.CPL'`** (Bug 6 from the
  same batch): we don't customize the pair subprocess environment
  (`runtime.start` passes no `env=` to Popen — inheritance only). The
  PATHEXT thing is claude.exe's own PowerShell sandbox initialization,
  not us. Documented in HANDOFF "Known caveats."

### Smoke

`tests/smoke_v098.py` — 15 test functions, 31 assertions:
- A: evictor mid-turn skip / non-mid-turn eviction / last_activity bump
- B: AsyncTaskState ↔ CompactResult round-trip · backward compat for
  SendResult · `_fmt_compact_result` · pair_poll polymorphic render
- C: pair_status local-corpse detection
- D: CRASHED_ERROR_PREFIX consistency · `_format_task_error` preserves
  prefixes · CLIError stringifies correctly with CRASHED prefix
- E: wait.py exit 5 (stopped) · exit 6 (CRASHED) · exit 1 (regression)
  · exit 4 (regression)
All v0.7-v0.9.7 smoke tests still green.

## [0.9.7] — 2026-05-30

Completes v0.9.6: the **background watcher now accepts a pair name too**, so the
entire async-handle hint is name-based and consistent (v0.9.6 only did
`pair_poll`).

### Added
- **`wait.py <pair_name>`** resolves to that pair's latest task (stdlib scan
  mirroring `latest_task_id_for_pair`), with a one-tick retry for the
  filesystem race right after task creation. Exact task ids still work
  unchanged. The same support was added to the `python -m claude_squared wait`
  fallback path (`__main__._cmd_wait`).

### Changed
- **The async-handle Bash-watcher command now uses the pair name** (e.g.
  `wait.py reviewer`) instead of the raw UUID — matching the `pair_poll` hints,
  so nothing in the hint requires copying a UUID. The exact task id is still
  printed on the `Async task:` line for targeting an older task explicitly.
- `wait.py` / `wait` not-found message and usage updated to mention pair names.

### Note
- Resolving a name targets the LATEST task for that pair (same semantics as
  `pair_poll`). For the auto-generated watcher this is always the just-started
  task. Pass the explicit task id to target an older one.

## [0.9.6] — 2026-05-30

Ergonomics: agents kept mistyping the UUID task_id when polling. Now you can
poll by the pair's NAME — which you always know — and the async handle steers
you there.

### Added
- **`pair_poll` accepts a pair name.** Resolution order: exact task_id → pair
  name (resolves to that pair's most-recently-started task) → unique task-id
  prefix. So `pair_poll("reviewer")` just works. The output names the concrete
  task it resolved to, so there's never a silent mismatch. Polling by name
  always targets the LATEST task for that pair — pass an explicit id for an
  older one. New helper `async_tasks.latest_task_id_for_pair`.
- The unknown-ref error now names both options ("No async task or pair named
  '…' — pass a pair name, a full task_id, or a unique id prefix").

### Changed
- **Async-handle poll hints now show the pair name** instead of the raw UUID —
  e.g. `pair_poll('reviewer')` — since that's the hard-to-mistype path. The
  Bash watcher line still uses the exact task id (it's pasted programmatically,
  not retyped). Backward-compatible: the helper falls back to the task id when
  no pair name is available.

### Backward compatibility
- Purely additive. Existing UUID and prefix polling are unchanged; the canonical
  task id is still a UUID (a pair has many tasks over its life, so the id can't
  *be* the name).

## [0.9.5] — 2026-05-30

Bug fix from live testing: a pair's async task was reported `failed` ("MCP server
died before completion") even though the work fully succeeded — the git commit
landed, files were written — and the watcher gave no notification for 47 minutes.

Root cause: the owning MCP server process was killed mid-turn (host watchdog on a
long, heavy, post-compaction turn). But the pair's `claude` subprocess runs in its
OWN process group, so it was orphaned and ran to completion — committing the work —
while the MCP layer lost the turn-completion event. The task then sat `running`
until a later server's startup sweep flatly marked it `failed`. So "failed"
conflated a supervision event with a work error, and detection was slow.

### Fixed
- **Orphaned tasks are now surfaced as a distinct supervision event, not a flat
  failure.** The orphan error carries an `ORPHANED: ` marker, and `pair_poll`
  renders "⚠ ORPHANED — NOT a work failure; the work may have completed" with
  recovery guidance (verify via `pair_transcript` + git/file state, then
  `pair_send` to resume), instead of "failed: ...".
- **Prompt orphan detection — no more waiting for a future server's sweep.** New
  `async_tasks.reap_orphan(task_id)` finalizes a `running` task whose `owner_pid`
  is confirmed dead, *on observation*; `pair_poll` calls it so a manual poll
  reflects reality immediately.
- **`wait.py` detects a dead owner directly** (stdlib PID-liveness check) and
  exits within one poll cycle with a new **exit code 4 (orphaned)**, instead of
  sitting at "running" until the 1800s timeout — the direct cause of the 47-minute
  silent wait. It also maps an already-swept `ORPHANED:` task to exit 4.

### Notes
- The MCP server's death itself is host-driven (watchdog/OOM/crash) and not
  preventable from our side — v0.9.5 is about detecting it promptly and reporting
  it honestly. Recovery is always `pair_send` to resume (the session JSONL
  persists). See HANDOFF "Orphaned-but-completed work".
- `wait.py` exit codes are now: 0=done, 1=failed (work error), 2=not-found,
  3=timeout, 4=orphaned, 64=usage.

## [0.9.4] — 2026-05-29

Bug fix from live testing: a pair created with `permission_mode="bypassPermissions"`
had an `AskUserQuestion` call blocked anyway, mislabeled as an auto-mode permission
denial, with the suggested bypass remedy inapplicable (already in bypass) — and the
~3 KB of report content the model composed inside the call was lost with the denial.

### Fixed
- **`AskUserQuestion` (and any headless-incompatible tool) is now stripped from
  every pair's toolset at spawn** via `--disallowed-tools`. A headless
  `claude --print` pair has no interactive UI to render `AskUserQuestion`, so the
  CLI denied it regardless of `permission_mode` (even `bypassPermissions`) — and
  whatever the model composed inside the call (questions, options, prose) was
  dropped with the denied call instead of surfacing as assistant text. With the
  tool removed, the model puts clarifying questions in its plain-text reply, which
  routes back to the orchestrator intact. New shared constant
  `models.HEADLESS_INCOMPATIBLE_TOOLS` is the single source of truth, used by both
  the spawn-time disallow list and the handoff formatter. (A pair is addressable
  only by its orchestrator, so it should never have `AskUserQuestion` — same as
  teammates/sub-agents.)
- **Permission-handoff message is now mode-aware and tool-aware.** It previously
  hardcoded "blocked by auto-mode" regardless of the pair's actual
  `permission_mode`, and always recommended retrying with `bypassPermissions` —
  useless when the pair was already in that mode. Now it reports the actual
  `permission_mode`, and partitions denials: headless-incompatible tools get a
  structural remedy ("cannot run headless; bypassPermissions will NOT help;
  re-request the content as plain text"), while genuine permission denials get the
  bypass remedy. Mixed denials get both.

### Note
- The spawn-time fix is pinned at session start, so it only applies to NEWLY
  created pairs. An existing pair needs `pair_clear` (or `pair_forget` +
  `pair_create`) to pick up the stripped toolset.

## [0.9.3] — 2026-05-29

Cleanup pass prompted by the Opus 4.8 release. **No urgent fix was needed** —
the model-alias passthrough auto-adapted to 4.8 the moment the CLI updated
(`--model opus` → `claude-opus-4-8`), validating the "don't hardcode versions"
design. These are the quality improvements surfaced while investigating.

### Changed
- **Hardened `match-parent` detection.** The MCP server's
  `CLAUDE_CODE_SESSION_ID` is frozen at spawn, so it goes stale whenever the
  server outlives the Claude session that launched it — and the exact-session
  JSONL lookup then silently fell back to the `opus` alias. New ladder adds a
  recency fallback: when the env-var session isn't found, detect the live
  parent from the **newest non-pair JSONL in the same cwd** modified within
  45s. Registered pair sessions are excluded (no feedback loop); concurrent
  sessions (multiple recent JSONLs) are treated as ambiguous and fall back to
  `opus` with an explicit message naming why. The transparency message now
  honestly reports a stale/unset env var and points at `parent_model=` as the
  reliable escape hatch.
- **1M context-window fallback.** `adapters/claude.py` previously defaulted to
  200k when the CLI didn't report a `contextWindow`. Now infers 1,000,000 for
  model names containing `1m` before that fallback — keeps the context-fill %
  honest on million-context pairs. (The current CLI reports the window
  correctly for Opus 4.8 1M; this is defensive for models that don't.)

### Fixed (docs)
- **Effort-default documentation accuracy.** The `pair_create` docstring and the
  `_HARDCODED_DEFAULTS` comment implied the default effort was `xhigh` / "derived
  from model", but the plain-model path intentionally leaves effort unset (omits
  `--effort`, letting the CLI apply its own per-model default). Corrected both —
  and noted this is the more future-proof behavior: a default pair never asserts
  an effort token that a future CLI might rename (e.g. the "Extra" relabeling of
  `xhigh` observed in newer menus — still `xhigh` as the flag value as of CLI
  2.1.156, confirmed via probe).

### Notes
- Confirmed `--effort extra` is rejected by CLI 2.1.156; the valid set remains
  `low, medium, high, xhigh, max`. "Extra" is a display label only. No effort
  code change made; widening the `EffortLevel` type is held as a documented
  watchpoint until/unless the flag value actually renames.

## [0.9.2] — 2026-05-27

### Added
- **`pair_poll(task_id, wait_seconds=N)`** — block-poll mode. When
  `wait_seconds > 0`, the call blocks up to N seconds for the task to reach a
  terminal state (done/failed/stopped) before returning. Uses an in-process
  threading.Event for instant wakeup the moment the task transitions — no
  internal polling, no wasted cycles. Capped at `CLAUDE_PAIR_SYNC_CAP_SECONDS`
  (default 45s) since the host's RPC timeout caps how long we can hold the
  call open. Intended for hosts without background Bash (e.g. Claude Cowork)
  where the documented "fire wait.py via Bash" pattern isn't available —
  block-polling beats spam-polling every few seconds.

### Changed
- **Async-handle Tip trimmed** from ~60 words to ~20. Old version was a
  multi-clause paragraph explaining Microsoft Store stub edge cases; new
  version just says "Bash watcher = hands-off notification. No background
  Bash (e.g. Cowork)? Use pair_poll(wait_seconds=N) to avoid spam-polling."
- **Sync-cap degradation message** now mentions `CLAUDE_PAIR_SYNC_CAP_SECONDS`
  by name (so users know the cap is tunable), shows the remaining patience
  budget explicitly, and recommends the new `pair_poll(wait_seconds=N)`
  syntax to wait the rest.

## [0.9.1] — 2026-05-27

### Fixed
- **`pair_send_async`'s `timeout_seconds` parameter renamed to
  `hard_timeout_seconds`** (breaking API change). The old name shared the
  spelling of `pair_send.timeout_seconds` but with the opposite semantics:
  in `pair_send` it's the agent's stated patience (work continues regardless);
  in `pair_send_async` it was always the hard auto-kill ceiling. Caused real
  user failures — a session passed `timeout_seconds=5` to `pair_send_async`
  thinking it was patience, the underlying claude operation got killed at 5s,
  and the misleading error message ("Increase timeout_seconds, or use
  pair_send_async to fire-and-forget") sent them looking for a `pair_poll`
  bug. Now matches `pair_send.hard_timeout_seconds` naming.
- **`CommandTimeout` error message rewritten** to be specific about what
  happened ("auto-killed after Xs by the hard_timeout_seconds ceiling") and
  give concrete recovery steps ("re-fire with a larger value, or omit it
  entirely — None means no ceiling, recommended for most uses").
- **`pair_send_async` docstring** now warns explicitly that
  `hard_timeout_seconds` is NOT your patience and that the default `None`
  (no ceiling) is almost always what you want — long Opus + sub-agent runs
  can legitimately take 30+ minutes.

## [0.9.0] — 2026-05-14

First public release. Project rebranded from `claude-pair-mcp` to
`claude-squared`. Internal versions 0.1 through 0.8.x preceded this; the
notable user-facing changes since v0.8.0 are listed below. See the project
history (further down) for the abbreviated pre-public arc.

### Added
- **Project name**: `claude-squared`. Python package: `claude_squared`. MCP
  server registration: `claude-squared`. Tool function names unchanged
  (`pair_create`, `pair_send`, …) — the noun is "pair", the brand is
  "claude-squared".
- **Per-pair invocation allow-list** (`PairSpec.allowed_invocations`): server-side
  safety rail on `pair_invoke`. `None` = allow all (backward compat); `[]` =
  explicit lockdown (deny all); list of `fnmatch` glob patterns = allow if any
  matches. Mutable via `pair_update` without runtime eviction. Foot-gun guard
  refuses `[]` as a global default in `pair_settings_set`. `pair_actions` marks
  each available skill ✓/✗ when an allow-list is set.
- **User-configurable defaults** (`pair_settings_get` / `pair_settings_set` /
  `pair_settings_reset`): writable defaults for `model`, `effort`,
  `permission_mode`, `persistent`, `extra_dirs`, `allowed_invocations`. Stored
  at `~/.claude/pairs/defaults.json`, filelock-protected.
- **Match-parent model detection** (`pair_create(model="match-parent")`):
  detects the calling Claude Code session's model from the session JSONL.
  Falls back to `opus` if detection fails.
- **Per-model effort coercion** (`models.coerce_effort_for_model`): Sonnet
  xhigh/max → high, Haiku any → None, with a transparency message in the
  response.
- **Standalone wait script** (`~/.claude/pairs/wait.py`): stdlib-only async-task
  waiter. Installed by the MCP server on startup. Lets the agent's `Bash`
  watcher work regardless of whether `claude_squared` is importable from the
  agent's PATH-resolved Python (Desktop installs in particular).
- **Encoding consolidation** (`cli_paths.encode_cwd_for_project`): single
  source for the `/[^a-zA-Z0-9]/g → "-"` regex used to compute
  `~/.claude/projects/<encoded-cwd>/<session>.jsonl` paths. Three call sites
  (`adapters/claude.py`, `runtime.py`, `server.py`) now import from this
  module — eliminates the drift risk that existed when each maintained its
  own copy of the regex.
- **`pair_update` runtime hint**: when `allowed_tools` / `system_prompt_append`
  / `mcp_whitelist` change, the response now includes a clear note that the
  change is pinned to the existing session and won't take effect until
  `pair_clear` rotates the session_id.

### Changed
- **Async-handle Bash command** uses `sys.executable` (the MCP server's own
  Python) + `shlex.quote`, instead of bare `python`. Avoids the Microsoft
  Store Python stub failure on Windows hosts and survives spaces in install
  paths.
- **Tool docstring trim**: the heaviest docstrings (`pair_create`, `pair_send`,
  `pair_send_async`, `pair_update`, `pair_settings_set`) deduplicated and the
  long agent-pedagogy sections (async handles, mid-flight semantics) moved to
  README. ~3.5k token savings off the loaded MCP cost.
- **Verbose responses** for `pair_create` and `pair_update` now include
  `transparency_msgs` (effort coercions, auto-resets, mid-flight notes)
  alongside the spec, so JSON consumers see the same signals as text-mode
  agents.
- **Cross-platform install dir** in the build script: Windows
  `~/AppData/Roaming/Claude/Claude Extensions/`, macOS
  `~/Library/Application Support/Claude/Claude Extensions/`, Linux
  `~/.config/Claude/Claude Extensions/`.
- **Logo refresh**: 256×256 PNG, optimized to 86 KB.

### Fixed
- **Catastrophic lockdown bypass** (v0.8.2): `_coerce_to_str_list` collapsed
  `[]` → `None` via `return out or None`, defeating the `allowed_invocations`
  lockdown intent across `pair_settings_set`, `pair_create`, and `pair_update`.
  A "lockdown" pair could invoke `/init` successfully because the allow-list
  had silently become `None` (allow-all). Fixed via new `preserve_empty=True`
  parameter; wired into the 3 allow-list call sites only.
- **Verbose-msg drop** in `pair_create` / `pair_update`: `verbose=True`
  returned only the persisted spec JSON, dropping `transparency_msgs` so JSON
  consumers got silent state changes (effort coerced from xhigh → high without
  explanation). Fixed via new `_verbose_dump_with_msgs(spec, msgs)` helper.
- **`compaction-prompt` skill coupling**: removed all references to the
  private `compaction-prompt` skill from `pair_compact` and the context
  warning text. Substantive guidance inlined.

## Project history (pre-public, abridged)

The project went through 25+ internal iterations before the public release.
The abbreviated arc:

- **v0.1**: initial scaffold; basic `pair_create` / `pair_send` / `pair_forget`;
  one-shot subprocess per send.
- **v0.3**: persistent stream-json runtime per pair (~60% perf win on warm
  sends); `pair_persist`, `pair_runtimes`.
- **v0.4–v0.6**: per-pair log folder, sub-agent extraction (one-shot),
  sequential `[T-N]` tool_use tags + persistent index files, `pair_tool_detail`.
- **v0.7.x**: defensive list-parser; cross-process `_PairLock`; sync→async
  graceful degradation (`pair_send` returns a still-running handle on timeout
  instead of blocking the host RPC); `pair_stop` / `pair_status` /
  `pair_invoke` / `pair_compact` / `pair_context` polish; decoupled
  `timeout_seconds` (agent's stated patience) from `CLAUDE_PAIR_SYNC_CAP_SECONDS`
  (server's RPC-hold cap).
- **v0.8.0**: user-configurable defaults; match-parent; cross-platform
  install; personalization scrub for fork-friendliness.
- **v0.8.1**: invocation allow-list; encoding consolidation;
  `compaction-prompt` skill decoupling.
- **v0.8.2**: lockdown-bypass bug fix; manifest scrub.
- **v0.9.0**: project rename + token trim + standalone wait.py + this changelog.
