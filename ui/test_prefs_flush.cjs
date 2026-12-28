const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { afterEach, beforeEach, test } = require('node:test')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')
const { IDBFactory } = require('fake-indexeddb')

const compiled = new Map()
function load(name, imports = {}, globals = {}) {
  const exports = {}
  if (!compiled.has(name)) {
    compiled.set(name, ts.transpileModule(readFileSync(`src/${name}.ts`, 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
    }).outputText)
  }
  runInNewContext(compiled.get(name), { ...globals, exports, require: name => {
    assert.ok(Object.hasOwn(imports, name), `Unexpected import: ${name}`)
    return imports[name]
  } })
  return exports
}

const zone = load('zone', { react: {} })
const api = load('api', { './zone': zone })
const imports = { react: {}, './prefsStore': load('prefsStore'), './api': api, './layouts': { DEFAULT_LOOK: {} }, './zone': zone }
// Earlier tests assert draft text and timestamps. R10 tests also assert the per-edit stamp.
const draftContents = drafts => Object.fromEntries(Object.entries(drafts).map(([id, { text, at }]) =>
  [id, { text, at }]))
const pendingKey = 'tmux-chat.prefs.pending'
const prefsKey = 'tmux-chat.prefs.v1'
const rejectedKey = 'tmux-chat.prefs.rejected'
const settle = () => new Promise(setImmediate)
const browserKey = 'tmux-chat.prefs.browser'
const livePrefix = 'tether-prefs-live:'
const queuePrefix = 'tmux-chat.prefs.queue.'
const idbEnabled = process.env.PREFS_IDB !== '0'
const baselineR9 = process.env.PREFS_R9_BASELINE === '1'
const locksEnabled = baselineR9 && process.env.PREFS_LOCKS !== '0'
const requiresIDB = { skip: idbEnabled ? false : 'requires IndexedDB' }
const requiresLock = requiresIDB
const groups = new Set()
let lockCalls = 0
beforeEach(() => { groups.clear(); lockCalls = 0 })
afterEach(() => {
  for (const group of groups) group.close()
  if (!baselineR9) assert.equal(lockCalls, 0, 'finding 5: prefs writes must never request a Web Lock')
})

function fakeLocks() {
  const names = new Map()
  const states = name => {
    if (!names.has(name)) names.set(name, { waiting: [], idlers: new Set() })
    return names.get(name)
  }
  function advance(name, state) {
    if (state.held) return
    const request = state.waiting.shift()
    if (!request) {
      for (const resolve of state.idlers) resolve()
      state.idlers.clear()
      return
    }
    state.held = request
    request.signal?.removeEventListener('abort', request.abort)
    run(name, state, request, { name, mode: 'exclusive' })
  }
  function run(name, state, request, lock) {
    queueMicrotask(async () => {
      if (lock && state.held !== request) return
      try { request.resolve(await request.callback(lock)) }
      catch (error) { request.reject(error) }
      finally {
        if (state.held === request) {
          state.held = undefined
          advance(name, state)
        }
      }
    })
  }
  function drop(name, state, request) {
    state.waiting.splice(state.waiting.indexOf(request), 1)
    request.signal?.removeEventListener('abort', request.abort)
    request.reject(new DOMException('Lock request dropped', 'AbortError'))
    advance(name, state)
  }
  return {
    forTab: owner => ({
      request(name, options, callback) {
        if (typeof options === 'function') [options, callback] = [{}, options]
        const { mode = 'exclusive', signal, ifAvailable } = options
        assert.equal(mode, 'exclusive')
        if (signal?.aborted) return Promise.reject(new DOMException('Already aborted', 'AbortError'))
        const state = states(name)
        return new Promise((resolve, reject) => {
          const request = { owner, callback, resolve, reject, signal }
          if (ifAvailable && state.held) {
            run(name, state, request, null)
            return
          }
          request.abort = () => drop(name, state, request)
          state.waiting.push(request)
          signal?.addEventListener('abort', request.abort, { once: true })
          advance(name, state)
        })
      },
    }),
    closeTab(owner) {
      for (const [name, state] of names) {
        for (const request of state.waiting.filter(request => request.owner === owner)) drop(name, state, request)
        if (state.held?.owner === owner) state.held = undefined
        advance(name, state)
      }
    },
    idle() {
      const state = states('tether-prefs')
      return state.held || state.waiting.length ? new Promise(resolve => state.idlers.add(resolve)) : Promise.resolve()
    },
    heldBy: (owner, name = 'tether-prefs') => states(name).held?.owner === owner,
  }
}

function storage({ tabs = false, lag = false } = {}) {
  const items = new Map()
  const facades = new Set()
  const history = []
  const manager = fakeLocks()
  const factory = new IDBFactory()
  const active = new Set()
  const transactions = []
  const channels = new Set()
  let deliveriesInFlight = 0
  let opensInFlight = 0
  const later = callback => {
    deliveriesInFlight++
    setImmediate(() => {
      try { callback() } finally { deliveriesInFlight-- }
    })
  }
  async function idle() {
    let quiet = 0
    for (let turn = 0; turn < 500; turn++) {
      await settle()
      if (baselineR9) await manager.idle()
      if (active.size || deliveriesInFlight || opensInFlight) quiet = 0
      else if (++quiet === 2) return
    }
    assert.fail(`prefs did not settle: opens=${opensInFlight}, deliveries=${deliveriesInFlight}, transactions=${[...active].map(tx => `${tx.mode}/${tx.stores}`)}`)
  }
  const group = { tab, idle, history, transactions, factory, close: () => {
    for (const facade of facades) facade.closeTab()
  } }
  groups.add(group)
  let revision = 0
  function tab() {
    const listeners = new Map()
    const cache = lag ? new Map(items) : items
    const seen = new Map()
    const deliveries = []
    let pause = false
    let pauseBroadcast = false
    const broadcasts = []
    const connections = new Set()
    class BroadcastChannel {
      constructor(name) {
        this.name = name
        this.owner = facade
        channels.add(this)
      }
      postMessage(value) {
        for (const receiver of channels) {
          if (receiver === this || receiver.name !== this.name) continue
          const data = structuredClone(value)
          receiver.owner.broadcast(() => {
            if (channels.has(receiver)) receiver.onmessage?.({ data })
          })
        }
      }
      close() { channels.delete(this) }
    }
    const indexedDB = {
      open(...args) {
        const request = factory.open(...args)
        opensInFlight++
        let waiting = true
        const done = () => { if (waiting) { waiting = false; opensInFlight-- } }
        request.addEventListener('blocked', done)
        request.addEventListener('error', done)
        request.addEventListener('success', () => {
          done()
          const db = request.result
          connections.add(db)
          const transaction = db.transaction.bind(db)
          db.transaction = (storeNames, mode, options) => {
            const stores = typeof storeNames === 'string' ? [storeNames] : [...storeNames]
            const info = { owner: facade, stores, mode: mode ?? 'readonly', options }
            transactions.push(info)
            facade.beforeTransaction?.(info)
            const tx = transaction(storeNames, mode, options)
            info.tx = tx
            active.add(info)
            for (const event of ['complete', 'abort', 'error']) {
              tx.addEventListener(event, () => { info.outcome = event; active.delete(info) })
            }
            facade.onTransaction?.(info)
            return tx
          }
        })
        return request
      },
    }
    const write = (key, newValue) => {
      const oldValue = cache.get(key) ?? null
      const rev = ++revision
      const set = (map, value) => value === null ? map.delete(key) : map.set(key, value)
      set(items, newValue)
      set(cache, newValue)
      seen.set(key, rev)
      history.push({ tab: facade, key, value: newValue, locked: manager.heldBy(facade) })
      if (tabs && newValue !== oldValue) {
        for (const other of facades) {
          if (other === facade) continue
          const event = { type: 'storage', key, oldValue, newValue, storageArea: other }
          other.deliver(() => {
            if (lag && !other.receive(key, newValue, rev)) return
            other.dispatchEvent(event)
          })
        }
      }
    }
    const facade = {
      getItem: key => cache.get(key) ?? null,
      key: index => [...cache.keys()][index] ?? null,
      get length() { return cache.size },
      setItem: (key, value) => write(key, String(value)),
      removeItem: key => write(key, null),
      addEventListener: (type, listener) => {
        facades.add(facade)
        if (!listeners.has(type)) listeners.set(type, new Set())
        listeners.get(type).add(listener)
      },
      removeEventListener: (type, listener) => listeners.get(type)?.delete(listener),
      dispatchEvent: event => {
        for (const listener of listeners.get(event.type) ?? []) listener(event)
      },
      factory, indexedDB, BroadcastChannel, transactions,
      broadcast: callback => pauseBroadcast ? broadcasts.push(callback) : later(callback),
      holdBroadcast() {
        pauseBroadcast = true
        return () => {
          pauseBroadcast = false
          for (const callback of broadcasts.splice(0)) later(callback)
        }
      },
      deliver: callback => pause ? deliveries.push(callback) : later(callback),
      holdDelivery() {
        pause = true
        return () => {
          pause = false
          for (const callback of deliveries.splice(0)) later(callback)
        }
      },
      receive(key, value, rev) {
        if ((seen.get(key) ?? 0) > rev) return false
        seen.set(key, rev)
        if (value === null) cache.delete(key)
        else cache.set(key, value)
        return true
      },
      closeTab() {
        manager.closeTab(facade)
        for (const channel of channels) if (channel.owner === facade) channel.close()
        for (const info of active) if (info.owner === facade) {
          try { info.tx.abort() } catch { /* transaction already finished */ }
        }
        for (const db of connections) db.close()
        facades.delete(facade)
        listeners.clear()
      },
      idle,
      inLock: name => manager.heldBy(facade, name),
      history,
    }
    facade.locks = manager.forTab(facade)
    facades.add(facade)
    return facade
  }
  return tabs ? group : tab()
}

function records(disk) {
  return Object.fromEntries(Array.from({ length: disk.length }, (_, i) => disk.key(i))
    .filter(key => key?.startsWith(queuePrefix))
    .map(key => [key, JSON.parse(disk.getItem(key))]))
}

async function effectiveQueue(disk) {
  let pending = {}
  let present = {}
  let loaded = false
  if (idbEnabled && !baselineR9) {
    try {
      pending = await pendingEntries(disk)
      present = await readIDB(disk, 'prefs')
      loaded = true
    } catch (error) {
      if (error.name !== 'AbortError') throw error
    }
  }
  if (!loaded) {
    const legacy = JSON.parse(disk.getItem(pendingKey) ?? '{}')
    for (const [key, value] of Object.entries(legacy)) pending[key] = { value, at: 0, tab: '', state: 'queued' }
  }
  for (const record of Object.values(records(disk))) {
    for (const [key, row] of Object.entries(record.entries)) {
      const entry = { ...row, tab: row.tab ?? record.tab }
      const newest = pending[key] ?? present[key]
      if (!newest || stampOrder([entry.at, entry.tab], [newest.at, newest.tab]) > 0) pending[key] = entry
    }
  }
  return pending
}

const queued = async disk => {
  const values = Object.fromEntries(Object.entries(await effectiveQueue(disk))
    .filter(([, entry]) => entry.state === 'queued').map(([key, entry]) => [key, entry.value]))
  return Object.keys(values).length ? JSON.stringify(values) : null
}
const rejectedEntries = async disk => Object.fromEntries(Object.entries(await effectiveQueue(disk))
  .filter(([, entry]) => entry.state === 'rejected'))
const idle = async disk => {
  if (disk) await disk.idle()
  else await Promise.all([...groups].map(group => group.idle()))
}
function readIDB(disk, name) {
  return new Promise((resolve, reject) => {
    const open = disk.factory.open('tether-prefs')
    open.onupgradeneeded = () => open.transaction.abort()
    open.onerror = () => reject(open.error)
    open.onsuccess = () => {
      const db = open.result
      const tx = db.transaction(name)
      const store = tx.objectStore(name)
      const keys = store.getAllKeys()
      const values = store.getAll()
      tx.oncomplete = () => {
        db.close()
        resolve(plain(Object.fromEntries(keys.result.map((key, index) => [key, values.result[index]]))))
      }
      tx.onabort = () => { db.close(); reject(tx.error) }
    }
  })
}
const stored = async disk => Object.fromEntries(Object.entries(await readIDB(disk, 'prefs'))
  .map(([key, entry]) => [key, entry.value]))
const stamps = async disk => Object.fromEntries(Object.entries(await readIDB(disk, 'prefs'))
  .map(([key, entry]) => [key, [entry.at, entry.tab]]))
const meta = disk => readIDB(disk, 'meta')
const pendingEntries = disk => readIDB(disk, 'pending')
const localStorage = storage()
const { rejectedKeep, loadPending } = load('prefs', imports, { localStorage })
const plain = value => JSON.parse(JSON.stringify(value))
test('prefs legacy pending reads valid keys and tolerates invalid data and blocked storage', () => {
  const queue = { order: ['a'], timeZone: 'America/New_York' }
  localStorage.setItem(pendingKey, JSON.stringify(queue))
  assert.deepEqual(plain(loadPending()), queue)
  for (const value of ['{"unknown":true}', '{broken', 'null', '[]', '42', '"text"']) {
    localStorage.setItem(pendingKey, value)
    assert.deepEqual(plain(loadPending()), {})
  }
  localStorage.setItem(pendingKey, '{"order":["a"],"unknown":true}')
  assert.deepEqual(plain(loadPending()), { order: ['a'] })
  const blocked = load('prefs', imports, { localStorage: {
    getItem: () => { throw new Error('Blocked') },
  } })
  assert.deepEqual(plain(blocked.loadPending()), {})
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

async function testFlush(error, newer, expected, retries, warns) {
  const attempts = []
  const entered = Promise.withResolvers()
  const reply = Promise.withResolvers()
  const stored = { prefs: { waitingOrder: 'oldest', theme: 'system' }, version: 1 }
  const prefs = prefsHarness(stored.prefs, stored, batch => {
    attempts.push(batch)
    entered.resolve()
    return reply.promise.then(() => {
      if (error) throw error
      return { prefs: batch, version: 2 }
    })
  })
  const [, update] = await prefs.pull()
  update(() => changes)
  const saving = prefs.flush()
  await entered.promise
  try {
    assert.deepEqual(JSON.parse((await prefs.queued())), changes, 'the in-flight edit stays durable')
    update(() => newer)
    assert.deepEqual(JSON.parse((await prefs.queued())), { ...changes, ...newer })
  } finally {
    reply.resolve()
    await saving
  }
  assert.deepEqual(attempts, [changes])
  assert.deepEqual(JSON.parse((await prefs.queued()) ?? '{}'), expected)
  assert.equal(prefs.warnings.filter(([message]) => message === 'Preference save rejected:').length, warns)
  if (retries) assert.equal(prefs.retryDelay(), 2000)
}

function prefsHarness(initial, get, post, localStorage = storage(), { reader = false, now, noIDB = false, noLocks = false, tabByte, session } = {}) {
  const lockTimers = new Set()
  const livenessRequests = []
  const warnings = []
  const errors = []
  if (!reader) localStorage.setItem('tmux-chat.prefs.synced', '1')
  if (initial) localStorage.setItem(prefsKey, JSON.stringify(initial))
  const slots = []
  let slot = 0
  let pull
  let cleanup
  let timer, renderError
  let stateUpdates
  const layouts = []
  let readerState, sameWindowReader  // useStoredPrefs in this window, beside usePrefs (B767)
  const react = {
    useState: init => {
      if (readerState) {
        const r = readerState, i = r.slot++
        if (!(i in r.slots)) r.slots[i] = typeof init === 'function' ? init() : init
        return [r.slots[i], update => { r.slots[i] = typeof update === 'function' ? update(r.slots[i]) : update }]
      }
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
    useEffect: effect => { if (readerState) readerState.effect ??= effect; else pull ??= effect },
    useLayoutEffect: effect => { layouts.push(effect) },
  }
  const globals = {
    Object, Event, localStorage, sessionStorage: session, AbortController, DOMException, TextEncoder,
    crypto: tabByte === undefined ? globalThis.crypto : {
      getRandomValues: bytes => bytes.fill(tabByte),
    },
    navigator: !noLocks && (!baselineR9 || locksEnabled) ? { locks: { request: (name, ...args) => {
      if (name.startsWith(livePrefix)) livenessRequests.push(name)
      else lockCalls++
      return localStorage.locks.request(name, ...args)
    } } } : {},
    indexedDB: idbEnabled && !noIDB ? localStorage.indexedDB : undefined,
    BroadcastChannel: localStorage.BroadcastChannel,
    setTimeout: callback => (lockTimers.add(callback), callback),
    clearTimeout: callback => lockTimers.delete(callback),
    console: { ...console, warn: (...args) => warnings.push(args), error: (...args) => errors.push(args) },
    ...(now ? { Date: class extends Date { static now() { return now() } } } : {}),
    document: { visibilityState: 'visible', addEventListener() {}, removeEventListener() {} },
    window: {
      setInterval() {}, clearInterval() {}, clearTimeout() { timer = undefined },
      addEventListener: localStorage.addEventListener,
      removeEventListener: localStorage.removeEventListener,
      dispatchEvent: localStorage.dispatchEvent,
      setTimeout: (callback, delay) => { timer = { callback, delay } },
    },
  }
  const { usePrefs, useStoredPrefs } = load('prefs', { ...imports, './prefsStore': load('prefsStore', {}, globals), react, './api': {
    ...api, request: async (path, body) => {
      assert.equal(path, 'prefs')
      if (body) {
        const started = localStorage.transactions.filter(tx =>
          tx.owner === localStorage && tx.mode === 'readonly' && tx.stores.includes('pending'))
        if (started.length) assert.equal(started.at(-1).outcome, 'complete', 'the flush read completes before its POST')
        return post(plain(body.changes), plain({ stamps: body.stamps, browser: body.browser }))
      }
      return typeof get === 'function' ? get() : get
    },
  } }, globals)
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
    unmount: () => cleanup?.(),
    pagehide: () => localStorage.dispatchEvent({ type: 'pagehide' }),
    livenessRequests,
    close: () => {
      if (reader) return cleanup?.()
      localStorage.dispatchEvent({ type: 'pagehide' })
      cleanup?.()
      localStorage.closeTab()
    },
    revive: () => localStorage.dispatchEvent({ type: 'pageshow', persisted: true }),
    crash: () => {
      cleanup?.()
      localStorage.closeTab()
    },
    idle: () => idle(localStorage),
    warnings,
    errors,
    expireLockWait: () => {
      for (const callback of [...lockTimers]) {
        lockTimers.delete(callback)
        callback()
      }
    },
    holdStateUpdates: () => {
      const held = stateUpdates = []
      return () => {
        stateUpdates = undefined
        for (const apply of held) apply()
      }
    },
    readStored: () => {
      const r = readerState = sameWindowReader ??= { slots: [] }
      try {
        r.slot = 0
        useStoredPrefs()
        if (!r.started) { r.started = true; r.effect() }
      } finally { readerState = undefined }
      return r.slots[0]
    },
    pull: async () => {
      if (cleanup) localStorage.dispatchEvent(new Event('focus'))
      else mount()
      await idle(localStorage)
      return render()
    },
    flush: () => {
      const next = timer
      timer = undefined
      return next?.callback()
    },
    retryDelay: () => timer?.delay,
    saved: () => JSON.parse(localStorage.getItem(prefsKey)),
    queued: () => queued(localStorage),
    records: () => records(localStorage),
    rejectedEntries: () => rejectedEntries(localStorage),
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
  await idle()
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
  assert.deepEqual(JSON.parse((await prefs.queued())), { layout: split, showPaths: true })
  await prefs.flush()
  assert.deepEqual(batches.at(-1), { layout: split, showPaths: true })
  assert.equal((await prefs.queued()), null)
})

test('prefs shows drafts from both devices while resending the newer local draft', requiresIDB, async () => {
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
  assert.deepEqual(JSON.parse((await prefs.queued())), { drafts: merged })
  await prefs.flush()
  await idle()  // The reconciliation timer starts the async save without returning it.
  assert.deepEqual(batches, [{ drafts: merged }])
  assert.equal((await prefs.queued()), null)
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
  assert.deepEqual(JSON.parse((await prefs.queued())), { timeZone: choice })
  assert.equal(prefs.retryDelay(), 2000)

  await prefs.flush()
  assert.deepEqual(batches, [{ timeZone: choice }, { timeZone: choice }])
  assert.equal((await prefs.queued()), null)
  assert.equal(prefs.retryDelay(), undefined)
})

test('prefs ignores a malformed GET success and keeps the local choice', async () => {
  const choice = 'America/New_York'
  const prefs = zonePrefs(choice, {})
  const [before] = prefs.render()
  const [after] = await prefs.pull()
  assert.equal(after, before)
  assert.equal(prefs.saved().timeZone, choice, 'the first-paint cache retains the choice')
  assert.equal(zone.tetherZone(), choice)
  assert.equal((await prefs.queued()), null)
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
  await idle()
  prefs.render()
  assert.equal(zone.tetherZone(), 'Pacific/Auckland')
})

// A pull chooses between the GET and a save when it is called, as dce06f22 did. An edit that lands while the pull's
// pass waits for the lock must not turn the GET into a save: the server zone would then wait for the save's answer.
test('prefs mount pull keeps its GET when the mount seen stamp lands while its pass waits', async () => {
  const stored = { prefs: {}, version: 1, zone: 'Pacific/Chatham' }
  const batches = []
  let gets = 0
  let answer
  const save = new Promise(resolve => { answer = resolve })
  const prefs = prefsHarness({}, () => (gets++, stored), changes => (batches.push(changes), save))
  prefs.mount()
  const [, update] = prefs.render()
  update(() => ({ seen: { '%3': 1 } }))
  await prefs.idle()
  assert.equal(gets, 1, 'the mount pull asks the server')
  assert.deepEqual(batches, [], 'the save waits for its own timer')
  prefs.render()
  assert.equal(zone.tetherZone(), stored.zone, 'the server zone shows before any save answers')
  assert.deepEqual(JSON.parse((await prefs.queued())), { seen: { '%3': 1 } })
  const saving = prefs.flush()
  await prefs.idle()
  assert.deepEqual(batches, [{ seen: { '%3': 1 } }])
  answer({ prefs: { seen: { '%3': 1 } }, version: 2, zone: stored.zone })
  await saving
  await prefs.idle()
  assert.equal((await prefs.queued()), null)
})

test('prefs focus pull keeps its GET when an edit lands while its pass waits', async () => {
  const zones = ['Pacific/Chatham', 'Asia/Tokyo']
  const batches = []
  let gets = 0
  const prefs = prefsHarness({}, () => ({ prefs: {}, version: 1, zone: zones[gets++] }), changes => (
    batches.push(changes), { prefs: changes, version: 2, zone: zones[1] }
  ))
  const [, update] = await prefs.pull()
  assert.equal(zone.tetherZone(), zones[0])
  prefs.localStorage.dispatchEvent(new Event('focus'))
  update(() => ({ showPaths: true }))
  await prefs.idle()
  assert.equal(gets, 2, 'the focus pull asks the server')
  prefs.render()
  assert.equal(zone.tetherZone(), zones[1], 'the newer server zone shows before the save')
  assert.deepEqual(batches, [])
  await prefs.flush()
  await prefs.idle()
  assert.deepEqual(batches, [{ showPaths: true }])
  assert.equal((await prefs.queued()), null)
})

test('prefs mount pull saves an edit that a tab closed after this tab read storage', requiresIDB, async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({})
  const batches = []
  const post = changes => (batches.push(changes), server.post(changes))
  const b = prefsHarness(undefined, server.get, post, tabs.tab())
  const [, updateB] = await b.pull()
  const a = prefsHarness(undefined, server.get, post, tabs.tab())
  a.render()  // A reads storage before B's edit exists, so its mount pull chooses the GET.
  updateB(() => ({ theme: 'dark' }))
  b.close()
  await idle()  // B's storage events arrive before A listens, so only A's mount pass sees B's record.
  a.mount()
  await idle()
  assert.deepEqual(batches, [{ theme: 'dark' }], 'the mount sees the shared pending edit')
  assert.equal(server.get().prefs.theme, 'dark')
  await a.flush()
  await idle()
  assert.deepEqual(batches, [{ theme: 'dark' }])
  assert.equal((await a.queued()), null)
})

// A pull that chose the save can find nothing left to send when its pass runs. Every pull ends with a server reply,
// so it then asks the server: the server copy and zone must not wait for the next focus.
test('prefs mount pull asks the server when the copied save settled before its pass', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({})
  const batches = []
  let gets = 0
  const get = () => (gets++, server.get())
  const post = changes => (batches.push(changes), server.post(changes))
  const a = prefsHarness(undefined, get, post, tabs.tab())
  const [, updateA] = await a.pull()
  updateA(() => ({ theme: 'dark' }))
  await idle()
  const b = prefsHarness(undefined, get, post, tabs.tab())
  b.render()  // B reads A's unsent edit, so its mount pull chooses the save.
  await a.flush()
  await idle()
  assert.deepEqual(batches, [{ theme: 'dark' }])
  const before = gets
  b.mount()
  await idle()
  assert.equal(gets, before + 1, 'the mount pull asks the server')
  assert.deepEqual(batches, [{ theme: 'dark' }], 'B does not send the edit again')
  assert.equal((await b.queued()), null)
  const [current] = b.render()
  assert.equal(current.theme, 'dark')
})

