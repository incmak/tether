const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { test } = require('node:test')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

function load(name, imports = {}, globals = {}) {
  const exports = {}
  runInNewContext(ts.transpileModule(readFileSync(`src/${name}.ts`, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText, { ...globals, exports, require: name => {
    assert.ok(Object.hasOwn(imports, name), `Unexpected import: ${name}`)
    return imports[name]
  } })
  return exports
}

const zone = load('zone', { react: {} })
const api = load('api', { './zone': zone })
const imports = { react: {}, './api': api, './layouts': { DEFAULT_LOOK: {} }, './zone': zone }
const pendingKey = 'tmux-chat.prefs.pending'
const prefsKey = 'tmux-chat.prefs.v1'
const rejectedKey = 'tmux-chat.prefs.rejected'
const settle = () => new Promise(setImmediate)
function storage({ tabs = false } = {}) {
  const items = new Map()
  const facades = []
  const tab = () => {
    const listeners = new Map()
    const write = (key, newValue) => {
      const oldValue = facade.getItem(key)
      if (newValue === null) items.delete(key)
      else items.set(key, newValue)
      if (tabs && newValue !== oldValue) {
        for (const other of facades) {
          if (other === facade) continue
          const event = { type: 'storage', key, oldValue, newValue, storageArea: other }
          setImmediate(() => other.dispatchEvent(event))
        }
      }
    }
    const facade = {
      getItem: key => items.get(key) ?? null,
      setItem: (key, value) => write(key, String(value)),
      removeItem: key => write(key, null),
      addEventListener: (type, listener) => {
        if (!listeners.has(type)) listeners.set(type, new Set())
        listeners.get(type).add(listener)
      },
      removeEventListener: (type, listener) => listeners.get(type)?.delete(listener),
      dispatchEvent: event => {
        for (const listener of listeners.get(event.type) ?? []) listener(event)
      },
    }
    facades.push(facade)
    return facade
  }
  return tabs ? { tab } : tab()
}
const localStorage = storage()
const { rejectedKeep, loadPending, savePending } = load('prefs', imports, { localStorage })
const plain = value => JSON.parse(JSON.stringify(value))
test('prefs pending round trip, removal, invalid data and blocked storage', () => {
  const queue = { order: ['a'], timeZone: 'America/New_York' }
  const before = savePending(queue)
  assert.deepEqual(plain(before), queue)
  assert.deepEqual(plain(loadPending()), queue)
  assert.deepEqual(plain(savePending({}, before)), {})
  assert.equal(localStorage.getItem(pendingKey), null)
  savePending({ timeZone: undefined })
  assert.equal(localStorage.getItem(pendingKey), null)
  for (const value of ['{"unknown":true}', '{broken', 'null', '[]', '42', '"text"']) {
    localStorage.setItem(pendingKey, value)
    assert.deepEqual(plain(loadPending()), {})
  }
  localStorage.setItem(pendingKey, '{"order":["a"],"unknown":true}')
  assert.deepEqual(plain(loadPending()), { order: ['a'] })
  const filtered = savePending({ order: ['a'], unknown: true }, loadPending())
  assert.deepEqual(plain(filtered), { order: ['a'] })
  assert.deepEqual(JSON.parse(localStorage.getItem(pendingKey)), { order: ['a'] })
  const blocked = load('prefs', imports, { localStorage: {
    getItem: () => { throw new Error('Blocked') },
    setItem: () => { throw new Error('Blocked') },
    removeItem: () => { throw new Error('Blocked') },
  } })
  assert.deepEqual(plain(blocked.loadPending()), {})
  assert.doesNotThrow(() => blocked.savePending({ order: ['a'] }))
  assert.doesNotThrow(() => blocked.savePending({}, { order: ['a'] }))
})

test('prefs pending leaves a newer value on disk when a writer keeps or sends its older value', () => {
  const old = savePending({ theme: 'light' })
  const newer = savePending({ theme: 'dark' })
  const before = savePending({ theme: 'light', order: ['a'] }, old)
  assert.deepEqual(plain(loadPending()), { theme: 'dark', order: ['a'] })
  savePending({}, before)
  assert.deepEqual(plain(loadPending()), { theme: 'dark' })
  savePending({}, newer)
  assert.equal(localStorage.getItem(pendingKey), null)
})
const changes = Object.freeze({ waitingOrder: 'newest', theme: 'dark' })
const kept = error => {
  const result = rejectedKeep(changes, error)
  return result === null ? null : JSON.parse(JSON.stringify(result))
}

assert.equal(kept(new Error('Network unavailable')), null)
assert.equal(kept({ status: 400, message: 'Invalid preference: waitingOrder.' }), null)
for (const status of [401, 403, 408, 429, 500, 503, 599]) {
  assert.equal(kept(new api.ApiError(status, 'Try again')), null, `Retry status ${status}`)
}
assert.deepEqual(kept(new api.ApiError(400, 'Invalid preference: waitingOrder.')), { theme: 'dark' })
for (const status of [400, 404, 409, 422]) {
  assert.deepEqual(kept(new api.ApiError(status, 'Rejected body')), {}, `Drop status ${status}`)
}
assert.deepEqual(kept(new api.ApiError(400, 'Invalid preference: absent.')), {})
assert.deepEqual(kept(new api.ApiError(400, 'Invalid preference: waitingOrder')), {})
assert.deepEqual(changes, { waitingOrder: 'newest', theme: 'dark' })
console.log('Prefs flush: retryable errors, rejected keys, rejected batches and unchanged input pass')

// Exercise the actual flush function with requests and timers mocked; no React renderer or network.
const source = ts.createSourceFile('prefs.ts', readFileSync('src/prefs.ts', 'utf8'), ts.ScriptTarget.Latest, true)
let flush
function visit(node) {
  if (ts.isFunctionExpression(node) && node.name?.text === 'flush') flush = node
  ts.forEachChild(node, visit)
}
visit(source)
assert.ok(flush)
async function testFlush(error, newer, expected, retries, warns) {
  const pending = { current: { ...changes } }
  const localStorage = storage()
  const { loadPending, savePending } = load('prefs', imports, { localStorage })
  let before = savePending(pending.current)
  const busy = { current: false }
  const sending = { current: {} }
  const persist = () => { before = savePending({ ...sending.current, ...pending.current }, before) }
  const calls = []
  const timers = []
  const warnings = []
  const context = {
    pending, busy, sending, persist, queued: () => true, timer: { current: 0 }, rejectedKeep, savePending, ApiError: api.ApiError,
    SYNCED: Object.keys(changes),
    forgetRejections() {},
    restoreRejected() {},
    setZoneRejection() {},
    appliedVersion: () => 1,
    staleReply: () => false,
    owns: () => true,
    catchUp() {},
    held: { current: {} },
    localRejections: { current: { keys: new Set() } },
    USER_CONTENT: new Set(),
    requestStored: async body => {
      calls.push(plain(body))
      // The sent batch stays on disk until the server answers, so closing the page mid-request loses nothing.
      assert.deepEqual(plain(loadPending()), plain(changes))
      pending.current = { ...newer }
      persist()
      assert.deepEqual(plain(loadPending()), plain({ ...changes, ...newer }))
      if (error) throw error
      return { prefs: { ...changes }, version: 1, zone: 'Asia/Kolkata' }
    },
    apply: stored => { assert.equal(error, null); assert.equal(stored.version, 1) },
    rememberZone: stored => { assert.equal(error, null); assert.equal(stored.zone, 'Asia/Kolkata') },
    console: { warn: (...args) => warnings.push(args) },
    window: { setTimeout: (callback, delay) => { timers.push({ callback, delay }); return 1 } },
  }
  runInNewContext(ts.transpileModule(`globalThis.flush = ${flush.getText(source)}`, {
    compilerOptions: { target: ts.ScriptTarget.ES2020 },
  }).outputText, context)
  await context.flush()
  assert.deepEqual(calls, [{ changes }])
  assert.deepEqual(JSON.parse(JSON.stringify(pending.current)), expected)
  assert.deepEqual(plain(loadPending()), expected)
  if (!Object.keys(expected).length) assert.equal(localStorage.getItem(pendingKey), null)
  assert.equal(busy.current, false)
  assert.equal(timers.length, retries)
  if (retries) assert.equal(timers[0].delay, 2000)
  assert.equal(warnings.length, warns)
  if (warns) assert.deepEqual(warnings[0].slice(1), [error.status, error.message])
}

function prefsHarness(initial, get, post, localStorage = storage(), { reader = false, now } = {}) {
  if (!reader) localStorage.setItem('tmux-chat.prefs.synced', '1')
  if (initial) localStorage.setItem(prefsKey, JSON.stringify(initial))
  const slots = []
  let slot = 0
  let pull
  let cleanup
  let timer, renderError
  let stateUpdates
  const layouts = []
  const react = {
    useState: init => {
      const i = slot++
      if (!(i in slots)) slots[i] = typeof init === 'function' ? init() : init
      return [slots[i], update => {
        const apply = () => {
          try { slots[i] = typeof update === 'function' ? update(slots[i]) : update }
          catch (error) { renderError = error }  // React can run a state updater during render, outside the caller's try.
        }
        if (stateUpdates) stateUpdates.push(apply)
        else apply()
      }]
    },
    useRef: current => (slots[slot++] ??= { current }),
    useCallback: callback => callback,
    useEffect: effect => { pull ??= effect },
    useLayoutEffect: effect => { layouts.push(effect) },
  }
  const { usePrefs, useStoredPrefs } = load('prefs', { ...imports, react, './api': {
    ...api, request: async (path, body) => {
      assert.equal(path, 'prefs')
      return body ? post(plain(body.changes)) : typeof get === 'function' ? get() : get
    },
  } }, {
    Object, Event, localStorage,  // Mock API bodies come from this realm.
    ...(now ? { Date: class extends Date { static now() { return now() } } } : {}),
    document: { visibilityState: 'visible', addEventListener() {}, removeEventListener() {} },
    window: {
      setInterval() {}, clearInterval() {}, clearTimeout() { timer = undefined },
      addEventListener: localStorage.addEventListener,
      removeEventListener: localStorage.removeEventListener,
      dispatchEvent: localStorage.dispatchEvent,
      setTimeout: (callback, delay) => { timer = { callback, delay } },
    },
  })
  const render = () => {
    if (renderError) throw renderError
    slot = 0
    const result = reader ? useStoredPrefs() : usePrefs()
    for (const effect of layouts.splice(0)) effect()
    return result
  }
  const mount = () => {
    render()
    cleanup = pull()
  }
  return {
    localStorage,
    render,
    mount,
    close: () => cleanup?.(),
    holdStateUpdates: () => {
      const held = stateUpdates = []
      return () => {
        stateUpdates = undefined
        for (const apply of held) apply()
      }
    },
    pull: async () => {
      if (cleanup) localStorage.dispatchEvent(new Event('focus'))
      else mount()
      await settle()
      return render()
    },
    flush: () => {
      const { callback } = timer
      timer = undefined
      return callback()
    },
    retryDelay: () => timer?.delay,
    saved: () => JSON.parse(localStorage.getItem(prefsKey)),
    queued: () => localStorage.getItem(pendingKey),
  }
}

const zonePrefs = (timeZone, get, post) => prefsHarness({ timeZone }, get, post)

test('prefs keeps a newer layout and setting when an older save answers before render', async () => {
  const desktop = (count, ...panes) => ({ desks: { $1: { count, panes } } })
  const two = desktop(2, '%1', '%2')
  const one = desktop(1, '%1')
  const split = desktop(2, '%1', '%3')
  const stored = { prefs: { layout: two, showPaths: false }, version: 1 }
  let answer
  const firstSave = new Promise(resolve => { answer = resolve })
  const batches = []
  const prefs = prefsHarness({}, stored, changes => {
    batches.push(changes)
    return batches.length === 1 ? firstSave : { prefs: changes, version: 3 }
  })
  const [, update] = await prefs.pull()
  update(() => ({ layout: one }))
  const save = prefs.flush()
  assert.deepEqual(batches, [{ layout: one }])

  const renderUpdates = prefs.holdStateUpdates()
  update(() => ({ layout: split }))
  update(() => ({ showPaths: true }))
  answer({ prefs: { layout: one, showPaths: false, theme: 'dark' }, version: 2 })
  await save
  renderUpdates()

  const [current] = prefs.render()
  assert.deepEqual(plain(current.layout), split, 'the new split survives the earlier save answer')
  assert.equal(current.showPaths, true, 'another locally changed key also survives')
  assert.equal(current.theme, 'dark', 'an untouched key still takes the server value')
  assert.deepEqual(prefs.saved().layout, split)
  assert.deepEqual(JSON.parse(prefs.queued()), { layout: split, showPaths: true })
  await prefs.flush()
  assert.deepEqual(batches.at(-1), { layout: split, showPaths: true })
  assert.equal(prefs.queued(), null)
})

test('prefs shows drafts from both devices while resending the newer local draft', async () => {
  const local = { '%1': { text: 'Newer local draft', at: 2 } }
  const remote = { '%1': { text: 'Older draft', at: 1 }, '%2': { text: 'Draft from another device', at: 3 } }
  const merged = { ...remote, ...local }
  const batches = []
  const prefs = prefsHarness({ drafts: local }, { prefs: { drafts: remote }, version: 1 }, changes => {
    batches.push(changes)
    return { prefs: changes, version: 2 }
  })
  const [current] = await prefs.pull()
  assert.deepEqual(plain(current.drafts), merged)
  assert.deepEqual(prefs.saved().drafts, merged)
  assert.deepEqual(JSON.parse(prefs.queued()), { drafts: merged })
  await prefs.flush()
  await new Promise(setImmediate)  // The reconciliation timer starts the async save without returning it.
  assert.deepEqual(batches, [{ drafts: merged }])
  assert.equal(prefs.queued(), null)
})

test('prefs shows the server zone for a confirmed fixed-offset preference', async () => {
  const prefs = zonePrefs('+05:30', { prefs: { timeZone: '+05:30' }, version: 1, zone: 'Pacific/Auckland' })
  await prefs.pull()
  assert.equal(zone.tetherZone(), 'Pacific/Auckland')
})

test('prefs follows a server alias, previews a local change, and confirms it from POST', async () => {
  const prefs = zonePrefs(undefined, { prefs: {}, version: 1, zone: 'Asia/Calcutta' }, changes => {
    assert.deepEqual(changes, { timeZone: '+05:30' })
    return { prefs: changes, version: 2, zone: 'Pacific/Auckland' }
  })
  const [, update] = await prefs.pull()
  assert.match(zone.tetherZone(), /^Asia\/(?:Calcutta|Kolkata)$/)
  update(() => ({ timeZone: '+05:30' }))
  prefs.render()
  assert.equal(zone.tetherZone(), zone.pickZone('+05:30', 'Asia/Calcutta'))
  await prefs.flush()
  prefs.render()
  assert.equal(zone.tetherZone(), 'Pacific/Auckland')
})

test('prefs keeps a formattable zone when the server confirms one this browser cannot format', async () => {
  const prefs = zonePrefs('America/New_York', { prefs: { timeZone: 'America/New_York' }, version: 1, zone: 'Not/AZone' })
  await prefs.pull()
  assert.equal(zone.tetherZone(), 'America/New_York')
  assert.notEqual(zone.fmtTime(Date.UTC(2026, 10, 22, 12, 0)), 'Invalid Date')
})

test('prefs still uses the saved choice when an older backend omits zone', async () => {
  const prefs = zonePrefs(undefined, { prefs: { timeZone: 'America/New_York' }, version: 1 })
  await prefs.pull()
  assert.equal(zone.tetherZone(), 'America/New_York')
})

test('prefs retries a malformed POST success and keeps the local choice', async () => {
  const stored = { prefs: { timeZone: 'America/New_York' }, version: 1, zone: 'America/New_York' }
  const choice = 'Pacific/Auckland'
  const batches = []
  const prefs = zonePrefs(stored.zone, stored, changes => {
    batches.push(changes)
    if (batches.length === 1) return { ok: true, accepted: true }
    return { prefs: changes, version: 2, zone: choice }
  })
  const [, update] = await prefs.pull()
  update(() => ({ timeZone: choice }))
  await assert.doesNotReject(prefs.flush)
  const [current, , rejection] = prefs.render()
  assert.equal(rejection, undefined)
  assert.equal(current.timeZone, choice)
  assert.equal(zone.tetherZone(), choice)
  assert.deepEqual(JSON.parse(prefs.queued()), { timeZone: choice })
  assert.equal(prefs.retryDelay(), 2000)

  await prefs.flush()
  assert.deepEqual(batches, [{ timeZone: choice }, { timeZone: choice }])
  assert.equal(prefs.queued(), null)
  assert.equal(prefs.retryDelay(), undefined)
})

test('prefs ignores a malformed GET success and keeps the local choice', async () => {
  const choice = 'America/New_York'
  const prefs = zonePrefs(choice, {})
  const [before] = prefs.render()
  const [after] = await prefs.pull()
  assert.equal(after, before)
  assert.deepEqual(prefs.saved(), { timeZone: choice })
  assert.equal(zone.tetherZone(), choice)
  assert.equal(prefs.queued(), null)
})

test('prefs keeps POST confirmation when an older GET arrives late', async () => {
  const old = { prefs: { timeZone: 'Asia/Calcutta' }, version: 1, zone: 'Asia/Calcutta' }
  let finishPull
  const delayed = new Promise(resolve => { finishPull = resolve })
  let pulls = 0
  const prefs = zonePrefs(undefined, () => pulls++ ? delayed : old, changes => (
    { prefs: changes, version: 2, zone: 'Pacific/Auckland' }
  ))
  const [, update] = await prefs.pull()
  await prefs.pull()
  update(() => ({ timeZone: 'Pacific/Auckland' }))
  prefs.render()
  await prefs.flush()
  finishPull(old)
  await new Promise(setImmediate)
  prefs.render()
  assert.equal(zone.tetherZone(), 'Pacific/Auckland')
})

test('prefs restores the server default after a rejected zone and a same-version GET', async () => {
  const stored = { prefs: {}, version: 1, zone: 'Pacific/Auckland' }
  const attempted = 'America/Coyhaique'
  const prefs = zonePrefs(undefined, stored, () => { throw new api.ApiError(400, 'Invalid preference: timeZone.') })
  const [, update] = await prefs.pull()
  update(() => ({ timeZone: attempted }))
  prefs.render()
  assert.equal(zone.tetherZone(), attempted)
  await prefs.flush()
  const [restored, , rejectedZone] = await prefs.pull()
  assert.equal(zone.tetherZone(), stored.zone)
  assert.equal(restored.timeZone, undefined)
  assert.equal(prefs.saved().timeZone, undefined)
  assert.equal(rejectedZone, attempted)
})

test('prefs restores the previous zone and saves a valid key from the rejected batch', async () => {
  const stored = { prefs: { timeZone: 'America/New_York', theme: 'light' }, version: 1, zone: 'America/New_York' }
  const batches = []
  const attempted = 'America/Coyhaique'
  const prefs = zonePrefs(undefined, stored, changes => {
    batches.push(changes)
    if (changes.timeZone === attempted) throw new api.ApiError(400, 'Invalid preference: timeZone.')
    return { prefs: { ...stored.prefs, ...changes }, version: batches.length, zone: changes.timeZone ?? stored.zone }
  })
  const [, update] = await prefs.pull()
  update(() => ({ timeZone: attempted, theme: 'dark' }))
  await prefs.flush()
  const [restored, , rejectedZone] = prefs.render()
  assert.equal(restored.timeZone, stored.prefs.timeZone)
  assert.equal(restored.theme, 'dark')
  assert.equal(rejectedZone, attempted)
  await prefs.flush()
  assert.deepEqual(batches, [{ timeZone: attempted, theme: 'dark' }, { theme: 'dark' }])
  assert.equal(prefs.render()[0].theme, 'dark')
  assert.equal(prefs.render()[2], attempted)
  update(() => ({ timeZone: 'Europe/London' }))
  await prefs.flush()
  assert.equal(prefs.render()[2], undefined)
  assert.equal(zone.tetherZone(), 'Europe/London')
})

test('prefs restores another rejected key and keeps a valid time zone from that batch', async () => {
  const stored = { prefs: { timeZone: 'America/New_York', theme: 'light' }, version: 1, zone: 'America/New_York' }
  const batches = []
  const choice = 'Pacific/Auckland'
  const prefs = zonePrefs(undefined, stored, changes => {
    batches.push(changes)
    if ('theme' in changes) throw new api.ApiError(400, 'Invalid preference: theme.')
    return { prefs: { ...stored.prefs, ...changes }, version: 2, zone: choice }
  })
  const [, update] = await prefs.pull()
  update(() => ({ timeZone: choice, theme: 'dark' }))
  await prefs.flush()
  const [restored, , rejectedZone] = prefs.render()
  assert.equal(restored.timeZone, choice)
  assert.equal(restored.theme, 'light')
  assert.equal(prefs.saved().timeZone, choice)
  assert.equal(rejectedZone, undefined)
  await prefs.flush()
  assert.deepEqual(batches, [{ timeZone: choice, theme: 'dark' }, { timeZone: choice }])
  prefs.render()
  assert.equal(zone.tetherZone(), choice)
})

test('prefs keeps all 20,001 characters of a rejected draft and drops the write', async () => {
  const drafts = { '%1': { text: 'Last synced draft', at: 1 } }
  const stored = { prefs: { drafts }, version: 1 }
  const text = 'x'.repeat(20_001)
  const prefs = prefsHarness({}, stored, changes => {
    assert.equal(changes.drafts['%1'].text, text)
    throw new api.ApiError(400, 'Invalid preference: drafts.')
  })
  const [, update] = await prefs.pull()
  update(() => ({ drafts: { '%1': { text, at: 2 } } }))
  await prefs.flush()
  assert.equal(prefs.render()[0].drafts['%1'].text === text, true, 'all draft text stays in the composer')
  assert.equal(prefs.saved().drafts['%1'].text === text, true, 'all draft text stays in local storage')
  assert.equal(prefs.queued(), null)

  const reloaded = prefsHarness(undefined, stored, undefined, prefs.localStorage)
  const [current] = await reloaded.pull()
  assert.equal(current.drafts['%1'].text === text, true, 'reload keeps all the text after a server pull')
  assert.equal(reloaded.queued(), null, 'pull does not requeue the rejected draft')
})

test('prefs keeps a rejected pin note when another key syncs and sends a later edit', async () => {
  const serverPins = [{ pane: '%1', note: 'Last synced note' }]
  const localPins = [{ pane: '%1', note: 'x'.repeat(61) }]
  const editedPins = [{ pane: '%1', note: 'Shorter note' }]
  const stored = { prefs: { sidePins: serverPins, theme: 'light' }, version: 1 }
  const batches = []
  const prefs = prefsHarness({}, stored, changes => {
    batches.push(changes)
    if (changes.sidePins?.[0].note.length > 60) throw new api.ApiError(400, 'Invalid preference: sidePins.')
    return { prefs: { ...stored.prefs, ...changes }, version: batches.length }
  })
  const [, update] = await prefs.pull()
  update(() => ({ sidePins: localPins, theme: 'dark' }))
  await prefs.flush()
  assert.deepEqual(prefs.saved().sidePins, localPins)
  assert.deepEqual(JSON.parse(prefs.queued()), { theme: 'dark' })
  await prefs.flush()
  assert.deepEqual(plain(prefs.render()[0].sidePins), localPins)
  assert.deepEqual(prefs.saved().sidePins, localPins)
  assert.equal(prefs.queued(), null)
  update(() => ({ sidePins: editedPins }))
  await prefs.flush()
  assert.deepEqual(batches, [{ sidePins: localPins, theme: 'dark' }, { theme: 'dark' }, { sidePins: editedPins }])
  assert.deepEqual(prefs.saved().sidePins, editedPins)
  assert.equal(prefs.queued(), null)
})

function reloadZone(attempted, get) {
  const localStorage = storage()
  const changes = { timeZone: attempted }
  localStorage.setItem(pendingKey, JSON.stringify(changes))
  const calls = []
  const prefs = prefsHarness(changes, () => {
    calls.push('GET')
    return get()
  }, posted => {
    calls.push('POST')
    assert.deepEqual(posted, changes)
    throw new api.ApiError(400, 'Invalid preference: timeZone.')
  }, localStorage)
  return { prefs, calls }
}

test('prefs restores Auckland after the reload POST is rejected, before polling', async () => {
  const attempted = 'America/Coyhaique'
  const { prefs, calls } = reloadZone(attempted, () => ({
    prefs: { timeZone: 'Pacific/Auckland', theme: 'dark' }, version: 1, zone: 'Pacific/Auckland',
  }))
  const [current, , rejectedZone] = await prefs.pull()
  assert.equal(zone.tetherZone(), 'Pacific/Auckland')
  assert.equal(current.timeZone, 'Pacific/Auckland')
  assert.equal(current.theme, 'dark')
  assert.equal(prefs.saved().timeZone, 'Pacific/Auckland')
  assert.equal(prefs.queued(), null)
  assert.deepEqual(calls, ['POST', 'GET'])
  assert.match(renderTimeZoneSetting(rejectedZone), /Tether could not use America\/Coyhaique on the server\. It still uses Pacific\/Auckland\./)
})

test('prefs keeps the attempted zone when the recovery GET fails and reports the zone after the next pull', async () => {
  const attempted = 'America/Coyhaique'
  let online = false
  const { prefs, calls } = reloadZone(attempted, () => {
    if (!online) throw new Error('Offline')
    return { prefs: {}, version: 1, zone: 'Pacific/Auckland' }
  })
  const [current, , rejectedZone] = await prefs.pull()
  assert.equal(zone.tetherZone(), attempted)
  assert.equal(current.timeZone, attempted)
  assert.equal(prefs.saved().timeZone, attempted)
  assert.equal(prefs.queued(), null)
  assert.deepEqual(calls, ['POST', 'GET'])
  assert.match(renderTimeZoneSetting(rejectedZone), /Tether could not use America\/Coyhaique on the server\. It will use the server’s zone once it reconnects\./)

  online = true
  const [restored, , rejectionAfterPull] = await prefs.pull()
  assert.equal(restored.timeZone, undefined)
  assert.equal(zone.tetherZone(), 'Pacific/Auckland')
  assert.equal(prefs.saved().timeZone, undefined)
  assert.deepEqual(calls, ['POST', 'GET', 'GET'])
  assert.match(renderTimeZoneSetting(rejectionAfterPull), /Tether could not use America\/Coyhaique on the server\. It still uses Pacific\/Auckland\./)
})

function offline() { throw new Error('Offline') }

test('prefs displays the rejected zone after a second reload while GET still fails', async () => {
  const attempted = 'America/Coyhaique'
  const { prefs, calls } = reloadZone(attempted, offline)
  await prefs.pull()
  assert.deepEqual(calls, ['POST', 'GET'])
  const reloaded = prefsHarness(undefined, offline, undefined, prefs.localStorage)
  const [current, , rejectedZone] = await reloaded.pull()
  assert.equal(current.timeZone, attempted)
  assert.match(renderTimeZoneSetting(rejectedZone), /Tether could not use America\/Coyhaique on the server\. It will use the server’s zone once it reconnects\./)
})

test('prefs restores Auckland after a second reload and keeps the note for this visit', async () => {
  const attempted = 'America/New_York'
  const stored = { prefs: { timeZone: 'Pacific/Auckland' }, version: 1, zone: 'Pacific/Auckland' }
  const { prefs } = reloadZone(attempted, offline)
  await prefs.pull()
  let get = offline
  const reloaded = prefsHarness(undefined, () => get(), undefined, prefs.localStorage)
  await reloaded.pull()
  get = () => stored
  const [restored, , rejectedZone] = await reloaded.pull()
  assert.equal(restored.timeZone, 'Pacific/Auckland')
  assert.equal(reloaded.saved().timeZone, 'Pacific/Auckland')
  assert.equal(reloaded.localStorage.getItem(rejectedKey), null)
  assert.match(renderTimeZoneSetting(rejectedZone), /Tether could not use America\/New York on the server\. It still uses Pacific\/Auckland\./)
  assert.equal(prefsHarness(undefined, stored, undefined, prefs.localStorage).render()[2], undefined)
})

test('prefs clears the zone marker as soon as a new zone is sent', async () => {
  const { prefs } = reloadZone('America/Coyhaique', offline)
  await prefs.pull()
  assert.notEqual(prefs.localStorage.getItem(rejectedKey), null)
  const reloaded = prefsHarness(undefined, offline, changes => {
    assert.deepEqual(changes, { timeZone: 'Europe/London' })
    return offline()
  }, prefs.localStorage)
  const [, update, previousNote] = await reloaded.pull()
  update(() => ({ timeZone: 'Europe/London' }))
  await reloaded.flush()
  assert.deepEqual([reloaded.render()[2], reloaded.localStorage.getItem(rejectedKey)], [undefined, null])
  assert.equal(previousNote, 'America/Coyhaique')
  assert.deepEqual(JSON.parse(reloaded.queued()), { timeZone: 'Europe/London' })
})

test('prefs reads legacy rejection markers and preserves rejected local content', async () => {
  const localStorage = storage()
  localStorage.setItem(rejectedKey, JSON.stringify(['sidePins', 'timeZone']))
  const sidePins = [{ pane: '%1', note: 'Rejected local note' }]
  const stored = { prefs: { sidePins: [], timeZone: 'Pacific/Auckland' }, version: 1, zone: 'Pacific/Auckland' }
  const prefs = prefsHarness({ sidePins, timeZone: 'America/Coyhaique' }, stored, undefined, localStorage)
  const [restored] = await prefs.pull()
  assert.equal(restored.timeZone, 'Pacific/Auckland')
  assert.deepEqual(plain(restored.sidePins), sidePins)
  const reloaded = prefsHarness(undefined, stored, undefined, localStorage)
  const [current] = await reloaded.pull()
  assert.deepEqual(plain(current.sidePins), sidePins)
})

function sharedPrefs(initial) {
  let stored = { prefs: initial, version: 1 }
  return {
    get: () => stored,
    post: changes => (stored = { prefs: { ...stored.prefs, ...changes }, version: stored.version + 1 }),
  }
}

test('tabs 1: a rejected 20,001-character draft survives another tab saving theme', async () => {
  const tabs = storage({ tabs: true })
  const id = '%1:first-thread'
  const server = sharedPrefs({ drafts: { [id]: { text: 'Last synced draft', at: 1 } } })
  const text = 'x'.repeat(20_001)
  const a = prefsHarness(undefined, server.get, changes => {
    assert.equal(changes.drafts[id].text, text)
    throw new api.ApiError(400, 'Invalid preference: drafts.')
  }, tabs.tab())
  const batches = []
  const b = prefsHarness(undefined, server.get, changes => {
    batches.push(changes)
    return server.post(changes)
  }, tabs.tab())
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateA(() => ({ drafts: { [id]: { text, at: 2 } } }))
  await a.flush()
  await settle()
  const adopted = b.render()[0].drafts[id].text
  assert.equal(a.queued(), null)
  updateB(() => ({ theme: 'dark' }))
  await b.flush()
  a.close()

  const reloaded = prefsHarness(undefined, server.get, undefined, tabs.tab())
  const [current] = await reloaded.pull()
  assert.equal(current.drafts[id].text === text, true, 'the entire rejected draft survives reload and pull')
  assert.equal(adopted === text, true, 'B shows the draft from A')
  assert.deepEqual(batches, [{ theme: 'dark' }])
  assert.equal(reloaded.queued(), null)
})

test('tabs 2: a device text size survives another tab saving theme', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({})
  const a = prefsHarness(undefined, server.get, undefined, tabs.tab())
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateA(() => ({ textSize: 'large' }))
  await settle()
  const adopted = b.render()[0].textSize
  updateB(() => ({ theme: 'dark' }))
  await b.flush()
  a.close()

  const [current] = await prefsHarness(undefined, server.get, undefined, tabs.tab()).pull()
  assert.equal(current.textSize, 'large', 'reload keeps the device preference')
  assert.equal(adopted, 'large', 'B adopts the device preference')
})

test('tabs 3: a rejected pin note survives another tab receiving server pins', async () => {
  const tabs = storage({ tabs: true })
  const serverPins = [{ pane: '%1', note: 'Last synced note' }]
  const sidePins = [{ pane: '%1', note: 'x'.repeat(61) }]
  const server = sharedPrefs({ sidePins: serverPins })
  const a = prefsHarness(undefined, server.get, changes => {
    assert.deepEqual(changes, { sidePins })
    throw new api.ApiError(400, 'Invalid preference: sidePins.')
  }, tabs.tab())
  const bStorage = tabs.tab()
  const b = prefsHarness(undefined, server.get, server.post, bStorage)
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateA(() => ({ sidePins }))
  await a.flush()
  await settle()

  const writtenPins = []
  const setItem = bStorage.setItem
  bStorage.setItem = (key, value) => {
    if (key === prefsKey) writtenPins.push(JSON.parse(value).sidePins)
    setItem(key, value)
  }
  updateB(() => ({ theme: 'dark' }))
  await b.flush()
  a.close()
  const [current] = await prefsHarness(undefined, server.get, undefined, tabs.tab()).pull()
  assert.deepEqual(plain(current.sidePins), sidePins)
  assert.deepEqual(server.get().prefs.sidePins, serverPins)
  assert.deepEqual(writtenPins, [sidePins], 'B only writes the theme change over the local note')
})

function rejectedPinTabs() {
  const tabs = storage({ tabs: true })
  const sidePins = [{ pane: '%1', note: 'x'.repeat(61) }]
  const server = sharedPrefs({ sidePins: [{ pane: '%1', note: 'Last synced note' }] })
  const a = prefsHarness(undefined, server.get, () => {
    throw new api.ApiError(400, 'Invalid preference: sidePins.')
  }, tabs.tab())
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const reload = async () => (await prefsHarness(undefined, server.get, undefined, tabs.tab()).pull())[0]
  return { sidePins, server, a, b, reload }
}

test('tabs 3b: B saves theme before A hears that its pin note is rejected', async () => {
  const { sidePins, a, b, reload } = rejectedPinTabs()
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateA(() => ({ sidePins }))
  await settle()
  updateB(() => ({ theme: 'dark' }))
  await b.flush()
  await settle()
  await a.flush()
  await settle()
  a.close()
  assert.deepEqual(plain((await reload()).sidePins), sidePins, 'reload keeps the rejected note')
})

test('tabs 3c: B pulls a newer server version before A hears that its pin note is rejected', async () => {
  const { sidePins, server, a, b, reload } = rejectedPinTabs()
  const [, updateA] = await a.pull()
  await b.pull()
  server.post({ seen: { '%9': 5 } })  // another device
  updateA(() => ({ sidePins }))
  await settle()
  await b.pull()
  await settle()
  await a.flush()
  await settle()
  a.close()
  assert.deepEqual(plain((await reload()).sidePins), sidePins, 'reload keeps the rejected note')
})

test('tabs 3d: an idle tab pulls a newer server version after another tab marked its pin note rejected', async () => {
  const { sidePins, server, a, b, reload } = rejectedPinTabs()
  const [, updateA] = await a.pull()
  await b.pull()
  updateA(() => ({ sidePins }))
  await a.flush()
  await settle()
  server.post({ seen: { '%9': 5 } })  // another device
  await b.pull()
  await settle()
  a.close()
  assert.deepEqual(plain((await reload()).sidePins), sidePins, 'reload keeps the rejected note')
})

test('tabs 3e: a rejected draft survives when B saves or pulls before A hears the rejection', async () => {
  for (const order of ['save', 'pull']) {
    const tabs = storage({ tabs: true })
    const id = '%1:first-thread', other = '%2:first-thread'
    const text = 'x'.repeat(20_001)
    const server = sharedPrefs({ drafts: { [id]: { text: 'Last synced draft', at: 1 } } })
    const check = changes => {
      if (Object.values(changes.drafts ?? {}).some(draft => draft.text.length > 20_000)) {
        throw new api.ApiError(400, 'Invalid preference: drafts.')
      }
      return server.post(changes)
    }
    const posts = []
    const a = prefsHarness(undefined, server.get, check, tabs.tab())
    const b = prefsHarness(undefined, server.get, changes => { posts.push(Object.keys(changes)); return check(changes) }, tabs.tab())
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()
    const at = Date.now() / 1000
    server.post({ drafts: { ...server.get().prefs.drafts, [other]: { text: 'Other device', at } } })
    updateA(current => ({ drafts: { ...current.drafts, [id]: { text, at: at + 1 } } }))
    await settle()
    if (order === 'save') {
      updateB(() => ({ theme: 'dark' }))
      await b.flush()
    } else await b.pull()
    await settle()
    const shown = plain(b.render()[0].drafts)
    await a.flush()
    await settle()
    if (b.retryDelay() !== undefined) await b.flush()
    a.close()
    b.close()
    const [current] = await prefsHarness(undefined, server.get, undefined, tabs.tab()).pull()
    assert.equal(current.drafts[id].text === text, true, `${order}: reload keeps all 20,001 characters`)
    assert.equal(current.drafts[other].text, 'Other device', `${order}: reload keeps the other device's draft`)
    assert.equal(shown[id].text === text, true, `${order}: B keeps showing the draft from A`)
    assert.equal(shown[other].text, 'Other device', `${order}: B shows the other device's draft`)
    assert.deepEqual(posts, order === 'save' ? [['theme']] : [], `${order}: B leaves the draft from A to A`)
  }
})

test('tabs 3f: the guard ends when the other tab saves, so a later server change arrives', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ theme: 'light' })
  const a = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateA] = await a.pull()
  await b.pull()
  updateA(() => ({ theme: 'dark' }))
  await a.flush()
  await settle()
  assert.equal(b.render()[0].theme, 'dark')
  server.post({ theme: 'light' })  // another device
  await b.pull()
  assert.equal(b.render()[0].theme, 'light')
})

