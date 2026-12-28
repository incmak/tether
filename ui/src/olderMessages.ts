import type { ChatData, ChatMessage } from './api'

// The poll and the stream resend only the newest LIVE_ROWS rows. Rows before them load once, a page at a time, and stay
// here in front of the live ones (B1931). A chat at its end lets go of far rows once it holds more than REST_MAX.
export const LIVE_ROWS = 40
const REST_MAX = 400
const REST_KEEP = 100

export interface Joined {
  source: ChatData | undefined  // the live answer that these rows end with
  rows: ChatMessage[]
  /** Rows on the server before the first one here. */
  earlier: number
  /** The live rows moved on past the rows here: the rows between `until` and `before` are missing. */
  gap: { before: string; until: string } | null
}

const fresh = (source: ChatData | undefined): Joined => ({ source, rows: source?.messages ?? [], earlier: source?.earlier ?? 0, gap: null })

/** Put a new live answer behind the rows that came before it. */
export function joinLive(shown: Joined | undefined, source: ChatData | undefined, atEnd: boolean): Joined {
  const live = source?.messages
  if (!shown?.source || !source || !live?.length || shown.source.thread !== source.thread || shown.source.session !== source.session) return fresh(source)
  if (live === shown.source.messages) return { ...shown, source }
  const places = new Map(shown.rows.map((row, index) => [row.id, index]))
  const meets = live.find(row => places.has(row.id))
  if (!meets) {
    if (atEnd) return fresh(source)
    return { source, rows: [...shown.rows, ...live], earlier: shown.earlier, gap: { before: live[0].id, until: shown.gap?.until ?? shown.rows[shown.rows.length - 1].id } }
  }
  const at = places.get(meets.id)!
  if (shown.rows[at].time !== meets.time) return fresh(source)  // the same id names another message: a new transcript
  const ids = new Set(live.map(row => row.id))
  let before = shown.rows.slice(0, at).filter(row => !ids.has(row.id)), gap = shown.gap
  if (!before.length) return fresh(source)
  let earlier = shown.earlier
  if (atEnd && before.length > REST_MAX) {
    earlier += before.length - REST_KEEP
    before = before.slice(-REST_KEEP)
    if (gap) return fresh(source)
  }
  if (gap && ids.has(gap.before)) gap = { ...gap, before: live[0].id }
  return { source, rows: [...before, ...live], earlier, gap }
}

/** Put a page of older rows in front of the row `before`. Row ids repeat between conversations, so `thread` must match. */
export function joinPage(shown: Joined, thread: string | null, before: string, page: ChatMessage[], earlier: number): Joined {
  if ((shown.source?.thread ?? null) !== thread) return shown
  const at = shown.rows.findIndex(row => row.id === before)
  if (at < 0) return shown
  const rest = shown.rows.slice(at), later = new Set(rest.map(row => row.id)), added = page.filter(row => !later.has(row.id))
  const ids = new Set(added.map(row => row.id))
  const met = shown.rows.slice(0, at).findIndex(row => ids.has(row.id))
  const head = shown.rows.slice(0, met < 0 ? at : met)
  // A page that fills a gap also repeats a few rows from before it.
  const from = head.length ? Math.max(0, added.findIndex(row => row.id === shown.rows[met]?.id)) : 0
  return { ...shown, rows: [...head, ...added.slice(from), ...rest], earlier: head.length ? shown.earlier : earlier, gap: shown.gap?.before === before ? null : shown.gap }
}

/** Whether `next` has more rows than `shown` above the row `id`. A fold (watchCycles.ts) is named after its first row. */
export function addedAbove(shown: Joined, next: Joined, shownId: string) {
  const id = shownId.replace(/^watch:/, '')
  const above = (joined: Joined) => joined.rows.findIndex(row => row.id === id)
  return above(shown) >= 0 && above(next) > above(shown)
}

// The rows of chats that were left while the reader was up in them, so coming back lands on the same row.
const left = new Map<string, Joined>()
export const leftRows: ReadonlyMap<string, Joined> = left

export function rememberRows(pane: string, joined: Joined | null) {
  left.delete(pane)
  if (!joined) return
  left.set(pane, joined)
  if (left.size > 8) left.delete(left.keys().next().value!)
}
