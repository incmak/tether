import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { RefObject } from 'react'
import { errorText, normalizeBridge } from './api'
import { useBackStep, type StepOptions } from './backNav'

type Delta = { base?: unknown; version?: unknown; set?: Record<string, unknown>; unset?: unknown; messages?: { drop?: unknown; keep?: unknown; tail?: unknown } }

/** Apply a stream `delta` event (B66) to the data on screen. Returns undefined when it does not fit that data:
 *  another version, or a message window that is too short. The caller then fetches the full data again. */
export function applyDelta<T>(shown: T | undefined, delta: Delta): T | undefined {
  const old = shown as Record<string, unknown> | undefined
  if (!old || typeof old !== 'object' || !old.version || old.version !== delta.base || typeof delta.version !== 'string') return undefined
  const next: Record<string, unknown> = { ...old }
  if (delta.unset !== undefined) {
    if (!Array.isArray(delta.unset)) return undefined
    for (const key of delta.unset) if (typeof key === 'string') delete next[key]
  }
  for (const [key, value] of Object.entries(delta.set ?? {})) if (key !== '__proto__') next[key] = value
  if (delta.messages) {
    const { drop, keep, tail } = delta.messages
    const messages = old.messages
    if (!Array.isArray(messages) || !Array.isArray(tail) || !Number.isInteger(drop) || !Number.isInteger(keep)) return undefined
    const start = drop as number, count = keep as number
    if (start < 0 || count < 0 || start + count > messages.length) return undefined
    next.messages = messages.slice(start, start + count).concat(tail)
  }
  next.version = delta.version
  return next as T
}

// B27: over HTTP/1.x a browser opens at most 6 connections to one host, for all its tabs together, and each open
// stream keeps one. With 6 streams (a split view and a second window) no other request starts: a chat never opens.
// So on HTTP/1.x a page keeps at most 2 streams. Other panes poll at their interval and take a stream when one closes.
// Browsers speak HTTP/2 only over TLS; an HTTPS front that answers in HTTP/1.1 says so in nextHopProtocol.
export const HTTP1_STREAMS = 2
const openStreams = new Set<EventSource>()
function http1() {
  if (location.protocol === 'http:') return true
  const page = performance.getEntriesByType?.('navigation')[0] as PerformanceNavigationTiming | undefined
  return /^http\/1/i.test(page?.nextHopProtocol ?? '')
}
function openStream(url: string) {
  for (const stream of openStreams) if (stream.readyState === 2) openStreams.delete(stream)  // CLOSED by itself: no connection
  if (openStreams.size >= HTTP1_STREAMS && http1()) return null
  const stream = new EventSource(url)
  openStreams.add(stream)
  return stream
}
function closeStream(stream: EventSource | null) {
  if (!stream) return
  stream.close()
  openStreams.delete(stream)
}

// One request at a time. Abort obsolete requests and pause polling in hidden tabs.
// `initial` shows saved data at once (no loading state) while the first fetch runs.
/** streamPath: an SSE path that pushes new data. As a function, it gets the data on screen when the stream opens,
 *  so the server can skip sending that data again (B63).
 *  A new fetcher asks for something else (another tab, another filter), so nothing from the old one shows under it.
 *  asOf: with an error, when the data on screen came (ms); 0 when this page did not load it. */
