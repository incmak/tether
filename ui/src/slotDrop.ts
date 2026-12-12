// B1212: drops into window slots from a pointer drag, not a native drag and drop (the top tab strip).
// The workspace registers one target while it shows slots. A pointer drag asks it where a point lands and shows
// the same drop hint as a native drag from the sidebar.
import type { DragEvent, KeyboardEvent, MouseEvent } from 'react'
import type { Anchor } from './hooks'
import { DRAG_PANE } from './workspace'

export interface SlotTarget {
  /** Show where pane `id` would land at (x, y). False when the point is not over a slot. */
  over: (x: number, y: number, id: string) => boolean
  /** Drop pane `id` at (x, y). False when the point is not over a slot: nothing changes then. */
  drop: (x: number, y: number, id: string) => boolean
  /** Hide the drop hint. */
  clear: () => void
}

let target: SlotTarget | null = null

/** Register the workspace's slots. Returns the unregister function. */
export function setSlotTarget(next: SlotTarget): () => void {
  target = next
  return () => { if (target === next) { next.clear(); target = null } }
}

export const slotTarget = () => target

/**
 * While a pane is dragged, iframes in the slots (terminals, previews) must not take the pointer.
 * A frame under the pointer would get the mouse events, so the drag would stop following the pointer.
 */
export function holdFrames(on: boolean) {
  const root = document.documentElement
  if (on) root.dataset.paneDrag = ''
  else delete root.dataset.paneDrag
}

/** How a popover row hands its pane to the workspace. Absent: the row only opens its pane. */
export interface PaneSource {
  /** The workspace shows window slots, so a drag can drop into one. */
  drag: boolean
  /** Open the tab menu, whose "Show in this window" items do the same as a drop (WCAG 2.5.7). */
  onActions: (id: string, at?: Anchor) => void
}

/**
 * B1212: props for a row in a popover (Agents, Pinned, Recent) that opens pane `id`.
 * A drag carries the pane like a sidebar row does. The popover hides during the drag, so it does not cover the
 * slots, and closes after a drop. Right-click, Shift+F10 or the Menu key open the tab menu instead.
 * `popover` is the popover element; `close` closes it without moving the focus; `back` is where the focus goes.
 */
export interface PaneRowProps {
  'aria-keyshortcuts'?: string
  onContextMenu?: (event: MouseEvent<HTMLElement>) => void
  onKeyDown?: (event: KeyboardEvent<HTMLElement>) => void
  draggable?: boolean
  onDragStart?: (event: DragEvent<HTMLElement>) => void
}

/**
 * Call `end` once when the native drag that starts now ends. `dropped`: a drop target took the pane.
 * The row's own dragend is not enough: a row can leave the list during the drag (an agent ends its turn, a pin goes),
 * and a removed row's dragend reaches no listener. So the window listens: a drop, a dragend, or else the first
 * pointer move with no button down, which comes only after the drag.
 */
export function followDrag(end: (dropped: boolean) => void) {
  let done = false
  const finish = (dropped: boolean) => {
    if (done) return
    done = true
    for (const name of ['drop', 'dragend', 'pointermove', 'mousemove'] as const) window.removeEventListener(name, listener, true)
    end(dropped)
  }
  const listener = (event: Event) => {
    // A drop: let the target handle it first, then close the popover.
    if (event.type === 'drop') window.setTimeout(() => finish(true))
    else if (event.type === 'dragend') finish((event as globalThis.DragEvent).dataTransfer?.dropEffect !== 'none')
    else if (!(event as globalThis.MouseEvent).buttons) finish(false)
  }
  for (const name of ['drop', 'dragend', 'pointermove', 'mousemove'] as const) window.addEventListener(name, listener, true)
}

export function paneRowProps(id: string, source: PaneSource | undefined, popover: () => HTMLElement | null, close: () => void, back: () => HTMLElement | null): PaneRowProps {
  if (!source) return {}
  const actions = (at?: Anchor) => { close(); back()?.focus(); source.onActions(id, at) }
  return {
    'aria-keyshortcuts': 'Shift+F10',
    onContextMenu: (event: MouseEvent<HTMLElement>) => { event.preventDefault(); actions({ x: event.clientX, y: event.clientY }) },
    onKeyDown: (event: KeyboardEvent<HTMLElement>) => {
      if (event.key !== 'ContextMenu' && !(event.shiftKey && event.key === 'F10')) return
      event.preventDefault()
      const box = event.currentTarget.getBoundingClientRect()
      actions({ x: box.left, y: box.bottom + 4 })
    },
    ...(source.drag ? {
      draggable: true,
      onDragStart: (event: DragEvent<HTMLElement>) => {
        event.dataTransfer.setData(DRAG_PANE, id)
        event.dataTransfer.effectAllowed = 'copyMove'
        holdFrames(true)
        // Hide the popover one frame later: the browser takes the drag image from the row first.
        const box = popover()
        if (box) {
          box.dataset.dragFrom = id
          requestAnimationFrame(() => { if (box.dataset.dragFrom === id) box.classList.add('drag-away') })
        }
        followDrag(dropped => {
          holdFrames(false)
          if (box?.dataset.dragFrom === id) { delete box.dataset.dragFrom; box.classList.remove('drag-away') }
          if (dropped) close()
        })
      },
    } : {}),
  }
}