test('prefs focus pull asks the server when another tab replaces its edit while its pass waits', requiresIDB, async () => {
  const tabs = storage({ tabs: true })
  const clock = round6Clock()
  const server = sharedPrefs({})
  const batches = []
  const post = (changes, context) => (batches.push(changes), server.post(changes, context))
  const a = prefsHarness(undefined, server.get, post, tabs.tab(), clock)
  const b = prefsHarness(undefined, server.get, post, tabs.tab(), clock)
  const [, editA] = await a.pull()
  const [, editB] = await b.pull()
  editB(() => ({ theme: 'light' }))
  await tabs.idle()
  clock.step()
  editA(() => ({ theme: 'dark' }))
  await tabs.idle()
  const [current] = await b.pull()
  assert.deepEqual(batches, [{ theme: 'dark' }], 'the focus flush picks the current shared entry')
  assert.equal(server.get().prefs.theme, 'dark')
  assert.equal(current.theme, 'dark')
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
  assert.equal((await prefs.queued()), null)

  const reloaded = prefsHarness(undefined, stored, undefined, prefs.localStorage)
  const [current] = await reloaded.pull()
  assert.equal(current.drafts['%1'].text === text, true, 'reload keeps all the text after a server pull')
  assert.equal((await reloaded.queued()), null, 'pull does not requeue the rejected draft')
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
  assert.deepEqual(JSON.parse((await prefs.queued())), { theme: 'dark' })
  await prefs.flush()
  assert.deepEqual(plain(prefs.render()[0].sidePins), localPins)
  assert.deepEqual(prefs.saved().sidePins, localPins)
  assert.equal((await prefs.queued()), null)
  update(() => ({ sidePins: editedPins }))
  await prefs.flush()
  assert.deepEqual(batches, [{ sidePins: localPins, theme: 'dark' }, { theme: 'dark' }, { sidePins: editedPins }])
  assert.deepEqual(prefs.saved().sidePins, editedPins)
  assert.equal((await prefs.queued()), null)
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

test('prefs restores Auckland after the reload POST is rejected, before polling', requiresIDB, async () => {
  const attempted = 'America/Coyhaique'
  const { prefs, calls } = reloadZone(attempted, () => ({
    prefs: { timeZone: 'Pacific/Auckland', theme: 'dark' }, version: 1, zone: 'Pacific/Auckland',
  }))
  const [current, , rejectedZone] = await prefs.pull()
  assert.equal(zone.tetherZone(), 'Pacific/Auckland')
  assert.equal(current.timeZone, 'Pacific/Auckland')
  assert.equal(current.theme, 'dark')
  assert.equal(prefs.saved().timeZone, 'Pacific/Auckland')
  assert.equal((await prefs.queued()), null)
  assert.deepEqual(calls, ['POST', 'GET'])
  assert.match(renderTimeZoneSetting(rejectedZone), /Tether could not use America\/Coyhaique on the server\. It still uses Pacific\/Auckland\./)
})

test('prefs keeps the attempted zone when the recovery GET fails and reports the zone after the next pull', requiresIDB, async () => {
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
  assert.equal((await prefs.queued()), null)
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

test('prefs displays the rejected zone after a second reload while GET still fails', requiresIDB, async () => {
  const attempted = 'America/Coyhaique'
  const { prefs, calls } = reloadZone(attempted, offline)
  await prefs.pull()
  assert.deepEqual(calls, ['POST', 'GET'])
  const reloaded = prefsHarness(undefined, offline, undefined, prefs.localStorage)
  const [current, , rejectedZone] = await reloaded.pull()
  assert.equal(current.timeZone, attempted)
  assert.match(renderTimeZoneSetting(rejectedZone), /Tether could not use America\/Coyhaique on the server\. It will use the server’s zone once it reconnects\./)
})

test('prefs restores Auckland after a second reload and keeps the note for this visit', requiresIDB, async () => {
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
  assert.equal((await meta(reloaded.localStorage)).rejected?.keys.length ?? 0, 0)
  assert.match(renderTimeZoneSetting(rejectedZone), /Tether could not use America\/New York on the server\. It still uses Pacific\/Auckland\./)
  assert.equal(prefsHarness(undefined, stored, undefined, prefs.localStorage).render()[2], undefined)
})

test('prefs clears the zone marker as soon as a new zone is sent', requiresIDB, async () => {
  const { prefs } = reloadZone('America/Coyhaique', offline)
  await prefs.pull()
  assert.notEqual((await meta(prefs.localStorage)).rejected?.keys.length ?? 0, 0)
  const reloaded = prefsHarness(undefined, offline, changes => {
    assert.deepEqual(changes, { timeZone: 'Europe/London' })
    return offline()
  }, prefs.localStorage)
  const [, update, previousNote] = await reloaded.pull()
  update(() => ({ timeZone: 'Europe/London' }))
  await reloaded.flush()
  assert.deepEqual([reloaded.render()[2], reloaded.localStorage.getItem(rejectedKey)], [undefined, null])
  assert.equal(previousNote, 'America/Coyhaique')
  assert.deepEqual(JSON.parse((await reloaded.queued())), { timeZone: 'Europe/London' })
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

const validId = value => typeof value === 'string' && /^[!-~]{1,128}$/.test(value)
const validStamp = value => Array.isArray(value) && value.length === 2 && Number.isSafeInteger(value[0]) &&
  value[0] >= 0 && (validId(value[1]) || (value[0] === 0 && value[1] === ''))
const stampOrder = (a, b) => a[0] - b[0] || (a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0)
function sharedPrefs(initial, version = 1, savedStamps = {}) {
  let stored = { prefs: initial, version }
  const byKey = new Map(Object.entries(savedStamps).map(([key, rows]) => [key, new Map(Object.entries(rows))]))
  return {
    get: () => stored,
    stamps: () => Object.fromEntries([...byKey].map(([key, rows]) => [key, Object.fromEntries(rows)])),
    post: (changes, { stamps, browser } = {}) => {
      const prefs = { ...stored.prefs }
      const skipped = []
      for (const [key, incoming] of Object.entries(changes)) {
        const stamp = stamps?.[key]
        if (validId(browser) && validStamp(stamp) && key !== 'drafts' && key !== 'seen') {
          const rows = byKey.get(key) ?? new Map()
          const previous = rows.get(browser)
          if (previous && stampOrder(previous, stamp) >= 0) { skipped.push(key); continue }
          rows.set(browser, stamp)
          if (rows.size > 32) rows.delete([...rows].sort((a, b) =>
            stampOrder(a[1], b[1]) || (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0))[0][0])
          byKey.set(key, rows)
        }
        if (key === 'drafts' || key === 'seen') {
          const items = { ...prefs[key] }
          const draftStamp = value => validStamp(value.stamp) ? value.stamp : [0, '']
          for (const [item, value] of Object.entries(incoming)) {
            const previous = items[item]
            const newer = key === 'drafts'
              ? !previous || (value.at - previous.at || stampOrder(draftStamp(value), draftStamp(previous))) > 0
              : value > (previous ?? 0)
            if (newer) items[item] = value
          }
          prefs[key] = items
        } else prefs[key] = incoming
      }
      if (skipped.length < Object.keys(changes).length) stored = { prefs, version: stored.version + 1 }
      return { ...stored, skipped }
    },
  }
}

test('tabs 1: a rejected 20,001-character draft survives another tab saving theme', requiresIDB, async () => {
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
  await idle()
  const adopted = b.render()[0].drafts[id].text
  assert.equal((await a.queued()), null)
  updateB(() => ({ theme: 'dark' }))
  await b.flush()
  a.close()

  const reloaded = prefsHarness(undefined, server.get, undefined, tabs.tab())
  const [current] = await reloaded.pull()
  assert.equal(current.drafts[id].text === text, true, 'the entire rejected draft survives reload and pull')
  assert.equal(adopted === text, true, 'B shows the draft from A')
  assert.deepEqual(batches, [{ theme: 'dark' }])
  assert.equal((await reloaded.queued()), null)
})

test('tabs 2: a device text size survives another tab saving theme', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({})
  const a = prefsHarness(undefined, server.get, undefined, tabs.tab())
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateA(() => ({ textSize: 'large' }))
  await idle()
  const adopted = b.render()[0].textSize
  updateB(() => ({ theme: 'dark' }))
  await b.flush()
  a.close()

  const [current] = await prefsHarness(undefined, server.get, undefined, tabs.tab()).pull()
  assert.equal(current.textSize, 'large', 'reload keeps the device preference')
  assert.equal(adopted, 'large', 'B adopts the device preference')
})

test('tabs 3: a rejected pin note survives another tab receiving server pins', requiresIDB, async () => {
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
  await idle()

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
  assert(writtenPins.length > 0)
  for (const value of writtenPins) assert.deepEqual(value, sidePins, 'cache snapshots keep the local note')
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

test('tabs 3b: B saves theme before A hears that its pin note is rejected', requiresIDB, async () => {
  const { sidePins, a, b, reload } = rejectedPinTabs()
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateA(() => ({ sidePins }))
  await idle()
  updateB(() => ({ theme: 'dark' }))
  await b.flush()
  await idle()
  await a.flush()
  await idle()
  a.close()
  assert.deepEqual(plain((await reload()).sidePins), sidePins, 'reload keeps the rejected note')
})

test('tabs 3c: B pulls a newer server version before A hears that its pin note is rejected', requiresIDB, async () => {
  const { sidePins, server, a, b, reload } = rejectedPinTabs()
  const [, updateA] = await a.pull()
  await b.pull()
  server.post({ seen: { '%9': 5 } })  // another device
  updateA(() => ({ sidePins }))
  await idle()
  await b.pull()
  await idle()
  await a.flush()
  await idle()
  a.close()
  assert.deepEqual(plain((await reload()).sidePins), sidePins, 'reload keeps the rejected note')
})

test('tabs 3d: an idle tab pulls a newer server version after another tab marked its pin note rejected', requiresIDB, async () => {
  const { sidePins, server, a, b, reload } = rejectedPinTabs()
  const [, updateA] = await a.pull()
  await b.pull()
  updateA(() => ({ sidePins }))
  await a.flush()
  await idle()
  server.post({ seen: { '%9': 5 } })  // another device
  await b.pull()
  await idle()
  a.close()
  assert.deepEqual(plain((await reload()).sidePins), sidePins, 'reload keeps the rejected note')
})

test('tabs 3e: a rejected draft survives when B saves or pulls before A hears the rejection', requiresIDB, async () => {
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
    await idle()
    if (order === 'save') {
      updateB(() => ({ theme: 'dark' }))
      await b.flush()
    } else await b.pull()
    await idle()
    await a.flush()
    await idle()
    if (b.retryDelay() !== undefined) await b.flush()
    await b.pull()
    const shown = plain(b.render()[0].drafts)
    a.close()
    b.close()
    const [current] = await prefsHarness(undefined, server.get, undefined, tabs.tab()).pull()
    assert.equal(current.drafts[id].text === text, true, `${order}: reload keeps all 20,001 characters`)
    assert.equal(current.drafts[other].text, 'Other device', `${order}: reload keeps the other device's draft`)
    assert.equal(shown[id].text === text, true, `${order}: B keeps showing the draft from A`)
    assert.equal(shown[other].text, 'Other device', `${order}: B shows the other device's draft`)
    assert.equal(posts.filter(keys => keys.includes('drafts')).length <= 1, true, 'B never retries rejected content')
    if (order === 'save') assert.equal(server.get().prefs.theme, 'dark')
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
  await idle()
  assert.equal(b.render()[0].theme, 'dark')
  server.post({ theme: 'light' })  // another device
  await b.pull()
  assert.equal(b.render()[0].theme, 'light')
})

test('a pull keeps a setting marker while another tab’s change to that setting waits', requiresIDB, async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ theme: 'light' })
  const b = prefsHarness(undefined, server.get, offline, tabs.tab())
  await b.pull()
  const c = prefsHarness(undefined, offline, offline, tabs.tab())
  const [, updateC] = await c.pull()
  updateC(() => ({ theme: 'dark' }))  // offline: it stays queued
  await idle()
  await writeIDB(c.localStorage, 'meta', { rejected: { keys: ['theme'] } })
  server.post({ seen: { '%9': 5 } })  // another device
  const [current] = await b.pull()
  assert.equal(current.theme, 'dark', 'the queued choice is not reverted')
  assert.deepEqual(((await meta(b.localStorage)).rejected ?? { keys: [] }), { keys: ['theme'] }, 'the marker waits for that save')
  assert.deepEqual(JSON.parse((await b.queued())), { theme: 'dark' }, 'the choice is still queued')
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

test('storage always queues or marks a pin note that the server has not taken', requiresIDB, async () => {
  const disk = storage()
  const sidePins = [{ pane: '%1', note: 'x'.repeat(61) }]
  const server = sharedPrefs({ sidePins: [] })
  const p = prefsHarness(undefined, server.get, () => {
    throw new api.ApiError(400, 'Invalid preference: sidePins.')
  }, disk)
  const [, edit] = await p.pull()
  edit(() => ({ sidePins }))
  await p.idle()
  assert.deepEqual((await stored(disk)).sidePins, sidePins)
  assert.equal((await pendingEntries(disk)).sidePins.state, 'queued')
  await p.flush()
  assert.deepEqual((await stored(disk)).sidePins, sidePins)
  assert.equal((await pendingEntries(disk)).sidePins.state, 'rejected')
  assert.deepEqual((await meta(disk)).rejected.keys, ['sidePins'])
})

test('tabs 4: another tab flushing a different key leaves the offline queue for reload', requiresIDB, async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({})
  const a = prefsHarness(undefined, server.get, offline, tabs.tab())
  const b = prefsHarness(undefined, server.get, offline, tabs.tab())
  const [, editA] = await a.pull()
  const [, editB] = await b.pull()
  editA(() => ({ showPaths: true }))
  editB(() => ({ theme: 'dark' }))
  await b.flush()
  assert.deepEqual(JSON.parse(await a.queued()), { showPaths: true, theme: 'dark' })
  a.close()
  b.close()
  const next = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [current] = await next.pull()
  assert.equal(current.showPaths, true)
  assert.equal(current.theme, 'dark')
  assert.deepEqual(server.get().prefs, { showPaths: true, theme: 'dark' })
  assert.equal(await next.queued(), null)
})

test('tabs 5: forgetting a theme rejection leaves another tab’s drafts marker', requiresIDB, async () => {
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
  const markersBefore = ((await meta(bStorage)).rejected ?? { keys: [] }).keys
  updateB(() => ({ theme: 'dark' }))
  await b.flush()
  assert.deepEqual(((await meta(bStorage)).rejected ?? { keys: [] })?.keys, ['drafts'])
  assert.deepEqual(new Set(markersBefore), new Set(['theme', 'drafts']))
})

test('tabs 6: theme follows another tab while the selected chat stays put', async () => {
  const tabs = storage({ tabs: true })
  const a = prefsHarness(undefined, offline, offline, tabs.tab())
  const b = prefsHarness({ selected: '%2' }, offline, offline, tabs.tab())
  const [, updateA] = await a.pull()
  await b.pull()
  updateA(() => ({ selected: '%1', theme: 'dark' }))
  await idle()
  const [current] = b.render()
  assert.equal(current.theme, 'dark')
  assert.equal(current.selected, '%2')
})

// One window's sessionStorage: it survives a reload and no other window sees it.
const windowStore = () => {
  const items = new Map()
  return { getItem: key => items.get(key) ?? null, setItem: (key, value) => { items.set(key, String(value)) } }
}

test('windows: each keeps its own layout and chat through sync and a reload; a new window starts from the last layout', async () => {
  const desk = (count, ...panes) => ({ active: '$1', desks: { $1: { count, panes } } })
  const tabs = storage({ tabs: true }), server = sharedPrefs({ layout: desk(1, '%1') })
  const session = windowStore()
  const a = prefsHarness({ selected: '%1' }, server.get, server.post, tabs.tab(), { session: windowStore() })
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab(), { session })
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateA(() => ({ layout: desk(2, '%1', '%2'), selected: '%2', panelsClosed: { grid: ['tools'] }, theme: 'dark' }))
  await a.flush()
  let [seen] = await b.pull()
  assert.equal(seen.theme, 'dark', 'settings still sync')
  assert.deepEqual(plain(seen.layout), desk(1, '%1'), 'B did not change its layout, and keeps it')
  assert.equal(seen.selected, '%1')
  assert.deepEqual(plain(seen.panelsClosed), {})
  updateB(() => ({ layout: desk(3, '%3', '%4', '%5'), selected: '%3' }))
  await b.flush()
  const [other] = await a.pull()
  assert.deepEqual(plain(other.layout), desk(2, '%1', '%2'))
  assert.equal(other.selected, '%2')

  updateA(() => ({ layout: desk(4, '%6', '%7', '%8', '%9'), selected: '%6' }))
  await a.flush()
  b.close()
  const reloaded = prefsHarness(undefined, server.get, server.post, tabs.tab(), { session })
  assert.equal(reloaded.render()[0].layout.desks.$1.count, 3, 'the first paint after a reload is already this window’s own')
  ;[seen] = await reloaded.pull()
  assert.deepEqual(plain(seen.layout), desk(3, '%3', '%4', '%5'))
  assert.equal(seen.selected, '%3')

  const fresh = prefsHarness(undefined, server.get, server.post, tabs.tab(), { session: windowStore() })
  ;[seen] = await fresh.pull()
  assert.deepEqual(plain(seen.layout), desk(4, '%6', '%7', '%8', '%9'), 'a new window starts from the last layout')
})

for (const first of ['fails', 'is outdated']) test(`windows: a new window keeps its layout when its first load ${first}`, requiresIDB, async () => {
  const desk = (count, ...panes) => ({ active: '$1', desks: { $1: { count, panes } } })
  const tabs = storage({ tabs: true }), server = sharedPrefs({ layout: desk(1, '%1') })
  const a = prefsHarness({ selected: '%1' }, server.get, server.post, tabs.tab(), { session: windowStore() })
  const [, updateA] = await a.pull()
  const get = async () => {
    if (first === 'fails') offline()
    const old = server.get()
    updateA(() => ({ layout: desk(2, '%1', '%2') }))
    await a.flush()
    return old
  }
  const b = prefsHarness(undefined, get, server.post, tabs.tab(), { session: windowStore() })
  const [opened] = await b.pull()
  assert.equal(opened.layout.desks.$1.count, first === 'fails' ? 1 : 2)
  updateA(() => ({ layout: desk(3, '%3', '%4', '%5'), panelsClosed: { grid: ['tools'] }, theme: 'dark' }))
  await a.flush()
  const [seen] = await b.pull()
  assert.equal(seen.theme, 'dark', 'the change reached this window')
  assert.deepEqual(plain(seen.layout), plain(opened.layout))
  assert.deepEqual(plain(seen.panelsClosed), {})
})

test('windows: a damaged window record is ignored', async () => {
  for (const text of ['{', 'null', '[]', '{"layout":[],"selected":4,"panelSizes":"x"}']) {
    const session = windowStore()
    session.setItem('tmux-chat.prefs.window', text)
    const [current] = await prefsHarness({ selected: '%1' }, offline, offline, storage(), { session }).pull()
    assert.equal(current.selected, '%1')
    assert.deepEqual(plain(current.layout), {})
  }
})

test('tabs 7: a newer theme cancels an unsent edit and lets an in-flight edit settle', requiresIDB, async () => {
  const tabs = storage({ tabs: true })
  const clock = round6Clock()
  const server = sharedPrefs({ theme: 'system' })
  const gate = Promise.withResolvers()
  const entered = Promise.withResolvers()
  const posts = []
  const a = prefsHarness(undefined, server.get, server.post, tabs.tab(), clock)
  const b = prefsHarness(undefined, server.get, (changes, context) => {
    posts.push(changes)
    if (posts.length === 2) {
      entered.resolve()
      return gate.promise.then(() => server.post(changes, context))
    }
    return server.post(changes, context)
  }, tabs.tab(), clock)
  const [, editA] = await a.pull()
  const [, editB] = await b.pull()
  editB(() => ({ theme: 'dark' }))
  clock.step()
  editA(() => ({ theme: 'light' }))
  await tabs.idle()
  await b.flush()
  assert.deepEqual(posts, [{ theme: 'light' }])
  editB(() => ({ theme: 'dark' }))
  const saving = b.flush()
  await entered.promise
  clock.step()
  editA(() => ({ theme: 'system' }))
  await a.flush()
  gate.resolve()
  await saving
  assert.equal(b.render()[0].theme, 'system')
  assert.equal(server.get().prefs.theme, 'system')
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

test('prefs merges drafts by conversation and timestamp even while drafts are pending', requiresIDB, async () => {
  const tabs = storage({ tabs: true })
  const a = prefsHarness(undefined, offline, offline, tabs.tab(), { now: () => 10 })
  const b = prefsHarness(undefined, offline, offline, tabs.tab(), { now: () => 20 })
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  const first = '%1:first-thread', second = '%1:second-thread', third = '%2:first-thread'
  const at = Date.now() / 1000
  const cleared = { text: '', at: at + 2 }
  const local = { text: 'Local conversation', at }
  const other = { text: 'Other conversation', at }
  const releaseDelivery = a.localStorage.holdDelivery()
  const releaseBroadcast = a.localStorage.holdBroadcast()
  updateB(() => ({ drafts: { [first]: cleared, [second]: local } }))
  updateA(() => ({ drafts: {
    [first]: { text: 'Older draft', at },
    [second]: { text: 'Same time', at },
    [third]: other,
  } }))
  releaseDelivery()
  releaseBroadcast()
  await idle()
  const expected = { [first]: cleared, [second]: local, [third]: other }
  assert.deepEqual(draftContents(a.saved().drafts), expected)
  assert.deepEqual(draftContents(b.render()[0].drafts), expected)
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
  await idle()
  updateA(draft(fromA, 'A draft', at + 1))  // its event carries B's older draft
  updateB(draft(fromB, 'Newer B draft', at + 2))  // before that event arrives
  await idle()
  const drafts = plain(b.render()[0].drafts)
  assert.equal(drafts[fromB].text, 'Newer B draft')
  assert.equal(drafts[fromA].text, 'A draft')
})

test('a draft write drops old cleared drafts from storage and keeps a recent one', async () => {
  const localStorage = storage()
  const at = Date.now() / 1000
  const drafts = { '%1:old': { text: '', at: at - 3 * 24 * 3600 }, '%1:recent': { text: '', at: at - 60 }, '%1:kept': { text: 'Old text', at: 1 } }
  const tab = prefsHarness({ drafts }, offline, offline, localStorage)
  const [, update] = await tab.pull()
  update(() => ({ drafts: { '%2:new': { text: 'New', at } } }))
  await idle()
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
  await idle()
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
  await idle()
  assert.equal(b.render()[0].theme, 'system')
  assert.deepEqual(plain(b.render()[0].recentTabs), ['%1'])
  assert.equal(b.saved(), null, 'adopting prefs does not write storage')
})

test('stored prefs reader follows same-window and cross-tab events without writing or pulling', requiresIDB, async () => {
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
  const [, update] = await writer.pull()
  assert.equal(writer.saved().drafts['%1'].text, 'Legacy draft')
  assert.deepEqual(Object.keys(writer.saved()).filter(key => key !== '_at'), ['drafts'])
  update(() => ({ voiceSound: false }))
  await idle()
  assert.equal(reader.render().voiceSound, false)
  const before = writes
  const peer = prefsHarness(undefined, offline, offline, tabs.tab())
  const [, edit] = await peer.pull()
  edit(() => ({ voiceOff: true }))
  await idle()
  assert.equal(reader.render().voiceOff, true)
  assert.equal(writes, before, 'the reader never writes in response to events')
  assert.equal(requests, 0)
  reader.close()
  update(() => ({ voiceSound: true }))
  await idle()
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

test('prefs flush keeps the sent batch on disk and preserves newer changes when the save settles', async () => {
  await testFlush(null, {}, {}, 0, 0)
  await testFlush(new api.ApiError(400, 'Invalid preference: waitingOrder.'), {}, { theme: 'dark' }, 1, 1)
  await testFlush(new api.ApiError(400, 'Invalid preference: waitingOrder.'),
    { waitingOrder: 'oldest', theme: 'light' }, { waitingOrder: 'oldest', theme: 'light' }, 1, 1)
  await testFlush(new api.ApiError(400, 'Rejected body'), {}, {}, 0, 1)
  await testFlush(new Error('Offline'), { theme: 'light' }, { waitingOrder: 'newest', theme: 'light' }, 1, 0)
})

for (const [key, initial, accepted, rejected] of [
  ['sidePins', [{ pane: '%1', note: 'Initial' }], [{ pane: '%1', note: 'Accepted' }], [{ pane: '%1', note: 'x'.repeat(61) }]],
  ['hosts', [], [{ name: 'Accepted', url: 'https://example.test' }], [{ name: 'x'.repeat(41), url: 'https://example.test' }]],
]) {
  test(`B517 review: an older successful ${key} POST leaves a newer rejection protected`, requiresIDB, async () => {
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
    await idle()
    updateA(() => ({ [key]: rejected }))
    await a.flush()
    await idle()
    assert.deepEqual(a.saved()[key], rejected, 'the rejected value is still on disk')
    assert.deepEqual(((await meta(a.localStorage)).rejected ?? { keys: [] }).keys, [key], 'A wrote a rejection marker')
    assert.equal((await a.queued()), null, 'A already removed its rejected entry from the queue')
    reply.resolve()
    await savingB
    await idle()
    const reload = prefsHarness(undefined, server.get, server.post, tabs.tab())
    const [current] = await reload.pull()
    assert.deepEqual(plain(current[key]), rejected, 'reload preserves the newer local-only value after B gets its older success')
  })
}

test('B517 review: an older rejected setting cannot replace a newer queued setting', requiresIDB, async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ timeZone: 'America/New_York' })
  const reply = Promise.withResolvers()
  const b = prefsHarness(undefined, server.get, () => reply.promise, tabs.tab())
  const a = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateB] = await b.pull()
  const [, updateA] = await a.pull()
  updateB(() => ({ timeZone: 'Invalid/Zone' }))
  const savingB = b.flush()
  await idle()
  updateA(() => ({ timeZone: 'Pacific/Auckland' }))
  await idle()
  reply.reject(new api.ApiError(400, 'Invalid preference: timeZone.'))
  await savingB
  await idle()
  const queuedZone = JSON.parse((await a.queued())).timeZone
  const zoneBeforeSave = a.saved().timeZone
  await a.flush()
  const zoneAfterSave = a.saved().timeZone
  assert.deepEqual({ queuedZone, zoneBeforeSave, zoneAfterSave }, {
    queuedZone: 'Pacific/Auckland', zoneBeforeSave: 'Pacific/Auckland', zoneAfterSave: 'Pacific/Auckland',
  })
})

test('B517 review: a late unrelated POST snapshot cannot roll back a newer synced pin note', requiresIDB, async () => {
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
  await idle()
  updateB(() => ({ sidePins: edited }))
  await b.flush()
  await idle()
  assert.deepEqual(plain(a.render()[0].sidePins), edited, 'A has adopted B’s edit before it receives its old response')
  assert.equal(await b.queued(), null, 'B settled both shared pending entries')
  reply.resolve()
  await savingA
  await idle()
  await b.pull()
  assert.deepEqual({
    server: server.get().prefs.sidePins, disk: b.saved().sidePins, current: plain(b.render()[0].sidePins),
  }, { server: edited, disk: edited, current: edited })
})

for (const [key, initial, accepted, rejected] of [
  ['sidePins', [{ pane: '%1', note: 'Initial' }], [{ pane: '%1', note: 'Accepted' }], [{ pane: '%1', note: 'x'.repeat(61) }]],
  ['hosts', [], [{ name: 'Accepted', url: 'https://example.test' }], [{ name: 'x'.repeat(41), url: 'https://example.test' }]],
]) {
  test(`a debounced ${key} save keeps the newer rejected edit`, requiresIDB, async () => {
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
    await idle()
    updateA(() => ({ [key]: rejected }))
    await idle()
    const savingB = b.flush()
    await idle()
    await a.flush()
    await idle()
    assert.deepEqual(((await meta(a.localStorage)).rejected ?? { keys: [] }).keys, [key], 'A marks its rejected edit before B hears back')
    reply.resolve()
    await savingB
    await idle()

    const [current] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
    assert.deepEqual(plain(current[key]), rejected, 'reload keeps the newer rejected edit')
  })
}

test('a late theme save keeps pins edited before the theme was sent', requiresIDB, async () => {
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
  await idle()
  const savingA = a.flush()
  await idle()
  await b.flush()
  await idle()
  reply.resolve()
  await savingA
  await idle()

  assert.deepEqual(server.get().prefs.sidePins, edited, 'the server keeps the newer pins')
  assert.deepEqual(b.saved().sidePins, edited, 'disk keeps the newer pins after the late POST reply')
  assert.deepEqual(plain(b.render()[0].sidePins), edited, 'B keeps showing the newer pins')
  const [currentA] = await a.pull()
  assert.deepEqual(plain(currentA.sidePins), edited, 'A shows the newer pins after a fresh pull')
})

test('a late pull keeps pins saved by another tab', requiresIDB, async () => {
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
  await idle()
  reply.resolve()
  await idle()

  assert.deepEqual(b.saved().sidePins, edited, 'disk keeps the newer pins after the late GET reply')
  assert.deepEqual(plain(b.render()[0].sidePins), edited, 'B keeps showing the newer pins')
  const [currentA] = await a.pull()
  assert.deepEqual(plain(currentA.sidePins), edited, 'A shows the newer pins after a fresh pull')
})

test('a tab takes the rejected pin note before adding another pin', requiresIDB, async () => {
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
  await idle()
  updateA(() => ({ sidePins: rejected }))
  await a.flush()
  await idle()
  reply.resolve()
  await savingB
  await idle()

  assert.deepEqual(plain(b.render()[0].sidePins), rejected, 'B takes the newer rejected note after its older save settles')
  updateB(current => ({ sidePins: [...current.sidePins, { pane: '%2' }] }))
  await b.flush()
  await idle()
  assert.deepEqual(server.get().prefs.sidePins, expected, 'B saves the long note and the added pin')
  const [current] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
  assert.deepEqual(plain(current.sidePins), expected, 'reload keeps the long note and the added pin')
})

test('tabs settle competing edits to the same preference', requiresIDB, async t => {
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
          await t.test(cell, requiresIDB, async () => {
            const tabs = storage({ tabs: true })
            const server = sharedPrefs({ [key]: initial })
            const reply = Promise.withResolvers()
            const clock = round6Clock()
            const postsA = []
            const a = prefsHarness(undefined, server.get, changes => {
              postsA.push(changes)
              if (timing === 'before-send') {
                if (outcomeB === 'rejected') throw new api.ApiError(400, `Invalid preference: ${key}.`)
                return server.post(changes)
              }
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
            await idle()
            clock.step()
            if (timing === 'before-send') {
              updateB(() => ({ [key]: editB }))
              await idle()
            }
            const savingA = a.flush()
            await idle()
            if (timing === 'in-flight') {
              updateB(() => ({ [key]: editB }))
              await idle()
            }
            if (outcomeB !== 'queued') {
              await b.flush()
              await idle()
            }
            if (outcomeA === 'success') reply.resolve()
            if (outcomeA === 'rejected') reply.reject(new api.ApiError(400, `Invalid preference: ${key}.`))
            await savingA
            await idle()
            if (outcomeB === 'queued') {
              await b.flush()
              await idle()
            }
            const [currentA] = await a.pull()
            const [currentB] = await b.pull()
            const [currentC] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()

            const content = key === 'sidePins'
            const acceptedB = outcomeB !== 'rejected'
            const expected = acceptedB || content ? editB : outcomeA === 'success' ? editA : initial
            const onServer = server.get().prefs[key]
            const markers = ((await meta(a.localStorage)).rejected ?? { keys: [] }).keys ?? []
            assert.deepEqual(postsA, timing === 'in-flight' ? [{ [key]: editA }] : [{ [key]: editB }], `${cell}: A's requests`)
            assert.deepEqual(a.saved()[key], expected, `${cell}: disk value`)
            assert.deepEqual(plain(currentA[key]), expected, `${cell}: A's value`)
            assert.deepEqual(plain(currentB[key]), expected, `${cell}: B's value`)
            assert.deepEqual(plain(currentC[key]), expected, `${cell}: C's value after reload`)
            assert.deepEqual(onServer, acceptedB ? editB : outcomeA === 'success' ? editA : initial, `${cell}: server value`)
            assert.deepEqual(markers, content && JSON.stringify(expected) !== JSON.stringify(onServer) ? [key] : [],
              `${cell}: shared markers`)
            assert.equal((await a.queued()), null, `${cell}: shared queue is empty`)
          })
        }
      }
    }
  }
})

test('tabs accept a server version reset', requiresIDB, async () => {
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
  assert.equal(String((await meta(a.localStorage)).version), '5')

  server = sharedPrefs({ theme: 'system' })
  await a.pull()
  await idle()
  assert.equal(a.saved().theme, 'system', 'disk applies the reset')
  assert.equal(a.render()[0].theme, 'system', 'A applies the reset')
  assert.equal(b.render()[0].theme, 'system', 'B sees the reset')
  assert.equal(String((await meta(a.localStorage)).version), '1')

  updateB(() => ({ theme: 'light' }))
  await b.flush()
  await idle()
  assert.equal(server.get().version, 2)
  assert.equal(a.saved().theme, 'light', 'disk takes the new edit')
  assert.equal(a.render()[0].theme, 'light', 'A shows the new edit')
  assert.equal(b.render()[0].theme, 'light', 'B shows the new edit')
})

test('a late restore keeps pins saved by another tab', requiresIDB, async () => {
  const tabs = storage({ tabs: true })
  const versionKey = 'tmux-chat.prefs.version'
  const initial = [{ pane: '%1', note: 'Initial' }]
  const edited = [{ pane: '%1', note: 'B note' }]
  const server = sharedPrefs({ sidePins: initial, theme: 'light' })
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateB] = await b.pull()
  assert.equal(String((await meta(b.localStorage)).version), '1')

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
  await idle()
  assert.equal(gets, 2, 'A starts the held restore GET before B saves')

  updateB(() => ({ sidePins: edited }))
  await b.flush()
  await idle()
  assert.equal(String((await meta(b.localStorage)).version), '2')
  reply.resolve()
  await savingA
  await idle()
  assert.deepEqual(b.saved().sidePins, edited, 'disk keeps the newer pins')
  assert.deepEqual(plain(b.render()[0].sidePins), edited, 'B keeps the newer pins')
  assert.equal(String((await meta(b.localStorage)).version), '2', 'the restore GET leaves the newer version')

  const [currentA] = await a.pull()
  await idle()
  assert.equal(currentA.theme, 'light', 'the fresh GET restores the theme')
  assert.deepEqual(plain(currentA.sidePins), edited, 'the fresh GET keeps the newer pins')
  assert.ok(!((await meta(a.localStorage)).rejected ?? { keys: [] }).keys?.includes('theme'), 'the fresh GET clears the theme marker')
})

test('an older rejected zone shows no notice after another tab edits it', requiresIDB, async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ timeZone: 'America/New_York' })
  const reply = Promise.withResolvers()
  const b = prefsHarness(undefined, server.get, () => reply.promise, tabs.tab())
  const a = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, updateB] = await b.pull()
  const [, updateA] = await a.pull()
  updateB(() => ({ timeZone: 'Invalid/Zone' }))
  const savingB = b.flush()
  await idle()
  updateA(() => ({ timeZone: 'Pacific/Auckland' }))
  await idle()
  reply.reject(new api.ApiError(400, 'Invalid preference: timeZone.'))
  await savingB
  await idle()
  assert.equal(b.render()[2], undefined, 'B shows no zone notice')
  assert.equal(b.render()[0].timeZone, 'Pacific/Auckland', 'B takes the newer queued zone')
  assert.ok(!((await meta(b.localStorage)).rejected ?? { keys: [] }).keys?.includes('timeZone'), 'the newer zone has no rejection marker')
  const queuedZone = JSON.parse((await a.queued())).timeZone
  const zoneBeforeSave = a.saved().timeZone
  await a.flush()
  const zoneAfterSave = a.saved().timeZone
  assert.deepEqual({ queuedZone, zoneBeforeSave, zoneAfterSave }, {
    queuedZone: 'Pacific/Auckland', zoneBeforeSave: 'Pacific/Auckland', zoneAfterSave: 'Pacific/Auckland',
  })
})


