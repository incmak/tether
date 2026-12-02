import { Sha256 } from './sha256'
import { zonedTime } from './zone'

// Command history data (server: command_history.py) and the pure helpers of CommandHistory.tsx.
export interface HistoryEntry {
  id: string; time: number; channel: 'typed' | 'dictation' | 'conversation'; source?: string
  text?: string; answer?: string; call?: string; turn?: number; project?: string; device?: string
  route?: { kind?: string; task?: string; target?: string }
  result?: { status?: string; reason?: string }
  /** The token of the stored line (GET answers only; command_history.line_token). */
  token?: string
}

/** A record's identity: an id can come back in another month, so the time is part of it (as on the server). */
export const recordKey = (entry: Pick<HistoryEntry, 'id' | 'time'>) => `${entry.time}:${entry.id}`

/** The token that confirms exactly these stored lines, the same as command_history.confirmation on the server:
 *  SHA-256 of the entries' line tokens, sorted, one per line. Undefined when an entry came without its token. */
export function confirmation(entries: Pick<HistoryEntry, 'token'>[]) {
  const tokens = entries.map(entry => entry.token)
  if (tokens.some(token => typeof token !== 'string' || !/^[0-9a-f]{64}$/.test(token))) return undefined
  const hash = new Sha256()
  hash.update(new TextEncoder().encode((tokens as string[]).sort().join('\n')))
  return hash.hex()
}

/** One turn: your words and the answers that share its call and turn. Entries without a turn stand alone. */
export interface Exchange { key: string; time: number; entries: HistoryEntry[] }
export function exchanges(entries: HistoryEntry[]) {
  const groups: Exchange[] = []
  const byTurn = new Map<string, Exchange>()
  for (const entry of entries) {
    // Prefixed, so a turn key never equals a record key.
    const turn = entry.call && entry.turn !== undefined ? `turn:${entry.call}:${entry.turn}` : ''
    const group = turn ? byTurn.get(turn) : undefined
    if (group) { group.entries.push(entry); group.time = Math.max(group.time, entry.time); continue }
    const fresh = { key: turn || `record:${recordKey(entry)}`, time: entry.time, entries: [entry] }
    if (turn) byTurn.set(turn, fresh)
    groups.push(fresh)
  }
  // Your words first, then the answers in the order they came.
  for (const group of groups) group.entries.sort((a, b) => (a.text ? 0 : 1) - (b.text ? 0 : 1) || a.time - b.time)
  return groups
}

/** A row and its exact stored records (key and line token). A delete question belongs to this, so it closes when the
 *  row gains or loses a record, or a record's stored line changes. */
export const rowRecords = (exchange: Exchange) => `${exchange.key}\n${exchange.entries.map(entry => `${recordKey(entry)}:${entry.token ?? ''}`).sort().join('\n')}`

/** A date input value (YYYY-MM-DD) → ms at the start of that day in Tether's zone. `end`: the last ms of that day. */
export function dayEdge(value: string, zone: string, end = false) {
  const [year, month, day] = value.split('-').map(Number)
  if (!year || !month || !day) return undefined
  return end ? zonedTime(year, month - 1, day + 1, 0, 0, zone) - 1 : zonedTime(year, month - 1, day, 0, 0, zone)
}
