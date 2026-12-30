import type { Sleeping } from './sleep'
import { fmtDate, fmtTime, sameDay } from './zone'
import type { StackColor } from './groups'
import type { QueueEntry } from './queueMatch'

export type Agent = 'claude' | 'codex' | 'antigravity' | 'shell'
/** Omit browser for the existing test browser. Approved signed tabs use mode: 'agent'. */
export type BrowserId = 'test' | 'signed' | 'chrome'
export type SignedBrowserSource = 'chrome' | 'server'
export interface BrowserSelection { browser?: BrowserId }
export interface BrowserAvailability { id: BrowserId; label: string; running: boolean; available: boolean; reason: string }
export interface BrowserTab {
  id: string; url: string; title: string; preset: string; mode: 'private' | 'saved' | 'agent'
  width: number; height: number; touch: boolean
  owner?: { pane: string | null }; controller?: 'user' | 'agent'
  grant?: { id: string; expires: number }
}
export interface SignedBrowserRequest {
  browser: SignedBrowserSource
  id: string; pane: string; agent: string; reason: string; minutes: number; url: string | null; created: number
}
export interface SignedBrowserGrant {
  browser: SignedBrowserSource
  id: string; pane: string; agent: string; tab: string; expires: number; reason: string
  auto?: boolean
  mcp?: boolean
}
export interface SignedBrowserEnded {
  id: string; pane: string; agent: string; browser: SignedBrowserSource; reason: string; message: string; at: number
}
/** Signed-in browser panel state. No CDP token is exposed to the panel. */
export interface SignedBrowserAccess {
  browser: 'signed'; requests: SignedBrowserRequest[]; grants: SignedBrowserGrant[]; ended: SignedBrowserEnded[]
  auto?: boolean
  mcp?: boolean
}
/** POST signed/dismiss {id} removes an ended row and returns SignedBrowserAccess. */
export interface SignedBrowserDismiss { id: string }
export interface SignedBrowserDecision { id: string; minutes?: number }
export type SignedBrowserAskResult = { ok: true; browser: SignedBrowserSource; cdp: string; tab: string; expires: number; mcp?: boolean }
  | { ok: false; reason: 'denied' | 'timeout' | 'request failed' }
/** POST extension/pair {}, authenticated with the normal Tether cookie, Origin and write header. */
export interface BrowserExtensionPair { code: string; expires: number }
/** POST extension/exchange, from the extension Origin. Consumes the code once. */
export interface BrowserExtensionExchange { code: string; name: string }
export interface BrowserExtensionCredential { id: string; token: string }
/** GET extension/devices returns BrowserExtensionDevice[]. No credential hashes or tokens. */
export interface BrowserExtensionDevice {
  id: string; name: string; connected: boolean; lastSeen: number; chrome: string
}
/** POST extension/revoke returns the remaining devices, after disconnect and grant revocation. */
export interface BrowserExtensionRevoke { id: string }
export interface BrowserExtensionDevices { devices: BrowserExtensionDevice[] }
export interface SignedBrowserAsk {
  text: string; pane?: string; minutes?: number; url?: string; browser?: 'auto' | SignedBrowserSource
}
/** WSS extension/connect. Authenticate in the first frame; credentials never enter the URL.
 * Panel timestamps use Unix seconds. The extension's grant expires value uses Unix milliseconds. */
export type BrowserExtensionMessage =
  | { type: 'hello'; token: string; chrome: string }
  | { type: 'ready' | 'ping' | 'pong'; epoch: string }
  | { type: 'grant'; epoch: string; id: string; reason: string; minutes: number; url: string | null }
  | { type: 'granted'; epoch: string; id: string; tab: number; target: string; expires: number }
  | { type: 'command'; epoch: string; id: string; grant: string; tab: number; method: string; params: Record<string, unknown> }
  | { type: 'result'; epoch: string; id: string; result: Record<string, unknown> }
  | { type: 'error'; epoch: string; id: string | null; code: string; message: string }
  | { type: 'end'; epoch: string; id: string }
  | { type: 'ended'; epoch: string; id: string; tab?: number; reason: string }
  | { type: 'event'; epoch: string; grant: string; tab: number; method: string; params: Record<string, unknown> }
  | { type: 'tab'; epoch: string; grant: string; tab: number; url: string; title: string }
export interface BrowserTabs extends BrowserSelection {
  running: boolean; version: number; tabs: BrowserTab[]; browsers: BrowserAvailability[]
  presets: { id: string; label: string; width: number; height: number; touch: boolean }[]
  nav?: { back: boolean; forward: boolean }
  requests?: SignedBrowserRequest[]; grants?: SignedBrowserGrant[]; ended?: SignedBrowserEnded[]
}
/** SSE tabs events carry the selected browser's state, without the browser switch list. */
export type BrowserStreamTabs = Omit<BrowserTabs, 'browsers'>
export interface BrowserFrame extends BrowserSelection { seq: number; width: number; height: number; top: number; jpeg: string }
export interface StallAlert {
  kind: 'silent_working' | 'tool_loop' | 'spend_breach'
  label: string
  detail: string
  since?: number
  quiet_seconds?: number
  tool?: string
  count?: number
}
export interface CollisionPeer {
  pane: string
  name: string
  worktree?: string
  state?: string
}
export interface PaneCollision {
  repo: string
  files: string[]
  file_count: number
  severity: 'high' | 'warn'
  same_checkout: boolean
  peers: CollisionPeer[]
}
export interface CollisionGroup {
  repo: string
  repo_root?: string
  files: string[]
  file_count: number
  severity: 'high' | 'warn'
  same_checkout: boolean
  panes: (CollisionPeer & { folder?: string })[]
}
export interface BrokenOutcome {
  id: string
  project: string
  scope: string
  title: string
  summary: string
  updated_at: number
  watch_id?: string | null
  cwd?: string
}
export type ReviewVerdict = 'approved' | 'approved_outdated' | 'reviewing' | 'changes' | 'stalled' | 'paused' | 'held' | 'waiting'
export type ReviewSummaryStatus = 'approved' | 'partial' | 'outdated' | 'reviewing' | 'changes' | 'stalled' | 'paused' | 'waiting'
export interface ReviewSummaryItem {
  pane: string
  name: string
  agent: string
  verdict: ReviewVerdict
  label: string
  commit?: string | null
  preview?: string
}
export interface ReviewSummary {
  total: number
  approved: number
  outdated: number
  reviewing: number
  changes: number
  stalled: number
  paused: number
  status: ReviewSummaryStatus
  label: string
  reviewers: ReviewSummaryItem[]
}