test('a pull keeps a setting marker while another tab’s change to that setting waits', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ theme: 'light' })
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  await b.pull()
  const c = prefsHarness(undefined, offline, offline, tabs.tab())
  const [, updateC] = await c.pull()
  updateC(() => ({ theme: 'dark' }))  // offline: it stays queued
  await settle()
  c.localStorage.setItem(rejectedKey, JSON.stringify({ keys: ['theme'] }))
  server.post({ seen: { '%9': 5 } })  // another device
  const [current] = await b.pull()
  assert.equal(current.theme, 'dark', 'the queued choice is not reverted')
  assert.deepEqual(JSON.parse(b.localStorage.getItem(rejectedKey)), { keys: ['theme'] }, 'the marker waits for that save')
  assert.deepEqual(JSON.parse(b.localStorage.getItem(pendingKey)), { theme: 'dark' }, 'the choice is still queued')
})

test('prefs takes the server answer for a key it just sent', async () => {
  let stored = { prefs: { seen: { '%9': 7 } }, version: 1 }
  // The server keeps the newest time per pane, so its answer can differ from what was sent.
  const post = changes => (stored = {
    prefs: { ...stored.prefs, ...changes, seen: { ...stored.prefs.seen, ...changes.seen } }, version: stored.version + 1 })
  const a = prefsHarness(undefined, () => stored, post)
  const [, update] = await a.pull()
  post({ seen: { '%8': 3 } })  // another device
  update(current => ({ seen: { ...current.seen, '%1': 5 } }))
  await a.flush()
  assert.deepEqual(plain(a.render()[0].seen), { '%9': 7, '%8': 3, '%1': 5 })
})

test('storage always queues or marks a pin note that the server has not taken', async () => {
  const localStorage = storage()
  const sidePins = [{ pane: '%1', note: 'x'.repeat(61) }]
  const server = sharedPrefs({ sidePins: [] })
  const read = key => JSON.parse(localStorage.getItem(key) ?? '{}')
  const uncovered = []  // writes after which another tab would find the note stored, not queued and not marked
  const check = key => {
    if (plain(read(prefsKey).sidePins ?? null) !== null && JSON.stringify(read(prefsKey).sidePins) === JSON.stringify(sidePins)
      && !('sidePins' in read(pendingKey)) && !(read(rejectedKey).keys ?? []).includes('sidePins')) uncovered.push(key)
  }
  const { setItem, removeItem } = localStorage
  localStorage.setItem = (key, value) => { setItem(key, value); check(key) }
  localStorage.removeItem = key => { removeItem(key); check(key) }
  const a = prefsHarness(undefined, server.get, () => {
    throw new api.ApiError(400, 'Invalid preference: sidePins.')
  }, localStorage)
  const [, update] = await a.pull()
  update(() => ({ sidePins }))
  await a.flush()
  assert.deepEqual(uncovered, [])
  assert.deepEqual(a.saved().sidePins, sidePins)
  assert.deepEqual(read(rejectedKey).keys, ['sidePins'])
})

test('tabs 4: another tab flushing a different key leaves the offline queue for reload', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({})
  const a = prefsHarness(undefined, offline, offline, tabs.tab())
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateA(() => ({ showPaths: true }))
  await a.flush()
  assert.deepEqual(JSON.parse(a.queued()), { showPaths: true })
  updateB(() => ({ theme: 'dark' }))
  await b.flush()
  assert.deepEqual(JSON.parse(a.queued()), { showPaths: true })
  a.close()

  const posted = []
  const reloaded = prefsHarness(undefined, server.get, changes => {
    posted.push(changes)
    return server.post(changes)
  }, tabs.tab())
  await reloaded.pull()
  assert.deepEqual(posted, [{ showPaths: true }])
  assert.equal(reloaded.queued(), null)
})

test('tabs 5: forgetting a theme rejection leaves another tab’s drafts marker', async () => {
  const tabs = storage({ tabs: true })
  const bStorage = tabs.tab()
  bStorage.setItem(rejectedKey, JSON.stringify(['theme']))
  const server = sharedPrefs({ theme: 'light' })
  const b = prefsHarness(undefined, offline, server.post, bStorage)
  const a = prefsHarness(undefined, offline, () => {
    throw new api.ApiError(400, 'Invalid preference: drafts.')
  }, tabs.tab())
  const [, updateB] = await b.pull()
  const [, updateA] = await a.pull()
  updateA(() => ({ drafts: { '%1:first-thread': { text: 'Local draft', at: 2 } } }))
  await a.flush()
  const markersBefore = JSON.parse(bStorage.getItem(rejectedKey)).keys
  updateB(() => ({ theme: 'dark' }))
  await b.flush()
  assert.deepEqual(JSON.parse(bStorage.getItem(rejectedKey))?.keys, ['drafts'])
  assert.deepEqual(new Set(markersBefore), new Set(['theme', 'drafts']))
})

test('a blocked marker write protects the local value for this visit and goes in with the next write', async () => {
  const localStorage = storage()
  localStorage.setItem(rejectedKey, JSON.stringify(['layout']))
  const setItem = localStorage.setItem
  let blocked = true
  localStorage.setItem = (key, value) => {
    if (blocked && key === rejectedKey) throw new Error('Blocked')
    setItem(key, value)
  }
  const server = sharedPrefs({ sidePins: [] })
  const sidePins = [{ pane: '%1', note: 'x'.repeat(61) }]
  const a = prefsHarness(undefined, server.get, changes => {
    if ('sidePins' in changes) throw new api.ApiError(400, 'Invalid preference: sidePins.')
    return server.post(changes)
  }, localStorage)
  const [, update] = await a.pull()
  update(() => ({ sidePins }))
  await a.flush()
  update(() => ({ layout: { active: '$1' } }))  // saved, so its marker goes; that write is blocked too
  await a.flush()
  assert.deepEqual(JSON.parse(localStorage.getItem(rejectedKey)), ['layout'])
  blocked = false
  server.post({ theme: 'dark' })
  await a.pull()
  assert.deepEqual(a.saved().sidePins, sidePins)

  update(() => ({ theme: 'light' }))  // a key with no marker of its own
  await a.flush()
  assert.deepEqual(JSON.parse(localStorage.getItem(rejectedKey)), { keys: ['sidePins'] },
    'the next marker write adds the missed marker and removes the missed one')
  a.close()
  server.post({ seen: { '%9': 5 } })  // another device
  const [current] = await prefsHarness(undefined, server.get, undefined, localStorage).pull()
  assert.deepEqual(plain(current.sidePins), sidePins, 'reload keeps the note')
})

test('a blocked time zone marker keeps its rejected zone when the next marker write works', async () => {
  const localStorage = storage()
  const setItem = localStorage.setItem
  let blocked = true
  localStorage.setItem = (key, value) => {
    if (blocked && key === rejectedKey) throw new Error('Blocked')
    setItem(key, value)
  }
  const attempted = 'America/Coyhaique'
  const a = prefsHarness(undefined, offline, changes => {
    throw new api.ApiError(400, `Invalid preference: ${Object.keys(changes)[0]}.`)
  }, localStorage)
  const [, update] = await a.pull()
  update(() => ({ timeZone: attempted }))
  await a.flush()
  assert.equal(localStorage.getItem(rejectedKey), null)
  blocked = false
  update(() => ({ sidePins: [{ pane: '%1', note: 'x'.repeat(61) }] }))
  await a.flush()
  assert.deepEqual(JSON.parse(localStorage.getItem(rejectedKey)), { keys: ['timeZone', 'sidePins'], zone: attempted })
  a.close()
  assert.equal(prefsHarness(undefined, offline, undefined, localStorage).render()[2], attempted, 'a reload still names the rejected zone')
})

test('tabs 6: theme follows another tab while the selected chat stays put', async () => {
  const tabs = storage({ tabs: true })
  const a = prefsHarness(undefined, offline, offline, tabs.tab())
  const b = prefsHarness({ selected: '%2' }, offline, offline, tabs.tab())
  const [, updateA] = await a.pull()
  await b.pull()
  updateA(() => ({ selected: '%1', theme: 'dark' }))
  await settle()
  const [current] = b.render()
  assert.equal(current.theme, 'dark')
  assert.equal(current.selected, '%2')
})

test('tabs 7: a newer theme cancels an unsent edit and lets an in-flight edit settle', async () => {
  const tabs = storage({ tabs: true })
  const { promise, resolve } = Promise.withResolvers()
  const clock = round6Clock()
  const posts = []
  const a = prefsHarness(undefined, offline, offline, tabs.tab(), clock)
  const b = prefsHarness(undefined, offline, changes => { posts.push(changes); return promise }, tabs.tab(), clock)
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateB(() => ({ theme: 'dark' }))
  updateA(() => ({ theme: 'light', textSize: 'small' }))
  await settle()
  assert.equal(b.render()[0].textSize, 'small')
  await b.flush()
  assert.equal(b.render()[0].theme, 'light')
  assert.deepEqual(posts, [])

  updateB(() => ({ theme: 'dark' }))
  const saving = b.flush()
  updateA(() => ({ theme: 'system', textSize: 'large' }))
  await settle()
  assert.equal(b.render()[0].textSize, 'large')
  assert.equal(b.render()[0].theme, 'dark')
  assert.deepEqual(posts, [{ theme: 'dark' }])
  resolve({ prefs: { theme: 'dark' }, version: 1 })
  await saving
})

test('tabs 8: two writers in one document preserve both writes without storage events', () => {
  const localStorage = storage()
  const a = prefsHarness(undefined, offline, offline, localStorage)
  const b = prefsHarness(undefined, offline, offline, localStorage)
  const [, updateA] = a.render()
  const [, updateB] = b.render()
  updateA(() => ({ textSize: 'large' }))
  updateB(() => ({ theme: 'dark' }))
  const [reloaded] = prefsHarness(undefined, offline, offline, localStorage).render()
  assert.equal(reloaded.textSize, 'large')
  assert.equal(reloaded.theme, 'dark')
})

test('prefs merges drafts by conversation and timestamp even while drafts are pending', async () => {
  const tabs = storage({ tabs: true })
  const a = prefsHarness(undefined, offline, offline, tabs.tab())
  const b = prefsHarness(undefined, offline, offline, tabs.tab())
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  const first = '%1:first-thread', second = '%1:second-thread', third = '%2:first-thread'
  const at = Date.now() / 1000
  const cleared = { text: '', at: at + 2 }
  const local = { text: 'Local conversation', at }
  const other = { text: 'Other conversation', at }
  updateB(() => ({ drafts: { [first]: cleared, [second]: local } }))
  updateA(() => ({ drafts: {
    [first]: { text: 'Older draft', at },
    [second]: { text: 'Same time', at },
    [third]: other,
  } }))
  await settle()
  const expected = { [first]: cleared, [second]: local, [third]: other }
  assert.deepEqual(a.saved().drafts, expected)
  assert.deepEqual(plain(b.render()[0].drafts), expected)
})

test('a late storage event keeps this tab’s newer draft and adds the other tab’s draft', async () => {
  const tabs = storage({ tabs: true })
  const a = prefsHarness(undefined, offline, offline, tabs.tab())
  const b = prefsHarness(undefined, offline, offline, tabs.tab())
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  const fromA = '%1:first-thread', fromB = '%2:first-thread'
  const at = Date.now() / 1000
  const draft = (id, text, time) => current => ({ drafts: { ...current.drafts, [id]: { text, at: time } } })
  updateB(draft(fromB, 'Older B draft', at))
  await settle()
  updateA(draft(fromA, 'A draft', at + 1))  // its event carries B's older draft
  updateB(draft(fromB, 'Newer B draft', at + 2))  // before that event arrives
  await settle()
  const drafts = plain(b.render()[0].drafts)
  assert.equal(drafts[fromB].text, 'Newer B draft')
  assert.equal(drafts[fromA].text, 'A draft')
})

test('a draft write drops old cleared drafts from storage and keeps a recent one', () => {
  const localStorage = storage()
  const at = Date.now() / 1000
  const drafts = { '%1:old': { text: '', at: at - 3 * 24 * 3600 }, '%1:recent': { text: '', at: at - 60 }, '%1:kept': { text: 'Old text', at: 1 } }
  const tab = prefsHarness({ drafts }, offline, offline, localStorage)
  const [, update] = tab.render()
  update(() => ({ drafts: { '%2:new': { text: 'New', at } } }))
  assert.deepEqual(Object.keys(tab.saved().drafts).sort(), ['%1:kept', '%1:recent', '%2:new'])
})

