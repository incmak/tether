const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

function load(file, mocks = {}) {
  const source = ts.transpileModule(readFileSync(file, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText
  const exportsObj = {}
  const customRequire = id => (id in mocks ? mocks[id] : require(id))
  runInNewContext(source, { exports: exportsObj, require: customRequire, Intl, Date, Number, Set, RegExp })
  return exportsObj
}

const spendLimits = load('src/spendLimits.ts')
const model = load('src/agentsRolesModel.ts', { './spendLimits': spendLimits })
const settingsIndex = load('src/settingsIndex.ts', { 'lucide-react': new Proxy({}, { get: () => () => null }) })

const catalog = {
  at: 1700000000,
  agents: [
    {
      id: 'claude',
      name: 'Claude Code',
      installed: true,
      signins: [
        {
          id: 'plan',
          name: 'Claude plan',
          paid: false,
          current: true,
          status: 'ready',
          hint: null,
          account: { plan: 'Max' },
          used_up_until: null,
          loading: false,
          default_model: 'claude-opus-4-6',
          models: [
            { id: 'claude-opus-4-6', name: 'Opus 4.6', efforts: ['low', 'medium', 'high', 'max'], launch: {}, access: 'ok', used_up_until: null },
          ],
        },
      ],
    },
    {
      id: 'codex',
      name: 'Codex',
      installed: true,
      signins: [
        {
          id: 'plan',
          name: 'ChatGPT plan',
          paid: false,
          current: true,
          status: 'ready',
          hint: null,
          account: { plan: 'Pro' },
          used_up_until: null,
          loading: false,
          default_model: 'gpt-5.4',
          models: [
            { id: 'gpt-5.4', name: 'GPT-5.4', efforts: ['low', 'medium', 'high', 'xhigh'], launch: {}, access: 'ok', used_up_until: null },
          ],
        },
        {
          id: 'foundry',
          name: 'Azure Foundry',
          paid: true,
          current: false,
          status: 'not-set-up',
          hint: 'Add a Foundry profile in Plan usage.',
          account: null,
          used_up_until: null,
          loading: false,
          default_model: null,
          models: [],
        },
      ],
    },
    {
      id: 'antigravity',
      name: 'Antigravity',
      installed: true,
      signins: [
        {
          id: 'google',
          name: 'Google account',
          paid: false,
          current: true,
          status: 'ready',
          hint: null,
          account: { plan: 'Google AI Ultra' },
          used_up_until: null,
          loading: false,
          default_model: 'gemini-4-neon',
          models: [
            { id: 'gemini-4-neon', name: 'Gemini 4 Neon', efforts: ['low', 'medium', 'high', 'xhigh'], launch: {}, access: 'ok', used_up_until: null },
            { id: 'gemini-4-hydrogen', name: 'Gemini 4 Hydrogen', efforts: ['low', 'medium', 'high'], launch: {}, access: 'ok', used_up_until: null },
          ],
        },
        {
          id: 'vertex',
          name: 'Vertex AI',
          paid: true,
          current: false,
          status: 'ready',
          hint: null,
          account: null,
          used_up_until: null,
          loading: false,
          default_model: 'gemini-4-neon',
          models: [
            { id: 'gemini-4-neon', name: 'Gemini 4 Neon', efforts: ['low', 'medium', 'high', 'xhigh'], launch: {}, access: 'ok', used_up_until: null },
            { id: 'gemini-4-hydrogen', name: 'Gemini 4 Hydrogen', efforts: ['low', 'medium', 'high'], launch: {}, access: 'ok', used_up_until: null },
          ],
        },
        {
          id: 'gemini-key',
          name: 'Gemini API key',
          paid: true,
          current: false,
          status: 'not-set-up',
          hint: 'Add a key in Plan usage.',
          account: null,
          used_up_until: null,
          loading: false,
          default_model: null,
          models: [],
        },
      ],
    },
  ],
}

const rolesState = {
  roles: {},
  routes: {},
  agents: {
    'new-tabs': ['last', 'claude', 'codex', 'antigravity'],
    lane: ['codex', 'antigravity'],
    test: ['same', 'claude', 'codex', 'antigravity'],
    background: ['auto', 'none', 'claude', 'codex'],
    advisor: ['none', 'claude', 'codex', 'antigravity'],
    second: ['none', 'claude', 'codex', 'antigravity'],
    critical: ['auto', 'none', 'claude', 'codex', 'antigravity'],
    normal: ['auto', 'none', 'claude', 'codex', 'antigravity'],
    light: ['auto', 'none', 'claude', 'codex', 'antigravity'],
  },
  disabled_agents: {
    background: {
      antigravity: 'Gemini for background jobs needs a safe headless mode; not yet available',
    },
  },
  paid_signins: ['antigravity:vertex', 'antigravity:gemini-key', 'codex:foundry'],
  limit_enforced: true,
  carried_over: [],
  spend: {
    'antigravity:vertex': { route: 'antigravity:vertex', usd: 2.1, limit: true, limit_usd: 10, paused: false, unpriced_tokens: 0, day: '2026-12-11', by_role: {} },
  },
}

const plain = value => JSON.parse(JSON.stringify(value))
const roleById = id => model.ROLE_DEFS.find(item => item.id === id)

// 1. All 9 roles and 6 named implementer lane levels exist.
assert.equal(model.ROLE_DEFS.length, 9)
assert.deepEqual(plain(model.ROLE_GROUPS), ['Doing the work', 'Before they ask you', 'After they finish'])
assert.deepEqual(plain(model.LANE_LEVEL_NAMES), ['Off', 'Review only', 'Assist', 'Split', 'Implementer first', 'Implementer does all'])

// 2. Supported agents follow server rolesState.agents (lane takes Codex and Antigravity; background keeps Claude/Codex and shows Antigravity disabled).
assert.deepEqual(plain(model.supportedAgentIds('lane', rolesState, catalog)), ['codex', 'antigravity'])
assert.deepEqual(plain(model.supportedAgentIds('lane', null, catalog)), ['codex', 'antigravity'])
assert.deepEqual(plain(model.supportedAgentIds('critical', rolesState, catalog)), ['claude', 'codex', 'antigravity'])
assert.deepEqual(plain(model.supportedAgentIds('advisor', rolesState, catalog)), ['claude', 'codex', 'antigravity'])
assert.deepEqual(plain(model.supportedAgentIds('background', rolesState, catalog)), ['claude', 'codex'])
assert.deepEqual(plain(model.sheetAgentIds('background', rolesState, catalog)), ['claude', 'codex', 'antigravity'])
assert.equal(
  model.roleAgentDisabledReason('background', 'antigravity', rolesState),
  'Gemini for background jobs needs a safe headless mode; not yet available',
)
assert.equal(model.roleAgentDisabledReason('advisor', 'antigravity', rolesState), null)

// 3. Antigravity summaries and chips across Google, Vertex (paid/paused/no-cap/paid-off on test; blocked on critical/advisor), and unconfigured Gemini key.
const agyGoogle = { agent: 'antigravity', signin: 'google', model: 'gemini-4-neon', effort: 'high', paid: false }
assert.equal(model.roleSummary(roleById('critical'), agyGoogle, catalog), 'Antigravity · Google account · Gemini 4 Neon · high effort')
assert.equal(model.roleChip(roleById('critical'), agyGoogle, catalog, rolesState), null)

// Paid sign-ins are blocked on reviewer tiers, and Vertex is blocked on non-test roles.
assert(model.roleSigninDisabledReason('critical', 'antigravity', 'vertex', rolesState))
assert(model.roleSigninDisabledReason('critical', 'antigravity', 'gemini-key', rolesState))
assert(model.roleSigninDisabledReason('critical', 'codex', 'foundry', rolesState))
assert(model.roleSigninDisabledReason('advisor', 'antigravity', 'vertex', rolesState))
assert(model.roleSigninDisabledReason('new-tabs', 'antigravity', 'vertex', rolesState))
assert.equal(model.roleSigninDisabledReason('test', 'antigravity', 'vertex', rolesState), null)
assert.equal(model.roleSigninDisabledReason('advisor', 'codex', 'foundry', rolesState), null)

const agyVertexAuto = { agent: 'antigravity', signin: 'vertex', model: 'auto', effort: 'medium', paid: true }
assert.equal(model.roleSummary(roleById('test'), agyVertexAuto, catalog), 'Antigravity · Vertex AI · Auto model (now Gemini 4 Neon) · medium effort')
assert.deepEqual(plain(model.roleChip(roleById('test'), agyVertexAuto, catalog, rolesState)), { tone: 'paid', text: 'Paid · pay per use' })
assert.equal(model.roleChip(roleById('critical'), agyVertexAuto, catalog, rolesState).tone, 'error')

const agyVertexOff = { ...agyVertexAuto, paid: false }
assert.deepEqual(plain(model.roleChip(roleById('test'), agyVertexOff, catalog, rolesState)), { tone: 'warn', text: 'Paid switch is off for this role' })

const pausedRolesState = {
  ...rolesState,
  spend: { 'antigravity:vertex': { ...rolesState.spend['antigravity:vertex'], usd: 10.5, paused: true } },
}
assert.equal(model.roleChip(roleById('test'), agyVertexAuto, catalog, pausedRolesState).tone, 'error')

const agyKey = { agent: 'antigravity', signin: 'gemini-key', model: 'auto', effort: 'auto', paid: false }
assert.deepEqual(plain(model.roleChip(roleById('test'), agyKey, catalog, rolesState)), { tone: 'error', text: 'Not set up. Pick another sign-in.' })

// 4. Used-up Google quota shows warn chip with "Until then: Auto."
const usedUpCatalog = structuredClone(catalog)
usedUpCatalog.agents[2].signins[0].status = 'used-up'
usedUpCatalog.agents[2].signins[0].used_up_until = 1797000000
const usedChip = model.roleChip(roleById('advisor'), agyGoogle, usedUpCatalog, rolesState)
assert.equal(usedChip.tone, 'warn')
assert(usedChip.text.includes('Quota used up'))
assert(usedChip.text.includes('Until then: Auto.'))

// 5. Background jobs summaries cover Local only, Auto, Claude, and Codex.
assert.equal(model.roleSummary(roleById('background'), { agent: 'none', signin: 'auto', model: 'auto', effort: 'auto', paid: false }, catalog), 'Local only: simple local rules; AI tab briefs are off')
assert.equal(model.roleSummary(roleById('background'), { agent: 'claude', signin: 'auto', model: 'auto', effort: 'auto', paid: false }, catalog), 'Claude Code · Claude Haiku')
assert.equal(model.roleSummary(roleById('background'), { agent: 'codex', signin: 'auto', model: 'auto', effort: 'auto', paid: false }, catalog), 'Codex · ChatGPT plan · low effort')

// 6. Passkey trigger raisesRolePaid.
assert.equal(model.raisesRolePaid({ agent: 'antigravity', signin: 'vertex', model: 'auto', effort: 'auto', paid: true }, { agent: 'antigravity', signin: 'vertex', model: 'auto', effort: 'auto', paid: false }), true)
assert.equal(model.raisesRolePaid({ agent: 'antigravity', signin: 'vertex', model: 'auto', effort: 'auto', paid: true }, { agent: 'antigravity', signin: 'vertex', model: 'auto', effort: 'auto', paid: true }), false)
assert.equal(model.raisesRolePaid({ agent: 'antigravity', signin: 'gemini-key', model: 'auto', effort: 'auto', paid: true }, { agent: 'antigravity', signin: 'vertex', model: 'auto', effort: 'auto', paid: true }), true)
assert.equal(model.raisesRolePaid({ agent: 'antigravity', signin: 'vertex', model: 'auto', effort: 'auto', paid: false }, { agent: 'antigravity', signin: 'vertex', model: 'auto', effort: 'auto', paid: true }), false)

// 7. normalizeChoiceForSave matches exact backend validation rules (server/roles.py + server/advisor.py).
assert.deepEqual(
  plain(model.normalizeChoiceForSave('advisor', { agent: 'none', signin: 'google', model: 'auto', effort: 'high', paid: true })),
  { agent: 'none', signin: 'auto', model: 'latest', effort: 'auto', paid: false },
)
assert.deepEqual(
  plain(model.normalizeChoiceForSave('critical', { agent: 'none', signin: 'google', model: 'latest', effort: 'high', paid: true })),
  { agent: 'none', signin: 'auto', model: 'auto', effort: 'auto', paid: false },
)
assert.deepEqual(
  plain(model.normalizeChoiceForSave('advisor', { agent: 'claude', signin: 'plan', model: 'auto', effort: 'high', paid: false })),
  { agent: 'claude', signin: 'plan', model: 'latest', effort: 'high', paid: false },
)
assert.deepEqual(
  plain(model.normalizeChoiceForSave('advisor', { agent: 'antigravity', signin: 'google', model: 'auto', effort: 'high', paid: false })),
  { agent: 'antigravity', signin: 'google', model: 'auto', effort: 'high', paid: false },
)
assert.deepEqual(
  plain(model.normalizeChoiceForSave('lane', { agent: 'codex', signin: 'plan', model: 'auto', effort: 'auto', paid: false, fast: true, level: 3 })),
  { agent: 'codex', signin: 'plan', model: 'auto', effort: 'auto', paid: false, fast: true },
)
assert.deepEqual(
  plain(model.normalizeChoiceForSave('background', { agent: 'codex', signin: 'foundry', model: 'gpt-5.4', effort: 'high', paid: true })),
  { agent: 'codex', signin: 'auto', model: 'auto', effort: 'auto', paid: false },
)

// 7b. A partial answer from the server is a load error, not a crash (CI 2026-12-11: `{}` crashed Settings).
assert.throws(() => model.checkRolesState({}), /incomplete roles list/)
assert.throws(() => model.checkRolesState(null), /incomplete roles list/)
const fullRoles = { ...rolesState, roles: Object.fromEntries(model.ROLE_DEFS.map(role => [role.id, { agent: 'auto', signin: 'auto', model: 'auto', effort: 'auto', paid: false }])) }
assert.equal(model.checkRolesState(fullRoles), fullRoles)
const { advisor: _dropped, ...withoutAdvisor } = fullRoles.roles
assert.throws(() => model.checkRolesState({ ...fullRoles, roles: withoutAdvisor }), /incomplete roles list/)
assert.throws(() => model.checkAgentCatalog({}), /incomplete agent list/)
assert.equal(model.checkAgentCatalog(catalog), catalog)

// 8. Settings index has "Agents & roles" and search aliases from REPORT.md section 6 match.
const helpersGroup = settingsIndex.SETTINGS_GROUPS.find(item => item.id === 'helpers')
assert.equal(helpersGroup.title, 'Agents & roles')
const settingsSource = readFileSync('src/Settings.tsx', 'utf8')
const entryMatch = settingsSource.match(/item\('agents-roles', 'helpers', '([^']+)', '([^']+)'/)
assert(entryMatch, 'agents-roles item present in Settings.tsx')
const agentsRolesItem = { id: 'agents-roles', group: 'helpers', title: entryMatch[1], keywords: entryMatch[2] }
for (const alias of ['codex level', 'codex helper', 'second opinion', 'main ai model', 'claude advisor', 'background jobs', 'implementer lane', 'second advisor', 'antigravity', 'vertex']) {
  assert(settingsIndex.matchesSetting(agentsRolesItem, alias), `search alias "${alias}" matches Agents & roles`)
}

console.log('Agents & roles model and search aliases: all checks pass')
