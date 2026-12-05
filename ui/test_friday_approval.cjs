const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { test } = require('node:test')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

function load(file, imports = {}) {
  const source = readFileSync(join(__dirname, 'src', file), 'utf8')
  const { outputText } = ts.transpileModule(source, {
    fileName: file,
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
  })
  const exports = {}
  runInNewContext(outputText, { exports, require: name => imports[name] ?? {} }, { filename: file })
  return exports
}

const paneState = load('paneState.ts')
const sidebar = load('Sidebar.tsx', { react: { lazy: () => {} }, './paneState': paneState })
const names = load('fridayNames.ts', { './Sidebar': sidebar })
const attention = load('attention.ts', { './paneState': paneState })
const needs = load('needs.ts', { './Sidebar': sidebar, './paneState': paneState })
const { homeGroups } = load('homeGroups.ts', { './needs': needs, './paneState': paneState })
const friday = load('fridayAgent.ts')
const { approvalEpochs, approvalTarget, boundApproval, boundSend, chats, chatList } = load('Live.tsx', {
  './Sidebar': sidebar, './fridayNames': names, './fridaySessions': load('fridaySessions.ts'),
  './speech': load('speech.ts'), './fridayAgent': friday,
})

const plain = value => JSON.parse(JSON.stringify(value))
const now = 1000
const pane = (id, pane_name, fields = {}) => ({
  id, pane_name, label: `Studio:${id.slice(1)}.0`, tmux_session: '$1', agent: 'codex',
  state: 'Idle', approval: null, ...fields,
})
const ask = (id, fields = {}) => ({
  pane: id, thread: null, since: 800, next: 'Choose a palette', kind: 'question', opened: false,
  snoozed_until: null, ...fields,
})
const question = pane('%1', 'Map', { state: 'Input needed', needs: { kind: 'question', text: 'Which route?' } })
const prompt = pane('%2', 'Catalog', {
  state: 'Approval', thread: 'catalog-thread', approval: { id: 'proof', options: [{ id: 1, text: 'Yes' }], text: 'Publish the proof?' },
})
const palette = pane('%3', 'Palette', { ask: ask('%3') })
const fixture = [question, prompt, palette,
  pane('%4', 'Frame', { ask: ask('%4', { later: { at: now, by: 'you' } }) }),
  pane('%5', 'Clay', { ask: ask('%5', { snoozed_until: now + 1 }) }),
  pane('%6', 'Console', { agent: 'shell', ask: ask('%6') }),
  pane('%7', 'Paper'),
]

function homeAttention(panes, enabled, hidden = () => false, seen = {}, selected) {
  const sessions = sidebar.groupSessions(panes, hidden)
  const { needs, done } = homeGroups(panes, sessions, seen, selected)
  const asks = enabled ? attention.waitingAsks(sessions.flatMap(session => session.panes), now) : []
  return { asks, count: new Set([...needs, ...asks].map(item => item.pane.id)).size, done: done.map(card => card.pane.id) }
}
const agentsOf = panes => panes.filter(pane => pane.agent !== 'shell')
const currentEpochs = agents => approvalEpochs(new Map(), agents)

test('Friday reports the same waiting asks and total as Home only in Attention mode', () => {
  const agents = agentsOf(fixture)
  const on = homeAttention(fixture, true)
  const off = homeAttention(fixture, false)
  const epochs = currentEpochs(agents)
  const previous = {
    target: 'Map', busy: [], idle: 4,
    needs: [{ chat: 'Map', needs: 'Which route?' }, { chat: 'Catalog', needs: 'Publish the proof?' }],
    approvals: [{ chat: 'Catalog', pane: '%2', ticket: 'proof:1' }],
  }
  assert.equal(on.count, 3)
  assert.deepEqual(plain(on.done), [])
  assert.deepEqual(plain(chats(agents, question, on, epochs)), {
    ...previous, idle: 3, waiting: [{ chat: 'Palette', kind: 'question', text: 'Choose a palette' }], waiting_count: on.count,
    done: [], done_count: 0,
  })
  assert.deepEqual(plain(chats(agents, question, off, epochs)), {
    ...previous, waiting: [], waiting_count: off.count, done: [], done_count: 0,
  })
  const previousList = {
    target: 'Map', chats: ['Map, Codex, needs you, in Studio', 'Catalog, Codex, needs you, in Studio',
      ...['Palette', 'Frame', 'Clay', 'Paper'].map(name => `${name}, Codex, idle, in Studio`)],
    sessions: ['Studio: 6 chats, 0 busy'],
  }
  const currentList = plain(chatList(agents, fixture, question, on))
  assert.deepEqual(currentList, { ...previousList, chats: previousList.chats.map(line => line.startsWith('Palette,')
    ? 'Palette, Codex, waiting on you (question: Choose a palette), in Studio' : line) })
  assert.deepEqual(plain(chatList(agents, fixture, question, off)), previousList)
  assert.deepEqual(plain(chatList(agents, fixture, question, on, 'Studio')), { session: 'Studio', chats: currentList.chats })
})

