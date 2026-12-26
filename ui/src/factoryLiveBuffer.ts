// Buffered live updates and WCAG 2.1.4 focus-scoped row shortcuts for Factory Floor.
// Pure TypeScript with zero React or DOM runtime dependencies so every rule is fast-tested in Node.

import type { FloorAsk, FloorModel, FloorTask } from './factoryFloorModel'

export interface BufferState<T> {
  displayed: T | null
  displayedFingerprint: string
  latest: T | null
  latestFingerprint: string
  pendingCount: number
}

export function initialBufferState<T>(): BufferState<T> {
  return {
    displayed: null,
    displayedFingerprint: '',
    latest: null,
    latestFingerprint: '',
    pendingCount: 0,
  }
}

/**
 * Pure state-transition step for buffering live poll snapshots while the user is actively interacting
 * (focused in the work area, scrolling, typing in the command bar, or inside a dialog).
 *
 * - First load (`displayed === null`) or not held (`!held`): applies `incoming` immediately, `pendingCount = 0`.
 * - Held (`held === true`): freezes `displayed` so rows never jump under cursor/fingers; only bumps
 *   `pendingCount` when `fingerprint` reflects a genuine structural/state change (never on clock ticks).
 */
export function computeBufferStep<T>(
  displayed: T | null,
  incoming: T | null,
  fingerprint: string,
  held: boolean,
  prevState: BufferState<T>,
): BufferState<T> {
  if (incoming === null) {
    if (displayed === null || !held) {
      if (
        prevState.displayed === null
        && prevState.displayedFingerprint === ''
        && prevState.latest === null
        && prevState.latestFingerprint === ''
        && prevState.pendingCount === 0
      ) {
        return prevState
      }
      return initialBufferState<T>()
    }
    return prevState.displayed === displayed ? prevState : { ...prevState, displayed }
  }

  if (displayed === null || !held) {
    if (
      prevState.displayed === incoming
      && prevState.displayedFingerprint === fingerprint
      && prevState.latest === incoming
      && prevState.latestFingerprint === fingerprint
      && prevState.pendingCount === 0
    ) {
      return prevState
    }
    return {
      displayed: incoming,
      displayedFingerprint: fingerprint,
      latest: incoming,
      latestFingerprint: fingerprint,
      pendingCount: 0,
    }
  }

  // Held with a displayed snapshot already on screen:
  // 1. Live snapshot matches what is already displayed — nothing pending to apply.
  if (prevState.displayed !== null && fingerprint === prevState.displayedFingerprint) {
    if (
      prevState.displayed === displayed
      && prevState.pendingCount === 0
      && prevState.latestFingerprint === fingerprint
    ) {
      return prevState
    }
    return {
      displayed,
      displayedFingerprint: prevState.displayedFingerprint,
      latest: incoming,
      latestFingerprint: fingerprint,
      pendingCount: 0,
    }
  }

  // 2. Live snapshot matches the already-buffered latest snapshot (e.g. a clock tick while buffered).
  const hasLatest = prevState.latest !== null
  const latestFp = hasLatest ? prevState.latestFingerprint : prevState.displayedFingerprint
  if ((hasLatest || prevState.displayed !== null) && fingerprint === latestFp) {
    if (prevState.displayed === displayed && prevState.latest === incoming) {
      return prevState
    }
    return {
      displayed,
      displayedFingerprint: prevState.displayedFingerprint,
      latest: incoming,
      latestFingerprint: latestFp,
      pendingCount: prevState.pendingCount,
    }
  }

  // 3. Genuine structural/state change while held: freeze displayed, record latest, increment pendingCount.
  return {
    displayed,
    displayedFingerprint: prevState.displayedFingerprint,
    latest: incoming,
    latestFingerprint: fingerprint,
    pendingCount: prevState.pendingCount + 1,
  }
}

