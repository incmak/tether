// Client for the Share file store: GET/POST /mobile/api/share/... (server/share_api.py).
import { ApiError, reach, request } from './api'

export type ShareKind = 'image' | 'video' | 'audio' | 'pdf' | 'text' | 'other'
/** 'you' for your uploads, 'agent:NAME' for files an agent put in Share. */
export type ShareSource = 'you' | `agent:${string}`
export interface ShareFile {
  id: string; name: string; size: number; mime: string; kind: ShareKind
  created: string; modified: string; has_thumb: boolean; source: ShareSource
  width?: number; height?: number; duration?: number; deleted_at?: string
}
export interface ShareUsage { used: number; quota: number; count: number }
export interface ShareList { files: ShareFile[]; next: string | null; usage: ShareUsage }
export type ShareFilter = 'all' | 'image' | 'video' | 'audio' | 'doc' | 'other'

const BASE = '/mobile/api/share/'
export const rawUrl = (id: string, download = false) => `${BASE}raw/${encodeURIComponent(id)}${download ? '?download=1' : ''}`
export const thumbUrl = (file: ShareFile) => `${BASE}thumb/${encodeURIComponent(file.id)}?v=${encodeURIComponent(file.modified)}`

export function listShare(options: { kind?: ShareFilter; q?: string; source?: 'all' | 'you' | 'agent'; cursor?: string | null; limit?: number; trash?: boolean }, signal?: AbortSignal) {
  const query = new URLSearchParams({ kind: options.kind ?? 'all', limit: String(options.limit ?? 60) })
  if (options.q) query.set('q', options.q)
  if (options.source && options.source !== 'all') query.set('source', options.source)
  if (options.cursor) query.set('cursor', options.cursor)
  if (options.trash) query.set('trash', '1')
  return request<ShareList>(`share/list?${query}`, undefined, signal)
}

export const textPreview = async (id: string, signal?: AbortSignal) => {
  const response = await reach(`${BASE}raw/${encodeURIComponent(id)}?text=1`, { credentials: 'same-origin', signal })
  if (!response.ok) throw new ApiError(response.status, 'Could not load the text.')
  return response.text()
}

export const renameShare = (id: string, name: string) => request<{ ok: true; files: ShareFile[] }>('share/rename', { id, name })
export const trashShare = (ids: string[]) => request<unknown>('share/delete', { ids })
export const restoreShare = (ids: string[]) => request<unknown>('share/restore', { ids })
/** Copies the file where the agent can read it. Returns the path for an @mention. */
export const shareToChat = (id: string) => request<{ path: string }>('share/to-chat', { id }, undefined, undefined, 60000)

const write = (xhr: XMLHttpRequest) => { xhr.withCredentials = true; xhr.setRequestHeader('X-Codex-Mobile', '1') }
const fail = (xhr: XMLHttpRequest) => {
  let message = `Upload failed (${xhr.status || 'no connection'}).`
  try { message = JSON.parse(xhr.responseText).error || message } catch { /* not JSON */ }
  return new ApiError(xhr.status, message)
}

export interface UploadMeta { width?: number; height?: number; duration?: number }
/** Sends one file as the raw request body. onProgress gets the bytes sent so far. */
export function uploadShare(file: File, meta: UploadMeta, onProgress: (sent: number) => void, signal?: AbortSignal) {
  return new Promise<ShareFile>((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('POST', `${BASE}upload`)
    write(xhr)
    xhr.setRequestHeader('X-File-Name', encodeURIComponent(file.name))
    xhr.setRequestHeader('X-File-Type', file.type || 'application/octet-stream')
    for (const [key, value] of Object.entries(meta)) if (value != null && Number.isFinite(value)) xhr.setRequestHeader(`X-${key[0].toUpperCase()}${key.slice(1)}`, String(Math.round(value * 1000) / 1000))
    xhr.upload.onprogress = event => onProgress(event.loaded)
    xhr.onload = () => xhr.status >= 200 && xhr.status < 300 ? resolve(JSON.parse(xhr.responseText).file) : reject(fail(xhr))
    xhr.onerror = () => reject(fail(xhr))
    xhr.onabort = () => reject(new DOMException('Upload stopped.', 'AbortError'))
    signal?.addEventListener('abort', () => xhr.abort(), { once: true })
    xhr.send(file)
  })
}

export async function putThumb(id: string, blob: Blob) {
  const response = await reach(`${BASE}thumb/${encodeURIComponent(id)}`, {
    method: 'POST', credentials: 'same-origin', body: blob,
    headers: { 'Content-Type': blob.type, 'X-Codex-Mobile': '1' },
  })
  const data = await response.json().catch(() => ({}))
  if (!response.ok) throw new ApiError(response.status, data.error || 'Could not save the preview.')
  return data.file as ShareFile
}

