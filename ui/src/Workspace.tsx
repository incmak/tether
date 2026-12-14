import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { MouseEvent as ReactMouseEvent, ReactNode } from 'react'
import { ChevronUp, Search, X } from 'lucide-react'
import type { Pane } from './api'
import type { DesktopLayout } from './prefs'
import { useModal } from './hooks'
import { agentNames, paneTitle, shownIndex } from './Sidebar'
import { profileSuffix } from './provider'
import type { Session } from './Sidebar'
import { DRAG_CHAT, DRAG_PANE, DRAG_SESSION, DRAG_SLOT, clampRow, columnBounds, equalBounds, moveBound, edgeDrop, panelCols, tracks } from './workspace'
import type { Side } from './workspace'
import { setSlotTarget } from './slotDrop'

const PAD = 8, GAP = 8

interface WorkspaceProps {
  /** No view: one visible pane, no workspace chrome. The same tree keeps chats mounted across the breakpoint. */
  bare?: boolean
  inert?: boolean
  layout: DesktopLayout
  slots: Pane[]
  focus: number
  zoomed: boolean
  onFocus: (index: number) => void
  onLayout: (patch: Partial<DesktopLayout>) => void
  renderSlot: (pane: Pane, index: number, shown: number) => ReactNode
  tabs?: ReactNode
  tabsOnTop?: boolean
  recent?: ReactNode
  panels?: (hidden: boolean) => ReactNode
  /** Drops from the sidebar (a pane or a whole session) and from another slot's header. A side means "next to this slot". */
  onDropPane: (id: string, index: number, side: Side | null) => void
  onDropSession: (id: string) => void
  /** A past chat from the sidebar: it opens as a new tab, then shows here. */
  onDropChat: (data: string, index: number, side: Side | null) => void
  onSwap: (from: number, to: number) => void
}

type Drop = { index: number; mode: 'replace' | 'swap' | 'session' | Side }

export function RecentStrip({ lead, strip, add, choices, onHide, onContextMenu, topOnly }: {
  lead?: ReactNode
  strip: ReactNode
  add?: ReactNode
  choices: ReactNode
  onHide?: () => void
  onContextMenu?: (event: ReactMouseEvent<HTMLDivElement>) => void
  topOnly?: boolean
}) {
  return <div className="recent-tabs-row" id="tabs-and-layout-strip" data-top-only={topOnly || undefined} onContextMenu={onContextMenu}>
    {lead}
    {strip}
    {add}
    {choices}
    {onHide && <button type="button" className="icon-button recent-toggle" aria-label="Hide tabs and layout strip" title="Hide tabs and layout strip"
      aria-controls="tabs-and-layout-strip" onClick={onHide}><ChevronUp size={16} aria-hidden="true" /></button>}
  </div>
}

/** Desktop workspace: a grid of slots with dividers you can drag, or move with the arrow keys. */
// Targets that do their own thing on a click, plus selectable chat content.
// Activating an unfocused window on its title or empty chat area puts the caret in its message box (B1207).
// Clicking inside the already-focused window or on message text must not hijack focus into the composer,
// which would expand the compact composer and jump the chat mid-selection or double-click.
const OWN_CLICK = 'a[href], button, input, textarea, select, summary, label, [contenteditable]:not([contenteditable="false"]), [role="button"], [role="menuitem"], [role="tab"], [role="option"], dialog, [draggable="true"], [data-msg-id], .assistant-message, .user-message, .peer-message, .terminal-block, .shell-command, .shell-output, .status-content, .choice-text, .tool-row, .notice-line, .watch-row, .working-line, .notice-stack, pre, code'

function focusComposer(slot: Element) {
  const box = slot.querySelector<HTMLTextAreaElement>('.composer textarea')
  if (!box || box.disabled || box.readOnly || !box.getClientRects().length || box.closest('[inert]')) return
  box.focus({ preventScroll: true })
}

