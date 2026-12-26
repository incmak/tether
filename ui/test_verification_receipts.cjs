// Focused tests for verification receipt merging, priorities, tones, and fail-open fetch (ui/src/verificationReceipts.ts).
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

const vr = load('src/verificationReceipts.ts')

const makeReceipt = (overrides = {}) => ({
  reviews: [],
  tether_checked: {
    head_commit: 'abc1234',
    working_tree: 'clean',
    dirty_files: 0,
    reviews_gate: 'all_approved',
    reviews_label: '1/1 approved',
    deploy_match: { deployed: false, commit: null, line: null },
    not_checked: null,
  },
  agent_reported: {
    verified_stamp: { present: false, positive: false, raw: null, source: null, items: [] },
    proof_tools: [],
    not_checked: null,
  },
  ...overrides,
})

test('reviewBadgeTone maps statuses to restrained semantic tones', () => {
  assert.equal(vr.reviewBadgeTone('all_approved'), 'ok')
  assert.equal(vr.reviewBadgeTone('approved'), 'ok')
  assert.equal(vr.reviewBadgeTone('partial'), 'warn')
  assert.equal(vr.reviewBadgeTone('outdated'), 'warn')
  assert.equal(vr.reviewBadgeTone('approved_outdated'), 'warn')
  assert.equal(vr.reviewBadgeTone('changes'), 'danger')
  assert.equal(vr.reviewBadgeTone('stalled'), 'danger')
  assert.equal(vr.reviewBadgeTone('reviewing'), 'info')
  assert.equal(vr.reviewBadgeTone('unknown'), 'muted')
  assert.equal(vr.reviewBadgeTone('paused'), 'muted')
  assert.equal(vr.reviewBadgeTone('held'), 'muted')
  assert.equal(vr.reviewBadgeTone('waiting'), 'muted')
  assert.equal(vr.reviewBadgeTone('unknown_status'), 'muted')
})

test('verdictLabel returns plain English labels', () => {
  assert.equal(vr.verdictLabel('approved'), 'Approved')
  assert.equal(vr.verdictLabel('approved_outdated'), 'Outdated')
  assert.equal(vr.verdictLabel('reviewing'), 'Reviewing')
  assert.equal(vr.verdictLabel('changes'), 'Changes requested')
  assert.equal(vr.verdictLabel('stalled'), 'Stalled')
  assert.equal(vr.verdictLabel('paused'), 'Paused')
  assert.equal(vr.verdictLabel('held'), 'Held')
  assert.equal(vr.verdictLabel('waiting'), 'Waiting')
})

test('mergeTaskReceipts merges across 3 agents and deduplicates reviewer_pane', () => {
  const r1 = makeReceipt({
    reviews: [
      { reviewer_pane: '%10', name: 'Claude Rev', agent: 'claude', verdict: 'approved', label: 'Approved', commit: 'abc1234', at: 100, live: true },
      { reviewer_pane: '%11', name: 'Codex Rev', agent: 'codex', verdict: 'reviewing', label: 'Reviewing', commit: 'abc1234', at: 110, live: true },
    ],
    tether_checked: {
      head_commit: 'abc1234',
      working_tree: 'clean',
      dirty_files: 0,
      reviews_gate: 'all_approved',
      reviews_label: '1/1 approved',
      deploy_match: { deployed: false, commit: null, line: null },
      not_checked: null,
    },
    agent_reported: {
      verified_stamp: { present: true, positive: true, raw: 'Verified: tests(12 ok)', source: 'reply', items: [{ kind: 'tests', detail: '12 ok' }] },
      proof_tools: [{ name: 'Bash', title: 'pytest -q', at: 120, error: false, done: true }],
      not_checked: null,
    },
  })
  const r2 = makeReceipt({
    reviews: [
      { reviewer_pane: '%11', name: 'Codex Rev', agent: 'codex', verdict: 'changes', label: 'Changes requested', commit: 'abc1234', at: 150, preview: 'Missing null guard', delivery_error: 'pane closed', live: true },
      { reviewer_pane: '%12', name: 'Agy Rev', agent: 'antigravity', verdict: 'approved', label: 'Approved', commit: 'abc1234', at: 140, live: true },
    ],
    tether_checked: {
      head_commit: 'abc1234',
      working_tree: 'dirty',
      dirty_files: 3,
      reviews_gate: 'changes',
      reviews_label: 'Changes requested',
      deploy_match: { deployed: true, commit: 'abc1234', line: 'Deployed 2026-12-26' },
      not_checked: null,
    },
    agent_reported: {
      verified_stamp: { present: true, positive: true, raw: 'Verified: live(ok)', source: 'commit', items: [{ kind: 'live', detail: 'ok' }] },
      proof_tools: [
        { name: 'Bash', title: 'pytest -q', at: 120, error: false, done: true },
        { name: 'Bash', title: 'tsc -b', at: 130, error: false, done: true },
      ],
      not_checked: null,
    },
  })

  const merged = vr.mergeTaskReceipts({ '%1': r1, '%2': r2 }, ['%1', '%2'])
  assert.ok(merged)
  assert.equal(merged.reviews.length, 3)
  // Higher-priority 'changes' wins on deduplicated %11 and sorts first.
  assert.equal(merged.reviews[0].reviewer_pane, '%11')
  assert.equal(merged.reviews[0].verdict, 'changes')
  assert.equal(merged.reviews[0].preview, 'Missing null guard')
  assert.equal(merged.reviews[0].delivery_error, 'pane closed')

  // Tether-checked facts stay strictly factual and keep numeric dirty_files count.
  assert.equal(merged.tether_checked.working_tree, 'dirty')
  assert.equal(merged.tether_checked.dirty_files, 3)
  assert.equal(merged.tether_checked.reviews_gate, 'changes')
  assert.equal(merged.tether_checked.reviews_label, 'Changes requested')
  assert.equal(merged.tether_checked.deploy_match.deployed, true)

  // Agent-reported stays separate and deduplicated, preferring commit stamp source.
  assert.equal(merged.agent_reported.verified_stamp.present, true)
  assert.equal(merged.agent_reported.verified_stamp.source, 'commit')
  assert.equal(merged.agent_reported.verified_stamp.items.length, 2)
  assert.equal(merged.agent_reported.proof_tools.length, 2)
})

