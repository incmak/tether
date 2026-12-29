import { useEffect, useLayoutEffect, useState } from 'react'
import { ApiError, request } from './api'
import type { GroupBy, SessionGroup, SortBy } from './Organize'
import { DEFAULT_LOOK } from './layouts'
import type { Look, SavedLook } from './layouts'
import { canFormat, pickZone, setTetherZone } from './zone'
import { createPrefsStore } from './prefsStore'
import type { Rows } from './prefsStore'

// seen: when you last looked at each pane (seconds), so a turn that ended later shows as Done.
// SYNCED choices are shared by every device through the server (/mobile/api/prefs). The rest stay in this browser:
// the open pane, the last pane per session, text size and expanded rows depend on the device.
// Sessions are keyed by their tmux id ("$6"), so a rename keeps pins and order.
export type WaitOrder = 'oldest' | 'newest'
export type TabFit = 'squeeze' | 'scroll'
export type RecentMode = 'dropdown' | 'strip' | 'inline' | 'only'
export const RECENT_MODES: [RecentMode, string][] = [[ 'dropdown', 'Dropdown' ], [ 'strip', 'Strip' ], [ 'inline', 'Tab row' ], [ 'only', 'Strip only' ]]
/** Choosing a mode acts at once: Strip and Tab row show the recent tabs, Dropdown hides them (B1099, B1107). */
export const recentModeChoice = (recentMode: RecentMode) => ({ recentMode, recentStrip: recentMode !== 'dropdown' })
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
  /** Pane ids explicitly removed from Recent tabs (this device only). */
  recentDismissed: string[]
  /** Whether the desktop strip is open (this device only). */
  recentStrip: boolean
  /** How the desktop Recent control opens on this device. */
  recentMode: RecentMode
  /** Whether each tab in the Recent strip shows its session name under the title (this device only). */
  recentShowSession: boolean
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
  agyFullAuto: boolean
  /** Plan usage row ids hidden from the sidebar meter list (synced; empty = show every row). */
  sidebarUsageHidden: string[]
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
  // Desktop workspace layout. Each window keeps its own (WINDOW_KEYS); a new window starts from the last one saved.
  // The phone always shows one pane and ignores it.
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
  /** The project this window shows (projectScope.ts); {} shows all. projectMode: the switcher itself. projectsOff: projects left out of it. */
  project: { id?: string; session?: string }
  projectMode: boolean
  projectsOff: string[]
  /** Per project id: its icon (a lucide name), and the alerts its tabs may send. */
  projectIcons: Record<string, string>
  projectAlerts: Record<string, string>
  /** A project id, and the id of the project that it is part of. One level: a project with parts is not a part itself. */
  projectParents: Record<string, string>
}
export type MainModel = 'auto' | 'none' | 'claude' | 'codex'
export interface Host { name: string; url: string }
export interface DesktopLayout { count: 1 | 2 | 3 | 4; panes: string[]; focus: number; cols: Record<string, number[]>; row: number; inbox: boolean; sidebar: boolean; /** With 2 slots: one above the other. */ stack?: boolean; /** Panes of other sessions that the user placed in this layout. */ guests?: string[]
  /** The right-hand panel column. Absent in older prefs: no panels open. */ panels?: PanelLayout }
/** Panels in the workspace's right-hand column (panels.ts). terminal: a separate shell; chat: a side chat; tasks and plan follow the focused pane. */
export type PanelKind = 'terminal' | 'changes' | 'browser' | 'files' | 'explorer' | 'chat' | 'tasks' | 'plan'
/** One open panel. pane: the shell (terminal) or the chat (chat) it shows. fresh: a + asked for another shell, not the folder's usual one.
 * folder: the folder the File manager panel (explorer) shows, or a terminal opened with the Files screen's "Terminal here" (~/...), instead of the focused pane's folder. */
export interface PanelItem { id: string; kind: PanelKind; pane?: string; fresh?: boolean; folder?: string }
/** One or two columns of panels, each a vertical stack. rows: the boundaries (0..1) between its panels. width: the column's share of the workspace. split: the boundary between two columns. */
export interface PanelLayout { cols: { items: PanelItem[]; rows?: number[] }[]; width?: number; split?: number }
type StampPair = [number, string]
export interface Draft { text: string; at: number; stamp?: StampPair }
export interface ArchivedTab { thread: string | null; dir: string }
export interface SidePin { pane: string; note?: string }
const KEY = 'tmux-chat.prefs.v1'
const CLEARED_KEEP = 2 * 86400  // Match CLEARED_KEEP in server/prefs_sync.py (seconds).
const DEFAULTS: Prefs = { project: {}, projectMode: true, projectsOff: [], projectIcons: {}, projectAlerts: {}, projectParents: {}, autoResume: true, pinned: [], sidePins: [], order: [], collapsed: { past: true }, expanded: {}, selected: null, lastPane: {}, recentTabs: [], recentDismissed: [], recentStrip: false, recentMode: 'dropdown', recentShowSession: true, voiceOff: false, fridayActs: true, voiceSound: true, readAloud: false, handsFree: false, agentBubble: true, headerSwipe: true, tabFit: 'squeeze', panelSizes: {}, panelsClosed: {}, liveReplyPreview: true, theme: 'system', scheme: 'claude', textSize: 'default', showPaths: false, agyFullAuto: true, sidebarUsageHidden: [], tmuxWords: false, sort: 'smart', colors: {}, groups: [], groupOf: {}, groupBy: 'agent', attention: true, waitingOrder: 'oldest', sideMode: 'catchup', activeOnly: false, seen: {}, paneOrder: {}, drafts: {}, archived: {}, archivedTabs: {}, hideHelpers: true, shownHelpers: {}, hosts: [], layout: {}, look: DEFAULT_LOOK, myLook: null, imagePromptTuned: true, mainModel: 'auto', activity: false, activityAgents: false, uiUsage: true }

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

const record = (value: unknown) => value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, string> : {}

function normalizePrefs(parsed: Partial<Prefs>): Prefs {
  const prefs = { ...DEFAULTS, ...parsed } as Prefs & { _at?: unknown }
  delete prefs._at
  // Devices that already showed the strip keep it through the upgrade.
  const recentMode: RecentMode = parsed.recentMode === 'only' ? 'only'
    : parsed.recentMode === 'inline' ? 'inline'
    : parsed.recentMode === 'strip' || (parsed.recentMode !== 'dropdown' && prefs.recentStrip === true) ? 'strip' : 'dropdown'
  return { ...prefs, recentTabs: Array.isArray(prefs.recentTabs) ? prefs.recentTabs : [],
    projectsOff: Array.isArray(prefs.projectsOff) ? prefs.projectsOff.filter((item): item is string => typeof item === 'string') : [],
    projectIcons: record(prefs.projectIcons), projectAlerts: record(prefs.projectAlerts), projectParents: record(prefs.projectParents),
    project: prefs.project && typeof prefs.project === 'object' && !Array.isArray(prefs.project) ? prefs.project : {},
    recentDismissed: Array.isArray(prefs.recentDismissed) ? prefs.recentDismissed.filter((item): item is string => typeof item === 'string' && item.length > 0) : [],
    sidebarUsageHidden: Array.isArray(prefs.sidebarUsageHidden) ? prefs.sidebarUsageHidden.filter((item): item is string => typeof item === 'string' && item.length > 0) : [],
    tabFit: prefs.tabFit === 'scroll' ? 'scroll' : DEFAULTS.tabFit, recentMode,
    recentShowSession: prefs.recentShowSession !== false }
}

