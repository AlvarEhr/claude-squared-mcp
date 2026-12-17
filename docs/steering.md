# Steering implementation and verification

`pair_send_async` tries to steer a running Claude or Codex app-server send in
this MCP process. With the default `steer=None`, a follow-up that cannot
join queues as a new task. Busy replies say why. `steer=True` is strict.
`steer=False` always queues. Codex exec has no steering channel.

## Codex app-server

A send uses `turn/start` on a named thread. A steer uses `turn/steer` with
the live `expectedTurnId` and a fresh `clientUserMessageId`. Both take literal
text, including messages starting with a slash. An input lock keeps the worker
from sealing the task while a steer is awaiting its acknowledgement. The
reader continues handling replies, notifications and approval requests.

- A steer acknowledged for the same turn joins the existing task. Confirm
  insertion by matching `userMessage.clientId` in `item/started` or
  `item/completed` on that turn. Identical texts have different IDs.
- The native "no active turn to steer" refusal lets a default send queue.
  An ambiguous error, lost acknowledgement or mismatched turn never causes
  a replay. Missing confirmation or no subsequent reply makes the result
  uncertain and preserves available text for inspection.
- Each entry in `earlier_responses` records its log range and `same_turn=true`.
  Snapshot the boundary before the RPC so events arriving during it stay
  in range. The last response follows the last injected input.
- The client checks `turn/completed`, structured errors and the recorded
  sandbox profile. Process loss uses wait.py exit 6.
- Soft stop calls `turn/interrupt` once the start reply or notification
  supplies a turn ID. A failed interrupt fails the task and closes the
  runtime. A shell command can outlive a successful interrupt.
  Late completions update only the original tool detail. Force stops the
  owned process tree. A foreign server writes the selected task's cancel
  file. After soft stop completes, use force in the owning MCP session.
- A warm thread has one writer. Another owner requests retirement of its
  specific idle generation before resume or a switch to exec.

Run `python scripts/run_offline_tests.py --only codex_appserver,codex_appserver_config`
for the synthetic protocol and configuration suites. The Windows scripts
`tests/smoke_live_codex_appserver_config.py` and `tests/smoke_live_codex_appserver.py`
use a signed-in plan. The latter sends through an in-process MCP client,
checks both injection and the steer's effect, and reports whether a command
continued after cancellation. Use `--only handover` to test an idle persistent
writer across MCP processes and a switch back to exec while both hosts run.

## Local protocol findings — 2026-10-29

- The installed Claude executable's embedded schema documents
  `result.user_message_uuids`: client UUIDs consumed by a turn, including user
  messages folded into it between tool rounds. The list is capped at 64. The
  implementation sends UUIDs on normal inputs, requires observed correlation
  support before steering, and allows at most 63 steers per task. The manager's
  live probe on CLI 2.1.296 returned `STEER_CANARY` in one result containing both
  input UUIDs (reported 2026-10-29), confirming consumption during the turn.
  On that CLI the first turn after each spawn/respawn cannot be steered: support
  is learned from its first result. Follow-ups before that queue normally.
- `codex-cli 0.165.0-alpha.1.2 app-server generate-json-schema --out <scratch>`
  exposes `turn/steer` with required `threadId`, `expectedTurnId`, `input`, and
  optional `clientUserMessageId`. The response contains `turnId`. Our per-turn
  file-backed `exec` has no app-server connection to address; using that protocol
  requires a backend change. No live Codex inference was run.
- `python scripts/probe_claude_steer.py` reproduces the successful manager
  probe. It uses Haiku/low, isolated `CLAUDE_HOME` and
  `CODEX_HOME`, a unique scratch cwd, and no package imports or pair registry.
  It writes a follow-up during a foreground sleep and saves raw events under
  `.test-homes/steer-probe-*`. Inspect whether the first result says
  `STEER_CANARY`, which UUIDs it consumed, and whether a second result appears.
  The CLI may write its unique transcript in its normal projects directory,
  as with the existing live harnesses. Only its own spawned PID is terminated.
- `python scripts/probe_claude_steer.py --interrupt` writes the same user/steer
  frames followed by `control_request: interrupt`. It records the interrupt
  result's consumed UUIDs and leaves stdin open for up to 40 seconds after the
  first result to observe a separate steered turn. Its summary lists result
  subtypes, UUIDs, and canary matches. Exit 0 means evidence was captured, not
  that queued input was cancelled. This mode was run on 2026-10-29 (see below); the manager
  will use it to decide whether the conservative hard stop can be avoided.

