import { Sha256 } from './sha256'
import { zonedTime } from './zone'

// Command history data (server: command_history.py) and the pure helpers of CommandHistory.tsx.
export interface HistoryEntry {
  id: string; time: number; channel: 'typed' | 'dictation' | 'conversation'; source?: string
  text?: string; answer?: string; call?: string; turn?: number; project?: string; device?: string
  route?: { kind?: string; task?: string; target?: string }
  result?: { status?: string; reason?: string }
}

/** A record's identity: an id can come back in another month, so the time is part of it (as on the server). */
export const recordKey = (entry: Pick<HistoryEntry, 'id' | 'time'>) => `${entry.time}:${entry.id}`

/** The token that names exactly these records, the same as command_history.confirmation on the server:
 *  SHA-256 of the "time:id" lines sorted by time, then id. */
export function confirmation(entries: Pick<HistoryEntry, 'id' | 'time'>[]) {
  const lines = [...entries].sort((a, b) => a.time - b.time || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0)).map(recordKey)
  const hash = new Sha256()
  hash.update(new TextEncoder().encode(lines.join('\n')))
  return hash.hex()
}

/** One turn: your words and the answers that share its call and turn. Entries without a turn stand alone. */
export interface Exchange { key: string; time: number; entries: HistoryEntry[] }
export function exchanges(entries: HistoryEntry[]) {
  const groups: Exchange[] = []
  const byTurn = new Map<string, Exchange>()
  for (const entry of entries) {
    const turn = entry.call && entry.turn !== undefined ? `${entry.call}:${entry.turn}` : ''
    const group = turn ? byTurn.get(turn) : undefined
    if (group) { group.entries.push(entry); group.time = Math.max(group.time, entry.time); continue }
    const fresh = { key: turn || recordKey(entry), time: entry.time, entries: [entry] }
    if (turn) byTurn.set(turn, fresh)
    groups.push(fresh)
  }
  // Your words first, then the answers in the order they came.
  for (const group of groups) group.entries.sort((a, b) => (a.text ? 0 : 1) - (b.text ? 0 : 1) || a.time - b.time)
  return groups
}

/** A date input value (YYYY-MM-DD) → ms at the start of that day in Tether's zone. `end`: the last ms of that day. */
export function dayEdge(value: string, zone: string, end = false) {
  const [year, month, day] = value.split('-').map(Number)
  if (!year || !month || !day) return undefined
  return end ? zonedTime(year, month - 1, day + 1, 0, 0, zone) - 1 : zonedTime(year, month - 1, day, 0, 0, zone)
}
