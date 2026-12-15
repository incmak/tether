// B1473: answer controls key by request identity and submit only the identity captured at press start.
const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { test } = require('node:test')
const { runInNewContext } = require('node:vm')
const React = require('react')
const ts = require('typescript')
const jsx = require('react/jsx-runtime')

const compile = source => ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
}).outputText

function load(file, imports = {}, globals = {}) {
  const exports = {}
  runInNewContext(compile(readFileSync(`src/${file}`, 'utf8')), {
    exports, Error, ...globals,
    require(name) {
      if (name in imports) return imports[name]
      if (['react', 'react/jsx-runtime'].includes(name)) return name === 'react/jsx-runtime' ? jsx : React
      return new Proxy({}, { get: (_, key) => key })
    },
  })
  return exports
}

const nodes = tree => !tree || typeof tree !== 'object' ? [] : [tree, ...[tree.props?.children].flat(Infinity).flatMap(nodes)]
const text = tree => typeof tree === 'string' || typeof tree === 'number' ? String(tree)
  : tree && typeof tree === 'object' ? [tree.props?.children].flat(Infinity).map(text).join('') : ''

function harness() {
  let cursor = 0, effects = []
  const slots = []
  const hooks = {
    useState(initial) {
      const id = cursor++
      if (!(id in slots)) slots[id] = typeof initial === 'function' ? initial() : initial
      return [slots[id], value => { slots[id] = typeof value === 'function' ? value(slots[id]) : value }]
    },
    useRef(initial) { const id = cursor++; return slots[id] ??= { current: initial } },
    useEffect(fn, deps) {
      const id = cursor++, old = slots[id]
      if (!old || deps.some((dep, at) => dep !== old[at])) { slots[id] = deps; effects.push(fn) }
    },
    useLayoutEffect(fn, deps) { return hooks.useEffect(fn, deps) },
    useCallback(fn) { return fn },
    useMemo(fn) { return fn() },
  }
  return { hooks, render(fn, props) { cursor = 0; const tree = fn(props); const pending = effects; effects = []; pending.forEach(f => f()); return tree } }
}

const REV_A = 'a'.repeat(64)
const REV_B = 'b'.repeat(64)

const paneOf = (extra = {}) => ({
  id: '%9', tmux_session: '$1', label: 'work:0.1', agent: 'antigravity',
  dir: '/work', state: 'Approval', writable: true, thread: 'thread-1', holdEpoch: 'epoch-1',
  since: 100, ...extra,
})

const approvalItem = (id, extraPane = {}) => {
  const options = [{ id: 1, text: 'Yes, allow' }, { id: 3, text: 'Deny' }]
  return {
    pane: paneOf({ state: 'Approval', approval: { id, text: `Request ${id}`, actionable: true, options }, ...extraPane }),
    kind: 'approval', text: `Request ${id}`, at: 100, yes: options[0], no: options[1],
  }
}

const menuItem = (revision, extraPane = {}) => {
  const options = [{ id: 1, text: 'Option one' }, { id: 2, text: 'Option two' }]
  return {
    pane: paneOf({ state: 'Input needed', approval: null, attention: { reason: 'menu', menu_verified: revision, options }, ...extraPane }),
    kind: 'question', text: 'Pick one', at: 100, menu: options,
  }
}

const browserItem = ask => ({ pane: paneOf({ state: 'Working', approval: null }), kind: 'browser', text: `Sign in ${ask}`, at: 100, ask, tab: 'tab-1' })

