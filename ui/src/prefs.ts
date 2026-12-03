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

type PrefKey = keyof Prefs
type Stamps = Partial<Record<PrefKey, number>>
interface PrefsDisk { prefs: Prefs; stamps: Stamps }
interface Claim { at: number; seen: Prefs[PrefKey]; seenAt: number }
type Claims = Partial<Record<PrefKey, Claim>>

function normalizePrefs(parsed: Partial<Prefs>): Prefs {
  const prefs = { ...DEFAULTS, ...parsed } as Prefs & { _at?: unknown }
  delete prefs._at
  // Devices that already showed the strip keep it through the upgrade.
  const recentMode = parsed.recentMode === 'strip' || (parsed.recentMode !== 'dropdown' && prefs.recentStrip === true) ? 'strip' : 'dropdown'
  return { ...prefs, recentTabs: Array.isArray(prefs.recentTabs) ? prefs.recentTabs : [],
    tabFit: prefs.tabFit === 'scroll' ? 'scroll' : DEFAULTS.tabFit, recentMode }
}

function readStamps(raw: Record<string, unknown>): Stamps {
  const stamps = raw._at
  if (!stamps || typeof stamps !== 'object' || Array.isArray(stamps)) return {}
  return Object.fromEntries(Object.entries(stamps).filter(([, at]) => typeof at === 'number' && Number.isFinite(at)))
}

function prefsDisk(raw: Record<string, unknown>): PrefsDisk {
  return { prefs: normalizePrefs(raw), stamps: readStamps(raw) }
}

function readDisk(): PrefsDisk | undefined {
  try { return prefsDisk(readStoredObject(KEY)) } catch { return undefined }
}

const largestStamp = (stamps: Stamps) => Math.max(0, ...Object.values(stamps))
const freshStamp = (largest: number) => Math.max(Date.now(), 1 + largest)

function diskClaim(key: PrefKey, disk: PrefsDisk): Claim {
  const at = disk.stamps[key] ?? 0
  return { at, seen: disk.prefs[key], seenAt: at }
}

function replaced(key: PrefKey, diskValue: Prefs[PrefKey], diskStamp: number, claim: Claim) {
  if (key === 'drafts') return false
  return diskStamp > claim.seenAt ? diskStamp >= claim.at : differs(diskValue, claim.seen)
}

function readPrefs(): Prefs {
  try { return normalizePrefs(readStoredObject(KEY)) } catch { return DEFAULTS }
}

function load(): Prefs {
  const prefs = readPrefs()
  return { ...prefs, drafts: keptDrafts(prefs.drafts) }
}

function loadForSync(): PrefsDisk {
  let { prefs, stamps } = readDisk() ?? { prefs: DEFAULTS, stamps: {} }
  // Drafts used to live in their own key, as plain text per pane.
  try {
    const old = JSON.parse(localStorage.getItem('tether.drafts') ?? 'null') as Record<string, string> | null
    if (old) {
      const at = Date.now() / 1000
      const moved = Object.fromEntries(Object.entries(old).filter(([pane, text]) => text && !prefs.drafts[pane]).map(([pane, text]) => [pane, { text, at }]))
      const next = { ...prefs, drafts: { ...moved, ...prefs.drafts } }
      const saved = Object.keys(moved).length ? store(next, {
        drafts: { ...diskClaim('drafts', { prefs, stamps }), at: freshStamp(largestStamp(stamps)) },
      })?.disk : { prefs, stamps }
      prefs = saved?.prefs ?? next
      if (saved) {
        stamps = saved.stamps
        localStorage.removeItem('tether.drafts')
      }
    }
  } catch { /* storage blocked */ }
  return { prefs: { ...prefs, drafts: keptDrafts(prefs.drafts) }, stamps }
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
  try {
    const stored = syncedOnly(readStoredObject(PENDING_KEY))
    return writePending(stored, pending, before)
  } catch { return before }
}

