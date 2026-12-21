// IndexedDB voice draft backup, storage quota guard, MDN speech/mic error copy,
// and offline recovery transcription helpers for Factory Command Center (spec-v3 Sections 3, 6 & 8).
// Browser-safe with zero React dependencies.

import type { Api } from './api'

export const VOICE_DB_NAME = 'tether-factory-voice'
export const VOICE_STORE_NAME = 'drafts'
export const VOICE_DRAFT_KEY = 'pending'
export const MIN_VOICE_STORAGE_BYTES = 2 * 1024 * 1024
export const MAX_VOICE_AUDIO_BYTES = 10 * 1024 * 1024
export const VOICE_TRANSCRIBE_TIMEOUT_MS = 60_000
export const STORAGE_FULL_ERROR = 'Not saved: storage is full'

const VOICE_DB_VERSION = 1

export type VoiceDraftStatus = 'kept' | 'offline' | 'failed'

export interface VoiceDraft {
  id: string
  createdAt: number
  mimeType: string
  chunks: Blob[]
  transcript?: string
  status: VoiceDraftStatus
  error?: string
}

export interface VoiceStorageCheck {
  ok: boolean
  reason?: string
}

export interface SaveVoiceDraftResult {
  saved: boolean
  error?: string
}

function getIndexedDB(): IDBFactory | null {
  try {
    if (typeof globalThis !== 'undefined' && 'indexedDB' in globalThis && globalThis.indexedDB) {
      return globalThis.indexedDB
    }
    return null
  } catch {
    return null
  }
}

function isQuotaError(err: unknown): boolean {
  if (!err || typeof err !== 'object') return false
  const record = err as { name?: unknown; code?: unknown; cause?: unknown }
  if (record.name === 'QuotaExceededError' || record.name === 'NS_ERROR_DOM_QUOTA_REACHED') return true
  if (record.code === 22 || record.code === 1014) return true
  if (record.cause !== undefined && record.cause !== err) return isQuotaError(record.cause)
  return false
}

function storageFailureCopy(err: unknown): string {
  if (!getIndexedDB()) return 'Not saved: storage is unavailable.'
  if (err && typeof err === 'object' && 'name' in err && err.name === 'SecurityError') {
    return 'Not saved: browser blocked local storage.'
  }
  return 'Not saved: could not write to local storage.'
}

function isBlobLike(value: unknown): value is Blob {
  if (typeof Blob !== 'undefined' && value instanceof Blob) return true
  return !!value && typeof value === 'object'
    && typeof (value as Blob).size === 'number'
    && typeof (value as Blob).type === 'string'
    && typeof (value as Blob).arrayBuffer === 'function'
}

function isVoiceDraft(value: unknown): value is VoiceDraft {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false
  const record = value as Record<string, unknown>
  if (typeof record.id !== 'string' || !record.id) return false
  if (typeof record.createdAt !== 'number' || !Number.isFinite(record.createdAt)) return false
  if (typeof record.mimeType !== 'string') return false
  if (!Array.isArray(record.chunks) || !record.chunks.every(isBlobLike)) return false
  if (record.status !== 'kept' && record.status !== 'offline' && record.status !== 'failed') return false
  if (record.transcript !== undefined && typeof record.transcript !== 'string') return false
  if (record.error !== undefined && typeof record.error !== 'string') return false
  return true
}

function openVoiceDb(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const idb = getIndexedDB()
    if (!idb) {
      reject(new Error('IndexedDB unavailable'))
      return
    }
    let req: IDBOpenDBRequest
    try {
      req = idb.open(VOICE_DB_NAME, VOICE_DB_VERSION)
    } catch (err) {
      reject(err)
      return
    }
    let settled = false
    const fail = (err: unknown) => {
      if (settled) return
      settled = true
      reject(err ?? new Error('Could not open voice draft storage'))
    }
    req.onupgradeneeded = () => {
      const db = req.result
      if (!db.objectStoreNames.contains(VOICE_STORE_NAME)) {
        db.createObjectStore(VOICE_STORE_NAME)
      }
    }
    req.onblocked = () => fail(new DOMException('Voice draft storage upgrade blocked', 'AbortError'))
    req.onerror = () => fail(req.error)
    req.onsuccess = () => {
      if (settled) {
        req.result.close()
        return
      }
      settled = true
      const db = req.result
      db.onversionchange = () => db.close()
      resolve(db)
    }
  })
}

