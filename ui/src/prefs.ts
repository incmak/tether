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
export type TabFit = 'squeeze' | 'scroll'
export type RecentMode = 'dropdown' | 'strip'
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
  /** Pane ids in the Recent tabs strip (this device only). */
  recentTabs: string[]
  /** Whether the desktop strip is open (this device only). */
  recentStrip: boolean
  /** How the desktop Recent control opens on this device. */
  recentMode: RecentMode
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
  /** Fit mode for the desktop workspace tabs on this device. */
  tabFit: TabFit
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
  // Unsent text per conversation. Old pane-only entries are recoverable. The newest edit wins; '' means cleared.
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
const DEFAULTS: Prefs = { autoResume: true, pinned: [], sidePins: [], order: [], collapsed: { past: true }, expanded: {}, selected: null, lastPane: {}, recentTabs: [], recentStrip: false, recentMode: 'dropdown', voiceOff: false, fridayActs: true, voiceSound: true, readAloud: false, handsFree: false, agentBubble: true, headerSwipe: true, tabFit: 'squeeze', panelSizes: {}, panelsClosed: {}, liveReplyPreview: true, theme: 'system', scheme: 'claude', textSize: 'default', showPaths: false, tmuxWords: false, sort: 'smart', colors: {}, groups: [], groupOf: {}, groupBy: 'agent', attention: true, waitingOrder: 'oldest', sideMode: 'catchup', activeOnly: false, seen: {}, paneOrder: {}, drafts: {}, archived: {}, archivedTabs: {}, hideHelpers: true, shownHelpers: {}, hosts: [], layout: {}, look: DEFAULT_LOOK, myLook: null, imagePromptTuned: true, mainModel: 'auto', activity: false, activityAgents: false, uiUsage: true }

function keptDrafts(drafts: Record<string, Draft>) {
  const now = Date.now() / 1000
  return Object.fromEntries(Object.entries(drafts).filter(([, draft]) => draft.text || now - draft.at < CLEARED_KEEP))
}

const differs = (a: unknown, b: unknown) => JSON.stringify(a) !== JSON.stringify(b)
function changedKeys(prev: Prefs, next: Prefs): (keyof Prefs)[] {
  const keys = new Set([...Object.keys(prev), ...Object.keys(next)] as (keyof Prefs)[])
  return [...keys].filter(key => differs(prev[key], next[key]))
}

function parseObject(value: string | null): Record<string, unknown> {
  const parsed: unknown = JSON.parse(value ?? '{}')
  return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed as Record<string, unknown> : {}
}

function readStoredObject(key: string) {
  const value = localStorage.getItem(key)
  try { return parseObject(value) } catch { return {} }
}

function normalizePrefs(parsed: Partial<Prefs>): Prefs {
  const prefs = { ...DEFAULTS, ...parsed }
  // Devices that already showed the strip keep it through the upgrade.
  const recentMode = parsed.recentMode === 'strip' || (parsed.recentMode !== 'dropdown' && prefs.recentStrip === true) ? 'strip' : 'dropdown'
  return { ...prefs, recentTabs: Array.isArray(prefs.recentTabs) ? prefs.recentTabs : [],
    tabFit: prefs.tabFit === 'scroll' ? 'scroll' : DEFAULTS.tabFit, recentMode }
}

function readPrefs(): Prefs {
  try { return normalizePrefs(readStoredObject(KEY)) } catch { return DEFAULTS }
}

function load(): Prefs {
  const prefs = readPrefs()
  return { ...prefs, drafts: keptDrafts(prefs.drafts) }
}

