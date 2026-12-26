import type { FileList, FileSearch } from './files'

// The last folders and searches. A visit shows them at once, then loads them again. Nothing from the secret-folder window goes in here.
const LIMIT = 30
/** attempt -1: from an earlier visit, not from a load of this screen. */
export interface Listing { key: string; attempt: number; data?: FileList | FileSearch; error?: string; status?: number }
const kept = new Map<string, Listing & { data: FileList | FileSearch }>()
export const peekListing = (key: string): Listing | null => kept.get(key) ?? null
/** Keep a listing. Returns the old object when nothing changed, so the rows do not render again. */
export function keepListing<T extends FileList | FileSearch>(key: string, data: T): T {
  const old = kept.get(key)?.data
  const same = !!old && JSON.stringify(old) === JSON.stringify(data)
  kept.delete(key)
  kept.set(key, { key, attempt: -1, data: same ? old : data })
  if (kept.size > LIMIT) kept.delete(kept.keys().next().value!)
  return same ? old as T : data
}