export function usePolling<T>(fetcher: (signal: AbortSignal) => Promise<T>, interval: number, streamPath?: string | ((shown: T | undefined) => string), initial?: T) {
  const [owner, setOwner] = useState(() => fetcher)
  const [asOf, setAsOf] = useState(0)
  const [data, setData] = useState<T | undefined>(initial)
  const shown = useRef<T | undefined>(initial)
  const good = useRef(0)  // the last good answer; a ref, so a repeated answer does not draw the page again
  const source = useRef(fetcher)
  const first = useRef(initial)
  useEffect(() => { first.current = initial }, [initial])
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(initial === undefined)
  const active = useRef<AbortController | null>(null)
  const running = useRef<Promise<void> | null>(null)
  // shown.current always belongs to this fetcher, so a failure cannot bring back the data of the one before.
  const show = useCallback((error = '') => {
    if (!error) good.current = Date.now()
    else setAsOf(good.current)
    setOwner(() => fetcher); setData(shown.current); setError(error); setLoading(false)
  }, [fetcher])
  // A refresh replaces the request that is running. The replaced call then settles with the newer one, so a caller that
  // waits (Retry, the poll below) never takes a replaced request for a finished one.
  const refresh = useCallback(() => {
    active.current?.abort()
    const controller = new AbortController()
    active.current = controller
    const load = async () => {
      try {
        const result = await fetcher(controller.signal)
        if (!controller.signal.aborted) { shown.current = result; show() }
      } catch (error) {
        if (!controller.signal.aborted) show(errorText(error))
      }
    }
    const attempt: Promise<void> = load().then(() => {
      if (running.current !== attempt) return running.current ?? undefined
      running.current = null
    })
    running.current = attempt
    return attempt
  }, [fetcher, show])
  useEffect(() => {
    if (source.current !== fetcher) { source.current = fetcher; shown.current = first.current; good.current = 0 }
    let timer: ReturnType<typeof setTimeout>
    let stopped = false, received = 0, generation = 0
    let stream: EventSource | null = null
    const cancel = () => { active.current?.abort(); running.current = null }
    const connect = () => {
      if (!streamPath || !('EventSource' in window) || document.hidden || stopped) return
      stream = openStream(`/mobile/api/${typeof streamPath === 'function' ? streamPath(shown.current) : streamPath}`)
      if (!stream) return  // B27: no stream slot free on HTTP/1.x; tick() polls and tries again
      stream.onmessage = event => {
        try {
          const result = normalizeBridge(JSON.parse(event.data) as T)
          cancel()  // an older poll must not overwrite a pushed update
          received = Date.now(); shown.current = result; show()
        } catch { received = 0 }
      }
      // The server did not send the data again because the screen already shows that version. EventSource reconnects
      // with its first URL, so `have` can be older than the screen: on a mismatch, close and let tick() fetch and reopen.
      const current = stream
      current.addEventListener('same', event => {
        let version: unknown
        try { version = (JSON.parse((event as MessageEvent<string>).data) as { version?: unknown }).version } catch { version = undefined }
        if (!version || version !== (shown.current as { version?: unknown } | undefined)?.version) {
          closeStream(current); if (stream === current) stream = null
          received = 0
          return
        }
        cancel()  // an older fallback poll must not bring back an error banner
        received = Date.now(); show()
      })
      // B66: only what changed since the last event. It must fit the data on screen; if not, resync like a stale `same`.
      current.addEventListener('delta', event => {
        let next: T | undefined
        try { next = applyDelta(shown.current, JSON.parse((event as MessageEvent<string>).data) as Delta) } catch { next = undefined }
        if (next === undefined) {
          closeStream(current); if (stream === current) stream = null
          received = 0
          return
        }
        cancel()  // an older poll must not overwrite a pushed update
        next = normalizeBridge(next)
        received = Date.now(); shown.current = next; show()
      })
      stream.addEventListener('idle', () => { if (received) received = good.current = Date.now() })
      stream.addEventListener('unavailable', () => { received = 0 })
      stream.onerror = () => { received = 0 }
    }
    const tick = async () => {
      if (stopped || document.hidden) return
      if (!received || Date.now() - received > 25000) {
        if (received) { closeStream(stream); stream = null; received = 0 }
        // Fetch first, then open the stream with what is on screen: its first event is then a short `same`,
        // not the whole payload a second time on the same slow link.
        // Join a request that is already running, such as Retry: a second one would only cancel it (a slow link never loads).
        const current = generation
        await (running.current ?? refresh())
        // An aborted fetch can settle after hide, even after a new tick on restore.
        if (stopped || current !== generation || document.hidden) return
        if (!stream) connect()
      }
      if (!stopped) timer = setTimeout(tick, interval)
    }
    const visibility = () => {
      generation++
      clearTimeout(timer); closeStream(stream); stream = null; received = 0
      if (document.hidden) cancel()
      else void tick()
    }
    void tick()
    document.addEventListener('visibilitychange', visibility)
    return () => {
      stopped = true
      clearTimeout(timer); closeStream(stream)
      cancel()
      document.removeEventListener('visibilitychange', visibility)
    }
  }, [fetcher, refresh, show, interval, streamPath])
  // The first render after a switch still holds the old state.
  if (owner !== fetcher) return { data: initial, error: '', loading: initial === undefined, asOf: 0, refresh }
  return { data, error, loading, asOf, refresh }
}