const SYNCED = ['projectMode', 'projectsOff', 'projectIcons', 'projectAlerts', 'projectParents', 'pinned', 'sidePins', 'order', 'paneOrder', 'sort', 'colors', 'groups', 'groupOf', 'groupBy', 'seen', 'collapsed', 'showPaths', 'agyFullAuto', 'sidebarUsageHidden', 'tmuxWords', 'liveReplyPreview', 'voiceOff', 'fridayActs', 'voiceSound', 'theme', 'scheme', 'drafts', 'archived', 'archivedTabs', 'hideHelpers', 'shownHelpers', 'hosts', 'layout', 'autoResume', 'attention', 'waitingOrder', 'imagePromptTuned', 'mainModel', 'activity', 'activityAgents', 'uiUsage', 'timeZone'] as const
type SharedKey = typeof SYNCED[number]
type Shared = Partial<Pick<Prefs, SharedKey>>
// User text and arrangements stay local after rejection; all other synced keys are settings.
const USER_CONTENT = new Set<SharedKey>(['pinned', 'sidePins', 'order', 'paneOrder', 'groups', 'groupOf', 'drafts', 'hosts', 'layout'])
// What a window shows is its own: other windows and devices never change it while it is open, and sessionStorage keeps it
// through a reload. Edits still go to the shared copy, which is only the starting point for a new window.
const WINDOW_KEYS = ['selected', 'project', 'layout', 'panelSizes', 'panelsClosed'] as const
type WindowPrefs = Partial<Pick<Prefs, typeof WINDOW_KEYS[number]>>
const WINDOW_KEY = 'tmux-chat.prefs.window'
// Layouts that sync brought to this window, not the person: they are no step in its history (B1216).
const syncedLayouts = new WeakSet<object>()
export const layoutFromSync = (layout: Prefs['layout']) => syncedLayouts.has(layout)
const PENDING_KEY = 'tmux-chat.prefs.pending'
const REJECTED_KEY = 'tmux-chat.prefs.rejected'


type PrefKey = keyof Prefs
type Stamp = { at: number; tab: string }
interface Value extends Stamp { value: Prefs[PrefKey] }
interface Entry extends Value { state: 'queued' | 'rejected'; refused?: Prefs['drafts'] }
type Values = Partial<Record<PrefKey, Value>>
type Entries = Partial<Record<PrefKey, Entry>>
interface Marks { keys: SharedKey[]; zone?: string }
interface Metadata extends Record<string, unknown> {
  version?: number
  synced?: boolean
  browser?: string
  rejected?: Marks
  migrated?: boolean
}
interface Snapshot extends Rows { prefs: Values; pending: Entries; meta: Metadata }
interface Stored { prefs: Shared; version: number; zone?: string }
interface QueueRecord { tab: string; w: number; closed: boolean; live?: true; entries: Entries }
interface RecordCopy extends QueueRecord { key: string; text: string }

const QUEUE_PREFIX = 'tmux-chat.prefs.queue.'
const BROWSER_KEY = 'tmux-chat.prefs.browser'
const LIVE_PREFIX = 'tether-prefs-live:'
const SYNCED_KEY = 'tmux-chat.prefs.synced'
const VERSION_KEY = 'tmux-chat.prefs.version'
const OLD_DRAFTS = 'tether.drafts'
const LEGACY: Stamp = { at: 0, tab: '' }
const EMPTY_MARKS: Marks = { keys: [] }
const prefKeys = (obj: object) => Object.keys(obj) as PrefKey[]
const hasOwn = (obj: object, key: string) => Object.prototype.hasOwnProperty.call(obj, key)
const isShared = (key: PrefKey): key is SharedKey => SYNCED.some(shared => shared === key)
const isPrefKey = (key: string): key is PrefKey => hasOwn(DEFAULTS, key) || key === 'timeZone'
const compare = (a: Stamp, b: Stamp) => a.at - b.at || (a.tab < b.tab ? -1 : a.tab > b.tab ? 1 : 0)
const sameStamp = (a: Stamp | undefined, b: Stamp) => a !== undefined && compare(a, b) === 0
const draftValues = (value: Prefs[PrefKey]) => value as Prefs['drafts']
const entryValues = (values: Values) => Object.fromEntries(prefKeys(values).map(key => [key, values[key]!.value]))
const snapshotPrefs = (snapshot: Snapshot) => normalizePrefs(entryValues(snapshot.prefs))

function isPlainObject(value: unknown) {
  return value !== null && typeof value === 'object' && Object.getPrototypeOf(value) === Object.prototype
}

async function requestStored(body?: { changes: Shared; stamps: Partial<Record<PrefKey, [number, string]>>; browser?: string }): Promise<Stored> {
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

const validBrowserId = (id: unknown): id is string => typeof id === 'string' && /^[!-~]{1,128}$/.test(id)

function validStampPair(stamp: unknown): stamp is StampPair {
  return Array.isArray(stamp) && stamp.length === 2 && Number.isSafeInteger(stamp[0]) &&
    stamp[0] >= 0 && (validBrowserId(stamp[1]) || (stamp[0] === 0 && stamp[1] === ''))
}

function sendableDraft(draft: Draft) {
  return typeof draft.text === 'string' && [...draft.text].length <= 20_000 &&
    Number.isFinite(draft.at) && (!hasOwn(draft, 'stamp') || validStampPair(draft.stamp))
}

function compareDrafts(a: Draft, b: Draft) {
  const [aTime, aTab] = validStampPair(a.stamp) ? a.stamp : [0, '']
  const [bTime, bTab] = validStampPair(b.stamp) ? b.stamp : [0, '']
  return a.at - b.at || aTime - bTime || (aTab < bTab ? -1 : aTab > bTab ? 1 : 0)
}

function mergeDrafts(stored: Prefs['drafts'], incoming: Prefs['drafts']) {
  const merged = new Map(Object.entries(stored))
  for (const [id, draft] of Object.entries(incoming)) {
    const previous = merged.get(id)
    if (!previous || compareDrafts(draft, previous) > 0) merged.set(id, draft)
  }
  return Object.fromEntries(merged)
}

function mergeSeen(stored: Prefs['seen'], incoming: Prefs['seen']) {
  const merged = { ...stored }
  for (const [id, at] of Object.entries(incoming)) if (at > (merged[id] ?? 0)) merged[id] = at
  return merged
}

function readText(key: string) {
  try { return localStorage.getItem(key) } catch { return null }
}

function readObject(key: string) {
  try { return readStoredObject(key) } catch { return {} }
}

function validDrafts(value: unknown): Prefs['drafts'] | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return
  const entries = Object.entries(value)
  if (entries.some(([, draft]) => !draft || typeof draft.text !== 'string' || !Number.isFinite(draft.at))) return
  return Object.fromEntries(entries.map(([id, { text, at, stamp }]) =>
    [id, validStampPair(stamp) ? { text, at, stamp } : { text, at }]))
}

function readCache(): Values {
  const raw = readObject(KEY)
  const values = normalizePrefs(raw)
  // These three preferences had a previous format, even when their keys were absent.
  if (raw.recentMode === undefined && raw.recentStrip === true) raw.recentMode = 'strip'
  const at = raw._at && typeof raw._at === 'object' ? raw._at as Record<string, unknown> : {}
  const entries: Values = {}
  for (const name of Object.keys(raw)) {
    if (!isPrefKey(name)) continue
    const value = name === 'drafts' ? validDrafts(raw[name]) : values[name]
    if (name === 'drafts' && !value) continue
    const stamp = at[name]
    const legacy = typeof stamp === 'number' && Number.isSafeInteger(stamp) && stamp >= 0
    const pair = validStampPair(stamp)
    entries[name] = { at: legacy ? stamp : pair ? stamp[0] : 0, tab: pair ? stamp[1] : '', value }
  }
  return entries
}

