import { useSyncExternalStore } from 'react'
import { API_SUCCESS, ApiError, errorText, noResponse, request } from './api'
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

export interface Entry {
  op: string
  path: Path
  body: Record<string, unknown>
  label: string
  created: number // Unix seconds, also sent to the server for reminder adds.
  attempts: number
  state: 'pending' | 'failed'
  error?: string
  retryAt?: number
  expiredTime?: boolean
  discardOnly?: boolean
}

export const REMINDERS_CHANGED = 'tether-reminders-changed'
export const BACKLOG_CHANGED = 'tether-backlog-changed'
const NAME = 'tether-outbox'
const ENTRIES = 'entries'
const LOCK = 'replay'
const PERSIST_REQUESTED = 'persist-requested'
const INTERVAL = 30_000
const MAX_REPLAY_AGE_SECONDS = 6 * 86400 // One day below the server's op_log.KEEP.
const LEASE_MS = 60_000 // Longer than a request's deadline. A closed tab's lease expires.
let database: Promise<IDBDatabase> | undefined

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

async function transaction<T>(names: string | string[], mode: IDBTransactionMode, work: (tx: IDBTransaction) => IDBRequest<T> | void) {
  const connection = open()
  const db = await connection
  let tx: IDBTransaction
  try {
    tx = db.transaction(names, mode)
  } catch (error) {
    // A suspended page can lose its connection before the close event is delivered.
    if (!(error instanceof DOMException) || error.name !== 'InvalidStateError') throw error
    if (database === connection) database = undefined
    db.close()
    tx = (await open()).transaction(names, mode)
  }
  return new Promise<T>((resolve, reject) => {
    tx.onabort = () => reject(tx.error)
    const result = work(tx)
    tx.oncomplete = () => resolve(result?.result as T)
  })
}

const acknowledge = (path: Path) => window.dispatchEvent(new Event(path === 'projects/backlog-add' ? BACKLOG_CHANGED : REMINDERS_CHANGED))

const listeners = new Set<() => void>()
let entries: Entry[] = []
let channel: BroadcastChannel | undefined
let reading = 0
const changedKey = 'tether.outbox.changed'
let interval = 0

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}
const snapshot = () => entries

export function useOutbox(group: 'reminders' | 'projects') {
  return useSyncExternalStore(subscribe, snapshot).filter(entry => entry.path.startsWith(group + '/'))
}

async function readEntries() {
  const list = await transaction<Entry[]>(ENTRIES, 'readonly', tx => tx.objectStore(ENTRIES).getAll())
  return list.sort((a, b) => a.created - b.created)
}

async function refresh() {
  const id = ++reading
  const list = await readEntries()
  if (id !== reading) return
  entries = list
  if (!interval && entries.some(entry => entry.state === 'pending')) interval = window.setInterval(wake, INTERVAL)
  if (interval && !entries.some(entry => entry.state === 'pending')) {
    window.clearInterval(interval)
    interval = 0
  }
  listeners.forEach(listener => listener())
}

function notify(path?: Path) {
  if (channel) channel.postMessage(path ?? '')
  else {
    try { localStorage.setItem(changedKey, JSON.stringify({ id: crypto.randomUUID(), path })) } catch { /* Visibility and the timer also reload the outbox. */ }
  }
  if (path) acknowledge(path)
}

async function storeEntry(entry: Entry) {
  await transaction(ENTRIES, 'readwrite', tx => tx.objectStore(ENTRIES).put(entry))
}

async function queueEntry(entry: Entry) {
  let first = false
  await transaction([ENTRIES, LOCK], 'readwrite', tx => {
    tx.objectStore(ENTRIES).put(entry)
    const metadata = tx.objectStore(LOCK)
    const get = metadata.get(PERSIST_REQUESTED)
    get.onsuccess = () => {
      if (get.result) return
      metadata.put(true, PERSIST_REQUESTED)
      first = true
    }
  })
  if (first) void Promise.resolve().then(() => navigator.storage?.persist?.()).catch(() => {})
}

async function removeEntry(op: string) {
  await transaction(ENTRIES, 'readwrite', tx => tx.objectStore(ENTRIES).delete(op))
}

export async function writeOutbox<T>(api: Api, path: Path, body: Record<string, unknown>, label: string) {
  if (!paths.includes(path)) throw new Error('This action cannot be saved offline.')
  const created = Date.now() / 1000
  const op = crypto.randomUUID()
  const payload = path === 'reminders/add' ? { ...body, created } : body
  try {
    const data = await api<T>(path, payload, undefined, undefined, undefined, undefined, op)
    if (validReply({ path, body: payload }, data)) {
      acknowledge(path)
      return { queued: false as const, data }
    }
  } catch (error) {
    if (!noResponse(error) && !unconfirmed(error) && !serverError(error)) throw error
  }
  try {
    await queueEntry({ op, path, body: payload, label, created, attempts: 0, state: 'pending' })
  } catch {
    throw new Error('Tether could not save this change on this device.')
  }
  notify()
  await refresh().catch(console.error)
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
      else store.delete(op)
    }
  })
  notify()
  await refresh()
  if (retry) wake()
}