/** step.view: a name that lets Forward open this dialog again after Back closed it (backNav.ts setViewOpener). */
const openers = new WeakMap<HTMLDialogElement, HTMLElement[]>()   // the controls that opened each sheet, nearest first
// The last few focused elements, newest first. A control that opened a sheet can go away as the sheet opens (an item
// of a small menu that closes), so focus goes back to the newest earlier control that is still on the page.
let focusHistory: HTMLElement[] = []
// A single disconnected input keeps its whole dialog (including every backlog row) alive.
function pruneFocusHistory() {
  focusHistory = focusHistory.filter(item => item.isConnected)
}
/** The signal of this mount, for work that must not go on after the component leaves. Read it in an event handler. */
export function useLife() {
  const life = useRef<AbortController | null>(null)
  useEffect(() => {
    const controller = life.current = new AbortController()
    return () => controller.abort()
  }, [])
  return useCallback(() => life.current!.signal, [])
}
let tracking = false
/** Start the focus history. main.tsx calls it once; tests that do not call it get the plain opener only. */
export function trackFocus() {
  if (tracking) return
  tracking = true
  document.addEventListener('focusin', event => {
    if (!(event.target instanceof HTMLElement)) return
    pruneFocusHistory()
    focusHistory.unshift(event.target)
    focusHistory.length = Math.min(focusHistory.length, 8)
  }, true)
}