export function loadPending(): Shared {
  const raw = readObject(PENDING_KEY)
  const drafts = validDrafts(raw.drafts)
  return Object.fromEntries(SYNCED.filter(key => key in raw && (key !== 'drafts' || drafts))
    .map(key => [key, key === 'drafts' ? drafts : raw[key]])) as Shared
}

function legacyMarks(): Marks {
  const raw = readText(REJECTED_KEY)
  try {
    const parsed = JSON.parse(raw ?? 'null')
    const names = Array.isArray(parsed) ? parsed : parsed?.keys
    const keys = Array.isArray(names) ? SYNCED.filter(key => names.includes(key)) : []
    const zone = keys.includes('timeZone') && typeof parsed?.zone === 'string' ? parsed.zone : undefined
    return zone === undefined ? { keys } : { keys, zone }
  } catch { return EMPTY_MARKS }
}

function setMarks(snapshot: Snapshot, add: SharedKey[], remove: SharedKey[], zone?: string) {
  const previous = snapshot.meta.rejected ?? EMPTY_MARKS
  const keys = [...new Set([...previous.keys.filter(key => !remove.includes(key)), ...add])]
  const note = keys.includes('timeZone') ? (add.includes('timeZone') ? zone : previous.zone) : undefined
  const next = note === undefined ? { keys } : { keys, zone: note }
  if (differs(previous, next)) snapshot.meta.rejected = next
}

function parseRecord(key: string, text: string): RecordCopy | undefined {
  let raw: Record<string, unknown>
  try { raw = parseObject(text) } catch { return }
  const tab = raw.tab
  if (typeof tab !== 'string' || key !== QUEUE_PREFIX + tab || typeof raw.closed !== 'boolean' ||
    typeof raw.w !== 'number' || !raw.entries || typeof raw.entries !== 'object') return
  const entries: Entries = {}
  for (const [name, entry] of Object.entries(raw.entries)) {
    if (!isPrefKey(name) || !entry || !Number.isSafeInteger(entry.at) || entry.at < 0 ||
      !['queued', 'rejected'].includes(entry.state)) continue
    const value = name === 'drafts' ? validDrafts(entry.value) : entry.value
    if (name === 'drafts' && !value) continue
    const refused = name === 'drafts' && validDrafts(entry.refused)
    entries[name] = { value, at: entry.at, tab: typeof entry.tab === 'string' ? entry.tab : tab, state: entry.state,
      ...(refused ? { refused } : {}) }
  }
  return { key, text, tab, w: raw.w, closed: raw.closed, live: raw.live === true ? true : undefined, entries }
}

function readRecords(except?: string): RecordCopy[] {
  const records: RecordCopy[] = []
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const key = localStorage.key(i)
      if (!key?.startsWith(QUEUE_PREFIX) || key === except) continue
      const text = localStorage.getItem(key)
      if (text === null) continue
      const record = parseRecord(key, text)
      if (record) records.push(record)
    }
  } catch { /* storage unavailable */ }
  return records
}

function mergeValue(key: PrefKey, current: Value | undefined, incoming: Value) {
  if (!current) return incoming
  const order = compare(incoming, current)
  const newest = order > 0 ? incoming : current
  const older = order > 0 ? current : incoming
  if (key !== 'drafts' && key !== 'seen') return newest
  const value = key === 'drafts' ? keptDrafts(mergeDrafts(draftValues(current.value), draftValues(incoming.value))) :
    mergeSeen(older.value as Prefs['seen'], newest.value as Prefs['seen'])
  return newest === current && !differs(value, current.value) ? current : { ...newest, value }
}

const queuedDrafts = (entry?: Entry) => entry?.state === 'queued' ? draftValues(entry.value) : {}
const refusedDrafts = (entry?: Entry) => entry?.refused ?? (entry?.state === 'rejected' ? draftValues(entry.value) : {})

function snapshotRefusals(snapshot: Snapshot) {
  const entry = snapshot.pending.drafts
  // Round 9 stored a queued subset and inferred refusals from the local value.
  if (entry?.state === 'queued' && !entry.refused && snapshot.meta.rejected?.keys.includes('drafts')) {
    return uncoveredDrafts(draftValues(entry.value), draftValues(snapshot.prefs.drafts?.value ?? {}))
  }
  return refusedDrafts(entry)
}

function draftEntry({ at, tab }: Stamp, candidates: Prefs['drafts'], refused: Prefs['drafts']): Entry | undefined {
  const outgoing = uncoveredDrafts(refused, keptDrafts(candidates))
  if (Object.keys(outgoing).length) return { at, tab, value: outgoing, state: 'queued', refused }
  if (Object.keys(refused).length) return { at, tab, value: refused, state: 'rejected', refused }
}

function setDraftPending(snapshot: Snapshot, stamp: Stamp, candidates: Prefs['drafts'], refused: Prefs['drafts']) {
  const entry = draftEntry(stamp, candidates, refused)
  if (entry) snapshot.pending.drafts = entry
  else delete snapshot.pending.drafts
  const marked = Object.keys(refused).length > 0
  setMarks(snapshot, marked ? ['drafts'] : [], marked ? [] : ['drafts'])
}

function moveEntries(snapshot: Snapshot, entries: Entries, cacheBase = false, server?: Shared) {
  for (const key of prefKeys(entries)) {
    const entry = entries[key]!
    const current = snapshot.prefs[key]
    const incoming = key === 'drafts'
      ? { ...entry, value: keptDrafts(mergeDrafts(draftValues(entry.value), refusedDrafts(entry))) }
      : entry
    const next = mergeValue(key, current, incoming)
    const pending = snapshot.pending[key]
    const perItem = key === 'drafts' || key === 'seen'
    const cacheReplay = cacheBase && sameStamp(current, entry) && (!pending || compare(pending, entry) < 0)
    const covered = perItem && handledEntry(snapshot, key, entry, cacheBase, server)
    const held = key === 'drafts' && !covered ? snapshotRefusals(snapshot) : {}
    if (!perItem && next === current && !cacheReplay) continue
    const { at, tab, value } = next
    if (next !== current) snapshot.prefs[key] = { at, tab, value }
    if (!isShared(key) || covered) continue
    if (key === 'drafts') {
      const stamp = pending && compare(pending, entry) > 0 ? pending : entry
      const candidates = mergeDrafts(queuedDrafts(pending), queuedDrafts(entry))
      const refused = mergeDrafts(held, refusedDrafts(entry))
      setDraftPending(snapshot, stamp, candidates, refused)
      continue
    }
    if (key === 'seen') {
      const merged = mergeValue(key, pending, entry)
      snapshot.pending.seen = { ...merged, state: pending && compare(pending, entry) >= 0 ? pending.state : entry.state }
      setMarks(snapshot, snapshot.pending.seen.state === 'rejected' ? [key] : [],
        snapshot.pending.seen.state === 'queued' ? [key] : [])
      continue
    }
    if (pending && compare(pending, next) > 0) continue
    const state = pending && compare(entry, pending) <= 0 ? pending.state : entry.state
    snapshot.pending[key] = cacheReplay ? entry : { at, tab, value, state }
    if (state === 'queued') setMarks(snapshot, [], [key])
    else setMarks(snapshot, [key], [])
  }
}

function overlay(base: Values, records: RecordCopy[], cacheBase = false): Values {
  const result = { ...base }
  for (const record of records) {
    for (const key of prefKeys(record.entries)) {
      const entry = record.entries[key]!
      const value = key === 'drafts' ? mergeDrafts(draftValues(entry.value), refusedDrafts(entry)) : entry.value
      const current = result[key]
      result[key] = cacheBase && key !== 'drafts' && key !== 'seen' && sameStamp(current, entry)
        ? entry
        : mergeValue(key, current, { ...entry, value })
    }
  }
  return result
}

