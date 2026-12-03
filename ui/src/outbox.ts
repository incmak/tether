import { useEffect, useSyncExternalStore } from 'react'
import { API_SUCCESS, ApiError, errorText, noResponse, request, serverNow } from './api'
import type { Api } from './api'

const paths = [
  'reminders/add', 'reminders/edit', 'reminders/done', 'reminders/reopen',
  'reminders/snooze', 'reminders/delete', 'reminders/restore', 'projects/backlog-add',
] as const
type Path = typeof paths[number]

const object = (data: unknown): data is Record<string, unknown> => !!data && typeof data === 'object' && !Array.isArray(data)
const reminderId = /^R\p{Decimal_Number}{1,9}$/u  // reminders.ID
// Match backlog.ID. Python's \s also includes U+001C through U+001F.
const backlogSpace = '[\\p{White_Space}\\u001c-\\u001f]'
const backlogId = new RegExp('(?<!' + backlogSpace + ')' + backlogSpace + '+#(B[0-9]+)' + backlogSpace + '*$', 'u')

function validReply(entry: Pick<Entry, 'path' | 'body'>, data: unknown) {
  if (!object(data)) return false
  if (entry.path === 'projects/backlog-add') {
    return typeof data.line === 'string' && typeof data.ref === 'string' && backlogId.exec(data.line)?.[1] === data.ref
  }
  if (entry.path === 'reminders/delete') return data.reminder === null
  if (!object(data.reminder) || typeof data.reminder.id !== 'string' || !reminderId.test(data.reminder.id)) return false
  // Add allocates a new ID. The other actions address an existing reminder.
  const id = entry.body.id
  return entry.path === 'reminders/add' || (typeof id === 'string' && data.reminder.id === id.toUpperCase())
}

const UNCONFIRMED = 'Tether did not confirm this change.'
const unconfirmed = (error: unknown) => error instanceof ApiError && error.status >= 200 && error.status < 300
const serverError = (error: unknown) => error instanceof ApiError && error.status >= 500
const CLOCK_CORRECTED = 'The clock on this device did not match Tether. Tether has corrected it. Try again.'
const CLOCK_AHEAD = 'The clock on this device was ahead of Tether when you made this change. Discard this row, then make the change again.'

export function isClockRefusal(error: unknown): boolean {
  return error instanceof ApiError && error.status === 409 && (error.code === 'clock-ahead' || error.code === 'expired')
}

export interface PickClick { session: string; steady: number }

export interface Entry {
  op: string
  path: Path
  body: Record<string, unknown>
  label: string
  created: number // Unix seconds, fixed for the life of the operation.
  click?: PickClick
  attempts: number
  state: 'pending' | 'failed' | 'discarding'
  error?: string
  retryAt?: number
  sendingUntil?: number // Unix milliseconds.
  expiredTime?: boolean
  discardOnly?: boolean
}

export const REMINDERS_CHANGED = 'tether-reminders-changed'
export const BACKLOG_CHANGED = 'tether-backlog-changed'
export const OUTBOX_REJECTED = 'tether-outbox-rejected'
const OUTBOX_APPLIED = 'tether-outbox-applied'
const NAME = 'tether-outbox'
const ENTRIES = 'entries'
const LOCK = 'replay'
const PERSIST_REQUESTED = 'persist-requested'
const INTERVAL = 30_000
const MAX_BACKOFF_MS = 8 * INTERVAL
// Chrome can throttle hidden-page timers to once a minute. Leave margin before treating the page as gone.
const PICK_STALE_MS = 3 * 60_000
const LEASE_MS = 60_000 // Longer than a request's deadline. A closed tab's lease expires.
const FIRST_SEND_MS = 30_000 // Longer than the 10 s request deadline, with time to finish the local transaction.
let database: Promise<IDBDatabase> | undefined
let pageSession: string | undefined
const pickLockName = (session: string) => 'tether-pick-session-' + session
const pickHeartbeatKey = (session: string) => 'pick-session:' + session

export function pickSessionId() {
  if (pageSession === undefined) {
    pageSession = crypto.randomUUID()
    if (navigator.locks) {
      // The browser releases this lock when the page closes.
      void navigator.locks.request(pickLockName(pageSession), () => new Promise<void>(() => {})).catch(console.error)
    } else {
      startPickHeartbeat(pageSession)
    }
  }
  return pageSession
}