export function Workspace({ bare = false, inert, layout, slots, focus, zoomed, onFocus, onLayout, renderSlot, tabs, tabsOnTop, recent, panels, onDropPane, onDropSession, onDropChat, onSwap }: WorkspaceProps) {
  const shown = bare || zoomed ? slots.slice(focus, focus + 1) : slots
  const [lastSlotIds, setLastSlotIds] = useState<string[]>([])
  // Keep previously rendered slots in desk order so their iframe nodes never move when a slot is hidden.
  const rendered = slots.filter(pane => shown.includes(pane) || lastSlotIds.includes(pane.id))
  if (rendered.length !== lastSlotIds.length || rendered.some((pane, index) => pane.id !== lastSlotIds[index])) {
    setLastSlotIds(rendered.map(pane => pane.id))
  }
  // Below the breakpoint, hold the panel column only with the same panels it showed: another desk's column never mounts hidden.
  const panelIds = panels ? panelCols(layout).flatMap(col => col.items.map(item => item.id)).join(' ') : ''
  const [heldPanelIds, setHeldPanelIds] = useState('')
  const renderPanels = !bare || (!!panelIds && panelIds === heldPanelIds)
  if ((renderPanels ? panelIds : '') !== heldPanelIds) setHeldPanelIds(renderPanels ? panelIds : '')

  const count = shown.length
  const stacked = count === 2 && !!layout.stack
  const columns = count === 4 ? 2 : stacked ? 1 : count
  const rows = count === 4 || stacked ? 2 : 1
  // While a divider moves, the sizes live here. They go to prefs once, when the drag ends.
  const [draft, setDraft] = useState<{ cols?: number[]; row?: number } | null>(null)
  const draftRef = useRef(draft)
  const frame = useRef(0)
  const pending = useRef<(() => void) | null>(null)
  const [drag, setDrag] = useState<string | null>(null)
  const [drop, setDrop] = useState<Drop | null>(null)
  // Leaving the workspace cancels interactions with the dividers and drop targets.
  if (bare && (drag || draft || drop)) {
    setDrag(null)
    setDraft(null)
    setDrop(null)
  }
  useEffect(() => () => cancelAnimationFrame(frame.current), [])
  const grid = useRef<HTMLDivElement>(null)
  // The window that a press is about to focus. Its first click only focuses it (B1207: a click on the title of a
  // window without the focus opened the Session details dialog, so the user had to close it and click again).
  const activating = useRef<number | null>(null)
  // Saved at pointerdown: some browsers send a click as a plain MouseEvent without pointerType.
  const pressType = useRef('')
  const clickSlot = (event: ReactMouseEvent<HTMLElement>, index: number) => {
    const first = activating.current === index
    activating.current = null
    // Keyboard clicks (detail 0) keep their action: the Tab key already moved the focus into this window.
    if (!first || event.detail === 0 || event.button !== 0) return
    const target = event.target as Element
    const touch = pressType.current === 'touch'
    if (target.closest('.chat-title')) {
      event.preventDefault()
      event.stopPropagation()
      if (!touch) focusComposer(event.currentTarget)
      return
    }
    // Touch skips this: a tap on the chat must not open the on-screen keyboard.
    if (touch || target.closest(OWN_CLICK) || !document.getSelection()?.isCollapsed) return
    const active = document.activeElement
    if (active && active !== document.body && active !== event.currentTarget && event.currentTarget.contains(active)) return
    focusComposer(event.currentTarget)
  }
  useLayoutEffect(() => {
    if (!bare) return
    cancelAnimationFrame(frame.current)
    frame.current = 0
    pending.current = null
    draftRef.current = null
  }, [bare])
  const bounds = draft?.cols ?? columnBounds(layout, count)
  const row = draft?.row ?? clampRow(layout.row)
  const saveCols = (next: number[]) => onLayout({ cols: { ...layout.cols, [count]: next } })
  // Where a drag would land: a slot header swaps; a pane replaces the slot, or adds a slot when held over its right edge.
  const dropAt = (event: React.DragEvent<HTMLElement>, index: number): Drop | null => {
    const types = event.dataTransfer.types
    if (types.includes(DRAG_SLOT)) return { index, mode: 'swap' }
    if (types.includes(DRAG_SESSION)) return { index, mode: 'session' }
    if (!types.includes(DRAG_PANE) && !types.includes(DRAG_CHAT)) return null
    // The pane being dragged is unknown until the drop, so edgeDrop tests each edge with a new pane.
    const box = event.currentTarget.getBoundingClientRect()
    return { index, mode: edgeDrop(slots.map(item => item.id), stacked, zoomed, index, (event.clientX - box.left) / box.width, (event.clientY - box.top) / box.height) }
  }
  const dropProps = (index: number) => ({
    onDragOver: (event: React.DragEvent<HTMLElement>) => {
      const next = dropAt(event, index)
      if (!next) return
      event.preventDefault()
      event.dataTransfer.dropEffect = next.mode === 'swap' ? 'move' : 'copy'
      if (drop?.index !== next.index || drop.mode !== next.mode) setDrop(next)
    },
    onDragLeave: (event: React.DragEvent<HTMLElement>) => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDrop(null) },
    onDrop: (event: React.DragEvent<HTMLElement>) => {
      const next = dropAt(event, index)
      setDrop(null)
      if (!next) return
      event.preventDefault()
      const data = event.dataTransfer
      if (next.mode === 'swap') { const from = Number(data.getData(DRAG_SLOT)); if (Number.isInteger(from) && from !== index) onSwap(from, index) }
      else if (next.mode === 'session') onDropSession(data.getData(DRAG_SESSION))
      else if (data.types.includes(DRAG_CHAT)) onDropChat(data.getData(DRAG_CHAT), index, next.mode === 'replace' ? null : next.mode)
      else onDropPane(data.getData(DRAG_PANE), index, next.mode === 'replace' ? null : next.mode)
    },
  })
  // A pointer drag (the top tab strip) uses the same targets and hint. The real pane is known, so edges test it.
  const pointer = useRef({ slots, stacked, zoomed, onDropPane })
  useEffect(() => { pointer.current = { slots, stacked, zoomed, onDropPane } })
  useEffect(() => {
    if (bare) return
    const at = (x: number, y: number, id: string): Drop | null => {
      const slot = document.elementFromPoint(x, y)?.closest<HTMLElement>('.slot[data-slot]')
      if (!slot || !grid.current?.contains(slot) || slot.hidden) return null
      const index = Number(slot.dataset.slot), box = slot.getBoundingClientRect(), now = pointer.current
      return { index, mode: edgeDrop(now.slots.map(item => item.id), now.stacked, now.zoomed, index, (x - box.left) / box.width, (y - box.top) / box.height, id) }
    }
    const show = (next: Drop | null) => setDrop(old => old?.index === next?.index && old?.mode === next?.mode ? old : next)
    return setSlotTarget({
      over: (x, y, id) => { const next = at(x, y, id); show(next); return !!next },
      drop: (x, y, id) => {
        const next = at(x, y, id)
        show(null)
        if (!next) return false
        pointer.current.onDropPane(id, next.index, next.mode === 'replace' ? null : next.mode as Side)
        return true
      },
      clear: () => show(null),
    })
  }, [bare])
  const hint = (mode: Drop['mode']) => ({ swap: 'Swap slots', session: 'Show all panes of this session', replace: 'Show here', left: 'Open on the left', right: 'Open on the right', top: 'Open above', bottom: 'Open below' })[mode]

  const divider = (kind: 'col' | 'row', j: number, share: number, cells: number) => {
    const vertical = kind === 'col'
    const at = `calc(${PAD}px + (100% - ${2 * PAD + (cells - 1) * GAP}px) * ${share.toFixed(4)} + ${j * GAP - 2}px)`
    const id = kind + j
    const place = (event: Pick<React.PointerEvent, 'clientX' | 'clientY'>) => {
      const box = grid.current!.getBoundingClientRect()
      const along = vertical ? event.clientX - box.left : event.clientY - box.top
      const total = (vertical ? box.width : box.height) - 2 * PAD - (cells - 1) * GAP
      const value = (along - PAD - j * GAP - GAP / 2) / total
      // eslint-disable-next-line react-hooks/refs -- place runs from pointer handlers and animation frames, not during render.
      draftRef.current = vertical ? { ...draftRef.current, cols: moveBound(draftRef.current?.cols ?? bounds, j, value) } : { ...draftRef.current, row: clampRow(value) }
      setDraft(draftRef.current)
    }
    const set = (value: number) => vertical ? saveCols(moveBound(bounds, j, value)) : onLayout({ row: clampRow(value) })
    const reset = () => vertical ? saveCols(equalBounds(count)) : onLayout({ row: 0.5 })
    return <div key={id} role="separator" tabIndex={0} className={`slot-divider ${vertical ? 'vertical' : 'horizontal'} ${drag === id ? 'dragging' : ''}`}
      aria-orientation={vertical ? 'vertical' : 'horizontal'} aria-label={vertical ? `Resize panes ${j + 1} and ${j + 2}` : 'Resize rows'}
      aria-valuemin={15} aria-valuemax={85} aria-valuenow={Math.round(share * 100)} title="Drag to resize. Double-click to make equal."
      style={vertical ? { left: at, top: PAD, bottom: PAD } : { top: at, left: PAD, right: PAD }}
      onPointerDown={event => { event.currentTarget.setPointerCapture(event.pointerId); event.currentTarget.focus(); event.preventDefault(); setDrag(id) }}
      onPointerMove={event => { if (drag !== id) return
        const point = { clientX: event.clientX, clientY: event.clientY }
        // eslint-disable-next-line react-hooks/refs -- Pointer move handler, not render.
        pending.current = () => place(point)
        if (!frame.current) frame.current = requestAnimationFrame(() => { frame.current = 0; pending.current?.(); pending.current = null })
      }}
      onPointerUp={() => { if (drag !== id) return; cancelAnimationFrame(frame.current); frame.current = 0; pending.current?.(); pending.current = null; setDrag(null); const done = draftRef.current; if (done?.cols) saveCols(done.cols); if (done?.row !== undefined) onLayout({ row: done.row }); draftRef.current = null; setDraft(null) }}
      onPointerCancel={() => { cancelAnimationFrame(frame.current); frame.current = 0; pending.current = null; draftRef.current = null; setDrag(null); setDraft(null) }}
      onDoubleClick={reset}
      onKeyDown={event => {
        const back = vertical ? 'ArrowLeft' : 'ArrowUp', forward = vertical ? 'ArrowRight' : 'ArrowDown'
        const step = event.shiftKey ? 0.1 : 0.02
        if (event.key === back || event.key === forward) { event.preventDefault(); set(share + (event.key === forward ? step : -step)) }
        else if (event.key === 'Enter') { event.preventDefault(); reset() }
      }}><span aria-hidden="true" /></div>
  }

  return <div className={bare && !tabs && !recent ? 'pane-host' : 'workspace'} data-top-tabs={tabsOnTop || undefined} inert={inert}>
    {recent}
    {tabs}
    <div className={bare ? 'pane-host-body' : 'workspace-body'}>
      <div ref={grid} className={bare ? 'pane-host-slots' : count > 1 ? 'slots multi' : 'slots single'}
        style={bare ? undefined : { gridTemplateColumns: columns > 1 ? tracks(bounds) : undefined, gridTemplateRows: rows > 1 ? tracks([row]) : undefined }}>
        {rendered.map(pane => {
          const index = slots.indexOf(pane)
          const held = !shown.includes(pane)
          const interactive = !bare && !held
          const focusSlot = interactive ? () => { if (index !== focus) onFocus(index) } : undefined
          return <section key={pane.id} className={bare ? 'pane-host-slot' : index === focus ? 'slot focused' : 'slot'}
            hidden={held || undefined}
            id={!held && (tabs || tabsOnTop) ? `workspace-slot-${bare ? 0 : index}` : undefined}
            data-slot={bare ? undefined : index} aria-label={interactive ? `Slot ${index + 1}` : undefined}
            onPointerDownCapture={interactive ? event => { activating.current = event.button === 0 && index !== focus ? index : null; pressType.current = event.pointerType; focusSlot?.() } : undefined}
            onClickCapture={interactive ? event => clickSlot(event, index) : undefined}
            onFocusCapture={focusSlot} {...(interactive ? dropProps(index) : undefined)}>
            {renderSlot(pane, index, count)}
            {interactive && <div className="drop-hint touch-drop-hint" aria-hidden="true" />}
            {interactive && drop?.index === index && <div className={`drop-hint ${drop.mode}`} aria-hidden="true"><span>{hint(drop.mode)}</span></div>}
          </section>
        })}
        {!bare && columns > 1 && bounds.map((share, j) => divider('col', j, share, columns))}
        {!bare && rows > 1 && divider('row', 0, row, 2)}
      </div>
      {renderPanels && panels?.(bare)}
    </div>
  </div>
}

