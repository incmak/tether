// Unit tests for ui/src/factoryUrl.ts: hash deep links, filter serialization/parsing,
// percent-encoded task IDs, strict enum fallback, non-Factory anchor preservation,
// and History API browser helpers without disrupting `?go=factory` query params.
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
const fu = load('src/factoryUrl.ts', {
  './factoryFloorModel': fm,
})

function withBrowserMocks(initialHref, initialState, fn) {
  const hadLocation = Object.prototype.hasOwnProperty.call(globalThis, 'location')
  const hadHistory = Object.prototype.hasOwnProperty.call(globalThis, 'history')
  const hadWindow = Object.prototype.hasOwnProperty.call(globalThis, 'window')
  const origLocation = globalThis.location
  const origHistory = globalThis.history
  const origWindow = globalThis.window

  const calls = []
  const listeners = new Map()
  let currentUrl = new URL(initialHref)
  let currentState = initialState

  const locMock = {
    get href() { return currentUrl.toString() },
    get pathname() { return currentUrl.pathname },
    get search() { return currentUrl.search },
    get hash() { return currentUrl.hash },
    set hash(next) { currentUrl.hash = next },
  }

  const historyMock = {
    get state() { return currentState },
    replaceState(state, _unused, url) {
      calls.push({ kind: 'replace', state, url: String(url) })
      currentState = state
      currentUrl = new URL(String(url), currentUrl)
    },
    pushState(state, _unused, url) {
      calls.push({ kind: 'push', state, url: String(url) })
      currentState = state
      currentUrl = new URL(String(url), currentUrl)
    },
  }

  const windowMock = {
    addEventListener(type, cb) {
      if (!listeners.has(type)) listeners.set(type, new Set())
      listeners.get(type).add(cb)
    },
    removeEventListener(type, cb) {
      listeners.get(type)?.delete(cb)
    },
    dispatch(type) {
      for (const cb of listeners.get(type) ?? []) cb()
    },
  }

  globalThis.location = locMock
  globalThis.history = historyMock
  globalThis.window = windowMock

  try {
    fn({ calls, location: locMock, history: historyMock, window: windowMock })
  } finally {
    if (hadLocation) globalThis.location = origLocation
    else delete globalThis.location
    if (hadHistory) globalThis.history = origHistory
    else delete globalThis.history
    if (hadWindow) globalThis.window = origWindow
    else delete globalThis.window
  }
}

test('round-trips #floor cleanly with defaults omitted', () => {
  const parsed = fu.parseFactoryHash('#floor')
  assert.deepEqual(parsed, {
    level: 'floor',
    taskId: null,
    bayId: null,
    filters: { ...fm.DEFAULT_FILTERS },
  })
  assert.equal(fu.formatFactoryHash(parsed), '#floor')
  assert.equal(fu.isFactoryHash('#floor'), true)
})

test('round-trips #queue?project=payments and #goals', () => {
  const queue = fu.parseFactoryHash('#queue?project=payments')
  assert.deepEqual(queue, {
    level: 'queue',
    taskId: null,
    bayId: null,
    filters: { ...fm.DEFAULT_FILTERS, project: 'payments' },
  })
  assert.equal(fu.formatFactoryHash(queue), '#queue?project=payments')

  const goals = fu.parseFactoryHash('#goals')
  assert.deepEqual(goals, {
    level: 'goals',
    taskId: null,
    bayId: null,
    filters: { ...fm.DEFAULT_FILTERS },
  })
  assert.equal(fu.formatFactoryHash(goals), '#goals')
})

test('round-trips #task-B288?done=7d&agent=antigravity and #task-PAY-12', () => {
  const parsed = fu.parseFactoryHash('#task-B288?done=7d&agent=antigravity')
  assert.deepEqual(parsed, {
    level: 'task',
    taskId: 'B288',
    bayId: null,
    filters: {
      ...fm.DEFAULT_FILTERS,
      agent: 'antigravity',
      doneWindow: '7d',
    },
  })
  const formatted = fu.formatFactoryHash(parsed)
  assert.equal(formatted, '#task-B288?agent=antigravity&done=7d')
  assert.deepEqual(fu.parseFactoryHash(formatted), parsed)

  const workTask = fu.parseFactoryHash('#task-PAY-12')
  assert.equal(workTask.level, 'task')
  assert.equal(workTask.taskId, 'PAY-12')
  assert.equal(fu.formatFactoryHash(workTask), '#task-PAY-12')
})

