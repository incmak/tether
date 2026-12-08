import { useEffect, useLayoutEffect, useRef, useSyncExternalStore } from 'react'
import type { Screen } from './Rail'

// Tether's own history steps. Each entry Tether writes carries its place (pane and screen), how many overlays were
// open (layer), and its index in Tether's run of entries. Index 0 is the first Tether entry: Back from there would
// leave the app, so the in-app Back stops there. view names an overlay that Forward can open again (setViewOpener).
// snap: on the desktop workspace, the session layout this entry shows (paneHistory.ts Snap). Back restores it.
export type Place = { pane?: string; screen: Screen; snap?: unknown }
// frame: a frame overlay pushed this entry. The frame's own entries may follow it, so the flag stays with the entry
// when another overlay or place reuses it, and a new entry drops it.
// spare: the entry the browser added for an "Open Tether search" request (#search). Tether steps back over it at once.
// at: when Tether made this place entry (paneHistory.ts stamp). Overlay entries keep the at of the entry under them.
type NavState = { tether: 1; layer: number; place?: Place; index?: number; view?: string; spare?: true; frame?: true; at?: number }
/** Back and Forward steps that are not browser entries: the desktop windows' own steps (paneHistory.ts). back and
 * forward return the time stamp of the step they would take, or null; goBack and goForward take it. */
export type LocalNav = { back: () => number | null; forward: () => number | null; goBack: () => void; goForward: () => void }
// home: for an overlay that holds a cross-origin frame, the key of the entry under it (Navigation API).
type Overlay = { id: number; close: () => void; layer: number; noEntry: boolean; frame: boolean; home?: string }
// The Navigation API, where the browser has it (Chrome, Edge, Android Chrome, Safari 26.2 and later).
type NavigateEvent = { destination: { sameDocument: boolean }; hashChange: boolean; downloadRequest?: string | null; navigationType: string }
type Nav = {
  addEventListener(type: 'navigate', listener: (event: NavigateEvent) => void): void
  currentEntry: { key: string; index: number } | null
  entries: () => { key: string }[]
  traverseTo: (key: string) => { finished: Promise<unknown> }
}
const nav = () => (typeof window === 'undefined' ? undefined : (window as unknown as { navigation?: Nav }).navigation)

/** The overlay takes the current entry without pushing it (a leftover entry, Back, or Forward). An entry a frame
 * overlay pushed makes any overlay on it a frame overlay: history.back() there would step into the frame's entries.
 * A frame overlay needs the key of the entry under it, so its close skips the frame's entries. Without that key it
 * does not take the entry: its close then leaves the entry, and a later Back steps over it. */
function own(overlay: Overlay) {
  if (state()?.frame) overlay.frame = true
  if (overlay.frame) {
    const navigation = nav()
    const at = navigation?.currentEntry?.index ?? -1
    overlay.home = navigation && at > 0 ? navigation.entries()[at - 1]?.key : undefined
    if (!overlay.home) return
  }
  overlay.noEntry = false
}

const overlays: Overlay[] = []
// A cancelled leave keeps this set until the next Back. Closes leave their entries, and opens reuse them.
let leaving = false
let pendingBacks = 0
const queue: (() => void)[] = []
let placeHandler: ((place: Place) => void) | null = null
let local: LocalNav | null = null
let viewOpener: ((view: string) => boolean) | null = null
let searchOpener: (() => void) | null = null
let reopening: { view: string; layer: number } | null = null
let currentPlace: Place | null = null
let nextId = 0
let listening = false
let index = 0
let top = 0
// A Forward that steps over closed overlays and finds no live entry after them comes back to where it started.
// Those entries are dead, so Forward turns off there.
let skip: { start: number; bounced: boolean } | null = null
const watchers = new Set<() => void>()
// In-app Back and Forward requests (negative: Back). A traversal is async, so a second click or key press before its
// popstate must wait and then check the bounds again; else two quick Backs from index 1 would leave Tether.
let wanted = 0
let moving = false
let movingTimer: ReturnType<typeof setTimeout> | undefined

