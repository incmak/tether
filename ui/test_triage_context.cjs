// Focused tests for situational context packs and exact-match batch safety rules (ui/src/triageContext.ts).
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
const sidebarStub = { agentNames: { claude: 'Claude', codex: 'Codex', antigravity: 'Antigravity', shell: 'Shell' } }
const needs = load('src/needs.ts', { './Sidebar': sidebarStub, './paneState': paneState })
const triage = load('src/triageContext.ts', { './needs': needs })

const makePane = (id, extra = {}) => ({
  id,
  tmux_session: '$1',
  label: `tether:${id}`,
  agent: 'claude',
  dir: '/srv/app',
  state: 'Approval',
  writable: true,
  thread: `thread-${id}`,
  holdEpoch: `boot:1`,
  pane_name: `Tab ${id}`,
  approval: {
    id: `apr-${id}`,
    text: 'Run pytest?',
    actionable: true,
    showWhole: false,
    options: [
      { id: 1, text: 'Yes, run pytest' },
      { id: 2, text: 'No, cancel' },
    ],
  },
  ...extra,
})

const makeWaiting = (pane) => ({
  pane,
  ask: {
    pane: pane.id,
    thread: pane.thread,
    since: 1000,
    next: 'Run pytest?',
    kind: 'approval',
    opened: false,
    snoozed_until: null,
  },
  state: true,
})

const makeCtx = (extra = {}) => ({
  mission: 'Tether',
  slice: 'Triage',
  worktree: 'feat/a',
  repo: 'tether',
  blast_radius: 'worktree',
  blast_label: 'Worktree',
  diff_stat: '2 files +10 -2',
  batch_key: 'tether:bash:pytest',
  batch_label: 'Run pytest',
  batch_full_text: 'pytest -q',
  collision: null,
  ...extra,
})

test('batchGroups rejects showWhole approvals', () => {
  const p1 = makePane('%1', {
    approval: {
      id: 'apr-1',
      text: 'Run dangerous command',
      actionable: true,
      showWhole: true,
      options: [{ id: 1, text: 'Yes' }, { id: 2, text: 'No' }],
    },
  })
  const p2 = makePane('%2')
  const groups = triage.batchGroups([makeWaiting(p1), makeWaiting(p2)], {
    '%1': makeCtx({ approval_id: 'apr-1', thread: p1.thread, hold_epoch: p1.holdEpoch }),
    '%2': makeCtx({ approval_id: 'apr-%2', thread: p2.thread, hold_epoch: p2.holdEpoch }),
  })
  assert.equal(groups.length, 0)
})

test('batchGroups rejects mismatched batch_key across different repos', () => {
  const p1 = makePane('%1')
  const p2 = makePane('%2')
  const groups = triage.batchGroups([makeWaiting(p1), makeWaiting(p2)], {
    '%1': makeCtx({ repo: 'repo-a', batch_key: 'repo-a:bash:pytest', approval_id: p1.approval.id, thread: p1.thread, hold_epoch: p1.holdEpoch }),
    '%2': makeCtx({ repo: 'repo-b', batch_key: 'repo-b:bash:pytest', approval_id: p2.approval.id, thread: p2.thread, hold_epoch: p2.holdEpoch }),
  })
  assert.equal(groups.length, 0)
})

test('batchGroups rejects a single matching item', () => {
  const p1 = makePane('%1')
  const groups = triage.batchGroups([makeWaiting(p1)], {
    '%1': makeCtx({ approval_id: p1.approval.id, thread: p1.thread, hold_epoch: p1.holdEpoch }),
  })
  assert.equal(groups.length, 0)
})

test('batchGroups rejects stale approval_id, missing approval_id, mismatched thread, and mismatched hold_epoch', () => {
  const p1 = makePane('%1', { thread: 't-1', holdEpoch: 'b:1' })
  const p2 = makePane('%2', { thread: 't-2', holdEpoch: 'b:2' })

  // stale approval_id
  assert.equal(triage.batchGroups([makeWaiting(p1), makeWaiting(p2)], {
    '%1': makeCtx({ approval_id: 'stale-apr', thread: 't-1', hold_epoch: 'b:1' }),
    '%2': makeCtx({ approval_id: p2.approval.id, thread: 't-2', hold_epoch: 'b:2' }),
  }).length, 0)

  // missing/empty approval_id
  assert.equal(triage.batchGroups([makeWaiting(p1), makeWaiting(p2)], {
    '%1': makeCtx({ approval_id: '', thread: 't-1', hold_epoch: 'b:1' }),
    '%2': makeCtx({ approval_id: p2.approval.id, thread: 't-2', hold_epoch: 'b:2' }),
  }).length, 0)
  assert.equal(triage.batchGroups([makeWaiting(p1), makeWaiting(p2)], {
    '%1': makeCtx({ thread: 't-1', hold_epoch: 'b:1' }),
    '%2': makeCtx({ approval_id: p2.approval.id, thread: 't-2', hold_epoch: 'b:2' }),
  }).length, 0)

  // mismatched thread
  assert.equal(triage.batchGroups([makeWaiting(p1), makeWaiting(p2)], {
    '%1': makeCtx({ approval_id: p1.approval.id, thread: 'other-thread', hold_epoch: 'b:1' }),
    '%2': makeCtx({ approval_id: p2.approval.id, thread: 't-2', hold_epoch: 'b:2' }),
  }).length, 0)

  // mismatched hold_epoch
  assert.equal(triage.batchGroups([makeWaiting(p1), makeWaiting(p2)], {
    '%1': makeCtx({ approval_id: p1.approval.id, thread: 't-1', hold_epoch: 'b:99' }),
    '%2': makeCtx({ approval_id: p2.approval.id, thread: 't-2', hold_epoch: 'b:2' }),
  }).length, 0)
})