test('Friday keeps prompt priority, orders visible asks by age and keeps waiting chats out of busy', () => {
  const both = { ...question, ask: ask('%1', { next: 'A different question' }) }
  const oldest = pane('%8', 'Ink', { state: 'Working', ask: ask('%8', { since: 100, kind: 'reply', next: '' }) })
  const hidden = pane('%9', 'Archive', { ask: ask('%9') })
  const longAsk = { ...palette, ask: ask('%3', { next: 'Choose a palette. '.repeat(10).trim() }) }
  const panes = [both, longAsk, hidden, oldest]
  const agents = agentsOf(panes)
  const home = homeAttention(panes, true, pane => pane.id === hidden.id)
  const state = plain(chats(agents, undefined, home, currentEpochs(agents)))
  assert.equal(state.waiting_count, home.count)
  assert.equal(home.count, 3)
  assert.deepEqual(state.needs, [{ chat: 'Map', needs: 'Which route?' }])
  assert.deepEqual(state.waiting, [
    { chat: 'Ink', kind: 'reply', text: '' },
    { chat: 'Palette', kind: 'question', text: 'Choose a palette. '.repeat(7) + 'Choose a…' },
  ])
  assert.deepEqual(state.busy, [])
  assert.equal(state.idle, 1)
  const list = plain(chatList(agents, panes, undefined, home))
  assert.equal(list.chats[0], 'Map, Codex, needs you, in Studio')
  assert.equal(list.chats[2], 'Archive, Codex, idle, in Studio')
  assert.equal(list.chats[3], 'Ink, Codex, waiting on you (reply), in Studio')
  assert.deepEqual(list.sessions, ['Studio: 4 chats, 0 busy'])
})

test('an ask that waits on you does not authorize a named or unnamed approval', () => {
  const askOnly = { ...palette, ask: ask('%3', { kind: 'approval', next: 'Approve the proof?' }) }
  assert.equal(approvalTarget([askOnly], 'Palette').error, 'No chat called Palette is waiting for approval. Waiting: none.')
  assert.equal(approvalTarget([askOnly], '').error, 'No chat is waiting for approval.')
  assert.equal(approvalTarget([askOnly, prompt], 'Palette').error,
    'No chat called Palette is waiting for approval. Waiting: Catalog.')
})

const proof = pane('%10', 'Proof', { finished: 900 })

test('Friday counts a finished turn once, with prompts and waiting asks taking priority', () => {
  const needs = { ...prompt, finished: 950 }
  const running = pane('%11', 'Print', { state: 'Working' })
  const agents = [needs, palette, proof, pane('%12', 'Paper'), running]
  const home = homeAttention(agents, true)
  const overlapping = { ...home, done: [needs.id, proof.id] }
  const state = plain(chats(agents, undefined, overlapping, currentEpochs(agents)))
  assert.deepEqual(state, {
    target: '', busy: ['Print'], needs: [{ chat: 'Catalog', needs: 'Publish the proof?' }],
    approvals: [{ chat: 'Catalog', pane: '%2', ticket: 'proof:1' }],
    waiting: [{ chat: 'Palette', kind: 'question', text: 'Choose a palette' }], waiting_count: 2,
    done: [{ chat: 'Proof' }], done_count: 1, idle: 1,
  })
  assert.equal(state.busy.length + state.needs.length + state.waiting.length + state.done_count + state.idle, agents.length)
  assert.deepEqual(plain(chatList(agents, agents, undefined, overlapping)), {
    target: '', chats: [
      'Catalog, Codex, needs you, in Studio',
      'Palette, Codex, waiting on you (question: Choose a palette), in Studio',
      'Proof, Codex, done (finished, not opened yet), in Studio',
      'Paper, Codex, idle, in Studio',
      'Print, Codex, working, in Studio',
    ],
    sessions: ['Studio: 5 chats, 1 busy'],
  })
})

