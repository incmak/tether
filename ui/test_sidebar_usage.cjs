const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

const source = ts.transpileModule(readFileSync('src/usage.ts', 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText

const stubs = {
  react: { useCallback: fn => fn, useEffect: () => {}, useSyncExternalStore: (_, get) => get() },
  './hooks': { usePolling: () => ({ data: undefined, refresh: async () => {}, loading: false, error: '' }) },
  './zone': { fmtDate: () => '', fmtTime: () => '', sameDay: () => false, validDateMs: () => false },
}

const output = {}
runInNewContext(source, {
  exports: output,
  require: id => stubs[id] ?? require(id),
})

const {
  normalizeUsageData,
  sidebarUsageRows,
  visibleSidebarUsageRows,
  toggleSidebarUsageRow,
  planUsageMeters,
  percentLeft,
  percentUsed,
} = output

const fullUsage = normalizeUsageData({
  claude: {
    reported_at: 1000,
    windows: [
      { label: '7d', name: 'Current week (all models)', percent: 42, resets_at: 2000, period: 'weekly' },
      { label: '7d Fable', name: 'Current week (Fable)', percent: 18, resets_at: 2000, period: 'weekly_scoped' },
    ],
  },
  codex: {
    reported_at: 1000,
    windows: [
      { label: '7d', name: 'Weekly limit', percent: 65, resets_at: 2000, period: 'weekly' },
    ],
  },
  gemini: {
    reported_at: 1000,
    windows: [
      { label: '7d', name: 'Weekly limit', percent: 30, resets_at: 2000, period: 'weekly' },
      { label: '5h', name: '5h limit', percent: 75, resets_at: 1500, period: 'five_hour' },
    ],
  },
})

const rows = sidebarUsageRows(fullUsage)
const plain = value => JSON.parse(JSON.stringify(value))
assert.deepEqual(
  plain(rows.map(row => [row.id, row.label])),
  [
    ['claude:7d', 'Claude Week'],
    ['claude:7d Fable', 'Claude Fable'],
    ['codex:7d', 'Codex Week'],
    ['gemini:7d', 'Gemini Week'],
    ['gemini:5h', 'Gemini 5h'],
  ],
  'all reported rows appear in agent order with short sidebar labels',
)

// Default: every row on.
assert.deepEqual(
  plain(visibleSidebarUsageRows(fullUsage).map(row => row.id)),
  ['claude:7d', 'claude:7d Fable', 'codex:7d', 'gemini:7d', 'gemini:5h'],
)
assert.deepEqual(
  plain(visibleSidebarUsageRows(fullUsage, []).map(row => row.id)),
  ['claude:7d', 'claude:7d Fable', 'codex:7d', 'gemini:7d', 'gemini:5h'],
)

// Turning Fable and Gemini 5h off keeps the remaining rows in order.
let hidden = toggleSidebarUsageRow([], 'claude:7d Fable', false)
hidden = toggleSidebarUsageRow(hidden, 'gemini:5h', false)
hidden = toggleSidebarUsageRow(hidden, 'claude:7d Fable', false)
assert.deepEqual(plain(hidden), ['gemini:5h', 'claude:7d Fable'], 'toggling off does not duplicate ids')
assert.deepEqual(
  plain(visibleSidebarUsageRows(fullUsage, hidden).map(row => row.label)),
  ['Claude Week', 'Codex Week', 'Gemini Week'],
)

// Turning Fable back on restores it.
hidden = toggleSidebarUsageRow(hidden, 'claude:7d Fable', true)
assert.deepEqual(plain(hidden), ['gemini:5h'])
assert.deepEqual(
  plain(visibleSidebarUsageRows(fullUsage, hidden).map(row => row.label)),
  ['Claude Week', 'Claude Fable', 'Codex Week', 'Gemini Week'],
)

// Turning every row off leaves zero visible rows (meter block hides).
const allOff = plain(rows.map(row => row.id))
assert.deepEqual(plain(visibleSidebarUsageRows(fullUsage, allOff)), [])

// A new window appearing later shows by default even when older rows were hidden.
const withNewWindow = normalizeUsageData({
  ...fullUsage,
  codex: {
    reported_at: 1100,
    windows: [
      ...fullUsage.codex.windows,
      { label: '5h', name: '5h limit', percent: 12, resets_at: 1600, period: 'five_hour' },
    ],
  },
})
assert.deepEqual(
  plain(visibleSidebarUsageRows(withNewWindow, allOff).map(row => [row.id, row.label])),
  [['codex:5h', 'Codex 5h']],
)

// Missing or null gemini report produces no gemini rows.
const noGemini = normalizeUsageData({ claude: fullUsage.claude, codex: null, gemini: null })
assert.equal(noGemini.gemini, null)
assert.deepEqual(plain(sidebarUsageRows(noGemini).map(row => row.id)), ['claude:7d', 'claude:7d Fable'])

// Both rails draw planUsageMeters: it includes Gemini and follows the hidden rows.
const railAll = planUsageMeters(fullUsage, 1050)
assert.deepEqual(
  plain(railAll.map(meter => [meter.id, meter.name, meter.used])),
  [['claude', 'Claude', 42], ['codex', 'Codex', 65], ['gemini', 'Gemini', 75]],
)

// Hiding Gemini 5h switches Gemini's rail figure to Gemini Week (30%).
const railNo5h = planUsageMeters(fullUsage, 1050, ['gemini:5h'])
assert.deepEqual(
  plain(railNo5h.map(meter => [meter.id, meter.used])),
  [['claude', 42], ['codex', 65], ['gemini', 30]],
)
assert(!railNo5h[2].label.includes('5h limit'), 'hidden window is omitted from rail tooltip label')

// Hiding both Gemini rows removes Gemini from the desktop rail.
const railNoGemini = planUsageMeters(fullUsage, 1050, ['gemini:7d', 'gemini:5h'])
assert.deepEqual(plain(railNoGemini.map(meter => meter.id)), ['claude', 'codex'])

// Hiding every row empties the rails.
assert.deepEqual(plain(planUsageMeters(fullUsage, 1050, allOff)), [])

// A window whose reset has passed gives no figure: the rail takes the next one, and a dash (null) when none is left.
const [afterReset] = planUsageMeters({ claude: null, codex: null, gemini: fullUsage.gemini }, 1600)
assert.deepEqual([afterReset.used, afterReset.tone], [30, 'normal'])
assert(afterReset.label.includes('5h limit has reset, waiting for a new figure.'))
const [allReset] = planUsageMeters({ claude: fullUsage.claude, codex: null }, 2000)
assert.deepEqual([allReset.used, allReset.tone], [null, 'stale'])
assert(!allReset.label.includes('% used'))

// Codex prints "{100 - used:.0}% left" and Rust rounds a tie to even. A Codex row's used figure must equal 100 minus
// that left figure, so the sidebar and a Codex footer agree on every value, ties included.
for (const [used, left] of [[8.5, 92], [9.4, 91], [9.5, 90], [9.6, 90], [10.5, 90], [12.5, 88], [0, 100], [99.5, 0], [100.5, 0], [-1, 100]]) {
  assert.equal(percentLeft(used, 'codex'), left, `Codex ${used}% used reads ${left}% left`)
  assert.equal(percentUsed(used, 'codex'), 100 - left, `Codex ${used}% used shows ${100 - left}% in the sidebar`)
}
// Claude, Gemini and callers without an agent keep the earlier Math.round, ties up.
for (const agent of ['claude', 'gemini', undefined]) {
  for (const [used, left] of [[8.5, 92], [9.5, 91], [10.5, 90], [12.5, 88], [9.4, 91], [9.6, 90]]) {
    assert.equal(percentLeft(used, agent), left, `${agent} ${used}% used reads ${left}% left`)
  }
}
// The rail and its label use the Codex rounding for the Codex figure only.
const tie = normalizeUsageData({
  claude: { reported_at: 1000, windows: [{ label: '7d', percent: 9.5, resets_at: null, period: 'weekly' }] },
  codex: { reported_at: 1000, windows: [{ label: '7d', percent: 9.5, resets_at: null, period: 'weekly' }] },
})
assert.deepEqual(plain(planUsageMeters(tie, 1050).map(meter => [meter.id, meter.used])), [['claude', 9], ['codex', 10]])
assert(planUsageMeters(tie, 1050)[1].label.includes('10% used, 90% left'))

console.log('Sidebar and rail usage filter: Gemini rows, defaults, hide-all and new-window visibility pass')