test('batchGroups groups exact-match pair in same repo and freezes identities', () => {
  const p1 = makePane('%1', { worktree: 'wt-1', thread: 't-1', holdEpoch: 'b:1' })
  const p2 = makePane('%2', { worktree: 'wt-2', thread: 't-2', holdEpoch: 'b:2' })
  const groups = triage.batchGroups([makeWaiting(p1), makeWaiting(p2)], {
    '%1': makeCtx({ worktree: 'wt-1', approval_id: p1.approval.id, thread: 't-1', hold_epoch: 'b:1', batch_full_text: 'pytest -q server/test_app.py' }),
    '%2': makeCtx({ worktree: 'wt-2', approval_id: p2.approval.id, thread: 't-2', hold_epoch: 'b:2', batch_full_text: 'pytest -q server/test_app.py' }),
  })
  assert.equal(groups.length, 1)
  assert.equal(groups[0].repo, 'tether')
  assert.equal(groups[0].fullText, 'pytest -q server/test_app.py')
  assert.equal(groups[0].targets.length, 2)
  assert.equal(groups[0].targets[0].paneId, '%1')
  assert.equal(groups[0].targets[0].thread, 't-1')
  assert.equal(groups[0].targets[0].holdEpoch, 'b:1')
  assert.equal(groups[0].targets[0].approvalId, 'apr-%1')
  assert.equal(groups[0].targets[0].yesChoice.id, 1)
  assert.equal(groups[0].targets[0].noChoice.id, 2)
  assert.equal(Object.isFrozen(groups[0].targets[0]), true)
  assert.equal(Object.isFrozen(groups[0].targets[0].yesChoice), true)

  // Mutating original pane after grouping must not alter frozen targets.
  p1.approval.id = 'changed'
  p1.thread = 'changed'
  assert.equal(groups[0].targets[0].approvalId, 'apr-%1')
  assert.equal(groups[0].targets[0].thread, 't-1')
})

test('batchGroups rejects missing batch_full_text and missing thread/hold_epoch', () => {
  const p1 = makePane('%1', { thread: 't-1', holdEpoch: 'boot:1' })
  const p2 = makePane('%2', { thread: 't-2', holdEpoch: 'boot:2' })
  assert.equal(triage.batchGroups([makeWaiting(p1), makeWaiting(p2)], {
    '%1': makeCtx({ approval_id: p1.approval.id, thread: 't-1', hold_epoch: 'boot:1', batch_full_text: '' }),
    '%2': makeCtx({ approval_id: p2.approval.id, thread: 't-2', hold_epoch: 'boot:2', batch_full_text: '' }),
  }).length, 0)
  assert.equal(triage.batchGroups([makeWaiting(p1), makeWaiting(p2)], {
    '%1': makeCtx({ approval_id: p1.approval.id, hold_epoch: 'boot:1' }),
    '%2': makeCtx({ approval_id: p2.approval.id, thread: 't-2', hold_epoch: 'boot:2' }),
  }).length, 0)
  assert.equal(triage.batchGroups([makeWaiting(p1), makeWaiting(p2)], {
    '%1': makeCtx({ approval_id: p1.approval.id, thread: 't-1' }),
    '%2': makeCtx({ approval_id: p2.approval.id, thread: 't-2', hold_epoch: 'boot:2' }),
  }).length, 0)
})

test('contextPackOf falls back cleanly without server context and prefers server context when present', () => {
  const pane = makePane('%5', {
    pane_name: 'Worker 4',
    worktree: 'feat/ctx',
    group: 'g-1',
  })
  const sessions = [{
    id: '$1',
    name: 'tether',
    groups: [{ id: 'g-1', name: 'Wave 1' }],
    panes: [pane],
  }]

  const fallback = triage.contextPackOf(pane, sessions, null)
  assert.equal(fallback.mission, 'tether')
  assert.equal(fallback.slice, 'Wave 1')
  assert.equal(fallback.branch, 'feat/ctx')
  assert.equal(fallback.blastRadius, 'worktree')
  assert.equal(fallback.blastLabel, 'Worktree')
  assert.equal(fallback.diffStat, '')

  const serverCtx = makeCtx({
    mission: 'Tether v2',
    slice: 'ActionDeck',
    worktree: 'feat/server-wt',
    blast_radius: 'shared_checkout',
    blast_label: 'Main checkout',
    diff_stat: '3 files +40 -5',
  })
  const preferred = triage.contextPackOf(pane, sessions, serverCtx)
  assert.equal(preferred.mission, 'Tether v2')
  assert.equal(preferred.slice, 'ActionDeck')
  assert.equal(preferred.branch, 'feat/server-wt')
  assert.equal(preferred.blastRadius, 'shared_checkout')
  assert.equal(preferred.blastLabel, 'Main checkout')
  assert.equal(preferred.diffStat, '3 files +40 -5')
})