const state = () => (typeof history === 'undefined' ? null : history.state) as Partial<NavState> | null
const equal = (a: Place | null | undefined, b: Place | null) => a?.pane === b?.pane && a?.screen === b?.screen && JSON.stringify(a?.snap) === JSON.stringify(b?.snap)
const activated = () => navigator.userActivation?.isActive !== false
const TOP_KEY = 'tether-nav-top'
const AT_KEY = 'tether-nav-at'

function saveTop() {
  try { sessionStorage.setItem(TOP_KEY, String(top)) } catch { /* Private mode: Forward is lost after a reload only. */ }
}
function readTop() {
  try { return Number(sessionStorage.getItem(TOP_KEY)) || 0 } catch { return 0 }
}
// The at of each entry by index, so Forward can compare the next entry with the windows' undone steps.
let ats: number[] = []
function readAts() {
  try { const list = JSON.parse(sessionStorage.getItem(AT_KEY) ?? '[]'); return Array.isArray(list) ? list.map(Number) : [] } catch { return [] }
}
function saveAts() {
  try { sessionStorage.setItem(AT_KEY, JSON.stringify(ats)) } catch { /* Private mode: lost after a reload only. */ }
}
const entryAt = (at: number) => ats[at] ?? 0
// Local steps only when no overlay is open: Back closes an open overlay first.
const localBack = () => (overlays.length ? null : local?.back() ?? null)
const localForward = () => (overlays.length ? null : local?.forward() ?? null)
const localBackWins = () => { const mine = localBack(); return mine !== null && (index === 0 || mine > entryAt(index)) }
const localForwardWins = () => { const mine = localForward(); return mine !== null && (index >= top || mine < entryAt(index + 1)) }

let snapshot = { back: false, forward: false }
function changed() {
  const next = { back: index > 0 || localBack() !== null, forward: index < top || localForward() !== null }
  if (next.back === snapshot.back && next.forward === snapshot.forward) return
  snapshot = next
  watchers.forEach(watch => watch())
}

function push(next: NavState) {
  index = (state()?.index ?? index) + 1
  top = index
  saveTop()
  ats = ats.slice(0, index)
  ats[index] = next.at ?? entryAt(index - 1)
  saveAts()
  history.pushState({ ...next, index }, '')
  changed()
}
function replace(next: NavState) {
  history.replaceState({ ...next, index: state()?.index ?? index }, '')
}

function traverse(step: -1 | 1) {
  moving = true
  clearTimeout(movingTimer)
  // A traversal that never ends in popstate (the browser refused it) must not block later steps.
  movingTimer = setTimeout(() => { moving = false; flush(); drain() }, 1500)
  if (step < 0) history.back()
  else history.forward()
}

function drain() {
  while (!moving && pendingBacks === 0 && wanted !== 0) {
    // A window's own step is newer than the entry Back would leave (or older than the one Forward would enter).
    if (wanted < 0 && localBackWins()) { wanted++; local!.goBack(); changed(); continue }
    if (wanted > 0 && localForwardWins()) { wanted--; local!.goForward(); changed(); continue }
    if (wanted < 0 && index > 0) { wanted++; traverse(-1) }
    else if (wanted > 0 && index < top) { wanted--; traverse(1) }
    else wanted = 0
    return
  }
}

// History writes wait while a Back or a traversal is in flight, so that they act on the entry it lands on.
function run(fn: () => void) {
  if (pendingBacks > 0 || moving) queue.push(fn)
  else fn()
}

function flush() {
  while (!moving && pendingBacks === 0 && queue.length) queue.shift()!()
}

function back() {
  run(() => { pendingBacks++; history.back() })
}

function markLeaving() { leaving = true }

// iOS has no beforeunload, but the app knows when it starts a reload.
export function reloadPage() {
  markLeaving()
  location.reload()
}

