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
  const prefs = { ...DEFAULTS, ...parsed } as Prefs & { _at?: unknown }
  delete prefs._at
  // Devices that already showed the strip keep it through the upgrade.
  const recentMode = parsed.recentMode === 'strip' || (parsed.recentMode !== 'dropdown' && prefs.recentStrip === true) ? 'strip' : 'dropdown'
  return { ...prefs, recentTabs: Array.isArray(prefs.recentTabs) ? prefs.recentTabs : [],
    tabFit: prefs.tabFit === 'scroll' ? 'scroll' : DEFAULTS.tabFit, recentMode }
}

const SYNCED = ['pinned', 'sidePins', 'order', 'paneOrder', 'sort', 'colors', 'groups', 'groupOf', 'groupBy', 'seen', 'collapsed', 'showPaths', 'tmuxWords', 'liveReplyPreview', 'voiceOff', 'fridayActs', 'voiceSound', 'theme', 'scheme', 'drafts', 'archived', 'archivedTabs', 'hideHelpers', 'shownHelpers', 'hosts', 'layout', 'autoResume', 'attention', 'waitingOrder', 'imagePromptTuned', 'mainModel', 'activity', 'activityAgents', 'uiUsage', 'timeZone'] as const
type SharedKey = typeof SYNCED[number]
type Shared = Partial<Pick<Prefs, SharedKey>>
// User text and arrangements stay local after rejection; all other synced keys are settings.
const USER_CONTENT = new Set<SharedKey>(['pinned', 'sidePins', 'order', 'paneOrder', 'groups', 'groupOf', 'drafts', 'hosts', 'layout'])
const PENDING_KEY = 'tmux-chat.prefs.pending'
const REJECTED_KEY = 'tmux-chat.prefs.rejected'


type PrefKey = keyof Prefs
type Stamp = { at: number; tab: string }
interface Value extends Stamp { value: Prefs[PrefKey] }
interface Entry extends Value { state: 'queued' | 'rejected' }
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
interface QueueRecord { tab: string; w: number; closed: boolean; entries: Entries }
interface RecordCopy extends QueueRecord { key: string; text: string }

const QUEUE_PREFIX = 'tmux-chat.prefs.queue.'
const SYNCED_KEY = 'tmux-chat.prefs.synced'
const VERSION_KEY = 'tmux-chat.prefs.version'
const OLD_DRAFTS = 'tether.drafts'
const LEGACY: Stamp = { at: 0, tab: '' }
const EMPTY_MARKS: Marks = { keys: [] }
const prefKeys = (obj: object) => Object.keys(obj) as PrefKey[]
const isShared = (key: PrefKey): key is SharedKey => SYNCED.some(shared => shared === key)
const isPrefKey = (key: string): key is PrefKey => Object.prototype.hasOwnProperty.call(DEFAULTS, key) || key === 'timeZone'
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

