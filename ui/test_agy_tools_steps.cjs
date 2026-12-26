// Antigravity tool summary labels/kinds, step list sanitization, and StatusStack autoOpen behavior (B1509).
const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const path = require('node:path')
const ts = require('typescript')

const ROOT = __dirname
const compile = text => ts.transpileModule(text, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
}).outputText

function load(file, mocks = {}) {
  const exports = {}
  runInNewContext(compile(readFileSync(path.join(ROOT, 'src', file), 'utf8')), {
    exports,
    require: name => {
      if (name in mocks) return mocks[name]
      return new Proxy({}, { get: (_, key) => key })
    },
    window: { innerHeight: 800 },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    requestAnimationFrame: () => 0,
    cancelAnimationFrame() {},
  })
  return exports
}

// 1. toolSummary: agy tool kinds, display labels, and group headlines.
const summary = load('toolSummary.ts')
assert.equal(summary.toolKind('read_file'), 'read')
assert.equal(summary.toolKind('edit_file'), 'edit')
assert.equal(summary.toolKind('write_file'), 'edit')
assert.equal(summary.toolKind('run_command'), 'command')
assert.equal(summary.toolKind('search_web'), 'web')
assert.equal(summary.toolKind('update_steps'), 'plan')
assert.equal(summary.toolKind('manage_task'), 'other')
assert.equal(summary.toolKind('invoke_subagent'), 'agent')
assert.equal(summary.toolKind('call_mcp_tool'), 'other')

assert.equal(summary.toolLabel('read_file'), 'Read')
assert.equal(summary.toolLabel('edit_file'), 'Edit')
assert.equal(summary.toolLabel('write_file'), 'Write')
assert.equal(summary.toolLabel('run_command'), 'Run')
assert.equal(summary.toolLabel('search_web'), 'Web search')
assert.equal(summary.toolLabel('update_steps'), 'Update steps')
assert.equal(summary.toolLabel('call_mcp_tool'), 'MCP')
assert.equal(summary.toolLabel('Bash'), 'Bash')

for (const [name, kind, label] of [
  ['TaskStop', 'other', 'TaskStop'],
  ['ListAgents', 'other', 'ListAgents'],
  ['TaskUpdate', 'plan', 'TaskUpdate'],
  ['write_stdin', 'command', 'Type into a command'],
  ['mcp__claude_ai_Google_Drive__read_file_content', 'other', 'Drive: read file content'],
]) assert.deepEqual([summary.toolKind(name), summary.toolLabel(name)], [kind, label])

assert.equal(summary.toolHeadline([{ id: '1.t0', name: 'wait', title: '', is_error: false, status: 'complete' }]), 'Waited for a script')
assert.equal(summary.toolHeadline([
  { id: '1.t0', name: 'update_steps', title: '1/4 steps', is_error: false, status: 'complete' },
]), 'Updated the plan')
assert.equal(summary.toolHeadline([
  { id: '1.t1', name: 'read_file', title: 'src/greet.py', is_error: false, status: 'complete' },
]), 'Read greet.py')
assert.equal(summary.toolHeadline([
  { id: '1.t1', name: 'read_file', title: 'src/greet.py', is_error: false, status: 'complete' },
  { id: '6.t1', name: 'edit_file', title: 'src/greet.py', is_error: false, status: 'complete' },
  { id: '10.t0', name: 'run_command', title: 'python3 tests/test_greet.py', description: 'Run greeting test', is_error: false, status: 'complete' },
]), 'Edited greet.py, ran a command, read greet.py')
console.log('toolSummary classifies and labels Antigravity tools cleanly')

// 2. api.ts: cleanChat validates steps and preserves identity when clean.
const api = load('api.ts')
const validSteps = [
  { title: 'Read file', status: 'done' },
  { title: 'Edit file', status: 'in_progress' },
  { title: 'Run tests', status: 'pending' },
]
const goodData = { messages: [], steps: validSteps, steps_stale: true }
assert.equal(api.cleanChat(goodData), goodData, 'valid steps and steps_stale keep object identity')