test('round-trips percent-encoded pane task ID #task-%254 and tolerates raw #task-%4', () => {
  const encoded = fu.parseFactoryHash('#task-%254')
  assert.deepEqual(encoded, {
    level: 'task',
    taskId: '%4',
    bayId: null,
    filters: { ...fm.DEFAULT_FILTERS },
  })
  assert.equal(fu.formatFactoryHash(encoded), '#task-%254')

  const rawPercent = fu.parseFactoryHash('#task-%4')
  assert.equal(rawPercent.level, 'task')
  assert.equal(rawPercent.taskId, '%4')
  assert.equal(fu.formatFactoryHash(rawPercent), '#task-%254')
})

test('round-trips full filter combination including bay, quiet, and query', () => {
  const loc = {
    level: 'queue',
    taskId: null,
    bayId: 'payments::refund-retry',
    filters: {
      project: 'payments',
      state: 'needs',
      agent: 'antigravity',
      doneWindow: '48h',
      hideQuiet: true,
      query: 'slide gpu & 100%',
    },
  }
  const hash = fu.formatFactoryHash(loc)
  assert.equal(
    hash,
    '#queue?project=payments&bay=payments%3A%3Arefund-retry&state=needs&agent=antigravity&done=48h&quiet=1&q=slide+gpu+%26+100%25',
  )
  assert.deepEqual(fu.parseFactoryHash(hash), loc)
})

test('accepts every valid StateFilter, AgentFilter, and DoneWindow enum value', () => {
  for (const state of ['all', 'needs', 'working', 'problem', 'asleep', 'done']) {
    const parsed = fu.parseFactoryHash(`#floor?state=${state}`)
    assert.equal(parsed.filters.state, state)
  }
  for (const agent of ['all', 'claude', 'codex', 'antigravity', 'review']) {
    const parsed = fu.parseFactoryHash(`#floor?agent=${agent}`)
    assert.equal(parsed.filters.agent, agent)
  }
  for (const done of ['today', '48h', '7d']) {
    const parsed = fu.parseFactoryHash(`#floor?done=${done}`)
    assert.equal(parsed.filters.doneWindow, done)
  }
})

test('falls back to defaults on invalid enum values and prototype keys', () => {
  const bogus = fu.parseFactoryHash('#floor?state=invalid&agent=unknown&done=30d&quiet=maybe&extra=ignored')
  assert.deepEqual(bogus, {
    level: 'floor',
    taskId: null,
    bayId: null,
    filters: { ...fm.DEFAULT_FILTERS },
  })

  const proto = fu.parseFactoryHash('#floor?state=constructor&agent=__proto__&done=toString&quiet=0&project=&bay=&q=%20%20')
  assert.deepEqual(proto, {
    level: 'floor',
    taskId: null,
    bayId: null,
    filters: { ...fm.DEFAULT_FILTERS },
  })

  // formatFactoryHash also omits invalid runtime enums and falls back when taskId is missing
  assert.equal(
    fu.formatFactoryHash({
      level: 'task',
      taskId: '   ',
      bayId: '  ',
      filters: {
        project: 'all',
        state: 'bogus',
        agent: 'gpt',
        doneWindow: '99d',
        hideQuiet: false,
        query: '  ',
      },
    }),
    '#floor',
  )
})

test('returns null for empty and non-Factory hashes so external anchors stay untouched', () => {
  for (const hash of [
    '',
    '#',
    '   ',
    '#search',
    '#search?q=factory',
    '#settings',
    '#section-1',
    '#task',
    '#task-',
    '#task-%20',
    '#task-?project=payments',
    '#floor-plan',
    '#queue2',
    '##floor',
  ]) {
    assert.equal(fu.parseFactoryHash(hash), null, `expected null for ${JSON.stringify(hash)}`)
    assert.equal(fu.isFactoryHash(hash), false, `expected false for ${JSON.stringify(hash)}`)
  }
})

