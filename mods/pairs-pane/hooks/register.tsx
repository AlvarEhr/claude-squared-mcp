import { atom, read, update } from 'claude-code'
import type { EngineInterface, PluginOptions, Register } from 'claude-code'
import type { ControlView, ConvFilter, ConvItem, EntryView, FullView, PairRow, PairTurn, PairsView, SectionsView, TranscriptView } from '../types'
import { instant, localTime } from './time'

const PANE = 'pairs'
const view = atom({ plugin: 'pairs-pane', key: 'view' } as const,
  { rows: [], error: null, notice: null, session: '', home: '' } as PairsView)
const all = atom({ plugin: 'pairs-pane', key: 'all' } as const, false)
const expanded = atom({ plugin: 'pairs-pane', key: 'expanded' } as const, [] as string[])
const idle = atom({ plugin: 'pairs-pane', key: 'idle' } as const, false)
const replies = atom({ plugin: 'pairs-pane', key: 'replies' } as const, [] as string[])
const logs = atom({ plugin: 'pairs-pane', key: 'logs' } as const, [] as string[])
// The tag declines an offset-paged view an earlier version stored, which outlives a reload.
const transcript = atom({ plugin: 'pairs-pane', key: 'transcript' } as const, null as TranscriptView | null,
  { shape: 'transcript-end-1' })
const entry = atom({ plugin: 'pairs-pane', key: 'entry' } as const, null as EntryView | null)
// The sub-agent whose activity a pair's card shows instead of the pair's own, by pair.
const focus = atom({ plugin: 'pairs-pane', key: 'focus' } as const, {} as Record<string, number>)
const controls = atom({ plugin: 'pairs-pane', key: 'controls' } as const, {} as Record<string, ControlView>)
// By pair: the conversation's All | Messages switch, the Details sections the
// person opened or closed, and the conversation items toggled from their default.
const conv = atom({ plugin: 'pairs-pane', key: 'conv' } as const, {} as Record<string, ConvFilter>)
const sections = atom({ plugin: 'pairs-pane', key: 'sections' } as const, {} as Record<string, SectionsView>)
const items = atom({ plugin: 'pairs-pane', key: 'items' } as const, {} as Record<string, string[]>)
// By "pair|item key": an older item's full text, read when it opens (main.log keeps previews).
const fulls = atom({ plugin: 'pairs-pane', key: 'fulls' } as const, {} as Record<string, FullView>)

// Pane sends carry this so the pair, and anyone reading its log, can tell them
// from its manager's. Pinned: the server and the pair see these exact words.
export const PANE_PREFIX = '[From the user via the Pairs pane, not your manager] '
// pair_send_async names its task on a line of its own: first, or after the reason.
export const TASK_RE = /^Async task: (\S+)/m

function fromPane(text: string): string {
  return text.startsWith(PANE_PREFIX) ? `you (pane): ${text.slice(PANE_PREFIX.length)}` : text
}

function oneLine(text: string, limit: number): string {
  const flat = text.replace(/\s+/g, ' ').trim()
  return flat.length > limit ? `${flat.slice(0, limit - 1)}…` : flat
}

// A message or preview the reader could not read (too large, over budget, gone)
// arrives null or empty; say so instead of drawing nothing.
function preview(text: string | null | undefined, limit: number): string {
  return typeof text === 'string' && text.trim() ? oneLine(fromPane(text), limit) : '(message not readable)'
}

// What a turn is, for telling a new turn from the one a card (or an armed interrupt) saw.
function turnKey(turn: PairTurn | null | undefined): string {
  return turn ? `${turn.task_id ?? ''}|${turn.started_at ?? ''}` : ''
}

// A steer is news only when it came after the turn's own message.
function steered(turn: PairTurn): boolean {
  if (!turn.last_steer) return false
  const steer = instant(turn.last_steer.at)
  const start = instant(turn.started_at)
  return steer == null || start == null || steer > start
}

function tokens(value: number | null | undefined): string {
  if (value == null) return '—'
  return value >= 1000000 ? `${Math.round(value / 100000) / 10}M` : value >= 1000 ? `${Math.round(value / 100) / 10}k` : String(value)
}

function duration(seconds: number | null): string {
  if (seconds === null) return 'unknown'
  const n = Math.max(0, Math.floor(seconds))
  if (n < 60) return `${n}s`
  if (n < 3600) return `${Math.floor(n / 60)}m${n % 60}s`
  return `${Math.floor(n / 3600)}h ${Math.floor(n % 3600 / 60)}m`
}

function knownContext(row: PairRow): boolean {
  return row.context?.percent != null && Number.isFinite(row.context.percent)
    && row.context.used != null && row.context.window != null
}

function contextColor(row: PairRow): string {
  if (!knownContext(row)) return 'gray'
  const context = row.context!
  if (context.above_alert || (context.alert_at != null && context.used! >= context.alert_at)) return 'red'
  if (context.alert_at != null && context.used! >= context.alert_at * 0.8) return 'yellow'
  return 'blue'
}

function contextIndicator(row: PairRow): string {
  if (!knownContext(row)) return '○'
  return ['○', '◔', '◑', '◕', '●'][Math.max(0, Math.min(4, Math.round(row.context!.percent! / 25)))]
}

function contextBar(row: PairRow): string {
  const filled = Math.max(0, Math.min(10, Math.floor(row.context!.percent! / 10)))
  return '█'.repeat(filled) + '░'.repeat(10 - filled)
}