test('prefs drops a removed optional value and ignores unrelated, cleared and malformed storage events', async () => {
  const tabs = storage({ tabs: true })
  const aStorage = tabs.tab()
  const bStorage = tabs.tab()
  const a = prefsHarness({ timeZone: 'Europe/London' }, offline, offline, aStorage)
  const b = prefsHarness(undefined, offline, offline, bStorage)
  const [, update] = await a.pull()
  await b.pull()
  update(() => ({ timeZone: undefined, recentTabs: ['%1'] }))
  await settle()
  const { _at, ...saved } = a.saved()
  assert.ok(_at)
  assert.deepEqual(saved, { recentTabs: ['%1'] })
  assert.equal(b.render()[0].timeZone, undefined)
  assert.deepEqual(plain(b.render()[0].recentTabs), ['%1'])

  const event = { type: 'storage', key: prefsKey, oldValue: null, newValue: '{"theme":"dark"}', storageArea: bStorage }
  bStorage.dispatchEvent({ ...event, key: 'other' })
  bStorage.dispatchEvent({ ...event, storageArea: aStorage })
  bStorage.dispatchEvent({ ...event, newValue: 'broken' })
  bStorage.dispatchEvent({ ...event, key: null, oldValue: null, newValue: null })
  aStorage.removeItem(prefsKey)
  await settle()
  assert.equal(b.render()[0].theme, 'system')
  assert.deepEqual(plain(b.render()[0].recentTabs), ['%1'])
  assert.equal(b.saved(), null, 'adopting prefs does not write storage')
})

test('stored prefs reader follows same-window and cross-tab events without writing or pulling', async () => {
  const tabs = storage({ tabs: true })
  const localStorage = tabs.tab()
  localStorage.setItem('tether.drafts', JSON.stringify({ '%1': 'Legacy draft' }))
  let writes = 0
  let requests = 0
  const setItem = localStorage.setItem
  localStorage.setItem = (key, value) => { writes++; setItem(key, value) }
  const removeItem = localStorage.removeItem
  localStorage.removeItem = key => { writes++; removeItem(key) }
  const request = () => { requests++; return offline() }
  const reader = prefsHarness(undefined, request, request, localStorage, { reader: true })
  reader.mount()
  assert.equal(reader.render().voiceSound, true)
  assert.equal(writes, 0, 'mount does not migrate the separate legacy draft key')

  const writer = prefsHarness(undefined, offline, offline, localStorage)
  const [, update] = writer.render()
  assert.equal(writer.saved().drafts['%1'].text, 'Legacy draft')
  assert.deepEqual(Object.keys(writer.saved()).filter(key => key !== '_at'), ['drafts'])
  update(() => ({ voiceSound: false }))
  assert.equal(reader.render().voiceSound, false)
  const before = writes
  tabs.tab().setItem(prefsKey, JSON.stringify({ ...writer.saved(), voiceOff: true }))
  await settle()
  assert.equal(reader.render().voiceOff, true)
  assert.equal(writes, before, 'the reader never writes in response to events')
  assert.equal(requests, 0)
  reader.close()
  update(() => ({ voiceSound: true }))
  assert.equal(reader.render().voiceSound, false, 'unmount removes the same-window listener')
})

function renderTimeZoneSetting(rejectedZone) {
  const React = require('react')
  const { renderToStaticMarkup } = require('react-dom/server')
  const setting = { exports: {} }
  const imports = {
    react: React, 'react/jsx-runtime': require('react/jsx-runtime'),
    './SelectMenu': { SelectMenu: () => React.createElement('button', {}, 'Time zone menu') },
    './zone': { ...zone, useTetherZone: zone.tetherZone },
  }
  runInNewContext(ts.transpileModule(readFileSync('src/TimeZoneSetting.tsx', 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
  }).outputText, { exports: setting.exports, require: name => imports[name] })
  return renderToStaticMarkup(React.createElement(setting.exports.TimeZoneSetting, { onChange() {}, rejectedZone }))
}

test('Time zone settings renders a live status below the menu after rejection', () => {
  zone.setTetherZone('Pacific/Auckland')
  const html = renderTimeZoneSetting('America/Coyhaique')
  assert.match(html, /<\/button><div role="status"><p[^>]*>Tether could not use America\/Coyhaique on the server\. It still uses Pacific\/Auckland\.<\/p><\/div>/)
})

test('prefs flush keeps the sent batch on disk and preserves newer changes when the save settles', () => Promise.all([
  testFlush(null, {}, {}, 0, 0),
  testFlush(new api.ApiError(400, 'Invalid preference: waitingOrder.'), {}, { theme: 'dark' }, 1, 1),
  testFlush(new api.ApiError(400, 'Invalid preference: waitingOrder.'),
    { waitingOrder: 'oldest', theme: 'light' }, { waitingOrder: 'oldest', theme: 'light' }, 1, 1),
  testFlush(new api.ApiError(400, 'Rejected body'), {}, {}, 0, 1),
  testFlush(new Error('Offline'), { theme: 'light' }, { waitingOrder: 'newest', theme: 'light' }, 1, 0),
]))

for (const [key, initial, accepted, rejected] of [
  ['sidePins', [{ pane: '%1', note: 'Initial' }], [{ pane: '%1', note: 'Accepted' }], [{ pane: '%1', note: 'x'.repeat(61) }]],
  ['hosts', [], [{ name: 'Accepted', url: 'https://example.test' }], [{ name: 'x'.repeat(41), url: 'https://example.test' }]],
]) {
  test(`B517 review: an older successful ${key} POST leaves a newer rejection protected`, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({ [key]: initial })
    const reply = Promise.withResolvers()
    const b = prefsHarness(undefined, server.get, changes => {
      const response = server.post(changes)
      return reply.promise.then(() => response)
    }, tabs.tab())
    const a = prefsHarness(undefined, server.get, () => {
      throw new api.ApiError(400, `Invalid preference: ${key}.`)
    }, tabs.tab())
    const [, updateB] = await b.pull()
    const [, updateA] = await a.pull()
    updateB(() => ({ [key]: accepted }))
    const savingB = b.flush()
    await settle()
    updateA(() => ({ [key]: rejected }))
    await a.flush()
    await settle()
    assert.deepEqual(a.saved()[key], rejected, 'the rejected value is still on disk')
    assert.deepEqual(JSON.parse(a.localStorage.getItem(rejectedKey)).keys, [key], 'A wrote a rejection marker')
    assert.equal(a.localStorage.getItem(pendingKey), null, 'A already removed its rejected entry from the queue')
    reply.resolve()
    await savingB
    await settle()
    const reload = prefsHarness(undefined, server.get, server.post, tabs.tab())
    const [current] = await reload.pull()
    assert.deepEqual(plain(current[key]), rejected, 'reload preserves the newer local-only value after B gets its older success')
  })
}

test('B517 review: an older rejected setting cannot replace a newer queued setting', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ timeZone: 'America/New_York' })
  const reply = Promise.withResolvers()
  const b = prefsHarness(undefined, server.get, () => reply.promise, tabs.tab())
  const a = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateB] = await b.pull()
  const [, updateA] = await a.pull()
  updateB(() => ({ timeZone: 'Invalid/Zone' }))
  const savingB = b.flush()
  await settle()
  updateA(() => ({ timeZone: 'Pacific/Auckland' }))
  await settle()
  reply.reject(new api.ApiError(400, 'Invalid preference: timeZone.'))
  await savingB
  await settle()
  const queuedZone = JSON.parse(a.queued()).timeZone
  const zoneBeforeSave = a.saved().timeZone
  await a.flush()
  const zoneAfterSave = a.saved().timeZone
  assert.deepEqual({ queuedZone, zoneBeforeSave, zoneAfterSave }, {
    queuedZone: 'Pacific/Auckland', zoneBeforeSave: 'Pacific/Auckland', zoneAfterSave: 'Pacific/Auckland',
  })
})

test('B517 review: a late unrelated POST snapshot cannot roll back a newer synced pin note', async () => {
  const tabs = storage({ tabs: true })
  const initial = [{ pane: '%1', note: 'Initial note' }]
  const edited = [{ pane: '%1', note: 'Newer synced note' }]
  const server = sharedPrefs({ sidePins: initial, theme: 'light' })
  const reply = Promise.withResolvers()
  const a = prefsHarness(undefined, server.get, changes => {
    const response = server.post(changes)
    return reply.promise.then(() => response)
  }, tabs.tab())
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateA(() => ({ theme: 'dark' }))
  const savingA = a.flush()
  await settle()
  updateB(() => ({ sidePins: edited }))
  await b.flush()
  await settle()
  assert.deepEqual(plain(a.render()[0].sidePins), edited, 'A has adopted B’s edit before it receives its old response')
  assert.deepEqual(JSON.parse(b.queued()), { theme: 'dark' }, 'B has settled and removed its pins from the queue')
  reply.resolve()
  await savingA
  await settle()
  await b.pull()
  assert.deepEqual({
    server: server.get().prefs.sidePins, disk: b.saved().sidePins, current: plain(b.render()[0].sidePins),
  }, { server: edited, disk: edited, current: edited })
})

test('B517 review: marker quota failure cannot expose a rejected pin note to another tab', async () => {
  const tabs = storage({ tabs: true })
  const initial = [{ pane: '%1', note: 'Last synced note' }]
  const edited = [{ pane: '%1', note: 'x'.repeat(61) }]
  const server = sharedPrefs({ sidePins: initial })
  const aStorage = tabs.tab()
  const { setItem } = aStorage
  let atQuota = false
  aStorage.setItem = (key, value) => {
    if (atQuota && key === rejectedKey) throw new DOMException('Quota reached', 'QuotaExceededError')
    setItem(key, value)
  }
  const a = prefsHarness(undefined, server.get, () => {
    atQuota = true
    throw new api.ApiError(400, 'Invalid preference: sidePins.')
  }, aStorage)
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateA] = await a.pull()
  await b.pull()
  updateA(() => ({ sidePins: edited }))
  await a.flush()
  await settle()
  assert.deepEqual(a.saved().sidePins, edited, 'A still has the edit after the marker write fails')
  assert.equal(aStorage.getItem(rejectedKey), null, 'the marker write failed')
  atQuota = false
  server.post({ theme: 'dark' })
  await b.pull()
  await settle()
  assert.deepEqual(a.saved().sidePins, edited, 'B must preserve the edit before A can retry the marker write')
})

for (const [key, initial, accepted, rejected] of [
  ['sidePins', [{ pane: '%1', note: 'Initial' }], [{ pane: '%1', note: 'Accepted' }], [{ pane: '%1', note: 'x'.repeat(61) }]],
  ['hosts', [], [{ name: 'Accepted', url: 'https://example.test' }], [{ name: 'x'.repeat(41), url: 'https://example.test' }]],
]) {
  test(`a debounced ${key} save keeps the newer rejected edit`, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({ [key]: initial })
    const reply = Promise.withResolvers()
    const b = prefsHarness(undefined, server.get, changes => {
      const response = server.post(changes)
      return reply.promise.then(() => response)
    }, tabs.tab())
    const a = prefsHarness(undefined, server.get, () => {
      throw new api.ApiError(400, `Invalid preference: ${key}.`)
    }, tabs.tab())
    const [, updateB] = await b.pull()
    const [, updateA] = await a.pull()
    updateB(() => ({ [key]: accepted }))
    await settle()
    updateA(() => ({ [key]: rejected }))
    await settle()
    const savingB = b.flush()
    await a.flush()
    await settle()
    assert.deepEqual(JSON.parse(a.localStorage.getItem(rejectedKey) ?? '{}').keys, [key], 'A marks its rejected edit before B hears back')
    reply.resolve()
    await savingB
    await settle()

    const [current] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
    assert.deepEqual(plain(current[key]), rejected, 'reload keeps the newer rejected edit')
  })
}

test('a late theme save keeps pins edited before the theme was sent', async () => {
  const tabs = storage({ tabs: true })
  const initial = [{ pane: '%1', note: 'Initial note' }]
  const edited = [{ pane: '%1', note: 'Newer synced note' }]
  const server = sharedPrefs({ sidePins: initial, theme: 'light' })
  const reply = Promise.withResolvers()
  const a = prefsHarness(undefined, server.get, changes => {
    const response = server.post(changes)
    return reply.promise.then(() => response)
  }, tabs.tab())
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateA(() => ({ theme: 'dark' }))
  updateB(() => ({ sidePins: edited }))
  await settle()
  const savingA = a.flush()
  await b.flush()
  await settle()
  reply.resolve()
  await savingA
  await settle()

  assert.deepEqual(server.get().prefs.sidePins, edited, 'the server keeps the newer pins')
  assert.deepEqual(b.saved().sidePins, edited, 'disk keeps the newer pins after the late POST reply')
  assert.deepEqual(plain(b.render()[0].sidePins), edited, 'B keeps showing the newer pins')
  const [currentA] = await a.pull()
  assert.deepEqual(plain(currentA.sidePins), edited, 'A shows the newer pins after a fresh pull')
})

test('a late pull keeps pins saved by another tab', async () => {
  const tabs = storage({ tabs: true })
  const initial = [{ pane: '%1', note: 'Initial note' }]
  const edited = [{ pane: '%1', note: 'Newer synced note' }]
  const server = sharedPrefs({ sidePins: initial, theme: 'light' })
  const reply = Promise.withResolvers()
  let holdNextGet = false
  const a = prefsHarness(undefined, () => {
    const response = server.get()
    if (!holdNextGet) return response
    holdNextGet = false
    return reply.promise.then(() => response)
  }, server.post, tabs.tab())
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  await a.pull()
  const [, updateB] = await b.pull()
  server.post({ theme: 'dark' })
  holdNextGet = true
  await a.pull()
  assert.equal(holdNextGet, false, 'A starts the held GET before B saves')
  updateB(() => ({ sidePins: edited }))
  await b.flush()
  await settle()
  reply.resolve()
  await settle()

  assert.deepEqual(b.saved().sidePins, edited, 'disk keeps the newer pins after the late GET reply')
  assert.deepEqual(plain(b.render()[0].sidePins), edited, 'B keeps showing the newer pins')
  const [currentA] = await a.pull()
  assert.deepEqual(plain(currentA.sidePins), edited, 'A shows the newer pins after a fresh pull')
})

test('a tab takes the rejected pin note before adding another pin', async () => {
  const tabs = storage({ tabs: true })
  const rejected = [{ pane: '%1', note: 'x'.repeat(61) }]
  const expected = [...rejected, { pane: '%2' }]
  const server = sharedPrefs({ sidePins: [{ pane: '%1', note: 'Initial' }] })
  const reply = Promise.withResolvers()
  const b = prefsHarness(undefined, server.get, changes => {
    const response = server.post(changes)
    return changes.sidePins.length === 1 ? reply.promise.then(() => response) : response
  }, tabs.tab())
  const a = prefsHarness(undefined, server.get, () => {
    throw new api.ApiError(400, 'Invalid preference: sidePins.')
  }, tabs.tab())
  const [, updateB] = await b.pull()
  const [, updateA] = await a.pull()
  updateB(() => ({ sidePins: [{ pane: '%1', note: 'Accepted' }] }))
  const savingB = b.flush()
  await settle()
  updateA(() => ({ sidePins: rejected }))
  await a.flush()
  await settle()
  reply.resolve()
  await savingB
  await settle()

  assert.deepEqual(plain(b.render()[0].sidePins), rejected, 'B takes the newer rejected note after its older save settles')
  updateB(current => ({ sidePins: [...current.sidePins, { pane: '%2' }] }))
  await b.flush()
  await settle()
  assert.deepEqual(server.get().prefs.sidePins, expected, 'B saves the long note and the added pin')
  const [current] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
  assert.deepEqual(plain(current.sidePins), expected, 'reload keeps the long note and the added pin')
})

for (const [key, initial, rejected] of [
  ['sidePins', [{ pane: '%1', note: 'Last synced note' }], [{ pane: '%1', note: 'x'.repeat(61) }]],
  ['hosts', [], [{ name: 'x'.repeat(41), url: 'https://example.test' }]],
]) {
  test(`a rejected ${key} edit stays queued until its marker can be written`, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({ [key]: initial })
    const aStorage = tabs.tab()
    const { setItem } = aStorage
    let atQuota = false
    aStorage.setItem = (storageKey, value) => {
      if (atQuota && storageKey === rejectedKey) throw new DOMException('Quota reached', 'QuotaExceededError')
      setItem(storageKey, value)
    }
    let posts = 0
    const a = prefsHarness(undefined, server.get, changes => {
      if (!(key in changes)) return server.post(changes)
      posts++
      atQuota = true
      throw new api.ApiError(400, `Invalid preference: ${key}.`)
    }, aStorage)
    const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
    const [, updateA] = await a.pull()
    await b.pull()
    updateA(() => ({ [key]: rejected }))
    await a.flush()
    await settle()
    const held = JSON.parse(b.queued() ?? '{}')
    assert.deepEqual(held[key], rejected, 'the queue keeps the rejected edit while the marker write fails')
    await a.pull()
    assert.equal(posts, 1, 'A does not send the held key again')

    atQuota = false
    await a.pull()
    assert.ok(JSON.parse(aStorage.getItem(rejectedKey) ?? '{}').keys?.includes(key), 'pull writes the marker after quota clears')
    assert.equal(Object.hasOwn(JSON.parse(a.queued() ?? '{}'), key), false, 'the queue drops the key after the marker is written')
  })
}

test('tabs settle competing edits to the same preference', async t => {
  const values = [
    ['sidePins', [{ pane: '%1', note: 'Initial' }], [{ pane: '%1', note: 'A note' }], [{ pane: '%1', note: 'B note' }]],
    ['theme', 'light', 'dark', 'system'],
    ['timeZone', 'America/New_York', 'Europe/Paris', 'Pacific/Auckland'],
  ]
  for (const [key, initial, editA, editB] of values) {
    for (const timing of ['before-send', 'in-flight']) {
      for (const outcomeB of ['queued', 'saved', 'rejected']) {
        for (const outcomeA of timing === 'before-send' ? ['cancelled'] : ['success', 'rejected']) {
          const cell = `${key}, ${timing}, B ${outcomeB}, A ${outcomeA}`
          await t.test(cell, async () => {
            const tabs = storage({ tabs: true })
            const server = sharedPrefs({ [key]: initial })
            const reply = Promise.withResolvers()
            const clock = round6Clock()
            const postsA = []
            const a = prefsHarness(undefined, server.get, changes => {
              postsA.push(changes)
              if (outcomeA === 'rejected') return reply.promise
              const response = server.post(changes)
              return reply.promise.then(() => response)
            }, tabs.tab(), clock)
            const b = prefsHarness(undefined, server.get, changes => {
              if (outcomeB === 'rejected') throw new api.ApiError(400, `Invalid preference: ${key}.`)
              return server.post(changes)
            }, tabs.tab(), clock)
            const [, updateA] = await a.pull()
            const [, updateB] = await b.pull()
            updateA(() => ({ [key]: editA }))
            await settle()
            if (timing === 'before-send') {
              updateB(() => ({ [key]: editB }))
              await settle()
            }
            const savingA = a.flush()
            if (timing === 'in-flight') {
              updateB(() => ({ [key]: editB }))
              await settle()
            }
            if (outcomeB !== 'queued') {
              await b.flush()
              await settle()
            }
            if (outcomeA === 'success') reply.resolve()
            if (outcomeA === 'rejected') reply.reject(new api.ApiError(400, `Invalid preference: ${key}.`))
            await savingA
            await settle()
            if (outcomeB === 'queued') {
              await b.flush()
              await settle()
            }
            const [currentA] = await a.pull()
            const [currentB] = await b.pull()
            const [currentC] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()

            const content = key === 'sidePins'
            const acceptedB = outcomeB !== 'rejected'
            const expected = acceptedB || content ? editB : outcomeA === 'success' ? editA : initial
            const onServer = server.get().prefs[key]
            const markers = JSON.parse(a.localStorage.getItem(rejectedKey) ?? '{}').keys ?? []
            assert.deepEqual(postsA, timing === 'in-flight' ? [{ [key]: editA }] : [], `${cell}: A's requests`)
            assert.deepEqual(a.saved()[key], expected, `${cell}: disk value`)
            assert.deepEqual(plain(currentA[key]), expected, `${cell}: A's value`)
            assert.deepEqual(plain(currentB[key]), expected, `${cell}: B's value`)
            assert.deepEqual(plain(currentC[key]), expected, `${cell}: C's value after reload`)
            assert.deepEqual(onServer, acceptedB ? editB : outcomeA === 'success' ? editA : initial, `${cell}: server value`)
            assert.deepEqual(markers, content && JSON.stringify(expected) !== JSON.stringify(onServer) ? [key] : [],
              `${cell}: shared markers`)
            assert.equal(a.queued(), null, `${cell}: shared queue is empty`)
          })
        }
      }
    }
  }
})

for (const [key, initial, rejected, replacement, external] of [
  ['sidePins', [{ pane: '%1', note: 'Last synced note' }], [{ pane: '%1', note: 'x'.repeat(61) }],
    [{ pane: '%2', note: 'B pin' }], [{ pane: '%3', note: 'Other device' }]],
  ['hosts', [], [{ name: 'x'.repeat(41), url: 'https://example.test' }],
    [{ name: 'B host', url: 'https://b.example.test' }], [{ name: 'Other device', url: 'https://c.example.test' }]],
]) {
  test(`another tab replaces a held ${key} edit`, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({ [key]: initial })
    const aStorage = tabs.tab()
    const { setItem } = aStorage
    let atQuota = false
    aStorage.setItem = (storageKey, value) => {
      if (atQuota && storageKey === rejectedKey) throw new DOMException('Quota reached', 'QuotaExceededError')
      setItem(storageKey, value)
    }
    const a = prefsHarness(undefined, server.get, () => {
      atQuota = true
      throw new api.ApiError(400, `Invalid preference: ${key}.`)
    }, aStorage)
    const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()
    updateA(() => ({ [key]: rejected }))
    await a.flush()
    await settle()
    assert.deepEqual(JSON.parse(a.queued() ?? '{}')[key], rejected, 'the queue holds the rejected edit')
    assert.equal(aStorage.getItem(rejectedKey), null, 'the marker write failed')

    updateB(() => ({ [key]: replacement }))
    await b.flush()
    await settle()
    atQuota = false
    await a.pull()
    await settle()
    assert.ok(!JSON.parse(aStorage.getItem(rejectedKey) ?? '{}').keys?.includes(key), 'the replacement has no rejection marker')
    assert.equal(Object.hasOwn(JSON.parse(a.queued() ?? '{}'), key), false, 'the queue no longer holds the key')
    assert.deepEqual(a.saved()[key], replacement, 'disk keeps B’s replacement')
    assert.deepEqual(server.get().prefs[key], replacement, 'the server keeps B’s replacement')
    assert.deepEqual(plain(a.render()[0][key]), replacement, 'A shows B’s replacement')

    server.post({ [key]: external })
    await a.pull()
    await settle()
    assert.deepEqual(a.saved()[key], external, 'disk takes the other device’s edit')
    assert.deepEqual(plain(a.render()[0][key]), external, 'A shows the other device’s edit')
  })
}

test('tabs accept a server version reset', async () => {
  const tabs = storage({ tabs: true })
  const versionKey = 'tmux-chat.prefs.version'
  let server = sharedPrefs({ theme: 'light' })
  server.post({ theme: 'system' })
  server.post({ theme: 'dark' })
  server.post({ theme: 'light' })
  server.post({ theme: 'dark' })
  const get = () => server.get()
  const post = changes => server.post(changes)
  const a = prefsHarness(undefined, get, post, tabs.tab())
  const b = prefsHarness(undefined, get, post, tabs.tab())
  await a.pull()
  const [, updateB] = await b.pull()
  assert.equal(a.localStorage.getItem(versionKey), '5')

  server = sharedPrefs({ theme: 'system' })
  await a.pull()
  await settle()
  assert.equal(a.saved().theme, 'system', 'disk applies the reset')
  assert.equal(a.render()[0].theme, 'system', 'A applies the reset')
  assert.equal(b.render()[0].theme, 'system', 'B sees the reset')
  assert.equal(a.localStorage.getItem(versionKey), '1')

  updateB(() => ({ theme: 'light' }))
  await b.flush()
  await settle()
  assert.equal(server.get().version, 2)
  assert.equal(a.saved().theme, 'light', 'disk takes the new edit')
  assert.equal(a.render()[0].theme, 'light', 'A shows the new edit')
  assert.equal(b.render()[0].theme, 'light', 'B shows the new edit')
})

test('a late restore keeps pins saved by another tab', async () => {
  const tabs = storage({ tabs: true })
  const versionKey = 'tmux-chat.prefs.version'
  const initial = [{ pane: '%1', note: 'Initial' }]
  const edited = [{ pane: '%1', note: 'B note' }]
  const server = sharedPrefs({ sidePins: initial, theme: 'light' })
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateB] = await b.pull()
  assert.equal(b.localStorage.getItem(versionKey), '1')

  const reply = Promise.withResolvers()
  let gets = 0
  const a = prefsHarness(undefined, () => {
    gets++
    if (gets === 1) throw new TypeError('Failed to fetch')
    const response = server.get()
    return gets === 2 ? reply.promise.then(() => response) : response
  }, () => {
    throw new api.ApiError(400, 'Invalid preference: theme.')
  }, tabs.tab())
  const [, updateA] = await a.pull()
  assert.equal(gets, 1, 'A only tried its initial GET')
  updateA(() => ({ theme: 'dark' }))
  const savingA = a.flush()
  await settle()
  assert.equal(gets, 2, 'A starts the held restore GET before B saves')

  updateB(() => ({ sidePins: edited }))
  await b.flush()
  await settle()
  assert.equal(b.localStorage.getItem(versionKey), '2')
  reply.resolve()
  await savingA
  await settle()
  assert.deepEqual(b.saved().sidePins, edited, 'disk keeps the newer pins')
  assert.deepEqual(plain(b.render()[0].sidePins), edited, 'B keeps the newer pins')
  assert.equal(b.localStorage.getItem(versionKey), '2', 'the restore GET leaves the newer version')

  const [currentA] = await a.pull()
  await settle()
  assert.equal(currentA.theme, 'light', 'the fresh GET restores the theme')
  assert.deepEqual(plain(currentA.sidePins), edited, 'the fresh GET keeps the newer pins')
  assert.ok(!JSON.parse(a.localStorage.getItem(rejectedKey) ?? '{}').keys?.includes('theme'), 'the fresh GET clears the theme marker')
})

