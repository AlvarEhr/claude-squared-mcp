# Pairs pane and restart recovery: maintainer notes

## Validation evidence

- **2026-10-26, main-session live probe:** Desktop's Claude Code CLI **2.1.308**
  kept the session ID on `--resume`; a SessionStart `asyncRewake` hook woke the
  idle stream-json manager. This was reported by the main session after running
  `tests/smoke_live_sessionstart.py`, not run by the implementer. No inference is
  needed for plugin validation/testing. The maintainer then confirmed the pane
  loads and works in Desktop; screenshots of it motivated the layout round below.
- Quench found an approximately 80 MiB snapshot read from ten completed task
  files. The reader now caps reads before opening oversized files and filters
  old history by mtime. The regression uses ten 8 MiB historical task files plus
  a recent oversized file, and checks that none is opened.
- Quench reproduced duplicate recovery wakes by holding a Windows watch file
  open. A regression now holds a real handle without delete sharing, completes
  the watch, and verifies both SessionStart and pair_poll recovery are silent.
- **2026-10-29, manager observation:** a Desktop restart at 14:14 removed the old
  auto-watch hook; a later send armed a new one. This is one observed restart,
  not proof every host kills every hook. Newly published records carry the
  native Claude ancestor's PID/birth time when discoverable. Normal/recovered
  wait sleeps check it at least every 250 ms; death/reuse exits quietly, keeps
  the record, and releases the kernel owner lock. Recovery can recognize such
  a live-hook/dead-host record and allow the old owner time to release it.
  Legacy records and unidentified ancestry retain PID-only behavior. Tests use
  only their own fixture host/hook PIDs, never image-name process control.
- **2026-10-29, manager live probe:** `--immediate` passed with Desktop's CLI
  **2.1.308**, waking in **5.39 seconds** with no user message after resume.
  The probe uses a completed-work fixture before
  resume and writes zero user messages after resume. It records launch/input
  count and requires WOKEN within `--wake-seconds` (30 by default). This result
  was reported by the manager, not run by the implementer. In the Desktop
  real-MCP check, verify `host_pid` is the session CLI, not the Desktop app.

## Snapshot contract

`read_pairs.py` accepts the home in argv and `{session, all, expanded, cache}`
on stdin. It writes a snapshot and a compact task-summary cache to stdout. The
mod keeps the cache in memory; the reader never writes pair state. Cache keys
include string-encoded nanosecond mtimes (JavaScript numbers lose precision).

The reader reuses the installed wait.py's merged view/PID checks, but supplies
a bounded task set and bounded JSON reads. Limits live beside the reader:

| Limit | Value |
| --- | --- |
| Recent task window | 2 hours (also the recent-completion group) |
| Supplemental task scan | 150 ms elapsed budget; POSIX additionally caps at 50,000 entries |
| Candidate tasks | 128, with activity-referenced / previously running IDs eligible regardless of age |
| Task file | 64 KiB; size checked before opening |
| Other JSON file | 128 KiB; watch/receipt 8 KiB; registry 2 MiB |
| Combined JSON I/O | 4 MiB and 128 file reads per refresh |
| Detailed pairs | 64; registry-only/omitted-detail rows remain visible beyond that |
| Priority metadata | Stat-only activity scan: 2,048 total entries/directories, at most 16 entries per pair |
| Watch discovery | Newest 24 records; overflow is reported |
| Initial task reads | At most 48 uncached task files, reserving 32 remaining file slots for activity; references share the global limits |
| Cross-refresh task cache | 256 KiB of metadata; no prompt/result bodies |
| Log detail (0.4.0) | Expanded, selected rows only: main.log read backward in 256 KiB chunks, stopping at 6 turn starts, 1 MiB or the file start (real busy logs: 1–3 chunks, ~20–90 ms). One read feeds the conversation, tool activity and the sub-agent list (before: 8 KiB + a separate 256 KiB). Counted as `io.log_bytes`, outside the 4 MiB JSON budget, with its own 3 MiB total per refresh (`LOG_TOTAL`: three rows at the full 1 MiB, 6–12 typical rows; about 30 ms of parsing per 256 KiB). A row whose read the total cuts short keeps its latest reply (in a turn of its own) and gets "Collapse another expanded row to load these details." The output counts toward the 1 MiB detail cap. Output: ≤80 conversation items (text ≤2,000 chars), ≤60 tool lines (≤4,000 chars) |
| Reply detail | Latest selected task's full response within its 64 KiB file cap, sent once (the conversation's latest-reply item carries no text); initial display 12 lines |
| Combined detail output | 1 MiB per snapshot |
| Current turn (v0.24) | Every busy/queued row: one task-file read for the turn's message (or the last send for a self-woken turn), up to 3 for queued previews; within the shared budgets; messages over 64 KiB show none |
| Transcript | Explicit open/page only, read backwards from the end in 64 KiB chunks on record boundaries; a page stops at 10 messages, 64 KiB of text, 2 MiB scanned or the file start; an oversized record gets up to 4 MiB more to find its start, then a head preview; message text 8,000 chars; no restore/decompression |