/** Applies the most recent buffered snapshot to `displayed` and resets `pendingCount` to 0. */
export function flushBuffer<T>(state: BufferState<T>): BufferState<T> {
  if (state.latest === null) {
    if (state.pendingCount === 0) return state
    return { ...state, pendingCount: 0 }
  }
  if (
    state.displayed === state.latest
    && state.displayedFingerprint === state.latestFingerprint
    && state.pendingCount === 0
  ) {
    return state
  }
  return {
    displayed: state.latest,
    displayedFingerprint: state.latestFingerprint,
    latest: state.latest,
    latestFingerprint: state.latestFingerprint,
    pendingCount: 0,
  }
}

const cmpId = (a: { id: string }, b: { id: string }): number => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0)

const esc = (value: string): string =>
  value.replace(/\\/g, '\\\\').replace(/\|/g, '\\|').replace(/;/g, '\\;').replace(/\n/g, '\\n')

function askSignature(ask: FloorAsk | null | undefined): string {
  if (!ask) return '-'
  const paneId = ask.pane?.id ?? ''
  const paneAskKind = ask.paneAsk ? (ask.paneAsk.kind ?? 'ask') : ''
  const paneAskId = ask.paneAsk?.id ?? ''
  const paneAskLater = ask.paneAsk?.later ? '1' : '0'
  const workId = ask.workItem?.id ?? ''
  const opts = ask.options?.length ? ask.options.map(esc).join(',') : ''
  return [
    ask.kind,
    ask.urgent ? '1' : '0',
    ask.inLater ? '1' : '0',
    esc(paneId),
    esc(paneAskKind),
    esc(paneAskId),
    paneAskLater,
    esc(workId),
    esc(ask.text),
    opts,
  ].join(';')
}

function taskSignature(task: FloorTask): string {
  const agents = task.agents ?? []
  const working = agents.reduce((n, a) => n + (a.state === 'working' ? 1 : 0), 0)
  const asleep = agents.reduce((n, a) => n + (a.state === 'asleep' ? 1 : 0), 0)
  const agentStates = agents
    .map(a => `${a.pane?.id ?? a.name}:${a.state}`)
    .sort()
    .join(',')
  const commits = task.commits?.length ?? 0
  const deploys = task.deploys?.length ?? 0
  return [
    esc(task.id),
    task.stage ?? 'unsorted',
    esc(task.bayId),
    esc(task.bayName),
    esc(task.title),
    askSignature(task.ask),
    askSignature(task.laterAsk),
    `${working}/${asleep}/${agents.length}`,
    esc(agentStates),
    `${task.problem ? 1 : 0}${task.stuck ? 1 : 0}`,
    `${commits}:${deploys}`,
  ].join('|')
}

/**
 * Compact deterministic signature of a FloorModel covering task IDs, stages, ask states,
 * working counts, and bay names while excluding timestamps (`now`, `last`, `doneAt`, `since`)
 * so periodic clock ticks alone never produce phantom pending updates.
 */
export function modelFingerprint(model: FloorModel): string {
  const head = [
    `b=${model.counts.blocked}`,
    `a=${model.counts.asks}`,
    `w=${model.counts.working}`,
    `s=${model.counts.asleep}`,
    `ob=${model.otherProjectBlocked}`,
    `p=${model.parked}`,
    `ab=${model.activeBays.length}`,
    `qb=${model.quietBays.length}`,
  ].join(',')

  const bays = [...model.allBays]
    .sort(cmpId)
    .map(b => `${esc(b.id)}|${esc(b.name)}|${b.health}|${b.blocked},${b.asks},${b.working},${b.done}`)
    .join('\n')

  const tasks = [...model.visibleTasks]
    .sort(cmpId)
    .map(taskSignature)
    .join('\n')

  const calls = [...model.calls]
    .sort(cmpId)
    .map(t => `${esc(t.id)}|${askSignature(t.ask)}`)
    .join('\n')

  const later = [...model.laterTasks]
    .sort(cmpId)
    .map(t => `${esc(t.id)}|${askSignature(t.laterAsk)}`)
    .join('\n')

  return `H:${head}\nB:\n${bays}\nT:\n${tasks}\nC:\n${calls}\nL:\n${later}`
}

