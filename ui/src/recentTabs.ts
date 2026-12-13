import type { Pane } from './api'
import type { ArchivedTab } from './prefs'
import { isTabArchived } from './tabArchive'

export const RECENT_MAX = 30

export function recordRecent(list: string[], id: string, liveIds: { has(id: string): boolean }): string[] {
  if (list.includes(id)) return list
  return [id, ...list.filter(item => liveIds.has(item))].slice(0, RECENT_MAX)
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
  for (const pane of panes) {
    if (seen.has(pane.id) || (hidden.has(pane.id) && pane.id !== selectedId)) continue
    if (pane.task && pane.id !== selectedId) continue
    if (pane.id !== selectedId && isTabArchived(pane, archivedTabs)) continue
    seen.add(pane.id)
    out.push(pane)
  }
  return out
}