/** Check remaining browser storage quota before recording. Never throws. */
export async function checkVoiceStorage(): Promise<VoiceStorageCheck> {
  try {
    if (typeof navigator === 'undefined') return { ok: true }
    const storage = navigator.storage
    if (!storage || typeof storage.estimate !== 'function') return { ok: true }
    const estimate = await storage.estimate()
    if (!estimate || typeof estimate.quota !== 'number' || !Number.isFinite(estimate.quota)) {
      return { ok: true }
    }
    const usage = typeof estimate.usage === 'number' && Number.isFinite(estimate.usage) ? estimate.usage : 0
    const remaining = estimate.quota - usage
    if (remaining < MIN_VOICE_STORAGE_BYTES) {
      return { ok: false, reason: STORAGE_FULL_ERROR }
    }
    return { ok: true }
  } catch (err) {
    if (isQuotaError(err)) return { ok: false, reason: STORAGE_FULL_ERROR }
    return { ok: true }
  }
}

/**
 * Persist a pending voice draft atomically in IndexedDB.
 * Resolves `{ saved: true }` only after the IndexedDB transaction commits (`oncomplete`),
 * matching spec-v3 Section 6 ("only claim kept after the write succeeds").
 */
export async function saveVoiceDraft(draft: VoiceDraft): Promise<SaveVoiceDraftResult> {
  let db: IDBDatabase | null = null
  try {
    db = await openVoiceDb()
    const record: VoiceDraft = {
      id: draft.id,
      createdAt: draft.createdAt,
      mimeType: draft.mimeType,
      chunks: Array.isArray(draft.chunks) ? [...draft.chunks] : [],
      status: draft.status,
      ...(draft.transcript !== undefined ? { transcript: draft.transcript } : {}),
      ...(draft.error !== undefined ? { error: draft.error } : {}),
    }
    await new Promise<void>((resolve, reject) => {
      let tx: IDBTransaction
      try {
        tx = db!.transaction(VOICE_STORE_NAME, 'readwrite')
      } catch (err) {
        reject(err)
        return
      }
      let firstError: unknown = null
      const rememberError = (err: unknown) => {
        if (!err) return
        if (isQuotaError(err) || firstError === null) firstError = err
      }
      tx.oncomplete = () => resolve()
      tx.onerror = (event) => {
        const target = event.target as { error?: unknown } | null
        rememberError(target?.error ?? tx.error)
      }
      tx.onabort = () => {
        rememberError(tx.error)
        reject(firstError ?? new DOMException('Voice draft transaction aborted', 'AbortError'))
      }
      try {
        const req = tx.objectStore(VOICE_STORE_NAME).put(record, VOICE_DRAFT_KEY)
        req.onerror = () => rememberError(req.error)
      } catch (err) {
        rememberError(err)
        try { tx.abort() } catch { /* transaction may already be inactive */ }
        reject(err)
      }
    })
    return { saved: true }
  } catch (err) {
    if (isQuotaError(err)) {
      return { saved: false, error: STORAGE_FULL_ERROR }
    }
    return { saved: false, error: storageFailureCopy(err) }
  } finally {
    db?.close()
  }
}

/** Load the pending voice draft from IndexedDB, or `null` when absent/invalid/unavailable. */
export async function loadVoiceDraft(): Promise<VoiceDraft | null> {
  let db: IDBDatabase | null = null
  try {
    db = await openVoiceDb()
    if (!db.objectStoreNames.contains(VOICE_STORE_NAME)) return null
    const value = await new Promise<unknown>((resolve, reject) => {
      const tx = db!.transaction(VOICE_STORE_NAME, 'readonly')
      const req = tx.objectStore(VOICE_STORE_NAME).get(VOICE_DRAFT_KEY)
      let reqError: unknown = null
      req.onerror = () => { reqError = req.error }
      tx.oncomplete = () => resolve(req.result)
      tx.onabort = () => reject(reqError ?? tx.error)
      tx.onerror = () => reject(reqError ?? tx.error)
    })
    return isVoiceDraft(value) ? value : null
  } catch {
    return null
  } finally {
    db?.close()
  }
}

