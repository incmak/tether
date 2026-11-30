import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { ApiError, request } from './api'
import type { GroupBy, SessionGroup, SortBy } from './Organize'
import { DEFAULT_LOOK } from './layouts'
import type { Look, SavedLook } from './layouts'
import { canFormat, pickZone, setTetherZone } from './zone'

// seen: when you last looked at each pane (seconds), so a turn that ended later shows as Done.
// SYNCED choices are shared by every device through the server (/mobile/api/prefs). The rest stay in this browser:
// the open pane, the last pane per session, text size and expanded rows depend on the device.
// Sessions are keyed by their tmux id ("$6"), so a rename keeps pins and order.
export type WaitOrder = 'oldest' | 'newest'
export interface Prefs {
  autoResume: boolean
  activity: boolean  // keep activity time on this server (ActivityTime.tsx, server/activity_time.py); off until turned on
  activityAgents: boolean  // also count minutes in which an agent tab works
  timeZone?: string
  uiUsage: boolean  // log which controls are used, on this server only (uiUsage.ts, server/ui_usage.py); on until turned off
  pinned: string[]
  sidePins: SidePin[]
  order: string[]
  collapsed: Record<string, boolean>
  expanded: Record<string, boolean>
  selected: string | null
  lastPane: Record<string, string>
  liveReplyPreview: boolean
  voiceOff: boolean
  fridayActs: boolean
  // Play a short chime when the mic is ready to hear you.
  voiceSound: boolean
  // Read each new reply aloud when the turn ends (this device only).
  readAloud: boolean
  // After a reply is read, start the mic; a pause in speech sends the message (this device only).
  handsFree: boolean
  // The floating agents bubble (this device only; its place is kept in its own key).
  agentBubble: boolean
  /** Desktop: a two-finger trackpad swipe over a chat's tab strip or stack row scrolls it, not Back/Forward (this device). */
  headerSwipe: boolean
  /** Panel sizes in px per layout key: a panel name for a column width, "top"/"bottom" for an edge row. This device. */
  panelSizes: Record<string, Record<string, number>>
  /** Closed layout panels per layout key (the sessions sidebar and the inbox use the desk instead). This device. */
  panelsClosed: Record<string, string[]>
  theme: 'system' | 'light' | 'dark'
  scheme: string
  textSize: 'small' | 'default' | 'large'
  showPaths: boolean
  /** Use tmux words in the UI (pane, split, Ctrl-b keys) instead of Tether's (tab). */
  tmuxWords: boolean
  sort: SortBy
  // Sidebar colors: tmux session id ("$6") or pane id ("%12") -> color name.
  colors: Record<string, string>
  // Your own session groups, in display order, and the group of each session (tmux id -> group id).
  groups: SessionGroup[]
  groupOf: Record<string, string>
  groupBy: GroupBy
  attention: boolean  // Attention mode: the "Waiting on you" box, header button and reply chips
  waitingOrder: WaitOrder  // the Waiting on you lists: oldest first (default) or newest first
  sideMode: 'catchup' | 'sessions'  // the sidebar view on this device: Catch up (what waits on you) or the Sessions tree
  activeOnly: boolean  // the Sessions tree folds quiet sessions and tabs into one row each
  seen: Record<string, number>
  // Tether's own order of the pane tabs, per session id. tmux pane order does not change.
  paneOrder: Record<string, string[]>
  // Unsent text per pane. at: when it last changed (seconds); the newest edit wins across devices. '' = cleared.
  drafts: Record<string, Draft>
  // Archived sessions: tmux id -> name when archived. Both must match, so a new session that reuses an old id stays out.
  archived: Record<string, string>
  // Archived tabs: pane id -> thread and dir when archived. Match dir and known threads, so a reused id stays out.
  archivedTabs: Record<string, ArchivedTab>
  // Legacy B400 preferences. Keep them in sync for older clients.
  hideHelpers: boolean
  // Helper tabs you chose to always show: pane id -> thread and dir, bound like archivedTabs.
  shownHelpers: Record<string, ArchivedTab>
  // Desktop workspace layout, shared by every desktop. The phone always shows one pane and ignores it.
  // desktop: the sidebar and inbox switches, shared by all sessions (and, before per-session layouts, the one layout).
  // desks: each tmux session's own layout, by session id. active: the session whose layout shows.
  /** The host menu's other Tether servers (synced). url: the server's origin, for example https://mac.example.com. */
  hosts: Host[]
  layout: { desktop?: DesktopLayout; desks?: Record<string, Partial<DesktopLayout>>; active?: string }
  /** Settings › Layout, Style and Backdrop (this device; layouts.ts). myLook: the look saved before a layout replaced it. */
  look: Look
  myLook: SavedLook | null
  imagePromptTuned?: boolean
  /** Settings › Main AI model: the agent CLI that Tether's own helpers (Suggest groups) use. auto: the first installed agent. none: the local model only. */
  mainModel: MainModel
}
export type MainModel = 'auto' | 'none' | 'claude' | 'codex'
export interface Host { name: string; url: string }
export interface DesktopLayout { count: 1 | 2 | 3 | 4; panes: string[]; focus: number; cols: Record<string, number[]>; row: number; inbox: boolean; sidebar: boolean; /** With 2 slots: one above the other. */ stack?: boolean; /** Panes of other sessions that the user placed in this layout. */ guests?: string[]
  /** The right-hand panel column. Absent in older prefs: no panels open. */ panels?: PanelLayout }
