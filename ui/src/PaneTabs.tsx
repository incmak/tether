import { createPortal, flushSync } from 'react-dom'
import { Fragment, forwardRef, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState } from 'react'
import type { CSSProperties } from 'react'
import { useWords } from './words'
import { Lightbulb, Network, Plus, X } from 'lucide-react'
import { TaskDot, TaskFrom } from './TaskChips'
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
  pill: React.ReactNode
  expanded: boolean
  color: StackColor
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
  /** Several chosen tabs (Ctrl/Cmd/Shift+click) and the × close on each tab (tabSelection.ts). */
  pick?: TabPickControls
  api: Api
  onUpdate: () => void
  micOk: boolean
  chime: boolean
  onNotice: (text: string) => void
}
// One shared pill marks the active tab. A side swipe on the chat slides it toward the next tab with the finger.
const SLIDE_CURVE = 'cubic-bezier(.2,.8,.2,1)'
const scrollByStrip = new Map<string, number>()  // the strip remounts with each pane: keep the scroll place of each session's stack
const swipeScroll = new WeakMap<HTMLElement, number>()  // strip scroll when the swipe started
const scrollTween = new WeakMap<HTMLElement, number>()
interface TabPosition { left: number; top: number; width: number; height: number }
const swipePositions = new WeakMap<HTMLElement, { fromId: string; toId: string | null; from: TabPosition; to: TabPosition }>()
interface TabSnapshot { strip: string; active: string; scroll: number; tabs: Map<string, TabPosition>; pill?: TabPosition }
// Chat remounts when its pane changes. Retain geometry so closing the active tab can still animate.
const closedTabPositions = new Map<string, TabSnapshot>()
const positionOf = (element: HTMLElement): TabPosition => ({ left: element.offsetLeft, top: element.offsetTop, width: element.offsetWidth, height: element.offsetHeight })
const tabTransform = (position: TabPosition, dx = 0) => `translate(${position.left + dx}px, ${position.top}px)`

// Measure the shown stack with the same flex strip that sizes plain desktop tabs.
function measureShownTabs(strip: HTMLDivElement, shown: HTMLElement) {
  const measure = document.createElement('div')
  measure.className = strip.classList.contains('closable') ? 'pane-tabs closable' : 'pane-tabs'
  measure.style.cssText = 'position:absolute; inline-size:max-content; block-size:0; visibility:hidden;'
  measure.inert = true
  for (const control of shown.querySelectorAll<HTMLElement>('[role="tab"], .tab-close')) {
    const plain = control.cloneNode(true) as HTMLElement
    plain.removeAttribute('id')
    plain.removeAttribute('style')
    const content = plain.querySelector('.stack-tab-content')
    if (content) {
      for (const wrapper of content.querySelectorAll('.stack-tab-chips, .stack-tab-from')) wrapper.replaceWith(...wrapper.childNodes)
      content.replaceWith(...content.childNodes)
    }
    measure.append(plain)
  }
  strip.parentElement?.append(measure)
  const width = measure.getBoundingClientRect().width
  measure.remove()
  return width
}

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

interface Drag { id: string; tab: HTMLElement; startX: number; startY: number; startLeft: number; scroll: number; x: number; lastAt: number; speed: number; lifted: boolean; moved: boolean; touch: boolean; timer: number; centers: { id: string; x: number }[] }
const REORDER_CURVE = 'cubic-bezier(.32,.72,0,1)'