const mergingServer = sharedPrefs
// Append to ui/test_prefs_flush.cjs in a separate clone, then run from ui/:
// node --test --test-isolation=none --test-name-pattern="review round 3" test_prefs_flush.cjs
for (const [key, earlier, accepted, replacement] of [
  ['sidePins', [{ pane: '%1', note: 'x'.repeat(61) }], [{ pane: '%1', note: 'Accepted' }], [{ pane: '%2', note: 'y'.repeat(61) }]],
  ['hosts', [{ name: 'x'.repeat(41), url: 'https://a.example.test' }], [{ name: 'Accepted', url: 'https://b.example.test' }],
    [{ name: 'y'.repeat(41), url: 'https://c.example.test' }]],
]) {
  test(`review round 3: a failed marker removal cannot clear a later ${key} rejection`, requiresIDB, async () => {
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
    await idle()
    blocked = true
    reply.resolve()
    await savingB
    blocked = false
    assert.deepEqual(JSON.parse(getItem(rejectedKey)).keys, [key], 'B could not remove the old marker')
    assert.deepEqual(server.get().prefs[key], accepted, 'B really did save its edit')

    updateA(() => ({ [key]: replacement }))
    await a.flush()
    await idle()
    assert.deepEqual(JSON.parse(getItem(rejectedKey)).keys, [key], 'A’s new edit is rejected and marked')
    assert.deepEqual(a.saved()[key], replacement)
    assert.equal((await a.queued()), null)

    await b.pull()
    await idle()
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
  await idle()
  assert.equal(a.render()[0].timeZone, 'Pacific/Auckland', 'A already shows the newer setting')
  updateA(() => ({ timeZone: 'Invalid/Zone' }))
  await a.flush()
  await idle()
  await b.pull()
  assert.deepEqual({
    server: server.get().prefs.timeZone, disk: b.saved().timeZone, current: b.render()[0].timeZone,
  }, { server: 'Pacific/Auckland', disk: 'Pacific/Auckland', current: 'Pacific/Auckland' })
})

test('review round 3: a successful edit supersedes its old rejection after a prefs write fails', requiresIDB, async () => {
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
  await idle()
  assert.deepEqual(a.saved().sidePins, initial, 'the prefs write failed')
  assert.deepEqual(JSON.parse((await a.queued())).sidePins, replacement, 'the queue write succeeded')
  prefsAtQuota = false
  await a.flush()
  await idle()
  assert.deepEqual(server.get().prefs.sidePins, replacement, 'the replacement saved successfully')
  assert.equal((await a.queued()), null)
  const [current] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
  assert.deepEqual({
    marked: ((await meta(aStorage)).rejected ?? { keys: [] }).keys?.includes('sidePins') ?? false,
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
  await idle()
  assert.deepEqual(a.saved()[key], earlier, 'the prefs write failed')
  assert.deepEqual(JSON.parse((await a.queued()))[key], fixed, 'the queue write succeeded')
  return { tabs, server, disk, a, b, updateA, updateB, clearQuota: () => { prefsAtQuota = false } }
}

for (const [key, earlier, accepted, replacement, fixed] of round4Values) {
  const reject = round4Reject(key)
  const values = { key, earlier, fixed }

  test(`round 4: a successful ${key} edit supersedes its old rejection after a prefs write fails`, requiresIDB, async () => {
    const { tabs, server, disk, a, clearQuota } = await editAtQuota(values, round4Post)
    clearQuota()
    await a.flush()
    await idle()
    assert.deepEqual(server.get().prefs[key], fixed, 'the replacement saved successfully')
    assert.equal((await a.queued()), null)
    const [current] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
    assert.equal(((await meta(disk)).rejected ?? { keys: [] }).keys?.includes(key) ?? false, false, 'disk has no marker')
    assert.deepEqual(plain(current[key]), fixed, 'reload shows the replacement')
  })

  test(`round 4: a rejected ${key} edit reaches disk after a prefs write fails`, requiresIDB, async () => {
    const { tabs, server, disk, a, clearQuota } = await editAtQuota(values, reject)
    clearQuota()
    await a.flush()
    await idle()
    assert.equal((await a.queued()), null)
    assert.deepEqual(((await meta(disk)).rejected ?? { keys: [] }).keys, [key], 'disk has the marker')
    assert.deepEqual(JSON.parse(disk.getItem(prefsKey))[key], fixed, 'disk shows the replacement')
    const [current] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
    assert.deepEqual(plain(current[key]), fixed, 'reload shows the replacement')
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
  await idle()
  assert.equal(a.render()[0].scheme, 'ocean', 'A already shows the newer setting')
  updateA(() => ({ scheme: 'x'.repeat(61) }))
  await a.flush()
  await idle()
  await b.pull()
  assert.deepEqual({
    server: server.get().prefs.scheme, disk: b.saved().scheme, current: b.render()[0].scheme,
  }, { server: 'ocean', disk: 'ocean', current: 'ocean' })
  assert.equal(a.render()[0].scheme, 'ocean', 'A restored the newer setting')
})

test('round 4: a rejected time zone restores a copy that another tab pulled', requiresIDB, async () => {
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
  await idle()
  assert.equal(a.render()[0].timeZone, 'Pacific/Auckland', 'A took the newer setting from disk')
  updateA(() => ({ timeZone: 'Invalid/Zone' }))
  await a.flush()
  await idle()
  assert.deepEqual({
    a: a.render()[0].timeZone, b: b.render()[0].timeZone, disk: b.saved().timeZone,
  }, { a: 'Pacific/Auckland', b: 'Pacific/Auckland', disk: 'Pacific/Auckland' })
})

test('round 4: a failed restore GET leaves the time zone marker for the next pull', requiresIDB, async () => {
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
  await idle()
  assert.equal(a.render()[0].timeZone, 'Pacific/Auckland', 'A already shows the newer setting')
  updateA(() => ({ timeZone: 'Invalid/Zone' }))
  await a.flush()
  assert.deepEqual(((await meta(disk)).rejected ?? { keys: [] }).keys, ['timeZone'], 'disk keeps the marker after the failed GET')
  assert.equal(failRestore, false, 'the restore GET used the one-shot failure')

  await a.pull()
  assert.equal(((await meta(disk)).rejected ?? { keys: [] }).keys?.includes('timeZone') ?? false, false, 'disk has no marker')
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

const round4bHasMarker = async (disk, key) => (await meta(disk)).rejected?.keys.includes(key) ?? false

async function round4bReload(tabs, server, key) {
  const [current] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
  return plain(current[key])
}

for (const [key, earlier, accepted, replacement, fixed, fixed2] of round4Values) {
  const reject = round4Reject(key)
  const values = { key, earlier, fixed }

  test(`round 4b: a theme edit after the quota clears lets the ${key} edit supersede its rejection`, requiresIDB, async () => {
    const { tabs, server, disk, a, updateA, clearQuota } = await editAtQuota(values, round4Post)
    clearQuota()
    updateA(() => ({ theme: 'dark' }))
    await a.flush()
    await idle()

    assert.deepEqual(server.get().prefs[key], fixed)
    assert.equal(server.get().prefs.theme, 'dark')
    assert.deepEqual(a.saved()[key], fixed)
    assert.equal((await round4bHasMarker(disk, key)), false, 'disk has no marker')
    assert.equal((await a.queued()), null)
    assert.deepEqual(await round4bReload(tabs, server, key), fixed)
  })

  test(`round 4b: two refused ${key} edits still supersede the old rejection`, requiresIDB, async () => {
    const { tabs, server, disk, a, updateA, clearQuota } = await editAtQuota(values, round4Post)
    updateA(() => ({ [key]: structuredClone(fixed2) }))
    await idle()
    assert.deepEqual(a.saved()[key], earlier, 'the second prefs write also failed')

    clearQuota()
    await a.flush()
    await idle()
    assert.deepEqual(server.get().prefs[key], fixed2)
    assert.equal((await round4bHasMarker(disk, key)), false, 'disk has no marker')
    assert.equal((await a.queued()), null)
    assert.deepEqual(await round4bReload(tabs, server, key), fixed2)
  })

  test(`round 4b: a rejected ${key} edit reaches disk on the next pull`, requiresIDB, async () => {
    const { tabs, server, disk, a, clearQuota } = await editAtQuota(values, reject)
    await a.flush()
    assert.equal((await a.queued()), null)
    assert.equal((await round4bHasMarker(disk, key)), true, 'disk has the marker')
    assert.deepEqual(a.saved()[key], earlier, 'the prefs write is still blocked')

    clearQuota()
    await a.pull()
    assert.deepEqual(a.saved()[key], fixed, 'the pull wrote the rejected edit to disk')
    assert.equal((await round4bHasMarker(disk, key)), true, 'disk keeps the marker')
    assert.deepEqual(await round4bReload(tabs, server, key), fixed)
  })

  test(`round 4b: a refused ${key} write does not overwrite another tab's newer value after a rejection`, requiresIDB, async () => {
    const { tabs, server, disk, a, b, updateB, clearQuota } = await editAtQuota(values, reject, round4Post)
    clearQuota()
    updateB(() => ({ [key]: structuredClone(accepted) }))
    await b.flush()
    await idle()
    await a.flush()
    await idle()

    assert.deepEqual(a.saved()[key], accepted)
    assert.equal((await round4bHasMarker(disk, key)), false, 'disk has no marker')
    assert.equal((await a.queued()), null)
    assert.deepEqual(plain(b.render()[0][key]), accepted)
    assert.deepEqual(plain(a.render()[0][key]), accepted)
    assert.deepEqual(await round4bReload(tabs, server, key), accepted)
  })
}

test('round 4c: a stale event from another tab does not undo this tab\'s newer local-only choice', requiresIDB, async () => {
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
  await idle()
  updateB(() => ({ textSize: 'small' }))
  await idle()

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
  await idle()

  // C's pull queues its settle callback before its GET response queues the storage event.
  const deliver = b.localStorage.holdDelivery()
  await c.pull()
  assert.equal(c.saved().theme, 'light')
  server.post({ theme: 'dark' })
  hold.resolve()
  await pullingB
  await idle()
  deliver()
  await idle()

  assert.deepEqual(beforeLightEvent, { shown: 'dark', saved: 'dark' }, 'B stored and showed dark before handling the light event')
  // B's write queues its event to C after the first settle was queued.
  await idle()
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

async function round5UnseenServerWrite(key, original, competing) {
  const tabs = storage({ tabs: true })
  const disk = tabs.tab()
  const server = sharedPrefs({ [key]: original })
  const countPrefsEvents = round5CountPrefsEvents(disk)
  const a = prefsHarness(undefined, server.get, server.post, disk)
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  await a.pull()
  const [, updateB] = await b.pull()

  const deliver = disk.holdDelivery()
  updateB(() => ({ [key]: competing }))
  await b.flush()
  assert.equal(a.saved()[key], competing, 'B already stored and synced the other setting')
  assert.equal(a.render()[0][key], original, 'A has not received the storage event')
  deliver()
  return { disk, server, a, b, countPrefsEvents }
}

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

  test(`merge: another tab's ${name} reaches this tab normalized`, requiresIDB, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({})
    const a = prefsHarness(initial, server.get, server.post, tabs.tab())
    const [prefs] = await a.pull()
    assert.equal(prefs[key], initial[key])

    const peer = tabs.tab()
    const values = { ...stored }
    if (name === 'legacy recentStrip') values.recentMode = undefined
    await writeIDB(peer, 'prefs', Object.fromEntries(Object.entries(values).map(([name, value]) =>
      [name, { at: 20, tab: 'peer', value }])))
    peer.setItem(prefsKey, '{}') // signal a refresh; the event does not carry the values
    await idle()
    assert.equal(a.render()[0][key], expected)
  })
}

function round6Clock(start = 1_800_000_000_000) {
  let time = start
  return { now: () => time, step: () => { time += 1000 } }
}

const cacheStamps = disk => Object.fromEntries(Object.entries(JSON.parse(disk.getItem(prefsKey))?._at ?? {})
  .map(([key, stamp]) => [key, Array.isArray(stamp) ? stamp[0] : stamp]))

for (const [key, rejected] of round4Values) {
  test(`round 6: a refused queue write cannot lose a newer ${key} edit`, requiresIDB, async () => {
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
      if ((name === pendingKey || name.startsWith(queuePrefix))) throw new DOMException('Quota reached', 'QuotaExceededError')
      setItem(name, value)
    }

    updateA(() => ({ [key]: structuredClone(rejected) }))
    await idle()
    assert.equal((await a.queued()), null, 'quota refused the pending key')
    assert.deepEqual(a.saved()[key], [], 'a refused queue write leaves prefs alone')
    await a.flush()
    assert.equal(posts, 0, 'a refused queue write sends no POST')
    await idle()
    clock.step()
    updateB(() => ({ theme: 'dark' }))
    await b.flush()
    await idle()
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
    if ((key === pendingKey || key.startsWith(queuePrefix)) && full) throw new DOMException('Quota reached', 'QuotaExceededError')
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
    await idle()
    assert.equal(a.render()[0].voiceOff, true)
    setQuota(false)
    await a.flush()
    assert.deepEqual(key === 'drafts' ? draftContents(a.saved().drafts) : a.saved()[key], value)
    assert.equal(a.saved().voiceOff, true)
  })
}

test('round 6: edits and a clear merge into a refused draft through events and a pull', requiresIDB, async () => {
  const first = '%6:a'
  const second = '%7:b'
  const original = { [second]: { text: 'Before clear', at: 1 } }
  const clock = round6Clock()
  const at = clock.now() / 1000
  const { a, b, tabs, server, disk, updateA, updateB } =
    await round6Tabs({ drafts: original }, { clock, synced: { drafts: original } })
  const own = { text: 'A’s draft', at }
  const clear = { text: '', at: at + 1 }
  const edit = { text: 'After clear', at: at + 2 }
  const newerOwn = { text: 'B edited A’s entry', at: at + 3 }
  const allow = round6QueueQuota(disk)
  updateA(() => ({ drafts: { ...original, [first]: own } }))
  clock.step()
  updateB(prefs => ({ drafts: { ...prefs.drafts, [second]: clear } }))
  await b.flush()
  await idle()
  assert.deepEqual(draftContents(a.render()[0].drafts), { [first]: own, [second]: clear }, 'A sees the clear tombstone at once')
  await a.pull()
  assert.deepEqual(draftContents(a.render()[0].drafts), { [first]: own, [second]: clear }, 'the pull keeps the clear')
  clock.step()
  updateB(prefs => ({ drafts: { ...prefs.drafts, [second]: edit } }))
  await b.flush()
  await idle()
  assert.deepEqual(draftContents(a.render()[0].drafts), { [first]: own, [second]: edit }, 'A sees the edit at once')
  clock.step()
  updateB(prefs => ({ drafts: { ...prefs.drafts, [first]: newerOwn } }))
  await b.flush()
  await idle()
  assert.deepEqual(draftContents(a.render()[0].drafts), { [first]: newerOwn, [second]: edit }, 'A also merges an edit to its own entry')
  allow()
  await a.pull()
  const [reload] = await prefsHarness(undefined, server.get, server.post, tabs.tab(), clock).pull()
  assert.deepEqual(draftContents(reload.drafts), { [first]: newerOwn, [second]: edit })
})

for (const [key, initial, own, other] of [
  ['textSize', 'default', 'large', 'small'],
  ['sidePins', [], round6Pin, round6OtherPin],
]) {
  test(`round 6: two ${key} writes back to the baseline arrive in one event`, requiresIDB, async () => {
    const synced = key === 'sidePins' ? { [key]: initial } : {}
    const { a, b, clock, posts, server, setQuota, updateA, updateB } = await round6Tabs({ [key]: initial }, { synced })
    setQuota(true)
    updateA(() => ({ [key]: own }))
    clock.step()
    updateB(() => ({ [key]: other }))
    clock.step()
    updateB(() => ({ [key]: initial }))
    if (key === 'sidePins') await b.flush()
    await idle()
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
  await idle()
  assert.deepEqual(draftContents(a.render()[0].drafts), { '%6:a': own, '%7:b': other }, 'A sees B’s draft immediately')
  setMarksFull(false)
  await a.pull()
  assert.equal(round4bHasMarker(disk, 'drafts'), true, 'A stores its marker')
  assert.deepEqual(draftContents(await round4bReload(tabs, server, 'drafts')), { '%6:a': own, '%7:b': other })
}

test('round 6: mixed edit retries the owner record before prefs and POST', async () => {
  const { a, disk, posts, updateA } = await round6Tabs()
  const writes = []
  const { setItem } = disk
  disk.setItem = (key, value) => {
    setItem(key, value)
    writes.push(key)
  }
  const allowQueue = round6QueueQuota(disk)
  updateA(() => ({ sidePins: round6Pin, textSize: 'large' }))
  await idle()
  assert.equal(a.saved().textSize, 'default')
  assert.equal(a.saved().sidePins, undefined, 'the synced key stays off disk')
  assert.deepEqual(plain(a.render()[0].sidePins), round6Pin)
  assert.equal(a.render()[0].textSize, 'large')
  await a.flush()
  assert.deepEqual(posts, [])
  allowQueue()
  writes.length = 0
  await a.flush()
  assert.ok(writes[0].startsWith(queuePrefix) && writes.includes(prefsKey))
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
  assert.equal(a.saved().textSize, 'default', 'the newer owner record also displaces an older retry')
  await idle()
  assert.equal(a.render()[0].textSize, 'large', 'A’s newer claim wins over C’s older retry')
  setQuota(false)
  await a.flush()
  assert.equal(a.saved().textSize, 'large')
  assert.equal(cacheStamps(disk).textSize, stamp)
  await idle()
  assert.equal(c.render()[0].textSize, 'large')
}

test('round 6: stamps increase above a future stamp after the clock steps back', requiresIDB, async () => {
  const clock = round6Clock()
  const future = clock.now() + 10_000
  const { a, disk, updateA, updateB } = await round6Tabs({ textSize: 'default', _at: { textSize: future } }, { clock })
  updateA(() => ({ textSize: 'large' }))
  await idle()
  assert.equal(cacheStamps(disk).textSize, future + 1)
  updateB(() => ({ textSize: 'small' }))
  await idle()
  assert.equal(cacheStamps(disk).textSize, future + 2)
  await idle()
  assert.equal(a.render()[0].textSize, 'small')
})

for (const serverValue of ['equal', 'different']) {
  test(`round 6: a ${serverValue} server copy preserves a refused queue edit`, requiresIDB, async () => {
    const clock = round6Clock()
    const { a, b, disk, server, posts, updateA } = await round6Tabs(
      { sidePins: [], _at: { sidePins: clock.now() } }, { clock, synced: { sidePins: [] } })
    const original = (await stamps(disk)).sidePins
    const incoming = serverValue === 'equal' ? [] : round6OtherPin
    server.post({ sidePins: incoming })
    clock.step()
    const allow = round6QueueQuota(disk)
    updateA(() => ({ sidePins: round6Pin }))
    await b.pull()
    assert.deepEqual((await stored(disk)).sidePins, incoming)
    assert.deepEqual((await stamps(disk)).sidePins, original, 'server copy keeps the stamp')
    assert.deepEqual(plain(a.render()[0].sidePins), round6Pin, 'the unqueued edit stays on A')
    assert.deepEqual(posts, [])
    allow()
    await a.flush()
    assert.deepEqual((await stored(disk)).sidePins, round6Pin)
    assert.equal((await stamps(disk)).sidePins[0], clock.now())
  })
}

test('round 6 table 1: successful write stores the change time', async () => {
  const { a, disk, clock, updateA } = await round6Tabs()
  updateA(() => ({ textSize: 'large' }))
  await idle()
  assert.equal(a.saved().textSize, 'large')
  assert.equal(cacheStamps(disk).textSize, clock.now())
  assert.equal(Object.hasOwn(a.render()[0], '_at'), false, 'prefs state has no stamp field')
})

test('round 6 table 3: a refused queue write stays in memory and sends nothing', async () => {
  const { a, disk, posts, updateA } = await round6Tabs()
  round6QueueQuota(disk)
  updateA(() => ({ sidePins: round6Pin }))
  await idle()
  assert.equal(a.saved().sidePins, undefined)
  assert.deepEqual(plain(a.render()[0].sidePins), round6Pin)
  await a.flush()
  assert.deepEqual(posts, [])
})

test('round 6 table 4: mixed edit keeps both keys in memory during owner-record refusal', async () => {
  const { a, disk, posts, updateA } = await round6Tabs()
  round6QueueQuota(disk)
  updateA(() => ({ sidePins: round6Pin, textSize: 'large' }))
  await idle()
  assert.equal(a.saved().textSize, 'default')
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
  assert.equal(cacheStamps(disk).textSize, clock.now())
})

test('round 6 table 6: another key can land while a refused edit waits', async () => {
  const { a, disk, clock, setQuota, updateA, updateB } = await round6Tabs()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  clock.step()
  updateA(() => ({ recentMode: 'strip' }))
  updateB(() => ({ voiceOff: true }))
  await idle()
  assert.equal(a.render()[0].voiceOff, true)
  setQuota(false)
  await a.flush()
  assert.equal(a.saved().textSize, 'large')
  assert.equal(a.saved().recentMode, 'strip')
  assert.ok(cacheStamps(disk).textSize < cacheStamps(disk).recentMode)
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
  await idle()
  assert.deepEqual(draftContents(a.render()[0].drafts), { '%6:a': own, '%7:b': clear })
  setQuota(false)
  await a.flush()
  assert.deepEqual(draftContents(a.saved().drafts), { '%6:a': own, '%7:b': clear })
})

test('round 6 table 8: a newer stamp replaces an equal-valued disk baseline', requiresIDB, async () => {
  const { a, clock, setQuota, updateA, updateB } = await round6Tabs()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  clock.step()
  updateB(() => ({ textSize: 'small' }))
  clock.step()
  updateB(() => ({ textSize: 'default' }))
  await idle()
  assert.equal(a.render()[0].textSize, 'default')
  setQuota(false)
  await a.flush()
  assert.equal(a.saved().textSize, 'default')
})

test('round 6 table 9: a late event for an already seen stamp leaves the refused claim', requiresIDB, async () => {
  const { a, disk, tabs, updateA } = await round6Tabs()
  const stale = disk.getItem(prefsKey)
  const allow = round6QueueQuota(disk)
  updateA(() => ({ textSize: 'large' }))
  tabs.tab().setItem(prefsKey, stale)
  await a.idle()
  assert.equal(a.render()[0].textSize, 'large')
  assert.equal((await stored(disk)).textSize, 'default')
  allow()
  await a.flush()
  assert.equal((await stored(disk)).textSize, 'large')
})

test('round 6 table 13: two stamped writes are visible when the value returns to the baseline', requiresIDB, async () => {
  const { a, disk, clock, setQuota, updateA, updateB } = await round6Tabs()
  updateB(() => ({ textSize: 'small' }))
  await idle()
  clock.step()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  clock.step()
  updateB(() => ({ textSize: 'default' }))
  clock.step()
  updateB(() => ({ textSize: 'small' }))
  await idle()
  setQuota(false)
  await a.flush()
  assert.equal(a.saved().textSize, 'small')
  assert.equal(a.render()[0].textSize, 'small')
  assert.equal(cacheStamps(disk).textSize, clock.now())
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
  assert.equal(cacheStamps(disk).sidePins, at)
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
  await idle()
  assert.deepEqual(cacheStamps(disk), { textSize: clock.now() })
})

test('round 6: catch-up merges a draft when the refused draft write missed the event', requiresIDB, async () => {
  const clock = round6Clock()
  const at = clock.now() / 1000
  const own = { text: 'A’s draft', at }
  const other = { text: 'B’s draft', at: at + 1 }
  const { a, disk, setQuota, updateA, updateB } = await round6Tabs({ drafts: {} }, { clock, post: offline })
  const release = disk.holdBroadcast()
  const dispatch = disk.dispatchEvent
  disk.dispatchEvent = event => { if (event.key !== prefsKey) dispatch(event) }
  const allow = round6QueueQuota(disk)
  updateA(() => ({ drafts: { '%6:a': own } }))
  clock.step()
  updateB(() => ({ drafts: { '%7:b': other } }))
  await idle()
  assert.deepEqual(draftContents(a.render()[0].drafts), { '%6:a': own }, 'A missed the event')
  allow()
  await a.pull()
  release()
  assert.deepEqual(draftContents(a.render()[0].drafts), { '%6:a': own, '%7:b': other }, 'catch-up merges the two entries')
})

test('round 6: a late POST cannot clear the marker for a newer equal-valued edit', requiresIDB, async () => {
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
  await idle()
  clock.step()
  updateB(() => ({ sidePins: round6OtherPin }))
  clock.step()
  updateB(() => ({ sidePins: round6Pin }))
  await b.flush()
  await idle()
  assert.equal((await round4bHasMarker(a.localStorage, 'sidePins')), true)
  reply.resolve()
  await saving
  assert.equal((await round4bHasMarker(a.localStorage, 'sidePins')), true, 'A’s reply leaves B’s newer marker on disk')
})

test('round 6: a stamp-only event with no refused claim still refreshes the view', requiresIDB, async () => {
  const { a, disk, tabs, clock } = await round6Tabs()
  const writer = tabs.tab()
  const dispatch = disk.dispatchEvent
  disk.dispatchEvent = event => { if (event.key !== prefsKey) dispatch(event) }
  await writeIDB(writer, 'prefs', { textSize: { value: 'small', at: clock.now(), tab: 'peer' } })
  writer.setItem(prefsKey, JSON.stringify({ textSize: 'small', _at: { textSize: clock.now() } }))
  await idle()
  assert.equal(a.render()[0].textSize, 'default', 'A missed the value change')
  disk.dispatchEvent = dispatch
  clock.step()
  await writeIDB(writer, 'prefs', { textSize: { value: 'small', at: clock.now(), tab: 'peer' } })
  writer.setItem(prefsKey, JSON.stringify({ textSize: 'small', _at: { textSize: clock.now() } }))
  await idle()
  assert.equal(a.render()[0].textSize, 'small', 'the stamp-only event refreshes A')
})

// Append to test_prefs_flush.cjs in an isolated checkout.
// Run with --test-isolation=none --test-name-pattern='review round 6 queue baseline'.
for (const [key, rejected, accepted, , corrected] of round4Values) {
  test(`round 7: review queue baseline: reverting an edit must not trust a displaced ${key} queue entry`, requiresIDB, async () => {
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
    await idle()
    assert.deepEqual(JSON.parse((await a.queued()))[key], rejected, 'A previously queued this value')
    updateB(() => ({ [key]: structuredClone(accepted) }))
    await b.flush()
    await idle()
    assert.equal((await a.queued()), null, 'B replaced the queue entry and settled its save')
    assert.deepEqual(a.saved()[key], accepted)

    const { setItem, removeItem } = disk
    let refused = 0
    const quota = name => {
      if ((name === pendingKey || name.startsWith(queuePrefix))) {
        refused++
        throw new DOMException('Quota reached', 'QuotaExceededError')
      }
    }
    disk.setItem = (name, value) => { quota(name); setItem(name, value) }
    disk.removeItem = name => { quota(name); removeItem(name) }

    updateA(() => ({ [key]: structuredClone(corrected) }))
    updateA(() => ({ [key]: structuredClone(rejected) }))
    await idle()
    const prematurelyStored = a.saved()[key]
    await a.flush()
    assert.ok(refused >= 3, 'the queue backend refused each attempt')
    assert.equal((await a.queued()), null, 'A has no durable queue entry')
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
  test(`round 7: review queue loss: an unqueued edit cannot disappear after another tab syncs a displaced ${key} queue entry`, requiresIDB, async () => {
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
    await idle()
    assert.deepEqual(JSON.parse((await a.queued()))[key], rejected, 'A previously queued this value')
    updateB(() => ({ [key]: structuredClone(accepted) }))
    await b.flush()
    await idle()
    assert.equal((await a.queued()), null, 'B replaced the queue entry and settled its save')
    assert.deepEqual(a.saved()[key], accepted)

    const { setItem, removeItem } = disk
    let refused = 0
    const quota = name => {
      if ((name === pendingKey || name.startsWith(queuePrefix))) {
        refused++
        throw new DOMException('Quota reached', 'QuotaExceededError')
      }
    }
    disk.setItem = (name, value) => { quota(name); setItem(name, value) }
    disk.removeItem = name => { quota(name); removeItem(name) }

    updateA(() => ({ [key]: structuredClone(corrected) }))
    updateA(() => ({ [key]: structuredClone(rejected) }))
    await idle()
    assert.equal((await a.queued()), null, 'the new edit has no durable queue entry')
    await idle()
    updateB(() => ({ theme: 'dark' }))
    await b.flush()
    await idle()
    disk.setItem = setItem
    disk.removeItem = removeItem
    await a.flush()
    await a.pull()
    const [reload] = await prefsHarness(undefined, server.get, server.post, tabs.tab()).pull()
    assert.deepEqual(plain(reload[key]), rejected, 'the newest rejected edit must survive reload')
  })
}

// Advisor item 1 (round 7): A's stored, unsent change is replaced by B's newer write. A makes no new edit.
for (const bFlush of [true, false]) {
  for (const [key, initial, own, theirs] of [
    ['theme', 'light', 'dark', 'system'],
    ['sidePins', [], ['%71'], ['%72']],
  ]) {
    test(`round 7: displaced ${key}, B ${bFlush ? 'flushes' : 'does not flush'} first`, requiresIDB, async () => {
      const tabs = storage({ tabs: true })
      const clock = round6Clock()
      const server = sharedPrefs({ [key]: initial })
      const postsA = []
      const a = prefsHarness({ [key]: initial }, server.get, changes => { postsA.push(changes); return server.post(changes) }, tabs.tab(), clock)
      const b = prefsHarness(undefined, server.get, server.post, tabs.tab(), clock)
      const [, updateA] = await a.pull()
      const [, updateB] = await b.pull()
      updateA(() => ({ [key]: structuredClone(own) }))
      await idle()
      assert.deepEqual(plain(a.saved()[key]), own, 'A stored its change')
      clock.step()
      updateB(() => ({ [key]: structuredClone(theirs) }))
      if (bFlush) await b.flush()
      await idle()
      if (!bFlush) {
        const entry = JSON.parse((await a.queued()) ?? '{}')[key]
        if (entry !== undefined) assert.deepEqual(entry, theirs, 'the queue no longer holds A’s edit')
      }
      await a.flush()
      await idle()
      if (!bFlush) { await b.flush(); await idle() }
      await idle()
      const result = {
        server: plain(server.get().prefs[key]),
        disk: plain(a.saved()[key]),
        a: plain(a.render()[0][key]),
        b: plain(b.render()[0][key]),
        postsA: postsA.map(plain),
      }
      assert.ok(result.postsA.every(post => !Object.hasOwn(post, key) || JSON.stringify(post[key]) === JSON.stringify(theirs)), 'A never sends the displaced edit')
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

const round7Queue = async disk => JSON.parse(await queued(disk) ?? '{}')

test('round 7: a return to this tab’s queued value needs a successful new queue write', async () => {
  const initial = { theme: 'light' }
  const { a, disk, updateA, posts } = await round6Tabs(initial, { synced: initial })
  updateA(() => ({ theme: 'dark' }))
  await idle()
  assert.equal((await round7Queue(disk)).theme, 'dark')
  const allowQueue = round6QueueQuota(disk)
  updateA(() => ({ theme: 'system' }))
  await idle()
  assert.equal(a.saved().theme, 'dark', 'the intermediate edit was never stored')
  const firstStamp = cacheStamps(disk).theme
  updateA(() => ({ theme: 'dark' }))
  await a.flush()
  assert.deepEqual(posts, [], 'the old matching entry cannot authorize a POST')
  assert.equal(a.saved().theme, 'dark')
  assert.equal(cacheStamps(disk).theme, firstStamp, 'the new intent was never stored')
  allowQueue()
  await a.flush()
  assert.deepEqual(posts, [{ theme: 'dark' }])
  assert.ok(cacheStamps(disk).theme > firstStamp, 'queue recovery also stores the new intent')
})

test('round 7: a fresh edit after a newer write keeps its own claim', requiresIDB, async () => {
  const initial = { theme: 'light' }
  const { a, b, clock, server, posts, updateA, updateB } = await round6Tabs(initial, { synced: initial })
  updateA(() => ({ theme: 'dark' }))
  clock.step()
  updateB(() => ({ theme: 'system' }))
  clock.step()
  updateA(() => ({ theme: 'light' }))
  await a.flush()
  await idle()
  assert.deepEqual(posts, [{ theme: 'light' }])
  assert.equal(a.saved().theme, 'light')
  assert.equal(server.get().prefs.theme, 'light')
  assert.equal(b.render()[0].theme, 'light')
})

test('round 7 table 1.1: the accepted key settles at its own stamp', async () => {
  const { a, disk, clock, updateA } = await round6Tabs()
  updateA(() => ({ textSize: 'large' }))
  await idle()
  assert.equal(a.saved().textSize, 'large')
  assert.equal(cacheStamps(disk).textSize, clock.now())
  clock.step()
  updateA(() => ({}))
  await idle()
  assert.equal(cacheStamps(disk).textSize, clock.now() - 1000, 'there is no claim left to retry')
})

test('round 7 table 1.9: an unavailable prefs write keeps the original claim', async () => {
  const { a, disk, clock, setQuota, updateA } = await round6Tabs()
  setQuota(true)
  updateA(() => ({ textSize: 'large' }))
  await idle()
  assert.equal(a.saved().textSize, 'default')
  assert.equal(a.render()[0].textSize, 'large')
  setQuota(false)
  clock.step()
  await a.pull()
  assert.equal(a.saved().textSize, 'large')
  assert.equal(cacheStamps(disk).textSize, clock.now() - 1000)
})

test('round 7 table 2.5: a different key leaves the stored pending edit ready to send', async () => {
  const { a, clock, updateA, updateB, posts } = await round6Tabs({ theme: 'light' }, { synced: { theme: 'light' } })
  updateA(() => ({ theme: 'dark' }))
  clock.step()
  updateB(() => ({ textSize: 'large' }))
  await idle()
  await a.flush()
  assert.deepEqual(posts, [{ theme: 'dark' }])
  assert.equal(a.saved().textSize, 'large')
})

test('round 7 table 2.7: stored pending drafts still send when another tab edits drafts', requiresIDB, async () => {
  const { a, b, clock, updateA, updateB, posts } = await round6Tabs({ drafts: {} }, { synced: { drafts: {} } })
  const own = { '%7:a': { text: 'A’s draft', at: 1 } }
  const theirs = { '%7:b': { text: 'B’s draft', at: 2 } }
  updateA(() => ({ drafts: own }))
  clock.step()
  updateB(() => ({ drafts: theirs }))
  await idle()
  assert.deepEqual(draftContents(a.render()[0].drafts), { ...own, ...theirs })
  await a.flush()
  assert.equal(posts.length, 1)
  assert.deepEqual(draftContents(posts[0].drafts), { ...own, ...theirs })
  await b.flush()
  await idle()
  assert.deepEqual(draftContents(a.saved().drafts), { ...own, ...theirs })
})

test('round 7 table 2.8: an in-flight request settles while a newer local choice waits', requiresIDB, async () => {
  const initial = { theme: 'light' }
  const reply = Promise.withResolvers()
  const { a, b, clock, server, updateA, updateB, posts } = await round6Tabs(initial, {
    synced: initial, post: () => reply.promise,
  })
  updateA(() => ({ theme: 'dark' }))
  const saving = a.flush()
  await idle()
  clock.step()
  updateB(() => ({ theme: 'system' }))
  await idle()
  assert.deepEqual(posts, [{ theme: 'dark' }])
  assert.equal(a.render()[0].theme, 'system', 'the screen follows the newer committed edit')
  reply.resolve(server.post({ theme: 'dark' }))
  await saving
  await idle()
  assert.equal(a.render()[0].theme, 'system')
  await b.flush()
  assert.equal(server.get().prefs.theme, 'system')
})

test('round 7: dropping an unqueued edit stops its mark from writing the older in-flight value', async () => {
  const initial = { theme: 'light' }
  const reply = Promise.withResolvers()
  const { a, disk, clock, server, updateA, updateB } = await round6Tabs(initial, {
    synced: initial, post: () => reply.promise,
  })
  updateA(() => ({ theme: 'dark' }))
  const saving = a.flush()
  await idle()
  const allowQueue = round6QueueQuota(disk)
  updateA(() => ({ theme: 'light' }))
  allowQueue()
  clock.step()
  updateB(() => ({ theme: 'system' }))
  await idle()
  assert.equal((await round7Queue(disk)).theme, 'system', 'the mark must leave with A’s cancelled edit')
  reply.resolve(server.post({ theme: 'dark' }))
  await saving
})

for (const [key, base, first, second, winner] of [
  ['theme', 'system', 'light', 'system', 'dark'],
  ['sidePins', [], [{ pane: '%1', note: 'First' }], [{ pane: '%1', note: 'Second' }], [{ pane: '%1', note: 'Winner' }]],
]) {
  test(`review round 7 port: in-flight queue: cancelling an unsent ${key} must keep the other tab's entry`, requiresIDB, async () => {
    const tabs = storage({ tabs: true })
    const reply = Promise.withResolvers()
    const server = sharedPrefs({ [key]: base })
    // B edits after A on a clock the test controls. On the real clock both edits can share a millisecond, and the
    // (at, tab) order then picks the tab with the higher random id.
    const clock = round6Clock()
    const a = prefsHarness({ [key]: base }, server.get, changes => {
      const response = server.post(changes)
      return reply.promise.then(() => response)
    }, tabs.tab(), clock)
    const diskB = tabs.tab()
    const b = prefsHarness(undefined, server.get, server.post, diskB, clock)
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()

    updateA(() => ({ [key]: first }))
    const savingA = a.flush()
    await idle(diskB)
    assert.deepEqual(server.get().prefs[key], first, 'A’s first request arrived before the other edits')
    updateA(() => ({ [key]: second }))
    assert.deepEqual(JSON.parse((await a.queued()))[key], second, 'A queued a second edit while sending the first')

    clock.step()
    updateB(() => ({ [key]: winner }))
    assert.deepEqual(JSON.parse((await a.queued()))[key], winner, 'B replaced A’s queue entry')
    await idle(diskB)
    assert.deepEqual(b.saved()[key], winner, 'B still has the newest saved prefs value')
    const queueAfterCancellation = JSON.parse((await a.queued()))?.[key]

    b.close()
    const replayed = []
    const reopened = prefsHarness(undefined, server.get, changes => {
      replayed.push(changes[key])
      return server.post(changes)
    }, diskB, clock)
    await reopened.pull()
    reply.resolve()
    await savingA
    assert.deepEqual({ queueAfterCancellation, replayed, server: server.get().prefs[key] },
      { queueAfterCancellation: winner, replayed: [winner], server: winner },
      'only B’s newest edit may replay after reload')
  })
}

const r8Synced = 'tmux-chat.prefs.synced'
const r8Version = 'tmux-chat.prefs.version'
const r8Day = 24 * 60 * 60 * 1000
const r8Entry = (value, at, seen, state = 'queued', seenAt = 0) => ({ value, at, seen, seenAt, state })
function r8Record(disk, tab, entries, { closed = false, w = Date.now() } = {}) {
  const key = queuePrefix + tab
  disk.setItem(key, JSON.stringify({ tab, w, closed, entries }))
  return key
}
const r8Pins = [{ pane: '%12', note: 'Recovered pin note' }]
const r8Hosts = [{ name: 'Office', url: 'https://office.example.test' }]
const r8Drafts = { '%12:thread': { text: 'Recovered draft', at: 11 } }

for (const lag of [false, true]) {

  test(`round 8: edit stored to PREFS then closed before flush is copied${lag ? ' with lag' : ''}`, requiresIDB, async () => {
    const tabs = storage({ tabs: true, lag })
    const server = sharedPrefs({ theme: 'light' })
    const sent = []
    const a = prefsHarness({ theme: 'light' }, server.get, server.post, tabs.tab())
    const [, update] = await a.pull()
    update(() => ({ theme: 'dark' }))
    await a.idle()
    assert.equal(a.saved().theme, 'dark')
    a.close()
    const b = prefsHarness(undefined, server.get, changes => { sent.push(changes); return server.post(changes) }, tabs.tab())
    assert.equal(b.render()[0].theme, 'dark')
    await b.pull()
    assert.deepEqual(sent, [{ theme: 'dark' }], 'the same value and stamp in PREFS still needs a POST')
    assert.deepEqual(b.records(), {}, 'the closed original and the acknowledged copy are removed')
  })
}

test('round 8: two tabs edit the same key at the same moment, newest stamp wins', requiresIDB, async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ theme: 'system' })
  const sent = []
  const post = changes => { sent.push(changes); return server.post(changes) }
  const a = prefsHarness({ theme: 'system' }, server.get, post, tabs.tab(), { now: () => 100 })
  const b = prefsHarness(undefined, server.get, post, tabs.tab(), { now: () => 200 })
  const [, updateA] = await a.pull()
  const [, updateB] = await b.pull()
  updateA(() => ({ theme: 'light' }))
  updateB(() => ({ theme: 'dark' }))
  await a.idle()
  if (a.retryDelay() !== undefined) await a.flush()
  await b.flush()
  assert.deepEqual(sent, [{ theme: 'dark' }])
  assert.equal(a.render()[0].theme, 'dark')
})

test('round 8: crash with no pagehide waits for a new mount to copy a live record', requiresIDB, async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ theme: 'light' })
  const a = prefsHarness({ theme: 'light' }, server.get, server.post, tabs.tab())
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab())
  const [, update] = await a.pull()
  await b.pull()
  update(() => ({ theme: 'dark' }))
  a.crash()
  await b.idle()
  assert.equal(Object.values(b.records())[0]?.closed, false)
  assert.equal(server.get().prefs.theme, 'light')
  const c = prefsHarness(undefined, server.get, server.post, tabs.tab())
  await c.pull()
  assert.equal(server.get().prefs.theme, 'dark')
})

test('round 8: reload recovers two rejected keys, neither resends, both survive another reload', requiresIDB, async () => {
  const disk = storage()
  r8Record(disk, 'old', { sidePins: r8Entry(r8Pins, 20, [], 'rejected'), hosts: r8Entry(r8Hosts, 21, [], 'rejected') }, { closed: true })
  const server = sharedPrefs({ sidePins: [], hosts: [] })
  const sent = []
  const post = changes => { sent.push(changes); return server.post(changes) }
  for (let i = 0; i < 2; i++) {
    const a = prefsHarness(undefined, server.get, post, disk)
    assert.deepEqual(plain(a.render()[0].sidePins), r8Pins)
    assert.deepEqual(plain(a.render()[0].hosts), r8Hosts)
    await a.pull()
    assert.deepEqual(Object.keys((await a.rejectedEntries())).sort(), ['hosts', 'sidePins'])
    assert.deepEqual(plain(a.render()[0].sidePins), r8Pins)
    assert.deepEqual(plain(a.render()[0].hosts), r8Hosts)
    a.close()
  }
  assert.deepEqual(sent, [])
})

test('round 8: a record write refused by quota is not stored or sent, including local-only keys', async () => {
  const disk = storage()
  const server = sharedPrefs({ theme: 'light' })
  const sent = []
  const a = prefsHarness({ theme: 'light', selected: '%1' }, server.get, changes => { sent.push(changes); return server.post(changes) }, disk)
  const [, update] = await a.pull()
  const save = disk.setItem
  disk.setItem = (key, value) => {
    if (key.startsWith(queuePrefix) || key === pendingKey) throw new DOMException('Full', 'QuotaExceededError')
    save(key, value)
  }
  update(() => ({ theme: 'dark', selected: '%2' }))
  await a.idle()
  assert.deepEqual([a.saved().theme, a.saved().selected], ['light', '%1'])
  assert.deepEqual([a.render()[0].theme, a.render()[0].selected], ['dark', '%2'])
  await a.flush()
  assert.deepEqual(sent, [])
  disk.setItem = save
  await a.flush()
  assert.deepEqual(sent, [{ theme: 'dark' }])
  assert.equal(a.saved().selected, '%2')
})

test('round 8: edit supersedes a rejection and an accepted save clears a peer rejection', requiresIDB, async () => {
  const tabs = storage({ tabs: true })
  const owner = tabs.tab()
  const peer = tabs.tab()
  const key = r8Record(peer, 'peer', { hosts: r8Entry(r8Hosts, 21, [], 'rejected') })
  owner.setItem(rejectedKey, JSON.stringify({ keys: ['hosts'] }))
  const server = sharedPrefs({ hosts: [] })
  const a = prefsHarness(undefined, server.get, server.post, owner)
  const [, update] = await a.pull()
  assert((await a.rejectedEntries()).hosts)
  update(() => ({ hosts: [] }))
  await a.idle()
  await a.flush()
  assert.equal((await a.rejectedEntries()).hosts, undefined)
  assert.equal((await meta(owner)).rejected?.keys.length ?? 0, 0)
  assert.equal(JSON.parse(peer.getItem(key)).entries.hosts.state, 'rejected', 'a peer’s live record is untouched')
})

test('round 8: server drafts coverage forgets the marker and queued drafts re-queue only when needed', requiresIDB, async () => {
  const disk = storage()
  r8Record(disk, 'old', { drafts: r8Entry(r8Drafts, 20, {}, 'rejected') }, { closed: true })
  disk.setItem(rejectedKey, JSON.stringify({ keys: ['drafts'] }))
  const remote = { '%12:thread': { text: 'Server draft', at: 12 } }
  const a = prefsHarness({}, { prefs: { drafts: remote }, version: 2 }, () => assert.fail('server already covers drafts'), disk)
  await a.pull()
  assert.deepEqual(plain(a.render()[0].drafts), remote)
  assert.equal((await a.rejectedEntries()).drafts, undefined)
  assert.equal((await meta(disk)).rejected?.keys.length ?? 0, 0)
})

test('round 8: the first pass moves old drafts through store and first sync writes SYNCED in a pass', requiresIDB, async () => {
  const disk = storage()
  disk.setItem('tether.drafts', JSON.stringify({ '%12': 'Old draft' }))
  const server = sharedPrefs({})
  const a = prefsHarness({}, server.get, server.post, disk)
  disk.removeItem(r8Synced)
  a.render()
  assert.equal(disk.getItem('tether.drafts') !== null, true, 'render does not move drafts')
  await a.pull()
  assert.notEqual(disk.getItem('tether.drafts'), null, 'migration preserves the legacy key')
  assert.equal(a.saved().drafts['%12'].text, 'Old draft')
  assert.equal((await meta(disk)).synced, true)
  assert.equal((await stored(disk)).drafts['%12'].text, 'Old draft')
})

test('round 8: a newer live entry removes an older stored owner entry before POST', requiresIDB, async () => {
  const disk = storage()
  const server = sharedPrefs({ theme: 'light' })
  const a = prefsHarness({ theme: 'light' }, server.get, server.post, disk, { now: () => 100 })
  const [, update] = await a.pull()
  update(() => ({ theme: 'dark' }))
  const [ownKey] = Object.keys(a.records())
  assert(ownKey, 'the older edit has its own record')
  const peerKey = r8Record(disk, 'newer', { theme: r8Entry('system', 200, 'dark') })
  assert.equal(a.records()[ownKey].entries.theme.value, 'dark')
  await a.pull()
  await a.flush()
  assert.equal(disk.getItem(ownKey), null, 'the supersession pass removes the physical owner entry')
  assert.equal(a.records()[peerKey].entries.theme.value, 'system')
})

test('round 8: a refused setting restores the cached value, then the next pull clears its marker', requiresIDB, async () => {
  const disk = storage()
  const get = () => ({ prefs: { timeZone: 'Europe/London' }, version: 5, zone: 'Europe/London' })
  const a = prefsHarness({ timeZone: 'Europe/London' }, get, () => {
    throw new api.ApiError(400, 'Invalid preference: timeZone.')
  }, disk)
  const [, update] = await a.pull()
  update(() => ({ timeZone: 'America/Coyhaique' }))
  await a.flush()
  assert.equal(a.saved().timeZone, 'Europe/London')
  assert.equal(a.render()[2], 'America/Coyhaique')
  assert.deepEqual(((await meta(disk)).rejected ?? { keys: [] }), { keys: ['timeZone'], zone: 'America/Coyhaique' })
  assert.deepEqual(a.records(), {})
  await a.pull()
  assert.equal((await meta(disk)).rejected?.keys.length ?? 0, 0)
  assert.equal(a.render()[2], 'America/Coyhaique')
})

test('round 8: a queued draft and a rejected draft from different records keep their own disposition', requiresIDB, async () => {
  const disk = storage()
  const refused = { '%12:thread': { text: 'Rejected text', at: 10 } }
  const pending = { '%13:thread': { text: 'Unsent text', at: 11 } }
  r8Record(disk, 'refused', { drafts: r8Entry(refused, 20, {}, 'rejected') }, { closed: true })
  r8Record(disk, 'pending', { drafts: r8Entry(pending, 21, {}) }, { closed: true })
  const server = sharedPrefs({ drafts: {} })
  const sent = []
  const post = changes => { sent.push(changes); return server.post(changes) }
  const a = prefsHarness(undefined, server.get, post, disk)
  assert.deepEqual(plain(a.render()[0].drafts), { ...refused, ...pending })
  await a.pull()
  assert.deepEqual(sent, [{ drafts: pending }], 'a different draft must not resend the rejected text')
  assert.deepEqual(plain(a.render()[0].drafts), { ...refused, ...pending })
  const durable = (await pendingEntries(disk)).drafts
  assert.equal(durable.state, 'rejected')
  assert.deepEqual(durable.value, refused)
  a.close()
  const [reload] = await prefsHarness(undefined, server.get, post, disk).pull()
  assert.deepEqual(plain(reload.drafts), { ...refused, ...pending })
  assert.equal(sent.length, 1)
})

for (const [keyA, baseA, nextA, keyB, baseB, nextB] of [
  ['textSize', 'default', 'large', 'tabFit', 'squeeze', 'scroll'],
  ['recentMode', 'dropdown', 'strip', 'headerSwipe', true, false],
]) {
  test('review r8 port: a stale renderer erases the committed ' + keyA + ' edit', requiresLock, async () => {
    const tabs = storage({tabs: true, lag: true})
    const aDisk = tabs.tab()
    const baseline = {[keyA]: baseA, [keyB]: baseB}
    const server = sharedPrefs(baseline)
    const a = prefsHarness(baseline, server.get, server.post, aDisk)
    const bDisk = tabs.tab()
    const b = prefsHarness(undefined, server.get, server.post, bDisk)
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()
    const deliver = bDisk.holdDelivery()
    updateA(() => ({[keyA]: nextA}))
    await a.idle()
    assert.equal(a.saved()[keyA], nextA, 'A committed the edit')
    assert.equal(b.saved()[keyA], baseA, 'B may still read stale localStorage under a Web Lock')
    updateB(() => ({[keyB]: nextB}))
    await a.idle()
    deliver()
    await a.idle()
    const fresh = prefsHarness(undefined, server.get, server.post, tabs.tab())
    const [rendered] = await fresh.pull()
    assert.equal(rendered[keyA], nextA, 'new tab should read A’s edit after B edits a different key')
    assert.equal((await stored(fresh.localStorage))[keyA], nextA)
  })
}

for (const [key, base, editA, editB] of [
  ['theme', 'system', 'light', 'dark'],
  ['sidePins', [], [{ pane: '%23', note: 'A' }], [{ pane: '%24', note: 'B' }]],
]) {
  test('review r8 port: two unseen same-millisecond ' + key + ' edits cancel each other', requiresLock, async () => {
    const tabs = storage({tabs: true, lag: true})
    const aDisk = tabs.tab()
    const server = sharedPrefs({[key]: base})
    const a = prefsHarness({[key]: base}, server.get, server.post, aDisk, {now: () => 1000})
    const bDisk = tabs.tab()
    const b = prefsHarness(undefined, server.get, server.post, bDisk, {now: () => 1000})
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()
    const deliverA = aDisk.holdDelivery()
    const deliverB = bDisk.holdDelivery()
    updateA(() => ({[key]: editA}))
    updateB(() => ({[key]: editB}))
    const before = Object.values(records(tabs.tab())).filter(r => r.entries[key])
    assert.deepEqual(before.map(r => r.entries[key].at), [1000, 1000], 'both owner records are durable with the same time')
    const winner = before.sort((a, b) => a.tab < b.tab ? 1 : -1)[0].entries[key].value
    deliverA()
    deliverB()
    await a.idle()
    await a.flush()
    await b.flush()
    await a.idle()
    const inDB = (await stored(tabs.tab()))[key]
    assert.notDeepEqual(inDB, base, 'at least one of the two edits must survive')
    for (const value of [inDB, server.get().prefs[key], a.render()[0][key], b.render()[0][key]]) {
      assert.deepEqual(plain(value), winner)
    }
  })
}

for (const [key, base, first, second] of [
  ['theme', 'system', 'light', 'dark'],
  ['sidePins', [], [{ pane: '%23', note: 'first' }], [{ pane: '%23', note: 'newer' }]],
]) {
  test('review r8 port: a live copy of a ' + key + ' POST reverts a newer accepted edit', requiresIDB, async () => {
    const tabs = storage({tabs: true})
    const server = sharedPrefs({[key]: base})
    const a = prefsHarness({[key]: base}, server.get, server.post, tabs.tab())
    const [, updateA] = await a.pull()
    updateA(() => ({[key]: first}))
    await a.idle()
    const bStarted = Promise.withResolvers()
    const bMayArrive = Promise.withResolvers()
    const b = prefsHarness(undefined, server.get, async (changes, context) => {
      bStarted.resolve(changes)
      await bMayArrive.promise
      return server.post(changes, context)
    }, tabs.tab())
    await b.pull()
    assert.deepEqual(await bStarted.promise, {[key]: first})
    await a.flush()
    assert.deepEqual(server.get().prefs[key], first)
    updateA(() => ({[key]: second}))
    await a.idle()
    await a.flush()
    assert.deepEqual(server.get().prefs[key], second, 'server accepted a newer edit from the original owner')
    bMayArrive.resolve()
    await b.idle()
    await a.pull()
    await b.pull()
    assert.deepEqual(server.get().prefs[key], second, 'duplicating a live entry must not revert a newer server value')
    for (const tab of [a, b]) assert.deepEqual(plain(tab.render()[0][key]), second)
  })
}

for (const [key, base, first, newer] of [
  ['theme', 'system', 'light', 'dark'],
  ['sidePins', [], [{ pane: '%23', note: 'first' }], [{ pane: '%23', note: 'newer' }]],
]) {
  test('review r8 port: stale cleanup deletes the ' + key + ' edit of a revived page', requiresLock, async () => {
    const tabs = storage({tabs: true, lag: true})
    const aDisk = tabs.tab()
    const server = sharedPrefs({[key]: base})
    const a = prefsHarness({[key]: base}, server.get, server.post, aDisk)
    const [, updateA] = await a.pull()
    updateA(() => ({[key]: first}))
    const source = Object.keys(records(aDisk))[0]
    aDisk.dispatchEvent({type: 'pagehide'})
    assert.equal(records(aDisk)[source].closed, true)

    const bDisk = tabs.tab()
    const rawRemove = bDisk.removeItem
    let resumeDelivery
    let hit = false
    bDisk.removeItem = name => {
      if (name === source && !hit) {
        hit = true
        resumeDelivery = bDisk.holdDelivery()
        a.revive()
        updateA(() => ({[key]: newer}))
        const nextRecords = records(tabs.tab())
        assert.equal(nextRecords[source].closed, true)
        const live = Object.values(nextRecords).find(record => !record.closed)
        assert.notEqual(live.tab, nextRecords[source].tab)
        assert.equal(live.closed, false)
        assert.deepEqual(live.entries[key].value, newer, 'the revived page durably queued a newer value')
        a.crash()
      }
      rawRemove(name)
    }
    const b = prefsHarness(undefined, server.get, server.post, bDisk)
    await b.pull()
    assert(hit, 'reopened the source before the cleanup write propagated')
    resumeDelivery()
    await b.idle()
    if (b.retryDelay() !== undefined) await b.flush()
    const c = prefsHarness(undefined, server.get, server.post, tabs.tab())
    await c.pull()
    assert.deepEqual(plain(c.render()[0][key]), newer, 'cleanup must preserve an edit it has never copied')
  })
}

const r9Base = { theme: 'system', order: [], showPaths: false }
const r9Server = { prefs: r9Base, version: 1 }
const r9Open = (disk, ...args) => new Promise((resolve, reject) => {
  const open = disk.factory.open('tether-prefs', ...args)
  open.onsuccess = () => resolve(open.result)
  open.onblocked = () => reject(new Error('The old connection blocked the upgrade'))
  open.onerror = () => reject(open.error)
})
async function writeIDB(disk, name, updates) {
  const db = await r9Open(disk)
  try {
    await new Promise((resolve, reject) => {
      const tx = db.transaction(name, 'readwrite')
      tx.oncomplete = resolve
      tx.onabort = () => reject(tx.error)
      for (const [key, value] of Object.entries(updates)) tx.objectStore(name).put(value, key)
    })
  } finally { db.close() }
}
function seedRecord(disk, tab, key, value, { at = 30, closed = false, w = 0, state = 'queued' } = {}) {
  const name = queuePrefix + tab
  const text = JSON.stringify({ tab, w, closed, entries: { [key]: { at, value, state, seenAt: 0 } } })
  disk.setItem(name, text)
  return [name, text]
}

test('r9 finding 5: no Web Lock call or lock timer before a shared write', requiresIDB, async () => {
  const p = prefsHarness(r9Base, r9Server)
  const [, edit] = await p.pull()
  const before = lockCalls
  edit(() => ({ textSize: 'large' }))
  await p.idle()
  assert.equal(lockCalls, before)
  assert.deepEqual(p.livenessRequests, [])
  assert.equal((await stored(p.localStorage)).textSize, 'large')
})

test('r9 neighbor: two tabs edit different keys at the same moment while storage lags', requiresIDB, async () => {
  const tabs = storage({ tabs: true, lag: true })
  const server = sharedPrefs(r9Base)
  const a = prefsHarness(r9Base, server.get, server.post, tabs.tab(), { now: () => 10 })
  const b = prefsHarness(undefined, server.get, server.post, tabs.tab(), { now: () => 10 })
  const [, editA] = await a.pull()
  const [, editB] = await b.pull()
  const releaseA = a.localStorage.holdDelivery()
  const releaseB = b.localStorage.holdDelivery()
  editA(() => ({ theme: 'dark' }))
  editB(() => ({ order: ['a'] }))
  await tabs.idle()
  releaseA()
  releaseB()
  await a.flush()
  await b.flush()
  for (const source of [await stored(a.localStorage), server.get().prefs]) {
    assert.equal(source.theme, 'dark')
    assert.deepEqual(source.order, ['a'])
  }
})

for (const samePane of [false, true]) {
  test(`r9 rule 2: two drafts with equal times, ${samePane ? 'same pane' : 'different panes'}`, requiresIDB, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({ drafts: {} })
    const a = prefsHarness(undefined, server.get, server.post, tabs.tab(), { now: () => 10 })
    const b = prefsHarness(undefined, server.get, server.post, tabs.tab(), { now: () => 10 })
    const [, editA] = await a.pull()
    const [, editB] = await b.pull()
    const draftA = { a: { text: 'from A', at: 8 } }
    const draftB = { [samePane ? 'a' : 'b']: { text: 'from B', at: 8 } }
    editA(() => ({ drafts: draftA }))
    editB(() => ({ drafts: draftB }))
    const [low, high] = Object.values(records(a.localStorage)).sort((a, b) => a.tab < b.tab ? -1 : 1)
    const winner = { ...low.entries.drafts.value, ...high.entries.drafts.value }
    await tabs.idle()
    await a.flush()
    await tabs.idle()
    for (const source of [await stored(a.localStorage), server.get().prefs, a.render()[0], b.render()[0]]) {
      assert.deepEqual(plain(source.drafts), winner)
    }
  })
}

test('r9 rule 2: a frozen clock advances beyond every observed stamp', requiresIDB, async () => {
  const p = prefsHarness({ theme: 'dark', _at: { theme: 200 } }, null, undefined, storage(), { now: () => 100 })
  const [, edit] = await p.pull()
  edit(() => ({ textSize: 'large' }))
  edit(() => ({ headerSwipe: false }))
  const [own] = Object.values(p.records())
  assert.equal(own.entries.textSize.at, 201)
  assert.equal(own.entries.headerSwipe.at, 202)
  await p.idle()
  assert.equal((await stamps(p.localStorage)).headerSwipe[0], 202)
})

test('r9 rule 2: equal stamp is one edit and legacy stamp loses', requiresIDB, async () => {
  const disk = storage()
  seedRecord(disk, 'a', 'theme', 'light', { at: 10 })
  seedRecord(disk, 'z', 'theme', 'dark', { at: 0 })
  const p = prefsHarness({ theme: 'system' }, null, undefined, disk)
  await p.pull()
  assert.equal((await stored(disk)).theme, 'light')
  const [key] = seedRecord(disk, 'a', 'theme', 'system', { at: 10 })
  await p.pull()
  assert.equal((await stored(disk)).theme, 'light', key)
  assert.deepEqual((await stamps(disk)).theme, [10, 'a'])
})

test('r9 rule 3: write the own record in update before the strict transaction starts', requiresIDB, async () => {
  const disk = storage()
  const p = prefsHarness(r9Base, r9Server, undefined, disk)
  const [, edit] = await p.pull()
  let hit = false
  disk.onTransaction = info => {
    if (!hit && info.mode === 'readwrite') {
      hit = true
      assert.equal(info.options?.durability, 'strict')
      assert.equal(Object.values(p.records())[0].entries.textSize.value, 'large')
    }
  }
  edit(() => ({ textSize: 'large' }))
  const [own] = Object.values(p.records())
  assert.equal(own.entries.textSize.value, 'large')
  await p.idle()
  assert(hit, 'the move transaction ran')
  assert.deepEqual(p.records(), {}, 'the owner removes its empty unsealed record')
  assert.equal((await stored(disk)).textSize, 'large')
})

test('r9 rule 3: an aborted transaction leaves the record after request success', requiresIDB, async () => {
  const disk = storage()
  const p = prefsHarness(r9Base, r9Server, undefined, disk)
  const [, edit] = await p.pull()
  let hit = false
  disk.onTransaction = ({ mode, tx, stores }) => {
    if (mode !== 'readwrite' || !stores.includes('prefs')) return
    const store = tx.objectStore('prefs')
    const original = store.put
    const objectStore = tx.objectStore.bind(tx)
    tx.objectStore = name => {
      if (name !== 'prefs') return objectStore(name)
      store.put = (...args) => {
        const write = original.apply(store, args)
        write.addEventListener('success', () => { hit = true; tx.abort() })
        return write
      }
      return store
    }
    disk.onTransaction = undefined
  }
  edit(() => ({ textSize: 'large' }))
  await p.idle()
  assert(hit, 'aborted after a write request succeeded')
  assert.equal(Object.values(p.records())[0].entries.textSize.value, 'large')
  assert.equal((await stored(disk)).textSize, undefined)
  await p.pull()
  assert.equal((await stored(disk)).textSize, 'large')
})

test('r9 rule 3: an edit before database open moves in the first transaction', requiresIDB, async () => {
  const disk = storage()
  const p = prefsHarness(r9Base, r9Server, undefined, disk)
  p.mount()
  p.render()[1](() => ({ textSize: 'large' }))
  assert.equal(Object.values(p.records())[0].entries.textSize.value, 'large')
  await p.idle()
  assert.equal((await stored(disk)).textSize, 'large')
  assert.deepEqual(p.records(), {})
})

test('r9 rule 4: POST uses stamps and browser and old-backend reply settles with stamp intact', requiresIDB, async () => {
  const disk = storage()
  let request
  const p = prefsHarness(r9Base, r9Server, (changes, context) => {
    request = context
    return { prefs: { ...changes, theme: 'light' }, version: 2 }
  }, disk)
  const [, edit] = await p.pull()
  edit(() => ({ theme: 'dark' }))
  await p.idle()
  const before = (await stamps(disk)).theme
  await p.flush()
  assert.deepEqual(request, { stamps: { theme: before }, browser: (await meta(disk)).browser })
  assert.equal((await pendingEntries(disk)).theme, undefined)
  assert.equal((await stored(disk)).theme, 'light')
  assert.deepEqual((await stamps(disk)).theme, before)
})

test('r9 rule 4: settle leaves another stamp and blocks a server copy on a pending key', requiresIDB, async () => {
  const disk = storage()
  const entered = Promise.withResolvers()
  const reply = Promise.withResolvers()
  const p = prefsHarness(r9Base, r9Server, () => { entered.resolve(); return reply.promise }, disk)
  const [, edit] = await p.pull()
  edit(() => ({ theme: 'dark' }))
  const saving = p.flush()
  await entered.promise
  edit(() => ({ theme: 'light' }))
  await p.idle()
  reply.resolve({ prefs: { theme: 'dark', showPaths: true }, version: 2 })
  await saving
  assert.equal((await pendingEntries(disk)).theme.value, 'light')
  assert.equal((await stored(disk)).theme, 'light')
  assert.equal((await stored(disk)).showPaths, true)
})

test('r9 rule 4: stale reply reads meta.version in its settle transaction', requiresIDB, async () => {
  const disk = storage()
  const reply = Promise.withResolvers()
  const started = Promise.withResolvers()
  const p = prefsHarness(r9Base, () => { started.resolve(); return reply.promise }, undefined, disk)
  p.mount()
  await started.promise
  assert.ok(disk.transactions.length, 'the pull requested a database snapshot')
  await writeIDB(disk, 'meta', { version: 12 })
  await writeIDB(disk, 'prefs', { theme: { at: 0, tab: '', value: 'light' } })
  reply.resolve({ prefs: { theme: 'dark' }, version: 11 })
  await p.idle()
  assert.equal((await meta(disk)).version, 12)
  assert.equal((await stored(disk)).theme, 'light')
})

test('r9 rule 4: first sync makes the joined state and synced flag visible together', requiresIDB, async () => {
  const disk = storage()
  const entered = Promise.withResolvers()
  const reply = Promise.withResolvers()
  const p = prefsHarness({ order: ['local'] }, { prefs: { order: ['remote'] }, version: 1 },
    () => { entered.resolve(); return reply.promise }, disk)
  disk.removeItem('tmux-chat.prefs.synced')
  p.mount()
  await p.idle()
  assert.ok(disk.transactions.length, 'first sync uses IndexedDB')
  await entered.promise
  assert.equal((await meta(disk)).synced, true)
  assert.deepEqual((await pendingEntries(disk)).order.value, ['remote', 'local'])
  reply.resolve({ prefs: { order: ['remote', 'local'] }, version: 2 })
  await p.idle()
})

test('r9 rule 4: rejected user content stays rejected and flush sends only queued keys', requiresIDB, async () => {
  const disk = storage()
  const batches = []
  const p = prefsHarness(r9Base, r9Server, changes => {
    batches.push(changes)
    if (changes.order) throw new api.ApiError(400, 'Invalid preference: order.')
    return { prefs: changes, version: 2 }
  }, disk)
  const [, edit] = await p.pull()
  edit(() => ({ order: ['a'] }))
  await p.flush()
  edit(() => ({ theme: 'dark' }))
  await p.flush()
  assert.deepEqual(batches, [{ order: ['a'] }, { theme: 'dark' }])
  assert.equal((await pendingEntries(disk)).order.state, 'rejected')
  assert.deepEqual(plain(p.render()[0].order), ['a'])
})

test('r9 rule 4: refused setting restores the server choice and keeps the time zone note', requiresIDB, async () => {
  const disk = storage()
  const server = { prefs: { timeZone: 'Pacific/Auckland' }, version: 1 }
  const p = prefsHarness(server.prefs, server, () => { throw new api.ApiError(400, 'Invalid preference: timeZone.') }, disk)
  const [, edit] = await p.pull()
  edit(() => ({ timeZone: 'America/New_York' }))
  await p.flush()
  assert.equal(p.render()[0].timeZone, 'Pacific/Auckland')
  assert.equal(p.render()[2], 'America/New_York')
  assert.equal((await pendingEntries(disk)).timeZone, undefined)
  assert.deepEqual((await meta(disk)).rejected, { keys: ['timeZone'], zone: 'America/New_York' })
})

test('r9 rule 5: applying a record twice is idempotent and age never deletes an unsealed record', requiresIDB, async () => {
  const disk = storage()
  const [key, text] = seedRecord(disk, 'old', 'textSize', 'large', { w: Date.now() - 30 * 86400_000 })
  const p = prefsHarness(r9Base, r9Server, undefined, disk)
  await p.pull()
  const first = await readIDB(disk, 'prefs')
  await p.pull()
  assert.deepEqual(await readIDB(disk, 'prefs'), first)
  assert.equal(first.textSize.value, 'large')
  assert.equal(disk.getItem(key), text)
  p.render()[1](() => ({ tabFit: 'scroll' }))
  await p.idle()
  assert.equal((await stored(disk)).tabFit, 'scroll')
})

test('r9 rule 5: cleanup waits for the exact applied text and prunes applied metadata', requiresIDB, async () => {
  const disk = storage()
  const p = prefsHarness(r9Base, r9Server, undefined, disk)
  await p.pull()
  const [key, text] = seedRecord(disk, 'sealed', 'textSize', 'large', { closed: true })
  const read = disk.getItem
  const remove = disk.removeItem
  let hit = 0
  let removals = 0
  disk.getItem = name => {
    if (name === key && ++hit >= 2) return text.replace('"large"', '"normal"')
    return read(name)
  }
  disk.removeItem = name => { if (name === key) removals++; remove(name) }
  await p.pull()
  assert.ok(hit >= 2, 'cleanup checked the current record text')
  assert.equal(removals, 0, 'a different observed string is not proof of an applied record')
  disk.getItem = read
  await p.pull()
  assert.equal(disk.getItem(key), null)
  assert.equal((await meta(disk))['applied:' + key], undefined)
})

test('r9 rule 5: no seal deletion without a completed application', requiresIDB, async () => {
  const disk = storage()
  const p = prefsHarness(r9Base, r9Server, undefined, disk)
  await p.pull()
  const [key, text] = seedRecord(disk, 'sealed', 'textSize', 'large', { closed: true })
  let hit = false
  disk.onTransaction = info => {
    if (info.mode === 'readwrite') {
      hit = true
      queueMicrotask(() => info.tx.abort())
    }
  }
  await p.pull()
  assert(hit)
  assert.equal(disk.getItem(key), text)
  assert.equal((await meta(disk))['applied:' + key], undefined)
})

test('r9 rule 5: bfcache seals, ignores delayed owner cleanup, and rewrites unsaved edits under a new id', requiresIDB, async () => {
  const disk = storage()
  const p = prefsHarness(r9Base, r9Server, undefined, disk)
  const [, edit] = await p.pull()
  edit(() => ({ textSize: 'large' }))
  const [old] = Object.keys(p.records())
  disk.dispatchEvent({ type: 'pagehide' })
  const seal = disk.getItem(old)
  assert.equal(JSON.parse(seal).closed, true)
  await p.idle()
  assert.equal(disk.getItem(old), seal, 'the completed move never rewrites the seal')
  p.revive()
  const next = Object.keys(p.records()).find(key => key !== old)
  assert.equal(p.records()[next].entries.textSize.value, 'large')
  edit(() => ({ tabFit: 'scroll' }))
  p.crash()
  const c = prefsHarness(undefined, r9Server, undefined, disk)
  assert.equal((await c.pull())[0].tabFit, 'scroll')
  assert.equal((await stored(disk)).tabFit, 'scroll')
})

test('r9 rule 6: first paint uses cache plus records, then ignores a cache that landed last', requiresIDB, async () => {
  const tabs = storage({ tabs: true })
  const p = prefsHarness({ textSize: 'default' }, r9Server, undefined, tabs.tab())
  const [, edit] = await p.pull()
  const old = p.localStorage.getItem(prefsKey)
  edit(() => ({ textSize: 'large' }))
  await p.idle()
  const disk = tabs.tab()
  disk.setItem(prefsKey, old)
  seedRecord(disk, 'early', 'headerSwipe', false, { at: Date.now() + 100 })
  const fresh = prefsHarness(undefined, r9Server, undefined, disk)
  assert.equal(fresh.render()[0].textSize, 'default', 'first paint uses the cache')
  assert.equal(fresh.render()[0].headerSwipe, false, 'first paint overlays the record')
  assert.equal((await fresh.pull())[0].textSize, 'large', 'mounted display uses IndexedDB')
  assert.equal((await stored(disk)).textSize, 'large')
})

for (const blocked of ['localStorage writes fail', 'IndexedDB is missing and writes fail']) {
  test(`B767: a voice toggle reaches useStoredPrefs in the same window when ${blocked}`, async () => {
    const disk = storage()
    const p = prefsHarness(r9Base, r9Server, changes => ({ prefs: changes, version: 2 }), disk,
      { noIDB: blocked !== 'localStorage writes fail' })
    const [, update] = await p.pull()
    assert.equal(p.readStored().voiceOff, false)
    const refuse = () => { throw new DOMException('Quota reached', 'QuotaExceededError') }
    disk.setItem = refuse
    disk.removeItem = refuse
    update(() => ({ voiceOff: true, voiceSound: false }))
    p.render()
    await p.idle()
    const read = p.readStored()
    assert.deepEqual([read.voiceOff, read.voiceSound], [true, false], 'the mic sees the toggle without a storage write')
    update(() => ({ voiceOff: false }))
    p.render()
    await p.idle()
    assert.equal(p.readStored().voiceOff, false, 'and the toggle back')
  })
}

test('r9 rule 6: cache event and channel each read IndexedDB, including useStoredPrefs', requiresIDB, async () => {
  const tabs = storage({ tabs: true })
  const a = prefsHarness(r9Base, r9Server, undefined, tabs.tab())
  const b = prefsHarness(undefined, r9Server, undefined, tabs.tab(), { reader: true })
  const [, edit] = await a.pull()
  await b.pull()
  const disk = b.localStorage
  const storageRelease = disk.holdDelivery()
  edit(() => ({ textSize: 'large' }))
  await a.idle()
  assert.equal(b.render().textSize, 'large', 'channel works without a storage event')
  storageRelease()
  await b.idle()
  await writeIDB(disk, 'prefs', { textSize: { at: 30, tab: 'other', value: 'small' } })
  a.localStorage.setItem(prefsKey, JSON.stringify({ textSize: 'event is not truth' }))
  await b.idle()
  assert.equal(b.render().textSize, 'small', 'cache event reads the store and ignores its payload')
  assert.ok(disk.transactions.filter(info => info.owner === disk && info.mode === 'readonly').length >= 3)
})

for (const failure of ['missing', 'open error', 'blocked']) {
  test(`r9 rule 7: ${failure} uses the owner record and sends stamps and the stored browser id`, async () => {
    const disk = storage()
    disk.setItem(browserKey, 'shared-fallback-browser')
    const [peer] = seedRecord(disk, 'peer', 'headerSwipe', false, { closed: true })
    disk.indexedDB.open = () => {
      const request = {}
      setImmediate(() => {
        if (failure === 'blocked') request.onblocked?.()
        else {
          request.error = new DOMException('test open failure', 'UnknownError')
          request.onerror?.()
        }
      })
      return request
    }
    let request
    const p = prefsHarness(r9Base, r9Server, (changes, context) => {
      request = context
      return { prefs: changes, version: 2 }
    }, disk, { noIDB: failure === 'missing' })
    const [, edit] = await p.pull()
    edit(() => ({ theme: 'dark', textSize: 'large' }))
    await p.flush()
    await p.idle()
    assert.equal(request?.browser, 'shared-fallback-browser')
    assert.equal(request?.stamps.theme[0] > 0, true)
    assert.equal(p.saved().theme, 'dark')
    const own = Object.values(p.records()).find(record => record.tab !== 'peer')
    assert.equal(own.entries.theme, undefined)
    assert.equal(own.entries.textSize.value, 'large')
    assert.equal(disk.getItem(peer), null)
    assert.deepEqual(own.entries.headerSwipe, { value: false, at: 30, tab: 'peer', state: 'queued' })
    assert.equal(p.warnings.length, 1)
  })
}

for (const [name, failures] of [['UnknownError', 1], ['InvalidStateError', 2]]) {
  test(`r9 rule 7: ${name} reopens once${failures === 2 ? ' then stays in fallback' : ' and reruns the same edit'}`, requiresIDB, async () => {
    const disk = storage()
    const p = prefsHarness(r9Base, r9Server, undefined, disk)
    const [, edit] = await p.pull()
    let opens = 0
    const open = disk.indexedDB.open
    disk.indexedDB.open = (...args) => { opens++; return open(...args) }
    let thrown = 0
    disk.beforeTransaction = ({ mode }) => {
      if (mode === 'readwrite' && thrown < failures) {
        thrown++
        throw new DOMException('connection closed', name)
      }
    }
    edit(() => ({ textSize: 'large' }))
    await p.idle()
    assert.equal(thrown, failures)
    assert.equal(opens, 1)
    if (failures === 1) assert.equal((await stored(disk)).textSize, 'large')
    else {
      edit(() => ({ tabFit: 'scroll' }))
      await p.idle()
      assert.equal(opens, 1)
      assert.equal(Object.values(p.records())[0].entries.textSize.value, 'large')
      assert.equal(p.saved().tabFit, 'scroll')
    }
  })
}

test('r9 rule 7: versionchange closes the old connection and stops IndexedDB writes', requiresIDB, async () => {
  const disk = storage()
  const p = prefsHarness(r9Base, r9Server, undefined, disk)
  const [, edit] = await p.pull()
  assert.ok(disk.transactions.length, 'the tab opened a connection')
  const db = await r9Open(disk, 2)
  db.close()
  const writes = disk.transactions.filter(tx => tx.mode === 'readwrite').length
  edit(() => ({ textSize: 'large' }))
  await p.idle()
  assert.equal(disk.transactions.filter(tx => tx.mode === 'readwrite').length, writes)
  assert.equal((await stored(disk)).textSize, undefined)
  assert.equal(Object.values(p.records())[0].entries.textSize.value, 'large')
})

test('r9 rule 8: migration imports all legacy inputs once and retains the legacy keys', requiresIDB, async () => {
  const disk = storage()
  disk.setItem(pendingKey, JSON.stringify({ order: ['legacy'] }))
  disk.setItem(rejectedKey, JSON.stringify({ keys: ['timeZone'], zone: 'America/New_York' }))
  disk.setItem('tmux-chat.prefs.version', '23')
  disk.setItem('tether.drafts', JSON.stringify({ legacy: 'draft text' }))
  const [key, text] = seedRecord(disk, 'legacy', 'tabFit', 'scroll')
  const p = prefsHarness({ theme: 'dark', _at: { theme: 7 } }, null, undefined, disk)
  await p.pull()
  const initial = await meta(disk)
  assert.equal(initial.synced, true)
  assert.equal(initial.migrated, true)
  assert.equal(initial.version, 23)
  assert.deepEqual(initial.rejected, { keys: ['timeZone'], zone: 'America/New_York' })
  assert.ok(initial.browser)
  assert.deepEqual((await stamps(disk)).theme, [7, ''])
  assert.equal((await stored(disk)).drafts.legacy.text, 'draft text')
  assert.equal((await stored(disk)).tabFit, 'scroll')
  assert.equal((await pendingEntries(disk)).order.at, 0)
  assert.equal((await pendingEntries(disk)).order.value[0], 'legacy')
  assert.equal(disk.getItem(key), text)
  for (const name of [pendingKey, rejectedKey, 'tmux-chat.prefs.version', 'tmux-chat.prefs.synced', 'tether.drafts']) {
    assert.notEqual(disk.getItem(name), null)
  }
  disk.setItem(prefsKey, JSON.stringify({ theme: 'light' })) // The older bundle still writes its cache.
  disk.setItem(pendingKey, JSON.stringify({ order: ['old bundle'] }))
  const other = prefsHarness(undefined, null, undefined, disk)
  await other.pull()
  assert.equal((await meta(disk)).browser, initial.browser)
  assert.equal((await stored(disk)).theme, 'dark')
  assert.deepEqual((await pendingEntries(disk)).order.value, ['legacy'])
})

test('r9 rule 9: quota refusal stays on this screen and out of IDB and POST until the record works', requiresIDB, async () => {
  const disk = storage()
  const batches = []
  const p = prefsHarness({ selected: '%1', theme: 'system' }, r9Server, changes => {
    batches.push(changes)
    return { prefs: changes, version: 2 }
  }, disk)
  const [, edit] = await p.pull()
  const write = disk.setItem
  disk.setItem = (key, value) => {
    if (key.startsWith(queuePrefix)) throw new DOMException('test quota', 'QuotaExceededError')
    write(key, value)
  }
  edit(() => ({ theme: 'dark', selected: '%2' }))
  await p.flush()
  assert.deepEqual(batches, [])
  assert.equal(p.render()[0].selected, '%2')
  assert.equal(p.render()[0].theme, 'dark')
  assert.equal((await stored(disk)).theme, 'system')
  assert.equal((await stored(disk)).selected, '%1')
  disk.setItem = write
  await p.flush()
  assert.deepEqual(batches, [{ theme: 'dark' }])
  assert.equal((await stored(disk)).selected, '%2')
})

test('r9 rule 9: one tab starts its transactions in request order', requiresIDB, async () => {
  const disk = storage()
  const p = prefsHarness(r9Base, r9Server, changes => ({ prefs: changes, version: 2 }), disk)
  const [, edit] = await p.pull()
  const start = disk.transactions.length
  edit(() => ({ theme: 'dark' }))
  const flushing = p.flush()
  await flushing
  const operations = disk.transactions.slice(start).filter(tx => tx.stores.includes('pending'))
  assert.deepEqual(operations.slice(0, 2).map(tx => tx.mode), ['readwrite', 'readonly'])
  assert.deepEqual(operations.slice(0, 2).map(tx => tx.outcome), ['complete', 'complete'])
})

test('test_equal_stamp_is_skipped', () => {
  const server = sharedPrefs({ theme: 'system' })
  const context = { browser: 'a', stamps: { theme: [10, 'tab'] } }
  server.post({ theme: 'dark' }, context)
  const reply = server.post({ theme: 'light' }, context)
  assert.deepEqual(reply.skipped, ['theme'])
  assert.equal(reply.prefs.theme, 'dark')
})

test('test_older_stamp_is_skipped_and_newer_applies', () => {
  const server = sharedPrefs({})
  const send = (value, at, tab) => server.post({ theme: value }, { browser: 'a', stamps: { theme: [at, tab] } })
  send('dark', 10, 'a')
  assert.deepEqual(send('light', 9, 'z').skipped, ['theme'])
  assert.equal(send('light', 10, 'b').prefs.theme, 'light')
  assert.deepEqual(send('dark', 10, 'a').skipped, ['theme'])
  assert.equal(send('system', 11, 'a').prefs.theme, 'system')
})

test('test_other_browser_and_undo_keep_stamps', () => {
  const server = sharedPrefs({})
  const send = (browser, at, order) => server.post({ order }, { browser, stamps: { order: [at, 'tab'] } })
  send('a', 10, ['a'])
  send('b', 1, ['b'])
  assert.deepEqual(send('a', 9, ['old']).prefs.order, ['b'])
  server.post({ order: ['undo'] })
  assert.deepEqual(send('a', 9, ['old']).skipped, ['order'])
  assert.deepEqual(server.get().prefs.order, ['undo'])
})

test('test_restart_keeps_stamps', () => {
  const server = sharedPrefs({})
  server.post({ theme: 'dark' }, { browser: 'a', stamps: { theme: [10, 'tab'] } })
  const { prefs, version } = server.get()
  const reopened = sharedPrefs(prefs, version, JSON.parse(JSON.stringify(server.stamps())))
  assert.deepEqual(reopened.post({ theme: 'light' }, { browser: 'a', stamps: { theme: [9, 'tab'] } }).skipped, ['theme'])
})

test('test_malformed_or_missing_context_is_unstamped', () => {
  const server = sharedPrefs({})
  for (const context of [{}, { browser: [] }, { stamps: { theme: [1, 'tab'] } },
    { browser: 'a', stamps: { theme: [false, 'tab'] } }, { browser: 'a', stamps: [] }]) {
    server.post({ theme: 'dark' }, { browser: 'a', stamps: { theme: [10, 'tab'] } })
    assert.equal(server.post({ theme: 'light' }, context).prefs.theme, 'light')
  }
})

test('test_33rd_browser_drops_the_oldest_stamp', () => {
  const server = sharedPrefs({})
  for (let i = 33; i > 0; i--) server.post({ theme: 'dark' }, { browser: 'b' + i, stamps: { theme: [i, 'tab'] } })
  assert.equal(Object.keys(server.stamps().theme).length, 32)
  assert.equal(server.stamps().theme.b1, undefined)
})

test('test_drafts_and_seen_keep_their_per_item_merge', () => {
  const server = sharedPrefs({})
  const send = (at, drafts, seen) => server.post({ drafts, seen },
    { browser: 'a', stamps: { drafts: [at, 'tab'], seen: [at, 'tab'] } })
  const entry = { text: 'new', at: 10 }
  send(12, { a: entry }, { a: 10 })
  const reply = send(1, { a: { text: 'old', at: 1 }, b: entry }, { a: 1, b: 10 })
  assert.deepEqual(reply.prefs, { drafts: { a: entry, b: entry }, seen: { a: 10, b: 10 } })
  assert.deepEqual(reply.skipped, [])
})

test('test_only_skipped_leaves_the_file_values_and_version_unchanged', () => {
  const server = sharedPrefs({})
  const context = { browser: 'a', stamps: { theme: [10, 'tab'] } }
  server.post({ theme: 'dark' }, context)
  const before = server.get()
  assert.deepEqual(server.post({ theme: 'light' }, context), { ...before, skipped: ['theme'] })
  assert.deepEqual(server.get(), before)
})

test('r9 rule 8: upgrade itself imports a record before the first readonly consumer', requiresIDB, async () => {
  const disk = storage()
  seedRecord(disk, 'migration', 'voiceOff', true)
  const reader = prefsHarness(undefined, null, undefined, disk, { reader: true })
  await reader.pull()
  assert.equal((await stored(disk)).voiceOff, true)
  assert.equal(disk.transactions.every(info => info.mode === 'readonly'), true)
})

test('r9 rule 4: two later conversations do not requeue an unchanged rejected draft', requiresIDB, async () => {
  const disk = storage()
  const server = sharedPrefs({ drafts: {} })
  const rejected = { text: 'x'.repeat(20_001), at: 10 }
  const second = { text: 'Second conversation', at: 11 }
  const third = { text: 'Third conversation', at: 12 }
  const posts = []
  const p = prefsHarness(undefined, server.get, (changes, context) => {
    posts.push(changes)
    if (changes.drafts?.a) throw new api.ApiError(400, 'Invalid preference: drafts.')
    return server.post(changes, context)
  }, disk)
  const [, edit] = await p.pull()
  edit(() => ({ drafts: { a: rejected } }))
  await p.flush()
  edit(prefs => ({ drafts: { ...prefs.drafts, b: second } }))
  await p.idle()
  edit(prefs => ({ drafts: { ...prefs.drafts, c: third } }))
  await p.flush()
  assert.deepEqual(posts.map(post => draftContents(post.drafts)), [{ b: second, c: third }])
  assert.equal((await pendingEntries(disk)).drafts.state, 'rejected')
  assert.deepEqual(draftContents((await stored(disk)).drafts), { a: rejected, b: second, c: third })
})

test('r9 store: a commit callback that throws still settles, and the next transaction runs', { ...requiresIDB, timeout: 10_000 }, async () => {
  const { createPrefsStore } = load('prefsStore', {}, { indexedDB: new IDBFactory(), console, DOMException })
  const store = createPrefsStore(() => ({ prefs: {}, pending: {}, meta: {} }))
  // A browser reports an error from an event handler and goes on. fake-indexeddb throws it from setImmediate instead.
  const reported = []
  const original = globalThis.setImmediate
  globalThis.setImmediate = (fn, ...args) => original(() => { try { fn(...args) } catch (error) { reported.push(error) } })
  try {
    const first = await store.run('readwrite', rows => { rows.prefs.theme = 'dark'; return 'first' }, () => {
      throw new Error('commit callback failed')
    }, true)
    assert.equal(first, 'first')
    const read = await store.run('readonly', rows => rows.prefs.theme, () => { throw new Error('read callback failed') })
    assert.equal(read, 'dark')
    assert.equal(await store.run('readonly', rows => rows.prefs.theme), 'dark')
  } finally {
    globalThis.setImmediate = original
  }
  assert.deepEqual(reported.map(error => (error.errors?.[0] ?? error).message), ['commit callback failed', 'read callback failed'])
  assert.equal(store.fallback, false)
})

for (const [key, original, edited] of [
  ['theme', 'light', 'dark'],
  ['sidePins', [], [{ pane: '%23', note: 'unsent note' }]],
]) {
  for (const noIDB of [false, true]) {
    test(`review new r9: fallback ${key} survives reload with IndexedDB ${noIDB ? 'still unavailable' : 'available'}`, requiresIDB, async () => {
      const tabs = storage({tabs: true})
      const diskA = tabs.tab()
      const server = sharedPrefs({[key]: original})
      const requests = []
      const post = (changes, context) => { requests.push(changes); return server.post(changes, context) }
      const a = prefsHarness({[key]: original}, server.get, post, diskA, {noIDB: true})
      const [, update] = await a.pull()
      update(() => ({[key]: edited}))
      await a.idle()
      assert.deepEqual(a.saved()[key], edited)
      assert.deepEqual(requests, [], 'the first page has not yet sent the edit')
      a.close()
      const diskB = tabs.tab()
      const [source] = Object.values(records(diskB))
      assert.equal(source.closed, true)
      assert.deepEqual(source.entries[key].value, edited)
      const b = prefsHarness(undefined, server.get, post, diskB, {noIDB})
      await b.pull()
      if (b.retryDelay() !== undefined) await b.flush()
      console.log({ key, noIDB, requests, value: plain(b.render()[0][key]), server: server.get().prefs[key],
        records: Object.keys(records(diskB)), pending: noIDB ? null : await pendingEntries(diskB) })
      assert.deepEqual({value: plain(b.render()[0][key]), server: server.get().prefs[key]}, {value: edited, server: edited})
    })
  }
}

for (const [first, second, valid] of [
  ['a', 'b', 'c'],
  ['%2:old', '%2:new', '%3:thread'],
]) {
  test(`review new r9: consecutive rejected drafts never rejoin the next valid draft (${first})`, requiresIDB, async () => {
    const server = sharedPrefs({drafts:{}})
    const draftsSent = []
    const post = (changes, context) => {
      draftsSent.push(Object.keys(changes.drafts ?? {}).sort())
      if (Object.values(changes.drafts ?? {}).some(d => d.text.length > 20_000)) {
        throw new api.ApiError(400, 'Invalid preference: drafts.')
      }
      return server.post(changes, context)
    }
    const a = prefsHarness(undefined, server.get, post)
    const [, update] = await a.pull()
    for (const [id, text, at] of [[first, 'x'.repeat(20_001), 1], [second, 'y'.repeat(20_001), 2], [valid, 'valid draft', 3]]) {
      update(p => ({drafts: {...p.drafts,[id]: {text, at}}}))
      await a.flush()
      await a.idle()
    }
    console.log({ draftsSent, server: server.get().prefs.drafts })
    assert.deepEqual(draftsSent, [[valid]])
    assert.deepEqual(Object.keys((await pendingEntries(a.localStorage)).drafts.refused), [first, second])
    assert.equal(server.get().prefs.drafts[valid]?.text, 'valid draft')
  })
}

for (const second of ['new edit', '']) {
  test(`review new r9: an already saved equal-time draft does not beat the newer stamp (${second || 'clear'})`, requiresIDB, async () => {
    const tabs = storage({tabs:true,lag:true})
    const before = {text:'initial', at:Date.now()/1000 - 1}
    const server = sharedPrefs({drafts:{chat: before}})
    const ad = tabs.tab()
    const bd = tabs.tab()
    const a = prefsHarness(undefined, server.get, server.post, ad, {now:()=>100})
    const b = prefsHarness(undefined, server.get, server.post, bd, {now:()=>101})
    const [, editA] = await a.pull()
    const [, editB] = await b.pull()
    const release = bd.holdDelivery()
    const releaseBroadcast = bd.holdBroadcast()
    // Both editors started from the same saved draft; production editDraft increments that draft time
    // by 1 ms. Fixed equal times also model two writes placed in the same millisecond.
    const at = Date.now() / 1000
    editA(() => ({drafts: {chat: {text:'earlier',at}}}))
    await a.flush()
    await a.idle()
    assert.equal(server.get().prefs.drafts.chat.text, 'earlier')
    assert.deepEqual(plain(b.render()[0].drafts.chat), before)
    editB(() => ({drafts: {chat: {text:second,at}}}))
    await b.flush()
    release()
    releaseBroadcast()
    await b.idle()
    await a.pull()
    console.log({ local: (await stored(ad)).drafts.chat, server: server.get().prefs.drafts.chat, pending:(await pendingEntries(ad)).drafts })
    assert.equal(server.get().prefs.drafts.chat.text, second, 'the winner must also sync to the server')
  })
}

for (const winningText of ['winning draft', '']) {
  test(`review new r9: a different conversation cannot restore a stale equal-time draft (${winningText || 'clear'})`, requiresIDB, async () => {
    const tabs = storage({ tabs: true, lag: true })
    const at = Date.now() / 1000
    const original = { chat: { text: 'original', at: at - 1 } }
    const server = sharedPrefs({ drafts: original })
    const aDisk = tabs.tab()
    const bDisk = tabs.tab()
    let aClock = 100
    const a = prefsHarness(undefined, server.get, server.post, aDisk, { now: () => aClock })
    const b = prefsHarness(undefined, server.get, server.post, bDisk, { now: () => 101 })
    const [, updateA] = await a.pull()
    const [, updateB] = await b.pull()
    const aStorage = aDisk.holdDelivery()
    const aBroadcast = aDisk.holdBroadcast()
    const bStorage = bDisk.holdDelivery()
    const bBroadcast = bDisk.holdBroadcast()
    updateA(() => ({ drafts: { chat: { text: 'stale edit', at } } }))
    await a.idle()
    updateB(() => ({ drafts: { chat: { text: winningText, at } } }))
    await a.idle()
    assert.equal((await stored(aDisk)).drafts.chat.text, winningText)
    assert.equal(a.render()[0].drafts.chat.text, 'stale edit')
    aClock = 102
    updateA(prefs => ({ drafts: { ...prefs.drafts, other: { text: 'independent edit', at: at + 1 } } }))
    await a.idle()
    const local = (await stored(aDisk)).drafts
    console.log({ afterSecondConversation: local.chat.text, other: local.other.text, wanted: winningText })
    aStorage()
    aBroadcast()
    bStorage()
    bBroadcast()
    await a.idle()
    assert.equal(local.chat.text, winningText)
  })
}

test('r10 neighbor: confirmed IndexedDB edits stay settled with open and sealed record copies', requiresIDB, async () => {
  const tabs = storage({ tabs: true })
  const disk = tabs.tab()
  const server = sharedPrefs({ theme: 'light' })
  const first = prefsHarness(undefined, server.get, server.post, disk)
  const [, edit] = await first.pull()
  edit(() => ({ theme: 'dark' }))
  await first.flush()
  const [at, tab] = (await stamps(disk)).theme
  assert.equal((await pendingEntries(disk)).theme, undefined)
  first.close()

  const next = tabs.tab()
  const entries = { theme: { value: 'dark', state: 'queued', at, tab } }
  const open = r8Record(next, 'open', entries)
  const sealed = r8Record(next, 'sealed', entries, { closed: true })
  const posts = []
  const page = prefsHarness(undefined, server.get, changes => posts.push(changes), next)
  await page.pull()
  assert.deepEqual(posts, [])
  assert.equal(page.render()[0].theme, 'dark')
  assert.equal(next.getItem(sealed), null)
  assert.ok(next.getItem(open))
})

test('r10 neighbor: fallback adopts sealed refusals without posting them', async () => {
  const tabs = storage({ tabs: true })
  const firstDisk = tabs.tab()
  const server = { prefs: { sidePins: [], drafts: {} }, version: 1 }
  const sidePins = [{ pane: '%17', note: 'refused pin' }]
  const draft = { text: 'refused draft', at: 10 }
  const first = prefsHarness(undefined, server, changes => {
    const [key] = Object.keys(changes)
    throw new api.ApiError(400, 'Invalid preference: ' + key + '.')
  }, firstDisk, { noIDB: true })
  const [, edit] = await first.pull()
  edit(() => ({ sidePins }))
  await first.flush()
  edit(() => ({ drafts: { chat: draft } }))
  await first.flush()
  first.close()

  const next = tabs.tab()
  const [sealed] = Object.keys(records(next))
  assert.ok(records(next)[sealed].closed)
  const posts = []
  const second = prefsHarness(undefined, server, changes => posts.push(changes), next, { noIDB: true })
  await second.pull()
  await second.flush()
  assert.deepEqual(plain(second.render()[0].sidePins), sidePins)
  assert.equal(second.render()[0].drafts.chat.text, draft.text)
  assert.deepEqual(posts, [])
  assert.equal(next.getItem(sealed), null)
  const [adopted] = Object.values(records(next))
  assert.equal(adopted.entries.sidePins.state, 'rejected')
  assert.equal(adopted.entries.drafts.state, 'rejected')
  assert.equal(adopted.entries.drafts.refused.chat.text, draft.text)
})

for (const noIDB of [false, true]) {
  test(`r10 neighbor: correcting a refused draft sends only that conversation and keeps the other after reload (fallback ${noIDB})`,
    noIDB ? {} : requiresIDB, async () => {
      const tabs = storage({ tabs: true })
      const disk = tabs.tab()
      const server = sharedPrefs({ drafts: {} })
      const posts = []
      const post = (changes, context) => {
        posts.push(Object.keys(changes.drafts ?? {}))
        if (Object.values(changes.drafts ?? {}).some(draft => draft.text === 'invalid')) {
          throw new api.ApiError(400, 'Invalid preference: drafts.')
        }
        return server.post(changes, context)
      }
      const page = prefsHarness(undefined, server.get, post, disk, { noIDB })
      const [, edit] = await page.pull()
      for (const [id, text, at] of [['a', 'invalid', 10], ['b', 'invalid', 11], ['a', 'valid', 12]]) {
        edit(prefs => ({ drafts: { ...prefs.drafts, [id]: { text, at } } }))
        await page.flush()
      }
      assert.deepEqual(posts, [['a'], ['b'], ['a']])
      assert.equal(server.get().prefs.drafts.a.text, 'valid')
      page.close()

      const next = tabs.tab()
      const reloaded = prefsHarness(undefined, server.get, post, next, { noIDB })
      await reloaded.pull()
      await reloaded.flush()
      assert.equal(reloaded.render()[0].drafts.b.text, 'invalid')
      const pending = noIDB ? Object.values(records(next)).find(record => !record.closed).entries.drafts :
        (await pendingEntries(next)).drafts
      assert.deepEqual(Object.keys(pending.refused), ['b'])
      assert.deepEqual(posts, [['a'], ['b'], ['a']])
    })
}

for (const [aByte, bByte] of [[1, 2], [2, 1]]) {
  test(`r10 neighbor: draft milliseconds beat tab id order (${aByte}, ${bByte})`, requiresIDB, async () => {
    const tabs = storage({ tabs: true, lag: true })
    const at = Date.now() / 1000
    const server = sharedPrefs({ drafts: { chat: { text: 'original', at: at - 1 } } })
    const aDisk = tabs.tab()
    const bDisk = tabs.tab()
    let aClock = 100
    const a = prefsHarness(undefined, server.get, server.post, aDisk, { now: () => aClock, tabByte: aByte })
    const b = prefsHarness(undefined, server.get, server.post, bDisk, { now: () => 101, tabByte: bByte })
    const [, editA] = await a.pull()
    const [, editB] = await b.pull()
    const release = [aDisk.holdDelivery(), aDisk.holdBroadcast(), bDisk.holdDelivery(), bDisk.holdBroadcast()]
    try {
      editA(() => ({ drafts: { chat: { text: 'earlier', at } } }))
      await a.idle()
      editB(() => ({ drafts: { chat: { text: 'later', at } } }))
      await b.idle()
      assert.equal(a.render()[0].drafts.chat.text, 'earlier')
      aClock = 102
      editA(prefs => ({ drafts: { ...prefs.drafts, other: { text: 'independent', at: at + 1 } } }))
      await a.idle()
      const { chat, other } = (await stored(aDisk)).drafts
      assert.deepEqual(chat, { text: 'later', at, stamp: [101, ('0' + bByte).repeat(16)] })
      assert.equal(other.text, 'independent')
    } finally {
      release.forEach(resume => resume())
      await a.idle()
    }
  })
}

test('r10 neighbor: an old server must echo the edit before the client drops it', async () => {
  const posts = []
  const at = 10
  const server = { prefs: { drafts: { chat: { text: 'old copy', at } } }, version: 1 }
  const disk = storage()
  const page = prefsHarness(undefined, server, changes => {
    posts.push(changes.drafts.chat)
    if (posts.length === 1) return { ...server, version: 2 }
    return { prefs: { drafts: { chat: { text: changes.drafts.chat.text, at } } }, version: 3 }
  }, disk)
  const [, edit] = await page.pull()
  edit(() => ({ drafts: { chat: { text: 'my edit', at } } }))
  await page.flush()
  assert.equal(page.render()[0].drafts.chat.text, 'my edit')
  assert.equal(page.retryDelay(), 2000)
  assert.equal(JSON.parse(await page.queued()).drafts.chat.text, 'my edit')
  await page.flush()
  assert.equal(await page.queued(), null)
  await page.flush()
  assert.equal(posts.length, 2)
  assert.deepEqual(posts[1], posts[0])
})

test('r10 neighbor: a newer fallback edit in another conversation keeps the sealed refusal', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ drafts: {} })
  const posts = []
  const post = (changes, context) => {
    posts.push(Object.keys(changes.drafts))
    if (changes.drafts.refused) throw new api.ApiError(400, 'Invalid preference: drafts.')
    return server.post(changes, context)
  }
  const first = prefsHarness(undefined, server.get, post, tabs.tab(), { noIDB: true, now: () => 100 })
  const [, editFirst] = await first.pull()
  editFirst(() => ({ drafts: { refused: { text: 'kept locally', at: 10 } } }))
  await first.flush()

  const nextDisk = tabs.tab()
  const second = prefsHarness(undefined, server.get, post, nextDisk, { noIDB: true, now: () => 101 })
  const [, editSecond] = await second.pull()
  editSecond(prefs => ({ drafts: { ...prefs.drafts, good: { text: 'saved', at: 11 } } }))
  await second.flush()
  first.close()
  await second.pull()
  assert.deepEqual(posts, [['refused'], ['good']])
  second.close()

  const reloaded = prefsHarness(undefined, server.get, post, tabs.tab(), { noIDB: true })
  await reloaded.pull()
  await reloaded.flush()
  const [own] = Object.values(reloaded.records())
  assert.equal(own.entries.drafts.refused.refused.text, 'kept locally')
  assert.equal(reloaded.render()[0].drafts.refused.text, 'kept locally')
  assert.deepEqual(posts, [['refused'], ['good']])
})

test('r10 neighbor: a live fallback record overlays an equal cache stamp until its owner sends it', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ theme: 'light' })
  const first = prefsHarness(undefined, server.get, server.post, tabs.tab(), { noIDB: true })
  const [, edit] = await first.pull()
  edit(() => ({ theme: 'dark' }))
  await first.idle()

  const second = prefsHarness(undefined, server.get, () => assert.fail('only the owner may send'), tabs.tab(), { noIDB: true })
  await second.pull()
  await second.flush()
  assert.equal(second.render()[0].theme, 'dark')
  assert.equal(server.get().prefs.theme, 'light')
  assert.equal(Object.values(second.records())[0].closed, false)
  await first.flush()
  assert.equal(server.get().prefs.theme, 'dark')
})

test('r10 neighbor: a pruned typed draft keeps its local text, a pruned clear leaves', async () => {
  const posts = []
  const tabs = storage({ tabs: true })
  const get = () => ({ prefs: { drafts: {} }, version: 1 + posts.length })
  const post = changes => {
    posts.push(Object.keys(changes.drafts ?? {}))
    return get()
  }
  const page = prefsHarness(undefined, get, post, tabs.tab())
  const peer = prefsHarness(undefined, get, post, tabs.tab())
  const [, edit] = await page.pull()
  await peer.pull()
  const at = Date.now() / 1000
  edit(() => ({ drafts: { typed: { text: 'keep me', at }, cleared: { text: '', at } } }))
  await page.flush()
  assert.deepEqual(posts, [['typed', 'cleared']])
  assert.equal(await page.queued(), null)
  const drafts = page.render()[0].drafts
  assert.equal(drafts.typed.text, 'keep me')
  assert.equal(drafts.cleared, undefined)
  // Neither tab sends the pruned draft again on its own.
  await page.idle()
  await page.flush()
  await peer.flush()
  assert.deepEqual(posts, [['typed', 'cleared']])
  // Past the server cap, each pull sends the kept text once; it does not bounce between tabs.
  await peer.pull()
  await peer.flush()
  await page.flush()
  assert.deepEqual(posts, [['typed', 'cleared'], ['typed']])
  await page.pull()
  await page.flush()
  await peer.flush()
  assert.deepEqual(posts, [['typed', 'cleared'], ['typed'], ['typed']])
  assert.equal(peer.render()[0].drafts.typed.text, 'keep me')
})

for (const rejectedLate of [false, true]) {
  test(`r10 review: a valid draft from another tab survives a mixed batch (${rejectedLate ? 'invalid last' : 'invalid first'})`, requiresIDB, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({ drafts: {} })
    const attempts = []
    const post = (changes, context) => {
      const drafts = changes.drafts ?? {}
      attempts.push(Object.keys(drafts))
      if (Object.values(drafts).some(draft => draft.text.length > 20_000)) {
        throw new api.ApiError(400, 'Invalid preference: drafts.')
      }
      return server.post(changes, context)
    }
    const good = prefsHarness(undefined, server.get, post, tabs.tab())
    const bad = prefsHarness(undefined, server.get, post, tabs.tab())
    const [, editGood] = await good.pull()
    const [, editBad] = await bad.pull()
    const at = Date.now() / 1000
    const goodEdit = () => editGood(p => ({ drafts: { ...p.drafts, good: { text: 'valid edit', at } } }))
    const badEdit = () => editBad(p => ({ drafts: { ...p.drafts, bad: { text: 'X'.repeat(20_001), at } } }))
    for (const edit of rejectedLate ? [goodEdit, badEdit] : [badEdit, goodEdit]) {
      edit()
      await tabs.idle()
    }
    await good.flush()
    await bad.flush()
    await tabs.idle()
    await good.pull()
    await good.flush()
    const pending = await pendingEntries(good.localStorage)
    console.log({ attempts, server: server.get().prefs.drafts,
      validLocally: good.render()[0].drafts.good?.text, refused: Object.keys(pending.drafts?.refused ?? {}) })
    assert.equal(server.get().prefs.drafts.good?.text, 'valid edit')
  })
}

