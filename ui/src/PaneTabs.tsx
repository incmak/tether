import { createPortal, flushSync } from 'react-dom'
import { Fragment, forwardRef, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState } from 'react'
import type { CSSProperties } from 'react'
import { useWords } from './words'
import { FolderPlus, Lightbulb, Network, Plus, X } from 'lucide-react'
import { TaskDot, TaskFrom } from './TaskChips'
import { tagColor, tagDot } from './Organize'
import { moveTabFocus, openFromTab, restoreTabFocus } from './tabsKeyboard'
import { isTaskAdvisor, taskChildren, taskState, taskStateLabel } from './taskTree'
import { helperCount } from './helperTabs'
import { pickMode, orderAround } from './tabSelection'
import type { TabPickControls } from './tabSelection'
import type { Api, Pane } from './api'
import { NewTask } from './NewTask'
import { paneTitle, shownIndex } from './Sidebar'
import { worktreeNotice } from './Worktree'
import { anchorOf, clipTitle } from './hooks'
import type { Anchor } from './hooks'
import type { Session } from './Sidebar'
import { HOLD_MS } from './gesture'
import { groupOf, revealLeft, stripKey } from './groups'
import type { Place, StackColor } from './groups'
import { SKIP, boxOf, createStripWheel, scrollsItself, scrollTween } from './stripScroll'
import { scrollSideways } from './wheelSideways'
import { PopMenu } from './PanelColumn'
import { TabFitMenu } from './TabMenus'
import type { TabFitChoice } from './TabMenus'
import { WorkspaceTabCell, WorkspaceTabContent, WorkspaceTabIcon } from './WorkspaceTab'
import { useWorkspaceHold } from './useWorkspaceHold'
import type { HeldDrag, StartWorkspaceHold } from './useWorkspaceHold'
import { holdFrames, slotTarget } from './slotDrop'

// Put panes in the saved order. Panes not in the list (new splits) keep tmux order at the end.
export function orderPanes(panes: Pane[], order: string[] | undefined) {
  if (!order?.length) return panes
  const rank = (pane: Pane) => { const at = order.indexOf(pane.id); return at < 0 ? Number.MAX_SAFE_INTEGER : at }
  return panes.map((pane, at) => ({ pane, at })).sort((a, b) => rank(a.pane) - rank(b.pane) || a.at - b.at).map(item => item.pane)
}

// Replace only the visible positions. Hidden tabs keep their place for restore.
export function reorderPanes(panes: Pane[], order: string[] | undefined, ids: string[]): string[] {
  const shown = new Set(ids)
  let at = 0
  return orderPanes(panes, order).map(pane => shown.has(pane.id) ? ids[at++] : pane.id)
}

export interface StackTabs {
  place: Place
  pill: (onHold: StartWorkspaceHold | undefined) => React.ReactNode
  expanded: boolean
  color: StackColor
}

interface WorkspaceTabs extends TabFitChoice {
  slots: string[]
  focus: number
  guests: Pane[]
  swipe: boolean
  onNewStack: (at: Anchor) => void
  touch: boolean
  onDismissActions: () => void
  recent?: (onHold: StartWorkspaceHold | undefined) => React.ReactNode
  /** Tab row mode: the recent tabs after +, given the ids of the tabs that the row shows. */
  recentInline?: (shown: Set<string>) => React.ReactNode
}

interface Props {
  session: Session
  pane: Pane
  panelId?: string
  onOpenPane: (pane: Pane) => void
  onPaneActions: (id: string, at?: Anchor) => void
  onSplit: (direction: 'right') => void
  onReorder: (ids: string[]) => void
  /** Desktop: a tab dropped on a stack ([data-group-drop]) moves into it. */
  onDropGroup?: (pane: string, group: string) => void
  stacks?: StackTabs[]
  fixedAdd?: boolean
  workspace?: WorkspaceTabs
  /** Several chosen tabs (Ctrl/Cmd/Shift+click) and the × close on each tab (tabSelection.ts). */
  pick?: TabPickControls
  api: Api
  onUpdate: () => void
  micOk: boolean
  chime: boolean
  onNotice: (text: string) => void
  /** Tab colors (Organize.tsx, prefs.colors): a dot after the tab's name, as in the sidebar. */
  colors?: Record<string, string>
}
// One shared pill marks the active tab. A side swipe on the chat slides it toward the next tab with the finger.
const SLIDE_CURVE = 'cubic-bezier(.2,.8,.2,1)'
const scrollByStrip = new Map<string, number>()  // the strip remounts with each pane: keep the scroll place of each session's stack
const swipeScroll = new WeakMap<HTMLElement, number>()  // strip scroll when the swipe started
interface TabPosition { left: number; top: number; width: number; height: number }
const swipePositions = new WeakMap<HTMLElement, { fromId: string; toId: string | null; from: TabPosition; to: TabPosition }>()
interface TabSnapshot { strip: string; active: string; scroll: number; tabs: Map<string, TabPosition>; pill?: TabPosition }
// Chat remounts when its pane changes. Retain geometry so closing the active tab can still animate.
const closedTabPositions = new Map<string, TabSnapshot>()
// B1861: what a strip showed after its last scroll or layout. Keys outlive a control that moves to another stack.
// `at` has the place of each control on screen, also of those cut at an edge. `full` has the controls fully in view.
interface StripView { strip: string; pane: string; fit?: string; shown?: string; at: Map<string, number>; full: Set<string> }
const controlKey = (control: HTMLElement) => control.dataset.pane ?? `stack:${control.dataset.groupDrop}`
/** The scroll that leaves the most controls at the place on screen they had; of equals, the one nearest to `scroll`. */
function steadyScroll(scroll: number, was: Map<string, number>, now: Map<string, number>): number {
  const scrolls = [...was].flatMap(([id, x]) => { const left = now.get(id); return left === undefined ? [] : [left - x] })
  const votes = (value: number) => scrolls.filter(other => Math.abs(other - value) <= 1).length
  return scrolls.sort((a, b) => votes(b) - votes(a) || Math.abs(a - scroll) - Math.abs(b - scroll))[0] ?? scroll
}
const positionOf = (element: HTMLElement): TabPosition => {
  const cell = element.closest<HTMLElement>('.workspace-tab-cell')
  return { left: element.offsetLeft + (cell?.offsetLeft ?? 0), top: element.offsetTop + (cell?.offsetTop ?? 0),
    width: element.offsetWidth, height: element.offsetHeight }
}
const tabTransform = (position: TabPosition, dx = 0) => `translate(${position.left + dx}px, ${position.top}px)`

