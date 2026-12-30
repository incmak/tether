// B679: an approval card keeps its local state by text_id and every write sends the latest instance id. Mocked hooks, no terminal writes.
const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { test } = require('node:test')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')
const jsx = require('react/jsx-runtime')
const flush = async () => { for (let n = 0; n < 12; n++) await Promise.resolve() }
function harness() {
  let cursor = 0, pending = []
  const slots = []
  const hooks = {
    useState(initial) {
      const id = cursor++
      if (!(id in slots)) slots[id] = typeof initial === 'function' ? initial() : initial
      return [slots[id], value => { slots[id] = typeof value === 'function' ? value(slots[id]) : value }]
    },
    useRef(initial) { const id = cursor++; return slots[id] ??= { current: initial } },
    useId() { const id = cursor++; return slots[id] ??= `fixture-${id}` },
    useContext: () => null,
    useEffect(fn, deps) {
      const id = cursor++, old = slots[id]
      if (!old || !deps || deps.some((dep, at) => dep !== old.deps[at])) pending.push(() => { old?.cleanup?.(); slots[id] = { deps, cleanup: fn() } })
    },
    useCallback(fn, deps) {
      const id = cursor++, old = slots[id]
      if (!old || deps.some((dep, at) => dep !== old.deps[at])) slots[id] = { fn, deps }
      return slots[id].fn
    },
  }
  return { hooks, render(fn, props) { cursor = 0; const tree = fn(props); const effects = pending; pending = []; effects.forEach(fn => fn()); return tree } }
}
const nodes = tree => !tree || typeof tree !== 'object' ? [] : [tree, ...[tree.props?.children].flat(Infinity).flatMap(nodes)]
const text = tree => typeof tree === 'string' ? tree : tree && typeof tree === 'object' ? [tree.props?.children].flat(Infinity).map(text).join('') : ''
const find = (tree, predicate) => { const found = nodes(tree).find(predicate); assert.ok(found, 'Expected control not found'); return found }
const button = (tree, label) => find(tree, n => n.type === 'button' && text(n) === label)
const compile = source => ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS } }).outputText
function load(file, imports, globals = {}, suffix = '') {
  const exports = {}
  runInNewContext(compile(readFileSync(file, 'utf8') + suffix), {
    exports, require: name => name === 'react/jsx-runtime' ? jsx : imports[name] ?? new Proxy({}, { get: (_, key) => key }), ...globals,
  })
  return exports
}

// Model React's reuse rule at the ChoiceDock boundary while keeping polling and terminal writes mocked.
function approvalDock() {
  let key, mounted
  const voice = harness()
  const { VoiceField } = load('src/VoiceField.tsx', {
    react: voice.hooks, './prefs': { useStoredPrefs: () => ({ voiceOff: true }) },
    './useDictation': { useDictation: () => ({ listening: false, transcribing: false }) },
  })
  return {
    component: () => null,
    render(element) {
      if (!mounted || key !== element.key) {
        key = element.key
        const state = harness()
        const { ChoiceDock } = load('src/Dock.tsx', {
          react: state.hooks, './VoiceField': { VoiceField }, './rovingRows': load('src/rovingRows.ts', { react: state.hooks }),
          './answerPress': load('src/answerPress.ts', {}),
          './api': load('src/api.ts', {}),
        })
        mounted = props => state.render(ChoiceDock, props)
      }
      return mounted(element.props)
    },
    feedback(tree) {
      const field = find(tree, node => node.type === VoiceField)
      return find(voice.render(VoiceField, field.props), node => node.type === 'textarea')
    },
  }
}

