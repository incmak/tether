import { useEffect, useRef } from 'react'
import type { PointerEvent as ReactPointerEvent, RefObject } from 'react'
import { flushSync } from 'react-dom'
import type { Anchor } from './hooks'

const HOLD_MS = 500
const MOVE_PX = 8

export type HeldDrag = {
  move: (point: Anchor) => void
  finish: (point: Anchor | null) => void
}
type Actions = { open: (at: Anchor) => void; drag?: (from: Anchor) => HeldDrag | undefined; ignoreTap?: boolean }
export type StartWorkspaceHold = (event: ReactPointerEvent<HTMLElement>, actions: Actions) => void
type Press = {
  id: number
  from: Anchor
  actions: Actions
  timer: number
  held: boolean
  dragging?: HeldDrag
}

export function useWorkspaceHold(row: RefObject<HTMLDivElement | null>, enabled: boolean): StartWorkspaceHold | undefined {
  const press = useRef<Press | null>(null)
  const skipClick = useRef(false)

  useEffect(() => {
    const root = row.current
    if (!enabled || !root) return
    const finish = (point: Anchor | null) => {
      const state = press.current
      press.current = null
      if (!state) return
      clearTimeout(state.timer)
      state.dragging?.finish(point)
    }
    const down = () => {
      skipClick.current = false
      finish(null)
    }
    const move = (event: PointerEvent) => {
      const state = press.current
      if (!state || event.pointerId !== state.id) return
      const point = { x: event.clientX, y: event.clientY }
      if (!state.dragging && Math.hypot(point.x - state.from.x, point.y - state.from.y) > MOVE_PX) {
        if (!state.held) { skipClick.current = true; finish(null); return }
        // Remove the modal before the drag hit-tests the underlying row.
        if (state.actions.drag) flushSync(() => { state.dragging = state.actions.drag?.(state.from) })
      }
      state.dragging?.move(point)
    }
    const up = (event: PointerEvent) => {
      if (event.pointerId === press.current?.id) finish(event.type === 'pointerup' ? { x: event.clientX, y: event.clientY } : null)
    }
    const touchMove = (event: TouchEvent) => {
      // The browser owns the pan until the hold has fired. A pointermove itself cannot stop a native pan.
      if (press.current?.held && press.current.actions.drag && event.cancelable) event.preventDefault()
    }
    const click = (event: MouseEvent) => {
      if (!skipClick.current || (!event.detail && !(event instanceof PointerEvent && event.pointerType === 'touch'))) return
      skipClick.current = false
      event.preventDefault()
      event.stopImmediatePropagation()
    }
    const contextMenu = (event: MouseEvent) => {
      const pointer = event instanceof PointerEvent ? event.pointerType : ''
      if (!root.contains(event.target as Node) || !(pointer ? pointer === 'touch' : press.current || skipClick.current)) return
      event.preventDefault()
      event.stopImmediatePropagation()
    }
    window.addEventListener('pointerdown', down, true)
    window.addEventListener('pointermove', move, true)
    window.addEventListener('pointerup', up, true)
    window.addEventListener('pointercancel', up, true)
    window.addEventListener('click', click, true)
    root.addEventListener('contextmenu', contextMenu, true)
    root.addEventListener('touchmove', touchMove, { passive: false })
    return () => {
      finish(null)
      skipClick.current = false
      window.removeEventListener('pointerdown', down, true)
      window.removeEventListener('pointermove', move, true)
      window.removeEventListener('pointerup', up, true)
      window.removeEventListener('pointercancel', up, true)
      window.removeEventListener('click', click, true)
      root.removeEventListener('contextmenu', contextMenu, true)
      root.removeEventListener('touchmove', touchMove)
    }
  }, [enabled, row])

  if (!enabled) return undefined
  return (event, actions) => {
    if (event.pointerType !== 'touch' || !event.isPrimary || event.button !== 0) return
    const target = event.currentTarget
    const from = { x: event.clientX, y: event.clientY }
    skipClick.current = !!actions.ignoreTap
    const state: Press = { id: event.pointerId, from, actions, timer: 0, held: false }
    state.timer = window.setTimeout(() => {
      if (press.current !== state || !target.isConnected) return
      state.held = true
      skipClick.current = true
      const box = target.getBoundingClientRect()
      if (target instanceof HTMLButtonElement) target.focus({ preventScroll: true })
      actions.open(target === row.current ? from : { x: box.left, y: box.bottom + 4 })
    }, HOLD_MS)
    press.current = state
  }
}