test('mergeTaskReceipts prioritizes outdated over all_approved and propagates not_checked to agent_reported', () => {
  const approved = makeReceipt({
    tether_checked: {
      head_commit: '1111111',
      working_tree: 'clean',
      dirty_files: 0,
      reviews_gate: 'all_approved',
      reviews_label: '2/2 approved',
      deploy_match: { deployed: false, commit: null, line: null },
      not_checked: null,
    },
  })
  const outdated = makeReceipt({
    tether_checked: {
      head_commit: '2222222',
      working_tree: 'clean',
      dirty_files: 0,
      reviews_gate: 'outdated',
      reviews_label: 'Outdated approval',
      deploy_match: { deployed: false, commit: null, line: null },
      not_checked: 'UI screenshots not captured',
    },
  })
  const alsoUnchecked = makeReceipt({
    tether_checked: {
      head_commit: '2222222',
      working_tree: 'unknown',
      dirty_files: 0,
      reviews_gate: 'all_approved',
      reviews_label: '1/1 approved',
      deploy_match: { deployed: false, commit: null, line: null },
      not_checked: null,
    },
    agent_reported: {
      verified_stamp: { present: false, positive: false, raw: null, source: null, items: [] },
      proof_tools: [],
      not_checked: 'Live backend test skipped',
    },
  })

  const merged = vr.mergeTaskReceipts({ '%1': approved, '%2': outdated, '%3': alsoUnchecked }, ['%1', '%2', '%3'])
  assert.ok(merged)
  assert.equal(merged.tether_checked.reviews_gate, 'outdated')
  assert.equal(merged.tether_checked.reviews_label, 'Outdated approval')
  assert.equal(merged.tether_checked.working_tree, 'unknown')
  assert.equal(merged.tether_checked.not_checked, null)
  assert.equal(merged.agent_reported.not_checked, 'UI screenshots not captured; Live backend test skipped')
})

test('mergeTaskReceipts never collapses to all_approved or clean when a pane receipt is missing', () => {
  const approved = makeReceipt({
    tether_checked: {
      head_commit: '1111111',
      working_tree: 'clean',
      dirty_files: 0,
      reviews_gate: 'all_approved',
      reviews_label: '1/1 approved',
      deploy_match: { deployed: false, commit: null, line: null },
      not_checked: null,
    },
  })

  const merged = vr.mergeTaskReceipts({ '%1': approved }, ['%1', '%2'])
  assert.ok(merged)
  assert.notEqual(merged.tether_checked.working_tree, 'clean')
  assert.equal(merged.tether_checked.working_tree, 'unknown')
  assert.notEqual(merged.tether_checked.reviews_gate, 'all_approved')
  assert.equal(merged.tether_checked.reviews_gate, 'partial')
  assert.match(merged.tether_checked.reviews_label, /1 missing/)
})

test('mergeTaskReceipts keeps negative verified_stamp conservative when merging', () => {
  const okStamp = makeReceipt({
    agent_reported: {
      verified_stamp: { present: true, positive: true, raw: 'Verified: unit(ok)', source: 'commit', items: [{ kind: 'unit', detail: 'ok' }] },
      proof_tools: [],
      not_checked: null,
    },
  })
  const badStamp = makeReceipt({
    agent_reported: {
      verified_stamp: { present: true, positive: false, raw: 'Verified: not checked', source: 'reply', items: [{ kind: 'note', detail: 'not checked' }] },
      proof_tools: [],
      not_checked: null,
    },
  })
  const merged = vr.mergeTaskReceipts({ '%1': okStamp, '%2': badStamp }, ['%1', '%2'])
  assert.equal(merged.agent_reported.verified_stamp.present, true)
  assert.equal(merged.agent_reported.verified_stamp.positive, false)
})

test('mergeTaskReceipts and fetchVerification handle empty and offline states cleanly', async () => {
  assert.equal(vr.mergeTaskReceipts({}, []), null)
  assert.equal(vr.mergeTaskReceipts({}, ['%1']), null)

  let called = false
  const emptyApi = async () => { called = true; return {} }
  assert.deepEqual(await vr.fetchVerification(emptyApi, []), {})
  assert.equal(called, false)

  const offlineApi = async () => { throw new Error('network down') }
  assert.deepEqual(await vr.fetchVerification(offlineApi, ['%1']), {})
  await assert.rejects(() => vr.fetchVerificationStrict(offlineApi, ['%1']), /network down/)

  const wrappedApi = async () => ({ receipts: { '%1': makeReceipt() } })
  const res = await vr.fetchVerification(wrappedApi, ['%1'])
  assert.ok(res['%1'])
})