test('a rejected setting leaves the queue when its marker write fails', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ theme: 'light' })
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  await b.pull()

  const aStorage = tabs.tab()
  const { setItem } = aStorage
  let atQuota = false
  aStorage.setItem = (key, value) => {
    if (atQuota && key === rejectedKey) throw new DOMException('Quota reached', 'QuotaExceededError')
    setItem(key, value)
  }
  const reply = Promise.withResolvers()
  let gets = 0
  const a = prefsHarness(undefined, () => {
    gets++
    if (gets === 1) throw new TypeError('Failed to fetch')
    return reply.promise.then(server.get)
  }, () => {
    atQuota = true
    throw new api.ApiError(400, 'Invalid preference: theme.')
  }, aStorage)
  const [, updateA] = await a.pull()
  assert.equal(gets, 1, 'A only tried its initial GET')
  updateA(() => ({ theme: 'dark' }))
  const savingA = a.flush()
  await settle()
  assert.equal(gets, 2, 'A starts the held restore GET')
  assert.equal(Object.hasOwn(JSON.parse(a.queued() ?? '{}'), 'theme'), false, 'the queue does not hold the rejected theme')

  atQuota = false
  reply.resolve()
  await savingA
  await settle()
  assert.equal(a.render()[0].theme, 'light', 'A shows the restored theme')
  assert.equal(b.render()[0].theme, 'light', 'B takes the restored theme')
  assert.equal(b.saved().theme, 'light', 'disk holds the restored theme')
  assert.ok(!JSON.parse(aStorage.getItem(rejectedKey) ?? '{}').keys?.includes('theme'), 'no theme marker remains')
  assert.equal(a.queued(), null, 'the queue is empty')
})

test('an older rejected zone shows no notice after another tab edits it', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ timeZone: 'America/New_York' })
  const reply = Promise.withResolvers()
  const b = prefsHarness(undefined, server.get, () => reply.promise, tabs.tab())
  const a = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateB] = await b.pull()
  const [, updateA] = await a.pull()
  updateB(() => ({ timeZone: 'Invalid/Zone' }))
  const savingB = b.flush()
  await settle()
  updateA(() => ({ timeZone: 'Pacific/Auckland' }))
  await settle()
  reply.reject(new api.ApiError(400, 'Invalid preference: timeZone.'))
  await savingB
  await settle()
  assert.equal(b.render()[2], undefined, 'B shows no zone notice')
  assert.equal(b.render()[0].timeZone, 'Pacific/Auckland', 'B takes the newer queued zone')
  assert.ok(!JSON.parse(b.localStorage.getItem(rejectedKey) ?? '{}').keys?.includes('timeZone'), 'the newer zone has no rejection marker')
  const queuedZone = JSON.parse(a.queued()).timeZone
  const zoneBeforeSave = a.saved().timeZone
  await a.flush()
  const zoneAfterSave = a.saved().timeZone
  assert.deepEqual({ queuedZone, zoneBeforeSave, zoneAfterSave }, {
    queuedZone: 'Pacific/Auckland', zoneBeforeSave: 'Pacific/Auckland', zoneAfterSave: 'Pacific/Auckland',
  })
})

for (const order of ['B rejected first', 'A retried first']) for (const [key, initial, rejected, replacement, external] of [
  ['sidePins', [{ pane: '%1', note: 'Last synced note' }], [{ pane: '%1', note: 'x'.repeat(61) }],
    [{ pane: '%2', note: 'y'.repeat(61) }], [{ pane: '%3', note: 'Other device' }]],
  ['hosts', [], [{ name: 'x'.repeat(41), url: 'https://example.test' }],
    [{ name: 'y'.repeat(41), url: 'https://b.example.test' }], [{ name: 'Other device', url: 'https://c.example.test' }]],
]) {
  test(`a rejected replacement of a held ${key} edit keeps its marker, ${order}`, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({ [key]: initial })
    const aStorage = tabs.tab()
    const { setItem } = aStorage
    let atQuota = false
    aStorage.setItem = (storageKey, value) => {
      if (atQuota && storageKey === rejectedKey) throw new DOMException('Quota reached', 'QuotaExceededError')
      setItem(storageKey, value)
    }
    const a = prefsHarness(undefined, server.get, () => {
      atQuota = true
      throw new api.ApiError(400, `Invalid preference: ${key}.`)
    }, aStorage)
    const b = prefsHarness(undefined, server.get, () => { throw new api.ApiError(400, `Invalid preference: ${key}.`) }, tabs.tab())
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()
    updateA(() => ({ [key]: rejected }))
    await a.flush()
    await settle()
    updateB(() => ({ [key]: replacement }))
    await settle()
    if (order === 'A retried first') { await a.pull(); await settle() }
    await b.flush()
    await settle()
    assert.ok(JSON.parse(tabs.tab().getItem(rejectedKey) ?? '{}').keys?.includes(key), 'B wrote its marker')
    atQuota = false
    await a.pull()
    await settle()
    assert.ok(JSON.parse(aStorage.getItem(rejectedKey) ?? '{}').keys?.includes(key), 'B’s marker survives A’s retry')
    server.post({ [key]: external })
    await a.pull()
    await b.pull()
    await settle()
    const reload = prefsHarness(undefined, server.get, server.post, tabs.tab())
    const [current] = await reload.pull()
    assert.deepEqual(plain(current[key]), replacement, 'reload keeps B’s rejected value')
  })
}

function mergingServer(initial) {
  let stored = { prefs: initial, version: 1 }
  return {
    get: () => stored,
    post: changes => {
      const prefs = { ...stored.prefs, ...changes }
      if (changes.drafts) {
        const drafts = { ...(stored.prefs.drafts ?? {}) }
        for (const [id, draft] of Object.entries(changes.drafts)) {
          if (!drafts[id] || draft.at >= drafts[id].at) drafts[id] = draft
        }
        prefs.drafts = drafts
      }
      return (stored = { prefs, version: stored.version + 1 })
    },
  }
}

for (const bEdits of ['another conversation', 'the same conversation']) {
  test(`a held drafts edit survives another tab saving a draft in ${bEdits}`, async () => {
    const tabs = storage({ tabs: true })
    const x = '%1:x-thread'
    const y = '%2:y-thread'
    const server = mergingServer({ drafts: { [x]: { text: 'Last synced draft', at: 1 } } })
    const long = 'x'.repeat(20_001)
    const tooLong = changes => Object.values(changes.drafts ?? {}).some(draft => draft.text.length > 20_000)
    const aStorage = tabs.tab()
    const { setItem } = aStorage
    let atQuota = false
    aStorage.setItem = (storageKey, value) => {
      if (atQuota && storageKey === rejectedKey) throw new DOMException('Quota reached', 'QuotaExceededError')
      setItem(storageKey, value)
    }
    const a = prefsHarness(undefined, server.get, changes => {
      if (tooLong(changes)) {
        atQuota = true
        throw new api.ApiError(400, 'Invalid preference: drafts.')
      }
      return server.post(changes)
    }, aStorage)
    const b = prefsHarness(undefined, server.get, changes => {
      if (tooLong(changes)) throw new api.ApiError(400, 'Invalid preference: drafts.')
      return server.post(changes)
    }, tabs.tab())
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()
    updateA(current => ({ drafts: { ...current.drafts, [x]: { text: long, at: 2 } } }))
    await a.flush()
    await settle()
    assert.equal('drafts' in JSON.parse(aStorage.getItem(pendingKey) ?? '{}'), true, 'the queue holds A’s rejected drafts')
    assert.equal(aStorage.getItem(rejectedKey), null, 'the marker write failed')

    const bId = bEdits === 'another conversation' ? y : x
    updateB(current => ({ drafts: { ...current.drafts, [bId]: { text: 'B draft', at: 3 } } }))
    await settle()
    await b.flush()
    await settle()
    atQuota = false
    await a.pull()
    await settle()
    server.post({ drafts: { '%3:z-thread': { text: 'Other device', at: 4 } } })
    await a.pull()
    await b.pull()
    await settle()
    const c = prefsHarness(undefined, server.get, server.post, tabs.tab())
    const [cNow] = await c.pull()
    await settle()

    const disk = JSON.parse(aStorage.getItem(prefsKey)).drafts
    const marked = (JSON.parse(aStorage.getItem(rejectedKey) ?? '{}').keys ?? []).includes('drafts')
    if (bEdits === 'another conversation') {
      assert.equal(disk[x]?.text === long, true, 'disk keeps A’s long draft')
      assert.equal(a.render()[0].drafts[x]?.text === long, true, 'A keeps its long draft')
      assert.equal(cNow.drafts[x]?.text === long, true, 'C keeps A’s long draft')
      assert.equal(disk[y]?.text, 'B draft', 'disk keeps B’s draft')
      assert.equal(cNow.drafts[y]?.text, 'B draft', 'C keeps B’s draft')
      assert.equal(marked, true, 'disk holds the drafts marker')
      assert.equal('drafts' in JSON.parse(aStorage.getItem(pendingKey) ?? '{}'), false, 'the queue no longer holds drafts')
    } else {
      assert.equal(disk[x]?.text, 'B draft', 'disk shows B’s newer draft')
      assert.equal(a.render()[0].drafts[x]?.text, 'B draft', 'A shows B’s newer draft')
      assert.equal(b.render()[0].drafts[x]?.text, 'B draft', 'B shows its newer draft')
      assert.equal(cNow.drafts[x]?.text, 'B draft', 'C shows B’s newer draft')
      assert.equal(server.get().prefs.drafts[x]?.text, 'B draft', 'the server shows B’s newer draft')
      assert.equal(cNow.drafts['%3:z-thread']?.text, 'Other device', 'C shows the other device’s draft')
      assert.equal(marked, false, 'disk has no drafts marker')
      assert.equal(aStorage.getItem(pendingKey), null, 'the queue is empty')
    }
  })
}
// Append to ui/test_prefs_flush.cjs in a separate clone, then run from ui/:
// node --test --test-isolation=none --test-name-pattern="review round 3" test_prefs_flush.cjs
for (const [key, earlier, accepted, replacement] of [
  ['sidePins', [{ pane: '%1', note: 'x'.repeat(61) }], [{ pane: '%1', note: 'Accepted' }], [{ pane: '%2', note: 'y'.repeat(61) }]],
  ['hosts', [{ name: 'x'.repeat(41), url: 'https://a.example.test' }], [{ name: 'Accepted', url: 'https://b.example.test' }],
    [{ name: 'y'.repeat(41), url: 'https://c.example.test' }]],
]) {
  test(`review round 3: a failed marker removal cannot clear a later ${key} rejection`, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({ [key]: [] })
    const bStorage = tabs.tab()
    bStorage.setItem(prefsKey, JSON.stringify({ [key]: earlier }))
    bStorage.setItem(rejectedKey, JSON.stringify({ keys: [key] }))
    const { getItem, setItem, removeItem } = bStorage
    let blocked = false
    bStorage.getItem = name => {
      if (blocked) throw new DOMException('Storage blocked', 'SecurityError')
      return getItem(name)
    }
    bStorage.setItem = (name, value) => {
      if (blocked) throw new DOMException('Storage blocked', 'SecurityError')
      setItem(name, value)
    }
    bStorage.removeItem = name => {
      if (blocked) throw new DOMException('Storage blocked', 'SecurityError')
      removeItem(name)
    }
    const reply = Promise.withResolvers()
    const b = prefsHarness(undefined, server.get, changes => {
      const response = server.post(changes)
      return reply.promise.then(() => response)
    }, bStorage)
    const a = prefsHarness(undefined, server.get, () => {
      throw new api.ApiError(400, `Invalid preference: ${key}.`)
    }, tabs.tab())
    const [, updateB] = await b.pull()
    const [, updateA] = await a.pull()
    updateB(() => ({ [key]: accepted }))
    const savingB = b.flush()
    await settle()
    blocked = true
    reply.resolve()
    await savingB
    blocked = false
    assert.deepEqual(JSON.parse(getItem(rejectedKey)).keys, [key], 'B could not remove the old marker')
    assert.deepEqual(server.get().prefs[key], accepted, 'B really did save its edit')

    updateA(() => ({ [key]: replacement }))
    await a.flush()
    await settle()
    assert.deepEqual(JSON.parse(getItem(rejectedKey)).keys, [key], 'A’s new edit is rejected and marked')
    assert.deepEqual(a.saved()[key], replacement)
    assert.equal(a.queued(), null)

    await b.pull()
    await settle()
    const marked = (JSON.parse(getItem(rejectedKey) ?? '{}').keys ?? []).includes(key)
    const reload = prefsHarness(undefined, server.get, server.post, tabs.tab())
    const [current] = await reload.pull()
    assert.deepEqual({ marked, value: plain(current[key]) }, { marked: true, value: replacement },
      'B’s delayed marker retry must leave A’s replacement protected')
  })
}

test('review round 3: a rejected time zone must restore the latest server copy', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ timeZone: 'America/New_York' })
  const a = prefsHarness(undefined, server.get, () => {
    throw new api.ApiError(400, 'Invalid preference: timeZone.')
  }, tabs.tab())
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateB(() => ({ timeZone: 'Pacific/Auckland' }))
  await b.flush()
  await settle()
  assert.equal(a.render()[0].timeZone, 'Pacific/Auckland', 'A already shows the newer setting')
  updateA(() => ({ timeZone: 'Invalid/Zone' }))
  await a.flush()
  await settle()
  await b.pull()
  assert.deepEqual({
    server: server.get().prefs.timeZone, disk: b.saved().timeZone, current: b.render()[0].timeZone,
  }, { server: 'Pacific/Auckland', disk: 'Pacific/Auckland', current: 'Pacific/Auckland' })
})

test('review round 3: a successful edit supersedes its old rejection after a prefs write fails', async () => {
  const tabs = storage({ tabs: true })
  const initial = [{ pane: '%1', note: 'x'.repeat(61) }]
  const replacement = [{ pane: '%1', note: 'Fixed' }, { pane: '%2', note: 'A new pin' }]
  const server = sharedPrefs({ sidePins: [] })
  const aStorage = tabs.tab()
  aStorage.setItem(prefsKey, JSON.stringify({ sidePins: initial }))
  aStorage.setItem(rejectedKey, JSON.stringify({ keys: ['sidePins'] }))
  const { setItem } = aStorage
  let prefsAtQuota = false
  aStorage.setItem = (key, value) => {
    if (prefsAtQuota && key === prefsKey) throw new DOMException('Quota reached', 'QuotaExceededError')
    setItem(key, value)
  }
  const a = prefsHarness(undefined, server.get, server.post, aStorage)
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateA] = await a.pull()
  await b.pull()
  prefsAtQuota = true
  updateA(() => ({ sidePins: replacement }))
  assert.deepEqual(a.saved().sidePins, initial, 'the prefs write failed')
  assert.deepEqual(JSON.parse(a.queued()).sidePins, replacement, 'the queue write succeeded')
  prefsAtQuota = false
  await a.flush()
  await settle()
  assert.deepEqual(server.get().prefs.sidePins, replacement, 'the replacement saved successfully')
  assert.equal(a.queued(), null)
  const [current] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
  assert.deepEqual({
    marked: JSON.parse(aStorage.getItem(rejectedKey) ?? '{}').keys?.includes('sidePins') ?? false,
    pins: plain(current.sidePins),
  }, { marked: false, pins: replacement })
})

function round4RejectedStorage(tabs, key, value) {
  const disk = tabs.tab()
  disk.setItem(prefsKey, JSON.stringify({ [key]: value }))
  disk.setItem(rejectedKey, JSON.stringify({ keys: [key] }))
  return disk
}

function round4HeldSave(tabs, server, key, earlier) {
  const disk = round4RejectedStorage(tabs, key, earlier)
  const { getItem, setItem, removeItem } = disk
  let blocked = false
  disk.getItem = name => {
    if (blocked) throw new DOMException('Storage blocked', 'SecurityError')
    return getItem(name)
  }
  disk.setItem = (name, value) => {
    if (blocked) throw new DOMException('Storage blocked', 'SecurityError')
    setItem(name, value)
  }
  disk.removeItem = name => {
    if (blocked) throw new DOMException('Storage blocked', 'SecurityError')
    removeItem(name)
  }
  const reply = Promise.withResolvers()
  const b = prefsHarness(undefined, server.get, changes => {
    const response = server.post(changes)
    return key in changes ? reply.promise.then(() => response) : response
  }, disk)
  return { b, disk, reply, setBlocked: value => { blocked = value } }
}

const round4Values = [
  ['sidePins', [{ pane: '%1', note: 'x'.repeat(61) }], [{ pane: '%1', note: 'Accepted' }],
    [{ pane: '%2', note: 'y'.repeat(61) }], [{ pane: '%1', note: 'Fixed' }, { pane: '%2', note: 'A new pin' }],
    [{ pane: '%2', note: 'Fixed again' }]],
  ['hosts', [{ name: 'x'.repeat(41), url: 'https://a.example.test' }], [{ name: 'Accepted', url: 'https://b.example.test' }],
    [{ name: 'y'.repeat(41), url: 'https://c.example.test' }], [{ name: 'Fixed', url: 'https://a.example.test' }],
    [{ name: 'Fixed again', url: 'https://a.example.test' }]],
]

const round4Reject = key => () => { throw new api.ApiError(400, `Invalid preference: ${key}.`) }
const round4Post = (server, changes) => server.post(changes)

async function editAtQuota({ key, earlier, fixed }, post, postB = round4Reject(key)) {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ [key]: [] })
  const disk = round4RejectedStorage(tabs, key, earlier)
  const { setItem } = disk
  let prefsAtQuota = false
  disk.setItem = (name, value) => {
    if (prefsAtQuota && name === prefsKey) throw new DOMException('Quota reached', 'QuotaExceededError')
    setItem(name, value)
  }
  const a = prefsHarness(undefined, server.get, changes => post(server, changes), disk)
  const b = prefsHarness(undefined, server.get, changes => postB(server, changes), tabs.tab())
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  prefsAtQuota = true
  updateA(() => ({ [key]: structuredClone(fixed) }))
  assert.deepEqual(a.saved()[key], earlier, 'the prefs write failed')
  assert.deepEqual(JSON.parse(a.queued())[key], fixed, 'the queue write succeeded')
  return { tabs, server, disk, a, b, updateA, updateB, clearQuota: () => { prefsAtQuota = false } }
}

for (const [key, earlier, accepted, replacement, fixed] of round4Values) {
  const reject = round4Reject(key)
  const values = { key, earlier, fixed }

  test(`round 4: B saving another key does not replay a failed ${key} marker removal`, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({ [key]: [] })
    const { b, disk, reply, setBlocked } = round4HeldSave(tabs, server, key, earlier)
    const a = prefsHarness(undefined, server.get, reject, tabs.tab())
    const [, updateB] = await b.pull()
    const [, updateA] = await a.pull()
    updateB(() => ({ [key]: structuredClone(accepted) }))
    const savingB = b.flush()
    await settle()
    setBlocked(true)
    reply.resolve()
    await savingB
    setBlocked(false)
    assert.deepEqual(JSON.parse(disk.getItem(rejectedKey)).keys, [key], 'B could not remove the old marker')
    assert.deepEqual(server.get().prefs[key], accepted, 'B really did save its edit')

    updateA(() => ({ [key]: structuredClone(replacement) }))
    await a.flush()
    await settle()
    assert.deepEqual(JSON.parse(disk.getItem(rejectedKey)).keys, [key], 'A’s new edit is rejected and marked')
    assert.deepEqual(a.saved()[key], replacement)
    assert.equal(a.queued(), null)

    updateB(() => ({ theme: 'dark' }))
    await b.flush()
    await settle()
    assert.equal(server.get().prefs.theme, 'dark')
    assert.deepEqual(JSON.parse(disk.getItem(rejectedKey) ?? '{}').keys, [key], 'disk keeps A’s marker')
    assert.deepEqual(plain(b.render()[0][key]), replacement, 'B shows A’s replacement')
    const [current] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
    assert.deepEqual(plain(current[key]), replacement, 'reload shows A’s replacement')
  })

  test(`round 4: a failed ${key} marker removal after a failed prefs write still lands`, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({ [key]: [] })
    const { b, disk, reply, setBlocked } = round4HeldSave(tabs, server, key, earlier)
    const a = prefsHarness(undefined, server.get, reject, tabs.tab())
    const [, updateB] = await b.pull()
    await a.pull()
    setBlocked(true)
    updateB(() => ({ [key]: structuredClone(accepted) }))
    const savingB = b.flush()
    await settle()
    reply.resolve()
    await savingB
    setBlocked(false)
    assert.deepEqual(JSON.parse(disk.getItem(rejectedKey)).keys, [key], 'B could not remove the old marker')
    assert.deepEqual(JSON.parse(disk.getItem(prefsKey))[key], earlier, 'B could not write the accepted value')

    await b.pull()
    assert.deepEqual(server.get().prefs[key], accepted)
    assert.equal(JSON.parse(disk.getItem(rejectedKey) ?? '{}').keys?.includes(key) ?? false, false, 'disk has no marker')
    assert.deepEqual(JSON.parse(disk.getItem(prefsKey))[key], accepted, 'disk shows the accepted value')
    assert.equal(b.queued(), null)
    const [current] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
    assert.deepEqual(plain(current[key]), accepted, 'reload shows the accepted value')
  })

  test(`round 4: a successful ${key} edit supersedes its old rejection after a prefs write fails`, async () => {
    const { tabs, server, disk, a, clearQuota } = await editAtQuota(values, round4Post)
    clearQuota()
    await a.flush()
    await settle()
    assert.deepEqual(server.get().prefs[key], fixed, 'the replacement saved successfully')
    assert.equal(a.queued(), null)
    const [current] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
    assert.equal(JSON.parse(disk.getItem(rejectedKey) ?? '{}').keys?.includes(key) ?? false, false, 'disk has no marker')
    assert.deepEqual(plain(current[key]), fixed, 'reload shows the replacement')
  })

  test(`round 4: a rejected ${key} edit reaches disk after a prefs write fails`, async () => {
    const { tabs, server, disk, a, clearQuota } = await editAtQuota(values, reject)
    clearQuota()
    await a.flush()
    await settle()
    assert.equal(a.queued(), null)
    assert.deepEqual(JSON.parse(disk.getItem(rejectedKey) ?? '{}').keys, [key], 'disk has the marker')
    assert.deepEqual(JSON.parse(disk.getItem(prefsKey))[key], fixed, 'disk shows the replacement')
    const [current] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
    assert.deepEqual(plain(current[key]), fixed, 'reload shows the replacement')
  })

  test(`round 4: another tab's ${key} edit wins over a refused prefs write`, async () => {
    const reply = Promise.withResolvers()
    const { tabs, server, disk, a, b, updateB, clearQuota } = await editAtQuota(values, (server, changes) => {
      const response = server.post(changes)
      return reply.promise.then(() => response)
    })
    const savingA = a.flush()
    await settle()
    clearQuota()
    updateB(() => ({ [key]: structuredClone(replacement) }))
    await b.flush()
    await settle()
    reply.resolve()
    await savingA
    await settle()

    assert.deepEqual(server.get().prefs[key], fixed, 'the server has A’s replacement')
    assert.deepEqual(JSON.parse(disk.getItem(prefsKey))[key], replacement, 'disk shows B’s value')
    assert.deepEqual(JSON.parse(disk.getItem(rejectedKey) ?? '{}').keys, [key], 'disk keeps B’s marker')
    assert.deepEqual(plain(a.render()[0][key]), replacement, 'A shows B’s value')
    assert.equal(a.queued(), null)
    const [current] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
    assert.deepEqual(plain(current[key]), replacement, 'reload shows B’s value')
  })
}

test('round 4: a rejected scheme must restore the latest server copy', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ scheme: 'claude' })
  const a = prefsHarness(undefined, server.get, () => {
    throw new api.ApiError(400, 'Invalid preference: scheme.')
  }, tabs.tab())
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateB(() => ({ scheme: 'ocean' }))
  await b.flush()
  await settle()
  assert.equal(a.render()[0].scheme, 'ocean', 'A already shows the newer setting')
  updateA(() => ({ scheme: 'x'.repeat(61) }))
  await a.flush()
  await settle()
  await b.pull()
  assert.deepEqual({
    server: server.get().prefs.scheme, disk: b.saved().scheme, current: b.render()[0].scheme,
  }, { server: 'ocean', disk: 'ocean', current: 'ocean' })
  assert.equal(a.render()[0].scheme, 'ocean', 'A restored the newer setting')
})