export function useModal(open: boolean, close: () => void, drawer?: { onInterrupt: () => void }, step?: StepOptions) {
  useBackStep(open, close, step)
  const ref = useRef<HTMLDialogElement>(null)
  // The control that had focus when the sheet opened. Read during the render that opens the sheet: the DOM is not
  // changed yet, so a sheet's autoFocus has not moved focus away (React: "adjust state when a prop changes").
  const [openedFrom, setOpenedFrom] = useState(() => ({ open, from: open ? document.activeElement : null }))
  if (openedFrom.open !== open) setOpenedFrom({ open, from: open ? document.activeElement : null })
  const from = openedFrom.from
  const opened = useRef(0)
  const horizontal = !!drawer
  const latest = useRef({ close, interrupt: drawer?.onInterrupt })
  useLayoutEffect(() => { latest.current = { close, interrupt: drawer?.onInterrupt } })
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const suppressClick = useRef(0)
  const start = useRef<{ x: number; y: number; offset: number; last: number; at: number; speed: number; locked: boolean } | null>(null)
  const reduced = () => matchMedia('(prefers-reduced-motion: reduce)').matches
  const position = useCallback((dialog: HTMLDialogElement) => {
    const transform = getComputedStyle(dialog).transform
    const matrix = transform === 'none' ? null : new DOMMatrix(transform)
    return (horizontal ? matrix?.m41 : matrix?.m42) ?? 0
  }, [horizontal])
  const move = useCallback((dialog: HTMLDialogElement, offset: number, ms = 0) => {
    const size = horizontal ? dialog.offsetWidth : dialog.offsetHeight
    dialog.style.transition = ms ? `transform ${ms}ms cubic-bezier(.32,.72,0,1)` : 'none'
    dialog.style.transform = `translate${horizontal ? 'X' : 'Y'}(${offset}px)`
    dialog.style.setProperty('--sheet-duration', `${ms}ms`)
    dialog.style.setProperty('--sheet-progress', String(Math.max(0, Math.min(1, (horizontal ? -offset : offset) / (size || 1)))))
  }, [horizontal])
  const reset = useCallback((dialog: HTMLDialogElement) => {
    clearTimeout(timer.current); timer.current = undefined; start.current = null
    dialog.style.removeProperty('transform'); dialog.style.removeProperty('transition')
    dialog.style.removeProperty('--sheet-progress'); dialog.style.removeProperty('--sheet-duration')
  }, [])
  const finish = useCallback((dismiss: boolean, speed = 0, notify = true) => {
    const dialog = ref.current
    if (!dialog?.open) return
    clearTimeout(timer.current)
    const from = position(dialog), size = horizontal ? dialog.offsetWidth : dialog.offsetHeight
    const to = dismiss ? (horizontal ? -size : size) : 0
    const ms = reduced() || Math.abs(to - from) < 1 ? 0 : dismiss ? Math.round(Math.max(140, Math.min(320, Math.abs(to - from) / Math.max(Math.abs(speed), 1.2)))) : 220
    move(dialog, from)
    // Commit the caught position before changing the transition's destination.
    void dialog.offsetWidth
    move(dialog, to, ms)
    const done = () => {
      timer.current = undefined
      if (!dismiss) { reset(dialog); return }
      if (!notify) { dialog.close(); reset(dialog); return }
      latest.current.close()
      // A guarded close can refuse dismissal while a request is pending. Give React time to close the dialog
      // before the sheet comes back, so a normal close does not flash the sheet upward.
      timer.current = setTimeout(() => {
        timer.current = undefined
        if (!dialog.open) { reset(dialog); return }
        const back = reduced() ? 0 : 220
        move(dialog, 0, back)
        if (back) timer.current = setTimeout(() => reset(dialog), back)
        else reset(dialog)
      }, 80)
    }
    if (ms) timer.current = setTimeout(done, ms)
    else done()
  }, [horizontal, move, position, reset])
  // A parent closes most sheets by unmounting them, so the browser does not return focus. Return it to the control
  // that opened the sheet, unless focus already moved on. When that control was in a sheet that is gone too, use the
  // control that opened that sheet. Not a text field: on a phone that opens the keyboard.
  useEffect(() => {
    const dialog = ref.current
    if (!open || !dialog) return
    // No opener (a tap on iOS does not focus a button): return focus nowhere, not to an older control.
    const real = from instanceof HTMLElement && from !== document.body ? from : null
    const opener = !real ? null : real.isConnected ? (dialog.contains(real) ? null : real)
      : focusHistory.find(item => item !== document.body && item.isConnected && !dialog.contains(item)) ?? null
    const host = opener?.closest('dialog')
    const chain = [...(opener && !opener.matches('input, textarea, [contenteditable]') ? [opener] : []), ...(host && openers.get(host) || [])]
    openers.set(dialog, chain)
    return () => {
      pruneFocusHistory()
      const active = document.activeElement
      if (active && active !== document.body && active.isConnected && !dialog.contains(active)) return
      chain.find(item => item.isConnected && item.closest('dialog:not([open])') === null)?.focus({ preventScroll: true })
    }
  }, [open, from])
  useEffect(() => {
    const dialog = ref.current
    if (!dialog) return
    if (open) {
      if (!dialog.open) { reset(dialog); dialog.showModal(); opened.current = Date.now() }
      else if (!start.current && timer.current !== undefined) finish(false)
    } else if (horizontal && dialog.open) finish(true, 0, false)
    else { dialog.close(); reset(dialog) }
  }, [open, horizontal, finish, reset])
  useEffect(() => {
    const dialog = ref.current
    if (!dialog) return
    const cancel = () => { if (start.current) { start.current = null; finish(false) } }
    const moveTouch = (event: TouchEvent) => {
      const from = start.current
      if (!from) return
      // An active row hold owns the touch before it reaches the drawer.
      if (horizontal && event.defaultPrevented) { cancel(); return }
      if (event.touches.length !== 1) { cancel(); return }
      const touch = event.touches[0], dx = touch.clientX - from.x, dy = touch.clientY - from.y
      const delta = horizontal ? dx : dy, across = horizontal ? dy : dx
      if (!from.locked) {
        // Claim a downward pull at once: if Chrome starts a native scroll first, later moves cannot be cancelled.
        if (!horizontal && delta > 0 && delta >= Math.abs(across)) event.preventDefault()
        if (Math.max(Math.abs(delta), Math.abs(across)) < 10) return
        if (Math.abs(delta) <= Math.abs(across) * 1.2 || (!horizontal && delta <= 0)) { cancel(); return }
        from.locked = true
      }
      event.preventDefault()
      const now = performance.now(), point = horizontal ? touch.clientX : touch.clientY
      if (now > from.at) from.speed = from.speed * 0.4 + (point - from.last) / (now - from.at) * 0.6
      from.last = point; from.at = now
      const offset = from.offset + delta
      move(dialog, (horizontal ? offset > 0 : offset < 0) ? offset * 0.25 : offset)
      suppressClick.current = Date.now() + 400
    }
    const closed = () => reset(dialog)
    dialog.addEventListener('touchmove', moveTouch, { passive: false })
    dialog.addEventListener('close', closed)
    return () => {
      clearTimeout(timer.current); timer.current = undefined
      dialog.removeEventListener('touchmove', moveTouch)
      dialog.removeEventListener('close', closed)
    }
  }, [horizontal, move, finish, reset])
  return {
    ref,
    // React passes cancel up its tree; stop it so Escape closes only the top dialog, not a dialog that holds it.
    onCancel: (event: React.SyntheticEvent) => { event.preventDefault(); event.stopPropagation(); close() },
    // A tap on the dimmed backdrop lands on the dialog itself, outside its box.
    onClick: (event: React.MouseEvent<HTMLDialogElement>) => {
      const box = event.currentTarget.getBoundingClientRect()
      if (Date.now() - opened.current > 400 && event.target === event.currentTarget && (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom)) close()
    },
    onClickCapture: (event: React.MouseEvent<HTMLDialogElement>) => {
      if (Date.now() < suppressClick.current) { event.preventDefault(); event.stopPropagation() }
    },
    onTouchStart: (event: React.TouchEvent<HTMLDialogElement>) => {
      if (event.touches.length !== 1) { if (start.current) finish(false); start.current = null; return }
      start.current = null
      const dialog = event.currentTarget
      if (!horizontal && (!dialog.classList.contains('sheet') || dialog.classList.contains('popover') || matchMedia('(min-width: 600px)').matches)) return
      for (let node = event.target as HTMLElement | null; !horizontal && node && node !== dialog.parentElement; node = node.parentElement) if (node.scrollTop > 0) return
      const touch = event.touches[0], box = dialog.getBoundingClientRect()
      if (touch.clientX < box.left || touch.clientX > box.right || touch.clientY < box.top || touch.clientY > box.bottom) return
      const offset = position(dialog), interrupted = timer.current !== undefined
      clearTimeout(timer.current); timer.current = undefined
      move(dialog, offset)
      start.current = { x: touch.clientX, y: touch.clientY, offset: (horizontal ? offset > 0 : offset < 0) ? offset * 4 : offset, last: horizontal ? touch.clientX : touch.clientY, at: performance.now(), speed: 0, locked: false }
      if (interrupted && horizontal) latest.current.interrupt?.()
    },
    onTouchEnd: () => {
      const from = start.current; start.current = null
      if (!from) return
      const dialog = ref.current
      if (!dialog) return
      const offset = position(dialog), size = horizontal ? dialog.offsetWidth : dialog.offsetHeight
      const distance = horizontal ? -offset : offset
      // A pause before release is not a fling.
      const speed = performance.now() - from.at > 100 || reduced() ? 0 : from.speed
      finish(from.locked && (distance > size * 0.4 || (horizontal ? speed < -0.4 : speed > 0.5)), speed)
      if (from.locked) suppressClick.current = Date.now() + 400
    },
    onTouchCancel: () => { if (start.current) { start.current = null; finish(false) } },
  }
}