function legacySnapshot(): Snapshot {
  const prefs = readCache()
  const pending: Entries = {}
  const rejected = legacyMarks()
  for (const [key, value] of Object.entries(loadPending())) {
    if (!isPrefKey(key)) continue
    const entry: Entry = { ...LEGACY, value, state: 'queued' }
    pending[key] = entry
    if (!prefs[key] || sameStamp(prefs[key], LEGACY)) prefs[key] = entry
  }
  for (const key of rejected.keys) {
    if (USER_CONTENT.has(key) && prefs[key]) pending[key] = { ...prefs[key]!, state: 'rejected' }
  }
  const version = Number(readText(VERSION_KEY) ?? NaN)
  const snapshot: Snapshot = { prefs, pending, meta: {
    version: Number.isFinite(version) ? version : undefined,
    synced: readText(SYNCED_KEY) === '1',
    rejected,
  } }
  if (rejected.keys.includes('drafts')) {
    setDraftPending(snapshot, prefs.drafts ?? LEGACY, {}, draftValues(prefs.drafts?.value ?? {}))
  }
  return snapshot
}

function tabId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')
}

function rememberBrowser(id: string) {
  try {
    if (readText(BROWSER_KEY) !== id) localStorage.setItem(BROWSER_KEY, id)
  } catch { /* prefs still work in this page */ }
  return id
}

function browserId() {
  const stored = readText(BROWSER_KEY)
  return validBrowserId(stored) ? stored : rememberBrowser(tabId())
}

function handledEntry(snapshot: Snapshot, key: PrefKey, entry: Entry, cacheBase = false, server?: Shared, own?: Entry) {
  const pending = snapshot.pending[key]
  const current = snapshot.prefs[key]
  if (key === 'drafts' || key === 'seen') {
    const confirmed = cacheBase ? server?.[key] : current?.value
    const values = [pending?.value, own?.value]
    if (key === 'drafts') {
      values.push(cacheBase ? validDrafts(confirmed) : confirmed, snapshotRefusals(snapshot), refusedDrafts(own))
      const items = mergeDrafts(draftValues(entry.value), refusedDrafts(entry))
      return Object.entries(items).every(([id, item]) => coveredItem(key, id, item, values))
    }
    values.push(confirmed)
    return Object.entries(entry.value as Prefs['seen']).every(([id, item]) => coveredItem(key, id, item, values))
  }
  return (pending && compare(pending, entry) >= 0) || (current &&
    (compare(current, entry) > 0 || (sameStamp(current, entry) && (!cacheBase || !isShared(key)))))
}

function applyRecords(snapshot: Snapshot, records: RecordCopy[], cacheBase = false) {
  for (const record of records) {
    moveEntries(snapshot, record.entries, cacheBase)
    if (record.closed && prefKeys(record.entries).every(key => handledEntry(snapshot, key, record.entries[key]!, cacheBase))) {
      snapshot.meta['applied:' + record.key] = record.text
    }
  }
}

function migrate(): Snapshot {
  const snapshot = legacySnapshot()
  const drafts = { ...draftValues(snapshot.prefs.drafts?.value ?? {}) }
  const at = Date.now() / 1000
  for (const [pane, text] of Object.entries(readObject(OLD_DRAFTS))) {
    if (typeof text === 'string' && text && !drafts[pane]) drafts[pane] = { text, at }
  }
  if (Object.keys(drafts).length) snapshot.prefs.drafts = { ...(snapshot.prefs.drafts ?? LEGACY), value: drafts }
  applyRecords(snapshot, readRecords(), true)
  snapshot.meta.browser = browserId()
  snapshot.meta.migrated = true
  return snapshot
}

const db = createPrefsStore(migrate)

function readWindow(): WindowPrefs {
  try {
    const stored = parseObject(sessionStorage.getItem(WINDOW_KEY) ?? '{}')
    return Object.fromEntries(WINDOW_KEYS.filter(key => key === 'selected' ? typeof stored[key] === 'string'
      : stored[key] && typeof stored[key] === 'object' && !Array.isArray(stored[key])).map(key => [key, stored[key]]))
  } catch { return {} }
}

function writeWindow(own: WindowPrefs) {
  try { sessionStorage.setItem(WINDOW_KEY, JSON.stringify(own)) } catch { /* Private mode: kept until a reload. */ }
}

function initialPrefs() {
  const records = readRecords()
  const values = overlay(readCache(), records)
  const prefs = normalizePrefs(entryValues(values))
  return { values, records, prefs: { ...prefs, drafts: keptDrafts(prefs.drafts) } }
}

function writeCache(snapshot: Snapshot) {
  try {
    const values = entryValues(snapshot.prefs)
    const stamps = Object.fromEntries(prefKeys(snapshot.prefs).map(key => {
      const { at, tab } = snapshot.prefs[key]!
      return [key, !tab && at > 0 ? at : [at, tab]]
    }))
    const text = JSON.stringify({ ...values, _at: stamps })
    if (readText(KEY) !== text) localStorage.setItem(KEY, text)
  } catch { /* IndexedDB and the owner record remain usable */ }
}

function listenToPrefs(refresh: () => void, recordChanged?: () => void) {
  let channel: BroadcastChannel | undefined
  try { if (typeof BroadcastChannel !== 'undefined') channel = new BroadcastChannel('tether-prefs') }
  catch { /* cache storage events are also signals */ }
  if (channel) channel.onmessage = event => { if (event.data?.kind === 'changed') refresh() }
  const storage = (event: StorageEvent) => {
    if (event.storageArea !== localStorage) return
    if (event.key === KEY) refresh()
    else if (event.key?.startsWith(QUEUE_PREFIX) && event.newValue) {
      try { if (parseObject(event.newValue).closed === true) recordChanged?.() }
      catch { /* ignore invalid records */ }
    }
  }
  window.addEventListener(PREFS_STORED_EVENT, refresh)
  window.addEventListener('storage', storage)
  return {
    signal() {
      try { channel?.postMessage({ kind: 'changed' }) } catch { /* page closed */ }
      window.dispatchEvent(new Event(PREFS_STORED_EVENT))
    },
    close() {
      channel?.close()
      window.removeEventListener(PREFS_STORED_EVENT, refresh)
      window.removeEventListener('storage', storage)
    },
  }
}

// The prefs this window's App shows. Readers use them first, so a change reaches them in this window also when
// storage writes fail or storage is blocked (B767).
let shown: Prefs | undefined
const shownReaders = new Set<() => void>()
function showPrefs(prefs: Prefs | undefined) {
  shown = prefs
  for (const reader of shownReaders) reader()
}

export function useStoredPrefs(): Prefs {
  const [prefs, setPrefs] = useState(() => shown ?? initialPrefs().prefs)
  useEffect(() => {
    let active = true
    const refresh = () => {
      if (shown) { setPrefs(shown); return }
      void db.run('readonly', rows => rows as Snapshot).then(snapshot => {
        if (snapshot?.meta.browser) rememberBrowser(snapshot.meta.browser)
        if (active && !shown) setPrefs(snapshot ? normalizePrefs(entryValues(overlay(snapshot.prefs, readRecords()))) : initialPrefs().prefs)
      }).catch(reportError)
    }
    shownReaders.add(refresh)
    const listener = listenToPrefs(refresh)
    refresh()
    return () => { active = false; shownReaders.delete(refresh); listener.close() }
  }, [])
  return prefs
}

