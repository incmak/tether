// Queue transactions per document. IndexedDB orders overlapping writes across documents.
const NAME = 'tether-prefs'
const STORES = ['prefs', 'pending', 'meta'] as const
export type StoreName = typeof STORES[number]
export type Rows = Record<StoreName, Record<string, unknown>>

const errorName = (error: unknown) => error && typeof error === 'object' && 'name' in error ? error.name : undefined

export function createPrefsStore(migrate: () => Rows) {
  let connection: IDBDatabase | undefined
  let fallback = false
  let tail: Promise<unknown> = Promise.resolve()

  function close() {
    connection?.close()
    connection = undefined
  }

  function disable(reason: unknown) {
    close()
    if (fallback) return
    fallback = true
    console.warn('Preferences are using the local cache:', reason)
  }

  function open(): Promise<IDBDatabase> {
    return new Promise((resolve, reject) => {
      if (typeof indexedDB === 'undefined') throw new Error('IndexedDB unavailable')
      const request = indexedDB.open(NAME, 1)
      let blocked = false
      request.onblocked = () => { blocked = true; reject(new Error('IndexedDB upgrade blocked')) }
      request.onerror = () => reject(request.error)
      request.onupgradeneeded = () => {
        if (blocked) { request.transaction?.abort(); return }
        const rows = migrate()
        for (const name of STORES) {
          const store = request.result.createObjectStore(name)
          for (const [key, value] of Object.entries(rows[name])) store.put(value, key)
        }
      }
      request.onsuccess = () => {
        const db = request.result
        if (blocked || fallback) { db.close(); return }
        connection = db
        db.onversionchange = () => disable('IndexedDB version changed')
        resolve(db)
      }
    })
  }

  function transact<T>(
    db: IDBDatabase, mode: IDBTransactionMode, edit: (rows: Rows) => T, committed: (result: T) => void,
    strict: boolean,
  ): Promise<T> {
    return new Promise((resolve, reject) => {
      const tx = strict ? db.transaction(STORES, mode, { durability: 'strict' }) : db.transaction(STORES, mode)
      let result: T
      let failure: unknown
      tx.onabort = () => reject(failure ?? tx.error ?? new DOMException('Preference transaction aborted', 'AbortError'))
      tx.onerror = (event) => { failure ??= (event.target as IDBRequest).error }
      // The data is committed even if a commit callback throws. Settle anyway, or every later transaction waits.
      tx.oncomplete = () => { try { committed(result) } finally { resolve(result) } }
      const sources = STORES.map(name => {
        const store = tx.objectStore(name)
        return { name, store, keys: store.getAllKeys(), values: store.getAll() }
      })
      sources[sources.length - 1].values.onsuccess = () => {
        try {
          const rows = Object.fromEntries(sources.map(({ name, keys, values }) => [
            name, Object.fromEntries(keys.result.map((key, i) => [key, values.result[i]])),
          ])) as Rows
          const next = mode === 'readonly' ? rows :
            { prefs: { ...rows.prefs }, pending: { ...rows.pending }, meta: { ...rows.meta } }
          result = edit(next)
          if (mode === 'readonly') return
          for (const { name, store } of sources) {
            for (const key of Object.keys(rows[name])) if (!Object.prototype.hasOwnProperty.call(next[name], key)) store.delete(key)
            for (const [key, value] of Object.entries(next[name])) if (value !== rows[name][key]) store.put(value, key)
          }
        } catch (error) {
          failure = error
          tx.abort()
        }
      }
    })
  }

  function run<T>(
    mode: IDBTransactionMode, edit: (rows: Rows) => T,
    committed: (result: T) => void = () => {}, strict = false,
  ): Promise<T | undefined> {
    const job = tail.then(async () => {
      for (let attempt = 0; attempt < 2 && !fallback; attempt++) {
        let db: IDBDatabase
        try { db = connection ?? await open() } catch (error) { disable(error); return }
        if (fallback) return
        try { return await transact(db, mode, edit, committed, strict) } catch (error) {
          const name = errorName(error)
          if (name !== 'UnknownError' && name !== 'InvalidStateError') throw error
          close()
          if (attempt) disable(error)
        }
      }
    })
    tail = job.catch(() => {})
    return job
  }
  return { run, get fallback() { return fallback } }
}
