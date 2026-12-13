import type { WorkBoard } from './work'

// Only for JSON responses. Versions alone miss changes such as a card's file position
// or a feed error. Stop at shared branches and compare arrays in order.
export function sameData(a: unknown, b: unknown): boolean {
  if (a === b) return true
  if (!a || !b || typeof a !== 'object' || typeof b !== 'object') return false
  if (Array.isArray(a)) return Array.isArray(b) && a.length === b.length && a.every((value, i) => sameData(value, b[i]))
  if (Array.isArray(b)) return false
  const keys = Object.keys(a)
  return keys.length === Object.keys(b).length && keys.every(key =>
    Object.prototype.hasOwnProperty.call(b, key) && sameData((a as Record<string, unknown>)[key], (b as Record<string, unknown>)[key]))
}

export function shareBoard(previous: WorkBoard | undefined, next: WorkBoard): WorkBoard {
  if (!previous) return next
  const old = previous.backlog, incoming = next.backlog
  if (old && incoming) {
    const byId = new Map(old.items.map(item => [item.id, item]))
    const items = incoming.items.map(item => {
      const prior = byId.get(item.id)
      return prior && sameData(prior, item) ? prior : item
    })
    const unchanged = items.length === old.items.length && items.every((item, i) => item === old.items[i])
    const backlog = { ...incoming, items: unchanged ? old.items : items }
    next = { ...next, backlog: sameData(old, backlog) ? old : backlog }
  }
  return sameData(previous, next) ? previous : next
}