function reportError(error: unknown) {
  if (!(error && typeof error === 'object' && 'name' in error && error.name === 'AbortError')) {
    console.error('Preferences transaction failed:', error)
  }
}

const staleReply = (stored: Stored, before: number | undefined, now: number | undefined) =>
  now !== undefined && now !== before && stored.version < now

function coveredItem(key: 'drafts' | 'seen', id: string, item: Draft | number, values: Prefs[PrefKey][]) {
  return values.some(value => {
    if (key === 'drafts') {
      const drafts = draftValues(value ?? {})
      return hasOwn(drafts, id) && compareDrafts(drafts[id], item as Draft) >= 0
    }
    const seen = (value ?? {}) as Prefs['seen']
    return hasOwn(seen, id) && seen[id] >= (item as number)
  })
}

function sameDraft(drafts: Prefs['drafts'], id: string, draft: Draft) {
  return hasOwn(drafts, id) && compareDrafts(drafts[id], draft) === 0
}

function uncoveredDrafts(confirmed: Prefs['drafts'], drafts: Prefs['drafts']) {
  return Object.fromEntries(Object.entries(drafts).filter(([id, draft]) =>
    !coveredItem('drafts', id, draft, [confirmed])))
}

function queuedEntries(snapshot: Snapshot, exclude: Entries) {
  const sent: Entries = {}
  for (const key of SYNCED) {
    const entry = snapshot.pending[key]
    if (entry?.state !== 'queued' || exclude[key]) continue
    if (key === 'drafts') {
      const value = keptDrafts(draftValues(entry.value))
      if (Object.keys(value).length) sent.drafts = { ...entry, value }
    } else sent[key] = entry
  }
  return sent
}

function postBody(sent: Entries, browser?: string) {
  const changes = entryValues(sent) as Shared
  const stamps = Object.fromEntries(prefKeys(sent).map(key => [key, [sent[key]!.at, sent[key]!.tab] as StampPair]))
  return { changes, stamps, browser }
}

// The server answers 413 above 262144 bytes and refuses everything in that request.
const BODY_BUDGET = 240 * 1024

// Grouping must never push a request over the limit. Each key, and each draft, goes in only when the
// whole body still fits; what stays out remains queued for the next flush. Only an item that is over
// the budget by itself goes alone, so a 413 refuses that item and nothing else.
function fitBudget(sent: Entries, browser?: string): Entries {
  const encoder = new TextEncoder()
  const fits = (batch: Entries) => encoder.encode(JSON.stringify(postBody(batch, browser))).length <= BODY_BUDGET
  if (fits(sent)) return sent
  const entry = sent.drafts
  const drafts = entry ? Object.entries(draftValues(entry.value)).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0) : []
  const items: ((batch: Entries) => Entries)[] = [
    ...prefKeys(sent).filter(key => key !== 'drafts').map(key => (batch: Entries) => ({ ...batch, [key]: sent[key] })),
    ...drafts.map(([id, draft]) => (batch: Entries) =>
      ({ ...batch, drafts: { ...entry!, value: { ...draftValues(batch.drafts?.value ?? {}), [id]: draft } } })),
  ]
  let batch: Entries = {}
  for (const add of items) {
    const next = add(batch)
    if (fits(next)) batch = next
  }
  return prefKeys(batch).length ? batch : items[0]({})
}

function draftBatch(sent: Entries) {
  const entry = sent.drafts
  if (!entry) return
  const sendable: [string, Draft][] = []
  const invalid: [string, Draft][] = []
  for (const item of Object.entries(draftValues(entry.value))) {
    if (sendableDraft(item[1])) sendable.push(item)
    else invalid.push(item)
  }
  delete sent.drafts
  if (sendable.length) sent.drafts = { ...entry, value: Object.fromEntries(sendable) }
  if (invalid.length) return { ...entry, value: Object.fromEntries(invalid) }
}

function applyServer(snapshot: Snapshot, stored: Stored, fresh: () => Stamp, clearSettings: boolean, peerDrafts = {} as Prefs['drafts']) {
  const marks = snapshot.meta.rejected ?? EMPTY_MARKS
  for (const key of SYNCED) {
    const entry = snapshot.pending[key]
    if (key === 'drafts' && stored.prefs.drafts) {
      const remote = validDrafts(stored.prefs.drafts) ?? {}
      const local = draftValues(snapshot.prefs.drafts?.value ?? {})
      const held = snapshotRefusals(snapshot)
      const refused = uncoveredDrafts(remote, held)
      if (entry && differs(refused, held)) {
        setDraftPending(snapshot, entry, queuedDrafts(entry), refused)
      }
      const value = keptDrafts(mergeDrafts(mergeDrafts(local, held), remote))
      const candidates = uncoveredDrafts(peerDrafts, value)
      const uncovered = uncoveredDrafts(mergeDrafts(mergeDrafts(remote, refused), peerDrafts), keptDrafts(local))
      if (clearSettings && !entry && Object.entries(uncovered).some(([id, draft]) => draft.text || id in remote)) {
        setDraftPending(snapshot, fresh(), candidates, refused)
        snapshot.prefs.drafts = { ...snapshot.prefs.drafts!, value }
      } else if (differs(value, local)) {
        // Merging a separate conversation does not acknowledge a pending draft.
        snapshot.prefs.drafts = { ...(snapshot.prefs.drafts ?? LEGACY), value }
      }
      continue
    }
    if (entry) continue
    const rejected = marks.keys.includes(key)
    if (rejected && (USER_CONTENT.has(key) || !clearSettings)) continue
    if (key !== 'timeZone' && !(key in stored.prefs) && !rejected) continue
    const value = key === 'seen' ? mergeSeen((snapshot.prefs.seen?.value ?? {}) as Prefs['seen'], stored.prefs.seen ?? {}) :
      rejected ? stored.prefs[key] ?? DEFAULTS[key] : stored.prefs[key]
    if (!snapshot.prefs[key] || differs(snapshot.prefs[key]!.value, value)) {
      snapshot.prefs[key] = { ...(snapshot.prefs[key] ?? LEGACY), value }
    }
    if (rejected) setMarks(snapshot, [], [key])
  }
  snapshot.meta.version = stored.version
}