test('browser helpers safely no-op outside a browser', () => {
  assert.equal(fu.readFactoryHash(), null)
  fu.applyFactoryHash({ level: 'floor', taskId: null, bayId: null, filters: { ...fm.DEFAULT_FILTERS } })
  fu.syncFactoryHash({ level: 'queue', taskId: null, bayId: null, filters: { ...fm.DEFAULT_FILTERS } })
  fu.clearFactoryHash()
  const off = fu.onFactoryHashChange(() => {})
  assert.equal(typeof off, 'function')
  off()
})

test('applyFactoryHash and syncFactoryHash preserve ?go=factory and history.state', () => {
  const navState = { tether: 1, index: 3, layer: 1, view: 'factory' }
  withBrowserMocks('https://tether.local/chat/?go=factory', navState, ({ calls, location, history }) => {
    const queueLoc = {
      level: 'queue',
      taskId: null,
      bayId: null,
      filters: { ...fm.DEFAULT_FILTERS, project: 'payments' },
    }
    fu.applyFactoryHash(queueLoc)
    assert.equal(calls.length, 1)
    assert.equal(calls[0].kind, 'replace')
    assert.deepEqual(calls[0].state, navState)
    assert.equal(calls[0].url, 'https://tether.local/chat/?go=factory#queue?project=payments')
    assert.equal(location.search, '?go=factory')
    assert.equal(location.hash, '#queue?project=payments')
    assert.deepEqual(history.state, navState)
    assert.deepEqual(fu.readFactoryHash(), queueLoc)

    // Calling again with identical hash does not invoke replaceState redundantly
    fu.syncFactoryHash(queueLoc)
    assert.equal(calls.length, 1)

    // Explicit replace = false uses pushState while keeping ?go=factory and history.state
    const taskLoc = {
      level: 'task',
      taskId: '%4',
      bayId: null,
      filters: { ...fm.DEFAULT_FILTERS, agent: 'antigravity', doneWindow: '7d' },
    }
    fu.applyFactoryHash(taskLoc, false)
    assert.equal(calls.length, 2)
    assert.equal(calls[1].kind, 'push')
    assert.deepEqual(calls[1].state, navState)
    assert.equal(calls[1].url, 'https://tether.local/chat/?go=factory#task-%254?agent=antigravity&done=7d')
  })
})

test('clearFactoryHash clears only Factory hashes and preserves ?go=factory and #search', () => {
  const navState = { tether: 1, index: 2, layer: 0 }
  withBrowserMocks('https://tether.local/chat/?go=factory#task-B288?state=needs', navState, ({ calls, location }) => {
    fu.clearFactoryHash()
    assert.equal(calls.length, 1)
    assert.equal(calls[0].kind, 'replace')
    assert.deepEqual(calls[0].state, navState)
    assert.equal(calls[0].url, 'https://tether.local/chat/?go=factory')
    assert.equal(location.hash, '')
    assert.equal(location.search, '?go=factory')
  })

  withBrowserMocks('https://tether.local/chat/?go=factory#search', navState, ({ calls, location }) => {
    fu.clearFactoryHash()
    assert.equal(calls.length, 0)
    assert.equal(location.hash, '#search')
  })
})

test('onFactoryHashChange delivers valid Factory updates and ignores non-Factory hashes', () => {
  withBrowserMocks('https://tether.local/chat/', null, ({ location, window }) => {
    const seen = []
    const stop = fu.onFactoryHashChange(loc => seen.push(loc))

    location.hash = '#search'
    window.dispatch('hashchange')
    assert.equal(seen.length, 0)

    location.hash = '#task-B288?done=7d&agent=antigravity'
    window.dispatch('hashchange')
    assert.equal(seen.length, 1)
    assert.equal(seen[0].level, 'task')
    assert.equal(seen[0].taskId, 'B288')
    assert.equal(seen[0].filters.doneWindow, '7d')
    assert.equal(seen[0].filters.agent, 'antigravity')

    stop()
    location.hash = '#goals'
    window.dispatch('hashchange')
    assert.equal(seen.length, 1)
  })
})