function listen() {
  if (listening) return
  listening = true
  index = state()?.index ?? 0
  top = Math.max(index, readTop())
  ats = readAts()
  window.addEventListener('pagehide', markLeaving)
  window.addEventListener('pageshow', event => { if (event.persisted) leaving = false })
  const navigation = nav()
  navigation?.addEventListener('navigate', event => {
    if (event.destination.sameDocument === false && event.hashChange === false &&
        event.downloadRequest == null && event.navigationType !== 'traverse') markLeaving()
  })
  window.addEventListener('popstate', event => {
    leaving = false
    moving = false
    clearTimeout(movingTimer)
    if (!searchRequest()) onPop(event)
    flush()
    drain()
  })
  // popstate comes first. hashchange is a second chance only: searchRequest removes the hash, so it acts once.
  window.addEventListener('hashchange', () => { if (searchRequest()) { flush(); drain() } })
  function onPop(event: PopStateEvent) {
    const next = event.state as Partial<NavState> | null
    // Browser Forward onto a spare entry: go back to the real one. Nothing opens again.
    if (next?.spare && pendingBacks === 0) {
      pendingBacks++
      history.back()
      return
    }
    const from = index
    reopening = null
    index = next?.index ?? 0
    changed()
    if (pendingBacks > 0) {
      pendingBacks--
      return
    }
    const layer = next?.layer ?? 0
    // Remove first, so the close callback cannot go back a second time.
    const count = overlays.length
    const owned = overlays.filter(item => !item.noEntry).length
    while (overlays.length > layer) overlays.pop()!.close()
    // Back landed on the entry of the top open overlay. It may have opened with no entry during a cancelled leave;
    // it owns this entry now, so its own close steps back once.
    if (layer && layer === overlays.length && overlays[layer - 1].noEntry) own(overlays[layer - 1])
    if (count && !overlays.length) window.removeEventListener('beforeunload', markLeaving)
    if (layer > overlays.length) {
      // Forward into a view that Tether can open again: open it on this entry.
      if (index > from && layer === overlays.length + 1 && next?.view && viewOpener) {
        reopening = { view: next.view, layer }
        if (viewOpener(next.view)) return
        reopening = null
      }
      // An overlay that is closed now: step over its entry in the same direction.
      if (index > from && !skip) skip = { start: from, bounced: false }
      if (index > from && index < top && !skip?.bounced) traverse(1)
      else {
        if (skip && index > from) skip.bounced = true
        traverse(-1)
      }
      return
    }
    if (skip) {
      if (skip.bounced && index === skip.start) { top = index; saveTop(); changed() }
      skip = null
    }
    // Browser Back closed overlays onto the place entry. Changes made while they were open did not reach that entry:
    // write them now instead of going back to its older place.
    if (layer === 0 && owned > 0 && from - index === owned && currentPlace) {
      if (!equal(next?.place, currentPlace)) replace({ ...next, tether: 1, layer: 0, index, place: currentPlace })
      return
    }
    if (layer === 0 && next?.place && !equal(next.place, currentPlace)) {
      currentPlace = next.place
      placeHandler?.(next.place)
    }
  }
}

/** The Tether extension's "Open Tether search" key moves the open tab to #search (extension/worker.js). That adds a
 * history entry with no state and removes the Forward entries. Mark that entry spare, without the hash, and step back
 * to the real entry, so no overlay closes and no Back step is added. Then ask the app to open search. */
export const SEARCH_HASH = '#search'
function searchRequest(load = false) {
  if (typeof location === 'undefined' || location.hash !== SEARCH_HASH) return false
  const url = new URL(location.href)
  url.hash = ''
  // On load the entry is the page's own: keep it, without the hash.
  if (load || state()?.tether) history.replaceState(state(), '', url)
  else {
    // The browser's new entry. Its Forward entries are gone, so the in-app Forward has nothing left.
    history.replaceState({ tether: 1, spare: true, layer: 0, index: index + 1 } satisfies NavState, '', url)
    top = index
    saveTop()
    changed()
    pendingBacks++
    history.back()
  }
  run(() => searchOpener?.())
  return true
}

/** fn opens the search menu for the extension's "Open Tether search" key. A #search address on load counts too. */
export function setSearchOpener(fn: (() => void) | null) {
  listen()
  searchOpener = fn
  if (fn) searchRequest(true)
}

/** keepForward: when there are Forward steps, add no entry, so opening this overlay (the command menu) keeps them.
 * frame: the overlay holds a frame whose page adds its own history entries after the overlay's entry (HostView). */
