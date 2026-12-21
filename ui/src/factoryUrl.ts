// Pure URL hash serialization and deep-link helpers for the Factory Floor & Command Center.
// Format:
//   #floor | #queue | #goals | #task-<encodeURIComponent(id)>
//   Optional query params inside the hash:
//   ?project=<id>&bay=<id>&state=<StateFilter>&agent=<AgentFilter>&done=<DoneWindow>&quiet=1&q=<query>
// Pure parse/format helpers perform zero React or DOM mutations so every rule is fast-tested in Node.

import { DEFAULT_FILTERS } from './factoryFloorModel'
import type { AgentFilter, CommandLevel, DoneWindow, FloorFilters, StateFilter } from './factoryFloorModel'

export interface FactoryLocation {
  level: CommandLevel
  taskId: string | null
  bayId: string | null
  filters: FloorFilters
}

const STATE_FILTERS: Record<StateFilter, true> = {
  all: true,
  needs: true,
  working: true,
  problem: true,
  asleep: true,
  done: true,
}

const AGENT_FILTERS: Record<AgentFilter, true> = {
  all: true,
  claude: true,
  codex: true,
  antigravity: true,
  review: true,
}

const DONE_WINDOWS: Record<DoneWindow, true> = {
  today: true,
  '48h': true,
  '7d': true,
}

const hasOwn = (obj: object, key: string): boolean => Object.prototype.hasOwnProperty.call(obj, key)
const isStateFilter = (value: string): value is StateFilter => hasOwn(STATE_FILTERS, value)
const isAgentFilter = (value: string): value is AgentFilter => hasOwn(AGENT_FILTERS, value)
const isDoneWindow = (value: string): value is DoneWindow => hasOwn(DONE_WINDOWS, value)

function safeDecode(raw: string): string {
  try {
    return decodeURIComponent(raw)
  } catch {
    return raw
  }
}

/** Parse a Factory hash (e.g. `#floor`, `#queue?project=payments`, `#task-%254`) into a validated location.
 * Returns null for empty or unrecognized hashes so non-Factory anchors (such as `#search`) stay untouched. */
export function parseFactoryHash(hash: string): FactoryLocation | null {
  if (typeof hash !== 'string') return null
  const trimmed = hash.trim()
  if (!trimmed) return null
  const body = trimmed.startsWith('#') ? trimmed.slice(1) : trimmed
  if (!body) return null

  const queryAt = body.indexOf('?')
  const route = queryAt >= 0 ? body.slice(0, queryAt) : body
  const queryString = queryAt >= 0 ? body.slice(queryAt + 1) : ''

  let level: CommandLevel
  let taskId: string | null = null

  if (route === 'floor' || route === 'queue' || route === 'goals') {
    level = route
  } else if (route.startsWith('task-')) {
    const decoded = safeDecode(route.slice(5)).trim()
    if (!decoded) return null
    level = 'task'
    taskId = decoded
  } else {
    return null
  }

  const filters: FloorFilters = { ...DEFAULT_FILTERS }
  let bayId: string | null = null

  if (queryString) {
    const params = new URLSearchParams(queryString)

    const project = params.get('project')?.trim()
    if (project) filters.project = project

    const bay = params.get('bay')?.trim()
    if (bay) bayId = bay

    const state = params.get('state')
    if (state !== null && isStateFilter(state)) filters.state = state

    const agent = params.get('agent')
    if (agent !== null && isAgentFilter(agent)) filters.agent = agent

    const done = params.get('done')
    if (done !== null && isDoneWindow(done)) filters.doneWindow = done

    const quiet = params.get('quiet')
    if (quiet === '1' || quiet === 'true') filters.hideQuiet = true

    const query = params.get('q')?.trim()
    if (query) filters.query = query
  }

  return { level, taskId, bayId, filters }
}