/** Reads the size and length of a photo or video, and draws a JPEG thumbnail (longest side 480 px). */
export async function inspect(file: File): Promise<{ meta: UploadMeta; thumb?: Blob }> {
  const url = URL.createObjectURL(file)
  try {
    if (file.type.startsWith('image/')) {
      const bitmap = await createImageBitmap(file).catch(() => null)
      if (!bitmap) return { meta: {} }
      const meta = { width: bitmap.width, height: bitmap.height }
      return { meta, thumb: await draw(bitmap, bitmap.width, bitmap.height) ?? undefined }
    }
    if (file.type.startsWith('video/') || file.type.startsWith('audio/')) {
      const video = document.createElement(file.type.startsWith('video/') ? 'video' : 'audio')
      video.preload = 'metadata'; video.muted = true; video.src = url
      await once(video, 'loadedmetadata')
      const meta: UploadMeta = { duration: Number.isFinite(video.duration) ? video.duration : undefined }
      if (!(video instanceof HTMLVideoElement) || !video.videoWidth) return { meta }
      meta.width = video.videoWidth; meta.height = video.videoHeight
      video.currentTime = Math.min(1, (video.duration || 0) / 3)
      await once(video, 'seeked')
      return { meta, thumb: await draw(video, video.videoWidth, video.videoHeight) ?? undefined }
    }
    if (file.type === 'application/pdf' || /\.pdf$/i.test(file.name)) {
      const { pdfThumb } = await import('./sharePdf')
      return { meta: {}, thumb: await pdfThumb(url) ?? undefined }
    }
    return { meta: {} }
  } catch {
    return { meta: {} }
  } finally {
    URL.revokeObjectURL(url)
  }
}

function once(element: HTMLMediaElement, name: string) {
  return new Promise<void>((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('timeout')), 8000)
    element.addEventListener(name, () => { clearTimeout(timer); resolve() }, { once: true })
    element.addEventListener('error', () => { clearTimeout(timer); reject(new Error('media')) }, { once: true })
  })
}

function draw(source: CanvasImageSource, width: number, height: number) {
  const scale = Math.min(1, 480 / Math.max(width, height))
  const canvas = document.createElement('canvas')
  canvas.width = Math.max(1, Math.round(width * scale)); canvas.height = Math.max(1, Math.round(height * scale))
  canvas.getContext('2d')?.drawImage(source, 0, 0, canvas.width, canvas.height)
  return new Promise<Blob | null>(resolve => canvas.toBlob(resolve, 'image/jpeg', 0.8))
}

// Resumable uploads: POST share/uploads, then 8 MiB chunks to share/uploads/<id>?offset=N (server/share_api.py).
export interface ShareUpload { id: string; name: string; size: number; offset: number; mime: string; created: string; expires: number; sha256: string | null }
type UploadStatus = { upload: ShareUpload; file?: ShareFile }
export const CHUNK = 8 * 1024 * 1024
export const listUploads = (signal?: AbortSignal) => request<{ uploads: ShareUpload[] }>('share/uploads', undefined, signal).then(r => r.uploads)
export const cancelUpload = (id: string) => request<{ ok: true }>(`share/uploads/${encodeURIComponent(id)}/cancel`, {})
export type Wait = 'offline' | 'retrying' | null

const sleep = (ms: number, signal?: AbortSignal) => new Promise<void>((resolve, reject) => {
  const t = setTimeout(resolve, ms)
  signal?.addEventListener('abort', () => { clearTimeout(t); reject(new DOMException('Upload stopped.', 'AbortError')) }, { once: true })
})
const online = (signal?: AbortSignal) => navigator.onLine ? Promise.resolve() : new Promise<void>((resolve, reject) => {
  window.addEventListener('online', () => resolve(), { once: true })
  signal?.addEventListener('abort', () => reject(new DOMException('Upload stopped.', 'AbortError')), { once: true })
})

const fileHashes = new WeakMap<File, Promise<string>>()
function hashFile(file: File) {
  const cached = fileHashes.get(file)
  if (cached) return cached
  const hash = new Promise<string>((resolve, reject) => {
    const worker = new Worker(new URL('./shareHashWorker.ts', import.meta.url), { type: 'module' })
    const finish = (sha256?: string) => {
      worker.terminate()
      if (sha256) resolve(sha256)
      else reject(new Error('Share could not check this file. Add it again.'))
    }
    worker.onmessage = ({ data }) => finish(data)
    worker.onerror = () => finish()
    worker.postMessage(file)
  })
  fileHashes.set(file, hash)
  return hash
}

/** The checksum belongs to the server session and is the same on any device. */
export async function sameFile(session: ShareUpload, file: File) {
  return !!session.sha256 && session.size === file.size && session.sha256 === await hashFile(file)
}

function sendChunk(id: string, offset: number, body: Blob, sha256: string, onProgress: (sent: number) => void, signal?: AbortSignal) {
  return new Promise<{ status: number; data: Partial<UploadStatus> & { offset?: number; error?: string } }>((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('POST', `${BASE}uploads/${encodeURIComponent(id)}?offset=${offset}`)
    write(xhr)
    xhr.setRequestHeader('X-Upload-SHA256', sha256)
    xhr.upload.onprogress = event => onProgress(event.loaded)
    const done = () => { let data = {}; try { data = JSON.parse(xhr.responseText) } catch { /* not JSON */ } resolve({ status: xhr.status, data }) }
    xhr.onload = done; xhr.onerror = done; xhr.ontimeout = done
    xhr.onabort = () => reject(new DOMException('Upload stopped.', 'AbortError'))
    signal?.addEventListener('abort', () => xhr.abort(), { once: true })
    xhr.send(body)
  })
}

