# Quiet self-update (0.27)

An outdated server exits at a fully idle moment, and the host starts the new
code at the next pair tool call. User-facing summary: README "Updates". Code:
`src/claude_squared/self_update.py`.

## What it relies on (measured)

- Claude Code restarts a stdio MCP server that exited cleanly (code 0) after
  answering a call: the next tool call for that server spawns a fresh process
  and succeeds normally (no error, no retry); the init event shows the server
  "connected". Probed 2026-12-11 headless (stream-json) on CLI 2.1.332 and
  Desktop's bundled 2.1.345, and again in the live checks below on 2.1.339.
- Claude Code's initialize handshake sends `clientInfo.name = "claude-code"`
  (2.1.339 on PATH and Desktop's bundled 2.1.345, measured with a logging
  stub server 2026-12-11). The exit is armed only for that name. Codex
  Desktop, Claude Desktop's chat app and any unknown host have not been
  measured to restart an exited server, so there the server only reports
  `update pending (…): restart this session to use it`.
- The Desktop extension (`.mcpb`) never starts the check: its entry point
  (`extension/server/main.py`) calls `mcp.run()` directly, not
  `server.run()`. Desktop owns extension updates.

## Detection

- Baseline at server import (`self_update.install`): the stat fingerprint
  (relative path, size, `mtime_ns` of every `.py` under the package, without
  `__pycache__`) and a content hash, plus the loaded `__version__`.
- Every 60 s (`CLAUDE_SQUARED_AUTO_UPDATE_INTERVAL`) the check thread
  recomputes the stat fingerprint only. A change must be seen twice in a row
  (the tree held still for an interval, so a merge or install in progress is
  not acted on). Then the contents are hashed once per new stat fingerprint;
  identical contents (a touch) move the baseline.
- The setting is read only once the code is outdated, straight from
  `defaults.json`: `auto_update` (default on). A file that can't be read or
  parsed skips the round rather than counting as on.
  `CLAUDE_SQUARED_AUTO_UPDATE=on|off` overrides it.

**Maintainers:** with an editable install, anything that changes the files
in the checkout deploys to every idle server within about two checks:
switching branches, stashing, rebasing, bisecting. Do that work in a separate
worktree.

## Idle gate

`busy_reasons()` must be empty:

- quiet for `QUIET_SECONDS` (5 min; `CLAUDE_SQUARED_AUTO_UPDATE_QUIET` for
  tests): no MCP message (`GateMiddleware.on_message` counts every message),
  no stdin bytes (`note_input`, called by the stdin reader in
  `runtime._EofInput`; covers a request read but not yet dispatched), and no
  runtime log or stdout activity (`last_activity`, `_last_log_activity_at`: a
  manager waiting with `wait.py` sends no MCP traffic while its pair works);
- no MCP message in flight;
- per warm runtime: no turn scope (open or closing), `pending_work()` empty
  (background tasks, a pending wake-up, a self-woken turn), `_input_lock` free;
- no `_local_states` entry owned by this process, whatever its status
  (`_finish_task` flips the status before the save and drops the entry only
  after it), and nothing in `_unsaved_results`. Queued sends and Codex turns
  (in-process or a detached child) are such entries;
- no in-process pair lock held (`server._held_pair_locks`, `Lock.locked()`;
  filelock's `is_locked` is thread-local and useless here);
- the Codex completion dispatcher (`completion._thread`, only under a Codex
  Desktop manager) not running with a record that isn't terminal: an exit
  mid-send leaves it "uncertain" and never resent;
- no runtime closed by an earlier attempt still running.

A probe that raises counts as busy. A blocking `pair_send` whose client
cancelled leaves the middleware count, but its worker thread still holds the
pair lock and the runtime's scope.

Then the new code must compile and import: a child
`sys.executable -c <script> <package dir>` with the server's environment plus
`CLAUDE_SQUARED_IMPORT_CHECK=1`, run from the package's parent directory (the
server's cwd can't shadow the package), 60 s timeout. It compiles every source
file (a module imported late, with merge-conflict markers, would pass a bare
import), imports `claude_squared.server`, and checks it imported the package
that was fingerprinted. The flag skips the import's side effects (the orphan
sweep thread, which the child would freeze mid-recovery, the `wait.py` /
`auto_watch.py` installs, the fingerprint). A compile or import error is
cached per content hash and logged once; a timeout or start failure is not
cached and is retried next round.

## Exit sequence

1. Re-check `busy_reasons` (the import check took time; a self-wake opens with
   no request). Under `_gate`: nothing in flight, quiet window met; phase
   `closing`.