/** Panels in the workspace's right-hand column (panels.ts). terminal: a separate shell; chat: a side chat; tasks and plan follow the focused pane. */
export type PanelKind = 'terminal' | 'changes' | 'browser' | 'files' | 'chat' | 'tasks' | 'plan'
/** One open panel. pane: the shell (terminal) or the chat (chat) it shows. fresh: a + asked for another shell, not the folder's usual one.
 * folder: a terminal opened with the Files screen's "Terminal here" (~/...), instead of the focused pane's folder. */
export interface PanelItem { id: string; kind: PanelKind; pane?: string; fresh?: boolean; folder?: string }
/** One or two columns of panels, each a vertical stack. rows: the boundaries (0..1) between its panels. width: the column's share of the workspace. split: the boundary between two columns. */
export interface PanelLayout { cols: { items: PanelItem[]; rows?: number[] }[]; width?: number; split?: number }
export interface Draft { text: string; at: number }
export interface ArchivedTab { thread: string | null; dir: string }
export interface SidePin { pane: string; note?: string }
const KEY = 'tmux-chat.prefs.v1'
const CLEARED_KEEP = 2 * 86400  // Match CLEARED_KEEP in server/prefs_sync.py (seconds).
const DEFAULTS: Prefs = { autoResume: true, pinned: [], sidePins: [], order: [], collapsed: { past: true }, expanded: {}, selected: null, lastPane: {}, voiceOff: false, fridayActs: true, voiceSound: true, readAloud: false, handsFree: false, agentBubble: true, headerSwipe: true, panelSizes: {}, panelsClosed: {}, liveReplyPreview: true, theme: 'system', scheme: 'claude', textSize: 'default', showPaths: false, tmuxWords: false, sort: 'smart', colors: {}, groups: [], groupOf: {}, groupBy: 'agent', attention: true, waitingOrder: 'oldest', sideMode: 'catchup', activeOnly: false, seen: {}, paneOrder: {}, drafts: {}, archived: {}, archivedTabs: {}, hideHelpers: true, shownHelpers: {}, hosts: [], layout: {}, look: DEFAULT_LOOK, myLook: null, imagePromptTuned: true, mainModel: 'auto', activity: false, activityAgents: false, uiUsage: true }

function keptDrafts(drafts: Record<string, Draft>) {
  const now = Date.now() / 1000
  return Object.fromEntries(Object.entries(drafts).filter(([, draft]) => draft.text || now - draft.at < CLEARED_KEEP))
}

