import { Sha256 } from './sha256'

/** What an editor gives its viewer. dirty: the text differs from the clean point now; onDirty can report that later.
 *  saved: the text that a save wrote is the new clean point. Text typed during the save stays dirty. */
export type EditorHandle = { text: () => string; dirty: () => boolean; saved: (text: string) => void }

export type EditorProps = {
  /** The text the editor starts with. The editor reports dirty against it. */
  initial: string
  path: string
  line?: number
  handleRef: React.RefObject<EditorHandle | null>
  onDirty: (dirty: boolean) => void
  onSave: () => void
}

export class SaveError extends Error {
  code: string
  constructor(message: string, code = '') { super(message); this.code = code }
}

/** POST /mobile/api/files/save. base is the SHA-256 of the bytes on disk; the answer carries the new one.
 *  A file that changed on disk since base fails with code "changed". */
export async function saveText(path: string, session: string | null, text: string, base: string): Promise<string> {
  let response: Response
  try {
    response = await fetch('/mobile/api/files/save', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-Codex-Mobile': '1' },
      body: JSON.stringify({ path, ...(session ? { session } : {}), text, base }),
      signal: AbortSignal.timeout(20000),
    })
  } catch { throw new SaveError('Could not reach Tether. Your edits are still here. Try again.', 'unreachable') }
  const data = await response.json().catch(() => ({})) as { base?: string; error?: string; code?: string }
  if (!response.ok || typeof data.base !== 'string') throw new SaveError(data.error || `Save failed (${response.status}). Try again.`, data.code)
  return data.base
}

/** Lowercase hex SHA-256. crypto.subtle exists only on https and localhost, so plain-http hosts use the small fallback. */
export async function sha256Hex(bytes: Uint8Array): Promise<string> {
  if (globalThis.crypto?.subtle) {
    const digest = await crypto.subtle.digest('SHA-256', bytes as Uint8Array<ArrayBuffer>)
    return [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, '0')).join('')
  }
  const hash = new Sha256()
  hash.update(bytes)
  return hash.hex()
}
