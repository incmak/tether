import { useEffect, useLayoutEffect, useState } from 'react'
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
      if (!sameStored(key, next[key], claim.at, disk) && replaced(key, disk.prefs[key], disk.stamps[key] ?? 0, claim)) refused.push(key)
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

const QUEUE_PREFIX = 'tmux-chat.prefs.queue.'
const LOCK_WAIT_MS = 5_000
const STALE_MS = 24 * 60 * 60 * 1000
const OLD_DRAFTS = 'tether.drafts'

interface Entry extends Claim {
  value: Prefs[PrefKey]
  state: 'queued' | 'rejected'
}
type Entries = Partial<Record<PrefKey, Entry>>
interface QueueRecord {
  tab: string
  w: number
  closed: boolean
  entries: Entries
}
interface RecordCopy extends QueueRecord { key: string; text: string }
interface QueueView {
  disk: PrefsDisk
  records: RecordCopy[]
  largest: number
}

const prefKeys = (obj: object) => Object.keys(obj) as PrefKey[]
const isShared = (key: PrefKey): key is SharedKey => SYNCED.some(shared => shared === key)
const isPrefKey = (key: string): key is PrefKey => Object.prototype.hasOwnProperty.call(DEFAULTS, key) || key === 'timeZone'
const isDead = (record: RecordCopy) => record.closed || Date.now() - record.w > STALE_MS
const entryValues = (entries: Entries) => Object.fromEntries(prefKeys(entries).map(key => [key, entries[key]!.value]))
const sameEntry = (a: Entry | undefined, b: Entry) => a?.at === b.at && !differs(a.value, b.value)
const draftValues = (value: Prefs[PrefKey]) => value as Prefs['drafts']
const coversDrafts = (cover: Prefs['drafts'], drafts: Prefs['drafts']) =>
  Object.entries(keptDrafts(drafts)).every(([id, draft]) => cover[id] && cover[id].at >= draft.at)

function sameStored(key: PrefKey, value: Prefs[PrefKey], at: number, disk: PrefsDisk) {
  return at === (disk.stamps[key] ?? 0) && !differs(value, disk.prefs[key])
}

function validDrafts(value: unknown) {
  return value !== null && typeof value === 'object' && !Array.isArray(value) &&
    Object.values(value).every(draft => draft && typeof draft.text === 'string' && Number.isFinite(draft.at))
}

function readRecord(key: string, disk: PrefsDisk): RecordCopy | undefined {
  try {
    const text = localStorage.getItem(key)
    if (text === null) return
    const raw = parseObject(text)
    if (key === PENDING_KEY) {
      const entries = Object.fromEntries(Object.entries(syncedOnly(raw)).filter(([key, value]) => key !== 'drafts' || validDrafts(value)).map(([key, value]) =>
        [key, { ...diskClaim(key as SharedKey, disk), at: 0, value, state: 'queued' }]))
      return { key, text, tab: '', w: 0, closed: true, entries }
    }
    if (raw.tab !== key.slice(QUEUE_PREFIX.length) || typeof raw.w !== 'number' ||
      typeof raw.closed !== 'boolean' || !raw.entries || typeof raw.entries !== 'object') return
    const entries = Object.fromEntries(Object.entries(raw.entries).filter(([key, entry]) =>
      isPrefKey(key) && entry && Number.isFinite(entry.at) && Number.isFinite(entry.seenAt) &&
      (entry.state === 'queued' || entry.state === 'rejected') &&
      (key !== 'drafts' || validDrafts(entry.value))))
    return { key, text, tab: raw.tab, w: raw.w, closed: raw.closed, entries }
  } catch { return undefined }
}

function readQueue(disk: PrefsDisk, owner?: string): QueueView {
  const records: RecordCopy[] = []
  let largest = largestStamp(disk.stamps)
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const key = localStorage.key(i)
      if (!key || (key !== PENDING_KEY && !key.startsWith(QUEUE_PREFIX))) continue
      const record = readRecord(key, disk)
      if (!record) continue
      if (record.tab !== owner) records.push(record)
      for (const entry of Object.values(record.entries)) largest = Math.max(largest, entry.at)
    }
  } catch { /* storage blocked */ }
  return { disk, records, largest }
}

