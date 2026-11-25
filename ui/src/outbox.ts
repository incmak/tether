import { useSyncExternalStore } from 'react'
import { API_SUCCESS, ApiError, errorText, noResponse, request } from './api'
import type { Api } from './api'

const paths = [
  'reminders/add', 'reminders/edit', 'reminders/done', 'reminders/reopen',
  'reminders/snooze', 'reminders/delete', 'reminders/restore', 'projects/backlog-add',
] as const
type Path = typeof paths[number]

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
}

export const REMINDERS_CHANGED = 'tether-reminders-changed'
export const BACKLOG_CHANGED = 'tether-backlog-changed'
const NAME = 'tether-outbox'
const ENTRIES = 'entries'
const LOCK = 'replay'
const INTERVAL = 30_000
const LEASE_MS = 60_000 // Longer than a request's deadline. A closed tab's lease expires.
let database: Promise<IDBDatabase> | undefined

function open() {
  database ??= new Promise<IDBDatabase>((resolve, reject) => {
    const opening = indexedDB.open(NAME, 1)
    opening.onupgradeneeded = () => {
      opening.result.createObjectStore(ENTRIES, { keyPath: 'op' })
      opening.result.createObjectStore(LOCK)
    }
    opening.onsuccess = () => resolve(opening.result)
    opening.onerror = () => reject(opening.error)
  }).catch(error => { database = undefined; throw error })
  return database
}

async function transaction<T>(name: string, mode: IDBTransactionMode, work: (store: IDBObjectStore) => IDBRequest<T> | void) {
  const db = await open()
  return new Promise<T>((resolve, reject) => {
    const tx = db.transaction(name, mode)
    tx.onabort = () => reject(tx.error)
    const result = work(tx.objectStore(name))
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

async function refresh() {
  const id = ++reading
  const list = await transaction<Entry[]>(ENTRIES, 'readonly', store => store.getAll())
  if (id !== reading) return
  entries = list.sort((a, b) => a.created - b.created)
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
  await transaction(ENTRIES, 'readwrite', store => store.put(entry))
}

async function removeEntry(op: string) {
  await transaction(ENTRIES, 'readwrite', store => store.delete(op))
}

export async function writeOutbox<T>(api: Api, path: Path, body: Record<string, unknown>, label: string) {
  if (!paths.includes(path)) throw new Error('This action cannot be saved offline.')
  const created = (performance.timeOrigin + performance.now()) / 1000
  const op = crypto.randomUUID()
  const payload = path === 'reminders/add' ? { ...body, created } : body
  try {
    const data = await api<T>(path, payload, undefined, undefined, undefined, undefined, op)
    acknowledge(path)
    return { queued: false as const, data }
  } catch (error) {
    if (!noResponse(error)) throw error
    try {
      await storeEntry({ op, path, body: payload, label, created, attempts: 0, state: 'pending' })
    } catch {
      throw new Error('Tether could not save this change on this device.')
    }
    notify()
    await refresh().catch(console.error)
    return { queued: true as const }
  }
}

export async function resolveFailed(op: string, retry: boolean) {
  // Another tab may have retried this row already. Never recreate or discard an in-flight write.
  await transaction(ENTRIES, 'readwrite', store => {
    const get = store.get(op)
    get.onsuccess = () => {
      const current: Entry | undefined = get.result
      if (current?.state !== 'failed') return
      if (retry) store.put({ ...current, state: 'pending', attempts: 0, error: undefined, retryAt: undefined })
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
  await transaction(LOCK, 'readwrite', store => {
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
  await refresh()
  for (const entry of entries) {
    if (entry.state !== 'pending') continue
    if (entry.retryAt && entry.retryAt > Date.now()) break
    if (!await stillOwnsLock()) break
    let error: ApiError | undefined
    try {
      // Recheck the allowlist even for entries read back from disk.
      if (!paths.includes(entry.path)) throw new ApiError(400, 'This action cannot be sent from the outbox.')
      await request(entry.path, entry.body, undefined, undefined, undefined, undefined, entry.op)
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
    const attempts = entry.attempts + (error.status >= 500 ? 1 : 0)
    const wait = signIn || (error.status >= 500 && attempts < 5)
    await storeEntry({
      ...entry, attempts, state: wait ? 'pending' : 'failed',
      error: signIn ? 'Sign in to send' : errorText(error),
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
function wake() {
  if (running || !entries.some(entry => entry.state === 'pending')) return
  running = true
  void replayWithLock().catch(console.error).finally(() => { running = false })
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