export function openOverlay(close: () => void, view?: string, keepForward = false, frame = false): number {
  listen()
  const overlay: Overlay = { id: ++nextId, close, layer: overlays.length + 1, noEntry: true, frame }
  const count = overlays.length
  overlays.push(overlay)
  if (!count) window.addEventListener('beforeunload', markLeaving)
  // Forward opened this view again: its entry is already there.
  if (view && reopening?.view === view && reopening.layer === overlay.layer && state()?.layer === overlay.layer) {
    reopening = null
    own(overlay)
    return overlay.id
  }
  if (keepForward && index < top) return overlay.id
  if (activated()) run(() => {
    if (!overlays.includes(overlay)) return
    const previous = state()
    const layer = previous?.layer ?? 0
    if (leaving && layer > overlay.layer) return
    const next: NavState = { ...previous, tether: 1, layer: overlay.layer, place: currentPlace ?? undefined, view }
    if (leaving ? layer === overlay.layer : layer > count) {
      if (frame) next.frame = true
      replace(next)
      own(overlay)
      return
    }
    if (frame) overlay.home = nav()?.currentEntry?.key
    push({ ...next, frame: frame ? true : undefined })
    overlay.noEntry = false
  })
  return overlay.id
}

export function closeOverlay(id: number) {
  const at = overlays.findIndex(overlay => overlay.id === id)
  if (at < 0) return
  const [overlay] = overlays.splice(at, 1)
  if (!leaving) run(() => {
    if (leaving || overlay.noEntry || state()?.layer !== overlay.layer) return
    if (!overlay.frame) { back(); return }
    // history.back() would step into the frame's entries, which stay after the frame closes and show nothing.
    // traverseTo skips them; the next push drops them. Without the Navigation API or the key the entry stays, and
    // a later Back steps over it as over any closed overlay.
    const navigation = nav()
    if (!navigation || !overlay.home) return
    pendingBacks++
    navigation.traverseTo(overlay.home).finished.catch(() => {
      // The browser refused: no popstate comes, so do not wait for one.
      if (pendingBacks > 0) pendingBacks--
      flush()
    })
  })
  if (!overlays.length) window.removeEventListener('beforeunload', markLeaving)
}

export function setPlace(place: Place, { push: wantPush }: { push: boolean }, at?: number) {
  listen()
  if (equal(place, currentPlace)) { changed(); return }
  const first = currentPlace === null
  const canPush = wantPush && overlays.length === 0 && activated()
  currentPlace = place
  run(() => {
    const previous = state()
    const next: NavState = { ...previous, tether: 1, layer: 0, place, view: undefined }
    if (first) replace(next)
    else if (canPush) {
      if ((previous?.layer ?? 0) > overlays.length) replace(next)
      else push({ ...next, frame: undefined, at })
    } else if ((previous?.layer ?? 0) === 0) replace(next)
    // A window step (at, no new entry) drops the Forward entries, as a new entry does.
    if (at !== undefined && !wantPush && index < top) { top = index; saveTop() }
    // A window step changes what Back and Forward offer, without a new entry.
    changed()
  })
}

/** The desktop windows' own steps. setPlace updates what Back and Forward offer after each step. */
export function setLocalNav(nav: LocalNav | null) {
  listen()
  local = nav
  changed()
}

export function setPlaceHandler(fn: ((place: Place) => void) | null) {
  listen()
  placeHandler = fn
}

/** fn opens the named view and returns true, or returns false when it cannot (Forward then steps over it). */
export function setViewOpener(fn: ((view: string) => boolean) | null) {
  listen()
  viewOpener = fn
}

/** In-app Back and Forward. They never leave Tether: Back stops at Tether's first entry. */
// They wait for a pending close (an overlay that goes back on its own entry), so they step from where it lands.
export function goBack() {
  listen()
  wanted--
  run(drain)
}
export function goForward() {
  listen()
  wanted++
  run(drain)
}

export function useNavAvailability() {
  return useSyncExternalStore(watch => { listen(); changed(); watchers.add(watch); return () => watchers.delete(watch) }, () => snapshot, () => snapshot)
}

export type StepOptions = { view?: string; keepForward?: boolean; frame?: boolean }

export function useBackStep(open: boolean, close: () => void, options?: StepOptions) {
  const latest = useRef(close)
  useLayoutEffect(() => { latest.current = close }, [close])
  const step = useRef(options)
  useLayoutEffect(() => { step.current = options })
  useEffect(() => {
    if (!open) return
    const id = openOverlay(() => latest.current(), step.current?.view, step.current?.keepForward, step.current?.frame)
    return () => closeOverlay(id)
  }, [open])
}