function superseded(key: PrefKey, entry: Entry, { disk, records }: QueueView) {
  const stamp = disk.stamps[key] ?? 0
  if (key === 'drafts') {
    const drafts = draftValues(entry.value)
    // A PREFS merge can give a map a higher stamp while carrying our own unsent drafts.
    // A pending peer or an explicit server response can prove coverage on equal draft times.
    return (stamp > entry.at && Object.entries(keptDrafts(drafts)).every(([id, draft]) =>
      disk.prefs.drafts[id]?.at > draft.at)) ||
      records.some(record => {
        const peer = record.entries.drafts
        return peer && ((entry.state === 'queued' && peer.state === 'rejected' && sameEntry(peer, entry)) ||
          (!sameEntry(peer, entry) && peer.at >= entry.at && coversDrafts(draftValues(peer.value), drafts)))
      })
  }
  if (stamp > entry.at || (stamp !== 0 && stamp === entry.at && differs(disk.prefs[key], entry.value))) return true
  if (stamp < entry.at && stamp <= entry.seenAt && replaced(key, disk.prefs[key], stamp, entry)) return true
  return records.some(record => {
    const peer = record.entries[key]
    return peer && (peer.at > entry.at || (peer.at === entry.at && (differs(peer.value, entry.value) ||
      (entry.state === 'queued' && peer.state === 'rejected'))))
  })
}

function recovered(view: QueueView, records: RecordCopy[], own?: Entries): Entries {
  const entries = { ...own }
  for (const record of records) {
    for (const key of prefKeys(record.entries)) {
      const entry = record.entries[key]!
      const previous = entries[key]
      if (superseded(key, entry, view)) continue
      if (!previous) entries[key] = entry
      else if (key === 'drafts' && !sameEntry(previous, entry)) {
        // One record has one state per key. Copy queued drafts first and leave a
        // separate rejected source intact until a pass can copy it as rejected.
        if (own && previous.state !== entry.state) {
          if (!own.drafts && entry.state === 'queued') entries.drafts = entry
          continue
        }
        const newest = previous.at > entry.at ? previous : entry
        const value = mergeDrafts(draftValues(previous.value), draftValues(entry.value))
        entries[key] = { ...newest, value, state: previous.state === 'queued' || entry.state === 'queued' ? 'queued' : 'rejected' }
      } else if (entry.at > previous.at || (sameEntry(previous, entry) && entry.state === 'rejected')) {
        entries[key] = entry
      }
    }
  }
  return entries
}

function initialPrefs() {
  const disk = readDisk() ?? { prefs: DEFAULTS, stamps: {} }
  const view = readQueue(disk)
  const entries = recovered(view, view.records)
  const prefs = { ...disk.prefs, ...entryValues(entries) }
  prefs.drafts = mergeDrafts(disk.prefs.drafts, prefs.drafts)
  const queued = SYNCED.some(key => entries[key]?.state === 'queued')
  return { disk, prefs, largest: view.largest, marks: loadRejections(), queued }
}

function tabId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')
}

function prefsLock() {
  let warned = false
  function warn(reason: string) {
    if (warned) return
    warned = true
    console.warn('Preferences are saving without a Web Lock:', reason)
  }
  return function critical<T>(fn: () => T): Promise<T> {
    const locks = typeof navigator === 'undefined' ? undefined : navigator.locks
    if (!locks) {
      warn('Web Locks unavailable')
      try { return Promise.resolve(fn()) } catch (error) { return Promise.reject(error) }
    }
    const cancel = new AbortController()
    const timer = setTimeout(() => cancel.abort(), LOCK_WAIT_MS)
    return locks.request('tether-prefs', { mode: 'exclusive', signal: cancel.signal }, () => {
      clearTimeout(timer)
      return fn()
    }).catch(error => {
      if (!cancel.signal.aborted || error?.name !== 'AbortError') throw error
      warn('Web Lock wait timed out')
      return fn()
    }).finally(() => clearTimeout(timer))
  }
}

