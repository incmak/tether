import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import type { KeyboardEvent } from 'react'
import { X } from 'lucide-react'
import type { Pane } from './api'
import type { TabFit } from './prefs'
import { AgentIcon, paneTitle, sessionName } from './Sidebar'
import type { Session } from './Sidebar'
import { anchorOf } from './hooks'
import type { Anchor } from './hooks'
import { tagDot } from './Organize'
import { focusTab } from './tabsKeyboard'
import { wheelSideways } from './wheelSideways'
import { taskChildren, taskState, taskStateLabel } from './taskTree'
import { WorkspaceTabCell, WorkspaceTabContent, WorkspaceTabIcon } from './WorkspaceTab'
import { holdFrames, paneRowProps, slotTarget } from './slotDrop'
import type { PaneSource } from './slotDrop'
import './RecentTabs.css'

const REORDER_CURVE = 'cubic-bezier(.2,.8,.2,1)'

interface RecentTabsProps {
  panes: Pane[]
  selected: string | undefined
  sessions: Session[]
  onOpen: (pane: Pane) => void
  onRemove: (id: string, at?: Anchor) => void
  onReorder?: (ids: string[]) => void
  fit?: TabFit
  /** Show the session name under each tab title in the Recent strip (default true). */
  showSession?: boolean
  /** Hide the "Recent" text label when the strip replaces the top tab row. */
  hideLabel?: boolean
  /** Tab colors (Organize.tsx, prefs.colors). */
  colors?: Record<string, string>
  /** Tab row mode (B1107): one-line chips after the workspace tabs, behind a dashed divider. */
  inline?: boolean
  /** B1212: drag a chip into a window slot; Shift+F10 opens its tab menu. */
  source?: PaneSource
}

/** Where focus goes when no chip is left: the strip's hide button, or the Recent tabs chevron of the tab row. */
const fallbackFocus = (from: Element | null | undefined) => (from?.closest('.recent-tabs-row, .workspace-tabs') ?? document.querySelector('.workspace-tabs'))
  ?.querySelector<HTMLButtonElement>(':scope > .recent-toggle, :scope > .recent-picker-toggle')

/** The inline group needs room for at least one chip; with less, it leaves the row (the dropdown still lists the tabs).
 *  It reads the row, not the group: the group's own width changes when it hides, the row's does not. */
function watchRoom(group: HTMLElement | null) {
  const row = group?.parentElement
  if (!group || !row) return
  const check = () => {
    const chip = group.querySelector<HTMLElement>('.recent-chip')
    const divider = group.querySelector<HTMLElement>('.recent-inline-divider')
    if (!chip || !divider) return
    const style = getComputedStyle(divider)
    const need = parseFloat(getComputedStyle(chip).minWidth) + divider.offsetWidth + parseFloat(style.marginInlineStart) + parseFloat(style.marginInlineEnd) + 4
    // The group's floor in RecentTabs.css: min(118px, 25%) of the row.
    const cramped = Math.min(118, row.clientWidth * 0.25) < need
    if (cramped !== (group.dataset.cramped === 'true')) group.dataset.cramped = String(cramped)
  }
  const resize = new ResizeObserver(check)
  resize.observe(row)
  check()
  return () => resize.disconnect()
}

const scrollToChip = (button?: HTMLButtonElement) => button?.scrollIntoView({ block: 'nearest', inline: 'nearest' })

