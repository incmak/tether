import type { DesktopLayout, PanelLayout } from './prefs'

// Back and Forward on the desktop workspace (B1207). Mak's model, confirmed 2026-12-08 ("1A"):
// - Each window (slot) keeps its own history of the tabs it showed. Back and Forward move only the focused window.
// - Layout changes are steps too: add, close or split a window, a drop into a slot, a switch between 1, 2, 3 or 4
//   windows. Back after a layout change restores the whole layout before it: its tabs, split sizes and panels.
// - Moves between sessions' layouts and between screens stay browser history entries (backNav.ts). Each one carries
//   the layout it shows (Snap), so a Back across them restores the split instead of one pane.
// Steps from every source carry a time stamp (`at`). Back undoes the newest step that the focused window may undo;
// Forward redoes the oldest undone one. backNav compares these stamps with its own entries.
//
// The other model, one history for the whole screen, is HistoryModel 'screen': Back then takes the newest step of
// any window. Only nextBack and nextForward read the model.
export type HistoryModel = 'pane' | 'screen'
export const HISTORY_MODEL: HistoryModel = 'pane'

/** One session layout as it shows: the windows, the focused one, split sizes and panels. */
export interface Snap {
  desk: string; selected: string; count: DesktopLayout['count']; stack: boolean; panes: string[]; focus: number
  guests?: string[]; cols?: DesktopLayout['cols']; row?: number; panels?: PanelLayout
}
interface PaneStep { pane: string; at: number }
interface LayoutStep { snap: Snap; at: number }
interface Stack<T> { back: T[]; forward: T[] }
/** One session layout's steps. windows is keyed by the tab a window shows now: the history moves with the tab. */
export interface DeskHistory { windows: Record<string, Stack<PaneStep>>; layout: Stack<LayoutStep> }
export type Histories = Record<string, DeskHistory>

const MAX_STEPS = 50, MAX_DESKS = 20
let last = 0
/** A time stamp that never repeats, so two steps in one millisecond keep their order. */
export function stamp(): number {
  last = Math.max(Date.now(), last + 1)
  return last
}

const empty = (): DeskHistory => ({ windows: {}, layout: { back: [], forward: [] } })
function withDesk(all: Histories, desk: string, change: (own: DeskHistory) => DeskHistory): Histories {
  const others = Object.entries(all).filter(([key]) => key !== desk).slice(-(MAX_DESKS - 1))
  return { ...Object.fromEntries(others), [desk]: change(all[desk] ?? empty()) }
}

/** The window that showed `from` shows `to` now. */
export function recordPane(all: Histories, desk: string, from: string, to: string, at: number): Histories {
  return withDesk(all, desk, own => {
    const windows = { ...own.windows }
    const back = [...(windows[from]?.back ?? []), { pane: from, at }].slice(-MAX_STEPS)
    delete windows[from]
    windows[to] = { back, forward: [] }
    // A new step drops the layout steps that Back undid, as a browser drops its Forward entries.
    return { windows, layout: { back: own.layout.back, forward: [] } }
  })
}

const noForward = (windows: DeskHistory['windows']) => Object.fromEntries(Object.entries(windows).map(([id, stack]) => [id, { back: stack.back, forward: [] }]))

/** The layout changed. `before` is the layout as it was. The change touches every window, so it drops each window's
 * undone steps, as a new browser entry does. */
export function recordLayout(all: Histories, desk: string, before: Snap, at: number): Histories {
  return withDesk(all, desk, own => ({ windows: noForward(own.windows), layout: { back: [...own.layout.back, { snap: before, at }].slice(-MAX_STEPS), forward: [] } }))
}

function dropForward(all: Histories, desk: string): Histories {
  const own = all[desk]
  if (!own) return all
  return { ...all, [desk]: { windows: noForward(own.windows), layout: { back: own.layout.back, forward: [] } } }
}

export type Step = { kind: 'pane'; window: string; pane: string; at: number } | { kind: 'layout'; snap: Snap; at: number }

// A step counts only when it can show. A window step needs its tab open and in no window now: windows is keyed by
// the tab, and two windows cannot show one tab. A layout step needs one of its tabs open (fitSnap).
const canShowPane = (id: string, visible: string[], live: (id: string) => boolean) => live(id) && !visible.includes(id)
const canShowLayout = (snap: Snap, live: (id: string) => boolean) => snap.panes.some(live)

/** The newest step that Back may undo from the focused window `pane`. Steps that cannot show do not count. */
export function nextBack(all: Histories, desk: string, pane: string, visible: string[], live: (id: string) => boolean, model: HistoryModel = HISTORY_MODEL): Step | null {
  const own = all[desk]
  if (!own) return null
  const steps: Step[] = []
  for (const window of model === 'screen' ? visible : [pane]) {
    const step = [...(own.windows[window]?.back ?? [])].reverse().find(item => canShowPane(item.pane, visible, live))
    if (step) steps.push({ kind: 'pane', window, pane: step.pane, at: step.at })
  }
  const layout = [...own.layout.back].reverse().find(item => canShowLayout(item.snap, live))
  if (layout) steps.push({ kind: 'layout', snap: layout.snap, at: layout.at })
  return steps.reduce<Step | null>((best, step) => !best || step.at > best.at ? step : best, null)
}

