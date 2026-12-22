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

function build(filterOverrides = {}, extra = {}) {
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
    ...extra,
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

test('goalMoves places a task in the target bay, sets overriddenBay and origBayId, and appends phaseWhy', () => {
  const baseline = build()
  const baseB218 = baseline.allTasks.find(t => t.id === 'B218')
  assert.ok(baseB218)
  assert.equal(baseB218.bayId, 'tether::tether')
  assert.equal(baseB218.origBayId, 'tether::tether')
  assert.equal(baseB218.origBayName, 'Tether')
  assert.equal(baseB218.overriddenBay, false)
  assert.ok(!baseB218.phaseWhy.includes('Moved by your override'))

  const moved = build({}, {
    goalMoves: { B218: 'payments::payments' },
    goalRenames: { 'payments::payments': 'Billing Core' },
  })
  const b218 = moved.allTasks.find(t => t.id === 'B218')
  const b288 = moved.allTasks.find(t => t.id === 'B288')
  assert.ok(b218 && b288)
  assert.equal(b218.bayId, 'payments::payments')
  assert.equal(b218.origBayId, 'tether::tether')
  assert.equal(b218.origBayName, 'Tether')
  assert.equal(b218.bayName, 'Billing Core')
  assert.equal(b218.overriddenBay, true)
  assert.ok(b218.phaseWhy.startsWith(baseB218.phaseWhy))
  assert.match(b218.phaseWhy, /Moved by your override$/)

  // Unmoved sibling stays untouched.
  assert.equal(b288.bayId, 'tether::tether')
  assert.equal(b288.origBayId, 'tether::tether')
  assert.equal(b288.overriddenBay, false)

  // Target bay holds the moved task and keeps its own bay identity (not overwritten by moved task's origBayName).
  const payBay = moved.allBays.find(b => b.id === 'payments::payments')
  const tetherBay = moved.allBays.find(b => b.id === 'tether::tether')
  assert.ok(payBay && tetherBay)
  assert.equal(payBay.name, 'Billing Core')
  assert.equal(payBay.origName, 'Payments')
  assert.equal(payBay.projectId, 'payments')
  assert.ok(payBay.tasks.some(t => t.id === 'B218'))
  assert.ok(!tetherBay.tasks.some(t => t.id === 'B218'))
})

test('customBays appear as Goal Bays and accept goalMoves overrides and goalRenames', () => {
  const customBays = {
    'custom::launch1': { name: 'Launch Q1', project: 'tether' },
    'custom::cross1': { name: 'Cross-team', project: 'all' },
  }

  // Empty custom bays show under matching project scope when no narrowing filter is active.
  const emptyAll = build({}, { customBays })
  const launchEmpty = emptyAll.allBays.find(b => b.id === 'custom::launch1')
  const crossEmpty = emptyAll.allBays.find(b => b.id === 'custom::cross1')
  assert.ok(launchEmpty && crossEmpty)
  assert.equal(launchEmpty.name, 'Launch Q1')
  assert.equal(launchEmpty.origName, 'Launch Q1')
  assert.equal(launchEmpty.projectId, 'tether')
  assert.equal(launchEmpty.custom, true)
  assert.equal(launchEmpty.health, 'quiet')
  assert.equal(launchEmpty.tasks.length, 0)
  assert.equal(crossEmpty.projectId, 'all')

  // Project scoping hides unrelated empty custom bays but keeps cross-project ('all') custom bays.
  const payScoped = build({ project: 'payments' }, { customBays })
  assert.ok(!payScoped.allBays.some(b => b.id === 'custom::launch1'))
  assert.ok(payScoped.allBays.some(b => b.id === 'custom::cross1'))

  // Narrowing query filter does not fabricate empty custom bays so empty-filter state still triggers.
  const noMatch = build({ query: 'zzz-nothing-matches' }, { customBays })
  assert.equal(noMatch.allBays.length, 0)

  // Moving a task into a renamed custom bay updates bayName, health, searchability, and preserves origBayId.
  const moved = build({}, {
    customBays,
    goalRenames: { 'custom::launch1': 'Launch Q1 Ship' },
    goalMoves: { B218: 'custom::launch1' },
  })
  const b218 = moved.allTasks.find(t => t.id === 'B218')
  const launchBay = moved.activeBays.find(b => b.id === 'custom::launch1')
  assert.ok(b218 && launchBay)
  assert.equal(b218.bayId, 'custom::launch1')
  assert.equal(b218.origBayId, 'tether::tether')
  assert.equal(b218.bayName, 'Launch Q1 Ship')
  assert.equal(b218.overriddenBay, true)
  assert.match(b218.phaseWhy, /Moved by your override/)
  assert.equal(launchBay.name, 'Launch Q1 Ship')
  assert.equal(launchBay.origName, 'Launch Q1')
  assert.equal(launchBay.health, 'moving')
  assert.deepEqual(launchBay.tasks.map(t => t.id), ['B218'])

  // Query filter matches the overridden custom bay's renamed title.
  const byBayQuery = build({ query: 'Launch Q1 Ship' }, {
    customBays,
    goalRenames: { 'custom::launch1': 'Launch Q1 Ship' },
    goalMoves: { B218: 'custom::launch1' },
  })
  assert.deepEqual(byBayQuery.visibleTasks.map(t => t.id), ['B218'])
})

test('bad @<ref> never falls back to pinnedTaskId or model.calls[0], while valid flexible @refs match strictly', () => {
  const model = build()
  assert.ok(model.calls.length > 0)

  // Unmatched @refs MUST return bad-target even when pinnedTaskId is set AND calls exist.
  for (const [input, expectedRef] of [
    ['@%999 approve', '%999'],
    ['@TETHER-42 yes', 'TETHER-42'],
    ['@nonexistent ok', 'nonexistent'],
    ['@"No Such Tab" approve', 'No Such Tab'],
    ['@"B288 Sli" approve', 'B288 Sli'],
    ['@', ''],
  ]) {
    const withPin = fm.parseFloorCommand(input, model, 'B288')
    assert.equal(withPin.kind, 'bad-target', `pinned input "${input}" must not fall back to pinnedTaskId`)
    assert.equal(withPin.ref, expectedRef)

    const withoutPin = fm.parseFloorCommand(input, model, null)
    assert.equal(withoutPin.kind, 'bad-target', `unpinned input "${input}" must not fall back to calls[0]`)
    assert.equal(withoutPin.ref, expectedRef)
  }

  // Valid flexible @refs: pane ID, normalized ref, ticket ID, and exact case-insensitive quoted pane name.
  const byPane = fm.parseFloorCommand('@%1 run checks', model, 'B218')
  assert.equal(byPane.kind, 'send')
  assert.equal(byPane.task.id, 'B288')
  assert.equal(byPane.body, 'run checks')
  assert.match(byPane.hint, /^Send to B288 · B288 Slide \(bound thread\)$/)

  const byHashRef = fm.parseFloorCommand('@#b288 run checks', model, 'B218')
  assert.equal(byHashRef.kind, 'send')
  assert.equal(byHashRef.task.id, 'B288')

  const byHyphenRef = fm.parseFloorCommand('@B-288 run checks', model, 'B218')
  assert.equal(byHyphenRef.kind, 'send')
  assert.equal(byHyphenRef.task.id, 'B288')

  const byWorkTicket = fm.parseFloorCommand('@PAY-12 replay now', model, 'B288')
  assert.equal(byWorkTicket.kind, 'send')
  assert.equal(byWorkTicket.task.id, 'PAY-12')

  const byQuotedName = fm.parseFloorCommand('@"b288 slide": approve it', model, 'B218')
  assert.equal(byQuotedName.kind, 'send')
  assert.equal(byQuotedName.task.id, 'B288')
  assert.equal(byQuotedName.body, 'approve it')
})

test('B577 raw sleeping panes and B1368 backgroundWait parity on WorkBoard items, agent filters, and command hints', () => {
  const rawSleepingCodex = pane('%10', 'Sleeping Codex Worker', {
    tmux_session: '$2',
    agent: 'shell',
    dir: '/srv/payments',
    state: 'Shell',
    writable: false,
    sleeping: { agent: 'codex', thread: 'th-sleep-10', slept_at: Math.floor(NOW / 1000) - 2400, freed_mb: 512 },
    finished: Math.floor(NOW / 1000) - 2400,
  })
  const awakeReviewer = pane('%11', 'Awake Claude Reviewer', {
    tmux_session: '$2',
    agent: 'claude',
    dir: '/srv/payments',
    state: 'Idle',
    writable: true,
    finished: Math.floor(NOW / 1000) - 120,
  })
  const bgWaitPane = pane('%12', 'Background Wait Worker', {
    tmux_session: '$2',
    agent: 'claude',
    dir: '/srv/payments',
    state: 'Working',
    backgroundWait: true,
  })
  const realWorkingPane = pane('%13', 'Active Worker', {
    tmux_session: '$2',
    agent: 'claude',
    dir: '/srv/payments',
    state: 'Working',
  })

  const extraPanes = [...panes, rawSleepingCodex, awakeReviewer, bgWaitPane, realWorkingPane]
  const extraBoard = {
    ...board,
    items: [
      ...board.items,
      {
        id: 'PAY-19',
        project: 'payments',
        title: 'All-asleep WorkBoard item',
        stage: 'building',
        qa: false,
        ask: null,
        askFrom: null,
        refs: [],
        tabs: [{ pane: '%10', role: 'work', chat: 'th-sleep-10' }],
        history: [],
        source: 'manual',
        created: Math.floor(NOW / 1000) - 7200,
        updated: Math.floor(NOW / 1000) - 2400,
        doneAt: null,
        jira: null,
        version: 1,
      },
      {
        id: 'PAY-20',
        project: 'payments',
        title: 'Mixed sleeping and awake WorkBoard item',
        stage: 'needs',
        qa: false,
        ask: { id: 'a20', q: 'Ship the hotfix?', options: ['Ship', 'Hold'], pane: '%10', chat: 'th-sleep-10', at: Math.floor(NOW / 1000) - 180 },
        askFrom: 'review',
        refs: [],
        tabs: [
          { pane: '%10', role: 'work', chat: 'th-sleep-10' },
          { pane: '%11', role: 'review', chat: 'th-%11' },
        ],
        history: [],
        source: 'manual',
        created: Math.floor(NOW / 1000) - 3600,
        updated: Math.floor(NOW / 1000) - 180,
        doneAt: null,
        jira: null,
        version: 2,
      },
      {
        id: 'PAY-21',
        project: 'payments',
        title: 'Background wait only (B1368)',
        stage: 'building',
        qa: false,
        ask: null,
        askFrom: null,
        refs: [],
        tabs: [{ pane: '%12', role: 'work', chat: 'th-%12' }],
        history: [],
        source: 'manual',
        created: Math.floor(NOW / 1000) - 1800,
        updated: Math.floor(NOW / 1000) - 60,
        doneAt: null,
        jira: null,
        version: 1,
      },
      {
        id: 'PAY-22',
        project: 'payments',
        title: 'Genuinely working WorkBoard item',
        stage: 'building',
        qa: false,
        ask: null,
        askFrom: null,
        refs: [],
        tabs: [{ pane: '%13', role: 'work', chat: 'th-%13' }],
        history: [],
        source: 'manual',
        created: Math.floor(NOW / 1000) - 1800,
        updated: Math.floor(NOW / 1000) - 30,
        doneAt: null,
        jira: null,
        version: 1,
      },
    ],
  }

  const buildWith = (filterOverrides = {}) => {
    const rows = items.parseBacklog(backlog)
    const data = { now: NOW / 1000, tools: {}, deployed: [], commits: [], history: {} }
    const floor = factoryModel.buildFloor({ panes: extraPanes, rows, data, now: NOW, zone: 'Asia/Kolkata' })
    return fm.buildCommandModel({
      floor,
      rows,
      panes: extraPanes,
      data,
      board: extraBoard,
      sessions: [{ id: '$1', name: 'tether' }, { id: '$2', name: 'payments' }],
      filters: { ...fm.DEFAULT_FILTERS, ...filterOverrides },
      now: NOW,
      zone: 'Asia/Kolkata',
    })
  }

  const all = buildWith()
  const pay19 = all.allTasks.find(t => t.id === 'PAY-19')
  const pay20 = all.allTasks.find(t => t.id === 'PAY-20')
  const pay21 = all.allTasks.find(t => t.id === 'PAY-21')
  const pay22 = all.allTasks.find(t => t.id === 'PAY-22')
  assert.ok(pay19 && pay20 && pay21 && pay22)

  // Raw sleeping pane (`agent: 'shell'` + `sleeping`) is preserved on WorkBoard items.
  assert.equal(pay19.agents.length, 1)
  assert.equal(pay19.agents[0].pane.id, '%10')
  assert.equal(pay19.agents[0].state, 'asleep')

  // Agent filter checks `sleeping.agent ?? agent` so raw sleeping Codex tabs stay visible under Codex filter.
  const codexFiltered = buildWith({ agent: 'codex' })
  assert.ok(codexFiltered.visibleTasks.some(t => t.id === 'PAY-19'))
  const claudeFiltered = buildWith({ agent: 'claude' })
  assert.ok(!claudeFiltered.visibleTasks.some(t => t.id === 'PAY-19'))

  // Mixed awake + sleeping task prefers the awake pane for workAsk.pane and parseFloorCommand lead.
  assert.equal(pay20.ask?.pane?.id, '%11')
  const mixedCmd = fm.parseFloorCommand('@PAY-20 ship it', all, null)
  assert.equal(mixedCmd.kind, 'send')
  assert.equal(mixedCmd.asleep, undefined)
  assert.equal(mixedCmd.hint, 'Send to PAY-20 · Awake Claude Reviewer (bound thread)')

  // All-asleep tasks (both explicit @ref and pinned) show wake-first hint, NEVER 'Send to ... (bound thread)'.
  for (const cmd of [
    fm.parseFloorCommand('@PAY-19 continue', all, null),
    fm.parseFloorCommand('continue', all, 'PAY-19'),
    fm.parseFloorCommand('@%4 continue', all, null),
  ]) {
    assert.equal(cmd.asleep, true)
    assert.doesNotMatch(cmd.hint, /Send to .* \(bound thread\)/)
    assert.match(cmd.hint, /asleep/i)
    assert.match(cmd.hint, /wake/i)
  }

  // B1368: backgroundWait pane reads as idle, not working.
  assert.equal(pay21.agents[0].state, 'idle')
  assert.equal(pay22.agents[0].state, 'working')
  const workingOnly = buildWith({ state: 'working' })
  assert.ok(!workingOnly.visibleTasks.some(t => t.id === 'PAY-21'))
  assert.ok(workingOnly.visibleTasks.some(t => t.id === 'PAY-22'))
})

test('goalAiLabels populates bay name & summary while manual goalRenames always wins on bay name', () => {
  const aiLabels = {
    'tether::tether': {
      name: 'Keyboard & Floor UI',
      summary: '1 approval blocked on B288; B218 actively building.',
      source: 'claude',
    },
    'payments::payments': {
      name: 'Refunds & Webhooks',
      summary: 'Refund retry awaits approval; 14 dead-letter events ready.',
      source: 'rules',
    },
  }

  // Without manual renames, AI labels supply both bay display name and summary.
  const aiOnly = build({}, { goalAiLabels: aiLabels })
  const tetherBay = aiOnly.allBays.find(b => b.id === 'tether::tether')
  const payBay = aiOnly.allBays.find(b => b.id === 'payments::payments')
  assert.ok(tetherBay && payBay)
  assert.equal(tetherBay.name, 'Keyboard & Floor UI')
  assert.equal(tetherBay.origName, 'Tether')
  assert.equal(tetherBay.summary, '1 approval blocked on B288; B218 actively building.')
  assert.equal(tetherBay.summarySource, 'claude')
  assert.equal(payBay.name, 'Refunds & Webhooks')
  assert.equal(payBay.origName, 'Payments')
  assert.equal(payBay.summary, 'Refund retry awaits approval; 14 dead-letter events ready.')
  assert.equal(payBay.summarySource, 'rules')

  // Tasks inherit the AI bay name for chips and query search when not manually renamed.
  const b218 = aiOnly.allTasks.find(t => t.id === 'B218')
  assert.ok(b218)
  assert.equal(b218.bayName, 'Keyboard & Floor UI')
  const byAiName = build({ query: 'Keyboard & Floor UI' }, { goalAiLabels: aiLabels })
  assert.ok(byAiName.visibleTasks.some(t => t.id === 'B218'))

  // Manual goalRenames ALWAYS wins over goalAiLabels.name while keeping summary + summarySource intact.
  const overridden = build({}, {
    goalAiLabels: aiLabels,
    goalRenames: { 'tether::tether': 'Manual Tether Name' },
  })
  const renamedTether = overridden.allBays.find(b => b.id === 'tether::tether')
  const untouchedPay = overridden.allBays.find(b => b.id === 'payments::payments')
  assert.ok(renamedTether && untouchedPay)
  assert.equal(renamedTether.name, 'Manual Tether Name')
  assert.equal(renamedTether.origName, 'Tether')
  assert.equal(renamedTether.summary, '1 approval blocked on B288; B218 actively building.')
  assert.equal(renamedTether.summarySource, 'claude')
  assert.equal(overridden.allTasks.find(t => t.id === 'B218')?.bayName, 'Manual Tether Name')
  assert.equal(untouchedPay.name, 'Refunds & Webhooks')
  assert.equal(untouchedPay.summary, 'Refund retry awaits approval; 14 dead-letter events ready.')

  // Blank or omitted AI name falls back cleanly to the default bay name while preserving summary.
  const summaryOnly = build({}, {
    goalAiLabels: {
      'tether::tether': { name: '   ', summary: 'Summary without name override.', source: 'rules' },
    },
  })
  const fallbackBay = summaryOnly.allBays.find(b => b.id === 'tether::tether')
  assert.ok(fallbackBay)
  assert.equal(fallbackBay.name, 'Tether')
  assert.equal(fallbackBay.summary, 'Summary without name override.')
  assert.equal(fallbackBay.summarySource, 'rules')
})