function operation({ op, created, click }: Entry) {
  // performance.now() and the stored click share a time origin only in the page that recorded it.
  const pickAge = click && click.session === pageSession
    ? Math.max(0, Math.round(performance.now() - click.steady)) : undefined
  return { id: op, created, pickAge }
}

function open() {
  if (database) return database
  const connection = new Promise<IDBDatabase>((resolve, reject) => {
    const opening = indexedDB.open(NAME)
    opening.onupgradeneeded = () => {
      opening.result.createObjectStore(ENTRIES, { keyPath: 'op' })
      opening.result.createObjectStore(LOCK)
    }
    opening.onsuccess = () => {
      const db = opening.result
      const invalidate = () => { if (database === connection) database = undefined }
      db.onclose = invalidate
      db.onversionchange = () => {
        invalidate()
        db.close()
      }
      resolve(db)
    }
    opening.onerror = () => reject(opening.error)
  })
  database = connection
  void connection.catch(() => { if (database === connection) database = undefined })
  return connection
}

async function transaction<T>(names: string | string[], mode: IDBTransactionMode, work: (tx: IDBTransaction) => IDBRequest<T> | void, { resetOnFailure = false } = {}) {
  let connection = open()
  let db: IDBDatabase | undefined
  try {
    db = await connection
    let tx: IDBTransaction
    try {
      tx = db.transaction(names, mode)
    } catch (error) {
      // A suspended page can lose its connection before the close event is delivered.
      if (!(error instanceof DOMException) || error.name !== 'InvalidStateError') throw error
      if (database === connection) database = undefined
      db.close()
      db = undefined
      connection = open()
      db = await connection
      tx = db.transaction(names, mode)
    }
    return await new Promise<T>((resolve, reject) => {
      tx.onabort = () => reject(tx.error)
      const result = work(tx)
      tx.oncomplete = () => resolve(result?.result as T)
    })
  } catch (error) {
    if (resetOnFailure) {
      if (database === connection) database = undefined
      db?.close()
    }
    throw error
  }
}

function startPickHeartbeat(session: string) {
  const key = pickHeartbeatKey(session)
  const beat = () => {
    void transaction(LOCK, 'readwrite', tx => tx.objectStore(LOCK).put(Date.now(), key)).catch(console.error)
  }
  // writeOutbox saves the first beat together with the new entry.
  let timer = window.setInterval(beat, INTERVAL)
  window.addEventListener('pagehide', () => {
    window.clearInterval(timer)
    void transaction(LOCK, 'readwrite', tx => {
      tx.objectStore(LOCK).delete(key)
      tx.commit?.()
      // Another tab's lease transaction will run after this delete.
      notify(undefined, { replay: true })
    }).catch(console.error)
  })
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return
    beat()
    timer = window.setInterval(beat, INTERVAL)
  })
}

async function pickSessionIsLive(session: string) {
  const locks = navigator.locks
  if (locks) return (await locks.query()).held?.some(lock => lock.name === pickLockName(session))
  const beat = await transaction<number | undefined>(LOCK, 'readonly', tx => tx.objectStore(LOCK).get(pickHeartbeatKey(session)))
  if (beat === undefined) return false
  const age = Date.now() - beat
  return age >= 0 && age < PICK_STALE_MS
}

const acknowledge = (path: Path) => window.dispatchEvent(new Event(path === 'projects/backlog-add' ? BACKLOG_CHANGED : REMINDERS_CHANGED))

const listeners = new Set<() => void>()
let entries: Entry[] = []
let visibleEntries: Entry[] = []
let channel: BroadcastChannel | undefined
let reading = 0
const changedKey = 'tether.outbox.changed'
let interval = 0
let firstSendTimer = 0

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}
const snapshot = () => visibleEntries
type Group = 'reminders' | 'projects'

export function useOutbox(group: Group) {
  return useSyncExternalStore(subscribe, snapshot).filter(entry => entry.path.startsWith(group + '/'))
}

export function useOutboxNotice(group: Group, setNotice: (notice: string) => void) {
  useEffect(() => {
    const applied = (event: Event) => {
      const path: Path = (event as CustomEvent<Path>).detail
      if (path.startsWith(group + '/')) setNotice('This change was already saved.')
    }
    window.addEventListener(OUTBOX_APPLIED, applied)
    return () => window.removeEventListener(OUTBOX_APPLIED, applied)
  }, [group, setNotice])
}

const hasWork = () => entries.some(entry => entry.state === 'pending' || entry.state === 'discarding')