/**
 * Sends a file in chunks and survives dropped connections and server restarts: it waits for the network, asks the
 * server for its offset, and goes on from there. Pass `resume` to continue a session from an earlier page load.
 * Returns null when the server has no resumable route (an older server), so the caller can use uploadShare.
 */
export async function uploadResumable(file: File, meta: UploadMeta, options: {
  onProgress: (sent: number) => void; onWait: (wait: Wait) => void; onSession: (id: string) => void
  signal?: AbortSignal; resume?: ShareUpload
}): Promise<ShareFile | null> {
  const { onProgress, onWait, onSession, signal, resume } = options
  const sha256 = await hashFile(file)
  let session = resume
  if (session) {
    const matches = session.sha256 === null ? session.name === file.name : session.sha256 === sha256
    if (!matches || session.size !== file.size) throw new ApiError(422, 'Choose the same file to resume this upload.')
  }
  if (!session) {
    try {
      session = (await request<UploadStatus>('share/uploads', { name: file.name, size: file.size, sha256, mime: file.type || 'application/octet-stream', ...meta }, signal)).upload
      if (session?.sha256 !== sha256) throw new ApiError(422, 'Share could not verify this upload. Reload Tether and try again.')
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) return null
      throw e
    }
  }
  onSession(session.id)
  let offset = session.sha256 === null ? 0 : session.offset, tries = 0
  onProgress(offset)
  while (true) {
    if (!navigator.onLine) onWait('offline')
    await online(signal)
    const end = Math.min(file.size, offset + CHUNK)
    const { status, data } = await sendChunk(session.id, offset, file.slice(offset, end), sha256, sent => onProgress(offset + sent), signal)
    if (status === 200 && data.file) { onWait(null); return data.file }
    if (status === 200 && data.upload) { offset = data.upload.offset; tries = 0; onWait(null); onProgress(offset); continue }
    if (status === 409 && typeof data.offset === 'number' && data.offset !== offset && data.offset < file.size) {
      offset = data.offset; onProgress(offset); continue
    }
    // A lost or incomplete response can hide a committed file. Ask for its receipt before resending bytes.
    if (status === 0 || status === 200 || status >= 500 || status === 409) {
      onWait(navigator.onLine ? 'retrying' : 'offline')
      await sleep(Math.min(30_000, 1000 * 2 ** Math.min(tries++, 5)), signal)
      if (navigator.onLine) {
        const fresh = await request<UploadStatus>(`share/uploads/${encodeURIComponent(session.id)}`, undefined, signal).catch(error => {
          if (error instanceof ApiError && error.status === 404) throw new ApiError(404, 'This upload is no longer available. Add the file again.')
          return null
        })
        if (signal?.aborted) throw new DOMException('Upload stopped.', 'AbortError')
        if (fresh?.upload) {
          if (fresh.upload.sha256 !== null && fresh.upload.sha256 !== sha256) throw new ApiError(422, 'Choose the same file to resume this upload.')
          if (fresh.file) { onWait(null); return fresh.file }
          offset = fresh.upload.sha256 === null ? 0 : fresh.upload.offset
          onProgress(offset)
        }
      }
      continue
    }
    throw new ApiError(status, data.error || `Upload failed (${status}).`)
  }
}

/** One thumbnail at a time for files that have none (files an agent added). Failed ids are not tried again. */
const tried = new Set<string>()
let chain: Promise<unknown> = Promise.resolve()
export function backfillThumb(file: ShareFile): Promise<ShareFile | null> {
  if (file.has_thumb || tried.has(file.id)) return Promise.resolve(null)
  if (!(file.kind === 'pdf' || file.kind === 'video' || (file.kind === 'image' && file.size > 400_000))) return Promise.resolve(null)
  tried.add(file.id)
  const job = chain.then(async () => {
    const url = rawUrl(file.id)
    let blob: Blob | null = null
    if (file.kind === 'pdf') blob = await (await import('./sharePdf')).pdfThumb(url)
    else if (file.kind === 'image') {
      const bitmap = await fetch(url, { credentials: 'same-origin' }).then(r => r.ok ? r.blob() : null).then(b => b && createImageBitmap(b)).catch(() => null)
      if (bitmap) { blob = await draw(bitmap, bitmap.width, bitmap.height); bitmap.close() }
    } else {
      const video = document.createElement('video')
      video.preload = 'metadata'; video.muted = true; video.src = url
      try {
        await once(video, 'loadedmetadata')
        video.currentTime = Math.min(1, (video.duration || 0) / 3)
        await once(video, 'seeked')
        if (video.videoWidth) blob = await draw(video, video.videoWidth, video.videoHeight)
      } catch { /* the browser cannot play this video */ } finally { video.removeAttribute('src'); video.load() }
    }
    return blob ? await putThumb(file.id, blob).catch(() => null) : null
  })
  chain = job.catch(() => null)
  return job.catch(() => null)
}