/** Place the pill `progress` (0..1) of the way from the active tab to the tab `toId`. `ms` animates the move. */
export function movePill(strip: HTMLElement | null, toId: string | null, progress: number, ms = 0) {
  const finishing = ms > 0
  if (ms && matchMedia('(prefers-reduced-motion: reduce)').matches) ms = 0
  const pill = strip?.querySelector<HTMLElement>('.pane-tab-pill')
  const from = strip?.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')
  if (!strip || !pill || !from) return
  const to = toId ? strip.querySelector<HTMLElement>(`[data-pane="${CSS.escape(toId)}"]`) : null
  const p = to ? Math.min(1, Math.max(0, progress)) : 0
  const fromId = from.dataset.pane ?? ''
  let positions = swipePositions.get(strip)
  if (!positions || positions.fromId !== fromId || positions.toId !== toId) {
    const start = positionOf(from)
    positions = { fromId, toId, from: start, to: to ? positionOf(to) : start }
    swipePositions.set(strip, positions)
  }
  const { from: start, to: end } = positions
  if (!p || finishing) swipePositions.delete(strip)
  pill.style.transition = ms ? `transform ${ms}ms cubic-bezier(.32,.72,0,1), width ${ms}ms cubic-bezier(.32,.72,0,1)` : 'none'
  pill.style.transform = `translate(${start.left + (end.left - start.left) * p}px, ${start.top}px)`
  pill.style.width = `${start.width + (end.width - start.width) * p}px`
  pill.style.height = `${start.height}px`
  // Scroll the strip with the same progress, so a target tab off screen comes into view.
  cancelAnimationFrame(scrollTween.get(strip) ?? 0)
  let base = swipeScroll.get(strip)
  if (!p) { if (base !== undefined) { swipeScroll.delete(strip); scrollTo(strip, base, ms) } return }
  if (base === undefined) { base = strip.scrollLeft; swipeScroll.set(strip, base) }
  const pad = 12, view = strip.clientWidth
  const goal = end.left - pad < base ? end.left - pad : end.left + end.width + pad > base + view ? end.left + end.width + pad - view : base
  scrollTo(strip, base + (goal - base) * p, ms)
}
// A scroll that follows the same curve and time as the pill (smooth scrolling has its own timing).
function scrollTo(strip: HTMLElement, left: number, ms: number) {
  if (!ms) { strip.scrollLeft = left; return }
  const start = strip.scrollLeft, began = performance.now()
  const step = (now: number) => {
    const t = Math.min(1, (now - began) / ms), eased = 1 - Math.pow(1 - t, 3)
    strip.scrollLeft = start + (left - start) * eased
    if (t < 1) scrollTween.set(strip, requestAnimationFrame(step))
  }
  scrollTween.set(strip, requestAnimationFrame(step))
}

interface Drag { id: string; tab: HTMLElement; startX: number; startY: number; startLeft: number; scroll: number; x: number; lastAt: number; speed: number; lifted: boolean; moved: boolean; touch: boolean; timer: number; centers: { id: string; x: number }[]; ghost: HTMLElement | null; frames: boolean }
const REORDER_CURVE = 'cubic-bezier(.32,.72,0,1)'
// B1212: a tab of the workspace strip dragged this far below the strip drops into a window slot instead of reordering.
const SLOT_EXIT = 12