Only matching session watches select pairs in the default view. All-pairs mode
lists registry pairs, plus non-registry pairs with busy/recent completion evidence;
old forgotten activity directories do not create idle or budget-skipped rows.
A stat-only activity pass identifies likely live owner files; their turn,
background and wake records are read before async discovery and supply primary
busy evidence and task references. The async scan supplements this, using cached
Windows DirEntry mtimes (POSIX pays for stat) to skip old payloads before opening.
The 10,000-old-file regression finds a late-alphabet running task both with and
without activity references, keeps all other rows idle, and opens no old JSON.
Another regression times out the supplement and still finds the referenced turn.
Old idle rows come directly from the registry and keep idle
status when their per-pair scan is complete, even if unrelated task history hit
a limit. Missing/incomplete discovery remains unknown; skipped detail alone
does not change known status. The 60-pair
regression puts the busy pair alphabetically last and verifies full detail with
no idle activity reads. A separate exhausted-budget fixture retains all 70 names.
Filtering precedes activity JSON and log reads. Expanded rows read latest finished/current task payloads within the same
byte/file budget. Activity-referenced previous completed tasks remain eligible
even beyond the two-hour scan window. Old-history omissions alone do not alter
idle status. Any exhausted scan/read/detail budget produces a notice; rows that
cannot be read stay compact and explicitly marked, including idle candidates
whose task discovery was incomplete. Other notes are gated on known affected
working/recent rows.
An old queued task without an activity reference or cached running summary may
be omitted; use pair_status/pair_poll when completeness matters.

The view puts busy pairs first, then attention/watched rows, recent completions
(newest first), and a collapsed compact Idle group. Desktop's element table has
no Progress/Meter, but supports percentage-width Boxes with background colours;
these draw height-1 context bars, with text bars only on terminal. The header
places percent used left and k/M counts (at most one decimal) right. No ring or
rounded-corner prop is available, so a filling-circle glyph beside the name
also shows level. Both use blue below 80% of the shared alert_at, yellow from
80%, and red at/above it; no independent compaction threshold is guessed.
The widget has no category breakdown or footer. Compact Idle rows keep only the
indicator/counts; unknown fill has muted text and no bar. Idle Claude fallback
reads already-budgeted activity/SendResult context,
excluding known pre-compaction reports; it never uses cumulative result usage.
Completion timestamps/outcomes come from activity history and task summaries,
not log usage markers. Failed task supervision prefixes distinguish orphaned
and crashed from ordinary failed/stopped outcomes. These show attention status
and No reply labels; error strings are never substituted for model replies.
Successful replies quoting such prefixes remain replies.

The 2026-10-29 screenshot's one-hour discrepancy came from naive UTC task times
being passed straight to JavaScript Date (which treated them as local), while
the header had an aware timestamp. Task reply times now normalize to aware UTC;
the shared UI formatter also recognizes naive UTC and uses the real local zone
per timestamp. Mod tests exercise Europe's 2026-10-25 DST transition explicitly.

Expanded log detail skips bookkeeping markers and keeps physical file order,
never sorting HH:MM:SS labels (0.4.0 reads a longer tail; see Conversation). A warm-cache regression appends lower clock
times from a newer day and checks their physical order. The reader already used
physical tails before this report; the UI now discards cached detail when a
requested refresh returns none, or the row's outcome/status/completion changes.

Task state has owner_pid but no manager-session identifier. Without watches,
PID alone cannot safely supply the requested session fallback, so Waiting on
offers All and auto-watch setup guidance. No extra process inspection or
transcript scan was added. Hidden idle groups request no log detail.

Model labels retain slug versions. Floating aliases use same-family IDs from
already-read reported-window metadata (matching model_key) or bounded task
SendResult.model_used, newest report first. This is last-observed resolution,
not a query of the provider's current alias mapping. Explicit versioned registry
IDs stay authoritative; a different family's old turn cannot resolve an alias.

The five-second timer asks `$.ui.panes()` about placement and visibility before
launching a Python reader. Clicks update cached view/expansion state, then enqueue
a background refresh; More controls only reveal cached lines. One reader at a
time covers both snapshots and explicit transcript pages. Per-scope snapshots
preserve the last view when toggling; expanded detail is retained separately from
the task-summary cache. Hidden tabs and unplaced panes perform no filesystem
refresh. Close/clear cancels pending timers and invalidates in-flight results.

`ProcessSpawnRequest.input` in the copied 2.1.308 API is a single string followed
by closed stdin. There is no stdin writer, so a long-lived request/response
reader cannot be implemented with that API. One-shot `process.run` remains;
refresh is never awaited by an input handler. A deferred-reader mod regression
holds the process result indefinitely while switching views and expanding/
collapsing rows, and asserts no overlapping launches.

