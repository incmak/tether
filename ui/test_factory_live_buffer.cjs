// Unit tests for ui/src/factoryLiveBuffer.ts:
// - Live update buffering: immediate first load, immediate apply when unheld, row-freezing while held,
//   clock-tick immunity (zero phantom pending updates), revert-to-displayed reset, and flushBuffer.
// - modelFingerprint: deterministic signature across task IDs, stages, ask states, working counts, and bay names.
// - WCAG 2.1.4 focus-scoped row shortcuts: modifier/editable/focus guards and H/L/Y/N/1-3 resolution.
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
const buf = load('src/factoryLiveBuffer.ts')

zone.setTetherZone('Asia/Kolkata')
const NOW = Date.parse('2026-12-20T12:00:00Z')
const iso = (nowMs, mins) => new Date(nowMs - mins * 60000).toISOString()

const makePane = (id, name, extra = {}) => ({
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

function buildModel({
  now = NOW,
  paneOverrides = {},
  backlogExtra = '',
  goalRenames = {},
  boardItems = [],
  filterOverrides = {},
} = {}) {
  const backlog = [
    '## tether',
    '- [ ] Keyboard slide GPU mode #B288',
    '  - Doing: claude · pane %1',
    '- [ ] Factory floor v2 #B218',
    '  - Doing: claude · pane %2',
    backlogExtra,
  ].filter(Boolean).join('\n')

  const panes = [
    makePane('%1', 'B288 Slide', {
      state: 'Approval',
      since: 0, // intentionally 0 to verify `|| now` fallback does not cause clock-tick fingerprint drift
      needs: { kind: 'approval', text: 'Allow Bash: playwright test?' },
      ask: {
        pane: '%1',
        thread: 'th-%1',
        since: 0,
        next: 'Allow Bash: playwright test?',
        kind: 'approval',
        opened: false,
        snoozed_until: null,
        urgent: true,
        id: 'ask-1',
      },
      ...(paneOverrides['%1'] || {}),
    }),
    makePane('%2', 'B218 Factory', {
      agent: 'antigravity',
      state: 'Working',
      ...(paneOverrides['%2'] || {}),
    }),
  ]

  const rows = items.parseBacklog(backlog)
  const data = {
    now: now / 1000,
    tools: {
      '%1': [{ name: 'Edit', title: 'ui/src/slide.ts', at: iso(NOW, 5) }],
      '%2': [{ name: 'Edit', title: 'ui/src/Factory.tsx', at: iso(NOW, 1) }],
    },
    deployed: [],
    commits: [],
    history: {},
  }
  const board = {
    revision: 1,
    stages: ['triage', 'needs', 'ready', 'building', 'review', 'done', 'hold'],
    projects: [{ name: 'payments', prefix: 'PAY', folder: '/srv/payments', triage: '$2', work: '$2', feeds: [], jira: '', qaStatus: '', jiraUser: '' }],
    items: boardItems,
  }
  const floor = factoryModel.buildFloor({ panes, rows, data, now, zone: 'Asia/Kolkata' })
  return fm.buildCommandModel({
    floor,
    rows,
    panes,
    data,
    board,
    sessions: [{ id: '$1', name: 'tether' }, { id: '$2', name: 'payments' }],
    filters: { ...fm.DEFAULT_FILTERS, ...filterOverrides },
    goalRenames,
    now,
    zone: 'Asia/Kolkata',
  })
}

/* ==================== LIVE UPDATE BUFFER ==================== */

test('first load applies incoming snapshot immediately even when held=true', () => {
  const m1 = buildModel()
  const fp1 = buf.modelFingerprint(m1)
  const s0 = buf.initialBufferState()

  const s1 = buf.computeBufferStep(s0.displayed, m1, fp1, true, s0)
  assert.strictEqual(s1.displayed, m1)
  assert.strictEqual(s1.latest, m1)
  assert.equal(s1.displayedFingerprint, fp1)
  assert.equal(s1.latestFingerprint, fp1)
  assert.equal(s1.pendingCount, 0)
})

test('unheld updates apply immediately and reset pendingCount to 0', () => {
  const m1 = buildModel()
  const fp1 = buf.modelFingerprint(m1)
  const m2 = buildModel({ paneOverrides: { '%2': { state: 'Idle' } } })
  const fp2 = buf.modelFingerprint(m2)
  assert.notEqual(fp1, fp2)

  const s1 = buf.computeBufferStep(null, m1, fp1, false, buf.initialBufferState())
  const s2 = buf.computeBufferStep(s1.displayed, m2, fp2, false, s1)
  assert.strictEqual(s2.displayed, m2)
  assert.strictEqual(s2.latest, m2)
  assert.equal(s2.pendingCount, 0)
})

test('held buffer freezes displayed rows while counting distinct structural updates', () => {
  const m1 = buildModel()
  const fp1 = buf.modelFingerprint(m1)
  const m2 = buildModel({ paneOverrides: { '%2': { state: 'Idle' } } })
  const fp2 = buf.modelFingerprint(m2)
  const m3 = buildModel({
    paneOverrides: {
      '%2': { state: 'Idle' },
      '%1': { state: 'Working', needs: undefined, ask: null },
    },
  })
  const fp3 = buf.modelFingerprint(m3)

  const s1 = buf.computeBufferStep(null, m1, fp1, true, buf.initialBufferState())
  const s2 = buf.computeBufferStep(s1.displayed, m2, fp2, true, s1)
  assert.strictEqual(s2.displayed, m1, 'displayed must remain frozen on m1')
  assert.strictEqual(s2.latest, m2)
  assert.equal(s2.pendingCount, 1)

  const s3 = buf.computeBufferStep(s2.displayed, m3, fp3, true, s2)
  assert.strictEqual(s3.displayed, m1, 'displayed must stay frozen across multiple held updates')
  assert.strictEqual(s3.latest, m3)
  assert.equal(s3.pendingCount, 2)
})

test('unchanged fingerprint on clock ticks produces zero pending updates (both idle and already buffered)', () => {
  const m1 = buildModel({ now: NOW })
  const fp1 = buf.modelFingerprint(m1)
  const m1Tick1 = buildModel({ now: NOW + 15_000 })
  const fp1Tick1 = buf.modelFingerprint(m1Tick1)
  const m1Tick2 = buildModel({ now: NOW + 180_000 })
  const fp1Tick2 = buf.modelFingerprint(m1Tick2)

  // Real buildFloor updates working task.last = now and ask.since ||= now,
  // yet fingerprint must remain identical!
  assert.notEqual(
    m1.allTasks.find(t => t.id === 'B218').last,
    m1Tick1.allTasks.find(t => t.id === 'B218').last,
  )
  assert.equal(fp1Tick1, fp1)
  assert.equal(fp1Tick2, fp1)

  const s1 = buf.computeBufferStep(null, m1, fp1, true, buf.initialBufferState())
  const sTick1 = buf.computeBufferStep(s1.displayed, m1Tick1, fp1Tick1, true, s1)
  assert.strictEqual(sTick1.displayed, m1)
  assert.equal(sTick1.pendingCount, 0)

  const sTick2 = buf.computeBufferStep(sTick1.displayed, m1Tick2, fp1Tick2, true, sTick1)
  assert.strictEqual(sTick2.displayed, m1)
  assert.equal(sTick2.pendingCount, 0)

  // Also verify clock ticks after a real change do NOT inflate pendingCount.
  const m2 = buildModel({ now: NOW + 195_000, paneOverrides: { '%2': { state: 'Idle' } } })
  const fp2 = buf.modelFingerprint(m2)
  const m2Tick = buildModel({ now: NOW + 210_000, paneOverrides: { '%2': { state: 'Idle' } } })
  const fp2Tick = buf.modelFingerprint(m2Tick)
  assert.equal(fp2Tick, fp2)

  const s2 = buf.computeBufferStep(sTick2.displayed, m2, fp2, true, sTick2)
  assert.equal(s2.pendingCount, 1)
  const s2Tick = buf.computeBufferStep(s2.displayed, m2Tick, fp2Tick, true, s2)
  assert.strictEqual(s2Tick.displayed, m1)
  assert.strictEqual(s2Tick.latest, m2Tick, 'latest stays fresh without inflating pendingCount')
  assert.equal(s2Tick.pendingCount, 1)
})

test('flushBuffer applies latest snapshot, syncs displayedFingerprint, and resets pendingCount', () => {
  const m1 = buildModel()
  const fp1 = buf.modelFingerprint(m1)
  const m2 = buildModel({ goalRenames: { 'tether::tether': 'Launch bay' } })
  const fp2 = buf.modelFingerprint(m2)
  assert.notEqual(fp1, fp2, 'bay rename must change fingerprint')

  const s1 = buf.computeBufferStep(null, m1, fp1, true, buf.initialBufferState())
  const s2 = buf.computeBufferStep(s1.displayed, m2, fp2, true, s1)
  assert.strictEqual(s2.displayed, m1)
  assert.equal(s2.pendingCount, 1)

  const flushed = buf.flushBuffer(s2)
  assert.strictEqual(flushed.displayed, m2)
  assert.strictEqual(flushed.latest, m2)
  assert.equal(flushed.displayedFingerprint, fp2)
  assert.equal(flushed.latestFingerprint, fp2)
  assert.equal(flushed.pendingCount, 0)

  // Subsequent clock tick while still held must stay at 0 pending.
  const m2Tick = buildModel({ now: NOW + 30_000, goalRenames: { 'tether::tether': 'Launch bay' } })
  const s3 = buf.computeBufferStep(flushed.displayed, m2Tick, buf.modelFingerprint(m2Tick), true, flushed)
  assert.strictEqual(s3.displayed, m2)
  assert.equal(s3.pendingCount, 0)

  // Calling flushBuffer when already flushed is a no-op returning the same state.
  assert.strictEqual(buf.flushBuffer(flushed), flushed)
})

test('releasing held applies latest immediately and reverting to displayed clears pendingCount', () => {
  const m1 = buildModel()
  const fp1 = buf.modelFingerprint(m1)
  const m2 = buildModel({ paneOverrides: { '%2': { state: 'Idle' } } })
  const fp2 = buf.modelFingerprint(m2)

  const s1 = buf.computeBufferStep(null, m1, fp1, true, buf.initialBufferState())
  const s2 = buf.computeBufferStep(s1.displayed, m2, fp2, true, s1)
  assert.equal(s2.pendingCount, 1)

  // Revert back to original state while still held -> no ghost pending banner.
  const m1Again = buildModel({ now: NOW + 45_000 })
  const sReverted = buf.computeBufferStep(s2.displayed, m1Again, buf.modelFingerprint(m1Again), true, s2)
  assert.strictEqual(sReverted.displayed, m1)
  assert.equal(sReverted.pendingCount, 0)

  // Re-buffer m2, then release held=false -> m2 applies immediately.
  const sRebuf = buf.computeBufferStep(sReverted.displayed, m2, fp2, true, sReverted)
  assert.equal(sRebuf.pendingCount, 1)
  const sReleased = buf.computeBufferStep(sRebuf.displayed, m2, fp2, false, sRebuf)
  assert.strictEqual(sReleased.displayed, m2)
  assert.equal(sReleased.pendingCount, 0)
})

test('null incoming is safe on initial load, while held, and when unheld', () => {
  const empty = buf.initialBufferState()
  const stillEmpty = buf.computeBufferStep(null, null, '', false, empty)
  assert.strictEqual(stillEmpty, empty)

  const m1 = buildModel()
  const fp1 = buf.modelFingerprint(m1)
  const s1 = buf.computeBufferStep(null, m1, fp1, true, empty)

  // Transient null while held keeps displayed frozen and does not increment pendingCount.
  const sHeldNull = buf.computeBufferStep(s1.displayed, null, '', true, s1)
  assert.strictEqual(sHeldNull.displayed, m1)
  assert.equal(sHeldNull.pendingCount, 0)

  // Unheld null clears displayed.
  const sUnheldNull = buf.computeBufferStep(s1.displayed, null, '', false, s1)
  assert.strictEqual(sUnheldNull.displayed, null)
  assert.equal(sUnheldNull.pendingCount, 0)
})

/* ==================== MODEL FINGERPRINT SENSITIVITY ==================== */

test('modelFingerprint detects task IDs, stages, ask states, working counts, and bay names', () => {
  const base = buildModel()
  const fpBase = buf.modelFingerprint(base)

  // 1. New task ID
  const withNewTask = buildModel({ backlogExtra: '- [ ] New alert task #B301' })
  assert.notEqual(buf.modelFingerprint(withNewTask), fpBase)

  // 2. Stage change (B218 moving to hold via Needs dependency)
  const stageChanged = buildModel({
    backlogExtra: '- [ ] Blocked item #B299\n  - Needs: B288',
  })
  const stageChanged2 = buildModel({
    backlogExtra: '- [x] Blocked item #B299\n  - Done: 2026-12-20 15:00 +0530',
  })
  assert.notEqual(buf.modelFingerprint(stageChanged), buf.modelFingerprint(stageChanged2))

  // 3. Ask state change (approval -> idle or changed prompt text)
  const askTextChanged = buildModel({
    paneOverrides: {
      '%1': { needs: { kind: 'approval', text: 'Allow Bash: git push?' } },
    },
  })
  assert.notEqual(buf.modelFingerprint(askTextChanged), fpBase)

  // 4. Working count change
  const fewerWorking = buildModel({ paneOverrides: { '%2': { state: 'Idle' } } })
  assert.notEqual(buf.modelFingerprint(fewerWorking), fpBase)

  // 5. Bay name change
  const renamedBay = buildModel({ goalRenames: { 'tether::tether': 'Command center' } })
  assert.notEqual(buf.modelFingerprint(renamedBay), fpBase)

  // 6. Order independence: reversing visibleTasks / allBays order yields the exact same fingerprint.
  const reordered = {
    ...base,
    visibleTasks: [...base.visibleTasks].reverse(),
    allBays: [...base.allBays].reverse(),
    calls: [...base.calls].reverse(),
  }
  assert.equal(buf.modelFingerprint(reordered), fpBase)
})

/* ==================== WCAG 2.1.4 FOCUS-SCOPED ROW SHORTCUTS ==================== */

test('resolveRowShortcut resolves H/L/Y/N/1-3 on a focused task with a paneAsk', () => {
  const model = buildModel()
  const paneAskTask = model.allTasks.find(t => t.id === 'B288')
  assert.ok(paneAskTask?.ask?.paneAsk, 'B288 must have an active paneAsk')

  const rowTarget = { tagName: 'ARTICLE', isContentEditable: false }
  const key = (code, extra = {}) => ({ code, ctrlKey: false, metaKey: false, altKey: false, target: rowTarget, ...extra })

  assert.deepEqual(buf.resolveRowShortcut(key('KeyH'), paneAskTask), { action: 'handled' })
  assert.deepEqual(buf.resolveRowShortcut(key('KeyL'), paneAskTask), { action: 'later' })
  assert.deepEqual(buf.resolveRowShortcut(key('KeyY'), paneAskTask), { action: 'answer', key: 'yes' })
  assert.deepEqual(buf.resolveRowShortcut(key('KeyN'), paneAskTask), { action: 'answer', key: 'no' })
  assert.deepEqual(buf.resolveRowShortcut(key('Digit1'), paneAskTask), { action: 'answer', index: 0 })
  assert.deepEqual(buf.resolveRowShortcut(key('Digit2'), paneAskTask), { action: 'answer', index: 1 })
  assert.deepEqual(buf.resolveRowShortcut(key('Digit3'), paneAskTask), { action: 'answer', index: 2 })

  // Unmapped keys return null.
  assert.strictEqual(buf.resolveRowShortcut(key('Digit4'), paneAskTask), null)
  assert.strictEqual(buf.resolveRowShortcut(key('KeyX'), paneAskTask), null)
  assert.strictEqual(buf.resolveRowShortcut(key('Enter'), paneAskTask), null)
  assert.strictEqual(buf.resolveRowShortcut(key('Space'), paneAskTask), null)
})

test('resolveRowShortcut restricts H/L to paneAsk while allowing Y/N/1-3 on WorkBoard asks', () => {
  const model = buildModel({
    boardItems: [{
      id: 'PAY-12',
      project: 'payments',
      title: 'Dead-letter webhook replay',
      stage: 'needs',
      qa: false,
      ask: { id: 'w1', q: 'Replay 14 dead-letter events now?', options: ['Replay', 'Hold'], pane: '', chat: '', at: Math.floor(NOW / 1000) - 60 },
      askFrom: 'review',
      refs: [],
      tabs: [],
      history: [],
      source: 'manual',
      created: Math.floor(NOW / 1000) - 3600,
      updated: Math.floor(NOW / 1000) - 60,
      doneAt: null,
      jira: null,
      version: 1,
    }],
  })
  const workAskTask = model.allTasks.find(t => t.id === 'PAY-12')
  assert.ok(workAskTask?.ask)
  assert.ok(!workAskTask.ask.paneAsk, 'WorkBoard ask has no paneAsk')

  assert.strictEqual(buf.resolveRowShortcut({ code: 'KeyH' }, workAskTask), null)
  assert.strictEqual(buf.resolveRowShortcut({ code: 'KeyL' }, workAskTask), null)
  assert.deepEqual(buf.resolveRowShortcut({ code: 'KeyY' }, workAskTask), { action: 'answer', key: 'yes' })
  assert.deepEqual(buf.resolveRowShortcut({ code: 'KeyN' }, workAskTask), { action: 'answer', key: 'no' })
  assert.deepEqual(buf.resolveRowShortcut({ code: 'Digit1' }, workAskTask), { action: 'answer', index: 0 })
  assert.deepEqual(buf.resolveRowShortcut({ code: 'Digit2' }, workAskTask), { action: 'answer', index: 1 })
  assert.deepEqual(buf.resolveRowShortcut({ code: 'Digit3' }, workAskTask), { action: 'answer', index: 2 })
})

test('resolveRowShortcut ignores events when no task is focused or task has no ask', () => {
  const model = buildModel()
  const workingTask = model.allTasks.find(t => t.id === 'B218')
  assert.ok(workingTask && !workingTask.ask)

  for (const code of ['KeyH', 'KeyL', 'KeyY', 'KeyN', 'Digit1', 'Digit2', 'Digit3']) {
    assert.strictEqual(buf.resolveRowShortcut({ code }, null), null)
    assert.strictEqual(buf.resolveRowShortcut({ code }, undefined), null)
    assert.strictEqual(buf.resolveRowShortcut({ code }, workingTask), null)
  }
})

test('resolveRowShortcut ignores modifier keys, editable targets, repeats, and IME composition', () => {
  const model = buildModel()
  const paneAskTask = model.allTasks.find(t => t.id === 'B288')

  // Modifier keys (ctrl, meta, alt) must all return null.
  assert.strictEqual(buf.resolveRowShortcut({ code: 'KeyH', ctrlKey: true }, paneAskTask), null)
  assert.strictEqual(buf.resolveRowShortcut({ code: 'KeyL', metaKey: true }, paneAskTask), null)
  assert.strictEqual(buf.resolveRowShortcut({ code: 'KeyY', altKey: true }, paneAskTask), null)
  assert.strictEqual(buf.resolveRowShortcut({ code: 'Digit1', ctrlKey: true }, paneAskTask), null)
  assert.strictEqual(buf.resolveRowShortcut({ code: 'KeyN', metaKey: true, altKey: true }, paneAskTask), null)

  // Editable targets (input, textarea, select, contenteditable, nested child inside editable) must all return null.
  assert.strictEqual(buf.resolveRowShortcut({ code: 'KeyY', target: { tagName: 'INPUT' } }, paneAskTask), null)
  assert.strictEqual(buf.resolveRowShortcut({ code: 'KeyY', target: { tagName: 'textarea' } }, paneAskTask), null)
  assert.strictEqual(buf.resolveRowShortcut({ code: 'KeyN', target: { tagName: 'SELECT' } }, paneAskTask), null)
  assert.strictEqual(buf.resolveRowShortcut({ code: 'KeyH', target: { tagName: 'DIV', isContentEditable: true } }, paneAskTask), null)
  assert.strictEqual(
    buf.resolveRowShortcut({ code: 'KeyL', target: { tagName: 'DIV', getAttribute: attr => (attr === 'contenteditable' ? 'true' : null) } }, paneAskTask),
    null,
  )
  assert.strictEqual(
    buf.resolveRowShortcut({ code: 'Digit1', target: { tagName: 'SPAN', closest: sel => (sel.includes('textarea') ? {} : null) } }, paneAskTask),
    null,
  )

  // Repeat, IME composition, and defaultPrevented must all return null.
  assert.strictEqual(buf.resolveRowShortcut({ code: 'KeyY', repeat: true }, paneAskTask), null)
  assert.strictEqual(buf.resolveRowShortcut({ code: 'KeyY', isComposing: true }, paneAskTask), null)
  assert.strictEqual(buf.resolveRowShortcut({ code: 'KeyY', nativeEvent: { isComposing: true } }, paneAskTask), null)
  assert.strictEqual(buf.resolveRowShortcut({ code: 'KeyY', defaultPrevented: true }, paneAskTask), null)

  // Non-editable button inside row still works.
  assert.deepEqual(
    buf.resolveRowShortcut({ code: 'KeyH', target: { tagName: 'BUTTON', closest: () => null } }, paneAskTask),
    { action: 'handled' },
  )
})