function load(): Prefs {
  let prefs = DEFAULTS
  try { prefs = { ...DEFAULTS, ...JSON.parse(localStorage.getItem(KEY) ?? '{}') as Partial<Prefs> } } catch { /* keep the defaults */ }
  // Drafts used to live in their own key, as plain text per pane.
  try {
    const old = JSON.parse(localStorage.getItem('tether.drafts') ?? 'null') as Record<string, string> | null
    if (old) {
      const at = Date.now() / 1000
      const moved = Object.fromEntries(Object.entries(old).filter(([pane, text]) => text && !prefs.drafts[pane]).map(([pane, text]) => [pane, { text, at }]))
      prefs = { ...prefs, drafts: { ...moved, ...prefs.drafts } }
      localStorage.setItem(KEY, JSON.stringify(prefs))
      localStorage.removeItem('tether.drafts')
    }
  } catch { /* storage blocked */ }
  return { ...prefs, drafts: keptDrafts(prefs.drafts) }
}

const SYNCED = ['pinned', 'sidePins', 'order', 'paneOrder', 'sort', 'colors', 'groups', 'groupOf', 'groupBy', 'seen', 'collapsed', 'showPaths', 'tmuxWords', 'liveReplyPreview', 'voiceOff', 'fridayActs', 'voiceSound', 'theme', 'scheme', 'drafts', 'archived', 'archivedTabs', 'hideHelpers', 'shownHelpers', 'hosts', 'layout', 'autoResume', 'attention', 'waitingOrder', 'imagePromptTuned', 'mainModel', 'activity', 'activityAgents', 'uiUsage', 'timeZone'] as const
type SharedKey = typeof SYNCED[number]
type Shared = Partial<Pick<Prefs, SharedKey>>
type Pending = Shared & { groupsRev?: string }
// User text and arrangements stay local after rejection; all other synced keys are settings.
const USER_CONTENT = new Set<SharedKey>(['pinned', 'sidePins', 'order', 'paneOrder', 'groups', 'groupOf', 'drafts', 'hosts', 'layout'])
const PENDING_KEY = 'tmux-chat.prefs.pending'
const REJECTED_KEY = 'tmux-chat.prefs.rejected'

interface Rejections { keys: Set<SharedKey>; zone?: string }

function loadRejections(): Rejections {
  try {
    const stored: unknown = JSON.parse(localStorage.getItem(REJECTED_KEY) ?? 'null')
    if (Array.isArray(stored)) return { keys: new Set(SYNCED.filter(key => stored.includes(key))) }
    if (stored && typeof stored === 'object' && 'keys' in stored && Array.isArray(stored.keys)) {
      const savedKeys: unknown[] = stored.keys
      const keys = new Set(SYNCED.filter(key => savedKeys.includes(key)))
      const zone = keys.has('timeZone') && 'zone' in stored && typeof stored.zone === 'string' ? stored.zone : undefined
      return { keys, zone }
    }
  } catch { /* keep no rejection markers */ }
  return { keys: new Set() }
}

function saveRejections({ keys, zone }: Rejections) {
  try {
    if (keys.size) localStorage.setItem(REJECTED_KEY, JSON.stringify({ keys: [...keys], zone }))
    else localStorage.removeItem(REJECTED_KEY)
  } catch { /* private mode: keep it for this visit only */ }
}

export function loadPending(): Pending {
  try {
    const pending: unknown = JSON.parse(localStorage.getItem(PENDING_KEY) ?? '{}')
    if (!pending || typeof pending !== 'object' || Array.isArray(pending)) return {}
    const kept: Pending = Object.fromEntries(Object.entries(pending).filter(([key]) => SYNCED.some(synced => synced === key)))
    if ('groups' in kept) {
      if ('groupsRev' in pending && typeof pending.groupsRev === 'string' && pending.groupsRev) kept.groupsRev = pending.groupsRev
      else {
        // A full list queued by an older client has no base revision to compare.
        delete kept.groups
        delete kept.groupBy
        delete kept.groupOf
      }
    }
    return kept
  } catch { return {} }
}