2026-10-26 local timing (`.venv/Scripts/python-direct.exe -B
scripts/benchmark_pairs_pane.py`, isolated 45-pair fixture, seven subprocess
samples): median 153.03 ms before, 126.83 ms after; warm I/O unchanged at 11,285
bytes / 46 files. Treat the small per-call difference as measurement noise.
The interval cuts scheduled launches from 30 to 12/minute (60%); clicks do not
await those reads. These are offline reader timings, not Desktop frame timings.

Transcript lookup is explicit only: Claude's home/projects/cwd/session path,
or Codex's indexed thread path from the state database. While a `-wal`
file exists it is opened `mode=ro` (as the server does), so a thread made
since the last checkpoint, or a rollout path changed in the WAL, is found;
otherwise, or if that fails, `mode=ro&immutable=1`, which creates no files
(0.4.1; before, immutable mode alone missed such threads). A checkpointed
WAL-database regression asserts no files appear in the source directory.
No recursive
rollout search or model call. Missing/compressed files have visible
explanations. Since v0.24 the transcript opens at the end: the request is
`{transcript: {pair, end}}` (end null = Latest), and the answer carries `start`,
`end`, `size`, `older` (start, or null at the file start) and `newer`. The
2026-12-04 diagnosis found the old forward pages useless on real files: page 1
was the creation probe, the newest message 29–60 pages in, and 7–15 pages empty
(tool records only). Pages cover user/assistant text; tool and metadata records
are skipped without counting toward the page. The CLI's `api-request-blob`
rows repeat the request: assistant-role ones are copies of the reply just
written (all 22 seen on four busy pairs on 2026-12-13 were) and are skipped;
user-role ones are harness text and show as notifications, unless they carry
a peer message (0.4.1; before, the newest reply showed twice, the copy
undated). A Latest page also returns `activity: {at, tools}`: the newest
timestamp of any record read for the page, and the tool calls (capped at 100;
the mod shows 99+) newer than its newest message, with no extra reads. Older
pages return null. `activity.status` comes from `current_turn` (the
snapshot's own status for one pair), which adds about 0.2 s to a Latest read.
The mod draws `working · N tool calls since · last activity HH:MM` above the
newest message only while the pair is busy. A stopped, failed, crashed or
orphaned pair shows that word instead, and an idle or unknown one shows no
word. `_activity` stops parsing once the newest message is passed or the
count is at its cap. A tool call is recognised by the first `"content":`
after the assistant `role`; real rows put `"model"` and `"id"` before `role`. The 2026-12-13 "transcript is
stale" report found the paths current (registry read on every request,
correct after `pair_clear` and a cwd move) and no partial-line loss. What
looked stale was a busy pair's tool-only stretch past its newest message,
which this line now shows. Opening a transcript and Older / Newer / Latest
also call `$.ui.scroll({in: 'pairs', to: 'start'})`, because the engine keeps
the pane's scroll offset across a redraw and the newest message could sit
above the window. The test kit has no `ui.scroll`, so that call is
unverified; the 5 s follow never scrolls. A trailing partial line at EOF
(still being written) is excluded. A record larger than a chunk is located and
shown as a head preview with a size note. If its start can't be found within
the extra 4 MiB, the page says so and Older continues from where the scan
stopped. User rows that are injected (any leading `<tag>` such as
`<task-notification>` or `<system-reminder>`, "Another Claude session sent a
message", "[Request interrupted", "Caveat:", `isMeta`) are role
`notification`. The mod keeps its own Newer stack, because `newer` is only
`end < size`. Pages are drawn newest first (the reader's oldest-first lines
reversed). 0.3.0 drew them oldest first, so the newest message sat out of
view at the bottom of the page. The newest-first order was chosen over a
`$.ui.scroll` to the end, which would have needed care not to yank a reader
on every refresh. Log timestamps are already local (runtime.py's
datetime.now); ISO reply/transcript times are formatted locally in the mod.

Recovery and pane skip watch JSON older than the seven-day hook timeout by
mtime before opening it; recovery best-effort removes those expired records
and their receipts, while the pane never writes. Recovery retries registry
reads three times (also under the gate), retries publication PermissionError,
queues a result even for worker BaseException, and names cancelled unfinished
waits in the first wake. The offline runner now includes plugin validate/test
when the CLI is available, otherwise reports a clean skip.
Recovery scans this session's records before reading the registry; no recoverable
records or a missing registry is silent. Corrupt registries only warn when work
needs recovery. Host birth-time comparison uses wait.py's one-sided
`_AV_START_TOLERANCE_S` rule, tolerating small/negative Linux btime shifts rather
than exiting a live hook on a wall-clock adjustment.

## Watch retirement

Watch ownership is serialized by the existing `(session, pair)` gate and owner
locks. On an outcome, the hook atomically publishes and flushes a separate
`<watch-key>.done` receipt **before** trying to unlink the watch JSON. The
receipt identifies `hook_pid` and `started_at`, so it does not suppress a later
watch of the same pair. Windows readers holding the JSON may block replacement
and deletion of that file; they do not block this independent receipt.

Recovery and pane readers exclude matching terminal receipts even if the JSON
remains. Successful cleanup removes both files; failed cleanup retains the
receipt. Interrupted/cancelled waits do not retire their records. If completion
cannot be persisted at all, the hook reports that failure instead of promising
duplicate suppression. This is not a delivery-acknowledgement protocol: a host
can still die between retirement and receipt of the wake.

## Working-on and controls (v0.24)

The 2026-12-04 diagnosis on real data: 72% of 900 tasks since 11-27 were
self-woken, so "oldest running task, first line" mostly showed boilerplate,
the original brief of a steered turn, or a queued send not yet delivered. The
reader now keys every busy row's `turn` off the activity file's open turn
(newest `started_at` across owners). With no open turn it falls back to the
newest executing task. A send shows its message (2,000 chars). A self-woken
turn shows the `background_finished` entries that ended by its start (+2 s).
It prefers entries with `outlived_turn`, the ones that wake a turn. The files
don't mark a sub-agent's no-wake tasks, because `wakes=False` only suppresses
the wake, so those can't be filtered. It also shows the last non-queued send
that started by the turn's start. The window's opener (`window_task_id`) wins
when the newest send isn't summarized, which happens when its task file is
over 64 KiB with brief plus reply; its message is then null. `steer_count` and
`last_steer` come from the turn. `queued` lists up to three undelivered sends.
A view busy *only* because of queued tasks (no turn, background, live wake or
detached handoff) is status `queued`. `reply_interim` comes from the matching
`window_turns` entry. Nullable fields are pinned by
`test_malformed_activity_and_task_fields_keep_their_types`, and the mod draws
null/empty text as "(message not readable)".

The server logs `[send <task id>] <preview>` once a send is delivered:
- warm runtime: after the stdin write, inside the turn's range;
- Codex: after the child spawned, as the range's first line;
- one-shot override: after the `--print` process ran, so it shows only when
  that turn ends. From 0.26 it is stamped with that write time and its body
  starts `(one-shot, started HH:MM:SS)`; before 0.26 it was stamped with the
  start time.

A failed delivery writes no line. `[steer <uuid>]` lines are flattened to one
line and capped at 2,000 chars (a send at 300), well inside the pane's
log window. Both pass through `runtime._log_preview`, which rewrites a
trailing `===` so it can't end a turn slice. The pane parses both lines and
the `=== SELF-WOKEN TURN (` marker, which `tail()` now keeps. A line longer
than the tail window would be the cut first line and leave the list blank,
so `tail()` keeps its end (2,000 chars) behind the line's head when the
head starts within 64 KiB.

`{current: {pair}}` (plus the snapshot's `cache`) runs the snapshot with
`only=<pair>`. It applies the same busy/queued rules but reads only that pair's
activity. Unreferenced task files are attributed by their cached summary or
their first 512 bytes (`pair_name`). Measured 2026-12-04 on a 31-pair fixture:
63 files / 136 KB / 756 ms before, 3 files / 5.4 KB / 16 ms with the cache.

Controls write only through `$.mcp.call("pair", …)` on the session's own
server. There is no clear, forget, rewind, force/hard stop, drain_queue,
override or cwd. Queued-send Edit/Cancel (0.4.0) use `pair_queue`; see the
section at the end.
- **Send** sends `pair_send_async {name, message: prefix + text, steer: true}`
  with the prefix `[From the user via the Pairs pane, not your manager] `.
  Empty text is refused client-side; a second submit while one is in flight is
  ignored (Input/Button have no `disabled` prop in 2.1.335). The pane parses
  the reply and shows the outcome with the task id (first 8 chars):
  - steered: "Follow-up written to the running Claude turn";
  - queued: "Not steered: <reason>. Instead it was queued as a normal send".

  tests/test_steer.py pins both phrases. A queued send's reason is shortened
  (`shortReason`): "pair idle", "self-woken turn", "busy with a send it cannot join",
  "Codex", "first turn", "turn being stopped", "follow-up limit reached" or
  "runtime gone", else its first clause. Two server reasons cover several
  cases ("no send from this MCP server is running": idle, self-woken, or a send
  this server did not start; "no warm runtime": cold, or another session's).
  The card's last snapshot (turn kind, busy, queued) picks the case: a send
  it can't join, another kind of turn ("pair busy"), no turn while background
  work runs ("between turns, background running"), or sends already waiting
  ("behind queued sends"). The server's "auto-watch hook armed" is not shown:
  the pane prints its own line (the hook does fire for pane sends, verified
  live 2026-12-05). A success
  closes the box (the only reliable way to clear an Input); a failure keeps
  the text.
- **Queue after this turn** (0.4.0), shown only while the card's last
  snapshot is busy and never in queued-send Edit mode, sends the same
  prefixed text with `steer: false`. That queues on every server version (the
  server's `steer` default becomes "auto"). It shares Send's path:
  `sendMessage(…, steer)`, the empty-text refusal, the one-call-per-pair
  guard and the epoch rule. Buttons get no text of their own, so the Input's
  `onInput` keeps what is typed per pair. The line reads "Queued after the
  current turn as task <8>". The note says the user chose to queue it, with
  the pair_poll and auto-watch hints. A click after the pair went idle just
  queues, which delivers at once.
- **Interrupt** is `pair_stop {name}` only. The first click arms it for 3 s and
  remembers the turn key (task_id + started_at) and its steer count. The
  second click re-runs `current` and aborts if the pair isn't busy or the key
  changed, because pair_stop names no task. If the steer count grew (a pane
  steer lands before the card refreshes), it re-arms with the steer warning
  instead of stopping. The files can't show whether the CLI took a steer in,
  and an unconsumed one makes the soft stop a hard stop
  (`runtime._stop_for_steer`). The confirm also states that an interrupt not
  acknowledged within 3 s escalates server-side, and that on Codex the stop
  kills the exec (the thread stays). Sends and interrupts request a refresh.
- **Notes**: after a successful send or interrupt, a `type: "user"`
  `$.session.append` row tells the manager. A steer says it joined the
  manager's task and any watch on that task still applies. A queued send gives
  the full reason and the `pair_poll`, and says the auto-watch hook reports
  the reply if this session has one. The model reads
  the note at its next request, and it never starts a turn. Closing the pane
  mid-call still delivers it; a session end (clear/resume) meanwhile drops it.

Verified live 2026-12-05 (Desktop, pane 0.3.0): a pane
`$.mcp.call("pair", "pair_send_async", …)` does fire the session's PostToolUse
auto-watch hook, and the hook reported the pane-sent task's reply to the
manager. The 0.3.0 design had expected `mcp.call` to bypass `tool.call` hooks,
which is why its note said "No watch armed".

## Conversation (0.4.0)

The maintainer's redesign, 2026-12-11. Before it, Details showed the latest reply, the
sub-agent list and "Activity": the last 8 main.log lines of every kind. On a
busy pair about three quarters of those were `[sub-agent …]` lines (a 3 MB
slice of one real log: 13,700 sub-agent lines against 426 `[text]`).

`read_pairs.log_window` reads the expanded row's main.log once (limits in the
table above) and three consumers share the text:
- `own_logs` → `detail.logs`, the Tool activity section: the pair's own lines
  only. It drops every line labelled `[sub-agent]` / `[sub-agent #N]`, the
  conversation kinds, every `===` line, and two noise lines: the
  "Async agent launched" return and `[background launch: agent]`. Launch lines
  stay (clicking one focuses the sub-agent). A new entry starts only at a
  stamp, `[T-n] `, a known kind label or a DATE marker, so `[1/3]` or a
  markdown link inside a result stays in its entry. Entries the server cuts
  before writing get that cut as a budget: tool result 120, text 400,
  thinking 300, user 400, summary 200 chars. Within the budget, a line
  without a stamp, or stamped up to 12 h earlier than its entry, is quoted
  text, not an entry (seen live: grep output of another log; a quoted
  `[send <id>]` would make a fake divider). The real next line is never
  earlier except at a midnight wrap. Exception for logs from servers before
  0.26 (lines before any DATE marker in the window): a one-shot override
  send's `[send]` line is written when its process finishes but stamped with
  its spawn time. So a `[send <id>]` line starts an entry after any entry
  when its id is one of the pair's known tasks, and after a tool result
  whatever its id. From 0.26 these lines are stamped with their write time
  and read `[send <task>] (one-shot, started HH:MM:SS) <preview>`. The reader
  uses the start time as the divider's and send's time (the day before when
  it started before midnight) and strips the prefix from the preview. After
  a DATE marker there is no exemption.
- `conversation` → `detail.conversation`, oldest first; the mod groups it by
  turn, newest turn first, each group under its divider. Kinds: `turn`
  (divider at `[send <id>]` or `=== SELF-WOKEN TURN (`), `send`, `steer`,
  `text`, `reply`, `to_session`, `from_session`, `event`. A turn's last
  `[text]` with no later tool call becomes an older `reply` (the 400-char log
  preview). The latest finished task's reply goes at the end of its own turn,
  matched by task-id prefix. With no divider in the window (a failed
  delivery writes no `[send]` line, or the turn scrolled out) it gets a turn
  of its own: a divider (send, or self-woken with `continues`) at the task's
  start time, placed before the first divider later than its finish, else
  last. It drops the turn's `text` items it contains, and only the reply
  folded after the turn's last own tool call (0.4.1: a turn that logs more
  than one result, e.g. a wake inside the same task, used to lose every
  earlier folded text). Trimming to 80 items always keeps the latest reply,
  and the divider of every turn that keeps an item (0.4.1: a cut divider drew
  a turn's items under the turn before). A divider's task is null
  unless it looks like a task id (`[send untracked]` shows just "turn"). `SendMessage` counts as `to_session` unless `to` is a sub-agent id
  (`a` + 16 hex); a `uds:` address shows as "session".
- `subagents(…, text=)`, which used to make its own 256 KiB read.

Events: `TURN STOPPED` → stopped; other non-success `TURN …` → failed;
`SELF-WOKEN TURN STOPPED:` / `FAILED:`; `BACKGROUND LOST`. Dated forms
(`=== BACKGROUND LOST YYYY-MM-DD (kinds): why ===`,
`=== SELF-WOKEN TURN FAILED: YYYY-MM-DD — reason ===`) show without the date.
The turn's task record, from the cached summaries (no extra reads), relabels
the turn's end event. A soft interrupt ends `TURN ERROR_DURING_EXECUTION`
(read as failed) while its record says stopped, so it shows once, as
stopped. Orphaned or crashed relabel the same way. A failed record, or no
record, leaves "failed". With no end line in the log, the record adds the
event. main.log has no crash line. Server 0.26 adds three lines:
`[error] send <task> failed: <reason>` after a failed one-shot send's `[send]`
line (a failed event in that turn; if the `[send]` line is outside the window
it opens that send's divider), and `[queue-edit <task>] <preview>` /
`[queue-cancel <task>]` (quiet "queued send … edited/cancelled" events in the
current turn). It also writes `[stopped] send <id> stopped by pair_stop…`,
a stopped event in that send's turn by the same path. All of these are kept
out of Tool activity.

Compactions: `pair_compact` records a task whose message starts with
`/compact` (no kind field; the server checks the same prefix). A Claude
compaction runs in its own process and writes no `[send]` or main.log line;
a Codex one writes only `=== COMPACTED a -> b tokens (manual, codex
app-server) ===`. The summary marks such tasks `compaction`. The latest one
then gets a neutral `── compaction · 14:02 ──` divider and a "compaction"
item instead of a missing reply, and its note is cleared. So does a `[send]`
whose preview starts with `/compact` (a `/compact` through pair_invoke).
`=== COMPACTED … ===` lines become a quiet "compacted a → b tokens (trigger)"
event.

DATE placement (checked against the 0.26 server's tests): a DATE line opens
every runtime start and Codex exec, and comes before the first write after
local midnight; a new file gets none. A line right after a DATE line whose
time is more than 12 h later than the DATE line's is dated the day before.
That covers a one-shot `[send]` line stamped with a spawn time before
midnight, which servers before the write-time change wrote when the process
finished; it is harmless with write stamps.

Incoming messages from other sessions are not in main.log. Probed on CLI
2.1.332: a busy pair gets them injected into its next API request, and an
idle pair writes a JSONL user row and starts a turn with nothing on stdout
but init. Logging them would mean reading the session JSONL at each turn end,
which the v0.25 review cut as risk. They stay in the Transcript; the reader
parses a `[user] <cross-session-message …>` line leniently should one appear.

Dates: `=== DATE YYYY-MM-DD ===` (stamped or not) sets the date for the
following lines. A dated stamp (`[YYYY-MM-DD HH:MM:SS]`) also sets it. A date
in the marker text counts only on RUNTIME START, BACKGROUND LOST and
SELF-WOKEN TURN FAILED lines, and not inside a path. After a marker, a drop
of more than 12 h in the clock adds a day. Lines before the first marker, and
logs with none, count back from the marker or from the file's mtime: going
backward, a time more than 12 h later than the following line's is the day
before. The mod shows a date only for items not from today.

Task summaries keep `continues_task` and `woken_by` when a record has them; a
self-woken divider then reads `continues send <first 8>`. A cached
self-woken summary from an older reader, without the field, is re-read once.

Mod state (atoms, per pair): `conv` (All | Messages), `sections` (open
overrides; absent = the default: conversation open, tool activity closed,
sub-agents open only while one runs), `items` (item keys flipped from their
default, newest 100). The latest reply is keyed by `reply_at`, so a new reply
opens expanded again. Other items are keyed by kind, date, time, task or tag
and a text prefix, since turn numbers shift as the window slides.

Known limits: before 0.26, a one-shot override send logs its `[send]` line
when its turn ends, so its divider follows that turn's content. Older replies are the log's
400-char preview (`truncated` at exactly 400). A quoted stamped line later
than its entry, or past the entry's budget, still opens an entry.
Messages-mode drops dividers
left with no items. Desktop and terminal rendering were checked through the
plugin test kit only, not on a live surface.

## Queued-send Edit and Cancel (0.4.0)

The server contract (claude-squared 0.26): `pair_queue(name, task_id=None,
message=None, cancel=False)`. Name only lists queued, undelivered sends;
`task_id` + `message` replaces the text; `task_id` + `cancel=True` drops the
send (the task ends `stopped`). Both are refused once delivery has started.

- **Full text for Edit.** A card's queued previews are one line and cut at
  300 chars, so Edit asks the reader for `{queued: {pair, task_id}}` →
  `{queued: {message, note}}` (`queued_message`). It uses the reader's usual
  rules: a safe pair name, a task id matching `[A-Za-z0-9_-]+`, a size check
  before opening, the 64 KiB task cap, and the task must be this pair's and
  still queued (`status` running with `queued` true). Otherwise `note` says
  why and nothing is prefilled. A queued task file never holds the
  `<claude-squared-note>`: `pair_send_async` stores the raw message and the
  note is added at delivery. The reader strips a trailing note anyway.
- **Save** sends `PANE_PREFIX + text` even for a manager's send: the words are
  now the user's. The box hides a stored prefix.
- **Cancel** arms like Interrupt: one armed send per pair, and the arm lapses
  after 3 s.
- **Outcomes** come from `queueOutcome`. Success is the call's `ok`: an edit or
  cancel can only end in a success string or a raised `PairError`, so a
  reworded success still closes the box and writes the note. The wording is
  matched to the 0.26 server's text only for the outcome line.
  A refusal is a `PairError`, which FastMCP returns as an error result
  `Error calling tool 'pair_queue': <message>`; the prefix is stripped.
  Success is `Edited queued send <id> for '<pair>' (edit n): …` or
  `Cancelled queued send <id> for '<pair>': …`, and only the matching action
  counts as done. Refusals map to "Not changed: <id> …": already delivered,
  already cancelled, already finished (<status>), can't be edited (a
  compaction, a self-woken turn, or queued by an older server), its server
  (pid N) has exited, no queued send, belongs to pair X, or the queue lock is
  busy. An unknown tool gives the 0.26 line. Anything else shows its first
  line, with no note.
- **Which sends get buttons.** Each queued send carries `editable`. It is
  true only when the task record has `queue_editable` (set by a 0.26+ server
  on sends it can edit; absent on compactions, self-woken turns and older
  servers' sends) and wait.py's view keeps the task queued, which needs its
  owner alive (unknown counts as alive). There are no extra reads: the record
  is already loaded for the preview. Edit and Cancel are drawn unless
  `editable` is false. The `{queued}` request returns `editable` too, and a
  false one opens no box but says why. `original_message` and `message_edits`
  stay out of the summary cache. The server keeps `original_message` and the
  current message in full and `message_edits` as previews only, so an edited
  send is at most about twice its text. A send whose record passes the 64 KiB
  task cap shows as details skipped instead of queued, and Edit says its text
  is over the limit (as for any prompt over 64 KiB).
- **Notes.** Edited and cancelled each add a manager note (`queueNote`). The
  edit note quotes at most 500 chars and says the task id is kept. Refusals,
  errors and unsupported add none.
- **Older servers.** `editable` describes the server that queued the send,
  not the `pair` server this pane calls, so the tool check stays. While a
  card lists queued sends, `$.tool.list()` is read
  at most every 30 s. It returns the session's whole tool pool, deferred
  tools included. If it names `mcp__pair__*` tools but not `pair_queue`, the
  buttons are hidden. If it names `pair_queue`, they just work. If it names no
  pair tools (e.g. the server is registered under another name), the first
  Edit or Cancel click asks `pair_queue {name}` (a listing, no change). An
  unknown-tool refusal shows "Editing queued sends needs claude-squared
  0.26" and hides the buttons; any other answer lets the click go on and
  settles it. A refusal is retried after 10 minutes, and a later tool list
  naming `pair_queue` brings the buttons back at once.
- **Another session's pair.** The card can't tell who queued each send
  (`QueuedSend` has no owner, and the pane doesn't know its server's PID), so
  it uses the row-level `foreign` signal Send and Interrupt use. The buttons
  stay (the user may edit any queued message, as in the app). The open edit
  box and the armed Cancel warn that the send is likely the other session's,
  and that its manager gets no note. This session's note then says it was
  likely that session's send, and drops the `pair_poll` hint.
- **Edit vs Send.** Edit refuses while a send to that pair is in flight. A
  successful Send closes an open edit. "Cancel message" during the Edit read
  stops the box from opening.
- **Guards.** A synchronous per-pair+task guard covers read, save and cancel.
  The session-end `epoch` rule applies to outcomes and notes.

## Denied tool calls (0.4.1)

What main.log and the task records carry today (2026-12-13, CLI 2.1.33x):
- **main.log, server 0.27+ (Claude pairs):** one line per denied call,
  written just before the turn's `=== TURN … ===` line:
  `[HH:MM:SS] [T-N] [denied] Tool({input, first 120 chars})[ — reason: <first 160 chars>]`.
  `[T-N] ` is absent when the call wasn't logged, and ` — reason: …` when the
  CLI gave no error text. The input is cut as on that call's `[tool_use]`
  line.
- **main.log, older servers and Codex:** no dedicated line. A denial is
  `[HH:MM:SS] [T-n] [tool_result ERR] <refusal>` (optionally with `[sub-agent #N]` after the
  stamp), cut at 120 chars. The common refusals in the last 4 MB of every
  log were "This command requires approval", "… contains multiple
  operations. The following part(s) require(s) approval", "… changes
  directory before running a version-control command", "PreToolUse:<tool>
  hook error: …", "Permission for this action was denied by the Claude Code
  auto mode classifier", "Claude requested permissions to read from …", and
  "The user doesn't want to proceed with this tool use". The CLI's own
  `<tool_use_error>Blocked: sleep …` validation is not a denial (the CLI
  doesn't count it either).
- **Task records**: `result.permission_denials`, a list of `{tool_name,
  tool_input, tool_use_id}` that includes sub-agents' denials and hook
  blocks. It often disagrees with the log (one pair: 9 vs 6; another 16 vs 0).

Recognition lives in one block in `read_pairs.py`, above `TOOL_CALL`:
`DENIED_LINE` and `DENIED_BODY` (a dedicated line: tag, call, reason),
`DENIED_RESULT` and `DENIED_REASON` (today's refusal forms, matched only at
the start of the result in the CLI's own words, so a command's own error,
which starts "exit N", can't match), all read by
`denial()`. `DENIED_BODY` strips the server's `reason: ` prefix.
`_mark_denials` rewrites each denied call as the canonical
`[T-n] [denied] Tool(args) — reason` and drops the `tool_use` line it
answered. The server's line comes at turn end, after the call's refused
result with the same `[T-N]`, so the two merge into one entry at the call's
own place, counted once. An untagged server line (a call that wasn't logged)
is its own entry and counts once.

"The user doesn't want to proceed with this tool use" is the CLI's interrupt
text when the turn then ends `TURN ERROR_DURING_EXECUTION` or `STOPPED` (about
25 of 40 real cases), so there it isn't a denial: Tool activity shows it as a
plain failed result. A 2026-12-13 scan of 10,118 real `[tool_result ERR]`
lines found no ordinary-error false positive for the refusal forms, and four
more CLI forms, which are now included.

The divider's `denied` is the number of unique tags of the turn's own and
sub-agent denials, or the record's `permission_denials` count when that is
higher (summaries carry `denials`). The record count is available only for
tasks in the reader's recent window (about 2 h). The mod draws `· n
blocked` on the divider in red, and Tool activity draws kind `denied` in the
error colour as `Bash: <command> — <reason>`.

## Mid-turn text report (2026-12-13)

The report was that Conversation showed sends, steers and replies but not
the pair's mid-turn `[text]`. On 36 recently active logs every own `[text]`
line became its own entry (e.g. 87/87, 107/107, 84/84), and per turn, for
all 29 registered pairs, the log's own `[text]` count equals the
conversation's text plus reply items. Real snapshots rendered through the
test kit show the texts under All on desktop and terminal. The two real
causes found are fixed above (folded replies in multi-result turns,
dividers cut by the trim). The rest of the symptom matches the **Messages**
filter word for word: it is kept per pair until session end. That is
unconfirmed.

## Follow-ups (0.4.1)

- **Continued sends.** A send divider gets `continued` (up to 3 self-woken
  task prefixes, earliest first, plus `continued_count` beyond that). The
  sources are self-woken dividers in the window whose `continues` matches,
  and the self-woken summaries the reader already has whose `continues_task`
  names the send, even when their divider is outside the window. No extra
  reads. The mod adds `· continued in self-woken 1a2b3c4d`, or `· continued
  in N self-woken turns`, so a manager sees that the send's report came
  later. A self-woken divider counts only when its own summary is loaded:
  its log line doesn't say what it continues.
- **Dates before the first DATE line.** Backward inference from the marker
  or mtime can't see a day change of under 12 h. A send or self-woken divider
  whose task is in the summaries is anchored on the one local date where its
  stamp fits between the record's `started_at` and `finished_at` (or now),
  with a minute of slack. For up to 8 `[send <full id>]` dividers whose task
  isn't summarized, newest first, one `stat` of `async/<id>.json` (no open;
  counted as `io.stats`) gives the file's mtime. The send line is written
  before the file's last write and within 12 h of it, so of the mtime's local
  date and the day before, the anchor is the one that puts the stamp within
  [mtime − 12 h, mtime + 1 min]; if neither fits, there is no anchor. Dates
  are inferred backward and carried forward from each anchor, and where the
  two disagree the day changes at the longest pause. The log's creation time
  (`st_birthtime`, or `st_ctime` on Windows, when not later than the mtime)
  is a lower bound. Any anchor after the first DATE marker's date (or the
  log mtime's date) or before the log's creation date is dropped. The server
  now rewrites finished sends' records from pair_poll (`continuation_index`),
  so a summary already held is dated by its own `started_at`/`finished_at`,
  and the stat is only the fallback. Checked on a real log: six turns
  from 12-11 shown as 12-13 now read 12-11.
- **Latest reply outside the recent scan.** The activity file names the
  latest task only through `window_turns`, and the registry not at all. The
  main.log window names every send in full. `logged_tasks` takes the newest
  2 full `[send]` ids that the summaries lack and opens each with
  `task_by_id`: a stat, then the previous refresh's cached summary when size
  and mtime match, else one bounded 64 KiB read. The task must name the same
  pair, and the file budget applies. That is at most 2 reads per expanded row
  on the first refresh and only stats after. Self-woken lines give an 8-char
  prefix only, so a self-woken turn newer than the latest send can't be
  found this way: the card then shows the send's reply, which can be one turn
  behind, and the self-woken turn's text still shows as an older reply from
  the log.