export interface Pane {
  holdEpoch?: string
  id: string
  tmux_session: string
  label: string
  agent: Agent
  dir: string
  state: string
  writable: boolean
  thread: string | null
  approval: unknown
  pane_name?: string
  tmux_pane_name?: string  // the raw tmux name (@chat_name); pane_name is empty when a newer /rename wins
  group?: string  // the group id (tmux option @group, server/groups.py); empty or unknown = Unstacked
  worktree?: string  // the branch, when Tether started this tab in a new worktree (tmux option @worktree)
  coordinator?: 'all' | 'needs' | 'off'  // this tab coordinates its tmux session and gets these updates (server/coordinator.py)
  captain?: string  // this tab is the Captain of this project (server/captain_tab.py)
  role?: 'advisor'  // a helper tab that answers another tab's questions (server delegate.ROLES)
  pane_icon?: string  // tmux option @chat_icon: a lucide icon name, or svg-<name> for an icon Claude drew (Sidebar.tsx AgentIcon)
  agent_name?: string  // the Claude or Codex session name (/rename); shown when the pane has no Tether name
  codex_profile?: string | null  // a Codex pane started with `codex -p foundry`: 'foundry'. null = the ChatGPT plan
  agy_mode?: 'auto' | 'accept-edits' | 'plan' | 'default'  // Antigravity active or launch mode (B1285)
  agy_launch_notice?: string  // Antigravity Default-mode fallback (B1311), sandbox failure alert (B1514), or quiet unchecked notice (B1523)
  agy_credential?: 'vertex' | 'gemini-key' | null  // Antigravity credential route from the live process
  agent_channel?: 'acp' | 'tui'  // acp: a direct connection without a terminal screen (Antigravity B1363, Claude B1774, Codex B1822)
  can_direct?: boolean  // a terminal Claude or Codex tab that this server can switch to a direct connection
  acp_note?: string  // Antigravity ACP file-edit behavior notice (B1363)
  since?: number | null
  finished?: number | null
  context_percent?: number | null
  tasks?: string[]  // background work from Claude's footer: "1 shell", "1 monitor"
  backgroundWait?: boolean  // B1368: state Working, shown Idle (paneState.shownState)
  crons?: PaneCron[]  // Claude's session cron jobs (CronCreate), from its last Stop hook (server/claude_hooks.crons)
  attention?: Attention | null
  needs?: Needs | null  // a one-line summary while the pane waits on you (the desktop "Needs you" list)
  ask?: Ask | null  // Attention mode: the ask that waits on you until you answer it (server/attention.py)
  reviewers?: string[]
  reviewers_paused?: string[]  // the panes that review each finished turn of this one (server/review_links.py)
  reviewers_held?: string[]  // linked reviewers whose new review requests wait for resume (B591)
  review_grant?: { rounds: number; limit: number; token: string; thread: string | null }
  review_stalls?: ReviewStall[]  // reviews of this tab that Tether could not read; the card survives a lost push (B1051)
  parent?: string  // the tab that started this one, from @tether_helper (server/helper_tabs.py)
  reported?: number  // when this tab's last reply reached the tab that started it (B1244, helper_tabs.mark_reported)
  watches?: PaneWatch[]  // the watches this tab owns that are on (B1244, server.listing_watches)
  opened_by?: { pane: string; name: string | null; live: boolean }  // the tab that ran `start` for this one (B400)
  owner?: string  // the live tab that owns this tab's work; the tab nests under it (B400)
  helper?: boolean  // an agent opened it for its own work; "Hide agent helper tabs" may hide it (helperTabs.ts)
  task?: string
  task_role?: string
  task_depth?: 1 | 2
  answer_digest?: string
  from?: { pane: string; name: string; live: boolean }
  done?: true
  done_mark?: true
  done_by?: 'user' | 'agent'  // who set the manual Done mark (server/task_tree.py annotate_done)
  moved_by?: 'user'
  escalated?: boolean  // its owner sent a paused review to you (agent_tab_cli.py escalate)
  brief?: TabBrief | null  // the AI name and description of this conversation (server/tab_brief.py)
  sleeping?: Sleeping | null  // Tether ended the agent to free memory; Wake brings it back (sleep.ts, B577)
  keep_awake?: boolean  // the user said never to put this tab to sleep
  stall?: StallAlert | null
  collision?: PaneCollision | null
  review_summary?: ReviewSummary | null
  not_checked?: string | null
}
/** A watch this tab owns (server/watches.py, B1244): its state and the time of its last event in Unix seconds. */
export interface PaneWatch { id: string; name: string; state: 'running' | 'backoff' | 'off' | 'failed'; last_event_at: number | null }
/** A session cron job. every: the schedule in words; next: the next run in Unix seconds, approximate (Claude Code adds jitter). */
export interface PaneCron { id: string; label: string; every: string; next?: number }
export interface FooterCron extends PaneCron { schedule: string; recurring: boolean }
// A clock time for a Unix second: "14:05" today, "Wed 09:00" within a week, else the date.
export const cronTime = (seconds: number, now = Date.now()) => {
  const at = seconds * 1000
  const time = fmtTime(at, { hour: '2-digit', minute: '2-digit' })
  if (sameDay(at, now)) return time
  if (at - now < 6 * 86400000) return `${fmtDate(at, { weekday: 'short' })} ${time}`
  return `${fmtDate(at, { day: 'numeric', month: 'short' })} ${time}`
}
export const cronsLabel = (crons: { label: string }[]) => crons.length === 1 ? crons[0].label : `${crons.length} scheduled jobs`
// One line per job for a tooltip or a screen reader: name, schedule, next run.
export const cronSummary = (crons: PaneCron[]) => crons.map(job => [job.label, job.every, job.next != null ? `next about ${cronTime(job.next)}` : ''].filter(Boolean).join(' · ')).join('; ')
/** The last run of each cron job in this conversation: when it fired, the notice id, and the agent's last words in that turn. */
export interface ScheduledRun { at: string; message: string; result: string }
/** state: running while the model writes; off when no model may be used; skipped when the chat was too long when first seen. at: Unix seconds. */
export interface TabBrief { name?: string; description?: string; description_by?: 'ai' | 'user'; state?: 'running' | 'done' | 'failed' | 'off' | 'skipped'; error?: string; at?: number }
/** A backlog item that names this tab or chat (server/backlog.py linked). */
export interface TabBriefLink { id: string; title: string; state: 'doing' | 'added' | 'done'; open: boolean }
export interface Needs { kind: 'approval' | 'plan' | 'question'; text: string }
// since and snoozed_until are Unix seconds. next is the reply's "Next:" line or the prompt's question.
export interface Ask { pane: string; thread: string | null; since: number; next: string; kind: 'reply' | 'approval' | 'plan' | 'question' | 'alert'; opened: boolean; snoozed_until: number | null; urgent?: boolean
  /** The occurrence: a new turn that asks again gets a new id. Writes name it, so a stale page gets 409. */
  id?: string; asked_at?: number
  /** In Later: out of the queue until you put it back. by 'rule': the stale ask rule moved it (B335). */
  later?: { at: number; by: 'rule' | 'you'; entry?: string | null } | null }
// images: how many images the tool result holds (Claude's Read of a screenshot). GET tool-image serves them.
// artifact: a page Claude published with its Artifact tool. url: the claude.ai link; path: the local HTML file it came from.
export interface ToolArtifact { url: string; path: string; title: string }
export interface ToolSummary { id: string; name: string; title: string; is_error: boolean; status: 'pending' | 'complete'; images?: number; description?: string; note?: string; started?: string; ended?: string; artifact?: ToolArtifact }
export interface ToolDetail extends ToolSummary { detail: string; format: 'text' | 'diff'; truncated: boolean }
export interface AdvisorCall { id: string; model?: string; status: 'pending' | 'answered' | 'error' | 'unknown'; error?: string; result_type?: string; started?: string; ended?: string }
export type StatusTab = { pane: string; session: string; thread: string | null }
export interface ChatMessage {
  id: string
  role: 'user' | 'assistant'
  text: string
  source?: 'tether'
  legacy?: true
  prompt?: 'status' | 'rules' | 'review' | 'agent-message'
  // An agent-message (B1395): sender is the sending tab's name; unavailable: Tether could not read the full text, so
  // text is the pointer line Claude got.
  sender?: string
  unavailable?: true
  tabs?: StatusTab[]
  kind?: 'actions' | 'advisor' | 'terminal' | 'notice' | 'peer' | 'watch' | 'side'
  quiet?: string
  watch?: string
  members?: ChatMessage[]
  watches?: string[]
  cycles?: number
  rearmed?: boolean
  // A folded run of session cron turns (watchCycles.ts); reported: the last turn went on to show more after the fold.
  schedule?: boolean
  reported?: boolean
  result?: string
  // The session cron job that started this turn ('Scheduled run' notice).
  cron?: string
  title?: string
  tools?: ToolSummary[]
  advisor?: AdvisorCall
  count?: string
  time: string
  images?: number  // Claude and Codex 0.177.3: images inside this user message. GET message-image serves them by image_key.
  image_key?: string
  agy_input?: string  // Fingerprint of the native prompt before display formatting.
  worked_ms?: number  // The last reply of a turn: how long the turn took, from the agent's transcript.
}
// Chat data comes from the server and is not trusted. A message needs a role and text to render or to match a send.
// Its optional fields must have their declared types, or the readers that walk them (tools, members) would throw.
const MESSAGE_FIELDS: Record<string, 'string' | 'number' | 'boolean'> = {
  id: 'string', kind: 'string', quiet: 'string', watch: 'string', result: 'string', cron: 'string', title: 'string',
  count: 'string', time: 'string', image_key: 'string', cycles: 'number', images: 'number', schedule: 'boolean',
  rearmed: 'boolean', reported: 'boolean', agy_input: 'string',
}
const TOOL_FIELDS: Record<string, 'string' | 'number' | 'boolean'> = {
  is_error: 'boolean', status: 'string', images: 'number', description: 'string', note: 'string', started: 'string', ended: 'string',
}
const isObject = (item: unknown): item is Record<string, unknown> => !!item && typeof item === 'object' && !Array.isArray(item)
const hasStrings = (item: Record<string, unknown>, keys: string[]) => keys.every(key => typeof item[key] === 'string')
const isArtifact = (item: unknown) => isObject(item) && hasStrings(item, ['url', 'path', 'title'])
/** Each entry cleaned; entries that clean to null drop out. The same array when every entry came back as itself.
 *  A rejected entry (null in, null out) counts as a change, and so does a hole in a sparse array. */
