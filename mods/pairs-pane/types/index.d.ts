export type PairWatch = {
  session_id: string; cwd: string | null; hook_pid: number;
  started_at: string; elapsed_s: number; verified: boolean;
}
export type SubAgent = { id: number; type: string; description?: string; status: string; at?: string | null }
// The turn a busy pair is on: its activity turn, else its newest executing task.
export type PairTurn = {
  runtime?: "appserver";
  task_id: string | null; kind: 'send' | 'self_woken' | 'task'; started_at: string | null;
  message?: string | null;
  woke_after?: { kind: string; description: string; status: string; ended_at: string | null }[];
  // message: null when the task file is over the read limit or budget, or gone.
  last_send?: { task_id: string; message: string | null; at: string | null } | null;
  steer_count?: number; last_steer?: { at: string | null; preview: string } | null;
}
// preview: "" when the task's message could not be read.
// editable (reader with claude-squared 0.26): queued by a pair_queue server that is
// still alive; absent from an older reader.
export type QueuedSend = { task_id: string | null; preview: string; at: string | null; editable?: boolean }
// One conversation item from main.log (reader 0.4.0), oldest first; the pane reverses it.
// `turn` counts dividers within the reader's window (0 before the first one).
export type ConvItem = {
  kind: 'turn' | 'send' | 'steer' | 'text' | 'reply' | 'to_session' | 'from_session' | 'event';
  turn: number; at: string | null; date: string | null;
  // null on the latest reply: the pane draws detail.reply.
  text: string | null;
  // task: a turn's send, or (events 'queued send edited' / 'cancelled') the queued send's 8-char id.
  start?: 'send' | 'self_woken' | 'compaction'; task?: string | null; continues?: string | null;
  // compaction: on the latest reply when the latest task was a compaction, drawn as one.
  latest?: boolean; truncated?: boolean; compaction?: boolean;
  // On a divider: the turn's denied tool calls (logged, or the task record's count when higher).
  denied?: number;
  // On a send's divider: the self-woken turns that continued it (8-char task ids, at most 3) and,
  // past 3, how many in all.
  continued?: string[]; continued_count?: number;
  to?: string; tag?: string; label?: string;
  // Reader 0.5.0: `text` is main.log's preview, cut at the log's cap (a send's 300
  // characters, a [text] line's 400, a steer's 2000); the full text is read when the
  // item opens, from `ref`'s task record (the turn's 8-char task) or the transcript.
  more?: boolean; ref?: string | null;
  // The event 'queued send sent now' (reader 0.5.0): the running task's 8-char id it joined.
  into?: string | null;
}
// An older conversation item's full text, read when it opens, by "pair|item key".
// `text` null with a `note`: only the preview exists (`retry`: the read itself failed).
export type FullView = { loading: boolean; text?: string | null; note?: string | null; retry?: boolean }
export type ConvFilter = 'all' | 'messages'
// A card's Details sections the person opened or closed; absent = the default.
export type SectionsView = { conversation?: boolean; tools?: boolean; subagents?: boolean }
export type PairRow = {
  name: string; backend: string; model: string;
  // 'queued': waiting only on undelivered sends, not working.
  status: string;
  elapsed_s: number | null;
  turn?: PairTurn | null;
  queued?: QueuedSend[]; queued_count?: number;
  detail?: { reply: string | null; reply_at: string | null; outcome?: string | null;
    reply_interim?: boolean; logs: string[]; note: string | null;
    subagents?: SubAgent[]; focus?: { id: number; type: string; description: string; status: string };
    conversation?: ConvItem[] } | null;
  partial?: boolean;
  compact?: boolean; details_skipped?: boolean;
  finished_at?: string | null; finished_ago_s?: number | null; outcome?: string | null;
  context: {
    used: number | null; window: number | null; percent: number | null;
    alert_at: number | null; above_alert: boolean;
  } | null;
  watches: PairWatch[];
}
export type PairsView = { rows: PairRow[]; error: string | null; notice: string | null; session: string; home: string; budget_limited?: boolean }
export type EntryView = { pair: string; key: string; tag: string | null; loading: boolean;
  input?: string; output?: string; language?: string; status?: string | null; note?: string | null }
export type TranscriptLine = { role: 'user' | 'assistant' | 'notification'; at: string | null; text: string; note?: string; label?: string }
// `end` is the page asked for (null = the file's end, refreshed on the timer);
// `history` the ends of the newer pages left behind by Older, newest last.
export type TranscriptView = { pair: string; end: number | null; history: (number | null)[]; loading: boolean;
  lines: TranscriptLine[]; note: string | null; older: number | null; newer: boolean;
  start?: number; size?: number
  // Latest only: the newest record's time of any kind, and the tool calls
  // since the newest message (the reader counts to 100: shown as 99+).
  // `status`: the pair's, as its card has it (busy, stopped, crashed, …; null unknown).
  activity?: { at: string | null; tools: number; status?: string | null } | null }
// A pair card's send box and interrupt, by pair.
export type ControlView = {
  composing?: boolean; draft?: string; sending?: boolean;
  armed?: { steered: boolean } | null; stopping?: boolean;
  // warning (0.5.0): neither done nor refused, as a Send now whose delivery is uncertain.
  hint?: string | null; reply?: { text: string; error: boolean; warning?: boolean } | null;
  // 0.4.0 queued sends: the send box edits this task instead of sending
  // (shown without the pane prefix; saved with it, whoever wrote the original);
  // `foreign`: another session manages the pair, so the note says it was likely its send;
  // the task whose full text is being read, whose Cancel is armed, whose
  // save or cancel is in flight.
  editing?: { task: string; foreign?: boolean } | null;
  loadingEdit?: string | null; queueArmed?: string | null; queueBusy?: string | null;
  // 0.5.0: the queued send whose Send now is in flight.
  sendingNow?: string | null;
}

declare module 'claude-code' {
  interface PluginState {
    'pairs-pane': { view: PairsView; all: boolean; expanded: string[]; idle: boolean;
      replies: string[]; logs: string[]; transcript: Shaped<TranscriptView | null>;
      entry: EntryView | null; focus: Record<string, number>; controls: Record<string, ControlView>;
      conv: Record<string, ConvFilter>; sections: Record<string, SectionsView>; items: Record<string, string[]>;
      fulls: Record<string, FullView> }
  }
}