function createPrefsSync(
  initial: ReturnType<typeof initialPrefs> & { own: WindowPrefs },
  publish: (prefs: Prefs) => void,
  rememberZone: (stored: Stored) => void,
  setZoneRejection: (zone: string | undefined) => void,
) {
  let tab = tabId()
  let recordKey = QUEUE_PREFIX + tab
  let latest = initial.prefs
  let own = initial.own
  let seenAt = 0
  let entries: Entries = {}
  let durable: Entries = {}
  let active = false
  let sealed = false
  let busy = false
  let moving: Promise<Snapshot | undefined> | undefined
  let firstMount = true
  let rejectionNote: string | undefined
  let timer = 0
  let listener: ReturnType<typeof listenToPrefs> | undefined
  let lastServer: Stored | undefined
  let fallbackState: Snapshot | undefined
  let previous: Snapshot | undefined
  let requestedLive: string | undefined
  let live: { tab: string; release: () => void } | undefined

  function observe(values: Values) {
    for (const value of Object.values(values)) if (value) seenAt = Math.max(seenAt, value.at)
  }
  observe(initial.values)
  const fresh = (): Stamp => ({ at: seenAt = Math.max(Date.now(), 1 + seenAt), tab })

  function display(snapshot: Snapshot) {
    observe(snapshot.prefs)
    observe(snapshot.pending)
    if (!active) return
    previous = snapshot
    // Overlay unapplied localStorage queue records so the initial IndexedDB read before move()
    // never reverts a freshly written pref (e.g. a layout Back right before reload).
    const prefs = normalizePrefs(entryValues(overlay(snapshot.prefs, readRecords(recordKey), snapshot === fallbackState)))
    const drafts = prefs.drafts
    const seen = prefs.seen
    Object.assign(prefs, entryValues(entries))
    prefs.drafts = keptDrafts(mergeDrafts(drafts, prefs.drafts))
    prefs.seen = mergeSeen(seen, prefs.seen)
    Object.assign(prefs, own)
    const changed = changedKeys(latest, prefs)
    if (changed.length) {
      // Each snapshot is a fresh copy. An unchanged layout keeps its object, and so its mark.
      if (changed.includes('layout')) syncedLayouts.add(prefs.layout)
      else prefs.layout = latest.layout
      latest = prefs
      publish(prefs)
    }
    if (snapshot.meta.rejected?.zone && rejectionNote === undefined && !entries.timeZone && !snapshot.pending.timeZone) rejectionNote = snapshot.meta.rejected.zone
    setZoneRejection(rejectionNote)
  }

  /** Make these values this window's own. Without `replace`, a value it already owns stays. */
  function keepOwn(keys: readonly (typeof WINDOW_KEYS[number])[], replace = false) {
    const added = keys.filter(key => replace || !(key in own))
    if (!added.length) return
    own = { ...own, ...Object.fromEntries(added.map(key => [key, latest[key]])) }
    writeWindow(own)
  }

  /** After the first request, also a failed or outdated one: keep what this browser has. A browser that never synced waits for the server. */
  async function lockWindow() {
    if (WINDOW_KEYS.every(key => key in own)) return
    const snapshot = await read()
    if (!active) return
    display(snapshot)
    if (snapshot.meta.synced) keepOwn(WINDOW_KEYS)
  }

  function writeOwn(next = entries) {
    if (sealed) return false
    try {
      if (prefKeys(next).length) {
        const record: QueueRecord = { tab, w: Date.now(), closed: false, live: live?.tab === tab ? true : undefined, entries: next }
        localStorage.setItem(recordKey, JSON.stringify(record))
      } else if (prefKeys(durable).length) localStorage.removeItem(recordKey)
      entries = next
      durable = { ...next }
      return true
    } catch { return false }
  }

  function stage(next: Prefs, keys: PrefKey[]) {
    const stamp = fresh()
    for (const key of keys) {
      if (key === 'drafts') {
        const edited = new Map<string, Draft>()
        const stamped = Object.entries(next.drafts).map(([id, draft]) => {
          const before = latest.drafts[id]
          if (draft.text === before?.text && draft.at === before?.at) return [id, before]
          const changed: Draft = { ...draft, stamp: [stamp.at, stamp.tab] }
          edited.set(id, changed)
          return [id, changed]
        })
        next.drafts = keptDrafts(Object.fromEntries(stamped))
        const candidates = mergeDrafts(queuedDrafts(entries.drafts), Object.fromEntries(edited))
        entries.drafts = draftEntry(stamp, candidates, refusedDrafts(entries.drafts))
        if (!entries.drafts) delete entries.drafts
      } else entries[key] = { ...stamp, value: next[key], state: 'queued' }
    }
    writeOwn()
  }

  function unqueued() {
    const unqueued: Entries = {}
    for (const key of prefKeys(entries)) if (!sameStamp(durable[key], entries[key]!)) unqueued[key] = entries[key]
    return unqueued
  }

  function writeSnapshot(snapshot: Snapshot) {
    if (!active) return
    display(snapshot)
    writeCache(snapshot)
    listener?.signal()
  }

  function fallbackSnapshot() {
    if (!fallbackState) {
      const base = previous ?? legacySnapshot()
      fallbackState = {
        prefs: { ...base.prefs }, pending: previous ? {} : { ...base.pending },
        meta: { ...base.meta, browser: browserId() },
      }
      // Keep the seal listener for the life of a fallback page, even after an effect cleanup.
      window.addEventListener('pagehide', closeRecord)
    }
    holdLiveness()
    const cache = readCache()
    for (const key of prefKeys(cache)) {
      fallbackState.prefs[key] = mergeValue(key, cache[key], fallbackState.prefs[key] ?? cache[key]!)
    }
    return fallbackState
  }

  function holdLiveness() {
    const locks = navigator.locks
    if (!locks || sealed || requestedLive === tab) return
    const owner = tab
    requestedLive = owner
    void locks.request(LIVE_PREFIX + owner, () => {
      if (sealed || owner !== tab) return
      return new Promise<void>(release => {
        live = { tab: owner, release }
        if (prefKeys(durable).length) writeOwn()
      })
    }).catch(reportError)
  }

  function adoptRecord(snapshot: Snapshot, record: RecordCopy) {
    const next = { ...entries }
    for (const key of prefKeys(record.entries)) {
      const entry = record.entries[key]!
      const own = next[key]
      if (handledEntry(snapshot, key, entry, true, lastServer?.prefs, own)) continue
      if (key === 'drafts' && own) {
        const newer = compare(entry, own) > 0 ? entry : own
        const candidates = mergeDrafts(queuedDrafts(own), queuedDrafts(entry))
        next.drafts = draftEntry(newer, candidates, mergeDrafts(refusedDrafts(own), refusedDrafts(entry))) ?? newer
      } else if (key === 'seen' && own) {
        const newer = compare(entry, own) > 0 ? entry : own
        next.seen = { ...mergeValue(key, own, entry), state: newer.state }
      } else if (!own || compare(entry, own) > 0) next[key] = entry
    }
    if (!writeOwn(next) || readText(record.key) !== record.text) return
    try { localStorage.removeItem(record.key) } catch { /* leave the source for another mount */ }
  }

  async function adoptRecords(snapshot: Snapshot, records: RecordCopy[], name: string) {
    const locks = navigator.locks
    const canAdopt = () => active && !sealed && recordKey === name
    for (const record of records) {
      if (!canAdopt()) return
      if (record.closed) adoptRecord(snapshot, record)
      else if (record.live && locks) {
        try {
          await locks.request(LIVE_PREFIX + record.tab, { ifAvailable: true }, lock => {
            if (!lock || !canAdopt()) return
            const text = readText(record.key)
            const source = text !== null && parseRecord(record.key, text)
            if (source && (source.closed || source.live)) adoptRecord(snapshot, source)
          })
        } catch (error) { reportError(error) }
      }
    }
  }

  function peerDrafts(snapshot: Snapshot) {
    let drafts: Prefs['drafts'] = {}
    if (snapshot === fallbackState) {
      // A cache copy can include another page's unsent edits. Its record still
      // owns those edits until this page adopts it.
      for (const { entries } of readRecords(recordKey)) {
        drafts = mergeDrafts(mergeDrafts(drafts, queuedDrafts(entries.drafts)), refusedDrafts(entries.drafts))
      }
    }
    return drafts
  }

  async function read() {
    const result = await db.run('readonly', rows => rows as Snapshot)
    if (result?.meta.browser) rememberBrowser(result.meta.browser)
    return result ?? fallbackSnapshot()
  }

  function pendingTimer(snapshot: Snapshot, delay: number) {
    if (active && !sealed && (prefKeys(unqueued()).length || prefKeys(queuedEntries(snapshot, {})).length)) schedule(delay)
  }

  async function move(includeRecords = false, retryRecord = false) {
    if (retryRecord && prefKeys(unqueued()).length) writeOwn()
    const own: Entries = {}
    for (const key of prefKeys(durable)) if (entries[key]) own[key] = durable[key]
    const name = recordKey
    const records = includeRecords ? readRecords(name) : []
    for (const record of records) observe(record.entries)
    if (!prefKeys(own).length && !records.length && !includeRecords) return
    const result = await db.run('readwrite', rows => {
      const snapshot = rows as Snapshot
      applyRecords(snapshot, records)
      moveEntries(snapshot, own)
      // An upgrade may have imported the same entries with the browser's default
      // durability. Confirm their current values in this strict transaction before
      // the commit handler drops any localStorage copy.
      const confirmed = new Set(prefKeys(own))
      for (const record of records) if (record.closed) {
        for (const key of prefKeys(record.entries)) confirmed.add(key)
      }
      for (const key of confirmed) {
        if (snapshot.prefs[key]) snapshot.prefs[key] = { ...snapshot.prefs[key]! }
        if (snapshot.pending[key]) snapshot.pending[key] = { ...snapshot.pending[key]! }
      }
      if (includeRecords) {
        for (const key of Object.keys(snapshot.meta)) {
          if (key.startsWith('applied:') && readText(key.slice('applied:'.length)) === null) delete snapshot.meta[key]
        }
      }
      return snapshot
    }, snapshot => {
      if (!active) return
      if (!sealed && name === recordKey) {
        let changed = false
        for (const key of prefKeys(own)) {
          if (!sameStamp(entries[key], own[key]!)) continue
          delete entries[key]
          changed = true
        }
        if (changed) writeOwn()
      }
      writeSnapshot(snapshot)
      const removed: string[] = []
      for (const record of records) {
        const applied = 'applied:' + record.key
        if (record.closed && snapshot.meta[applied] === record.text && readText(record.key) === record.text) {
          try { localStorage.removeItem(record.key); removed.push(applied) } catch { /* leave the record for another mount */ }
        }
      }
      if (removed.length) {
        void db.run('readwrite', rows => {
          for (const key of removed) if (readText(key.slice('applied:'.length)) === null) delete rows.meta[key]
        }).catch(reportError)
      }
    }, true)
    if (result) return result
    const fallback = fallbackSnapshot()
    if (records.length) await adoptRecords(fallback, records, name)
    if (!active || sealed || name !== recordKey) return fallback
    moveEntries(fallback, durable, true, lastServer?.prefs)
    writeSnapshot(fallback)
    return fallback
  }

  function schedule(delay: number) {
    window.clearTimeout(timer)
    timer = window.setTimeout(flush, delay)
  }

  function accept(snapshot: Snapshot, sent: Entries, before: number | undefined, stored?: Stored, error?: unknown, restore = false) {
    const retained = stored ? undefined : rejectedKeep(entryValues(sent), error)
    const applied = stored && !staleReply(stored, before, snapshot.meta.version)
    const accepted: SharedKey[] = []
    const refused: SharedKey[] = []
    const missing: SharedKey[] = []
    for (const key of SYNCED) {
      const entry = sent[key]
      const current = snapshot.pending[key]
      if (key === 'drafts' && entry && current && (stored || (retained && !(key in retained)))) {
        const outgoing = draftValues(entry.value)
        const candidates = queuedDrafts(current)
        let refused = snapshotRefusals(snapshot)
        if (stored) {
          const remote = validDrafts(stored.prefs.drafts) ?? {}
          const local = { ...draftValues(snapshot.prefs.drafts?.value ?? {}) }
          const remaining = Object.fromEntries(Object.entries(candidates).filter(([id, draft]) => {
            if (!sameDraft(outgoing, id, draft)) return true
            if (hasOwn(remote, id)) {
              const kept = remote[id]
              return !coveredItem('drafts', id, draft, [remote]) && (kept.at !== draft.at || kept.text !== draft.text)
            }
            if (!applied) return true
            // An omitted draft was pruned. Remove a cleared one from the local copy
            // as well so the next pull does not queue it again. Keep typed text.
            if (!draft.text && sameDraft(local, id, draft) && !hasOwn(refused, id)) delete local[id]
            return false
          }))
          if (snapshot.prefs.drafts) snapshot.prefs.drafts = { ...snapshot.prefs.drafts, value: local }
          setDraftPending(snapshot, current, remaining, refused)
        } else {
          const ids = error instanceof ApiError && error.status === 400 ? error.invalid?.drafts : undefined
          const named = ids?.filter(id => hasOwn(outgoing, id))
          const rejected = (named?.length ? named : Object.keys(outgoing))
            .filter(id => sameDraft(candidates, id, outgoing[id]))
          refused = mergeDrafts(refused, Object.fromEntries(rejected.map(id => [id, outgoing[id]])))
          setDraftPending(snapshot, current, candidates, refused)
        }
        continue
      }
      if (!entry || !current) continue
      const covered = key === 'seen' && stored
        ? Object.entries(current.value as Prefs['seen']).every(([id, item]) => coveredItem(key, id, item, [entry.value]))
        : sameStamp(current, entry)
      if (!covered) continue
      if (stored) {
        delete snapshot.pending[key]
        accepted.push(key)
      } else if (retained && !(key in retained)) {
        refused.push(key)
        if (USER_CONTENT.has(key)) snapshot.pending[key] = { ...entry, state: 'rejected' }
        else {
          delete snapshot.pending[key]
          if (lastServer && lastServer.version === snapshot.meta.version) {
            snapshot.prefs[key] = { ...current, value: lastServer.prefs[key] ?? DEFAULTS[key] }
          } else missing.push(key)
        }
      }
    }
    setMarks(snapshot, refused, accepted, sent.timeZone?.value as string | undefined)
    if (applied) applyServer(snapshot, stored, fresh, restore, peerDrafts(snapshot))
    return { snapshot, applied, missing, refusedZone: refused.includes('timeZone') ? sent.timeZone?.value as string : undefined }
  }

  function consumeFallback(processed: Entries, snapshot: Snapshot) {
    const next = { ...entries }
    for (const key of SYNCED) {
      const entry = processed[key]
      if (!entry || !sameStamp(entries[key], entry) || !sameStamp(durable[key], entry)) continue
      const pending = snapshot.pending[key]
      if (!pending) delete next[key]
      else if (key === 'drafts' || pending.state === 'rejected') next[key] = pending
    }
    if (differs(next, entries)) writeOwn(next)
  }

  async function settle(sent: Entries, before: number | undefined, stored?: Stored, error?: unknown, restore = false) {
    const edit = (snapshot: Snapshot) => {
      observe(snapshot.prefs)
      return accept(snapshot, sent, before, stored, error, restore)
    }
    const committed = (result: ReturnType<typeof edit>) => {
      if (active && result.applied && stored) { lastServer = stored; rememberZone(stored) }
      if (result.refusedZone !== undefined) rejectionNote = result.refusedZone
      writeSnapshot(result.snapshot)
      if (active && result.applied) keepOwn(WINDOW_KEYS)
    }
    const result = await db.run('readwrite', rows => edit(rows as Snapshot), committed)
    if (result) return result
    const fallback = fallbackSnapshot()
    const processed = { ...sent, drafts: fallback.pending.drafts }
    const next = edit(fallback)
    consumeFallback(processed, next.snapshot)
    committed(next)
    return next
  }

  async function flush(): Promise<boolean> {
    if (!active || busy || sealed) return false
    busy = true
    try {
      await moving
      if (prefKeys(entries).length) await move(false, true)
      let picked = await read()
      if (!active || sealed) return false
      let sent = queuedEntries(picked, unqueued())
      const invalid = draftBatch(sent)
      if (invalid) {
        await settle({ drafts: invalid }, picked.meta.version, undefined, new ApiError(400, 'Invalid preference: drafts.'))
        picked = await read()
        sent = queuedEntries(picked, unqueued())
        draftBatch(sent)
      }
      if (!active || sealed || !prefKeys(sent).length) return false
      sent = fitBudget(sent, picked.meta.browser)
      const before = picked.meta.version
      window.clearTimeout(timer)
      timer = 0
      const body = postBody(sent, picked.meta.browser)
      const { changes } = body
      let stored: Stored | undefined
      let error: unknown
      try { stored = await requestStored(body) } catch (cause) { error = cause }
      if (error instanceof ApiError && rejectedKeep(changes, error) !== null) {
        console.warn('Preference save rejected:', error.status, error.message)
      }
      if (!active || sealed) return true
      if (stored || rejectedKeep(changes, error) !== null) {
        const result = await settle(sent, before, stored, error)
        if (result.missing.length) {
          try {
            const restored = await requestStored()
            if (active && !sealed) await settle({}, result.snapshot.meta.version, restored, undefined, true)
          } catch { /* the next pull restores the reflected settings */ }
        }
      }
      await lockWindow()
      return true
    } finally {
      busy = false
      if (previous) pendingTimer(previous, 2000)
    }
  }

  async function receive(stored: Stored, before: number | undefined) {
    const edit = (snapshot: Snapshot) => {
      observe(snapshot.prefs)
      if (staleReply(stored, before, snapshot.meta.version)) return { snapshot, applied: false }
      const firstSync = !snapshot.meta.synced
      const choices = firstSync ? stored.version === 0 ? pick(snapshotPrefs(snapshot)) :
        joined(stored.prefs, snapshotPrefs(snapshot)) : {}
      const blocked = snapshot.meta.rejected?.keys ?? []
      if (firstSync) {
        const stamp = fresh()
        for (const key of SYNCED) {
          if (!(key in choices) || snapshot.pending[key] || blocked.includes(key)) continue
          moveEntries(snapshot, { [key]: { ...stamp, value: choices[key], state: 'queued' } }, key === 'drafts' || key === 'seen')
        }
        snapshot.meta.synced = true
      }
      applyServer(snapshot, stored, fresh, true, peerDrafts(snapshot))
      return { snapshot, applied: true, firstSync }
    }
    const committed = (result: ReturnType<typeof edit>) => {
      if (!active || !result.applied) return
      lastServer = stored
      rememberZone(stored)
      writeSnapshot(result.snapshot)
      keepOwn(WINDOW_KEYS)  // A new window starts from the shared copy, then keeps what it shows.
    }
    const result = await db.run('readwrite', rows => edit(rows as Snapshot), committed)
    if (result) return result
    const fallback = fallbackSnapshot()
    const drafts = fallback.pending.drafts
    const next = edit(fallback)
    consumeFallback({ drafts }, next.snapshot)
    committed(next)
    return next
  }

  async function pull() {
    if (!active || busy || sealed) return
    const requested = { ...entries }
    const mounting = firstMount
    let send = previous && prefKeys(queuedEntries(previous, unqueued())).length > 0
    if (mounting) {
      firstMount = false
      const snapshot = await read()
      if (active) {
        display(snapshot)
        keepOwn(['selected', 'panelSizes', 'panelsClosed'])  // The server never holds these.
      }
      send = SYNCED.some(key => {
        const pending = snapshot.pending[key]
        const editedWhileOpening = entries[key] && !sameStamp(requested[key], entries[key]!)
        return pending?.state === 'queued' && !editedWhileOpening ||
          initial.records.some(record => record.entries[key]?.state === 'queued')
      })
    }
    const moved = await move(true, true)
    const before = moved ?? await read()
    if (!active || busy || sealed) return
    if (send && await flush()) return
    if (!active || busy || sealed) return
    const version = before.meta.version
    try {
      const stored = await requestStored()
      if (!active || sealed) return
      const result = await receive(stored, version)
      await lockWindow()
      if (result.firstSync) await flush()
      else pendingTimer(result.snapshot, 400)
    } catch {
      await lockWindow()
      if (previous) pendingTimer(previous, 400)
    }
  }

  function closeRecord() {
    if (sealed) return
    sealed = true
    try {
      const text = localStorage.getItem(recordKey)
      if (text !== null) localStorage.setItem(recordKey, JSON.stringify({ ...parseObject(text), closed: true, live: undefined }))
    } catch { /* the unsealed record still replays */ }
    live?.release()
    live = undefined
    if (!active) window.removeEventListener('pagehide', closeRecord)
  }

  function reopenRecord(event: PageTransitionEvent) {
    if (!event.persisted || !sealed) return
    tab = tabId()
    recordKey = QUEUE_PREFIX + tab
    durable = {}
    sealed = false
    writeOwn()
    void pull().catch(reportError)
  }

  function start() {
    active = true
    const refresh = () => { void read().then(display).catch(reportError) }
    const pullNow = () => { void pull().catch(reportError) }
    listener = listenToPrefs(refresh, pullNow)
    const visible = () => { if (document.visibilityState === 'visible') pullNow() }
    const every = window.setInterval(visible, PULL_MS)
    document.addEventListener('visibilitychange', visible)
    window.addEventListener('focus', visible)
    window.addEventListener('pagehide', closeRecord)
    window.addEventListener('pageshow', reopenRecord)
    window.addEventListener(PREFS_PULL_EVENT, pullNow)
    pullNow()
    return () => {
      active = false
      listener?.close()
      window.clearInterval(every)
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', visible)
      window.removeEventListener('focus', visible)
      if (!fallbackState) window.removeEventListener('pagehide', closeRecord)
      window.removeEventListener('pageshow', reopenRecord)
      window.removeEventListener(PREFS_PULL_EVENT, pullNow)
    }
  }

  function update(change: (current: Prefs) => Partial<Prefs>) {
    const next = { ...latest, ...change(latest) }
    const keys = changedKeys(latest, next)
    if (!keys.length) return
    stage(next, keys)
    latest = next
    keepOwn(WINDOW_KEYS.filter(key => keys.includes(key)), true)
    publish(next)
    if (keys.includes('timeZone') && sameStamp(durable.timeZone, entries.timeZone!)) {
      rejectionNote = undefined
      setZoneRejection(undefined)
    }
    const moved = move().catch(error => { reportError(error); return undefined })
    moving = moved
    void moved.finally(() => { if (moving === moved) moving = undefined })
    schedule(400)
  }

  return { start, update }
}