async function readEntries() {
  const list = await transaction<Entry[]>(ENTRIES, 'readonly', tx => tx.objectStore(ENTRIES).getAll())
  return list.sort((a, b) => a.created - b.created)
}

// A deadline past its full wait can only be stale after the device clock moved back.
function inLocalWindow(until: number | undefined, limit: number, now = Date.now()) {
  return until !== undefined && now < until && until <= now + limit
}

async function refresh() {
  const id = ++reading
  const list = await readEntries()
  if (id !== reading) return
  entries = list
  const now = Date.now()
  let next = Infinity
  visibleEntries = []
  for (const entry of list) {
    const until = entry.sendingUntil ?? 0
    if (inLocalWindow(until, FIRST_SEND_MS, now)) next = Math.min(next, until)
    else visibleEntries.push(entry)
  }
  window.clearTimeout(firstSendTimer)
  firstSendTimer = next < Infinity ? window.setTimeout(() => {
    firstSendTimer = 0
    void refresh().then(wake).catch(console.error)
  }, next - now) : 0
  if (!interval && hasWork()) interval = window.setInterval(wake, INTERVAL)
  if (interval && !hasWork()) {
    window.clearInterval(interval)
    interval = 0
  }
  listeners.forEach(listener => listener())
}

function announce(path: Path, applied: boolean) {
  if (applied) window.dispatchEvent(new CustomEvent(OUTBOX_APPLIED, { detail: path }))
  acknowledge(path)
}

function notify(path?: Path, { applied = false, replay }: { applied?: boolean; replay?: boolean } = {}) {
  if (channel) channel.postMessage(applied || replay ? { path, applied, replay } : path ?? '')
  else {
    try { localStorage.setItem(changedKey, JSON.stringify({ id: crypto.randomUUID(), path, applied, replay })) } catch { /* Visibility and the timer also reload the outbox. */ }
  }
  if (path) announce(path, applied)
}

interface Lease { owner: string; until: number }

// The lease check, row comparison and mutation must commit together. A suspended tab
// can lose ownership even between opening two IndexedDB transactions.
async function commitOutcome(entry: Entry, change: Entry | null, options: {
  owner?: string; firstSend?: boolean; persist?: boolean
} = {}) {
  const { owner, firstSend, persist } = options
  let applied = false
  let requestPersistence = false
  await transaction([ENTRIES, LOCK], 'readwrite', tx => {
    const store = tx.objectStore(ENTRIES)
    const metadata = tx.objectStore(LOCK)
    const apply = () => {
      const get = store.get(entry.op)
      get.onsuccess = () => {
        const current: Entry | undefined = get.result
        if (current?.state !== entry.state) return
        if (firstSend ? current.sendingUntil !== entry.sendingUntil : JSON.stringify(current) !== JSON.stringify(entry)) return
        if (owner) metadata.put({ owner, until: Date.now() + LEASE_MS }, LOCK)
        if (persist) {
          const requested = metadata.get(PERSIST_REQUESTED)
          requested.onsuccess = () => {
            if (requested.result) return
            metadata.put(true, PERSIST_REQUESTED)
            requestPersistence = true
          }
        }
        if (change) store.put(change)
        else store.delete(entry.op)
        applied = true
      }
    }
    if (owner) {
      const get = metadata.get(LOCK)
      get.onsuccess = () => { if (get.result?.owner === owner) apply() }
    } else {
      apply()
    }
  })
  if (requestPersistence) void Promise.resolve().then(() => navigator.storage?.persist?.()).catch(() => {})
  return applied
}