/** The oldest undone step that Forward redoes from the focused window `pane`. */
export function nextForward(all: Histories, desk: string, pane: string, visible: string[], live: (id: string) => boolean, model: HistoryModel = HISTORY_MODEL): Step | null {
  const own = all[desk]
  if (!own) return null
  const steps: Step[] = []
  for (const window of model === 'screen' ? visible : [pane]) {
    const step = own.windows[window]?.forward.find(item => canShowPane(item.pane, visible, live))
    if (step) steps.push({ kind: 'pane', window, pane: step.pane, at: step.at })
  }
  const layout = own.layout.forward.find(item => canShowLayout(item.snap, live))
  if (layout) steps.push({ kind: 'layout', snap: layout.snap, at: layout.at })
  return steps.reduce<Step | null>((best, step) => !best || step.at < best.at ? step : best, null)
}

/** Take the step that nextBack returned. `current` is the layout now: Forward restores it. */
export function takeBack(all: Histories, desk: string, step: Step, current: Snap): Histories {
  return withDesk(all, desk, own => {
    if (step.kind === 'layout') {
      // Steps above it that cannot show go with it.
      let at = own.layout.back.length - 1
      while (at >= 0 && own.layout.back[at].at !== step.at) at--
      if (at < 0) return own
      const back = own.layout.back.slice(0, at)
      return { windows: own.windows, layout: { back, forward: [{ snap: current, at: step.at }, ...own.layout.forward].slice(0, MAX_STEPS) } }
    }
    const windows = { ...own.windows }
    const stack = windows[step.window] ?? { back: [], forward: [] }
    // Steps above it that cannot show go with it.
    let at = stack.back.length - 1
    while (at >= 0 && !(stack.back[at].pane === step.pane && stack.back[at].at === step.at)) at--
    delete windows[step.window]
    windows[step.pane] = { back: stack.back.slice(0, Math.max(0, at)), forward: [{ pane: step.window, at: step.at }, ...stack.forward].slice(0, MAX_STEPS) }
    return { windows, layout: own.layout }
  })
}

/** Take the step that nextForward returned. */
export function takeForward(all: Histories, desk: string, step: Step, current: Snap): Histories {
  return withDesk(all, desk, own => {
    if (step.kind === 'layout') {
      const at = own.layout.forward.findIndex(item => item.at === step.at)
      if (at < 0) return own
      const forward = own.layout.forward.slice(at + 1)
      return { windows: own.windows, layout: { back: [...own.layout.back, { snap: current, at: step.at }].slice(-MAX_STEPS), forward } }
    }
    const windows = { ...own.windows }
    const stack = windows[step.window] ?? { back: [], forward: [] }
    const at = stack.forward.findIndex(item => item.pane === step.pane && item.at === step.at)
    delete windows[step.window]
    windows[step.pane] = { back: [...stack.back, { pane: step.window, at: step.at }].slice(-MAX_STEPS), forward: stack.forward.slice(at + 1) }
    return { windows, layout: own.layout }
  })
}

/** What one render of the workspace shows, for change detection. */
export interface Shown { desk: string; screen: string; snap: Snap }

export type Change = { kind: 'none' } | { kind: 'global' } | { kind: 'layout' } | { kind: 'panes'; moves: { from: string; to: string }[] }

/**
 * How the workspace changed between two renders.
 * - global: another session layout or another screen, or a tab change while one window shows. These are browser
 *   history entries, so the browser's own Back button steps through them as before.
 * - panes: windows that now show another tab, with the same windows on screen.
 * - layout: windows were added, closed, moved or stacked.
 * - none: only the focus or the split sizes changed, or tabs that closed left the screen.
 */
export function classify(before: Shown, after: Shown, live: (id: string) => boolean): Change {
  if (before.desk !== after.desk || before.screen !== after.screen) return { kind: 'global' }
  const a = before.snap.panes, b = after.snap.panes
  if (a.length === 1 && b.length === 1) return a[0] === b[0] ? { kind: 'none' } : { kind: 'global' }
  // Tabs that closed: their windows go without a step. Back cannot open them again.
  const kept = a.filter(live)
  if (kept.length !== a.length && kept.length === b.length && kept.every((id, at) => b[at] === id)) return { kind: 'none' }
  if (a.length !== b.length || before.snap.stack !== after.snap.stack) return { kind: 'layout' }
  const moves = a.flatMap((from, at) => from === b[at] ? [] : [{ from, to: b[at] }])
  if (!moves.length) return { kind: 'none' }
  // A tab that is still on screen moved to another window: that is a layout change (a swap or a drop).
  if (moves.some(move => b.includes(move.from))) return { kind: 'layout' }
  // A window whose tab closed and now shows another one: no step, Back cannot open the closed tab.
  const steps = moves.filter(move => live(move.from))
  return steps.length ? { kind: 'panes', moves: steps } : { kind: 'none' }
}