test('Friday preserves Home Done order and omits opened, hidden and waiting chats', () => {
  const cover = pane('%11', 'Cover', { finished: 950 })
  const read = pane('%12', 'Sketch', { finished: 960 })
  const selected = pane('%13', 'Paper', { finished: 970 })
  const hidden = pane('%14', 'Draft', { finished: 980 })
  const waiting = { ...palette, finished: 990 }
  const agents = [proof, cover, read, selected, hidden, waiting]
  const home = homeAttention(agents, true, pane => pane.id === hidden.id, { [read.id]: read.finished }, selected.id)
  const state = plain(chats(agents, selected, home, currentEpochs(agents)))
  assert.deepEqual(state.done, [{ chat: 'Cover' }, { chat: 'Proof' }])
  assert.equal(state.done_count, 2)
  assert.equal(state.idle, 3)
  const list = plain(chatList(agents, agents, selected, home))
  assert.equal(list.chats[5], 'Palette, Codex, waiting on you (question: Choose a palette), in Studio')
  assert.deepEqual(list.sessions, ['Studio: 6 chats, 0 busy'])
})

test('a done chat does not authorize a named or unnamed approval', () => {
  assert.equal(approvalTarget([proof], 'Proof').error, 'No chat called Proof is waiting for approval. Waiting: none.')
  assert.equal(approvalTarget([proof], '').error, 'No chat is waiting for approval.')
  assert.equal(approvalTarget([proof, prompt], 'Proof').error,
    'No chat called Proof is waiting for approval. Waiting: Catalog.')
})

const waiting = (pane_name, id = '%1') => ({
  id, pane_name, agent: 'codex', approval: { id: `approval-${id}`, options: [{ id: '1', text: 'Yes' }] },
})
const reports = waiting('Weekly-reporting')
const invoices = waiting('Invoices', '%2')
const idle = { ...invoices, approval: null }

test('an unmatched name refuses even when only one chat is waiting', () => {
  assert.equal(approvalTarget([reports, idle], 'Invoices').error,
    'No chat called Invoices is waiting for approval. Waiting: Weekly-reporting.')
})

test('an exact spoken title selects the waiting chat with that title', () => {
  assert.equal(approvalTarget([invoices, reports], 'the WEEKLY reporting chat'), reports)
})

test('an unnamed approval with two waiting chats asks which one', () => {
  assert.match(approvalTarget([reports, invoices], '').error, /Weekly-reporting, Invoices\. Ask which one\./)
})

test('an unnamed approval selects the only waiting chat', () => {
  assert.equal(approvalTarget([idle, reports], ''), reports)
})

test('a substring or agent kind cannot identify a chat', () => {
  for (const chat of ['weekly', 'codex']) {
    assert.equal(approvalTarget([reports], chat).error,
      `No chat called ${chat} is waiting for approval. Waiting: Weekly-reporting.`)
  }
})

test('two matching spoken titles ask which one and list only matches', () => {
  const other = waiting('Weekly reporting', '%3')
  assert.match(approvalTarget([reports, invoices, other], 'weekly reporting').error,
    /Weekly-reporting, Weekly reporting\. Ask which one\./)
})

for (const [chat, shortTitle] of [['Auth session', 'Auth'], ['The Hub', 'Hub'], ['Friday chat', 'Friday']]) {
  test(`"${chat}" is ambiguous when both the full and stripped titles are waiting`, () => {
    const agents = [waiting(shortTitle), waiting(chat, '%2')]
    assert.equal(approvalTarget(agents, chat).error,
      `Multiple chats are waiting for approval: ${shortTitle}, ${chat}. Ask which one.`)
  })
}