/** A screen point a menu opens from: the pointer for a right-click, or the button that opened it. */
export type Anchor = { x: number; y: number }
export const anchorOf = (event: React.MouseEvent | React.KeyboardEvent): Anchor => {
  if ('clientX' in event && (event.clientX || event.clientY)) return { x: event.clientX, y: event.clientY }
  const box = event.currentTarget.getBoundingClientRect()  // keyboard: no pointer position
  return { x: box.left, y: box.bottom + 4 }
}

/**
 * Show a dialog as a popover next to `at`, inside the window, instead of as a sheet.
 * It moves again when its content changes size (for example a rename form). Arrow keys move between its buttons.
 */
export function usePopover(ref: RefObject<HTMLDialogElement | null>, at: Anchor | undefined, close: () => void) {
  useLayoutEffect(() => {
    const box = ref.current
    if (!box || !at) return
    const place = () => {
      const width = box.offsetWidth, height = box.offsetHeight
      const left = Math.max(8, Math.min(at.x, innerWidth - width - 8))
      const top = at.y + height > innerHeight - 8 ? Math.max(8, at.y - height) : at.y
      box.style.left = `${left}px`
      box.style.top = `${top}px`
      box.style.transformOrigin = `${Math.max(0, Math.min(width, at.x - left))}px ${Math.max(0, Math.min(height, at.y - top))}px`
    }
    place()
    const observer = new ResizeObserver(place)
    observer.observe(box)
    // Focus the menu itself, so no item shows a focus ring until the arrow keys move to it.
    const timer = setTimeout(() => { if (!box.querySelector('input')) box.focus() })
    return () => { observer.disconnect(); clearTimeout(timer) }
  }, [ref, at])
  if (!at) return {}
  return {
    tabIndex: -1,
    onKeyDown: (event: React.KeyboardEvent<HTMLDialogElement>) => {
      if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return
      const items = [...event.currentTarget.querySelectorAll<HTMLButtonElement>('.action-list button:not(:disabled)')]
      if (!items.length) return
      event.preventDefault()
      const at = items.indexOf(document.activeElement as HTMLButtonElement)
      items[(at + (event.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length].focus()
    },
    // A right-click outside the menu closes it, like a click does.
    onContextMenu: (event: React.MouseEvent<HTMLDialogElement>) => {
      if (event.target !== event.currentTarget) return
      event.preventDefault(); close()
    },
  }
}

/** A row shows its full name as a tooltip only when the name is cut off. */
export const clipTitle = (event: React.MouseEvent<HTMLElement>) => {
  const node = event.currentTarget
  const name = node.querySelector<HTMLElement>('.session-title-name') ?? node.querySelector<HTMLElement>('.session-title, .pane-child-name, .pane-tab-name')
  event.currentTarget.title = name && name.scrollWidth > name.clientWidth ? name.textContent ?? '' : ''
}
