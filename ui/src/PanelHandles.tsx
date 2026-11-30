import { useEffect, useRef, useState } from 'react'
import { ChevronLeft, ChevronRight, ChevronUp, ChevronDown } from 'lucide-react'
import { PANELS, closedSide, dragSize, handles, panelLabel, sizeKey, sizeVar, type Columns, type Edge, type Found, type Handle } from './panelEdges'
import './PanelHandles.css'

// Drag handles on the inner edge of every side panel, a close button on each, and a tab to open a closed layout
// panel again. The panels are found in the page (panels.ts), so every layout, Classic and future panels get them.

const STEP = 16
// By handle edge, the arrow points the way the panel closes; by reopen side, the way it opens.
const ICON: Record<Edge, typeof ChevronLeft> = { left: ChevronRight, right: ChevronLeft, top: ChevronDown, bottom: ChevronUp }

interface Props {
  grid: Columns
  closed: string[]  // closed layout panels: each gets a tab to open it again
  onSize: (key: string, size: number | null) => void
  onClose: (name: string) => void
  onOpen: (name: string) => void
}

type Box = { left: number; right: number; top: number; bottom: number }
const shellOf = () => document.querySelector<HTMLElement>('.app-shell')
const panelName = (child: HTMLElement) => child.dataset.area || Object.keys(PANELS).find(key => child.matches(PANELS[key]))
const verticalEdge = (edge: Edge) => edge === 'left' || edge === 'right'

type Drag = {
  x: number; y: number; handle: Handle; initialSize: number; size: number; chat?: number
  inlineSize: string; live: boolean; shell: HTMLElement
}

function measure(grid: Columns): { handles: Handle[]; chat: Box | null; gapX: number; gapY: number } {
  const shell = shellOf(), chat = shell?.querySelector<HTMLElement>(':scope > .workspace')
  if (!shell || !chat) return { handles: [], chat: null, gapX: 0, gapY: 0 }
  const found: Found[] = []
  for (const child of Array.from(shell.children) as HTMLElement[]) {
    const name = panelName(child)
    if (!name) continue
    const rect = child.getBoundingClientRect()
    if (rect.width < 24 || rect.height < 24 || getComputedStyle(child).display === 'none') continue
    found.push({ name, rect: { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom } })
  }
  const box = chat.getBoundingClientRect(), style = getComputedStyle(shell)
  return { handles: handles(found, box, grid), chat: { left: box.left, right: box.right, top: box.top, bottom: box.bottom }, gapX: parseFloat(style.columnGap) || 0, gapY: parseFloat(style.rowGap) || 0 }
}