test('round 4: a rejected time zone restores a copy that another tab pulled', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ timeZone: 'America/New_York' })
  const a = prefsHarness(undefined, server.get, () => {
    throw new api.ApiError(400, 'Invalid preference: timeZone.')
  }, tabs.tab())
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateA] = await a.pull()
  await b.pull()
  server.post({ timeZone: 'Pacific/Auckland' })
  await b.pull()
  await settle()
  assert.equal(a.render()[0].timeZone, 'Pacific/Auckland', 'A took the newer setting from disk')
  updateA(() => ({ timeZone: 'Invalid/Zone' }))
  await a.flush()
  await settle()
  assert.deepEqual({
    a: a.render()[0].timeZone, b: b.render()[0].timeZone, disk: b.saved().timeZone,
  }, { a: 'Pacific/Auckland', b: 'Pacific/Auckland', disk: 'Pacific/Auckland' })
})

test('round 4: a failed restore GET leaves the time zone marker for the next pull', async () => {
  const tabs = storage({ tabs: true })
  const disk = tabs.tab()
  const server = sharedPrefs({ timeZone: 'America/New_York' })
  let failRestore = false
  const a = prefsHarness(undefined, () => {
    if (failRestore) {
      failRestore = false
      throw new Error('Network unavailable')
    }
    return server.get()
  }, () => {
    failRestore = true
    throw new api.ApiError(400, 'Invalid preference: timeZone.')
  }, disk)
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateB(() => ({ timeZone: 'Pacific/Auckland' }))
  await b.flush()
  await settle()
  assert.equal(a.render()[0].timeZone, 'Pacific/Auckland', 'A already shows the newer setting')
  updateA(() => ({ timeZone: 'Invalid/Zone' }))
  await a.flush()
  assert.deepEqual(JSON.parse(disk.getItem(rejectedKey) ?? '{}').keys, ['timeZone'], 'disk keeps the marker after the failed GET')
  assert.equal(failRestore, false, 'the restore GET used the one-shot failure')

  await a.pull()
  assert.equal(JSON.parse(disk.getItem(rejectedKey) ?? '{}').keys?.includes('timeZone') ?? false, false, 'disk has no marker')
  assert.equal(a.render()[0].timeZone, 'Pacific/Auckland')
  assert.equal(a.saved().timeZone, 'Pacific/Auckland')
  await b.pull()
  assert.deepEqual({
    current: b.render()[0].timeZone, disk: b.saved().timeZone,
  }, { current: 'Pacific/Auckland', disk: 'Pacific/Auckland' })
})

function round4bRefusePrefsWrites(disk, refuses) {
  const { setItem } = disk
  disk.setItem = (name, value) => {
    if (name === prefsKey && refuses(value)) throw new DOMException('Quota reached', 'QuotaExceededError')
    setItem(name, value)
  }
}

function round4bRefuseMarkerWrites(disk) {
  const { setItem, removeItem } = disk
  let marksFull = false
  const check = name => {
    if (name === rejectedKey && marksFull) throw new DOMException('Quota reached', 'QuotaExceededError')
  }
  disk.setItem = (name, value) => {
    check(name)
    setItem(name, value)
  }
  disk.removeItem = name => {
    check(name)
    removeItem(name)
  }
  return value => { marksFull = value }
}

function round4bMarksBlocked(tabs, server, key, earlier) {
  const disk = round4RejectedStorage(tabs, key, earlier)
  const setMarksFull = round4bRefuseMarkerWrites(disk)
  let hold
  const b = prefsHarness(undefined, server.get, changes =>
    hold ? hold.promise.then(() => server.post(changes)) : server.post(changes), disk)
  const reject = round4Reject(key)
  const a = prefsHarness(undefined, server.get, changes =>
    key in changes ? reject() : server.post(changes), tabs.tab())
  return { a, b, disk, setMarksFull, holdSave: () => (hold = Promise.withResolvers()) }
}

const round4bHasMarker = (disk, key) => JSON.parse(disk.getItem(rejectedKey) ?? '{}').keys?.includes(key) ?? false

async function round4bReload(tabs, server, key) {
  const [current] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
  return plain(current[key])
}

for (const [key, earlier, accepted, replacement, fixed, fixed2] of round4Values) {
  const reject = round4Reject(key)
  const values = { key, earlier, fixed }

  test(`round 4b: a theme edit after the quota clears lets the ${key} edit supersede its rejection`, async () => {
    const { tabs, server, disk, a, updateA, clearQuota } = await editAtQuota(values, round4Post)
    clearQuota()
    updateA(() => ({ theme: 'dark' }))
    await a.flush()
    await settle()

    assert.deepEqual(server.get().prefs[key], fixed)
    assert.equal(server.get().prefs.theme, 'dark')
    assert.deepEqual(a.saved()[key], fixed)
    assert.equal(round4bHasMarker(disk, key), false, 'disk has no marker')
    assert.equal(a.queued(), null)
    assert.deepEqual(await round4bReload(tabs, server, key), fixed)
  })

  test(`round 4b: two refused ${key} edits still supersede the old rejection`, async () => {
    const { tabs, server, disk, a, updateA, clearQuota } = await editAtQuota(values, round4Post)
    updateA(() => ({ [key]: structuredClone(fixed2) }))
    assert.deepEqual(a.saved()[key], earlier, 'the second prefs write also failed')

    clearQuota()
    await a.flush()
    await settle()
    assert.deepEqual(server.get().prefs[key], fixed2)
    assert.equal(round4bHasMarker(disk, key), false, 'disk has no marker')
    assert.equal(a.queued(), null)
    assert.deepEqual(await round4bReload(tabs, server, key), fixed2)
  })

  test(`round 4b: a refused ${key} marker removal lands after the prefs write lands first`, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({ [key]: [] })
    const disk = round4RejectedStorage(tabs, key, earlier)
    const setMarksFull = round4bRefuseMarkerWrites(disk)
    let prefsFull = false
    round4bRefusePrefsWrites(disk, () => prefsFull)
    const b = prefsHarness(undefined, server.get, server.post, disk)
    const [, updateB] = await b.pull()

    prefsFull = true
    setMarksFull(true)
    updateB(() => ({ [key]: structuredClone(accepted) }))
    await b.flush()
    assert.deepEqual(server.get().prefs[key], accepted)
    assert.deepEqual(b.saved()[key], earlier)
    assert.equal(round4bHasMarker(disk, key), true, 'the first marker removal failed')

    prefsFull = false
    await b.pull()
    assert.deepEqual(b.saved()[key], accepted)
    assert.equal(round4bHasMarker(disk, key), true, 'the prefs write landed while the marker removal was blocked')

    setMarksFull(false)
    await b.pull()
    assert.equal(round4bHasMarker(disk, key), false, 'the marker removal landed')
    assert.equal(b.queued(), null)
    assert.deepEqual(await round4bReload(tabs, server, key), accepted)
  })

  test(`round 4b: a ${key} edit lands when a larger refused write still fails`, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({ [key]: [] })
    const disk = round4RejectedStorage(tabs, key, earlier)
    const bigText = 'z'.repeat(5000)
    let mode
    round4bRefusePrefsWrites(disk, value => mode === 'full' || (mode === 'big' && value.includes(bigText)))
    const a = prefsHarness(undefined, server.get, server.post, disk)
    const [, updateA] = await a.pull()

    mode = 'full'
    updateA(() => ({ [key]: structuredClone(fixed) }))
    updateA(() => ({ drafts: { '%1:first-thread': { text: bigText, at: Date.now() } } }))
    mode = 'big'
    updateA(() => ({ [key]: structuredClone(fixed2) }))
    assert.deepEqual(a.saved()[key], fixed2, 'the smaller prefs write landed')

    await a.flush()
    await settle()
    assert.deepEqual(server.get().prefs[key], fixed2)
    assert.equal(round4bHasMarker(disk, key), false, 'disk has no marker')
  })

  test(`round 4b: a rejected ${key} edit reaches disk on the next pull`, async () => {
    const { tabs, server, disk, a, clearQuota } = await editAtQuota(values, reject)
    await a.flush()
    assert.equal(a.queued(), null)
    assert.equal(round4bHasMarker(disk, key), true, 'disk has the marker')
    assert.deepEqual(a.saved()[key], earlier, 'the prefs write is still blocked')

    clearQuota()
    await a.pull()
    assert.deepEqual(a.saved()[key], fixed, 'the pull wrote the rejected edit to disk')
    assert.equal(round4bHasMarker(disk, key), true, 'disk keeps the marker')
    assert.deepEqual(await round4bReload(tabs, server, key), fixed)
  })

  for (const [name, supersedeTheme] of [
    [`B's own save does not replay a failed ${key} marker removal over A's new marker`, false],
    [`B's late reply does not restore ${key} over A's new marker`, true],
  ]) {
    test(`round 4b: ${name}`, async () => {
      const tabs = storage({ tabs: true })
      const server = sharedPrefs({ [key]: [] })
      const { a, b, disk, setMarksFull, holdSave } = round4bMarksBlocked(tabs, server, key, earlier)
      const [, updateB] = await b.pull()
      const [, updateA] = await a.pull()

      setMarksFull(true)
      updateB(() => ({ [key]: structuredClone(accepted) }))
      await b.flush()
      assert.deepEqual(server.get().prefs[key], accepted)
      assert.equal(round4bHasMarker(disk, key), true, 'B could not remove the old marker')
      assert.deepEqual(b.saved()[key], accepted)

      const hold = holdSave()
      updateB(() => ({ theme: 'dark' }))
      const savingB = b.flush()
      await settle()
      if (supersedeTheme) {
        updateA(() => ({ theme: 'light' }))
        await a.flush()
        await settle()
      }
      updateA(() => ({ [key]: structuredClone(replacement) }))
      await a.flush()
      await settle()
      assert.equal(round4bHasMarker(disk, key), true, 'disk has A’s marker')
      assert.deepEqual(a.saved()[key], replacement)

      setMarksFull(false)
      hold.resolve()
      await savingB
      await settle()
      assert.equal(server.get().prefs.theme, 'dark')
      assert.equal(round4bHasMarker(disk, key), true, 'disk keeps A’s marker')
      assert.deepEqual(b.saved()[key], replacement)
      assert.deepEqual(plain(b.render()[0][key]), replacement)
      assert.deepEqual(await round4bReload(tabs, server, key), replacement)
    })
  }

  test(`round 4b: a refused ${key} write does not overwrite another tab's newer value after a rejection`, async () => {
    const { tabs, server, disk, a, b, updateB, clearQuota } = await editAtQuota(values, reject, round4Post)
    clearQuota()
    updateB(() => ({ [key]: structuredClone(accepted) }))
    await b.flush()
    await settle()
    await a.flush()
    await settle()

    assert.deepEqual(a.saved()[key], accepted)
    assert.equal(round4bHasMarker(disk, key), false, 'disk has no marker')
    assert.equal(a.queued(), null)
    assert.deepEqual(plain(b.render()[0][key]), accepted)
    assert.deepEqual(plain(a.render()[0][key]), accepted)
    assert.deepEqual(await round4bReload(tabs, server, key), accepted)
  })
}

test('round 4b: a server value that storage refused reaches disk with the next write', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ theme: 'light' })
  const disk = tabs.tab()
  let prefsFull = false
  round4bRefusePrefsWrites(disk, () => prefsFull)
  const a = prefsHarness(undefined, server.get, server.post, disk)
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateA] = await a.pull()
  await b.pull()

  server.post({ theme: 'dark' })
  prefsFull = true
  await a.pull()
  assert.equal(a.saved().theme, 'light', 'the pulled theme could not reach disk')

  prefsFull = false
  updateA(() => ({ scheme: 'ocean' }))
  assert.equal(a.saved().theme, 'dark', 'the local write also stores the server value that storage refused')
  await a.flush()
  await settle()
  assert.equal(a.saved().theme, 'dark')
  assert.equal(a.saved().scheme, 'ocean')
  assert.equal(b.render()[0].theme, 'dark')
})

test('round 4b: a pull restores a rejected time zone that another tab marked while the pull was in flight', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ timeZone: 'America/New_York' })
  const disk = tabs.tab()
  const setMarksFull = round4bRefuseMarkerWrites(disk)
  let hold
  const b = prefsHarness(undefined, () => hold ? hold.promise.then(() => server.get()) : server.get(), server.post, disk)
  await b.pull()

  const other = tabs.tab()
  other.setItem(rejectedKey, JSON.stringify({ keys: ['timeZone'], zone: 'Invalid/Old' }))
  setMarksFull(true)
  await b.pull()
  assert.equal(round4bHasMarker(disk, 'timeZone'), true, 'B could not remove the old marker')

  hold = Promise.withResolvers()
  const pulling = b.pull()
  await settle()
  other.setItem(prefsKey, JSON.stringify({ ...JSON.parse(other.getItem(prefsKey)), timeZone: 'Invalid/Zone' }))
  other.setItem(rejectedKey, JSON.stringify({ keys: ['timeZone'], zone: 'Invalid/Zone' }))
  setMarksFull(false)
  hold.resolve()
  await pulling
  await settle()

  assert.equal(b.saved().timeZone, 'America/New_York')
  assert.equal(round4bHasMarker(disk, 'timeZone'), false, 'disk has no time zone marker')
  assert.equal(b.render()[0].timeZone, 'America/New_York')
})

test('round 4c: a stale event from another tab does not undo this tab\'s newer local-only choice', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({})
  const batches = []
  const post = changes => {
    batches.push(changes)
    return server.post(changes)
  }
  const b = prefsHarness(undefined, server.get, post, tabs.tab())
  const c = prefsHarness(undefined, server.get, post, tabs.tab())
  const [, updateB] = await b.pull()
  const [, updateC] = await c.pull()

  updateC(() => ({ textSize: 'large' }))
  updateB(() => ({ textSize: 'small' }))
  await settle()

  assert.equal(b.saved().textSize, 'small')
  assert.equal(b.render()[0].textSize, 'small')
  assert.equal(c.render()[0].textSize, 'small')
  await b.flush()
  await c.flush()
  assert.deepEqual(batches, [])
})

test('round 4c: a stale event from an older pull does not replace the newer server value that this tab stored', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ theme: 'system' })
  let hold
  const b = prefsHarness(undefined, () => hold ? hold.promise.then(() => server.get()) : server.get(), server.post, tabs.tab())
  const c = prefsHarness(undefined, server.get, server.post, tabs.tab())
  let beforeLightEvent
  // Register before mount so this records B's state before its prefs listener handles the event.
  b.localStorage.addEventListener('storage', event => {
    if (event.key === prefsKey && JSON.parse(event.newValue)?.theme === 'light') {
      beforeLightEvent = { shown: b.render()[0].theme, saved: b.saved().theme }
    }
  })
  await b.pull()
  await c.pull()

  server.post({ theme: 'light' })
  hold = Promise.withResolvers()
  const pullingB = b.pull()
  await settle()

  // C's pull queues its settle callback before its GET response queues the storage event.
  await c.pull()
  assert.equal(c.saved().theme, 'light')
  server.post({ theme: 'dark' })
  hold.resolve()
  await pullingB
  await settle()

  assert.deepEqual(beforeLightEvent, { shown: 'dark', saved: 'dark' }, 'B stored and showed dark before handling the light event')
  // B's write queues its event to C after the first settle was queued.
  await settle()
  assert.equal(b.saved().theme, 'dark')
  assert.equal(b.render()[0].theme, 'dark')
  assert.equal(c.render()[0].theme, 'dark')
})

function round5PrefsQuota(disk) {
  let full = false
  round4bRefusePrefsWrites(disk, () => full)
  return value => { full = value }
}

function round5BlockReads(disk) {
  const { getItem, setItem, removeItem } = disk
  let blocked = false
  const check = () => {
    if (blocked) throw new DOMException('Storage blocked', 'SecurityError')
  }
  disk.getItem = key => {
    check()
    return getItem(key)
  }
  disk.setItem = (key, value) => {
    check()
    setItem(key, value)
  }
  disk.removeItem = key => {
    check()
    removeItem(key)
  }
  return value => { blocked = value }
}

function round5CountPrefsEvents(disk) {
  let count = 0
  disk.addEventListener('storage', event => {
    if (event.key === prefsKey) count++
  })
  return () => count
}

for (const [key, earlier, , replacement, fixed] of round4Values) {
  for (const accepted of [true, false]) {
    test(`round 5: a ${key} edit refused at quota after another tab's unseen write reaches disk after ${accepted ? 'acceptance' : 'rejection'}`, async () => {
      const tabs = storage({ tabs: true })
      const server = sharedPrefs({ [key]: [] })
      const disk = round4RejectedStorage(tabs, key, earlier)
      const setQuota = round5PrefsQuota(disk)
      const a = prefsHarness(undefined, server.get, accepted ? server.post : round4Reject(key), disk)
      const b = prefsHarness(undefined, server.get, round4Reject(key), tabs.tab())
      const [, updateA] = await a.pull()
      const [, updateB] = await b.pull()

      updateB(() => ({ [key]: structuredClone(replacement) }))
      await b.flush()
      assert.deepEqual(a.saved()[key], replacement, 'B already finished its edit')
      assert.deepEqual(plain(a.render()[0][key]), earlier, 'A has not received the storage event')

      setQuota(true)
      const edit = structuredClone(fixed)
      if (!accepted) {
        if (key === 'hosts') edit[0].name = 'z'.repeat(41)
        else edit[0].note = 'z'.repeat(61)
      }
      updateA(() => ({ [key]: edit }))
      assert.deepEqual(JSON.parse(a.queued())[key], edit, 'A successfully queued the later edit')
      assert.deepEqual(a.saved()[key], replacement, 'A could not write its edit to disk')
      setQuota(false)

      await settle()  // B's deferred event arrives while A's edit is still queued.
      await a.flush()
      await settle()
      assert.deepEqual(server.get().prefs[key], accepted ? edit : [], 'server handled A’s edit as expected')
      assert.equal(a.queued(), null, 'A finished its queue')
      const marker = JSON.parse(disk.getItem(rejectedKey) ?? '{}').keys ?? []
      const saved = a.saved()[key]
      const [reloaded] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
      assert.deepEqual({ marker, saved, reloaded: plain(reloaded[key]) },
        { marker: accepted ? [] : [key], saved: edit, reloaded: edit }, 'A’s later edit must reach disk and survive reload')
    })
  }
}

async function round5UnseenServerWrite(key, original, competing) {
  const tabs = storage({ tabs: true })
  const disk = tabs.tab()
  const server = sharedPrefs({ [key]: original })
  const countPrefsEvents = round5CountPrefsEvents(disk)
  const a = prefsHarness(undefined, server.get, server.post, disk)
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  await a.pull()
  const [, updateB] = await b.pull()

  updateB(() => ({ [key]: competing }))
  await b.flush()
  assert.equal(a.saved()[key], competing, 'B already stored and synced the other setting')
  assert.equal(a.render()[0][key], original, 'A has not received the storage event')
  return { disk, server, a, b, countPrefsEvents }
}

for (const [key, original, competing, newest] of [
  ['theme', 'system', 'dark', 'light'],
  ['scheme', 'claude', 'codex', 'chatgpt'],
]) {
  test(`round 5: a ${key} server value refused at quota retries against what disk holds`, async () => {
    const { disk, server, a } = await round5UnseenServerWrite(key, original, competing)
    server.post({ [key]: newest })

    const attempted = Promise.withResolvers()
    let full = true
    round4bRefusePrefsWrites(disk, () => {
      if (full) attempted.resolve()
      return full
    })
    disk.dispatchEvent(new Event('focus'))
    await attempted.promise
    assert.equal(a.render()[0][key], newest, 'A applied the newest server value')
    assert.equal(a.saved()[key], competing, 'A’s storage write failed')
    full = false

    await a.pull()
    assert.equal(a.saved()[key], newest, 'retry writes the newest server value')
    assert.equal(a.render()[0][key], newest, 'B’s delayed event keeps A on the newest value')
  })

  test(`round 5: a ${key} server value this tab already shows reaches disk after a refused write`, async () => {
    const { disk, server, a, b, countPrefsEvents } = await round5UnseenServerWrite(key, original, competing)
    const setQuota = round5PrefsQuota(disk)
    const eventsBeforePull = countPrefsEvents()
    server.post({ [key]: original })

    setQuota(true)
    await a.pull()
    assert.equal(a.render()[0][key], original, 'A still shows the original value')
    assert.equal(a.saved()[key], competing, 'A’s storage write failed')

    setQuota(false)
    await settle()
    assert.ok(countPrefsEvents() > eventsBeforePull, 'A received B’s delayed storage event')
    assert.equal(a.render()[0][key], original, 'B’s delayed event did not replace A’s value')

    await a.pull()
    assert.equal(a.saved()[key], original)
    assert.equal(a.render()[0][key], original)
    await settle()
    assert.equal(b.render()[0][key], original)
  })
}

for (const [key, , accepted, rejected] of round4Values) {
  for (const timing of ['while queued', 'after the flush']) {
    test(`round 5: a late ${key} event ${timing} does not discard a refused rejected edit`, async () => {
      const tabs = storage({ tabs: true })
      const disk = tabs.tab()
      disk.setItem(prefsKey, JSON.stringify({ [key]: [] }))
      const setQuota = round5PrefsQuota(disk)
      const countPrefsEvents = round5CountPrefsEvents(disk)
      const server = sharedPrefs({ [key]: [] })
      const a = prefsHarness(undefined, server.get, round4Reject(key), disk)
      const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
      const [, updateA] = await a.pull()
      const [, updateB] = await b.pull()

      updateB(() => ({ [key]: structuredClone(accepted) }))
      updateB(() => ({ [key]: [] }))
      await b.flush()
      assert.deepEqual(a.saved()[key], [], 'B finished before A edited')
      assert.deepEqual(plain(a.render()[0][key]), [])

      setQuota(true)
      updateA(() => ({ [key]: structuredClone(rejected) }))
      assert.deepEqual(JSON.parse(a.queued())[key], rejected)
      if (timing === 'while queued') await settle()
      await a.flush()
      assert.deepEqual(JSON.parse(disk.getItem(rejectedKey)).keys, [key], 'A’s rejection was marked')
      assert.equal(a.queued(), null, 'A finished its queue')
      if (timing === 'after the flush') {
        assert.deepEqual(plain(a.render()[0][key]), rejected, 'A shows its rejected edit before the event')
        const eventsBeforeSettle = countPrefsEvents()
        await settle()
        assert.ok(countPrefsEvents() > eventsBeforeSettle, 'A received a storage event after its queue cleared')
      }
      const afterRejection = plain(a.render()[0][key])
      setQuota(false)
      await a.pull()
      assert.deepEqual({ afterRejection, saved: a.saved()[key] }, { afterRejection: rejected, saved: rejected },
        'A must keep its newer rejected edit in memory and retry it after quota clears')
    })
  }
}

for (const [key, initial, accepted, replacement] of round4Values) {
  test(`round 5: a ${key} catch-up that could not read storage runs on the next pull`, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({ [key]: [] })
    const { b: a, disk, reply, setBlocked } = round4HeldSave(tabs, server, key, initial)
    const b = prefsHarness(undefined, server.get, round4Reject(key), tabs.tab())
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()

    updateA(() => ({ [key]: structuredClone(accepted) }))
    const saving = a.flush()
    await settle()
    updateB(() => ({ [key]: structuredClone(replacement) }))
    await b.flush()
    await settle()
    assert.deepEqual(a.saved()[key], replacement, 'B stored a newer rejected edit')
    assert.deepEqual(plain(a.render()[0][key]), accepted, 'A defers adoption while its own save is in flight')

    setBlocked(true)
    reply.resolve()
    await saving
    setBlocked(false)
    await a.pull()
    assert.deepEqual(JSON.parse(disk.getItem(rejectedKey) ?? '{}').keys, [key], 'B’s edit stays marked')
    assert.deepEqual(a.saved()[key], replacement, 'disk keeps B’s edit')
    assert.deepEqual(plain(a.render()[0][key]), replacement, 'A adopts B’s newer edit once reads work again')
  })
}

for (const [key, original, newest, otherChange] of [
  ['theme', 'light', 'dark', { scheme: 'claude' }],
  ['scheme', 'claude', 'codex', { theme: 'dark' }],
]) {
  test(`round 5: a repaired ${key} write does not replay over a later choice`, async () => {
    const tabs = storage({ tabs: true })
    const disk = tabs.tab()
    const server = sharedPrefs({ [key]: original })
    const setQuota = round5PrefsQuota(disk)
    let recoverOnGet = false
    // The shared value is already on disk, even when it matches the default.
    const a = prefsHarness({ [key]: original }, () => {
      if (recoverOnGet) setQuota(false)
      return server.get()
    }, server.post, disk)
    const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
    await a.pull()
    const [, updateB] = await b.pull()

    setQuota(true)
    server.post({ [key]: newest })
    await a.pull()
    assert.equal(a.saved()[key], original, 'A could not write the server copy')
    assert.equal(a.render()[0][key], newest)
    server.post(otherChange)
    recoverOnGet = true
    await a.pull()
    assert.equal(a.saved()[key], newest, 'A applied the server copy after its early retry failed')
    await settle()
    assert.equal(b.render()[0][key], newest, 'B adopted A’s stored value')

    updateB(() => ({ [key]: original }))
    assert.equal(a.saved()[key], original, 'B wrote a newer choice')
    await a.pull()
    assert.equal(a.saved()[key], original, 'A cannot replay the old refused write over B’s newer choice')
  })
}