function writePending(stored: Shared, pending: Shared, before: Shared, unqueued?: ReadonlySet<SharedKey>): Shared {
  const kept = syncedOnly(pending)
  for (const key of SYNCED) {
    if (key in kept) {
      if (unqueued?.has(key) || !(key in before) || differs(kept[key], before[key])) {
        Object.assign(stored, { [key]: kept[key] })
      }
    } else if (key in before && !differs(stored[key], before[key])) delete stored[key]
  }
  const encoded = JSON.stringify(stored)
  if (encoded === '{}') localStorage.removeItem(PENDING_KEY)
  else localStorage.setItem(PENDING_KEY, encoded)
  return kept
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

function store(next: Prefs, claims: Claims): { disk: PrefsDisk; written: PrefKey[]; refused: PrefKey[] } | undefined {
  const written: PrefKey[] = []
  const refused: PrefKey[] = []
  let disk: PrefsDisk
  try {
    const stored: Partial<Prefs> & { _at?: Stamps } = readStoredObject(KEY)
    disk = prefsDisk(stored)
    for (const key of Object.keys(claims) as PrefKey[]) {
      const claim = claims[key]!
      if (replaced(key, disk.prefs[key], disk.stamps[key] ?? 0, claim)) refused.push(key)
      else written.push(key)
    }
    if (!written.length) return { disk, written, refused }
    for (const key of written) {
      const value = key === 'drafts' ? mergeDrafts(stored.drafts ?? {}, next.drafts) : next[key]
      Object.assign(stored, { [key]: value })
      const { at } = claims[key]!
      disk.stamps[key] = key === 'drafts' ? Math.max(disk.stamps[key] ?? 0, at) : at
    }
    stored._at = disk.stamps
    localStorage.setItem(KEY, JSON.stringify(stored))
    disk = { prefs: normalizePrefs(stored), stamps: stored._at }
  } catch { return undefined }
  window.dispatchEvent(new Event(PREFS_STORED_EVENT))
  return { disk, written, refused }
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
const firstSyncDone = (fallback = false) => { try { return localStorage.getItem(SYNCED_KEY) === '1' } catch { return fallback } }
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
  const [initial] = useState(loadForSync)
  const [prefs, setPrefs] = useState(initial.prefs)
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
  const pending = useRef<Shared>(loadPending())  // unsent changes
  const pendingBaseline = useRef<Shared>({ ...pending.current })
  const unqueued = useRef(new Set<SharedKey>())
  const busy = useRef(false)
  const sending = useRef<Shared>({})  // sent, no answer yet; kept on disk until the server takes it
  // Rejected content whose marker write failed. It stays queued, so other tabs keep skipping it. This tab does not send it.
  const held = useRef<Shared>({})
  // Take missed keys after requests settle. True means a refused claim already lost.
  const missed = useRef(new Map<PrefKey, boolean>())
  const synced = useRef(firstSyncDone())
  const unstored = useRef<Claims>({})
  const droppedInUpdate = useRef<Set<PrefKey> | undefined>(undefined)
  const markedFor = useRef<Claims>({})
  const lastKnown = useRef<Claims>({})
  const largest = useRef(largestStamp(initial.stamps))
  const ownClaim = useCallback((key: PrefKey) =>
    unstored.current[key] ?? lastKnown.current[key] ?? diskClaim(key, initial), [initial])

  const observe = useCallback((disk: PrefsDisk) => {
    largest.current = Math.max(largest.current, largestStamp(disk.stamps))
    return disk
  }, [])
  const readLatestDisk = useCallback(() => {
    const disk = readDisk()
    return disk && observe(disk)
  }, [observe])

  const dropClaim = useCallback((key: PrefKey) => {
    delete unstored.current[key]
    delete pending.current[key as SharedKey]
    unqueued.current.delete(key as SharedKey)
    droppedInUpdate.current?.add(key)
    if (key !== 'selected') missed.current.set(key, true)
  }, [])

  const prune = useCallback((checkPending = false) => {
    const marks = localRejections.current
    const keys = new Set((Object.keys(unstored.current) as PrefKey[])
      .filter(key => checkPending || !(key in pending.current)))
    if (checkPending) {
      for (const key of SYNCED) {
        if (key !== 'drafts' && key in pending.current) keys.add(key)
      }
    }
    if (!keys.size && (checkPending || !marks.unsaved?.size)) return
    const disk = readLatestDisk()
    if (!disk) return
    for (const key of keys) {
      if (replaced(key, disk.prefs[key], disk.stamps[key] ?? 0, ownClaim(key))) {
        dropClaim(key)
      }
    }
    if (checkPending) return  // Marker retry runs before the queue read.
    const dropped = [...marks.unsaved ?? []].filter(key => {
      const claim = markedFor.current[key]
      return claim && replaced(key, disk.prefs[key], disk.stamps[key] ?? 0, claim)
    })
    if (!dropped.length) return
    const unsaved = new Set(marks.unsaved)
    for (const key of dropped) {
      unsaved.delete(key)
      delete markedFor.current[key]
      delete held.current[key]
    }
    localRejections.current = loadRejections({ ...changeRejections(marks, { remove: dropped }), unsaved })
  }, [dropClaim, ownClaim, readLatestDisk])

  const saveQueue = useCallback(() => {
    try {
      const stored = syncedOnly(readStoredObject(PENDING_KEY))
      prune(true)
      const kept = writePending(stored, { ...held.current, ...sending.current, ...pending.current },
        pendingBaseline.current, unqueued.current)
      pendingBaseline.current = kept
      for (const key of SYNCED) if (key in kept) unqueued.current.delete(key)
    } catch { /* keep the baseline and marks for the retry */ }
  }, [prune])

  const write = useCallback((next: Prefs, claims: Claims) => {
    if (!Object.keys(claims).length) return
    const result = store(next, claims)
    if (!result) return
    observe(result.disk)
    for (const key of result.written) {
      delete unstored.current[key]
      missed.current.delete(key)
      const claim = lastKnown.current[key] = diskClaim(key, result.disk)
      // A refused marker follows the prefs write to disk.
      if (markedFor.current[key]) markedFor.current[key] = claim
    }
    let droppedPending = false
    for (const key of result.refused) {
      droppedPending ||= key in pending.current
      dropClaim(key)
    }
    if (droppedPending) saveQueue()
    return result
  }, [dropClaim, observe, saveQueue])

  // Every marker write goes through here, so a refused change for a key that another tab stored since is never written.
  const mark = useCallback((delta: RejectionDelta) => {
    prune()
    const next = localRejections.current = saveRejections(localRejections.current, delta)
    if (!next.unsaved?.size) {
      markedFor.current = {}
      return next
    }
    for (const key of [...delta.add ?? [], ...delta.remove ?? []]) {
      if (next.unsaved.has(key)) markedFor.current[key] = ownClaim(key)
    }
    return next
  }, [ownClaim, prune])

  const queued = useCallback((pref: PrefKey) => {
    const key = pref as SharedKey
    const waiting = key in pending.current ? pending.current : key in sending.current ? sending.current : held.current
    return !(key in waiting) || (!unqueued.current.has(key) &&
      key in pendingBaseline.current && !differs(waiting[key], pendingBaseline.current[key]))
  }, [])

  const persist = useCallback(() => {
    // Retry a marker write that failed. Once the marker is stored, its key can leave the queue.
    const marks = localRejections.current.unsaved?.size ? mark({}) : localRejections.current
    for (const key of Object.keys(held.current) as SharedKey[]) {
      if (!(marks.unsaved?.has(key) && marks.keys.has(key))) delete held.current[key]
    }
    saveQueue()
    const missing = (Object.keys(unstored.current) as PrefKey[]).filter(queued)
    const result = write(latest.current, Object.fromEntries(missing.map(key => [key, unstored.current[key]])))
    if (!result && missing.length > 1) {
      // A write that exceeds quota must leave room for the smaller edits to land.
      for (const key of missing) {
        const claim = unstored.current[key]
        if (claim && queued(key)) write(latest.current, { [key]: claim })
      }
    }
  }, [mark, queued, saveQueue, write])
  const timer = useRef(0)
  const flushRef = useRef<() => Promise<void>>(async () => {})

  const forgetRejections = useCallback((keys: SharedKey[]) => { if (keys.length) mark({ remove: keys }) }, [mark])

  // A reply can change a marker only while this tab still owns the key.
  const owns = useCallback((key: SharedKey) => {
    if (key === 'drafts') return true
    const disk = readLatestDisk()
    return !disk || !replaced(key, disk.prefs[key], disk.stamps[key] ?? 0, ownClaim(key))
  }, [ownClaim, readLatestDisk])

  // Take missed choices after their requests settle, and merge any drafts on disk.
  const catchUp = useCallback(() => {
    const keys = [...missed.current].filter(([key]) => !(key in pending.current) && !(key in sending.current))
    const disk = readLatestDisk()
    if (!disk) return
    const current = latest.current
    const next = { ...current, drafts: mergeDrafts(current.drafts, disk.prefs.drafts) }
    lastKnown.current.drafts = diskClaim('drafts', disk)
    for (const [key, superseded] of keys) {
      missed.current.delete(key)
      const adopt = superseded && !unstored.current[key]
      if (!adopt && !replaced(key, disk.prefs[key], disk.stamps[key] ?? 0, ownClaim(key))) continue
      delete unstored.current[key]
      lastKnown.current[key] = diskClaim(key, disk)
      Object.assign(next, { [key]: disk.prefs[key] })
    }
    if (changedKeys(current, next).length) {
      latest.current = next
      setPrefs(next)
    }
  }, [ownClaim, readLatestDisk])

  const mergeLocal = useCallback((incoming: Shared) => {
    const current = latest.current
    const next = { ...current, ...incoming }
    const disk = readLatestDisk()
    const baseline = disk?.prefs ?? current
    next.drafts = mergeDrafts(baseline.drafts, mergeDrafts(next.drafts, current.drafts))
    const keys = SYNCED.filter(key => key in incoming && differs(next[key], baseline[key]))
    const changes: Claims = {}
    const claims: Claims = {}
    let fresh: number | undefined
    for (const key of keys) {
      const claim = unstored.current[key]
      const seenAt = disk ? disk.stamps[key] ?? 0 : ownClaim(key).seenAt
      const seen = disk ? baseline[key] : current[key]
      const previous = claim && (!disk || !replaced(key, seen, seenAt, claim)) ? claim : undefined
      const retry = !differs(next[key], current[key]) ? previous : undefined
      const at = retry?.at ?? (fresh ??= largest.current = freshStamp(largest.current))
      claims[key] = retry ?? (!disk && previous ? { ...previous, at } : { at, seen, seenAt })
      if (queued(key)) changes[key] = claims[key]
    }
    const stored = write(next, changes)
    for (const key of keys) {
      if (!stored || !(key in changes)) unstored.current[key] = claims[key]
    }
    if (disk) {
      for (const key of SYNCED) {
        if ((key in incoming || key === 'drafts') && !differs(next[key], baseline[key]) && !unstored.current[key]) {
          lastKnown.current[key] = diskClaim(key, disk)
        }
      }
    }
    if (stored) {
      for (const key of stored.refused) {
        Object.assign(next, { [key]: stored.disk.prefs[key] })
        lastKnown.current[key] = diskClaim(key, stored.disk)
        missed.current.delete(key)
      }
    }
    if (!changedKeys(current, next).length) return
    latest.current = next
    setPrefs(next)
  }, [ownClaim, queued, readLatestDisk, write])

  const apply = useCallback((stored: Stored, fromPull = false) => {
    lastStored.current = stored
    try { localStorage.setItem(VERSION_KEY, String(stored.version)) } catch { /* storage blocked */ }
    prune()
    localRejections.current = loadRejections(localRejections.current)
    const serverDrafts = stored.prefs.drafts
    if (localRejections.current.keys.has('drafts') && !('drafts' in pending.current) && serverDrafts &&
      Object.entries(latest.current.drafts).every(([id, draft]) => {
        const remote = serverDrafts[id]
        return remote && (remote.at > draft.at || !differs(remote, draft))
      })) {
      forgetRejections(['drafts'])
    }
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
      if (newer.some(([pane, draft]) => queuedDrafts[pane]?.at !== draft.at)) {
        pending.current.drafts = merged
        unqueued.current.add('drafts')
        persist()
        window.clearTimeout(timer.current)
        timer.current = window.setTimeout(() => void flushRef.current(), 400)
      }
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
    if (busy.current) return
    persist()
    if (!Object.keys(pending.current).length) { catchUp(); return }
    const keys = SYNCED.filter(key => key in pending.current && queued(key))
    if (!keys.length) {
      timer.current = window.setTimeout(flush, 2000)
      return
    }
    const changes: Shared = {}
    for (const key of keys) {
      Object.assign(changes, { [key]: pending.current[key] })
      delete pending.current[key]
    }
    busy.current = true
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
  }, [apply, catchUp, forgetRejections, owns, persist, queued, rememberZone, restoreRejected])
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
      synced.current = firstSyncDone(synced.current)
      if (!synced.current) {
        lastStored.current = stored
        pending.current = stored.version === 0 ? pick(latest.current) : joined(stored.prefs, latest.current)
        for (const key of rejected) delete pending.current[key]
        for (const key of SYNCED) if (key in pending.current) unqueued.current.add(key)
        persist()
        if (needsRestore) apply(stored, true)
        try {
          localStorage.setItem(SYNCED_KEY, '1')
          synced.current = true
        } catch { /* private mode */ }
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
      let verified = true
      try { stored = localStorage.getItem(KEY) } catch { stored = event.newValue; verified = false }
      if (stored === null) return
      let from: PrefsDisk, to: PrefsDisk
      try {
        from = observe(prefsDisk(parseObject(event.oldValue)))
        to = observe(prefsDisk(parseObject(stored)))
      } catch { return }
      const current = latest.current
      const adopted: Partial<Prefs> = {}
      const stamped = new Set(Object.keys({ ...from.stamps, ...to.stamps }) as PrefKey[])
      const keys = new Set([
        ...changedKeys(from.prefs, to.prefs),
        ...[...stamped].filter(key => (from.stamps[key] ?? 0) !== (to.stamps[key] ?? 0)),
        ...Object.keys(unstored.current) as PrefKey[],
      ])
      let droppedPending = false
      for (const key of keys) {
        const pendingKey = key in pending.current
        const waits = pendingKey || key in sending.current
        const claim = pendingKey ? ownClaim(key) : unstored.current[key]
        if (key !== 'drafts' && claim) {
          if (!verified || !replaced(key, to.prefs[key], to.stamps[key] ?? 0, claim)) continue
          droppedPending ||= pendingKey
          dropClaim(key)
        }
        // Keep this chat open and let pending requests finish.
        if (key === 'selected') continue
        if (key !== 'drafts' && waits) {
          if (!missed.current.has(key)) missed.current.set(key, false)
          continue
        }
        missed.current.delete(key)
        lastKnown.current[key] = diskClaim(key, to)
        const value = key === 'drafts' ? mergeDrafts(current.drafts, to.prefs.drafts) : to.prefs[key]
        if (differs(current[key], value)) Object.assign(adopted, { [key]: value })
      }
      if (droppedPending) saveQueue()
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
  }, [dropClaim, observe, ownClaim, pull, saveQueue])

  const update = useCallback((change: (current: Prefs) => Partial<Prefs>) => {
    const current = latest.current
    const next = { ...current, ...change(current) }
    const keys = changedKeys(current, next)
    const disk = keys.length ? readLatestDisk() : undefined
    const at = keys.length ? largest.current = freshStamp(largest.current) : 0
    for (const key of keys) {
      const before = unstored.current[key]
      unstored.current[key] = disk ? { ...diskClaim(key, disk), at }
        : before ? { ...before, at } : { at, seen: current[key], seenAt: ownClaim(key).seenAt }
    }
    for (const key of SYNCED) {
      if (!differs(next[key], current[key])) continue
      Object.assign(pending.current, { [key]: next[key] })
      unqueued.current.add(key)
    }
    latest.current = next
    const dropped = droppedInUpdate.current = new Set<PrefKey>()
    persist()
    droppedInUpdate.current = undefined
    if (dropped.size) {
      const stored = readLatestDisk()
      if (stored) {
        for (const key of keys) {
          if (key === 'selected' || !dropped.has(key)) continue
          Object.assign(next, { [key]: stored.prefs[key] })
          lastKnown.current[key] = diskClaim(key, stored)
          missed.current.delete(key)
        }
      }
    }
    window.clearTimeout(timer.current)
    timer.current = window.setTimeout(flush, 400)
    setPrefs(latest.current)
  }, [flush, ownClaim, persist, readLatestDisk])
  return [prefs, update, rejectedZone] as const
}