interface SlotPickerProps { index: number; sessions: Session[]; slots: string[]; onPane: (id: string) => void; onSession: (session: Session) => void; onClose: () => void }

/** Choose what one slot shows: a single pane, or every pane of a session across the slots. */
export function SlotPicker({ index, sessions, slots, onPane, onSession, onClose }: SlotPickerProps) {
  const modal = useModal(true, onClose)
  const [query, setQuery] = useState('')
  const words = query.trim().toLowerCase()
  const match = (text: string) => !words || text.toLowerCase().includes(words)
  const label = (pane: Pane) => `${[paneTitle(pane), shownIndex(pane)].filter(Boolean).join(' ')} · ${agentNames[pane.agent]}${profileSuffix(pane)}`
  const where = (id: string) => { const at = slots.indexOf(id); return at < 0 ? null : <kbd className="slot-key" aria-label={`In slot ${at + 1}`}>⌥{at + 1}</kbd> }
  const shown = sessions.filter(session => match(session.name) || session.panes.some(pane => match(label(pane))))
  return <dialog {...modal} className="sheet slot-picker" aria-labelledby="slot-picker-title">
    <div className="sheet-heading"><h2 id="slot-picker-title">Show in slot {index + 1}</h2><button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button></div>
    <p className="sheet-sub sheet-note">Pick a pane for this slot, or a whole session to fill the slots with its panes.</p>
    <label className="sidebar-search picker-search"><Search size={15} aria-hidden="true" /><input type="search" autoFocus placeholder="Search" aria-label="Search panes and sessions" value={query} onChange={event => setQuery(event.target.value)} /></label>
    <ul className="picker-list">
      {shown.map(session => session.panes.length > 1
        ? <li key={session.id}>
            <button type="button" className="picker-session" onClick={() => onSession(session)}><span className="picker-name">{session.name}</span><span className="picker-hint">Show all {Math.min(4, session.panes.length)} panes{session.panes.length > 4 ? ` of ${session.panes.length}` : ''}</span></button>
            <ul>{session.panes.filter(pane => match(session.name) || match(label(pane))).map(pane => <li key={pane.id}><button type="button" className="picker-pane" onClick={() => onPane(pane.id)}><span className="picker-name">{label(pane)}</span>{where(pane.id)}</button></li>)}</ul>
          </li>
        : <li key={session.id}><button type="button" className="picker-pane single" onClick={() => onPane(session.panes[0].id)}><span className="picker-name">{session.name}</span><span className="picker-hint">{agentNames[session.panes[0].agent]}</span>{where(session.panes[0].id)}</button></li>)}
      {!shown.length && <li className="group-empty">Nothing matches.</li>}
    </ul>
  </dialog>
}