for (const clear of [false, true]) {
  test(`r10 review: adoption preserves an older unsent fallback draft (${clear ? 'clear' : 'text'})`, async () => {
    const tabs = storage({ tabs: true, lag: true })
    const at = Date.now()/1000
    const server = sharedPrefs({ drafts: { old: { text: 'server original', at: at - 1 } } })
    const olderDisk = tabs.tab()
    const newerDisk = tabs.tab()
    const older = prefsHarness(undefined, server.get, server.post, olderDisk, { noIDB: true, now: () => 100 })
    const newer = prefsHarness(undefined, server.get, server.post, newerDisk, { noIDB: true, now: () => 101 })
    const [, editOlder] = await older.pull()
    const [, editNewer] = await newer.pull()
    const resumeStorage = newerDisk.holdDelivery()
    const resumeBroadcast = newerDisk.holdBroadcast()
    const txt = clear ? '' : 'unsent edit'
    editOlder(p => ({ drafts: { ...p.drafts, old: { text: txt, at } } }))
    await tabs.idle()
    editNewer(p => ({ drafts: { ...p.drafts, other: { text: 'independent', at } } }))
    await newer.flush()
    assert.equal(server.get().prefs.drafts.other.text, 'independent')
    older.close()
    resumeStorage()
    resumeBroadcast()
    await newer.pull()
    await newer.flush()
    await newer.pull()
    await newer.flush()
    const reloaded = prefsHarness(undefined, server.get, server.post, tabs.tab(), { noIDB: true })
    await reloaded.pull()
    await reloaded.flush()
    console.log({ clear, server: server.get().prefs.drafts, rendered: reloaded.render()[0].drafts,
      records: Object.keys(reloaded.records()) })
    assert.equal(server.get().prefs.drafts.old.text, txt)
  })
}

