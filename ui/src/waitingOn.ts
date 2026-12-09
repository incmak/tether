import type { Pane, PaneWatch } from './api'
import { needsMak } from './helperTabs'

/** What a tab waits on (B1244): the open tabs it started whose work has not reached it yet, and the watches it owns.
 * All of it comes from Tether's records: the start record (`parent`, `reported`), the state list and the watch store. */
export type WaitState = 'needs' | 'working' | 'stopped' | 'idle' | 'asleep'
export interface WaitTab { pane: Pane; state: WaitState }
export interface WaitingOn { tabs: WaitTab[]; watches: PaneWatch[] }

export const waitStateLabel: Record<WaitState, string> = { needs: 'Needs you', working: 'Working', stopped: 'Stopped', idle: 'Idle', asleep: 'Asleep' }

function waitState(child: Pane): WaitState {
  if (needsMak(child)) return 'needs'
  if (child.state === 'Working') return 'working'
  if (child.state === 'Stopped') return 'stopped'
  return child.sleeping ? 'asleep' : 'idle'
}

/** A started tab counts while it works, needs you or stopped. A calm tab counts only while its last finished turn
 * has not reached the tab that started it (`reported` older than `finished`). A linked reviewer's reply goes to its
 * worker at once, so a calm reviewer never counts. */
export function startedTabs(pane: Pane, panes: Pane[]): WaitTab[] {
  return panes.filter(child => child.parent === pane.id && child.id !== pane.id && !child.done).flatMap(child => {
    const state = waitState(child)
    if (state === 'idle' || state === 'asleep') {
      if (pane.reviewers?.includes(child.id)) return []
      if (child.finished == null || (child.reported ?? 0) >= child.finished) return []
    }
    return [{ pane: child, state }]
  })
}

export function waitingOn(pane: Pane, panes: Pane[]): WaitingOn | null {
  const tabs = startedTabs(pane, panes)
  const watches = pane.watches ?? []
  return tabs.length || watches.length ? { tabs, watches } : null
}

const count = (n: number, one: string) => `${n} ${one}${n === 1 ? '' : 's'}`

/** "Waiting on 2 tabs and 1 watch". */
export function waitingSummary(waiting: WaitingOn) {
  return `Waiting on ${[waiting.tabs.length ? count(waiting.tabs.length, 'tab') : '', waiting.watches.length ? count(waiting.watches.length, 'watch').replace(/watchs$/, 'watches') : '']
    .filter(Boolean).join(' and ')}`
}

/** The watch's state in the Watches sheet's words; a running watch shows nothing extra. */
export function watchStateLabel(watch: PaneWatch) {
  return watch.state === 'failed' ? 'Stopped after repeated crashes' : watch.state === 'backoff' ? 'Starting' : ''
}

/** pane ID -> what it waits on, for every tab that waits on something: one pass over the list for the sidebar and Home. */
export function waitingIndex(panes: Pane[]): Map<string, WaitingOn> {
  const byParent = new Map<string, Pane[]>()
  for (const child of panes) if (child.parent) byParent.set(child.parent, [...byParent.get(child.parent) ?? [], child])
  const index = new Map<string, WaitingOn>()
  for (const pane of panes) {
    const found = waitingOn(pane, byParent.get(pane.id) ?? [])
    if (found) index.set(pane.id, found)
  }
  return index
}

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`

/** The composer badge (B1248): the count, the mark that must show without opening it, and its accessible name.
 * A tab that needs you wins the mark; else a stopped tab or a watch that stopped after crashes.
 * The name starts with the text the pill shows (WCAG 2.5.3): "3 waiting: 1 tab, 2 watches. 1 needs you" */
export function waitingBadge(waiting: WaitingOn) {
  const needs = waiting.tabs.filter(tab => tab.state === 'needs').length
  const stopped = waiting.tabs.filter(tab => tab.state === 'stopped').length + waiting.watches.filter(watch => watch.state === 'failed').length
  const total = waiting.tabs.length + waiting.watches.length
  const parts = [waiting.tabs.length ? plural(waiting.tabs.length, 'tab', 'tabs') : '', waiting.watches.length ? plural(waiting.watches.length, 'watch', 'watches') : ''].filter(Boolean)
  const alerts = [needs ? `${needs} ${needs === 1 ? 'needs' : 'need'} you` : '', stopped ? `${stopped} stopped` : ''].filter(Boolean)
  const mark: WaitState | null = needs ? 'needs' : stopped ? 'stopped' : null
  return { total, mark, label: `${total} waiting: ${parts.join(', ')}${alerts.length ? `. ${alerts.join(', ')}` : ''}` }
}