for (const title of ['Auth session', 'Review tab']) {
  test(`"${title}" selects a chat with that full title`, () => {
    const pane = waiting(title)
    assert.equal(approvalTarget([pane], title), pane)
  })
}

test('"the auth chat" selects Auth when only the stripped title matches', () => {
  const pane = waiting('Auth')
  assert.equal(approvalTarget([pane], 'the auth chat'), pane)
})

test('no waiting chats produce errors for named and unnamed approvals', () => {
  const noOptions = { ...reports, approval: { id: 'approval', options: [] } }
  assert.equal(approvalTarget([idle, noOptions], '').error, 'No chat is waiting for approval.')
  assert.equal(approvalTarget([idle, noOptions], 'Invoices').error,
    'No chat called Invoices is waiting for approval. Waiting: none.')
})

const withoutPrompt = { ...prompt, approval: null }
const newPrompt = { ...prompt, approval: { ...prompt.approval, id: 'revised-proof' } }
const changedRequest = 'The request in Catalog changed after I asked. Nothing was decided.'

test('Friday state includes each pane ticket and sends an empty list after requests leave', () => {
  const other = { ...prompt, id: '%3', pane_name: 'Other catalog' }
  const agents = [prompt, other, question]
  const epochs = currentEpochs(agents)
  const attention = { asks: [], count: 0, done: [] }
  assert.deepEqual(plain(chats(agents, prompt, attention, epochs).approvals), [
    { chat: 'Catalog', pane: '%2', ticket: 'proof:1' },
    { chat: 'Other catalog', pane: '%3', ticket: 'proof:1' },
  ])
  const quiet = approvalEpochs(epochs, [withoutPrompt])
  assert.deepEqual(plain(chats([withoutPrompt], withoutPrompt, attention, quiet).approvals), [])
  const returned = approvalEpochs(quiet, [prompt])
  assert.equal(chats([prompt], prompt, attention, returned).approvals[0].ticket, 'proof:3')
})

test('approval epochs count changed ids and observed gaps', () => {
  const initial = currentEpochs([prompt])
  const epoch = epochs => plain(epochs.get(prompt.id))
  assert.deepEqual(epoch(initial), { id: 'proof', thread: prompt.thread, n: 1 })
  assert.deepEqual(epoch(approvalEpochs(initial, [{ ...prompt }])), { id: 'proof', thread: prompt.thread, n: 1 })
  const gap = approvalEpochs(initial, [withoutPrompt])
  assert.deepEqual(epoch(gap), { id: null, thread: prompt.thread, n: 2 })
  assert.deepEqual(epoch(approvalEpochs(gap, [prompt])), { id: 'proof', thread: prompt.thread, n: 3 })
  assert.deepEqual(epoch(approvalEpochs(initial, [newPrompt])), { id: 'revised-proof', thread: prompt.thread, n: 2 })
  assert.deepEqual(epoch(approvalEpochs(approvalEpochs(initial, []), [prompt])), { id: 'proof', thread: prompt.thread, n: 3 })
  assert.deepEqual(epoch(initial), { id: 'proof', thread: prompt.thread, n: 1 })
})

test('a changed conversation invalidates the same approval id and binds the new thread', () => {
  const changed = { ...prompt, thread: 'another-thread' }
  const epochs = approvalEpochs(currentEpochs([prompt]), [changed])
  assert.equal(epochs.get(prompt.id).n, 2)
  assert.equal(boundApproval([changed], epochs, prompt.id, 'proof:1', 'Catalog').error, changedRequest)
  assert.equal(boundApproval([changed], epochs, prompt.id, 'proof:2', 'Catalog').thread, changed.thread)
})

test('bound approval returns the checked request only in the named pane id', () => {
  const other = { ...prompt, id: '%3', approval: { ...prompt.approval } }
  const agents = [other, prompt]
  const epochs = currentEpochs(agents)
  for (const pane of agents) {
    const bound = boundApproval(agents, epochs, pane.id, 'proof:1', 'Catalog')
    assert.equal(bound.pane, pane)
    assert.equal(bound.approval, pane.approval)
  }
  assert.equal(boundApproval([other], approvalEpochs(epochs, [other]), prompt.id, 'proof:1', 'Catalog').error,
    changedRequest)
})