for (const [key, before, edit] of [
  ['theme', 'light', 'dark'],
  ['sidePins', [], [{ pane: '%70', note: 'unsent before termination' }]],
]) {
  test(`r10 review: an unsealed ${key} edit syncs on the next fallback mount`, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({ [key]: before })
    const disk = tabs.tab()
    const page = prefsHarness(undefined, server.get, server.post, disk, { noIDB: true })
    const [, update] = await page.pull()
    update(() => ({ [key]: edit }))
    await page.idle()
    page.crash()
    const next = prefsHarness(undefined, server.get, server.post, tabs.tab(), { noIDB: true })
    await next.pull()
    await next.flush()
    await next.pull()
    await next.flush()
    const [record] = Object.values(next.records())
    console.log({ key, local: next.render()[0][key], server: server.get().prefs[key], closed: record?.closed })
    assert.deepEqual(server.get().prefs[key], edit)
  })
}

test('r10 review: adoption preserves an older unsent fallback seen mark on another pane', async () => {
  const tabs = storage({ tabs: true, lag: true })
  const server = sharedPrefs({ seen: {} })
  const olderDisk = tabs.tab()
  const newerDisk = tabs.tab()
  const older = prefsHarness(undefined, server.get, server.post, olderDisk, { noIDB: true, now: () => 100 })
  const newer = prefsHarness(undefined, server.get, server.post, newerDisk, { noIDB: true, now: () => 101 })
  const [, markOlder] = await older.pull()
  const [, markNewer] = await newer.pull()
  const resumeStorage = newerDisk.holdDelivery()
  const resumeBroadcast = newerDisk.holdBroadcast()
  markOlder(p => ({ seen: { ...p.seen, '%1': 100 } }))
  await tabs.idle()
  markNewer(p => ({ seen: { ...p.seen, '%2': 101 } }))
  await newer.flush()
  older.close()
  resumeStorage()
  resumeBroadcast()
  await newer.pull()
  await newer.flush()
  const reloaded = prefsHarness(undefined, server.get, server.post, tabs.tab(), { noIDB: true })
  await reloaded.pull()
  await reloaded.flush()
  console.log({ seen: server.get().prefs.seen, records: Object.keys(reloaded.records()) })
  assert.deepEqual(server.get().prefs.seen, { '%1': 100, '%2': 101 })
})