export type RowShortcutAction =
  | { action: 'handled' }
  | { action: 'later' }
  | { action: 'answer'; key: 'yes' | 'no' }
  | { action: 'answer'; index: 0 | 1 | 2 }

export interface ShortcutTargetLike {
  tagName?: string
  nodeName?: string
  isContentEditable?: boolean
  getAttribute?: (name: string) => string | null
  closest?: (selector: string) => unknown
}

export interface RowShortcutEvent {
  code?: string
  key?: string
  ctrlKey?: boolean
  metaKey?: boolean
  altKey?: boolean
  shiftKey?: boolean
  repeat?: boolean
  isComposing?: boolean
  defaultPrevented?: boolean
  nativeEvent?: { isComposing?: boolean }
  target?: EventTarget | ShortcutTargetLike | null
}

const EDITABLE_TAGS = new Set(['INPUT', 'TEXTAREA', 'SELECT'])
const EDITABLE_SELECTOR = 'input, textarea, select, [contenteditable="true"], [contenteditable=""]'

export function isEditableTarget(target: EventTarget | ShortcutTargetLike | null | undefined): boolean {
  if (!target || typeof target !== 'object') return false
  const el = target as ShortcutTargetLike
  const tag = (el.tagName || el.nodeName || '').toUpperCase()
  if (EDITABLE_TAGS.has(tag)) return true
  if (el.isContentEditable) return true
  if (typeof el.getAttribute === 'function') {
    const ce = el.getAttribute('contenteditable')
    if (ce === '' || ce === 'true') return true
  }
  if (typeof el.closest === 'function') {
    try {
      if (el.closest(EDITABLE_SELECTOR)) return true
    } catch {
      /* ignore selector mismatch on non-DOM mock targets */
    }
  }
  return false
}

function normalizeCode(event: RowShortcutEvent): string {
  if (event.code) return event.code
  switch (event.key?.toLowerCase()) {
    case 'h': return 'KeyH'
    case 'l': return 'KeyL'
    case 'y': return 'KeyY'
    case 'n': return 'KeyN'
    case '1': return 'Digit1'
    case '2': return 'Digit2'
    case '3': return 'Digit3'
    default: return ''
  }
}

/**
 * WCAG 2.1.4 focus-scoped row shortcut resolver.
 * Single-character shortcuts fire ONLY when:
 * - No modifier key (`ctrlKey || metaKey || altKey`) is held,
 * - Not composing / repeating / already prevented,
 * - Target is NOT inside an input, textarea, select, or contenteditable element, and
 * - A specific `focusedTask` row is explicitly focused.
 */
export function resolveRowShortcut(
  event: RowShortcutEvent,
  focusedTask: FloorTask | null | undefined,
): RowShortcutAction | null {
  if (!focusedTask) return null
  if (event.defaultPrevented || event.repeat || event.isComposing || event.nativeEvent?.isComposing) return null
  if (event.ctrlKey || event.metaKey || event.altKey) return null
  if (isEditableTarget(event.target)) return null

  const ask = focusedTask.ask
  if (!ask) return null

  switch (normalizeCode(event)) {
    case 'KeyH':
      return ask.paneAsk ? { action: 'handled' } : null
    case 'KeyL':
      return ask.paneAsk ? { action: 'later' } : null
    case 'KeyY':
      return { action: 'answer', key: 'yes' }
    case 'KeyN':
      return { action: 'answer', key: 'no' }
    case 'Digit1':
      return { action: 'answer', index: 0 }
    case 'Digit2':
      return { action: 'answer', index: 1 }
    case 'Digit3':
      return { action: 'answer', index: 2 }
    default:
      return null
  }
}