interface Lease { owner: string; until: number }

async function lease(owner: string, take: boolean, first = false) {
  let acquired = false
  await transaction(LOCK, 'readwrite', tx => {
    const store = tx.objectStore(LOCK)
    const get = store.get(LOCK)
    get.onsuccess = () => {
      const current: Lease | undefined = get.result
      const now = Date.now()
      if (take && (current?.owner === owner || (first && (!current || current.until <= now)))) {
        acquired = true
        store.put({ owner, until: now + LEASE_MS }, LOCK)
      } else if (!take && current?.owner === owner) store.delete(LOCK)
    }
  })
  return acquired
}

async function replay(stillOwnsLock: () => Promise<boolean>) {
  for (const entry of await readEntries()) {
    if (entry.state !== 'pending') continue
    if (!await stillOwnsLock()) break
    if (Date.now() / 1000 - entry.created > MAX_REPLAY_AGE_SECONDS) {
      await storeEntry({
        ...entry, state: 'failed', discardOnly: true,
        error: 'This change waited too long to send safely. Check whether it was saved, then discard this row.',
      })
      notify()
      continue
    }
    if (entry.retryAt && entry.retryAt > Date.now()) break
    let error: ApiError | undefined
    try {
      // Recheck the allowlist even for entries read back from disk.
      if (!paths.includes(entry.path)) throw new ApiError(400, 'This action cannot be sent from the outbox.')
      const data = await request(entry.path, entry.body, undefined, undefined, undefined, undefined, entry.op)
      if (!validReply(entry, data)) throw new ApiError(200, UNCONFIRMED)
    } catch (failure) {
      if (noResponse(failure)) break
      if (!(failure instanceof ApiError)) throw failure
      error = failure
    }
    if (!await stillOwnsLock()) break
    if (!error) {
      await removeEntry(entry.op)
      notify(entry.path)
      continue
    }
    const signIn = error.status === 401 || error.status === 403
    const expiredTime = error.code === 'time-passed'
    const expiredMessage = entry.path === 'reminders/add'
      ? 'The time passed before Tether could send it.'
      : 'The new time passed before Tether could send it.'
    const unknown = unconfirmed(error)
    const retryable = unknown || serverError(error)
    const attempts = entry.attempts + (retryable ? 1 : 0)
    const wait = signIn || (retryable && attempts < 5)
    await storeEntry({
      ...entry, attempts, state: wait ? 'pending' : 'failed',
      error: expiredTime ? expiredMessage : signIn ? 'Sign in to send' : unknown ? UNCONFIRMED : errorText(error),
      expiredTime,
      discardOnly: error.status === 409 && error.code === 'unknown-outcome',
      retryAt: wait && !signIn ? Date.now() + INTERVAL * 2 ** (attempts - 1) : undefined,
    })
    notify()
    if (wait) break
  }
  await refresh()
}

async function replayWithLock() {
  const locks = navigator.locks
  if (locks) {
    await locks.request(NAME, { ifAvailable: true }, async lock => {
      if (lock) await replay(async () => true)
    })
    return
  }
  // IndexedDB serializes read/write transactions between tabs, including acquisition of an expired lease.
  const owner = crypto.randomUUID()
  if (!await lease(owner, true, true)) return
  try { await replay(() => lease(owner, true)) } finally { await lease(owner, false) }
}

let running = false
let wakeAgain = false
function wake() {
  if (running) { wakeAgain = true; return }
  if (!entries.some(entry => entry.state === 'pending')) return
  running = true
  void replayWithLock().catch(console.error).finally(() => {
    running = false
    if (!wakeAgain) return
    wakeAgain = false
    wake()
  })
}

export function startOutbox() {
  if (!('indexedDB' in window)) return
  const reload = () => { void refresh().then(wake).catch(console.error) }
  const update = (path?: Path) => {
    if (path && paths.includes(path)) acknowledge(path)
    void refresh().catch(console.error)
  }
  if (typeof BroadcastChannel === 'function') {
    channel = new BroadcastChannel(NAME)
    channel.onmessage = event => update(event.data)
  } else {
    window.addEventListener('storage', event => {
      if (event.key === changedKey && event.newValue) update(JSON.parse(event.newValue).path)
    })
  }
  window.addEventListener(API_SUCCESS, wake)
  window.addEventListener('online', reload)
  document.addEventListener('visibilitychange', () => { if (!document.hidden) reload() })
  reload()
}