function cleanEach<T>(list: unknown[], clean: (item: unknown) => T | null): T[] {
  const out: T[] = []
  let same = true
  for (let index = 0; index < list.length; index++) {
    const entry = index in list ? clean(list[index]) : null
    if (entry === null || entry !== list[index]) same = false
    if (entry !== null) out.push(entry)
  }
  return same ? list as T[] : out
}
/** The tool itself when valid, a copy without its wrong-type fields, or null when it has no id, name and title. */
const cleanTool = (item: unknown): ToolSummary | null => {
  if (!isObject(item) || !hasStrings(item, ['id', 'name', 'title'])) return null
  const bad = Object.entries(TOOL_FIELDS).filter(([key, type]) => item[key] !== undefined && typeof item[key] !== type).map(([key]) => key)
  if (item.artifact !== undefined && !isArtifact(item.artifact)) bad.push('artifact')
  if (!bad.length) return item as unknown as ToolSummary
  const rest = { ...item }
  for (const key of bad) delete rest[key]
  return rest as unknown as ToolSummary
}
const cleanAdvisor = (item: unknown) => {
  if (!isObject(item) || typeof item.id !== 'string' || !item.id
    || typeof item.status !== 'string' || !['pending', 'answered', 'error', 'unknown'].includes(item.status)) return undefined
  const bad = ['model', 'error', 'result_type', 'started', 'ended'].filter(key => item[key] !== undefined && typeof item[key] !== 'string')
  if (!bad.length) return item
  const rest = { ...item }
  for (const key of bad) delete rest[key]
  return rest
}
const isStringList = (item: unknown) => Array.isArray(item) && item.every(entry => typeof entry === 'string')
const STEP_STATUSES = new Set(['pending', 'in_progress', 'done', 'skipped', 'failed'])
const cleanStep = (item: unknown): ChatStep | null =>
  isObject(item) && typeof item.title === 'string' && item.title.trim()
    && typeof item.status === 'string' && STEP_STATUSES.has(item.status)
    ? item as unknown as ChatStep : null
function isStatusTabs(item: unknown): item is StatusTab[] {
  if (!Array.isArray(item)) return false
  for (const tab of item) {
    if (!isObject(tab) || !hasStrings(tab, ['pane', 'session']) || (tab.thread !== null && typeof tab.thread !== 'string')) return false
  }
  return true
}
/** The message itself when every field it has is the right type; a copy without the wrong fields when it has a role and
 *  text; else null. Bad tools drop out of the tool list, and bad members out of the member list. */
const cleanMessage = (item: unknown): ChatMessage | null => {
  if (!isObject(item) || typeof item.role !== 'string' || typeof item.text !== 'string') return null
  let copy: Record<string, unknown> | null = null
  const set = (key: string, value: unknown) => { copy ??= { ...item }; if (value === undefined) delete copy[key]; else copy[key] = value }
  for (const [key, type] of Object.entries(MESSAGE_FIELDS)) if (item[key] !== undefined && typeof item[key] !== type) set(key, undefined)
  if (item.source !== undefined && item.source !== 'tether') set('source', undefined)
  if (item.legacy !== undefined && item.legacy !== true) set('legacy', undefined)
  if (item.prompt !== undefined && !['status', 'rules', 'review', 'agent-message'].includes(item.prompt as string)) set('prompt', undefined)
  if (item.sender !== undefined && typeof item.sender !== 'string') set('sender', undefined)
  if (item.unavailable !== undefined && item.unavailable !== true) set('unavailable', undefined)
  if (item.tabs !== undefined && !isStatusTabs(item.tabs)) set('tabs', undefined)
  const advisor = cleanAdvisor(item.advisor)
  if (advisor !== item.advisor) set('advisor', advisor)
  if (item.tools !== undefined) {
    if (!Array.isArray(item.tools)) set('tools', undefined)
    else {
      const tools = cleanEach(item.tools, cleanTool)
      if (tools !== item.tools) set('tools', tools)
    }
  }
  if (item.members !== undefined) {
    const members = Array.isArray(item.members) ? cleanList(item.members) : undefined
    if (members !== item.members) set('members', members)
  }
  if (item.watches !== undefined && !isStringList(item.watches)) set('watches', undefined)
  return (copy ?? item) as unknown as ChatMessage
}
/** A list of clean messages. A list that is already clean comes back as the same array. */
const cleanList = (list: unknown[]): ChatMessage[] => cleanEach(list, cleanMessage)
/** The transcript of a chat answer, without entries that are not messages. An error body or an old server can send no
 *  list or another type; read that as empty. A valid list comes back as the same array, so memos keep it. */
export const chatMessages = (data: { messages?: unknown } | null | undefined): ChatMessage[] => {
  const list: unknown = data?.messages
  return Array.isArray(list) ? cleanList(list) : []
}
/** The same chat data with a clean transcript and step list. Valid data comes back as the same object. */
export const cleanChat = <T extends { messages?: unknown; steps?: unknown; steps_stale?: unknown }>(data: T | undefined): T | undefined => {
  if (!data) return data
  const messages = chatMessages(data)
  const steps = data.steps === undefined ? undefined : Array.isArray(data.steps) ? cleanEach(data.steps, cleanStep) : undefined
  const stepsStale = data.steps_stale === undefined ? undefined : typeof data.steps_stale === 'boolean' ? data.steps_stale : undefined
  if (messages === data.messages && steps === data.steps && stepsStale === data.steps_stale) return data
  const next = { ...data, messages }
  if (steps === undefined) delete next.steps
  else next.steps = steps
  if (stepsStale === undefined) delete next.steps_stale
  else next.steps_stale = stepsStale
  return next
}
/** The rows as the terminal shows them. `complete` is false when part of the text is scrolled away or collapsed;
 * `command` is true when the text starts with / or !, where Enter would run a command. Actions send `token` back. */
