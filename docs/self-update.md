# Quiet self-update (0.27)

An outdated server exits at a fully idle moment, and the host starts the new
code at the next pair tool call. User-facing summary: README "Updates". Code:
`src/claude_squared/self_update.py`.

## What it relies on (measured)

- Claude Code restarts a stdio MCP server that exited cleanly (code 0) after
  answering a call: the next tool call for that server spawns a fresh process
  and succeeds normally (no error, no retry); the init event shows the server
  "connected". Probed 2026-12-11 headless (stream-json) on CLI 2.1.332 and
  Desktop's bundled 2.1.345, and seen again in the live check below on 2.1.339.
- The Desktop extension (`.mcpb`) does not self-update: its entry point
  (`extension/server/main.py`) calls `mcp.run()` directly, not
  `server.run()`, so the check thread never starts. Desktop owns extension
  updates and restarts its servers itself. Whether Desktop's own (non-Claude
  Code) MCP host restarts an exited server is not measured.

## Detection

- Baseline at server import (`self_update.install`): the stat fingerprint
  (relative path, size, `mtime_ns` of every `.py` under the package, without
  `__pycache__`) and a content hash, plus the loaded `__version__`.
- Every 60 s (`CLAUDE_SQUARED_AUTO_UPDATE_INTERVAL`) the check thread
  recomputes the stat fingerprint only. A change must be seen twice in a row
  (the tree held still for an interval, so a merge or install in progress is
  not acted on). Then the contents are hashed once per new stat fingerprint;
  identical contents (a touch) move the baseline.
- The setting is read only once the code is outdated: `auto_update` in
  `defaults.json` (default on); `CLAUDE_SQUARED_AUTO_UPDATE=on|off` overrides.

## Idle gate

`busy_reasons()` must be empty:

- no MCP message in flight (`GateMiddleware.on_message` counts every message)
  and none, nor any stdin bytes (`note_input`, called by the stdin reader in
  `runtime._EofInput`), in the last 30 s (`CLAUDE_SQUARED_AUTO_UPDATE_QUIET`).
  The stdin timestamp covers a request read but not yet dispatched;
- per warm runtime: no turn scope (open or closing), `pending_work()` empty
  (background tasks, a pending wake-up, a self-woken turn), `_input_lock` free;
- no async task owned by this process with status `running` (queued sends and
  Codex turns, in-process or detached, are running tasks), no result kept in
  `_unsaved_results`;
- no in-process pair lock held (`server._held_pair_locks`; `threading.Lock`
  `.locked()`; filelock's `is_locked` is thread-local and useless here).

A probe that raises counts as busy. A blocking `pair_send` whose client
cancelled leaves the middleware count, but its worker thread still holds the
pair lock and the runtime's scope, so it still blocks the exit.

Then the new code must import: `sys.executable -c "import claude_squared.server"`
with the server's environment, 60 s timeout, cached per content hash. A
failure keeps the server up and is logged once to stderr; a later change is
checked again. The child runs the package's import-time side effects (it
rewrites `wait.py` / `auto_watch.py` and sweeps dead owners' orphaned tasks),
which is what any newly started server does.

## Exit sequence

1. Re-check `busy_reasons` (the import check took time; a self-wake opens with
   no request). Under `_gate`: nothing in flight, quiet window met; phase
   `evicting`.
2. Evict each idle runtime through `RuntimeRegistry.evict_if_current` (the
   idle evictor's path: reader retired first, then the tree). A message or
   stdin read during this phase sets `_vetoed`; the middleware holds that
   message until the phase ends (bounded 30 s), so it never races an evict.
3. `busy_reasons(quiet=0)`, then under `_gate`: not vetoed, nothing in
   flight, no stdin bytes since step 1. Set `runtime._SHUTTING_DOWN` (any
   spawn now fails as NOT DELIVERED) and phase `committed`. A veto resets the
   phase and the check retries at the next interval.
4. One stderr line: `code updated on disk (<old> -> <new>; code <hash> ->
   <hash>); idle, exiting so the next call starts the new code`. The server's
   own log is its stderr; Claude Code keeps it in the server's `mcp-logs-*`.
5. `completion.shutdown()`, then the process's atexit handlers
   (`atexit._run_exitfuncs`, at most 5 s): `_shutdown_runtimes` finds an empty
   registry, so `stop_all(graceful=True)` publishes no handoff receipt and
   `activity.shutdown()` closes each activity file as `exited` with nothing to
   mark lost; the own-PID orphan sweep finds no running task. Then
   `os._exit(0)` (the stdin reader thread is blocked in a read; a normal
   interpreter exit would wait for it, which is why the EOF path uses
   `os._exit` too).

## The race that remains

A message the host writes after step 3 is never answered: the middleware parks
it and the process exits. The host sees the connection close for that call;
its next call starts the new server. The window is step 4–5 (normally
milliseconds, at most the 5 s handler budget). Bytes already in the pipe but
not yet read when the commit happens are in the same window. Closing the
window needs the host's cooperation (no MCP message for "about to exit").

## Tests

- `tests/test_self_update.py` (offline runner suite `self_update`): detection
  (settle, touch, version text, no hashing while unchanged), each idle-gate
  condition, eviction and veto, the middleware's wait and park, the import
  check (real child interpreter), the exit handlers' bookkeeping, the setting
  and env override, the thread's stop; and two end-to-end runs of a real
  server from a copy of the package over stdio (exits 0 when idle with no
  loss/handoff/crash marks; stays up on an import failure, logs once, exits
  after the fix).
- Live check 2026-12-11: a headless Haiku session (CLI 2.1.339, stream-json,
  `--strict-mcp-config`) with a private `CLAUDE_HOME`, the server started from
  a copy of the package through a stdin-logging wrapper (interval 5 s, quiet
  30 s). Turn 1: `pair_create` (Haiku), `pair_send` → `ONE`,
  `pair_runtimes` shows the warm runtime. Then a marker was added to
  `pair_runtimes`' output in the copy. The server logged the update line 39 s
  after the last call and exited 0; the host sent nothing in between (no
  pings; its first message at startup is `server/discover`, which this
  FastMCP rejects as an unknown request, harmlessly). Turn 2: the next call
  started a new server, `pair_runtimes` returned the marker (new code), and
  `pair_send` → `TWO` resumed the same session on a fresh runtime. Afterwards:
  no handoff receipt, both tasks `done`, the old server's activity file
  `exited` with nothing lost, `main.log` with no loss or crash lines.
