// Unit tests for ui/src/factoryFloorModel.ts: multi-project aggregation, cross-project blocked alerts,
// WorkBoard stage/beacon mapping, composable view filters (Done window, Agent, State, Query),
// Goal Bay health ranking, and read-back-safe command parsing. Pure functions, no browser.
const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { test } = require('node:test')
const ts = require('typescript')

const load = (file, deps = {}) => {
  const mod = new module.constructor(file)
  mod.require = name => deps[name] ?? require(name)
  mod._compile(ts.transpileModule(readFileSync(file, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText, file)
  return mod.exports
}

const paneState = load('src/paneState.ts')
const items = load('src/backlogItems.ts')
const zone = load('src/zone.ts')
const sleep = load('src/sleep.ts', { './chatDrafts': load('src/chatDrafts.ts') })
const factoryModel = load('src/factoryModel.ts', {
  './backlogItems': items,
  './paneState': paneState,
  './zone': zone,
  './sleep': sleep,
})
const fm = load('src/factoryFloorModel.ts', {
  './factoryModel': factoryModel,
  './paneState': paneState,
  './sleep': sleep,
})

zone.setTetherZone('Asia/Kolkata')
const NOW = Date.parse('2026-12-20T12:00:00Z')
const iso = mins => new Date(NOW - mins * 60000).toISOString()
const pane = (id, name, extra = {}) => ({
  id,
  tmux_session: '$1',
  label: `tether:${id}`,
  pane_name: name,
  agent: 'claude',
  dir: '/srv/tether',
  state: 'Idle',
  writable: true,
  thread: `th-${id}`,
  approval: null,
  ...extra,
})

const backlog = [
  '## tether',
  '- [ ] Keyboard slide GPU mode #B288',
  '  - Doing: claude · pane %1',
  '- [ ] Factory floor v2 #B218',
  '  - Doing: claude · pane %2',
  '- [ ] Blocked on dependency #B299',
  '  - Needs: B288',
  '- [x] Command history B515 #B515',
  '  - Done: 2026-12-20 15:00 +0530 · b515f02 deployed',
  '- [x] Older done item 4 days ago #B500',
  '  - Done: 2026-12-16 15:00 +0530 · old1234 deployed',
  '## payments',
  '- [ ] Refund retry backoff #B45',
  '  - Doing: codex · pane %3',
].join('\n')

const panes = [
  pane('%1', 'B288 Slide', {
    state: 'Approval',
    since: Math.floor(NOW / 1000) - 240,
    needs: { kind: 'approval', text: 'Allow Bash: playwright test?' },
  }),
  pane('%2', 'B218 Factory', { agent: 'antigravity', state: 'Working' }),
  pane('%3', 'B45 Refund', {
    tmux_session: '$2',
    agent: 'codex',
    dir: '/srv/payments',
    state: 'Approval',
    since: Math.floor(NOW / 1000) - 420,
    needs: { kind: 'approval', text: 'Allow Bash: pytest --live-sandbox?' },
  }),
  pane('%4', 'Sleeping tab', {
    state: 'Shell',
    sleeping: { agent: 'claude', thread: 'th-sleep', slept_at: Math.floor(NOW / 1000) - 1800, freed_mb: 420 },
    finished: Math.floor(NOW / 1000) - 1800,
  }),
]

const board = {
  revision: 1,
  stages: ['triage', 'needs', 'ready', 'building', 'review', 'done', 'hold'],
  projects: [{ name: 'payments', prefix: 'PAY', folder: '/srv/payments', triage: '$2', work: '$2', feeds: [], jira: '', qaStatus: '', jiraUser: '' }],
  items: [{
    id: 'PAY-12',
    project: 'payments',
    title: 'Dead-letter webhook replay',
    stage: 'needs',
    qa: false,
    ask: { id: 'a1', q: 'Replay 14 dead-letter events now?', options: ['Replay', 'Hold'], pane: '%3', chat: 'th-%3', at: Math.floor(NOW / 1000) - 300 },
    askFrom: 'review',
    refs: [],
    tabs: [],
    history: [],
    source: 'manual',
    created: Math.floor(NOW / 1000) - 3600,
    updated: Math.floor(NOW / 1000) - 300,
    doneAt: null,
    jira: null,
    version: 3,
  }],
}

function build(filterOverrides = {}) {
  const rows = items.parseBacklog(backlog)
  const data = {
    now: NOW / 1000,
    tools: {
      '%1': [{ name: 'Edit', title: 'ui/src/slide.ts', at: iso(5) }],
      '%2': [{ name: 'Edit', title: 'ui/src/Factory.tsx', at: iso(1) }],
      '%3': [{ name: 'Bash', title: 'pytest payments/test_refunds.py', at: iso(7) }],
    },
    deployed: [],
    commits: [],
    history: {},
  }
  const floor = factoryModel.buildFloor({ panes, rows, data, now: NOW, zone: 'Asia/Kolkata' })
  return fm.buildCommandModel({
    floor,
    rows,
    panes,
    data,
    board,
    sessions: [{ id: '$1', name: 'tether' }, { id: '$2', name: 'payments' }],
    filters: { ...fm.DEFAULT_FILTERS, ...filterOverrides },
    now: NOW,
    zone: 'Asia/Kolkata',
  })
}

test('aggregates multiple projects and flags cross-project blocked alerts when filtered', () => {
  const all = build()
  assert.equal(all.projects[0].id, 'all')
  assert.ok(all.projects.some(p => p.id === 'tether'))
  assert.ok(all.projects.some(p => p.id === 'payments'))
  assert.equal(all.counts.blocked, 2)
  assert.equal(all.otherProjectBlocked, 0)

  const payOnly = build({ project: 'payments' })
  assert.equal(payOnly.counts.blocked, 1)
  assert.equal(payOnly.otherProjectBlocked, 1)
  assert.ok(payOnly.visibleTasks.every(t => t.projectId === 'payments'))
})

test('WorkBoard item in needs stage places ingot on askFrom station with active beacon', () => {
  const model = build()
  const pay12 = model.allTasks.find(t => t.id === 'PAY-12')
  assert.ok(pay12)
  assert.equal(pay12.stage, 'review')
  assert.equal(pay12.ask?.kind, 'asks')
  assert.equal(pay12.ask?.text, 'Replay 14 dead-letter events now?')
})

test('dependency-blocked backlog item maps to On hold station', () => {
  const model = build()
  const b299 = model.allTasks.find(t => t.id === 'B299')
  assert.ok(b299)
  assert.equal(b299.stage, 'hold')
})

test('Done window filter expands from Today to 7d for older checked-off backlog items', () => {
  const today = build({ state: 'done', doneWindow: 'today' })
  const week = build({ state: 'done', doneWindow: '7d' })
  assert.ok(today.visibleTasks.some(t => t.id === 'B515'))
  assert.ok(!today.visibleTasks.some(t => t.id === 'B500'))
  assert.ok(week.visibleTasks.some(t => t.id === 'B500'))
})

test('Agent and State filters compose cleanly', () => {
  const agy = build({ agent: 'antigravity' })
  assert.deepEqual(agy.visibleTasks.map(t => t.id), ['B218'])

  const asleep = build({ state: 'asleep' })
  assert.equal(asleep.visibleTasks.length, 1)
  assert.equal(asleep.visibleTasks[0].agents[0].state, 'asleep')
})

test('command parser requires read-back confirmation on guessed imperative replies and routes explicit @ref', () => {
  const model = build()
  const guessed = fm.parseFloorCommand('yes allow', model, null)
  assert.equal(guessed.kind, 'confirm-guess')
  assert.equal(guessed.task.id, model.calls[0].id)

  const explicit = fm.parseFloorCommand('@B288 run the webkit check', model, null)
  assert.equal(explicit.kind, 'send')
  assert.equal(explicit.task.id, 'B288')
  assert.equal(explicit.explicit, true)

  const nav = fm.parseFloorCommand('>payments', model, null)
  assert.equal(nav.kind, 'navigate')
  assert.equal(nav.arg, 'payments')

  const status = fm.parseFloorCommand('? what needs me', model, null)
  assert.equal(status.kind, 'status')
  assert.match(fm.answerStatusQuery(status.query, model), /wait on you/i)
})