for (const [key, choiceB, choiceA] of [
  ['textSize', 'small', 'large'],
  ['panelSizes', { chat: { left: 200 } }, { chat: { left: 320 } }],
]) {
  test(`round 5: a local-only ${key} choice refused at quota survives another tab's late event and reaches disk`, async () => {
    const tabs = storage({ tabs: true })
    const disk = tabs.tab()
    const server = sharedPrefs({})
    const batches = []
    const post = changes => {
      batches.push(changes)
      return server.post(changes)
    }
    const setQuota = round5PrefsQuota(disk)
    const countPrefsEvents = round5CountPrefsEvents(disk)
    const a = prefsHarness(undefined, server.get, post, disk)
    const b = prefsHarness(undefined, server.get, post, tabs.tab())
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()

    const eventsBeforeEdit = countPrefsEvents()
    updateB(() => ({ [key]: structuredClone(choiceB) }))
    setQuota(true)
    updateA(() => ({ [key]: structuredClone(choiceA) }))
    assert.deepEqual(a.saved()[key], choiceB, 'disk holds B’s choice while A is at quota')

    await settle()
    assert.ok(countPrefsEvents() > eventsBeforeEdit, 'A received B’s delayed storage event')
    assert.deepEqual(plain(a.render()[0][key]), choiceA)

    setQuota(false)
    await a.pull()
    assert.deepEqual(a.saved()[key], choiceA)
    assert.deepEqual(plain(a.render()[0][key]), choiceA)
    await settle()
    assert.deepEqual(plain(b.render()[0][key]), choiceA)
    await a.flush()
    await b.flush()
    assert.deepEqual(batches, [])
  })
}

for (const [key, earlier, first, , competing, second] of round4Values) {
  test(`round 5: a ${key} catch-up after a refused write keeps this tab's newer edit`, async () => {
    const tabs = storage({ tabs: true })
    const disk = tabs.tab()
    const server = sharedPrefs({ [key]: earlier })
    const setQuota = round5PrefsQuota(disk)
    const countPrefsEvents = round5CountPrefsEvents(disk)
    const hold = Promise.withResolvers()
    const a = prefsHarness(undefined, server.get, changes => hold.promise.then(() => server.post(changes)), disk)
    const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()

    updateA(() => ({ [key]: structuredClone(first) }))
    assert.deepEqual(a.saved()[key], first, 'A stored its first edit')
    assert.deepEqual(JSON.parse(a.queued())[key], first, 'A queued its first edit')
    const saving = a.flush()
    assert.deepEqual(server.get().prefs[key], earlier, 'A’s first POST is held')

    const eventsBeforeEdit = countPrefsEvents()
    updateB(() => ({ [key]: structuredClone(competing) }))
    await b.flush()
    await settle()
    assert.equal(countPrefsEvents(), eventsBeforeEdit + 1, 'A received B’s prefs event')
    assert.deepEqual(plain(a.render()[0][key]), first, 'A defers B’s edit while its first save is in flight')

    setQuota(true)
    updateA(() => ({ [key]: structuredClone(second) }))
    assert.deepEqual(a.saved()[key], competing, 'disk holds B’s edit after A’s write was refused')

    hold.resolve()
    await saving
    assert.deepEqual(server.get().prefs[key], first, 'the server accepted A’s held POST')
    await a.flush()
    assert.equal(a.queued(), null, 'A finished its queue')
    assert.deepEqual(plain(a.render()[0][key]), second, 'catch-up keeps A’s newer edit')

    setQuota(false)
    await a.pull()
    assert.deepEqual(a.saved()[key], second, 'A’s newer edit reaches disk')
    assert.deepEqual(plain(a.render()[0][key]), second, 'A shows its newer edit')
    await settle()
    assert.deepEqual(plain(b.render()[0][key]), second, 'B shows A’s newer edit')
  })
}

for (const [key, first, second, third] of [
  ['textSize', 'default', 'large', 'small'],
  ['theme', 'system', 'dark', 'light'],
]) {
  test(`round 5c: a second refused ${key} edit while storage cannot be read keeps the first baseline`, async () => {
    const tabs = storage({ tabs: true })
    const disk = tabs.tab()
    const server = sharedPrefs({ [key]: first })
    const setQuota = round5PrefsQuota(disk)
    const setBlocked = round5BlockReads(disk)
    const batches = []
    const post = changes => {
      batches.push(changes)
      return server.post(changes)
    }
    const a = prefsHarness({ [key]: first }, server.get, post, disk)
    const b = prefsHarness(undefined, server.get, post, tabs.tab())
    const [, updateA] = await a.pull()
    await b.pull()

    setQuota(true)
    updateA(() => ({ [key]: second }))
    assert.equal(a.saved()[key], first)

    setBlocked(true)
    updateA(() => ({ [key]: third }))
    assert.equal(a.render()[0][key], third)

    setBlocked(false)
    setQuota(false)
    assert.equal(a.saved()[key], first)
    await a.pull()
    assert.equal(a.queued(), null, 'A finished its queue')

    assert.equal(a.saved()[key], third)
    assert.equal(a.render()[0][key], third)
    await settle()
    assert.equal(b.render()[0][key], third)
    if (key === 'textSize') assert.ok(batches.every(changes => !('textSize' in changes)))
    else assert.equal(server.get().prefs[key], third)
  })
}

for (const [key, first, second, third] of [
  ['theme', 'system', 'dark', 'light'],
  ['scheme', 'claude', 'codex', 'chatgpt'],
]) {
  test(`round 5c: a second refused ${key} server value while storage cannot be read keeps the first baseline`, async () => {
    const tabs = storage({ tabs: true })
    const disk = tabs.tab()
    const server = sharedPrefs({ [key]: first })
    const setQuota = round5PrefsQuota(disk)
    const setBlocked = round5BlockReads(disk)
    const a = prefsHarness({ [key]: first }, server.get, server.post, disk)
    const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
    await a.pull()
    await b.pull()

    server.post({ [key]: second })
    setQuota(true)
    await a.pull()
    assert.equal(a.render()[0][key], second)
    assert.equal(a.saved()[key], first)

    server.post({ [key]: third })
    setBlocked(true)
    await a.pull()
    assert.equal(a.render()[0][key], third)

    setBlocked(false)
    setQuota(false)
    assert.equal(a.saved()[key], first)
    await a.pull()

    assert.equal(a.saved()[key], third)
    assert.equal(a.render()[0][key], third)
    await settle()
    assert.equal(b.render()[0][key], third)
  })

  test(`round 5c: a ${key} server value refused while storage cannot be read reaches disk once it can`, async () => {
    const tabs = storage({ tabs: true })
    const disk = tabs.tab()
    const server = sharedPrefs({ [key]: first })
    const setBlocked = round5BlockReads(disk)
    const a = prefsHarness({ [key]: first }, server.get, server.post, disk)
    const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
    await a.pull()
    await b.pull()

    server.post({ [key]: second })
    setBlocked(true)
    await a.pull()
    assert.equal(a.render()[0][key], second)

    setBlocked(false)
    assert.equal(a.saved()[key], first)
    await a.pull()

    assert.equal(a.saved()[key], second)
    assert.equal(a.render()[0][key], second)
    await settle()
    assert.equal(b.render()[0][key], second)
  })
}

test("round 5c: another tab's draft reaches this tab after this tab's draft write was refused", async () => {
  const tabs = storage({ tabs: true })
  const disk = tabs.tab()
  // Like server/prefs_sync.py (merge_drafts), the server merges drafts per pane.
  const shared = sharedPrefs({ drafts: {} })
  const server = { get: shared.get, post: changes => shared.post(changes.drafts
    ? { ...changes, drafts: { ...shared.get().prefs.drafts, ...changes.drafts } } : changes) }
  const setQuota = round5PrefsQuota(disk)
  const a = prefsHarness(undefined, server.get, server.post, disk)
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  const countPrefsEvents = round5CountPrefsEvents(disk)
  const eventsBeforeEdit = countPrefsEvents()
  const at = Date.now() / 1000
  const draftB = { '%71': { text: 'B draft', at } }
  const draftA = { '%72': { text: 'A draft', at } }
  const bothDrafts = { ...draftB, ...draftA }

  updateB(() => ({ drafts: draftB }))
  setQuota(true)
  updateA(current => ({ drafts: { ...current.drafts, ...draftA } }))
  assert.deepEqual(a.saved().drafts, draftB)

  await settle()
  assert.ok(countPrefsEvents() > eventsBeforeEdit, 'A received B’s storage event')
  assert.deepEqual(plain(a.render()[0].drafts), bothDrafts)

  setQuota(false)
  await a.pull()
  // A's pull sent only its own draft. The reply lacked B's draft, so A queued both again: its retry sends them.
  await a.flush()
  await b.flush()
  assert.equal(a.retryDelay(), undefined, 'A has no flush left')
  assert.equal(b.retryDelay(), undefined, 'B has no flush left')
  assert.equal(a.queued(), null)
  assert.equal(b.queued(), null)
  await settle()

  assert.deepEqual(a.saved().drafts, bothDrafts)
  assert.deepEqual(plain(a.render()[0].drafts), bothDrafts)
  assert.deepEqual(plain(b.render()[0].drafts), bothDrafts)
  assert.deepEqual(server.get().prefs.drafts, bothDrafts)
})

for (const [name, key, initial, stored, expected] of [
  ['invalid tabFit', 'tabFit', { tabFit: 'scroll' }, { tabFit: 'wide' }, 'squeeze'],
  ['scroll tabFit', 'tabFit', { tabFit: 'squeeze' }, { tabFit: 'scroll' }, 'scroll'],
  ['legacy recentStrip', 'recentMode', { recentStrip: false, recentMode: 'dropdown' }, { recentStrip: true }, 'strip'],
  ['explicit dropdown', 'recentMode', { recentMode: 'strip' }, { recentStrip: true, recentMode: 'dropdown' }, 'dropdown'],
  ['invalid recentMode without strip', 'recentMode', { recentMode: 'strip' }, { recentStrip: false, recentMode: 'bogus' }, 'dropdown'],
  ['invalid recentMode with strip', 'recentMode', { recentStrip: false, recentMode: 'dropdown' }, { recentStrip: true, recentMode: 'bogus' }, 'strip'],
]) {
  test(`merge: stored ${name} loads normalized`, async () => {
    const server = sharedPrefs({})
    const a = prefsHarness(stored, server.get, server.post)
    const [prefs] = await a.pull()
    assert.equal(prefs[key], expected)
  })

  test(`merge: another tab's ${name} reaches this tab normalized`, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({})
    const a = prefsHarness(initial, server.get, server.post, tabs.tab())
    const [prefs] = await a.pull()
    assert.equal(prefs[key], initial[key])

    tabs.tab().setItem(prefsKey, JSON.stringify(stored))
    await settle()
    assert.equal(a.render()[0][key], expected)
  })
}

test('merge: a refused tabFit and recentMode edit over an old-format disk lands', async () => {
  const tabs = storage({ tabs: true })
  const disk = tabs.tab()
  const server = sharedPrefs({})
  const batches = []
  const post = changes => {
    batches.push(changes)
    return server.post(changes)
  }
  const setQuota = round5PrefsQuota(disk)
  const a = prefsHarness({ tabFit: 'wide', recentStrip: true }, server.get, post, disk)
  const b = prefsHarness(undefined, server.get, post, tabs.tab())
  const [prefs, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  assert.equal(prefs.tabFit, 'squeeze')
  assert.equal(prefs.recentMode, 'strip')

  const before = disk.getItem(prefsKey)
  setQuota(true)
  updateA(() => ({ tabFit: 'scroll', recentMode: 'dropdown' }))
  assert.equal(a.render()[0].tabFit, 'scroll')
  assert.equal(a.render()[0].recentMode, 'dropdown')
  assert.equal(disk.getItem(prefsKey), before, 'A could not write to disk')

  const countPrefsEvents = round5CountPrefsEvents(disk)
  updateB(() => ({ textSize: 'large' }))
  assert.equal(a.saved().textSize, 'large', 'B wrote to disk')
  await settle()
  assert.equal(countPrefsEvents(), 1, 'A received B’s prefs event')
  assert.equal(a.render()[0].tabFit, 'scroll')
  assert.equal(a.render()[0].recentMode, 'dropdown')

  setQuota(false)
  await a.pull()
  await settle()
  await a.flush()  // Any queued key would POST here; the loop below checks that none was local.
  await b.flush()

  const saved = a.saved()
  const [prefsA] = a.render()
  const [prefsB] = b.render()
  assert.equal(saved.tabFit, 'scroll')
  assert.equal(saved.recentMode, 'dropdown')
  assert.equal(prefsA.tabFit, 'scroll')
  assert.equal(prefsA.recentMode, 'dropdown')
  assert.equal(prefsB.tabFit, 'scroll')
  assert.equal(prefsB.recentMode, 'dropdown')
  assert.equal(prefsB.textSize, 'large')
  for (const changes of batches) {
    for (const key of ['tabFit', 'recentMode', 'recentStrip']) {
      assert.ok(!Object.hasOwn(changes, key), `POST carried ${key}`)
    }
  }
})

function round6Clock(start = 1_800_000_000_000) {
  let time = start
  return { now: () => time, step: () => { time += 1000 } }
}

const stamps = disk => JSON.parse(disk.getItem(prefsKey))?._at ?? {}

for (const text of ['a second conversation draft', '']) {
  test(`round 6: another conversation's ${text ? 'edit' : 'clear'} cannot discard a refused draft write`, async () => {
    const tabs = storage({ tabs: true })
    const disk = tabs.tab()
    const clock = round6Clock()
    const at = clock.now() / 1000
    const first = '%71:a-thread'
    const second = '%72:b-thread'
    const original = { [second]: { text: 'B previously typed this', at: at - 2 } }
    const draftA = { text: 'x'.repeat(20_001), at }
    const draftB = { text, at: at + 1 }
    const server = sharedPrefs({ drafts: original })
    const setQuota = round5PrefsQuota(disk)
    const a = prefsHarness({ drafts: original }, server.get, ({ drafts }) => {
      assert.equal(drafts[first].text.length, 20_001)
      throw new api.ApiError(400, 'Invalid preference: drafts.')
    }, disk, clock)
    const b = prefsHarness(undefined, server.get, server.post, tabs.tab(), clock)
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()

    setQuota(true)
    updateA(current => ({ drafts: { ...current.drafts, [first]: draftA } }))
    assert.equal(a.saved().drafts[first], undefined)
    assert.equal(JSON.parse(a.queued()).drafts[first].text.length, 20_001)

    clock.step()
    updateB(current => ({ drafts: { ...current.drafts, [second]: draftB } }))
    await b.flush()
    await settle()
    assert.deepEqual(plain(a.render()[0].drafts), { [second]: draftB, [first]: draftA })
    setQuota(false)
    await a.flush()
    await a.pull()
    assert.equal(a.queued(), null)
    assert.deepEqual(JSON.parse(disk.getItem(rejectedKey)).keys, ['drafts'])
    const [reload] = await prefsHarness(undefined, server.get, server.post, tabs.tab(), clock).pull()
    assert.deepEqual({ diskA: a.saved().drafts[first]?.text.length, reloadA: reload.drafts[first]?.text.length, reloadB: plain(reload.drafts[second]) },
      { diskA: 20_001, reloadA: 20_001, reloadB: draftB }, 'both conversations must survive reload')
  })
}


for (const [key, initial, own, other] of [
  ['textSize', 'default', 'large', 'small'],
  ['tabFit', 'squeeze', 'scroll', 'scroll'],
]) {
  test(`round 6: later ${key} revert to the refused write baseline wins`, async () => {
    const tabs = storage({ tabs: true })
    const clock = round6Clock()
    const disk = tabs.tab()
    const setQuota = round5PrefsQuota(disk)
    const server = sharedPrefs({})
    const a = prefsHarness({ [key]: initial }, server.get, server.post, disk, clock)
    const b = prefsHarness(undefined, server.get, server.post, tabs.tab(), clock)
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()

    setQuota(true)
    updateA(() => ({ [key]: own }))
    assert.equal(a.saved()[key], initial)
    clock.step()
    updateB(() => ({ [key]: other }))
    await settle()
    assert.equal(a.saved()[key], other)
    assert.equal(a.render()[0][key], other, 'A has already observed B superseding the refused edit')
    clock.step()
    updateB(() => ({ [key]: initial }))
    await settle()
    assert.equal(a.saved()[key], initial, 'B reverted its edit')

    setQuota(false)
    await a.pull()
    assert.deepEqual({ disk: a.saved()[key], view: a.render()[0][key] }, { disk: initial, view: initial },
      'the earlier refused write cannot overwrite B’s revert')
  })
}

for (const [key, rejected] of round4Values) {
  test(`round 6: a refused queue write cannot lose a newer ${key} edit`, async () => {
    const tabs = storage({ tabs: true })
    const clock = round6Clock()
    const disk = tabs.tab()
    const server = sharedPrefs({ [key]: [] })
    let posts = 0
    const a = prefsHarness({ [key]: [] }, server.get, () => {
      posts++
      return round4Reject(key)()
    }, disk, clock)
    const b = prefsHarness(undefined, server.get, server.post, tabs.tab(), clock)
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()
    const { setItem } = disk
    disk.setItem = (name, value) => {
      if (name === pendingKey) throw new DOMException('Quota reached', 'QuotaExceededError')
      setItem(name, value)
    }

    updateA(() => ({ [key]: structuredClone(rejected) }))
    assert.equal(a.queued(), null, 'quota refused the pending key')
    assert.deepEqual(a.saved()[key], [], 'a refused queue write leaves prefs alone')
    await a.flush()
    assert.equal(posts, 0, 'a refused queue write sends no POST')
    await settle()
    clock.step()
    updateB(() => ({ theme: 'dark' }))
    await b.flush()
    await settle()
    disk.setItem = setItem
    await a.flush()
    await a.pull()

    const [reload] = await prefsHarness(undefined, server.get, server.post, tabs.tab(), clock).pull()
    assert.deepEqual(plain(reload[key]), rejected, 'A keeps its rejected edit after B syncs a different preference')
  })
}

const round6Pin = [{ pane: '%6', note: 'A new note' }]
const round6OtherPin = [{ pane: '%7', note: 'Another note' }]

async function round6Tabs(initial = { textSize: 'default' }, options = {}) {
  const tabs = storage({ tabs: true })
  const disk = tabs.tab()
  const clock = options.clock ?? round6Clock()
  const setQuota = round5PrefsQuota(disk)
  const server = sharedPrefs(options.synced ?? {})
  const posts = []
  const a = prefsHarness(initial, server.get, changes => {
    posts.push(changes)
    return (options.post ?? server.post)(changes)
  }, disk, clock)
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab(), options.clockB ?? clock)
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  return { tabs, disk, clock, setQuota, server, posts, a, b, updateA, updateB }
}

function round6QueueQuota(disk) {
  const { setItem } = disk
  let full = true
  disk.setItem = (key, value) => {
    if (key === pendingKey && full) throw new DOMException('Quota reached', 'QuotaExceededError')
    setItem(key, value)
  }
  return () => { full = false }
}

for (const [key, initial, value] of [
  ['textSize', 'default', 'large'],
  ['sidePins', [], round6Pin],
  ['drafts', {}, { '%6:a': { text: 'A’s draft', at: 1 } }],
]) {
  test(`round 6: a refused ${key} edit survives another tab changing another key`, async () => {
    const synced = key === 'textSize' ? {} : { [key]: initial }
    const { a, b, setQuota, updateA, updateB } = await round6Tabs({ [key]: initial }, { synced })
    setQuota(true)
    updateA(() => ({ [key]: value }))
    updateB(() => ({ voiceOff: true }))
    await b.flush()
    await settle()
    assert.equal(a.render()[0].voiceOff, true)
    setQuota(false)
    await a.flush()
    assert.deepEqual(a.saved()[key], value)
    assert.equal(a.saved().voiceOff, true)
  })
}

for (const [label, other] of [['another key', { voiceOff: true }], ['the same key', { textSize: 'large' }], ['no key', null]]) {
  test(`round 6: two refused edits with B then writing ${label}`, async () => {
    const { a, disk, clock, setQuota, updateA, updateB } = await round6Tabs()
    setQuota(true)
    updateA(() => ({ textSize: 'large' }))
    clock.step()
    if (other) updateB(() => ({ textSize: 'small' }))
    clock.step()
    updateA(() => ({ textSize: other ? 'default' : 'small' }))
    const second = clock.now()
    clock.step()
    if (other) updateB(() => other)
    await settle()
    setQuota(false)
    const writes = []
    const { setItem } = disk
    disk.setItem = (key, value) => {
      if (key === prefsKey) writes.push(value)
      setItem(key, value)
    }
    await a.flush()
    const expected = label === 'the same key' ? 'large' : other ? 'default' : 'small'
    assert.equal(a.saved().textSize, expected, 'disk keeps the last change')
    assert.equal(a.render()[0].textSize, expected, 'A shows the last change')
    assert.equal(writes.length, label === 'the same key' ? 0 : 1, 'only the winning retry can write')
    if (label !== 'the same key') assert.equal(stamps(disk).textSize, second, 'the retry keeps the second change time')
  })
}

test('round 6: edits and a clear merge into a refused draft through events and a pull', async () => {
  const first = '%6:a'
  const second = '%7:b'
  const original = { [second]: { text: 'Before clear', at: 1 } }
  const clock = round6Clock()
  const at = clock.now() / 1000
  const { a, b, tabs, server, setQuota, updateA, updateB } =
    await round6Tabs({ drafts: original }, { clock, synced: { drafts: original } })
  const own = { text: 'A’s draft', at }
  const clear = { text: '', at: at + 1 }
  const edit = { text: 'After clear', at: at + 2 }
  const newerOwn = { text: 'B edited A’s entry', at: at + 3 }
  setQuota(true)
  updateA(() => ({ drafts: { ...original, [first]: own } }))
  clock.step()
  updateB(prefs => ({ drafts: { ...prefs.drafts, [second]: clear } }))
  await b.flush()
  await settle()
  assert.deepEqual(plain(a.render()[0].drafts), { [first]: own, [second]: clear }, 'A sees the clear tombstone at once')
  await a.pull()
  assert.deepEqual(plain(a.render()[0].drafts), { [first]: own, [second]: clear }, 'the pull keeps the clear')
  clock.step()
  updateB(prefs => ({ drafts: { ...prefs.drafts, [second]: edit } }))
  await b.flush()
  await settle()
  assert.deepEqual(plain(a.render()[0].drafts), { [first]: own, [second]: edit }, 'A sees the edit at once')
  clock.step()
  updateB(prefs => ({ drafts: { ...prefs.drafts, [first]: newerOwn } }))
  await b.flush()
  await settle()
  assert.deepEqual(plain(a.render()[0].drafts), { [first]: newerOwn, [second]: edit }, 'A also merges an edit to its own entry')
  setQuota(false)
  await a.pull()
  const [reload] = await prefsHarness(undefined, server.get, server.post, tabs.tab(), clock).pull()
  assert.deepEqual(plain(reload.drafts), { [first]: newerOwn, [second]: edit })
})

for (const [key, initial, own, other] of [
  ['textSize', 'default', 'large', 'small'],
  ['sidePins', [], round6Pin, round6OtherPin],
]) {
  test(`round 6: two ${key} writes back to the baseline arrive in one event`, async () => {
    const synced = key === 'sidePins' ? { [key]: initial } : {}
    const { a, b, clock, posts, server, setQuota, updateA, updateB } = await round6Tabs({ [key]: initial }, { synced })
    setQuota(true)
    updateA(() => ({ [key]: own }))
    clock.step()
    updateB(() => ({ [key]: other }))
    clock.step()
    updateB(() => ({ [key]: initial }))
    if (key === 'sidePins') await b.flush()
    await settle()
    setQuota(false)
    if (key === 'sidePins') await a.flush()
    await a.pull()
    assert.deepEqual(a.saved()[key], initial, 'the revert keeps the disk value')
    assert.deepEqual(plain(a.render()[0][key]), initial, 'A adopts the revert')
    assert.deepEqual(posts, [], 'A does not send the superseded refused edit')
    if (key === 'sidePins') assert.deepEqual(server.get().prefs[key], initial)
  })
}

async function round6DraftMarker() {
  const clock = round6Clock()
  const own = { text: 'x'.repeat(20_001), at: clock.now() / 1000 }
  const other = { text: 'B’s draft', at: own.at + 1 }
  const { a, b, disk, tabs, server, updateA, updateB } =
    await round6Tabs({ drafts: {} }, { clock, synced: { drafts: {} }, post: round4Reject('drafts') })
  const setMarksFull = round4bRefuseMarkerWrites(disk)
  setMarksFull(true)
  updateA(() => ({ drafts: { '%6:a': own } }))
  await a.flush()
  assert.equal(round4bHasMarker(disk, 'drafts'), false, 'the marker write failed')
  clock.step()
  updateB(current => ({ drafts: { ...current.drafts, '%7:b': other } }))
  await settle()
  assert.deepEqual(plain(a.render()[0].drafts), { '%6:a': own, '%7:b': other }, 'A sees B’s draft immediately')
  setMarksFull(false)
  await a.pull()
  assert.equal(round4bHasMarker(disk, 'drafts'), true, 'A stores its marker')
  assert.deepEqual(await round4bReload(tabs, server, 'drafts'), { '%6:a': own, '%7:b': other })
}

test('round 6: a refused drafts marker survives another conversation edit', round6DraftMarker)

