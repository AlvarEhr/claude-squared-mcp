import { expect, mock, test } from 'claude-code/testing'
import type { On } from 'claude-code'
import { FOREIGN_QUEUED, FOREIGN_SEND, PANE_PREFIX, SEND_NOW_UNSUPPORTED, TASK_RE, dividerLine, itemWhen, parseLog, queueAfterLine, queueAfterNote, queueNote, queueOutcome, sendLine, sendNote, sendNowNote, sendNowOutcome, shortReason } from '../hooks/register'
import { localTime } from '../hooks/time'

const PANE = {
  plugin: 'pairs-pane', component: 'Pane', requestId: 'pairs',
  props: { title: 'Pairs', isFocused: false, bodyColumns: 60, placement: 'dock',
    scroll: { offset: 0, bodyRows: 30 }, view: {} },
} as const
const VISIBLE = { id: 'pairs', title: 'Pairs', isPlaced: true, isShown: true, isFocused: false }

function row(name: string, session: string | null = null) {
  return { name, backend: 'codex', model: 'luna', status: 'busy', elapsed_s: 125,
    turn: { task_id: 'task-1', kind: 'send', started_at: '2026-10-26T12:00:00Z', message: 'Run tests' } as any,
    detail: { reply: 'Finished reply', reply_at: null, logs: ['Running the tests'], note: null } as any, context: {
      used: 40000, window: 200000, percent: 20, alert_at: 140000, above_alert: false },
    watches: session ? [{ session_id: session, cwd: '/project', hook_pid: 20, elapsed_s: 65,
      started_at: '2026-10-26T12:00:00Z', verified: true }] : [] }
}

