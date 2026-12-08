import { useCallback, useEffect, useRef, useState } from 'react'
import type { Api, Pane } from './api'
import type { PanelLayout } from './prefs'
import type { Snap } from './paneHistory'
import { paneTitle } from './Sidebar'
import { field, scoreWords, searchWords } from './search'

// Saved layouts (B1211): a desktop layout with its tabs under a name, kept on the server (server/saved_layouts.py)
// so every device shares it. A saved layout is a Snap (paneHistory.ts) plus a name. Each tab also keeps its folder,
// thread and name: tmux reuses pane ids after a restart, and a resumed chat gets a new pane.

export const SAVED_PATH = 'saved-layouts'
export const MAX_NAME = 60

export interface SavedTab { pane: string; name: string; dir: string; thread: string | null; session: string; agent: string }
export interface SavedLayout { id: string; name: string; snap: Snap; tabs: SavedTab[]; created: number; updated: number; used: number }
interface Listing { layouts: SavedLayout[]; layout?: SavedLayout }

/** What to store for each tab of a layout. Tabs that Tether no longer lists keep a bare entry. */
export function tabsOf(snap: Snap, panes: Pane[]): SavedTab[] {
  return snap.panes.map(id => {
    const pane = panes.find(item => item.id === id)
    return { pane: id, name: pane ? paneTitle(pane) || pane.label : '', dir: pane?.dir ?? '', thread: pane?.thread ?? null, session: pane?.tmux_session ?? '', agent: pane?.agent ?? '' }
  })
}

/** A name to start from: the tabs' names, as far as they fit. */
export function suggestName(tabs: SavedTab[], taken: SavedLayout[]): string {
  const words = tabs.map(tab => tab.name.trim()).filter(Boolean)
  let name = ''
  for (const word of words) {
    const next = name ? `${name} · ${word}` : word
    if (next.length > MAX_NAME) break
    name = next
  }
  name ||= 'Layout'
  const used = new Set(taken.map(item => item.name.toLowerCase()))
  if (!used.has(name.toLowerCase())) return name
  for (let n = 2; ; n++) {
    const numbered = `${name.slice(0, MAX_NAME - 4)} ${n}`
    if (!used.has(numbered.toLowerCase())) return numbered
  }
}

export const cleanName = (name: string) => name.split(/\s+/).filter(Boolean).join(' ')
export const clashOf = (layouts: SavedLayout[], name: string, other?: string) => {
  const folded = cleanName(name).toLowerCase()
  return layouts.find(item => item.name.toLowerCase() === folded && item.id !== other)
}

/** The live tab for one saved tab: the same pane while it shows the same folder, else the tab that has its chat now. */
function findTab(tab: SavedTab, panes: Pane[], used: Set<string>): Pane | undefined {
  const same = panes.find(pane => pane.id === tab.pane)
  if (same && !used.has(same.id) && (!tab.dir || same.dir === tab.dir)) return same
  return tab.thread ? panes.find(pane => pane.thread === tab.thread && !used.has(pane.id)) : undefined
}

export interface Resolved {
  /** The layout with live pane ids, or null when none of its tabs is open. */
  snap: Snap | null
  /** Saved tabs with no live tab. */
  missing: SavedTab[]
}

/** A saved layout as it can show now. Closed tabs drop out (fitSnap then refits the split). */
export function resolveSaved(layout: SavedLayout, panes: Pane[]): Resolved {
  const used = new Set<string>()
  const map = new Map<string, string>()
  const missing: SavedTab[] = []
  for (const id of layout.snap.panes) {
    const tab = layout.tabs.find(item => item.pane === id) ?? { pane: id, name: '', dir: '', thread: null, session: '', agent: '' }
    const live = findTab(tab, panes, used)
    if (live) { used.add(live.id); map.set(id, live.id) } else missing.push(tab)
  }
  if (!map.size) return { snap: null, missing }
  const order = layout.snap.panes.flatMap(id => map.has(id) ? [map.get(id)!] : [])
  const selected = map.get(layout.snap.selected) ?? order[Math.min(layout.snap.focus, order.length - 1)]
  const sessionOf = (id: string) => panes.find(pane => pane.id === id)?.tmux_session
  // The layout belongs to its session while that session has one of its tabs; else to the focused tab's session.
  const desk = order.some(id => sessionOf(id) === layout.snap.desk) ? layout.snap.desk : sessionOf(selected)!
  const panels = layout.snap.panels && remapPanels(layout.snap.panels, map)
  return {
    snap: { ...layout.snap, desk, selected, panes: order, count: order.length as Snap['count'], focus: order.indexOf(selected),
      stack: layout.snap.stack && order.length === 2, guests: order.filter(id => sessionOf(id) !== desk), ...(panels ? { panels } : {}) },
    missing,
  }
}

/** Side chats and shells in panels follow their tab's new pane id. */
function remapPanels(panels: PanelLayout, map: Map<string, string>): PanelLayout {
  return { ...panels, cols: panels.cols.map(col => ({ ...col, items: col.items.map(item => item.pane && map.has(item.pane) ? { ...item, pane: map.get(item.pane) } : item) })) }
}

/** The tab names to show for a saved layout: the live name when the tab is open, else the saved one. */
export function tabNames(layout: SavedLayout, panes: Pane[]): { name: string; open: boolean }[] {
  const used = new Set<string>()
  return layout.snap.panes.map(id => {
    const tab = layout.tabs.find(item => item.pane === id)
    const live = tab && findTab(tab, panes, used)
    if (live) used.add(live.id)
    return { name: (live ? paneTitle(live) || live.label : tab?.name) || 'Untitled tab', open: !!live }
  })
}

/** Search score for a saved layout: its name first, then its tab names. null: no match. */
export function layoutScore(layout: SavedLayout, panes: Pane[], query: string): number | null {
  const words = searchWords(query.trim())
  if (!words.length) return 0
  return scoreWords([field(3, layout.name), field(1, ...tabNames(layout, panes).map(tab => tab.name))], words)
}

/** The saved layouts and their actions. Other devices change the list too: load() reads it again. */
export function useSavedLayouts(api: Api, enabled: boolean) {
  const [layouts, setLayouts] = useState<SavedLayout[] | null>(null)
  const [error, setError] = useState('')
  const latest = useRef(0)
  const take = useCallback((listing: Listing, ask: number) => {
    if (ask !== latest.current) return
    if (Array.isArray(listing?.layouts)) { setLayouts(listing.layouts); setError('') } else setError('Saved layouts did not load.')
  }, [])
  const load = useCallback(() => {
    const ask = ++latest.current
    return api<Listing>(SAVED_PATH).then(listing => take(listing, ask), failure => {
      if (ask === latest.current) setError(failure instanceof Error && failure.message ? failure.message : 'Saved layouts did not load.')
    })
  }, [api, take])
  useEffect(() => { if (enabled) void load() }, [enabled, load])
  /** Run one action. Rejects with the server's message; the list then loads again, as another device may have changed it. */
  const run = useCallback(async (action: 'save' | 'rename' | 'update' | 'delete' | 'restore' | 'opened', body: object) => {
    const ask = ++latest.current
    try {
      const listing = await api<Listing>(`${SAVED_PATH}/${action}`, body)
      take(listing, ask)
      return listing.layout
    } catch (failure) {
      void load()
      throw failure
    }
  }, [api, take, load])
  return { layouts, error, load, run }
}
export type SavedLayouts = ReturnType<typeof useSavedLayouts>
