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

export function shownRecent(list: string[], panes: Pane[], archivedTabs: Record<string, ArchivedTab>, selectedId: string | undefined): Pane[] {
  const live = new Map(panes.map(pane => [pane.id, pane]))
  return [...new Set(list)].flatMap(id => {
    const pane = live.get(id)
    return pane && (id === selectedId || !isTabArchived(pane, archivedTabs)) ? [pane] : []
  })
}