// Cleared drafts are tombstones, and an old one does not need to be sent forever.
function mergeDrafts(stored: Prefs['drafts'], incoming: Prefs['drafts'], preferIncoming = false) {
  const merged = { ...stored }
  for (const [id, draft] of Object.entries(incoming)) {
    if (!merged[id] || draft.at > merged[id].at || (preferIncoming && draft.at === merged[id].at)) merged[id] = draft
  }
  return keptDrafts(merged)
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

function validDrafts(value: unknown): value is Prefs['drafts'] {
  return value !== null && typeof value === 'object' && !Array.isArray(value) &&
    Object.values(value).every(draft => draft && typeof draft.text === 'string' && Number.isFinite(draft.at))
}

function readCache(): Values {
  const raw = readObject(KEY)
  const values = normalizePrefs(raw)
  // These three preferences had a previous format, even when their keys were absent.
  if (raw.recentMode === undefined && raw.recentStrip === true) raw.recentMode = 'strip'
  const at = raw._at && typeof raw._at === 'object' ? raw._at as Record<string, unknown> : {}
  const entries: Values = {}
  for (const name of Object.keys(raw)) {
    if (!isPrefKey(name) || (name === 'drafts' && !validDrafts(raw[name]))) continue
    const stamp = at[name]
    const legacy = typeof stamp === 'number' && Number.isSafeInteger(stamp) && stamp >= 0
    const pair = Array.isArray(stamp) && Number.isSafeInteger(stamp[0]) && stamp[0] >= 0 && typeof stamp[1] === 'string'
    entries[name] = { at: legacy ? stamp : pair ? stamp[0] : 0, tab: pair ? stamp[1] : '', value: values[name] }
  }
  return entries
}

export function loadPending(): Shared {
  const raw = readObject(PENDING_KEY)
  return Object.fromEntries(SYNCED.filter(key => key in raw && (key !== 'drafts' || validDrafts(raw[key])))
    .map(key => [key, raw[key]])) as Shared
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

function readRecords(except?: string): RecordCopy[] {
  const records: RecordCopy[] = []
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const key = localStorage.key(i)
      if (!key?.startsWith(QUEUE_PREFIX) || key === except) continue
      const text = localStorage.getItem(key)
      if (text === null) continue
      let raw: Record<string, unknown>
      try { raw = parseObject(text) } catch { continue }
      const tab = raw.tab
      if (typeof tab !== 'string' || key !== QUEUE_PREFIX + tab || typeof raw.closed !== 'boolean' ||
        typeof raw.w !== 'number' || !raw.entries || typeof raw.entries !== 'object') continue
      const entries: Entries = {}
      for (const [name, entry] of Object.entries(raw.entries)) {
        if (!isPrefKey(name) || !entry || !Number.isSafeInteger(entry.at) || entry.at < 0 ||
          !['queued', 'rejected'].includes(entry.state) || (name === 'drafts' && !validDrafts(entry.value))) continue
        entries[name] = { value: entry.value, at: entry.at, tab: typeof entry.tab === 'string' ? entry.tab : tab, state: entry.state }
      }
      records.push({ key, text, tab, w: raw.w, closed: raw.closed, entries })
    }
  } catch { /* storage unavailable */ }
  return records
}

function mergeValue(key: PrefKey, current: Value | undefined, incoming: Value) {
  if (!current) return incoming
  const order = compare(incoming, current)
  if (!order) return current
  const newest = order > 0 ? incoming : current
  const older = order > 0 ? current : incoming
  if (key !== 'drafts' && key !== 'seen') return newest
  const value = key === 'drafts' ? mergeDrafts(draftValues(older.value), draftValues(newest.value), true) :
    mergeSeen(older.value as Prefs['seen'], newest.value as Prefs['seen'])
  return newest === current && !differs(value, current.value) ? current : { ...newest, value }
}

function moveEntries(snapshot: Snapshot, entries: Entries) {
  for (const key of prefKeys(entries)) {
    const entry = entries[key]!
    const current = snapshot.prefs[key]
    const next = mergeValue(key, current, entry)
    if (next === current) continue
    const { at, tab, value } = next
    snapshot.prefs[key] = { at, tab, value }
    if (!isShared(key)) continue
    const pending = snapshot.pending[key]
    if (pending && compare(pending, next) > 0) continue
    // An older record may add a different draft or seen mark. Keep any newer
    // queued intent, and do not turn a rejected draft into a queued edit.
    const state = pending && compare(entry, pending) <= 0 ? pending.state : entry.state
    if (key === 'drafts' && pending) {
      const draftRejections = snapshot.meta.rejected?.keys.includes('drafts')
      const queued = pending.state === 'queued' || entry.state === 'queued'
      const rejected = draftRejections || pending.state === 'rejected' || entry.state === 'rejected'
      if (queued && rejected) {
        // With a queued subset, the rejected conversations are the rest of the
        // prior local value. A later edit to another pane must not resend them.
        const held = pending.state === 'rejected' ? draftValues(pending.value) :
          draftRejections ? uncoveredDrafts(draftValues(pending.value), draftValues(current?.value ?? {})) : {}
        const refused = entry.state === 'rejected' ? mergeDrafts(held, draftValues(entry.value)) : held
        const candidates = mergeDrafts(
          pending.state === 'queued' ? draftValues(pending.value) : {},
          entry.state === 'queued' ? draftValues(entry.value) : {},
          compare(entry, pending) > 0,
        )
        const outgoing = Object.fromEntries(Object.entries(candidates).filter(([id, draft]) =>
          !refused[id] || draft.at > refused[id].at))
        if (coversDrafts(outgoing, refused)) setMarks(snapshot, [], ['drafts'])
        else setMarks(snapshot, ['drafts'], [])
        snapshot.pending.drafts = Object.keys(outgoing).length
          ? { at, tab, value: outgoing, state: 'queued' }
          : { at, tab, value, state: 'rejected' }
        continue
      }
    }
    snapshot.pending[key] = { at, tab, value, state }
    if (state === 'queued') setMarks(snapshot, [], [key])
    else setMarks(snapshot, [key], [])
  }
}