/** A stored layout as it can show now: closed tabs and repeats drop out. null when none of its tabs is open. */
export function fitSnap(snap: Snap, live: (id: string) => boolean, sessionOf: (id: string) => string | undefined): Snap | null {
  const open = snap.panes.filter((id, at, all) => live(id) && all.indexOf(id) === at).slice(0, 4)
  if (!open.length) return null
  const selected = open.includes(snap.selected) ? snap.selected : open[Math.min(snap.focus, open.length - 1)]
  return { ...snap, selected, panes: open, count: open.length as Snap['count'], stack: snap.stack && open.length === 2, focus: open.indexOf(selected), guests: open.filter(id => sessionOf(id) !== snap.desk) }
}

/**
 * The desktop history of one browser tab. App calls observe after each render and gives backNav the result;
 * backNav calls back, forward, goBack and goForward (LocalNav) and restore for its own entries.
 * connect gives it show(snap), which puts a layout on screen and returns what shows (or null when it cannot), and
 * live(id), which says whether a tab is open.
 */
export function createWorkspaceHistory(persist = true) {
  let all: Histories = persist ? loadHistories() : {}
  let show: (snap: Snap) => Snap | null = () => null
  let live: (id: string) => boolean = () => false
  let shown: Shown | null = null
  const save = () => { if (persist) saveHistories(all) }
  const take = (direction: 'back' | 'forward') => {
    const now = shown
    if (!now) return
    const step = (direction === 'back' ? nextBack : nextForward)(all, now.desk, now.snap.selected, now.snap.panes, live)
    if (!step) return
    let target = step.kind === 'layout' ? step.snap : null
    if (step.kind === 'pane') {
      const at = Math.max(0, now.snap.panes.indexOf(step.window))
      const panes = now.snap.panes.map((id, index) => index === at ? step.pane : id)
      target = { ...now.snap, panes, selected: step.pane, focus: at }
    }
    const result = target && show(target)
    if (!result) return
    all = (direction === 'back' ? takeBack : takeForward)(all, now.desk, step, now.snap)
    save()
    // A second quick press acts on the layout this one shows, before React renders it.
    shown = { desk: result.desk, screen: now.screen, snap: result }
  }
  const peek = (direction: 'back' | 'forward') => {
    if (!shown) return null
    return (direction === 'back' ? nextBack : nextForward)(all, shown.desk, shown.snap.selected, shown.snap.panes, live)?.at ?? null
  }
  return {
    connect(deps: { show: (snap: Snap) => Snap | null; live: (id: string) => boolean }) { show = deps.show; live = deps.live },
    /** What shows after a render. Returns how to write the browser entry: push a new one (with its stamp) or replace.
     * synced: the layout came from another window or device. It is the new baseline, not a step that Back undoes. */
    observe(now: Shown | null, synced = false): { push: boolean; at?: number } | null {
      const before = shown
      shown = now
      if (!now || !before) return null
      // The selected tab belongs to this window, so sync never changes it: with another one, the person also moved.
      if (synced && before.screen === now.screen && before.snap.selected === now.snap.selected) return { push: false }
      const change = classify(before, now, live)
      if (change.kind === 'none') return { push: false }
      const at = stamp()
      if (change.kind === 'layout') all = recordLayout(all, now.desk, before.snap, at)
      if (change.kind === 'panes') for (const move of change.moves) all = recordPane(all, now.desk, move.from, move.to, at)
      // A new browser entry drops the windows' undone steps, as it drops the browser's Forward entries.
      if (change.kind === 'global') all = dropForward(all, before.desk)
      save()
      return { push: change.kind === 'global', at }
    },
    /** Back or Forward onto a browser entry that holds a layout. Returns false when it cannot show. */
    restore(snap: Snap, screen: string): boolean {
      if (!shown) return false
      const result = show(snap)
      if (result) shown = { desk: result.desk, screen, snap: result }
      return !!result
    },
    nav: { back: () => peek('back'), forward: () => peek('forward'), goBack: () => take('back'), goForward: () => take('forward') },
  }
}

const STORE = 'tether-pane-history'
export function loadHistories(): Histories {
  try {
    const stored = JSON.parse(sessionStorage.getItem(STORE) ?? '{}')
    return stored && typeof stored === 'object' && !Array.isArray(stored) ? stored : {}
  } catch { return {} }
}
export function saveHistories(all: Histories) {
  try { sessionStorage.setItem(STORE, JSON.stringify(all)) } catch { /* Private mode: the steps last until a reload. */ }
}
