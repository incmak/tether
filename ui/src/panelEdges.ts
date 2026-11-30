// Every side panel of the wide shell can change size and close, in every layout (Classic too). There is no code per
// layout: PanelHandles.tsx finds the panels in the page and works out which side of each one faces the chat.
// Sizes and closed panels are kept per layout on this device (prefs.panelSizes, prefs.panelsClosed).
// A panel is a direct child of the shell listed in PANELS, or any child with data-area="<name>". A new panel only
// needs that attribute, and App.tsx must skip it when its name is in `closed`.

export type Edge = 'left' | 'right' | 'top' | 'bottom'
export type Rect = { left: number; right: number; top: number; bottom: number }
export type Found = { name: string; rect: Rect }
export type Handle = { name: string; edge: Edge; rect: Rect }  // edge: the panel side that faces the chat

export interface Columns { columns: { top?: string; main: string; bottom?: string }[] }

export const PANELS: Record<string, string> = { sessions: '.sidebar', inbox: '.inbox', status: '.l-status', waiting: '.l-waiting' }
export const WIDTH = { min: 180, max: 640 }
export const HEIGHT = { min: 80 }
/** The rail's width in screens.css, and its width as a layout's icon bar (data-activity in layouts.css). */
export const RAIL_WIDTH = 60
export const RAIL_NARROW = 48
/** The chat keeps this much room if the panel floors fit. Dragging cannot take room below it. */
export const CHAT_MIN = 320

/** Horizontal space outside the side column widths and the workspace width. */
export function columnOverhead({ padding, margins, gap, columns, rail }: {
  padding: number; margins: number; gap: number; columns: number; rail: number
}) {
  return padding + margins + gap * Math.max(0, columns - 1) + rail
}

interface FitOptions { chatMin?: number; floor?: number; hard?: number[] }

/** Fit side columns and chat into the room left after the shell's horizontal overhead. */
export function fitPanelWidths(room: number, wanted: number[], options: FitOptions = {}): number[] {
  const nonnegative = (value: number) => Number.isFinite(value) && value > 0 ? value : 0
  const widths = wanted.map(nonnegative)
  if (!Number.isFinite(room) || room <= 0) return widths.map(() => 0)
  const chatMin = nonnegative(options.chatMin ?? CHAT_MIN)
  const floor = nonnegative(options.floor ?? WIDTH.min)
  const total = widths.reduce((sum, width) => sum + width, 0)
  if (total + chatMin <= room) return widths

  const hard = widths.map((width, index) => Math.min(width, nonnegative(options.hard?.[index] ?? 0)))
  const hardTotal = hard.reduce((sum, width) => sum + width, 0)
  const floors = widths.map((width, index) => Math.max(Math.min(floor, width), hard[index]))
  const floorTotal = floors.reduce((sum, width) => sum + width, 0)
  const available = room - chatMin
  if (available < floorTotal) {
    const remaining = room - hardTotal
    if (remaining === 0) return hard
    if (remaining < 0) return hard.map(width => Math.floor(width * (room / hardTotal)))
    const share = remaining / (floorTotal - hardTotal + chatMin)
    return floors.map((width, index) => hard[index] + Math.floor((width - hard[index]) * share))
  }
  const share = total === floorTotal ? 0 : (available - floorTotal) / (total - floorTotal)
  return widths.map((width, index) => Math.max(hard[index], Math.floor(floors[index] + (width - floors[index]) * share)))
}

const safe = (name: string) => name.replace(/[^a-z0-9-]/g, '')
/** The saved size key: the panel name for a width, "top" or "bottom" for an edge row height. */
export const sizeKey = (handle: Pick<Handle, 'name' | 'edge'>) => handle.edge === 'bottom' ? 'top' : handle.edge === 'top' ? 'bottom' : safe(handle.name)
export const sizeVar = (key: string) => key === 'top' || key === 'bottom' ? `--lh-${key}` : `--lw-${safe(key)}`

/** The style variables for the saved sizes of one layout. */
export function sizeVars(sizes: Record<string, number> | undefined) {
  const vars: Record<string, string> = {}
  for (const [key, value] of Object.entries(sizes ?? {})) if (Number.isFinite(value) && value > 0) vars[sizeVar(key)] = `${Math.round(value)}px`
  return vars
}

const overlaps = (a: Rect, b: Rect) => Math.min(a.right, b.right) - Math.max(a.left, b.left) > 1

/** Which side of each panel faces the chat. A panel that the layout puts at the top or bottom of a column is an edge
 *  panel (its height changes), unless it fills the column alone. Any other panel is a column: its width changes, on
 *  the side towards the middle of the chat. */
export function handles(panels: Found[], chat: Rect, grid?: Columns): Handle[] {
  const centre = (chat.left + chat.right) / 2
  const all = [...panels.map(item => item.rect), chat]
  const role = (name: string) => grid?.columns.find(column => column.top === name) ? 'top' : grid?.columns.find(column => column.bottom === name) ? 'bottom' : null
  return panels.map(({ name, rect }) => {
    const below = all.some(other => other !== rect && overlaps(rect, other) && other.top >= rect.bottom - 1)
    const above = all.some(other => other !== rect && overlaps(rect, other) && other.bottom <= rect.top + 1)
    const edge: Edge = role(name) === 'top' && below ? 'bottom' : role(name) === 'bottom' && above ? 'top' : (rect.left + rect.right) / 2 < centre ? 'right' : 'left'
    return { name, edge, rect }
  })
}

const clamp = (value: number, min: number, max: number) => Math.round(Math.min(max, Math.max(min, value)))

/** The new size after moving the handle by (dx, dy) pixels. `room` is the shell height, for the edge rows.
 *  `chat` is the chat's width when the panel has the width of handle.rect: a column grows only while the chat keeps CHAT_MIN. */
export function dragSize(handle: Handle, dx: number, dy: number, room: number, chat?: number) {
  const { rect, edge } = handle
  if (edge === 'bottom' || edge === 'top') {
    const height = rect.bottom - rect.top
    const delta = edge === 'bottom' ? dy : -dy
    if (!delta || (delta < 0 && height <= HEIGHT.min)) return Math.round(height)
    return clamp(height + delta, HEIGHT.min, Math.max(HEIGHT.min, room * 0.6))
  }
  const width = rect.right - rect.left
  if (!dx) return Math.round(width)
  // A panel narrower than WIDTH.min (a custom layout's column, or one the fit holds small) can grow but not shrink.
  const least = Math.min(WIDTH.min, Math.round(width))
  const widest = chat === undefined ? WIDTH.max : Math.min(WIDTH.max, Math.max(least, width + chat - CHAT_MIN))
  return clamp(width + (edge === 'right' ? dx : -dx), least, widest)
}

/** Where a closed panel's reopen tab goes: the side of the chat that the panel had in the layout. */
export function closedSide(grid: Columns, name: string): Edge {
  const chat = grid.columns.findIndex(column => column.main === 'chat')
  const at = grid.columns.findIndex(column => column.main === name || column.top === name || column.bottom === name)
  if (at < 0) return 'right'
  if (at === chat) return grid.columns[at].top === name ? 'top' : 'bottom'
  return at < chat ? 'left' : 'right'
}

const LABELS: Record<string, string> = { sessions: 'Sessions', inbox: 'Needs you', status: 'Status', waiting: 'Waiting on you' }
export const panelLabel = (name: string) => LABELS[name] ?? name.charAt(0).toUpperCase() + name.slice(1)