const badStale = api.cleanChat({ messages: [], steps: validSteps, steps_stale: 'yes' })
assert.equal(badStale.steps_stale, undefined, 'non-boolean steps_stale drops out')

const mixedSteps = [null, { title: '', status: 'done' }, { title: 'Bad', status: 'unknown' }, validSteps[0]]
const cleaned = api.cleanChat({ messages: [], steps: mixedSteps })
assert.equal(JSON.stringify(cleaned.steps), JSON.stringify([validSteps[0]]), 'malformed steps drop out')

const nonArray = api.cleanChat({ messages: [], steps: 'not-a-list' })
assert.equal(nonArray.steps, undefined, 'non-array steps drop out')

// cleanChat keeps string tool.note (e.g. Background) and drops wrong-type notes.
const withNote = {
  messages: [{ id: '1', role: 'assistant', text: 'Ran watch', time: '2026-12-16T04:00:00Z', kind: 'actions', tools: [
    { id: '1.t0', name: 'run_command', title: 'python3 watch.py', is_error: false, status: 'complete', note: 'Background' },
  ] }],
}
assert.equal(api.cleanChat(withNote), withNote, 'valid tool.note keeps identity')
const badNote = api.cleanChat({
  messages: [{ id: '1', role: 'assistant', text: 'Ran watch', time: '2026-12-16T04:00:00Z', kind: 'actions', tools: [
    { id: '1.t0', name: 'run_command', title: 'python3 watch.py', is_error: false, status: 'complete', note: 123 },
  ] }],
})
assert.equal(badNote.messages[0].tools[0].note, undefined, 'non-string tool.note drops out')
console.log('cleanChat validates Antigravity steps and tool notes safely')

// 3. StatusStack: autoOpen opens unfinished steps, yields to action, honors manual toggle, and folds when done.
function createHooks() {
  const states = []
  let cursor = 0
  return {
    reset() { cursor = 0 },
    useId: () => 'ss',
    useRef: initial => ({ current: initial }),
    useLayoutEffect() {},
    useState(initial) {
      const idx = cursor++
      if (!(idx in states)) states[idx] = typeof initial === 'function' ? initial() : initial
      return [states[idx], value => { states[idx] = typeof value === 'function' ? value(states[idx]) : value }]
    },
  }
}

const jsx = (type, props) => ({ type, props })
const hooks = createHooks()
const { StatusStack } = load('StatusStack.tsx', {
  react: hooks,
  'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: Symbol('Fragment') },
})

function findAll(node, pred, out = []) {
  if (!node || typeof node !== 'object') return out
  if (Array.isArray(node)) { node.forEach(item => findAll(item, pred, out)); return out }
  if (pred(node)) out.push(node)
  if (node.props?.children) findAll(node.props.children, pred, out)
  return out
}

const renderStack = props => { hooks.reset(); return StatusStack(props) }

// Open by default while steps have unfinished work.
let tree = renderStack({
  priorityKey: '',
  chips: null,
  items: [
    { id: 'action', label: 'Approval', active: false, content: 'approval-card' },
    { id: 'steps', label: '1/3 steps', active: true, autoOpen: true, content: 'steps-card' },
  ],
})
let chip = findAll(tree, n => n.type === 'button' && n.props?.children === '1/3 steps')[0]
assert.equal(chip.props['aria-expanded'], true, 'unfinished steps auto-open')

// User collapses steps manually; stays collapsed when progress updates.
chip.props.onClick({ currentTarget: { focus() {} } })
tree = renderStack({
  priorityKey: '',
  chips: null,
  items: [
    { id: 'action', label: 'Approval', active: false, content: 'approval-card' },
    { id: 'steps', label: '2/3 steps', active: true, autoOpen: true, content: 'steps-card' },
  ],
})
chip = findAll(tree, n => n.type === 'button' && n.props?.children === '2/3 steps')[0]
assert.equal(chip.props['aria-expanded'], false, 'manual collapse persists across step updates')