function loadForSync(): Prefs {
  let prefs = readPrefs()
  // Drafts used to live in their own key, as plain text per pane.
  try {
    const old = JSON.parse(localStorage.getItem('tether.drafts') ?? 'null') as Record<string, string> | null
    if (old) {
      const at = Date.now() / 1000
      const moved = Object.fromEntries(Object.entries(old).filter(([pane, text]) => text && !prefs.drafts[pane]).map(([pane, text]) => [pane, { text, at }]))
      const next = { ...prefs, drafts: { ...moved, ...prefs.drafts } }
      const saved = store(next, prefs)
      prefs = next
      if (saved) localStorage.removeItem('tether.drafts')
    }
  } catch { /* storage blocked */ }
  return { ...prefs, drafts: keptDrafts(prefs.drafts) }
}

const SYNCED = ['pinned', 'sidePins', 'order', 'paneOrder', 'sort', 'colors', 'groups', 'groupOf', 'groupBy', 'seen', 'collapsed', 'showPaths', 'tmuxWords', 'liveReplyPreview', 'voiceOff', 'fridayActs', 'voiceSound', 'theme', 'scheme', 'drafts', 'archived', 'archivedTabs', 'hideHelpers', 'shownHelpers', 'hosts', 'layout', 'autoResume', 'attention', 'waitingOrder', 'imagePromptTuned', 'mainModel', 'activity', 'activityAgents', 'uiUsage', 'timeZone'] as const
type SharedKey = typeof SYNCED[number]
type Shared = Partial<Pick<Prefs, SharedKey>>
// User text and arrangements stay local after rejection; all other synced keys are settings.
const USER_CONTENT = new Set<SharedKey>(['pinned', 'sidePins', 'order', 'paneOrder', 'groups', 'groupOf', 'drafts', 'hosts', 'layout'])
const PENDING_KEY = 'tmux-chat.prefs.pending'
const REJECTED_KEY = 'tmux-chat.prefs.rejected'

interface Rejections { keys: Set<SharedKey>; zone?: string; unsaved?: Set<SharedKey> }
interface RejectionDelta { add?: SharedKey[]; remove?: SharedKey[]; zone?: string }

function readRejections(): Rejections {
  const raw = localStorage.getItem(REJECTED_KEY)
  let keys = new Set<SharedKey>()
  let zone: string | undefined
  try {
    const stored: unknown = JSON.parse(raw ?? 'null')
    if (Array.isArray(stored)) keys = new Set(SYNCED.filter(key => stored.includes(key)))
    else if (stored && typeof stored === 'object' && 'keys' in stored && Array.isArray(stored.keys)) {
      const savedKeys: unknown[] = stored.keys
      keys = new Set(SYNCED.filter(key => savedKeys.includes(key)))
      if ('zone' in stored && typeof stored.zone === 'string') zone = stored.zone
    }
  } catch { /* keep no rejection markers */ }
  return { keys, zone: keys.has('timeZone') ? zone : undefined }
}

function withUnsavedRejections({ keys, zone }: Rejections, fallback: Rejections): Rejections {
  // A failed write stays in memory while other tabs' markers still come from storage.
  for (const key of fallback.unsaved ?? []) {
    if (fallback.keys.has(key)) keys.add(key)
    else keys.delete(key)
    if (key === 'timeZone') zone = fallback.zone
  }
  return { keys, zone: keys.has('timeZone') ? zone : undefined, unsaved: fallback.unsaved }
}

function loadRejections(fallback: Rejections = { keys: new Set() }): Rejections {
  try { return withUnsavedRejections(readRejections(), fallback) } catch { return fallback }
}

function changeRejections(previous: Rejections, { add = [], remove = [], zone }: RejectionDelta): Rejections {
  const keys = new Set(previous.keys)
  for (const key of remove) keys.delete(key)
  for (const key of add) keys.add(key)
  return { keys, zone: keys.has('timeZone') ? (add.includes('timeZone') ? zone : previous.zone) : undefined }
}