test('AnswerActions keys controls by request identity and blocks replacement submissions on held keys', async () => {
  const apiModule = load('api.ts', { './zone': load('zone.ts') })
  const browserCalls = []
  const browserModule = {
    watchTab: (...args) => browserCalls.push(['watch', ...args]),
    changeAgentBrowser: async (...args) => { browserCalls.push(['change', ...args]) },
  }
  const answerPressMod = load('answerPress.ts')
  const useAnswersMod = load('useAnswers.ts', { './api': apiModule })
  const { AnswerActions } = load('answers.tsx', { './api': apiModule, './AgentBrowser': browserModule, './useAnswers': useAnswersMod, './answerPress': answerPressMod })

  assert.equal(typeof useAnswersMod.answerRequestKey, 'function', 'useAnswers exports answerRequestKey')
  assert.equal(typeof useAnswersMod.captureAnswer, 'function', 'useAnswers exports captureAnswer')

  const itemA = approvalItem('req-A')
  const itemB = approvalItem('req-B')
  const menuA = menuItem(REV_A)
  const menuB = menuItem(REV_B)
  const askA = browserItem('ask-A')
  const askB = browserItem('ask-B')

  assert.notEqual(useAnswersMod.answerRequestKey(itemA), useAnswersMod.answerRequestKey(itemB))
  assert.notEqual(useAnswersMod.answerRequestKey(menuA), useAnswersMod.answerRequestKey(menuB))
  assert.notEqual(useAnswersMod.answerRequestKey(askA), useAnswersMod.answerRequestKey(askB))
  assert.notEqual(
    useAnswersMod.answerRequestKey(approvalItem('req-A', { thread: 'thread-1' })),
    useAnswersMod.answerRequestKey(approvalItem('req-A', { thread: 'thread-2' })),
  )
  assert.notEqual(
    useAnswersMod.answerRequestKey(approvalItem('req-A', { holdEpoch: 'epoch-1' })),
    useAnswersMod.answerRequestKey(approvalItem('req-A', { holdEpoch: 'epoch-2' })),
  )

  const submitted = []
  const props = { api() {}, label: 'Work', waiting: false, onAnswer: (item, option, captured) => submitted.push({ item, option, captured }), onFail() {} }

  const treeA = AnswerActions({ ...props, item: itemA })
  const treeB = AnswerActions({ ...props, item: itemB })
  const groupA = nodes(treeA).find(n => n.type === 'div' && n.props?.className === 'inbox-actions')
  const groupB = nodes(treeB).find(n => n.type === 'div' && n.props?.className === 'inbox-actions')
  assert.ok(groupA.key && groupB.key && groupA.key !== groupB.key, 'action container key changes when approval id changes')

  const noA = nodes(treeA).find(n => n.type === 'button' && text(n).startsWith('No'))
  const noB = nodes(treeB).find(n => n.type === 'button' && text(n).startsWith('No'))
  assert.ok(noA.key && noB.key && noA.key !== noB.key, 'No button key changes when approval id changes')

  // Simulate a reused DOM button receiving keydown Space on A, then repeat Space after A->B, then click on B.
  const fakeButton = {}
  noA.props.onKeyDown({ key: ' ', repeat: false, currentTarget: fakeButton })
  noB.props.onKeyDown({ key: ' ', repeat: true, currentTarget: fakeButton })
  noB.props.onClick({ currentTarget: fakeButton })
  assert.equal(submitted.length, 0, 'releasing Space after A->B must never submit B')

  // Simulate touch tap across replacement where Chromium dispatches click to B's newly mounted button element.
  const touchBtnA = {}
  const touchBtnB = {}
  noA.props.onPointerDown({ currentTarget: touchBtnA })
  noB.props.onClick({ currentTarget: touchBtnB })
  assert.equal(submitted.length, 0, 'touch tap across A->B onto new button element must never submit B')

  // Simulate two-row shift across panes: press on pane %9, release hits pane %10 button.
  const itemOtherPane = approvalItem('req-B', { id: '%10' })
  const noOtherPane = nodes(AnswerActions({ ...props, item: itemOtherPane })).find(n => n.type === 'button' && text(n).startsWith('No'))
  noB.props.onPointerDown({ currentTarget: {} })
  noOtherPane.props.onClick({ currentTarget: {} })
  assert.equal(submitted.length, 0, 'touch shift onto another pane row must never submit the other pane')

  // Fresh press on B submits B with B's captured identity.
  const freshButton = {}
  noB.props.onKeyDown({ key: ' ', repeat: false, currentTarget: freshButton })
  noB.props.onClick({ currentTarget: freshButton })
  assert.equal(submitted.length, 1)
  assert.equal(submitted[0].captured.approvalId, 'req-B')
  assert.equal(submitted[0].option.id, 3)

  // Screen-reader style click with no prior pointerdown/keydown still submits.
  noB.props.onClick({ currentTarget: {} })
  assert.equal(submitted.length, 2)
  assert.equal(submitted[1].captured.approvalId, 'req-B')

  // Same for menu revision replacement.
  const mTreeA = AnswerActions({ ...props, item: menuA })
  const mTreeB = AnswerActions({ ...props, item: menuB })
  const mBtnA = nodes(mTreeA).find(n => n.type === 'button' && text(n).includes('Option one'))
  const mBtnB = nodes(mTreeB).find(n => n.type === 'button' && text(n).includes('Option one'))
  assert.ok(mBtnA.key && mBtnB.key && mBtnA.key !== mBtnB.key, 'menu option key changes when revision changes')
  const fakeMenuBtn = {}
  mBtnA.props.onPointerDown({ currentTarget: fakeMenuBtn })
  mBtnB.props.onClick({ currentTarget: fakeMenuBtn })
  assert.equal(submitted.length, 2, 'releasing pointer after menu rev A->B must never submit rev B')

  // Same for browser ask Done button.
  const bTreeA = AnswerActions({ ...props, item: askA })
  const bTreeB = AnswerActions({ ...props, item: askB })
  const doneA = nodes(bTreeA).find(n => n.type === 'button' && text(n) === 'Done')
  const doneB = nodes(bTreeB).find(n => n.type === 'button' && text(n) === 'Done')
  assert.ok(doneA.key && doneB.key && doneA.key !== doneB.key, 'browser Done button key changes when ask id changes')
  const fakeDoneBtn = {}
  doneA.props.onKeyDown({ key: ' ', repeat: false, currentTarget: fakeDoneBtn })
  doneB.props.onClick({ currentTarget: fakeDoneBtn })
  assert.equal(browserCalls.length, 0, 'releasing Space after browser ask A->B must never dismiss B')

  // sendAnswer uses captured identity even if item.pane was mutated afterwards.
  const calls = []
  const capturedA = useAnswersMod.captureAnswer(itemA)
  itemA.pane.approval = { id: 'req-MUTATED', text: 'Mutated', actionable: true, options: [{ id: 3, text: 'Deny' }] }
  await useAnswersMod.sendAnswer(async (path, body) => calls.push([path, body]), itemA, itemA.no, capturedA)
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [['approval', { session: '%9', thread: 'thread-1', holdEpoch: 'epoch-1', approval: 'req-A', choice: 3 }]])
})

