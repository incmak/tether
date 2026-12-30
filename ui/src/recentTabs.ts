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

type Ids = { has(id: string): boolean }

/**
 * Drop the tabs that closed. All windows of a browser share the saved lists, and a hidden window can know older or
 * newer tabs than this one. So a tab this window never knew stays; `known` is what it knew before, or undefined on
 * its first look, when its tab list is fresh.
 */
export function dropClosed(list: string[], live: Ids, known?: Ids): string[] {
  const next = list.filter(id => live.has(id) || (known !== undefined && !known.has(id)))
  return next.length === list.length ? list : next
}

export function recordRecent(list: string[], id: string): string[] {
  return list.includes(id) ? list : [id, ...list]
}

export function removeRecent(list: string[], id: string): string[] {
  return list.filter(item => item !== id)
}

export function dismissRecent(list: string[], id: string): string[] {
  return [...list.filter(item => item !== id), id]
}

export function undismissRecent(list: string[], id: string): string[] {
  return list.includes(id) ? list.filter(item => item !== id) : list
}

/**
 * Keep the user's saved tab order stable while seeding/prepending genuinely new open tabs
 * in last-opened order. Clicking an already-open tab never moves it. It keeps saved tabs that `panes` does not have:
 * if each window removed them, two windows with different tabs would rewrite the shared list without end (B1994).
 */
export function syncRecentOrder(list: string[], panes: Pane[], dismissed: string[] = []): string[] {
  const hidden = new Set(dismissed)
  const kept: string[] = []
  const seen = new Set<string>()
  for (const id of list) {
    if (!seen.has(id) && !hidden.has(id)) {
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