test('bound approval refuses a changed id, a gone request, and the same id after a gap', () => {
  const initial = currentEpochs([prompt])
  const gap = approvalEpochs(initial, [withoutPrompt])
  for (const [pane, epochs] of [
    [newPrompt, approvalEpochs(initial, [newPrompt])],
    [withoutPrompt, gap],
    [prompt, approvalEpochs(gap, [prompt])],
  ]) {
    assert.equal(boundApproval([pane], epochs, prompt.id, 'proof:1', 'Old title').error, changedRequest)
  }
})

test('bound approval refuses missing and non-string binding fields', () => {
  const epochs = currentEpochs([prompt])
  for (const [pane, ticket] of [[undefined, 'proof:1'], [prompt.id, undefined], [2, 'proof:1'], [prompt.id, 1]]) {
    assert.equal(boundApproval([prompt], epochs, pane, ticket, 'Catalog').error,
      'Friday could not check which request you meant. Nothing was decided.')
  }
})

test('Friday rejects an old ticket when only the Claude hold epoch changes', () => {
  const old = { ...prompt, agent: 'claude', holdEpoch: 'fixture:0' }
  const epochs = currentEpochs([old])
  const attention = { asks: [], count: 0, done: [] }
  const oldTicket = chats([old], old, attention, epochs).approvals[0].ticket
  assert.equal(boundApproval([old], epochs, old.id, oldTicket, '').holdEpoch, old.holdEpoch)

  for (const holdEpoch of ['fixture:3', 'restarted:0']) {
    const next = { ...old, holdEpoch }
    const updated = approvalEpochs(epochs, [next])
    assert.ok(boundApproval([next], updated, next.id, oldTicket, '').error)
    assert.ok(boundApproval([next], currentEpochs([next]), next.id, oldTicket, '').error)
    const freshTicket = chats([next], next, attention, updated).approvals[0].ticket
    assert.notEqual(freshTicket, oldTicket)
    assert.equal(boundApproval([next], updated, next.id, freshTicket, '').holdEpoch, holdEpoch)
  }
})

test('bound send refuses missing and non-string binding fields', () => {
  assert.equal(friday.UNBOUND_SEND, 'This send has no confirmed chat. Nothing was sent.')
  for (const [id, thread] of [[undefined, prompt.thread], [prompt.id, undefined],
    [2, prompt.thread], [prompt.id, 1], ['', prompt.thread], [prompt.id, '']]) {
    assert.equal(boundSend([prompt], id, thread, 'Catalog').error, friday.UNBOUND_SEND)
  }
})

test('bound send refuses a missing pane or changed conversation', () => {
  assert.equal(boundSend([prompt], '%99', prompt.thread, 'Old title').error,
    'Old title changed after I read it back. Nothing was sent.')
  assert.equal(boundSend([prompt], prompt.id, 'old-thread', 'Old title').error,
    'Catalog changed after I read it back. Nothing was sent.')
})

test('bound send uses the exact pane and thread even when earlier titles match', () => {
  const archive = pane('%8', 'Catalog Archive', { thread: prompt.thread })
  const twin = pane('%9', 'Catalog', { thread: prompt.thread })
  const bound = boundSend([archive, twin, prompt], prompt.id, prompt.thread, 'Catalog')
  assert.equal(bound.pane, prompt)
  assert.equal(bound.thread, prompt.thread)
})

test('Friday advertises send and close binding with and without approval binding', () => {
  const agent = Object.create(friday.FridayAgent.prototype)
  const sent = []
  agent.send = (...message) => sent.push(plain(message))
  const state = { target: 'Catalog', approvals: [{ chat: 'Catalog', pane: '%2', ticket: 'proof:1' }] }
  agent.state(state)
  const channel = { readyState: 'open' }
  agent.transport = { pc_id: 'peer', dc: channel }
  agent.approvalConnection = { peer: 'peer', channel }
  agent.state(state)
  assert.deepEqual(sent, [
    ['state', { target: 'Catalog', send_binding: true, close_binding: true }],
    ['state', { ...state, send_binding: true, close_binding: true }],
  ])
})