// `keys` is false when Tether does not send or clear from the chat for this agent yet (Antigravity): Open terminal only.
export interface InputDraft { text: string; rows: string[]; complete: boolean; command: boolean; keys: boolean; token: string }
export type ChatStepStatus = 'pending' | 'in_progress' | 'done' | 'skipped' | 'failed'
export interface ChatStep { title: string; status: ChatStepStatus }
export interface ChatData {
  holdEpoch?: string
  /** A hash of this payload. The chat stream takes it as `have` and skips sending the same payload again (B63). */
  version?: string
  login_result?: { phase: 'done' | 'failed' | 'unknown'; message: string }
  preview?: { text: string }
  // A `!` shell command that is still running in Claude Code, read from the screen (the transcript gets it only at the end).
  bang?: { command: string; output: string; seconds: number | null }
  messages: ChatMessage[]
  steps?: ChatStep[]
  steps_stale?: boolean
  busy: boolean
  thread: string | null
  pending_thread?: string | null  // Antigravity's process-bound identity before the first conversation.
  agent: Agent
  agent_channel?: 'acp' | 'tui'
  acp_note?: string
  agy_launch_notice?: string
  acp?: { instance?: string; session_id?: string; turn?: string | null; pending_count?: number; note?: string }
  writable: boolean
  session: string
  earlier: number
  limit: number
  state: string
  backgroundWait?: boolean  // B1368: state Working, shown Idle (paneState.shownState)
  approval: unknown
  plan?: { id: string; text: string } | null
  claude_name?: string | null  // Claude's own session name (/rename); null when it has none
  started?: string | null  // ISO time of the thread's first record; null when unknown
  attention?: Attention | null
  footer?: Footer
  mode?: 'auto' | 'accept-edits' | 'plan' | 'default'
  usage?: { billing?: 'Gemini API key' | 'Vertex AI · Friday Google Cloud project'; model?: string }
  scheduled?: Record<string, ScheduledRun>
  // Prompts waiting in Claude's input queue or Codex's pending input preview, from any sender.
  // null: Tether could not read Codex's screen, so the queue is unknown.
  queued?: QueueEntry[] | null
  // B1942, direct tabs: the ids of the last queued messages that a device took back unsent. A sent one is never here.
  queue_taken?: string[]
  sending?: boolean  // B1625, only with sends=1: the server still has a send to this pane open, or it ended in the last 5 s
  // B1659, only with sends=1: the ids of sends to this pane that may have reached the agent. The list is complete for
  // sends after enteredSince (server time, ms); a restart of the server clears it.
  entered?: string[]
  enteredSince?: number
  // Text left in the agent's own input box that nobody sent (B1172). Only on an idle pane, after it stays the same for 2 s.
  inputDraft?: InputDraft
  sleeping?: Sleeping | null  // a sleeping tab: the history comes from the transcript and takes no input until Wake
}
// free: Claude's own-answer row ("Type something."). The answer goes in the message box, not a tap.
export interface Choice { id: number; text: string; detail?: string; selected?: boolean; free?: boolean; placeholder?: string; preview?: string; kind?: 'option' | 'free' | 'chat' }
export interface ScreenBinding { screenPrompt?: string; screenKeys?: string[] }
export const screenKeysFor = (agent: Agent, card?: ScreenBinding | null) =>
  agent === 'claude' ? (card?.screenPrompt && card.screenKeys || []) : card?.screenKeys
/** showWhole: offer Yes only where the whole text is on screen, never from a one-line summary or by voice
 *  (Antigravity's "Run this command?", B1391, and "Allow calling this tool?", B1360). */
export interface Approval extends ScreenBinding {
  id: string | null; text_id?: string; text: string; actionable: boolean; options?: Choice[]
  showWhole?: boolean
  /** The rows the server answers Approve and Deny with (terminal_input.approval), or null when it offers none. */
  answers?: { approve: number | null; reject: number | null }
}
/** Claude's native question as the screen shows it now. Present only when the whole question is visible. checked = answer mark, selected = cursor. */
export interface AskCurrent { index: number; total: number; header: string; question: string; multi: boolean; options: { id: number; label: string; text: string; description: string; selected: boolean; checked?: boolean; kind: 'option' | 'free' | 'chat' }[]; tabs: { label: string; active: boolean; answered: boolean }[]; keys: string[] }
/** The row of the menu on screen that takes a typed answer. On a multi-select question Tether can type only into
 * Claude 2.1.346+'s "Type something else" row, which ticks it: Done then submits it with the other ticks. */
export const ownAnswerOption = (attention: Attention | null | undefined) =>
  attention?.reason === 'menu' && attention.menu_verified !== false
    ? attention.options?.find(option => option.free && (!attention.ask_current?.multi || option.placeholder === 'Type something else')) : undefined
export interface AskQuestion { question: string; header: string; multi: boolean; options: { label: string; description: string }[] }
/** Original hook questions use Claude's multiSelect field, unlike transcript AskQuestion. */
export interface AskBridgeQuestion { question: string; header?: string; multiSelect?: boolean; options: { label: string; description?: string; preview?: string }[] }
interface AskBridgeBase {
  id: string; nonce: string; waiting?: number; agent?: { type: string | null } | null; tool?: string
  choices: { id: string; label: string; tone: 'primary' | 'default' | 'danger' }[]
}
export type AskBridge = AskBridgeBase & (
  | { kind: 'ask'; questions: AskBridgeQuestion[] }
  | { kind: 'plan'; plan: string }
  | { kind: 'permission'; detail: {
      title: string; description?: string; command?: string; path?: string; preview?: string; truncated?: boolean
      flags?: { text: string; tone?: 'danger' }[]
    } }
)
export interface StructuredAnswer { selected?: string[]; other?: string }
export type StructuredMultiAnswer = StructuredAnswer
export interface AskAnswer { choice: string; answers?: Record<string, string | string[] | StructuredAnswer>; message?: string }
export const ASK_NO_LONGER_WAITING = 'This request is no longer waiting.'
export const BRIDGE_UPDATE_TEXT = 'Tether is updating. Wait a minute, then reload this page to answer.'

// server/ask_bridge.answer_input keys answers by question text and checks multi-select labels as a set.
// The server never sends a card without questions or with repeated question text or option labels.
function answerableQuestions(questions: { question: string, options: { label: string }[] }[]) {
  const unique = (values: string[]) => new Set(values).size === values.length
  return questions.length > 0 && unique(questions.map(question => question.question))
    && questions.every(question => unique(question.options.map(option => option.label)))
}

function validateAskBridge(attention: unknown): AskBridge | 'mismatch' | undefined {
  if (!isObject(attention) || !('askBridge' in attention)) return undefined
  const ask = attention.askBridge
  const optionalStrings = (item: Record<string, unknown>, keys: string[]) =>
    keys.every(key => item[key] === undefined || typeof item[key] === 'string')
  if (!isObject(ask) || !hasStrings(ask, ['id', 'nonce']) || !optionalStrings(ask, ['tool'])
      || (ask.waiting !== undefined && !Number.isFinite(ask.waiting))
      || (ask.agent != null && (!isObject(ask.agent) || (ask.agent.type !== null && typeof ask.agent.type !== 'string')))
      || !Array.isArray(ask.choices) || !ask.choices.every(choice => isObject(choice)
        && hasStrings(choice, ['id', 'label'])
        && (choice.tone === 'primary' || choice.tone === 'default' || choice.tone === 'danger'))) return 'mismatch'
  switch (ask.kind) {
    case 'ask':
      if (!Array.isArray(ask.questions) || !ask.questions.every(question => isObject(question)
        && typeof question.question === 'string' && optionalStrings(question, ['header'])
        && (question.multiSelect === undefined || typeof question.multiSelect === 'boolean')
        && Array.isArray(question.options) && question.options.every(option => isObject(option)
          && typeof option.label === 'string' && optionalStrings(option, ['description', 'preview'])))
        || !answerableQuestions(ask.questions as { question: string, options: { label: string }[] }[])) return 'mismatch'
      break
    case 'plan':
      if (typeof ask.plan !== 'string') return 'mismatch'
      break
    case 'permission': {
      const { detail } = ask
      if (!isObject(detail) || typeof detail.title !== 'string'
          || !optionalStrings(detail, ['description', 'command', 'path', 'preview'])
          || (detail.truncated !== undefined && typeof detail.truncated !== 'boolean')
          || (detail.flags !== undefined && (!Array.isArray(detail.flags)
            || !detail.flags.every(flag => isObject(flag) && typeof flag.text === 'string'
              && (flag.tone === undefined || flag.tone === 'danger'))))) return 'mismatch'
      break
    }
    default: return 'mismatch'
  }
  return ask as unknown as AskBridge
}