export async function writeOutbox<T>(api: Api, path: Path, body: Record<string, unknown>, label: string, click?: PickClick) {
  if (!paths.includes(path)) throw new Error('This action cannot be saved offline.')
  const now = Date.now()
  // The server checks created against its clock. The estimate needs a new reply after a device clock change.
  const created = serverNow() / 1000
  const op = crypto.randomUUID()
  const payload = path === 'reminders/add' ? { ...body, created } : body
  const pending: Entry = { op, path, body: payload, label, created, click, attempts: 0, state: 'pending' }
  const entry = { ...pending, sendingUntil: now + FIRST_SEND_MS }
  const heartbeat = click && !navigator.locks ? pickHeartbeatKey(click.session) : undefined
  try {
    await transaction(heartbeat ? [ENTRIES, LOCK] : ENTRIES, 'readwrite', tx => {
      if (heartbeat) tx.objectStore(LOCK).put(Date.now(), heartbeat)
      return tx.objectStore(ENTRIES).add(entry)
    }, { resetOnFailure: true })
  } catch {
    throw new Error('Tether could not save this change on this device. Nothing was sent.')
  }
  notify()
  void refresh().catch(console.error)

  let data: T | undefined
  let rejection: ApiError | undefined
  try {
    data = await api<T>(path, payload, undefined, undefined, undefined, undefined, operation(entry))
  } catch (error) {
    if (error instanceof ApiError && error.status >= 400 && error.status < 500) rejection = error
  }
  if (data !== undefined && validReply(entry, data)) {
    await commitOutcome(entry, null, { firstSend: true }).catch(() => false)
    acknowledge(path)
    await refresh().catch(console.error)
    return { queued: false as const, data }
  }
  const applied = await commitOutcome(entry, rejection ? null : pending, { firstSend: true, persist: !rejection }).catch(() => false)
  if (applied && !rejection) notify()
  await refresh().catch(console.error)
  if (rejection && (applied || rejection.status === 409 && rejection.code === 'discarded')) {
    window.dispatchEvent(new CustomEvent(OUTBOX_REJECTED, { detail: rejection }))
    if (isClockRefusal(rejection)) {
      throw new ApiError(rejection.status, CLOCK_CORRECTED, rejection.draft, rejection.approval, rejection.code)
    }
    throw rejection
  }
  return { queued: true as const }
}

export async function resolveFailed(op: string, retry: boolean) {
  // Another tab may have retried this row already. Never recreate or discard an in-flight write.
  await transaction(ENTRIES, 'readwrite', tx => {
    const store = tx.objectStore(ENTRIES)
    const get = store.get(op)
    get.onsuccess = () => {
      const current: Entry | undefined = get.result
      if (current?.state !== 'failed') return
      if (retry) {
        if (!current.expiredTime && !current.discardOnly) {
          store.put({ ...current, state: 'pending', attempts: 0, error: undefined, retryAt: undefined })
        }
      }
      else store.put({ ...current, state: 'discarding', attempts: 0, retryAt: undefined })
    }
  })
  notify()
  await refresh()
  wake()
}

async function lease(owner: string, action: 'acquire' | 'renew' | 'release') {
  let held = false
  await transaction(LOCK, 'readwrite', tx => {
    const store = tx.objectStore(LOCK)
    const get = store.get(LOCK)
    get.onsuccess = () => {
      const current: Lease | undefined = get.result
      const now = Date.now()
      const canTake = action === 'acquire' && !inLocalWindow(current?.until, LEASE_MS, now)
      const canRenew = action === 'renew' && current?.owner === owner
      if (canTake || canRenew) {
        held = true
        store.put({ owner, until: now + LEASE_MS }, LOCK)
      } else if (action === 'release' && current?.owner === owner) store.delete(LOCK)
    }
  })
  return held
}

async function replayDiscard(entry: Entry, owner?: string) {
  if (inLocalWindow(entry.retryAt, MAX_BACKOFF_MS)) return true
  if (owner && !await lease(owner, 'renew')) return false
  const { op, path, created } = entry
  let outcome: unknown
  try {
    const data = await request<{ outcome?: string }>('outbox/discard', { op, path, created },
      undefined, undefined, undefined, undefined, { id: op, created })
    outcome = data?.outcome
    if (outcome !== 'discarded' && outcome !== 'unknown' && outcome !== 'applied') throw new ApiError(200, UNCONFIRMED)
  } catch (failure) {
    const rejected = failure instanceof ApiError && failure.status >= 400 && failure.status < 500
      && failure.status !== 401 && failure.status !== 403
    const attempts = entry.attempts + 1
    const change: Entry = rejected
      ? { ...entry, state: 'failed', error: errorText(failure), retryAt: undefined }
      : { ...entry, attempts, retryAt: Date.now() + Math.min(MAX_BACKOFF_MS, INTERVAL * 2 ** (attempts - 1)) }
    if (!await commitOutcome(entry, change, { owner })) return false
    notify()
    return true
  }
  if (!await commitOutcome(entry, null, { owner })) return false
  if (outcome === 'applied') notify(path, { applied: true })
  else notify()
  return true
}