// Tabs for the panes of one session. Reorder: long-press a tab, then drag it (a mouse drags at once).
// A long press without a drag opens the pane actions, as before. Only Tether's order changes; tmux panes stay put.
export const PaneTabs = forwardRef<HTMLDivElement, Props>(function PaneTabs({ session, pane, panelId, onOpenPane, onPaneActions, onSplit, onReorder, onDropGroup, stacks, fixedAdd, pick, api, onUpdate, micOk, chime, onNotice }, ref) {
  const strip = useRef<HTMLDivElement>(null)
  const words = useWords()
  useImperativeHandle(ref, () => strip.current!)
  const drag = useRef<Drag | null>(null)
  const suppressClick = useRef(false)
  const [preview, setPreviewState] = useState<string[] | null>(null)
  const previewNow = useRef<string[] | null>(null)
  const setPreview = (next: string[] | null) => { previewNow.current = next; setPreviewState(next) }
  const [dragging, setDragging] = useState<string | null>(null)
  const [taskAt, setTaskAt] = useState<Anchor | null>(null)
  const [fresh, setFresh] = useState<string | null>(null)  // the tab a task just opened: it lands with a glow
  useEffect(() => { if (!fresh) return; const timer = window.setTimeout(() => setFresh(null), 1600); return () => window.clearTimeout(timer) }, [fresh])
  const stackRows = stacks?.map(stack => ({ ...stack, tabs: stack.expanded ? stack.place.panes.filter(item => !item.task) : [] }))
  const tasks = stackRows ? stackRows.flatMap(stack => stack.tabs) : session.panes.filter(item => !item.task)
  const ids = tasks.map(item => item.id)
  const [tabFocus, setTabFocus] = useState(pane.id)
  const order = ids.join()
  const stackPaneIds = stacks ? session.panes.map(item => item.id).join() : undefined
  const stackOrder = stacks?.map(({ place }) => place.id).join()
  const stackTracks: CSSProperties | undefined = stackRows && {
    gridTemplateColumns: stackRows.flatMap(({ tabs }) => [
      'max-content',
      ...tabs.map(() => 'minmax(var(--stack-tab-min), 1fr)'),
    ]).join(' '),
  }
  const positions = useRef<TabSnapshot | null>(null)
  const key = stacks ? `${session.id}/stacks` : stripKey(session.id, groupOf(pane, session.groups))
  // Before paint: restore the strip scroll and put the pill on the active tab. Tab sizes change with names and state dots.
  useLayoutEffect(() => {
    const box = strip.current
    if (!box) return
    const tabButtons = box.querySelectorAll<HTMLElement>('[role="tab"]')
    const openPills = [...box.querySelectorAll<HTMLElement>('.tab-stack[data-open] > .stack-pill')]
    const active = box.querySelector<HTMLElement>('[aria-selected="true"]')
    const shown = active?.closest<HTMLElement>('.stack-tablist')
    const grouped = box.classList.contains('stack-tabs')
    const tabArea = grouped ? box.closest<HTMLElement>('.chat-header-tabs') : null
    const tools = tabArea?.parentElement?.querySelector<HTMLElement>(':scope > .chat-header-tools')
    const details = tools?.querySelector<HTMLElement>('.chat-title')
    const minimum = grouped ? parseFloat(getComputedStyle(box).getPropertyValue('--stack-tab-min')) : 0
    let measuredStyle = ''
    let naturalWidth = active ? Infinity : 0
    if (grouped && !active) box.style.setProperty('--shown-tabs-width', '0px')
    const measureReserve = (force = false) => {
      if (!shown || !active) return
      const { paddingInlineStart, paddingInlineEnd, columnGap, fontFamily, fontSize, fontWeight } = getComputedStyle(active)
      const style = [paddingInlineStart, paddingInlineEnd, columnGap, fontFamily, fontSize, fontWeight].join('|')
      if (force || style !== measuredStyle) {
        const width = measureShownTabs(box, shown)
        if (width > 0) {
          naturalWidth = width
          measuredStyle = style
          box.style.setProperty('--shown-tabs-width', `${width}px`)
        }
      }
    }
    const fitTools = () => {
      if (!tabArea || !tools || !details) return
      tools.style.removeProperty('max-width')
      // Keep the natural wrap decision. On a shared row, the details label can make room for a full tab.
      if (naturalWidth >= minimum || tools.offsetTop !== tabArea.offsetTop) return
      const needed = minimum - box.getBoundingClientRect().width
      const spare = details.getBoundingClientRect().width - parseFloat(getComputedStyle(details).minWidth)
      if (needed > 0 && needed <= spare) tools.style.maxWidth = `${tools.getBoundingClientRect().width - needed}px`
    }
    const measureLabels = () => { measureReserve(true); fitTools() }
    const updateCloseButtons = () => {
      if (!grouped) return
      for (const tab of tabButtons) tab.parentElement?.toggleAttribute('data-wide-close', tab.getBoundingClientRect().width >= 160)
    }
    measureReserve()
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
    const reveal = () => {
      const target = box.querySelector<HTMLElement>('[aria-selected="true"]') ?? box.querySelector<HTMLElement>('.stack-pill[data-shows-chat]')
      if (target) box.scrollLeft = revealLeft(box.scrollLeft, box.clientWidth, box.scrollWidth, target.offsetLeft, target.offsetWidth)
    }
    reveal()
    if (active) restoreTabFocus(box, pane.id)
    const capture = () => {
      const tabs = new Map([...box.querySelectorAll<HTMLElement>('[data-pane]')].map(tab => [tab.dataset.pane!, positionOf(tab)]))
      const add = box.querySelector<HTMLElement>('.tab-add')
      if (add) tabs.set('+', positionOf(add))
      for (const close of box.querySelectorAll<HTMLElement>('.tab-close')) tabs.set(`×${close.dataset.closeFor}`, positionOf(close))
      positions.current = { strip: key, active: pane.id, scroll: box.scrollLeft, tabs, pill: tabs.get(pane.id) }
    }
    const save = () => { scrollByStrip.set(key, box.scrollLeft); capture() }
    const place = () => { if (swipeScroll.get(box) === undefined) movePill(box, null, 0) }
    place()
    const animations: Animation[] = []
    if (closing && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
      const timing = { duration: 220, easing: SLIDE_CURVE }
      const dx = box.scrollLeft - before.scroll
      for (const tab of box.querySelectorAll<HTMLElement>('[data-pane], .tab-add, .tab-close')) {
        const old = before.tabs.get(tab.dataset.closeFor ? `×${tab.dataset.closeFor}` : tab.dataset.pane ?? '+')
        if (old) animations.push(tab.animate([{ transform: `translate(${old.left - tab.offsetLeft + dx}px, ${old.top - tab.offsetTop}px)` }, { transform: 'translate(0, 0)' }], timing))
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
    // A narrower strip must not push the open tab out of view. Only the strip's own width counts, so a tab
    // that changes size never pulls back a strip the user scrolled.
    let width = box.clientWidth
    const observer = new ResizeObserver(() => {
      measureReserve()
      fitTools()
      updateCloseButtons()
      if (box.clientWidth !== width && swipeScroll.get(box) === undefined) { width = box.clientWidth; reveal() }
      place()
    })
    observer.observe(box)  // A layout change can move the tabs (Zed centres them) without resizing any of them.
    if (tabArea) observer.observe(tabArea)
    for (const control of [...tabButtons, ...openPills]) observer.observe(control)
    const labelObserver = shown && new MutationObserver(measureLabels)
    if (shown) {
      labelObserver?.observe(shown, { subtree: true, childList: true, characterData: true, attributeFilter: ['class'] })
      document.fonts.addEventListener('loadingdone', measureLabels)
    }
    box.addEventListener('scroll', save, { passive: true })
    return () => {
      observer.disconnect(); labelObserver?.disconnect(); box.removeEventListener('scroll', save)
      if (shown) document.fonts.removeEventListener('loadingdone', measureLabels)
      tools?.style.removeProperty('max-width')
      animations.forEach(animation => animation.cancel())
      if (positions.current) {
        closedTabPositions.delete(pane.id)
        closedTabPositions.set(pane.id, positions.current)
        if (closedTabPositions.size > 40) closedTabPositions.delete(closedTabPositions.keys().next().value!)
      }
      cancelAnimationFrame(scrollTween.get(box) ?? 0)
      swipeScroll.delete(box)
      swipePositions.delete(box)
    }
  }, [pane.id, order, stackOrder, stackPaneIds, key])
  const latest = useRef({ onReorder, onPaneActions, onDropGroup, fixedAdd })
  latest.current = { onReorder, onPaneActions, onDropGroup, fixedAdd }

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
        const dx = before.get(tab)! - tab.offsetLeft
        tab.style.transform = `translateX(${dx}px)`
        if (tab !== state.tab) settle(tab)
      }
    }
    const begin = (tab: HTMLElement, x: number, y: number, touch: boolean): Drag => ({
      id: tab.dataset.pane!, tab, startX: x, startY: y, startLeft: tab.offsetLeft + stop(tab), scroll: box.scrollLeft,
      x, lastAt: performance.now(), speed: 0, lifted: false, moved: false, touch, timer: 0, centers: [],
    })
    // Tab centers in strip coordinates, so a scrolled strip still maps the finger to the right slot.
    const lift = (state: Drag) => {
      state.centers = tabSiblings(state.tab).map(tab => ({ id: tab.dataset.pane!, x: tab.offsetLeft + tab.offsetWidth / 2 }))
      state.lifted = true
      if (state.touch) navigator.vibrate?.(15)
      setDragging(state.id)
      setPreview(state.centers.map(item => item.id))
    }
    const move = (state: Drag, x: number, carry = 0) => {
      const rect = box.getBoundingClientRect()
      if (x < rect.left + 32) box.scrollLeft -= 8
      else if (x > rect.right - 32) box.scrollLeft += 8
      const tabs = tabSiblings(state.tab)
      const min = Math.min(...tabs.map(tab => tab.offsetLeft))
      const max = Math.max(...tabs.map(tab => tab.offsetLeft + tab.offsetWidth)) - state.tab.offsetWidth
      const left = state.startLeft + x - state.startX + box.scrollLeft - state.scroll
      const bound = Math.max(min, Math.min(max, left))
      state.tab.style.transition = 'none'
      state.tab.style.transform = `translateX(${bound + (left - bound) * .25 - state.tab.offsetLeft}px)`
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
      if (!state) return
      window.clearTimeout(state.timer)
      if (commit && state.moved && !reduced() && performance.now() - state.lastAt < 80 && Math.abs(state.speed) > .4 && Math.sign(state.speed) === Math.sign(state.x - state.startX)) {
        const direction = Math.sign(state.speed)
        const neighbor = state.centers[state.centers.findIndex(item => item.id === state.id) + direction]
        const edge = neighbor ? neighbor.x + box.getBoundingClientRect().left - box.scrollLeft + direction : state.x
        const projected = state.x + state.speed * 100
        move(state, state.x, (direction > 0 ? Math.max(edge, projected) : Math.min(edge, projected)) - state.x)
      }
      if (state.lifted) {
        suppressClick.current = true
        window.clearTimeout(clickTimer)
        clickTimer = window.setTimeout(() => { suppressClick.current = false }, 400)
        const order = previewNow.current
        rearrange(state, () => {
          if (commit && state.moved && order && order.join() !== state.centers.map(item => item.id).join()) latest.current.onReorder(order)
          setPreview(null)
        })
        if (commit && !state.moved && state.touch) latest.current.onPaneActions(state.id)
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
    }
    const inChat = (element: Element | null | undefined) => !!element && element.closest('.chat-panel') === box.closest('.chat-panel')
    const dropAt = (hit: Element | null, tab: HTMLElement) => {
      const target = hit?.closest<HTMLElement>('[data-group-drop]') ?? null
      if (target === tabListOf(tab)) return null
      return latest.current.onDropGroup && (!latest.current.fixedAdd || inChat(target)) ? target : null
    }
    let over: HTMLElement | null = null
    const hover = (target: HTMLElement | null) => { if (over === target) return; over?.classList.remove('drop-over'); over = target; over?.classList.add('drop-over') }
    const mouseMove = (event: MouseEvent) => {
      const state = drag.current
      if (!state || state.touch) return
      if (!state.lifted) { if (Math.abs(event.clientX - state.startX) < 6) return; lift(state) }
      state.moved = true
      const hit = document.elementFromPoint(event.clientX, event.clientY)
      hover(dropAt(hit, state.tab))
      track(state, event.clientX)
    }
    const mouseUp = (event: MouseEvent) => {
      const state = drag.current
      if (!state || state.touch) return
      const hit = document.elementFromPoint(event.clientX, event.clientY)
      const target = state.lifted ? dropAt(hit, state.tab) : null
      const source = tabListOf(state.tab)
      hover(null)
      if (target) {
        finish(false)
        if (target.dataset.groupDrop !== source?.dataset.groupDrop) latest.current.onDropGroup?.(state.id, target.dataset.groupDrop ?? '')
      } else finish(!latest.current.fixedAdd || !!source?.contains(hit))
    }
    box.addEventListener('touchstart', touchStart, { passive: true })
    box.addEventListener('touchmove', touchMove, { passive: false })
    box.addEventListener('touchend', touchEnd, { passive: false })
    box.addEventListener('touchcancel', touchEnd)
    box.addEventListener('mousedown', mouseDown)
    window.addEventListener('mousemove', mouseMove)
    window.addEventListener('mouseup', mouseUp)
    return () => {
      if (drag.current) window.clearTimeout(drag.current.timer)
      window.clearTimeout(clickTimer)
      for (const [tab, timer] of timers) { window.clearTimeout(timer); tab.style.transition = ''; tab.style.transform = '' }
      if (drag.current) { drag.current.tab.style.transition = ''; drag.current.tab.style.transform = '' }
      drag.current = null
      hover(null)
      box.removeEventListener('touchstart', touchStart)
      box.removeEventListener('touchmove', touchMove)
      box.removeEventListener('touchend', touchEnd)
      box.removeEventListener('touchcancel', touchEnd)
      box.removeEventListener('mousedown', mouseDown)
      window.removeEventListener('mousemove', mouseMove)
      window.removeEventListener('mouseup', mouseUp)
    }
  }, [])

  const byId = new Map(tasks.map(item => [item.id, item]))
  const shown = preview ? preview.flatMap(id => { const item = byId.get(id); return item ? [item] : [] }) : tasks
  const addTab = <>
    <button className="tab-add" aria-label={`${words.newRight} with a task`} title={`${words.newRight} with a task`} aria-haspopup="dialog" aria-expanded={!!taskAt}
      onClick={event => { const box = event.currentTarget.getBoundingClientRect(); setTaskAt({ x: box.right - 360, y: box.bottom + 6 }) }}><Plus size={16} /></button>
    {taskAt && createPortal(<NewTask api={api} pane={pane} at={taskAt} micOk={micOk} chime={chime} onClose={() => setTaskAt(null)} onEmpty={() => { setTaskAt(null); onSplit('right') }}
      onCreated={(id, made) => { setTaskAt(null); setFresh(id); onUpdate(); if (made) onNotice(worktreeNotice(made)) }}
      onOpen={item => { setTaskAt(null); setFresh(item.id); onUpdate(); onOpenPane(item) }}
      onMoved={item => { setTaskAt(null); setFresh(item.id); onUpdate(); onOpenPane(item) }} />, document.body)}
  </>
  const renderTabs = (items: Pane[]) => {
    const tabStop = items.some(item => item.id === tabFocus) ? tabFocus : items.find(item => item.id === pane.id)?.id ?? items[0]?.id
    const Cell = stacks ? 'div' : Fragment
    return (preview && items.some(item => item.id === preview[0]) ? shown : items).map(item => {
      const picked = !!pick?.picked.has(item.id)
      const children = taskChildren(item, session.panes)
      const state = taskState(item, children)
      const advisor = isTaskAdvisor(item)
      const advising = advisor && state === 'working'
      const title = paneTitle(item)
      const index = shownIndex(item)
      const accessible = `${title}${index ? ` ${index}` : ''}${item.from ? `, from ${item.from.name}` : ''}, ${advisor ? 'Advisor task' : 'Task'}${item.coordinator ? ', Coordinator' : ''}, ${advising ? 'Advising' : taskStateLabel[state]}${children.length ? `, ${helperCount(children.length)}` : ''}${picked ? ', selected' : ''}`
      const from = <TaskFrom pane={item} tooltip={!stacks} />
      const count = children.length > 0 && <span className="task-count" aria-hidden="true">{children.length}</span>
      const label = <>
        <TaskDot state={state} label={advising ? 'Advising' : undefined} />{advisor && <Lightbulb size={14} className="tab-advisor" aria-hidden="true" />}
        <span className="pane-tab-name">{title}</span>{index && <span className="pane-index">{index}</span>}{item.coordinator && <Network size={12} className="tab-coordinator" aria-hidden="true" />}
        {stacks ? (item.from || count) && <span className="stack-tab-chips">
          {item.from && <span className="stack-tab-from">{from}</span>}{count}
        </span> : <>{from}{count}</>}
      </>
      return <Cell key={item.id} {...stacks ? { className: 'stack-tab' } : {}}><button data-pane={item.id} data-select-pane={item.id} role="tab" aria-controls={panelId} aria-selected={item.id === pane.id} aria-keyshortcuts={pick ? 'Delete' : undefined} className={[item.id === pane.id ? 'active' : '', picked ? 'picked' : '', dragging === item.id ? 'dragging' : '', fresh === item.id ? 'task-new' : '', advisor ? 'advisor-tab' : '', advising ? 'advising' : ''].filter(Boolean).join(' ')}
      aria-label={accessible} title={stacks ? accessible : undefined}
      tabIndex={item.id === tabStop ? 0 : -1} onFocus={() => setTabFocus(item.id)}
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
      onMouseEnter={stacks ? undefined : clipTitle} onContextMenu={event => { event.preventDefault(); if (!drag.current?.touch && !suppressClick.current) onPaneActions(item.id, anchorOf(event)) }}>
      {stacks ? <span className="stack-tab-content">{label}</span> : label}
    </button>
    {/* A sibling, not inside the tab: a tab holds no other control. It sits over the tab's right edge (App.css). Not a
        Tab stop: the focused tab's Delete key does the same. Hidden while tabs are dragged, so it never lags behind. */}
    {pick && !preview && <button type="button" className={item.id === pane.id ? 'tab-close current' : 'tab-close'} data-close-for={item.id} data-ui="Close tab" tabIndex={-1} aria-label={`Close ${paneTitle(item)}`} title={`Close ${words.pane} (Delete)`}
      onClick={event => pick.onCloseTab(item.id, anchorOf(event))}><X size={14} aria-hidden="true" /></button>}
    </Cell> })
  }
  // While tabs are reordered, each tab draws its own highlight again.
  const tabList = <div className={['pane-tabs', !preview && ids.includes(pane.id) ? 'has-pill' : '', pick ? 'closable' : '', stacks ? 'stack-tabs' : ''].filter(Boolean).join(' ')}
    ref={strip} role={stacks ? 'group' : 'tablist'} aria-label={`${stacks ? 'Stacks' : 'Tasks'} in ${session.name}`} data-ui="Session tabs" data-select-scope="">
    <span className="pane-tab-pill" aria-hidden="true" />
    {stackRows ? <div className="stack-tabs-row" style={stackTracks}>
      {stackRows.map(({ place, pill, expanded, color, tabs }) => <div key={place.id} className="tab-stack" style={{ gridColumn: `span ${tabs.length + 1}` }}
        data-stack-color={color} data-open={expanded || undefined}>
        {pill}
        {tabs.length > 0 && <div className="stack-tablist" role="tablist"
          aria-label={tabs.some(item => item.id === pane.id) ? `Tasks in ${session.name}` : place.name} data-group-drop={place.id}>
          {renderTabs(tabs)}
        </div>}
      </div>)}
    </div> : renderTabs(tasks)}
    {!fixedAdd && addTab}
  </div>
  return fixedAdd ? <div className="chat-tab-strip">{tabList}{addTab}</div> : tabList
})