## Fallback sends and background work — 2026-11-11

A steer that cannot join a turn (idle pair, self-woken turn, another
server's runtime, Codex exec, first Claude turn) is queued as a normal send. Two pairs lost
their background sub-agents that way on 2026-11-10: the queued send's stale
check saw the session file's mtime move and respawned the runtime. Cause, from
the pairs' transcripts and a live probe (`scripts/probe_background_jsonl.py`,
CLI 2.1.322, Haiku): the pair's own CLI appends a `tools-used` row each time a
sub-agent uses a tool the session hasn't used yet, with no turn open. In the probe,
a sub-agent that only reused known tools wrote nothing, which is why the
2026-09 measurement missed it. `PairRuntime.is_stale` now reads the bytes
appended since its watermark and keeps the runtime when every row is
bookkeeping, advancing its watermark only to the stat it inspected.
`last-prompt` is bookkeeping since 0.25.1. CLI 2.1.339 re-appends a block of
session-detail rows while a pair is idle with background work out:
`last-prompt`, `mode`, `session-owner`, `atis-latch` and `api-request-route`,
interleaved with `data-flow-records`, `tools-used`, `derived-from` and
`data-flow-incomplete`. Until 0.25.1 `last-prompt` and its `leafUuid` counted
as a turn, so three pairs lost background work to that block (2026-12-10).
The old reason, that `last-prompt` is also a rewind checkpoint
(`rewound: true`), was wrong. None of the 118,788 local `last-prompt` rows
(2026-12-11) has a `rewound` key. Their shapes are `{lastPrompt, leafUuid,
sessionId, type}`, `{lastPrompt, sessionId, type}` and `{leafUuid, sessionId,
type}`, and `leafUuid` need not point at the latest message. What this gives
up: an external rewind with no follow-up message is not detected.
`pair_rewind` evicts the runtime itself; one run by another MCP process
rewrites the file, and the stale check sees the shrink as a foreign write.

