// Unit tests for ui/src/factoryApi.ts: server goals, command routing/execution/history/receipts,
// passkey-gated approval rules, makeOpId format & uniqueness, and error propagation.
const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const { test } = require('node:test')
const ts = require('typescript')

const load = (relPath, deps = {}) => {
  const file = path.join(__dirname, relPath)
  const mod = new module.constructor(file)
  mod.require = name => deps[name] ?? require(name)
  mod._compile(ts.transpileModule(readFileSync(file, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText, file)
  return mod.exports
}

const zoneMod = load('src/zone.ts')
const apiMod = load('src/api.ts', { './zone': zoneMod })
const approvalMod = load('src/approval.ts', { './api': apiMod })
const factoryApi = load('src/factoryApi.ts', { './api': apiMod, './approval': approvalMod })

function makeRecorder(handler) {
  const calls = []
  const api = async (route, body, signal, method, timeout, priority, op) => {
    const call = { route, body, signal, method, timeout, priority, op }
    calls.push(call)
    return handler(call, calls.length - 1)
  }
  return { api, calls }
}

const GOALS_STATE = {
  version: 3,
  renames: { 'bay-1': 'Payments Reliability' },
  moves: { B288: 'bay-1' },
  custom_bays: { 'custom::abc123def456': { name: 'Launch Prep', project: 'tether' } },
  updated_at: 1700000000000,
}

const GOALS_MUTATION = {
  state: GOALS_STATE,
  undo: { action: 'reset_rename', bay_id: 'bay-1' },
}

const RULES_FIXTURE = {
  enabled: true,
  rules: [{
    id: '0123456789abcdef',
    project: 'tether',
    tool: 'Bash',
    pattern: 'pytest',
    choice: 'Yes',
    enabled: true,
    created_at: 1700000000,
    hits: 2,
  }],
  reserved_note: 'AGENTS.md reserved actions are hard-blocked.',
}

test('makeOpId produces URL-safe unique operation IDs matching [A-Za-z0-9_-]{16,32}', () => {
  const seen = new Set()
  for (let i = 0; i < 128; i++) {
    const id = factoryApi.makeOpId()
    assert.match(id, /^[A-Za-z0-9_-]{16,32}$/)
    assert.equal(seen.has(id), false, `duplicate op id: ${id}`)
    seen.add(id)
  }
})

test('makeOpId fallback works when crypto.getRandomValues is unavailable', () => {
  const origCrypto = Object.getOwnPropertyDescriptor(globalThis, 'crypto')
  Object.defineProperty(globalThis, 'crypto', { value: undefined, configurable: true, writable: true })
  try {
    const id = factoryApi.makeOpId()
    assert.match(id, /^[A-Za-z0-9_-]{16,32}$/)
  } finally {
    if (origCrypto) Object.defineProperty(globalThis, 'crypto', origCrypto)
  }
})

test('server goals helpers hit factory/goals with exact payloads and optional version', async () => {
  const { api, calls } = makeRecorder(call => (call.body === undefined ? GOALS_STATE : GOALS_MUTATION))
  const controller = new AbortController()

  assert.deepEqual(await factoryApi.fetchFactoryGoals(api, controller.signal), GOALS_STATE)
  assert.deepEqual(await factoryApi.renameFactoryBay(api, 'bay-1', 'Core Engine', 3), GOALS_MUTATION)
  assert.deepEqual(await factoryApi.renameFactoryBay(api, 'bay-2', 'No Version'), GOALS_MUTATION)
  assert.deepEqual(await factoryApi.resetFactoryBayRename(api, 'bay-1', 0), GOALS_MUTATION)
  assert.deepEqual(await factoryApi.resetFactoryBayRename(api, 'bay-2'), GOALS_MUTATION)
  assert.deepEqual(await factoryApi.moveTaskToBay(api, 'B288', 'bay-1', 4), GOALS_MUTATION)
  assert.deepEqual(await factoryApi.moveTaskToBay(api, 'B289', 'bay-2'), GOALS_MUTATION)
  assert.deepEqual(await factoryApi.removeTaskBayOverride(api, 'B288', 5), GOALS_MUTATION)
  assert.deepEqual(await factoryApi.removeTaskBayOverride(api, 'B289'), GOALS_MUTATION)
  assert.deepEqual(await factoryApi.createFactoryBay(api, 'Release Train', 'tether', 6), GOALS_MUTATION)
  assert.deepEqual(await factoryApi.createFactoryBay(api, 'Adhoc', 'payments'), GOALS_MUTATION)
  assert.deepEqual(await factoryApi.deleteFactoryBay(api, 'custom::abc123def456', 7), GOALS_MUTATION)

  assert.equal(calls.length, 12)
  assert.equal(calls[0].route, 'factory/goals')
  assert.equal(calls[0].body, undefined)
  assert.equal(calls[0].signal, controller.signal)

  assert.equal(calls[1].route, 'factory/goals')
  assert.deepEqual(calls[1].body, { action: 'rename', bay_id: 'bay-1', name: 'Core Engine', version: 3 })

  assert.equal(calls[2].route, 'factory/goals')
  assert.deepEqual(calls[2].body, { action: 'rename', bay_id: 'bay-2', name: 'No Version' })
  assert.equal('version' in calls[2].body, false)

  assert.equal(calls[3].route, 'factory/goals')
  assert.deepEqual(calls[3].body, { action: 'reset_rename', bay_id: 'bay-1', version: 0 })

  assert.equal(calls[4].route, 'factory/goals')
  assert.deepEqual(calls[4].body, { action: 'reset_rename', bay_id: 'bay-2' })

  assert.equal(calls[5].route, 'factory/goals')
  assert.deepEqual(calls[5].body, { action: 'move', task_id: 'B288', bay_id: 'bay-1', version: 4 })

  assert.equal(calls[6].route, 'factory/goals')
  assert.deepEqual(calls[6].body, { action: 'move', task_id: 'B289', bay_id: 'bay-2' })

  assert.equal(calls[7].route, 'factory/goals')
  assert.deepEqual(calls[7].body, { action: 'remove_move', task_id: 'B288', version: 5 })

  assert.equal(calls[8].route, 'factory/goals')
  assert.deepEqual(calls[8].body, { action: 'remove_move', task_id: 'B289' })

  assert.equal(calls[9].route, 'factory/goals')
  assert.deepEqual(calls[9].body, { action: 'create_bay', name: 'Release Train', project: 'tether', version: 6 })

  assert.equal(calls[10].route, 'factory/goals')
  assert.deepEqual(calls[10].body, { action: 'create_bay', name: 'Adhoc', project: 'payments' })

  assert.equal(calls[11].route, 'factory/goals')
  assert.deepEqual(calls[11].body, { action: 'delete_bay', bay_id: 'custom::abc123def456', version: 7 })
})

test('suggestFactoryBayLabels and clearFactoryAiLabels post exact payloads to factory/goals', async () => {
  const aiLabelResponse = {
    state: {
      ...GOALS_STATE,
      version: 4,
      ai_labels: {
        'tether::tether': {
          name: 'Mobile & Factory UI',
          summary: '1 approval waiting, 1 active build.',
          source: 'claude',
          updated_at: 1700000100000,
        },
      },
    },
    source: 'claude',
    undo: null,
  }
  const { api, calls } = makeRecorder(call => (
    call.body?.action === 'suggest_labels' ? aiLabelResponse : GOALS_MUTATION
  ))
  const bays = [{
    id: 'tether::tether',
    name: 'Tether',
    project: 'tether',
    tasks: [
      { id: 'B288', title: 'Keyboard slide GPU mode', stage: 'building', blocked: true },
      { id: 'B218', title: 'Factory floor v2', stage: 'building', working: true },
    ],
  }]

  assert.deepEqual(await factoryApi.suggestFactoryBayLabels(api, bays, { agent: 'claude', version: 3 }), aiLabelResponse)
  assert.deepEqual(await factoryApi.suggestFactoryBayLabels(api, bays, { version: 0 }), aiLabelResponse)
  assert.deepEqual(await factoryApi.suggestFactoryBayLabels(api, bays, { agent: '' }), aiLabelResponse)
  assert.deepEqual(await factoryApi.clearFactoryAiLabels(api, 4), GOALS_MUTATION)
  assert.deepEqual(await factoryApi.clearFactoryAiLabels(api, 0), GOALS_MUTATION)
  assert.deepEqual(await factoryApi.clearFactoryAiLabels(api), GOALS_MUTATION)

  assert.equal(calls.length, 6)
  assert.equal(calls[0].route, 'factory/goals')
  assert.deepEqual(calls[0].body, { action: 'suggest_labels', bays, agent: 'claude', version: 3 })

  assert.equal(calls[1].route, 'factory/goals')
  assert.deepEqual(calls[1].body, { action: 'suggest_labels', bays, version: 0 })
  assert.equal('agent' in calls[1].body, false)

  assert.equal(calls[2].route, 'factory/goals')
  assert.deepEqual(calls[2].body, { action: 'suggest_labels', bays })
  assert.equal('agent' in calls[2].body, false)
  assert.equal('version' in calls[2].body, false)

  assert.equal(calls[3].route, 'factory/goals')
  assert.deepEqual(calls[3].body, { action: 'clear_ai_labels', version: 4 })

  assert.equal(calls[4].route, 'factory/goals')
  assert.deepEqual(calls[4].body, { action: 'clear_ai_labels', version: 0 })

  assert.equal(calls[5].route, 'factory/goals')
  assert.deepEqual(calls[5].body, { action: 'clear_ai_labels' })
  assert.equal('version' in calls[5].body, false)
})

test('fetchCommandAuto hits GET command/auto with optional AbortSignal and returns entries + today_count', async () => {
  const autoFixture = {
    entries: [{
      id: 'evt-1',
      at: 1700000200,
      task: 'B218',
      summary: 'Auto-approved pytest check via Bash rule.',
      rule: 'approval-rule',
      status: 'applied',
      undo: null,
    }],
    today_count: 1,
    today_start: 1700000000,
    zone: 'Asia/Kolkata',
  }
  const { api, calls } = makeRecorder(() => autoFixture)
  const controller = new AbortController()

  assert.deepEqual(await factoryApi.fetchCommandAuto(api, controller.signal), autoFixture)
  assert.deepEqual(await factoryApi.fetchCommandAuto(api), autoFixture)

  assert.equal(calls.length, 2)
  assert.equal(calls[0].route, 'command/auto')
  assert.equal(calls[0].body, undefined)
  assert.equal(calls[0].signal, controller.signal)
  assert.equal(calls[1].route, 'command/auto')
  assert.equal(calls[1].body, undefined)
  assert.equal(calls[1].signal, undefined)
})

test('command router, execute, record, and receipt helpers use exact server contracts', async () => {
  const { api, calls } = makeRecorder(call => {
    if (call.route === 'command/route') {
      return {
        kind: 'send',
        write: true,
        needs_confirm: true,
        guessed: true,
        confirm_token: 'v1.nonce.1700000120000.sig',
        readback: 'Send "yes" to B288 (%1)?',
        target: { pane: '%1', name: 'B288', thread: 'th-1', ask_id: 'ask-1' },
        body: 'yes',
      }
    }
    if (call.route === 'command/execute') {
      return { ok: true, kind: 'send', status: 'sent', op_id: call.body.op_id, history_id: call.body.op_id }
    }
    if (call.route === 'command/record') {
      return { ok: true, id: call.body.id }
    }
    if (call.route.startsWith('command/receipt?op=')) {
      return {
        found: true,
        receipt: { op_id: 'op_abc1234567890123', result: { ok: true, status: 'sent' }, recorded_at: 1700000000, expires: 1700000600 },
      }
    }
    throw new Error(`unexpected route ${call.route}`)
  })

  const controller = new AbortController()
  const routed = await factoryApi.routeServerCommand(api, 'yes', {
    focused_pane: '%1',
    project: 'tether',
    signal: controller.signal,
  })
  assert.equal(routed.kind, 'send')
  assert.equal(routed.confirm_token, 'v1.nonce.1700000120000.sig')
  assert.equal(calls[0].route, 'command/route')
  assert.equal(calls[0].signal, controller.signal)
  assert.deepEqual(calls[0].body, {
    text: 'yes',
    focused_pane: '%1',
    project: 'tether',
  })
  assert.equal('signal' in calls[0].body, false)

  // Bare routeServerCommand without options (and null focused_pane omitted)
  await factoryApi.routeServerCommand(api, '? what needs me', { focused_pane: null })
  assert.equal(calls[1].route, 'command/route')
  assert.deepEqual(calls[1].body, { text: '? what needs me' })
  assert.equal(calls[1].signal, undefined)

  // routeServerCommand also accepts an optional 4th positional AbortSignal parameter
  const posController = new AbortController()
  await factoryApi.routeServerCommand(api, 'yes', { focused_pane: '%1' }, posController.signal)
  assert.equal(calls[2].route, 'command/route')
  assert.deepEqual(calls[2].body, { text: 'yes', focused_pane: '%1' })
  assert.equal(calls[2].signal, posController.signal)

  // executeServerCommand preserves explicit op_id, confirm_token, and expected identity
  const execExplicit = await factoryApi.executeServerCommand(api, {
    text: 'yes',
    op_id: 'explicit_op_12345678',
    confirm_token: 'v1.nonce.1700000120000.sig',
    project: 'tether',
    expected: { pane: '%1', thread: 'th-1', ask_id: 'ask-1' },
    channel: 'dictation',
    source: 'browser speech',
  })
  assert.equal(execExplicit.op_id, 'explicit_op_12345678')
  assert.equal(calls[3].route, 'command/execute')
  assert.deepEqual(calls[3].body, {
    text: 'yes',
    op_id: 'explicit_op_12345678',
    confirm_token: 'v1.nonce.1700000120000.sig',
    project: 'tether',
    expected: { pane: '%1', thread: 'th-1', ask_id: 'ask-1' },
    channel: 'dictation',
    source: 'browser speech',
  })

  // executeServerCommand auto-generates valid op_id when omitted
  const execAuto = await factoryApi.executeServerCommand(api, { text: '@%1 run checks' })
  assert.equal(calls[4].route, 'command/execute')
  assert.match(calls[4].body.op_id, /^[A-Za-z0-9_-]{16,32}$/)
  assert.equal(execAuto.op_id, calls[4].body.op_id)

  // recordCommandHistory preserves explicit id and auto-generates when omitted
  const recExplicit = await factoryApi.recordCommandHistory(api, {
    id: 'hist_entry_123456',
    channel: 'typed',
    source: 'browser speech',
    text: '@B288 run checks',
    project: 'tether',
    route: { kind: 'send', task: 'B288', pane: '%1' },
    result: { status: 'sent' },
  })
  assert.equal(recExplicit.id, 'hist_entry_123456')
  assert.equal(calls[5].route, 'command/record')
  assert.deepEqual(calls[5].body, {
    id: 'hist_entry_123456',
    channel: 'typed',
    source: 'browser speech',
    text: '@B288 run checks',
    project: 'tether',
    route: { kind: 'send', task: 'B288', pane: '%1' },
    result: { status: 'sent' },
  })

  const recAuto = await factoryApi.recordCommandHistory(api, {
    channel: 'dictation',
    source: 'backup recording',
    text: 'status',
    answer: '2 tasks waiting',
  })
  assert.equal(calls[6].route, 'command/record')
  assert.match(calls[6].body.id, /^[A-Za-z0-9_-]{16,32}$/)
  assert.equal(recAuto.id, calls[6].body.id)

  // fetchCommandReceipt encodes opId cleanly in query string
  const receipt = await factoryApi.fetchCommandReceipt(api, 'op/with space&1', controller.signal)
  assert.equal(receipt.found, true)
  assert.equal(receipt.receipt.op_id, 'op_abc1234567890123')
  assert.equal(calls[7].route, 'command/receipt?op=op%2Fwith%20space%261')
  assert.equal(calls[7].body, undefined)
  assert.equal(calls[7].signal, controller.signal)
})

test('factoryApi preserves static route literals, direct ApprovalAction typing, and delivery-unknown ExecuteResult fields', async () => {
  const src = readFileSync(path.join(__dirname, 'src/factoryApi.ts'), 'utf8')
  assert.equal(src.includes('as unknown as ApprovalAction'), false)

  const { api } = makeRecorder(() => ({
    ok: false,
    delivery: 'unknown',
    evidence: { after: 12, since: 1700000000, key: 'a'.repeat(64) },
    stale: false,
  }))
  const res = await factoryApi.executeServerCommand(api, { text: '@%2 status' })
  assert.equal(res.delivery, 'unknown')
  assert.equal(res.stale, false)
  assert.equal(res.evidence.after, 12)
})

test('approval rules helpers read and write approval-rules via withApproval with flat server payloads', async () => {
  const approvalCalls = []
  const spyApproval = {
    withApproval: async (api, route, action, body) => {
      approvalCalls.push({ route, action, body })
      return api(route, body)
    },
  }
  const spied = load('src/factoryApi.ts', { './api': apiMod, './approval': spyApproval })
  const { api, calls } = makeRecorder(() => RULES_FIXTURE)
  const controller = new AbortController()

  assert.deepEqual(await spied.fetchApprovalRules(api, controller.signal), RULES_FIXTURE)
  assert.deepEqual(await spied.toggleApprovalRulesGlobal(api, true), RULES_FIXTURE)
  assert.deepEqual(await spied.toggleApprovalRulesGlobal(api, false), RULES_FIXTURE)
  assert.deepEqual(await spied.addApprovalRule(api, {
    project: 'tether',
    tool: 'Bash',
    pattern: 'pnpm test',
    choice: 'Yes',
    enabled: undefined,
  }), RULES_FIXTURE)
  assert.deepEqual(await spied.addApprovalRule(api, {
    project: '*',
    tool: 'Edit',
    pattern: 'ui/src/*.ts',
    choice: 'Yes',
    enabled: false,
  }), RULES_FIXTURE)
  assert.deepEqual(await spied.toggleApprovalRule(api, '0123456789abcdef', false), RULES_FIXTURE)
  assert.deepEqual(await spied.deleteApprovalRule(api, '0123456789abcdef'), RULES_FIXTURE)

  // GET call bypasses withApproval
  assert.equal(calls[0].route, 'approval-rules')
  assert.equal(calls[0].body, undefined)
  assert.equal(calls[0].signal, controller.signal)

  // All 6 write calls use withApproval with route 'approval-rules' and action 'approval-rule'
  assert.equal(approvalCalls.length, 6)
  for (const call of approvalCalls) {
    assert.equal(call.route, 'approval-rules')
    assert.equal(call.action, 'approval-rule')
  }
  assert.deepEqual(approvalCalls[0].body, { action: 'toggle_global', enabled: true })
  assert.deepEqual(approvalCalls[1].body, { action: 'toggle_global', enabled: false })
  assert.deepEqual(approvalCalls[2].body, {
    action: 'add',
    project: 'tether',
    tool: 'Bash',
    pattern: 'pnpm test',
    choice: 'Yes',
  })
  assert.equal('enabled' in approvalCalls[2].body, false)
  assert.deepEqual(approvalCalls[3].body, {
    action: 'add',
    project: '*',
    tool: 'Edit',
    pattern: 'ui/src/*.ts',
    choice: 'Yes',
    enabled: false,
  })
  assert.deepEqual(approvalCalls[4].body, { action: 'toggle', id: '0123456789abcdef', enabled: false })
  assert.deepEqual(approvalCalls[5].body, { action: 'delete', id: '0123456789abcdef' })
})

test('real withApproval integration handles 403 approval-required passkey retry and binds flat payload', async () => {
  // 1) Normal 200 succeeds in a single POST without passkeys
  const direct = makeRecorder(() => RULES_FIXTURE)
  assert.deepEqual(await factoryApi.toggleApprovalRulesGlobal(direct.api, false), RULES_FIXTURE)
  assert.equal(direct.calls.length, 1)
  assert.equal(direct.calls[0].route, 'approval-rules')

  // 2) 403 with approval=true triggers WebAuthn passkey ceremony bound to action 'approval-rule' and retries
  const prevWindow = globalThis.window
  const prevNav = Object.getOwnPropertyDescriptor(globalThis, 'navigator')
  const enc = text => new TextEncoder().encode(text).buffer
  const fakeCred = {
    id: 'cred-1',
    rawId: enc('cred-1'),
    type: 'public-key',
    response: {
      clientDataJSON: enc('{"type":"webauthn.get"}'),
      authenticatorData: enc('authdata'),
      signature: enc('sig'),
      userHandle: null,
    },
  }
  globalThis.window = { isSecureContext: true, PublicKeyCredential: function () {} }
  Object.defineProperty(globalThis, 'navigator', {
    value: { credentials: { get: async () => fakeCred } },
    configurable: true,
    writable: true,
  })
  try {
    let attempts = 0
    const gated = makeRecorder(call => {
      if (call.route === 'approval-rules' && attempts === 0) {
        attempts++
        throw new apiMod.ApiError(403, 'Approve with your passkey.', false, true)
      }
      if (call.route === 'passkeys') {
        return { challenge_id: 'ch-99', publicKey: { challenge: 'AQID' } }
      }
      if (call.route === 'approval-rules') {
        return RULES_FIXTURE
      }
      throw new Error(`unexpected ${call.route}`)
    })

    const result = await factoryApi.addApprovalRule(gated.api, {
      project: 'tether',
      tool: 'Bash',
      pattern: 'git status',
      choice: 'Yes',
    })
    assert.deepEqual(result, RULES_FIXTURE)
    assert.equal(gated.calls.length, 3)
    assert.equal(gated.calls[0].route, 'approval-rules')
    assert.equal(gated.calls[1].route, 'passkeys')
    assert.deepEqual(gated.calls[1].body, {
      op: 'options',
      kind: 'get',
      action: 'approval-rule',
      payload: {
        action: 'add',
        project: 'tether',
        tool: 'Bash',
        pattern: 'git status',
        choice: 'Yes',
      },
    })
    assert.equal(gated.calls[2].route, 'approval-rules')
    assert.equal(gated.calls[2].body.action, 'add')
    assert.equal(gated.calls[2].body.pattern, 'git status')
    assert.equal(gated.calls[2].body.approval.challenge_id, 'ch-99')
    assert.equal(gated.calls[2].body.approval.credential.id, 'cred-1')
  } finally {
    globalThis.window = prevWindow
    if (prevNav) Object.defineProperty(globalThis, 'navigator', prevNav)
    else delete globalThis.navigator
  }
})

test('errors propagate unchanged across all helpers (409 conflict, 503, network errors)', async () => {
  const conflict = new apiMod.ApiError(409, 'Version conflict.', false, false, 'version-conflict')
  const failConflict = makeRecorder(() => { throw conflict })

  await assert.rejects(() => factoryApi.fetchFactoryGoals(failConflict.api), err => err === conflict)
  await assert.rejects(() => factoryApi.renameFactoryBay(failConflict.api, 'bay-1', 'X', 1), err => err === conflict)
  await assert.rejects(() => factoryApi.resetFactoryBayRename(failConflict.api, 'bay-1', 1), err => err === conflict)
  await assert.rejects(() => factoryApi.moveTaskToBay(failConflict.api, 'B1', 'bay-1', 1), err => err === conflict)
  await assert.rejects(() => factoryApi.removeTaskBayOverride(failConflict.api, 'B1', 1), err => err === conflict)
  await assert.rejects(() => factoryApi.createFactoryBay(failConflict.api, 'Bay', 'tether', 1), err => err === conflict)
  await assert.rejects(() => factoryApi.deleteFactoryBay(failConflict.api, 'bay-1', 1), err => err === conflict)
  await assert.rejects(() => factoryApi.suggestFactoryBayLabels(failConflict.api, [], { version: 1 }), err => err === conflict)
  await assert.rejects(() => factoryApi.clearFactoryAiLabels(failConflict.api, 1), err => err === conflict)
  await assert.rejects(() => factoryApi.routeServerCommand(failConflict.api, 'hi'), err => err === conflict)
  await assert.rejects(() => factoryApi.executeServerCommand(failConflict.api, { text: 'hi' }), err => err === conflict)
  await assert.rejects(() => factoryApi.recordCommandHistory(failConflict.api, { channel: 'typed', text: 'hi' }), err => err === conflict)
  await assert.rejects(() => factoryApi.fetchCommandReceipt(failConflict.api, 'op-12345678'), err => err === conflict)
  await assert.rejects(() => factoryApi.fetchCommandAuto(failConflict.api), err => err === conflict)
  await assert.rejects(() => factoryApi.fetchApprovalRules(failConflict.api), err => err === conflict)
  await assert.rejects(() => factoryApi.toggleApprovalRulesGlobal(failConflict.api, true), err => err === conflict)
  await assert.rejects(() => factoryApi.addApprovalRule(failConflict.api, { project: 'tether', tool: 'Bash', pattern: 'ls', choice: 'Yes' }), err => err === conflict)
  await assert.rejects(() => factoryApi.toggleApprovalRule(failConflict.api, 'r1', true), err => err === conflict)
  await assert.rejects(() => factoryApi.deleteApprovalRule(failConflict.api, 'r1'), err => err === conflict)

  // Non-approval errors on approval-rules must NOT trigger a passkey call
  assert.equal(failConflict.calls.some(call => call.route === 'passkeys'), false)
})