test('approval cards keep local state for one request and submit its ID', async t => {
  const pane = { id: '%fixture', label: 'Fixture chat', dir: '/work', agent: 'claude', state: 'Approval', thread: 'conversation', writable: true }
  const chatData = { ...pane, session: pane.id, messages: [], busy: false, earlier: 0, limit: 40 }
  // The plan chooser shape from server/test_plan_review.py.
  const plan = { id: 'plan-tool-use', text: '# A plan' }
  const planApproval = {
    id: 'instance-1', text_id: 'text-1', text: 'Would you like to proceed?', actionable: true,
    options: [
      { id: 1, text: 'Yes, and auto-accept edits', selected: true },
      { id: 2, text: 'Yes, manually approve edits' },
      { id: 3, text: 'No, keep planning' },
      { id: 4, text: 'Tell Claude what to change' },
    ],
  }
  const approvalMocks = (state, dock, getData) => ({
    react: state.hooks,
    './Dock': { ChoiceDock: dock.component },
    './api': load('src/api.ts', {}),
    './hooks': { useLife: () => () => new AbortController().signal, usePolling: () => ({ data: getData(), refresh: async () => {} }) },
    './Sidebar': { agentNames: { claude: 'Claude' }, chatTitle: () => pane.label, paneTitle: () => pane.label },
    './paneState': load('src/paneState.ts', {}),
  })

  await t.test('desktop Chat retains plan feedback and clears it for new text', async () => {
    const state = harness(), dock = approvalDock(), writes = []
    const noop = () => {}
    Object.assign(state.hooks, { useEffect: noop, useLayoutEffect: noop, useEffectEvent: fn => fn, useMemo: fn => fn(), memo: fn => fn })
    const StatusStack = () => null
    const provider = { Provider: 'div' }
    let data = { ...chatData, plan, approval: planApproval }
    const { Chat } = load('src/Chat.tsx', {
      ...approvalMocks(state, dock, () => data),
      '@assistant-ui/react': { ThreadPrimitive: { Root: 'div', Messages: 'div' }, useExternalStoreRuntime: noop },
      './StatusStack': { StatusStack },
      './StepList': { stepListItems: () => [] },
      './AgentBrowser': { useAgentBrowser: noop, agentBrowserItems: () => [] },
      './words': { useWords: () => ({}) },
      './host': { useHost: noop },
      './zone': { useTetherZone: noop },
      './chatCache': { chatCache: new Map() },
      './chatDrafts': load('src/chatDrafts.ts', {}),
      './olderMessages': load('src/olderMessages.ts', {}),
      './undoState': { useUndoNext: noop },
      './terminalView': { terminalPanes: new Set() },
      './backNav': { useBackStep: noop },
      './groups': load('src/groups.ts', {}),
      './stackOpen': { useFollowStack: noop },
      './chatDrop': { dropRefusal: noop, useFileDrop: () => ({ dropping: null }) },
      './taskTree': load('src/taskTree.ts', {}),
      './MineBar': { startedLabel: noop },
      './AgentMap': { useSubAgents: () => ({}) },
      './MediaLink': { FilePane: provider, MediaOpener: provider, TabOpener: provider },
      './preview': { PreviewOpener: provider, artifactsOf: () => [] },
      './CodexRuns': { useCodexRuns: noop, codexRunItems: () => [] },
      './codexTrustState': { useCodexTrust: () => ({}) },
      './watchCycles': load('src/watchCycles.ts', {}),
      './queueMatch': load('src/queueMatch.ts', { './uploadPaths': load('src/uploadPaths.ts', {}) }),
      './waitingOn': load('src/waitingOn.ts', { './helperTabs': load('src/helperTabs.ts', {}) }),
      './ReplyFeedback': { useReplyFeedback: noop },
    }, { navigator: { onLine: true } })
    const render = () => {
      const tree = state.render(Chat, { pane, inWorkspace: true, allPanes: [pane], drafts: {},
        api: async (path, body) => { writes.push({ path, body: { ...body } }) }, onUpdate: noop })
      const action = find(tree, node => node.type === StatusStack).props.items.find(item => item.id === 'action')
      assert.equal(action.active, true)
      return dock.render(find(action.content, node => node.type === dock.component))
    }
    const feedback = 'Keep the existing command flags.'
    dock.feedback(render()).props.onChange({ target: { value: feedback } })
    data = { ...data, approval: { ...data.approval, selected: 1 } }
    assert.equal(dock.feedback(render()).props.value, feedback, 'the next poll of the same request keeps its feedback')
    // B1363: an answer belongs to one request. A new request ID starts a new card, also with the same text.
    data = { ...data, approval: { ...data.approval, id: 'instance-2' } }
    assert.equal(dock.feedback(render()).props.value, '', 'a new request starts with empty feedback')
    dock.feedback(render()).props.onChange({ target: { value: feedback } })
    const card = render()
    button(card, 'No, keep planning').props.onClick()
    await flush()
    assert.deepEqual(writes, [{ path: 'approval', body: { session: pane.id, thread: pane.thread, approval: 'instance-2', choice: 3, feedback, holdEpoch: undefined } }])

    // Make sure the second draft exists before the text changes.
    dock.feedback(render()).props.onChange({ target: { value: 'Add a rollback step.' } })
    assert.equal(dock.feedback(render()).props.value, 'Add a rollback step.')
    data = { ...data, approval: { ...data.approval, id: 'instance-3', text_id: 'text-2', text: 'Ready to code?' },
      plan: { id: 'revised-plan', text: '# A revised plan' } }
    assert.equal(dock.feedback(render()).props.value, '', 'a different plan starts with empty feedback')
  })

  await t.test('Quick Reply keeps the option tab stop and opens plans in Chat', async () => {
    const state = harness(), dock = approvalDock(), writes = []
    state.hooks.useLayoutEffect = state.hooks.useEffect
    let opened = false
    let data = { ...chatData, plan, approval: planApproval }
    const { QuickReply } = load('src/QuickReply.tsx', approvalMocks(state, dock, () => data))
    const props = { pane, focus: false, onOpen: () => { opened = true }, onSuccess() {},
      api: async (path, body) => { writes.push({ path, body: { ...body } }) } }
    const render = () => state.render(QuickReply, props)
    const planCard = render()
    assert.ok(!nodes(planCard).some(node => node.type === dock.component), 'Quick Reply leaves plan feedback to Chat')
    button(find(planCard, node => node.props?.className === 'side-pin-plan'), 'Open chat').props.onClick()
    assert.equal(opened, true)

    data = { ...chatData, approval: {
      id: 'instance-1', text_id: 'text-1', text: 'Bash command\n  git status --short\nDo you want to proceed?', actionable: true,
      options: [{ id: 1, text: 'Yes', selected: true }, { id: 2, text: 'No' }],
    } }
    const card = () => dock.render(find(render(), node => node.type === dock.component))
    const focusNo = () => {
      const shown = card(), no = button(shown, 'No')
      find(shown, node => node.props?.className === 'choice-options').props.onFocus(
        { target: { closest: () => ({ getAttribute: () => no.props['data-row'] }) }, currentTarget: { contains: () => true } })
    }
    focusNo()
    assert.equal(button(card(), 'No').props.tabIndex, 0)
    data = { ...data, approval: { ...data.approval, id: 'instance-2' } }
    assert.equal(button(card(), 'Yes').props.tabIndex, 0, 'a new request starts at its selected option (B1363)')
    focusNo()
    button(card(), 'No').props.onClick()
    await flush()
    assert.deepEqual(writes, [{ path: 'approval', body: { session: pane.id, thread: pane.thread, approval: 'instance-2', choice: 2, feedback: undefined, holdEpoch: undefined } }])

    assert.equal(button(card(), 'No').props.tabIndex, 0)
    data = { ...data, approval: { ...data.approval, id: 'instance-3', text_id: 'text-2', text: 'Bash command\n  git diff --stat\nDo you want to proceed?' } }
    assert.equal(button(card(), 'Yes').props.tabIndex, 0, 'a different command starts at its selected option')
  })
})