test('r11 F1: IndexedDB queues the other pane from an older sealed seen record', requiresIDB, async () => {
  const disk = storage()
  const server = sharedPrefs({ seen: {} })
  const page = prefsHarness(undefined, server.get, server.post, disk)
  const [, update] = await page.pull()
  update(() => ({ seen: { A: 100 } }))
  await page.idle()
  await writeIDB(disk, 'prefs', { seen: { at: 10, tab: 'earlier', value: { A: 100 } } })
  const [source] = seedRecord(disk, 'older', 'seen', { B: 90 }, { closed: true })
  const remove = disk.removeItem
  disk.removeItem = key => {
    if (key === source) {
      const transaction = disk.transactions.findLast(tx => tx.mode === 'readwrite')
      assert.equal(transaction.outcome, 'complete', 'remove only after the merged queue is durable')
    }
    remove(key)
  }
  await page.pull()
  await page.flush()
  assert.deepEqual(server.get().prefs.seen, { A: 100, B: 90 })
  assert.equal(disk.getItem(source), null)
})

test('r11 F1: a newer fallback edit made first does not cover an older clear of another conversation', async () => {
  const tabs = storage({ tabs: true, lag: true })
  const at = Date.now() / 1000
  const server = sharedPrefs({ drafts: { cleared: { text: 'server text', at: at - 1 } } })
  const olderDisk = tabs.tab()
  const newerDisk = tabs.tab()
  const older = prefsHarness(undefined, server.get, server.post, olderDisk, { noIDB: true, now: () => 100 })
  const newer = prefsHarness(undefined, server.get, server.post, newerDisk, { noIDB: true, now: () => 101 })
  const [, clear] = await older.pull()
  const [, edit] = await newer.pull()
  const deliver = olderDisk.holdDelivery()
  const broadcast = olderDisk.holdBroadcast()
  edit(p => ({ drafts: { ...p.drafts, other: { text: 'newer edit', at } } }))
  await newer.flush()
  clear(p => ({ drafts: { ...p.drafts, cleared: { text: '', at } } }))
  older.close()
  deliver()
  broadcast()
  await tabs.idle()
  await newer.pull()
  await newer.flush()
  const reloaded = prefsHarness(undefined, server.get, server.post, tabs.tab(), { noIDB: true })
  await reloaded.pull()
  assert.deepEqual(draftContents(server.get().prefs.drafts), {
    cleared: { text: '', at }, other: { text: 'newer edit', at },
  })
  assert.deepEqual(plain(reloaded.render()[0].drafts), server.get().prefs.drafts)
})