function base(on: On) {
  mock.env(on, { CLAUDE_HOME: '/custom/claude', HOME: '/home/user' })
  const clock = mock.clock(on)
  on('command.register', () => ({ value: { command: 'pairs' } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('ui.close', () => ({ value: undefined }))
  on('ui.panes', () => ({ value: [VISIBLE] }))
  on('session.id', () => ({ value: 'manager-session' }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  return clock
}

test('this session by default; toggle all; metadata on desktop and terminal', async ($, on) => {
  const clock = base(on)
  on('process.run', (_, e) => {
    expect(e.argv.slice(-2)).toEqual(['--home', '/custom/claude'])
    return { value: { exitCode: 0, stdout: JSON.stringify({ rows: [
      row('scout', 'manager-session'), row('reviewer', 'another-session'), row('builder'),
    ] }), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  for (const surface of ['desktop', 'terminal'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect((await ui.find({ type: 'Text', text: /scout/ }))?.text).toBe('scout')
    expect((await ui.find({ type: 'Text', text: /^Luna$/ }))?.text).toBe('Luna')
    expect(await ui.find({ type: 'Text', text: /reviewer/ })).toBeUndefined()
    expect((await ui.find({ type: 'Text', text: /working/ }))?.text).toBe('working · 2m5s')
    expect((await ui.find({ type: 'Text', text: /watched by/ }))?.text).toContain('this session')
    expect((await ui.find({ type: 'Text', text: /% used/ }))?.text).toBe('20% used · 40k / 200k')
    await ui.press({ key: 'all' })
    await clock.advance(1)
    expect((await ui.find({ type: 'Text', text: /reviewer/ }))?.text).toContain('reviewer')
    expect((await ui.find({ type: 'Text', text: /session another-/ }))?.text).toContain('another-')
    expect(await ui.find({ type: 'Text', text: /No auto-watch/ })).toBeUndefined()
    await ui.press({ key: 'waiting' })
    await ui.unmount()
  }
})

test('refresh removes finished waits and close cancels polling', async ($, on) => {
  const clock = base(on)
  let calls = 0
  on('process.run', () => {
    calls++
    return { value: { exitCode: 0, stdout: JSON.stringify({ rows: calls === 1 ? [row('scout', 'manager-session')] : [] }),
      stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await clock.advance(5000)
  expect(await ui.find({ type: 'Text', text: /scout/ })).toBeUndefined()
  expect((await ui.find({ type: 'Text', text: /No recorded waits/ }))?.text).toContain('this session')
  await ui.press({ key: 'close' })
  const stopped = calls
  await clock.advance(6000)
  expect(calls).toBe(stopped)
  await ui.unmount()
})

test('reader failure clears old data and shows an actionable error', async ($, on) => {
  const clock = base(on)
  let calls = 0
  on('process.run', () => ({ value: { exitCode: ++calls === 1 ? 0 : 1,
    stdout: JSON.stringify({ rows: [row('scout', 'manager-session')] }), stderr: 'missing Python',
    isStdoutTruncated: false, isStderrTruncated: false } }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await clock.advance(5000)
  expect(await ui.find({ type: 'Text', text: /scout/ })).toBeUndefined()
  expect((await ui.find({ type: 'Text', text: /Check pairs-pane.python/ }))?.text).toContain('/config')
  await ui.unmount()
})

test('another pane still renders through the engine', async ($, on) => {
  on('ui.render', ($, e) => {
    const { Text } = $.ui.resolve(e)
    return <Text>engine</Text>
  })
  const ui = await $.ui.mount({ ...PANE, requestId: 'other', surface: 'desktop' })
  expect((await ui.find({ type: 'Text', text: /engine/ }))?.text).toBe('engine')
  await ui.unmount()
})

test('/pairs opens on demand and resolves the default home', async ($, on) => {
  const clock = mock.clock(on)
  mock.env(on, { HOME: '/home/user' })
  let opened = 0
  on('ui.open', () => { opened++; return { value: { isPlaced: true } } })
  on('ui.panes', () => ({ value: [VISIBLE] }))
  on('session.id', () => ({ value: 'manager-session' }))
  on('process.run', (_, e) => {
    expect(e.argv.slice(-2)).toEqual(['--home', '/home/user/.claude'])
    return { value: { exitCode: 0, stdout: JSON.stringify({ rows: [], error: 'Start the pair MCP server.' }),
      stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  await $.command.run({ command: 'pairs', args: '' })
  await clock.advance(1)
  expect(opened).toBe(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect((await ui.find({ type: 'Text', text: /Start the pair MCP server/ }))?.text).toContain('MCP')
  await ui.unmount()
})

test('no drawing surface does not launch or poll a reader', async ($, on) => {
  const clock = mock.clock(on)
  on('ui.open', () => ({ value: { isPlaced: false, reason: 'no-surface' } }))
  let calls = 0
  on('process.run', () => { calls++; throw new Error('must not run') })
  const answer = await $.command.run({ command: 'pairs', args: '' })
  expect(answer.text).toContain('No pane surface')
  await clock.advance(6000)
  expect(calls).toBe(0)
})

test('a pane opened before a surface attached starts reading once it is drawn', async ($, on) => {
  mock.env(on, { CLAUDE_HOME: '/custom/claude', HOME: '/home/user' })
  const clock = mock.clock(on)
  on('command.register', () => ({ value: { command: 'pairs' } }))
  on('ui.open', () => ({ value: { isPlaced: false, reason: 'no-surface' } }))
  on('ui.panes', () => ({ value: [VISIBLE] }))
  on('session.id', () => ({ value: 'manager-session' }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  let calls = 0
  on('process.run', () => {
    calls++
    return { value: { exitCode: 0, stdout: JSON.stringify({ rows: [row('scout', 'manager-session')] }),
      stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(6000)
  expect(calls).toBe(0)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await clock.advance(1)
  expect(calls).toBe(1)
  expect((await ui.find({ type: 'Text', text: /^scout$/ }))?.text).toBe('scout')
  await ui.unmount()
})

test('activity lines parse Claude and Codex kinds, failures and bare lines', async () => {
  expect(parseLog('[19:44:01] [T-30] [tool_use] command_execution(.venv/python -B x.py)'))
    .toMatchObject({ at: '19:44', kind: 'shell', text: '.venv/python -B x.py' })
  expect(parseLog('[19:44:02] [T-30] [tool_result ERR] exit 1 Traceback'))
    .toMatchObject({ kind: '↳ failed', text: 'Traceback', color: 'error' })
  expect(parseLog('[19:44:03] [T-31] [tool_use] mcp__pair__pair_send({"name": "a"})')).toMatchObject({ kind: 'pair_send' })
  expect(parseLog('[19:44:04] [summary] Planning')).toMatchObject({ kind: 'thinking', dim: true })
  expect(parseLog('[19:44:05] [system:task_started] local_bash')).toMatchObject({ kind: 'task started' })
  expect(parseLog('plain line')).toMatchObject({ at: '', kind: '', text: 'plain line' })
  expect(parseLog('[19:44:06] [sub-agent #2] [T-32] [tool_use] Read({"file_path": "a.py"})'))
    .toMatchObject({ at: '19:44', kind: 'Read', tag: 'T-32' })
  expect(parseLog('[19:44:07] [sub-agent #2] [T-33] [-> sub-agent #4: scout] launching: Nested'))
    .toMatchObject({ kind: 'sub-agent', sub: 4 })
  expect(parseLog('[19:48:00] [T-1] [tool_result] exit 0 ......... / ------------------------- / Ran 11 tests / OK'))
    .toMatchObject({ quiet: true, text: 'Ran 11 tests / OK' })
  expect(parseLog('[19:48:01] [T-2] [tool_use] command_execution(.venv\\\\Scripts\\\\python.exe x.py)').text)
    .toBe('.venv\\Scripts\\python.exe x.py')
})

test('clicking an activity entry loads that call in full and clicking again closes it', async ($, on) => {
  const clock = base(on)
  const requests: any[] = []
  on('process.run', (_, e) => {
    const request = JSON.parse(e.init?.stdin || '{}')
    requests.push(request)
    const data = request.tool ? { tool: { input: 'pytest -q', language: 'powershell', output: '1 failed', status: 'exit 1' } }
      : { rows: [{ ...row('scout', 'manager-session'), detail: { ...row('scout').detail,
        logs: ['[19:44:01] [T-7] [tool_use] command_execution(pytest -q)', '[19:44:09] [text] All done'] } }] }
    return { value: { exitCode: 0, stdout: JSON.stringify(data), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'detail-scout' })
  await clock.advance(1)
  await ui.press({ key: 'tools-toggle-scout' })
  expect(await ui.find({ type: 'Code' })).toBeUndefined()
  await ui.press({ key: 'entry-scout-1' })
  expect(requests.at(-1)?.tool).toEqual({ pair: 'scout', tag: 'T-7' })
  const blocks = await ui.findAll({ type: 'Code' })
  expect(blocks.map(block => block.props.source)).toEqual(['pytest -q', '1 failed'])
  expect((await ui.find({ type: 'Text', text: /^Output/ }))?.props.color).toBe('error')
  const reads = requests.length
  await ui.press({ key: 'entry-scout-0' })
  expect(requests.length).toBe(reads) // a plain line opens locally
  expect(await ui.find({ type: 'Code' })).toBeUndefined()
  await ui.press({ key: 'entry-scout-0' })
  expect(await ui.findAll({ type: 'Text', text: /^All done$/ })).toHaveLength(1)
  await ui.unmount()
})

test('sub-agents list in the details and swap the activity list to their own calls', async ($, on) => {
  const clock = base(on)
  const requests: any[] = []
  on('process.run', (_, e) => {
    const request = JSON.parse(e.init?.stdin || '{}')
    requests.push(request)
    if (request.tool) return { value: { exitCode: 0, stdout: JSON.stringify({ tool: { input: 'ls', output: 'a.py' } }),
      stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
    const focused = request.focus?.scout === 8
    const detail = { ...row('scout').detail,
      logs: focused ? ['[20:41:27] [toolu_01X] [tool_use] Bash({"command": "ls"})']
        : ['[20:22:08] [T-866] [-> sub-agent #8: docs-writer] launching: Condense the plan'],
      subagents: [{ id: 8, type: 'docs-writer', description: 'Condense the plan', status: 'running', at: '20:22' },
        { id: 7, type: 'coder', description: 'Fix C4', status: 'done', at: '19:58' }],
      ...(focused ? { focus: { id: 8, type: 'docs-writer', description: 'Condense the plan', status: 'running' } } : {}) }
    return { value: { exitCode: 0, stdout: JSON.stringify({ rows: [{ ...row('scout', 'manager-session'), detail }] }),
      stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'detail-scout' })
  await clock.advance(1)
  expect((await ui.find({ type: 'Text', text: /#7 coder/ }))?.text).toContain('Fix C4')
  // The launch line in the pair's own activity opens that sub-agent too.
  await ui.press({ key: 'tools-toggle-scout' })
  await ui.press({ key: 'entry-scout-0' })
  await clock.advance(1)
  expect(requests.at(-1)?.focus).toEqual({ scout: 8 })
  expect((await ui.find({ type: 'Text', text: /Activity · #8/ }))?.text).toContain('live')
  await ui.press({ key: 'entry-scout-0' })
  expect(requests.at(-1)?.tool).toEqual({ pair: 'scout', tag: 'toolu_01X', sub: 8 })
  await ui.press({ key: 'unfocus-scout' })
  await clock.advance(1)
  expect(requests.at(-1)?.focus).toEqual({})
  expect((await ui.find({ key: 'tools-toggle-scout' }))?.props.label).toBe('▾ Tool activity (1)')
  await ui.unmount()
})

test('clearing the session clears the view and ends polling', async ($, on) => {
  const clock = base(on)
  let calls = 0
  on('session.end', (_, e) => ({ sessionId: e.sessionId }))
  on('process.run', () => {
    calls++
    return { value: { exitCode: 0, stdout: JSON.stringify({ rows: [row('scout', 'manager-session')] }),
      stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await $.session.end({ reason: 'clear', sessionId: 'manager-session' })
  expect(await ui.find({ type: 'Text', text: /scout/ })).toBeUndefined()
  await clock.advance(6000)
  expect(calls).toBe(1)
  await ui.unmount()
})

test('context bar and alert are visible in each row, including unknown idle context', async ($, on) => {
  const clock = base(on)
  const alerted = { ...row('scout', 'manager-session'), context: {
    used: 110000, window: 200000, percent: 55, alert_at: 110000, above_alert: true } }
  const idle = { ...row('idle-codex'), status: 'idle', context: {
    used: null, window: 200000, percent: null, alert_at: 140000, above_alert: false } }
  on('process.run', () => ({ value: { exitCode: 0, stdout: JSON.stringify({ rows: [alerted, idle] }),
    stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  for (const surface of ['desktop', 'terminal'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    if (surface === 'terminal') expect((await ui.find({ type: 'Text', text: /█████░░░░░/ }))?.text).toBe('█████░░░░░')
    else {
      const tree = JSON.stringify(await ui.drawn())
      expect(tree).toContain('55% of context used')
      expect(tree).toContain('#e5484d')
    }
    expect((await ui.find({ type: 'Text', text: /110k/ }))?.text).toBe('55% used · 110k / 200k')
    expect(await ui.find({ type: 'Text', text: /Alert reached|until alert/ })).toBeUndefined()
    await ui.press({ key: 'all' })
    await clock.advance(1)
    expect(await ui.find({ type: 'Text', text: /idle-codex/ })).toBeUndefined()
    await ui.press({ key: 'idle' })
    expect((await ui.find({ type: 'Text', text: /idle-codex/ }))?.text).toContain('idle-codex')
    expect((await ui.find({ type: 'Text', text: /context —/ }))?.text).toBe('context —')
    await ui.press({ key: 'idle' })
    await ui.press({ key: 'waiting' })
    await ui.unmount()
  }
})

test('scope and expansion reach the reader; collapsed rows show no log detail', async ($, on) => {
  const clock = base(on)
  const requests: { all: boolean; session: string; expanded: string[]; cache: unknown }[] = []
  on('process.run', (_, e) => {
    const request = JSON.parse(e.init?.stdin || '{}')
    requests.push(request)
    return { value: { exitCode: 0, stdout: JSON.stringify({ rows: [row('scout', 'manager-session')],
      cache: { tasks: { example: { summary: { status: 'running' } } } } }),
      stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(requests[0]?.all).toBe(false)
  expect(requests[0]?.session).toBe('manager-session')
  expect(requests[0]?.expanded).toEqual([])
  expect(await ui.find({ type: 'Text', text: /Running the tests/ })).toBeUndefined()
  await ui.press({ key: 'detail-scout' })
  await clock.advance(1)
  expect(requests.at(-1)?.expanded).toEqual(['scout'])
  expect(requests.at(-1)?.cache).toEqual({ tasks: { example: { summary: { status: 'running' } } } })
  // Tool activity starts collapsed in an expanded card too.
  expect(await ui.find({ type: 'Text', text: /Running the tests/ })).toBeUndefined()
  await ui.press({ key: 'tools-toggle-scout' })
  expect((await ui.find({ type: 'Text', text: /Running the tests/ }))?.text).toBe('Running the tests')
  await ui.press({ key: 'all' })
  await clock.advance(1)
  expect(requests.at(-1)?.all).toBe(true)
  await ui.unmount()
})

test('hidden or unplaced panes do not start a filesystem refresh', async ($, on) => {
  mock.env(on, { HOME: '/home/user' })
  const clock = mock.clock(on)
  on('command.register', () => ({ value: { command: 'pairs' } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.id', () => ({ value: 'manager-session' }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  let shown = true
  let placed = true
  on('ui.panes', () => ({ value: [{ ...VISIBLE, isShown: shown, isPlaced: placed }] }))
  let calls = 0
  on('process.run', () => {
    calls++
    return { value: { exitCode: 0, stdout: '{"rows":[]}', stderr: '',
      isStdoutTruncated: false, isStderrTruncated: false } }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  expect(calls).toBe(1)
  shown = false
  await clock.advance(4000)
  expect(calls).toBe(1)
  shown = true
  placed = false
  await clock.advance(4000)
  expect(calls).toBe(1)
  placed = true
  await clock.advance(5000)
  expect(calls).toBe(2)
})

test('all view orders working then recent completions and collapses old idle pairs', async ($, on) => {
  const clock = base(on)
  const rows = [
    { ...row('ancient'), status: 'idle', backend: 'claude', model: 'claude-sonnet-4-6',
      finished_at: '2026-10-26T08:00:00Z', finished_ago_s: 14400 },
    { ...row('older'), status: 'idle', backend: 'claude', model: 'claude-opus-5-5',
      finished_at: '2026-10-26T11:00:00Z', finished_ago_s: 3600 },
    { ...row('recent'), status: 'idle', outcome: 'failed', model: 'gpt-6-astra',
      finished_at: '2026-10-26T11:48:00Z', finished_ago_s: 720 },
    row('working'),
  ]
  on('process.run', () => ({ value: { exitCode: 0, stdout: JSON.stringify({ rows }), stderr: '',
    isStdoutTruncated: false, isStderrTruncated: false } }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect((await ui.find({ type: 'Button', key: 'waiting' }))?.props.variant).toBe('primary')
  expect((await ui.find({ type: 'Text', text: /No recorded waits/ }))?.text).toContain('Choose All')
  await ui.press({ key: 'all' })
  await clock.advance(1)
  expect((await ui.find({ type: 'Button', key: 'all' }))?.props.variant).toBe('primary')
  expect((await ui.find({ type: 'Button', key: 'waiting' }))?.props.variant).toBeUndefined()
  expect((await ui.findAll({ type: 'Text', text: /^(working|recent|older|ancient)$/ })).map(item => item.text))
    .toEqual(['working', 'recent', 'older'])
  expect((await ui.find({ type: 'Text', text: /^Opus/ }))?.text).toBe('Opus 5.5')
  expect((await ui.find({ type: 'Text', text: /^6 Astra/ }))?.text).toBe('6 Astra')
  expect((await ui.find({ type: 'Text', text: /^failed/ }))?.text).toContain('failed · ')
  expect((await ui.find({ type: 'Button', key: 'idle' }))?.text).toContain('Idle (1)')
  expect(await ui.find({ type: 'Button', key: 'refresh' })).toBeUndefined()
  await ui.press({ key: 'idle' })
  expect((await ui.find({ type: 'Text', text: /^ancient$/ }))?.text).toBe('ancient')
  expect(await ui.find({ type: 'Button', key: 'detail-ancient' })).toBeUndefined()
  await ui.unmount()
})

test('model labels preserve versions and leave unresolved aliases unversioned', async ($, on) => {
  const clock = base(on)
  const models = ['claude-opus-5-5', 'claude-fable-5-1', 'claude-sonnet-5-5', 'claude-haiku-5-5',
    'gpt-6-astra', 'gpt-6.1-sol', 'sol']
  on('process.run', () => ({ value: { exitCode: 0, stdout: JSON.stringify({ rows: models.map((model, index) => ({
    ...row(`pair-${index}`, 'manager-session'), model, backend: model.startsWith('claude-') ? 'claude' : 'codex',
  })) }), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  const texts = (await ui.findAll({ type: 'Text' })).map(item => item.text)
  for (const label of ['Opus 5.5', 'Fable 5.1', 'Sonnet 5.5', 'Haiku 5.5', '6 Astra', '6.1 Sol', 'Sol']) {
    expect(texts).toContain(label)
  }
  await ui.unmount()
})

test('All and expanded Idle bars use bounded whole-number widths for edge-case fills', async ($, on) => {
  const clock = base(on)
  const fills = [54.7, 123.4, -4.2, NaN, null]
  const rows = ['busy', 'idle'].flatMap(status => fills.map((percent, index) => ({
    ...row(`${status}-${index}`), status,
    context: { ...row('context').context, percent },
  })))
  // JSON.stringify turns NaN into null. Inject the view at the state boundary
  // so this regression exercises barWidth's non-finite branch as well.
  let stateReads = 0
  on('state.get', { plugin: 'pairs-pane', key: 'view' }, async (_, e, next) => {
    stateReads++
    const result = await next(e)
    return { value: { ...result.value,
      value: { rows, error: null, notice: null, session: 'manager-session', home: '/custom/claude' } } }
  })
  on('process.run', () => ({ value: { exitCode: 0, stdout: '{"rows":[]}', stderr: '',
    isStdoutTruncated: false, isStderrTruncated: false } }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'all' })
  await clock.advance(1)
  expect(stateReads).toBeGreaterThan(0)
  for (const idleExpanded of [false, true]) {
    if (idleExpanded) await ui.press({ key: 'idle' })
    const boxes = await ui.findAll({ type: 'Box' })
    expect(boxes.length).toBeGreaterThan(0)
    for (const { props } of boxes) {
      if (props.width !== undefined) {
        expect(typeof props.width === 'number' ? Number.isInteger(props.width)
          : typeof props.width === 'string' && /^\d+%$/.test(props.width)).toBe(true)
      }
      // Audit every numeric layout/spacing prop too, including fixed heights,
      // gap and marginTop, so new sizing expressions cannot hide elsewhere.
      for (const value of Object.values(props)) {
        if (typeof value === 'number') expect(Number.isInteger(value)).toBe(true)
        if (typeof value === 'string' && value.endsWith('%')) {
          expect(/^\d+%$/.test(value)).toBe(true)
          expect(Number(value.slice(0, -1))).toBeGreaterThanOrEqual(0)
          expect(Number(value.slice(0, -1))).toBeLessThanOrEqual(100)
        }
      }
    }
    const rings = (await ui.findAll({ type: 'Svg' })).map(svg => /stroke-dasharray="([\d.]+) /.exec(String(svg.props.source))?.[1])
    // Fills clamp to 0..100% of the ring; unknown or NaN draw an empty ring.
    expect(rings.every(dash => dash !== undefined && Number(dash) >= 0 && Number(dash) <= 34.56)).toBe(true)
    expect(rings).toContain('34.56')
    expect(await ui.findAll({ type: 'Text', text: /^context —$/ })).toHaveLength(idleExpanded ? 4 : 2)
  }
  await ui.unmount()
})

test('input redraws cached rows while a slow reader is pending; refreshes never overlap', async ($, on) => {
  const clock = base(on)
  let calls = 0
  let release: () => void = () => {}
  on('process.run', async () => {
    calls++
    if (calls === 2) await new Promise<void>(resolve => { release = resolve })
    return { value: { exitCode: 0, stdout: JSON.stringify({ rows: [row('scout', 'manager-session'), row('other')] }),
      stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  expect(calls).toBe(0)
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'all' })
  expect(calls).toBe(1) // the click itself starts no read
  expect((await ui.find({ type: 'Text', text: /^other$/ }))?.text).toBe('other')
  await clock.advance(1) // second read remains suspended until release()
  expect(calls).toBe(2)
  await ui.press({ key: 'detail-scout' })
  expect((await ui.find({ key: 'reply-scout' }))?.props.text).toBe('Finished reply')
  await ui.press({ key: 'detail-scout' })
  expect(await ui.find({ key: 'reply-scout' })).toBeUndefined()
  await ui.press({ key: 'waiting' })
  expect(await ui.find({ type: 'Text', text: /^other$/ })).toBeUndefined()
  await clock.advance(10000)
  expect(calls).toBe(2)
  await ui.press({ key: 'close' })
  release()
  await clock.advance(5000)
  expect(calls).toBe(2)
  await ui.unmount()
})

test('expanded reply and log controls are local; transcript pages load only on request', async ($, on) => {
  const clock = base(on)
  let calls = 0
  const reply = Array.from({ length: 20 }, (_, i) => `reply line ${i}`).join('\n')
  const activity = Array.from({ length: 22 }, (_, i) => `[21:30:00] log line ${i} ${'complete word '.repeat(40)}`)
  on('process.run', (_, e) => {
    calls++
    const request = JSON.parse(e.init?.stdin || '{}')
    const data = request.transcript ? { transcript: { lines: [{ role: 'assistant', at: '2026-10-26T20:30:00Z', text: 'Transcript text' }], older: null, newer: false, note: null } }
      : { rows: [{ ...row('scout', 'manager-session'), context: { used: 121000, window: 828000, percent: 14.6, above_alert: false },
        turn: { task_id: 'task-2', kind: 'send', started_at: '2026-10-26T20:31:00Z', message: 'Check the change' },
        detail: { reply, reply_at: '2026-10-26T20:30:00Z', logs: activity, note: null } }] }
    return { value: { exitCode: 0, stdout: JSON.stringify(data), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'detail-scout' })
  expect((await ui.find({ type: 'Text', text: /^Latest reply · / }))?.text).toBe(`Latest reply · ${localTime('2026-10-26T20:30:00Z')} · a newer turn is running`)
  expect((await ui.find({ type: 'Text', text: /Check the change/ }))?.text).toBe('↳ Check the change')
  expect((await ui.find({ key: 'reply-scout' }))?.props.text).not.toContain('reply line 19')
  await ui.press({ key: 'tools-toggle-scout' })
  expect(await ui.find({ type: 'Text', text: /log line 0 / })).toBeUndefined()
  // Newest first: the latest entry leads the list.
  expect((await ui.findAll({ type: 'Text', text: /log line \d+ / }))[0]?.text).toContain('log line 21 ')
  const before = calls
  await ui.press({ key: 'reply-more-scout' })
  await ui.press({ key: 'logs-more-scout' })
  expect(calls).toBe(before)
  expect((await ui.find({ key: 'reply-scout' }))?.props.text).toBe(reply)
  expect((await ui.find({ type: 'Text', text: /log line 0 / }))?.text).toBe(activity[0].replace('[21:30:00] ', '').trim())
  expect((await ui.find({ type: 'Text', text: /121k/ }))?.text).toBe('15% used · 121k / 828k')
  expect(await ui.find({ type: 'Text', text: /PID|task-id|turn open/ })).toBeUndefined()
  await ui.press({ key: 'transcript-scout' })
  expect((await ui.find({ type: 'Text', text: /Loading transcript/ }))?.text).toContain('Loading')
  expect(calls).toBe(before)
  await clock.advance(1)
  expect((await ui.find({ type: 'Text', text: /^Transcript text$/ }))?.text).toBe('Transcript text')
  await ui.press({ key: 'back' })
  expect((await ui.find({ type: 'Text', text: /^scout$/ }))?.text).toBe('scout')
  await ui.unmount()
})

test('a notification the reader labels shows its label as the author, dimmed like any notification', async ($, on) => {
  const clock = base(on)
  reader(on, request => request.transcript ? { transcript: { lines: [
    { role: 'notification', at: null, text: 'Peer words', label: 'message from another session (builder)' },
    { role: 'notification', at: null, text: 'Reminder words' },
    { role: 'notification', at: null, text: 'Odd label', label: 7 },
    { role: 'user', at: null, text: 'Manager words', label: 'ignored on a user line' },
  ], note: null, start: 0, end: 10, size: 10, older: null, newer: false } } : { rows: [row('scout', 'manager-session')] })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'transcript-scout' })
  await clock.advance(1)
  const texts = (await ui.findAll({ type: 'Text' })).map(item => item.text)
  expect(texts).toContain('message from another session (builder)')
  expect(texts.filter(item => item === 'notification')).toHaveLength(2)
  expect(texts).toContain('manager')
  expect(texts).not.toContain('ignored on a user line')
  expect((await ui.find({ type: 'Text', text: /^Peer words$/ }))?.props.dimColor).toBe(true)
  expect((await ui.find({ type: 'Text', text: /^Manager words$/ }))?.props.dimColor).toBe(false)
  await ui.unmount()
})

test('partial history notices stay hidden unless a visible busy or recent row is affected', async ($, on) => {
  const clock = base(on)
  let affected = false
  on('process.run', () => ({ value: { exitCode: 0, stdout: JSON.stringify({ notice: 'old history omitted',
    rows: [{ ...row('scout', 'manager-session'), partial: affected }] }), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /read limits|old history/ })).toBeUndefined()
  affected = true
  await clock.advance(5000)
  expect((await ui.find({ type: 'Text', text: /read limits/ }))?.props.dimColor).toBe(true)
  await ui.unmount()
})

test('context widget uses the pair alert level for bar and header indicator colours', async ($, on) => {
  const clock = base(on)
  const cases = [
    { name: 'normal', used: 479900, alert: 600000, color: 'blue', glyph: '◑' },
    { name: 'approaching', used: 480000, alert: 600000, color: 'yellow', glyph: '◑' },
    { name: 'reached', used: 600000, alert: 600000, color: 'red', glyph: '◑' },
    { name: 'override', used: 81000, alert: 100000, color: 'yellow', glyph: '○' },
    { name: 'desktop-example', used: 512600, alert: 620600, color: 'yellow', glyph: '◑' },
  ]
  on('process.run', () => ({ value: { exitCode: 0, stdout: JSON.stringify({ rows: [
    ...cases.map(item => ({ ...row(item.name, 'manager-session'), context: {
      used: item.used, window: 1000000, percent: item.used / 10000, alert_at: item.alert, above_alert: item.used >= item.alert,
    } })),
    { ...row('idle-alert'), status: 'idle', context: { used: 900000, window: 1000000, percent: 90, alert_at: 600000, above_alert: true } },
    { ...row('unknown', 'manager-session'), context: null },
  ] }), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  const hex: Record<string, string> = { blue: '#3e7bfa', yellow: '#e5a00d', red: '#e5484d' }
  for (const item of cases) {
    const indicator = await ui.find({ key: `indicator-${item.name}` })
    expect(JSON.stringify(indicator?.children)).toContain(hex[item.color])
  }
  expect((await ui.find({ type: 'Text', text: /^51% used/ }))?.text).toBe('51% used · 512.6k / 1M')
  expect(await ui.find({ type: 'Text', text: /until alert|Alert reached/ })).toBeUndefined()
  expect((await ui.find({ type: 'Text', text: /^context —$/ }))?.props.dimColor).toBe(true)
  await ui.press({ key: 'all' })
  await ui.press({ key: 'idle' })
  const compact = await ui.find({ key: 'indicator-idle-alert' })
  expect(JSON.stringify(compact?.children)).toContain('#e5484d')
  await ui.unmount()
})

test('interrupted turns have attention status and no-reply labels with matching local times', async ($, on) => {
  const clock = base(on)
  const outcomes = ['orphaned', 'failed', 'stopped', 'crashed']
  on('process.run', () => ({ value: { exitCode: 0, stdout: JSON.stringify({ rows: outcomes.map(outcome => ({
    ...row(outcome, 'manager-session'), status: outcome, outcome,
    finished_at: '2026-10-29T13:15:00+00:00', finished_ago_s: 60,
    detail: { reply: null, reply_at: '2026-10-29T13:15:00', outcome, logs: [], note: null },
  })) }), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  for (const outcome of outcomes) {
    await ui.press({ key: `detail-${outcome}` })
    const status = await ui.find({ type: 'Text', text: new RegExp(`^${outcome} · `) })
    const label = await ui.find({ type: 'Text', text: new RegExp(`^No reply \\(turn ${outcome}\\)`) })
    expect(status?.props.color).toBe(outcome === 'crashed' ? 'error' : 'warning')
    expect(status?.text.split(' · ')[1]).toBe(label?.text.split(' · ')[1])
  }
  expect(await ui.find({ type: 'Text', text: /Latest reply|ORPHANED:|idle · finished/ })).toBeUndefined()
  await ui.unmount()
})

test('expanded detail never retains an old log tail when its refresh is unavailable', async ($, on) => {
  const clock = base(on)
  let calls = 0
  on('process.run', () => {
    calls++
    const detail = calls === 2 ? null : { ...row('scout').detail,
      logs: calls === 1 ? ['[21:53:00] [T-562] older day'] : ['[14:10:00] [T-566] new day', '[14:10:01] [T-567] new day'] }
    return { value: { exitCode: 0, stdout: JSON.stringify({ rows: [{ ...row('scout', 'manager-session'), detail }] }),
      stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'detail-scout' })
  await ui.press({ key: 'tools-toggle-scout' })
  expect((await ui.find({ type: 'Text', text: /older day/ }))?.text).toBe('older day')
  await clock.advance(1)
  expect(await ui.find({ type: 'Text', text: /older day/ })).toBeUndefined()
  await clock.advance(5000)
  const times = await ui.findAll({ type: 'Text', text: /^14:10$/ })
  expect(times).toHaveLength(2)
  expect((await ui.findAll({ type: 'Text', text: /new day/ })).length).toBe(2)
  await ui.unmount()
})

test('budget-skipped pairs stay visible as compact rows and always surface a notice', async ($, on) => {
  const clock = base(on)
  on('process.run', () => ({ value: { exitCode: 0, stdout: JSON.stringify({ budget_limited: true,
    notice: 'Details skipped (budget); all known registry pairs are still listed.', rows: [
      { ...row('zz-temper'), status: 'unknown', details_skipped: true, compact: true, partial: true },
      { ...row('old-idle'), status: 'idle', compact: true },
    ] }), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'all' })
  expect((await ui.find({ type: 'Text', text: /^zz-temper$/ }))?.text).toBe('zz-temper')
  expect((await ui.find({ type: 'Text', text: /details skipped \(budget\)/ }))?.text).toContain('details skipped (budget)')
  expect((await ui.find({ type: 'Text', text: /all known registry pairs/ }))?.props.dimColor).toBe(true)
  expect(await ui.find({ key: 'detail-zz-temper' })).toBeUndefined()
  await ui.press({ key: 'idle' })
  expect((await ui.find({ type: 'Text', text: /^old-idle$/ }))?.text).toBe('old-idle')
  await ui.unmount()
})

function reader(on: On, answer: (request: any) => unknown) {
  const requests: any[] = []
  on('process.run', (_, e) => {
    const request = JSON.parse(e.init?.stdin || '{}')
    requests.push(request)
    return { value: { exitCode: 0, stdout: JSON.stringify(answer(request)), stderr: '',
      isStdoutTruncated: false, isStderrTruncated: false } }
  })
  return requests
}

function text(content: string) {
  return { content: [{ type: 'text', text: content }], isError: false }
}

// pair_send_async's replies, built as server.py builds them (_format_async_handle, model_hint layout).
const STEER_REASON = 'Follow-up written to the running Claude turn'
function steeredReply(task: string, armed = 'No new completion notification was armed for this steer; '
  + 'follow the original task with pair_poll.') {
  return `Async task: ${task}\nscout: claude-opus-5-5; ${armed}; ${STEER_REASON}; continuing the existing task; pair_poll('${task}')`
}
function queuedReply(task: string, reason: string, armed = 'auto-watch hook armed') {
  return `Async task: ${task}\nscout: claude-opus-5-5; ${armed}; Not steered: ${reason}. Instead it was queued as a normal send `
    + 'with a new task ID: it runs as its own turn, right away if the pair is idle, otherwise after the current turn ends.'
}
const COLD = "this MCP server has no warm runtime for the pair (it is cold here, or another session's MCP server is running it)"

test('server log lines: steer and send drop their ids, a self-woken turn reads as one, old kinds still parse', async () => {
  expect(parseLog('[10:15:02] [steer 3f2a9c1e-8b7d-4e6f-9a0b-1c2d3e4f5a6b] Also cover the edge case / and the docs'))
    .toEqual({ at: '10:15', kind: 'steer', text: 'Also cover the edge case / and the docs', color: 'permission' })
  expect(parseLog(`[10:15:03] [steer 3f2a9c1e-8b7d-4e6f-9a0b-1c2d3e4f5a6b] ${PANE_PREFIX}stop after this file`).text)
    .toBe('you (pane): stop after this file')
  expect(parseLog('[10:14:00] [send 6f1e2d3c-1a2b-4c3d-8e4f-5a6b7c8d9e0f] Review the change / then report…'))
    .toEqual({ at: '10:14', kind: 'send', text: 'Review the change / then report…' })
  expect(parseLog('[10:20:00] === SELF-WOKEN TURN (task abcd1234) — the pair resumed on its own after background work '
    + 'completed; no pair_send behind this turn ===')).toEqual({ at: '10:20', kind: 'woke', text: 'resumed on its own after background work', dim: true })
  expect(parseLog('[10:14:01] [user] An older brief')).toMatchObject({ kind: 'brief', text: 'An older brief', dim: true })
  expect(parseLog('[10:14:02] [sub-agent #3] [T-9] [tool_use] Read({"file_path": "a.py"})')).toMatchObject({ kind: 'Read', tag: 'T-9' })
})

test('the async-task handle is read from either reply layout, and the note quotes at most 500 characters', async () => {
  expect(TASK_RE.exec(steeredReply('6f1e2d3c'))?.[1]).toBe('6f1e2d3c')
  expect(TASK_RE.exec('Not steered: busy.\nAsync task: 77aa-01\n  pair_poll(\'scout\')')?.[1]).toBe('77aa-01')
  expect(TASK_RE.exec('No handle here')).toBeNull()
  const note = sendNote('scout', 'x'.repeat(600), 'Async task: 77aa\nscout: Luna; something new')
  expect(note).toBe(`The user messaged pair scout from the Pairs pane: «${'x'.repeat(499)}…». Queued as task 77aa. `
    + `pair_poll('77aa') for its reply (the auto-watch hook reports it if this session has one).`)
})

test('notes and the pane line say steered or queued (and why), never the hook config the reply reports', async () => {
  const steered = steeredReply('6f1e2d3c', 'auto-watch hook armed')
  expect(sendLine(steered.replace('running Claude turn', 'running Codex turn'))).toBe(sendLine(steered))
  expect(sendNote('scout', 'Also the docs', steered)).toBe('The user messaged pair scout from the Pairs pane: «Also the docs». '
    + "It joined task 6f1e2d3c (the manager's send) as a follow-up; any watch on that task still applies.")
  expect(sendLine(steered)).toBe('Steered into the running turn · task 6f1e2d3c')
  const queued = queuedReply('77aa-01', COLD)
  expect(sendNote('scout', 'Also the docs', queued)).toBe('The user messaged pair scout from the Pairs pane: «Also the docs». '
    + `Not steered (${COLD}); queued as task 77aa-01. pair_poll('77aa-01') for its reply (the auto-watch hook reports it if this session has one).`)
  expect(sendLine(queued)).toBe('Queued as task 77aa-01 · pair idle')
  expect(sendLine(queued, { kind: 'send', busy: true })).toBe('Queued as task 77aa-01 · busy with a send it cannot join')
  const codex = queuedReply('88cc', 'Codex pairs cannot be steered yet', 'Codex completion notification armed')
  expect(sendLine(codex)).toBe('Queued as task 88cc · Codex')
  expect(sendLine('Async task: 99dd\nscout: Luna; auto-watch hook armed')).toBe('Queued as task 99dd')
  expect(sendNote('scout', 'hi', 'Done.')).toBe('The user messaged pair scout from the Pairs pane: «hi». The reply named no task.')
  for (const reply of [steered, queued, codex]) {
    // The note names the hook in its own words (it may report the reply), never the server's config line.
    expect(sendNote('scout', 'hi', reply)).not.toMatch(/auto-watch hook armed|completion notification|claude-opus/)
    expect(sendLine(reply)).not.toMatch(/auto-watch|completion notification|claude-opus/)
  }
})

test('the pane line shortens each server reason and the task id; the note keeps the full reason', async () => {
  // The reasons exactly as runtime.steer / server.py word them (pinned in tests/test_steer.py).
  const IDLE = 'no send from this MCP server is running on the pair: it is idle, or in a self-woken turn '
    + '(one it started itself when background work finished)'
  const cases: [string, Record<string, unknown>, string][] = [
    [IDLE, {}, 'pair idle'],
    [IDLE, { kind: 'self_woken', busy: true }, 'self-woken turn'],
    [IDLE, { kind: 'send', busy: true }, 'busy with a send it cannot join'],
    [IDLE, { kind: 'task', busy: true }, 'pair busy'],
    [IDLE, { kind: null, busy: true }, 'between turns, background running'],
    [IDLE, { queued: true }, 'behind queued sends'],
    [COLD, {}, 'pair idle'],
    [COLD, { kind: 'send', busy: true }, 'busy with a send it cannot join'],
    ['Codex pairs cannot be steered yet', {}, 'Codex'],
    ['this runtime has not confirmed steering support yet (the first turn after each start cannot be steered)', {}, 'first turn'],
    ['the running turn is being stopped', {}, 'turn being stopped'],
    ["the running turn already holds the CLI's maximum of 64 messages (the original plus 63 follow-ups)", {}, 'follow-up limit reached'],
    ["the pair's runtime is no longer alive", {}, 'runtime gone'],
    // A default (steer=None) send's reasons (claude-squared 0.26); the pane's strict Send never gets them.
    ['the running turn ended before the follow-up was delivered', {}, 'turn ended'],
    ['this call passes per-call overrides or hard_timeout_seconds, which cannot join a running turn', {}, 'overrides'],
    ['the message is empty', {}, 'empty message'],
    ['some new reason: with detail (and more)', {}, 'some new reason'],
  ]
  for (const [reason, context, short] of cases) expect(shortReason(reason, context)).toBe(short)
  const reply = queuedReply('0123456789abcdef', IDLE)
  expect(sendLine(reply, { kind: 'self_woken', busy: true })).toBe('Queued as task 01234567 · self-woken turn')
  expect(sendNote('scout', 'hi', reply)).toContain(`Not steered (${IDLE}); queued as task 0123456789abcdef.`)
  expect(sendLine(steeredReply('0123456789abcdef'))).toBe('Steered into the running turn · task 01234567')
})

test('busy cards say what the turn is on, collapsed too; queued-only pairs are not working', async ($, on) => {
  const clock = base(on)
  const start = '2026-10-26T12:00:00Z'
  const long = 'Fix the parser.\nThen run the tests.\nThen update the docs.\nFinally report back.'
  const rows = [
    { ...row('sender', 'manager-session'), turn: { task_id: 'a1', kind: 'send', started_at: start, message: long,
      steer_count: 1, last_steer: { at: '2026-10-26T11:59:00Z', preview: 'an older steer' } },
      queued: [{ task_id: 'q1', preview: 'first queued', at: null }, { task_id: 'q2', preview: `${PANE_PREFIX}second queued`, at: null }],
      queued_count: 4 },
    { ...row('woken', 'manager-session'), turn: { task_id: 'a2', kind: 'self_woken', started_at: start, message: '<self-woken turn> …',
      woke_after: [{ kind: 'local_bash', description: 'npm test', status: 'completed', ended_at: start },
        { kind: 'local_agent', description: 'scan', status: 'completed', ended_at: start }],
      last_send: { task_id: 'a0', message: `${PANE_PREFIX}check the build`, at: start } } },
    { ...row('steered', 'manager-session'), turn: { task_id: 'a3', kind: 'task', started_at: start, message: 'Write the report',
      steer_count: 2, last_steer: { at: '2026-10-26T12:05:00Z', preview: 'also the appendix' } } },
    { ...row('waiting', 'manager-session'), status: 'queued', turn: null,
      queued: [{ task_id: 'q3', preview: 'next job', at: null }], queued_count: 1 },
  ]
  reader(on, () => ({ rows }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  for (const surface of ['desktop', 'terminal'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    const texts = (await ui.findAll({ type: 'Text' })).map(item => item.text)
    expect(texts).toContain('WORKING · 3')
    expect(texts).toContain('QUEUED · 1')
    expect(texts).toContain('↳ Fix the parser.\nThen run the tests.\nThen update the docs. …')
    expect(texts).toContain('↳ self-woken after local_bash · npm test (+1 more)')
    expect(texts).toContain('last send: you (pane): check the build')
    expect(texts).toContain(`steered ×2 · ${localTime('2026-10-26T12:05:00Z')} · also the appendix`)
    expect(texts.some(item => item.includes('an older steer'))).toBe(false) // older than its turn
    expect(texts).toContain('queued (4): first queued')
    expect(texts).toContain('queued: you (pane): second queued')
    expect(texts).toContain('+2 more queued')
    expect(texts).toContain('queued: next job')
    expect(texts).toContain('queued · 1')
    expect(await ui.find({ key: 'interrupt-waiting' })).toBeUndefined()
    expect(await ui.find({ key: 'interrupt-sender' })).toBeDefined()
    await ui.press({ key: 'turn-more-sender' })
    expect((await ui.find({ type: 'Text', text: /Finally report back/ }))?.text).toBe(`↳ ${long}`)
    await ui.press({ key: 'turn-more-sender' })
    await ui.unmount()
  }
})

test('a collapsed card keeps its detail only while the turn is the same', async ($, on) => {
  const clock = base(on)
  let turn = 'turn-1'
  reader(on, request => ({ rows: [{ ...row('scout', 'manager-session'),
    turn: { task_id: turn, kind: 'send', started_at: '2026-10-26T12:00:00Z', message: 'Work' },
    detail: request.expanded?.includes('scout') ? { ...row('scout').detail, reply: `Reply of ${turn}` } : null }] }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'detail-scout' })
  await clock.advance(1)
  expect((await ui.find({ key: 'reply-scout' }))?.props.text).toBe('Reply of turn-1')
  await ui.press({ key: 'detail-scout' })
  await clock.advance(1)
  await ui.press({ key: 'detail-scout' }) // reopened before any read: the kept detail
  expect((await ui.find({ key: 'reply-scout' }))?.props.text).toBe('Reply of turn-1')
  await ui.press({ key: 'detail-scout' })
  await clock.advance(1)
  turn = 'turn-2'
  await clock.advance(5000)
  await ui.press({ key: 'detail-scout' })
  expect(await ui.find({ key: 'reply-scout' })).toBeUndefined()
  expect((await ui.find({ type: 'Text', text: /Loading conversation/ }))?.text).toBe('Loading conversation…')
  await clock.advance(1)
  expect((await ui.find({ key: 'reply-scout' }))?.props.text).toBe('Reply of turn-2')
  await ui.unmount()
})

test('the transcript opens at the newest messages, follows them, and pages Older, Newer and Latest', async ($, on) => {
  const clock = base(on)
  const at = '2026-10-26T20:30:00Z'
  const pages: Record<string, unknown> = {
    latest: { lines: [
      { role: 'user', at, text: 'Run the tests' },
      { role: 'user', at, text: `${PANE_PREFIX}stop after this file` },
      { role: 'notification', at, text: '<task-notification>done</task-notification>' },
      { role: 'assistant', at, text: 'Done.', note: 'Preview of a 900 KiB record' },
    ], note: null, start: 5000, end: 9000, size: 9000, older: 5000, newer: false },
    5000: { lines: [], note: null, start: 2000, end: 5000, size: 9000, older: 2000, newer: true },
    2000: { lines: [{ role: 'assistant', at, text: 'The first answer' }], note: null, start: 0, end: 2000, size: 9000, older: null, newer: true },
  }
  const requests = reader(on, request => request.transcript
    ? { transcript: pages[request.transcript.end === null ? 'latest' : String(request.transcript.end)] }
    : { rows: [row('scout', 'manager-session')] })
  const ends = () => requests.filter(request => request.transcript).map(request => request.transcript.end)
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'transcript-scout' })
  await clock.advance(1)
  expect(requests.at(-1)?.transcript).toEqual({ pair: 'scout', end: null })
  const time = localTime(at)
  const texts = (await ui.findAll({ type: 'Text' })).map(item => item.text)
  // Newest first, like the activity list: the reader's oldest-first page is drawn reversed.
  expect(texts).toContain('Newest first · updates as the pair works')
  expect(texts.indexOf('Done.')).toBeLessThan(texts.indexOf('stop after this file'))
  expect(texts.indexOf('stop after this file')).toBeLessThan(texts.indexOf('Run the tests'))
  expect(texts).toContain(`manager · ${time}`)
  expect(texts).toContain(`you (pane) · ${time}`)
  expect(texts).toContain('stop after this file')
  expect(texts).toContain(`pair · ${time}`)
  expect((await ui.find({ type: 'Text', text: /^<task-notification>/ }))?.props.dimColor).toBe(true)
  expect((await ui.find({ type: 'Text', text: /^Preview of a 900 KiB record$/ }))?.props.dimColor).toBe(true)
  expect(await ui.find({ key: 'transcript-newer' })).toBeUndefined()
  expect(await ui.find({ key: 'transcript-latest' })).toBeUndefined()
  // At Latest it follows the pair on the timer.
  await clock.advance(5000)
  expect(ends()).toEqual([null, null])
  await ui.press({ key: 'transcript-older' })
  await clock.advance(1)
  expect(ends()).toEqual([null, null, 5000])
  expect((await ui.find({ type: 'Text', text: /^No messages here\.$/ }))?.text).toBeDefined()
  // A page further back stays put.
  await clock.advance(10000)
  expect(ends()).toEqual([null, null, 5000])
  await ui.press({ key: 'transcript-older' })
  await clock.advance(1)
  expect((await ui.find({ type: 'Text', text: /^The first answer$/ }))?.text).toBeDefined()
  expect(await ui.find({ key: 'transcript-older' })).toBeUndefined()
  await ui.press({ key: 'transcript-newer' })
  await clock.advance(1)
  await ui.press({ key: 'transcript-newer' })
  await clock.advance(1)
  expect(ends()).toEqual([null, null, 5000, 2000, 5000, null])
  expect(await ui.find({ key: 'transcript-latest' })).toBeUndefined()
  await ui.press({ key: 'transcript-older' })
  await clock.advance(1)
  await ui.press({ key: 'transcript-latest' })
  await clock.advance(1)
  expect(ends()).toEqual([null, null, 5000, 2000, 5000, null, 5000, null])
  expect(await ui.find({ key: 'transcript-newer' })).toBeUndefined()
  await ui.unmount()
})

// Opened from a card list scrolled down, the page asks the pane back to its
// top, where the newest message is (the kit has no scroll window, so the ask
// is refused here and must not cost the page); each 5 s read lands on top.
for (const surface of ['desktop', 'terminal'] as const) {
  test(`at Latest the newest message is drawn first and replaced by each newer read (${surface})`, async ($, on) => {
    const clock = base(on)
    let written = 1
    const at = '2026-10-26T20:30:00Z'
    reader(on, request => request.transcript ? { transcript: { lines: Array.from({ length: written },
      (_, i) => ({ role: 'assistant', at, text: `message ${i + 1}` })), note: null, start: 0, end: written * 100,
      size: written * 100, older: null, newer: false } } : { rows: [row('scout', 'manager-session')] })
    await $.session.start({ cwd: '/project', surface, isInteractive: false })
    await clock.advance(1)
    const ui = await $.ui.mount({ ...PANE, surface, props: { ...PANE.props, scroll: { offset: 40, bodyRows: 30 } } })
    await ui.press({ key: 'transcript-scout' })
    await clock.advance(1)
    const messages = async () => (await ui.findAll({ type: 'Text', text: /^message \d+$/ })).map(item => item.text)
    expect(await messages()).toEqual(['message 1'])
    written = 3
    await clock.advance(5000)
    expect(await messages()).toEqual(['message 3', 'message 2', 'message 1'])
    expect(await ui.find({ type: 'Text', text: /Loading transcript/ })).toBeUndefined()
    await ui.unmount()
  })
}

// A tool-only stretch adds no message: at Latest a dim line above the newest
// one says the pair works past it, and follows on the 5 s read.
for (const surface of ['desktop', 'terminal'] as const) {
  test(`at Latest a freshness line tells tool calls since the newest message and the last activity (${surface})`, async ($, on) => {
    const clock = base(on)
    const at = '2026-10-26T20:30:00Z'
    let activity: unknown = { at: '2026-10-26T20:37:00Z', tools: 7, status: 'busy' }
    reader(on, request => request.transcript ? { transcript: { lines: [{ role: 'assistant', at, text: 'Running the suite' }],
      note: null, start: 50, end: 100, size: 100, older: request.transcript.end === null ? 50 : null, newer: false,
      activity: request.transcript.end === null ? activity : null } } : { rows: [row('scout', 'manager-session')] })
    await $.session.start({ cwd: '/project', surface, isInteractive: false })
    await clock.advance(1)
    const ui = await $.ui.mount({ ...PANE, surface })
    await ui.press({ key: 'transcript-scout' })
    await clock.advance(1)
    const FRESH = /tool calls? since|^last activity /
    const line = async () => (await ui.find({ type: 'Text', text: FRESH }))?.text
    const later = localTime('2026-10-26T20:37:00Z')
    expect(await line()).toBe(`working · 7 tool calls since · last activity ${later}`)
    expect((await ui.find({ type: 'Text', text: FRESH }))?.props.dimColor).toBe(true)
    // Above the newest message.
    const texts = (await ui.findAll({ type: 'Text' })).map(item => item.text)
    expect(texts.indexOf(await line())).toBeLessThan(texts.indexOf('Running the suite'))
    activity = { at: '2026-10-26T20:38:00Z', tools: 100, status: 'busy' }
    await clock.advance(5000)
    expect(await line()).toBe(`working · 99+ tool calls since · last activity ${localTime('2026-10-26T20:38:00Z')}`)
    // Stopped or crashed after those calls: never "working".
    activity = { at: '2026-10-26T20:37:00Z', tools: 7, status: 'stopped' }
    await clock.advance(5000)
    expect(await line()).toBe(`stopped · 7 tool calls since · last activity ${later}`)
    activity = { at: '2026-10-26T20:37:00Z', tools: 7, status: 'crashed' }
    await clock.advance(5000)
    expect(await line()).toBe(`crashed · 7 tool calls since · last activity ${later}`)
    // A status that says neither (idle, unknown, none): no word.
    for (const status of ['idle', 'unknown', null]) {
      activity = { at: '2026-10-26T20:37:00Z', tools: 7, status }
      await clock.advance(5000)
      expect(await line()).toBe(`7 tool calls since · last activity ${later}`)
    }
    activity = { at, tools: 0, status: 'busy' }
    await clock.advance(5000)
    expect(await line()).toBe(`last activity ${localTime(at)}`)
    activity = { at: null, tools: 1, status: 'busy' }
    await clock.advance(5000)
    expect(await line()).toBe('working · 1 tool call since')
    activity = null
    await clock.advance(5000)
    expect(await ui.find({ type: 'Text', text: FRESH })).toBeUndefined()
    // An older page has none, and the last Latest line does not carry over.
    activity = { at, tools: 3 }
    await clock.advance(5000)
    await ui.press({ key: 'transcript-older' })
    await clock.advance(1)
    expect(await ui.find({ type: 'Text', text: FRESH })).toBeUndefined()
    await ui.unmount()
  })
}

test('the send box prefixes, refuses empty, ignores a second Enter in flight, shows the reply and tells the manager', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  const requests = reader(on, () => ({ rows: [row('scout', 'manager-session')] }))
  const calls: any[] = []
  let answer: any = text(steeredReply('6f1e2d3c', 'auto-watch hook armed'))
  const snapshots = () => requests.filter(request => !request.current && !request.transcript).length
  on('mcp.call', async (_, e) => {
    calls.push(e)
    await clock.sleep(1000)
    // A refusal beneath the mod (no such server) rejects the call.
    return answer instanceof Error ? { deny: answer.message } : { value: answer }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await ui.find({ key: 'send-scout' })).toBeUndefined()
  await ui.press({ key: 'message-scout' })
  await ui.input({ key: 'send-scout', text: '  \n ' })
  expect((await ui.find({ type: 'Text', text: /nothing was sent/ }))?.text).toBe('Type a message first; nothing was sent.')
  expect(calls).toHaveLength(0)
  const before = snapshots()
  await ui.input({ key: 'send-scout', text: 'Please also check the docs' })
  expect((await ui.find({ type: 'Text', text: /^Sending/ }))?.text).toBe('Sending…')
  await ui.input({ key: 'send-scout', text: 'Please also check the docs' })
  expect(calls).toEqual([{ server: 'pair', tool: 'pair_send_async',
    args: { name: 'scout', message: `${PANE_PREFIX}Please also check the docs`, steer: true } }])
  await clock.advance(1000)
  await clock.advance(1)
  expect(calls).toHaveLength(1)
  expect((await ui.find({ type: 'Text', text: /^Steered/ }))?.text).toBe('Steered into the running turn · task 6f1e2d3c')
  expect(await ui.find({ type: 'Text', text: /auto-watch/ })).toBeUndefined()
  expect(await ui.find({ key: 'send-scout' })).toBeUndefined() // sent: the box closes and its text goes
  expect(session.appended().map(item => (item.message.content[0] as any).text)).toEqual([
    'The user messaged pair scout from the Pairs pane: «Please also check the docs». '
    + "It joined task 6f1e2d3c (the manager's send) as a follow-up; any watch on that task still applies."])
  expect(snapshots()).toBeGreaterThan(before) // a send re-reads the card at once
  // A refused send shows the error, keeps the text and tells no one.
  answer = { content: [{ type: 'text', text: 'Unknown pair: scout' }], isError: true }
  await ui.press({ key: 'message-scout' })
  await ui.input({ key: 'send-scout', text: 'Retry this' })
  await clock.advance(1000)
  expect((await ui.find({ type: 'Text', text: /^Unknown pair/ }))?.props.color).toBe('error')
  expect((await ui.find({ key: 'send-scout' }))?.props.value).toBe('Retry this')
  answer = new Error('MCP server "pair" is not connected')
  await ui.input({ key: 'send-scout', text: 'Retry this' })
  await clock.advance(1000)
  expect((await ui.find({ type: 'Text', text: /not connected/ }))?.props.color).toBe('error')
  expect(session.appended()).toHaveLength(1)
  await ui.unmount()
})

test('a send finishing after the pane closed still tells the manager', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  reader(on, () => ({ rows: [row('scout', 'manager-session')] }))
  on('mcp.call', async () => {
    await clock.sleep(1000)
    return { value: text(queuedReply('99bb', 'Codex pairs cannot be steered yet')) }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'message-scout' })
  await ui.input({ key: 'send-scout', text: 'Wrap up' })
  await ui.press({ key: 'close' })
  await clock.advance(1000)
  expect(session.appended().map(item => (item.message.content[0] as any).text)).toEqual([
    'The user messaged pair scout from the Pairs pane: «Wrap up». Not steered (Codex pairs cannot be steered yet); '
    + `queued as task 99bb. pair_poll('99bb') for its reply (the auto-watch hook reports it if this session has one).`])
  await ui.unmount()
})

test('the card header keeps the name: the status shrinks first and wraps', async ($, on) => {
  // The kit draws no widths, so this pins the layout props that give the name
  // priority (a long "finished … (just now)" once cut a name to "pane...").
  const clock = base(on)
  reader(on, () => ({ rows: [{ ...row('a-pair-with-a-long-name', 'manager-session'), status: 'idle',
    finished_at: '2026-10-26T20:30:00Z', finished_ago_s: 5 }] }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  const head = await ui.find({ key: 'head-a-pair-with-a-long-name' })
  const status = await ui.find({ key: 'status-a-pair-with-a-long-name' })
  expect(head?.props.minWidth).toBe(19)
  expect(status?.props.flexShrink).toBeGreaterThan(head?.props.flexShrink)
  expect((await ui.find({ type: 'Text', text: /finished .* \(just now\)/ }))?.props.wrap).toBe('wrap')
  await ui.unmount()
})

test('a pair only another session watches warns by the send box in All', async ($, on) => {
  const clock = base(on)
  reader(on, () => ({ rows: [row('reviewer', 'another-session'), row('scout', 'manager-session')] }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'all' })
  await clock.advance(1)
  await ui.press({ key: 'message-scout' })
  expect(await ui.find({ type: 'Text', text: /Another session manages/ })).toBeUndefined()
  await ui.press({ key: 'message-reviewer' })
  expect((await ui.find({ type: 'Text', text: /Another session manages/ }))?.text)
    .toBe("Another session manages this pair: a message from here queues behind that session's turn, and its manager gets no note.")
  await ui.press({ key: 'message-reviewer' })
  await ui.press({ key: 'interrupt-reviewer' })
  expect((await ui.find({ type: 'Text', text: /Another session manages/ }))?.text)
    .toBe("Another session manages this pair: interrupting stops that session's work, and its manager gets no note.")
  await ui.unmount()
})

test('app-server interrupt warns about a surviving command even after a steer', async ($, on) => {
  const clock = base(on)
  const turn = { task_id: 'task-8', kind: 'send', runtime: 'appserver', started_at: '2026-10-26T12:00:00Z',
    message: 'Long job', steer_count: 1, last_steer: { at: '2026-10-26T12:01:00Z', preview: 'also docs' } }
  reader(on, () => ({ rows: [{ ...row('scout', 'manager-session'), turn }] }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'interrupt-scout' })
  expect((await ui.find({ type: 'Text', text: /Cancel the app-server turn/ }))?.text).toContain('may still finish')
  expect(await ui.find({ type: 'Text', text: /hard-stops/ })).toBeUndefined()
  await ui.unmount()
})

test('interrupt arms a confirm, re-checks the turn, then soft-stops with the name alone and tells the manager', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  const turn = { task_id: 'task-7', kind: 'send', started_at: '2026-10-26T12:00:00Z', message: 'Long job', steer_count: 1,
    last_steer: { at: '2026-10-26T12:01:00Z', preview: 'and the docs' } }
  let now: any = { status: 'busy', turn }
  const requests = reader(on, request => request.current ? { current: now }
    : { rows: [{ ...row('scout', 'manager-session'), turn }] })
  const calls: any[] = []
  on('mcp.call', (_, e) => { calls.push(e); return { value: text('Stopped scout (task task-7).') } })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'interrupt-scout' })
  expect((await ui.find({ key: 'interrupt-scout' }))?.props.label).toBe('Confirm interrupt')
  expect((await ui.find({ type: 'Text', text: /follow-up message may not have been taken in/ }))?.text).toContain('hard-stops')
  await clock.advance(3000)
  expect((await ui.find({ key: 'interrupt-scout' }))?.props.label).toBe('Interrupt')
  expect(await ui.find({ type: 'Text', text: /follow-up message/ })).toBeUndefined()
  // The pair moved on between the two clicks: nothing is stopped.
  await ui.press({ key: 'interrupt-scout' })
  now = { status: 'busy', turn: { ...turn, task_id: 'task-8' } }
  await ui.press({ key: 'interrupt-scout' })
  // The re-check carries the snapshot's task cache so other pairs' task files stay unread.
  expect(requests.at(-1)).toEqual({ current: { pair: 'scout' }, cache: expect.anything() })
  expect((await ui.find({ type: 'Text', text: /^Not interrupted/ }))?.text).toContain('another turn')
  now = { status: 'idle', turn: null }
  await ui.press({ key: 'interrupt-scout' })
  await ui.press({ key: 'interrupt-scout' })
  expect((await ui.find({ type: 'Text', text: /^Not interrupted/ }))?.text).toBe('Not interrupted: scout is idle now.')
  expect(calls).toHaveLength(0)
  expect(session.appended()).toHaveLength(0)
  now = { status: 'busy', turn }
  await ui.press({ key: 'interrupt-scout' })
  await ui.press({ key: 'interrupt-scout' })
  expect(calls).toEqual([{ server: 'pair', tool: 'pair_stop', args: { name: 'scout' } }])
  expect((await ui.find({ type: 'Text', text: /^Stopped scout/ }))?.text).toBe('Stopped scout (task task-7).')
  expect(session.appended().map(item => (item.message.content[0] as any).text))
    .toEqual(['The user interrupted scout from the Pairs pane: Stopped scout (task task-7).'])
  await ui.unmount()
})

test('nulls and empties the reader may send render as placeholders, never a failed pane', async ($, on) => {
  const clock = base(on)
  const start = '2026-10-26T12:00:00Z'
  const rows = [
    { ...row('woken', 'manager-session'), turn: { task_id: null, kind: 'self_woken', started_at: null,
      woke_after: [{ kind: '', description: '', status: '', ended_at: null }],
      last_send: { task_id: 'a0', message: null, at: null } } },
    { ...row('sender', 'manager-session'), turn: { task_id: null, kind: 'send', started_at: null, message: null,
      steer_count: 1, last_steer: { at: null, preview: '' } },
      queued: [{ task_id: null, preview: '', at: null }], queued_count: 1 },
    { ...row('blank', 'manager-session'), turn: { task_id: 'b1', kind: 'task', started_at: start, message: '' },
      detail: { reply: '', reply_at: null, logs: [], note: null } },
    { ...row('turnless', 'manager-session'), turn: null, queued: null, queued_count: 0 },
    { ...row('woken-empty', 'manager-session'), turn: { task_id: 'c1', kind: 'self_woken', started_at: start,
      woke_after: null, last_send: null } },
  ]
  reader(on, request => request.transcript ? { transcript: { lines: [
    { role: 'user', at: null, text: null }, { role: 'assistant', at: null, text: 'ok', note: null },
  ], note: null, start: 0, end: 10, size: 10, older: null, newer: false } } : { rows })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  for (const surface of ['desktop', 'terminal'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    const texts = (await ui.findAll({ type: 'Text' })).map(item => item.text)
    expect(texts).toContain('WORKING · 5')
    expect(texts).toContain('last send: (message not readable)')
    expect(texts.filter(item => item === '↳ self-woken after background work')).toHaveLength(2)
    expect(texts).toContain('↳ send · message not readable')
    expect(texts).toContain('↳ task b1 · message not readable')
    expect(texts).toContain('steered ×1 · (message not readable)')
    expect(texts).toContain('queued: (message not readable)')
    expect(await ui.find({ key: 'interrupt-turnless' })).toBeUndefined()
    await ui.press({ key: 'detail-blank' })
    await clock.advance(1)
    expect((await ui.find({ type: 'Text', text: /^Latest reply/ }))?.text).toBe('Latest reply · a newer turn is running')
    await ui.press({ key: 'detail-blank' })
    await ui.press({ key: 'transcript-woken' })
    await clock.advance(1)
    const lines = (await ui.findAll({ type: 'Text' })).map(item => item.text)
    expect(lines).toContain('manager')
    expect(lines).toContain('pair')
    expect(lines).toContain('ok')
    await ui.press({ key: 'back' })
    await clock.advance(1)
    await ui.unmount()
  }
})

test('a steer after the first click re-arms the confirm with its warning; Codex and Claude say what the stop does', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  const turn = { task_id: 'task-7', kind: 'send', started_at: '2026-10-26T12:00:00Z', message: 'Long job', steer_count: 0 }
  let shown: any = turn
  let now: any = { status: 'busy', turn }
  const requests = reader(on, request => request.current ? { current: now }
    : { rows: [{ ...row('scout', 'manager-session'), turn: shown }, { ...row('claudia', 'manager-session'), backend: 'claude' }] })
  const snapshots = () => requests.filter(request => !request.current).length
  const calls: any[] = []
  on('mcp.call', (_, e) => { calls.push(e); return { value: text('Interrupted scout.') } })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'interrupt-claudia' })
  expect((await ui.find({ type: 'Text', text: /^Soft interrupt/ }))?.text)
    .toBe('Soft interrupt; it becomes a hard stop if not acknowledged in 3 s.')
  await ui.press({ key: 'interrupt-scout' })
  expect((await ui.find({ type: 'Text', text: /running exec/ }))?.text).toBe('Interrupt stops the running exec; the thread stays.')
  expect(await ui.find({ type: 'Text', text: /follow-up message/ })).toBeUndefined()
  // A pane or manager steer lands between the clicks.
  const steered = { ...turn, steer_count: 1, last_steer: { at: '2026-10-26T12:01:00Z', preview: 'and the docs' } }
  now = { status: 'busy', turn: steered }
  shown = steered
  await ui.press({ key: 'interrupt-scout' })
  expect(calls).toHaveLength(0)
  expect((await ui.find({ key: 'interrupt-scout' }))?.props.label).toBe('Confirm interrupt')
  expect((await ui.find({ type: 'Text', text: /follow-up message may not have been taken in/ }))?.text).toContain('hard-stops')
  expect((await ui.find({ type: 'Text', text: /^Not interrupted yet/ }))?.text)
    .toBe('Not interrupted yet: scout was steered since the click. Confirm again to stop it anyway.')
  // Left alone, the re-armed confirm lapses and says why nothing stopped.
  await clock.advance(3000)
  expect((await ui.find({ key: 'interrupt-scout' }))?.props.label).toBe('Interrupt')
  expect((await ui.find({ type: 'Text', text: /^Not interrupted/ }))?.text).toBe('Not interrupted: scout was steered since the click.')
  // The refreshed card now holds the steer: arming warns at once, and the stop goes through.
  await ui.press({ key: 'interrupt-scout' })
  expect((await ui.find({ type: 'Text', text: /follow-up message may not have been taken in/ }))?.text).toBeDefined()
  const before = snapshots()
  await ui.press({ key: 'interrupt-scout' })
  expect(calls.filter(call => call.tool === 'pair_stop')).toEqual([{ server: 'pair', tool: 'pair_stop', args: { name: 'scout' } }])
  await clock.advance(1)
  expect(snapshots()).toBeGreaterThan(before) // an interrupt re-reads the card at once
  expect(session.appended()).toHaveLength(1)
  await ui.unmount()
})

test('a session that ends while a send is in flight gets no note; its successor neither', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  on('session.end', (_, e) => ({ sessionId: e.sessionId }))
  reader(on, () => ({ rows: [row('scout', 'manager-session')] }))
  on('mcp.call', async () => {
    await clock.sleep(1000)
    return { value: text(queuedReply('99bb', COLD)) }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'message-scout' })
  await ui.input({ key: 'send-scout', text: 'Wrap up' })
  await $.session.end({ reason: 'clear', sessionId: 'manager-session' } as any)
  await clock.advance(1000)
  expect(session.appended()).toHaveLength(0)
  expect(await ui.find({ type: 'Text', text: /Queued as task/ })).toBeUndefined()
  await ui.unmount()
})

// Main.log's conversation as the 0.4.0 reader sends it: oldest first, turns counted in its window.
function day(now = new Date()) {
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`
}
const TODAY = day()
const EARLIER = TODAY.endsWith('-01-05') ? `${TODAY.slice(0, 4)}-01-06` : `${TODAY.slice(0, 4)}-01-05`
const EARLIER_LABEL = EARLIER.endsWith('-06') ? 'Jan 6' : 'Jan 5'
const LONG = `Reading the parser module first. ${'It handles nested quotes and escapes. '.repeat(10)}The end of the thought.`
const CONVERSATION = [
  { kind: 'turn', turn: 1, at: '09:00:00', date: EARLIER, text: null, start: 'send', task: '8288a030' },
  { kind: 'send', turn: 1, at: '09:00:00', date: EARLIER, text: 'Review the parser' },
  { kind: 'text', turn: 1, at: '09:01:00', date: EARLIER, text: 'Looking at it now' },
  { kind: 'reply', turn: 1, at: '09:05:00', date: EARLIER, text: 'Older answer', latest: false },
  { kind: 'event', turn: 1, at: '09:06:00', date: EARLIER, text: null, label: 'stopped' },
  { kind: 'turn', turn: 2, at: '10:00:00', date: EARLIER, text: null, start: 'self_woken', task: 'abcd1234', continues: null },
  { kind: 'text', turn: 2, at: '10:00:05', date: EARLIER, text: 'Quiet background check' },
  { kind: 'turn', turn: 3, at: '14:02:00', date: TODAY, text: null, start: 'self_woken', task: 'ef015678', continues: '8288a030' },
  { kind: 'text', turn: 3, at: '14:02:10', date: TODAY, text: LONG },
  { kind: 'steer', turn: 3, at: '14:03:00', date: TODAY, text: `${PANE_PREFIX}also the docs` },
  { kind: 'to_session', turn: 3, at: '14:04:00', date: TODAY, text: 'status: parser reviewed', to: 'session', tag: 'T-9' },
  { kind: 'event', turn: 3, at: '14:04:30', date: TODAY, text: 'agent: lost on restart', label: 'background lost' },
  { kind: 'reply', turn: 3, at: '14:05:00', date: TODAY, text: null, latest: true },
]
// Drawn turns newest first, each under its divider: 0 divider, 1 latest reply, 2 event, 3 to_session,
// 4 steer, 5 long text, 6 divider, 7 quiet text, 8 divider, 9 event, 10 older reply, 11 text, 12 send.
function talker(name: string, extra: Record<string, unknown> = {}) {
  return { ...row(name, 'manager-session'), status: 'idle', turn: null,
    detail: { reply: 'Finished reply', reply_at: null, logs: ['[14:01:00] [T-3] [tool_use] Read({"file_path": "parser.py"})'],
      note: null, conversation: CONVERSATION, ...extra } }
}

test('the conversation lists turns newest first under their dividers, older turns dimmed, on desktop and terminal', async ($, on) => {
  const clock = base(on)
  reader(on, () => ({ rows: [talker('scout')] }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  for (const surface of ['desktop', 'terminal'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect(await ui.find({ key: 'conv-toggle-scout' })).toBeUndefined()
    await ui.press({ key: 'detail-scout' })
    await clock.advance(1)
    expect((await ui.find({ key: 'conv-toggle-scout' }))?.props.label).toBe('▾ Conversation')
    // Thirteen entries: the oldest send waits behind Show more.
    expect(await ui.find({ type: 'Text', text: /^Review the parser$/ })).toBeUndefined()
    await ui.press({ key: 'conv-more-scout' })
    const texts = (await ui.findAll({ type: 'Text' })).map(item => item.text)
    // Each turn under its divider, newest turn first, its items newest first.
    const order = ['── self-woken · 14:02 · continues send 8288a030 ──', 'Latest reply', 'background lost · 14:04',
      'pair → session · 14:04', 'you (pane) · steer · 14:03', 'pair · 14:02',
      `── self-woken · ${EARLIER_LABEL} 10:00 ──`, `pair · ${EARLIER_LABEL} 10:00`,
      `── turn · ${EARLIER_LABEL} 09:00 · send 8288a030 ──`, `stopped · ${EARLIER_LABEL} 09:06`, `reply · ${EARLIER_LABEL} 09:05`,
      `pair · ${EARLIER_LABEL} 09:01`, `manager · ${EARLIER_LABEL} 09:00`]
    for (const label of order) expect(texts).toContain(label)
    expect(order.map(label => texts.indexOf(label))).toEqual(order.map(label => texts.indexOf(label)).slice().sort((a, b) => a - b))
    // The pane's prefix is the author, not the words.
    expect(texts).toContain('also the docs')
    expect(texts.some(item => item.includes(PANE_PREFIX))).toBe(false)
    // The newest turn reads plainly; older turns are dimmed.
    expect((await ui.find({ type: 'Text', text: /^also the docs$/ }))?.props.dimColor).toBe(false)
    expect((await ui.find({ type: 'Text', text: /^Older answer$/ }))?.props.dimColor).toBe(true)
    expect((await ui.find({ type: 'Text', text: /^Review the parser$/ }))?.props.dimColor).toBe(true)
    // Events take a warning or error colour, dimmed when their turn is over.
    const lost = await ui.find({ type: 'Text', text: /^background lost/ })
    expect(lost?.props.color).toBe('warning')
    expect(lost?.props.dimColor).toBe(false)
    expect((await ui.find({ type: 'Text', text: /^stopped · / }))?.props.dimColor).toBe(true)
    // The latest reply is open, as the old block drew it.
    if (surface === 'desktop') expect((await ui.find({ key: 'reply-scout' }))?.props.text).toBe('Finished reply')
    else expect((await ui.find({ type: 'Text', text: /^Finished reply$/ }))?.text).toBe('Finished reply')
    await ui.press({ key: 'conv-more-scout' })
    await ui.press({ key: 'detail-scout' })
    await ui.unmount()
  }
})

test('a self-woken divider without a continued send, an event in error colour, and the date only off today', async () => {
  const today = '2026-12-11'
  expect(dividerLine({ kind: 'turn', turn: 1, at: '14:02:03', date: today, text: null, start: 'send', task: '8288a030' }, today))
    .toBe('── turn · 14:02 · send 8288a030 ──')
  expect(dividerLine({ kind: 'turn', turn: 1, at: '14:02:03', date: '2026-12-09', text: null, start: 'self_woken', task: 'ab', continues: null }, today))
    .toBe('── self-woken · Dec 9 14:02 ──')
  expect(dividerLine({ kind: 'turn', turn: 1, at: null, date: null, text: null, start: 'self_woken', continues: '8288a030' }, today))
    .toBe('── self-woken · continues send 8288a030 ──')
  expect(itemWhen({ at: '23:59:00', date: '2025-12-31' }, today)).toBe('Dec 31 2025 23:59')
  expect(itemWhen({ at: '08:00:00', date: null }, today)).toBe('08:00')
})

test('the latest reply folds and unfolds; a long item opens on click; a message to a session opens its call', async ($, on) => {
  const clock = base(on)
  const requests = reader(on, request => request.tool ? { tool: { input: '{"to": "uds:x", "message": "status"}', language: 'json' } }
    : { rows: [talker('scout', { reply: Array.from({ length: 20 }, (_, i) => `reply line ${i}`).join('\n') })] })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'detail-scout' })
  await clock.advance(1)
  expect((await ui.find({ key: 'reply-scout' }))?.props.text).not.toContain('reply line 19')
  expect(await ui.find({ key: 'reply-more-scout' })).toBeDefined()
  await ui.press({ key: 'conv-item-scout-1' })
  expect(await ui.find({ key: 'reply-scout' })).toBeUndefined()
  expect(await ui.find({ key: 'reply-more-scout' })).toBeUndefined()
  expect((await ui.find({ type: 'Text', text: /^reply line 0/ }))?.text).toBe('reply line 0\nreply line 1\nreply line 2 …')
  expect((await ui.find({ type: 'Text', text: /^Latest reply$/ }))?.text).toBe('Latest reply')
  await ui.press({ key: 'conv-body-scout-1' })
  expect((await ui.find({ key: 'reply-scout' }))?.props.text).toContain('reply line 11')
  // A long item shows its first few lines until clicked.
  const short = (await ui.find({ type: 'Text', text: /^Reading the parser/ }))?.text
  expect(short?.endsWith('…')).toBe(true)
  expect(short!.length).toBeLessThan(LONG.length)
  await ui.press({ key: 'conv-item-scout-5' })
  expect((await ui.find({ type: 'Text', text: /^Reading the parser/ }))?.text).toBe(LONG)
  await ui.press({ key: 'conv-item-scout-5' })
  expect((await ui.find({ type: 'Text', text: /^Reading the parser/ }))?.text).toBe(short)
  // A short item has nothing to open: no button.
  expect(await ui.find({ key: 'conv-item-scout-4' })).toBeUndefined()
  await ui.press({ key: 'conv-item-scout-3' })
  expect(requests.at(-1)?.tool).toEqual({ pair: 'scout', tag: 'T-9' })
  expect((await ui.find({ type: 'Code' }))?.props.source).toBe('{"to": "uds:x", "message": "status"}')
  await ui.press({ key: 'conv-item-scout-3' })
  expect(await ui.find({ type: 'Code' })).toBeUndefined()
  await ui.press({ key: 'conv-item-scout-1' })
  expect(await ui.find({ key: 'reply-scout' })).toBeUndefined()
  await ui.unmount()
})

test('Messages hides the narration and events, drops a divider left empty, and is kept per pair', async ($, on) => {
  const clock = base(on)
  reader(on, () => ({ rows: [talker('scout'), talker('helper')] }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  for (const surface of ['desktop', 'terminal'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    await ui.press({ key: 'detail-scout' })
    await ui.press({ key: 'detail-helper' })
    await clock.advance(1)
    if (surface === 'desktop') {
      expect((await ui.find({ key: 'conv-all-scout' }))?.props.dimColor).toBe(false)
      expect((await ui.find({ key: 'conv-messages-scout' }))?.props.dimColor).toBe(true)
      await ui.press({ key: 'conv-messages-scout' })
    }
    // The switch outlives a remount and the card's closing; the terminal sees the desktop's choice.
    await ui.press({ key: 'detail-scout' })
    await ui.press({ key: 'detail-scout' })
    expect((await ui.find({ key: 'conv-all-scout' }))?.props.dimColor).toBe(true)
    expect((await ui.find({ key: 'conv-messages-scout' }))?.props.dimColor).toBe(false)
    const scout = await ui.find({ key: 'row-scout' })
    const helper = await ui.find({ key: 'row-helper' })
    const shown = JSON.stringify(scout)
    for (const gone of ['Looking at it now', 'Reading the parser', 'stopped · ', 'background lost', 'Quiet background check', '── self-woken · Jan'])
      expect(shown).not.toContain(gone)
    for (const kept of ['Latest reply', 'Older answer', 'also the docs', 'status: parser reviewed', 'Review the parser',
      '── self-woken · 14:02 · continues send 8288a030 ──', '── turn · '])
      expect(shown).toContain(kept)
    // The other pair keeps All.
    expect(JSON.stringify(helper)).toContain('Looking at it now')
    expect((await ui.find({ key: 'conv-all-helper' }))?.props.dimColor).toBe(false)
    if (surface === 'terminal') {
      await ui.press({ key: 'conv-all-scout' })
      expect(JSON.stringify(await ui.find({ key: 'row-scout' }))).toContain('Looking at it now')
    }
    await ui.press({ key: 'detail-scout' })
    await ui.press({ key: 'detail-helper' })
    await ui.unmount()
  }
})

test('Tool activity starts folded with its count; Sub-agents opens while one runs, and picking one opens its calls', async ($, on) => {
  const clock = base(on)
  let running = false
  const requests = reader(on, request => {
    const focused = request.focus?.scout === 8
    return { rows: [talker('scout', {
      logs: focused ? ['[20:41:27] [toolu_01X] [tool_use] Bash({"command": "ls"})']
        : ['[20:20:00] [T-1] [tool_use] Read({"file_path": "a.py"})', '[20:20:01] [T-1] [tool_result] exit 0 ok',
          '[20:20:02] [T-2] [tool_result ERR] exit 1 boom'],
      subagents: [{ id: 8, type: 'docs-writer', description: 'Condense the plan', status: running ? 'running' : 'done', at: '20:22' }],
      ...(focused ? { focus: { id: 8, type: 'docs-writer', description: 'Condense the plan', status: 'running' } } : {}) })] }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  for (const surface of ['desktop', 'terminal'] as const) {
    running = false
    const ui = await $.ui.mount({ ...PANE, surface })
    await ui.press({ key: 'detail-scout' })
    await clock.advance(1)
    // The quiet success is not counted: it repeats its call.
    expect((await ui.find({ key: 'tools-toggle-scout' }))?.props.label).toBe('▸ Tool activity (2)')
    expect(await ui.find({ type: 'Text', text: /file_path/ })).toBeUndefined()
    expect((await ui.find({ key: 'subs-toggle-scout' }))?.props.label).toBe('▸ Sub-agents (1)')
    expect(await ui.find({ type: 'Text', text: /#8 docs-writer/ })).toBeUndefined()
    await ui.press({ key: 'tools-toggle-scout' })
    expect((await ui.find({ key: 'tools-toggle-scout' }))?.props.label).toBe('▾ Tool activity (2)')
    expect((await ui.find({ type: 'Text', text: /file_path/ }))?.text).toContain('a.py')
    await ui.press({ key: 'tools-toggle-scout' })
    running = true
    await clock.advance(5000)
    expect((await ui.find({ key: 'subs-toggle-scout' }))?.props.label).toBe('▾ Sub-agents (1)')
    await ui.press({ key: 'sub-scout-8' })
    await clock.advance(1)
    expect(requests.at(-1)?.focus).toEqual({ scout: 8 })
    expect((await ui.find({ type: 'Text', text: /Activity · #8/ }))?.text).toBe('▾ Activity · #8 docs-writer · live')
    expect((await ui.find({ type: 'Text', text: /"command": "ls"/ }))?.text).toBeDefined()
    expect(await ui.find({ key: 'unfocus-scout' })).toBeDefined()
    await ui.press({ key: 'sub-scout-8' })
    await clock.advance(1)
    expect(requests.at(-1)?.focus).toEqual({})
    // Back on the pair's own calls, the section stays open.
    expect((await ui.find({ key: 'tools-toggle-scout' }))?.props.label).toBe('▾ Tool activity (2)')
    await ui.press({ key: 'tools-toggle-scout' })
    if (surface === 'terminal') {
      // The person's choice beats the running default.
      await ui.press({ key: 'subs-toggle-scout' })
      expect(await ui.find({ type: 'Text', text: /#8 docs-writer/ })).toBeUndefined()
      expect((await ui.find({ key: 'subs-toggle-scout' }))?.props.label).toBe('▸ Sub-agents (1)')
    }
    await ui.press({ key: 'detail-scout' })
    await ui.unmount()
  }
})

test('without conversation items (an older reader, an unreadable log) the latest reply stands alone', async ($, on) => {
  const clock = base(on)
  reader(on, () => ({ rows: [talker('scout', { conversation: undefined, note: 'Reply over the read limit' }),
    talker('helper', { conversation: [] })] }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  for (const surface of ['desktop', 'terminal'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    for (const name of ['scout', 'helper']) {
      await ui.press({ key: `detail-${name}` })
      await clock.advance(1)
      const card = JSON.stringify(await ui.find({ key: `row-${name}` }))
      expect(card).toContain('Latest reply')
      expect(card).toContain('Finished reply')
      expect(card).not.toContain('──')
      expect(card).not.toContain('No messages yet')
      expect(await ui.find({ key: `conv-more-${name}` })).toBeUndefined()
      await ui.press({ key: `detail-${name}` })
    }
    await ui.press({ key: 'detail-scout' })
    expect((await ui.find({ type: 'Text', text: /^Reply over the read limit$/ }))?.props.dimColor).toBe(true)
    await ui.press({ key: 'detail-scout' })
    await ui.unmount()
  }
})

test('a long conversation shows its newest twelve entries until asked for more', async ($, on) => {
  const clock = base(on)
  const many = Array.from({ length: 20 }, (_, i) => ({ kind: 'text', turn: 1, at: `12:${String(i).padStart(2, '0')}:00`, date: null, text: `note ${i}` }))
  reader(on, () => ({ rows: [talker('scout', { conversation: [{ kind: 'turn', turn: 1, at: '12:00:00', date: null, text: null, start: 'send', task: 'aa' }, ...many,
    { kind: 'reply', turn: 1, at: null, date: null, text: null, latest: true }] })] }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'detail-scout' })
  await clock.advance(1)
  // The divider heads its turn; the cut counts it.
  const texts = (await ui.findAll({ type: 'Text' })).map(item => item.text)
  expect(texts.indexOf('── turn · 12:00 · send aa ──')).toBeLessThan(texts.indexOf('Latest reply'))
  expect(texts.indexOf('Latest reply')).toBeLessThan(texts.indexOf('note 19'))
  expect((await ui.findAll({ type: 'Text', text: /^note \d+$/ })).map(item => item.text)[0]).toBe('note 19')
  expect(await ui.findAll({ type: 'Text', text: /^note \d+$/ })).toHaveLength(10)
  expect((await ui.find({ key: 'conv-more-scout' }))?.props.label).toBe('Show 10 more')
  await ui.press({ key: 'conv-more-scout' })
  expect(await ui.findAll({ type: 'Text', text: /^note \d+$/ })).toHaveLength(20)
  expect((await ui.find({ type: 'Text', text: /^── turn/ }))?.text).toBe('── turn · 12:00 · send aa ──')
  await ui.press({ key: 'conv-toggle-scout' })
  expect(await ui.find({ type: 'Text', text: /^note \d+$/ })).toBeUndefined()
  expect(await ui.find({ key: 'conv-messages-scout' })).toBeUndefined()
  await ui.unmount()
})

// 0.4.0: a queued send's Edit and Cancel (claude-squared 0.26's pair_queue).
const QTASK = '1a2b3c4d-0000-4000-8000-000000000001'
const MTASK = '5e6f7a8b-0000-4000-8000-000000000002'
const PAIR_TOOLS = [{ name: 'mcp__pair__pair_send_async', description: '', mcp: true },
  { name: 'mcp__pair__pair_queue', description: '', mcp: true }]
// pair_queue's replies as server.py words them (claude-squared 0.26, tests/test_pair_queue.py).
function edited(task: string, pair = 'scout') {
  return `Edited queued send ${task} for '${pair}' (edit 1): it delivers the new text when it takes the pair's lock; `
    + 'the task record keeps the original.'
}
function cancelled(task: string, pair = 'scout') {
  return `Cancelled queued send ${task} for '${pair}': it will not be delivered; its task reads stopped (cancelled while queued).`
}
// A PairError as FastMCP returns it: an error result.
function refusal(message: string) {
  return { content: [{ type: 'text', text: `Error calling tool 'pair_queue': ${message}` }], isError: true }
}
function waiting(name = 'scout') {
  return { ...row(name, 'manager-session'), status: 'queued', turn: null, queued_count: 2, queued: [
    { task_id: QTASK, preview: `${PANE_PREFIX}Check the parser / and then…`, at: null },
    { task_id: MTASK, preview: 'Manager work', at: null }] }
}
const notes = (session: any) => session.appended().map((item: any) => (item.message.content[0] as any).text)

test('Edit opens the send box on the full text without the pane prefix; Save replaces it through pair_queue, always as from the user', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  on('tool.list', () => ({ value: PAIR_TOOLS }))
  const full = 'Check the parser\nand then the lexer, in full this time'
  const requests = reader(on, request => request.queued
    ? { queued: { message: request.queued.task_id === QTASK ? `${PANE_PREFIX}${full}` : 'Manager work in full', note: null } }
    : { rows: [waiting()] })
  const snapshots = () => requests.filter(request => !request.queued).length
  const calls: any[] = []
  on('mcp.call', async (_, e) => {
    calls.push(e)
    await clock.sleep(1000)
    return { value: text(edited(String(e.args.task_id))) }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect((await ui.find({ type: 'Text', text: /^queued \(2\)/ }))?.text).toBe('queued (2): you (pane): Check the parser / and then…')
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  expect(requests.filter(request => request.queued)).toEqual([{ queued: { pair: 'scout', task_id: QTASK } }])
  // The whole text, not the cut preview, and without the prefix.
  expect((await ui.find({ key: `edit-scout-${QTASK}` }))?.props.value).toBe(full)
  expect((await ui.find({ type: 'Text', text: /^Editing queued send/ }))?.text).toBe('Editing queued send 1a2b3c4d')
  expect((await ui.find({ key: 'message-scout' }))?.props.label).toBe('Cancel editing')
  expect(await ui.find({ key: 'send-scout' })).toBeUndefined()
  const before = snapshots()
  await ui.input({ key: `edit-scout-${QTASK}`, text: '  Check the lexer only  ' })
  expect((await ui.find({ type: 'Text', text: /^Updating queued send/ }))?.text).toBe('Updating queued send 1a2b3c4d…')
  await ui.input({ key: `edit-scout-${QTASK}`, text: 'Check the lexer only' }) // in flight: ignored
  await clock.advance(1000)
  await clock.advance(1)
  expect(calls).toEqual([{ server: 'pair', tool: 'pair_queue',
    args: { name: 'scout', task_id: QTASK, message: `${PANE_PREFIX}Check the lexer only` } }])
  expect((await ui.find({ type: 'Text', text: /^Queued send 1a2b3c4d/ }))?.text).toBe('Queued send 1a2b3c4d edited')
  expect(await ui.find({ key: `edit-scout-${QTASK}` })).toBeUndefined()
  expect((await ui.find({ key: 'message-scout' }))?.props.label).toBe('Message')
  expect(notes(session)).toEqual([`The user edited queued send ${QTASK} to scout in the Pairs pane: «Check the lexer only». `
    + `It keeps its task id; pair_poll('${QTASK}') as before.`])
  expect(snapshots()).toBeGreaterThan(before)
  // The manager's send had no prefix; the edited words are the user's and get one.
  await ui.press({ key: `queue-edit-scout-${MTASK}` })
  expect((await ui.find({ key: `edit-scout-${MTASK}` }))?.props.value).toBe('Manager work in full')
  // Cancel editing leaves the send alone, and the box is a plain send box again.
  await ui.press({ key: 'message-scout' })
  expect(await ui.find({ key: `edit-scout-${MTASK}` })).toBeUndefined()
  await ui.press({ key: 'message-scout' })
  expect(await ui.find({ key: 'send-scout' })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /^Editing queued send/ })).toBeUndefined()
  await ui.press({ key: 'message-scout' })
  await ui.press({ key: `queue-edit-scout-${MTASK}` })
  await ui.input({ key: `edit-scout-${MTASK}`, text: 'Manager work, shorter' })
  await clock.advance(1000)
  expect(calls.at(-1)?.args).toEqual({ name: 'scout', task_id: MTASK, message: `${PANE_PREFIX}Manager work, shorter` })
  expect(calls).toHaveLength(2)
  await ui.unmount()
})

test('Edit of a send whose full text cannot be read says why and prefills nothing', async ($, on) => {
  const clock = base(on)
  on('tool.list', () => ({ value: PAIR_TOOLS }))
  let answer: any = { queued: { message: null, note: 'its text is over the 64 KiB the pane reads' } }
  reader(on, request => request.queued ? answer : { rows: [waiting()] })
  const calls: any[] = []
  on('mcp.call', (_, e) => { calls.push(e); return { value: text('edited') } })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  expect((await ui.find({ type: 'Text', text: /^Can't edit/ }))?.text)
    .toBe("Can't edit queued send 1a2b3c4d: its text is over the 64 KiB the pane reads.")
  expect(await ui.find({ key: `edit-scout-${QTASK}` })).toBeUndefined()
  expect(await ui.find({ key: 'send-scout' })).toBeUndefined()
  answer = { queued: { message: null, note: 'it was already delivered' } }
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  expect((await ui.find({ type: 'Text', text: /^Can't edit/ }))?.text).toBe("Can't edit queued send 1a2b3c4d: it was already delivered.")
  answer = { rows: [] } // an older reader that knows no such request
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  expect((await ui.find({ type: 'Text', text: /^Can't edit/ }))?.text).toBe("Can't edit queued send 1a2b3c4d: its text could not be read.")
  expect(await ui.find({ key: `edit-scout-${QTASK}` })).toBeUndefined()
  expect(calls).toHaveLength(0)
  await ui.unmount()
})

test('Cancel arms a confirm that lapses in 3 s; a confirmed cancel drops the send, once, and tells the manager', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  on('tool.list', () => ({ value: PAIR_TOOLS }))
  reader(on, () => ({ rows: [waiting()] }))
  const calls: any[] = []
  on('mcp.call', async (_, e) => {
    calls.push(e)
    await clock.sleep(1000)
    return { value: text(cancelled(QTASK)) }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  const cancel = `queue-cancel-scout-${QTASK}`
  await ui.press({ key: cancel })
  expect((await ui.find({ key: cancel }))?.props.label).toBe('Confirm cancel')
  expect((await ui.find({ type: 'Text', text: /^Confirm within 3 s/ }))?.text)
    .toBe('Confirm within 3 s to drop queued send 1a2b3c4d; the task ends stopped.')
  await clock.advance(3000)
  expect((await ui.find({ key: cancel }))?.props.label).toBe('Cancel')
  expect(await ui.find({ type: 'Text', text: /^Confirm within/ })).toBeUndefined()
  expect(calls).toHaveLength(0)
  // Arming another send disarms the first.
  await ui.press({ key: cancel })
  await ui.press({ key: `queue-cancel-scout-${MTASK}` })
  expect((await ui.find({ key: cancel }))?.props.label).toBe('Cancel')
  expect((await ui.find({ key: `queue-cancel-scout-${MTASK}` }))?.props.label).toBe('Confirm cancel')
  await ui.press({ key: cancel })
  await ui.press({ key: cancel })
  await ui.press({ key: cancel }) // in flight: ignored, and not a new arm
  await ui.press({ key: `queue-edit-scout-${QTASK}` }) // nor an edit of the same send
  expect(calls).toEqual([{ server: 'pair', tool: 'pair_queue', args: { name: 'scout', task_id: QTASK, cancel: true } }])
  await clock.advance(1000)
  expect(calls).toHaveLength(1)
  expect((await ui.find({ type: 'Text', text: /^Queued send 1a2b3c4d/ }))?.text).toBe('Queued send 1a2b3c4d cancelled')
  expect((await ui.find({ key: cancel }))?.props.label).toBe('Cancel')
  expect(notes(session)).toEqual([`The user cancelled queued send ${QTASK} to scout in the Pairs pane (the task ends stopped).`])
  await ui.unmount()
})

test('a send already delivered is not changed: an outcome line and no note', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  on('tool.list', () => ({ value: PAIR_TOOLS }))
  reader(on, request => request.queued ? { queued: { message: 'Check the parser', note: null } } : { rows: [waiting()] })
  on('mcp.call', () => ({ value: refusal(`Task ${QTASK} was already delivered at 14:02:11; use pair_send_async('scout', ...) `
    + '— it joins the running turn by default.') }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: `queue-cancel-scout-${QTASK}` })
  await ui.press({ key: `queue-cancel-scout-${QTASK}` })
  expect((await ui.find({ type: 'Text', text: /^Not changed/ }))?.text).toBe('Not changed: 1a2b3c4d was already delivered')
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  await ui.input({ key: `edit-scout-${QTASK}`, text: 'Check the lexer' })
  expect((await ui.find({ type: 'Text', text: /^Not changed/ }))?.text).toBe('Not changed: 1a2b3c4d was already delivered')
  expect(await ui.find({ key: `edit-scout-${QTASK}` })).toBeUndefined()
  expect(session.appended()).toHaveLength(0)
  await ui.unmount()
})

test('an older server: a tool list without pair_queue hides the buttons; else the first Edit or Cancel click asks the server', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  on('session.end', (_, e) => ({ sessionId: e.sessionId }))
  let tools: any[] = [{ name: 'mcp__pair__pair_send_async', description: '', mcp: true }]
  on('tool.list', () => ({ value: tools }))
  const requests = reader(on, request => request.queued ? { queued: { message: 'Check the parser', note: null } } : { rows: [waiting()] })
  let answer: any = new Error("Unknown tool: 'pair_queue'")
  const calls: any[] = []
  on('mcp.call', (_, e) => { calls.push(e); return answer instanceof Error ? { deny: answer.message } : { value: answer } })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  let ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  // The list names the pair server's tools but not pair_queue.
  expect((await ui.find({ type: 'Text', text: /^queued \(2\)/ }))?.text).toBe('queued (2): you (pane): Check the parser / and then…')
  expect(await ui.find({ key: `queue-edit-scout-${QTASK}` })).toBeUndefined()
  expect(await ui.find({ key: `queue-cancel-scout-${QTASK}` })).toBeUndefined()
  // The tool appears (an upgraded server): the buttons come back at the next listing.
  tools = PAIR_TOOLS
  await clock.advance(30000)
  expect(await ui.find({ key: `queue-edit-scout-${QTASK}` })).toBeDefined()
  await ui.unmount()
  // A new session whose tool list names no pair tool (a renamed server) can't
  // tell: the buttons show, and the first click asks the server, which lists only.
  await $.session.end({ reason: 'clear', sessionId: 'manager-session' } as any)
  tools = []
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  expect(calls).toEqual([{ server: 'pair', tool: 'pair_queue', args: { name: 'scout' } }])
  expect(requests.filter(request => request.queued)).toEqual([])
  expect(await ui.find({ key: `edit-scout-${QTASK}` })).toBeUndefined()
  expect((await ui.find({ type: 'Text', text: /needs claude-squared/ }))?.text).toBe('Editing queued sends needs claude-squared 0.26')
  expect(await ui.find({ key: `queue-edit-scout-${QTASK}` })).toBeUndefined()
  expect(await ui.find({ key: `queue-cancel-scout-${MTASK}` })).toBeUndefined()
  await clock.advance(5000)
  expect(await ui.find({ key: `queue-edit-scout-${MTASK}` })).toBeUndefined()
  // Ten minutes on, the pane asks again: this time the server has it.
  await clock.advance(10 * 60 * 1000)
  expect(await ui.find({ key: `queue-cancel-scout-${QTASK}` })).toBeDefined()
  answer = text(`Queued sends for 'scout' (1, not yet delivered; each is delivered when it takes the pair's lock, roughly in `
    + `this order):\n- ${QTASK} | age 5s | owner this process | editable | edits 0 | Check the parser\n`
    + `Edit: pair_queue('scout', task_id, message='...'). Cancel: pair_queue('scout', task_id, cancel=True).`)
  await ui.press({ key: `queue-cancel-scout-${QTASK}` })
  expect(calls.at(-1)).toEqual({ server: 'pair', tool: 'pair_queue', args: { name: 'scout' } })
  expect((await ui.find({ key: `queue-cancel-scout-${QTASK}` }))?.props.label).toBe('Confirm cancel')
  answer = text(cancelled(QTASK))
  await ui.press({ key: `queue-cancel-scout-${QTASK}` })
  expect(calls.at(-1)?.args).toEqual({ name: 'scout', task_id: QTASK, cancel: true })
  // Settled: a later click asks no more.
  const count = calls.length
  await ui.press({ key: `queue-cancel-scout-${MTASK}` })
  expect(calls).toHaveLength(count)
  expect(session.appended()).toHaveLength(1)
  await ui.unmount()
  // The same refusal as an error result reads the same.
  expect(queueOutcome("Unknown tool: 'pair_queue'", false, 'edit', QTASK).kind).toBe('unsupported')
})

test('Edit and Cancel on a pair another session manages warn, and the note says it was likely that session\'s send', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  on('tool.list', () => ({ value: PAIR_TOOLS }))
  reader(on, request => request.queued ? { queued: { message: 'Their work', note: null } } : { rows: [
    { ...waiting('reviewer'), watches: row('reviewer', 'another-session').watches }, waiting('scout')] })
  on('mcp.call', (_, e) => ({ value: text(e.args.cancel ? cancelled(String(e.args.task_id), 'reviewer') : edited(String(e.args.task_id), 'reviewer')) }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'all' })
  await clock.advance(1)
  // This session's own pair: no warning.
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  expect(await ui.find({ type: 'Text', text: /likely its own/ })).toBeUndefined()
  await ui.press({ key: 'message-scout' })
  await ui.press({ key: `queue-edit-reviewer-${QTASK}` })
  expect((await ui.find({ type: 'Text', text: /likely its own/ }))?.text).toBe(FOREIGN_QUEUED)
  expect(FOREIGN_QUEUED).toBe("Another session manages this pair, so this send is likely its own: editing or cancelling it "
    + "changes that session's work, and its manager gets no note.")
  await ui.input({ key: `edit-reviewer-${QTASK}`, text: 'My words now' })
  await ui.press({ key: `queue-cancel-reviewer-${MTASK}` })
  expect((await ui.find({ type: 'Text', text: /likely its own/ }))?.text).toBe(FOREIGN_QUEUED)
  await ui.press({ key: `queue-cancel-reviewer-${MTASK}` })
  expect(notes(session)).toEqual([
    `The user edited queued send ${QTASK} to reviewer in the Pairs pane: «My words now». `
    + "The pair is managed by another session, so this was likely that session's send, not yours. It keeps its task id.",
    `The user cancelled queued send ${MTASK} to reviewer in the Pairs pane (the task ends stopped). `
    + "The pair is managed by another session, so this was likely that session's send, not yours."])
  await ui.unmount()
})

// A reader whose queued-text reads take half a second.
function slowReader(on: On, clock: any, rows: () => unknown[]) {
  const requests: any[] = []
  on('process.run', async (_, e) => {
    const request = JSON.parse(e.init?.stdin || '{}')
    requests.push(request)
    if (request.queued) await clock.sleep(500)
    const data = request.queued ? { queued: { message: 'The full queued text', note: null } } : { rows: rows() }
    return { value: { exitCode: 0, stdout: JSON.stringify(data), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  return requests
}

test('Edit waits for a send in flight; a send failing under an edit box keeps its text, and one that goes closes it', async ($, on) => {
  const clock = base(on)
  on('tool.list', () => ({ value: PAIR_TOOLS }))
  const busy = () => [{ ...row('scout', 'manager-session'), queued: [{ task_id: QTASK, preview: 'The full…', at: null }], queued_count: 1 }]
  const requests = slowReader(on, clock, busy)
  let fail = true
  const calls: any[] = []
  on('mcp.call', async (_, e) => {
    calls.push(e)
    await clock.sleep(1000)
    return { value: fail ? { content: [{ type: 'text', text: 'Unknown pair: scout' }], isError: true } : text(steeredReply('6f1e2d3c')) }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  // A send in flight: Edit waits.
  await ui.press({ key: 'message-scout' })
  await ui.input({ key: 'send-scout', text: 'Steer this' })
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  expect((await ui.find({ type: 'Text', text: /still being sent/ }))?.text).toBe('A message to scout is still being sent; edit once it is done.')
  expect(requests.filter(request => request.queued)).toHaveLength(0)
  await clock.advance(1000)
  // An edit read that started first opens under a send that then fails: the edit keeps its text.
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  await ui.input({ key: 'send-scout', text: 'Steer this' })
  await clock.advance(500)
  expect((await ui.find({ key: `edit-scout-${QTASK}` }))?.props.value).toBe('The full queued text')
  await clock.advance(500)
  expect((await ui.find({ type: 'Text', text: /^Unknown pair/ }))?.props.color).toBe('error')
  expect((await ui.find({ key: `edit-scout-${QTASK}` }))?.props.value).toBe('The full queued text')
  await ui.press({ key: 'message-scout' })
  // The same race with a send that goes: the edit closes with the box.
  fail = false
  await ui.press({ key: 'message-scout' })
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  await ui.input({ key: 'send-scout', text: 'Steer this' })
  await clock.advance(500)
  expect(await ui.find({ key: `edit-scout-${QTASK}` })).toBeDefined()
  await clock.advance(500)
  expect((await ui.find({ type: 'Text', text: /^Steered/ }))?.text).toBe('Steered into the running turn · task 6f1e2d3c')
  expect(await ui.find({ key: `edit-scout-${QTASK}` })).toBeUndefined()
  expect((await ui.find({ key: `queue-edit-scout-${QTASK}` }))?.props.label).toBe('Edit')
  expect((await ui.find({ key: 'message-scout' }))?.props.label).toBe('Message')
  expect(calls.filter(call => call.tool === 'pair_queue')).toHaveLength(0)
  await ui.unmount()
})

test('Cancel message while an Edit is still reading keeps the edit box from opening', async ($, on) => {
  const clock = base(on)
  on('tool.list', () => ({ value: PAIR_TOOLS }))
  slowReader(on, clock, () => [waiting()])
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'message-scout' })
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  expect((await ui.find({ type: 'Text', text: /^Reading queued send/ }))?.text).toBe('Reading queued send 1a2b3c4d…')
  await ui.press({ key: 'message-scout' })
  await clock.advance(500)
  expect(await ui.find({ key: `edit-scout-${QTASK}` })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: /^Reading queued send/ })).toBeUndefined()
  expect((await ui.find({ key: 'message-scout' }))?.props.label).toBe('Message')
  // Edit then works as before.
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  await clock.advance(500)
  expect((await ui.find({ key: `edit-scout-${QTASK}` }))?.props.value).toBe('The full queued text')
  await ui.unmount()
})

test('a cancel finishing after the session ended writes no outcome and no note', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  on('session.end', (_, e) => ({ sessionId: e.sessionId }))
  on('tool.list', () => ({ value: PAIR_TOOLS }))
  reader(on, () => ({ rows: [waiting()] }))
  on('mcp.call', async () => {
    await clock.sleep(1000)
    return { value: text(cancelled(QTASK)) }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: `queue-cancel-scout-${QTASK}` })
  await ui.press({ key: `queue-cancel-scout-${QTASK}` })
  await $.session.end({ reason: 'clear', sessionId: 'manager-session' } as any)
  await clock.advance(1000)
  expect(session.appended()).toHaveLength(0)
  expect(await ui.find({ type: 'Text', text: /cancelled/ })).toBeUndefined()
  await ui.unmount()
})

test('pair_queue replies classify as edited, cancelled, already delivered, unsupported or the error line', async () => {
  expect(queueOutcome(edited(QTASK), true, 'edit', QTASK)).toEqual({ kind: 'edited', line: 'Queued send 1a2b3c4d edited' })
  expect(queueOutcome(cancelled(QTASK), true, 'cancel', QTASK)).toEqual({ kind: 'cancelled', line: 'Queued send 1a2b3c4d cancelled' })
  // Success is the call's ok: a reworded or empty reply is done, with the pane's own line.
  expect(queueOutcome('Done: the send now reads the new text.', true, 'edit', QTASK)).toEqual({ kind: 'edited', line: 'Queued send 1a2b3c4d edited' })
  expect(queueOutcome('', true, 'cancel', QTASK)).toEqual({ kind: 'cancelled', line: 'Queued send 1a2b3c4d cancelled' })
  const delivered = `Task ${QTASK} was already delivered at 14:02:11; use pair_send_async('scout', ...) — it joins the running turn by default.`
  for (const action of ['edit', 'cancel'] as const) {
    expect(queueOutcome(refusal(delivered).content[0]!.text, false, action, QTASK))
      .toEqual({ kind: 'delivered', line: 'Not changed: 1a2b3c4d was already delivered' })
    expect(queueOutcome(delivered, false, action, QTASK).kind).toBe('delivered') // a rejected call's message
  }
  const refusals: [string, string][] = [
    [`Task ${QTASK} was already cancelled at 14:03:00.`, 'Not changed: 1a2b3c4d was already cancelled'],
    [`Task ${QTASK} already finished (stopped); there is nothing queued to change.`, 'Not changed: 1a2b3c4d already finished (stopped)'],
    [`Task ${QTASK} is not an editable send: compaction, self-woken, or queued by a server from before pair_queue — restart that server.`,
      "Not changed: 1a2b3c4d can't be edited (a compaction, a self-woken turn, or queued by an older server)"],
    [`Task ${QTASK}'s MCP server (pid 4242) has exited; the send was never delivered and will read NOT DELIVERED. Send it again instead.`,
      "Not changed: 1a2b3c4d's server (pid 4242) has exited; it will not be delivered, so send it again"],
    [`No queued send ${QTASK}; a steer has no task of its own — it joined the running turn.`, 'Not changed: no queued send 1a2b3c4d'],
    [`Task ${QTASK} belongs to pair 'builder', not 'scout'.`, 'Not changed: 1a2b3c4d belongs to pair builder'],
    ["Pair 'scout' is busy: a stop or a delivery holds its queue lock. Try again.", 'Not changed: a stop or a delivery holds the queue; try 1a2b3c4d again'],
    ['The new message must not be empty; to drop the send use cancel=True.', 'The new message must not be empty; to drop the send use cancel=True.'],
  ]
  for (const [message, line] of refusals) {
    expect(queueOutcome(refusal(message).content[0]!.text, false, 'edit', QTASK)).toEqual({ kind: 'error', line })
  }
  for (const reply of ["Unknown tool: 'pair_queue'", "Error calling tool 'pair_queue': Unknown tool: 'pair_queue'",
    'MCP error -32602: Tool pair_queue not found', 'No such tool: pair_queue']) {
    expect(queueOutcome(reply, false, 'cancel', QTASK)).toEqual({ kind: 'unsupported', line: 'Editing queued sends needs claude-squared 0.26' })
  }
  expect(queueOutcome('Unknown pair: scout\nPairs: builder, reviewer', false, 'edit', QTASK))
    .toEqual({ kind: 'error', line: 'Unknown pair: scout' })
  expect(queueOutcome('', false, 'cancel', QTASK)).toEqual({ kind: 'error', line: 'The call failed.' })
  expect(queueNote('scout', QTASK, 'edit', 'x'.repeat(600))).toContain(`«${'x'.repeat(499)}…»`)
})

// Queue after this turn: pair_send_async with steer=False, beside Send (steer=True).
test('Queue after this turn shows only while the pair is busy, and not while editing a queued send', async ($, on) => {
  const clock = base(on)
  on('tool.list', () => ({ value: PAIR_TOOLS }))
  reader(on, request => request.queued ? { queued: { message: 'Check the parser', note: null } } : { rows: [
    { ...row('scout', 'manager-session'), queued: [{ task_id: QTASK, preview: 'Check the parser', at: null }], queued_count: 1 },
    { ...row('resting', 'manager-session'), status: 'idle', turn: null }, waiting('waiter')] })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'message-scout' })
  const button = await ui.find({ key: 'queue-after-scout' })
  expect(button?.props.label).toBe('Queue after this turn')
  expect(button?.props.dimColor).toBe(true)
  await ui.press({ key: 'message-resting' })
  expect(await ui.find({ key: 'send-resting' })).toBeDefined()
  expect(await ui.find({ key: 'queue-after-resting' })).toBeUndefined()
  await ui.press({ key: 'message-waiter' })
  expect(await ui.find({ key: 'queue-after-waiter' })).toBeUndefined()
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  expect(await ui.find({ key: `edit-scout-${QTASK}` })).toBeDefined()
  expect(await ui.find({ key: 'queue-after-scout' })).toBeUndefined()
  await ui.unmount()
})

test('Queue after this turn sends steer false, refuses empty text, takes one call per pair at a time and tells the manager', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  const requests = reader(on, () => ({ rows: [row('scout', 'manager-session')] }))
  const snapshots = () => requests.length
  const calls: any[] = []
  on('mcp.call', async (_, e) => {
    calls.push(e)
    await clock.sleep(1000)
    return { value: text(e.args.steer ? steeredReply('6f1e2d3c') : `Async task: ${QTASK}\nscout: claude-opus-5-5; auto-watch hook armed`) }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'message-scout' })
  await ui.press({ key: 'queue-after-scout' })
  expect((await ui.find({ type: 'Text', text: /nothing was sent/ }))?.text).toBe('Type a message first; nothing was sent.')
  await ui.input({ key: 'send-scout', text: '   ', kind: 'change' })
  await ui.press({ key: 'queue-after-scout' })
  expect(calls).toHaveLength(0)
  // A Send in flight: a Queue click is ignored.
  await ui.input({ key: 'send-scout', text: 'Steer this in', kind: 'change' })
  await ui.input({ key: 'send-scout', text: 'Steer this in' })
  await ui.press({ key: 'queue-after-scout' })
  await clock.advance(1000)
  expect(calls).toEqual([{ server: 'pair', tool: 'pair_send_async',
    args: { name: 'scout', message: `${PANE_PREFIX}Steer this in`, steer: true } }])
  expect((await ui.find({ type: 'Text', text: /^Steered/ }))?.text).toBe('Steered into the running turn · task 6f1e2d3c')
  // Queue after this turn: steer=False, and a second click or an Enter in flight is ignored.
  await ui.press({ key: 'message-scout' })
  await ui.input({ key: 'send-scout', text: 'After this, update the docs', kind: 'change' })
  const before = snapshots()
  await ui.press({ key: 'queue-after-scout' })
  expect((await ui.find({ type: 'Text', text: /^Sending/ }))?.text).toBe('Sending…')
  await ui.press({ key: 'queue-after-scout' })
  await ui.input({ key: 'send-scout', text: 'After this, update the docs' })
  await clock.advance(1000)
  await clock.advance(1)
  expect(calls.slice(1)).toEqual([{ server: 'pair', tool: 'pair_send_async',
    args: { name: 'scout', message: `${PANE_PREFIX}After this, update the docs`, steer: false } }])
  expect((await ui.find({ type: 'Text', text: /^Queued after/ }))?.text).toBe('Queued after the current turn as task 1a2b3c4d')
  expect(await ui.find({ key: 'send-scout' })).toBeUndefined()
  expect(snapshots()).toBeGreaterThan(before)
  expect(notes(session)).toEqual([
    'The user messaged pair scout from the Pairs pane: «Steer this in». '
    + "It joined task 6f1e2d3c (the manager's send) as a follow-up; any watch on that task still applies.",
    'The user messaged pair scout from the Pairs pane and chose to queue it after the current turn: «After this, update the docs». '
    + `Queued as task ${QTASK}. pair_poll('${QTASK}') for its reply (the auto-watch hook reports it if this session has one).`])
  // The box opens empty again: the queued text went with it.
  await ui.press({ key: 'message-scout' })
  await ui.press({ key: 'queue-after-scout' })
  expect(calls).toHaveLength(2)
  await ui.unmount()
})

test('a Queue after this turn the server refuses shows the error, keeps the text and tells no one', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  reader(on, () => ({ rows: [row('scout', 'manager-session')] }))
  let answer: any = { content: [{ type: 'text', text: 'Unknown pair: scout' }], isError: true }
  const calls: any[] = []
  on('mcp.call', (_, e) => { calls.push(e); return answer instanceof Error ? { deny: answer.message } : { value: answer } })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'message-scout' })
  await ui.input({ key: 'send-scout', text: 'Later, please', kind: 'change' })
  await ui.press({ key: 'queue-after-scout' })
  expect((await ui.find({ type: 'Text', text: /^Unknown pair/ }))?.props.color).toBe('error')
  expect((await ui.find({ key: 'send-scout' }))?.props.value).toBe('Later, please')
  answer = new Error('MCP server "pair" is not connected')
  await ui.press({ key: 'queue-after-scout' }) // the kept text goes again
  expect((await ui.find({ type: 'Text', text: /not connected/ }))?.props.color).toBe('error')
  expect(calls.map(call => call.args)).toEqual([1, 2].map(() => ({ name: 'scout', message: `${PANE_PREFIX}Later, please`, steer: false })))
  expect(session.appended()).toHaveLength(0)
  expect(queueAfterLine('no handle here')).toBe('Sent; the reply named no task.')
  expect(queueAfterNote('scout', 'x', 'no handle')).toBe(
    'The user messaged pair scout from the Pairs pane and chose to queue it after the current turn: «x». The reply named no task.')
  await ui.unmount()
})

test('a reader that marks queued sends editable shows Edit and Cancel only on those; an older reader on all', async ($, on) => {
  const clock = base(on)
  on('tool.list', () => ({ value: PAIR_TOOLS }))
  let editable: any = { [QTASK]: true, [MTASK]: false }
  let answer: any = { queued: { message: null, note: "it can't be edited: its server has exited", editable: false } }
  reader(on, request => request.queued ? answer : { rows: [{ ...waiting(), queued: waiting().queued.map(item =>
    editable ? { ...item, editable: editable[item.task_id] } : item) }] })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await ui.find({ key: `queue-edit-scout-${QTASK}` })).toBeDefined()
  expect(await ui.find({ key: `queue-cancel-scout-${QTASK}` })).toBeDefined()
  expect(await ui.find({ key: `queue-edit-scout-${MTASK}` })).toBeUndefined()
  expect(await ui.find({ key: `queue-cancel-scout-${MTASK}` })).toBeUndefined()
  expect((await ui.find({ type: 'Text', text: /^queued: Manager work$/ }))?.text).toBe('queued: Manager work')
  // The full-text read says it can no longer change: no box, the reader's reason.
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  expect(await ui.find({ key: `edit-scout-${QTASK}` })).toBeUndefined()
  expect((await ui.find({ type: 'Text', text: /^Can't edit/ }))?.text).toBe("Can't edit queued send 1a2b3c4d: it can't be edited: its server has exited.")
  answer = { queued: { message: 'Check the parser', note: null, editable: false } }
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  expect(await ui.find({ key: `edit-scout-${QTASK}` })).toBeUndefined()
  expect((await ui.find({ type: 'Text', text: /^Can't edit/ }))?.text)
    .toBe("Can't edit queued send 1a2b3c4d: it can no longer be edited (delivered, its server has exited, or it was queued by an older server).")
  answer = { queued: { message: 'Check the parser', note: null, editable: true } }
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  expect((await ui.find({ key: `edit-scout-${QTASK}` }))?.props.value).toBe('Check the parser')
  // An older reader sends no `editable`: every send with a task id has the buttons.
  editable = null
  await clock.advance(5000)
  expect(await ui.find({ key: `queue-edit-scout-${MTASK}` })).toBeDefined()
  await ui.unmount()
})

test('pair_queue changes in the conversation are quiet one-line events; a failed send is an error event', async ($, on) => {
  const clock = base(on)
  reader(on, () => ({ rows: [talker('scout', { conversation: [
    { kind: 'turn', turn: 1, at: '14:00:00', date: TODAY, text: null, start: 'send', task: '8288a030' },
    { kind: 'send', turn: 1, at: '14:00:00', date: TODAY, text: 'Review the parser' },
    { kind: 'event', turn: 1, at: '14:01:00', date: TODAY, text: 'Review the lexer instead', label: 'queued send edited', task: '1a2b3c4d' },
    { kind: 'event', turn: 1, at: '14:02:00', date: TODAY, text: null, label: 'queued send cancelled', task: '5e6f7a8b' },
    { kind: 'event', turn: 1, at: '14:02:30', date: TODAY, text: null, label: 'queued send sent now', task: '0c0d0e0f', into: '8288a030' },
    { kind: 'event', turn: 1, at: '14:03:00', date: TODAY, text: 'claude exited with code 1', label: 'failed' },
    { kind: 'reply', turn: 1, at: '14:05:00', date: TODAY, text: null, latest: true }] })] }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  for (const surface of ['desktop', 'terminal'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    if (surface === 'desktop') {
      await ui.press({ key: 'detail-scout' })
      await clock.advance(1)
    }
    const edited = await ui.find({ type: 'Text', text: /^queued send 1a2b3c4d edited/ })
    expect(edited?.text).toBe('queued send 1a2b3c4d edited: Review the lexer instead · 14:01')
    expect(edited?.props.dimColor).toBe(true)
    expect(edited?.props.color).toBeUndefined()
    const dropped = await ui.find({ type: 'Text', text: /^queued send 5e6f7a8b/ })
    expect(dropped?.text).toBe('queued send 5e6f7a8b cancelled · 14:02')
    expect(dropped?.props.color).toBeUndefined()
    // 0.5.0: a queued send Send now steered into the running turn.
    const now = await ui.find({ type: 'Text', text: /^queued send 0c0d0e0f/ })
    expect(now?.text).toBe('queued send 0c0d0e0f sent now into 8288a030 · 14:02')
    expect(now?.props.dimColor).toBe(true)
    expect(now?.props.color).toBeUndefined()
    expect((await ui.find({ type: 'Text', text: /^failed · 14:03$/ }))?.props.color).toBe('error')
    expect((await ui.find({ type: 'Text', text: /^claude exited with code 1$/ }))?.text).toBeDefined()
    // Bookkeeping, not messages: Messages leaves them out.
    await ui.press({ key: 'conv-messages-scout' })
    expect(await ui.find({ type: 'Text', text: /^queued send/ })).toBeUndefined()
    await ui.press({ key: 'conv-all-scout' })
    await ui.unmount()
  }
})

test('Queue after this turn and Send read pair_send_async as claude-squared 0.26 words it', async () => {
  // steer=False: no "Not steered" reason, in either handle layout (server.py _format_async_handle).
  expect(queueAfterLine(`Async task: ${QTASK}\nscout: claude-opus-5-5; auto-watch hook armed`))
    .toBe('Queued after the current turn as task 1a2b3c4d')
  expect(queueAfterLine(`\nAsync task: ${QTASK}\n  pair_poll('scout')                          # instant status\n`))
    .toBe('Queued after the current turn as task 1a2b3c4d')
  // steer=True (Send): steered and strict-queued replies are worded as before.
  expect(sendLine(steeredReply(QTASK))).toBe('Steered into the running turn · task 1a2b3c4d')
  expect(sendLine(queuedReply(QTASK, 'the running turn is being stopped'), { busy: true, kind: 'send' }))
    .toBe('Queued as task 1a2b3c4d · turn being stopped')
})

test('a reworded pair_queue success still counts as done: the outcome line, the note and a refresh', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  on('tool.list', () => ({ value: PAIR_TOOLS }))
  const requests = reader(on, request => request.queued ? { queued: { message: 'Check the parser', note: null } } : { rows: [waiting()] })
  on('mcp.call', () => ({ value: text('Done; the send now reads the new text.') }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  const before = requests.length
  await ui.input({ key: `edit-scout-${QTASK}`, text: 'Check the lexer' })
  await clock.advance(1)
  const line = await ui.find({ type: 'Text', text: /^Queued send 1a2b3c4d edited$/ })
  expect(line?.props.color).toBeUndefined()
  expect(await ui.find({ key: `edit-scout-${QTASK}` })).toBeUndefined()
  expect(requests.length).toBeGreaterThan(before)
  await ui.press({ key: `queue-cancel-scout-${MTASK}` })
  await ui.press({ key: `queue-cancel-scout-${MTASK}` })
  expect((await ui.find({ type: 'Text', text: /^Queued send 5e6f7a8b cancelled$/ }))?.props.color).toBeUndefined()
  expect(notes(session)).toEqual([
    `The user edited queued send ${QTASK} to scout in the Pairs pane: «Check the lexer». It keeps its task id; pair_poll('${QTASK}') as before.`,
    `The user cancelled queued send ${MTASK} to scout in the Pairs pane (the task ends stopped).`])
  await ui.unmount()
})

test('a compaction reads as one: its divider, a neutral latest item, and a quiet token line', async ($, on) => {
  const clock = base(on)
  const summary = 'Summary of the work so far.\nThe parser is reviewed.\nThe lexer is next.\nTests pass.'
  let reply: string | null = summary
  reader(on, () => ({ rows: [talker('scout', { reply, reply_at: null, note: 'Latest reply unavailable within the read limits.',
    conversation: [
      { kind: 'turn', turn: 1, at: '13:00:00', date: EARLIER, text: null, start: 'send', task: '8288a030' },
      { kind: 'reply', turn: 1, at: '13:05:00', date: EARLIER, text: 'Older answer', latest: false },
      { kind: 'turn', turn: 2, at: '14:02:00', date: TODAY, text: null, start: 'compaction', task: 'c0ffee12' },
      { kind: 'event', turn: 2, at: '14:02:30', date: TODAY, text: '150k → 30k tokens (auto)', label: 'compacted' },
      { kind: 'reply', turn: 2, at: '14:03:00', date: TODAY, text: null, latest: true, compaction: true }] })] }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  for (const surface of ['desktop', 'terminal'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    if (surface === 'desktop') {
      await ui.press({ key: 'detail-scout' })
      await clock.advance(1)
    }
    const texts = (await ui.findAll({ type: 'Text' })).map(item => item.text)
    expect(texts).toContain('── compaction · 14:02 ──')
    expect(texts).toContain(`── turn · ${EARLIER_LABEL} 13:00 · send 8288a030 ──`)
    expect(texts).toContain('compaction · 14:03')
    expect(texts.some(item => /Latest reply|No reply|unavailable/.test(item))).toBe(false)
    const tokens = await ui.find({ type: 'Text', text: /^compacted / })
    expect(tokens?.text).toBe('compacted 150k → 30k tokens (auto) · 14:02')
    expect(tokens?.props.dimColor).toBe(true)
    expect(tokens?.props.color).toBeUndefined()
    // The summary starts collapsed and opens on a click.
    expect(texts).toContain('Summary of the work so far.\nThe parser is reviewed.\nThe lexer is next. …')
    expect(await ui.find({ type: 'Markdown' })).toBeUndefined()
    await ui.press({ key: 'conv-item-scout-1' })
    expect((await ui.find({ type: 'Text', text: /^Summary/ }))?.text).toBe(summary)
    await ui.press({ key: 'conv-item-scout-1' })
    await ui.press({ key: 'conv-messages-scout' })
    expect(await ui.find({ type: 'Text', text: /^compacted / })).toBeUndefined()
    await ui.press({ key: 'conv-all-scout' })
    await ui.unmount()
  }
  // No text left: the item alone.
  reply = null
  await clock.advance(5000)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect((await ui.find({ type: 'Text', text: /^compaction · / }))?.text).toBe('compaction · 14:03')
  expect(await ui.find({ type: 'Text', text: /^Summary/ })).toBeUndefined()
  await ui.unmount()
  expect(dividerLine({ kind: 'turn', turn: 1, at: '09:15:00', date: EARLIER, text: null, start: 'compaction', task: 'c0ffee12' }, TODAY))
    .toBe(`── compaction · ${EARLIER_LABEL} 09:15 ──`)
})

test('a denied call reads as a red "denied" entry with its command; other failures stay failures', async () => {
  expect(parseLog('[12:00:01] [T-1] [denied] Bash({"command": "git push origin main", "description": "Push"}) — This command requires approval'))
    .toMatchObject({ at: '12:00', kind: 'denied', text: 'Bash: git push origin main — This command requires approval', color: 'error', tag: 'T-1' })
  expect(parseLog('[12:00:02] [sub-agent #2] [toolu_01] [denied] mcp__pair__pair_send({"name": "a"}) — denied by a hook'))
    .toMatchObject({ kind: 'denied', text: 'pair_send: {"name": "a"} — denied by a hook', color: 'error' })
  expect(parseLog('[12:00:03] [T-3] [denied] Permission for this action was denied'))
    .toMatchObject({ kind: 'denied', text: 'Permission for this action was denied', color: 'error' })
  expect(parseLog('[12:00:04] [T-4] [tool_result ERR] exit 1 boom')).toMatchObject({ kind: '↳ failed', color: 'error' })
  const divider = { kind: 'turn', turn: 1, at: '12:00:00', date: '2026-12-11', text: null, start: 'send', task: '8288a030' } as const
  expect(dividerLine({ ...divider, denied: 2 }, '2026-12-11')).toBe('── turn · 12:00 · send 8288a030 · 2 blocked ──')
  expect(dividerLine({ ...divider, denied: 0 }, '2026-12-11')).toBe('── turn · 12:00 · send 8288a030 ──')
})

test('mid-turn text shows under All; a turn with denied calls says how many on its divider, in red, on desktop and terminal', async ($, on) => {
  const clock = base(on)
  const conversation = [
    { kind: 'turn', turn: 1, at: '12:15:00', date: TODAY, text: null, start: 'send', task: '11111111', denied: 2 },
    { kind: 'send', turn: 1, at: '12:15:00', date: TODAY, text: 'Build the contract' },
    { kind: 'text', turn: 1, at: '12:15:03', date: TODAY, text: 'Reading the spec first.' },
    { kind: 'text', turn: 1, at: '12:15:20', date: TODAY, text: 'Now writing the contract: / - one entry per call' },
    { kind: 'reply', turn: 1, at: '12:15:32', date: TODAY, text: null, latest: true },
    { kind: 'turn', turn: 2, at: '12:20:00', date: TODAY, text: null, start: 'send', task: '22222222' },
    { kind: 'send', turn: 2, at: '12:20:00', date: TODAY, text: 'Now the tests' },
    { kind: 'text', turn: 2, at: '12:20:05', date: TODAY, text: 'Writing the first test.' },
  ]
  reader(on, () => ({ rows: [talker('scout', { conversation, reply: 'The contract is written.',
    logs: ['[12:15:21] [T-4] [denied] Bash({"command": "git push origin main"}) — This command requires approval',
      '[12:15:22] [T-5] [tool_use] Read({"file_path": "a.py"})'] })] }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  for (const surface of ['desktop', 'terminal'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    await ui.press({ key: 'detail-scout' })
    await clock.advance(1)
    expect((await ui.find({ key: 'conv-all-scout' }))?.props.dimColor).toBe(false)
    const texts = (await ui.findAll({ type: 'Text' })).map(item => item.text)
    const order = ['── turn · 12:20 · send 22222222 ──', 'pair · 12:20', 'Writing the first test.', 'manager · 12:20',
      '── turn · 12:15 · send 11111111 · 2 blocked ──', 'Latest reply', 'pair · 12:15', 'Now writing the contract: / - one entry per call',
      'Reading the spec first.', 'manager · 12:15']
    for (const label of order) expect(texts).toContain(label)
    expect(order.map(label => texts.indexOf(label))).toEqual(order.map(label => texts.indexOf(label)).slice().sort((a, b) => a - b))
    // The running turn's text reads plainly; the count is red, a plain divider stays dim.
    expect((await ui.find({ type: 'Text', text: /^Writing the first test\.$/ }))?.props.dimColor).toBe(false)
    const blocked = await ui.find({ type: 'Text', text: /2 blocked/ })
    expect(blocked?.props.color).toBe('error')
    expect(blocked?.props.dimColor).toBeFalsy()
    expect((await ui.find({ type: 'Text', text: /^── turn · 12:20/ }))?.props.dimColor).toBe(true)
    // Tool activity: the denied call in red, with its command.
    await ui.press({ key: 'tools-toggle-scout' })
    const kind = await ui.find({ type: 'Text', text: /^denied$/ })
    expect(kind?.props.color).toBe('error')
    expect((await ui.find({ type: 'Text', text: /^Bash: git push/ }))?.text).toBe('Bash: git push origin main — This command requires approval')
    await ui.press({ key: 'tools-toggle-scout' })
    await ui.press({ key: 'detail-scout' })
    await ui.unmount()
  }
})

test('a send continued by self-woken turns says so on its divider, on desktop and terminal', async ($, on) => {
  const send = { kind: 'turn', turn: 1, at: '12:00:00', date: '2026-12-11', text: null, start: 'send', task: '8288a030' } as const
  expect(dividerLine({ ...send, continued: ['1a2b3c4d'] }, '2026-12-11'))
    .toBe('── turn · 12:00 · send 8288a030 · continued in self-woken 1a2b3c4d ──')
  expect(dividerLine({ ...send, continued: ['1a2b3c4d', '5e6f7a8b'] }, '2026-12-11'))
    .toBe('── turn · 12:00 · send 8288a030 · continued in 2 self-woken turns ──')
  expect(dividerLine({ ...send, continued: ['1a2b3c4d', '5e6f7a8b', '9c0d1e2f'], continued_count: 5, denied: 1 }, '2026-12-11'))
    .toBe('── turn · 12:00 · send 8288a030 · continued in 5 self-woken turns · 1 blocked ──')
  expect(dividerLine({ ...send, continued: [] }, '2026-12-11')).toBe('── turn · 12:00 · send 8288a030 ──')
  const clock = base(on)
  const conversation = [
    { kind: 'turn', turn: 1, at: '12:00:00', date: TODAY, text: null, start: 'send', task: '8288a030', continued: ['1a2b3c4d'] },
    { kind: 'send', turn: 1, at: '12:00:00', date: TODAY, text: 'Review the branch' },
    { kind: 'reply', turn: 1, at: '12:00:30', date: TODAY, text: 'Waiting on the sweeps.', latest: false },
    { kind: 'turn', turn: 2, at: '12:10:00', date: TODAY, text: null, start: 'self_woken', task: '1a2b3c4d', continues: '8288a030' },
    { kind: 'reply', turn: 2, at: '12:10:30', date: TODAY, text: null, latest: true },
  ]
  reader(on, () => ({ rows: [talker('scout', { conversation, reply: 'The review: ship it.' })] }))
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  for (const surface of ['desktop', 'terminal'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    await ui.press({ key: 'detail-scout' })
    await clock.advance(1)
    const texts = (await ui.findAll({ type: 'Text' })).map(item => item.text)
    expect(texts).toContain('── turn · 12:00 · send 8288a030 · continued in self-woken 1a2b3c4d ──')
    expect(texts).toContain('── self-woken · 12:10 · continues send 8288a030 ──')
    // Messages keeps the send's turn, and its divider says where it went on.
    await ui.press({ key: 'conv-messages-scout' })
    expect(JSON.stringify(await ui.find({ key: 'row-scout' }))).toContain('continued in self-woken 1a2b3c4d')
    await ui.press({ key: 'conv-all-scout' })
    await ui.press({ key: 'detail-scout' })
    await ui.unmount()
  }
})

// 0.5.0: an older conversation item main.log cut to a preview opens to its full
// text, read from the reader (task record or transcript) when it is opened.
const CUT_SEND = `${'Build the parser contract and its tests. '.repeat(8).slice(0, 300)}…`
const FULL_SEND = `${'Build the parser contract and its tests. '.repeat(8)}\nThen run the offline suite and report.`
const CUT_REPLY = `${'The contract is written and reviewed. '.repeat(12).slice(0, 400)}`
const CUT_STEER = `${'Also cover the escapes in nested quotes. '.repeat(52).slice(0, 2000)}…`
const FULL_STEER = `${'Also cover the escapes in nested quotes. '.repeat(52)}And the unicode ones.`
const CUT_CONVERSATION = [
  { kind: 'turn', turn: 1, at: '12:00:00', date: TODAY, text: null, start: 'send', task: '11111111' },
  { kind: 'send', turn: 1, at: '12:00:00', date: TODAY, text: CUT_SEND, more: true, ref: '11111111' },
  { kind: 'reply', turn: 1, at: '12:05:00', date: TODAY, text: CUT_REPLY, latest: false, truncated: true, more: true, ref: '11111111' },
  { kind: 'turn', turn: 2, at: '12:10:00', date: TODAY, text: null, start: 'send', task: '22222222' },
  { kind: 'steer', turn: 2, at: '12:11:00', date: TODAY, text: CUT_STEER, more: true, ref: '22222222' },
  { kind: 'reply', turn: 2, at: '12:12:00', date: TODAY, text: null, latest: true },
]
// Drawn: 0 divider, 1 latest reply, 2 steer, 3 divider, 4 older reply, 5 send.

test('a cut item opens to its full text, read once on the click; one not found shows whole with a note; a failed read retries', async ($, on) => {
  const clock = base(on)
  const requests: any[] = []
  let steerFails = true
  on('process.run', async (_, e) => {
    const request = JSON.parse(e.init?.stdin || '{}')
    requests.push(request)
    const ok = (body: unknown) => ({ value: { exitCode: 0, stdout: JSON.stringify(body), stderr: '',
      isStdoutTruncated: false, isStderrTruncated: false } })
    if (!request.item) return ok({ rows: [talker('scout', { conversation: CUT_CONVERSATION, reply: 'Latest words' })] })
    if (request.item.kind === 'send') {
      await clock.sleep(500)
      return ok({ item: { text: FULL_SEND, source: 'task' } })
    }
    if (request.item.kind === 'reply') return ok({ item: { text: null,
      note: "only a preview was logged, and the full text isn't in its task record or the part of the transcript the pane reads" } })
    if (steerFails) return { value: { exitCode: 1, stdout: '', stderr: 'boom', isStdoutTruncated: false, isStderrTruncated: false } }
    return ok({ item: { text: `${PANE_PREFIX}${FULL_STEER}`, source: 'transcript' } })
  })
  const items = () => requests.filter(request => request.item).map(request => request.item)
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'detail-scout' })
  await clock.advance(1)
  // Collapsed: the excerpt, and nothing read yet.
  const short = (await ui.find({ type: 'Text', text: /^Build the parser/ }))?.text
  expect(short?.endsWith('…')).toBe(true)
  expect(items()).toEqual([])
  // Opened: a short loading state, then the full text from the reader.
  await ui.press({ key: 'conv-item-scout-5' })
  expect(items()).toEqual([{ pair: 'scout', kind: 'send', ref: '11111111', text: CUT_SEND }])
  expect((await ui.find({ type: 'Text', text: /^loading the full text/ }))?.text).toBe('loading the full text…')
  expect((await ui.find({ type: 'Text', text: /^Build the parser/ }))?.text).toBe(CUT_SEND)
  await clock.advance(500)
  expect(await ui.find({ type: 'Text', text: /^loading the full text/ })).toBeUndefined()
  expect((await ui.find({ type: 'Text', text: /^Build the parser/ }))?.text).toBe(FULL_SEND)
  // Folded and opened again: the text is kept, not read again.
  await ui.press({ key: 'conv-item-scout-5' })
  expect((await ui.find({ type: 'Text', text: /^Build the parser/ }))?.text).toBe(short)
  await ui.press({ key: 'conv-item-scout-5' })
  expect((await ui.find({ type: 'Text', text: /^Build the parser/ }))?.text).toBe(FULL_SEND)
  expect(items()).toHaveLength(1)
  // Not found: the preview shows whole with the note, and is no longer offered as expandable.
  await ui.press({ key: 'conv-item-scout-4' })
  await clock.advance(1)
  expect(items().at(-1)).toEqual({ pair: 'scout', kind: 'reply', ref: '11111111', text: CUT_REPLY })
  expect((await ui.find({ type: 'Text', text: /^The contract is written/ }))?.text).toBe(`${CUT_REPLY}…`)
  expect((await ui.find({ type: 'Text', text: /^Preview only/ }))?.text)
    .toBe("Preview only: only a preview was logged, and the full text isn't in its task record or the part of the transcript the pane reads.")
  expect(await ui.find({ key: 'conv-item-scout-4' })).toBeUndefined()
  // A failed read says so and stays expandable; the next open reads again.
  await ui.press({ key: 'conv-item-scout-2' })
  await clock.advance(1)
  expect((await ui.find({ type: 'Text', text: /^Preview only: the pair reader failed/ }))?.text)
    .toBe('Preview only: the pair reader failed (the pair reader failed).')
  expect((await ui.find({ type: 'Text', text: /^Also cover/ }))?.text).toBe(CUT_STEER)
  steerFails = false
  await ui.press({ key: 'conv-item-scout-2' })
  expect(await ui.find({ type: 'Text', text: /^Preview only: the pair reader failed/ })).toBeUndefined()
  await ui.press({ key: 'conv-item-scout-2' })
  await clock.advance(1)
  expect(items().filter(item => item.kind === 'steer')).toHaveLength(2)
  // The pane prefix goes, as on the preview.
  expect((await ui.find({ type: 'Text', text: /^Also cover/ }))?.text).toBe(FULL_STEER)
  await ui.unmount()
})

test('an item the reader did not mark cut opens only when its excerpt hides something; a cut one always offers its full text', async ($, on) => {
  const clock = base(on)
  const conversation = [
    { kind: 'turn', turn: 1, at: '12:00:00', date: TODAY, text: null, start: 'send', task: '11111111' },
    // An older reader's 300-character preview: no `more`, so it opens to what it holds.
    { kind: 'send', turn: 1, at: '12:00:00', date: TODAY, text: CUT_SEND },
    // A short [text] whose log line was at the cap only by its newlines: `more` alone makes it expandable.
    { kind: 'text', turn: 1, at: '12:01:00', date: TODAY, text: 'Short narration', more: true, ref: '11111111' },
    { kind: 'text', turn: 1, at: '12:02:00', date: TODAY, text: 'Plain narration' },
    { kind: 'reply', turn: 1, at: '12:05:00', date: TODAY, text: null, latest: true },
  ]
  const requests = reader(on, request => request.item ? { item: { text: 'Short narration, and the rest of it.', source: 'transcript' } }
    : { rows: [talker('scout', { conversation })] })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await ui.press({ key: 'detail-scout' })
  await clock.advance(1)
  // Drawn: 0 divider, 1 latest reply, 2 plain text, 3 short cut text, 4 send.
  expect(await ui.find({ key: 'conv-item-scout-2' })).toBeUndefined()
  expect(await ui.find({ key: 'conv-item-scout-3' })).toBeDefined()
  await ui.press({ key: 'conv-item-scout-4' })
  expect((await ui.find({ type: 'Text', text: /^Build the parser/ }))?.text).toBe(CUT_SEND)
  expect(requests.filter(request => request.item)).toHaveLength(0)
  await ui.press({ key: 'conv-item-scout-3' })
  await clock.advance(1)
  expect((await ui.find({ type: 'Text', text: /^Short narration/ }))?.text).toBe('Short narration, and the rest of it.')
  expect(requests.filter(request => request.item).map(request => request.item.kind)).toEqual(['text'])
  await ui.unmount()
})

// 0.5.0: Send now (claude-squared 0.31's pair_queue(send_now=True)), its
// replies worded as server.py's _send_queued_now words them.
const NOW_TOOLS = [{ name: 'mcp__pair__pair_send_async', description: '', mcp: true },
  { name: 'mcp__pair__pair_queue', description: 'List, edit, cancel or send now a queued send: pair_queue(name, task_id, send_now=True).', mcp: true }]
const RUNNING = '9f8e7d6c-0000-4000-8000-000000000003'
function sentNow(task: string) {
  return `Sent now: queued send ${task} joined running task ${RUNNING} as a steer (Follow-up written to the running Claude turn). `
    + `Its reply arrives on that task: pair_poll('${RUNNING}'); its task reads done (sent now into ${RUNNING}), so no watcher waits on it.`
}
function uncertainNow(task: string) {
  return `Delivery uncertain: the pipe broke mid-write. Queued send ${task} was withdrawn so it can't be delivered twice; `
    + "check pair_log('scout') before resending."
}

test('Send now shows on each queued send when pair_queue names send_now, sends the one picked, and tells the manager', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  on('tool.list', () => ({ value: NOW_TOOLS }))
  const requests = reader(on, request => request.queued ? { queued: { message: 'Check the parser', note: null } }
    : { rows: [{ ...waiting(), status: 'busy',
      turn: { task_id: RUNNING, kind: 'send', started_at: '2026-10-26T12:00:00Z', message: 'Run tests' } }] })
  const calls: any[] = []
  on('mcp.call', async (_, e) => {
    calls.push(e)
    await clock.sleep(1000)
    return { value: text(sentNow(String(e.args.task_id))) }
  })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect((await ui.find({ key: `queue-now-scout-${QTASK}` }))?.props.label).toBe('Send now')
  expect((await ui.find({ key: `queue-now-scout-${MTASK}` }))?.props.label).toBe('Send now')
  const before = requests.length
  await ui.press({ key: `queue-now-scout-${MTASK}` })
  expect((await ui.find({ key: `queue-now-scout-${MTASK}` }))?.props.label).toBe('Sending…')
  await ui.press({ key: `queue-now-scout-${MTASK}` }) // in flight: ignored
  await ui.press({ key: `queue-cancel-scout-${MTASK}` }) // nor a cancel of the same send
  expect(calls).toEqual([{ server: 'pair', tool: 'pair_queue', args: { name: 'scout', task_id: MTASK, send_now: true } }])
  await clock.advance(1000)
  await clock.advance(1)
  expect(calls).toHaveLength(1)
  const shown = await ui.find({ type: 'Text', text: /^Queued send 5e6f7a8b sent now/ })
  expect(shown?.text).toBe('Queued send 5e6f7a8b sent now into running task 9f8e7d6c')
  expect(shown?.props.color).toBeUndefined()
  // The note keeps the server's words: the task whose reply to follow.
  expect(notes(session)).toEqual([`The user sent queued send ${MTASK} to scout now from the Pairs pane: ${sentNow(MTASK).replace(/\.$/, '')}.`])
  expect(requests.filter(request => !request.queued).length).toBeGreaterThan(before)
  // While its text is being edited, Send now would send the old text: it says so and calls nothing.
  await ui.press({ key: `queue-edit-scout-${QTASK}` })
  await ui.press({ key: `queue-now-scout-${QTASK}` })
  expect(calls).toHaveLength(1)
  expect((await ui.find({ type: 'Text', text: /^Save or close the edit/ }))?.text)
    .toBe('Save or close the edit of 1a2b3c4d first; Send now would send its old text.')
  await ui.unmount()
})

test('Send now: a refusal shows its reason and leaves the send queued; an older server hides the button', async ($, on) => {
  const clock = base(on)
  const session = mock.session(on)
  let tools: any[] = PAIR_TOOLS
  on('tool.list', () => ({ value: tools }))
  reader(on, () => ({ rows: [waiting()] }))
  let answer: any = refusal('Not sent: the pair is idle, so the send is delivered on its own in a moment.')
  const calls: any[] = []
  on('mcp.call', (_, e) => { calls.push(e); return { value: answer } })
  await $.session.start({ cwd: '/project', surface: 'desktop', isInteractive: false })
  await clock.advance(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  // pair_queue's description doesn't name send_now: Edit and Cancel, no Send now.
  expect(await ui.find({ key: `queue-edit-scout-${QTASK}` })).toBeDefined()
  expect(await ui.find({ key: `queue-now-scout-${QTASK}` })).toBeUndefined()
  tools = NOW_TOOLS
  await clock.advance(30000)
  expect(await ui.find({ key: `queue-now-scout-${QTASK}` })).toBeDefined()
  await ui.press({ key: `queue-now-scout-${QTASK}` })
  const refused = await ui.find({ type: 'Text', text: /^Not sent/ })
  expect(refused?.text).toBe('Not sent: the pair is idle, so the send is delivered on its own in a moment.')
  expect(refused?.props.color).toBe('error')
  expect((await ui.find({ type: 'Text', text: /^queued \(2\)/ }))?.text).toBe('queued (2): you (pane): Check the parser / and then…')
  expect(await ui.find({ key: `queue-now-scout-${QTASK}` })).toBeDefined()
  // The server's own refusals are ok results.
  answer = text(`Not sent: the running turn ended before it could be delivered. Queued send ${QTASK} stays queued.`)
  await ui.press({ key: `queue-now-scout-${QTASK}` })
  expect((await ui.find({ type: 'Text', text: /^Not sent/ }))?.text)
    .toBe(`Not sent: the running turn ended before it could be delivered. Queued send ${QTASK} stays queued.`)
  expect(session.appended()).toHaveLength(0)
  // A write that may have reached the pair is neither sent nor refused: a warning,
  // the item left as the server leaves it, and the manager told what it said.
  answer = refusal(uncertainNow(QTASK))
  await ui.press({ key: `queue-now-scout-${QTASK}` })
  expect(await ui.find({ type: 'Text', text: /^Not sent/ })).toBeUndefined()
  const unsure = await ui.find({ type: 'Text', text: /^Delivery of 1a2b3c4d uncertain/ })
  expect(unsure?.text).toBe(`Delivery of 1a2b3c4d uncertain: the text may have reached the pair. the pipe broke mid-write. `
    + `Queued send ${QTASK} was withdrawn so it can't be delivered twice; check pair_log('scout') before resending.`)
  expect(unsure?.props.color).toBe('warning')
  expect(await ui.find({ key: `queue-now-scout-${QTASK}` })).toBeDefined()
  expect(notes(session)).toEqual([`The user tried to send queued send ${QTASK} to scout now from the Pairs pane; the server says: `
    + `${uncertainNow(QTASK).replace(/\.$/, '')}.`])
  // A server whose pair_queue ignores send_now asks for a message or a cancel: the button goes.
  answer = refusal("Pass message='...' to replace the queued send's text or cancel=True to drop it; pair_queue(name) lists the queue.")
  await ui.press({ key: `queue-now-scout-${QTASK}` })
  expect((await ui.find({ type: 'Text', text: /needs claude-squared 0\.31/ }))?.text).toBe(SEND_NOW_UNSUPPORTED)
  expect(await ui.find({ key: `queue-now-scout-${QTASK}` })).toBeUndefined()
  expect(await ui.find({ key: `queue-now-scout-${MTASK}` })).toBeUndefined()
  expect(await ui.find({ key: `queue-edit-scout-${QTASK}` })).toBeDefined()
  expect(calls.map(call => call.args)).toEqual(Array(4).fill(0).map(() => ({ name: 'scout', task_id: QTASK, send_now: true })))
  expect(session.appended()).toHaveLength(1)
  await ui.unmount()
})

test('pair_queue send_now replies classify as sent, refused, unsupported or the error line', async () => {
  expect(sendNowOutcome(sentNow(QTASK), true, QTASK)).toEqual({ kind: 'sent', detail: sentNow(QTASK),
    line: 'Queued send 1a2b3c4d sent now into running task 9f8e7d6c' })
  // A success line that doesn't name the task it joined is shown as it is.
  expect(sendNowOutcome('Sent now: it went in.', true, QTASK)).toEqual({ kind: 'sent', detail: 'Sent now: it went in.',
    line: 'Queued send 1a2b3c4d sent now: it went in.' })
  // "Delivery uncertain" is never "Not sent", as an error result or an ok one.
  for (const ok of [false, true]) {
    const got = sendNowOutcome(`${ok ? '' : "Error calling tool 'pair_queue': "}${uncertainNow(QTASK)}`, ok, QTASK)
    expect(got.kind).toBe('uncertain')
    expect(got.line.startsWith('Delivery of 1a2b3c4d uncertain: the text may have reached the pair.')).toBe(true)
    expect(got.detail).toBe(uncertainNow(QTASK))
  }
  expect(sendNowOutcome(`Error calling tool 'pair_queue': Not sent: ${QTASK} was already delivered.`, false, QTASK))
    .toEqual({ kind: 'refused', line: `Not sent: ${QTASK} was already delivered.` })
  expect(sendNowOutcome('Not sent:', true, QTASK)).toEqual({ kind: 'refused', line: 'Not sent: the server refused' })
  expect(sendNowOutcome("Unknown tool: 'pair_queue'", false, QTASK).kind).toBe('unsupported')
  expect(sendNowOutcome("Error calling tool 'pair_queue': Pass message='...' to replace the queued send's text", false, QTASK).kind)
    .toBe('unsupported')
  expect(sendNowOutcome("Error calling tool 'pair_queue': Task x belongs to pair 'other', not 'scout'.", false, QTASK))
    .toEqual({ kind: 'error', line: "Not sent: Task x belongs to pair 'other', not 'scout'." })
  expect(sendNowOutcome('', false, QTASK)).toEqual({ kind: 'error', line: 'Not sent: the call failed' })
  expect(sendNowNote('scout', QTASK, sendNowOutcome('Sent now: it went in.', true, QTASK), true))
    .toBe(`The user sent queued send ${QTASK} to scout now from the Pairs pane: Sent now: it went in. ${FOREIGN_SEND}`)
})