function modelLabel(row: PairRow): string {
  const model = row.model.replace(/^.*\//, '').replace(/\[.*\]$/, '')
  return model.replace(/^(claude|gpt)-/, '').replace(/-\d{8}$/, '')
    .replace(/(\d)-(\d)/g, '$1.$2')
    .split('-').map(word => word.charAt(0).toUpperCase() + word.slice(1)).join(' ')
}

function foreground(row: PairRow): boolean {
  return row.status === 'busy' || row.status === 'queued' || row.status === 'needs attention' || row.status === 'orphaned'
    || row.status === 'crashed' || row.watches.length > 0
}

function interrupted(outcome: string | null | undefined): boolean {
  return ['orphaned', 'failed', 'stopped', 'crashed'].includes(outcome || '')
}

function recent(row: PairRow): boolean {
  return row.finished_ago_s != null && row.finished_ago_s <= 7200
}

function orderRows(a: PairRow, b: PairRow): number {
  const group = (row: PairRow) => row.status === 'busy' ? 0 : row.status === 'queued' ? 1 : foreground(row) ? 2 : recent(row) ? 3 : 4
  return group(a) - group(b) || (group(a) === 3 ? (a.finished_ago_s || 0) - (b.finished_ago_s || 0) : 0)
    || a.name.localeCompare(b.name)
}

function statusLabel(row: PairRow): string {
  if (row.details_skipped) return `${row.status === 'busy' ? 'working · ' : ''}details skipped (budget)`
  if (row.status === 'busy') return `working${row.elapsed_s == null ? '' : ` · ${duration(row.elapsed_s)}`}`
  // Undelivered sends only: the pair has not started on them.
  if (row.status === 'queued') return `queued${row.queued_count ? ` · ${row.queued_count}` : ''}`
  if (interrupted(row.status) || interrupted(row.outcome)) {
    const at = localTime(row.finished_at)
    return `${interrupted(row.status) ? row.status : row.outcome}${at ? ` · ${at}` : ''}`
  }
  const status = row.status !== 'needs attention' && (row.outcome === 'failed' || row.outcome === 'stopped') ? row.outcome : row.status
  if (!row.finished_at || row.finished_ago_s == null) return status
  const at = localTime(row.finished_at)
  const ago = row.finished_ago_s < 60 ? 'just now' : row.finished_ago_s < 3600
    ? `${Math.floor(row.finished_ago_s / 60)} min ago` : `${Math.floor(row.finished_ago_s / 3600)} h ago`
  return `${status} · finished ${at} (${ago})`
}

const RING: Record<string, string> = { red: '#e5484d', yellow: '#e5a00d', blue: '#3e7bfa', gray: '#8a8a8a' }

// A small filling ring, like the desktop's own context indicator.
function ring(row: PairRow): string {
  const percent = knownContext(row) ? Math.max(0, Math.min(100, row.context!.percent!)) : 0
  const circumference = 2 * Math.PI * 5.5
  return '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 14 14">'
    + '<circle cx="7" cy="7" r="5.5" fill="none" stroke="#8a8a8a" stroke-opacity="0.3" stroke-width="2.5"/>'
    + `<circle cx="7" cy="7" r="5.5" fill="none" stroke="${RING[contextColor(row)]}" stroke-width="2.5" `
    + `stroke-dasharray="${(circumference * percent / 100).toFixed(2)} ${circumference.toFixed(2)}" transform="rotate(-90 7 7)"/></svg>`
}

function statusColor(row: PairRow): string | undefined {
  if (row.status === 'busy') return 'success'
  if (row.status === 'crashed' || row.outcome === 'crashed') return 'error'
  if (row.status === 'needs attention' || interrupted(row.status) || interrupted(row.outcome)) return 'warning'
  return undefined
}

function watchLabel(row: PairRow, session: string): string {
  return row.watches.map(w => `watched by ${w.session_id === session ? 'this session' : `session ${w.session_id.slice(0, 8)}`}`
    + ` · ${duration(w.elapsed_s)}${w.verified ? '' : ' · unverified'}`).join(', ')
}

function replyHeading(row: PairRow): string {
  const d = row.detail!
  const at = localTime(d.reply_at)
  if (interrupted(d.outcome)) return `No reply (turn ${d.outcome})${at ? ` · ${at}` : ''}`
  // A busy pair's last reply is not the running turn's: either that turn's own
  // interim answer (background work continued) or an earlier turn's.
  if (row.status === 'busy') return d.reply_interim ? `Interim reply${at ? ` · ${at}` : ''} · background work continued`
    : `Latest reply${at ? ` · ${at}` : ''} · a newer turn is running`
  return `Latest reply${at ? ` · ${at}` : ''}`
}

// A turn's message as a card shows it collapsed: a few lines, never a wall.
function excerpt(message: string): string {
  const lines = message.split('\n')
  const head = lines.slice(0, 3).join('\n')
  return head.length > 300 ? `${head.slice(0, 299)}…` : lines.length > 3 ? `${head} …` : head
}

// The first lines of a markdown reply, closing a code fence the cut left open.
function clip(lines: string[]): string {
  const head = lines.slice(0, 12)
  const fences = head.filter(line => /^\s*(```|~~~)/.test(line)).length
  return head.join('\n') + (fences % 2 ? '\n```' : '') + (lines.length > 12 ? '\n\n…' : '')
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

// Today's local date as main.log's markers write it.
function localDay(now = new Date()): string {
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`
}

// When a conversation item happened: HH:MM, after the day when that is not today.
export function itemWhen(item: Pick<ConvItem, 'at' | 'date'>, today = localDay()): string {
  const time = typeof item.at === 'string' ? item.at.slice(0, 5) : ''
  const day = /^(\d{4})-(\d\d)-(\d\d)$/.exec(typeof item.date === 'string' ? item.date : '')
  const label = day && item.date !== today
    ? `${MONTHS[Number(day[2]) - 1] || day[2]} ${Number(day[3])}${day[1] !== today.slice(0, 4) ? ` ${day[1]}` : ''}` : ''
  return [label, time].filter(Boolean).join(' ')
}

// A turn's divider: what started it, when, and the send behind it.
export function dividerLine(item: ConvItem, today = localDay()): string {
  const when = itemWhen(item, today)
  const parts = item.start === 'self_woken'
    ? ['self-woken', when, item.continues ? `continues send ${item.continues}` : '']
    : item.start === 'compaction' ? ['compaction', when]
    : ['turn', when, item.task ? `send ${item.task}` : '']
  // The self-woken turns that went on with this send: its report may be there.
  const continued = Array.isArray(item.continued) ? item.continued.filter(id => typeof id === 'string' && id) : []
  const more = typeof item.continued_count === 'number' ? Math.max(item.continued_count, continued.length) : continued.length
  if (more === 1) parts.push(`continued in self-woken ${continued[0]}`)
  else if (more > 1) parts.push(`continued in ${more} self-woken turns`)
  // Denied tool calls in the turn (reader 0.4.1: logged, or the task record's count).
  if (typeof item.denied === 'number' && item.denied > 0) parts.push(`${item.denied} blocked`)
  return `── ${parts.filter(Boolean).join(' · ')} ──`
}

const QUEUE_EVENTS = new Set(['queued send edited', 'queued send cancelled', 'queued send sent now'])

// The Messages switch keeps who said what to whom; the pair's own narration and events go.
const MESSAGE_KINDS = new Set(['turn', 'send', 'steer', 'reply', 'to_session', 'from_session'])
const LATEST: ConvItem = { kind: 'reply', latest: true, turn: 0, at: null, date: null, text: null }

// What the conversation draws: turns newest first, each headed by its divider,
// its items newest first. Items before the window's first divider have none and
// stay at the bottom. An older reader sends no items (or an unreadable log
// none): the latest reply then stands alone, as it used to.
export function conversationItems(list: ConvItem[] | null | undefined, filter: ConvFilter): ConvItem[] {
  const source = Array.isArray(list) ? list.filter(item => item && typeof item.kind === 'string') : []
  const groups: { divider: ConvItem | null; items: ConvItem[] }[] = [{ divider: null, items: [] }]
  for (const item of source.length ? source : [LATEST]) {
    if (item.kind === 'turn') groups.push({ divider: item, items: [] })
    else if (filter === 'all' || MESSAGE_KINDS.has(item.kind)) groups[groups.length - 1].items.push(item)
  }
  // Under Messages, a divider whose turn holds no message left says nothing.
  return groups.reverse().flatMap(group => [
    ...(group.divider && (filter === 'all' || group.items.length) ? [group.divider] : []), ...group.items.reverse()])
}

// A conversation item's identity across refreshes (turn numbers shift as the
// reader's window slides). The latest reply is keyed by its time, so a new
// reply opens expanded again.
function itemKey(item: ConvItem, replyAt: string | null | undefined): string {
  if (item.kind === 'reply' && item.latest) return `latest|${replyAt ?? ''}`
  return [item.kind, item.date ?? '', item.at ?? '', item.task ?? item.tag ?? '', (item.text ?? '').slice(0, 40)].join('|')
}

type LogEntry = { at: string; kind: string; text: string; color?: string; dim?: boolean; quiet?: boolean; tag?: string; sub?: number }

// Codex item types, named as a reader would say them.
const CODEX_TOOLS: Record<string, string> = {
  command_execution: 'shell', file_change: 'edit', collab_tool_call: 'agent', mcp_tool_call: 'mcp', web_search: 'search',
}

// Log text flattens newlines to " / " and keeps JSON escapes; drop rules and doubled backslashes.
function tidy(text: string): string {
  return text.replace(/\\\\/g, '\\').replace(/(?:\s*\/\s*)?[-=.~_*]{4,}(?:\s*\/)?/g, ' ')
    .replace(/(?:\s\/\s*){2,}/g, ' / ').replace(/\s+/g, ' ').replace(/^\s*\/\s*|\s*\/\s*$/g, '').trim()
}

// main.log lines read "[HH:MM:SS] [T-n] [kind] text"; time, turn and kind are each optional.
// A sub-agent's own events add "[sub-agent #N] " after the time (claude-squared 0.23.1).
const SUB_LABEL = String.raw`(?:\[sub-agent(?: #\d+)?\]\s*)?`
const TAG_RE = new RegExp(String.raw`^(?:\[\d\d:\d\d:\d\d\]\s*)?` + SUB_LABEL + String.raw`\[(T-\d+|toolu_\w+)\]`)
const LAUNCH_RE = new RegExp(String.raw`^(?:\[(\d\d:\d\d):\d\d\]\s*)?` + SUB_LABEL + String.raw`(?:\[T-\d+\]\s*)?\[(->|<-) sub-agent #(\d+)(?:: ([^\]]+))?(?: returned)?\]\s*(?:launching:\s*)?([\s\S]*)$`)
// The server's own lines (claude-squared 0.24): "[steer <uuid>] message" when a
// message joined the running turn, "[send <task_id>] preview" when a send's turn
// opened, and the self-woken banner. Ids are bookkeeping; the words are the news.
const MARK_RE = new RegExp(String.raw`^(?:\[(\d\d:\d\d):\d\d\]\s*)?` + SUB_LABEL + String.raw`(?:\[T-\d+\]\s*)?\[(steer|send) [^\]\s]+\]\s*([\s\S]*)$`)
const WOKE_RE = /^(?:\[(\d\d:\d\d):\d\d\]\s*)?=== SELF-WOKEN TURN \(/
const LINE_RE = new RegExp(String.raw`^(?:\[(\d\d:\d\d):\d\d\]\s*)?` + SUB_LABEL + String.raw`(?:\[(?:T-\d+|toolu_\w+)\]\s*)?(?:\[(?:sub-)?([a-z_]+(?::[a-z_]+)?)( ERR)?\]\s*)?([\s\S]*)$`)

// A denied tool call: the reader writes each as one "[T-n] [denied] Tool(args) — reason"
// line (read_pairs.py denial()). Shown as the command, then why.
function deniedText(body: string): string {
  const call = /^([\w.-]+)\(([\s\S]*?)\)(?: — ([\s\S]*))?$/.exec(body)
  if (!call) return body
  const [, name = '', args = '', reason = ''] = call
  const command = /"command"\s*:\s*"((?:[^"\\]|\\.)*)/.exec(args)?.[1]
  const what = command != null ? command.replace(/\\n/g, ' ').replace(/\\(["\\])/g, '$1') : args
  return `${name.replace(/^mcp__.+?__/, '')}: ${what}${reason ? ` — ${reason}` : ''}`
}

export function parseLog(line: string): LogEntry {
  const parsed = parseRaw(line)
  const tag = TAG_RE.exec(line)?.[1]
  return { ...parsed, text: tidy(parsed.text), ...(tag ? { tag } : {}) }
}

function parseRaw(line: string): LogEntry {
  const woke = WOKE_RE.exec(line)
  if (woke) return { at: woke[1] || '', kind: 'woke', text: 'resumed on its own after background work', dim: true }
  const mark = MARK_RE.exec(line)
  if (mark) {
    const [, at = '', kind = 'send', body = ''] = mark
    return kind === 'steer' ? { at, kind, text: fromPane(body), color: 'permission' } : { at, kind, text: fromPane(body) }
  }
  const launch = LAUNCH_RE.exec(line)
  if (launch) {
    const [, at = '', arrow, id, type, body = ''] = launch
    return arrow === '->' ? { at, kind: 'sub-agent', text: `#${id} ${type || ''} · ${body}`, color: 'merged', sub: Number(id) }
      : { at, kind: '↩ sub-agent', text: `#${id} returned`, dim: true, sub: Number(id) }
  }
  const match = LINE_RE.exec(line)
  if (!match) return { at: '', kind: '', text: line }
  const [, at = '', kind = '', failed, body = ''] = match
  if (kind === 'user') return { at, kind: 'brief', text: body, dim: true }
  if (kind === 'tool_use') {
    const call = /^([\w.-]+)\(([\s\S]*?)\)?$/.exec(body)
    const name = call ? call[1].replace(/^mcp__.+?__/, '') : 'tool'
    return { at, kind: CODEX_TOOLS[name] || name, text: call ? call[2] : body, color: 'suggestion' }
  }
  if (kind === 'tool_result') return failed
    ? { at, kind: '↳ failed', text: body.replace(/^exit \d+\s*/, ''), color: 'error' }
    : { at, kind: '↳', text: body.replace(/^exit 0\s*/, ''), dim: true, quiet: true }
  if (kind === 'error') return { at, kind: 'error', text: body, color: 'error' }
  if (kind === 'denied') return { at, kind: 'denied', text: deniedText(body), color: 'error' }
  if (kind === 'thinking' || kind === 'summary') return { at, kind: 'thinking', text: body, dim: true }
  if (kind === 'text') return { at, kind: 'says', text: body, color: 'claude' }
  if (kind.startsWith('system:')) return { at, kind: kind.slice(7).replace(/_/g, ' '), text: body, dim: true }
  return { at, kind: kind.replace(/_/g, ' '), text: body }
}

let options: PluginOptions = {}
let refreshing = false
let cancel: (() => void) | undefined
let active = true
let generation = 0
let readerCache: unknown = {}
let cacheHome = ''
let scopeCache: Record<string, PairsView> = {}
let scheduled: (() => void) | undefined
let pending = false
// Set by open, cleared by close and session end: whether a drawing may restart reads.
let wanted = false
// Bumped by session end only: a send or interrupt still in flight then must not
// write its outcome into the cleared view. Closing the pane does not bump it.
let epoch = 0
// Synchronous guards: an atom read is async, so a quick second Enter or click
// would pass a check made through one.
const sending = new Set<string>()
const stopping = new Set<string>()
const arms = new Map<string, { key: string; steers: number; cancel: () => void }>()
// Queued sends' Edit and Cancel, by "pair|task": a read, save or cancel in
// flight; and by pair, the one queued send whose Cancel is armed.
const queueing = new Set<string>()
// What the send box holds as typed, by pair: Queue after this turn is a
// Button, which gets no text of its own.
const typed = new Map<string, string>()
const queueArms = new Map<string, { task: string; cancel: () => void }>()
// Whether the pair server has pair_queue (claude-squared 0.26): the session's
// tool list says so when it lists the server's tools ('yes' / 'no'; null when
// it can't tell). When it can't, the first Edit or Cancel click asks the server
// (pair_queue with the name alone only lists): a success settles it
// (`queueProbed`), an unknown-tool refusal hides the buttons (`queueRefused`)
// until a tool list names pair_queue where it did not, or ten minutes pass
// (a server upgraded mid-session).
let queueTool: 'yes' | 'no' | null = null
let queueListedAt: number | null = null
let queueRefused = false
let queueRefusedAt = 0
let queueProbed = false
// Whether pair_queue takes send_now (claude-squared 0.31): the session's tool
// list carries names and descriptions, never input schemas, so the server's
// description naming `send_now` says so. Unknown or absent hides Send now, as
// does a server that answered a Send now as if it had no such argument.
let sendNowTool = false
let sendNowRefused = false
const QUEUE_TOOL = 'mcp__pair__pair_queue'
const QUEUE_LIST_MS = 30000
const QUEUE_RETRY_MS = 10 * 60 * 1000

function requestRefresh($: EngineInterface) {
  if (!active) return
  if (refreshing) { pending = true; return }
  if (scheduled) return
  const timer = $.clock.after(1, () => { scheduled = undefined; void refresh($) })
  scheduled = () => timer.cancel()
}

function stopPolling() {
  active = false
  generation++
  cancel?.()
  cancel = undefined
  scheduled?.()
  scheduled = undefined
  pending = false
}

async function refresh($: EngineInterface) {
  if (refreshing || !active) return
  refreshing = true
  const currentGeneration = generation
  let home = ''
  let session = ''
  try {
    const panes = await $.ui.panes()
    if (!panes.some(pane => pane.id === PANE && pane.isPlaced && pane.isShown)) return
    session = await $.session.id()
    const configured = String(options.claudeHome || '') || await $.env.get('CLAUDE_HOME')
    const user = await $.env.get('USERPROFILE') || await $.env.get('HOME')
    home = configured || (user ? `${user}/.claude` : '')
    if (!home) throw new Error('Cannot locate Claude home. Set pairs-pane.claudeHome in /config.')
    if (home !== cacheHome) { readerCache = {}; scopeCache = {}; cacheHome = home }
    const showAll = await read($, all)
    const previousView = await read($, view)
    const details = (await read($, expanded)).filter(name => previousView.rows.some(row => row.name === name
      && (showAll || row.watches.some(w => w.session_id === session)) && (foreground(row) || recent(row))))
    const page = await read($, transcript)
    // The newest page follows the pair as it works; an older page stays put.
    if (page && !page.loading && page.end !== null) return
    const request = page ? { transcript: { pair: page.pair, end: page.end } }
      : { session, all: showAll, expanded: details, cache: readerCache, focus: await read($, focus) }
    const result = await $.process.run([
      String(options.python || 'python'), '-B', `${$.plugin.root}/read_pairs.py`, '--home', home,
    ], { timeoutMs: 5000, stdin: JSON.stringify(request) })
    if (result.exitCode !== 0 || result.isStdoutTruncated) {
      throw new Error('The pair reader failed. Check pairs-pane.python in /config.')
    }
    const data = JSON.parse(result.stdout)
    if (page) {
      if (!data.transcript) throw new Error('Transcript unavailable.')
      const got = data.transcript
      // `end` stays the page asked for: the reader's own end is a number even at Latest.
      if (active && generation === currentGeneration) await update($, transcript, current => current?.pair === page.pair
        && current.end === page.end ? { ...current, lines: got.lines || [], note: got.note ?? null, older: got.older ?? null,
          newer: !!got.newer, start: got.start, size: got.size, activity: got.activity ?? null, loading: false } : current)
      return
    }
    if (!Array.isArray(data.rows)) throw new Error('The pair reader returned an invalid snapshot.')
    if (active && generation === currentGeneration) {
      readerCache = data.cache || {}
      const rows = (data.rows as PairRow[]).map(row => ({ ...row,
        // Keep collapsed detail for instant reopening, but a requested detail
        // that could not be refreshed must never retain an old physical tail.
        detail: row.detail || (!details.includes(row.name) && previousView.home === home
          ? previousView.rows.find(old => old.name === row.name && old.finished_at === row.finished_at
            && old.status === row.status && old.outcome === row.outcome && turnKey(old.turn) === turnKey(row.turn))?.detail
          : null) }))
      // Before the drawing below, which shows or hides the queued sends' buttons.
      if (rows.some(row => (row.queued || []).length > 0)) await listQueueTool($)
      const snapshot = { rows, error: data.error || null, notice: data.notice || null, session, home,
        budget_limited: !!data.budget_limited }
      scopeCache[String(showAll)] = snapshot
      if ((await read($, all)) === showAll && !(await read($, transcript))) await update($, view, () => snapshot)
    }
  } catch (error) {
    // Do not leave old waits looking live after a reader/permission failure.
    if (active && generation === currentGeneration) {
      if (await read($, transcript)) await update($, transcript, page => page ? { ...page, loading: false, note: String(error) } : null)
      else {
        scopeCache = {}
        await update($, view, () => ({ rows: [], error: String(error), notice: null, session, home }))
      }
    }
  } finally {
    refreshing = false
    if (pending && active) { pending = false; requestRefresh($) }
  }
}

// Reads the session's tool list at most every 30 s while a card lists queued
// sends. Only a list that names the pair server's other tools but not
// pair_queue hides the buttons: one naming none of them (a deferred or
// renamed server) can't tell, and the call's own refusal decides then.
async function listQueueTool($: EngineInterface) {
  try {
    const now = await $.clock.now()
    if (queueRefused && now - queueRefusedAt >= QUEUE_RETRY_MS) { queueRefused = false; queueProbed = false }
    if (queueListedAt != null && now - queueListedAt < QUEUE_LIST_MS) return
    queueListedAt = now
    const tools = await $.tool.list()
    const names = tools.map(tool => tool.name)
    const listed = names.includes(QUEUE_TOOL) ? 'yes' : names.some(name => name.startsWith('mcp__pair__')) ? 'no' : null
    const described = /\bsend_now\b/.test(tools.find(tool => tool.name === QUEUE_TOOL)?.description || '')
    // Newly described: the server was upgraded since a refusal.
    if (described && !sendNowTool) sendNowRefused = false
    sendNowTool = described
    // The tool appeared: the server was upgraded (or reconnected) since its refusal.
    if (listed === 'yes' && queueTool !== 'yes') queueRefused = false
    queueTool = listed
  } catch { queueTool = null; sendNowTool = false }
}

function start($: EngineInterface) {
  active = true
  if (!cancel) {
    const timer = $.clock.every(5000, () => { requestRefresh($) })
    cancel = () => timer.cancel()
  }
}

async function open($: EngineInterface) {
  active = true
  wanted = true
  const placed = await $.ui.open({ id: PANE, title: 'Pairs' })
  if (placed.isPlaced) {
    start($)
    requestRefresh($)
  } else stopPolling()
  return placed.isPlaced
}

async function changeScope($: EngineInterface, showAll: boolean) {
  await update($, all, () => showAll)
  if (scopeCache[String(showAll)]) await update($, view, () => scopeCache[String(showAll)])
  requestRefresh($)
}

async function toggleIdle($: EngineInterface) {
  await update($, idle, value => !value)
}

async function toggleDetail($: EngineInterface, name: string) {
  await update($, expanded, value => value.includes(name) ? value.filter(item => item !== name) : [...value, name])
  if ((await read($, expanded)).includes(name)) requestRefresh($)
}

async function toggleMore($: EngineInterface, name: string, kind: 'reply' | 'log') {
  if (kind === 'reply') await update($, replies, value => value.includes(name) ? value.filter(item => item !== name) : [...value, name])
  else await update($, logs, value => value.includes(name) ? value.filter(item => item !== name) : [...value, name])
}

const PAGE = { loading: true, lines: [], note: null, older: null, newer: false, activity: null } as const

// The Latest page's freshness line: "working · 7 tool calls since · last
// activity 14:02", the time alone with no calls since; '' when unknown.
// "working" only while the pair is busy: a stop or crash after those calls
// says so, and a status that says neither (idle, unknown) gives no word.
const ENDED = ['stopped', 'failed', 'crashed', 'orphaned']
export function freshness(activity: { at: string | null; tools: number; status?: string | null }) {
  const tools = activity.tools > 99 ? '99+ tool calls' : activity.tools === 1 ? '1 tool call' : `${activity.tools} tool calls`
  const word = activity.status === 'busy' ? 'working · '
    : activity.status && ENDED.includes(activity.status) ? `${activity.status} · ` : ''
  const at = activity.at ? `last activity ${localTime(activity.at)}` : ''
  return [activity.tools > 0 ? `${word}${tools} since` : '', at].filter(Boolean).join(' · ')
}

// The pane's scroll window is the engine's and outlives a redraw (on the
// terminal it also follows an end it was at): a page opened from a card list
// scrolled down kept that window, past the newest messages, which are drawn
// first. A new page starts at the top; the 5 s follow at Latest leaves the
// person's own scrolling alone.
async function toTop($: EngineInterface) {
  try { await $.ui.scroll({ in: PANE, to: 'start', block: 'start' }) } catch { /* no surface, or an older engine */ }
}

// Opens at the newest messages, where the pair's work is.
async function openTranscript($: EngineInterface, name: string) {
  await update($, transcript, () => ({ pair: name, end: null, history: [], ...PAGE, lines: [] }))
  requestRefresh($)
  await toTop($)
}

// Older pushes the page left behind so Newer can walk back; Latest forgets the walk.
async function pageTranscript($: EngineInterface, to: 'older' | 'newer' | 'latest') {
  let moved = false
  await update($, transcript, page => {
    const next = !page ? page
      : to === 'older' && page.older != null ? { ...page, ...PAGE, lines: [], end: page.older, history: [...page.history, page.end] }
      : to === 'newer' && page.history.length ? { ...page, ...PAGE, lines: [],
        end: page.history[page.history.length - 1] ?? null, history: page.history.slice(0, -1) }
      : to === 'latest' ? { ...page, ...PAGE, lines: [], end: null, history: [] }
      : page
    moved = next !== page
    return next
  })
  requestRefresh($)
  if (moved) await toTop($)
}

// A one-off reader request beside the snapshot queue (a tool call's detail,
// the interrupt's re-check); the snapshot's own reads stay one at a time.
async function readOnce($: EngineInterface, request: unknown): Promise<any> {
  const home = cacheHome || String(options.claudeHome || '') || await $.env.get('CLAUDE_HOME')
    || `${await $.env.get('USERPROFILE') || await $.env.get('HOME')}/.claude`
  const result = await $.process.run([String(options.python || 'python'), '-B', `${$.plugin.root}/read_pairs.py`, '--home', home],
    { timeoutMs: 5000, stdin: JSON.stringify(request) })
  if (result.exitCode !== 0 || result.isStdoutTruncated) throw new Error('the pair reader failed')
  return JSON.parse(result.stdout)
}

// One activity entry open at a time; a tool call's full input and output
// are read only when it is opened.
async function toggleEntry($: EngineInterface, pair: string, key: string, tag: string | null, sub?: number) {
  const current = await read($, entry)
  if (current?.pair === pair && current.key === key) { await update($, entry, () => null); return }
  await update($, entry, () => ({ pair, key, tag, loading: !!tag }))
  if (!tag) return
  let detail: Partial<EntryView> = { note: 'Detail unavailable.' }
  try {
    detail = (await readOnce($, { tool: { pair, tag, ...(sub == null ? {} : { sub }) } })).tool || detail
  } catch { /* the note above stands */ }
  await update($, entry, value => value?.pair === pair && value.key === key ? { ...value, ...detail, loading: false } : value)
}

// Show a sub-agent's activity in its pair's card, or (null) the pair's own again.
async function focusSub($: EngineInterface, pair: string, id: number | null) {
  await update($, focus, value => {
    const next = { ...value }
    if (id == null) delete next[pair]
    else next[pair] = id
    return next
  })
  await update($, entry, () => null)
  requestRefresh($)
}

// Picking a sub-agent shows its calls in Tool activity, so that section opens.
async function pickSub($: EngineInterface, pair: string, id: number, current: number | undefined) {
  if (current === id) { await focusSub($, pair, null); return }
  await setSection($, pair, 'tools', true)
  await focusSub($, pair, id)
}

async function setSection($: EngineInterface, pair: string, part: keyof SectionsView, open: boolean) {
  await update($, sections, value => ({ ...value, [pair]: { ...(value[pair] || {}), [part]: open } }))
}

async function setFilter($: EngineInterface, pair: string, filter: ConvFilter) {
  await update($, conv, value => ({ ...value, [pair]: filter }))
}

// Flips a conversation item from its default; the newest hundred flips are kept.
async function toggleItem($: EngineInterface, pair: string, key: string) {
  await update($, items, value => {
    const list = value[pair] || []
    return { ...value, [pair]: list.includes(key) ? list.filter(item => item !== key) : [...list, key].slice(-100) }
  })
}

// The full texts kept: the newest reads win.
const FULLS_KEPT = 40
const fullReads = new Set<string>()

function keepFulls(value: Record<string, FullView>, id: string, next: FullView): Record<string, FullView> {
  const { [id]: _old, ...rest } = value
  const ids = Object.keys(rest)
  for (const old of ids.slice(0, Math.max(0, ids.length - FULLS_KEPT + 1))) delete rest[old]
  return { ...rest, [id]: next }
}

// An older item's full text (reader 0.5.0 `item`): main.log keeps only a
// preview, so the reader finds it in the turn's task record or the transcript.
// A read that failed is retried at the next open; "not found" stands.
export async function loadFull($: EngineInterface, pair: string, key: string, item: ConvItem) {
  const id = `${pair}|${key}`
  const known = (await read($, fulls))[id]
  if (fullReads.has(id) || (known && !known.loading && !known.retry)) return
  fullReads.add(id)
  try {
    await update($, fulls, value => keepFulls(value, id, { loading: true }))
    let got: FullView
    try {
      const data = (await readOnce($, { item: { pair, kind: item.kind, ref: item.ref ?? null, text: item.text ?? '' } }))?.item
      got = typeof data?.text === 'string' && data.text ? { loading: false, text: data.text }
        : { loading: false, text: null, note: typeof data?.note === 'string' && data.note ? data.note : 'the full text could not be read' }
    } catch (error) {
      got = { loading: false, text: null, retry: true,
        note: `the pair reader failed (${error instanceof Error ? error.message : String(error)})` }
    }
    await update($, fulls, value => keepFulls(value, id, got))
  } finally { fullReads.delete(id) }
}

async function closeTranscript($: EngineInterface) {
  await update($, transcript, () => null)
  requestRefresh($)
}

// A card's control state; a write from a call that outlived its session is dropped.
async function setControl($: EngineInterface, name: string, change: (value: ControlView) => ControlView, since = epoch) {
  if (since !== epoch) return
  await update($, controls, value => ({ ...value, [name]: change(value[name] || {}) }))
}

function replyText(result: { content?: { type: string; text?: string }[] }): string {
  return (result.content || []).filter(block => block.type === 'text' && block.text).map(block => block.text).join('\n').trim()
}

// The manager reads this at its next request; it starts no turn. One line per
// reply line, and no doubled full stop where a reply line ends a sentence.
function joined(reply: string): string {
  return reply.split('\n').map(line => line.trim()).filter(Boolean).join(' · ').replace(/\.$/, '')
}

// What pair_send_async did with a steer: joined the running turn, or queued a
// new task (and why). Its other words (model, hook config) are not the pane's.
export type SendOutcome = { task: string | null; steered: boolean; reason: string | null }

export function sendOutcome(reply: string): SendOutcome {
  const task = TASK_RE.exec(reply)?.[1] ?? null
  if (/Follow-up written to the running (Claude|Codex|agy) turn/.test(reply)) return { task, steered: true, reason: null }
  const reason = /Not steered: ([\s\S]*?)\. Instead it was queued/.exec(reply)?.[1]
  return { task, steered: false, reason: reason ? oneLine(reason, 300) : null }
}

// pair_send_async's "Not steered" reasons (runtime.steer / server.py, pinned
// in tests/test_steer.py) in a few words for the pane's one line; the note to
// the manager keeps the full text. Some reasons cover several cases, which the
// card's last snapshot tells apart: "no send from this MCP server is running"
// is an idle pair, a self-woken turn, or a send this server did not start.
export type SendContext = { kind?: string | null; busy?: boolean; queued?: boolean }

// What the card showed, for a reason the server words the same for several
// cases: a running send this server can't join, another kind of turn, a busy
// pair with no turn (background work or a pending wake), sends already queued.
function whyQueued(context: SendContext): string {
  if (context.kind === 'self_woken') return 'self-woken turn'
  if (context.busy && context.kind === 'send') return 'busy with a send it cannot join'
  if (context.busy && context.kind) return 'pair busy'
  if (context.busy) return 'between turns, background running'
  if (context.queued) return 'behind queued sends'
  return 'pair idle'
}

export function shortReason(reason: string, context: SendContext = {}): string {
  if (/^no send from this MCP server is running/.test(reason)) return whyQueued(context)
  if (/^this MCP server has no warm runtime/.test(reason)) return whyQueued(context)
  const label = /^(\S+) pairs cannot be steered/.exec(reason)?.[1]
  if (label) return label
  if (/has not confirmed steering support/.test(reason)) return 'first turn'
  if (/is being stopped/.test(reason)) return 'turn being stopped'
  if (/maximum of 64 messages/.test(reason)) return 'follow-up limit reached'
  if (/no longer alive/.test(reason)) return 'runtime gone'
  // Only a default (steer=None) send words these (claude-squared 0.26); the pane's
  // Send is strict (steer=True), where they raise instead. Kept for an older pane's words.
  if (/^the running turn ended before the follow-up was delivered/.test(reason)) return 'turn ended'
  if (/per-call overrides or hard_timeout_seconds/.test(reason)) return 'overrides'
  if (/^the message is empty/.test(reason)) return 'empty message'
  return reason.split(/[:;(]/)[0]?.trim() || reason
}

// The pane's own line for a successful send.
export function sendLine(reply: string, context: SendContext = {}): string {
  const { task, steered, reason } = sendOutcome(reply)
  if (steered) return `Steered into the running turn${task ? ` · task ${task.slice(0, 8)}` : ''}`
  if (!task) return 'Sent; the reply named no task.'
  return `Queued as task ${task.slice(0, 8)}${reason ? ` · ${shortReason(reason, context)}` : ''}`
}

export function sendNote(name: string, text: string, reply: string): string {
  const quoted = text.length > 500 ? `${text.slice(0, 499)}…` : text
  const { task, steered, reason } = sendOutcome(reply)
  const head = `The user messaged pair ${name} from the Pairs pane: «${quoted}». `
  if (steered) return head + (task
    ? `It joined task ${task} (the manager's send) as a follow-up; any watch on that task still applies.`
    : 'It joined the running turn as a follow-up; any watch on that turn still applies.')
  if (!task) return `${head}The reply named no task.`
  return head + (reason ? `Not steered (${reason}); queued as task ${task}.` : `Queued as task ${task}.`)
    + ` pair_poll('${task}') for its reply (the auto-watch hook reports it if this session has one).`
}

// Queue after this turn (pair_send_async with steer=False): the pane's line and
// the manager's note. The person chose to queue it; no steer was refused.
export function queueAfterLine(reply: string): string {
  const task = TASK_RE.exec(reply)?.[1] ?? null
  return task ? `Queued after the current turn as task ${task.slice(0, 8)}` : 'Sent; the reply named no task.'
}

export function queueAfterNote(name: string, text: string, reply: string): string {
  const quoted = text.length > 500 ? `${text.slice(0, 499)}…` : text
  const task = TASK_RE.exec(reply)?.[1] ?? null
  const head = `The user messaged pair ${name} from the Pairs pane and chose to queue it after the current turn: «${quoted}». `
  if (!task) return `${head}The reply named no task.`
  return `${head}Queued as task ${task}. pair_poll('${task}') for its reply (the auto-watch hook reports it if this session has one).`
}

// Tells the manager what the person did behind its back. Closing the pane
// mid-call must not lose the note; a session that ended meanwhile (clear,
// resume) must not get it in its successor's conversation.
function tellManager($: EngineInterface, text: string, since: number) {
  if (since !== epoch) return
  void $.session.append({ message: { type: 'user', content: [{ type: 'text', text }] } }).catch(() => {})
}

// Closing the box while it edits a queued send leaves that send as it was and
// the box a plain send box again.
async function toggleCompose($: EngineInterface, name: string) {
  typed.delete(name)
  // An Edit still reading its text does not open the box when the read returns.
  await setControl($, name, value => value.editing
    ? { ...value, composing: false, editing: null, draft: undefined, hint: null, loadingEdit: null }
    : { ...value, composing: !value.composing, hint: null, loadingEdit: null })
}

// Send steers into a running turn from this session, else queues; Queue after
// this turn (steer=False) always queues behind it. One call per pair at a time.
async function sendMessage($: EngineInterface, name: string, value: string, steer = true) {
  const text = value.trim()
  if (!text) { await setControl($, name, current => ({ ...current, hint: 'Type a message first; nothing was sent.' })); return }
  if (sending.has(name)) return
  sending.add(name)
  const since = epoch
  try {
    await setControl($, name, current => ({ ...current, sending: true, hint: null, reply: null }), since)
    // What the card showed when the person sent: it names the case behind a
    // reason the server words the same for several (see shortReason).
    const shown = (await read($, view)).rows.find(row => row.name === name)
    const context: SendContext = {
      kind: shown?.turn?.kind ?? null, busy: shown?.status === 'busy', queued: shown?.status === 'queued' }
    let reply = ''
    let ok = false
    try {
      const result = await $.mcp.call('pair', 'pair_send_async', { name, message: PANE_PREFIX + text, steer })
      ok = !result.isError
      reply = replyText(result) || (ok ? 'Sent.' : 'The send failed.')
    } catch (error) { reply = error instanceof Error ? error.message : String(error) }
    // Success closes the box, which drops the typed text; a failure keeps it to retry.
    if (ok && since === epoch) typed.delete(name)
    const line = steer ? sendLine(reply, context) : queueAfterLine(reply)
    // An edit box opened meanwhile keeps its own text: a failed send's text
    // must never become a queued send's (Edit waits for a send in flight).
    await setControl($, name, current => ok
      ? { ...current, sending: false, composing: false, editing: null, draft: undefined, reply: { text: line, error: false } }
      : { ...current, sending: false, ...(current.editing ? {} : { draft: value }), reply: { text: reply, error: true } }, since)
    if (ok) tellManager($, steer ? sendNote(name, text, reply) : queueAfterNote(name, text, reply), since)
    // A steer moves the card's steer count, which an armed interrupt checks.
    if (since === epoch) requestRefresh($)
  } finally { sending.delete(name) }
}

// Arms the confirm for three seconds on the turn it saw and that turn's steer
// count. A re-arm follows a steer that landed after the first click.
async function armInterrupt($: EngineInterface, name: string, turn: PairTurn, since: number, rearmed = false) {
  const armed = { key: turnKey(turn), steers: turn.steer_count || 0, cancel: () => {} }
  const timer = $.clock.after(3000, () => {
    if (arms.get(name) !== armed) return
    arms.delete(name)
    void setControl($, name, value => ({ ...value, armed: null,
      ...(rearmed ? { hint: `Not interrupted: ${name} was steered since the click.` } : {}) }), since)
  })
  armed.cancel = () => timer.cancel()
  arms.set(name, armed)
  await setControl($, name, value => ({ ...value, armed: { steered: armed.steers > 0 }, stopping: false,
    hint: rearmed ? `Not interrupted yet: ${name} was steered since the click. Confirm again to stop it anyway.` : null }), since)
}

// First click arms; the second stops the pair only if the turn it saw is still
// the one running and was not steered meanwhile (pair_stop names no task).
async function interrupt($: EngineInterface, row: PairRow) {
  const name = row.name
  if (stopping.has(name)) return
  const arm = arms.get(name)
  if (!arm) {
    if (row.turn) await armInterrupt($, name, row.turn, epoch)
    return
  }
  arms.delete(name)
  arm.cancel()
  stopping.add(name)
  const since = epoch
  try {
    await setControl($, name, value => ({ ...value, armed: null, stopping: true, hint: null }), since)
    let abort: string | null = null
    let now: { status?: string | null; turn?: PairTurn | null } | null = null
    try {
      const data = await readOnce($, { current: { pair: name }, cache: readerCache })
      if (!data?.current) throw new Error(data?.error || 'no answer')
      now = data.current
      if (now?.status !== 'busy') abort = `Not interrupted: ${name} is ${now?.status || 'not found'} now.`
      else if (turnKey(now.turn) !== arm.key) abort = `Not interrupted: ${name} moved on to another turn since the click.`
    } catch (error) {
      abort = `Not interrupted: could not re-check ${name} (${error instanceof Error ? error.message : String(error)}).`
    }
    if (abort) {
      await setControl($, name, value => ({ ...value, stopping: false, hint: abort }), since)
      if (since === epoch) requestRefresh($)
      return
    }
    // Steered since the snapshot the click saw: show the warning and ask again.
    if (now?.turn && (now.turn.steer_count || 0) > arm.steers) {
      if (since === epoch) { await armInterrupt($, name, now.turn, since, true); requestRefresh($) }
      return
    }
    let reply = ''
    let ok = false
    try {
      const result = await $.mcp.call('pair', 'pair_stop', { name })
      ok = !result.isError
      reply = replyText(result) || (ok ? 'Stopped.' : 'The interrupt failed.')
    } catch (error) { reply = error instanceof Error ? error.message : String(error) }
    await setControl($, name, value => ({ ...value, stopping: false, reply: { text: reply, error: !ok } }), since)
    if (ok) tellManager($, `The user interrupted ${name} from the Pairs pane: ${joined(reply)}.`, since)
    if (since === epoch) requestRefresh($)
  } finally { stopping.delete(name) }
}

// What pair_queue (claude-squared 0.26) did with an edit or a cancel, read from
// its replies (server.py pair_queue / _refuse_queue_change, tests/test_pair_queue.py).
// Success is the call's ok ("Edited queued send <id> for '<pair>' (edit n): …",
// "Cancelled queued send <id> for '<pair>': …"). A refusal is a PairError, which reaches
// $.mcp.call as an error result ("Error calling tool 'pair_queue': <message>");
// a server without the tool answers "Unknown tool: 'pair_queue'", as a result
// or a rejected call. Anything else shows its first line.
export type QueueOutcome = { kind: 'edited' | 'cancelled' | 'delivered' | 'unsupported' | 'error'; line: string }

// By a queued send's Edit box and armed Cancel on a pair another session manages.
export const FOREIGN_QUEUED = 'Another session manages this pair, so this send is likely its own: '
  + "editing or cancelling it changes that session's work, and its manager gets no note."

export const QUEUE_UNSUPPORTED = 'Editing queued sends needs claude-squared 0.26'

// _refuse_queue_change's reasons, and the queue lock's, in a few words each.
const QUEUE_REFUSALS: [RegExp, (id: string, match: RegExpExecArray) => string][] = [
  [/was already cancelled at/, id => `Not changed: ${id} was already cancelled`],
  [/already finished \(([a-z_]+)\)/, (id, m) => `Not changed: ${id} already finished (${m[1]})`],
  [/is not an editable send/, id => `Not changed: ${id} can't be edited (a compaction, a self-woken turn, or queued by an older server)`],
  [/MCP server \(pid (\d+)\) has exited/, (id, m) => `Not changed: ${id}'s server (pid ${m[1]}) has exited; it will not be delivered, so send it again`],
  [/^No queued send /, id => `Not changed: no queued send ${id}`],
  [/belongs to pair '([^']*)'/, (id, m) => `Not changed: ${id} belongs to pair ${m[1]}`],
  [/is busy: a stop or a delivery holds its queue lock/, id => `Not changed: a stop or a delivery holds the queue; try ${id} again`],
]

export function queueOutcome(reply: string, ok: boolean, action: 'edit' | 'cancel', task: string): QueueOutcome {
  const id = task.slice(0, 8)
  const lines = reply.split('\n').map(line => line.trim().replace(/^(?:Error calling tool '?pair_queue'?:\s*|Error:\s*)/i, ''))
  const first = lines.find(Boolean) || 'The call failed.'
  if (!ok && /unknown tool|no such tool|tool\b[^\n]*\bnot (found|available|exist)|not a known tool/i.test(reply)) {
    return { kind: 'unsupported', line: QUEUE_UNSUPPORTED }
  }
  if (/was already delivered at/.test(reply)) return { kind: 'delivered', line: `Not changed: ${id} was already delivered` }
  if (!ok) {
    for (const [pattern, say] of QUEUE_REFUSALS) {
      const match = pattern.exec(first)
      if (match) return { kind: 'error', line: say(id, match) }
    }
    return { kind: 'error', line: oneLine(first, 300) }
  }
  // An edit or a cancel ends in its success reply or a raised PairError, so an
  // ok result is done whatever its words ("Edited queued send …" / "Cancelled
  // queued send …" today); the pane's line is the same either way.
  return action === 'edit' ? { kind: 'edited', line: `Queued send ${id} edited` }
    : { kind: 'cancelled', line: `Queued send ${id} cancelled` }
}

// `foreign`: only another session watches the pair (the card's row-level
// signal, as for Send and Interrupt; the card can't tell who queued each send),
// so the send is likely that session's, not this manager's to poll.
export const FOREIGN_SEND = 'The pair is managed by another session, so this was likely that session\'s send, not yours.'

export function queueNote(name: string, task: string, action: 'edit' | 'cancel', text = '', foreign = false): string {
  if (action === 'cancel') return `The user cancelled queued send ${task} to ${name} in the Pairs pane (the task ends stopped).`
    + (foreign ? ` ${FOREIGN_SEND}` : '')
  const quoted = text.length > 500 ? `${text.slice(0, 499)}…` : text
  return `The user edited queued send ${task} to ${name} in the Pairs pane: «${quoted}». `
    + (foreign ? `${FOREIGN_SEND} It keeps its task id.` : `It keeps its task id; pair_poll('${task}') as before.`)
}

// The Edit and Cancel buttons show unless the server is known to lack pair_queue.
function queueEditable(): boolean {
  return !queueRefused && queueTool !== 'no'
}

// The first Edit or Cancel click when the tool list could not tell: pair_queue
// with the name alone (it only lists) settles whether the server has the tool.
// Any answer but an unknown-tool refusal lets the click go on.
async function queueSupported($: EngineInterface, name: string, since: number): Promise<boolean> {
  if (queueTool === 'yes' || queueProbed) return true
  let reply = ''
  let ok = false
  try {
    const result = await $.mcp.call('pair', 'pair_queue', { name })
    ok = !result.isError
    reply = replyText(result)
  } catch (error) { reply = error instanceof Error ? error.message : String(error) }
  if (since !== epoch) return false
  if (queueOutcome(reply, ok, 'cancel', '').kind !== 'unsupported') {
    if (ok) queueProbed = true
    return true
  }
  await queueDone($, name, '', 'cancel', { kind: 'unsupported', line: QUEUE_UNSUPPORTED }, since)
  return false
}

// An outcome's effect on the card: the edit box closes on anything but an
// error (a retry keeps the typed text), and a server without the tool hides
// the buttons for the rest of the session.
async function queueDone($: EngineInterface, name: string, task: string, action: 'edit' | 'cancel',
  outcome: QueueOutcome, since: number, value = '') {
  if (since !== epoch) return
  if (outcome.kind === 'unsupported') { queueRefused = true; queueRefusedAt = await $.clock.now() }
  const failed = outcome.kind === 'error'
  await setControl($, name, current => {
    const mine = current.editing?.task === task
    const close = mine && !(failed && action === 'edit')
    return { ...current, queueBusy: current.queueBusy === task ? null : current.queueBusy,
      ...(close ? { composing: false, editing: null, draft: undefined } : {}),
      ...(failed && action === 'edit' && mine ? { draft: value } : {}),
      reply: { text: outcome.line, error: outcome.kind !== 'edited' && outcome.kind !== 'cancelled' } }
  }, since)
  requestRefresh($)
}

// What pair_queue(send_now=True) (claude-squared 0.31) did: a success's first
// line starts "Sent now:" and names the running task it joined; a refusal
// starts "Not sent:" with the reason (as an error result, or an ok one). A
// server without send_now ignores the argument and asks for a message or a
// cancel; one without pair_queue doesn't know the tool.
// A write that may have partly reached the pair raises "Delivery uncertain: …"
// (the server withdraws the queued send so it is never delivered twice): neither
// sent nor refused. `detail`: the server's own first line, for the manager's note.
export type SendNowOutcome = { kind: 'sent' | 'refused' | 'uncertain' | 'unsupported' | 'error'; line: string; detail?: string }

export const SEND_NOW_UNSUPPORTED = 'Sending a queued send now needs claude-squared 0.31'

export function sendNowOutcome(reply: string, ok: boolean, task: string): SendNowOutcome {
  const id = task.slice(0, 8)
  const lines = reply.split('\n').map(line => line.trim().replace(/^(?:Error calling tool '?pair_queue'?:\s*|Error:\s*)/i, ''))
  const first = lines.find(Boolean) || ''
  const sent = /^Sent now:\s*/i.exec(first)
  if (sent) {
    const joined = /joined running task (\S+?)(?=[\s,;.]|$)/.exec(first)?.[1]
    return { kind: 'sent', detail: first, line: joined ? `Queued send ${id} sent now into running task ${joined.slice(0, 8)}`
      : oneLine(`Queued send ${id} sent now: ${first.slice(sent[0].length)}`, 300) }
  }
  const uncertain = /^Delivery uncertain:\s*/i.exec(first)
  if (uncertain) return { kind: 'uncertain', detail: first, line: oneLine(`Delivery of ${id} uncertain: the text may have `
    + `reached the pair. ${first.slice(uncertain[0].length)}`, 400) }
  const refused = /^Not sent:\s*/i.exec(first)
  if (refused) return { kind: 'refused', line: oneLine(`Not sent: ${first.slice(refused[0].length) || 'the server refused'}`, 300) }
  if (/unknown tool|no such tool|tool\b[^\n]*\bnot (found|available|exist)|not a known tool/i.test(reply)
    || /^Pass message=|unexpected keyword argument|extra (inputs|fields) (are )?not permitted/i.test(first)) {
    return { kind: 'unsupported', line: SEND_NOW_UNSUPPORTED }
  }
  if (ok && first) return { kind: 'sent', detail: first, line: oneLine(`Queued send ${id} sent now: ${first}`, 300) }
  return { kind: 'error', line: oneLine(first ? `Not sent: ${first}` : 'Not sent: the call failed', 300) }
}

// The manager's note keeps the server's words: the joined task to poll, or
// why delivery is uncertain.
export function sendNowNote(name: string, task: string, outcome: SendNowOutcome, foreign = false): string {
  const said = (outcome.detail || outcome.line).replace(/\.$/, '')
  const head = outcome.kind === 'uncertain'
    ? `The user tried to send queued send ${task} to ${name} now from the Pairs pane; the server says: ${said}.`
    : `The user sent queued send ${task} to ${name} now from the Pairs pane: ${said}.`
  return head + (foreign ? ` ${FOREIGN_SEND}` : '')
}

function sendNowShown(): boolean {
  return sendNowTool && !sendNowRefused && queueEditable()
}

// Send now: the queued send joins the running turn instead of waiting for it
// to end; with several queued, each has its own button. The send stays queued
// on a refusal.
async function sendQueuedNow($: EngineInterface, name: string, task: string, foreign = false) {
  const key = `${name}|${task}`
  if (queueing.has(key) || !sendNowShown()) return
  const current = (await read($, controls))[name] || {}
  if (current.editing?.task === task) {
    await setControl($, name, value => ({ ...value, hint: `Save or close the edit of ${task.slice(0, 8)} first; Send now would send its old text.` }))
    return
  }
  const since = epoch
  const arm = queueArms.get(name)
  if (arm?.task === task) { queueArms.delete(name); arm.cancel() }
  queueing.add(key)
  try {
    await setControl($, name, value => ({ ...value, queueArmed: value.queueArmed === task ? null : value.queueArmed,
      sendingNow: task, hint: null, reply: null }), since)
    let reply = ''
    let ok = false
    try {
      const result = await $.mcp.call('pair', 'pair_queue', { name, task_id: task, send_now: true })
      ok = !result.isError
      reply = replyText(result)
    } catch (error) { reply = error instanceof Error ? error.message : String(error) }
    const outcome = sendNowOutcome(reply, ok, task)
    if (since !== epoch) return
    if (outcome.kind === 'unsupported') sendNowRefused = true
    await setControl($, name, value => ({ ...value, sendingNow: value.sendingNow === task ? null : value.sendingNow,
      reply: { text: outcome.line, error: outcome.kind !== 'sent' && outcome.kind !== 'uncertain',
        ...(outcome.kind === 'uncertain' ? { warning: true } : {}) } }), since)
    if (outcome.kind === 'sent' || outcome.kind === 'uncertain') tellManager($, sendNowNote(name, task, outcome, foreign), since)
    requestRefresh($)
  } finally { queueing.delete(key) }
}

// Edit: read the queued send's full text (the card's preview is cut and
// flattened) and open the send box on it, without the pane prefix.
async function editQueued($: EngineInterface, name: string, task: string, foreign = false) {
  const key = `${name}|${task}`
  if (queueing.has(key) || !queueEditable()) return
  // A send in flight would write its text back into the box on failure.
  if (sending.has(name)) {
    await setControl($, name, current => ({ ...current, hint: `A message to ${name} is still being sent; edit once it is done.` }))
    return
  }
  queueing.add(key)
  const since = epoch
  try {
    await setControl($, name, current => ({ ...current, loadingEdit: task, hint: null, reply: null }), since)
    if (!await queueSupported($, name, since)) {
      await setControl($, name, current => current.loadingEdit === task ? { ...current, loadingEdit: null } : current, since)
      return
    }
    let message: string | null = null
    let note = 'its text could not be read'
    try {
      const data = (await readOnce($, { queued: { pair: name, task_id: task } }))?.queued
      if (data?.editable === false) note = typeof data?.note === 'string' && data.note ? data.note
        : 'it can no longer be edited (delivered, its server has exited, or it was queued by an older server)'
      else if (typeof data?.message === 'string' && data.message.trim()) message = data.message
      else if (typeof data?.note === 'string' && data.note) note = data.note
    } catch (error) { note = `the pair reader failed (${error instanceof Error ? error.message : String(error)})` }
    const text = message == null ? null : message.startsWith(PANE_PREFIX) ? message.slice(PANE_PREFIX.length) : message
    // A later Edit (another task, or a closed box) wins over this read.
    await setControl($, name, current => current.loadingEdit !== task ? current
      : text != null ? { ...current, loadingEdit: null, composing: true, editing: { task, foreign }, draft: text, hint: null }
      : { ...current, loadingEdit: null, hint: `Can't edit queued send ${task.slice(0, 8)}: ${note}.` }, since)
    if (text == null && since === epoch) requestRefresh($)
  } finally { queueing.delete(key) }
}

// Save: the edited text always carries the pane prefix, the manager's send too:
// the words are now the user's, and the pair should know that.
async function saveQueued($: EngineInterface, name: string, task: string, value: string, foreign = false) {
  const text = value.trim()
  if (!text) {
    await setControl($, name, current => ({ ...current, hint: 'Type the new text first; nothing was changed. Cancel drops the send.' }))
    return
  }
  const key = `${name}|${task}`
  if (queueing.has(key)) return
  queueing.add(key)
  const since = epoch
  try {
    await setControl($, name, current => ({ ...current, queueBusy: task, hint: null, reply: null }), since)
    const message = PANE_PREFIX + text
    let reply = ''
    let ok = false
    try {
      const result = await $.mcp.call('pair', 'pair_queue', { name, task_id: task, message })
      ok = !result.isError
      reply = replyText(result)
    } catch (error) { reply = error instanceof Error ? error.message : String(error) }
    const outcome = queueOutcome(reply, ok, 'edit', task)
    await queueDone($, name, task, 'edit', outcome, since, value)
    if (outcome.kind === 'edited') tellManager($, queueNote(name, task, 'edit', text, foreign), since)
  } finally { queueing.delete(key) }
}

// Cancel: the first click arms a confirm for three seconds; the second drops the send.
async function cancelQueued($: EngineInterface, name: string, task: string, foreign = false) {
  const key = `${name}|${task}`
  if (queueing.has(key) || !queueEditable()) return
  const since = epoch
  const arm = queueArms.get(name)
  if (arm?.task !== task) {
    arm?.cancel()
    if (queueTool !== 'yes' && !queueProbed) {
      queueArms.delete(name)
      queueing.add(key)
      try { if (!await queueSupported($, name, since)) return } finally { queueing.delete(key) }
    }
    const armed = { task, cancel: () => {} }
    const timer = $.clock.after(3000, () => {
      if (queueArms.get(name) !== armed) return
      queueArms.delete(name)
      void setControl($, name, value => value.queueArmed === task ? { ...value, queueArmed: null } : value, since)
    })
    armed.cancel = () => timer.cancel()
    queueArms.set(name, armed)
    await setControl($, name, value => ({ ...value, queueArmed: task, hint: null }), since)
    return
  }
  queueArms.delete(name)
  arm.cancel()
  queueing.add(key)
  try {
    await setControl($, name, value => ({ ...value, queueArmed: null, queueBusy: task, hint: null, reply: null }), since)
    let reply = ''
    let ok = false
    try {
      const result = await $.mcp.call('pair', 'pair_queue', { name, task_id: task, cancel: true })
      ok = !result.isError
      reply = replyText(result)
    } catch (error) { reply = error instanceof Error ? error.message : String(error) }
    const outcome = queueOutcome(reply, ok, 'cancel', task)
    await queueDone($, name, task, 'cancel', outcome, since)
    if (outcome.kind === 'cancelled') tellManager($, queueNote(name, task, 'cancel', '', foreign), since)
  } finally { queueing.delete(key) }
}

export const register: Register = (on, configured) => {
  options = configured
  on('session.start', async ($, e, next) => {
    await $.command.register({ name: 'pairs', description: 'Show pair work and completion watchers' })
    if (options.openOnStart !== false) await open($)
    return next(e)
  })
  on('command.run', { command: 'pairs' }, async $ => {
    const opened = await open($)
    return { text: opened ? 'Pairs pane opened.' : 'No pane surface is available. Run /pairs when the chat UI is attached.' }
  })
  on('ui.close', { id: PANE }, async (_, e, next) => {
    const result = await next(e)
    wanted = false
    stopPolling()
    return result
  })
  on('session.end', async ($, e, next) => {
    wanted = false
    stopPolling()
    epoch++
    for (const arm of arms.values()) arm.cancel()
    arms.clear()
    for (const arm of queueArms.values()) arm.cancel()
    queueArms.clear()
    typed.clear()
    queueTool = null
    queueListedAt = null
    queueRefused = false
    queueProbed = false
    readerCache = {}
    scopeCache = {}
    await update($, expanded, () => [])
    await update($, idle, () => false)
    await update($, all, () => false)
    await update($, replies, () => [])
    await update($, logs, () => [])
    await update($, transcript, () => null)
    await update($, entry, () => null)
    await update($, focus, () => ({}))
    await update($, controls, () => ({}))
    await update($, conv, () => ({}))
    await update($, sections, () => ({}))
    await update($, items, () => ({}))
    await update($, view,() => ({ rows: [], error: null, notice: null, session: '', home: '' }))
    return next(e)
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text, Button, Input } = $.ui.resolve(e)
    const resolved = $.ui.resolve(e) as unknown as Record<string, any>
    const desktop = e.surface !== 'terminal'
    const Svg = desktop ? resolved.Svg : undefined
    const Markdown = desktop ? resolved.Markdown : undefined
    const Code = desktop ? resolved.Code : undefined
    // Type sizes, weights and tabular digits are drawn by the desktop surface
    // alone; older terminal engines refuse the props outright.
    const cap = desktop ? { size: 'caption' as const } : {}
    const heading = desktop ? { size: 'heading' as const } : { bold: true }
    const semi = desktop ? { weight: 'semibold' as const } : { bold: true }
    const num = desktop ? { tabular: true } : {}
    const mono = desktop ? { mono: true, tabular: true } : {}
    const current = await read($, view)
    const showAll = await read($, all)
    const details = await read($, expanded)
    const showIdle = await read($, idle)
    const moreReplies = await read($, replies)
    const moreLogs = await read($, logs)
    const page = await read($, transcript)
    const opened = await read($, entry)
    const focused = await read($, focus)
    const control = await read($, controls)
    const filters = await read($, conv)
    const opens = await read($, sections)
    const toggled = await read($, items)
    const fullTexts = await read($, fulls)
    // A pane opened before any surface attached stopped polling; the first
    // drawing after a surface places it starts the reads again.
    if (wanted && !cancel) { start($); requestRefresh($) }
    if (page) return <Box flexDirection="column" gap={1}>
      <Box gap={1}>
        <Button key="back" label="‹ Pairs" onPress={() => { void closeTranscript($) }} />
        {page.older != null && <Button key="transcript-older" label="Older" dimColor onPress={() => { void pageTranscript($, 'older') }} />}
        {page.history.length > 0 && <Button key="transcript-newer" label="Newer" dimColor onPress={() => { void pageTranscript($, 'newer') }} />}
        {page.end !== null && <Button key="transcript-latest" label="Latest" dimColor onPress={() => { void pageTranscript($, 'latest') }} />}
      </Box>
      <Text {...heading} {...semi}>{page.pair}</Text>
      <Text {...cap} dimColor>{page.end === null ? 'Newest first · updates as the pair works' : 'Earlier messages · newest first'}</Text>
      {page.loading && <Text dimColor>Loading transcript…</Text>}
      {page.note && <Text dimColor>{page.note}</Text>}
      {!page.loading && page.lines.length === 0 && !page.note && <Text dimColor>No messages here.</Text>}
      {/* A tool-only stretch adds no message: say the pair works past the newest one. */}
      {page.end === null && page.activity && freshness(page.activity) && <Text key="transcript-activity" {...cap} dimColor>{freshness(page.activity)}</Text>}
      {/* Newest first, like the activity list: the latest message is on top
          without scrolling, and Older continues below the page's oldest. */}
      {page.lines.slice().reverse().map((line, index) => {
        // Who wrote it: the manager, the person through this pane, the pair,
        // or the harness (notifications, reminders), which is no one's words;
        // the reader names a notification it can place (another session's message).
        const body = typeof line.text === 'string' ? line.text : ''
        const pane = line.role === 'user' && body.startsWith(PANE_PREFIX)
        const notice = typeof line.label === 'string' && line.label ? line.label : 'notification'
        const who = line.role === 'assistant' ? 'pair' : line.role === 'notification' ? notice : pane ? 'you (pane)' : 'manager'
        const dim = line.role === 'notification'
        return <Box key={`line-${index}`} flexDirection="column" marginTop={1}>
          <Text {...cap} dimColor {...semi}>{who}{line.at ? ` · ${localTime(line.at)}` : ''}</Text>
          <Text wrap="wrap" dimColor={dim}>{pane ? body.slice(PANE_PREFIX.length) : body}</Text>
          {line.note && <Text {...cap} dimColor>{line.note}</Text>}
        </Box>
      })}
    </Box>
    const rows = current.rows.filter(row => showAll || row.watches.some(w => w.session_id === current.session)).sort(orderRows)
    const skipped = rows.filter(row => row.details_skipped)
    const dormant = showAll ? rows.filter(row => !row.details_skipped && (row.compact || (!foreground(row) && !recent(row)))) : []
    const prominent = rows.filter(row => !dormant.includes(row) && !row.details_skipped)
    const waitingCount = current.rows.filter(row => row.watches.some(w => w.session_id === current.session)).length

    const indicator = (row: PairRow) => <Box key={`indicator-${row.name}`}>{Svg
      ? <Svg source={ring(row)} alt={knownContext(row) ? `${Math.round(row.context!.percent!)}% of context used` : 'context unknown'} width={14} height={14} />
      : <Text dimColor={!knownContext(row)} color={contextColor(row)}>{contextIndicator(row)}</Text>}</Box>

    const block = (source: string, language?: string) => Code
      ? <Code source={source} language={language} />
      : <Text {...cap} wrap="wrap">{source}</Text>

    // An opened entry: a tool call's full input and output, or a long line in full.
    const entryDetail = (item: LogEntry, shown: EntryView) => <Box flexDirection="column" gap={1} marginTop={1} marginBottom={1} paddingLeft={2}>
      {shown.loading && <Text {...cap} dimColor>Loading…</Text>}
      {!shown.loading && !shown.tag && <Text {...cap} wrap="wrap">{item.text}</Text>}
      {!shown.loading && shown.tag && shown.input == null && <Text {...cap} wrap="wrap">{item.text}</Text>}
      {shown.note && <Text {...cap} dimColor>{shown.note}</Text>}
      {shown.input ? block(shown.input, shown.language) : null}
      {shown.output || shown.status ? <Text {...cap} {...semi} dimColor color={shown.status && /error|failed|exit [1-9]/.test(shown.status) ? 'error' : undefined}>
        Output{shown.status ? ` · ${shown.status}` : ''}</Text> : null}
      {shown.output ? block(shown.output) : null}
    </Box>

    // Newest first, one line each: new entries land on top instead of
    // pushing the list around as the log grows.
    // Successful tool results only repeat the call above them; failures stay.
    const entriesOf = (row: PairRow) => (row.detail!.logs || []).slice().reverse().map(parseLog)
      .filter(item => !item.quiet && (item.text || item.kind))

    const activity = (row: PairRow) => {
      const entries = entriesOf(row)
      const open = moreLogs.includes(row.name)
      const sub = row.detail!.focus && focused[row.name] === row.detail!.focus.id ? row.detail!.focus.id : undefined
      if (focused[row.name] != null && sub === undefined) return <Text {...cap} dimColor>Loading sub-agent…</Text>
      return <Box flexDirection="column">
        {(open ? entries : entries.slice(0, 8)).map((item, index) => {
          const key = `${item.tag || item.at}|${item.kind}|${item.text.slice(0, 60)}`
          const shown = opened?.pair === row.name && opened.key === key ? opened : null
          return <Box key={`log-${row.name}-${index}`} flexDirection="column" minWidth={0}>
            <Box gap={1} minWidth={0}>
              <Text {...cap} {...mono} dimColor>{item.at || '--:--'}</Text>
              <Text {...cap} {...semi} color={item.color} dimColor={item.dim}>{item.kind}</Text>
              <Box flexShrink={1} flexGrow={1} minWidth={0} overflow="hidden">
                <Button key={`entry-${row.name}-${index}`} plain onPress={() => {
                  if (item.sub != null && sub === undefined) void focusSub($, row.name, item.sub)
                  else void toggleEntry($, row.name, key, item.tag || null, sub)
                }}>
                  <Text {...cap} dimColor={item.dim && !shown} wrap="truncate-end">{item.text}</Text>
                </Button>
              </Box>
            </Box>
            {shown && entryDetail(item, shown)}
          </Box>
        })}
        {entries.length === 0 && <Text {...cap} dimColor>No activity logged yet.</Text>}
        {entries.length > 8 && <Button key={`logs-more-${row.name}`} plain dimColor
          label={open ? 'Show fewer' : `Show ${entries.length - 8} more`} onPress={() => { void toggleMore($, row.name, 'log') }} />}
      </Box>
    }

    // Running sub-agents first, then the most recent; picking one swaps the
    // activity list below to that sub-agent's own calls.
    const subagentList = (row: PairRow) => {
      const list = row.detail!.subagents!.slice(0, moreLogs.includes(`${row.name}#subs`) ? 12 : 4)
      return <Box flexDirection="column">
        {list.map(item => <Box key={`sub-${row.name}-${item.id}`} gap={1} minWidth={0}>
          <Text {...cap} color={item.status === 'running' ? 'success' : undefined} dimColor={item.status !== 'running'}>{item.status === 'running' ? '●' : '○'}</Text>
          <Box flexShrink={1} flexGrow={1} minWidth={0} overflow="hidden">
            <Button key={`sub-${row.name}-${item.id}`} plain dimColor={focused[row.name] !== item.id}
              onPress={() => { void pickSub($, row.name, item.id, focused[row.name]) }}>
              <Text {...cap} wrap="truncate-end">#{item.id} {item.type}{item.description ? ` · ${item.description}` : ''}</Text>
            </Button>
          </Box>
          {item.at && <Text {...cap} {...mono} dimColor>{item.at}</Text>}
        </Box>)}
        {row.detail!.subagents!.length > 4 && <Button key={`subs-more-${row.name}`} plain dimColor
          label={moreLogs.includes(`${row.name}#subs`) ? 'Show fewer' : `Show ${row.detail!.subagents!.length - 4} more`}
          onPress={() => { void toggleMore($, `${row.name}#subs`, 'log') }} />}
      </Box>
    }

    // A Details section's state: the person's choice, else its default.
    const sectionOpen = (row: PairRow, part: keyof SectionsView) => {
      const chosen = opens[row.name]?.[part]
      if (typeof chosen === 'boolean') return chosen
      if (part === 'conversation') return true
      if (part === 'subagents') return (row.detail?.subagents || []).some(item => item.status === 'running')
      return false
    }

    const sectionToggle = (row: PairRow, part: keyof SectionsView, label: string) => {
      const open = sectionOpen(row, part)
      const key = part === 'conversation' ? 'conv' : part === 'tools' ? 'tools' : 'subs'
      return <Button key={`${key}-toggle-${row.name}`} plain dimColor label={`${open ? '▾' : '▸'} ${label}`}
        onPress={() => { void setSection($, row.name, part, !open) }} />
    }

    // The latest reply: today's heading and Markdown, expanded unless the person folded it.
    const latestReply = (row: PairRow, index: number, open: boolean, toggle: () => void) => {
      const d = row.detail!
      const replyLines = d.reply?.split('\n') || []
      const fullReply = moreReplies.includes(row.name)
      return <Box key={`conv-${row.name}-${index}`} flexDirection="column" minWidth={0}>
        <Button key={`conv-item-${row.name}-${index}`} plain onPress={toggle}>
          <Text {...cap} {...semi} dimColor>{replyHeading(row)}</Text>
        </Button>
        {open && d.reply != null && (Markdown
          ? <Markdown key={`reply-${row.name}`} text={fullReply ? d.reply : clip(replyLines)} />
          : <Text wrap="wrap">{fullReply ? d.reply : replyLines.slice(0, 12).join('\n')}</Text>)}
        {open && replyLines.length > 12 && <Button key={`reply-more-${row.name}`} plain dimColor
          label={fullReply ? 'Show less' : `Show full reply (${replyLines.length} lines)`} onPress={() => { void toggleMore($, row.name, 'reply') }} />}
        {!open && d.reply && <Button key={`conv-body-${row.name}-${index}`} plain onPress={toggle}>
          <Text {...cap} wrap="wrap">{excerpt(d.reply)}</Text>
        </Button>}
        {d.note && <Text {...cap} dimColor>{d.note}</Text>}
      </Box>
    }

    // The latest task was a compaction (pair_compact): a neutral item, never a
    // missing reply; whatever text it left shows as an excerpt until clicked.
    const compactionItem = (row: PairRow, item: ConvItem, index: number, open: boolean, toggle: () => void) => {
      const text = typeof row.detail!.reply === 'string' ? row.detail!.reply.trim() : ''
      const when = itemWhen(item)
      const short = excerpt(text)
      return <Box key={`conv-${row.name}-${index}`} flexDirection="column" minWidth={0}>
        <Text {...cap} {...semi} dimColor>compaction{when ? ` · ${when}` : ''}</Text>
        {text && (short !== text
          ? <Button key={`conv-item-${row.name}-${index}`} plain onPress={toggle}>
            <Text {...cap} wrap="wrap" dimColor>{open ? text : short}</Text>
          </Button>
          : <Text {...cap} wrap="wrap" dimColor>{text}</Text>)}
      </Box>
    }

    // Who said it, and when: the manager or the person through this pane, the
    // pair, a peer session, or the runtime's own events.
    const itemLabel = (item: ConvItem): { who: string; color?: string; body: string; quiet?: boolean } => {
      const raw = typeof item.text === 'string' ? item.text : ''
      const pane = raw.startsWith(PANE_PREFIX)
      const body = pane ? raw.slice(PANE_PREFIX.length) : raw
      if (item.kind === 'send') return { who: pane ? 'you (pane)' : 'manager', body }
      if (item.kind === 'steer') return { who: pane ? 'you (pane) · steer' : 'manager · steer', body }
      if (item.kind === 'text') return { who: 'pair', body }
      if (item.kind === 'reply') return { who: 'reply', body: item.truncated && !body.endsWith('…') ? `${body}…` : body }
      if (item.kind === 'to_session') return { who: `pair → ${item.to || 'session'}`, body }
      if (item.kind === 'from_session') return { who: `from ${item.label || item.to || 'session'}`, body }
      if (item.kind === 'event' && QUEUE_EVENTS.has(item.label || '')) {
        // pair_queue's own changes (reader 0.4.0): bookkeeping, not trouble.
        const how = item.label === 'queued send edited' ? 'edited' : item.label === 'queued send cancelled' ? 'cancelled'
          : `sent now${item.into ? ` into ${item.into.slice(0, 8)}` : ''}`
        const what = `queued send${item.task ? ` ${item.task.slice(0, 8)}` : ''} ${how}`
        return { who: body ? `${what}: ${body}` : what, body: '', quiet: true }
      }
      // A compaction's token counts ("150k → 30k tokens (auto)"): bookkeeping too.
      if (item.kind === 'event' && item.label === 'compacted') return { who: body ? `compacted ${body}` : 'compacted', body: '', quiet: true }
      if (item.kind === 'event') {
        const label = item.label || 'event'
        return { who: label, body, color: /failed|crashed/.test(label) ? 'error' : 'warning' }
      }
      return { who: item.kind, body }
    }

    // Turns newest first, each under its divider, items newest first.
    // Older turns are dimmed; each item shows a few lines until clicked.
    const conversation = (row: PairRow) => {
      const d = row.detail!
      const filter: ConvFilter = filters[row.name] === 'messages' ? 'messages' : 'all'
      const list = conversationItems(d.conversation, filter)
      const all = conversationItems(d.conversation, 'all')
      const newest = Math.max(0, ...all.map(item => typeof item.turn === 'number' ? item.turn : 0))
      const flipped = toggled[row.name] || []
      const more = moreLogs.includes(`${row.name}#conv`)
      const today = localDay()
      const hasLatest = all.some(item => item.kind === 'reply' && item.latest)
      return <Box flexDirection="column" minWidth={0}>
        {!hasLatest && d.note && <Text {...cap} dimColor>{d.note}</Text>}
        {(more ? list : list.slice(0, 12)).map((item, index) => {
          const dim = (typeof item.turn === 'number' ? item.turn : 0) < newest
          if (item.kind === 'turn') return <Text key={`conv-${row.name}-${index}`} {...cap} wrap="truncate-end"
            {...(item.denied ? { color: 'error' } : { dimColor: true })}>{dividerLine(item, today)}</Text>
          const key = itemKey(item, d.reply_at)
          const latest = item.kind === 'reply' && !!item.latest
          const open = flipped.includes(key) !== latest
          const toggle = () => { void toggleItem($, row.name, key) }
          // Collapsed by default, unlike a reply.
          if (latest && item.compaction) return compactionItem(row, item, index, flipped.includes(key), toggle)
          if (latest) return latestReply(row, index, open, toggle)
          const { who, color, body, quiet } = itemLabel(item)
          const when = itemWhen(item, today)
          if (quiet) return <Text key={`conv-${row.name}-${index}`} {...cap} dimColor wrap="truncate-end">
            {who}{when ? ` · ${when}` : ''}</Text>
          const short = excerpt(body)
          // A message to another session opens its full call, as Tool activity does.
          const call = item.kind === 'to_session' && item.tag ? `conv|${key}` : null
          const shown = call && opened?.pair === row.name && opened.key === call ? opened : null
          // A preview main.log cut (reader 0.5.0 `more`) opens to its full text,
          // read on the click; one whose full text was not found shows whole,
          // as nothing more can open.
          const cut = !call && !!item.more
          const full = cut ? fullTexts[`${row.name}|${key}`] : undefined
          const missing = !!full && !full.loading && full.text == null && !full.retry
          const press = call ? () => { void toggleEntry($, row.name, call, item.tag!) }
            : cut ? () => { void toggleItem($, row.name, key); if (!open) void loadFull($, row.name, key, item) } : toggle
          const expandable = !!call || (cut ? !missing : short !== body)
          const fullBody = full?.text ? (full.text.startsWith(PANE_PREFIX) ? full.text.slice(PANE_PREFIX.length) : full.text) : null
          const opens = open && !call
          return <Box key={`conv-${row.name}-${index}`} flexDirection="column" minWidth={0}>
            <Text {...cap} {...semi} color={color} dimColor={!color || dim}>{who}{when ? ` · ${when}` : ''}</Text>
            {body && (expandable
              ? <Button key={`conv-item-${row.name}-${index}`} plain onPress={press}>
                <Text {...cap} wrap="wrap" dimColor={dim}>{opens ? fullBody ?? body : short}</Text>
              </Button>
              : <Text {...cap} wrap="wrap" dimColor={dim}>{body}</Text>)}
            {opens && cut && full?.loading && <Text {...cap} dimColor>loading the full text…</Text>}
            {opens && cut && !full && <Button key={`conv-full-${row.name}-${index}`} plain dimColor label="Show full text"
              onPress={() => { void loadFull($, row.name, key, item) }} />}
            {cut && full?.note && (missing || opens) && <Text {...cap} dimColor wrap="wrap">Preview only: {full.note}.</Text>}
            {shown && entryDetail({ at: item.at || '', kind: item.kind, text: body }, shown)}
          </Box>
        })}
        {list.length === 0 && <Text {...cap} dimColor>No messages yet.</Text>}
        {list.length > 12 && <Button key={`conv-more-${row.name}`} plain dimColor
          label={more ? 'Show fewer' : `Show ${list.length - 12} more`} onPress={() => { void toggleMore($, `${row.name}#conv`, 'log') }} />}
      </Box>
    }

    // Tool activity: the pair's own calls, or a picked sub-agent's with a way back.
    const tools = (row: PairRow) => {
      const d = row.detail!
      const open = sectionOpen(row, 'tools')
      const sub = d.focus && focused[row.name] === d.focus.id ? d.focus : null
      const loading = focused[row.name] != null && !sub
      return <Box flexDirection="column" minWidth={0}>
        {sub
          ? <Box gap={1} flexWrap="wrap">
            <Button key={`unfocus-${row.name}`} plain dimColor label={`‹ ${row.name}`} onPress={() => { void focusSub($, row.name, null) }} />
            <Button key={`tools-toggle-${row.name}`} plain onPress={() => { void setSection($, row.name, 'tools', !open) }}>
              <Text {...cap} {...semi} dimColor>{open ? '▾' : '▸'} Activity · #{sub.id} {sub.type}{sub.status === 'running' ? ' · live' : ''}</Text>
            </Button>
          </Box>
          : sectionToggle(row, 'tools', loading ? 'Tool activity' : `Tool activity (${entriesOf(row).length})`)}
        {open && activity(row)}
      </Box>
    }

    // What the pair is on now, on every busy card: the running turn's message,
    // or what woke it; the latest steer; and what waits behind it.
    const working = (row: PairRow) => {
      const turn = row.status === 'busy' ? row.turn : null
      const queued = row.queued || []
      const total = Math.max(row.queued_count || 0, queued.length)
      if (!turn && queued.length === 0) return null
      const line = (text: string, extra: Record<string, unknown> = {}) =>
        <Text {...cap} dimColor wrap="truncate-end" {...extra}>{text}</Text>
      const parts: any[] = []
      if (turn?.kind === 'self_woken') {
        const [first, ...rest] = (turn.woke_after || []).filter(Boolean)
        const what = first ? [first.kind, first.description].filter(item => typeof item === 'string' && item.trim()).join(' · ') : ''
        parts.push(line(`↳ self-woken after ${oneLine(what || 'background work', 160)}${rest.length ? ` (+${rest.length} more)` : ''}`, { italic: true }))
        if (turn.last_send) parts.push(line(`last send: ${preview(turn.last_send.message, 200)}`))
      } else if (turn) {
        const message = typeof turn.message === 'string' && turn.message.trim() ? fromPane(turn.message) : null
        const short = message ? excerpt(message) : null
        const full = moreLogs.includes(`${row.name}#turn`)
        parts.push(message
          ? <Text {...cap} italic dimColor wrap="wrap">↳ {full ? message : short}</Text>
          : line(`↳ ${turn.kind}${turn.task_id ? ` ${turn.task_id.slice(0, 8)}` : ''} · message not readable`, { italic: true }))
        if (message && short !== message) parts.push(<Button key={`turn-more-${row.name}`} plain dimColor
          label={full ? 'less' : 'more'} onPress={() => { void toggleMore($, `${row.name}#turn`, 'log') }} />)
      }
      if (turn && steered(turn)) {
        const at = localTime(turn.last_steer!.at)
        parts.push(line(`steered ×${turn.steer_count || 1}${at ? ` · ${at}` : ''} · ${preview(turn.last_steer!.preview, 200)}`,
          { color: 'permission', dimColor: false }))
      }
      // Each queued send with a task id gets Edit and Cancel (claude-squared 0.26's
      // pair_queue), a pair another session manages too: they warn there.
      const c = control[row.name] || {}
      const foreign = foreignRow(row)
      queued.forEach((item, index) => {
        const text = `queued${index === 0 && total > 1 ? ` (${total})` : ''}: ${preview(item?.preview, 200)}`
        const task = typeof item?.task_id === 'string' && item.task_id ? item.task_id : null
        // A reader that sends `editable` (claude-squared 0.26) says whether the
        // send can still change: queued by a pair_queue server that is alive.
        if (!task || !queueEditable() || item.editable === false) { parts.push(line(text)); return }
        parts.push(<Box key={`queued-${row.name}-${task}`} gap={1} minWidth={0}>
          <Box flexShrink={1} flexGrow={1} minWidth={0} overflow="hidden">{line(text)}</Box>
          <Button key={`queue-edit-${row.name}-${task}`} plain dimColor label={c.editing?.task === task ? 'Editing' : 'Edit'}
            onPress={() => { void editQueued($, row.name, task, foreign) }} />
          {sendNowShown() && <Button key={`queue-now-${row.name}-${task}`} plain dimColor
            label={c.sendingNow === task ? 'Sending…' : 'Send now'}
            onPress={() => { void sendQueuedNow($, row.name, task, foreign) }} />}
          <Button key={`queue-cancel-${row.name}-${task}`} plain dimColor={c.queueArmed !== task}
            label={c.queueArmed === task ? 'Confirm cancel' : 'Cancel'}
            onPress={() => { void cancelQueued($, row.name, task, foreign) }} />
        </Box>)
      })
      if (total > queued.length) parts.push(line(`+${total - queued.length} more queued`))
      return <Box flexDirection="column" minWidth={0}>{parts}</Box>
    }

    // Only another session watches it: its server runs the pair, and its
    // manager hears nothing from here.
    const foreignRow = (row: PairRow) => row.watches.length > 0 && row.watches.every(w => w.session_id !== current.session)

    // The send box, the interrupt's confirm, and what the server said back.
    const controlsOf = (row: PairRow) => {
      const c = control[row.name] || {}
      const foreign = foreignRow(row)
      const edit = c.editing || null
      return <Box flexDirection="column" minWidth={0}>
        {c.armed && <Text {...cap} dimColor wrap="wrap">{row.backend === 'codex'
          ? row.turn?.runtime === 'appserver'
            ? 'Cancel the app-server turn. A running command may still finish.'
            : 'Interrupt stops the running exec; the thread stays.'
          : 'Soft interrupt; it becomes a hard stop if not acknowledged in 3 s.'}</Text>}
        {c.armed && c.armed.steered && row.turn?.runtime !== 'appserver' && <Text {...cap} color="warning" wrap="wrap">
          A follow-up message may not have been taken in yet: interrupting now hard-stops the runtime and discards it.</Text>}
        {c.armed && foreign && <Text {...cap} color="warning" wrap="wrap">
          Another session manages this pair: interrupting stops that session's work, and its manager gets no note.</Text>}
        {c.composing && edit && <Text {...cap} {...semi} dimColor>Editing queued send {edit.task.slice(0, 8)}</Text>}
        {c.composing && edit && <Input key={`edit-${row.name}-${edit.task}`} placeholder={`New text for queued send ${edit.task.slice(0, 8)}`}
          submitLabel={c.queueBusy === edit.task ? 'saving…' : 'save'} {...(c.draft != null ? { value: c.draft } : {})}
          onSubmit={value => { void saveQueued($, row.name, edit.task, value, !!edit.foreign) }} />}
        {c.composing && edit && foreign && <Text {...cap} color="warning" wrap="wrap">{FOREIGN_QUEUED}</Text>}
        {c.composing && !edit && <Input key={`send-${row.name}`} placeholder={`Message ${row.name}`} submitLabel={c.sending ? 'sending…' : 'send'}
          {...(c.draft != null ? { value: c.draft } : {})} onInput={value => { typed.set(row.name, value) }}
          onSubmit={value => { void sendMessage($, row.name, value) }} />}
        {/* Busy in the card's last snapshot; a click after the pair went idle
            just queues, which delivers at once. */}
        {c.composing && !edit && row.status === 'busy' && <Button key={`queue-after-${row.name}`} plain dimColor
          label="Queue after this turn" onPress={() => { void sendMessage($, row.name, typed.get(row.name) ?? c.draft ?? '', false) }} />}
        {c.composing && !edit && foreign && <Text {...cap} dimColor wrap="wrap">
          Another session manages this pair: a message from here queues behind that session's turn, and its manager gets no note.</Text>}
        {c.sending && <Text {...cap} dimColor>Sending…</Text>}
        {c.stopping && <Text {...cap} dimColor>Checking the turn, then interrupting…</Text>}
        {c.loadingEdit && <Text {...cap} dimColor>Reading queued send {c.loadingEdit.slice(0, 8)}…</Text>}
        {c.queueBusy && <Text {...cap} dimColor>Updating queued send {c.queueBusy.slice(0, 8)}…</Text>}
        {c.queueArmed && <Text {...cap} dimColor wrap="wrap">Confirm within 3 s to drop queued send {c.queueArmed.slice(0, 8)}; the task ends stopped.</Text>}
        {c.queueArmed && foreign && <Text {...cap} color="warning" wrap="wrap">{FOREIGN_QUEUED}</Text>}
        {c.hint && <Text {...cap} color="warning" wrap="wrap">{c.hint}</Text>}
        {c.reply && <Text {...cap} wrap="wrap" color={c.reply.error ? 'error' : c.reply.warning ? 'warning' : undefined}
          dimColor={!c.reply.error && !c.reply.warning}>{c.reply.text}</Text>}
      </Box>
    }

    const card = (row: PairRow) => {
      const open = details.includes(row.name)
      const d = row.detail
      return <Box key={`row-${row.name}`} flexDirection="column" marginTop={1} paddingX={1} minWidth={0} overflow="hidden"
        borderStyle="round" borderDimColor={row.status !== 'busy'} borderColor={row.status === 'busy' ? 'claude' : undefined}>
        <Box justifyContent="space-between" gap={1}>
          {/* The name keeps its width: the status gives way four times faster and
              wraps (a long "finished … (just now)" once cut the name to
              "pane..."), the model label shrinks first; a name truncates only
              below ~16 columns. */}
          <Box key={`head-${row.name}`} gap={1} alignItems="center" flexShrink={1} minWidth={Math.min(row.name.length, 16) + 3}>
            {indicator(row)}
            <Text {...semi} wrap="truncate-end">{row.name}</Text>
            <Box flexShrink={1} minWidth={0}><Text {...cap} dimColor wrap="truncate-end">{modelLabel(row)}</Text></Box>
          </Box>
          <Box key={`status-${row.name}`} flexShrink={4} minWidth={10} justifyContent="flex-end">
            <Text {...cap} {...num} color={statusColor(row)} dimColor={!statusColor(row)} wrap="wrap">{statusLabel(row)}</Text>
          </Box>
        </Box>
        <Box justifyContent="space-between" gap={1} flexWrap="wrap">
          {knownContext(row)
            ? <Text {...cap} {...num} dimColor>{Math.round(row.context!.percent!)}% used · {tokens(row.context!.used)} / {tokens(row.context!.window)}</Text>
            : <Text {...cap} dimColor>context —</Text>}
          {row.watches.length > 0 && <Text {...cap} dimColor>{watchLabel(row, current.session)}</Text>}
        </Box>
        {!desktop && knownContext(row) && <Text color={contextColor(row)}>{contextBar(row)}</Text>}
        {working(row)}
        <Box gap={2} flexWrap="wrap">
          <Button key={`detail-${row.name}`} plain dimColor label={open ? '▾ Hide details' : '▸ Details'}
            onPress={() => { void toggleDetail($, row.name) }} />
          <Button key={`transcript-${row.name}`} plain dimColor label="Transcript" onPress={() => { void openTranscript($, row.name) }} />
          <Button key={`message-${row.name}`} plain dimColor label={control[row.name]?.composing ? control[row.name]?.editing ? 'Cancel editing' : 'Cancel message' : 'Message'}
            onPress={() => { void toggleCompose($, row.name) }} />
          {row.status === 'busy' && row.turn && <Button key={`interrupt-${row.name}`} plain dimColor={!control[row.name]?.armed}
            label={control[row.name]?.armed ? 'Confirm interrupt' : 'Interrupt'} onPress={() => { void interrupt($, row) }} />}
        </Box>
        {controlsOf(row)}
        {open && <Box flexDirection="column" gap={1} marginBottom={1}>
          {!d && <Text {...cap} dimColor>Loading conversation…</Text>}
          {d && <Box flexDirection="column" gap={1}>
            <Box flexDirection="column" minWidth={0}>
              <Box gap={2} flexWrap="wrap">
                {sectionToggle(row, 'conversation', 'Conversation')}
                {sectionOpen(row, 'conversation') && <Box gap={1}>
                  <Button key={`conv-all-${row.name}`} plain dimColor={filters[row.name] === 'messages'} label="All"
                    onPress={() => { void setFilter($, row.name, 'all') }} />
                  <Text {...cap} dimColor>|</Text>
                  <Button key={`conv-messages-${row.name}`} plain dimColor={filters[row.name] !== 'messages'} label="Messages"
                    onPress={() => { void setFilter($, row.name, 'messages') }} />
                </Box>}
              </Box>
              {sectionOpen(row, 'conversation') && conversation(row)}
            </Box>
            {tools(row)}
            {d.subagents && d.subagents.length > 0 && <Box flexDirection="column" minWidth={0}>
              {sectionToggle(row, 'subagents', `Sub-agents (${d.subagents.length})`)}
              {sectionOpen(row, 'subagents') && subagentList(row)}
            </Box>}
          </Box>}
        </Box>}
      </Box>
    }

    const section = (label: string, list: PairRow[]) => list.length > 0 && <Box key={`section-${label}`} flexDirection="column" marginTop={1}>
      <Text {...cap} {...semi} dimColor>{label.toUpperCase()} · {list.length}</Text>
      {list.map(card)}
    </Box>

    return (
      <Box flexDirection="column">
        <Box justifyContent="space-between" alignItems="center">
          <Box gap={1}>
            <Button key="waiting" variant={showAll ? undefined : 'primary'} dimColor={showAll}
              label={`Waiting on${waitingCount ? ` · ${waitingCount}` : ''}`} onPress={() => { void changeScope($, false) }} />
            <Button key="all" variant={showAll ? 'primary' : undefined} dimColor={!showAll}
              label="All" onPress={() => { void changeScope($, true) }} />
          </Box>
          <Button key="close" plain dimColor label="Close" onPress={() => { wanted = false; stopPolling(); void $.ui.close({ id: PANE }) }} />
        </Box>
        {current.error && <Box marginTop={1}><Text color="error">{current.error}</Text></Box>}
        {!current.error && rows.length === 0 && <Box marginTop={1}><Text dimColor>{showAll ? 'No pairs found.' : 'No recorded waits for this session. Choose All to see running pairs. Enable auto-watch on a current server to track waits here.'}</Text></Box>}
        {section('Working', prominent.filter(row => row.status === 'busy'))}
        {section('Queued', prominent.filter(row => row.status === 'queued'))}
        {section('Needs attention', prominent.filter(row => row.status !== 'busy' && row.status !== 'queued' && foreground(row)))}
        {section('Recently finished', prominent.filter(row => row.status !== 'busy' && !foreground(row)))}
        {skipped.map(row => <Box key={`skipped-${row.name}`} gap={1} marginTop={1}>
          <Text {...semi}>{row.name}</Text><Text {...cap} dimColor>{modelLabel(row)} · {statusLabel(row)}</Text>
        </Box>)}
        {dormant.length > 0 && <Box flexDirection="column" marginTop={2}>
          <Button key="idle" plain dimColor label={`${showIdle ? '▾' : '▸'} Idle (${dormant.length})`}
            onPress={() => { void toggleIdle($) }} />
          {showIdle && dormant.map(row => <Box key={`idle-${row.name}`} gap={1} alignItems="center" paddingX={1}>
            {indicator(row)}
            <Text {...semi} wrap="truncate-end">{row.name}</Text>
            <Text {...cap} dimColor wrap="truncate-end">{modelLabel(row)} · {row.outcome === 'failed' || row.outcome === 'stopped' ? row.outcome : row.status}</Text>
            <Text {...cap} {...num} dimColor wrap="truncate-end">
              {knownContext(row) ? `${tokens(row.context!.used)} / ${tokens(row.context!.window)} · ${Math.round(row.context!.percent!)}%` : 'context —'}
            </Text>
          </Box>)}
        </Box>}
        {(current.budget_limited || rows.some(row => row.partial && (foreground(row) || recent(row)))) && <Box marginTop={2}>
          <Text {...cap} dimColor>{current.budget_limited ? current.notice || 'Details skipped (budget).' : 'Some working/recent pair details are unavailable within the read limits.'}</Text>
        </Box>}
      </Box>
    )
  })
}
