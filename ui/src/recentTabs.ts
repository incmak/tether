import type { Pane } from './api'
import type { ArchivedTab } from './prefs'
import { isTabArchived } from './tabArchive'

export const RECENT_MAX = 30

/** Parse numeric tmux pane id ("%2108" -> 2108) to sort newly opened panes in last-opened order. */
export function paneOrderNumber(id: string): number {
  const match = /^%(\d+)$/.exec(id)
  return match ? Number(match[1]) : -1
}

function byLastOpened(a: Pane, b: Pane): number {
  const diff = paneOrderNumber(b.id) - paneOrderNumber(a.id)
  if (diff !== 0) return diff
  return (b.since ?? 0) - (a.since ?? 0)
}

export function recordRecent(list: string[], id: string, liveIds: { has(id: string): boolean }): string[] {
  if (list.includes(id)) return list
  return [id, ...list.filter(item => liveIds.has(item))]
}

export function removeRecent(list: string[], id: string): string[] {
  return list.filter(item => item !== id)
}

export function dismissRecent(list: string[], id: string, liveIds?: { has(id: string): boolean }): string[] {
  const kept = liveIds ? list.filter(item => item !== id && liveIds.has(item)) : list.filter(item => item !== id)
  return [...kept, id]
}

export function undismissRecent(list: string[], id: string, liveIds?: { has(id: string): boolean }): string[] {
  if (!list.includes(id) && (!liveIds || list.every(item => liveIds.has(item)))) return list
  return list.filter(item => item !== id && (!liveIds || liveIds.has(item)))
}

/**
 * Keep the user's saved tab order stable while seeding/prepending genuinely new open tabs
 * in last-opened order. Clicking an already-open tab never moves it.
 */
export function syncRecentOrder(list: string[], panes: Pane[], dismissed: string[] = []): string[] {
  const live = new Set(panes.map(pane => pane.id))
  const hidden = new Set(dismissed)
  const kept: string[] = []
  const seen = new Set<string>()
  for (const id of list) {
    if (!seen.has(id) && live.has(id) && !hidden.has(id)) {
      seen.add(id)
      kept.push(id)
    }
  }
  const added = panes
    .filter(pane => !seen.has(pane.id) && !hidden.has(pane.id) && !pane.task)
    .sort(byLastOpened)
    .map(pane => pane.id)
  const next = added.length ? [...added, ...kept] : kept
  if (next.length === list.length && next.every((id, index) => id === list[index])) return list
  return next
}

/** Commit a drag-reordered sequence of visible tab IDs into the saved recent order. */
export function reorderRecent(list: string[], visibleIds: string[]): string[] {
  const shown = new Set(visibleIds)
  const out: string[] = []
  let at = 0
  for (const id of list) {
    if (shown.has(id)) {
      if (at < visibleIds.length) out.push(visibleIds[at++])
    } else if (!out.includes(id)) {
      out.push(id)
    }
  }
  while (at < visibleIds.length) out.push(visibleIds[at++])
  return out
}

export function shownRecent(
  list: string[],
  panes: Pane[],
  archivedTabs: Record<string, ArchivedTab>,
  selectedId: string | undefined,
  dismissed: string[] = [],
): Pane[] {
  const hidden = new Set(dismissed)
  const live = new Map(panes.map(pane => [pane.id, pane]))
  const seen = new Set<string>()
  const out: Pane[] = []
  for (const id of new Set(list)) {
    if (hidden.has(id) && id !== selectedId) continue
    const pane = live.get(id)
    if (pane && (id === selectedId || !isTabArchived(pane, archivedTabs))) {
      seen.add(id)
      out.push(pane)
    }
  }
  const remaining = panes
    .filter(pane => !seen.has(pane.id) && (!hidden.has(pane.id) || pane.id === selectedId) && (!pane.task || pane.id === selectedId) && (pane.id === selectedId || !isTabArchived(pane, archivedTabs)))
    .sort(byLastOpened)
  for (const pane of remaining) {
    seen.add(pane.id)
    out.push(pane)
  }
  return out
}