export function normalizeBridge<T>(status: T): T {
  if (!isObject(status) || validateAskBridge(status.attention) !== 'mismatch') return status
  const id = isObject(status.attention) && typeof status.attention.id === 'string' ? status.attention.id : ''
  return { ...status, approval: null, plan: null,
    attention: { id, reason: 'prompt', text: BRIDGE_UPDATE_TEXT, bridgeMismatch: true } }
}

export function normalizeSessionBridges<T>(listing: T): T {
  if (!isObject(listing) || !Array.isArray(listing.sessions)) return listing
  const panes = listing.sessions
  const sessions = panes.map(normalizeBridge)
  return sessions.some((pane, index) => pane !== panes[index]) ? { ...listing, sessions } : listing
}

/** The only reader of the raw field. A payload that arrived without normalizeBridge and has a wrong shape reads as absent. */
export function bridgeOf(attention: Attention | null | undefined) {
  const ask = validateAskBridge(attention)
  return ask === 'mismatch' ? undefined : ask
}

export function bridgePromptText(ask: AskBridge, agentName = 'Claude') {
  if (ask.kind === 'ask') return `${agentName} has questions for you.`
  if (ask.kind === 'plan') return `${agentName} has a plan for you to review.`
  return `${agentName} needs your permission: ${ask.detail.title}.`
}

export function bridgeReplyNotice(ask: AskBridge, answer: AskAnswer, agentName = 'Claude') {
  if (ask.kind === 'permission' && !ask.agent && answer.choice === 'deny') return `Deny sent. Tell ${agentName} what to do instead.`
  if (ask.kind === 'plan' && answer.choice === 'revise') return `Sent. Tell ${agentName} what to change in the plan.`
  return ''
}

export interface BridgeNotice {
  id: string; nonce: string; thread: string | null; text: string
}

export function bridgeNoticeMatches(notice: BridgeNotice, data: ChatData) {
  if (notice.thread !== (data.thread ?? null)) return false
  const ask = bridgeOf(data.attention)
  return ask ? ask.id === notice.id && ask.nonce === notice.nonce
    : !data.approval && !data.plan && !data.attention
}

export function latestHoldEpoch(status?: string, footer?: string) {
  if (!status || !footer) return status ?? footer
  const [statusBoot, statusCount] = status.split(':')
  const [footerBoot, footerCount] = footer.split(':')
  // A boot token has no ordering. Use the conversation status if the server restarted between reads.
  return statusBoot === footerBoot && Number(footerCount) > Number(statusCount) ? footer : status
}