// Tabs for the panes of one session. Reorder: long-press a tab, then drag it (a mouse drags at once).
// A long press without a drag opens the pane actions, as before. Only Tether's order changes; tmux panes stay put.
export const PaneTabs = forwardRef<HTMLDivElement, Props>(function PaneTabs({ session, pane, panelId, onOpenPane, onPaneActions, onSplit, onReorder, onDropGroup, stacks, fixedAdd, workspace, pick, api, onUpdate, micOk, chime, onNotice, colors }, ref) {
  const strip = useRef<HTMLDivElement>(null)
  const tabRow = useRef<HTMLDivElement>(null)
  const touchRow = workspace?.touch === true
  const startHold = useWorkspaceHold(tabRow, touchRow)
  const startHeldDrag = useRef<(tab: HTMLElement, from: Anchor) => HeldDrag>(null)
  const words = useWords()
  useImperativeHandle(ref, () => strip.current!)
  const drag = useRef<Drag | null>(null)
  const suppressClick = useRef(false)
  const [preview, setPreviewState] = useState<string[] | null>(null)
  const previewNow = useRef<string[] | null>(null)
  const setPreview = (next: string[] | null) => { previewNow.current = next; setPreviewState(next) }
  const [dragging, setDragging] = useState<string | null>(null)
  const [taskAt, setTaskAt] = useState<Anchor | null>(null)
  const [rowMenu, setRowMenu] = useState<Anchor | null>(null)
  const [fresh, setFresh] = useState<string | null>(null)  // the tab a task just opened: it lands with a glow
  useEffect(() => { if (!fresh) return; const timer = window.setTimeout(() => setFresh(null), 1600); return () => window.clearTimeout(timer) }, [fresh])
  const stackRows = stacks?.map(stack => ({ ...stack, tabs: stack.expanded ? stack.place.panes.filter(item => !item.task) : [] }))
  const tasks = stackRows ? stackRows.flatMap(stack => stack.tabs) : session.panes.filter(item => !item.task)
  const guests = workspace?.guests ?? []
  const ids = [...tasks, ...guests].map(item => item.id)
  const shared = !!workspace
  const cells = shared || !!stacks
  const [tabFocus, setTabFocus] = useState(pane.id)
  const order = ids.join()
  const stackPaneIds = stacks ? session.panes.map(item => item.id).join() : undefined
  const stackOrder = stacks?.map(({ place }) => place.id).join()
  const stackTracks: CSSProperties | undefined = !shared && stackRows ? {
    gridTemplateColumns: stackRows.flatMap(({ tabs }) => [
      'max-content',
      ...tabs.map(() => 'minmax(var(--stack-tab-floor), 1fr)'),
    ]).join(' '),
  } : undefined
  const positions = useRef<TabSnapshot | null>(null)
  const view = useRef<StripView | null>(null)
  const key = shared ? `${session.id}/workspace` : stacks ? `${session.id}/stacks` : stripKey(session.id, groupOf(pane, session.groups))
  const swipe = workspace?.swipe
  const fit = workspace?.fit
  useEffect(() => {
    const box = strip.current
    const row = box?.parentElement
    if (!box || !row || swipe === undefined) return
    const decide = createStripWheel(swipe)
    const wheel = (event: WheelEvent) => {
      const target = event.target as Element
      if (target.closest(SKIP)) return
      const plan = decide(event, dx => ({ strips: [boxOf(box)], native: scrollsItself(target, row, dx) }))
      if (!event.cancelable || plan.do === 'pass') return
      event.preventDefault()
      if (plan.do === 'scroll') scrollSideways(box, plan.dx, event.timeStamp)
    }
    row.addEventListener('wheel', wheel, { passive: false })
    return () => row.removeEventListener('wheel', wheel)
  }, [swipe])
  // Before paint: restore the strip scroll and put the pill on the active tab. Tab sizes change with names and state dots.
  useLayoutEffect(() => {
    const box = strip.current
    if (!box) return
    const tabButtons = box.querySelectorAll<HTMLElement>('[role="tab"]')
    const openPills = [...box.querySelectorAll<HTMLElement>('.tab-stack[data-open] .stack-pill')]
    const active = box.querySelector<HTMLElement>('[aria-selected="true"]')
    const grouped = !shared && box.classList.contains('stack-tabs')
    const tabArea = grouped ? box.closest<HTMLElement>('.chat-header-tabs') : null
    const header = tabArea?.parentElement
    const tools = header?.querySelector<HTMLElement>(':scope > .chat-header-tools')
    const details = tools?.querySelector<HTMLElement>('.chat-title')
    const fitTools = () => {
      if (!header || !tabArea || !tools || !details) return
      const scroll = box.scrollLeft
      tools.style.removeProperty('max-width')
      // Even if the natural layout wrapped, try one line with the details label shortened first.
      const css = getComputedStyle(header)
      const insets = parseFloat(css.paddingInlineStart) + parseFloat(css.paddingInlineEnd)
        + parseFloat(css.borderInlineStartWidth) + parseFloat(css.borderInlineEndWidth)
      const chrome = tabArea.getBoundingClientRect().width - box.getBoundingClientRect().width
      const minimum = parseFloat(getComputedStyle(box).getPropertyValue('--stack-tab-min'))
      const room = header.getBoundingClientRect().width - insets - chrome - minimum - (parseFloat(css.columnGap) || 0)
      const natural = tools.getBoundingClientRect().width
      const spare = Math.max(0, details.getBoundingClientRect().width - parseFloat(getComputedStyle(details).minWidth))
      if (room < natural && room >= natural - spare) tools.style.maxWidth = `${room}px`
      box.toggleAttribute('data-tools-wrap', tools.offsetTop !== tabArea.offsetTop)
      // Measuring the natural toolbar can borrow the whole row and clamp the strip's scroll.
      if (box.scrollLeft !== scroll) box.scrollLeft = scroll
    }
    const updateCloseButtons = () => {
      if (!grouped) return
      for (const tab of tabButtons) tab.parentElement?.toggleAttribute('data-wide-close', tab.getBoundingClientRect().width >= 160)
    }
    fitTools()
    updateCloseButtons()
    box.scrollLeft = scrollByStrip.get(key) ?? 0
    const tabIds = order.split(',')
    const remaining = stackPaneIds?.split(',') ?? tabIds
    const previous = positions.current?.strip === key ? positions.current : undefined
    const before = previous ?? [...closedTabPositions.values()].reverse().find(snapshot => snapshot.strip === key && !tabIds.includes(snapshot.active))
    const closing = before && [...before.tabs.keys()].some(id => id !== '+' && !id.startsWith('×') && !remaining.includes(id))
    for (const [id, snapshot] of closedTabPositions) {
      if (snapshot.strip === key && !tabIds.includes(snapshot.active)) closedTabPositions.delete(id)
    }
    // Reveal the shown tab, or its pill if its stack is closed. Move the strip only as far as needed.
    const cellOf = (control: HTMLElement) => control.closest<HTMLElement>('.workspace-tab-cell, .workspace-stack-pill') ?? control
    const shown = () => box.querySelector<HTMLElement>('[aria-selected="true"]') ?? box.querySelector<HTMLElement>('.stack-pill[data-shows-chat]')
    const reveal = (control = shown()) => {
      if (!control) return
      const cell = cellOf(control)
      const left = cell.getBoundingClientRect().left - box.getBoundingClientRect().left + box.scrollLeft
      box.scrollLeft = revealLeft(box.scrollLeft, box.clientWidth, box.scrollWidth, left, cell.offsetWidth)
    }
    // The place of a control in the strip's content. Offsets leave out the transforms of a running animation.
    const contentLeft = (control: HTMLElement) => {
      let left = 0
      for (let node: HTMLElement | null = cellOf(control); node && node !== box; node = node.offsetParent as HTMLElement | null) left += node.offsetLeft
      return left
    }
    const controls = () => [...box.querySelectorAll<HTMLElement>('[role="tab"], .stack-pill')]
    const inView = (control: HTMLElement) => {
      const left = contentLeft(control) - box.scrollLeft
      return left >= -1 && left + cellOf(control).offsetWidth <= box.clientWidth + 1
    }
    const onScreen = (control: HTMLElement) => {
      const left = contentLeft(control) - box.scrollLeft
      return left + cellOf(control).offsetWidth > 1 && left < box.clientWidth - 1
    }
    const noteView = () => {
      const now = shown()
      view.current = { strip: key, pane: pane.id, fit, shown: now ? controlKey(now) : undefined,
        at: new Map(controls().filter(onScreen).map(control => [controlKey(control), contentLeft(control) - box.scrollLeft])),
        full: new Set(controls().filter(inView).map(controlKey)) }
    }
    // Do not let the focused or selected tab slip out of view.
    const keepInView = (was: StripView | null) => {
      const kept = [document.activeElement as HTMLElement | null, shown()].find(control => control && box.contains(control) && was?.full.has(controlKey(control)))
      if (kept && !inView(kept)) reveal(kept)
    }
    const last = view.current
    const now = shown()
    if (last && last.strip === key && last.pane === pane.id && last.fit === fit && now && last.shown === controlKey(now)) {
      // Only the other tabs changed. Keep the tabs on screen where they are.
      box.scrollLeft = steadyScroll(box.scrollLeft, last.at, new Map(controls().map(control => [controlKey(control), contentLeft(control)])))
      keepInView(last)
    } else reveal()
    if (active) restoreTabFocus(box, pane.id)
    const capture = () => {
      const tabs = new Map([...box.querySelectorAll<HTMLElement>('[data-pane]')].map(tab => [tab.dataset.pane!, positionOf(tab)]))
      const add = box.querySelector<HTMLElement>('.tab-add')
      if (add) tabs.set('+', positionOf(add))
      for (const close of box.querySelectorAll<HTMLElement>('.tab-close')) tabs.set(`×${close.dataset.closeFor}`, positionOf(close))
      positions.current = { strip: key, active: pane.id, scroll: box.scrollLeft, tabs, pill: tabs.get(pane.id) }
    }
    const save = () => { scrollByStrip.set(key, box.scrollLeft); capture(); noteView() }
    const place = () => { if (swipeScroll.get(box) === undefined) movePill(box, null, 0) }
    place()
    const animations: Animation[] = []
    if (closing && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
      const timing = { duration: 220, easing: SLIDE_CURVE }
      const dx = box.scrollLeft - before.scroll
      for (const tab of box.querySelectorAll<HTMLElement>('[data-pane], .tab-add, .tab-close')) {
        const old = before.tabs.get(tab.dataset.closeFor ? `×${tab.dataset.closeFor}` : tab.dataset.pane ?? '+')
        if (old) {
          const next = positionOf(tab)
          animations.push(tab.animate([{ transform: `translate(${old.left - next.left + dx}px, ${old.top - next.top}px)` }, { transform: 'translate(0, 0)' }], timing))
        }
      }
      const pill = box.querySelector<HTMLElement>('.pane-tab-pill')
      const active = box.querySelector<HTMLElement>('[aria-selected="true"]')
      if (pill && active && before.pill) {
        const end = positionOf(active)
        animations.push(pill.animate([
          { transform: tabTransform(before.pill, dx), width: `${before.pill.width}px`, height: `${before.pill.height}px` },
          { transform: tabTransform(end), width: `${end.width}px`, height: `${end.height}px` },
        ], timing))
      }
    }
    capture()
    if (closing && !tabIds.includes(before.active) && document.activeElement === document.body) {
      box.querySelector<HTMLElement>('[aria-selected="true"]')?.focus({ preventScroll: true })
    }
    scrollByStrip.set(key, box.scrollLeft)
    noteView()
    // Resizing can temporarily give the strip its own row. Reveal after the header and strip settle.
    let width = box.clientWidth
    let headerWidth = header?.getBoundingClientRect().width
    const observer = new ResizeObserver(() => {
      fitTools()
      updateCloseButtons()
      const nextHeaderWidth = header?.getBoundingClientRect().width
      if (swipeScroll.get(box) === undefined) {
        if (box.clientWidth !== width || nextHeaderWidth !== headerWidth) {
          width = box.clientWidth
          headerWidth = nextHeaderWidth
          reveal()
        } else {
          // Only the tabs changed size. Keep the place that the user scrolled to.
          keepInView(view.current)
        }
        noteView()
      }
      place()
    })
    observer.observe(box)  // A layout change can move the tabs (Zed centres them) without resizing any of them.
    if (header) observer.observe(header)
    if (tools) observer.observe(tools)
    if (details) observer.observe(details)
    for (const control of [...tabButtons, ...openPills]) observer.observe(control)
    const labelObserver = tools && new MutationObserver(fitTools)
    if (tools) {
      labelObserver?.observe(tools, { subtree: true, childList: true, characterData: true })
      document.fonts.addEventListener('loadingdone', fitTools)
    }
    box.addEventListener('scroll', save, { passive: true })
    return () => {
      observer.disconnect(); labelObserver?.disconnect(); box.removeEventListener('scroll', save)
      if (tools) document.fonts.removeEventListener('loadingdone', fitTools)
      tools?.style.removeProperty('max-width')
      animations.forEach(animation => animation.cancel())
      if (positions.current) {
        closedTabPositions.delete(pane.id)
        closedTabPositions.set(pane.id, positions.current)
        if (closedTabPositions.size > 40) closedTabPositions.delete(closedTabPositions.keys().next().value!)
      }
      cancelAnimationFrame(scrollTween.get(box) ?? 0)
      if (swipeScroll.has(box)) view.current = null  // The swipe scrolled the strip, not the user: reveal again.
      swipeScroll.delete(box)
      swipePositions.delete(box)
    }
  }, [pane.id, order, stackOrder, stackPaneIds, key, shared, fit])
  const latest = useRef({ onReorder, onPaneActions, onDropGroup, fixedAdd, shared })
  latest.current = { onReorder, onPaneActions, onDropGroup, fixedAdd, shared }

  useEffect(() => {
    const box = strip.current
    if (!box) return
    // Only a tab of this strip. The chat panel around the strip also has data-pane, so a press on
    // the add button or a gap must not start a drag of the whole panel.
    const tabOf = (target: EventTarget | null) => {
      const tab = (target as Element | null)?.closest<HTMLElement>('[role="tab"][data-pane]')
      return tab && box.contains(tab) ? tab : null
    }
    const tabListOf = (tab: HTMLElement) => tab.closest<HTMLElement>('[role="tablist"]')
    const tabSiblings = (tab: HTMLElement) => [...(tabListOf(tab)?.querySelectorAll<HTMLElement>('[role="tab"]') ?? [])]
    const leftOf = (tab: HTMLElement) => tab.offsetLeft + (tab.closest<HTMLElement>('.workspace-tab-cell')?.offsetLeft ?? 0)
    const reduced = () => matchMedia('(prefers-reduced-motion: reduce)').matches
    const timers = new Map<HTMLElement, number>()
    let clickTimer = 0
    const stop = (tab: HTMLElement) => {
      const transform = getComputedStyle(tab).transform
      const x = transform === 'none' ? 0 : new DOMMatrix(transform).m41
      window.clearTimeout(timers.get(tab)); timers.delete(tab)
      tab.style.transition = 'none'
      tab.style.transform = `translateX(${x}px)`
      return x
    }
    const settle = (tab: HTMLElement, held = false) => {
      const clear = () => {
        tab.style.transition = ''; tab.style.transform = ''
        timers.delete(tab)
        if (held) setDragging(now => now === tab.dataset.pane ? null : now)
      }
      window.clearTimeout(timers.get(tab))
      if (reduced()) { clear(); return }
      void tab.offsetWidth
      tab.style.transition = `transform 200ms ${REORDER_CURVE}`
      tab.style.transform = 'translateX(0px)'
      timers.set(tab, window.setTimeout(clear, 200))
    }
    // Measure visual positions so another crossing can interrupt a FLIP in flight.
    const rearrange = (state: Drag, update: () => void) => {
      const tabs = [...box.querySelectorAll<HTMLElement>('[data-pane]')]
      const scroll = box.scrollLeft
      const left = box.getBoundingClientRect().left - scroll
      const before = new Map(tabs.map(tab => [tab, tab.getBoundingClientRect().left - left]))
      flushSync(update)
      box.scrollLeft = scroll
      for (const tab of tabs) {
        if (!tab.isConnected) continue
        window.clearTimeout(timers.get(tab)); timers.delete(tab)
        tab.style.transition = 'none'
        const dx = before.get(tab)! - leftOf(tab)
        tab.style.transform = `translateX(${dx}px)`
        if (tab !== state.tab) settle(tab)
      }
    }
    const begin = (tab: HTMLElement, x: number, y: number, touch: boolean): Drag => ({
      id: tab.dataset.pane!, tab, startX: x, startY: y, startLeft: leftOf(tab) + stop(tab), scroll: box.scrollLeft,
      x, lastAt: performance.now(), speed: 0, lifted: false, moved: false, touch, timer: 0, centers: [], ghost: null, frames: false,
    })
    // Frames in the slots (terminals) must not take the pointer while a workspace tab is dragged: see holdFrames.
    const hold = (state: Drag) => { if (latest.current.shared && !state.frames) { holdFrames(true); state.frames = true } }
    // Tab centers in strip coordinates, so a scrolled strip still maps the finger to the right slot.
    const lift = (state: Drag) => {
      state.centers = tabSiblings(state.tab).map(tab => ({ id: tab.dataset.pane!, x: leftOf(tab) + tab.offsetWidth / 2 }))
      state.lifted = true
      box.dataset.tabDragging = ''
      hold(state)
      if (state.touch) navigator.vibrate?.(15)
      setDragging(state.id)
      setPreview(state.centers.map(item => item.id))
    }
    const move = (state: Drag, x: number, carry = 0) => {
      const rect = box.getBoundingClientRect()
      if (x < rect.left + 32) box.scrollLeft -= 8
      else if (x > rect.right - 32) box.scrollLeft += 8
      const tabs = tabSiblings(state.tab)
      const min = Math.min(...tabs.map(leftOf))
      const max = Math.max(...tabs.map(tab => leftOf(tab) + tab.offsetWidth)) - state.tab.offsetWidth
      const left = state.startLeft + x - state.startX + box.scrollLeft - state.scroll
      const bound = Math.max(min, Math.min(max, left))
      state.tab.style.transition = 'none'
      state.tab.style.transform = `translateX(${bound + (left - bound) * .25 - leftOf(state.tab)}px)`
      if (!state.moved) return
      const at = x + carry - rect.left + box.scrollLeft
      const others = state.centers.filter(item => item.id !== state.id)
      const slot = others.filter(item => item.x < at).length
      const next = others.map(item => item.id)
      next.splice(slot, 0, state.id)
      if (previewNow.current?.join() !== next.join()) rearrange(state, () => setPreview(next))
    }
    const track = (state: Drag, x: number) => {
      const now = performance.now()
      if (now > state.lastAt) state.speed = state.speed * .4 + (x - state.x) / (now - state.lastAt) * .6
      state.x = x; state.lastAt = now
      move(state, x)
    }
    const finish = (commit: boolean) => {
      const state = drag.current
      drag.current = null
      delete box.dataset.tabDragging
      if (!state) return
      window.clearTimeout(state.timer)
      if (state.frames) holdFrames(false)
      if (state.ghost) { state.ghost.remove(); state.ghost = null; slotTarget()?.clear() }
      if (commit && state.moved && !reduced() && performance.now() - state.lastAt < 80 && Math.abs(state.speed) > .4 && Math.sign(state.speed) === Math.sign(state.x - state.startX)) {
        const direction = Math.sign(state.speed)
        const neighbor = state.centers[state.centers.findIndex(item => item.id === state.id) + direction]
        const edge = neighbor ? neighbor.x + box.getBoundingClientRect().left - box.scrollLeft + direction : state.x
        const projected = state.x + state.speed * 100
        move(state, state.x, (direction > 0 ? Math.max(edge, projected) : Math.min(edge, projected)) - state.x)
      }
      if (state.lifted) {
        if (!touchRow || !state.touch) {
          suppressClick.current = true
          window.clearTimeout(clickTimer)
          clickTimer = window.setTimeout(() => { suppressClick.current = false }, 400)
        }
        const order = previewNow.current
        if (touchRow && state.touch && !commit) setPreview(null)
        else rearrange(state, () => {
          if (commit && state.moved && order && order.join() !== state.centers.map(item => item.id).join()) latest.current.onReorder(order)
          setPreview(null)
        })
        if (commit && !state.moved && state.touch) {
          const bounds = state.tab.getBoundingClientRect()
          latest.current.onPaneActions(state.id, latest.current.shared ? { x: bounds.left, y: bounds.bottom + 4 } : undefined)
        }
      }
      settle(state.tab, true)
    }
    const touchStart = (event: TouchEvent) => {
      const tab = tabOf(event.target)
      if (!tab || event.touches.length > 1) return
      const touch = event.touches[0]
      const state = begin(tab, touch.clientX, touch.clientY, true)
      state.timer = window.setTimeout(() => { if (drag.current === state) lift(state) }, HOLD_MS)
      drag.current = state
    }
    const touchMove = (event: TouchEvent) => {
      const state = drag.current
      if (!state) return
      const touch = event.touches[0]
      if (!state.lifted) {
        // The finger moved before the hold time: this is a scroll of the strip, not a drag.
        if (Math.hypot(touch.clientX - state.startX, touch.clientY - state.startY) > 10) finish(false)
        return
      }
      event.preventDefault()
      if (Math.abs(touch.clientX - state.startX) > 6) state.moved = true
      track(state, touch.clientX)
    }
    const touchEnd = (event: TouchEvent) => { if (drag.current?.lifted) event.preventDefault(); finish(event.type === 'touchend') }
    const mouseDown = (event: MouseEvent) => {
      const tab = tabOf(event.target)
      if (!tab || event.button !== 0) return
      drag.current = begin(tab, event.clientX, event.clientY, false)
      // From the press, not the lift: a fast move reaches a terminal frame before the tab lifts, and the frame would
      // take the rest of the drag.
      hold(drag.current)
    }
    const inChat = (element: Element | null | undefined) => !!element && element.closest('.chat-panel') === box.closest('.chat-panel')
    const tabIsGuest = (tab: HTMLElement) => !!tab.closest('.workspace-guests')
    const dropAt = (hit: Element | null, tab: HTMLElement) => {
      const target = hit?.closest<HTMLElement>('[data-group-drop]') ?? null
      if (target === tabListOf(tab)) return null
      if (!latest.current.onDropGroup || tabIsGuest(tab)) return null
      if (latest.current.shared) return box.contains(target) ? target : null
      return !latest.current.fixedAdd || inChat(target) ? target : null
    }
    let over: HTMLElement | null = null
    const hover = (target: HTMLElement | null) => { if (over === target) return; over?.classList.remove('drop-over'); over = target; over?.classList.add('drop-over') }
    // B1212: below the workspace strip, the tab leaves the strip and drops into a window slot, with the slot's drop hint.
    // The strip goes back to its first order and a label follows the pointer. Back over the strip, the reorder goes on.
    const overSlot = (state: Drag, point: Anchor) => {
      const target = latest.current.shared ? slotTarget() : null
      const over = !!target && point.y > box.getBoundingClientRect().bottom + SLOT_EXIT && target.over(point.x, point.y, state.id)
      if (over && !state.ghost) {
        hover(null)
        const ghost = document.createElement('div'), label = document.createElement('span')
        ghost.className = 'touch-ghost'; ghost.setAttribute('aria-hidden', 'true')
        label.textContent = state.tab.dataset.title ?? state.tab.textContent ?? ''
        ghost.append(label); document.body.append(ghost); state.ghost = ghost
        rearrange(state, () => setPreview(state.centers.map(item => item.id)))
        settle(state.tab)
      } else if (!over && state.ghost) {
        state.ghost.remove(); state.ghost = null
        target?.clear()
      }
      if (state.ghost) state.ghost.style.transform = `translate3d(${point.x}px, ${point.y}px, 0)`
      return over
    }
    const dragAt = (state: Drag, point: Anchor) => {
      state.moved = true
      if (state.lifted && overSlot(state, point)) return
      const hit = document.elementFromPoint(point.x, point.y)
      hover(dropAt(hit, state.tab))
      track(state, point.x)
    }
    const endAt = (state: Drag, point: Anchor | null) => {
      if (state.ghost && point) {
        finish(false)
        slotTarget()?.drop(point.x, point.y, state.id)
        return
      }
      const hit = point && document.elementFromPoint(point.x, point.y)
      const target = state.lifted ? dropAt(hit, state.tab) : null
      const source = tabListOf(state.tab)
      hover(null)
      if (target) {
        finish(false)
        if (target.dataset.groupDrop !== source?.dataset.groupDrop) latest.current.onDropGroup?.(state.id, target.dataset.groupDrop ?? '')
      } else finish(!!point && !tabIsGuest(state.tab) && (!latest.current.fixedAdd || !!source?.contains(hit)))
    }
    const mouseMove = (event: MouseEvent) => {
      const state = drag.current
      if (!state || state.touch) return
      // The button came up where the window did not see it (outside the browser): the press is over.
      if (!(event.buttons & 1)) { endAt(state, null); return }
      // The workspace strip lifts on a move in any direction: a tab can go straight down into a window slot.
      if (!state.lifted) { if ((latest.current.shared ? Math.hypot(event.clientX - state.startX, event.clientY - state.startY) : Math.abs(event.clientX - state.startX)) < 6) return; lift(state) }
      dragAt(state, { x: event.clientX, y: event.clientY })
    }
    const mouseUp = (event: MouseEvent) => {
      const state = drag.current
      if (state && !state.touch) endAt(state, { x: event.clientX, y: event.clientY })
    }
    const armMouse = () => { suppressClick.current = false }
    if (touchRow) {
      startHeldDrag.current = (tab, from) => {
        const state = begin(tab, from.x, from.y, true)
        drag.current = state
        lift(state)
        return { move: point => dragAt(state, point), finish: point => endAt(state, point) }
      }
      box.addEventListener('pointerdown', armMouse)
    } else {
      box.addEventListener('touchstart', touchStart, { passive: true })
      box.addEventListener('touchmove', touchMove, { passive: false })
      box.addEventListener('touchend', touchEnd, { passive: false })
      box.addEventListener('touchcancel', touchEnd)
    }
    box.addEventListener('mousedown', mouseDown)
    window.addEventListener('mousemove', mouseMove)
    window.addEventListener('mouseup', mouseUp)
    return () => {
      if (drag.current) window.clearTimeout(drag.current.timer)
      delete box.dataset.tabDragging
      window.clearTimeout(clickTimer)
      suppressClick.current = false
      for (const [tab, timer] of timers) { window.clearTimeout(timer); tab.style.transition = ''; tab.style.transform = '' }
      if (drag.current) { drag.current.tab.style.transition = ''; drag.current.tab.style.transform = '' }
      if (drag.current?.frames) holdFrames(false)
      if (drag.current?.ghost) { drag.current.ghost.remove(); slotTarget()?.clear() }
      drag.current = null
      startHeldDrag.current = null
      box.removeEventListener('pointerdown', armMouse)
      hover(null)
      box.removeEventListener('touchstart', touchStart)
      box.removeEventListener('touchmove', touchMove)
      box.removeEventListener('touchend', touchEnd)
      box.removeEventListener('touchcancel', touchEnd)
      box.removeEventListener('mousedown', mouseDown)
      window.removeEventListener('mousemove', mouseMove)
      window.removeEventListener('mouseup', mouseUp)
    }
  }, [touchRow])

  const byId = new Map([...tasks, ...guests].map(item => [item.id, item]))
  const shown = preview ? preview.flatMap(id => { const item = byId.get(id); return item ? [item] : [] }) : tasks
  const addTab = <>
    <button type="button" className="tab-add" aria-label={`${words.newRight} with a task`} title={`${words.newRight} with a task`} aria-haspopup="dialog" aria-expanded={!!taskAt}
      onPointerDown={startHold && (event => startHold(event, { open: setRowMenu }))}
      onKeyDown={workspace ? event => {
        if (event.key !== 'ContextMenu' && !(event.shiftKey && event.key === 'F10')) return
        event.preventDefault()
        setRowMenu(anchorOf(event))
      } : undefined}
      onClick={event => { const box = event.currentTarget.getBoundingClientRect(); setTaskAt({ x: box.right - 360, y: box.bottom + 6 }) }}><Plus size={16} /></button>
    {taskAt && createPortal(<NewTask api={api} pane={pane} at={taskAt} micOk={micOk} chime={chime} onClose={() => setTaskAt(null)} onEmpty={() => { setTaskAt(null); onSplit('right') }}
      onCreated={(id, made, warning) => { setTaskAt(null); setFresh(id); onUpdate(); if (warning || made) onNotice([warning, made && worktreeNotice(made)].filter(Boolean).join(' ')) }}
      onOpen={item => { setTaskAt(null); setFresh(item.id); onUpdate(); onOpenPane(item) }}
      onMoved={item => { setTaskAt(null); setFresh(item.id); onUpdate(); onOpenPane(item) }} />, document.body)}
  </>
  const renderTabs = (items: Pane[]) => {
    const tabStop = items.some(item => item.id === tabFocus) ? tabFocus : items.find(item => item.id === pane.id)?.id ?? items[0]?.id
    return (preview && items.some(item => item.id === preview[0]) ? shown : items).map(item => {
      const active = item.id === pane.id
      const picked = !!pick?.picked.has(item.id)
      const children = taskChildren(item, session.panes)
      const state = taskState(item, children)
      const advisor = isTaskAdvisor(item)
      const advising = advisor && state === 'working'
      const title = paneTitle(item)
      const index = shownIndex(item)
      const tag = tagColor(colors?.[item.id])
      const slots = workspace?.slots.flatMap((id, slot) => id === item.id ? [slot] : []) ?? []
      const accessible = `${title}${index ? ` ${index}` : ''}${tag ? `, ${tag} color` : ''}${item.from ? `, from ${item.from.name}` : ''}, ${advisor ? 'Advisor task' : 'Task'}${item.coordinator ? ', Coordinator' : ''}, ${advising ? 'Advising' : taskStateLabel[state]}${children.length ? `, ${helperCount(children.length)}` : ''}${picked ? ', selected' : ''}${slots.map(slot => `, slot ${slot + 1}${slot === workspace?.focus ? ', Focused' : ''}`).join('')}`
      const from = <TaskFrom pane={item} tooltip={!cells} />
      const count = children.length > 0 && <span className="task-count" aria-hidden="true">{children.length}</span>
      const label = <>
        {slots.map(slot => <span key={slot} className="tab-slot-number" data-focused={slot === workspace?.focus || undefined} aria-hidden="true">{slot + 1}</span>)}
        {shared ? <WorkspaceTabIcon pane={item} state={state} label={advising ? 'Advising' : undefined} /> : <TaskDot state={state} label={advising ? 'Advising' : undefined} />}
        {advisor && <Lightbulb size={14} className="tab-advisor" aria-hidden="true" />}
        <span className="pane-tab-name">{title}</span>{tagDot(tag)}{index && <span className="pane-index">{index}</span>}{item.coordinator && <Network size={12} className="tab-coordinator" aria-hidden="true" />}
        {cells ? (item.from || count) && <span className="stack-tab-chips">
          {item.from && <span className="stack-tab-from">{from}</span>}{count}
        </span> : <>{item.from && <span className="tab-from">{from}</span>}{count}</>}
      </>
      const content = <><button data-pane={item.id} data-select-pane={item.id} role="tab" aria-controls={panelId} aria-selected={active} aria-keyshortcuts={pick ? 'Delete' : undefined} className={[active ? 'active' : '', picked ? 'picked' : '', dragging === item.id ? 'dragging' : '', fresh === item.id ? 'task-new' : '', advisor ? 'advisor-tab' : '', advising ? 'advising' : ''].filter(Boolean).join(' ')}
      aria-label={accessible} title={cells ? accessible : undefined} data-title={title}
      tabIndex={item.id === tabStop ? 0 : -1} onFocus={() => setTabFocus(item.id)}
      onPointerDown={startHold && (event => {
        const tab = event.currentTarget
        startHold(event, {
          open: at => onPaneActions(item.id, at),
          drag: from => { workspace?.onDismissActions(); return startHeldDrag.current?.(tab, from) },
        })
      })}
      onClick={event => {
        if (suppressClick.current) return
        // Ctrl/Cmd+click adds or removes the tab, Shift+click picks a range; while choosing on touch, a tap picks.
        const mode = pick && pickMode(event, pick.choosing)
        if (mode) pick.onPick(item.id, mode, orderAround(event.currentTarget), pane.id)
        else openFromTab(event, item, onOpenPane)
      }}
      // Delete on a focused tab closes it, as in the WAI-ARIA tabs pattern; it asks first, like the ×.
      onKeyDown={event => {
        moveTabFocus(event)
        if (event.key === 'ContextMenu' || (event.shiftKey && event.key === 'F10')) {
          event.preventDefault()
          onPaneActions(item.id, anchorOf(event))
        }
        if (pick && event.key === 'Delete' && !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
          event.preventDefault()
          const box = event.currentTarget.getBoundingClientRect()
          pick.onCloseTab(item.id, { x: box.left, y: box.bottom + 4 })
        }
      }}
      onMouseEnter={cells ? undefined : clipTitle} onContextMenu={event => { event.preventDefault(); if (!drag.current?.touch && !suppressClick.current) onPaneActions(item.id, anchorOf(event)) }}>
      {cells ? <WorkspaceTabContent>{label}</WorkspaceTabContent> : label}
    </button>
    {/* A sibling, not inside the tab: a tab holds no other control. It sits over the tab's right edge (App.css). Not a
        Tab stop: the focused tab's Delete key does the same. Hidden while tabs are dragged, so it never lags behind. */}
    {pick && !preview && <button type="button" className={item.id === pane.id ? 'tab-close current' : 'tab-close'} data-close-for={item.id} data-ui="Close tab" tabIndex={-1} aria-label={`Close ${paneTitle(item)}`} title={`Close ${words.pane} (Delete)`}
      onClick={event => pick.onCloseTab(item.id, anchorOf(event))}
      onContextMenu={shared ? event => { event.preventDefault(); onPaneActions(item.id, anchorOf(event)) } : undefined}><X size={14} aria-hidden="true" /></button>}
    </>
    if (shared) return <WorkspaceTabCell key={item.id} current={active}>{content}</WorkspaceTabCell>
    if (stacks) return <div key={item.id} className="stack-tab">{content}</div>
    return <Fragment key={item.id}>{content}</Fragment>
    })
  }
  // While tabs are reordered, each tab draws its own highlight again.
  const tabList = <div className={['pane-tabs', !shared && !preview && ids.includes(pane.id) ? 'has-pill' : '', pick ? 'closable' : '', stacks ? 'stack-tabs' : ''].filter(Boolean).join(' ')}
    ref={strip} role={stacks || guests.length ? 'group' : 'tablist'} aria-label={`${stacks ? 'Stacks' : 'Tasks'} in ${session.name}`} data-ui="Session tabs" data-select-scope="">
    {!shared && <span className="pane-tab-pill" aria-hidden="true" />}
    {stackRows ? <div className="stack-tabs-row" style={stackTracks}>
      {stackRows.map(({ place, pill, expanded, color, tabs }) => <div key={place.id} className="tab-stack" style={shared ? undefined : { gridColumn: `span ${tabs.length + 1}` }}
        data-stack-color={color} data-open={expanded || undefined}>
        {shared ? <div className="workspace-stack-pill">{pill(startHold)}</div> : pill(undefined)}
        {tabs.length > 0 && <div className="stack-tablist" role="tablist"
          aria-label={tabs.some(item => item.id === pane.id) ? `Tasks in ${session.name}` : place.name} data-group-drop={place.id}>
          {renderTabs(tabs)}
        </div>}
      </div>)}
    </div> : guests.length ? <div className="workspace-own-tabs" role="tablist" aria-label={`Tasks in ${session.name}`}>{renderTabs(tasks)}</div> : renderTabs(tasks)}
    {guests.length > 0 && <div className="workspace-guests" role="tablist" aria-label="Tabs from other sessions">{renderTabs(guests)}</div>}
    {!fixedAdd && addTab}
  </div>
  if (!fixedAdd) return tabList
  return <div ref={tabRow} className={shared ? 'chat-tab-strip workspace-tabs' : 'chat-tab-strip'} data-strip-scroll={swipe || undefined} data-tab-fit={fit}
    onPointerDownCapture={startHold && (event => {
      if (event.pointerType !== 'touch') return
      // A browser can retarget a touch in the gap to a nearby button. Use the actual contact point.
      const hit = document.elementFromPoint(event.clientX, event.clientY)
      if (!hit || !event.currentTarget.contains(hit) || hit.closest('button, dialog')) return
      event.stopPropagation()
      startHold(event, { open: setRowMenu, ignoreTap: !!(event.target as Element).closest('button') })
    })}
    onContextMenu={workspace ? event => {
      if (event.defaultPrevented || rowMenu) return
      event.preventDefault()
      setRowMenu(anchorOf(event))
    } : undefined}>
    {workspace?.recent?.(startHold)}{tabList}{addTab}{workspace?.recentInline?.(new Set([...ids, pane.id]))}
    {workspace && rowMenu && <PopMenu at={rowMenu} label="Tab row" onClose={() => setRowMenu(null)}>
      <div className="action-list" role="menu" aria-label="Tab row actions">
        <button type="button" role="menuitem" onClick={() => { setRowMenu(null); setTaskAt(rowMenu) }}><Plus size={16} />New tab</button>
        <button type="button" role="menuitem" onClick={() => { setRowMenu(null); workspace.onNewStack(rowMenu) }}><FolderPlus size={16} />New stack</button>
        <hr role="separator" />
        <TabFitMenu fit={workspace.fit} onFit={fit => { workspace.onFit(fit); setRowMenu(null) }} />
      </div>
    </PopMenu>}
  </div>
})