/** Remove the pending voice draft from IndexedDB. Safe no-op when absent or unavailable. */
export async function clearVoiceDraft(): Promise<void> {
  let db: IDBDatabase | null = null
  try {
    db = await openVoiceDb()
    if (!db.objectStoreNames.contains(VOICE_STORE_NAME)) return
    await new Promise<void>((resolve, reject) => {
      const tx = db!.transaction(VOICE_STORE_NAME, 'readwrite')
      const req = tx.objectStore(VOICE_STORE_NAME).delete(VOICE_DRAFT_KEY)
      let reqError: unknown = null
      req.onerror = () => { reqError = req.error }
      tx.oncomplete = () => resolve()
      tx.onabort = () => reject(reqError ?? tx.error)
      tx.onerror = () => reject(reqError ?? tx.error)
    })
  } catch {
    /* ignore unavailable or already-cleared storage */
  } finally {
    db?.close()
  }
}

/** Map MDN SpeechRecognitionErrorEvent.error and microphone error codes to user-facing copy (spec-v3 Sections 3 & 8). */
export function voiceErrorCopy(code: string): string {
  switch (code.trim().toLowerCase()) {
    case 'not-allowed':
    case 'service-not-allowed':
    case 'notallowederror':
    case 'permissiondeniederror':
      return 'Microphone blocked. Allow it in the browser settings.'
    case 'audio-capture':
    case 'notfounderror':
    case 'devicesnotfounderror':
      return 'No microphone found on this device.'
    case 'network':
      return 'Offline. Saved on this device — retries automatically when online, or tap Retry.'
    case 'no-speech':
      return 'Converting the recording…'
    case 'notreadableerror':
    case 'trackstarterror':
      return 'Microphone is busy in another app. Close it and try again.'
    case 'aborted':
      return 'Dictation stopped.'
    case 'language-not-supported':
      return 'Dictation language is not supported on this device. Try typing instead.'
    case 'bad-grammar':
      return 'Could not read that dictation. Try again or type your command.'
    default:
      return 'Voice input failed. Try again or type your command.'
  }
}

function resolveAudioMime(draft: Pick<VoiceDraft, 'mimeType' | 'chunks'>): string {
  const candidates = [draft.mimeType, ...draft.chunks.map(chunk => chunk.type)]
  for (const raw of candidates) {
    const cleaned = typeof raw === 'string' ? raw.trim().toLowerCase() : ''
    if (!cleaned.startsWith('audio/')) continue
    const probe = new Blob([], { type: cleaned })
    if (probe.type.startsWith('audio/')) return probe.type
  }
  return 'audio/webm'
}

/**
 * Convert a saved voice draft's audio chunks via Tether's `POST /mobile/api/transcribe` endpoint.
 * Matches `useDictation.ts` and `server/server.py` (`do_transcribe`): sends the combined raw audio
 * `Blob` directly with `Content-Type: audio/*`, `X-Codex-Mobile: 1`, and `credentials: 'same-origin'`
 * (handled by `api.ts`'s raw-Blob `request()` path) with a 60 s timeout.
 */
export async function transcribeDraftBlob(api: Api, draft: VoiceDraft, signal?: AbortSignal): Promise<string> {
  const mimeType = resolveAudioMime(draft)
  const audio = new Blob(draft.chunks, { type: mimeType })
  if (audio.size === 0) {
    throw new Error('The recording is empty.')
  }
  if (audio.size > MAX_VOICE_AUDIO_BYTES) {
    throw new Error('The recording is too long.')
  }
  const reply = await api<{ text?: string }>('transcribe', audio, signal, undefined, VOICE_TRANSCRIBE_TIMEOUT_MS)
  return typeof reply?.text === 'string' ? reply.text.trim() : ''
}