test('r11 F1: a successful seen POST leaves a pane merged during that POST pending at the same stamp', requiresIDB, async () => {
  const tabs = storage()
  const server = sharedPrefs({ seen: {} })
  const answer = Promise.withResolvers()
  const started = Promise.withResolvers()
  const batches = []
  const page = prefsHarness(undefined, server.get, async (changes, context) => {
    batches.push(changes)
    if (batches.length === 1) {
      started.resolve()
      await answer.promise
    }
    return server.post(changes, context)
  }, tabs)
  const [, update] = await page.pull()
  update(() => ({ seen: { A: 100 } }))
  const saving = page.flush()
  await started.promise
  const before = (await pendingEntries(tabs)).seen
  seedRecord(tabs, 'older', 'seen', { B: 90 }, { closed: true })
  const peer = prefsHarness(undefined, server.get, offline, tabs)
  await peer.pull()
  const merged = (await pendingEntries(tabs)).seen
  answer.resolve()
  await saving
  assert.deepEqual([merged.at, merged.tab], [before.at, before.tab])
  assert.deepEqual(merged.value, { A: 100, B: 90 })
  assert.equal((await pendingEntries(tabs)).seen?.value.B, 90)
  await page.flush()
  assert.equal(batches[1]?.seen.B, 90)
  assert.deepEqual(server.get().prefs.seen, { A: 100, B: 90 })
})