for (const kind of ['unstamped change', 'copied stamp and changed key', 'copied stamp and unchanged key']) {
  test(`round 6: refused edit meets a raw writer with an ${kind}`, async () => {
    const { a, disk, clock, tabs, setQuota, updateA } = await round6Tabs()
    updateA(() => ({ textSize: 'small' }))
    clock.step()
    setQuota(true)
    updateA(() => ({ textSize: 'large' }))
    const value = a.saved()
    if (kind === 'unstamped change') delete value._at
    const changed = kind !== 'copied stamp and unchanged key'
    if (changed) value.textSize = 'default'
    else value.voiceOff = true
    tabs.tab().setItem(prefsKey, JSON.stringify(value))
    await settle()
    const expected = changed ? 'default' : 'large'
    assert.equal(a.render()[0].textSize, expected, 'A shows the winning value after the event')
    setQuota(false)
    await a.flush()
    assert.equal(a.saved().textSize, expected)
  })
}

test('round 6: mixed edit writes local prefs, then retries queue before prefs and POST', async () => {
  const { a, disk, posts, updateA } = await round6Tabs()
  const writes = []
  const { setItem } = disk
  disk.setItem = (key, value) => {
    setItem(key, value)
    writes.push(key)
  }
  const allowQueue = round6QueueQuota(disk)
  updateA(() => ({ sidePins: round6Pin, textSize: 'large' }))
  assert.equal(a.saved().textSize, 'large')
  assert.equal(a.saved().sidePins, undefined, 'the synced key stays off disk')
  assert.deepEqual(plain(a.render()[0].sidePins), round6Pin)
  assert.equal(a.render()[0].textSize, 'large')
  await a.flush()
  assert.deepEqual(posts, [])
  allowQueue()
  writes.length = 0
  await a.flush()
  assert.deepEqual(writes.slice(0, 2), [pendingKey, prefsKey])
  assert.deepEqual(a.saved().sidePins, round6Pin)
  assert.deepEqual(posts, [{ sidePins: round6Pin }])
})

async function round6OlderRetry() {
  const { a, disk, tabs, clock, server, setQuota, updateA } = await round6Tabs()
  const diskC = tabs.tab()
  const setQuotaC = round5PrefsQuota(diskC)
  const c = prefsHarness(undefined, server.get, server.post, diskC, clock)
  const [, updateC] = await c.pull()
  setQuotaC(true)
  updateC(() => ({ textSize: 'small' }))
  clock.step()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  const stamp = clock.now()
  clock.step()
  setQuotaC(false)
  await c.flush()
  assert.equal(a.saved().textSize, 'small', 'C retried first')
  await settle()
  assert.equal(a.render()[0].textSize, 'large', 'A’s newer claim wins over C’s older retry')
  setQuota(false)
  await a.flush()
  assert.equal(a.saved().textSize, 'large')
  assert.equal(stamps(disk).textSize, stamp)
  await settle()
  assert.equal(c.render()[0].textSize, 'large')
}

test('round 6: an older retry cannot replace a newer refused edit', round6OlderRetry)

test('round 6: a stamp tie goes to disk', async () => {
  const { a, disk, clock, setQuota, updateA, updateB } = await round6Tabs()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  updateB(() => ({ textSize: 'small' }))
  await settle()
  assert.equal(a.render()[0].textSize, 'small')
  assert.equal(stamps(disk).textSize, clock.now())
  setQuota(false)
  await a.flush()
  assert.equal(a.saved().textSize, 'small')
})

test('round 6: stamps increase above a future stamp after the clock steps back', async () => {
  const clock = round6Clock()
  const future = clock.now() + 10_000
  const { a, disk, updateA, updateB } = await round6Tabs({ textSize: 'default', _at: { textSize: future } }, { clock })
  updateA(() => ({ textSize: 'large' }))
  assert.equal(stamps(disk).textSize, future + 1)
  updateB(() => ({ textSize: 'small' }))
  assert.equal(stamps(disk).textSize, future + 2)
  await settle()
  assert.equal(a.render()[0].textSize, 'small')
})

for (const failure of ['queue', 'prefs']) {
  for (const serverValue of ['equal', 'different']) {
    test(`round 6: a ${serverValue} server copy preserves a refused ${failure} edit`, async () => {
      const clock = round6Clock()
      const clockB = round6Clock(clock.now() + 1000)
      const { a, b, disk, server, posts, setQuota, updateA } =
        await round6Tabs({ sidePins: [], _at: { sidePins: clock.now() } }, { clock, clockB, synced: { sidePins: [] } })
      const original = stamps(disk).sidePins
      server.post({ sidePins: serverValue === 'equal' ? [] : round6OtherPin })
      clock.step()
      clock.step()
      const allowQueue = failure === 'queue' ? round6QueueQuota(disk) : () => setQuota(false)
      if (failure === 'prefs') setQuota(true)
      updateA(() => ({ sidePins: round6Pin }))
      const changeTime = clock.now()
      await b.pull()
      await settle()
      if (serverValue === 'equal' || failure === 'prefs') assert.equal(stamps(disk).sidePins, original)
      else assert.equal(stamps(disk).sidePins, clockB.now(), 'the server write is older than A’s claim')
      assert.deepEqual(plain(a.render()[0].sidePins), round6Pin)
      clock.step()
      allowQueue()
      await a.flush()
      assert.deepEqual(a.saved().sidePins, round6Pin)
      assert.equal(stamps(disk).sidePins, changeTime, 'A kept its original claim')
      assert.deepEqual(posts, [{ sidePins: round6Pin }])
    })
  }
}

test('round 6 table 1: successful write stores the change time', async () => {
  const { a, disk, clock, updateA } = await round6Tabs()
  updateA(() => ({ textSize: 'large' }))
  assert.equal(a.saved().textSize, 'large')
  assert.equal(stamps(disk).textSize, clock.now())
  assert.equal(Object.hasOwn(a.render()[0], '_at'), false, 'prefs state has no stamp field')
})

test('round 6 table 2: a refused prefs write stays in memory', async () => {
  const { a, setQuota, updateA } = await round6Tabs()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  assert.equal(a.saved().textSize, 'default')
  assert.equal(a.render()[0].textSize, 'large')
})

test('round 6 table 3: a refused queue write stays in memory and sends nothing', async () => {
  const { a, disk, posts, updateA } = await round6Tabs()
  round6QueueQuota(disk)
  updateA(() => ({ sidePins: round6Pin }))
  assert.equal(a.saved().sidePins, undefined)
  assert.deepEqual(plain(a.render()[0].sidePins), round6Pin)
  await a.flush()
  assert.deepEqual(posts, [])
})

test('round 6 table 4: mixed edit stores the local-only key during queue refusal', async () => {
  const { a, disk, posts, updateA } = await round6Tabs()
  round6QueueQuota(disk)
  updateA(() => ({ sidePins: round6Pin, textSize: 'large' }))
  assert.equal(a.saved().textSize, 'large')
  assert.equal(a.saved().sidePins, undefined)
  await a.flush()
  assert.deepEqual(posts, [])
})

test('round 6 table 5: a second change replaces the refused claim time', async () => {
  const { a, disk, clock, setQuota, updateA } = await round6Tabs()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  clock.step()
  updateA(() => ({ textSize: 'small' }))
  setQuota(false)
  await a.flush()
  assert.equal(a.saved().textSize, 'small')
  assert.equal(stamps(disk).textSize, clock.now())
})

test('round 6 table 6: another key can land while a refused edit waits', async () => {
  const { a, disk, clock, setQuota, updateA, updateB } = await round6Tabs()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  clock.step()
  updateA(() => ({ recentMode: 'strip' }))
  updateB(() => ({ voiceOff: true }))
  await settle()
  assert.equal(a.render()[0].voiceOff, true)
  setQuota(false)
  await a.flush()
  assert.equal(a.saved().textSize, 'large')
  assert.equal(a.saved().recentMode, 'strip')
  assert.ok(stamps(disk).textSize < stamps(disk).recentMode)
})

test('round 6 table 7: a clear of another draft merges and survives the retry', async () => {
  const clock = round6Clock()
  const at = clock.now() / 1000
  const original = { '%7:b': { text: 'Old text', at: at - 1 } }
  const { a, b, setQuota, updateA, updateB } = await round6Tabs({ drafts: original }, { clock, synced: { drafts: original } })
  const own = { text: 'New draft', at }
  const clear = { text: '', at: at + 1 }
  setQuota(true)
  updateA(() => ({ drafts: { ...original, '%6:a': own } }))
  clock.step()
  updateB(() => ({ drafts: { '%7:b': clear } }))
  await b.flush()
  await settle()
  assert.deepEqual(plain(a.render()[0].drafts), { '%6:a': own, '%7:b': clear })
  setQuota(false)
  await a.flush()
  assert.deepEqual(a.saved().drafts, { '%6:a': own, '%7:b': clear })
})

test('round 6 table 8: a newer stamp replaces an equal-valued disk baseline', async () => {
  const { a, clock, setQuota, updateA, updateB } = await round6Tabs()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  clock.step()
  updateB(() => ({ textSize: 'small' }))
  clock.step()
  updateB(() => ({ textSize: 'default' }))
  await settle()
  assert.equal(a.render()[0].textSize, 'default')
  setQuota(false)
  await a.flush()
  assert.equal(a.saved().textSize, 'default')
})

test('round 6 table 9: a late event for an already seen stamp leaves the refused claim', async () => {
  const { a, clock, setQuota, updateA, updateB } = await round6Tabs()
  updateB(() => ({ textSize: 'small' }))
  clock.step()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  await settle()
  assert.equal(a.render()[0].textSize, 'large')
  setQuota(false)
  await a.flush()
  assert.equal(a.saved().textSize, 'large')
})

test('round 6 table 10: an older retry can land while the newer claim waits', round6OlderRetry)

test('round 6 table 11: an unstamped change replaces a refused edit', async () => {
  const { a, tabs, setQuota, updateA } = await round6Tabs()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  tabs.tab().setItem(prefsKey, '{"textSize":"small"}')
  await settle()
  assert.equal(a.render()[0].textSize, 'small')
  setQuota(false)
  await a.flush()
  assert.equal(a.saved().textSize, 'small')
})

test('round 6 table 12: an unstamped edit of another key leaves the refused claim', async () => {
  const { a, tabs, setQuota, updateA } = await round6Tabs()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  tabs.tab().setItem(prefsKey, '{"textSize":"default","voiceOff":true}')
  await settle()
  assert.equal(a.render()[0].voiceOff, true)
  assert.equal(a.render()[0].textSize, 'large')
  setQuota(false)
  await a.flush()
  assert.equal(a.saved().textSize, 'large')
})

test('round 6 table 13: two stamped writes are visible when the value returns to the baseline', async () => {
  const { a, disk, clock, setQuota, updateA, updateB } = await round6Tabs()
  updateB(() => ({ textSize: 'small' }))
  await settle()
  clock.step()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  clock.step()
  updateB(() => ({ textSize: 'default' }))
  clock.step()
  updateB(() => ({ textSize: 'small' }))
  await settle()
  setQuota(false)
  await a.flush()
  assert.equal(a.saved().textSize, 'small')
  assert.equal(a.render()[0].textSize, 'small')
  assert.equal(stamps(disk).textSize, clock.now())
})

test('round 6 table 14: queue and prefs retry preserve the original change time', async () => {
  const { a, disk, clock, updateA } = await round6Tabs()
  const allowQueue = round6QueueQuota(disk)
  updateA(() => ({ sidePins: round6Pin }))
  const at = clock.now()
  clock.step()
  allowQueue()
  await a.flush()
  assert.deepEqual(a.saved().sidePins, round6Pin)
  assert.equal(stamps(disk).sidePins, at)
})

test('round 6 table 15: a second queue refusal sends nothing and sets a retry', async () => {
  const { a, disk, posts, updateA } = await round6Tabs()
  const allowQueue = round6QueueQuota(disk)
  updateA(() => ({ sidePins: round6Pin }))
  await a.flush()
  assert.equal(a.saved().sidePins, undefined)
  assert.deepEqual(posts, [])
  assert.equal(a.retryDelay(), 2000)
  allowQueue()
  await a.flush()
  assert.deepEqual(posts, [{ sidePins: round6Pin }])
})

test('round 6 table 16: a refused prefs retry preserves the claim time', async () => {
  const { a, disk, clock, setQuota, updateA } = await round6Tabs()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  const at = clock.now()
  clock.step()
  await a.flush()
  assert.equal(a.saved().textSize, 'default')
  clock.step()
  setQuota(false)
  await a.pull()
  assert.equal(a.saved().textSize, 'large')
  assert.equal(stamps(disk).textSize, at)
})

test('round 6 table 17: blocked reads keep the first baseline and the second change time', async () => {
  const { a, disk, clock, updateA } = await round6Tabs()
  const block = round5BlockReads(disk)
  block(true)
  updateA(() => ({ textSize: 'large' }))
  clock.step()
  updateA(() => ({ textSize: 'small' }))
  const at = clock.now()
  await a.pull()
  assert.equal(a.render()[0].textSize, 'small')
  block(false)
  clock.step()
  await a.pull()
  assert.equal(a.saved().textSize, 'small')
  assert.equal(stamps(disk).textSize, at)
})

test('round 6: a drafts marker retry uses per-entry merge rules', round6DraftMarker)

test('round 6: a refused marker survives a different key and drops for a newer same-key revert', async () => {
  for (const sameKey of [false, true]) {
    const { a, b, disk, clock, updateA, updateB } = await round6Tabs({ sidePins: [] }, {
      synced: { sidePins: [] },
      post: round4Reject('sidePins'),
    })
    const setMarksFull = round4bRefuseMarkerWrites(disk)
    setMarksFull(true)
    updateA(() => ({ sidePins: round6Pin }))
    await a.flush()
    clock.step()
    if (sameKey) {
      updateB(() => ({ sidePins: round6OtherPin }))
      clock.step()
      updateB(() => ({ sidePins: round6Pin }))
    } else updateB(() => ({ voiceOff: true }))
    await b.flush()
    await settle()
    setMarksFull(false)
    await a.pull()
    assert.equal(round4bHasMarker(disk, 'sidePins'), !sameKey, 'only the stamp on the same key replaces the marker claim')
  }
})

test('round 6: a marker claim follows its prefs retry to the new disk stamp', async () => {
  const { a, disk, clock, setQuota, updateA } = await round6Tabs({ sidePins: [] }, {
    synced: { sidePins: [] },
    post: round4Reject('sidePins'),
  })
  const setMarksFull = round4bRefuseMarkerWrites(disk)
  setMarksFull(true)
  setQuota(true)
  updateA(() => ({ sidePins: round6Pin }))
  const at = clock.now()
  await a.flush()
  assert.equal(round4bHasMarker(disk, 'sidePins'), false)
  clock.step()
  setQuota(false)
  await a.pull()
  assert.deepEqual(a.saved().sidePins, round6Pin)
  assert.equal(stamps(disk).sidePins, at)
  setMarksFull(false)
  await a.pull()
  assert.equal(round4bHasMarker(disk, 'sidePins'), true)
})

test('round 6: the stored stamp is private and invalid stamps cannot advance the clock', async () => {
  const clock = round6Clock()
  const disk = storage()
  const raw = '{"textSize":"default","_at":{"textSize":"9000000000000","voiceOff":1e999}}'
  disk.setItem(prefsKey, raw)
  const a = prefsHarness(undefined, offline, offline, disk, clock)
  const reader = prefsHarness(undefined, offline, offline, disk, { ...clock, reader: true })
  const [, update] = await a.pull()
  assert.equal(Object.hasOwn(a.render()[0], '_at'), false)
  assert.equal(Object.hasOwn(reader.render(), '_at'), false)
  update(() => ({ textSize: 'large' }))
  assert.deepEqual(stamps(disk), { textSize: clock.now() })
})

test('round 6: an unrelated event checks an outstanding claim against current disk', async () => {
  const { a, disk, clock, setQuota, updateA, updateB } = await round6Tabs()
  const dispatch = disk.dispatchEvent
  disk.dispatchEvent = event => {
    if (event.key !== prefsKey || JSON.parse(event.newValue).voiceOff) dispatch(event)
  }
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  clock.step()
  updateB(() => ({ textSize: 'small' }))
  await settle()
  assert.equal(a.render()[0].textSize, 'large', 'A missed the first event')
  updateB(() => ({ voiceOff: true }))
  await settle()
  assert.equal(a.render()[0].textSize, 'small', 'the event for another key also checks the claim')
  setQuota(false)
  await a.flush()
  assert.equal(a.saved().textSize, 'small')
})

test('round 6: catch-up merges a draft when the refused draft write missed the event', async () => {
  const clock = round6Clock()
  const at = clock.now() / 1000
  const own = { text: 'A’s draft', at }
  const other = { text: 'B’s draft', at: at + 1 }
  const { a, disk, setQuota, updateA, updateB } = await round6Tabs({ drafts: {} }, { clock, post: offline })
  const dispatch = disk.dispatchEvent
  disk.dispatchEvent = event => { if (event.key !== prefsKey) dispatch(event) }
  setQuota(true)
  updateA(() => ({ drafts: { '%6:a': own } }))
  clock.step()
  updateB(() => ({ drafts: { '%7:b': other } }))
  await settle()
  assert.deepEqual(plain(a.render()[0].drafts), { '%6:a': own }, 'A missed the event')
  await a.flush()
  assert.deepEqual(plain(a.render()[0].drafts), { '%6:a': own, '%7:b': other }, 'catch-up merges the two entries')
})

test('round 6: a late POST cannot clear the marker for a newer equal-valued edit', async () => {
  const clock = round6Clock()
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ sidePins: [] })
  const reply = Promise.withResolvers()
  const a = prefsHarness({ sidePins: [] }, server.get, changes => {
    const stored = server.post(changes)
    return reply.promise.then(() => stored)
  }, tabs.tab(), clock)
  const b = prefsHarness(undefined, server.get, round4Reject('sidePins'), tabs.tab(), clock)
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateA(() => ({ sidePins: round6Pin }))
  const saving = a.flush()
  await settle()
  clock.step()
  updateB(() => ({ sidePins: round6OtherPin }))
  clock.step()
  updateB(() => ({ sidePins: round6Pin }))
  await b.flush()
  await settle()
  assert.equal(round4bHasMarker(a.localStorage, 'sidePins'), true)
  reply.resolve()
  await saving
  assert.equal(round4bHasMarker(a.localStorage, 'sidePins'), true, 'A’s reply leaves B’s newer marker on disk')
})

test('round 6: a stamp-only event with no refused claim still refreshes the view', async () => {
  const { a, disk, tabs, clock } = await round6Tabs()
  const writer = tabs.tab()
  const dispatch = disk.dispatchEvent
  disk.dispatchEvent = event => { if (event.key !== prefsKey) dispatch(event) }
  writer.setItem(prefsKey, JSON.stringify({ textSize: 'small', _at: { textSize: clock.now() } }))
  await settle()
  assert.equal(a.render()[0].textSize, 'default', 'A missed the value change')
  disk.dispatchEvent = dispatch
  clock.step()
  writer.setItem(prefsKey, JSON.stringify({ textSize: 'small', _at: { textSize: clock.now() } }))
  await settle()
  assert.equal(a.render()[0].textSize, 'small', 'the stamp-only event refreshes A')
})

test('round 6: a POST reply that retries the same value keeps the user change time', async () => {
  const clock = round6Clock()
  const server = sharedPrefs({ sidePins: [] })
  const reply = Promise.withResolvers()
  const disk = storage()
  const setQuota = round5PrefsQuota(disk)
  const a = prefsHarness({ sidePins: [] }, server.get, changes => reply.promise.then(() => server.post(changes)), disk, clock)
  const [, update] = await a.pull()
  setQuota(true)
  update(() => ({ sidePins: round6Pin }))
  const at = clock.now()
  const saving = a.flush()
  assert.deepEqual(a.saved().sidePins, [])
  clock.step()
  setQuota(false)
  reply.resolve()
  await saving
  assert.deepEqual(a.saved().sidePins, round6Pin)
  assert.equal(stamps(disk).sidePins, at)
})

test('round 6: catch-up takes an unstamped revert that matches the tab’s last stored value', async () => {
  const clock = round6Clock()
  const { a, disk, tabs, posts, updateA, updateB, setQuota } =
    await round6Tabs({ sidePins: [] }, { clock, synced: { sidePins: [] } })
  updateB(() => ({ sidePins: round6OtherPin }))
  clock.step()
  setQuota(true)
  updateA(() => ({ sidePins: round6Pin }))
  tabs.tab().setItem(prefsKey, '{"sidePins":[]}')
  assert.deepEqual(plain(a.render()[0].sidePins), round6Pin, 'A has yet to process the revert')
  setQuota(false)
  await a.flush()
  assert.deepEqual(plain(a.render()[0].sidePins), [], 'catch-up takes the unstamped revert')
  assert.deepEqual(posts, [], 'A does not send the superseded edit')
  assert.equal(disk.getItem(pendingKey), null)
})

// Append to test_prefs_flush.cjs in an isolated checkout.
// Run with --test-isolation=none --test-name-pattern='review round 6 queue baseline'.
for (const [key, rejected, accepted, , corrected] of round4Values) {
  test(`round 7: review queue baseline: reverting an edit must not trust a displaced ${key} queue entry`, async () => {
    const tabs = storage({ tabs: true })
    const disk = tabs.tab()
    const server = sharedPrefs({ [key]: [] })
    const sent = []
    const a = prefsHarness({ [key]: [] }, server.get, changes => {
      sent.push(changes)
      return round4Reject(key)()
    }, disk)
    const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()

    updateA(() => ({ [key]: structuredClone(rejected) }))
    assert.deepEqual(JSON.parse(a.queued())[key], rejected, 'A previously queued this value')
    updateB(() => ({ [key]: structuredClone(accepted) }))
    await b.flush()
    await settle()
    assert.equal(a.queued(), null, 'B replaced the queue entry and settled its save')
    assert.deepEqual(a.saved()[key], accepted)

    const { setItem, removeItem } = disk
    let refused = 0
    const quota = name => {
      if (name === pendingKey) {
        refused++
        throw new DOMException('Quota reached', 'QuotaExceededError')
      }
    }
    disk.setItem = (name, value) => { quota(name); setItem(name, value) }
    disk.removeItem = name => { quota(name); removeItem(name) }

    updateA(() => ({ [key]: structuredClone(corrected) }))
    updateA(() => ({ [key]: structuredClone(rejected) }))
    const prematurelyStored = a.saved()[key]
    await a.flush()
    assert.ok(refused >= 3, 'the queue backend refused each attempt')
    assert.equal(a.queued(), null, 'A has no durable queue entry')
    assert.deepEqual({ prematurelyStored, sent }, { prematurelyStored: accepted, sent: [] },
      'an old baseline must not authorize storage or a request')

    disk.setItem = setItem
    disk.removeItem = removeItem
    await a.flush()
    await a.pull()
    assert.equal(sent.length, 1)
    assert.deepEqual(a.saved()[key], rejected, 'the protected edit lands after queue recovery')
  })
}

// Append to test_prefs_flush.cjs in an isolated checkout.
// Run with --test-isolation=none --test-name-pattern='review round 6 queue loss'.
for (const [key, rejected, accepted, , corrected] of round4Values) {
  test(`round 7: review queue loss: an unqueued edit cannot disappear after another tab syncs a displaced ${key} queue entry`, async () => {
    const tabs = storage({ tabs: true })
    const disk = tabs.tab()
    const server = sharedPrefs({ [key]: [] })
    const sent = []
    const a = prefsHarness({ [key]: [] }, server.get, changes => {
      sent.push(changes)
      return round4Reject(key)()
    }, disk)
    const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()

    updateA(() => ({ [key]: structuredClone(rejected) }))
    assert.deepEqual(JSON.parse(a.queued())[key], rejected, 'A previously queued this value')
    updateB(() => ({ [key]: structuredClone(accepted) }))
    await b.flush()
    await settle()
    assert.equal(a.queued(), null, 'B replaced the queue entry and settled its save')
    assert.deepEqual(a.saved()[key], accepted)

    const { setItem, removeItem } = disk
    let refused = 0
    const quota = name => {
      if (name === pendingKey) {
        refused++
        throw new DOMException('Quota reached', 'QuotaExceededError')
      }
    }
    disk.setItem = (name, value) => { quota(name); setItem(name, value) }
    disk.removeItem = name => { quota(name); removeItem(name) }

    updateA(() => ({ [key]: structuredClone(corrected) }))
    updateA(() => ({ [key]: structuredClone(rejected) }))
    assert.equal(a.queued(), null, 'the new edit has no durable queue entry')
    await settle()
    updateB(() => ({ theme: 'dark' }))
    await b.flush()
    await settle()
    disk.setItem = setItem
    disk.removeItem = removeItem
    await a.flush()
    await a.pull()
    const [reload] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
    assert.deepEqual(plain(reload[key]), rejected, 'the newest rejected edit must survive reload')
  })
}