export function RecentTabs({ panes, selected, sessions, onOpen, onRemove, onReorder, fit, showSession = true, hideLabel, colors, inline, source }: RecentTabsProps) {
  const buttons = useRef(new Map<string, HTMLButtonElement>())
  const strip = useRef<HTMLDivElement>(null)
  const [lastFocused, setLastFocused] = useState<string>()
  const [draggingId, setDraggingId] = useState<string | null>(null)
  const [previewIds, setPreviewIds] = useState<string[] | null>(null)
  const suppressClick = useRef(false)
  const orderedPanes = previewIds
    ? previewIds.map(id => panes.find(pane => pane.id === id)).filter((pane): pane is Pane => !!pane)
    : panes
  const current = orderedPanes.find(pane => pane.id === selected)?.id
  const tabStop = orderedPanes.find(pane => pane.id === lastFocused)?.id ?? current ?? orderedPanes[0]?.id
  const ids = orderedPanes.map(pane => pane.id).join(' ')

  useLayoutEffect(() => {
    if (draggingId) return
    const active = current ? buttons.current.get(current) : undefined
    scrollToChip(active)
    const box = strip.current
    if (!fit || !box) return
    const updateFade = () => {
      box.toggleAttribute('data-fade-left', box.scrollLeft > 2)
      box.toggleAttribute('data-fade-right', box.scrollLeft + box.clientWidth < box.scrollWidth - 2)
    }
    updateFade()
    box.addEventListener('scroll', updateFade, { passive: true })
    const resize = new ResizeObserver(() => {
      updateFade()
      if (active) scrollToChip(active)
    })
    resize.observe(box)
    return () => {
      box.removeEventListener('scroll', updateFade)
      resize.disconnect()
    }
  }, [current, fit, ids, draggingId])

  // A pane can close elsewhere while its chip has focus. Focus then goes to the chip that takes its place, not to the page.
  const before = useRef({ ids: [] as string[], lost: undefined as string | undefined })
  useLayoutEffect(() => {
    const { ids: old, lost } = before.current
    const now = ids ? ids.split(' ') : []
    before.current = { ids: now, lost: undefined }
    if (!lost || now.includes(lost) || buttons.current.get(lost)?.isConnected) return
    const next = now[Math.min(old.indexOf(lost), now.length - 1)]
    const target = next ? buttons.current.get(next) : fallbackFocus(strip.current)
    target?.focus()
  })

  // Smooth horizontal pointer drag-to-reorder in the Recent strip (with vertical drag-out handoff to workspace slots).
  const latest = useRef({ panes, onReorder, canDropSlot: !!source?.drag })
  useEffect(() => { latest.current = { panes, onReorder, canDropSlot: !!source?.drag } })

  useEffect(() => {
    const box = strip.current
    if (!box || !fit || inline) return
    const reduced = () => matchMedia('(prefers-reduced-motion: reduce)').matches
    const cellOf = (target: EventTarget | null) => {
      const cell = (target as Element | null)?.closest<HTMLElement>('.workspace-tab-cell[data-recent-cell]')
      return cell && box.contains(cell) ? cell : null
    }
    const cells = () => [...box.querySelectorAll<HTMLElement>('.workspace-tab-cell[data-recent-cell]')]
    const timers = new Map<HTMLElement, number>()
    let clickTimer = 0
    const settle = (cell: HTMLElement) => {
      const clear = () => { cell.style.transition = ''; cell.style.transform = ''; timers.delete(cell) }
      window.clearTimeout(timers.get(cell))
      if (reduced()) { clear(); return }
      void cell.offsetWidth
      cell.style.transition = `transform 180ms ${REORDER_CURVE}`
      cell.style.transform = 'translateX(0px)'
      timers.set(cell, window.setTimeout(clear, 190))
    }

    interface DragState {
      id: string
      pointerId: number
      startX: number
      startY: number
      startLeft: number
      scroll: number
      lifted: boolean
      inSlot: boolean
      order: string[]
      frames: boolean
    }
    let drag: DragState | null = null

    const onPointerDown = (event: PointerEvent) => {
      if (event.button !== 0 || event.pointerType === 'touch' || !latest.current.onReorder) return
      if ((event.target as Element | null)?.closest('.recent-remove')) return
      const cell = cellOf(event.target)
      const id = cell?.dataset.recentCell
      if (!cell || !id || latest.current.panes.length < 2) return
      drag = {
        id, pointerId: event.pointerId, startX: event.clientX, startY: event.clientY,
        startLeft: cell.offsetLeft, scroll: box.scrollLeft, lifted: false, inSlot: false,
        order: latest.current.panes.map(p => p.id), frames: false,
      }
      window.addEventListener('pointermove', onPointerMove)
      window.addEventListener('pointerup', onPointerEnd)
      window.addEventListener('pointercancel', onPointerEnd)
    }

    const onPointerMove = (event: PointerEvent) => {
      if (!drag || event.pointerId !== drag.pointerId) return
      const dx = event.clientX - drag.startX
      const dy = event.clientY - drag.startY
      if (!drag.lifted) {
        if (Math.hypot(dx, dy) < 5) return
        drag.lifted = true
        box.dataset.tabDragging = ''
        if (latest.current.canDropSlot) { holdFrames(true); drag.frames = true }
        setDraggingId(drag.id)
        setPreviewIds(drag.order)
      }
      const rect = box.getBoundingClientRect()
      const outside = latest.current.canDropSlot && (event.clientY > rect.bottom + 28 || event.clientY < rect.top - 28)
      if (outside) {
        drag.inSlot = true
        slotTarget()?.over(event.clientX, event.clientY, drag.id)
        return
      }
      if (drag.inSlot) {
        drag.inSlot = false
        slotTarget()?.clear()
      }
      // Edge auto-scroll while dragging horizontally
      if (event.clientX < rect.left + 32) box.scrollLeft -= 8
      else if (event.clientX > rect.right - 32) box.scrollLeft += 8

      const activeCell = box.querySelector<HTMLElement>(`.workspace-tab-cell[data-recent-cell="${CSS.escape(drag.id)}"]`)
      if (!activeCell) return
      const visualLeft = drag.startLeft + dx + (box.scrollLeft - drag.scroll)
      const shift = visualLeft - activeCell.offsetLeft
      activeCell.style.transition = 'none'
      activeCell.style.transform = `translateX(${shift}px)`

      const center = visualLeft + activeCell.offsetWidth / 2
      const list = cells()
      const currentIndex = drag.order.indexOf(drag.id)
      let targetIndex = currentIndex
      for (let i = 0; i < list.length; i++) {
        const other = list[i]
        const mid = other.offsetLeft + other.offsetWidth / 2
        if (i < currentIndex && center < mid) { targetIndex = i; break }
        if (i > currentIndex && center > mid) targetIndex = i
      }
      if (targetIndex !== currentIndex) {
        const beforeLeft = new Map(list.map(node => [node, node.offsetLeft]))
        const nextOrder = [...drag.order]
        const [moved] = nextOrder.splice(currentIndex, 1)
        nextOrder.splice(targetIndex, 0, moved)
        drag.order = nextOrder
        const scroll = box.scrollLeft
        flushSync(() => setPreviewIds(nextOrder))
        box.scrollLeft = scroll
        for (const node of cells()) {
          if (node.dataset.recentCell === drag.id) {
            node.style.transition = 'none'
            node.style.transform = `translateX(${visualLeft - node.offsetLeft}px)`
          } else {
            const prev = beforeLeft.get(node)
            if (prev !== undefined && prev !== node.offsetLeft) {
              node.style.transition = 'none'
              node.style.transform = `translateX(${prev - node.offsetLeft}px)`
              settle(node)
            }
          }
        }
      }
    }

    const onPointerEnd = (event: PointerEvent) => {
      if (!drag || event.pointerId !== drag.pointerId) return
      const finished = drag
      drag = null
      window.removeEventListener('pointermove', onPointerMove)
      window.removeEventListener('pointerup', onPointerEnd)
      window.removeEventListener('pointercancel', onPointerEnd)
      if (!finished.lifted) return
      delete box.dataset.tabDragging
      if (finished.frames) holdFrames(false)
      suppressClick.current = true
      window.clearTimeout(clickTimer)
      clickTimer = window.setTimeout(() => { suppressClick.current = false }, 50)
      if (finished.inSlot) {
        slotTarget()?.drop(event.clientX, event.clientY, finished.id)
        setDraggingId(null)
        setPreviewIds(null)
        return
      }
      const activeCell = box.querySelector<HTMLElement>(`.workspace-tab-cell[data-recent-cell="${CSS.escape(finished.id)}"]`)
      if (activeCell) settle(activeCell)
      const original = latest.current.panes.map(p => p.id)
      const changed = finished.order.length === original.length && finished.order.some((id, i) => id !== original[i])
      if (changed) latest.current.onReorder?.(finished.order)
      setDraggingId(null)
      setPreviewIds(null)
    }

    box.addEventListener('pointerdown', onPointerDown)
    return () => {
      box.removeEventListener('pointerdown', onPointerDown)
      window.removeEventListener('pointermove', onPointerMove)
      window.removeEventListener('pointerup', onPointerEnd)
      window.removeEventListener('pointercancel', onPointerEnd)
      window.clearTimeout(clickTimer)
      for (const timer of timers.values()) window.clearTimeout(timer)
      if (drag?.frames) holdFrames(false)
      delete box.dataset.tabDragging
    }
  }, [fit, inline])

  const moveByKey = (index: number, delta: -1 | 1) => {
    if (!onReorder) return
    const nextIndex = index + delta
    if (nextIndex < 0 || nextIndex >= orderedPanes.length) return
    const nextOrder = orderedPanes.map(p => p.id)
    const [moved] = nextOrder.splice(index, 1)
    nextOrder.splice(nextIndex, 0, moved)
    onReorder(nextOrder)
    requestAnimationFrame(() => buttons.current.get(moved)?.focus())
  }

  const onKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
      if (event.key === 'ArrowLeft') { event.preventDefault(); moveByKey(index, -1); return }
      if (event.key === 'ArrowRight') { event.preventDefault(); moveByKey(index, 1); return }
      return
    }
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
    const focus = (at: number) => {
      const chip = buttons.current.get(orderedPanes[at].id)
      if (chip) focusTab(chip)
    }
    switch (event.key) {
      case 'ArrowRight': focus((index + 1) % orderedPanes.length); break
      case 'ArrowLeft': focus((index - 1 + orderedPanes.length) % orderedPanes.length); break
      case 'Home': focus(0); break
      case 'End': focus(orderedPanes.length - 1); break
      case 'Delete':
      case 'Backspace':
        onRemove(orderedPanes[index].id, anchorOf(event))
        break
      default: return
    }
    event.preventDefault()
  }

  const chips = <>
    {orderedPanes.map((pane, index) => {
      const title = paneTitle(pane)
      const owner = sessions.find(item => item.id === pane.tmux_session)
      const session = owner?.name ?? sessionName(pane)
      const state = fit || inline ? taskState(pane, taskChildren(pane, owner?.panes ?? [])) : undefined
      // In the Recent strip (fit && !inline), our pointer handler owns both horizontal reorder and vertical slot-drop.
      const rowSource = fit && !inline && source ? { ...source, drag: false } : source
      const row = paneRowProps(pane.id, rowSource, () => null, () => undefined, () => null)
      const content = <>
        <button type="button" className="recent-open" data-recent-pane={pane.id} aria-current={pane.id === current ? 'true' : undefined}
          aria-label={fit || inline ? `${title}, ${session}` : undefined} aria-description={state ? taskStateLabel[state] : undefined}
          title={`${title} · ${session}`} tabIndex={pane.id === tabStop ? 0 : -1}
          ref={node => {
            if (!node) return
            buttons.current.set(pane.id, node)
            return () => {
              // Runs before React removes the node, so the focused chip is still known here.
              if (document.activeElement === node) before.current.lost = pane.id
              buttons.current.delete(pane.id)
            }
          }}
          onFocus={event => { setLastFocused(pane.id); scrollToChip(event.currentTarget) }}
          {...row} aria-keyshortcuts={source ? 'Delete Shift+F10' : 'Delete'}
          onMouseDown={event => { if (event.button === 1) event.preventDefault() }}
          onAuxClick={event => { if (event.button === 1) { event.preventDefault(); onRemove(pane.id, anchorOf(event)) } }}
          onKeyDown={event => { row.onKeyDown?.(event); if (!event.defaultPrevented) onKeyDown(event, index) }}
          onClick={() => { if (!suppressClick.current) onOpen(pane) }}>
          {inline && state ? <><WorkspaceTabIcon pane={pane} state={state} /><span className="recent-name">{title}</span></>
            : state ? <WorkspaceTabContent><WorkspaceTabIcon pane={pane} state={state} />
            <span className={showSession ? 'recent-tab-label' : 'recent-tab-label single-line'}>
              <span className="recent-name pane-tab-name">{title}</span>
              {showSession && <small>{session}</small>}
            </span>
            {tagDot(colors?.[pane.id])}
          </WorkspaceTabContent> : <><AgentIcon agent={pane.agent} icon={pane.pane_icon} size={14} /><span className="recent-name">{title}</span></>}
        </button>
        <button type="button" className="recent-remove" tabIndex={-1} aria-label={`Close or remove ${title}`}
          title="Close tab or remove from recent (Delete)" onClick={event => onRemove(pane.id, anchorOf(event))}><X size={12} strokeWidth={2.4} /></button>
      </>
      return fit
        ? <WorkspaceTabCell key={pane.id} current={pane.id === current} data-recent-cell={pane.id} data-dragging={draggingId === pane.id || undefined}>{content}</WorkspaceTabCell>
        : <div className="recent-chip" key={pane.id} data-on={pane.id === current || undefined}>{content}</div>
    })}
  </>
  if (inline) return orderedPanes.length ? <div className="recent-inline" ref={watchRoom} onContextMenu={event => event.stopPropagation()}>
    <span className="recent-inline-divider" aria-hidden="true" />
    <div className="recent-tabs" data-inline="" role="toolbar" aria-label="Recent tabs" ref={node => { strip.current = node; return wheelSideways(node) }}>{chips}</div>
  </div> : null
  return <div className="recent-tabs" id="recent-tabs" data-tab-fit={fit} role="toolbar" aria-label="Recent tabs" ref={node => { strip.current = node; return wheelSideways(node) }}>
    {!hideLabel && <span className="recent-label" aria-hidden="true">Recent</span>}
    {chips}
    {!orderedPanes.length && <p className="recent-empty">No recent tabs</p>}
  </div>
}