The 0.23.1 check used a fixed list of bookkeeping types. CLI 2.1.332 added
`data-flow-records`, written after every background sub-agent API response
(the same probe, 2026-11-28: one row with no turn open), plus `derived-from`
and `data-flow-incomplete`. Three pairs lost background agents to it on
2026-11-27/28. Since 0.23.4 `runtime.is_bookkeeping_row` decides by structure:
turn rows carry `uuid` / `parentUuid` or a `message`, and the turn-only
types without them (`api-request*`, `file-history-*`) are listed in
`runtime.JSONL_TURN_TYPES`. `queue-operation`
is bookkeeping since 0.23.5: the CLI routes a sub-agent's background-command
notification through the parent's queue between turns (`enqueue`, then
`remove`, no user row), and 0.23.4 respawned a pair over two background
agents on it (2026-12-03). A turn always writes a `user` row.
`ClaudeAdapter.send` also skips the respawn while the runtime has live
background work or a wake-up pending (`PairRuntime.live_background_work`)
and the append holds no conversation row (`PairRuntime.appended_conversation`:
a top-level message type, or a `uuid` / `parentUuid` / `message` field). Background
commands a sub-agent starts (`owned_by_subagent` / `parent_task_id`) stay
pending background work (a respawn kills them) but set no wake-up: their
notification goes to the sub-agent. A background agent's "completed" notice
that says it "has not reported yet" (it waits on its own background work and
is resumed when that ends) keeps the agent pending; an agent's terminal
`task_updated` changes nothing, so the notification alone decides, in either
order (0.23.5 review). A real turn by anyone else still respawns, background or not: an
override send from the same MCP process runs its own one-shot `--resume`
that no cross-process guard covers (0.23.4 review), and keeping the runtime
over it would fork the history. Stale (24 h) background and expired
wake-ups don't count. The kept runtime logs `SESSION FILE CHANGED WHILE
BACKGROUND WORK RUNS`. The fallback reply
names the reason (`Not steered: …`). `main.log` labels sub-agent events
`[sub-agent #N]`: unlabelled, a background agent's tool calls looked like
the pair still busy in the foreground.

## Peer messages into and out of a pair — 2026-12-06

Any Claude session can `SendMessage` a warm Claude pair, and the message
bypasses the send queue entirely. A busy pair gets it at its next tool round as
a `<cross-session-message>` reminder, with no `[steer]` line in `main.log`,
no steer count and no task. An idle pair starts a turn on its own, which the
server tracks as a self-woken turn. The Pairs pane labels both forms
"message from another session (<from-name>)". Between the CLI writing an
idle pair's wake row and the reader seeing that turn start, `is_stale()` reads
True. So when the appended rows include a user row the CLI injected itself
(`origin.kind` `peer` or `task-notification`), a send that finds a stale,
idle, live runtime first waits up to 2 s (`PEER_WAKE_GRACE_S`) for its own
reader to announce a self-woken turn. Any other write respawns at once. If one
comes, the send waits that turn out and checks again. If none comes, the write
is foreign and the runtime is respawned as before. The rows' structure is not
trusted, because another CLI resuming the same session writes identical rows.
A send that landed just before a wake (a peer message or a background
task notification) used to take that turn's result as its own. Probed
2026-12-06 with Haiku on CLI 2.1.332, using runtime-style uuid frames and
several offsets per race:
- The wake and the send were always two separate turns. When the wake came
  first, its result arrived first.
- A wake's result has no `user_message_uuids` key.
- Every result that consumed our frame lists our uuid. That covers normal turns,
  `/cost`, `/context`, a prompt blocked by a UserPromptSubmit hook, and a frame
  folded into a woken turn's tool round (one result, listing only ours). An
  interrupt result lists the original (2.1.296).
- Stdout also carries `command_lifecycle` events (`command_uuid`, state
  `queued` / `started` / `completed`). In the race our frame still reads
  `queued` when the wake's result arrives. A peer wake has its own foreign
  `started`; a task-notification wake has none.

So a send's scope now refuses a result in two cases: the result lists uuids
and none of them is the send's or its steers', or it lists none and our frame
is still `queued`. Anything less certain is accepted as before, so a CLI
without lists or lifecycle events behaves as it did. A refused result is
recorded as an unattributed self-woken turn (a main.log line says so), and the
send keeps waiting. A refused result is never held forever. It becomes the
send's reply when our frame's lifecycle reaches any state other than `queued`
or `started` (`completed` included). It is also released when our frame is
still `queued`, or has no lifecycle state at all (a CLI with uuid lists but no
lifecycle events), and the CLI has emitted nothing for 30 s since the refusal.
If another turn starts meanwhile (an `init`, `assistant` or `user` event), the
send waits for that turn's result instead, and the 30 s clock restarts. A
released reply, or one accepted while our frame is queued and listing only a
steer, carries a note on the send's result. The note says the reply may
belong to another turn, and that the send's own message may still run and
arrive as a self-woken turn. A scope that already has its reply refuses any
later result. A stop skips the check, so its ack still ends the send. `tests/test_attribution.py` covers each
case, including sends with no timeout.

Steers: a steer written while our frame is queued behind a wake does not get
folded in alone. Probed the same day (2 trials): our frame and the steer were
both `queued`, the CLI started both at the wake's next tool-round boundary, and
one result listed both. That result is the send's reply. A result listing only
the steer has not been seen. If it happened, it would be accepted as the reply,
a misattribution but no hang (pinned by a test).

Still as before: a wake whose result arrives before our frame's first `queued`
event (about 0.7 s after the write on an idle CLI) is accepted as the send's
reply. A send stopped while its frame is queued behind a wake ends on the
wake's interrupted result. Whether the interrupt also clears the CLI's queue is
unprobed: if not, the stopped message runs afterwards as a self-woken turn.
Also not probed: API-error and max-turns results, and lifecycle events on CLIs
before 2.1.332.

The other direction is the
`<claude-squared-note>` on `pair_send_async` (README, "Pairs messaging their
manager mid-turn"), which gives a pair its manager's address. Probed live on
2026-12-06 with Haiku from a stream-json `--print` session on CLI 2.1.332.
The model loaded `SendMessage` through `ToolSearch` first. It copied the
backslashed `uds:\\.\pipe\…` address correctly, and the message reached a
2.1.335 Desktop session. It arrived while that session was idle and started a
turn there. The sender's `from-name` is cwd-derived (`<dir>-<2 hex>`), which is
why the note asks the pair to start with `[pair <name>]`. Senders at
`--permission-mode manual` and `plan` with no `--allowedTools` also delivered
(same day, same CLI), so the note is given at every permission level.

## Linking a self-woken turn to its send — 2026-12-11

A self-woken task's record gets `continues_task` (the original send) and
`woken_by` (the CLI background task ids whose completion woke it). The
runtime learns them from two sources:

- **Stdout.** A backgrounded, non-sub-agent `task_started` (or a `task_updated`
  that moves a task to the background) maps that launch id to the open turn's
  task and its root. The root is the send itself, or for a self-woken turn its
  own `continues_task`; with none, the self-woken task's own id. When the
  launch's notification (`completed` or `failed`) arrives with no turn open,
  its id joins the pending wake. The self-woken turn takes those ids when it
  opens. A solicited turn opening, any result, or an expired wake clears the
  pending list.
- **The session file**, read when the turn closes. A completion that arrives
  while a turn is still open is often delivered as the next turn's first rows
  instead: a top-level `user` row with `origin.kind == "task-notification"`
  and a `<task-id>` in its content. In real transcripts on 2026-12-11, 34 of 47
  such cases looked like this. The runtime reads the rows appended since the
  previous result, up to the turn's first assistant row. Ids found there are
  added after the stdout ones, and `continues_task` is recomputed. A
  completion folded into a running turn is written as an `attachment` row
  instead, so it is never counted twice. The other 11 of the 47 cases were
  attachment-only and stay unlinked.

`continues_task` is set only when every `woken_by` id resolves to one root.
Work from two sends, or an id that can't be resolved, leaves `woken_by` alone.
A wake with no known cause, such as a peer message, gets neither field. Each
turn's launch ids are persisted in its record (`result.background_launch_ids`).
When the in-memory map misses, `async_tasks.resolve_launches` looks for all
the missing ids in one scan: newest task files first, at most 4000 files, and
at most 400 records of this pair. A file without the pair's name in it is read
but not parsed. When a self-woken turn opens, the scan runs before the reader
takes `_promote_lock`, so a queued send's promotion never waits on it. Only the
reader adds wake launches, so the turn takes no id the scan didn't cover.
A notification row counts only its first `<task-id>`, its own. Later ones may
be quoted inside its `<result>`.

Coverage: a runtime respawn can't lose a link that matters, because killing
the runtime kills its background work, and the next `--resume` reports those
tasks as `stopped`, which wakes nothing. After an MCP server restart, a
self-woken task that was already in flight keeps the fields it was registered
with. A turn that the old, orphaned runtime runs after the restart is never
seen by the new server, so it can't be linked.

## Steering by default — 2026-12-11

`steer` became `bool | None`, default `None`. A manager answering a pair mid-turn
meant to reach that turn; a plain `pair_send_async` used to wait FIFO behind it,
and only `steer=True` joined it. The default now tries the same runtime write as
`steer=True` and queues whenever the send can't join (overrides or
`hard_timeout_seconds`, an empty message, Codex exec, a self-woken or foreign turn,
a one-shot, the first turn, the 63-steer cap, a dead runtime). It doesn't raise
for those. Two more cases queue only by default; `steer=True` still joins:

- the running send has a hard timeout (`TurnLogScope.hard_timeout_s`). A
  follow-up would run under its kill ceiling, and the kill would take the
  pair's background work with it;
- a send for the pair is still queued (a running task record with `queued`
  set, other than the running send's own). A follow-up joining now would
  overtake it.

Both are passed to `PairRuntime.steer` (`join_hard_timeout=False`,
`queued_ahead`) and checked under `_scope_lock`. One scan of the pair's task
files (`async_tasks.running_tasks_queued_for_pair`) serves both this check and
the busy note in (a).

`steer=True` keeps its refusals; `steer=False` always queues. A path send
(`cwd`/`extra_dirs`) runs only on an idle pair. On a busy pair it is refused
whatever `steer` says; on an idle one it calls itself again with `steer=False`.
"Delivery uncertain" still raises in every mode (b).

"This MCP server" includes the manager session's sub-agents and Workflow
agents, which share it. Their default sends join each other's running sends,
getting one task ID and one reply. Independent work should pass `steer=False`.

A follow-up written while the pair is writing its final answer usually finds
no tool round left. The CLI then ends the original turn and runs the follow-up
as a turn of its own. The task stays open for that result (see "Bookkeeping
and locks"), and its response becomes the follow-up's reply. The original reply
is kept in `SendResult.earlier_responses`.

- **(a) Note only when busy.** By default the "Not steered: <reason>. Instead it
  was queued as a normal send …" line appears only when the pair has a running
  or queued task on disk (`async_tasks.list_running_task_ids_for_pair`, read
  before this send's own task exists). Otherwise every send to an idle pair
  would carry it. `steer=True` keeps it always. The Pairs pane passes
  `steer=True`, so its parsing is unaffected.
- **(b) `SteerNotDelivered`.** `runtime.SteerNotDelivered(CLIError)` is raised
  only where `steer()` wrote no user frame ("Turn ended before the follow-up was
  delivered; send it normally."). The default catches it and queues, with reason
  "the running turn ended before the follow-up was delivered"; `steer=True`
  still raises it. "Delivery uncertain" stays a plain `CLIError` and raises in
  both modes, because queueing after a partial write could deliver twice.
- **(c) Manager note follows the outcome.** The send runner is built only for a
  queued send, so it always asks for the note (`manager_note=True`). A follow-up
  written into a running turn gets none. A `steer=True` send that falls back to
  queueing now gets the note too; it runs as its own turn.

## Moving foreground calls to the background on a Claude steer

`pair_settings_set(steer_background_after_seconds=N)` applies to every Claude
pair on its next steer. The default is 60 seconds, the maximum is 3600
and zero disables it. Older saved values above the maximum read as 3600.
Only a steer that joins a running send triggers this, including the default
join. A queue fallback, `steer=False` and Codex never trigger it.

The reader times each top-level `tool_use` from its arrival on stdout with
a monotonic clock. A Bash `task_started` can arrive several seconds later.
Calls with `run_in_background`, calls inside sub-agents, completed calls and
calls already moved to the background are excluded. The parent Agent or Task
call itself qualifies. The manager's live smoke at `2614320` confirmed
that a foreground Agent moved and returned “Async agent launched successfully”.

The server writes and flushes the original user frame first. No command
text or tool description is added to the message, so a slash command
keeps its meaning. Each eligible call gets a `background_tasks` request
with its own `tool_use_id`. Omitting that ID would affect every foreground
task. The server releases stdin between frames and never holds it waiting
for an acknowledgement. The handle says `background requested for T-1 Bash`
or announces a delayed check.

The stdout reader matches `control_response` by request ID. Only a
`success` response with a literal boolean `response.response.backgrounded`
confirms or declines a move. Errors, malformed replies and a one-second
timeout count as unconfirmed. The `[steer-bg]` outcome in `main.log` names
only the server tag and tool. Late outcomes from a closed turn or retired
reader are discarded. The CLI's tool result tells the model about the move.
`task_updated` tracks work that outlives the turn. The Bash result saying
the command was manually backgrounded also marks the reply as having
launched background work.

Each younger call shares one timer across steers. The earliest threshold
among its unread steers determines when to check. If the CLI declines
or times out, later thresholds still get their own check. A matching
`command_lifecycle` leaving `queued` (normally `started`), a user echo with
the steer's UUID, or a matching `user_message_uuids` entry removes that
steer from the check. Only results settle pending UUIDs for attribution.
The timer rechecks the scope, process, generation and call identity when
it gets stdin. A stop cancels checks before waiting for stdin. Every CLI
result cancels them too, even if the send stays open for a late steer.

Run `python -u tests/smoke_live_steer_background.py` on Windows with a
signed-in plan to check immediate and delayed moves, probe a foreground
Agent and verify zero disables the feature.

## Bookkeeping and locks

`_input_lock` serializes complete stdin frames (send, steer, background, interrupt). It is
never held by the stdout reader. A steer prepares its frame, revalidates
the turn and reserves its UUID under `_scope_lock` immediately before
releasing that lock for the write. The original send marks `input_sent`
only after its write, preventing a steer from overtaking it. Steering never
takes the turn-long pair/send locks or the promotion lock. Existing lock order
is unchanged; new order is input → scope → activity leaf.

The reader removes only UUIDs named by result events. An intermediate result
with pending steers does not close activity, snapshot the scope or enter the
send queue. Its reply is kept in `scope.earlier_responses`, under
`_scope_lock` (data only, no I/O). Each entry holds the reply text, duration,
cost share, log range, the follow-ups still pending and `finished_at`. The
entries travel through `result_snapshot` and `send()` (`_earlier_responses`)
to `SendResult.earlier_responses`. That field is saved only when it is
non-empty. `pair_poll` shows these replies ahead of the final one, and summary
mode shows their excerpts. The report file holds every reply in full. The
auto-watch notice, `wait.py` (task mode, and pair mode's summary) and the Codex
completion callback each add one line saying the task ran more than one turn.
If the task then fails with input still pending, its error points at the
earlier replies' log ranges.

A held result (one this send didn't cause) is recorded as an unattributed
self-woken turn, with its text, or is released to the send as its reply. In
neither case is text lost, and a forced release carries any earlier replies.

The `[steer <id>]` line and the activity steer count are written after the
frame reaches the pipe. A follow-up that never reached it (`SteerNotDelivered`)
leaves neither, and its reservation is withdrawn. An uncertain write still logs
the line, because the caller is told to inspect `pair_log`. A reply can't close
the turn before the line is written: the reserved UUID keeps every result that
hasn't consumed it from ending the send. Once all messages have results, the original task returns the final
reply, aggregated cost/duration/permission denials and the entire log range.
No second running task or activity window exists. Interrupted/failed turns
with unconsumed input retire the runtime before releasing the pair lock,
preventing queued CLI input from escaping into another send. A partial stdin
write is ambiguous: report it, stop the runtime, and never retry automatically.
The original send's hard timeout still bounds this task; steering does not
restart or extend it. The synchronous send's wait limit is unchanged too.

The reader publishes a task-scoped discard decision before the worker stops
the runtime. `send_interrupt` starts its acknowledgement deadline after
the interrupt write. It waits within that deadline for the stop's outcome,
returning a hard-stop description instead of a soft-stop ACK. If the
worker has not finished, it reports a hard stop in progress. `pair_stop` also
checks the selected task's report if the worker finished before inspection,
including the recorded count of lost background tasks. No second kill is
requested while the worker's discard is in progress. A retired runtime detected
before the steer write reports "turn ended before the follow-up was delivered;
send it normally"; a retirement after the write remains explicitly uncertain.

Activity additions are `turn.steer_count` and
`turn.last_steer = {message_id, at, preview}`; completed window entries retain
both. No schema-version change and no pane edits.

## Offline coverage

`tests/test_steer.py` checks existing-task reuse, explicit fallbacks, correlation
cap, stop/error and write failure handling, multiple follow-ups, result-vs-write
races, cost/duration aggregation, and the actual send loop with synthetic events.
Its fake control replies cover successful and refused moves, malformed replies,
timeouts and turn changes during logging. Tests also cover unchanged commands,
delivery before the threshold, shared timers, stopping during a missing
acknowledgement and disabling the feature.
It sets isolated homes before importing the package and is listed in
`scripts/run_offline_tests.py`.

Review verification on 2026-10-29 (isolated homes, system Python):

- `python tests/test_steer.py`: 22 passed.
- `python tests/smoke_selfwoken.py` and `python tests/smoke_v0100.py`: passed.
- `python -m unittest discover -s tests -p '<pattern>' -v`: passed for
  `test_maintenance*.py` (53), `test_activity.py` (49), `test_v016.py` (67),
  and `test_auto_watch.py` (44). Maintenance's first run hit a transient Windows
  PermissionError reading fixture task JSON; a fresh isolated rerun passed.
- `python scripts/probe_claude_steer.py --help`: passed (no model call).

The full offline runner was not repeated for this review. No live Claude/Codex
model runs were performed by the implementer; the success-path probe was run
by the manager. The interrupt probe was run by the manager too (2026-10-29, CLI
2.1.296, Haiku): the interrupt result (`error_during_execution`) listed only the
original message's UUID; the CLI then ran the steered message as its own turn
(`success`, canary present). So an interrupt with a pending steer must retire the
runtime, or that follow-up runs as an untracked turn after the stop. The kill
policy stands, and `pair_stop` reports it as a hard stop.

Windows test setup finding: a venv redirector's `Popen.pid` differed from its
Python child's `os.getpid()` (verified with a stdlib-only subprocess probe).
PID-sensitive lifecycle tests need the system Python executable, with private
dependencies on its user-site path. Also clear inherited `GIT_CONFIG_*` when
testing the default network configuration; that test expects no existing Git
config override. These are test invocation details, not server changes.