export function savePending(pending: Pending): void {
  try {
    const kept = Object.fromEntries(Object.entries(pending).filter(([key]) => SYNCED.some(synced => synced === key)))
    if (pending.groups && pending.groupsRev) kept.groupsRev = pending.groupsRev
    if (Object.keys(kept).length) localStorage.setItem(PENDING_KEY, JSON.stringify(kept))
    else localStorage.removeItem(PENDING_KEY)
  } catch { /* private mode: keep it for this visit only */ }
}

interface Stored { prefs: Shared; version: number; zone?: string; groupsRev?: string }
interface GroupMember { session: string; name: string }
type RemoveGroupResult = { ok: boolean; failed: { session: string; error: string }[] }
  | { ok: false; error: 'archive_failed'; path: string }
export type RemoveGroup = (group: string, members: GroupMember[]) => Promise<RemoveGroupResult>

function isPlainObject(value: unknown) {
  return value !== null && typeof value === 'object' && Object.getPrototypeOf(value) === Object.prototype
}

function isStored(value: unknown): value is Stored {
  if (!isPlainObject(value)) return false
  const stored = value as Stored
  return isPlainObject(stored.prefs) && Number.isFinite(stored.version)
    && (!('zone' in stored) || typeof stored.zone === 'string')
    && (!('groupsRev' in stored) || typeof stored.groupsRev === 'string' && !!stored.groupsRev)
}

function groupConflict(error: unknown) {
  if (error instanceof ApiError && error.status === 409 && isStored(error.data) && error.data.groupsRev) return error.data
}

async function requestStored(body?: { changes: Shared; groupsRev?: string }): Promise<Stored> {
  if (body && 'groups' in body.changes && !body.groupsRev) throw new Error('Refresh the page to save group changes.')
  const stored = await request<unknown>('prefs', body)
  if (!isStored(stored)) throw new Error('Invalid preferences response.')
  return stored
}
const PULL_MS = 20000
export const PREFS_PULL_EVENT = 'tether-prefs-pull'

function store(prefs: Prefs) {
  try { localStorage.setItem(KEY, JSON.stringify(prefs)) } catch { /* private mode: keep it for this visit only */ }
}
const SYNCED_KEY = 'tmux-chat.prefs.synced'
const firstSyncDone = () => { try { return localStorage.getItem(SYNCED_KEY) === '1' } catch { return false } }
const union = (first: string[], second: string[]) => [...first, ...second.filter(item => !first.includes(item))]
// Shared copy first; this device's pins, order and tab orders are added. Other choices take the shared value.
function joined(shared: Shared, local: Prefs): Shared {
  return { sidePins: [...(shared.sidePins ?? []), ...local.sidePins.filter(pin => !shared.sidePins?.some(item => item.pane === pin.pane))],
    pinned: union(shared.pinned ?? [], local.pinned), order: union(shared.order ?? [], local.order),
    paneOrder: { ...local.paneOrder, ...shared.paneOrder }, seen: local.seen, drafts: local.drafts }
}
const pick = (prefs: Prefs) => Object.fromEntries(SYNCED.map(key => [key, prefs[key]])) as Shared

// null retries the whole batch; otherwise only the returned keys go back into pending.
export function rejectedKeep(changes: Record<string, unknown>, error: unknown): Record<string, unknown> | null {
  if (!(error instanceof ApiError) || error.status < 400 || error.status >= 500
    || [401, 403, 408, 429].includes(error.status)) return null
  const match = /^Invalid preference: (.+)\.$/.exec(error.message)
  if (!match || !Object.prototype.hasOwnProperty.call(changes, match[1])) return {}
  return Object.fromEntries(Object.entries(changes).filter(([key]) => key !== match[1]))
}