// An approval overrides steps automatically.
tree = renderStack({
  priorityKey: 'approval:1',
  chips: null,
  items: [
    { id: 'action', label: 'Approval', active: true, content: 'approval-card' },
    { id: 'steps', label: '2/3 steps', active: true, autoOpen: true, content: 'steps-card' },
  ],
})
const approvalChip = findAll(tree, n => n.type === 'button' && n.props?.children === 'Approval')[0]
chip = findAll(tree, n => n.type === 'button' && n.props?.children === '2/3 steps')[0]
assert.equal(approvalChip.props['aria-expanded'], true, 'approval opens on arrival')
assert.equal(chip.props['aria-expanded'], false, 'steps yield to approval')

// When all steps finish (autoOpen=false) and no approval is active, steps fold into the chip.
tree = renderStack({
  priorityKey: '',
  chips: null,
  items: [
    { id: 'action', label: 'Approval', active: false, content: 'approval-card' },
    { id: 'steps', label: '3/3 steps', active: true, autoOpen: false, content: 'steps-card' },
  ],
})
chip = findAll(tree, n => n.type === 'button' && n.props?.children === '3/3 steps')[0]
assert.equal(chip.props['aria-expanded'], false, 'completed steps fold into chip')
console.log('StatusStack autoOpen handles steps lifecycle and approval priority')

// 4. StepList: autoOpen requires live && !stale && !phone, no spinner when stale, phone chip includes active step.
const stepMod = load('StepList.tsx', {
  'lucide-react': { Check: 'Check', Circle: 'Circle', CircleDot: 'CircleDot', LoaderCircle: 'LoaderCircle', Minus: 'Minus', X: 'X' },
  'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: Symbol('Fragment') },
})
const openSteps = [
  { title: 'Read helper', status: 'done' },
  { title: 'Edit helper', status: 'done' },
  { title: 'Run unit tests', status: 'in_progress' },
  { title: 'Check preview', status: 'pending' },
]

// Idle desktop tab: stays folded, no active step spinner.
let [item] = stepMod.stepListItems(openSteps, false, { stale: false, phone: false })
assert.equal(item.autoOpen, false, 'idle tab never auto-opens steps')
assert.equal(item.content.props.live, false, 'idle tab does not spin')

// Working desktop tab with fresh open steps: auto-opens and spins.
;[item] = stepMod.stepListItems(openSteps, true, { stale: false, phone: false })
assert.equal(item.autoOpen, true, 'working desktop tab with fresh steps auto-opens')
assert.equal(item.label, '2/4 steps · Run unit tests', 'fresh active chip names the active step')
assert.equal(item.content.props.live, true, 'working fresh list spins')

// Working phone tab with fresh open steps: starts folded with active step in the chip label.
;[item] = stepMod.stepListItems(openSteps, true, { stale: false, phone: true })
assert.equal(item.autoOpen, false, 'phone tab starts folded')
assert.equal(item.label, '2/4 steps · Run unit tests', 'phone chip shows progress and active step')
assert.equal(item.content.props.live, true, 'opened phone list spins while working')

// Working desktop tab with stale steps from an earlier turn: starts folded, no spinner, no stale active label.
;[item] = stepMod.stepListItems(openSteps, true, { stale: true, phone: false })
assert.equal(item.autoOpen, false, 'stale steps never auto-open')
assert.equal(item.label, '2/4 steps', 'stale chip omits old active step')
assert.equal(item.content.props.live, false, 'stale list never spins in the next turn')