test('Inbox, Home, WaitingPanel row keys change with request identity and onAnswerKey ignores repeat', () => {
  const apiModule = load('api.ts', { './zone': load('zone.ts') })
  const h = harness()
  const document = { body: {}, activeElement: null }
  document.activeElement = document.body
  const useAnswersMod = load('useAnswers.ts', { './api': apiModule, react: h.hooks }, { document })

  // onAnswerKey must ignore key repeat so holding N/Y/1 does not answer a replacement request.
  const posts = []
  const itemA = approvalItem('req-A')
  const itemB = approvalItem('req-B')
  const hookProps = { api: async (path, body) => posts.push([path, body]), items: [itemA], active: true, onUpdate() {}, focusRow() {} }
  const res = h.render(useAnswersMod.useAnswers, hookProps)
  const repeatKey = { code: 'KeyN', repeat: true, prevented: false, stopped: false, preventDefault() { this.prevented = true }, stopPropagation() { this.stopped = true } }
  res.onAnswerKey(repeatKey, itemB)
  assert.equal(repeatKey.prevented, true)
  assert.equal(repeatKey.stopped, true)
  assert.equal(posts.length, 0, 'key repeat must not submit an answer')

  // Inbox <li> keeps stable pane:kind key across request changes so keyboard focus stays on .inbox-open.
  const inboxH = harness()
  const { Inbox } = load('Inbox.tsx', {
    react: inboxH.hooks,
    './api': apiModule,
    './Sidebar': { AgentIcon: () => null, agentNames: { antigravity: 'Antigravity' }, paneTitle: () => 'Work', shownIndex: () => '' },
    './needs': load('needs.ts', { './Sidebar': { agentNames: { antigravity: 'Antigravity' } }, './paneState': load('paneState.ts') }),
    './answers': { AnswerActions: () => null },
    './useAnswers': { ...useAnswersMod, useAnswers: () => ({ busy: null, errors: {}, answer() {}, fail() {}, onAnswerKey() {} }) },
  }, { window: { addEventListener() {}, removeEventListener() {} }, setInterval: () => 0, clearInterval() {} })
  const inboxA = inboxH.render(Inbox, { api() {}, items: [itemA], sessions: [], open: true, onToggle() {}, onOpen() {}, onUpdate() {} })
  const inboxB = inboxH.render(Inbox, { api() {}, items: [itemB], sessions: [], open: true, onToggle() {}, onOpen() {}, onUpdate() {} })
  const liA = nodes(inboxA).find(n => n.type === 'li')
  const liB = nodes(inboxB).find(n => n.type === 'li')
  assert.equal(liA.key, liB.key, 'Inbox row key stays stable across approval replacement to preserve row focus')

  const inboxMenuA = inboxH.render(Inbox, { api() {}, items: [menuItem(REV_A)], sessions: [], open: true, onToggle() {}, onOpen() {}, onUpdate() {} })
  const inboxMenuB = inboxH.render(Inbox, { api() {}, items: [menuItem(REV_B)], sessions: [], open: true, onToggle() {}, onOpen() {}, onUpdate() {} })
  const mLiA = nodes(inboxMenuA).find(n => n.type === 'li')
  const mLiB = nodes(inboxMenuB).find(n => n.type === 'li')
  assert.equal(mLiA.key, mLiB.key, 'Inbox row key stays stable across menu revision replacement')

  // WaitingPanel <Card> keeps stable pane:kind key so keyboard focus stays on .home-open.
  const wpH = harness()
  const Card = () => null
  const { WaitingPanel } = load('LayoutPanels.tsx', {
    react: wpH.hooks,
    './Home': { Card },
    './needs': { KIND_LABEL: { approval: 'Needs permission', question: 'Question' } },
    './Sidebar': { AgentIcon: () => null, chatTitle: () => 'Work', sessionName: () => 'Work' },
    './useAnswers': { ...useAnswersMod, useAnswers: () => ({ busy: null, errors: {}, answer() {}, fail() {}, onAnswerKey() {} }) },
  })
  const wpA = wpH.render(WaitingPanel, { api() {}, cards: [itemA], onOpen() {}, onUpdate() {} })
  const wpB = wpH.render(WaitingPanel, { api() {}, cards: [itemB], onOpen() {}, onUpdate() {} })
  const cardA = nodes(wpA).find(n => n.type === Card)
  const cardB = nodes(wpB).find(n => n.type === Card)
  assert.equal(cardA.key, cardB.key, 'WaitingPanel card key stays stable across approval replacement to preserve row focus')
})