export function PanelHandles({ grid, closed, onSize, onClose, onOpen }: Props) {
  const [shown, setShown] = useState(() => measure(grid))
  const gridRef = useRef(grid)
  useEffect(() => { gridRef.current = grid })
  const [drag, setDrag] = useState<string | null>(null)
  const start = useRef<Drag | null>(null)

  useEffect(() => {
    const shell = shellOf()
    if (!shell) return
    let frame = 0
    const later = () => {
      if (frame) return
      frame = requestAnimationFrame(() => { frame = 0; const next = measure(gridRef.current); setShown(current => JSON.stringify(current) === JSON.stringify(next) ? current : next) })
    }
    const sizes = new ResizeObserver(later)
    const watch = () => { sizes.disconnect(); for (const child of Array.from(shell.children)) sizes.observe(child); later() }
    const changes = new MutationObserver(watch)
    changes.observe(shell, { childList: true, attributes: true, attributeFilter: ['style', 'class', 'data-grid', 'data-layout'] })
    window.addEventListener('resize', later)
    watch()
    return () => { cancelAnimationFrame(frame); sizes.disconnect(); changes.disconnect(); window.removeEventListener('resize', later) }
  }, [])

  const setInline = (shell: HTMLElement, key: string, value: string) => {
    if (value) shell.style.setProperty(sizeVar(key), value); else shell.style.removeProperty(sizeVar(key))
  }
  const setLive = (shell: HTMLElement, key: string, size: number) => setInline(shell, key, `${size}px`)
  // Measured at the start of a drag or a key step, with the panel at the handle's width.
  const chatWidth = (shell: HTMLElement) => shell.querySelector(':scope > .workspace')?.getBoundingClientRect().width
  const nextSize = (shell: HTMLElement, handle: Handle, dx: number, dy: number, chat?: number) => {
    const size = dragSize(handle, dx, dy, shell.getBoundingClientRect().height, chat)
    const cap = parseFloat(shell.style.getPropertyValue(`--fit-${handle.name}`))
    return verticalEdge(handle.edge) && Number.isFinite(cap) ? Math.min(Math.round(cap), size) : size
  }
  const finishResize = (shell: HTMLElement, handle: Handle, initialSize: number, size: number, inlineSize: string) => {
    const key = sizeKey(handle)
    const panel = Array.from(shell.children).find(child => child instanceof HTMLElement && panelName(child) === handle.name)
    const rect = panel?.getBoundingClientRect()
    // CSS can also limit a row's height or keep a header wider for the title-bar controls.
    if (size === initialSize || !rect || Math.round(verticalEdge(handle.edge) ? rect.width : rect.height) === initialSize) {
      setInline(shell, key, inlineSize)
    } else {
      onSize(key, size)
    }
  }
  const endDrag = () => {
    const from = start.current
    start.current = null
    setDrag(null)
    if (from?.live) finishResize(from.shell, from.handle, from.initialSize, from.size, from.inlineSize)
  }
  const reset = (key: string) => {
    const shell = shellOf()
    if (shell) setInline(shell, key, '')
    onSize(key, null)
  }

  const edges = shown.handles.map(handle => {
    const key = sizeKey(handle), vertical = verticalEdge(handle.edge)
    const { rect } = handle
    const at = handle.edge === 'right' ? rect.right + shown.gapX / 2 : handle.edge === 'left' ? rect.left - shown.gapX / 2 : handle.edge === 'bottom' ? rect.bottom + shown.gapY / 2 : rect.top - shown.gapY / 2
    const style = vertical ? { left: at - 6, top: rect.top, height: rect.bottom - rect.top } : { top: at - 6, left: rect.left, width: rect.right - rect.left }
    const size = Math.round(vertical ? rect.right - rect.left : rect.bottom - rect.top)
    const label = panelLabel(handle.name), Icon = ICON[handle.edge]
    return <div key={`${handle.name}-${handle.edge}`} className={`panel-edge ${vertical ? 'vertical' : 'horizontal'} edge-${handle.edge}${drag === key ? ' dragging' : ''}`} style={style}>
      <div role="separator" tabIndex={0} className="panel-grip" aria-orientation={vertical ? 'vertical' : 'horizontal'} aria-label={`Resize ${label}`} aria-valuenow={size}
        title={`Drag to resize ${label}. Double-click to reset.`}
        onPointerDown={event => {
          const shell = shellOf()
          if (!shell || event.button !== 0 || start.current) return
          event.currentTarget.setPointerCapture(event.pointerId)
          event.preventDefault()
          start.current = { x: event.clientX, y: event.clientY, handle, initialSize: size, size, chat: chatWidth(shell),
            inlineSize: shell.style.getPropertyValue(sizeVar(key)), live: false, shell }
          setDrag(key)
        }}
        onPointerMove={event => {
          const from = start.current
          if (!from) return
          from.size = nextSize(from.shell, from.handle, event.clientX - from.x, event.clientY - from.y, from.chat)
          if (from.size === from.initialSize && !from.live) return
          setLive(from.shell, key, from.size)
          from.live = true
        }}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
        onDoubleClick={() => reset(key)}
        onKeyDown={event => {
          const grow = handle.edge === 'right' ? 'ArrowRight' : handle.edge === 'left' ? 'ArrowLeft' : handle.edge === 'bottom' ? 'ArrowDown' : 'ArrowUp'
          const shrink = { ArrowRight: 'ArrowLeft', ArrowLeft: 'ArrowRight', ArrowDown: 'ArrowUp', ArrowUp: 'ArrowDown' }[grow]
          if (event.key === grow || event.key === shrink) {
            event.preventDefault()
            const step = (event.shiftKey ? STEP * 4 : STEP) * (event.key === grow ? 1 : -1)
            const dx = handle.edge === 'right' ? step : handle.edge === 'left' ? -step : 0, dy = handle.edge === 'bottom' ? step : handle.edge === 'top' ? -step : 0
            const shell = shellOf()
            if (!shell) return
            const next = nextSize(shell, handle, dx, dy, chatWidth(shell))
            if (next === size) return
            const inlineSize = shell.style.getPropertyValue(sizeVar(key))
            setLive(shell, key, next)
            finishResize(shell, handle, size, next, inlineSize)
          } else if (event.key === 'Enter') { event.preventDefault(); reset(key) }
        }}><span aria-hidden="true" /></div>
      <button type="button" className="panel-close" aria-label={`Close ${label}`} title={`Close ${label}`} onClick={() => onClose(handle.name)}><Icon size={14} aria-hidden="true" /></button>
    </div>
  })

  // Closed layout panels: one tab each, at the edge of the chat the panel sat on.
  const chat = shown.chat
  const bySide: Record<Edge, string[]> = { left: [], right: [], top: [], bottom: [] }
  for (const name of closed) bySide[closedSide(grid, name)].push(name)
  const tabs = chat ? (Object.keys(bySide) as Edge[]).flatMap(side => bySide[side].map((name, index) => {
    const label = panelLabel(name), Icon = ICON[side]
    // Side tabs are slim and vertical at mid-height, inside the chat's side padding: clear of its header and composer.
    const middle = chat.top + (chat.bottom - chat.top) * 0.38 + index * 136
    const style = side === 'left' ? { left: chat.left, top: middle } : side === 'right' ? { right: window.innerWidth - chat.right, top: middle }
      : side === 'top' ? { top: chat.top, left: (chat.left + chat.right) / 2 - 60 + index * 128 } : { bottom: window.innerHeight - chat.bottom, left: (chat.left + chat.right) / 2 - 60 + index * 128 }
    return <button key={name} type="button" className={`panel-reopen side-${side}`} style={style} title={`Open ${label}`} onClick={() => onOpen(name)}><Icon size={14} aria-hidden="true" /><span>{label}</span></button>
  })) : []

  return <div className="panel-handles">{edges}{tabs}</div>
}