function createPrefsSync(
  initial: ReturnType<typeof initialPrefs>,
  publish: (prefs: Prefs) => void,
  rememberZone: (stored: Stored) => void,
  setZoneRejection: (zone: string | undefined) => void,
) {
  const tab = tabId()
  const recordKey = QUEUE_PREFIX + tab
  const critical = prefsLock()
  let latest = initial.prefs
  let lastDisk = initial.disk
  let largest = initial.largest
  let entries: Entries = {}
  let durable: Entries = {}
  let closed = false
  let copied = new Map<string, string>()
  let initialized = false
  let marks = initial.marks
  const markedFor: Claims = {}
  const unstored: Entries = {}  // Server copies whose PREFS write failed.
  const known: Claims = {}
  const missed = new Set<PrefKey>()
  const retryServerKeys = new Set<SharedKey>()
  let lastStored: Stored | undefined
  let synced = firstSyncDone()
  let sending: Entries = {}
  let busy = false
  let active = false
  let timer = 0

  function display(next: Prefs) {
    if (!changedKeys(latest, next).length) return
    latest = next
    publish(next)
  }

  function inspect(disk = readDisk()): QueueView {
    if (disk) lastDisk = disk
    const view = readQueue(lastDisk, tab)
    largest = Math.max(largest, view.largest)
    return view
  }

  function writeOwn() {
    try {
      if (prefKeys(entries).length) {
        const record: QueueRecord = { tab, w: Date.now(), closed, entries }
        localStorage.setItem(recordKey, JSON.stringify(record))
      } else localStorage.removeItem(recordKey)
      durable = { ...entries }
      return true
    } catch { return false }
  }

  function stage(next: Prefs, keys: PrefKey[], disk: PrefsDisk | undefined) {
    if (!keys.length) return
    const at = largest = freshStamp(largest)
    for (const key of keys) {
      const before = entries[key] ?? unstored[key]
      const claim = disk ? diskClaim(key, disk) : before ?? { seen: latest[key], seenAt: known[key]?.at ?? 0 }
      entries[key] = { at, seen: claim.seen, seenAt: claim.seenAt, value: next[key], state: 'queued' }
      delete unstored[key]
    }
    writeOwn()
  }

  function markers(view: QueueView) {
    dropMovedMarkers(view)
    const result = loadRejections(marks)
    for (const collection of [entries, ...view.records.map(record => record.entries)]) {
      for (const key of SYNCED) {
        const entry = collection[key]
        if (entry?.state === 'rejected' && !superseded(key, entry, view)) result.keys.add(key)
      }
    }
    return result
  }

  function dropMovedMarkers(view: QueueView) {
    for (const key of marks.unsaved ?? []) {
      const claim = markedFor[key]
      const entry = entries[key]
      if (!claim || (entry?.at === claim.at && sameStored(key, entry.value, entry.at, view.disk)) ||
        !replaced(key, view.disk.prefs[key], view.disk.stamps[key] ?? 0, claim)) continue
      marks.unsaved?.delete(key)
      delete markedFor[key]
    }
  }

  function mark(delta: RejectionDelta, view: QueueView) {
    dropMovedMarkers(view)
    marks = saveRejections(marks, delta)
    for (const key of [...delta.add ?? [], ...delta.remove ?? []]) {
      if (marks.unsaved?.has(key)) markedFor[key] = entries[key] ?? unstored[key] ?? diskClaim(key, view.disk)
      else delete markedFor[key]
    }
  }

  function adoptKeys(disk: PrefsDisk, keys: Iterable<PrefKey>) {
    const next = { ...latest }
    for (const key of keys) {
      if (key === 'selected') continue
      const entry = entries[key] ?? unstored[key]
      if (key !== 'drafts' && entry && !replaced(key, disk.prefs[key], disk.stamps[key] ?? 0, entry)) continue
      if (key !== 'drafts' && sending[key]) {
        missed.add(key)
        continue
      }
      missed.delete(key)
      known[key] = diskClaim(key, disk)
      Object.assign(next, { [key]: key === 'drafts' ? mergeDrafts(next.drafts, disk.prefs.drafts) : disk.prefs[key] })
    }
    display(next)
  }

  function copyRecords(view: QueueView, mount: boolean) {
    const incoming = view.records.filter(record => mount || isDead(record))
    const available = recovered(view, incoming, entries)
    const changed = prefKeys(available).some(key => {
      const before = entries[key]
      const after = available[key]!
      return !sameEntry(before, after) || before?.state !== after.state
    })
    entries = available
    const saved = (!changed && prefKeys(entries).every(key => entries[key] === durable[key])) || writeOwn()
    if (!saved) return false
    const next = new Map<string, string>()
    for (const record of incoming) {
      if (!isDead(record)) continue
      const drafts = record.entries.drafts
      if (drafts && durable.drafts?.state !== drafts.state && !superseded('drafts', drafts, view)) continue
      if (copied.get(record.key) === record.text) {
        try {
          if (localStorage.getItem(record.key) === record.text) localStorage.removeItem(record.key)
        } catch { /* leave the source for the next pass */ }
      } else next.set(record.key, record.text)
    }
    copied = next
    return copied.size > 0
  }

  function writeEntries(view: QueueView) {
    let changed = false
    const displaced: PrefKey[] = []
    for (const key of prefKeys(entries)) {
      if (!superseded(key, entries[key]!, view)) continue
      delete entries[key]
      displaced.push(key)
      changed = true
    }
    if (changed || prefKeys(entries).some(key => entries[key] !== durable[key]) ||
      prefKeys(durable).some(key => !entries[key])) writeOwn()
    const additional: Entries = {}
    for (const key of prefKeys(unstored)) {
      if (entries[key]) continue
      if (superseded(key, unstored[key]!, view)) {
        delete unstored[key]
        displaced.push(key)
      } else additional[key] = unstored[key]
    }
    for (const key of prefKeys(entries)) {
      const entry = entries[key]!
      if (entry !== durable[key]) continue
      if (key === 'drafts' ? coversDrafts(view.disk.prefs.drafts, draftValues(entry.value))
        : sameStored(key, entry.value, entry.at, view.disk)) {
        if (!isShared(key)) {
          delete entries[key]
          changed = true
        }
      } else additional[key] = entry
    }
    function finish(result: NonNullable<ReturnType<typeof store>>) {
      lastDisk = result.disk
      const visible = { ...latest }
      for (const key of result.written) {
        const entry = additional[key]!
        if (unstored[key] === entry) delete unstored[key]
        known[key] = diskClaim(key, result.disk)
        if (markedFor[key] && (sameStored(key, entry.value, entry.at, result.disk) ||
          !replaced(key, result.disk.prefs[key], result.disk.stamps[key] ?? 0, markedFor[key]!))) {
          markedFor[key] = known[key]
        }
        if (!isShared(key) && entries[key] === entry) {
          delete entries[key]
          changed = true
        }
        Object.assign(visible, { [key]: key === 'drafts' ? mergeDrafts(visible.drafts, result.disk.prefs.drafts) : entry.value })
      }
      display(visible)
      for (const key of result.refused) {
        if (entries[key] === additional[key]) { delete entries[key]; changed = true }
        if (unstored[key] === additional[key]) delete unstored[key]
        displaced.push(key)
      }
    }
    const keys = prefKeys(additional)
    if (keys.length) {
      const result = store({ ...latest, ...entryValues(additional) }, additional)
      if (result) finish(result)
      else if (keys.length > 1) {
        // A large rejected entry can exceed PREFS quota while another edit still fits.
        for (const key of keys) {
          const entry = additional[key]!
          const result = store({ ...latest, [key]: entry.value }, { [key]: entry })
          if (result) finish(result)
        }
      }
    }
    if (changed) writeOwn()
    adoptKeys(lastDisk, displaced)
  }

  function migrateDrafts(view: QueueView) {
    try {
      const raw = localStorage.getItem(OLD_DRAFTS)
      if (raw === null) return
      const at = Date.now() / 1000
      const drafts = { ...latest.drafts }
      for (const [pane, text] of Object.entries(parseObject(raw))) {
        if (typeof text === 'string' && text && !drafts[pane] && !view.disk.prefs.drafts[pane]) drafts[pane] = { text, at }
      }
      const claim = { ...diskClaim('drafts', view.disk), at: largest = freshStamp(largest) }
      const result = store({ ...latest, drafts }, { drafts: claim })
      if (result) {
        lastDisk = result.disk
        localStorage.removeItem(OLD_DRAFTS)
      }
      display({ ...latest, drafts: result?.disk.prefs.drafts ?? drafts })
    } catch { /* storage blocked */ }
  }

  function prepare(mount = false) {
    const view = inspect()
    const cleanup = copyRecords(view, mount)
    if (mount) migrateDrafts(view)
    writeEntries(inspect())
    adoptKeys(lastDisk, [...missed, 'drafts'])
    if (marks.unsaved?.size) mark({}, inspect())
    return cleanup
  }

  function storeServer(incoming: Shared, view: QueueView, acknowledged: Entries = {}) {
    const next = { ...latest, ...incoming }
    const keys = SYNCED.filter(key => key in incoming && differs(next[key], view.disk.prefs[key]))
    const claims: Claims = {}
    const readable = readDisk() !== undefined
    let stamp: number | undefined
    for (const key of keys) {
      const previous = acknowledged[key] ?? unstored[key]
      const claim = previous && !differs(previous.value, next[key]) ? previous :
        { ...(readable || !previous ? diskClaim(key, view.disk) : previous), at: stamp ??= largest = freshStamp(largest) }
      claims[key] = claim
      unstored[key] = { ...claim, value: next[key], state: 'queued' }
    }
    if (keys.length) {
      const result = store(next, claims)
      if (result) {
        lastDisk = result.disk
        for (const key of [...result.written, ...result.refused]) {
          delete unstored[key]
          known[key] = diskClaim(key, result.disk)
          Object.assign(next, { [key]: result.disk.prefs[key] })
        }
      }
    }
    display(next)
  }

  function schedule(delay: number) {
    window.clearTimeout(timer)
    timer = window.setTimeout(flush, delay)
  }

  function apply(stored: Stored, fromPull: boolean, blocked = new Set<SharedKey>(), acknowledged: Entries = {}) {
    const view = inspect()
    lastStored = stored
    try { localStorage.setItem(VERSION_KEY, String(stored.version)) } catch { /* storage blocked */ }
    const waiting = (key: SharedKey) => blocked.has(key) || entries[key]?.state === 'queued' ||
      view.records.some(record => {
        const entry = record.entries[key]
        return entry?.state === 'queued' && !(acknowledged[key] && sameEntry(acknowledged[key], entry)) && !superseded(key, entry, view)
      })
    const rejected = markers(view).keys
    const remoteDrafts = stored.prefs.drafts
    if (rejected.has('drafts') && entries.drafts?.state !== 'queued' && remoteDrafts &&
      coversDrafts(remoteDrafts, latest.drafts)) {
      delete entries.drafts
      writeOwn()
      rejected.delete('drafts')
      mark({ remove: ['drafts'] }, view)
    }
    const restored = fromPull ? [...rejected].filter(key => !USER_CONTENT.has(key) && !waiting(key)) : []
    const incoming = Object.fromEntries(SYNCED.flatMap(key => {
      if (key === 'drafts' || waiting(key)) return []
      if (rejected.has(key)) return restored.includes(key) ? [[key, stored.prefs[key] ?? DEFAULTS[key]]] : []
      return key === 'timeZone' || key in stored.prefs ? [[key, stored.prefs[key]]] : []
    })) as Shared
    if (remoteDrafts && !rejected.has('drafts')) {
      const local = mergeDrafts(latest.drafts, view.disk.prefs.drafts)
      const merged = mergeDrafts(remoteDrafts, local)
      const newer = Object.entries(local).filter(([id, draft]) =>
        draft.at > (remoteDrafts[id]?.at ?? 0) && (draft.text || id in remoteDrafts))
      const sources = [entries, ...view.records.map(record => record.entries)]
      if (newer.some(([id, draft]) => !sources.some(source => source.drafts?.state === 'queued' &&
        draftValues(source.drafts.value)[id]?.at >= draft.at))) {
        const next = { ...latest, drafts: merged }
        stage(next, ['drafts'], view.disk)
        display(next)
        writeEntries(inspect())
        schedule(400)
      } else if (!entries.drafts) {
        if (waiting('drafts')) {
          // Store the server's other conversations without stamping over an unsent draft.
          const claim = diskClaim('drafts', view.disk)
          const result = differs(view.disk.prefs.drafts, merged) && store({ ...latest, drafts: merged }, { drafts: claim })
          display({ ...latest, drafts: result ? result.disk.prefs.drafts : merged })
        } else incoming.drafts = merged
      } else display({ ...latest, drafts: merged })
    }
    storeServer(incoming, inspect(), acknowledged)
    for (const key of SYNCED) if (key in incoming) retryServerKeys.delete(key)
    if (restored.length) mark({ remove: restored }, inspect())
  }

  function settle(sent: Entries, version: number | undefined, stored?: Stored, error?: unknown) {
    const view = inspect()
    const keys = SYNCED.filter(key => key in sent)
    const blocked = new Set<SharedKey>()
    const accepted: SharedKey[] = []
    const refused: SharedKey[] = []
    const retained = stored ? {} : rejectedKeep(entryValues(sent), error)
    for (const key of keys) {
      const entry = sent[key]!
      if (!sameEntry(entries[key], entry) || superseded(key, entry, view)) {
        blocked.add(key)
        retryServerKeys.add(key)
        continue
      }
      if (stored) {
        accepted.push(key)
        delete entries[key]
      } else if (retained !== null && !(key in retained)) {
        refused.push(key)
        if (USER_CONTENT.has(key)) entries[key] = { ...entry, state: 'rejected' }
        else delete entries[key]
      }
    }
    if (accepted.length || refused.length) writeOwn()
    if (accepted.length) mark({ remove: accepted }, view)
    if (refused.length) {
      const settings = refused.filter(key => !USER_CONTENT.has(key))
      mark({ add: refused, zone: sent.timeZone?.value as string | undefined }, view)
      if (settings.includes('timeZone')) setZoneRejection(sent.timeZone?.value as string | undefined)
      if (settings.length && lastStored && (appliedVersion() ?? lastStored.version) === lastStored.version) {
        const copy = lastStored
        storeServer(Object.fromEntries(settings.map(key => [key, copy.prefs[key] ?? DEFAULTS[key]])), inspect())
        for (const key of settings) {
          if (marks.unsaved?.has(key)) markedFor[key] = diskClaim(key, lastDisk)
        }
      } else if (settings.length) {
        return { version: appliedVersion() }
      }
    }
    if (stored && !staleReply(stored, version)) {
      rememberZone(stored)
      apply(stored, false, blocked, Object.fromEntries(accepted.map(key => [key, sent[key]])))
    }
  }

  // Resolves true when it sent a save, so a pull that chose the save knows whether the server answered.
  async function flush(): Promise<boolean> {
    if (!active || busy) return false
    busy = true
    try {
      const cleanup = await critical(() => active && prepare())
      if (cleanup) queueCleanup()
      if (!active) return false
      const view = inspect()
      const sent: Entries = {}
      for (const key of SYNCED) {
        const entry = entries[key]
        if (entry?.state === 'queued' && entry === durable[key] && !superseded(key, entry, view)) sent[key] = entry
      }
      if (!prefKeys(sent).length) return false
      window.clearTimeout(timer)
      timer = 0
      sending = sent
      const changes = entryValues(sent) as Shared
      if (changes.drafts) changes.drafts = keptDrafts(changes.drafts)
      const before = appliedVersion()
      let stored: Stored | undefined
      let error: unknown
      try { stored = await requestStored({ changes }) } catch (cause) { error = cause }
      if (error instanceof ApiError && rejectedKeep(changes, error) !== null) {
        console.warn('Preference save rejected:', error.status, error.message)
      }
      const result = await critical(() => {
        if (!active) return
        const restore = settle(sent, before, stored, error)
        sending = {}
        writeEntries(inspect())
        adoptKeys(lastDisk, missed)
        const view = inspect()
        const cleanup = copyRecords(view, false)
        if (cleanup) writeEntries(inspect())
        return { restore, cleanup }
      })
      if (result?.cleanup) queueCleanup()
      const restore = result?.restore
      if (restore) {
        try {
          const server = await requestStored()
          await critical(() => {
            if (!active || staleReply(server, restore.version)) return
            rememberZone(server)
            apply(server, true)
          })
        } catch { /* offline: the markers stay for the next pull */ }
      }
      return true
    } finally {
      sending = {}
      busy = false
      if (active && SYNCED.some(key => entries[key]?.state === 'queued')) schedule(2000)
    }
  }

  async function pull() {
    if (!active || busy) return
    // Choose the save or the GET now, as before the lock. An edit made while the pass waits has its own save timer;
    // it must not hold back the server copy and zone until a save answers.
    const send = SYNCED.some(key => entries[key]?.state === 'queued') || (!initialized && initial.queued)
    const cleanup = await critical(() => {
      if (!active) return false
      const first = !initialized
      initialized = true
      return prepare(first)
    })
    if (cleanup) queueCleanup()
    if (!active || busy) return
    // Every pull ends with a server reply. When the chosen save finds nothing left to send (the owner tab settled
    // it, or another tab's newer edit replaced it), ask with a GET.
    if (send && await flush()) return
    if (!active || busy) return
    // The pass can copy a queued entry from a closed tab. Save it after this GET.
    if (SYNCED.some(key => entries[key]?.state === 'queued')) schedule(400)
    const requestedAt = lastStored
    const before = appliedVersion()
    try {
      const stored = await requestStored()
      const firstSync = await critical(() => {
        if (!active || lastStored !== requestedAt || staleReply(stored, before)) return false
        rememberZone(stored)
        if (busy || SYNCED.some(key => entries[key]?.state === 'queued')) return false
        const view = inspect()
        const rejected = markers(view).keys
        const needsRestore = [...rejected].some(key => !USER_CONTENT.has(key))
        synced = firstSyncDone(synced)
        if (!synced) {
          lastStored = stored
          const choices = stored.version === 0 ? pick(latest) : joined(stored.prefs, latest)
          const keys = SYNCED.filter(key => key in choices && !rejected.has(key))
          stage({ ...latest, ...choices }, keys, view.disk)
          writeEntries(inspect())
          if (needsRestore) apply(stored, true)
          if (keys.every(key => entries[key] === durable[key])) {
            try { localStorage.setItem(SYNCED_KEY, '1'); synced = true } catch { /* storage blocked */ }
          }
          return true
        }
        if (stored.version !== lastStored?.version || needsRestore || retryServerKeys.size) apply(stored, true)
        return false
      })
      if (firstSync) await flush()
    } catch { /* offline: keep this device's copy */ }
  }

  function queueCleanup() {
    void critical(() => {
      if (!active) return false
      return prepare()
    }).then(again => { if (again) queueCleanup() }).catch(reportPassError)
  }

  function reportPassError(error: unknown) {
    const aborted = error && typeof error === 'object' && 'name' in error && error.name === 'AbortError'
    if (active && !aborted) console.error('Preferences pass failed:', error)
  }

  function storageChanged(event: StorageEvent) {
    try { if (event.storageArea !== localStorage) return } catch { return }
    if (event.key === KEY) {
      let raw: string | null
      try { raw = localStorage.getItem(KEY) } catch { raw = event.newValue }
      if (raw === null) return
      let from: PrefsDisk, to: PrefsDisk
      try {
        from = prefsDisk(parseObject(event.oldValue))
        to = prefsDisk(parseObject(raw))
      } catch { return }
      largest = Math.max(largest, largestStamp(from.stamps), largestStamp(to.stamps))
      const stamps = prefKeys({ ...from.stamps, ...to.stamps }).filter(key => from.stamps[key] !== to.stamps[key])
      const keys = new Set([...changedKeys(from.prefs, to.prefs), ...stamps, ...prefKeys(entries), ...prefKeys(unstored)])
      adoptKeys(to, keys)
      void critical(() => {
        if (active) writeEntries(inspect())
      }).catch(reportPassError)
    } else if (event.newValue !== null && (event.key === PENDING_KEY || event.key?.startsWith(QUEUE_PREFIX))) {
      const key = event.key
      const source = readRecord(key, lastDisk)
      if (!source || !isDead(source)) return
      void critical(() => {
        if (!active) return false
        const cleanup = prepare()
        if (SYNCED.some(key => entries[key]?.state === 'queued') && !busy) schedule(400)
        return cleanup
      }).then(cleanup => { if (cleanup) queueCleanup() }).catch(reportPassError)
    }
  }

  function closeRecord() {
    closed = true
    if (prefKeys(entries).length) writeOwn()
  }

  function reopenRecord(event: PageTransitionEvent) {
    if (!event.persisted) return
    closed = false
    if (prefKeys(entries).length) writeOwn()
  }

  function start() {
    active = true
    const pullNow = () => void pull().catch(reportPassError)
    const visible = () => { if (document.visibilityState === 'visible') pullNow() }
    const every = window.setInterval(visible, PULL_MS)
    document.addEventListener('visibilitychange', visible)
    window.addEventListener('focus', visible)
    window.addEventListener('storage', storageChanged)
    window.addEventListener('pagehide', closeRecord)
    window.addEventListener('pageshow', reopenRecord)
    window.addEventListener(PREFS_PULL_EVENT, pullNow)
    pullNow()
    return () => {
      active = false
      window.clearInterval(every)
      window.clearTimeout(timer)
      timer = 0
      document.removeEventListener('visibilitychange', visible)
      window.removeEventListener('focus', visible)
      window.removeEventListener('storage', storageChanged)
      window.removeEventListener('pagehide', closeRecord)
      window.removeEventListener('pageshow', reopenRecord)
      window.removeEventListener(PREFS_PULL_EVENT, pullNow)
    }
  }

  function update(change: (current: Prefs) => Partial<Prefs>) {
    const next = { ...latest, ...change(latest) }
    const keys = changedKeys(latest, next)
    const disk = readDisk()
    inspect(disk)
    const rejected = keys.filter(isShared).filter(key => entries[key]?.state === 'rejected')
    stage(next, keys, disk)
    display(next)
    void critical(() => {
      if (closed) return
      const view = inspect()
      const edited = keys.filter(isShared).filter(key => {
        const entry = entries[key]
        return entry?.state === 'queued' && entry === durable[key] && !superseded(key, entry, view)
      })
      const cleared = edited.filter(key => key === 'timeZone' || rejected.includes(key) ||
        view.records.some(record => record.entries[key]?.state === 'rejected'))
      if (cleared.length) mark({ remove: cleared }, view)
      if (cleared.includes('timeZone')) setZoneRejection(undefined)
      writeEntries(inspect())
    }).catch(reportPassError)
    schedule(400)
  }

  return { start, update }
}

export function usePrefs() {
  const [initial] = useState(initialPrefs)
  const [prefs, setPrefs] = useState(initial.prefs)
  const [rejectedZone, setZoneRejection] = useState(initial.marks.zone)
  const [serverZone, setServerZone] = useState<{ name?: string; preference?: string }>()
  const [sync] = useState(() => createPrefsSync(initial, setPrefs, stored => {
    setServerZone(current => current?.name === stored.zone && current?.preference === stored.prefs.timeZone
      ? current : { name: stored.zone, preference: stored.prefs.timeZone })
  }, setZoneRejection))
  const confirmedZone = prefs.timeZone === serverZone?.preference && serverZone?.name && canFormat(serverZone.name) ? serverZone.name : undefined
  const effectiveZone = confirmedZone ?? pickZone(prefs.timeZone, serverZone?.name)
  useLayoutEffect(() => { setTetherZone(effectiveZone, !!confirmedZone) }, [confirmedZone, effectiveZone])
  useEffect(() => sync.start(), [sync])
  return [prefs, sync.update, rejectedZone] as const
}