/** Format a Factory location into a clean hash string, omitting defaults so `#floor` stays compact at rest. */
export function formatFactoryHash(loc: FactoryLocation): string {
  let route: string
  if (loc.level === 'task') {
    const id = loc.taskId?.trim() ?? ''
    route = id ? `task-${encodeURIComponent(id)}` : 'floor'
  } else if (loc.level === 'queue' || loc.level === 'goals' || loc.level === 'floor') {
    route = loc.level
  } else {
    route = 'floor'
  }

  const params = new URLSearchParams()

  const project = loc.filters.project.trim()
  if (project && project !== DEFAULT_FILTERS.project) params.set('project', project)

  const bay = loc.bayId?.trim() ?? ''
  if (bay) params.set('bay', bay)

  if (isStateFilter(loc.filters.state) && loc.filters.state !== DEFAULT_FILTERS.state) {
    params.set('state', loc.filters.state)
  }

  if (isAgentFilter(loc.filters.agent) && loc.filters.agent !== DEFAULT_FILTERS.agent) {
    params.set('agent', loc.filters.agent)
  }

  if (isDoneWindow(loc.filters.doneWindow) && loc.filters.doneWindow !== DEFAULT_FILTERS.doneWindow) {
    params.set('done', loc.filters.doneWindow)
  }

  if (loc.filters.hideQuiet) params.set('quiet', '1')

  const query = loc.filters.query.trim()
  if (query) params.set('q', query)

  const qs = params.toString()
  return qs ? `#${route}?${qs}` : `#${route}`
}

/** True when `hash` is a recognized Factory deep link. */
export function isFactoryHash(hash: string): boolean {
  return parseFactoryHash(hash) !== null
}

function buildUrlWithHash(nextHash: string): string {
  try {
    const url = new URL(location.href)
    url.hash = nextHash
    return url.toString()
  } catch {
    return `${location.pathname ?? ''}${location.search ?? ''}${nextHash}`
  }
}

/** Read and parse `location.hash` safely (returns null outside a browser or for non-Factory hashes). */
export function readFactoryHash(): FactoryLocation | null {
  if (typeof location === 'undefined') return null
  return parseFactoryHash(location.hash)
}

/** Update `location.hash` safely via History API without disrupting query params (e.g. `?go=factory`) or `history.state`. */
export function applyFactoryHash(loc: FactoryLocation, replace = true): void {
  if (typeof location === 'undefined' || typeof history === 'undefined') return
  const nextHash = formatFactoryHash(loc)
  if (location.hash === nextHash) return
  const nextUrl = buildUrlWithHash(nextHash)
  try {
    if (replace) history.replaceState(history.state, '', nextUrl)
    else history.pushState(history.state, '', nextUrl)
  } catch {
    // Ignore history mutations rejected in sandboxed or rate-limited environments.
  }
}

/** Sync the active Factory location into `location.hash` (alias for `applyFactoryHash`). */
export function syncFactoryHash(loc: FactoryLocation, replace = true): void {
  applyFactoryHash(loc, replace)
}

/** Remove a Factory hash from the URL on close while preserving query params and non-Factory hashes (e.g. `#search`). */
export function clearFactoryHash(): void {
  if (typeof location === 'undefined' || typeof history === 'undefined') return
  if (!parseFactoryHash(location.hash)) return
  const nextUrl = buildUrlWithHash('')
  try {
    history.replaceState(history.state, '', nextUrl)
  } catch {
    // Ignore history mutations rejected in sandboxed environments.
  }
}

/** Subscribe to browser `hashchange` events that resolve to a recognized Factory location. */
export function onFactoryHashChange(listener: (loc: FactoryLocation) => void): () => void {
  if (typeof window === 'undefined') return () => {}
  const handle = () => {
    const parsed = readFactoryHash()
    if (parsed) listener(parsed)
  }
  window.addEventListener('hashchange', handle)
  return () => window.removeEventListener('hashchange', handle)
}