2. Close each idle runtime gracefully, as a manual restart does: out of the
   registry (`RuntimeRegistry.retire_if_current`; a later send spawns a fresh
   one), then `PairRuntime.close_stdin()`. No kill. Persistent pairs are
   closed the same way and respawn at their next send. Schedules held inside
   the CLI (`/loop` wake-ups, session-only crons) end with it, as on a manual
   restart. The reader is not told
   to stand down (unlike `stop_all(graceful=True)`'s `_handed_off`, where a
   successor owns the outcome): it keeps attributing whatever the CLI still
   prints, and its EOF handling (`_on_reader_eof`) records nothing when
   nothing is pending (no crash, no loss line). If the CLI had started a turn
   just before the EOF, it finishes that turn and the reader tracks it as a
   self-woken task, which blocks the exit. The closer waits up to 20 s for the
   processes and joins their readers; one still running vetoes the exit and
   stays a busy reason until it is gone. A message or stdin read during this
   phase sets `_vetoed`; the middleware holds that message until the phase
   ends (bounded 30 s; the process waits and reader joins share the 20 s
   deadline, so the close stays inside it).

   A closed runtime is out of the registry, and the foreign-process checks
   skip this PID, so nothing else would stop a send from resuming a second
   CLI on the session while the closed one still runs (after a veto, or a
   turn it started at the EOF). `_PairLock.__enter__` therefore calls
   `wait_for_closed_runtime`: it waits for that CLI, bounded by the lock's
   timeout and `pair_stop`, then refuses NOT DELIVERED ("retry");
   `RuntimeRegistry.get_or_start` refuses outright as the belt.
3. `busy_reasons(quiet=0)`, then under `_gate`: not vetoed, nothing in
   flight, no stdin bytes since step 1. Set `runtime._SHUTTING_DOWN` (any
   spawn now fails as NOT DELIVERED) and phase `committed`. A veto resets the
   phase and the check retries at the next interval.
4. One stderr line: `code updated on disk (<old> -> <new>; code <hash> ->
   <hash>); idle, exiting so the next call starts the new code`. The server's
   own log is its stderr; Claude Code keeps it in the server's `mcp-logs-*`.
5. `completion.shutdown()`, then the atexit handlers (`atexit._run_exitfuncs`,
   at most 5 s) without the own-task sweep (the gate proved there is no own
   task, and the sweep re-reads every task file): `_shutdown_runtimes` finds
   an empty registry, so it publishes no handoff receipt, and
   `activity.shutdown()` closes each activity file as `exited` with nothing
   lost. Then 0.5 s for late replies (below) and `os._exit(0)` (the stdin
   reader thread is blocked in a read; a normal interpreter exit would wait
   for it, which is why the EOF path uses `os._exit` too).

## The race that remains

A message that reaches the middleware after the commit is refused before any
work, with an MCP error: "claude-squared is restarting to load updated code;
this call was not run. Call again: the next call starts the new server."
That reply has the handlers' time plus 0.5 s to be written. A message the host
writes after that, or one still unread in the pipe at `os._exit`, gets no
reply: the host sees the server's connection close (live check 2 below).
Closing the window fully needs the host's cooperation.

## Tests

- `tests/test_self_update.py` (offline runner suite `self_update`):
  detection (settle, touch, version text, no hashing while unchanged), the
  host gate, each idle-gate condition, the graceful close (no tree-kill, a
  runtime that won't exit vetoes, a request mid-close vetoes), the
  middleware's wait and refusal, the import check (compile, import, cwd
  shadowing, side effects skipped, timeouts not cached), the exit handlers'
  bookkeeping and the skipped own-task sweep, the setting (off, env override,
  unreadable file); and end-to-end runs of a real server from a copy of the
  package over stdio: exits 0 when idle with no loss, handoff or crash marks;
  another host stays up; a call after the commit gets the explicit error;
  an import failure stays up, logs once, exits after the fix.
- Live checks: below.

## Live checks

All on 2026-12-11, Claude Code 2.1.339 headless (stream-json), Haiku, a
private `CLAUDE_HOME`, `--strict-mcp-config --setting-sources local`; the
server ran from a copy of the package behind a wrapper that logged stdin
traffic and stderr (interval 5 s, quiet 30 s, `CLAUDE_SQUARED_AUTO_UPDATE_TEST_HOLD`
to widen the commit-to-exit window).

1. First build (tree-kill close, since replaced): exit 39 s after the last
   call, no host traffic in between (no pings; the host's first message is
   `server/discover`, which FastMCP rejects harmlessly); the next call started
   a new server on the new code and resumed the pair's session.
2. Graceful close, a persistent and a plain Haiku pair, both warm. After
   `ONE` from each and a code change, the server committed 38 s after the last
   activity; both CLIs exited on stdin EOF (the closer waited for them). A
   call sent during a 45 s hold got the refusal as a tool error
   (`is_error=True`). The next call started a new server: `pair_runtimes`
   showed the new code, and both pairs (the persistent one included) spawned
   fresh runtimes, resumed their sessions and answered `TWO`. Afterwards: no
   handoff receipt, all four tasks `done`, every activity file `exited` with
   nothing lost, both `main.log`s with no loss, crash or stop lines.
3. A call cut off: the wrapper withheld one call from the server after its
   exit line. The host's call ended with the tool error `Connection closed`
   when the server exited (20 s later, the hold); the next call started a new
   server and returned the new code. (Run 2's last turn was lost to a bug in
   the wrapper that withheld calls from the successor too; run 3 redid it.)