export async function postAskAnswer(api: Api, session: string, thread: string | null, ask: AskBridge, answer: AskAnswer,
  requestId: string = crypto.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`) {
  const body: AskAnswerRequest = { session, thread, id: ask.id, nonce: ask.nonce, requestId, ...answer }
  const result = await api<AskAnswerResult>('ask-answer', body)
  if (result?.status !== (answer.choice === 'handoff' ? 'handoff' : 'submitted')) throw new Error('Could not send the answer.')
  return result
}

export function askAnswerError(failure: unknown) {
  return failure instanceof ApiError && failure.status === 409 && !failure.hold ? ASK_NO_LONGER_WAITING : errorText(failure)
}
interface AskAnswerRequest extends AskAnswer { session: string; thread: string | null; id: string; nonce: string; requestId: string }
export interface AskAnswerResult { status: 'submitted' | 'handoff' }
/** ask: Claude's open question from the transcript, when the pane is too short to show all of it. */
export interface PickerItem { text: string; selected: boolean }
/** A key that a read-only panel's own footer offers. The server keeps the real key; the browser sends only the id. */
export interface PromptAction { id: string; label: string; key: string; enabled: boolean; disabledReason?: string }
/** Visible read state only. IDs are frame-local; focus indexes items. -1 means an unknown overflow count. */
export interface ChoiceState {
  selection: 'single' | 'multi'
  items: { id: number; text: string; detail?: string; selected: boolean; checked?: boolean; disabled?: boolean }[]
  focus: number | null
  filter: string | null
  tabs: { label: string; active: boolean }[] | null
  more_above: number
  more_below: number
  hints: string[]
}
// Claude's /permissions dialog as server/permissions_dialog.py reads it.
export interface PermissionsDialog { tabs: string[]; tab: string | null; lines: string[]; selected: number | null; hint: string; empty: boolean }
/** A Claude slash-command dialog read from the screen (server/claude_dialog.py). `hints` are the keys its footer offers. */
export interface DialogItem { text: string; value: string; mark: string; detail: string; selected: boolean }
export type DialogBlock = { type: 'text'; lines: string[]; dim: boolean; mono: boolean } | { type: 'heading'; text: string }
  | { type: 'facts'; rows: { label: string; value: string }[] } | { type: 'meter'; percent: number; text: string }
  | { type: 'tabs'; tabs: string[]; tab: string } | { type: 'scale'; options: string[]; value: string; ends: string[] }
  | { type: 'search'; placeholder: string; value: string; focused: boolean }
  | { type: 'heatmap'; months: [number, string][]; rows: { label: string; cells: string }[] } | { type: 'options'; options: string[]; value: string }
  | { type: 'shortcuts'; items: { keys: string; effect: string }[] } | { type: 'entries'; items: { title: string; lines: string[] }[] }
  | { type: 'list'; items: (DialogItem | { heading: string })[]; more_above: number; more_below: number }
export interface DialogHint { keys: { key: string; label: string }[]; effect: string; text: string; go?: boolean }
export interface ClaudeDialog { title: string; note?: string; tabs?: string[]; tab?: string; tab_focus?: boolean; blocks: DialogBlock[]; hints: DialogHint[]; focus: 'list' | 'search' | 'none'; mode: string; text: string }
export type DialogAction = { action: 'key'; key: string } | { action: 'row'; row: number; label: string; then?: 'Up' | 'Down' } | { action: 'tab'; tab: string } | { action: 'scale'; value: string } | { action: 'filter'; text: string } | { action: 'subtab'; tab: string } | { action: 'option'; value: string }
/** Codex's full-screen "Agent command center" (/agents or ←), read from the screen by server/codex_command_center.py. */
export interface CenterRow { name: string; truncated: boolean; mark: string; status: string | null; updated: string | null; selected: boolean; occurrence: number }
export interface CommandCenter { state: 'list' | 'help' | 'locked'; group: string | null; filters: { name: string; count: number; selected: boolean }[]
  /** title, count and total are null for rows whose group header is scrolled above the pane. */
  sections: { title: string | null; count: number | null; total: number | null; rows: CenterRow[] }[]; more_above: boolean; more_below: boolean; show_more: { selected: boolean; loading: boolean } | null
  details: { title: string; status: string | null; fields: { label: string; value: string }[]; blocks: { label: string; text: string }[] } | null
  back: boolean; message: string | null }
export interface Attention extends ScreenBinding { id: string; text: string; reason: 'menu' | 'prompt' | 'no-input-box' | 'panel' | 'picker' | 'info' | 'permissions' | 'side' | 'dialog' | 'command-center'; permissions?: PermissionsDialog; dialog?: ClaudeDialog; center?: CommandCenter;
  /** reason 'command-center' without center: the reader refused this layout ('blocked': a 🔒 card, a lock or a provider error). message names the Codex version. */
  unread?: { kind: 'list' | 'blocked'; message: string };
  menu_verified?: false | string;
  /** Codex's model list shows 8 rows at most: ↑ (above) and ↓ (below) mark the rows past the window. */
  window?: { above: boolean; below: boolean };
  /** The Codex folder trust card (B1170): the folder and the key Codex would trust (the Git root for a subfolder), as
   *  the screen shows them. Tether offers only Back; Trust stays in the terminal, so no quick answers. */
  trust?: { folder: string; target: string };
  bridgeMismatch?: true;
  /** reason 'side' (Claude's /btw): pending = no answer yet, markdown = text is the raw Markdown answer, fork = the fork key is offered. */
  pending?: boolean; markdown?: boolean; fork?: boolean;
  promptId?: string; revision?: string; requiresResponse?: boolean; body?: string; hints?: string[]; actions?: PromptAction[]; title?: string; subtitle?: string; items?: PickerItem[]; more_above?: number; more_below?: number; hint?: string; question?: string; options?: Choice[]; choice?: ChoiceState; ask?: { id: string; questions: AskQuestion[] }; askBridge?: AskBridge; ask_current?: AskCurrent; login?: { url: string; code: boolean; user_code?: string; message?: string } }
export type ChatAgent = 'claude' | 'codex'
export interface PastChat { id: string; agent: ChatAgent; title: string; dir: string | null; time: string; live: boolean; pane: string | null }
export type TemporaryMode = 'collapsed' | 'open' | 'hidden'
export interface HistoryDir { dir: string; count: number; temporary?: boolean }
export interface HiddenData { temporary: TemporaryMode; temporaryCount: number; dirs: { dir: string; count: number }[]; chats: { id: string; agent: ChatAgent; title: string; dir: string | null; time: string }[] }
export interface HistoryData { chats: PastChat[]; total: number; next: number | null; counts: { all: number; claude: number; codex: number }; dirs: HistoryDir[]; temporary?: TemporaryMode; hiddenCount?: number }
/** One plan limit (server/plan_usage.py). name: the agent's own wording (Claude /usage, Codex /status). headline: the
 * window a single figure shows (Claude's is_active pick; for Codex the most used). severity: Claude's own grade. */
export interface UsageWindow { label: string; percent: number; resets_at: number | null; name?: string; period?: string | null; headline?: boolean; severity?: string | null }
/** session_limit: true when the account has a session (Claude) or 5-hour (Codex) limit, false when the reply lists none, null when unknown. */
export interface UsageReport { windows: UsageWindow[]; reported_at: string | number | null; source?: 'live' | 'saved' | 'account'; session_limit?: boolean | null }
export interface SavedAccount { number: number; email: string | null; org?: string | null; plan?: string | null; active: boolean; disabled?: boolean; windows: { label: string; percent: number; resets_at: string | null }[] }
export interface SavedAccounts { available: boolean; claude: SavedAccount[]; codex: SavedAccount[] }
// The provider for new Codex panes. ready: Foundry's profile and key command look set up on the server; hint says what is missing.
type SpendTokens = Record<'input' | 'cached' | 'cache_write' | 'output' | 'requests', number>
type SpendWindow = { short: SpendTokens; long: SpendTokens }
export interface FoundrySpend {
  month: string; budget: number
  estimate: { tokens: SpendWindow; today_tokens: SpendWindow; sessions: number; usd: number | null; today_usd: number | null }
  bill: { state: 'ok'; usd: number; currency: string; checked: number } | { state: 'not-set-up' } | { state: 'error'; hint: string }
}
export interface CodexProvider { provider: 'plan' | 'foundry'; profile: string; model: string | null; ready: boolean; hint: string | null; everywhere?: boolean }
/** A stalled review (server/review_links.py stalled()): the reviewer pane, the review id and its latest reply's preview. */
export interface ReviewStall { reviewer: string; id: string; preview: string }
export interface AntigravityProvider {
  provider: 'google' | 'gemini'; key_set: boolean; key_checked: boolean; agy_installed: boolean; hint: string | null
  launch_mode?: 'auto' | 'default'; sandbox_available?: boolean; sandbox_reason?: string | null
  account_warning?: string | null
}
export interface UsageAccount { email: string | null; plan: string | null }
export interface UsageData { claude: UsageReport | null; codex: UsageReport | null; gemini?: UsageReport | null; accounts?: { claude: UsageAccount | null; codex: UsageAccount | null }; live_errors?: { claude?: string; codex?: string; gemini?: string } }
export interface AutoResumeData { failed: number; tabs: { thread: string; agent: string; name: string; folder: string; error: string; state: string }[] }
/** A group in a tmux session (session option @groups). `project` is its context bundle id, empty until made. */
export interface GroupInfo { id: string; name: string; project: string; color?: StackColor }
export interface SessionsData { sessions: Pane[]; default_thread: string | null; auto_resume?: AutoResumeData; groups?: Record<string, GroupInfo[]>; unstacked_at?: Record<string, number>; broken_outcomes?: BrokenOutcome[]; collisions?: CollisionGroup[] }
export interface AntigravityDelivery { after: number | null; since: number; key: string }

function readDelivery(value: unknown): AntigravityDelivery | null {
  if (!isObject(value)) return null
  const { after, since, key } = value
  if ((after !== null && (typeof after !== 'number' || !Number.isSafeInteger(after) || after < -1))
    || typeof since !== 'number' || !Number.isSafeInteger(since) || since <= 0
    || typeof key !== 'string' || !/^[a-f0-9]{64}$/.test(key)) return null
  return { after, since, key }
}

export class ApiError extends Error {
  status: number
  draft: boolean  // the agent's own input box has text that blocks this action
  approval: boolean  // the action needs a passkey approval (approval.ts)
  readonly code?: string
  readonly hold: boolean  // the Claude pane reservation or its epoch refused a write
  deliveryUnknown?: AntigravityDelivery | null
  unsent?: string  // an Antigravity send failed after its paste: text may still be in its input box (B1038)
  invalid?: Record<string, string[]>
  constructor(status: number, message: string, draft = false, approval = false, code?: string, deliveryUnknown?: AntigravityDelivery | null, hold = false,
    invalid?: Record<string, string[]>) {
    super(message)
    this.status = status
    this.draft = draft
    this.approval = approval
    this.code = code
    this.hold = status === 409 && hold
    this.deliveryUnknown = deliveryUnknown
    this.invalid = invalid
  }
}
/** timeout: milliseconds before the request gives up (10 s). A broadcast types into many panes one after another, so it waits longer.
 *  priority: 'low' for background polls the current view does not wait on, so they do not compete with chat on a slow link (B67). */
type Operation = { id: string; created: number; pickAge?: number }
export type Api = <T>(path: string, body?: unknown, signal?: AbortSignal, method?: 'DELETE', timeout?: number, priority?: RequestPriority, op?: Operation) => Promise<T>
export async function request<T>(path: string, body?: unknown, signal?: AbortSignal, method?: 'DELETE', timeout = 10000, priority?: RequestPriority, op?: Operation): Promise<T> {
  const raw = typeof Blob !== 'undefined' && body instanceof Blob  // background uploads send the image bytes as is
  const init: RequestInit = {
    method: method ?? (body === undefined ? 'GET' : 'POST'),
    credentials: 'same-origin',
    headers: body === undefined ? undefined : {
      'Content-Type': raw ? body.type || 'application/octet-stream' : 'application/json',
      'X-Codex-Mobile': '1',
      'X-Tether-Client': 'web',
      ...(op && { 'X-Tether-Op': op.id, 'X-Tether-Op-Created': String(op.created) }),
      ...(op?.pickAge !== undefined && { 'X-Tether-Pick-Age': String(op.pickAge) }),
    },
    body: body === undefined ? undefined : raw ? body : JSON.stringify(body),
    signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(timeout)]) : AbortSignal.timeout(timeout),
  }
  if (priority) init.priority = priority  // browsers without Fetch priority ignore it
  const response = await apiResponse(path, init, signal, !op)
  const failed = `Request failed (${response.status}). Please try again.`
  // For an outbox write, the rejection is known as soon as the 4xx headers arrive.
  const knownRejection = op && response.status >= 400 && response.status < 500
  const data = await response.json().catch(error => {
    if (op) {
      if (signal?.aborted) throw callerError(signal.reason, signal)
      if (knownRejection) return {}
      if (init.signal?.aborted) throw callerError(init.signal.reason, signal)
      if (error?.name !== 'SyntaxError') throw callerError(new NetworkError(error), signal)
      if (response.ok) throw new ApiError(response.status, 'Tether did not return a valid response.')
    }
    if (response.ok && error?.name !== 'SyntaxError') throw callerError(error, signal)
    if (response.ok && path.split('?')[0] === 'footer') throw error
    return {}
  })
  if (op) {
    if (signal?.aborted) throw callerError(signal.reason, signal)
    if (!knownRejection && init.signal?.aborted) throw callerError(init.signal.reason, signal)
    if (response.ok) announceApiSuccess()
  }
  if (init.method !== 'GET') announceUndo(response, data, path)
  if (!response.ok) {
    const invalid = data?.invalid
    const valid = invalid && typeof invalid === 'object' && !Array.isArray(invalid) &&
      Object.values(invalid).every(ids => Array.isArray(ids) && ids.every(id => typeof id === 'string'))
    const failure = new ApiError(response.status, data?.error || failed,
      data?.draft === true, data?.approval === 'required', typeof data?.code === 'string' ? data.code : undefined,
      path === 'message' && data?.delivery === 'unknown' ? readDelivery(data.evidence) : undefined, data?.hold === true, valid ? invalid : undefined)
    if (typeof data?.unsent === 'string' && data.unsent) failure.unsent = data.unsent
    throw failure
  }
  const endpoint = path.split('?', 1)[0]
  if (endpoint === 'chat' || endpoint === 'prompt-action') return normalizeBridge(data) as T
  if (endpoint === 'sessions') return normalizeSessionBridges(data) as T
  return data as T
}

/** A moved tab whose agent still runs with the project it started in (server tmux_merge.restart_info, B326). The page
 *  offers Restart in the same toast; restart-tab starts the agent again in place so it loads the session's project. */
export interface RestartOffer { pane: string; thread: string | null; project: string; name: string; session: string }
/** A step the server recorded in the undo history (undo_api.headers): the page offers Undo in a toast (Undo.tsx).
 *  id is '' when a move needs a restart but the server recorded no undo step. */
export interface UndoStep { id: string; label: string; restart?: RestartOffer; started?: StartedTab }
/** A tab that New task (or Send to a new tab) started in the background: the toast offers Open. */
export interface StartedTab { pane: string; name: string }
export const UNDO_EVENT = 'tether-undo-step'
export function restartOffer(data: unknown): RestartOffer | undefined {
  const offer = (data as { restart?: Partial<RestartOffer> } | null)?.restart
  if (!offer || typeof offer.pane !== 'string' || typeof offer.name !== 'string' || typeof offer.session !== 'string') return undefined
  return { pane: offer.pane, thread: typeof offer.thread === 'string' && offer.thread ? offer.thread : null,
    project: typeof offer.project === 'string' ? offer.project : '', name: offer.name, session: offer.session }
}
/** Only delegate starts a tab and leaves the person where they were; the other start routes open the new tab. */
function startedTab(path: string, response: Response, data: unknown): StartedTab | undefined {
  if (!response.ok || path !== 'delegate') return undefined
  const { pane, name } = (data ?? {}) as { pane?: unknown; name?: unknown }
  return typeof pane === 'string' && /^%\d+$/.test(pane) ? { pane, name: typeof name === 'string' ? name : '' } : undefined
}
function announceUndo(response: Response, data: unknown, path: string) {
  if (typeof window === 'undefined') return
  const id = response.headers.get('X-Tether-Undo') ?? ''
  const restart = response.ok && path !== 'undo' ? restartOffer(data) : undefined
  if (!id && !restart) return
  const started = id ? startedTab(path, response, data) : undefined
  let label = ''
  try { label = decodeURIComponent(response.headers.get('X-Tether-Undo-Label') ?? '') } catch { /* a bad label: use the plain one */ }
  window.dispatchEvent(new CustomEvent<UndoStep>(UNDO_EVENT, { detail: { id, label: label || 'Last step', ...(restart && { restart }), ...(started && { started }) } }))
}
/** A GET that the server can answer with 304 Not Modified. It sends the ETag of the last answer and returns the last
 *  data again when nothing changed, so a poll of an unchanged list moves no body bytes. `last` holds the state per caller. */
export async function requestIfChanged<T>(path: string, last: { tag?: string; data?: T }, signal?: AbortSignal, timeout = 10000): Promise<T> {
  const response = await apiResponse(path, {
    credentials: 'same-origin',
    cache: 'no-store',  // the browser's own cache must not answer; the tag below is the only cache
    headers: last.tag && last.data !== undefined ? { 'If-None-Match': last.tag } : undefined,
    signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(timeout)]) : AbortSignal.timeout(timeout),
  }, signal)
  if (response.status === 304 && last.data !== undefined) return last.data
  const data = await response.json().catch(error => {
    if (response.ok) throw callerError(error, signal)
    return {}
  })
  if (!response.ok) throw new ApiError(response.status, data?.error || `Request failed (${response.status}). Please try again.`)
  last.tag = response.headers.get('ETag') ?? undefined
  last.data = (path === 'sessions' ? normalizeSessionBridges(data) : data) as T
  return last.data
}
/** tmux session names: spaces are fine; tmux turns . and : into _, so they are refused. Same rule as the server. */
export const SESSION_NAME = /^[A-Za-z0-9](?:[A-Za-z0-9 _-]{0,62}[A-Za-z0-9_-])?$/
export const SESSION_NAME_HELP = 'Use 1–64 letters, numbers, spaces, hyphens, or underscores. Start with a letter or number.'

/** A chat the agent can copy with its history: Claude or Codex, after its first message. */
export const canFork = (pane: Pane) => (pane.agent === 'claude' || pane.agent === 'codex') && !!pane.thread

/** The browser could not reach Tether or receive its complete response. */
export class NetworkError extends Error {
  readonly cause: unknown
  constructor(cause: unknown) {
    super('Tether cannot reach the server. Check the connection.')
    this.name = 'NetworkError'
    this.cause = cause
  }
}

/** fetch(), but a rejection from fetch() itself (no answer at all) becomes a NetworkError.
 *  Timeouts and aborts keep their own names. Use it wherever a failure can reach errorText. */
export async function reach(input: RequestInfo | URL, init?: RequestInit) {
  try {
    return await fetch(input, init)
  } catch (error) {
    if (error instanceof TypeError) throw new NetworkError(error)
    throw error
  }
}

export const API_SUCCESS = 'tether-api-success'

const SERVER_CLOCK_OFFSET = 'tether.server-clock-offset'
let serverClockOffset = 0
try {
  const stored = Number(localStorage.getItem(SERVER_CLOCK_OFFSET))
  if (Number.isFinite(stored)) serverClockOffset = stored
} catch { /* A response can still supply the offset. */ }

/** The offsets that every reply since the last disagreement allows, in ms. Null until the first dated reply. */
let offsetRange: [number, number] | null = null

export function serverNow() {
  return Date.now() + serverClockOffset
}

/** The server wrote the Date header, cut to the second, between the send and the receipt. A reply that agrees with the
 *  earlier ones only narrows the range, so a slow reply does not move the estimate. A reply that disagrees, after a
 *  device or server clock change, starts a new range. */
function learnServerTime(serverTime: number, sent: number, received: number) {
  const low = serverTime - received, high = serverTime + 1000 - sent
  const agrees = offsetRange !== null && low <= offsetRange[1] && high >= offsetRange[0]
  offsetRange = agrees && offsetRange ? [Math.max(low, offsetRange[0]), Math.min(high, offsetRange[1])] : [low, high]
  const previous = serverClockOffset
  if (previous < offsetRange[0] || previous > offsetRange[1]) serverClockOffset = agrees
    ? Math.min(Math.max(previous, offsetRange[0]), offsetRange[1]) : low
  try { localStorage.setItem(SERVER_CLOCK_OFFSET, String(serverClockOffset)) } catch { /* Keep the offset in memory. */ }
  if (Math.abs(serverClockOffset - previous) > 1000 && typeof window !== 'undefined') window.dispatchEvent(new Event(CLOCK_CHANGED))
}

/** Sent when a reply moves the server-time estimate by more than a second. */
export const CLOCK_CHANGED = 'tether-clock-changed'

class CallerAbort extends Error {
  name = 'AbortError'
}

const callerError = (error: unknown, caller?: AbortSignal) =>
  caller?.aborted ? new CallerAbort('The request was stopped.', { cause: error }) : error

function announceApiSuccess() {
  if (typeof window !== 'undefined') window.dispatchEvent(new Event(API_SUCCESS))
}

async function apiResponse(path: string, init: RequestInit, caller?: AbortSignal, announce = true) {
  let response: Response
  const sent = Date.now()
  try {
    response = await reach(`/mobile/api/${path}`, init)
  } catch (error) {
    throw callerError(error, caller)
  }
  const serverTime = Date.parse(response.headers.get('Date') ?? '')
  // A reply from the HTTP cache has an old Date. Tether marks its live API replies no-store or no-cache.
  if (Number.isFinite(serverTime) && /no-store|no-cache/.test(response.headers.get('Cache-Control') ?? '')) {
    learnServerTime(serverTime, sent, Date.now())
  }
  if (announce && (response.ok || response.status === 304)) announceApiSuccess()
  return response
}

/** Only use this on a request failure. A known outcome or an explicit cancellation takes precedence over offline. */
export function noResponse(error: unknown) {
  if (error instanceof ApiError || error instanceof CallerAbort) return false
  const name = error instanceof Error ? error.name : ''
  // WebKit can reject with AbortError even when the request's own deadline aborted it.
  return name === 'NetworkError' || name === 'TimeoutError' || name === 'AbortError'
    || (typeof navigator !== 'undefined' && navigator.onLine === false)
}

/** What errorText says when there is no connection. */
export const NO_ANSWER = 'Tether cannot reach the server.'
/** What errorText says when the request ran out of time. The server can still be at work on it. */
export const SLOW_ANSWER = 'The server is slow to answer.'

/** A failure in words a person can act on. Deliberate cancellations and HTTP errors keep their own text. */
export function errorText(error: unknown) {
  if (noResponse(error)) {
    const offline = typeof navigator !== 'undefined' && navigator.onLine === false
    return !offline && error instanceof Error && error.name !== 'NetworkError' ? SLOW_ANSWER : NO_ANSWER
  }
  const codeError = [TypeError, ReferenceError, RangeError, SyntaxError, EvalError, URIError].some(kind => error instanceof kind)
  if (!codeError && error instanceof Error && error.message) return error.message
  console.error('Tether app error:', error)
  return `Something went wrong in Tether.${error instanceof Error && error.message ? ` (${error.name}: ${error.message})` : ''}`
}

// B1657: the message may have arrived, so no text may say that it did not.
export const DELIVERY_UNKNOWN = 'Delivery unknown. Open the chat to check before you send it again.'

export function prefixedErrorText(error: unknown, prefix: string) {
  const text = errorText(error)
  return (error instanceof ApiError && error.hold) || text === DELIVERY_UNKNOWN ? text : prefix + text
}
export interface CatalogItem { name: string; description: string; kind: 'builtin' | 'skill' | 'command'; aliases?: string[]; hint?: string; takesArg?: boolean; opens?: 'panel' | 'picker' | 'native' | 'refused' }
export interface Catalog { commands: CatalogItem[]; plugins: { name: string; source: string; enabled: boolean }[]; mcp: { name: string; source: string }[]; note: string }

export interface FooterAgent { name: string; task: string; detail: string; main: boolean }
export interface FooterTask { id: string; type?: string; status?: string; description?: string; command?: string; started?: number }
export const usageLabel = (label: string) => ({ '5h': '5-hour', '168h': 'Weekly', '7d': 'Weekly' })[label] ?? label
export const creditsLabel = (credits?: Footer['credits']) => credits?.unlimited ? 'Unlimited' : credits?.balance != null ? String(credits.balance) : ''
// The strip under Claude's input box: its suggested next prompt, notices, mode, status line and background agents.
export interface Footer { holdEpoch?: string; observed?: boolean; suggestion?: string; notices?: string[]; effort?: string; tier?: string; mode?: string; status?: string; agents?: FooterAgent[]; update?: string
  model?: string; advisor?: { model: string; name: string; source: 'tether' | 'claude'; problems: { code: string; text: string }[] } | null; context?: { percent: number; tokens?: number | null; limit?: number | null }; windows?: UsageWindow[]
  credits?: { balance?: string | number | null; unlimited?: boolean; has_credits?: boolean }
  goal?: string; goal_status?: string; tasks?: string[]; task_details?: FooterTask[]; ide?: string; crons?: FooterCron[]
  spinner?: { verb: string; detail: string } | null
  running?: { title: string; elapsed: string; command: string } | null
  denied?: { text: string; reason: string } | null
  // The last auto mode block of this turn, from the PermissionDenied hook.
  blocked?: { tool: string; description: string; command: string; reason: string; at: number } | null
  heads_up?: (ScreenBinding & { text: string; state?: 'offer' | 'explained' | 'making' | 'ready' | 'failed'; detail?: string[]; url?: string | null; more?: number; full?: string; note?: string; options: { key: string; label: string }[] }) | null }
// Goals for Claude and Codex, plus Claude's background shells and monitors.
export const goalStatusLabel = (status: string) => ({ active: 'Active', paused: 'Paused', blocked: 'Blocked', usage_limited: 'Usage limit reached', budget_limited: 'Budget limit reached', complete: 'Complete' })[status] ?? status
export interface LiveGoal { condition: string; met: boolean; status?: string; token_budget?: number | null; tokens_used?: number; time_used_seconds?: number; reason?: string; set_at?: number | null; checked_at?: number | null }
export interface LiveTask { id: string; kind: 'shell' | 'monitor'; title: string; command: string; started: number | null; output: string | null; state: 'running' | 'ended' }
export interface LiveState { goal: LiveGoal | null; tasks: LiveTask[]; thread?: string | null; holdEpoch?: string }
export interface ModelOptions { agent: string; models: { id: string; label: string; current: boolean; effort?: boolean; efforts?: string[] }[]; efforts: string[]; current_effort: string | null
  // Claude only. state is null when Tether cannot tell, and reason says why.
  ultracode?: { supported: boolean; state?: boolean | null; reason?: string } }

/** One pane's outcome of a broadcast (server/broadcast.py). sent_busy: the agent was working and took the typed text;
 * Tether keeps no queue. handed_off: in the Claude master's target list. */
export interface BroadcastRow { pane: string; name: string; agent: Agent | null; result: 'sent' | 'sent_busy' | 'skipped' | 'failed' | 'handed_off'; reason?: string }
export interface BroadcastResult { via: 'direct' | 'claude'; results: BroadcastRow[]; master?: BroadcastRow }

// The name a chat shows everywhere (tab, header, message box): the pane's own name, the agent's /rename name,
// then the tmux session's name. The same order as paneTitle, but a session name beats the generic "Claude".
export const chatTitle = (pane: Pane, session?: { name: string }) => pane.pane_name || pane.agent_name || session?.name || pane.label