function overlay(base: Values, records: RecordCopy[]): Values {
  const result = { ...base }
  for (const record of records) {
    for (const key of prefKeys(record.entries)) result[key] = mergeValue(key, result[key], record.entries[key]!)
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
  return { prefs, pending, meta: {
    version: Number.isFinite(version) ? version : undefined,
    synced: readText(SYNCED_KEY) === '1',
    rejected,
  } }
}

function tabId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')
}

function applyRecords(snapshot: Snapshot, records: RecordCopy[]) {
  for (const record of records) {
    moveEntries(snapshot, record.entries)
    if (record.closed) snapshot.meta['applied:' + record.key] = record.text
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
  applyRecords(snapshot, readRecords())
  snapshot.meta.browser = tabId()
  snapshot.meta.migrated = true
  return snapshot
}

const db = createPrefsStore(migrate)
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
      return [key, [at, tab]]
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

export function useStoredPrefs(): Prefs {
  const [prefs, setPrefs] = useState(() => initialPrefs().prefs)
  useEffect(() => {
    let active = true
    const refresh = () => {
      void db.run('readonly', rows => snapshotPrefs(rows as Snapshot)).then(next => {
        if (active) setPrefs(next ?? initialPrefs().prefs)
      }).catch(reportError)
    }
    const listener = listenToPrefs(refresh)
    refresh()
    return () => { active = false; listener.close() }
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

function coversDrafts(cover: Prefs['drafts'], drafts: Prefs['drafts']) {
  return Object.entries(keptDrafts(drafts)).every(([id, draft]) => {
    const saved = cover[id]
    return saved && (saved.at > draft.at || (saved.at === draft.at && saved.text === draft.text))
  })
}

function uncoveredDrafts(confirmed: Prefs['drafts'], drafts: Prefs['drafts']) {
  return Object.fromEntries(Object.entries(drafts).filter(([id, draft]) =>
    !coversDrafts(confirmed, { [id]: draft })))
}

function queuedEntries(snapshot: Snapshot, exclude: Entries) {
  const sent: Entries = {}
  for (const key of SYNCED) {
    const entry = snapshot.pending[key]
    if (entry?.state === 'queued' && !exclude[key]) sent[key] = entry
  }
  return sent
}

function applyServer(snapshot: Snapshot, stored: Stored, fresh: () => Stamp, clearSettings: boolean) {
  const marks = snapshot.meta.rejected ?? EMPTY_MARKS
  for (const key of SYNCED) {
    const entry = snapshot.pending[key]
    if (key === 'drafts' && stored.prefs.drafts) {
      const remote = stored.prefs.drafts
      const local = draftValues(snapshot.prefs.drafts?.value ?? {})
      if (entry?.state === 'rejected') {
        const rejected = draftValues(entry.value)
        if (!coversDrafts(remote, rejected)) {
          const others = Object.fromEntries(Object.entries(remote).filter(([pane]) => !(pane in rejected)))
          const value = mergeDrafts(local, others)
          if (differs(value, local)) snapshot.prefs.drafts = { ...snapshot.prefs.drafts!, value }
          continue
        }
        delete snapshot.pending.drafts
        setMarks(snapshot, [], ['drafts'])
      }
      const value = mergeDrafts(remote, local, true)
      if (!entry && !marks.keys.includes('drafts') &&
        Object.entries(local).some(([id, draft]) => draft.at > (remote[id]?.at ?? 0) && (draft.text || id in remote))) {
        moveEntries(snapshot, { drafts: { ...fresh(), value, state: 'queued' } })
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
  initial: ReturnType<typeof initialPrefs>,
  publish: (prefs: Prefs) => void,
  rememberZone: (stored: Stored) => void,
  setZoneRejection: (zone: string | undefined) => void,
) {
  let tab = tabId()
  let recordKey = QUEUE_PREFIX + tab
  let latest = initial.prefs
  let seenAt = 0
  const entries: Entries = {}
  let durable: Entries = {}
  let selected: Prefs['selected'] | undefined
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
    const prefs = snapshotPrefs(snapshot)
    Object.assign(prefs, entryValues(entries))
    prefs.drafts = mergeDrafts(draftValues(snapshot.prefs.drafts?.value ?? {}), prefs.drafts, true)
    if (selected !== undefined) prefs.selected = selected
    if (changedKeys(latest, prefs).length) {
      latest = prefs
      publish(prefs)
    }
    if (snapshot.meta.rejected?.zone && rejectionNote === undefined && !entries.timeZone && !snapshot.pending.timeZone) rejectionNote = snapshot.meta.rejected.zone
    setZoneRejection(rejectionNote)
  }

  function writeOwn() {
    if (sealed) return false
    try {
      if (prefKeys(entries).length) {
        const record: QueueRecord = { tab, w: Date.now(), closed: false, entries }
        localStorage.setItem(recordKey, JSON.stringify(record))
      } else if (prefKeys(durable).length) localStorage.removeItem(recordKey)
      durable = { ...entries }
      return true
    } catch { return false }
  }

  function stage(next: Prefs, keys: PrefKey[]) {
    const stamp = fresh()
    for (const key of keys) {
      const value = key === 'drafts' ? keptDrafts(next.drafts) : next[key]
      entries[key] = { ...stamp, value, state: 'queued' }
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
        meta: { ...base.meta, browser: undefined },
      }
    }
    fallbackState.prefs = overlay({ ...fallbackState.prefs, ...readCache() }, readRecords())
    return fallbackState
  }

  async function read() {
    const result = await db.run('readonly', rows => rows as Snapshot)
    return result ?? fallbackSnapshot()
  }

  function pendingTimer(snapshot: Snapshot, delay: number) {
    if (active && !sealed && (prefKeys(unqueued()).length || SYNCED.some(key => snapshot.pending[key]?.state === 'queued'))) schedule(delay)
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
    for (const key of SYNCED) if (own[key]) fallback.pending[key] = own[key]
    writeSnapshot(fallback)
    return fallback
  }

  function schedule(delay: number) {
    window.clearTimeout(timer)
    timer = window.setTimeout(flush, delay)
  }

  function accept(snapshot: Snapshot, sent: Entries, before: number | undefined, stored?: Stored, error?: unknown, restore = false) {
    const retained = stored ? undefined : rejectedKeep(entryValues(sent), error)
    const accepted: SharedKey[] = []
    const refused: SharedKey[] = []
    const missing: SharedKey[] = []
    for (const key of SYNCED) {
      const entry = sent[key]
      const current = snapshot.pending[key]
      if (!entry || !current || !sameStamp(current, entry)) continue
      if (key === 'drafts' && !coversDrafts(draftValues(entry.value), draftValues(current.value))) continue
      if (stored) {
        delete snapshot.pending[key]
        if (key === 'drafts' && snapshot.meta.rejected?.keys.includes('drafts')) {
          const confirmed = mergeDrafts(draftValues(entry.value), stored.prefs.drafts ?? {})
          const remaining = uncoveredDrafts(confirmed, draftValues(snapshot.prefs.drafts?.value ?? {}))
          if (Object.keys(remaining).length) {
            snapshot.pending.drafts = { ...current, value: remaining, state: 'rejected' }
            continue
          }
        }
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
    const applied = stored && !staleReply(stored, before, snapshot.meta.version)
    if (applied) applyServer(snapshot, stored, fresh, restore)
    return { snapshot, applied, missing, refusedZone: refused.includes('timeZone') ? sent.timeZone?.value as string : undefined }
  }

  function consumeFallback(sent: Entries, snapshot: Snapshot) {
    let changed = false
    for (const key of SYNCED) {
      const entry = sent[key]
      if (!entry || !sameStamp(entries[key], entry)) continue
      const pending = snapshot.pending[key]
      if (!pending) { delete entries[key]; changed = true }
      else if (pending.state === 'rejected') { entries[key] = pending; changed = true }
    }
    if (changed) writeOwn()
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
    }
    const result = await db.run('readwrite', rows => edit(rows as Snapshot), committed)
    if (result) return result
    const next = edit(fallbackSnapshot())
    consumeFallback(sent, next.snapshot)
    committed(next)
    return next
  }

  async function flush(): Promise<boolean> {
    if (!active || busy || sealed) return false
    busy = true
    try {
      await moving
      if (prefKeys(entries).length) await move(false, true)
      const picked = await read()
      const before = picked.meta.version
      const sent = queuedEntries(picked, unqueued())
      if (!active || sealed || !prefKeys(sent).length) return false
      window.clearTimeout(timer)
      timer = 0
      const changes = entryValues(sent) as Shared
      if (changes.drafts) changes.drafts = keptDrafts(changes.drafts)
      const stamps = Object.fromEntries(prefKeys(sent).map(key => [key, [sent[key]!.at, sent[key]!.tab] as [number, string]]))
      let stored: Stored | undefined
      let error: unknown
      try { stored = await requestStored({ changes, stamps, browser: picked.meta.browser }) } catch (cause) { error = cause }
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
          moveEntries(snapshot, { [key]: { ...stamp, value: choices[key], state: 'queued' } })
        }
        snapshot.meta.synced = true
      }
      applyServer(snapshot, stored, fresh, true)
      return { snapshot, applied: true, firstSync }
    }
    const committed = (result: ReturnType<typeof edit>) => {
      if (!active || !result.applied) return
      lastServer = stored
      rememberZone(stored)
      writeSnapshot(result.snapshot)
    }
    const result = await db.run('readwrite', rows => edit(rows as Snapshot), committed)
    if (result) return result
    const next = edit(fallbackSnapshot())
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
        if (selected === undefined) selected = latest.selected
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
      if (result.firstSync) await flush()
      else pendingTimer(result.snapshot, 400)
    } catch {
      if (previous) pendingTimer(previous, 400)
    }
  }

  function closeRecord() {
    if (sealed) return
    sealed = true
    try {
      const text = localStorage.getItem(recordKey)
      if (text !== null) localStorage.setItem(recordKey, JSON.stringify({ ...parseObject(text), closed: true }))
    } catch { /* the unsealed record still replays */ }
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
      window.removeEventListener('pagehide', closeRecord)
      window.removeEventListener('pageshow', reopenRecord)
      window.removeEventListener(PREFS_PULL_EVENT, pullNow)
    }
  }

  function update(change: (current: Prefs) => Partial<Prefs>) {
    const next = { ...latest, ...change(latest) }
    const keys = changedKeys(latest, next)
    if (!keys.length) return
    stage(next, keys)
    if (keys.includes('selected')) selected = next.selected
    latest = next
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
  const [initial] = useState(initialPrefs)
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
  useEffect(() => sync.start(), [sync])
  return [prefs, sync.update, rejectedZone] as const
}