function saveRejections(fallback: Rejections, delta: RejectionDelta): Rejections {
  const { add = [], remove = [] } = delta
  const changed = [...add, ...remove]
  try {
    const stored = readRejections()
    // The next write that works also writes what a blocked write missed.
    const next = changeRejections(withUnsavedRejections(stored, fallback), delta)
    if (add.length || fallback.unsaved?.size || remove.some(key => stored.keys.has(key))) {
      if (next.keys.size) localStorage.setItem(REJECTED_KEY, JSON.stringify({ keys: [...next.keys], zone: next.zone }))
      else localStorage.removeItem(REJECTED_KEY)
    }
    return next
  } catch {
    const previous = loadRejections(fallback)
    return { ...changeRejections(previous, delta), unsaved: new Set([...(previous.unsaved ?? []), ...changed]) }
  }
}

const syncedOnly = (prefs: Record<string, unknown>) =>
  Object.fromEntries(Object.entries(prefs).filter(([key]) => SYNCED.some(synced => synced === key))) as Shared

export function loadPending(): Shared {
  try { return syncedOnly(readStoredObject(PENDING_KEY)) } catch { return {} }
}

// Keys another tab of this browser changed and has not saved: they are newer here than a server copy.
// Drafts are left out because they merge per entry.
function queuedElsewhere(own: Shared): Set<SharedKey> {
  const queued = loadPending()
  return new Set(SYNCED.filter(key => key !== 'drafts' && key in queued && differs(queued[key], own[key])))
}

export function savePending(pending: Shared, before: Shared = {}): Shared {
  const kept = syncedOnly(pending)
  try {
    const stored = syncedOnly(readStoredObject(PENDING_KEY))
    for (const key of SYNCED) {
      if (key in kept) {
        if (!(key in before) || differs(kept[key], before[key])) Object.assign(stored, { [key]: kept[key] })
      } else if (key in before && !differs(stored[key], before[key])) delete stored[key]
    }
    const encoded = JSON.stringify(stored)
    if (encoded === '{}') localStorage.removeItem(PENDING_KEY)
    else localStorage.setItem(PENDING_KEY, encoded)
    return kept
  } catch { return before }
}

interface Stored { prefs: Shared; version: number; zone?: string }

// The server version that a tab of this browser applied last.
const VERSION_KEY = 'tmux-chat.prefs.version'
function appliedVersion(): number | undefined {
  try {
    const version = Number(localStorage.getItem(VERSION_KEY) ?? NaN)
    return Number.isFinite(version) ? version : undefined
  } catch { return undefined }
}
// Another tab applied a newer server copy while this request was out. A lower version with no change meanwhile is a server reset.
function staleReply(stored: Stored, before: number | undefined) {
  const now = appliedVersion()
  return now !== undefined && now !== before && stored.version < now
}

function isPlainObject(value: unknown) {
  return value !== null && typeof value === 'object' && Object.getPrototypeOf(value) === Object.prototype
}

async function requestStored(body?: { changes: Shared }): Promise<Stored> {
  const stored = await request<Stored>('prefs', body)
  if (!isPlainObject(stored) || !isPlainObject(stored.prefs) || !Number.isFinite(stored.version)
    || ('zone' in stored && typeof stored.zone !== 'string')) {
    throw new Error('Invalid preferences response.')
  }
  return stored
}
const PULL_MS = 20000
export const PREFS_PULL_EVENT = 'tether-prefs-pull'
export const PREFS_STORED_EVENT = 'tether-prefs-stored'

// Prune old cleared drafts here too: a merge keeps entries the other copy already dropped.
function mergeDrafts(stored: Record<string, Draft>, incoming: Record<string, Draft>) {
  const merged = { ...stored }
  for (const [id, draft] of Object.entries(incoming)) {
    if (!merged[id] || draft.at > merged[id].at) merged[id] = draft
  }
  return keptDrafts(merged)
}

function store(next: Prefs, prev: Prefs): boolean {
  const changed = changedKeys(prev, next)
  if (!changed.length) return true
  try {
    const stored: Partial<Prefs> = readStoredObject(KEY)
    for (const key of changed) {
      const value = key === 'drafts' ? mergeDrafts(stored.drafts ?? {}, next.drafts) : next[key]
      Object.assign(stored, { [key]: value })
    }
    localStorage.setItem(KEY, JSON.stringify(stored))
  } catch { return false }
  window.dispatchEvent(new Event(PREFS_STORED_EVENT))
  return true
}