test('r11 F1 guard: newer cached theme covers an older sealed theme', async () => {
  const disk = storage()
  const server = sharedPrefs({ theme: 'dark' })
  disk.setItem(prefsKey, JSON.stringify({ theme: 'dark', _at: { theme: [50, 'newer'] } }))
  const [source] = seedRecord(disk, 'older', 'theme', 'light', { closed: true })
  const posts = []
  const page = prefsHarness(undefined, server.get, (changes, context) => {
    posts.push(changes)
    return server.post(changes, context)
  }, disk, { noIDB: true })
  await page.pull()
  await page.flush()
  assert.deepEqual(posts, [])
  assert.equal(disk.getItem(source), null)
})

test('r11 F2: 20000 emoji are sendable and 20001 are refused locally beside another valid draft', async () => {
  const at = Date.now() / 1000
  const exact = '😀'.repeat(20_000)
  const server = sharedPrefs({ drafts: {} })
  const posts = []
  const page = prefsHarness(undefined, server.get, (changes, context) => {
    posts.push(Object.keys(changes.drafts).sort())
    if (Object.hasOwn(changes.drafts, 'tooLong')) throw new api.ApiError(400, 'Invalid preference: drafts.')
    return server.post(changes, context)
  })
  const [, update] = await page.pull()
  update(() => ({ drafts: {
    exact: { text: exact, at }, tooLong: { text: exact + '😀', at }, short: { text: 'valid', at },
  } }))
  const attempted = plain(page.render()[0].drafts.tooLong)
  await page.flush()
  assert.deepEqual(posts, [['exact', 'short']])
  assert.equal(server.get().prefs.drafts.exact.text, exact)
  assert.equal(server.get().prefs.drafts.short.text, 'valid')
  const refused = (await page.rejectedEntries()).drafts?.refused
  assert.deepEqual(refused, { tooLong: attempted })
})

for (const [name, invalid, remaining] of [
  ['named id', { drafts: ['bad'] }, ['good']],
  ['old server without ids', undefined, []],
  ['empty id list', { drafts: [] }, []],
  ['only unknown ids', { drafts: ['not-sent'] }, []],
]) {
  test(`r11 F2: 400 from ${name} settles exactly the appropriate sent drafts and retains theme`, async () => {
    const drafts = { good: { text: 'good', at: 41 }, bad: { text: 'bad', at: 42 } }
    const server = sharedPrefs({ drafts: {}, theme: 'light' })
    const posts = []
    const page = prefsHarness(undefined, server.get, (changes, context) => {
      posts.push(changes)
      if (posts.length === 1) throw new api.ApiError(400, 'Invalid preference: drafts.', false, false, undefined, undefined, false, invalid)
      return server.post(changes, context)
    })
    const [, update] = await page.pull()
    update(() => ({ drafts, theme: 'dark' }))
    const sent = plain(page.render()[0].drafts)
    await page.flush()
    await page.flush()
    assert.deepEqual(posts.map(changes => Object.keys(changes.drafts ?? {}).sort()), [['bad', 'good'], remaining])
    assert.equal(server.get().prefs.theme, 'dark')
    assert.deepEqual(server.get().prefs.drafts, Object.fromEntries(remaining.map(id => [id, sent[id]])))
    assert.deepEqual((await page.rejectedEntries()).drafts?.refused,
      Object.fromEntries(Object.keys(sent).filter(id => !remaining.includes(id)).map(id => [id, sent[id]])))
  })
}

test('r11 F2: a late named 400 never refuses a newer edit and retries the other sent conversation', async () => {
  const answer = Promise.withResolvers()
  const started = Promise.withResolvers()
  const server = sharedPrefs({ drafts: {} })
  const posts = []
  const page = prefsHarness(undefined, server.get, async (changes, context) => {
    posts.push(changes)
    if (posts.length === 1) {
      started.resolve()
      await answer.promise
      throw new api.ApiError(400, 'Invalid preference: drafts.', false, false, undefined, undefined, false, { drafts: ['x'] })
    }
    return server.post(changes, context)
  })
  const [, update] = await page.pull()
  update(() => ({ drafts: { x: { text: 'old', at: 10 }, y: { text: 'independent', at: 10 } } }))
  const saving = page.flush()
  await started.promise
  update(p => ({ drafts: { ...p.drafts, x: { text: 'new', at: 11 } } }))
  answer.resolve()
  await saving
  await page.flush()
  assert.deepEqual(draftContents(server.get().prefs.drafts), {
    x: { text: 'new', at: 11 }, y: { text: 'independent', at: 10 },
  })
  assert.equal((await page.rejectedEntries()).drafts, undefined)
})

test('r11 F2: four valid 20000-emoji drafts split by the UTF-8 size of the entire request', async () => {
  const server = sharedPrefs({ drafts: {}, pinned: [] })
  const sizes = []
  const page = prefsHarness(undefined, server.get, (changes, context) => {
    const size = Buffer.byteLength(JSON.stringify({ changes, ...context }))
    sizes.push(size)
    if (size > 262_144) throw new api.ApiError(413, 'Request too large.')
    return server.post(changes, context)
  })
  const [, update] = await page.pull()
  const text = '😀'.repeat(20_000)
  const drafts = Object.fromEntries(['a', 'b', 'c', 'd'].map(id => [id, { text, at: 42 }]))
  // Three drafts are just under the budget alone. The other key makes the third draft cross it.
  update(() => ({ drafts, pinned: ['p'.repeat(6_000)] }))
  await page.flush()
  await page.flush()
  assert.equal(sizes.length, 2)
  assert.ok(sizes.every(size => size <= 240 * 1024), sizes)
  assert.deepEqual(draftContents(server.get().prefs.drafts), drafts)
  assert.equal((await page.rejectedEntries()).drafts, undefined)
})

// Review round 11: grouping never pushes a request over the body limit. A key or a draft joins a request only
// when the whole body still fits, so a 413 never refuses items that each fit alone.
function sizedPost(server) {
  const requests = []
  const post = (changes, context) => {
    const size = Buffer.byteLength(JSON.stringify({ changes, ...context }))
    requests.push({ size, keys: Object.keys(changes).sort().map(key =>
      key === 'drafts' ? 'drafts:' + Object.keys(changes.drafts).sort().join(',') : key) })
    if (size > 262_144) throw new api.ApiError(413, 'Request is too large.')
    return server.post(changes, context)
  }
  return { requests, post }
}

const archivedTabsOf = count => {
  const dir = '/srv/demos/' + ('folder/' + 'p'.repeat(215) + '/').repeat(4)
  return Object.fromEntries(Array.from({ length: count }, (_, i) =>
    ['%' + (i + 1), { thread: '12345678-1234-1234-1234-123456789abc', dir }]))
}

for (const archivedCount of [190, 200]) {
  test(`r11 review: settings with ${archivedCount} archived tabs go first and the draft that does not fit beside them waits`, async () => {
    const server = sharedPrefs({ archivedTabs: {}, drafts: {}, theme: 'light' })
    const { requests, post } = sizedPost(server)
    const page = prefsHarness(undefined, server.get, post)
    const [, update] = await page.pull()
    const archivedTabs = archivedTabsOf(archivedCount)
    const draft = { text: '😀'.repeat(20_000), at: 42 }
    update(() => ({ archivedTabs, drafts: { chat: draft }, theme: 'dark' }))
    await page.flush()
    // The page schedules the draft's own request; nobody has to edit again.
    assert.equal(page.retryDelay(), 2000)
    await page.flush()
    assert.deepEqual(requests.map(request => request.keys), [['archivedTabs', 'theme'], ['drafts:chat']])
    assert.ok(requests.every(request => request.size <= 240 * 1024), JSON.stringify(requests))
    const stored = server.get().prefs
    assert.deepEqual(draftContents(stored.drafts), { chat: draft })
    assert.equal(Object.keys(stored.archivedTabs).length, archivedCount)
    assert.equal(stored.theme, 'dark')
    assert.deepEqual(await page.rejectedEntries(), {})
  })
}

test('r11 review: a large pinned list goes with the draft that fits; the large draft goes next', async () => {
  const server = sharedPrefs({ drafts: {}, pinned: [] })
  const { requests, post } = sizedPost(server)
  const page = prefsHarness(undefined, server.get, post)
  const [, update] = await page.pull()
  const drafts = { a: { text: '😀'.repeat(20_000), at: 42 }, b: { text: 'short', at: 43 } }
  // The pinned list fits alone. With draft a (80 KB) the body is over the server limit.
  update(() => ({ drafts, pinned: ['p'.repeat(200_000)] }))
  await page.flush()
  await page.flush()
  assert.deepEqual(requests.map(request => request.keys), [['drafts:b', 'pinned'], ['drafts:a']])
  assert.ok(requests.every(request => request.size <= 240 * 1024), JSON.stringify(requests))
  assert.deepEqual(draftContents(server.get().prefs.drafts), drafts)
  assert.equal(server.get().prefs.pinned[0].length, 200_000)
  assert.deepEqual(await page.rejectedEntries(), {})
})

test('r11 review: two settings that each fit alone go in separate requests', async () => {
  const server = sharedPrefs({ archivedTabs: {}, pinned: [] })
  const { requests, post } = sizedPost(server)
  const page = prefsHarness(undefined, server.get, post)
  const [, update] = await page.pull()
  const archivedTabs = archivedTabsOf(150)
  const pinned = ['p'.repeat(150_000)]
  update(() => ({ archivedTabs, pinned }))
  await page.flush()
  assert.equal(page.retryDelay(), 2000)
  await page.flush()
  assert.deepEqual(requests.map(request => request.keys), [['pinned'], ['archivedTabs']])
  assert.ok(requests.every(request => request.size <= 240 * 1024), JSON.stringify(requests))
  assert.deepEqual(server.get().prefs.pinned, pinned)
  assert.equal(Object.keys(server.get().prefs.archivedTabs).length, 150)
  assert.deepEqual(await page.rejectedEntries(), {})
})

test('r11 review: a setting over the limit by itself goes alone; its 413 refuses only that setting', async () => {
  const server = sharedPrefs({ drafts: {}, pinned: [], theme: 'light' })
  const { requests, post } = sizedPost(server)
  const page = prefsHarness(undefined, server.get, post)
  const [, update] = await page.pull()
  const draft = { text: 'keep me', at: 42 }
  update(() => ({ drafts: { chat: draft }, pinned: ['p'.repeat(300_000)], theme: 'dark' }))
  await page.flush()
  await page.flush()
  assert.deepEqual(requests.map(request => request.keys), [['drafts:chat', 'theme'], ['pinned']])
  assert.ok(requests[0].size <= 240 * 1024 && requests[1].size > 262_144, JSON.stringify(requests))
  assert.equal(server.get().prefs.theme, 'dark')
  assert.deepEqual(draftContents(server.get().prefs.drafts), { chat: draft })
  assert.deepEqual(Object.keys(await page.rejectedEntries()), ['pinned'])
  assert.deepEqual(server.get().prefs.pinned, [])
})

test('r11 review guard: a lone draft at the size limit goes in one request', async () => {
  const server = sharedPrefs({ drafts: {} })
  const { requests, post } = sizedPost(server)
  const page = prefsHarness(undefined, server.get, post)
  const [, update] = await page.pull()
  // Control characters are JSON-escaped to six bytes each: the largest valid draft body.
  const drafts = { chat: { text: '\u0001'.repeat(20_000), at: 42 } }
  update(() => ({ drafts }))
  await page.flush()
  assert.deepEqual(requests.map(request => request.keys), [['drafts:chat']])
  assert.deepEqual(draftContents(server.get().prefs.drafts), drafts)
})

test('r11 F2: the HTTP error carries only a valid map of string arrays', async () => {
  let invalid
  const client = load('api', { './zone': zone }, {
    AbortSignal, CustomEvent, window: { dispatchEvent() {} },
    fetch: async () => new Response(JSON.stringify({ error: 'Invalid preference: drafts.', invalid }), { status: 400 }),
  })
  for (const [body, expected] of [
    [{ drafts: ['bad'] }, { drafts: ['bad'] }],
    [{ drafts: [] }, { drafts: [] }],
    [['bad'], undefined],
    [{ drafts: [1] }, undefined],
    [{ drafts: ['bad'], theme: 'dark' }, undefined],
  ]) {
    invalid = body
    await assert.rejects(client.request('prefs', { changes: {} }), error => {
      assert.equal(error.status, 400)
      assert.deepEqual(error.invalid && plain(error.invalid), expected)
      return true
    })
  }
})

test('r11 F3: a live fallback owner keeps its marked open record and sends the edit itself', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ theme: 'light' })
  const owner = prefsHarness(undefined, server.get, server.post, tabs.tab(), { noIDB: true })
  const [, update] = await owner.pull()
  update(() => ({ theme: 'dark' }))
  await owner.idle()
  const [[key, record]] = Object.entries(owner.records())
  const posts = []
  const peer = prefsHarness(undefined, server.get, changes => { posts.push(changes); return server.post(changes) },
    tabs.tab(), { noIDB: true })
  await peer.pull()
  await peer.flush()
  assert.equal(record.live, true)
  assert.equal(owner.localStorage.inLock(livePrefix + record.tab), true)
  assert.equal(peer.records()[key].closed, false)
  assert.deepEqual(posts, [])
  await owner.flush()
  assert.equal(server.get().prefs.theme, 'dark')
})

test('r11 F3: crash recovery sends both a whole-value key and a draft', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ theme: 'light', drafts: {} })
  const owner = prefsHarness(undefined, server.get, server.post, tabs.tab(), { noIDB: true })
  const [, update] = await owner.pull()
  update(() => ({ theme: 'dark', drafts: { chat: { text: 'recover me', at: 42 } } }))
  await owner.idle()
  const [key] = Object.keys(owner.records())
  owner.crash()
  const peer = prefsHarness(undefined, server.get, server.post, tabs.tab(), { noIDB: true })
  await peer.pull()
  await peer.flush()
  assert.equal(server.get().prefs.theme, 'dark')
  assert.equal(server.get().prefs.drafts.chat?.text, 'recover me')
  assert.equal(peer.localStorage.getItem(key), null)
})

test('r11 F3: delayed storage permits a second adopter but its replay cannot undo a newer theme', async () => {
  const tabs = storage({ tabs: true, lag: true })
  const server = sharedPrefs({ theme: 'light', drafts: {} })
  const owner = prefsHarness(undefined, server.get, server.post, tabs.tab(), { noIDB: true, now: () => 100 })
  const [, update] = await owner.pull()
  update(() => ({ theme: 'dark', drafts: { chat: { text: 'recover me', at: 42 } } }))
  await owner.idle()
  const firstDisk = tabs.tab()
  const secondDisk = tabs.tab()
  const deliver = secondDisk.holdDelivery()
  const broadcast = secondDisk.holdBroadcast()
  owner.crash()
  const first = prefsHarness(undefined, server.get, server.post, firstDisk, { noIDB: true, now: () => 101 })
  const [, newer] = await first.pull()
  await first.flush()
  assert.equal(server.get().prefs.theme, 'dark')
  newer(() => ({ theme: 'system' }))
  await first.flush()
  assert.equal(server.get().prefs.theme, 'system')
  const skipped = []
  const second = prefsHarness(undefined, () => offline(), (changes, context) => {
    const result = server.post(changes, context)
    skipped.push(...result.skipped)
    return result
  }, secondDisk, { noIDB: true })
  await second.pull()
  await second.flush()
  deliver()
  broadcast()
  await tabs.idle()
  assert.deepEqual(skipped, ['theme'])
  assert.equal(server.get().prefs.theme, 'system')
  assert.equal(server.get().prefs.drafts.chat?.text, 'recover me')
})

test('r11 F3: a POST that reached the server before a crash cannot roll back a newer theme on replay', async () => {
  const tabs = storage({ tabs: true, lag: true })
  const server = sharedPrefs({ theme: 'light' })
  const posted = Promise.withResolvers()
  const answer = Promise.withResolvers()
  const owner = prefsHarness(undefined, server.get, (changes, context) => {
    const reply = server.post(changes, context)
    posted.resolve()
    return answer.promise.then(() => reply)
  }, tabs.tab(), { noIDB: true, now: () => 100 })
  const [, edit] = await owner.pull()
  const liveDisk = tabs.tab()
  const live = prefsHarness(undefined, server.get, server.post, liveDisk, { noIDB: true, now: () => 101 })
  const [, newer] = await live.pull()
  const deliver = liveDisk.holdDelivery()
  const broadcast = liveDisk.holdBroadcast()
  edit(() => ({ theme: 'dark' }))
  const saving = owner.flush()
  await posted.promise
  const adopterDisk = tabs.tab()
  const deliverAdopter = adopterDisk.holdDelivery()
  owner.crash()
  answer.resolve()
  await saving
  newer(() => ({ theme: 'system' }))
  await live.flush()
  const skipped = []
  const adopter = prefsHarness(undefined, offline, (changes, context) => {
    const result = server.post(changes, context)
    skipped.push(...result.skipped)
    return result
  }, adopterDisk, { noIDB: true })
  await adopter.pull()
  await adopter.flush()
  deliverAdopter()
  deliver()
  broadcast()
  await tabs.idle()
  assert.deepEqual(skipped, ['theme'])
  assert.equal(server.get().prefs.theme, 'system')
})

test('r11 F3: a persisted pageshow uses a new owner id and lock after adoption', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ theme: 'light', seen: {} })
  const owner = prefsHarness(undefined, server.get, server.post, tabs.tab(), { noIDB: true })
  const [, update] = await owner.pull()
  update(() => ({ theme: 'dark' }))
  await owner.idle()
  const [[key, before]] = Object.entries(owner.records())
  owner.pagehide()
  const peer = prefsHarness(undefined, server.get, server.post, tabs.tab(), { noIDB: true })
  await peer.pull()
  await peer.flush()
  assert.equal(server.get().prefs.theme, 'dark')
  assert.equal(owner.localStorage.getItem(key), null)
  owner.revive()
  await owner.idle()
  update(() => ({ seen: { pane: 42 } }))
  await owner.idle()
  const [after] = Object.values(owner.records())
  assert.notEqual(after.tab, before.tab)
  assert.equal(after.live, true)
  assert.deepEqual(owner.livenessRequests.filter(name => name === livePrefix + before.tab || name === livePrefix + after.tab),
    [livePrefix + before.tab, livePrefix + after.tab])
  assert.equal(owner.localStorage.inLock(livePrefix + before.tab), false)
  await owner.flush()
  assert.deepEqual(server.get().prefs, { theme: 'dark', seen: { pane: 42 } })
})

test('r11 F3: unmount and StrictMode remount keep the exact owner lock', async () => {
  const tabs = storage({ tabs: true })
  const server = sharedPrefs({ theme: 'light' })
  const owner = prefsHarness(undefined, server.get, server.post, tabs.tab(), { noIDB: true })
  const [, edit] = await owner.pull()
  edit(() => ({ theme: 'dark' }))
  await owner.idle()
  const [[key, { tab }]] = Object.entries(owner.records())
  owner.unmount()
  const peer = prefsHarness(undefined, server.get, server.post, tabs.tab(), { noIDB: true })
  await peer.pull()
  await peer.flush()
  assert.equal(peer.localStorage.getItem(key) !== null, true)
  assert.equal(server.get().prefs.theme, 'light')
  assert.equal(owner.localStorage.inLock(livePrefix + tab), true)
  owner.mount()
  await owner.idle()
  assert.deepEqual(owner.livenessRequests, [livePrefix + tab])
  await owner.flush()
  assert.equal(server.get().prefs.theme, 'dark')
})

for (const [name, live, noLocks] of [['legacy unmarked', false, false], ['Web Locks unavailable', true, true]]) {
  test(`r11 F3 guard: ${name} leaves an open record with its owner`, async () => {
    const disk = storage()
    const [key, text] = seedRecord(disk, 'open-owner', 'theme', 'dark')
    if (live) disk.setItem(key, JSON.stringify({ ...JSON.parse(text), live: true }))
    const server = sharedPrefs({ theme: 'light' })
    const page = prefsHarness(undefined, server.get, server.post, disk, { noIDB: true, noLocks })
    await page.pull()
    await page.flush()
    assert.equal(server.get().prefs.theme, 'light')
    assert.equal(disk.getItem(key) !== null, true)
  })
}

for (const order of ['fallback first', 'IndexedDB first']) {
  test(`r11 F3b: IndexedDB and fallback POST the same browser id (${order})`, requiresIDB, async () => {
    const tabs = storage({ tabs: true })
    const server = sharedPrefs({ theme: 'light' })
    const ids = []
    const post = (changes, context) => {
      ids.push(context.browser)
      return server.post(changes, context)
    }
    const fallback = prefsHarness(undefined, server.get, post, tabs.tab(), { noIDB: true })
    const db = prefsHarness(undefined, server.get, post, tabs.tab())
    for (const [page, value] of order === 'fallback first' ? [[fallback, 'dark'], [db, 'system']] : [[db, 'dark'], [fallback, 'system']]) {
      const [, edit] = await page.pull()
      edit(() => ({ theme: value }))
      await page.flush()
    }
    assert.equal(typeof ids[0], 'string')
    assert.deepEqual(ids, [ids[0], ids[0]])
    assert.equal(fallback.localStorage.getItem(browserKey), ids[0])
    assert.deepEqual(db.livenessRequests, [])
  })
}

test('r11 F3b: migration uses the stored browser id and restores it after the cache differs', requiresIDB, async () => {
  const disk = storage()
  disk.setItem(browserKey, 'profile-id')
  const server = sharedPrefs({ theme: 'light' })
  const ids = []
  const page = prefsHarness(undefined, server.get, (changes, context) => {
    ids.push(context.browser)
    return server.post(changes, context)
  }, disk)
  const [, edit] = await page.pull()
  disk.setItem(browserKey, 'different-id')
  await page.pull()
  edit(() => ({ theme: 'dark' }))
  await page.flush()
  assert.deepEqual(ids, ['profile-id'])
  assert.equal(disk.getItem(browserKey), 'profile-id')
  assert.deepEqual(page.livenessRequests, [])
})