// Append to test_prefs_flush.cjs in an isolated checkout.
for (const [key, initial, oldChoice, newerChoice] of [
  ['textSize', 'default', 'large', 'small'],
  ['recentMode', 'dropdown', 'strip', 'dropdown'],
]) {
  test(`round 7: review stamp boundary: a retry must not overwrite a newer stored ${key}`, async () => {
    const tabs = storage({ tabs: true })
    const disk = tabs.tab()
    const server = sharedPrefs({})
    const setQuota = round5PrefsQuota(disk)
    const a = prefsHarness({ [key]: initial }, server.get, server.post, disk, { now: () => 2000 })
    const b = prefsHarness(undefined, server.get, server.post, tabs.tab(), { now: () => 3000 })
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()

    setQuota(true)
    updateA(() => ({ [key]: oldChoice }))
    assert.equal(a.saved()[key], initial)
    setQuota(false)

    // Let B run between A's claim check (read of prefs) and store (after the
    // read of the separate pending queue). Store still gets B's fresh prefs.
    const { getItem } = disk
    let intervened = false
    disk.getItem = name => {
      if (name === pendingKey && !intervened) {
        intervened = true
        if (initial === newerChoice) updateB(() => ({ [key]: oldChoice }))
        updateB(() => ({ [key]: newerChoice }))
        const authored = JSON.parse(getItem(prefsKey))
        assert.equal(authored[key], newerChoice)
        assert.ok(authored._at[key] >= 3000, 'B stored the newer stamp')
      }
      return getItem(name)
    }
    await a.pull()
    await settle()
    disk.getItem = getItem
    assert.equal(intervened, true)
    assert.deepEqual({ stored: a.saved()[key], otherTab: b.render()[0][key] },
      { stored: newerChoice, otherTab: newerChoice }, 'the newest stamp must survive the retry')
  })
}

// Advisor item 1 (round 7): A's stored, unsent change is replaced by B's newer write. A makes no new edit.
for (const bFlush of [true, false]) {
  for (const [key, initial, own, theirs] of [
    ['theme', 'light', 'dark', 'system'],
    ['sidePins', [], ['%71'], ['%72']],
  ]) {
    test(`round 7: displaced ${key}, B ${bFlush ? 'flushes' : 'does not flush'} first`, async () => {
      const tabs = storage({ tabs: true })
      const clock = round6Clock()
      const server = sharedPrefs({ [key]: initial })
      const postsA = []
      const a = prefsHarness({ [key]: initial }, server.get, changes => { postsA.push(changes); return server.post(changes) }, tabs.tab(), clock)
      const b = prefsHarness(undefined, server.get, server.post, tabs.tab(), clock)
      const [, updateA] = await a.pull()
      const [, updateB] = await b.pull()
      updateA(() => ({ [key]: structuredClone(own) }))
      assert.deepEqual(plain(a.saved()[key]), own, 'A stored its change')
      clock.step()
      updateB(() => ({ [key]: structuredClone(theirs) }))
      if (bFlush) await b.flush()
      await settle()
      if (!bFlush) {
        const entry = JSON.parse(a.queued() ?? '{}')[key]
        if (entry !== undefined) assert.deepEqual(entry, theirs, 'the queue no longer holds A’s edit')
      }
      await a.flush()
      await settle()
      if (!bFlush) { await b.flush(); await settle() }
      await settle()
      const result = {
        server: plain(server.get().prefs[key]),
        disk: plain(a.saved()[key]),
        a: plain(a.render()[0][key]),
        b: plain(b.render()[0][key]),
        postsA: postsA.map(plain),
      }
      assert.ok(result.postsA.every(post => !(key in post)), 'A never sends the lost edit')
      assert.deepEqual(result.server, theirs, 'server ends at the newer write')
      assert.deepEqual(result.disk, theirs, 'disk ends at the newer write')
      assert.deepEqual(result.a, theirs, 'A adopts')
      assert.deepEqual(result.b, theirs, 'B keeps')
    })
  }
}

function round7Intervene(disk, matches, intervene) {
  const { getItem } = disk
  let ran = false
  disk.getItem = key => {
    if (!ran && matches(key)) {
      ran = true
      disk.getItem = getItem
      intervene()
    }
    return getItem(key)
  }
  return () => assert.ok(ran, 'the other write landed at the specified read')
}

function round7AtStore(disk, intervene) {
  // The VM stack keeps the function name. Skip the earlier prefs reads.
  return round7Intervene(disk, key => key === prefsKey && /\bat store\b/.test(new Error().stack), intervene)
}

const round7Queue = disk => JSON.parse(disk.getItem(pendingKey) ?? '{}')

test('round 7: a return to this tab’s queued value needs a successful new queue write', async () => {
  const initial = { theme: 'light' }
  const { a, disk, updateA, posts } = await round6Tabs(initial, { synced: initial })
  updateA(() => ({ theme: 'dark' }))
  assert.equal(round7Queue(disk).theme, 'dark')
  const allowQueue = round6QueueQuota(disk)
  updateA(() => ({ theme: 'system' }))
  assert.equal(a.saved().theme, 'dark', 'the intermediate edit was never stored')
  const firstStamp = stamps(disk).theme
  updateA(() => ({ theme: 'dark' }))
  await a.flush()
  assert.deepEqual(posts, [], 'the old matching entry cannot authorize a POST')
  assert.equal(a.saved().theme, 'dark')
  assert.equal(stamps(disk).theme, firstStamp, 'the new intent was never stored')
  allowQueue()
  await a.flush()
  assert.deepEqual(posts, [{ theme: 'dark' }])
  assert.ok(stamps(disk).theme > firstStamp, 'queue recovery also stores the new intent')
})

test('round 7: a pull retries a drafts re-queue after queue quota clears', async () => {
  const disk = storage()
  const drafts = { '%7:a': { text: 'Local text', at: 12 } }
  const server = sharedPrefs({ drafts: {} })
  const posts = []
  const a = prefsHarness({ drafts }, server.get, changes => { posts.push(changes); return server.post(changes) }, disk, round6Clock())
  const allowQueue = round6QueueQuota(disk)
  await a.pull()
  await a.flush()
  assert.deepEqual(posts, [])
  assert.equal(a.queued(), null)
  allowQueue()
  await a.flush()
  assert.deepEqual(posts, [{ drafts }])
})

test('round 7: a lost queue mark does not block a later server copy', async () => {
  const initial = { theme: 'light' }
  const { a, b, disk, clock, server, posts, updateA, updateB } = await round6Tabs(initial, { synced: initial })
  round6QueueQuota(disk)
  updateA(() => ({ theme: 'dark' }))
  assert.equal(a.saved().theme, 'light')
  clock.step()
  updateB(() => ({ theme: 'system' }))
  await settle()
  await b.flush()
  await settle()
  await a.flush()
  assert.equal(a.render()[0].theme, 'system')
  server.post({ theme: 'light' })
  await a.pull()
  assert.equal(a.saved().theme, 'light')
  assert.equal(a.render()[0].theme, 'light')
  assert.deepEqual(posts, [])
})

test('round 7: first sync waits for a durable queue when quota blocks it', async () => {
  const disk = storage()
  const server = { prefs: {}, version: 0 }
  const posts = []
  const a = prefsHarness({ theme: 'dark' }, server, changes => {
    posts.push(changes)
    return { prefs: changes, version: 1 }
  }, disk, round6Clock())
  disk.removeItem('tmux-chat.prefs.synced')
  const allowQueue = round6QueueQuota(disk)
  await a.pull()
  assert.deepEqual(posts, [])
  assert.equal(a.queued(), null)
  allowQueue()
  await a.flush()
  assert.equal(posts.length, 1)
  assert.equal(posts[0].theme, 'dark')
})

for (const [key, initial, own, theirs] of [
  ['theme', 'light', 'dark', 'system'],
  ['textSize', 'default', 'large', 'small'],
]) {
  test(`round 7: update adopts the newer ${key} written inside its queue read`, async () => {
    const synced = key === 'theme' ? { theme: initial } : {}
    const { a, b, tabs, disk, server, posts, updateA, updateB } = await round6Tabs({ [key]: initial }, {
      synced, clock: { now: () => 2000 }, clockB: { now: () => 3000 },
    })
    const check = round7Intervene(disk, name => name === pendingKey, () => updateB(() => ({ [key]: theirs })))
    updateA(() => ({ [key]: own }))
    check()
    assert.equal(a.saved()[key], theirs)
    assert.equal(stamps(disk)[key], 3000)
    assert.equal(a.render()[0][key], theirs, 'A adopts before any storage event or flush')
    if (key === 'theme') assert.equal(round7Queue(disk).theme, theirs, 'A keeps B’s durable queue entry')
    b.close()
    await a.flush()
    assert.ok(posts.every(post => !(key in post)), 'A never sends K')

    const reloadPosts = []
    const reloadDisk = tabs.tab()
    const reload = prefsHarness(undefined, () => ({ prefs: {}, version: 0 }), changes => {
      reloadPosts.push(changes)
      return server.post(changes)
    }, reloadDisk, { now: () => 4000 })
    if (key !== 'theme') reloadDisk.removeItem('tmux-chat.prefs.synced')
    const [view] = await reload.pull()
    assert.equal(view[key], theirs)
    assert.equal(reloadPosts.length, 1)
    if (key === 'theme') assert.equal(reloadPosts[0][key], theirs)
    else assert.ok(!(key in reloadPosts[0]), 'text size is local-only')
  })
}

test('round 7: mergeLocal adopts the newer theme on the store read', async () => {
  const initial = { theme: 'light' }
  const disk = storage()
  const server = sharedPrefs(initial)
  const posts = []
  const a = prefsHarness(initial, server.get, changes => { posts.push(changes); return server.post(changes) }, disk, { now: () => 2000 })
  const b = prefsHarness(undefined, server.get, server.post, disk, { now: () => 3000 })
  await a.pull()
  const [, updateB] = await b.pull()
  server.post({ theme: 'dark' })
  const check = round7AtStore(disk, () => updateB(() => ({ theme: 'system' })))
  const [view] = await a.pull()
  check()
  assert.equal(a.saved().theme, 'system')
  assert.equal(stamps(disk).theme, 3000)
  assert.equal(view.theme, 'system', 'A adopts within the server merge')
  assert.deepEqual(posts, [])
})

test('round 7: update loses a stamp tie inside its queue read', async () => {
  const initial = { theme: 'light' }
  const { a, disk, updateA, updateB, posts } = await round6Tabs(initial, {
    synced: initial, clock: { now: () => 2000 },
  })
  const check = round7Intervene(disk, key => key === pendingKey, () => updateB(() => ({ theme: 'system' })))
  updateA(() => ({ theme: 'dark' }))
  check()
  assert.equal(stamps(disk).theme, 2000)
  assert.equal(a.saved().theme, 'system')
  assert.equal(a.render()[0].theme, 'system')
  assert.equal(round7Queue(disk).theme, 'system')
  await a.flush()
  assert.deepEqual(posts, [])
})

test('round 7: drafts merge additions and clears on the store read without lowering the stamp', async () => {
  const original = { '%7:b': { text: 'Before clear', at: 1 } }
  const own = { '%7:a': { text: 'A’s new draft', at: 2 } }
  const theirs = { '%7:b': { text: '', at: 3 }, '%7:c': { text: 'B’s new draft', at: 3 } }
  const { a, disk, updateA, updateB } = await round6Tabs({ drafts: original }, {
    synced: { drafts: original }, clock: { now: () => 2000 }, clockB: { now: () => 3000 },
  })
  const check = round7AtStore(disk, () => updateB(() => ({ drafts: theirs })))
  updateA(() => ({ drafts: { ...original, ...own } }))
  check()
  assert.deepEqual(a.saved().drafts, { ...theirs, ...own })
  assert.equal(stamps(disk).drafts, 3000)
  await settle()
  assert.deepEqual(plain(a.render()[0].drafts), { ...theirs, ...own })
})

test('round 7: one prefs write refuses the newer key and writes the other', async () => {
  const { a, disk, updateA, updateB } = await round6Tabs({ textSize: 'default', recentMode: 'dropdown' }, {
    clock: { now: () => 2000 }, clockB: { now: () => 3000 },
  })
  const check = round7AtStore(disk, () => updateB(() => ({ textSize: 'small' })))
  updateA(() => ({ textSize: 'large', recentMode: 'strip' }))
  check()
  assert.equal(a.saved().textSize, 'small')
  assert.equal(a.render()[0].textSize, 'small')
  assert.equal(a.saved().recentMode, 'strip')
  assert.deepEqual(stamps(disk), { textSize: 3000, recentMode: 2000 })
})

test('round 7: an unstamped change on the store read wins by value', async () => {
  const { a, tabs, disk, updateA } = await round6Tabs({ textSize: 'default', _at: { textSize: 1000 } }, {
    clock: { now: () => 2000 },
  })
  const older = tabs.tab()
  const check = round7AtStore(disk, () => older.setItem(prefsKey, JSON.stringify({ ...a.saved(), textSize: 'small' })))
  updateA(() => ({ textSize: 'large' }))
  check()
  assert.equal(a.saved().textSize, 'small')
  assert.equal(stamps(disk).textSize, 1000)
  assert.equal(a.render()[0].textSize, 'small')
})

test('round 7: a refusal after a durable queue write removes the lost entry before reload', async () => {
  const initial = { theme: 'light' }
  const { a, tabs, disk, setQuota, updateA, posts } = await round6Tabs(initial, { synced: initial })
  setQuota(true)
  updateA(() => ({ theme: 'dark' }))
  assert.equal(round7Queue(disk).theme, 'dark')
  assert.equal(a.saved().theme, 'light')
  setQuota(false)
  const older = tabs.tab()
  const check = round7AtStore(disk, () => older.setItem(prefsKey, JSON.stringify({ ...a.saved(), theme: 'system' })))
  updateA(() => ({}))
  check()
  assert.equal(a.saved().theme, 'system')
  assert.ok(!('theme' in round7Queue(disk)), 'the refused write leaves the queue in the same call')
  const reload = prefsHarness(undefined, offline, changes => { posts.push(changes); return offline() }, tabs.tab())
  const [view] = await reload.pull()
  assert.equal(view.theme, 'system')
  await a.flush()
  assert.equal(a.render()[0].theme, 'system')
  assert.deepEqual(posts, [])
})

test('round 7: a fresh edit after a newer write keeps its own claim', async () => {
  const initial = { theme: 'light' }
  const { a, b, clock, server, posts, updateA, updateB } = await round6Tabs(initial, { synced: initial })
  updateA(() => ({ theme: 'dark' }))
  clock.step()
  updateB(() => ({ theme: 'system' }))
  clock.step()
  updateA(() => ({ theme: 'light' }))
  await a.flush()
  await settle()
  assert.deepEqual(posts, [{ theme: 'light' }])
  assert.equal(a.saved().theme, 'light')
  assert.equal(server.get().prefs.theme, 'light')
  assert.equal(b.render()[0].theme, 'light')
})

for (const writer of ['older bundle', 'other tab']) {
  test(`round 7: the listener drops only its lost entry after a write by an ${writer}`, async () => {
    const initial = { theme: 'light' }
    const { a, tabs, disk, clock, updateA, updateB, posts } = await round6Tabs(initial, { synced: initial })
    updateA(() => ({ theme: 'dark' }))
    assert.equal(round7Queue(disk).theme, 'dark')
    if (writer === 'other tab') {
      clock.step()
      updateB(() => ({ theme: 'system' }))
    } else {
      tabs.tab().setItem(prefsKey, JSON.stringify({ ...a.saved(), theme: 'system' }))
    }
    await settle()
    assert.equal(round7Queue(disk).theme, writer === 'other tab' ? 'system' : undefined, 'the listener settles the queue before A flushes')
    await a.flush()
    assert.equal(a.render()[0].theme, 'system')
    assert.deepEqual(posts, [])
  })
}

test('round 7 table 1.1: the accepted key settles at its own stamp', async () => {
  const { a, disk, clock, updateA } = await round6Tabs()
  updateA(() => ({ textSize: 'large' }))
  assert.equal(a.saved().textSize, 'large')
  assert.equal(stamps(disk).textSize, clock.now())
  clock.step()
  updateA(() => ({}))
  assert.equal(stamps(disk).textSize, clock.now() - 1000, 'there is no claim left to retry')
})

test('round 7 table 1.3: a write preserves another key that lands at the store read', async () => {
  const { a, disk, updateA, updateB } = await round6Tabs({ textSize: 'default', recentMode: 'dropdown' }, {
    clock: { now: () => 2000 }, clockB: { now: () => 3000 },
  })
  const check = round7AtStore(disk, () => updateB(() => ({ recentMode: 'strip' })))
  updateA(() => ({ textSize: 'large' }))
  check()
  assert.equal(a.saved().textSize, 'large')
  assert.equal(a.saved().recentMode, 'strip')
  assert.deepEqual(stamps(disk), { textSize: 2000, recentMode: 3000 })
})

test('round 7 table 1.5: a newer stamp at the store read refuses a queued prefs retry', async () => {
  const initial = { theme: 'light' }
  const { a, disk, setQuota, updateA, updateB, posts } = await round6Tabs(initial, {
    synced: initial, clock: { now: () => 2000 }, clockB: { now: () => 3000 },
  })
  setQuota(true)
  updateA(() => ({ theme: 'dark' }))
  assert.equal(round7Queue(disk).theme, 'dark')
  setQuota(false)
  const check = round7AtStore(disk, () => updateB(() => ({ theme: 'system' })))
  await a.flush()
  check()
  assert.equal(a.saved().theme, 'system')
  assert.equal(stamps(disk).theme, 3000)
  assert.equal(round7Queue(disk).theme, 'system')
  assert.equal(a.render()[0].theme, 'system')
  assert.deepEqual(posts, [])
})

test('round 7 table 1.9: an unavailable prefs write keeps the original claim', async () => {
  const { a, disk, clock, setQuota, updateA } = await round6Tabs()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  assert.equal(a.saved().textSize, 'default')
  assert.equal(a.render()[0].textSize, 'large')
  setQuota(false)
  clock.step()
  await a.pull()
  assert.equal(a.saved().textSize, 'large')
  assert.equal(stamps(disk).textSize, clock.now() - 1000)
})

test('round 7 table 2.5: a different key leaves the stored pending edit ready to send', async () => {
  const { a, clock, updateA, updateB, posts } = await round6Tabs({ theme: 'light' }, { synced: { theme: 'light' } })
  updateA(() => ({ theme: 'dark' }))
  clock.step()
  updateB(() => ({ textSize: 'large' }))
  await settle()
  await a.flush()
  assert.deepEqual(posts, [{ theme: 'dark' }])
  assert.equal(a.saved().textSize, 'large')
})

test('round 7 table 2.7: stored pending drafts still send when another tab edits drafts', async () => {
  const { a, b, clock, updateA, updateB, posts } = await round6Tabs({ drafts: {} }, { synced: { drafts: {} } })
  const own = { '%7:a': { text: 'A’s draft', at: 1 } }
  const theirs = { '%7:b': { text: 'B’s draft', at: 2 } }
  updateA(() => ({ drafts: own }))
  clock.step()
  updateB(() => ({ drafts: theirs }))
  await settle()
  assert.deepEqual(plain(a.render()[0].drafts), { ...own, ...theirs })
  await a.flush()
  assert.equal(posts.length, 1)
  assert.deepEqual(posts[0].drafts, own)
  await b.flush()
  await settle()
  assert.deepEqual(a.saved().drafts, { ...own, ...theirs })
})

test('round 7 table 2.8: an in-flight request settles while a newer local choice waits', async () => {
  const initial = { theme: 'light' }
  const reply = Promise.withResolvers()
  const { a, b, clock, server, updateA, updateB, posts } = await round6Tabs(initial, {
    synced: initial, post: () => reply.promise,
  })
  updateA(() => ({ theme: 'dark' }))
  const saving = a.flush()
  clock.step()
  updateB(() => ({ theme: 'system' }))
  await settle()
  assert.deepEqual(posts, [{ theme: 'dark' }])
  assert.equal(a.render()[0].theme, 'dark', 'the sent choice waits for its answer')
  reply.resolve(server.post({ theme: 'dark' }))
  await saving
  assert.equal(a.render()[0].theme, 'system')
  await b.flush()
  assert.equal(server.get().prefs.theme, 'system')
})

test('round 7 table 1.2: store refuses a stamp tie without writing or sending an event', async () => {
  const { a, disk, updateA, updateB } = await round6Tabs({ textSize: 'default' }, { clock: { now: () => 2000 } })
  const { setItem } = disk
  let writes = 0
  let events = 0
  disk.setItem = (key, value) => {
    if (key === prefsKey) writes++
    setItem(key, value)
  }
  disk.addEventListener('tether-prefs-stored', () => { events++ })
  const check = round7AtStore(disk, () => updateB(() => ({ textSize: 'small' })))
  updateA(() => ({ textSize: 'large' }))
  check()
  assert.equal(a.saved().textSize, 'small')
  assert.equal(stamps(disk).textSize, 2000)
  assert.equal(a.render()[0].textSize, 'small')
  assert.equal(writes, 0)
  assert.equal(events, 0)
})

test('round 7: drafts re-queued at the old baseline still need a new queue write', async () => {
  const disk = storage()
  const reply = Promise.withResolvers()
  const server = sharedPrefs({ drafts: {} })
  const posts = []
  const queuedAtPost = []
  const a = prefsHarness({ drafts: {} }, server.get, changes => {
    posts.push(changes)
    queuedAtPost.push(round7Queue(disk).drafts)
    return posts.length === 1 ? reply.promise : server.post(changes)
  }, disk, round6Clock())
  const [, update] = await a.pull()
  const drafts = { '%7:a': { text: 'Local text', at: 12 } }
  update(() => ({ drafts }))
  const saving = a.flush()
  assert.deepEqual(posts, [{ drafts }])
  disk.removeItem(pendingKey)
  const allowQueue = round6QueueQuota(disk)
  reply.resolve(server.post({ drafts: {} }))
  await saving
  await a.flush()
  assert.equal(posts.length, 1, 'the previous queue write cannot authorize the re-queue')
  allowQueue()
  await a.flush()
  assert.deepEqual(posts, [{ drafts }, { drafts }])
  assert.deepEqual(queuedAtPost, [drafts, drafts], 'recovery rewrites the same value before sending')
})

test('round 7: first sync marks choices that match a baseline left by a failed cleanup', async () => {
  const disk = storage()
  disk.setItem(pendingKey, JSON.stringify({ theme: 'dark' }))
  const reply = Promise.withResolvers()
  const posts = []
  const a = prefsHarness({ theme: 'dark' }, { prefs: {}, version: 0 }, changes => {
    posts.push(changes)
    return posts.length === 1 ? reply.promise : { prefs: changes, version: 2 }
  }, disk, round6Clock())
  disk.removeItem('tmux-chat.prefs.synced')
  await a.pull()
  assert.deepEqual(posts, [{ theme: 'dark' }])
  disk.removeItem(pendingKey)
  const { removeItem } = disk
  const allowQueue = round6QueueQuota(disk)
  disk.removeItem = key => {
    if (key === pendingKey) throw new DOMException('Quota reached', 'QuotaExceededError')
    removeItem(key)
  }
  reply.resolve({ prefs: { theme: 'dark' }, version: 1 })
  await settle()
  await a.pull()
  assert.equal(posts.length, 1, 'a failed first-sync write sends none of its keys')
  allowQueue()
  disk.removeItem = removeItem
  await a.flush()
  assert.equal(posts.length, 2)
  assert.equal(posts[1].theme, 'dark')
})

test('round 7: dropping an unqueued edit stops its mark from writing the older in-flight value', async () => {
  const initial = { theme: 'light' }
  const reply = Promise.withResolvers()
  const { a, disk, clock, server, updateA, updateB } = await round6Tabs(initial, {
    synced: initial, post: () => reply.promise,
  })
  updateA(() => ({ theme: 'dark' }))
  const saving = a.flush()
  const allowQueue = round6QueueQuota(disk)
  updateA(() => ({ theme: 'light' }))
  allowQueue()
  clock.step()
  updateB(() => ({ theme: 'system' }))
  await settle()
  assert.equal(round7Queue(disk).theme, 'system', 'the mark must leave with A’s cancelled edit')
  reply.resolve(server.post({ theme: 'dark' }))
  await saving
})

test('round 7 table 2.3: the queue read can expose a newer stamp for a stored pending key', async () => {
  const initial = { theme: 'light' }
  const { a, disk, clock, updateA, updateB, posts } = await round6Tabs(initial, { synced: initial })
  updateA(() => ({ theme: 'dark' }))
  assert.equal(a.saved().theme, 'dark')
  assert.equal(round7Queue(disk).theme, 'dark')
  clock.step()
  const check = round7Intervene(disk, key => key === pendingKey, () => updateB(() => ({ theme: 'system' })))
  await a.flush()
  check()
  assert.equal(round7Queue(disk).theme, 'system')
  assert.equal(a.render()[0].theme, 'system')
  assert.deepEqual(posts, [])
})

test('round 7: a refused claim cannot return after its old disk value comes back', async () => {
  const disk = storage()
  const initial = { textSize: 'default', _at: { textSize: 1000 } }
  const a = prefsHarness(initial, offline, offline, disk, { now: () => 2000 })
  const [, update] = await a.pull()
  const check = round7AtStore(disk, () => disk.setItem(prefsKey, JSON.stringify({ ...initial, textSize: 'small' })))
  update(() => ({ textSize: 'large' }))
  check()
  assert.equal(a.render()[0].textSize, 'small')
  disk.setItem(prefsKey, JSON.stringify(initial))
  update(() => ({}))
  assert.equal(a.saved().textSize, 'default', 'the cleared claim cannot write again')
  assert.equal(stamps(disk).textSize, 1000)
})