function isPrefsStorageEvent(event: StorageEvent) {
  try { return event.key === KEY && event.storageArea === localStorage } catch { return false }
}

export function useStoredPrefs(): Prefs {
  const [prefs, setPrefs] = useState(load)
  useEffect(() => {
    const refresh = () => setPrefs(load())
    const changed = (event: StorageEvent) => { if (isPrefsStorageEvent(event)) refresh() }
    window.addEventListener(PREFS_STORED_EVENT, refresh)
    window.addEventListener('storage', changed)
    return () => {
      window.removeEventListener(PREFS_STORED_EVENT, refresh)
      window.removeEventListener('storage', changed)
    }
  }, [])
  return prefs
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

export function usePrefs() {
  const [prefs, setPrefs] = useState<Prefs>(loadForSync)
  const [serverZone, setServerZone] = useState<{ name?: string; preference?: string }>()
  // Keep rejected content until a later save accepts it. A rejected setting only waits for a server copy.
  const localRejections = useRef(loadRejections())
  const [rejectedZone, setZoneRejection] = useState(() => localRejections.current.zone)
  // The server decides the zone once it answered for this choice. A name this browser cannot format falls back below.
  const confirmedZone = prefs.timeZone === serverZone?.preference && serverZone?.name && canFormat(serverZone.name) ? serverZone.name : undefined
  const effectiveZone = confirmedZone ?? pickZone(prefs.timeZone, serverZone?.name)
  useLayoutEffect(() => { setTetherZone(effectiveZone, !!confirmedZone) }, [confirmedZone, effectiveZone])
  const rememberZone = useCallback((stored: Stored) => {
    setServerZone(current => current?.name === stored.zone && current?.preference === stored.prefs.timeZone
      ? current : { name: stored.zone, preference: stored.prefs.timeZone })
  }, [])
  const latest = useRef(prefs)  // The local copy and pending writes advance together, before React renders.
  const lastStored = useRef<Stored>(undefined)
  const pending = useRef<Shared>(loadPending())  // changed here, not saved yet
  const pendingBaseline = useRef<Shared>({ ...pending.current })
  const busy = useRef(false)
  const sending = useRef<Shared>({})  // sent, no answer yet; kept on disk until the server takes it
  // Rejected content whose marker write failed. It stays queued, so other tabs keep skipping it. This tab does not send it.
  const held = useRef<Shared>({})
  // Keys that another tab wrote while this tab queued or sent them. This tab takes the stored value once its request settles.
  const missed = useRef(new Set<SharedKey>())
  // Keys whose new value storage refused to write here, with the value disk held then (read at the refusal: another tab can
  // store a key before its storage event reaches this tab). While disk still holds it, no other tab stored the key since:
  // the key is still this tab's, no storage event or catch-up replaces it, and the next write that works writes it.
  // Local-only keys count too.
  const unstored = useRef<Partial<Prefs>>({})
  // For each refused marker change (localRejections.unsaved): the value disk held for the key when this tab made it.
  const markedFor = useRef<Shared>({})
  // The value disk holds for a key while no other tab stored it since this tab did.
  const mine = useCallback((key: SharedKey) => key in unstored.current ? unstored.current[key] : latest.current[key], [])

  // A refused write belongs to the value disk held then. Once disk holds another value, another tab stored the key: this
  // tab drops its write, and its marker for the key follows storage again (a marker there belongs to the other tab's value).
  const prune = useCallback(() => {
    const marks = localRejections.current
    if (!marks.unsaved?.size && !Object.keys(unstored.current).length) return
    let disk: Prefs
    try { disk = normalizePrefs(readStoredObject(KEY)) } catch { return }  // storage blocked: keep them
    for (const key of Object.keys(unstored.current) as SharedKey[]) {
      if (differs(disk[key], unstored.current[key])) delete unstored.current[key]
    }
    const dropped = [...marks.unsaved ?? []].filter(key => differs(disk[key], markedFor.current[key]))
    if (!dropped.length) return
    const unsaved = new Set(marks.unsaved)
    for (const key of dropped) {
      unsaved.delete(key)
      delete markedFor.current[key]
      delete held.current[key]
    }
    localRejections.current = loadRejections({ ...changeRejections(marks, { remove: dropped }), unsaved })
  }, [])

  // Every marker write goes through here, so a refused change for a key that another tab stored since is never written.
  const mark = useCallback((delta: RejectionDelta) => {
    prune()
    const next = localRejections.current = saveRejections(localRejections.current, delta)
    if (!next.unsaved?.size) {
      markedFor.current = {}
      return next
    }
    let disk: Prefs | undefined
    try { disk = normalizePrefs(readStoredObject(KEY)) } catch { /* storage blocked: record this tab's own value */ }
    for (const key of [...delta.add ?? [], ...delta.remove ?? []]) {
      if (next.unsaved.has(key)) Object.assign(markedFor.current, { [key]: disk ? disk[key] : mine(key) })
    }
    return next
  }, [mine, prune])

  const persist = useCallback(() => {
    prune()
    // Retry a marker write that failed. Once the marker is stored, its key can leave the queue.
    const marks = localRejections.current.unsaved?.size ? mark({}) : localRejections.current
    for (const key of Object.keys(held.current) as SharedKey[]) {
      if (!(marks.unsaved?.has(key) && marks.keys.has(key))) delete held.current[key]
    }
    pendingBaseline.current = savePending({ ...held.current, ...sending.current, ...pending.current }, pendingBaseline.current)
    // Then write the values a refused prefs write missed (queue first). prune kept only keys no other tab stored since.
    const missing = Object.keys(unstored.current) as SharedKey[]
    if (!missing.length || !store(latest.current, { ...latest.current, ...unstored.current })) return
    let disk: Prefs | undefined
    try { disk = normalizePrefs(readStoredObject(KEY)) } catch { /* storage blocked */ }
    for (const key of missing) {
      delete unstored.current[key]
      // This tab moved disk on, so its refused marker change for the key now belongs to the new value.
      if (key in markedFor.current) Object.assign(markedFor.current, { [key]: disk ? disk[key] : latest.current[key] })
    }
  }, [mark, prune])
  const timer = useRef(0)
  const flushRef = useRef<() => Promise<void>>(async () => {})

  const forgetRejections = useCallback((keys: SharedKey[]) => { if (keys.length) mark({ remove: keys }) }, [mark])

  // No other tab stored the key since this tab did: disk holds this tab's value (or, after a refused write, the value it
  // held then). A server reply acts only on owned keys. Drafts merge per entry, so they always count. Blocked storage counts too.
  const owns = useCallback((key: SharedKey) => {
    if (key === 'drafts') return true
    try { return !differs(normalizePrefs(readStoredObject(KEY))[key], mine(key)) } catch { return true }
  }, [mine])

  // Take the stored value of each key another tab wrote while this tab queued or sent it.
  const catchUp = useCallback(() => {
    const keys = [...missed.current].filter(key => !(key in pending.current) && !(key in sending.current))
    if (!keys.length) return
    let stored: Prefs
    try { stored = normalizePrefs(readStoredObject(KEY)) } catch { return }  // storage blocked: the next pull tries again
    for (const key of keys) missed.current.delete(key)
    const current = latest.current
    // Take only keys this tab does not own: while disk holds what it held at this tab's refused write, the key stays this tab's.
    const adopted = Object.fromEntries(keys.filter(key => differs(stored[key], mine(key)) && differs(stored[key], current[key]))
      .map(key => [key, stored[key]]))
    if (!Object.keys(adopted).length) return
    latest.current = { ...current, ...adopted }
    setPrefs(latest.current)
  }, [mine])

  const mergeLocal = useCallback((incoming: Shared) => {
    const keys = SYNCED.filter(key => key in incoming)
    if (!keys.length) return
    const current = latest.current
    const next = { ...current, ...incoming }
    // Disk can hold an older server value for a key this tab already has, such as another tab's revert of a rejected
    // setting. Each incoming key is free (not queued, not marked), so write it where disk differs, not only where memory does.
    let disk: Partial<Prefs> = current
    let read = false
    try {
      disk = normalizePrefs(readStoredObject(KEY))
      read = true
    } catch { /* storage blocked: compare with memory */ }
    const stored = store(next, { ...next, ...Object.fromEntries(keys.map(key => [key, disk[key]])) })
    for (const key of keys) {
      if (stored && read) delete unstored.current[key]
      // A refused write records what disk holds (memory when storage is unreadable), for each key it tried to write.
      else if (!stored && differs(next[key], disk[key]) && !(key in unstored.current)) {
        Object.assign(unstored.current, { [key]: disk[key] })
      }
    }
    if (!keys.some(key => differs(next[key], current[key]))) return
    latest.current = next
    setPrefs(next)
  }, [])

  const apply = useCallback((stored: Stored, fromPull = false) => {
    lastStored.current = stored
    try { localStorage.setItem(VERSION_KEY, String(stored.version)) } catch { /* storage blocked */ }
    prune()
    localRejections.current = loadRejections(localRejections.current)
    const rejected = localRejections.current.keys
    // A key another tab has not saved yet keeps its local value. That tab's save or rejection marker settles it.
    const queued = queuedElsewhere({ ...sending.current, ...pending.current })
    const waits = (key: SharedKey) => key in pending.current || queued.has(key)
    const restoredKeys = fromPull ? [...rejected].filter(key => !USER_CONTENT.has(key) && !waits(key)) : []
    const incoming = Object.fromEntries(SYNCED.flatMap(key => {
      if (waits(key)) return []
      if (rejected.has(key)) {
        return restoredKeys.includes(key) ? [[key, stored.prefs[key] ?? DEFAULTS[key]]] : []
      }
      // A missing time zone override means the server uses its default.
      return key === 'timeZone' || key in stored.prefs ? [[key, stored.prefs[key]]] : []
    })) as Shared
    forgetRejections(restoredKeys)
    // Keep the newer copy of each draft. A local edit the server has not seen (say, a reload right after typing) goes back up.
    if (incoming.drafts) {
      const local = keptDrafts(latest.current.drafts)
      const merged = { ...incoming.drafts }
      const newer = Object.entries(local).filter(([pane, draft]) =>
        draft.at > (incoming.drafts?.[pane]?.at ?? 0) && (draft.text || pane in incoming.drafts!))
      for (const [pane, draft] of newer) merged[pane] = draft
      // An entry that another tab has queued goes up with that tab's save.
      const queuedDrafts = loadPending().drafts ?? {}
      if (newer.some(([pane, draft]) => queuedDrafts[pane]?.at !== draft.at)) { pending.current.drafts = merged; persist(); window.clearTimeout(timer.current); timer.current = window.setTimeout(() => void flushRef.current(), 400) }
      incoming.drafts = merged
    }
    mergeLocal(incoming)
  }, [forgetRejections, mergeLocal, persist, prune])

  const restoreRejected = useCallback(async (changes: Shared) => {
    // A key another tab stored after this tab sent it is that tab's newer value: no marker, no revert, no zone notice.
    const keys = SYNCED.filter(key => key in changes && !(key in pending.current) && owns(key))
    // The cached copy is the server copy only while no tab of this browser applied another one since. Else ask the server.
    const now = appliedVersion()
    const stored = lastStored.current && (now === undefined || now === lastStored.current.version) ? lastStored.current : undefined
    const settings = keys.filter(key => !USER_CONTENT.has(key))
    const keepLocal = stored ? keys.filter(key => USER_CONTENT.has(key)) : keys
    if (keepLocal.length) mark({ add: keepLocal, zone: changes.timeZone })
    if (settings.includes('timeZone') && changes.timeZone) setZoneRejection(changes.timeZone)
    if (!settings.length) return
    if (stored) {
      mergeLocal(Object.fromEntries(settings.map(key => [key, stored.prefs[key] ?? DEFAULTS[key]])))
      forgetRejections(settings)
      return
    }
    const before = appliedVersion()
    try {
      const serverCopy = await requestStored()
      if (staleReply(serverCopy, before)) return  // the markers stay; the next pull restores
      rememberZone(serverCopy)
      apply(serverCopy, true)
    } catch { /* offline: keep this device's copy until the next successful pull */ }
  }, [apply, forgetRejections, mark, mergeLocal, owns, rememberZone])

  const flush = useCallback(async function flush() {
    if (busy.current || !Object.keys(pending.current).length) return
    busy.current = true
    const changes = pending.current
    pending.current = {}
    sending.current = changes
    if ('timeZone' in changes) {
      forgetRejections(['timeZone'])
      setZoneRejection(undefined)
    }
    if (changes.drafts) changes.drafts = keptDrafts(changes.drafts)
    const before = appliedVersion()
    try {
      const stored = await requestStored({ changes })
      // A marker on a key that another tab stored since belongs to that tab's newer value.
      forgetRejections(SYNCED.filter(key => key in changes && owns(key)))
      // A stale copy only settles this tab's queue. lastStored stays behind, so the next pull applies the newer copy.
      if (!staleReply(stored, before)) {
        rememberZone(stored)
        apply(stored)
      }
      sending.current = {}
      persist()
    } catch (error) {
      sending.current = {}
      const rejected = rejectedKeep(changes, error)
      pending.current = { ...(rejected ?? changes), ...pending.current }
      if (rejected !== null && error instanceof ApiError) console.warn('Preference save rejected:', error.status, error.message)
      // Mark a rejected key before it leaves the shared queue, so another tab always sees one of the two.
      const restoring = rejected !== null ? restoreRejected(changes) : undefined
      // Content whose marker storage refused stays queued instead.
      const marks = localRejections.current
      for (const key of SYNCED) {
        if (key in changes && !(key in pending.current) && USER_CONTENT.has(key) && marks.unsaved?.has(key) && marks.keys.has(key)) {
          Object.assign(held.current, { [key]: changes[key] })
        }
      }
      persist()
      await restoring
    }
    catchUp()
    busy.current = false
    if (Object.keys(pending.current).length) timer.current = window.setTimeout(flush, 2000)
  }, [apply, catchUp, forgetRejections, owns, persist, rememberZone, restoreRejected])
  useLayoutEffect(() => { flushRef.current = flush }, [flush])

  const pull = useCallback(async () => {
    if (localRejections.current.unsaved?.size || Object.keys(unstored.current).length) persist()
    if (busy.current) return
    if (Object.keys(pending.current).length) { void flush(); return }
    catchUp()  // a catch-up that could not read storage runs again here
    const requestedAtVersion = lastStored.current?.version
    const before = appliedVersion()
    try {
      const stored = await requestStored()
      if (lastStored.current?.version !== requestedAtVersion || staleReply(stored, before)) return
      // A queued local write can defer the shared prefs, but the server's fallback zone is still usable.
      rememberZone(stored)
      if (busy.current || Object.keys(pending.current).length) return
      prune()
      localRejections.current = loadRejections(localRejections.current)
      const rejected = localRejections.current.keys
      const needsRestore = [...rejected].some(key => !USER_CONTENT.has(key))
      // A device's first sync adds its own choices to the shared copy, so nothing set before sync is lost.
      if (!firstSyncDone()) {
        lastStored.current = stored
        pending.current = stored.version === 0 ? pick(latest.current) : joined(stored.prefs, latest.current)
        for (const key of rejected) delete pending.current[key]
        persist()
        if (needsRestore) apply(stored, true)
        try { localStorage.setItem(SYNCED_KEY, '1') } catch { /* private mode: merge again next visit, which is harmless */ }
        void flush()
        return
      }
      if (stored.version !== lastStored.current?.version || needsRestore) apply(stored, true)
    } catch { /* offline: keep this device's copy */ }
  }, [apply, catchUp, flush, persist, prune, rememberZone])

  useEffect(() => {
    void pull()
    const visible = () => { if (document.visibilityState === 'visible') void pull() }
    const every = window.setInterval(visible, PULL_MS)
    document.addEventListener('visibilitychange', visible)
    window.addEventListener('focus', visible)
    const adopt = (event: StorageEvent) => {
      if (!isPrefsStorageEvent(event)) return
      // Storage may have moved on since this event was queued (this tab or
      // another wrote after it): take what it holds now, not event.newValue.
      let stored: string | null
      try { stored = localStorage.getItem(KEY) } catch { stored = event.newValue }
      if (stored === null) return
      let from: Prefs, to: Prefs
      try {
        from = normalizePrefs(parseObject(event.oldValue))
        to = normalizePrefs(parseObject(stored))
      } catch { return }
      const current = latest.current
      const adopted: Partial<Prefs> = {}
      for (const key of changedKeys(from, to)) {
        // Keep this chat open and let this tab's own writes finish.
        if (key === 'selected') continue
        // Disk still holds what it held when this tab's write was refused: the event reports a write before this tab's.
        if (key !== 'drafts' && key in unstored.current && !differs(to[key], unstored.current[key])) continue
        if (key !== 'drafts' && (key in pending.current || key in sending.current)) {
          missed.current.add(key as SharedKey)
          continue
        }
        const value = key === 'drafts' ? mergeDrafts(current.drafts, to.drafts) : to[key]
        if (differs(current[key], value)) Object.assign(adopted, { [key]: value })
      }
      if (!Object.keys(adopted).length) return
      const next = { ...current, ...adopted }
      latest.current = next
      setPrefs(next)
    }
    window.addEventListener('storage', adopt)
    // An undo of a reorder changed the server copy: read it now (Undo.tsx).
    const pullNow = () => void pull()
    window.addEventListener(PREFS_PULL_EVENT, pullNow)
    return () => {
      window.clearInterval(every)
      window.clearTimeout(timer.current)
      document.removeEventListener('visibilitychange', visible)
      window.removeEventListener('focus', visible)
      window.removeEventListener('storage', adopt)
      window.removeEventListener(PREFS_PULL_EVENT, pullNow)
    }
  }, [pull])

  const update = useCallback((change: (current: Prefs) => Partial<Prefs>) => {
    const current = latest.current
    const next = { ...current, ...change(current) }
    for (const key of SYNCED) if (differs(next[key], current[key])) Object.assign(pending.current, { [key]: next[key] })
    latest.current = next
    persist()  // queue first, so another tab never finds the change stored and not queued
    const stored = store(next, current)
    // A refused write records what disk holds now, not memory: another tab may have stored the key before its event came.
    let disk: Partial<Prefs> = current
    if (!stored) try { disk = normalizePrefs(readStoredObject(KEY)) } catch { /* storage blocked: record this tab's own value */ }
    for (const key of changedKeys(current, next)) {
      if (stored) delete unstored.current[key]
      else if (!(key in unstored.current)) Object.assign(unstored.current, { [key]: disk[key] })
    }
    window.clearTimeout(timer.current)
    timer.current = window.setTimeout(flush, 400)
    setPrefs(next)
  }, [flush, persist])
  return [prefs, update, rejectedZone] as const
}