export function usePrefs() {
  const [initial] = useState(() => {
    const initial = initialPrefs(), own = readWindow()
    return { ...initial, own, prefs: { ...initial.prefs, ...own } }
  })
  const [prefs, setPrefs] = useState(initial.prefs)
  const [rejectedZone, setZoneRejection] = useState<string>()
  const [serverZone, setServerZone] = useState<{ name?: string; preference?: string }>()
  const [sync] = useState(() => createPrefsSync(initial, setPrefs, stored => {
    setServerZone(current => current?.name === stored.zone && current?.preference === stored.prefs.timeZone
      ? current : { name: stored.zone, preference: stored.prefs.timeZone })
  }, setZoneRejection))
  const confirmedZone = prefs.timeZone === serverZone?.preference && serverZone?.name && canFormat(serverZone.name) ? serverZone.name : undefined
  const effectiveZone = confirmedZone ?? pickZone(prefs.timeZone, serverZone?.name)
  useLayoutEffect(() => { setTetherZone(effectiveZone, !!confirmedZone) }, [confirmedZone, effectiveZone])
  useLayoutEffect(() => { showPrefs(prefs) }, [prefs])
  useLayoutEffect(() => () => showPrefs(undefined), [])
  useEffect(() => sync.start(), [sync])
  return [prefs, sync.update, rejectedZone] as const
}