export function usePrefs({ syncZone = true } = {}) {
  const [prefs, setPrefs] = useState<Prefs>(load)
  const [serverZone, setServerZone] = useState<{ name?: string; preference?: string }>()
  // Keep rejected content until a later save accepts it. A rejected setting only waits for a server copy.
  const localRejections = useRef(loadRejections())
  const [rejectedZone, setZoneRejection] = useState(() => loadRejections().zone)
  // The server decides the zone once it answered for this choice. A name this browser cannot format falls back below.
  const confirmedZone = prefs.timeZone === serverZone?.preference && serverZone?.name && canFormat(serverZone.name) ? serverZone.name : undefined
  const effectiveZone = confirmedZone ?? pickZone(prefs.timeZone, serverZone?.name)
  useLayoutEffect(() => { if (syncZone) setTetherZone(effectiveZone, !!confirmedZone) }, [confirmedZone, effectiveZone, syncZone])
  const rememberZone = useCallback((stored: Stored) => {
    if (!syncZone) return
    setServerZone(current => current?.name === stored.zone && current?.preference === stored.prefs.timeZone
      ? current : { name: stored.zone, preference: stored.prefs.timeZone })
  }, [syncZone])
  const latest = useRef(prefs)
  const lastStored = useRef<Stored>(undefined)
  const pending = useRef<Pending>(loadPending())  // changed here, not saved yet
  const busy = useRef(false)
  const sending = useRef<Pending>({})  // sent, no answer yet; kept on disk until the server takes it
  const persist = useCallback(() => savePending({ ...sending.current, ...pending.current }), [])
  const timer = useRef(0)
  const flushRef = useRef<() => Promise<void>>(async () => {})
  const flushing = useRef<Promise<void> | null>(null)
  const groupWrites = useRef<Promise<unknown>>(Promise.resolve())

  const forgetRejections = useCallback((keys: SharedKey[]) => {
    const rejected = localRejections.current
    const size = rejected.keys.size
    for (const key of keys) rejected.keys.delete(key)
    if (rejected.keys.size !== size) {
      if (!rejected.keys.has('timeZone')) rejected.zone = undefined
      saveRejections(rejected)
    }
  }, [])

  const mergeLocal = useCallback((incoming: Shared) => {
    if (!Object.keys(incoming).length) return
    const current = latest.current
    const next = { ...current, ...incoming }
    if (JSON.stringify(pick(next)) === JSON.stringify(pick(current))) return
    store(next)
    latest.current = next
    setPrefs(next)
  }, [])

  const apply = useCallback((stored: Stored, fromPull = false) => {
    lastStored.current = stored
    if (stored.groupsRev) forgetRejections(['groups'])
    const rejected = localRejections.current.keys
    const restoredKeys = fromPull ? [...rejected].filter(key => !USER_CONTENT.has(key) && !(key in pending.current)) : []
    const incoming = Object.fromEntries(SYNCED.flatMap(key => {
      if (key in pending.current) return []
      if (rejected.has(key)) {
        return restoredKeys.includes(key) ? [[key, stored.prefs[key] ?? DEFAULTS[key]]] : []
      }
      if (stored.groupsRev && (key === 'groups' || key === 'groupBy')) return [[key, stored.prefs[key] ?? DEFAULTS[key]]]
      // A missing time zone override means the server uses its default.
      return key === 'timeZone' || key in stored.prefs ? [[key, stored.prefs[key]]] : []
    })) as Shared
    forgetRejections(restoredKeys)
    // Drafts: keep the newer copy per pane. A local edit the server has not seen (say, a reload right after typing) goes back up.
    if (incoming.drafts) {
      const local = keptDrafts(latest.current.drafts)
      const merged = { ...incoming.drafts }
      const newer = Object.entries(local).filter(([pane, draft]) =>
        draft.at > (incoming.drafts?.[pane]?.at ?? 0) && (draft.text || pane in incoming.drafts!))
      for (const [pane, draft] of newer) merged[pane] = draft
      if (newer.length > 0) { pending.current.drafts = merged; persist(); window.clearTimeout(timer.current); timer.current = window.setTimeout(() => void flushRef.current(), 400) }
      incoming.drafts = merged
    }
    mergeLocal(incoming)
  }, [forgetRejections, mergeLocal, persist])

  const restoreRejected = useCallback(async (changes: Shared) => {
    const keys = SYNCED.filter(key => key in changes && !(key in pending.current))
    const stored = lastStored.current
    const settings = keys.filter(key => !USER_CONTENT.has(key))
    const keepLocal = stored ? keys.filter(key => USER_CONTENT.has(key)) : keys
    if (keepLocal.length) {
      const rejected = localRejections.current
      for (const key of keepLocal) rejected.keys.add(key)
      if (keepLocal.includes('timeZone')) rejected.zone = changes.timeZone
      saveRejections(rejected)
    }
    if (settings.includes('timeZone') && changes.timeZone) setZoneRejection(changes.timeZone)
    if (!settings.length) return
    if (stored) {
      mergeLocal(Object.fromEntries(settings.map(key => [key, stored.prefs[key] ?? DEFAULTS[key]])))
      forgetRejections(settings)
      return
    }
    try {
      const serverCopy = await requestStored()
      rememberZone(serverCopy)
      apply(serverCopy, true)
    } catch { /* offline: keep this device's copy until the next successful pull */ }
  }, [apply, forgetRejections, mergeLocal, rememberZone])

  const flushBatch = useCallback(async function flush() {
    if (busy.current || !Object.keys(pending.current).length) return
    busy.current = true
    const { groupsRev, ...changes } = pending.current
    sending.current = pending.current
    pending.current = {}
    if ('timeZone' in changes) {
      forgetRejections(['timeZone'])
      setZoneRejection(undefined)
    }
    if (changes.drafts) sending.current.drafts = changes.drafts = keptDrafts(changes.drafts)
    try {
      const stored = await requestStored({ changes, ...('groups' in changes && groupsRev ? { groupsRev } : {}) })
      forgetRejections(SYNCED.filter(key => key in changes))
      rememberZone(stored)
      apply(stored)
      sending.current = {}
      persist()
    } catch (error) {
      sending.current = {}
      const conflict = 'groups' in changes ? groupConflict(error) : undefined
      const rejected = conflict ? undefined : rejectedKeep(changes, error)
      if (conflict) {
        // The first-sync list is a snapshot, so it has no per-group edit to reapply.
        delete changes.groups
        delete changes.groupBy
        delete changes.groupOf
      }
      const retry = rejected ?? changes
      pending.current = { ...retry, ...('groups' in retry && groupsRev ? { groupsRev } : {}), ...pending.current }
      persist()
      if (conflict) {
        rememberZone(conflict)
        apply(conflict)
      } else if (rejected !== null) {
        if (error instanceof ApiError) console.warn('Preference save rejected:', error.status, error.message)
        await restoreRejected(changes)
      }
    }
    busy.current = false
    if (Object.keys(pending.current).length) timer.current = window.setTimeout(() => flushRef.current(), 2000)
  }, [apply, forgetRejections, persist, rememberZone, restoreRejected])
  const flush = useCallback(() => {
    if (flushing.current || busy.current) return Promise.resolve()
    const done = flushBatch().finally(() => { flushing.current = null })
    flushing.current = done
    return done
  }, [flushBatch])
  useLayoutEffect(() => { flushRef.current = flush }, [flush])

  const pull = useCallback(async () => {
    if (busy.current) return
    if (Object.keys(pending.current).length) { void flush(); return }
    const requestedAtVersion = lastStored.current?.version
    try {
      const stored = await requestStored()
      if (lastStored.current?.version !== requestedAtVersion) return
      // A queued local write can defer the shared prefs, but the server's fallback zone is still usable.
      rememberZone(stored)
      if (busy.current || Object.keys(pending.current).length) return
      const rejected = localRejections.current.keys
      const needsRestore = [...rejected].some(key => !USER_CONTENT.has(key))
      // A device's first sync adds its own choices to the shared copy, so nothing set before sync is lost.
      if (!firstSyncDone()) {
        lastStored.current = stored
        pending.current = stored.version === 0 ? pick(latest.current) : joined(stored.prefs, latest.current)
        for (const key of rejected) delete pending.current[key]
        if ('groups' in pending.current) {
          if (stored.groupsRev) pending.current.groupsRev = stored.groupsRev
          else delete pending.current.groups
        }
        persist()
        if (needsRestore) apply(stored, true)
        try { localStorage.setItem(SYNCED_KEY, '1') } catch { /* private mode: merge again next visit, which is harmless */ }
        void flush()
        return
      }
      if (stored.version !== lastStored.current?.version || needsRestore) apply(stored, true)
    } catch { /* offline: keep this device's copy */ }
  }, [apply, flush, persist, rememberZone])

  useEffect(() => {
    void Promise.resolve().then(pull)
    const visible = () => { if (document.visibilityState === 'visible') void pull() }
    const every = window.setInterval(visible, PULL_MS)
    document.addEventListener('visibilitychange', visible)
    window.addEventListener('focus', visible)
    // An undo of a reorder changed the server copy: read it now (Undo.tsx).
    const pullNow = () => void pull()
    window.addEventListener(PREFS_PULL_EVENT, pullNow)
    return () => { window.clearInterval(every); window.clearTimeout(timer.current); document.removeEventListener('visibilitychange', visible); window.removeEventListener('focus', visible); window.removeEventListener(PREFS_PULL_EVENT, pullNow) }
  }, [pull])

  const update = useCallback((change: (current: Prefs) => Partial<Prefs>) => {
    const current = latest.current
    const next = { ...current, ...change(current) }
    store(next)
    latest.current = next
    for (const key of SYNCED) if (JSON.stringify(next[key]) !== JSON.stringify(current[key])) (pending.current as Record<string, unknown>)[key] = next[key]
    persist()
    window.clearTimeout(timer.current)
    timer.current = window.setTimeout(flush, 400)
    setPrefs(next)
  }, [flush, persist])

  // Keep group operations in order with the preferences they read and write.
  const writeGroups = useCallback(<T>(write: () => Promise<T>) => {
    const done = groupWrites.current.catch(() => {}).then(async () => {
      if (flushing.current) await flushing.current
      busy.current = true
      try {
        return await write()
      } finally {
        busy.current = false
        if (Object.keys(pending.current).length) {
          window.clearTimeout(timer.current)
          timer.current = window.setTimeout(flush, 400)
        }
      }
    })
    groupWrites.current = done
    return done
  }, [flush])

  const saveGroups = useCallback((change: (current: Prefs) => Pick<Partial<Prefs>, 'groups' | 'groupBy'>) => writeGroups(async () => {
    function show(stored: Stored) {
      rememberZone(stored)
      apply(stored)
      return stored
    }
    async function save(stored: Stored, canRebase: boolean): Promise<SessionGroup[]> {
      const groups = stored.prefs.groups ?? DEFAULTS.groups
      const changes = change({ ...latest.current, groups, groupBy: stored.prefs.groupBy ?? DEFAULTS.groupBy })
      if (!Object.keys(changes).length) return groups
      const queued = { ...pending.current }
      try {
        const saved = await requestStored({ changes, ...('groups' in changes ? { groupsRev: stored.groupsRev } : {}) })
        for (const key of ['groups', 'groupBy'] as const) {
          if (key in changes && pending.current[key] === queued[key]) delete pending.current[key]
        }
        if (!('groups' in pending.current)) delete pending.current.groupsRev
        persist()
        forgetRejections(SYNCED.filter(key => key in changes))
        return show(saved).prefs.groups ?? groups
      } catch (error) {
        const conflict = groupConflict(error)
        if (conflict) {
          show(conflict)
          if (canRebase) return save(conflict, false)
        }
        throw error
      }
    }
    return save(show(await requestStored()), true)
  }), [apply, forgetRejections, persist, rememberZone, writeGroups])

  const removeGroup = useCallback<RemoveGroup>((group, members) => writeGroups(async () => {
    const result = await request<RemoveGroupResult>('areas/remove', { group, members })
    if ((result.ok || 'error' in result) && pending.current.groups) {
      pending.current.groups = pending.current.groups.filter(item => item.id !== group)
      persist()
    }
    try {
      const stored = await requestStored()
      rememberZone(stored)
      apply(stored)
    }
    catch (error) { if (result.ok) throw error } // Keep the named failures if the refresh also fails.
    return result
  }), [apply, persist, rememberZone, writeGroups])

  return [prefs, update, saveGroups, removeGroup, rejectedZone] as const
}