// Skipped steps show clearly in the chip (finished, active, and stale).
const finishedWithSkip = [
  { title: 'Read helper', status: 'done' },
  { title: 'Edit helper', status: 'done' },
  { title: 'Run unit tests', status: 'done' },
  { title: 'Check preview', status: 'skipped' },
]
;[item] = stepMod.stepListItems(finishedWithSkip, true, { stale: false, phone: false })
assert.equal(item.autoOpen, false, 'finished list with skipped step folds')
assert.equal(item.label, '3/4 · 1 skipped', 'finished chip names skipped count')

const activeWithSkip = [
  { title: 'Read helper', status: 'done' },
  { title: 'Skip old probe', status: 'skipped' },
  { title: 'Run unit tests', status: 'in_progress' },
  { title: 'Check preview', status: 'pending' },
]
;[item] = stepMod.stepListItems(activeWithSkip, true, { stale: false, phone: false })
assert.equal(item.autoOpen, true, 'active list with skipped step auto-opens on desktop')
assert.equal(item.label, '1/4 · 1 skipped · Run unit tests', 'active chip preserves skipped count and active step')

;[item] = stepMod.stepListItems(activeWithSkip, true, { stale: true, phone: false })
assert.equal(item.label, '1/4 · 1 skipped', 'stale chip keeps skipped count without old active step')
console.log('stepListItems handles idle, stale, skipped, desktop, and phone states cleanly')

// 5. ToolRow / liveTail: backgrounded RUNNING and failed CANCELED rows are settled (never spin, liveTail does not hide them).
const bgAndCanceled = [
  { id: '1.t0', name: 'run_command', description: 'Start watcher', title: 'python3 watch.py', is_error: false, status: 'complete', note: 'Background', started: '2026-12-16T04:00:01Z', ended: '2026-12-16T04:00:01Z' },
  { id: '1.t1', name: 'run_command', description: 'Slow check', title: 'python3 slow.py', is_error: true, status: 'complete', started: '2026-12-16T04:00:02Z', ended: '2026-12-16T04:00:05Z' },
]
assert.equal(JSON.stringify(summary.liveTail(bgAndCanceled, true, 4)), JSON.stringify({ steps: bgAndCanceled, offset: 0, earlier: 0 }), 'settled background/canceled tools stay visible in liveTail')

const rowHooks = {
  ...createHooks(),
  useContext: () => null,
  useEffect() {},
}
const { ToolRow } = load('ToolGroup.tsx', {
  react: rowHooks,
  'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: Symbol('Fragment') },
  'lucide-react': new Proxy({}, { get: (_, key) => key }),
  './api': api,
  './toolSummary': summary,
  './Notices': { Elapsed: 'Elapsed', formatElapsed: s => `${Math.round(s)}s` },
  './Retry': { RetryButton: 'RetryButton' },
  './Skeleton': { Loading: 'Loading' },
  './ImageViewer': { ImageViewer: 'ImageViewer' },
  './preview': { PreviewOpener: {} },
})
rowHooks.reset()
const bgTree = ToolRow({ tool: bgAndCanceled[0], api: async () => ({}), session: '%1', live: true, onOpen() {} })
assert.equal(findAll(bgTree, n => n.props?.className === 'tool-icon spin').length, 0, 'backgrounded row never spins while live')
assert.equal(findAll(bgTree, n => n.type === 'small' && n.props?.children === 'Background').length, 1, 'backgrounded row renders Background note')
assert.equal(findAll(bgTree, n => n.type === 'Elapsed').length, 0, 'backgrounded row shows no running elapsed timer')

rowHooks.reset()
const canceledTree = ToolRow({ tool: bgAndCanceled[1], api: async () => ({}), session: '%1', live: true, onOpen() {} })
assert.equal(findAll(canceledTree, n => n.props?.className === 'tool-icon spin').length, 0, 'canceled row never spins while live')
assert.equal(findAll(canceledTree, n => n.props?.className === 'tool-error' && n.props?.children === 'Error').length, 1, 'canceled row renders Error badge')
console.log('ToolRow and liveTail render backgrounded and canceled tools as settled')