async function replay(owner?: string) {
  const rows = await readEntries()
  for (const entry of rows) {
    if (entry.state === 'discarding' && !await replayDiscard(entry, owner)) {
      await refresh()
      return
    }
  }
  for (let entry of rows) {
    if (entry.state !== 'pending' || inLocalWindow(entry.sendingUntil, FIRST_SEND_MS)) continue
    // Let the origin send its "In 1 h" entry with the pick age. Other entries can still send.
    const session = entry.click?.session
    if (session !== undefined && session !== pageSession && await pickSessionIsLive(session)) continue
    if (entry.sendingUntil !== undefined) {
      const claimed = { ...entry }
      delete claimed.sendingUntil
      if (!await commitOutcome(entry, claimed, { owner })) {
        if (owner) break
        continue
      }
      entry = claimed
    }
    if (inLocalWindow(entry.retryAt, MAX_BACKOFF_MS)) break
    if (owner && !await lease(owner, 'renew')) break
    let error: ApiError | undefined
    try {
      // Recheck the allowlist even for entries read back from disk.
      if (!paths.includes(entry.path)) throw new ApiError(400, 'This action cannot be sent from the outbox.')
      const data = await request(entry.path, entry.body, undefined, undefined, undefined, undefined,
        operation(entry))
      if (!validReply(entry, data)) throw new ApiError(200, UNCONFIRMED)
    } catch (failure) {
      if (noResponse(failure)) break
      if (!(failure instanceof ApiError)) throw failure
      error = failure
    }
    if (!error) {
      if (!await commitOutcome(entry, null, { owner })) break
      notify(entry.path)
      continue
    }
    const signIn = error.status === 401 || error.status === 403
    const clockAhead = error.status === 409 && error.code === 'clock-ahead'
    const expiredTime = error.code === 'time-passed'
    const expiredMessage = entry.path === 'reminders/add'
      ? 'The time passed before Tether could send it.'
      : 'The new time passed before Tether could send it.'
    const unknown = unconfirmed(error)
    const retryable = unknown || serverError(error)
    const attempts = entry.attempts + (retryable ? 1 : 0)
    const wait = signIn || (retryable && attempts < 5)
    if (!await commitOutcome(entry, {
      ...entry, attempts, state: wait ? 'pending' : 'failed',
      error: expiredTime ? expiredMessage : clockAhead ? CLOCK_AHEAD : signIn ? 'Sign in to send' : unknown ? UNCONFIRMED : errorText(error),
      expiredTime,
      discardOnly: isClockRefusal(error) || (error.status === 409 && error.code === 'unknown-outcome'),
      retryAt: wait && !signIn ? Date.now() + INTERVAL * 2 ** (attempts - 1) : undefined,
    }, { owner })) break
    notify()
    if (wait) break
  }
  await refresh()
}

async function replayWithLock() {
  const locks = navigator.locks
  if (locks) {
    await locks.request(NAME, { ifAvailable: true }, async lock => {
      if (lock) await replay()
    })
    return
  }
  // IndexedDB serializes read/write transactions between tabs, including acquisition of an expired lease.
  const owner = crypto.randomUUID()
  if (!await lease(owner, 'acquire')) return
  try { await replay(owner) } finally { await lease(owner, 'release') }
}

let running = false
let wakeAgain = false
function wake() {
  if (running) { wakeAgain = true; return }
  if (!hasWork()) return
  running = true
  void replayWithLock().catch(error => {
    // The request's own success event must not immediately resend an unapplied outcome.
    wakeAgain = false
    console.error(error)
  }).finally(() => {
    running = false
    if (!wakeAgain) return
    wakeAgain = false
    wake()
  })
}

export function startOutbox() {
  if (!('indexedDB' in window)) return
  const reload = () => { void refresh().then(wake).catch(console.error) }
  const update = (path?: Path, applied = false, replay = false) => {
    if (path && paths.includes(path)) announce(path, applied)
    if (replay) reload()
    else void refresh().catch(console.error)
  }
  if (typeof BroadcastChannel === 'function') {
    channel = new BroadcastChannel(NAME)
    channel.onmessage = ({ data }) => {
      if (typeof data === 'string') update(data as Path)
      else update(data?.path, data?.applied, data?.replay)
    }
  } else {
    window.addEventListener('storage', event => {
      if (event.key === changedKey && event.newValue) {
        const { path, applied, replay } = JSON.parse(event.newValue)
        update(path, applied, replay)
      }
    })
  }
  window.addEventListener(API_SUCCESS, wake)
  window.addEventListener('online', reload)
  document.addEventListener('visibilitychange', () => { if (!document.hidden) reload() })
  reload()
}
