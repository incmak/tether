import { sameData } from './pollData'
import { TaskChips } from './TaskChips'
import { onShowTerminal, terminalPanes } from './terminalView'
import { TaskNeeds } from './TaskNeeds'
import { WaitingList, WaitingPill } from './WaitingPill'
import { waitingOn } from './waitingOn'
import { InputDraftCard } from './InputDraftCard'
import { taskChildren, taskOf } from './taskTree'
import { RetryButton } from './Retry'
import type { TabPickControls } from './tabSelection'
import { takeBootChat } from './boot'
import { noticeAction } from './noticeActions'
import { terminalText } from './terminalText'
import { ShellOutput } from './ShellOutput'
import { ContinueWith } from './ContinueWith'
import { gitStatusStarter, hasShellMode, shellCommand } from './shellCommand'
import { Fragment, memo, Suspense, useCallback, useContext, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, useEffectEvent } from 'react'
import type { ReactNode } from 'react'
import { useWords } from './words'
import { ArrowDown, Ban, CalendarClock, Paperclip, ArrowLeftRight, Blocks, GitFork, Check, ChevronDown, ChevronRight, Clock3, Columns2, CornerDownRight, Gauge, Info, Layers, Maximize2, Menu, MessageSquare, Minimize2, Moon, MoreHorizontal, PanelTop, Pencil, Pin, PinOff, Redo2, RefreshCw, RotateCcw, Rows2, Search, Server, Settings2, Shield, ShieldAlert, SquareTerminal, Target, Terminal, TriangleAlert, Undo2, WifiOff, X, Zap, Plus } from 'lucide-react'
import { requestUndo, useUndoNext } from './undoState'
import { MineBar, MINE_BAR_SPACE, startedLabel } from './MineBar'
import { useTetherZone } from './zone'
import { AssistantRuntimeProvider, ThreadPrimitive, useExternalStoreRuntime } from '@assistant-ui/react'
import { ApiError, askAnswerError, bridgeNoticeMatches, bridgeOf, bridgeReplyNotice, canFork, chatMessages, cleanChat, creditsLabel, cronsLabel, cronSummary, errorText, goalStatusLabel, latestHoldEpoch, NO_ANSWER, normalizeBridge, SLOW_ANSWER, postAskAnswer, screenKeysFor, serverNow, prefixedErrorText, ownAnswerOption } from './api'
import type { AdvisorCall, AntigravityDelivery, Api, Approval, AskAnswer, AskBridge, Attention, BridgeNotice, ChatData, ChatMessage, Choice, DialogAction, Footer, Pane, PromptAction } from './api'
import { usePolling } from './hooks'
import { cacheChat, chatCache } from './chatCache'
import { chatDraftKey, mergeDraftText, previousDrafts } from './chatDrafts'
import type { DraftEdit, Drafts } from './chatDrafts'
import { useBackStep } from './backNav'
import type { Anchor } from './hooks'
import { AgentIcon, PlanUsage, agentNames, chatTitle } from './Sidebar'
import { compactOffer } from './compactOffer'
import { ASLEEP, freedLabel, sleptFor, wakeNotice, wakeTab } from './sleep'
import { GroupBar } from './Groups'
import { useFollowStack } from './stackOpen'
import type { GroupHooks } from './Groups'
import { groupOf, groupPanes, placeName } from './groups'
import { profileName } from './provider'
import { ShellStartOptions } from './AntigravityProvider'
import type { Session } from './Sidebar'
import { shownState } from './paneState'
import { MuteItem, Tools, Usage } from './Sheets'
import { ModelPicker } from './ModelPicker'
import { pillAnchor, readsTerminal } from './modelOptions'
import { AgentMap, AgentPill, useSubAgents } from './AgentMap'
import { ImageViewer } from './ImageViewer'
import { SentContent, sentContent } from './SentImages'
import { imagesOnly, uploadImageParts } from './uploadPaths'
import type { Media } from './ImageViewer'
import { FilePane, MediaOpener, TabOpener, saveFile } from './MediaLink'
import type { Kind } from './MediaLink'
import { TextViewer } from './TextViewer'
import { keepAudioUnlocked, speak, stopSpeaking } from './speech'
import type { TextFile } from './TextViewer'
import { OfficeViewer } from './OfficeViewer'
import type { OfficeFile } from './OfficeViewer'
import type { ToolSummary } from './api'
import { StatusStack } from './StatusStack'
import { stepListItems } from './StepList'
import { PaneTabs, movePill } from './PaneTabs'
import type { StackTabs } from './PaneTabs'
import { HEADER, PARENTS, SKIP, STRIPS, boxOf, createStripWheel, scrollsItself } from './stripScroll'
import { scrollSideways } from './wheelSideways'
import { WorktreeMark } from './Worktree'
import { Elapsed, NoticeStack, formatElapsed } from './Notices'
import type { NoticeItem, NoticeVariant } from './Notices'
import { State } from './NewSession'
import { CheckPrefill, Linked, Message as ChatMessageRow, convertMessage, SelectionCopy } from './Messages'
import { INTERRUPTED } from './injectedPrompt'
import type { WatchRun } from './Messages'
import type { PrefillDraft } from './NeedsYouCard'
import { foldWatchCycles } from './watchCycles'
import { antigravityNativeCommand } from './commandMatch'
import { Composer } from './Composer'
import { PanelTools, type PanelToolActions } from './PanelColumn'
import { ReplyFeedbackProvider, useReplyFeedback } from './ReplyFeedback'
import { dropRefusal, sendToComposer, useFileDrop } from './chatDrop'
import { addedAbove, joinLive, joinPage, leftRows, LIVE_ROWS, rememberRows } from './olderMessages'
import type { Joined } from './olderMessages'
import { Bone, Skeleton, Loading } from './Skeleton'
import { expandPlaceholders } from './pasteText'
import { autoBlock } from './noticeText'
import { ChoiceDock, HeadsUp, taskLabel, LiveSheet, SearchSheet } from './Dock'
import { SessionDetails } from './SessionDetails'
import { AskBar } from './ChoiceExtras'
import { codexModelCard, pickHeading } from './pickKeys'
import type { PickKey } from './ChoiceExtras'
import { LiveTerminal } from './Terminal'
import { WORKSPACE_QUERY } from './workspace'
import { useHost } from './host'
import { OpenedBy } from './HelperFold'
import { ReviewGrantButton, ReviewLinks, StalledReview } from './ReviewLinks'
import { parseReview } from './reviewText'
import { agentBrowserItems, useAgentBrowser } from './AgentBrowser'
import { PreviewDrawer } from './PreviewDrawer'
import { PreviewOpener, artifactsOf, devServersTarget } from './preview'
import type { PreviewTarget } from './preview'
import { codexRunItems, useCodexRuns } from './CodexRuns'
import { CodexTrustCard } from './CodexTrust'
import { useCodexTrust } from './codexTrustState'
import { HOLD_MS } from './gesture'
import { CaptainContext, CaptainSay } from './captainState'
import { CaptainAll, CaptainDock, CaptainHeadButton, CaptainPanel } from './lazyPanels'
import { keepTypingFocus } from './keyboardState'
import { foreignQueued, matchQueued, matchQueuedById, sameCommand, type QueueEntry } from './queueMatch'
import { arrivals, COPY_MARGIN, DELIVERY_CHECK, FOLDER_NOTE, HOOK_WAIT, inEntered, newSendId, replyLost, slashCommand, squash } from './delivery'
import { restoreReadingAnchor, takeReadingAnchor } from './readingAnchor'
import type { ReadingAnchor } from './readingAnchor'


interface ChatProps { inWorkspace: boolean; compactChrome?: boolean; tablet?: boolean; showTabs?: boolean; workspaceTools?: boolean; liveReplyPreview: boolean; /** Desktop: a trackpad swipe over the stack row or tab strip scrolls it, not Back/Forward (Settings). */ headerSwipe?: boolean; pane: Pane; session: Session | undefined; api: Api; onMenu: () => void; onUpdate: () => void; drafts: Drafts; editDraft: (key: string, edit: DraftEdit) => void; recoverDraft: (key: string, previous: string) => void; onOpenPane: (pane: Pane) => void; onSessionActions: (at?: Anchor) => void; onPaneActions: (pane: string, at?: Anchor) => void; onSplit: (direction: 'right' | 'down') => void; /** Phone: the + beside the helper tabs. */ onNewTab?: (from: Pane, at: Anchor) => void; onFork: () => void; onContinued: (id: string) => void; onReorder: (ids: string[]) => void; micOk: boolean; chime: boolean; readAloud: boolean; handsFree: boolean; slot?: SlotControls; slotPanels?: PanelToolActions; sidePanel?: string; running?: number; sidePin?: SidePinControls; allPanes: Pane[]; headerExtra?: ReactNode; statusChips?: ReactNode; askBar?: ReactNode; groupHooks?: GroupHooks; onDropGroup?: (pane: string, group: string) => void; onBacklogAdd?: (text: string, pane: Pane) => void; /** The × close and multi-select on the tab strip (tabSelection.ts). */ tabPick?: TabPickControls; /** Tab colors (prefs.colors) for the tab strip. */ tagColors?: Record<string, string> }
/** Desktop workspace controls for a Chat shown in a slot next to other slots. */
export interface SlotControls { index: number; zoomed: boolean; onZoom: () => void; onClose?: () => void; onPick?: () => void; onDragStart?: (event: React.DragEvent) => void; onSwapTo?: (to: number) => void }
export interface SidePinControls { pinned: boolean; index: number; total: number; note: string; onToggle(): void; onNote(text: string): void; onStep(dir: 1 | -1): void }

const headerControl = 'button, a, input, select, textarea, [role="button"], dialog, [popover], [role="menu"]'

function queuedEntryLabel(kind?: QueueEntry['kind']) {
  if (kind === 'steer') return 'Sends after the next tool call'
  if (kind === 'rejected') return 'Sends when this turn ends'
  return 'Queued'
}

// A pinned chat says so in the header line: its place in the set and its note. A side swipe on the header steps (phone).
function PinMark({ pin }: { pin: SidePinControls }) {
  const place = pin.total > 1 ? `${pin.index + 1}/${pin.total}` : 'Pinned'
  return <><span className="header-separator">·</span><span className="pin-mark" title={`Pinned chat ${pin.index + 1} of ${pin.total}${pin.note ? `: ${pin.note}` : ''}`}><Pin size={12} aria-hidden="true" /><span className="pin-mark-place">{place}</span>{pin.note && <span className="pin-mark-note">{pin.note}</span>}</span></>
}

// The panes next to the open one load in the background, so the first swipe to them is instant too.
const prefetching = new Set<string>()
// Claude's bottom strip belongs to one conversation in one pane.
const footerCache = new Map<string, Footer>()
const footerKey = (id: string, thread: string | null) => JSON.stringify([id, thread])
const cacheFooter = (id: string, footer: Footer) => {
  footerCache.delete(id); footerCache.set(id, footer)
  if (footerCache.size > 24) footerCache.delete(footerCache.keys().next().value as string)
}
// The replies that end a turn get the copy and read-aloud actions.
function turnEndsOf(messages: ChatMessage[], working: boolean) {
  const ends = new Set<string>()
  let open = working
  for (let at = messages.length - 1; at >= 0; at--) {
    const item = messages[at]
    if (item.role === 'user' && !item.kind) { open = false; continue }
    // An advisor call is not the agent's reply: a reply before it still ends the turn.
    if (item.kind === 'notice' || item.kind === 'terminal' || item.kind === 'advisor') continue
    // The transcript's turn-end record marks a reply with worked_ms: that reply ends a turn, even when the next turn
    // started without a prompt row (a task notification, a scheduled run).
    if ((!open || item.worked_ms !== undefined) && item.role === 'assistant' && !item.kind) ends.add(item.id)
    open = true
  }
  return ends
}
// A tool group or advisor call is live while it is the newest work in a running turn. Skip notices.
function liveWorkOf(messages: ChatMessage[], working: boolean) {
  if (!working) return null
  for (let at = messages.length - 1; at >= 0; at--) {
    const { kind, id } = messages[at]
    if (kind === 'notice') continue
    return kind === 'actions' || kind === 'advisor' ? id : null
  }
  return null
}
// A still copy of each pane's footer (status cards, work line, message box), taken when the pane closes.
// A swipe shows it under the next-door chat, so the footer slides in with its own height and the layout does not jump.
const dockSnapshot = new Map<string, string>()
function dockHtml(page: HTMLElement | null, composerOnly = false) {
  const thread = page?.querySelector(':scope > .thread')
  let html = ''
  for (let node = thread?.nextElementSibling; node; node = node.nextElementSibling) {
    // Leave out open overlays: a copied popover keeps its fixed place and would float over the next chat (B1248).
    if (node.matches('dialog, [popover]') || (composerOnly && !node.classList.contains('composer-area'))) continue
    const copy = node.cloneNode(true) as HTMLElement
    copy.querySelectorAll('dialog, [role="menu"], [popover]').forEach(item => item.remove())
    copy.querySelectorAll('[aria-expanded="true"]').forEach(item => item.setAttribute('aria-expanded', 'false'))
    copy.querySelectorAll('[id]').forEach(item => item.removeAttribute('id'))
    const boxes = node.querySelectorAll('textarea'), copies = copy.querySelectorAll('textarea')
    boxes.forEach((box, at) => { if (copies[at]) copies[at].textContent = box.value })
    html += copy.outerHTML
  }
  return html
}
function saveDock(id: string, page: HTMLElement | null) {
  if (!page) return
  const html = dockHtml(page)
  dockSnapshot.delete(id); dockSnapshot.set(id, html)
  if (dockSnapshot.size > 24) dockSnapshot.delete(dockSnapshot.keys().next().value!)
}
// The runtime retains its children callback. Keep the composer and App closures out
// of it, and let unchanged rows skip a streamed update to their neighbor.
const Message = memo(ChatMessageRow)
const Transcript = memo(function Transcript({ api, session, pane, agent, onUpdate, setToast, stoppedReview, stallNotices, liveWork, runningShown, turnEnds, activeNeedsId, onPrefill }: {
  api: Api; session: string; pane: Pane; agent: Pane['agent']; onUpdate: () => void; setToast: (text: string) => void
  stoppedReview?: string; stallNotices: Map<string, NonNullable<Pane['review_stalls']>[number]>
  liveWork: string | null; runningShown: boolean; turnEnds: Set<string>
  activeNeedsId: string | null; onPrefill?: PrefillDraft
}) {
  return <ThreadPrimitive.Messages>{({ message }) => <Message api={api} session={session} agent={agent}
    reviewAction={message.id === stoppedReview ? <ReviewGrantButton api={api} pane={pane} onChanged={onUpdate} onToast={setToast} /> : stallNotices.has(message.id) ? <StalledReview api={api} worker={pane.id} stall={stallNotices.get(message.id)!} onChanged={onUpdate} onToast={setToast} /> : undefined}
    live={message.id === liveWork} runningShown={runningShown} actions={turnEnds.has(message.id)}
    highlightNeeds={message.id === activeNeedsId} onPrefill={message.id === activeNeedsId ? onPrefill : undefined}
    tools={message.metadata.custom.tools as ToolSummary[] | undefined} advisor={message.metadata.custom.advisor as AdvisorCall | undefined}
    id={message.id} role={message.role} kind={message.metadata.custom.kind} title={message.metadata.custom.title ? String(message.metadata.custom.title) : undefined}
    count={message.metadata.custom.count} text={String(message.metadata.custom.text ?? '')} source={message.metadata.custom.source as ChatMessage['source']}
    legacy={message.metadata.custom.legacy === true ? true : undefined} tabs={message.metadata.custom.tabs as ChatMessage['tabs']}
    prompt={message.metadata.custom.prompt as ChatMessage['prompt']} sender={message.metadata.custom.sender as string | undefined} unavailable={message.metadata.custom.unavailable === true}
    time={String(message.metadata.custom.time ?? '')} worked={message.metadata.custom.worked as number | undefined}
    images={message.metadata.custom.images as number | undefined} imageKey={message.metadata.custom.imageKey as string | undefined} watch={message.metadata.custom.watch as WatchRun | undefined} />}</ThreadPrimitive.Messages>
})

const OlderSkeleton = () => <Skeleton label="Loading older messages…" className="sk-chat">
  <Bone className="sk-ask" /><div className="sk-answer"><span><Bone w="94%" /></span><span><Bone w="88%" /></span><span><Bone w="61%" /></span></div>
  <Bone className="sk-ask" w="32%" /><div className="sk-answer"><span><Bone w="90%" /></span><span><Bone w="47%" /></span></div>
</Skeleton>

// A still copy of a next-door pane's chat, from the cache. It waits just off screen on its side (side 1 = right,
// -1 = left), at the place the real chat opens, so a side swipe drags both chats together like photos in a gallery.
const ChatPeek = memo(function ChatPeek({ id, data, api, side, peekRef }: { id: string; data: ChatData | undefined; api: Api; side: 1 | -1; peekRef: React.RefObject<HTMLDivElement | null> }) {
  const { rows: messages, earlier } = useMemo(() => joinLive(leftRows.get(id), cleanChat(data), false), [id, data])
  const peekWorking = !!data && shownState(data) === 'Working'  // B1368: a background wait shows as ended
  const ends = useMemo(() => turnEndsOf(messages, peekWorking), [messages, peekWorking])
  const liveWork = useMemo(() => liveWorkOf(messages, peekWorking), [messages, peekWorking])
  const folded = useMemo(() => foldWatchCycles(messages), [messages])
  const runtime = useExternalStoreRuntime({ messages: folded, convertMessage, isRunning: peekWorking, onNew: async () => {} })
  // Messages render a moment after the data; keep the place the real chat will open at while the content grows.
  const scroller = useRef<HTMLDivElement>(null)
  const dock = useRef<HTMLDivElement>(null)
  // The footer copy is plain HTML, set outside React (Chat fills in a stand-in when the pane has none yet).
  useLayoutEffect(() => { if (dock.current) dock.current.innerHTML = dockSnapshot.get(id) ?? '' }, [id, data])
  useLayoutEffect(() => {
    const view = scroller.current
    if (!view) return
    const place = () => { const saved = scrollByPane.get(id); view.scrollTop = saved && !saved.bottom ? saved.top : view.scrollHeight }
    place()
    const observer = new ResizeObserver(place)
    if (view.firstElementChild) observer.observe(view.firstElementChild)
    return () => observer.disconnect()
  }, [id, messages])
  return <div className="chat-peek" ref={peekRef} aria-hidden="true" inert style={{ transform: `translateX(${side * 100}%)` }}><div className="thread"><div className="chat-scroll" ref={scroller}><div className="messages">
    {earlier > 0 && data?.agent !== 'shell' && <div className="older-rows"><OlderSkeleton /></div>}
    <AssistantRuntimeProvider runtime={runtime}><ThreadPrimitive.Messages>{({ message }) => <Message api={api} session={id} agent={data?.agent} actions={ends.has(message.id)} tools={message.metadata.custom.tools as ToolSummary[] | undefined} advisor={message.metadata.custom.advisor as AdvisorCall | undefined} live={message.metadata.custom.kind === 'advisor' && message.id === liveWork} id={message.id} role={message.role} kind={message.metadata.custom.kind} title={message.metadata.custom.title ? String(message.metadata.custom.title) : undefined} count={message.metadata.custom.count} text={String(message.metadata.custom.text ?? '')} source={message.metadata.custom.source as ChatMessage['source']} legacy={message.metadata.custom.legacy === true ? true : undefined} tabs={message.metadata.custom.tabs as ChatMessage['tabs']} prompt={message.metadata.custom.prompt as ChatMessage['prompt']} sender={message.metadata.custom.sender as string | undefined} unavailable={message.metadata.custom.unavailable === true} time={String(message.metadata.custom.time ?? '')} worked={message.metadata.custom.worked as number | undefined} images={message.metadata.custom.images as number | undefined} imageKey={message.metadata.custom.imageKey as string | undefined} watch={message.metadata.custom.watch as WatchRun | undefined} />}</ThreadPrimitive.Messages></AssistantRuntimeProvider>
  </div></div></div><div className="chat-peek-dock" ref={dock} /></div>
})
// Where each pane was scrolled, so switching panes and coming back lands at the same place.
const scrollByPane = new Map<string, { top: number; bottom: boolean }>()
// Messages sent while the agent works wait in its input queue and reach the transcript only when it takes them.
// Keep them here (per pane, so a pane switch keeps them) and show them as "Queued" until the transcript has them.
// "⏵⏵ auto mode on · 2 shells" → "Auto"; "⏸ plan mode on" → "Plan"; "accept edits on" → "Accept edits".
// Claude's permission modes. Same keys as footer.mode_key on the server.
const MODES: Record<string, string> = { default: 'Manual', accept: 'Accept edits', plan: 'Plan', auto: 'Auto' }
const AGY_MODES: Record<string, string> = { auto: 'Auto', 'accept-edits': 'Accept edits', plan: 'Plan', default: 'Default' }
// A direct Codex tab: the mode ids of its connection (server/codex_acp.py MODE_FLAGS). A terminal Codex shows no mode.
const CODEX_MODES: Record<string, string> = { 'read-only': 'Read only', 'workspace-write': 'Ask first', agent: 'Auto review', 'agent-full-access': 'Full access', plan: 'Plan' }
const modeKey = (mode?: string | null) => (['accept', 'plan', 'auto', 'bypass'].find(key => (mode ?? '').toLowerCase().includes(key)) ?? 'default')
// What the terminal is waiting for, as a drawer above the message box: the question, then each real option.
interface Pending { id: number; text: string; key: string; seen: number; imagesSeen?: number; at: number; thread?: string | null; failed?: string; reviewDraft?: boolean; offline?: boolean; recoveredImageText?: boolean; deliveryUnknown?: AntigravityDelivery | null; sentAt?: number; checkUntil?: number; unconfirmed?: boolean; sendId?: string; postedAt?: number; resend?: boolean; resent?: boolean; queueId?: string; terminal?: { lastId: string | null; unconfirmed?: boolean } }
// Ordinary queue entries expire. Keep uncertain sends and recovered text until they are resolved.
const PENDING_KEY = 'tether.pending'
const PENDING_TTL = 1800000
const SLASH_CHECK = 3000
const BTW_TIMEOUT = 10000
const DELIVERY_RECHECK = 3000
const RESEND_WINDOW = 120_000  // B1743: after this, only you send a message again
const keepPending = (item: Pending) => item.deliveryUnknown !== undefined || item.checkUntil !== undefined || (!item.terminal && item.recoveredImageText) || Date.now() - item.at < PENDING_TTL
function keepPendingOnLoad(item: Pending) {
  if (keepPending(item)) return true
  if (item.terminal || typeof item.text !== 'string') return false
  const { paths, rest } = uploadImageParts(item.text)
  return paths.length > 0 && !!rest
}
const pendingByPane = new Map<string, Pending[]>((() => {
  try {
    const saved = JSON.parse(localStorage.getItem(PENDING_KEY) || '{}') as Record<string, Pending[]>
    return Object.entries(saved).map(([pane, list]) => [pane, list.filter(keepPendingOnLoad)] as [string, Pending[]]).filter(([, list]) => list.length)
  } catch { return [] }
})())
function savePending() {
  try { localStorage.setItem(PENDING_KEY, JSON.stringify(Object.fromEntries([...pendingByPane].filter(([, list]) => list.length)))) } catch { /* storage full or blocked: keep them in memory */ }
}
const commandOf = (text: string) => text.trim().split(/\s+/, 1)[0]
const matches = (messages: ChatMessage[], key: string, images: boolean, agent: string | undefined) => messages.filter(item => {
  if (item.role !== 'user') return false
  if (images && (item.images ?? 0) > 0) return true
  const shell = hasShellMode(agent) ? shellCommand(item.text) : null
  return sameCommand(squash(shell ? `!${shell.command}` : item.text)).includes(sameCommand(key))
}).length

function codexSendEvidence(data: ChatData | undefined, text: string) {
  if (data?.agent !== 'codex') return
  const { paths, rest } = uploadImageParts(text)
  if (!paths.length) return
  const files = JSON.stringify(paths.sort()), words = squash(rest)
  let complete = 0, imageOnly = 0
  for (const message of chatMessages(data)) {
    if (message.role !== 'user' || message.kind) continue
    const received = uploadImageParts(message.text)
    // Codex 0.177.3 records its own copy of each picture, without the upload path. Compare the number of pictures (B1631).
    if (message.images) {
      if (message.images !== paths.length) continue
      received.rest = received.rest.replace(/\[Image #\d+\]/g, '').trim()
    } else if (JSON.stringify(received.paths.sort()) !== files) continue
    if (squash(received.rest) === words) complete++
    else if (!received.rest) imageOnly++
  }
  return { complete, imageOnly, rest }
}

const isWaiting = (item: Pending) => !item.terminal && !item.failed && item.deliveryUnknown === undefined && item.checkUntil === undefined

const changedThread = (item: Pending, data: ChatData) => item.thread != null && item.thread !== data.thread
// /clear and a pane's first prompt begin a new transcript, so an old count cannot apply there.
const seenIn = (item: Pending, data: ChatData) => item.thread !== undefined && item.thread !== (data.thread ?? null) ? 0 : item.seen
// "! ls" and "!ls" are the same send. "!! ls" is not.
const sameSend = (a: string, b: string) => a.replace(/^!\s*/, '!') === b.replace(/^!\s*/, '!')

/** The bubble of the `!` command that runs now. It left the queue, and the transcript gets it at the end. */
function runningShell(command: string | undefined, list: Pending[]) {
  if (command === undefined) return
  const key = squash(command).slice(0, 40)
  return list.find(item => !item.failed && item.text.trim().startsWith('!') && squash(item.text.trim().slice(1)).slice(0, 40) === key)
}

/** The sends that this chat read does not show in the transcript or as the running command. The list can be older than the read (B1627). */
function notInChat(list: Pending[], data: ChatData) {
  const running = runningShell(data.bang?.command, list)
  return list.filter(item => !item.terminal && item !== running && !(isWaiting(item) && (item.sentAt !== undefined
    ? arrivals({ ...data, queued: [] }, item, item.sentAt) > item.seen
    : matches(data.messages, item.key, imagesOnly(item.text), data.agent) > seenIn(item, data))))
}

/** The agent's queue without the entries that these sends put there. */
function queueWithout(data: ChatData, list: Pending[]) {
  const entries = (data.queued ?? []).map(entry => ({ ...entry, text: entry.text.replace(FOLDER_NOTE, ''), prefix: entry.prefix?.replace(FOLDER_NOTE, '') }))
  return foreignQueued(entries, list.filter(item => isWaiting(item) && !changedThread(item, data)))
}

/** What a lost reply is checked against: `sentAt`, the time to count copies from, and `seen`, the copies from then on that
 *  are not this send. An equal prompt that is still on its way can enter the chat with a time before this send, so the
 *  count starts before the oldest one. The check then counts the same copies again (afterTranscript). */
function deliveryBaseline(data: ChatData | undefined, item: Pick<Pending, 'text' | 'key'>, sentAt: number, others: Pending[]) {
  const open = data ? notInChat(others, data) : others.filter(other => !other.terminal)
  const equal = open.filter(other => sameSend(other.key, item.key))
  const foreign = data ? queueWithout(data, open) : []
  const clock = serverNow() - Date.now()
  const times = [...equal.map(other => other.sentAt ?? other.at + clock - COPY_MARGIN),
    ...foreign.filter(entry => matchQueued([entry], [item]).matches[0] && entry.time).map(entry => Date.parse(entry.time!) - COPY_MARGIN)]
  const since = Math.min(sentAt, ...times.filter(Number.isFinite))
  return { sentAt: since, seen: equal.length + (data ? arrivals({ ...data, queued: foreign }, item, since) : 0) }
}

function antigravityReceipts(item: Pending, data: ChatData) {
  const evidence = item.deliveryUnknown
  if (!evidence || evidence.after === null || !item.thread || (item.thread !== data.thread && item.thread !== data.pending_thread)) return []
  const { after, since, key } = evidence
  return data.messages.filter(message => message.role === 'user' && !message.kind && message.agy_input === key
    && /^\d+$/.test(message.id) && Number.isSafeInteger(Number(message.id)) && Number(message.id) > after
    && /(?:Z|[+-]\d{2}:\d{2})$/.test(message.time) && Date.parse(message.time) >= since * 1000).map(message => message.id)
}

function afterTranscript(item: Pending, data: ChatData, all: Pending[]): Pending | null {
  const images = codexSendEvidence(data, item.text)
  if ((images || item.recoveredImageText) && changedThread(item, data)) return item
  const seen = seenIn(item, data)
  // After a lost reply, only this chat counts, from the time that deliveryBaseline chose (B1625).
  // Claude queues "!ls" and "ls" as the same text, so an entry of another waiting send does not count (B1627).
  if (item.sentAt !== undefined && !images) {
    const queued = queueWithout(data, notInChat(all, data).filter(other => other !== item && !sameSend(other.key, item.key)))
    return !changedThread(item, data) && arrivals({ ...data, queued }, item, item.sentAt) > item.seen ? null : item
  }
  if ((images?.complete ?? matches(data.messages, item.key, imagesOnly(item.text), data.agent)) > seen) return null
  if (!images || images.imageOnly <= (item.imagesSeen ?? 0) || (data.state === 'Working' && keepPending(item))) return item
  // Older Codex versions could take an image from a combined paste and drop the prose.
  const key = squash(images.rest).slice(0, 80)
  return { ...item, text: images.rest, key, seen: matches(data.messages, key, false, data.agent), thread: data.thread,
    failed: 'Image delivered, but the message text was not sent.', offline: false, recoveredImageText: true, resend: false }
}

/** B1659: the message may have reached the agent: the reply said so, or it was lost and the server's list does not rule
 *  it out. `sentAt` cannot tell that: a Retry or an equal prompt moves it back. */
const mayHaveEntered = (item: Pending, data: ChatData) => !!item.unconfirmed || inEntered(data, item.sendId, item.postedAt)

/** B1743: this read proves that the message never entered, as after a restart, and nothing newer waits behind it. The page
 *  then sends it once more by itself, with the same id. */
function canResend(item: Pending, data: ChatData, all: Pending[]) {
  const posted = item.postedAt
  if (item.resent || !item.sendId || posted === undefined || serverNow() - posted >= RESEND_WINDOW) return false
  if (!data.writable || data.sending || data.entered === undefined || mayHaveEntered(item, data) || changedThread(item, data)) return false
  if (data.agent === 'antigravity' || slashCommand(item.text)) return false
  return data.queued !== null && !data.queued?.length && !all.some(other => other.id !== item.id && (other.postedAt ?? 0) > posted)
    && !data.messages.some(message => message.role === 'user' && Date.parse(message.time) > posted + 2000)
}

/** B1625: what a chat read says about a send whose reply was lost. The same item means the check is not finished. */
function afterDeliveryCheck(item: Pending, data: ChatData, all: Pending[]): Pending | null {
  const next = afterTranscript(item, data, all)
  if (next !== item) return next && { ...next, checkUntil: undefined }
  const command = slashCommand(item.text)
  if (command && changedThread(item, data)) return null  // /clear and /resume open another chat: the command ran
  if (data.bang && item.text.trim().startsWith('!') && sameCommand(squash(item.text)) === sameCommand(squash(`!${data.bang.command}`))) {
    return { ...item, checkUntil: undefined }  // the shell command runs now; the transcript gets it at the end
  }
  if (Date.now() < item.checkUntil!) return item
  if (data.sending) return item
  const entered = mayHaveEntered(item, data)
  if (entered && !changedThread(item, data) && data.state === 'Working' && Date.now() < item.checkUntil! + HOOK_WAIT) return item
  // Codex can still hold the message in a queue that Tether could not read (an approval hides it), or in an entry that
  // shows its image differently. Without a turn there is no queue.
  if (data.agent === 'codex' && !['Idle', 'Stopped', 'Sleeping', 'Shell'].includes(data.state)
    && (data.queued === null || (data.queued?.length && uploadImageParts(item.text).paths.length))) return item
  const settled = { ...item, checkUntil: undefined, at: Date.now() }
  // A command can run without a chat record, another chat cannot show this message, and the chat data has no Antigravity
  // queue. After an Enter without a record, a hook can have blocked the message. None of these proves "Not sent".
  if (entered || command || changedThread(item, data) || data.agent === 'antigravity') return { ...settled, deliveryUnknown: null }
  return { ...settled, failed: NO_ANSWER, offline: true, resend: canResend(item, data, all) }
}

// ttyd's page exposes its xterm.js terminal as window.term. Only the parts used here.
const PREVIEW_HOLD_MS = 1600  // longer than one 1.5 s poll, so one stray sample in polling mode stays hidden too
function useSteadyPreview(text: string | undefined) {
  const present = !!text
  const [preview, setPreview] = useState({ present, ready: false })
  if (preview.present !== present) setPreview({ present, ready: false })
  useLayoutEffect(() => {
    if (!present) return
    const timer = window.setTimeout(() => setPreview({ present: true, ready: true }), PREVIEW_HOLD_MS)
    return () => window.clearTimeout(timer)
  }, [present])
  return text && preview.ready ? text : undefined
}

export function Chat({ inWorkspace, compactChrome = false, tablet = false, showTabs = true, workspaceTools = false, liveReplyPreview, headerSwipe = false, pane, session, api, onMenu, onUpdate, drafts, editDraft, recoverDraft, onOpenPane, onSessionActions, onPaneActions, onSplit, onNewTab, onFork, onContinued, onReorder, micOk, chime, readAloud, handsFree, slot, slotPanels, sidePanel, running = 0, sidePin, allPanes, headerExtra, statusChips, askBar, groupHooks, onDropGroup, onBacklogAdd, tabPick, tagColors }: ChatProps) {
  useTetherZone()
  const desktopCompact = compactChrome && !tablet
  const agentBrowser = useAgentBrowser(api)
  const words = useWords()
  const tabPanelId = useId()
  const browserAsk = agentBrowser?.asks.find(item => item.pane === pane.id) ?? null
  const host = useHost()
  const panelRef = useRef<HTMLElement>(null)
  const headerTitle = useRef<HTMLButtonElement>(null)
  const headerTouch = useRef<{ x: number; y: number; offset: number; width: number; mode: 'wait' | 'drag'; lastX: number; lastAt: number; speed: number } | null>(null)
  const headerLeaving = useRef<ReturnType<typeof setTimeout> | null>(null)
  const headerDragged = useRef(false)
  const headerFromTouch = useRef(false)
  const headerFromControl = useRef(false)
  const chatQuery = `session=${encodeURIComponent(pane.id)}&limit=${LIVE_ROWS}&preview=${liveReplyPreview ? 1 : 0}${pane.agent === 'shell' ? '&mode=shell' : ''}`
  // A chat without a box (a held desk slot or panel column, B693) is not on screen. The server counts watch=1 and an open
  // stream as watching, and push.py sends no notification for a watched chat, so this chat polls slowly without either.
  const [onScreen, setOnScreen] = useState(true)
  useEffect(() => {
    const panel = panelRef.current
    if (!panel) return
    const observer = new ResizeObserver(() => setOnScreen(panel.getClientRects().length > 0))
    observer.observe(panel)
    return () => observer.disconnect()
  }, [])
  const fetchChat = useCallback(async (signal: AbortSignal) => {
    const early = await takeBootChat(chatQuery)  // index.html asked for this chat while the app downloaded (B24)
    if (early) return normalizeBridge(early.data as ChatData)
    const fresh = await api<ChatData>(`chat?${chatQuery}${onScreen && document.visibilityState === 'visible' ? '&watch=1' : ''}`, undefined, signal)
    // Keep the fresh envelope for read-aloud and pending delivery checks. The server hashes the full snapshot.
    const cached = chatCache.get(pane.id)
    return fresh.version && cached?.version === fresh.version && cached.thread === fresh.thread && cached.session === fresh.session
      ? { ...fresh, messages: cached.messages } : fresh
  }, [api, chatQuery, onScreen, pane.id])
  const streamPath = useCallback((shown?: ChatData) => `stream?${chatQuery}&delta=1${shown?.version ? `&have=${encodeURIComponent(shown.version)}` : ''}`, [chatQuery])
  const { data: received, error, loading, refresh } = usePolling(fetchChat, onScreen ? 1500 : 15000, onScreen ? streamPath : undefined, chatCache.get(pane.id))
  useLayoutEffect(() => { if (received) cacheChat(pane.id, received) }, [pane.id, received])
  // Everything below reads a clean transcript. `transcript` says whether the server sent a list at all.
  const data = useMemo(() => cleanChat(received), [received])
  // Use the chat stream for the current thread. Keep a provisional composer when that same process gains its id.
  const draftSource = data ?? pane
  const draftThread = draftSource.thread
  const draftKey = chatDraftKey(pane.id, draftSource)
  const owner = data?.pending_thread && data.writable ? `${data.agent}:${data.pending_thread}` : null
  const pendingOwner = owner && (draftThread === null || draftThread === data?.pending_thread) ? owner : null
  const [scope, setScope] = useState({ key: draftKey, pendingOwner, mount: { id: 0 }, adoptedFrom: null as string | null })
  if (scope.key !== draftKey || scope.pendingOwner !== pendingOwner) {
    const changed = scope.key !== draftKey
    const adopted = changed && scope.pendingOwner !== null && owner === scope.pendingOwner && pendingOwner === null && draftThread !== null
    setScope({ key: draftKey, pendingOwner, mount: changed && !adopted ? { id: scope.mount.id + 1 } : scope.mount,
      adoptedFrom: adopted ? scope.key : changed ? null : scope.adoptedFrom })
  } else if (scope.adoptedFrom && !drafts[scope.adoptedFrom]?.text) {
    setScope({ ...scope, adoptedFrom: null })
  }
  const draft = data ? mergeDraftText(drafts[draftKey]?.text ?? '', scope.adoptedFrom ? drafts[scope.adoptedFrom]?.text ?? '' : '') : ''
  const recoverable = useMemo(() => previousDrafts(drafts, pane.id, draftKey), [drafts, pane.id, draftKey])
  const draftTargets = useRef(new WeakMap<typeof scope.mount, string>())
  // A callback keeps its own mount. Only adoption can move that mount's draft to a new key.
  const setDraft = (edit: DraftEdit) => editDraft(draftTargets.current.get(scope.mount) ?? draftKey, edit)
  const draftMount = scope.mount.id
  const shownDraft = useRef<number | null>(null)
  const composerFocus = useRef<number | null>(null)
  const keepComposerFocus = useCallback((input: HTMLTextAreaElement) => {
    const previous = composerFocus.current
    composerFocus.current = null
    // A reset replaces the box. Keep focus if the user was typing in this pane.
    if (previous !== null && previous !== draftMount && document.activeElement === document.body &&
        !input.disabled && !input.readOnly && input.getClientRects().length && !input.closest('[inert]')) {
      input.focus({ preventScroll: true })
    }
    return () => { composerFocus.current = input === document.activeElement ? draftMount : null }
  }, [draftMount])
  useLayoutEffect(() => {
    const previous = draftTargets.current.get(scope.mount)
    draftTargets.current.set(scope.mount, draftKey)
    if (previous !== undefined && previous !== draftKey) recoverDraft(draftKey, previous)
    shownDraft.current = draftMount
    return () => { shownDraft.current = null }
  }, [scope.mount, draftMount, draftKey, recoverDraft])
  const transcript = Array.isArray(received?.messages)
  const preview = useSteadyPreview(liveReplyPreview ? data?.preview?.text : undefined)
  // Connection state for the banner: the browser's offline flag, plus failed chat reads while a chat is already on screen.
  const [offline, setOffline] = useState(() => !navigator.onLine)
  const wasDown = useRef(false)
  useEffect(() => {
    const up = () => { setOffline(false); void refresh() }, down = () => setOffline(true)
    window.addEventListener('online', up); window.addEventListener('offline', down)
    return () => { window.removeEventListener('online', up); window.removeEventListener('offline', down) }
  }, [refresh])
  const [sendError, setSendError] = useState('')
  // Clear belongs to the conversation whose send failed: a new conversation's input is not that draft (B1038).
  const [blockedMount, setBlockedMount] = useState<number | null>(null)
  const draftBlocked = blockedMount === draftMount
  const setDraftBlocked = (on: boolean) => setBlockedMount(on ? draftMount : null)
  const [errorScope, setErrorScope] = useState(draftMount)
  // A failed Antigravity paste may leave text in its input box (B1038). The note stays when the pane opens a new
  // conversation, such as after a 409 refresh. Clear is not offered there: it would clear the new conversation's input.
  const [unsentNote, setUnsentNote] = useState('')
  if (errorScope !== draftMount) {
    setErrorScope(draftMount)
    setSendError(unsentNote && sendError.includes(unsentNote) ? unsentNote : '')  // only while the note is still shown
    setUnsentNote('')
  }
  const [toast, setToast] = useState<string | { fullText: string }>('')
  const [bridgeNotice, setBridgeNotice] = useState<(BridgeNotice & { pane: string }) | null>(null)
  // The /permissions tab to open once the dialog shows, such as Recently blocked from a blocked notice.
  const [permissionsTab, setPermissionsTab] = useState<string | null>(null)
  useEffect(() => {
    const down = offline || (!!error && error !== SLOW_ANSWER && !!data)
    if (down) wasDown.current = true
    else if (wasDown.current && data) { wasDown.current = false; setToast('Reconnected.') }
  }, [offline, error, data])
  const [keysOpen, setKeysOpen] = useState(false)
  const undoNext = useUndoNext()
  const [tools, setTools] = useState(false)
  const [liveSheet, setLiveSheet] = useState<'goal' | 'tasks' | 'crons' | null>(null)
  const [searching, setSearching] = useState(false)
  const target = useRef<string | null>(null)
  const [actingFor, setActing] = useState<boolean | number>(false)
  const acting = actingFor === true || actingFor === draftMount
  const [term, setTermState] = useState(() => terminalPanes.has(pane.id))
  // The chat box unmounts while the terminal shows. On the way back, go to the saved place (or the bottom) again.
  const setTerm = (on: boolean) => { if (on) { terminalPanes.add(pane.id); restore.current = scrollByPane.get(pane.id) ?? null } else terminalPanes.delete(pane.id); setTermState(on) }
  // A menu item that closes the menu gives the focus back to the … button, not to the page.
  const focusKeys = () => keysRef.current?.querySelector<HTMLButtonElement>('button')?.focus()
  const openTerminal = () => {
    setTerm(true)
    requestAnimationFrame(() => panelRef.current?.querySelector<HTMLButtonElement>('.terminal-toggle')?.focus())
  }
  const [jump, setJump] = useState(() => scrollByPane.get(pane.id)?.bottom === false)
  const viewport = useRef<HTMLDivElement>(null)
  const page = useRef<HTMLDivElement>(null)  // everything under the tabs: it slides as one card on a side swipe
  const hold = useRef<{ top: number; until: number } | null>(null)
  // Only touch swipes reveal the neighboring transcripts. Keep their data warm for tab clicks too.
  const [touchPreviews, setTouchPreviews] = useState(() => navigator.maxTouchPoints > 0)
  // The terminal replaces the page. Release the old subtree and snapshot the new one on return.
  useLayoutEffect(() => {
    if (!touchPreviews || term) return
    const element = page.current, id = pane.id
    return () => saveDock(id, element)
  }, [pane.id, touchPreviews, term])
  // A side swipe on the chat: 'wait' until the finger shows a direction, then 'drag' moves the chat with the finger.
  const swipe = useRef<{ x: number; y: number; offset: number; mode: 'wait' | 'drag'; lastX: number; lastAt: number; speed: number } | null>(null)
  const leaving = useRef<ReturnType<typeof setTimeout> | null>(null)
  // For a moment after a pane opens, the messages already there do not play the "new message" settle-in.
  const [opening, setOpening] = useState(true)
  useEffect(() => { const timer = setTimeout(() => setOpening(false), 400); return () => clearTimeout(timer) }, [])
  useEffect(() => () => {
    if (leaving.current) clearTimeout(leaving.current)
    if (headerLeaving.current) clearTimeout(headerLeaving.current)
  }, [])
  // In a session with groups, the strip, the swipe and the prefetch use the open tab's group only.
  const view = useMemo(() => session?.groups?.length ? { ...session, panes: groupPanes(session.panes, session.groups, pane) } : session, [session, pane])
  const grouped = !!session?.groups?.length
  const task = taskOf(pane, session?.panes ?? allPanes)
  const children = taskChildren(task, session?.panes ?? allPanes)
  const group = groupOf(task, session?.groups)
  useFollowStack(pane, group, desktopCompact && grouped && showTabs && !!groupHooks,
    sidePanel ? `panel.${sidePanel}` : `slot.${slot?.index ?? 0}`)
  const groupName = placeName(group, session?.groups)
  const panes = view?.panes ?? []
  const ready = data !== undefined
  const [, setPrefetched] = useState(0)
  const previewReady = useEffectEvent(() => { if (touchPreviews) setPrefetched(count => count + 1) })
  const peekNext = useRef<HTMLDivElement>(null), peekPrevious = useRef<HTMLDivElement>(null)
  const paneIndex = touchPreviews ? panes.findIndex(item => item.id === pane.id) : -1
  const nextPane = paneIndex >= 0 ? panes[paneIndex + 1] : undefined, previousPane = paneIndex > 0 ? panes[paneIndex - 1] : undefined
  useEffect(() => {
    const list = view?.panes ?? []
    if (!ready) return
    const index = list.findIndex(item => item.id === pane.id)
    for (const near of [list[index + 1], list[index - 1]]) {
      if (!near) continue
      const key = footerKey(near.id, near.thread)
      if (near.agent === 'claude' && !footerCache.has(key) && !prefetching.has(`footer:${key}`)) {
        prefetching.add(`footer:${key}`)
        api<Footer>(`footer?session=${encodeURIComponent(near.id)}`).then(result => { if (result.observed !== false && !footerCache.has(key)) cacheFooter(key, result) }, () => {}).finally(() => prefetching.delete(`footer:${key}`))
      }
      if (chatCache.has(near.id) || prefetching.has(near.id)) continue
      prefetching.add(near.id)
      const query = `session=${encodeURIComponent(near.id)}&limit=${LIVE_ROWS}&preview=${liveReplyPreview ? 1 : 0}${near.agent === 'shell' ? '&mode=shell' : ''}`
      api<ChatData>(`chat?${query}`).then(result => { if (!chatCache.has(near.id)) { cacheChat(near.id, result); previewReady() } }).catch(() => {}).finally(() => prefetching.delete(near.id))
    }
  }, [ready, pane.id, view?.panes, api, liveReplyPreview])
  // Swipe left or right on the chat to go to the next or previous pane. A swipe that starts on something that scrolls
  // sideways (a wide table or code block) scrolls it instead, and a swipe from the screen edge stays Android's back gesture.
  const swipeStart = (event: React.TouchEvent) => {
    // Also handle a touchscreen attached after launch.
    if (!touchPreviews) setTouchPreviews(true)
    swipe.current = null
    hold.current = null
    if (event.touches.length !== 1) return
    const touch = event.touches[0]
    const currentX = page.current ? new DOMMatrix(getComputedStyle(page.current).transform).m41 : 0
    if (leaving.current) { clearTimeout(leaving.current); leaving.current = null }
    // Freeze all three pages and the pill where the finger caught them.
    if (currentX) {
      moveChat(currentX)
      const width = page.current?.clientWidth || window.innerWidth
      const target = swipeTarget(currentX)
      const offset = !target || target === 'menu' ? currentX * 4 : Math.abs(currentX) > width ? Math.sign(currentX) * (width + (Math.abs(currentX) - width) * 4) : currentX
      swipe.current = { x: touch.clientX, y: touch.clientY, offset, mode: 'drag', lastX: touch.clientX, lastAt: event.timeStamp, speed: 0 }
      return
    }
    if (touch.clientX < 28 || touch.clientX > window.innerWidth - 28) return
    for (let node = event.target as HTMLElement | null; node && node !== event.currentTarget; node = node.parentElement) {
      if (node.scrollWidth > node.clientWidth + 1 && /auto|scroll/.test(getComputedStyle(node).overflowX)) return
    }
    if (window.getSelection()?.toString()) return
    swipe.current = { x: touch.clientX, y: touch.clientY, offset: 0, mode: 'wait', lastX: touch.clientX, lastAt: event.timeStamp, speed: 0 }
  }
  const reduceMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches
  // A right swipe on the first pane opens the phone drawer. The tablet has a sessions control on its rail.
  const swipeTarget = (dx: number) => {
    const index = panes.findIndex(item => item.id === pane.id)
    const next = panes[index + (dx < 0 ? 1 : -1)]
    return next ? next : dx > 0 && index <= 0 && !tablet ? 'menu' as const : null
  }
  const tabs = useRef<HTMLDivElement>(null)
  // `ms` animates the move; 0 follows the finger. The tab pill slides the same share of the way.
  const moveChat = (x: number, ms = 0) => {
    const element = page.current
    if (!element) return
    const transition = ms ? `transform ${ms}ms cubic-bezier(.32,.72,0,1)` : 'none'
    const target = x ? swipeTarget(x) : null
    movePill(tabs.current, target && target !== 'menu' ? target.id : null, Math.abs(x) / (element.clientWidth || window.innerWidth), ms)
    element.style.transition = transition
    element.style.transform = x ? `translateX(${x}px)` : ''
    for (const [peek, side] of [[peekNext.current, 100], [peekPrevious.current, -100]] as const) {
      if (!peek) continue
      peek.style.transition = transition
      peek.style.transform = `translateX(calc(${side}% + ${x}px))`
    }
  }
  const swipeMove = (event: React.TouchEvent) => {
    const start = swipe.current
    if (!start || event.touches.length !== 1) return
    const touch = event.touches[0]
    const dx = touch.clientX - start.x + start.offset, dy = touch.clientY - start.y
    if (start.mode === 'wait') {
      if (Math.abs(dx) < 10 && Math.abs(dy) < 10) return
      if (Math.abs(dx) < Math.abs(dy) * 1.5) { swipe.current = null; return }  // a scroll, not a swipe
      if (window.getSelection()?.toString()) { swipe.current = null; return }  // a long press, then a drag: it extends the selection
      start.mode = 'drag'
      // A next-door pane not seen yet has no footer copy: show this pane's message box as a stand-in.
      for (const peek of [peekNext.current, peekPrevious.current]) {
        const dock = peek?.querySelector<HTMLElement>('.chat-peek-dock')
        if (dock && !dock.childElementCount) dock.innerHTML = dockHtml(page.current, true)
      }
    }
    const now = event.timeStamp
    if (now > start.lastAt) start.speed = start.speed * 0.4 + ((touch.clientX - start.lastX) / (now - start.lastAt)) * 0.6
    start.lastX = touch.clientX; start.lastAt = now
    const target = swipeTarget(dx)
    // With a pane on that side the chat follows the finger; at the end of the row it resists.
    const width = page.current?.clientWidth || window.innerWidth
    moveChat(target && target !== 'menu' ? Math.abs(dx) > width ? Math.sign(dx) * (width + (Math.abs(dx) - width) * 0.25) : dx : dx * 0.25)
  }
  const swipeEnd = (event: React.TouchEvent) => {
    const start = swipe.current
    swipe.current = null
    if (!start || start.mode !== 'drag') return
    const dx = event.changedTouches[0].clientX - start.x + start.offset
    const width = page.current?.clientWidth || window.innerWidth
    const fling = !reduceMotion() && event.timeStamp - start.lastAt < 100 && Math.abs(start.speed) > 0.35 && Math.sign(start.speed) === Math.sign(dx)
    const target = Math.abs(dx) > width * 0.3 || fling ? swipeTarget(dx) : null
    if (!target || target === 'menu') {
      moveChat(0, reduceMotion() ? 0 : 220)
      if (target === 'menu') onMenu()
      return
    }
    if (reduceMotion()) { onOpenPane(target); return }
    // Finish at the finger's speed: a fast fling ends sooner, a slow drag eases in.
    const x = page.current ? new DOMMatrix(getComputedStyle(page.current).transform).m41 : dx
    const time = Math.round(Math.min(320, Math.max(140, Math.abs(width - Math.abs(x)) / Math.max(Math.abs(start.speed), 1.2))))
    moveChat(Math.sign(dx) * width, time)
    leaving.current = setTimeout(() => { leaving.current = null; onOpenPane(target) }, time)
  }
  // Desktop: a two-finger swipe over the stack row or the tab strip, or BAND px above them, scrolls that strip; over the
  // rest of the header it does nothing (stripScroll.ts). The listeners sit on the header parts only: a non-passive wheel
  // listener on the chat would make Chromium wait for the main thread before each chat scroll starts, also while a
  // reply streams. So the band below the tab strip, which lies over the chat, is left out.
  // A mouse wheel (vertical) over a strip scrolls it sideways, with the setting on or off.
  useEffect(() => {
    const panel = panelRef.current
    if (!panel) return
    const desk = matchMedia(WORKSPACE_QUERY)
    const decide = createStripWheel(headerSwipe)
    const wheel = (event: WheelEvent) => {
      const target = event.target as Element | null
      if (!desk.matches || target?.closest(SKIP)) return
      const strips = [...panel.querySelectorAll<HTMLElement>(STRIPS)].filter(strip => strip.offsetHeight > 0)
      const plan = decide(event, dx => ({
        strips: strips.map(strip => {
          const box = boxOf(strip), bar = strip.closest('.chat-header-tabs')
          return bar ? { ...box, left: bar.getBoundingClientRect().left } : box
        }),
        native: scrollsItself(target, panel, dx),
      }))
      if (plan.do === 'pass' || !event.cancelable) return
      event.preventDefault()
      const strip = plan.do === 'scroll' ? strips[plan.strip] : undefined
      if (strip && plan.do === 'scroll') scrollSideways(strip, plan.dx, event.timeStamp)
    }
    let zone: Element[] = []
    const attach = () => {
      for (const part of zone) part.removeEventListener('wheel', wheel as EventListener)
      zone = [...panel.querySelectorAll(HEADER)]
      for (const part of zone) part.addEventListener('wheel', wheel as EventListener, { passive: false })
      for (const parent of panel.querySelectorAll(PARENTS)) observer.observe(parent, { childList: true })
    }
    const observer = new MutationObserver(attach)  // the stack row and the strip come and go with the tabs
    observer.observe(panel, { childList: true })
    attach()
    if (headerSwipe) panel.dataset.stripScroll = ''
    return () => { observer.disconnect(); for (const part of zone) part.removeEventListener('wheel', wheel as EventListener); delete panel.dataset.stripScroll }
  }, [headerSwipe])
  const swipeCancel = () => {
    if (swipe.current?.mode === 'drag') moveChat(0, reduceMotion() ? 0 : 220)
    swipe.current = null
  }
  const moveHeader = (x: number, width: number, ms = 0) => {
    const title = headerTitle.current
    if (!title) return
    title.style.transition = ms ? `transform ${ms}ms cubic-bezier(.32,.72,0,1), opacity ${ms}ms cubic-bezier(.32,.72,0,1)` : 'none'
    title.style.transform = `translateX(${x}px)`
    title.style.opacity = `${Math.max(0, 1 - Math.abs(x) / width * 0.5)}`
  }
  const headerRef = useRef<HTMLElement>(null)
  const headerGhost = useRef<HTMLDivElement | null>(null)
  const headerSwap = useRef(slot?.onSwapTo)
  // Polls replace slot callbacks. Keep the current one without cancelling a hold.
  useLayoutEffect(() => { headerSwap.current = slot?.onSwapTo })
  const canCarryHeader = !!slot?.onSwapTo
  useEffect(() => {
    const header = headerRef.current
    if (!header || !canCarryHeader) return
    let held: { x: number; y: number; lastX: number; lastY: number; active: boolean; moved: boolean; timer: ReturnType<typeof setTimeout>; source: HTMLElement } | null = null
    let over: HTMLElement | null = null
    const end = () => {
      if (held) { clearTimeout(held.timer); if (held.active) headerDragged.current = true; held.source.removeAttribute('data-carried') }
      held = null
      over?.removeAttribute('data-touch-drop'); over = null
      headerGhost.current?.remove(); headerGhost.current = null
    }
    const targetAt = (x: number, y: number) => {
      const target = document.elementFromPoint(x, y)?.closest<HTMLElement>('.slot[data-slot]')
      return target && target !== held?.source ? target : null
    }
    const start = (event: TouchEvent) => {
      end()
      if (event.touches.length !== 1) return
      const target = event.target as Element
      if (target.closest(headerControl)) return
      const source = header.closest<HTMLElement>('.slot[data-slot]')
      if (!source) return
      const touch = event.touches[0]
      held = { x: touch.clientX, y: touch.clientY, lastX: touch.clientX, lastY: touch.clientY, active: false, moved: false, source, timer: setTimeout(() => {
        if (!held) return
        held.active = true; headerDragged.current = true; headerTouch.current = null
        navigator.vibrate?.(12)
        const ghost = document.createElement('div'), label = document.createElement('span')
        ghost.className = 'touch-ghost'; ghost.setAttribute('aria-hidden', 'true')
        ghost.style.transform = `translate3d(${held.lastX}px, ${held.lastY}px, 0)`
        label.textContent = header.querySelector('h1')?.textContent ?? ''
        ghost.append(label); document.body.append(ghost); headerGhost.current = ghost
        source.setAttribute('data-carried', '')
      }, HOLD_MS) }
    }
    const move = (event: TouchEvent) => {
      if (!held) return
      if (event.touches.length !== 1) { end(); return }
      const touch = event.touches[0], distance = Math.hypot(touch.clientX - held.x, touch.clientY - held.y)
      if (held.active) held.moved ||= touch.clientX !== held.lastX || touch.clientY !== held.lastY
      held.lastX = touch.clientX; held.lastY = touch.clientY
      if (!held.active) { if (distance > 10) end(); return }
      event.preventDefault()
      if (headerGhost.current) headerGhost.current.style.transform = `translate3d(${touch.clientX}px, ${touch.clientY}px, 0)`
      const next = targetAt(touch.clientX, touch.clientY)
      if (over !== next) { over?.removeAttribute('data-touch-drop'); over = next; over?.setAttribute('data-touch-drop', '') }
    }
    const up = (event: TouchEvent) => {
      if (!held) return
      if (!held.active) { end(); return }
      event.preventDefault()
      const touch = event.changedTouches[0], target = touch && held.moved ? targetAt(touch.clientX, touch.clientY) : null
      const to = target ? Number(target.dataset.slot) : NaN
      end()
      if (Number.isInteger(to)) headerSwap.current?.(to)
    }
    const extraFinger = (event: TouchEvent) => { if (event.touches.length > 1) end() }
    const context = (event: Event) => { if (held?.active) event.preventDefault() }
    header.addEventListener('touchstart', start, { passive: true })
    header.addEventListener('touchmove', move, { passive: false })
    header.addEventListener('touchend', up, { passive: false })
    header.addEventListener('touchcancel', end)
    header.addEventListener('contextmenu', context)
    window.addEventListener('touchstart', extraFinger, { capture: true, passive: true })
    return () => {
      end()
      header.removeEventListener('touchstart', start); header.removeEventListener('touchmove', move)
      header.removeEventListener('touchend', up); header.removeEventListener('touchcancel', end)
      header.removeEventListener('contextmenu', context)
      window.removeEventListener('touchstart', extraFinger, true)
    }
  }, [canCarryHeader, pane.id, slot?.index])
  const headerStart = (event: React.TouchEvent) => {
    headerTouch.current = null
    if (tablet && (event.target as Element).closest('.chat-header-tabs, .compact-status-anchor, dialog')) return
    if (!sidePin?.pinned || sidePin.total <= 1 || event.touches.length !== 1 || !headerTitle.current) return
    const touch = event.touches[0], width = event.currentTarget.clientWidth || window.innerWidth
    const x = new DOMMatrix(getComputedStyle(headerTitle.current).transform).m41
    if (headerLeaving.current) { clearTimeout(headerLeaving.current); headerLeaving.current = null }
    moveHeader(x, width)
    const offset = Math.abs(x) > width ? Math.sign(x) * (width + (Math.abs(x) - width) * 4) : x
    headerDragged.current = !!x
    headerTouch.current = { x: touch.clientX, y: touch.clientY, offset, width, mode: x ? 'drag' : 'wait', lastX: touch.clientX, lastAt: event.timeStamp, speed: 0 }
  }
  const headerMove = (event: React.TouchEvent) => {
    const start = headerTouch.current
    if (!start || event.touches.length !== 1) return
    const touch = event.touches[0], dx = touch.clientX - start.x + start.offset, dy = touch.clientY - start.y
    if (start.mode === 'wait') {
      if (Math.abs(dx) < 10 && Math.abs(dy) < 10) return
      if (Math.abs(dx) <= Math.abs(dy) * 1.5 || window.getSelection()?.toString()) { headerTouch.current = null; return }
      start.mode = 'drag'; headerDragged.current = true
    }
    const now = event.timeStamp
    if (now > start.lastAt) start.speed = start.speed * 0.4 + (touch.clientX - start.lastX) / (now - start.lastAt) * 0.6
    start.lastX = touch.clientX; start.lastAt = now
    const x = Math.abs(dx) > start.width ? Math.sign(dx) * (start.width + (Math.abs(dx) - start.width) * 0.25) : dx
    moveHeader(x, start.width)
  }
  const headerEnd = (event: React.TouchEvent, cancelled = false) => {
    const start = headerTouch.current
    headerTouch.current = null
    if (!start || start.mode !== 'drag') return
    const dx = (event.changedTouches[0]?.clientX ?? start.lastX) - start.x + start.offset
    const reduced = reduceMotion()
    const fling = !reduced && event.timeStamp - start.lastAt < 100 && Math.abs(start.speed) > 0.35 && Math.sign(start.speed) === Math.sign(dx)
    if (cancelled || !sidePin?.pinned || sidePin.total <= 1 || !(Math.abs(dx) > start.width * 0.3 || fling)) {
      moveHeader(0, start.width, reduced ? 0 : 200)
      return
    }
    const step = () => { headerLeaving.current = null; moveHeader(0, start.width); sidePin.onStep(dx < 0 ? 1 : -1) }
    if (reduced) { step(); return }
    const x = headerTitle.current ? new DOMMatrix(getComputedStyle(headerTitle.current).transform).m41 : dx
    const time = Math.round(Math.max(140, Math.min(260, Math.abs(start.width - Math.abs(x)) / Math.max(Math.abs(start.speed), 1.2))))
    moveHeader(Math.sign(dx) * start.width, start.width, time)
    headerLeaving.current = setTimeout(step, time)
  }
  useEffect(() => { tabs.current?.querySelector<HTMLElement>('[aria-selected="true"]')?.scrollIntoView({ inline: 'nearest', block: 'nearest' }) }, [pane.id])
  const content = useRef<HTMLDivElement>(null)
  const restore = useRef(scrollByPane.get(pane.id) ?? null)
  // Quick Reply's command center buttons open this pane's terminal view while its chat is open. showTerminal() has
  // marked the pane already. The chat goes back to the bottom afterwards: an effect may not change the saved place.
  const showTerm = useEffectEvent(() => setTermState(true))
  useEffect(() => onShowTerminal(pane.id, showTerm), [pane.id])
  const sticky = useRef(scrollByPane.get(pane.id)?.bottom ?? true)
  // Set while older rows join above the reader: the held row, its place in the list, and the ids of the rows that are on their way.
  const prepend = useRef<{ id: string; top: number; rows: Set<string> } | null>(null)
  const pin = useRef<{ top: number; height: number; client: number } | null>(null)
  const moved = useRef(false)
  // The terminal view replaces the scroller; a new one starts at the top, so the old pin does not apply to it.
  useLayoutEffect(() => () => { pin.current = null; prepend.current = null }, [term])
  const reading = useRef<{ width: number; anchor: ReadingAnchor | null; restoredTop: number | null }>({
    width: 0, anchor: null, restoredTop: null,
  })
  const readingFrame = useRef<number | null>(null)
  // The chat stands still while text in it is selected: a scroll under the finger would move the selection.
  const frozen = useRef(false)
  const recordPin = useCallback((view: HTMLDivElement) => {
    // The bottom itself, not the current top: a re-stick 80px short must not move the 90px threshold.
    pin.current = { top: view.scrollHeight - view.clientHeight, height: view.scrollHeight, client: view.clientHeight }
    moved.current = false
  }, [])
  const toBottom = useCallback((view: HTMLDivElement, scrollTo = false) => {
    if (scrollTo) view.scrollTo({ top: view.scrollHeight })
    else view.scrollTop = view.scrollHeight
    recordPin(view)
  }, [recordPin])
  // B699/B706: a scroll event can lag content growth, a clamp, or a chat poll. Decide from the geometry the chat
  // last pinned at the bottom: the reader left only when the view moved 90px up from there on the same layout.
  // When the layout changed too (a clamp and regrow, or a scroll while content grows), only user input decides.
  const leftBottom = useCallback((view: HTMLDivElement): boolean => {
    const { scrollTop, scrollHeight, clientHeight } = view, saved = pin.current
    const gap = scrollHeight - scrollTop - clientHeight
    if (!saved) return gap >= 90
    if (gap < 90 || saved.top - scrollTop < 90) return false
    if (scrollHeight === saved.height && clientHeight === saved.client) return true
    return moved.current
  }, [])
  const followBottom = useCallback(() => {
    if (!sticky.current) return false
    const view = viewport.current
    if (view && leftBottom(view)) {
      sticky.current = false
      setJump(true)
      scrollByPane.set(pane.id, { top: view.scrollTop, bottom: false })
      return false
    }
    const selection = window.getSelection()
    frozen.current = !!selection && !selection.isCollapsed && !!view?.contains(selection.anchorNode)
    if (!frozen.current) {
      reading.current.anchor = null
      reading.current.restoredTop = null
    }
    return !frozen.current
  }, [leftBottom, pane.id])
  const rememberReadingPosition = useCallback(() => {
    if (readingFrame.current !== null) return
    readingFrame.current = requestAnimationFrame(() => {
      readingFrame.current = null
      const view = viewport.current, position = reading.current
      if (!view || !position.width || view.clientWidth !== position.width || view.scrollTop === position.restoredTop || followBottom()) return
      position.anchor = takeReadingAnchor(view)
    })
  }, [followBottom])
  useEffect(() => {
    const view = viewport.current
    if (!view) return
    const move = () => { moved.current = true }
    const key = (event: KeyboardEvent) => {
      if (event.currentTarget === document && document.activeElement !== document.body && !view.contains(document.activeElement)) return
      if (!['PageUp', 'PageDown', 'ArrowUp', 'ArrowDown', 'Home', 'End', ' '].includes(event.key)) return
      const target = event.target
      if (target instanceof Element && (target.closest('input, textarea, select') || target.closest<HTMLElement>('[contenteditable]')?.isContentEditable)) return
      move()
    }
    for (const event of ['wheel', 'touchmove', 'pointerdown']) view.addEventListener(event, move, { passive: true })
    view.addEventListener('keydown', key, { passive: true })
    document.addEventListener('keydown', key, { passive: true })
    return () => {
      for (const event of ['wheel', 'touchmove', 'pointerdown']) view.removeEventListener(event, move)
      view.removeEventListener('keydown', key)
      document.removeEventListener('keydown', key)
    }
  }, [term])
  const keysRef = useRef<HTMLDivElement>(null)
  // Menus opened from ⋯ hang below it, right-aligned (a popover is 288px wide).
  const menuAnchor = (): Anchor | undefined => { const box = keysRef.current?.getBoundingClientRect(); return box && { x: box.right - 288, y: box.bottom + 4 } }
  // A sleeping tab (sleep.ts): the history is read-only; a send or Wake starts the agent again first.
  const sleeping = data ? data.sleeping ?? null : pane.sleeping ?? null
  const [waking, setWaking] = useState(false)
  const state = sleeping ? ASLEEP : data?.state ?? pane.state
  // B1368: the word, the working line, the Done line and Send/Stop. Every action gate keeps state (server's Working).
  const shown = sleeping ? ASLEEP : shownState(data ?? pane)
  const writable = data?.writable ?? false
  const activePane = { ...pane, agent: data?.agent ?? pane.agent, holdEpoch: data ? data.holdEpoch : pane.holdEpoch }
  const dockAttention = data?.attention
  const bridge = bridgeOf(dockAttention)
  const screenCard = bridge ? null : (data?.approval as Approval | null) ?? dockAttention
  const screenKeys = screenKeysFor(activePane.agent, screenCard)
  // Ctrl+C always works (Claude maps a missing binding to [], and Stop on a running ! command sends it), except on an
  // Antigravity approval card, which takes no raw key at all: the server refuses each one there (B1415 r1 #5, r2 #3).
  const agyApprovalNoKeys = activePane.agent === 'antigravity' && !!data?.approval && screenCard === data.approval
    && Array.isArray(screenKeys) && !screenKeys.length
  const allowsKey = (key: string) => (key === 'C-c' && !agyApprovalNoKeys) || screenKeys === undefined || screenKeys.includes(key)
  // Files dragged in from the desktop attach to this chat's composer (chatDrop.ts).
  const { dropping, fileDrop } = useFileDrop(activePane.id, dropRefusal({ agent: activePane.agent, writable: activePane.writable && writable }, draft, !!data), setToast)
  const terminalPaste = useRef<{ files: File[]; key: string } | null>(null)
  useEffect(() => {
    const pending = terminalPaste.current
    if (!pending || term) return
    terminalPaste.current = null
    if (pending.key !== draftKey || !sendToComposer(pane.id, pending.files))
      setToast('Could not attach the image. Paste it in the chat once it is ready.')
  }, [term, draftKey, pane.id])
  // The name the tab shows: the pane's own name, else the session's (a bare number is not a name).
  const claudeName = pane.pane_name || (session && !/^\d+$/.test(session.name) ? session.name : '')
  // The chat can open before its live rows are here; the rows it was left with wait in leftRows until then.
  const joinData = (shown?: Joined) => joinLive(shown?.source ? shown : jump ? leftRows.get(pane.id) : undefined, data, !jump)
  const [joinedRows, setJoined] = useState(() => joinData())
  let joined = joinedRows
  if (joined.source !== data) setJoined(joined = joinData(joined))
  const messages = joined.rows
  const latestJoined = useRef(joined)
  useLayoutEffect(() => {
    latestJoined.current = joined
    if (joined.source) rememberRows(pane.id, jump ? joined : null)
  }, [pane.id, joined, jump])
  const canGrantReview = !!pane.review_grant
  const stoppedReview = useMemo(() => {
    if (!canGrantReview) return
    for (let index = messages.length - 1; index >= 0; index--) {
      const message = messages[index]
      if (message.role !== 'user' || message.kind || message.source !== 'tether') continue
      const kind = parseReview(message.text)?.kind
      if (kind === 'stopped') return message.id
      if (kind === 'granted' || kind === 'summary') return
    }
  }, [canGrantReview, messages])
  // A stall notice gets the card's buttons while the listing still shows that review as stalled (B1051).
  const stalls = pane.review_stalls
  const stallNotices = useMemo(() => {
    const found = new Map<string, NonNullable<Pane['review_stalls']>[number]>()
    if (!stalls?.length) return found
    for (const message of messages) {
      if (message.role !== 'user' || message.kind || message.source !== 'tether') continue
      const review = parseReview(message.text)
      const stall = review?.kind === 'stalled' ? stalls.find(item => item.id === review.id && item.reviewer === review.tab) : undefined
      if (stall) found.set(message.id, stall)
    }
    return found
  }, [stalls, messages])
  // Up-arrow recall offers only what the person typed: not the status, review and rules prompts Tether typed in.
  const sentPrompts = useMemo(() => messages.filter(message => message.role === 'user' && !message.kind && message.source !== 'tether' && !INTERRUPTED.has(message.text.trim())).map(message => message.text), [messages])
  // Read a new reply aloud when its turn ends. Replies already there when the chat opens are not read.
  useEffect(() => readAloud ? keepAudioUnlocked() : undefined, [readAloud])
  // Hands-free: when the reading ends, ask the composer to start the mic.
  const [listenRequest, setListenRequest] = useState(0)
  const lastReply = useMemo(() => [...messages].reverse().find(message => message.role === 'assistant' && !message.kind), [messages])
  let activeNeedsId: string | null = null
  if (shown !== 'Working' && !activePane.done && messages.length) {
    for (let i = messages.length - 1; i >= 0; i--) {
      const msg = messages[i]
      if (msg.kind === 'notice' || msg.kind === 'watch') continue
      if (msg.role === 'assistant' && !msg.kind) activeNeedsId = msg.id
      break
    }
  }
  const setDraftRef = useRef(setDraft)
  useLayoutEffect(() => { setDraftRef.current = setDraft })
  const prefillNeeds = useCallback<PrefillDraft>((edit, focus = false) => {
    setDraftRef.current(edit)
    if (!focus) return
    requestAnimationFrame(() => {
      const box = panelRef.current?.querySelector<HTMLTextAreaElement>('.composer textarea')
      box?.focus()
      box?.setSelectionRange(box.value.length, box.value.length)
    })
  }, [])
  const readUpTo = useRef<string | null | undefined>(undefined)
  const cachedAtOpen = useRef(chatCache.get(pane.id))
  useEffect(() => {
    if (!data || received === cachedAtOpen.current) return  // saved data is not "there when the chat opens"; wait for fresh data
    if (readUpTo.current === undefined || !readAloud) { readUpTo.current = lastReply?.id ?? null; return }
    if (shown === 'Working' || !lastReply || lastReply.id === readUpTo.current) return
    readUpTo.current = lastReply.id
    if (document.visibilityState !== 'visible' || !onScreen) return
    speak(lastReply.text, lastReply.text, handsFree && micOk && writable ? () => {
      if (shownDraft.current === draftMount) setListenRequest(count => count + 1)
    } : undefined)
  }, [data, received, shown, lastReply, readAloud, handsFree, micOk, writable, draftMount, onScreen])
  useEffect(() => () => stopSpeaking(), [])
  const [pending, setPendingState] = useState<Pending[]>(() => pendingByPane.get(pane.id) ?? [])
  // A running `!` command shows in the thread with its live output, so its queued bubble is hidden.
  const bang = activePane.agent === 'claude' ? data?.bang : undefined
  const bangItem = runningShell(bang?.command, pending)
  const notes = pending.filter(item => item.terminal)
  const newestNote = notes[notes.length - 1]
  const noteVerb = (items: Pending[]) => items.some(item => item.terminal?.unconfirmed) ? 'sent to' : 'ran in'
  const queued = pending.filter(item => !item.terminal && item !== bangItem)
  // B1172: the server reports text in the agent's input box only after it stays the same for 2 s. A message this box is
  // still sending can sit there that long (a slow paste or confirmation), so it is not shown twice.
  const inputDraft = data?.inputDraft && !queued.some(item => !item.failed && item.deliveryUnknown === undefined
    && item.text.replace(/\s+/g, '') === data.inputDraft!.text.replace(/\s+/g, '')) ? data.inputDraft : undefined
  const notSent = queued.filter(item => item.failed && !item.resend).length
  const uncertain = queued.filter(item => item.deliveryUnknown !== undefined).length
  const checking = queued.filter(item => item.checkUntil !== undefined || item.resend).length
  // Match the server preview to local bubbles. Show the remaining entries in screen order.
  const localWaiting = queued.filter(isWaiting)
  const { foreign, matches: localMatches } = matchQueuedById(data?.queued ?? [], localWaiting)
  const queueMatches = new Map(localWaiting.map((item, index) => [item.id, localMatches[index]]))
  // A direct tab's host holds the queue and gives each entry back by its id (B1930). Show its entries, and only the local
  // bubbles that are not among them.
  const direct = activePane.agent_channel === 'acp' || data?.agent_channel === 'acp'
  const otherQueued = direct ? data?.queued ?? [] : foreign
  const bubbles = direct ? queued.filter(item => !queueMatches.get(item.id)) : queued
  const held = otherQueued.filter(entry => entry.held).length
  const waitingAll = bubbles.length - notSent - uncertain - checking + otherQueued.length - held
  // Codex steers are not queued: they send at the next tool call or when the turn ends (B638).
  const hasSteers = (data?.queued ?? []).some(entry => entry.kind === 'steer' || entry.kind === 'rejected')
  // Claude's "edit queued" pulls back its whole queue. With more than one entry, the cancel button says so, without a
  // count: the server shows at most 50 entries.
  const cancelLabel = activePane.agent !== 'claude' || direct ? 'Hide this queued message' : waitingAll > 1 ? 'Cancel all queued messages' : 'Cancel this queued message'
  // Codex pulls back only its last queued entry (B637): the edit key pops the last queued message, never a steer.
  const codexQueue = activePane.agent === 'codex' && !direct ? (data?.queued ?? []).filter(entry => !entry.kind || entry.kind === 'queued') : []
  const codexLast = codexQueue[codexQueue.length - 1]
  // A prompt this box sent can be last in the Codex queue. Its own bubble then offers the pull-back.
  const codexLastLocal = codexLast && !otherQueued.includes(codexLast) ? localWaiting.find(item => queueMatches.get(item.id) === codexLast) : undefined
  const queueLabel = [waitingAll ? `${waitingAll} ${hasSteers ? 'waiting' : 'queued'}` : '',
    checking ? checking === 1 ? 'Checking delivery…' : `Checking ${checking} deliveries…` : '', notSent + held ? `${notSent + held} not sent` : '',
    uncertain ? `${uncertain} ${uncertain === 1 ? 'delivery' : 'deliveries'} unknown` : ''].filter(Boolean).join(' · ')
  const setPending = useCallback((update: (list: Pending[]) => Pending[]) => setPendingState(list => { const next = update(list); pendingByPane.set(pane.id, next); savePending(); return next }), [pane.id])
  const dataReceivedAt = useRef(0)
  useEffect(() => { dataReceivedAt.current = received && received !== cachedAtOpen.current ? Date.now() : 0 }, [received])
  const refreshedFor = useRef(new WeakSet<Pending>())
  const [recheck, setRecheck] = useState(0)
  useEffect(() => {
    const now = Date.now()
    let left: Pending[]
    let needsRefresh = false
    // Reconcile only against a real transcript. A partial body (an error, an old server) keeps the queue as it is.
    if (data && (!data.session || data.session === pane.id) && transcript) {
      const cached = received === cachedAtOpen.current
      const card = data.attention || data.approval || data.plan
      const lastId = () => data.messages[data.messages.length - 1]?.id ?? null
      const receipts = new Map<Pending, string[]>()
      const candidates = new Map<string, number>()
      if (!cached && data.agent === 'antigravity' && data.session === pane.id) {
        for (const item of pending) {
          if (!item.deliveryUnknown) continue
          const ids = antigravityReceipts(item, data)
          receipts.set(item, ids)
          for (const id of ids) candidates.set(id, (candidates.get(id) ?? 0) + 1)
        }
      }
      left = pending.flatMap(item => {
        if (item.deliveryUnknown !== undefined) {
          // A check that ended without an answer (B1625) still clears when the message turns up.
          if (!cached && item.deliveryUnknown === null && item.sentAt !== undefined) return afterTranscript(item, data, pending) ? [item] : []
          const ids = receipts.get(item)
          // The same receipt can fit more than one send of identical text. Keep those sends unresolved.
          return ids?.length === 1 && candidates.get(ids[0]) === 1 ? [] : [item]
        }
        // A cached chat is older than this check. The effect below ends the check with its own read.
        if (item.checkUntil !== undefined) return cached ? [item] : afterTranscript(item, data, pending) ? [item] : []
        if (cached && !keepPending(item)) return keepPendingOnLoad(item) ? [item] : []
        const next = afterTranscript(item, data, pending)
        if (!next || !keepPending(next)) return []
        // A pane's first prompt starts a thread where there was none; that is a chat effect too.
        const threadChanged = changedThread(item, data) || (item.thread === null && data.thread != null)
        // An unconfirmed command may have been refused. Output of the running turn must not hide that note.
        if (item.terminal) return card || threadChanged || (!item.terminal.unconfirmed && lastId() !== item.terminal.lastId) ? [] : [item]
        if (next.failed || !slashCommand(next.text) || now - next.at <= SLASH_CHECK) return [next]
        // These cards open at once, even while the agent works: /btw, /mcp, /config, /permissions. The command ran.
        if (['side', 'dialog', 'permissions', 'panel', 'command-center'].includes(data.attention?.reason ?? '')) return []
        // /btw can finish even while the agent works, either with a saved side answer or after its timeout.
        if (/^\/btw\s/.test(next.text.trim())) {
          const question = squash(next.text.trim().slice(4))
          const answered = question && data.messages.some(message => message.kind === 'side' && squash(message.title ?? '') === question)
          return data.state !== 'Working' || answered || now - next.at > BTW_TIMEOUT ? [] : [next]
        }
        if (next !== item) return [next]
        const fresh = dataReceivedAt.current >= item.at + SLASH_CHECK
        if (data.state === 'Working') {
          // Claude runs some commands at once while it works (/rename) and records only the ones it really queues (/compact).
          // A command missing from a fresh copy of Claude's queue ran or left the queue, so it is not waiting (B1600).
          // Codex also runs some at once (/rename) but refuses others on its screen (/compact), so point to the terminal (B1601).
          // Its queue is null when Tether could not read the screen. That proves nothing, so the bubble stays.
          // A direct Codex tab has no terminal to point to, so the bubble stays.
          if (!['claude', 'codex'].includes(data.agent ?? '') || data.agent === 'codex' && data.agent_channel === 'acp' || !Array.isArray(data.queued) || matchQueued(data.queued, [item]).matches[0]) return [item]
          if (fresh) return data.agent === 'codex' ? [{ ...item, terminal: { lastId: lastId(), unconfirmed: true } }] : []
        }
        // Only a confirmed Idle pane says the command ran with no output. Other states (Unknown, Unavailable, Approval) leave quietly, as before.
        // A card or a new thread shows its effect in the chat, so leave quietly too.
        else if (data.state !== 'Idle' || card || threadChanged) return []
        else if (fresh) return [{ ...item, terminal: { lastId: lastId() } }]
        // A stream can report the same version without delivering another data object. Ask for one fresh read.
        if (!refreshedFor.current.has(item)) { refreshedFor.current.add(item); needsRefresh = true }
        return [item]
      })
    } else left = pending.filter(item => !item.terminal || keepPending(item))
    // B1942: a direct tab's bubble keeps the host's id for its queued message, from the send's own reply. When another
    // device takes that message back unsent, the host names the id and the bubble goes. The id is a uuid, so a cached
    // read or another conversation cannot name it by mistake. A sent message is never named: its bubble waits for the
    // transcript. A bubble with no id (an old host, a lost reply) waits as before.
    if (direct && data && (!data.session || data.session === pane.id) && data.queue_taken?.length) {
      const taken = new Set(data.queue_taken)
      left = left.filter(item => !isWaiting(item) || item.queueId === undefined || !taken.has(item.queueId))
    }
    const unchanged = left.length === pending.length && left.every((item, index) => item === pending[index])
    setPending(list => list !== pending || unchanged ? list : left)
    if (needsRefresh) void refresh()
    // Recheck unresolved commands at their deadlines. Notes only need a timer for expiry.
    const deadline = Math.min(...left.flatMap(item => {
      if (item.terminal) return [item.at + PENDING_TTL]
      if (item.failed || item.deliveryUnknown !== undefined || item.checkUntil !== undefined || !slashCommand(item.text)) return []
      const deadlines = [item.at + SLASH_CHECK + 1]
      if (/^\/btw\s/.test(item.text.trim())) deadlines.push(item.at + BTW_TIMEOUT + 1)
      return deadlines.filter(at => at > now)
    }))
    if (!Number.isFinite(deadline)) return
    const timer = window.setTimeout(() => setRecheck(n => n + 1), Math.max(0, deadline - Date.now()))
    return () => window.clearTimeout(timer)
  }, [data, received, transcript, pane.id, pending, recheck, refresh, setPending, direct])
  const readChat = useCallback(async () => {
    const fresh = await api<ChatData>(`chat?session=${encodeURIComponent(pane.id)}&limit=${LIVE_ROWS}&sends=1`).catch(() => null)
    return fresh && Array.isArray(fresh.messages) ? cleanChat(fresh)! : null
  }, [api, pane.id])
  // End a delivery check with a read that starts after the check time. A chat that cannot be read decides nothing: try again.
  const checkAt = Math.min(...pending.flatMap(item => item.checkUntil ?? []))
  useEffect(() => {
    if (!Number.isFinite(checkAt)) return
    let timer: number, stopped = false
    const check = async () => {
      const started = Date.now()
      const fresh = await readChat()
      if (stopped) return
      if (fresh && fresh.session === pane.id) {
        setPending(list => list.flatMap(item => item.checkUntil === undefined || item.checkUntil > started ? [item] : afterDeliveryCheck(item, fresh, list) ?? []))
      }
      timer = window.setTimeout(check, DELIVERY_RECHECK)  // the effect stops this when no check is left
    }
    timer = window.setTimeout(check, Math.max(0, checkAt - Date.now()))
    return () => { stopped = true; window.clearTimeout(timer) }
  }, [checkAt, pane.id, readChat, setPending])
  useEffect(() => {
    if (!toast) return
    const timer = setTimeout(() => setToast(''), 6000)
    return () => clearTimeout(timer)
  }, [toast])
  useEffect(() => {
    if (!keysOpen) return
    const dismiss = (event: MouseEvent) => { if (!keysRef.current?.contains(event.target as Node)) setKeysOpen(false) }
    document.addEventListener('click', dismiss)
    return () => document.removeEventListener('click', dismiss)
  }, [keysOpen])
  // A workspace slot clips what overflows it, and a short grid row can be under 120px tall. There the … menu opens in
  // the top layer (popover), under the … button and inside the window, and it moves when the window or slot resizes (B378).
  useLayoutEffect(() => {
    const keys = keysRef.current, menu = keys?.querySelector<HTMLElement>('.keys-menu'), panel = panelRef.current
    if (!keysOpen || !(inWorkspace || (tablet && workspaceTools)) || !keys || !menu || !panel || typeof menu.showPopover !== 'function') return
    menu.popover = 'manual'
    menu.showPopover()
    const place = () => {
      const button = keys.getBoundingClientRect(), gap = 4, edge = 8, scrolled = menu.scrollTop
      Object.assign(menu.style, { inset: 'auto', margin: '0', maxHeight: 'none', overflowY: 'auto', overscrollBehavior: 'contain' })
      const width = menu.offsetWidth, below = window.innerHeight - button.bottom - gap - edge, above = button.top - gap - edge
      const up = below < Math.min(menu.scrollHeight, 240) && above > below
      menu.style.maxHeight = `${Math.max(0, Math.floor(up ? above : below))}px`
      menu.style.left = `${Math.max(edge, Math.min(button.right - width, window.innerWidth - width - edge))}px`
      if (up) menu.style.bottom = `${window.innerHeight - button.top + gap}px`
      else menu.style.top = `${button.bottom + gap}px`
      // Keep the reader's place, and keep the focused item in view when the menu gets shorter.
      menu.scrollTop = scrolled
      if (menu.contains(document.activeElement)) (document.activeElement as HTMLElement).scrollIntoView({ block: 'nearest' })
    }
    place()
    const observer = new ResizeObserver(place)
    observer.observe(panel)
    window.addEventListener('resize', place)
    return () => {
      observer.disconnect()
      window.removeEventListener('resize', place)
      if (menu.matches(':popover-open')) menu.hidePopover()
      menu.removeAttribute('popover')
      menu.removeAttribute('style')
    }
  }, [inWorkspace, keysOpen, tablet, workspaceTools])
  // When a header or menu action hides the focused control (a menu item closes the menu, Back to chat folds the terminal
  // button, a pin folds), focus moves to the … button, not to the page (WCAG 2.4.3). Only while focus was in this header.
  // A resize can hide it too: a menu item or header button folds or unfolds at a container breakpoint.
  // It acts only when the header control that last had focus is gone or hidden: focus the user moved away stays put.
  const headerFocus = useRef<HTMLElement | null>(null)
  const rescueFocus = useRef(() => {})
  useLayoutEffect(() => {
    rescueFocus.current = () => {
      const last = headerFocus.current, active = document.activeElement
      if (!last || (last.isConnected && last.getClientRects().length)) return
      if (!active || active === document.body || active === last) focusKeys()
    }
  })
  useLayoutEffect(() => rescueFocus.current(), [keysOpen, term, sidePin?.pinned])
  useEffect(() => {
    const panel = panelRef.current
    if (!panel) return
    const observer = new ResizeObserver(() => rescueFocus.current())
    observer.observe(panel)
    // A press outside the header moves the user away, even where it leaves focus on the page (empty chat space).
    const away = (event: PointerEvent) => { if (!headerRef.current?.contains(event.target as Node)) headerFocus.current = null }
    document.addEventListener('pointerdown', away, true)
    return () => { observer.disconnect(); document.removeEventListener('pointerdown', away, true) }
  }, [])
  useLayoutEffect(() => {
    const view = viewport.current
    if (!view) { pin.current = null; return }
    if (restore.current && data) {
      // Messages render a moment after the data arrives; keep the saved place while the content grows.
      if (!restore.current.bottom) { const top = restore.current.top; hold.current = { top, until: Date.now() + 2000 }; view.scrollTop = top; setJump(true) }
      else toBottom(view)
      restore.current = null
    } else {
      // Keep the same rule as onScroll: follow layout/content growth, not an unchanged poll over a small scroll.
      const saved = pin.current, layout = !saved || view.scrollHeight !== saved.height || view.clientHeight !== saved.client
      if ((sticky.current && !saved) || (layout && followBottom())) toBottom(view)
    }
  }, [data, followBottom, term, toBottom])
  const [picks, setPicks] = useState(0)
  // After a search pick: once the message is in the page, center it and flash it.
  useEffect(() => {
    const id = target.current, view = viewport.current
    if (!id || !view) return
    const timer = setTimeout(() => {
      const element = view.querySelector<HTMLElement>(`[data-msg-id="${CSS.escape(id)}"]`)
      if (!element) return
      target.current = null; sticky.current = false; setJump(true)
      // A hit inside a fold (a scheduled run, a watch cycle) must show: open each closed fold around it.
      for (let fold = element.parentElement?.closest('details'); fold; fold = fold.parentElement?.closest('details')) fold.open = true
      element.scrollIntoView({ block: element.offsetHeight > view.clientHeight * .6 ? 'start' : 'center' })  // a tall message starts at the top
      if (element.offsetHeight > view.clientHeight * .6) view.scrollTop -= 16
      hold.current = { top: view.scrollTop, until: Date.now() + 1500 }
      // A page that is still joining above now holds this row, not the one that was read before the pick.
      if (prepend.current && content.current) Object.assign(prepend.current, { id, top: element.getBoundingClientRect().top - content.current.getBoundingClientRect().top })
      element.classList.add('search-hit')
      setTimeout(() => element.classList.remove('search-hit'), 2400)
    }, 80)
    return () => clearTimeout(timer)
  }, [messages, picks, term])
  // After a selection clears, the chat catches up with what arrived while it stood still.
  useEffect(() => {
    const caughtUp = () => { const view = viewport.current; if (frozen.current && view && followBottom()) toBottom(view) }
    document.addEventListener('selectionchange', caughtUp)
    return () => document.removeEventListener('selectionchange', caughtUp)
  }, [followBottom, toBottom])
  useEffect(() => {
    const view = viewport.current, list = content.current
    if (!view || !list) return
    const position = reading.current
    position.width = view.clientWidth
    const observer = new ResizeObserver(() => {
      const width = view.clientWidth
      const widthChanged = width > 0 && width !== position.width
      if (prepend.current) {
        const { id, top } = prepend.current, row = list.querySelector<HTMLElement>(`[data-msg-id="${CSS.escape(id)}"]`)
        const added = row ? row.getBoundingClientRect().top - list.getBoundingClientRect().top - top : 0
        if (Math.abs(added) >= 1 && !sticky.current) {
          const from = view.scrollTop
          view.scrollTop += added
          // Near the top the scroller stops at 0: what it could not move stays due until the rows come.
          const went = view.scrollTop - from
          if (hold.current) hold.current.top += went
          prepend.current.top += went
        }
        // The placeholder rows leave one render before the last page's rows come: hold on until those are here (B1945).
        const { rows } = prepend.current
        if (!row || sticky.current || [...list.querySelectorAll('[data-msg-id]')].some(shown => rows.has(shown.getAttribute('data-msg-id')!.replace(/^watch:/, '')))) {
          prepend.current = null
          view.style.overflowAnchor = ''
        }
      }
      if (hold.current && Date.now() < hold.current.until) {
        view.scrollTop = hold.current.top
        if (widthChanged) {
          position.restoredTop = null
          rememberReadingPosition()
        }
      } else if (followBottom()) {
        toBottom(view)
      } else if (widthChanged && position.anchor) {
        if (restoreReadingAnchor(view, position.anchor)) {
          // A resize scroll can clamp at either end. Keep the anchor until the reader moves again.
          position.restoredTop = view.scrollTop
        } else {
          position.anchor = null
          position.restoredTop = null
          rememberReadingPosition()
        }
      }
      if (widthChanged) position.width = width
    })
    observer.observe(list)
    observer.observe(view)
    return () => {
      observer.disconnect()
      if (readingFrame.current !== null) cancelAnimationFrame(readingFrame.current)
      readingFrame.current = null
      position.anchor = null
      position.restoredTop = null
    }
  }, [followBottom, rememberReadingPosition, term, toBottom])
  const lastFailure = useRef<unknown>(null)
  const cardError = useRef(false)
  async function write(path: string, body: object, reply?: (value: unknown) => void) {
    setSendError(''); setDraftBlocked(false); setUnsentNote(''); lastFailure.current = null; cardError.current = false
    try {
      const value = await api(path, body)
      reply?.(value)
    } catch (error) {
      // An Antigravity send that failed after its paste may have left text in its input box (B1038). This composer
      // shows the note and offers Clear. A new conversation's composer shows the note without Clear (see unsentNote).
      const unsent = error instanceof ApiError ? error.unsent ?? '' : ''
      if (error instanceof ApiError && error.status === 409) {
        await refresh()
        if (shownDraft.current === draftMount) {
          setToast(error.hold || ['key', 'pick', 'menu', 'approval', 'type', 'input-draft'].includes(path) ? errorText(error) : 'The thread changed. Review the chat, then try again.')
          if (unsent) { setSendError(unsent); setDraftBlocked(true); setUnsentNote(unsent) }
        } else if (unsent && shownDraft.current !== null) setSendError(unsent)
      } else {
        lastFailure.current = error
        if (shownDraft.current === draftMount) {
          setSendError(errorText(error)); setDraftBlocked(error instanceof ApiError && (error.draft || !!unsent)); setUnsentNote(unsent)
        } else if (unsent && shownDraft.current !== null) setSendError(unsent)
      }
      return false
    }
    await refresh(); onUpdate(); return true
  }
  function clearRecoveredQueue() {
    if (shownDraft.current === null) return
    const ids = new Set(pending.filter(item => item.thread === draftThread && !item.terminal).map(item => item.id))
    setPending(list => list.filter(item => item.failed || item.checkUntil !== undefined || !ids.has(item.id)))
  }
  // Claude: Up pulls every queued message back into its input. Tether moves the text here if it can verify it.
  // Codex: its edit key pulls back the last entry read from its screen (B479, B637). The server checks that this entry is
  // still the last one and that Codex's input is empty, then moves the text here.
  // Antigravity: Tether does not pull back its queue, so the × only hides a bubble this box sent.
  // id null: an entry another sender queued. Claude returns the whole queue, so it lands in the message box the same way.
  async function unqueue(id: number | null) {
    const codex = activePane.agent === 'codex' && (id === null || id === codexLastLocal?.id)
    if (direct || activePane.agent !== 'claude' && !codex) { setPending(list => list.filter(other => other.id !== id)); return }
    // Codex: the server refuses unless this is still the last entry of a queue this long.
    if (!data) return
    const body = !codex ? { session: pane.id, thread: draftThread, holdEpoch: data.holdEpoch }
      : codexLast && { session: pane.id, thread: draftThread, holdEpoch: data.holdEpoch, expect: codexLast.text, count: codexQueue.length }
    if (!body) return
    try {
      const { text, kept } = await api<{ text: string; kept?: string }>('unqueue', body)
      if (!codex) clearRecoveredQueue()
      else if (id !== null) setPending(list => list.filter(other => other.id !== id))
      if (text) setDraft(current => current ? `${current}\n${text}` : text)
      if (shownDraft.current === draftMount) setToast(kept ?? 'Cancelled. The queued text is back in your message box.')
    } catch (error) {
      if (shownDraft.current !== draftMount) return
      if (!codex) setPending(list => list.filter(other => other.id !== id))  // a Codex entry is still queued
      setToast(prefixedErrorText(error, 'Not cancelled: '))
    }
  }
  // Direct tabs: the host gives back exactly this entry, or refuses when the agent already has it.
  async function takeBack(entry: QueueEntry) {
    if (!data) return
    const own = localWaiting.find(item => queueMatches.get(item.id) === entry)
    try {
      const { text } = await api<{ text: string }>('unqueue', { session: pane.id, thread: draftThread, holdEpoch: data.holdEpoch, id: entry.id })
      if (own) setPending(list => list.filter(other => other.id !== own.id))
      if (text) setDraft(current => current ? `${current}\n${text}` : text)
      if (shownDraft.current === draftMount) setToast(entry.held ? 'The message is back in your message box.' : 'Cancelled. The queued text is back in your message box.')
    } catch (error) {
      if (shownDraft.current === draftMount) setToast(prefixedErrorText(error, 'Not cancelled: '))
    }
    void refresh()
  }
  // Stop before Claude replies: Claude drops the turn and puts the message (and any queued ones) back in its input box.
  // The server moves the draft here if it can verify the text.
  async function stop() {
    if (activePane.agent === 'shell') { void sendKey('C-c'); return }
    if (!data || acting) return
    setActing(draftMount); setSendError(''); setDraftBlocked(false)
    try {
      const acpTurn = activePane.agent_channel === 'acp' || data.agent_channel === 'acp' ? data.acp?.turn : undefined
      const { restored, kept } = await api<{ restored?: string; kept?: string }>('key', {
        session: pane.id, thread: draftThread, holdEpoch: data.holdEpoch, key: 'Escape', stop: true,
        ...(acpTurn ? { turn: acpTurn } : {}),
      })
      if (restored) {
        const text = expandPlaceholders(restored, [...sentPrompts, ...pending.map(item => item.text)])
        clearRecoveredQueue()
        setDraft(current => current ? `${text}\n\n${current}` : text)
        if (shownDraft.current === draftMount) setToast(direct ? 'Stopped. The queued text is back in your message box.' : 'Stopped. Your message is back in the box.')
      }
      if (kept) {
        clearRecoveredQueue()  // Claude took the stopped and queued text back into its own input box
        if (shownDraft.current === draftMount) setToast(kept)
      }
      await refresh(); onUpdate()
    } catch (error) {
      if (shownDraft.current !== draftMount) return
      if (error instanceof ApiError && error.status === 409) {
        await refresh()
        if (shownDraft.current === draftMount) {
          const message = errorText(error)
          setToast(activePane.agent === 'claude' ? message : { fullText: message })
        }
      }
      else { setSendError(errorText(error)); setDraftBlocked(error instanceof ApiError && error.draft) }
    } finally { setActing(current => current === draftMount ? false : current) }
  }
  // While Claude asks a question, the message box answers it through its own-answer row (checked on the server).
  const menuBlocksComposer = !bridge && !data?.approval && (data?.attention?.menu_verified === false || data?.attention?.ask_current?.multi === true && !ownAnswerOption(data.attention))
  const replyNotice = bridgeNotice && data && bridgeNotice.pane === pane.id && bridgeNoticeMatches(bridgeNotice, data) ? bridgeNotice : null
  if (bridgeNotice && data && !replyNotice) setBridgeNotice(null)
  useLayoutEffect(() => {
    if (!term && !menuBlocksComposer && writable && replyNotice)
      panelRef.current?.querySelector<HTMLTextAreaElement>('.composer textarea')?.focus({ preventScroll: true })
  }, [replyNotice, term, menuBlocksComposer, writable])
  const menuRevision = data?.attention?.menu_verified || undefined
  const ownAnswer = !bridge && !data?.approval ? ownAnswerOption(data?.attention) : undefined
  // Wake the sleeping agent and wait until it holds this chat again. Returns the chat id to send to, or null when the
  // agent is not ready for a message yet: then the message stays in the box and a notice says why.
  async function wake(): Promise<string | null> {
    if (!sleeping || waking) return null
    const agent = agentNames[sleeping.agent]
    setWaking(true); setSendError(''); setDraftBlocked(false)
    try {
      const result = await wakeTab(api, { id: pane.id, sleeping })
      await refresh(); onUpdate()
      const notice = wakeNotice(result, agent)
      if (notice) setToast(notice)
      if (result.state !== 'awake') return null
      const fresh = await api<ChatData>(`chat?session=${encodeURIComponent(pane.id)}&limit=1`)
      if (fresh.writable && fresh.thread === sleeping.thread) return fresh.thread
      setToast(`${agent} is awake, but Tether cannot confirm the chat yet. Check the chat, then send again.`)
      return null
    } catch (failure) {
      setSendError(`${agent} did not wake: ${errorText(failure)}`)
      return null
    } finally { setWaking(false) }
  }
  async function send(text: string, retryOf?: Pending, fresh = data) {
    setBridgeNotice(null)
    text = terminalText(text)
    let woke: string | null = null
    if (sleeping && !retryOf) { woke = await wake(); if (!woke) return false }
    setPending(list => list.some(item => item.terminal) ? list.filter(item => !item.terminal) : list)
    // Claude shows these as a terminal panel that a phone sees only a slice of. Show Tether's own sheet instead, as T3 Code does.
    if (!retryOf && activePane.agent === 'claude' && /^\/(usage|cost|stats|status)$/.test(text.trim())) { setPlanSheet(true); return true }
    if (!retryOf && activePane.agent === 'antigravity') {
      const native = antigravityNativeCommand(text)
      if (native?.kind === 'usage') { setPlanSheet(true); return true }
      if (native?.kind === 'model') {
        if (state === 'Working') { setToast('Antigravity is working. Change the model when it finishes.'); return false }
        setModelSheet(true); return true
      }
    }
    if (ownAnswer && !retryOf) return write('menu', { session: pane.id, thread: data?.thread ?? null, holdEpoch: data?.holdEpoch, choice: ownAnswer.id, answer: text, revision: menuRevision })
    // A direct Codex tab has no /plan TEXT of its own: turn Plan mode on, then send the text as a normal message.
    if (!retryOf && codexDirect && /^\/plan(?:\s|$)/.test(text.trim())) {
      if (!await chooseMode('plan', true)) return false
      text = text.trim().slice(5).trim()
      if (!text) return true
    }
    const key = squash(text).slice(0, 80)
    // The send must go out even when the delivery check cannot read the chat.
    let images: ReturnType<typeof codexSendEvidence>
    try { images = codexSendEvidence(data, text) } catch { images = undefined }
    const seen = retryOf?.seen ?? images?.complete ?? matches(messages, key, imagesOnly(text), data?.agent)
    const thread = retryOf?.thread ?? woke ?? data?.thread ?? null
    // Equal prompts that are on their way or already here must not count as this one. The server clock is known to about a second.
    const baseline = retryOf?.sentAt !== undefined ? { sentAt: retryOf.sentAt, seen: retryOf.seen }
      : deliveryBaseline(fresh, { text, key }, serverNow() - 2000, pending.filter(item => item !== bangItem && item.id !== retryOf?.id))
    const sendId = retryOf?.resend ? retryOf.sendId! : newSendId()  // B1743: the server types one id only once
    const postedAt = serverNow() - 2000 // the server clock is known to about a second
    let queueId: string | undefined  // B1942: the host's id for this message, when a direct tab queued it
    const accepted = await write('message', { session: pane.id, thread, message: text, send: sendId, ...(activePane.agent === 'shell' ? { mode: 'shell' } : {}) }, value => {
      const id = (value as { queue_id?: unknown } | null)?.queue_id
      if (typeof id === 'string') queueId = id
    })
    const failure = lastFailure.current
    const deliveryUnknown = activePane.agent === 'antigravity' && failure instanceof ApiError ? failure.deliveryUnknown : undefined
    // Keep a message that failed on the server as a "Not sent" bubble with Retry, and clear the box.
    // A failed Antigravity paste (unsent) keeps the message here with the error and Clear, like a terminal draft (B1038).
    const lost = deliveryUnknown === undefined && !accepted && !!failure && (!(failure instanceof ApiError) || (failure.status >= 500 && !failure.draft && !failure.unsent))
    // No answer (offline, timeout, a proxy without its server): the message can still arrive. Check the chat first (B1625).
    // The same goes for an Enter whose result the server did not see in time: a Retry could send it twice (B1619).
    const unconfirmed = lost && failure instanceof ApiError && failure.code === 'delivery-unconfirmed'
    const noReply = lost && (unconfirmed || replyLost(failure))
    const keep = lost || deliveryUnknown !== undefined
    if (keep) setSendError('')
    if ((accepted || keep) && activePane.agent !== 'shell' && key) {
      // eslint-disable-next-line react-hooks/purity -- The runtime invokes this send handler on message submission; these timestamps follow the awaited write, never render.
      const at = retryOf?.at ?? Date.now()
      const item: Pending = { ...retryOf, id: retryOf?.id ?? at, text, key, seen: noReply && !images ? baseline.seen : seen, imagesSeen: retryOf?.imagesSeen ?? images?.imageOnly,
        thread, at, deliveryUnknown, reviewDraft: lost && !!images && failure instanceof ApiError && failure.code === 'draft-unverified',
        sentAt: noReply ? baseline.sentAt : retryOf?.sentAt,
        // eslint-disable-next-line react-hooks/purity -- as above
        checkUntil: noReply ? Date.now() + DELIVERY_CHECK : undefined, unconfirmed, sendId: noReply ? sendId : undefined, postedAt: noReply ? postedAt : undefined,
        resend: false, resent: retryOf?.resend || retryOf?.resent, queueId,
        failed: lost && !noReply ? errorText(failure) : undefined, offline: false }
      setPending(list => {
        const queued = list.filter(other => !other.terminal)
        return retryOf ? queued.map(other => other.id === retryOf.id ? item : other) : [...queued, item]
      })
    }
    if (deliveryUnknown !== undefined) void refresh()
    if (accepted || keep) { sticky.current = true; setJump(false); hold.current = null; requestAnimationFrame(() => requestAnimationFrame(() => { if (viewport.current) toBottom(viewport.current, true) })) }  // after the bubble renders
    return accepted || (keep && activePane.agent !== 'shell')
  }
  // Retry a "Not sent" bubble. First reload the chat: if the message did arrive after all, the bubble just becomes a normal one.
  const [retrying, setRetrying] = useState<number | null>(null)
  // `resend` (B1743): the page retries by itself. It sends only if this new read still allows it, and says nothing if not.
  async function retry(item: Pending, resend = false) {
    if (retrying !== null) return
    setRetrying(item.id)
    try {
      const fresh = await readChat()
      if (!fresh) { if (!resend) setToast('Could not check delivery. Reconnect and try again.'); return }
      if (fresh.session !== pane.id || changedThread(item, fresh)) {
        if (!resend) setToast('The thread changed. Use Edit to recover this message.')
        void refresh(); return
      }
      const next = afterTranscript(item, fresh, pending)
      if (next !== item) {
        setPending(list => list.flatMap(other => other.id !== item.id ? [other] : next ? [next] : [])); void refresh(); return
      }
      if (resend && !canResend(item, fresh, pendingByPane.get(pane.id) ?? [])) return
      await send(item.text, item, fresh)  // count equal prompts in this read, not in the older copy on the page
    } finally {
      setRetrying(null)
      // Not sent by itself: the bubble gets its Retry, Edit and Delete buttons back.
      if (resend) setPending(list => list.map(other => other.id === item.id && other.resend ? { ...other, resend: false } : other))
    }
  }
  const resendNext = retrying === null ? pending.find(item => item.resend) : undefined
  const resendNow = useEffectEvent((item: Pending) => void retry(item, true))
  useEffect(() => {
    if (!resendNext) return
    const timer = window.setTimeout(() => resendNow(resendNext))
    return () => window.clearTimeout(timer)
  }, [resendNext])
  function editFailed(item: Pending) {
    setPending(list => list.filter(other => other.id !== item.id))
    setDraft(current => current ? `${current}\n${item.text}` : item.text)
  }
  // A tap on the bar with your messages: put that message just under the bar and flash it.
  function revealMine(id: string) {
    const view = viewport.current, element = view?.querySelector<HTMLElement>(`[data-msg-id="${CSS.escape(id)}"]`)
    if (!view || !element) return
    sticky.current = false; setJump(true)
    view.scrollTop += element.getBoundingClientRect().top - view.getBoundingClientRect().top - MINE_BAR_SPACE - 4
    hold.current = { top: view.scrollTop, until: Date.now() + 1500 }
    element.classList.add('search-hit')
    setTimeout(() => element.classList.remove('search-hit'), 2400)
  }
  const started = startedLabel(data?.started)
  // Older messages load before the reader reaches them: the placeholder rows above the first message are watched from a
  // few screens away. They stay until the chat's first message is here, so a fast scroll meets them and not an empty top.
  const [failedAt, setFailedAt] = useState('')  // the conversation and row whose older messages did not load
  const olderLoading = useRef(new Set<string>())
  const alive = useRef(true)
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  /** False when the rows did not load after three tries. */
  const loadOlder = useCallback(async (before: string, thread: string | null, until?: string) => {
    const load = `${thread} ${before} ${until ?? ''}`  // a search pick must not wait for the page that is on its way
    if (olderLoading.current.has(load)) return true
    olderLoading.current.add(load)
    if (!until) setFailedAt('')
    try {
      for (const wait of [1000, 3000, 0]) {
        try {
          const page = await api<{ messages: ChatMessage[]; earlier: number }>(`older?session=${encodeURIComponent(pane.id)}&thread=${encodeURIComponent(thread ?? '')}&before=${encodeURIComponent(before)}${until ? `&until=${encodeURIComponent(until)}` : ''}`)
          if (!alive.current) return true
          const join = (shown: Joined) => joinPage(shown, thread, before, chatMessages(page), page.earlier)
          const view = viewport.current, list = content.current
          const row = view && list && !sticky.current ? takeReadingAnchor(view) : null
          const element = row && list?.querySelector<HTMLElement>(`[data-msg-id="${CSS.escape(row.id)}"]`)
          const shown = latestJoined.current, next = join(shown)
          if (view && list && row && element && addedAbove(shown, next, row.id)) {
            // The browser must not also hold the row, or it would move twice.
            view.style.overflowAnchor = 'none'
            const before = new Set(shown.rows.map(message => message.id))
            const held = prepend.current = { id: row.id, top: element.getBoundingClientRect().top - list.getBoundingClientRect().top, rows: new Set(next.rows.map(message => message.id).filter(id => !before.has(id))) }
            // Rows that never show do not end the hold: give it back to the browser. A slow render took 3.5 s.
            setTimeout(() => { if (prepend.current === held) { prepend.current = null; view.style.overflowAnchor = '' } }, 5000)
          }
          setJoined(join)
          return true
        } catch (error) {
          if (!alive.current) return true
          if (error instanceof ApiError && error.status === 409) {  // another conversation, or the row is gone: start from the live rows
            setJoined(shown => (shown.source?.thread ?? null) === thread ? joinLive(undefined, shown.source, false) : shown)
            await refresh()
            break
          }
          if (!wait) break
          await new Promise(done => setTimeout(done, wait))
          if (!alive.current) return true
        }
      }
      if (!until) setFailedAt(`${thread} ${before}`)
      else if (until === target.current) { target.current = null; setToast('Could not open that message. Try again.') }
      return false
    } finally { olderLoading.current.delete(load) }
  }, [api, pane.id, refresh, setToast])
  const oldest = joined.rows[0]?.id, joinedThread = joined.source?.thread ?? null
  const hasOlder = joined.earlier > 0 && !!oldest && activePane.agent !== 'shell'
  const olderFailed = failedAt === `${joinedThread} ${oldest}`
  const olderRows = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const view = viewport.current, rows = olderRows.current
    if (!view || !rows || !hasOlder || olderFailed) return
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) void loadOlder(oldest, joinedThread)
    }, { root: view, rootMargin: '5000px 0px 0px 0px' })
    observer.observe(rows)
    return () => observer.disconnect()
  }, [hasOlder, oldest, joinedThread, olderFailed, loadOlder, term])
  const gapBefore = joined.gap?.before, gapUntil = joined.gap?.until
  const loadGap = useEffectEvent(loadOlder)
  useEffect(() => {
    if (!gapBefore || !gapUntil) return
    let timer: ReturnType<typeof setTimeout> | undefined, stopped = false
    const fill = async () => {
      if (!await loadGap(gapBefore, joinedThread, gapUntil) && !stopped) timer = setTimeout(fill, 15_000)
    }
    void fill()
    return () => { stopped = true; clearTimeout(timer) }
  }, [gapBefore, gapUntil, joinedThread])
  // Claude's bottom strip, read every 5 seconds while this page is visible.
  const footerId = footerKey(pane.id, data ? data.thread : pane.thread)
  const [claudeFooter, setFooter] = useState<{ key: string; value: Footer }>(() => ({ key: footerId, value: footerCache.get(footerId) ?? {} }))
  // A direct Codex tab has a live mode and model, so its footer is read like Claude's. A terminal Codex tab's comes with the chat.
  const codexDirect = activePane.agent === 'codex' && activePane.agent_channel === 'acp'
  const footer: Footer = activePane.agent === 'codex' && !codexDirect ? data?.footer ?? {} : claudeFooter.key === footerId ? claudeFooter.value : footerCache.get(footerId) ?? {}
  const controlEpoch = activePane.agent === 'claude' ? latestHoldEpoch(data?.holdEpoch, footer.holdEpoch) : undefined
  const headsUp = data?.holdEpoch && footer.holdEpoch !== controlEpoch ? null : footer.heads_up
  const [usageSheet, setUsageSheet] = useState(false)
  const agentThread = data?.thread ?? activePane.thread ?? null
  const [agentMapThread, setAgentMapThread] = useState<string | null>()
  if (agentMapThread !== undefined && agentMapThread !== agentThread) setAgentMapThread(undefined)
  const subAgents = useSubAgents(api, activePane.id, agentThread, activePane.agent === 'claude' || activePane.agent === 'codex')
  const [planSheet, setPlanSheet] = useState(false)
  // The model popover: open (true) or anchored at the pill (Anchor). A phone gets the bottom sheet.
  const [modelSheet, setModelSheet] = useState<boolean | Anchor>(false)
  // What this tab waits on (B1248): a composer pill and the list it opens, anchored at the pill or true for the phone sheet.
  // Chat remounts for each pane (App.tsx key), so the list never carries to another tab. When nothing is left to wait on,
  // the list closes for good: a later started tab or watch brings the pill back, not the list (B1264).
  const waitingFor = waitingOn(activePane, allPanes)
  const [waitList, setWaitList] = useState<Anchor | true | null>(null)
  if (waitList && !waitingFor) setWaitList(null)
  const waitPill = waitingFor && <WaitingPill waiting={waitingFor} open={!!waitList} onToggle={at => setWaitList(at || null)} />
  const [continueSheet, setContinueSheet] = useState(false)
  const [modeMenu, setModeMenu] = useState(false)
  const modeButton = useRef<HTMLButtonElement>(null)
  useBackStep(modeMenu, () => setModeMenu(false))
  const [modeBusy, setModeBusy] = useState('')
  const [info, setInfo] = useState(false)
  // A media path the agent named in a reply. Ask the server first, so a refused or missing file shows its reason, not a broken image.
  const [opened, setOpened] = useState<Media | null>(null)
  const [textFile, setTextFile] = useState<TextFile | null>(null)
  const [officeFile, setOfficeFile] = useState<OfficeFile | null>(null)
  const [previewPage, setPreviewPage] = useState<PreviewTarget | null>(null)
  const tabOpener = useMemo(() => ({ panes: allPanes, current: pane, open: onOpenPane }), [allPanes, pane, onOpenPane])
  const openMedia = useCallback(async (path: string, kind: Kind, line?: number) => {
    const url = `/mobile/api/file?session=${encodeURIComponent(pane.id)}&path=${encodeURIComponent(path)}`
    const name = path.split('/').pop() || path
    if (kind === 'text') { setTextFile({ path, url, line }); return }
    if (kind === 'html') { setPreviewPage({ path, title: name }); return }
    try {
      const check = await fetch(url, { headers: { Range: 'bytes=0-0' } })
      if (!check.ok) { const body = await check.json().catch(() => null) as { error?: string } | null; setOpened({ name, url, error: body?.error ?? 'Tether cannot open this file.' }); return }
      void check.body?.cancel()
    } catch { setOpened({ name, url, error: `Cannot reach ${host}.` }); return }
    if (kind === 'office') setOfficeFile({ path, url })
    else if (kind === 'file') saveFile(url, name)
    else if (kind === 'pdf') window.open(url, '_blank', 'noopener')
    else setOpened({ name: path, url, kind })
  }, [pane.id, host, setTextFile, setOfficeFile, setOpened, setPreviewPage])
  // Pages agents made: a Claude artifact opens its local copy in the drawer.
  const artifacts = useMemo(() => artifactsOf(messages), [messages])
  const previewActions = useMemo(() => ({
    open: setPreviewPage,
    artifactFor: (url: string) => artifacts.get(url),
  }), [artifacts, setPreviewPage])
  // Desktop: "Show in Files" opens the explorer at the file's folder with the file selected. A relative path is in the pane's folder.
  const showInFiles = (path: string | null, close: () => void) => {
    if (!path || typeof matchMedia !== 'function' || !matchMedia(WORKSPACE_QUERY).matches) return undefined
    const full = /^[~/]/.test(path) ? path : `${(activePane.dir || '~').replace(/\/$/, '')}/${path.replace(/^\.\//, '')}`
    return () => { close(); window.dispatchEvent(new CustomEvent('tether:open-files', { detail: { path: full.slice(0, full.lastIndexOf('/')) || '/', select: full } })) }
  }
  const readFooter = useRef<() => void>(() => {})
  const footerReads = useRef({ requested: 0, applied: 0 })
  const footerReread = useRef<ReturnType<typeof setTimeout> | null>(null)
  useEffect(() => {
    if (activePane.agent !== 'claude' && !codexDirect) return
    let live = true
    let timer: ReturnType<typeof setTimeout> | undefined
    const read = () => {
      if (!live || document.visibilityState !== 'visible') return Promise.resolve()
      const sequence = ++footerReads.current.requested
      return api<Footer>(`footer?session=${encodeURIComponent(pane.id)}`).then(result => {
        if (!live || sequence < footerReads.current.applied) return
        footerReads.current.applied = sequence
        // No input box on screen (a dialog, a redraw): keep the chips, but not a card whose keys could reach the dialog.
        const next = result.observed === false ? { ...(footerCache.get(footerId) ?? {}), holdEpoch: result.holdEpoch, heads_up: null, suggestion: '' } : result
        cacheFooter(footerId, next)
        setFooter(current => current.key === footerId && sameData(current.value, next) ? current : { key: footerId, value: next })
      }, () => {})
    }
    // The next read starts a set time after the last one ends, so on a slow link the reads never pile up (B64).
    // While Claude works, its verb, tokens and tool change every second.
    const delay = state === 'Working' ? 1000 : 5000
    let generation = 0
    const poll = () => {
      clearTimeout(timer)
      const current = ++generation
      if (document.hidden) return
      void read().finally(() => {
        if (live && current === generation) timer = setTimeout(poll, delay)
      })
    }
    document.addEventListener('visibilitychange', poll)
    readFooter.current = () => { void read() }
    poll()
    return () => {
      live = false; clearTimeout(timer)
      document.removeEventListener('visibilitychange', poll)
      readFooter.current = () => {}
      if (footerReread.current !== null) clearTimeout(footerReread.current)
      footerReread.current = null
    }
  }, [api, pane.id, activePane.agent, codexDirect, state, footerId])
  async function headsUpKey(key: string, screenPrompt?: string, holdEpoch?: string) {
    const read = readFooter.current
    const ok = await sendKey(key, { screenPrompt, card: true, holdEpoch })
    if (read === readFooter.current) {
      read()
      if (footerReread.current !== null) clearTimeout(footerReread.current)
      footerReread.current = setTimeout(read, 700)
    }
    if (!ok) { cardError.current = true; throw new Error('not taken') }
  }
  // Claude: the model from its status-line JSON; a custom status line's first part when Tether's status line is not set.
  // Keep chat-usage fallback (Antigravity) separate from live footer model so stale usage never overrides ModelPicker.
  const liveModel = footer.model || (activePane.agent === 'codex' ? '' : footer.status?.split('|')[0].trim())
  const model = liveModel || (activePane.agent === 'antigravity' ? data?.usage?.model : undefined)
  const modelMenu = writable && (state !== 'Working' || !readsTerminal(activePane))  // a terminal read would press keys in the turn
  const advisorAlert = activePane.agent === 'claude' && !!footer.advisor?.problems.length
  const tier = footer.tier === 'fast' || footer.tier === 'ultrafast' ? footer.tier : ''
  const tierLabel = tier ? `. ${tier === 'fast' ? 'Fast' : 'Ultrafast'} mode on` : ''
  const context = footer.context ? String(Math.round(footer.context.percent)) : /ctx\s+(\d+)%/.exec(footer.status ?? '')?.[1]
  const currentMode = modeBusy || modeKey(footer.mode)
  const agyModeRaw = activePane.agent === 'antigravity' ? (footer.mode || data?.mode || activePane.agy_mode || '') : ''
  const agyCurrentMode = modeBusy || agyModeRaw
  const agyModeLabel = agyCurrentMode ? (AGY_MODES[agyCurrentMode] ?? AGY_MODES.default) : ''
  const codexMode = codexDirect ? footer.mode ?? '' : ''
  const codexModeLabel = codexMode && (CODEX_MODES[modeBusy || codexMode] ?? codexMode)
  async function chooseMode(target: string, always = false) {
    setModeMenu(false)
    const active = activePane.agent === 'antigravity' ? agyModeRaw : codexMode || modeKey(footer.mode)
    if (target === active && !always) return true
    let changed = false
    setModeBusy(target)
    try {
      const result = await api<{ mode?: string }>('mode', { session: pane.id, thread: data?.thread ?? null, holdEpoch: controlEpoch, mode: target })
      changed = true
      if ((activePane.agent === 'antigravity' || codexDirect) && result.mode) {
        const next = { ...footer, mode: result.mode }
        cacheFooter(footerId, next)
        setFooter({ key: footerId, value: next })
        void refresh(); onUpdate()
      }
    } catch (failure) {
      setToast(prefixedErrorText(failure, 'Mode not changed: '))
    }
    readFooter.current(); setModeBusy('')
    return changed
  }
  const background = (footer.agents ?? []).filter(agent => !agent.main)
  const codexRuns = useCodexRuns(api, activePane.id, activePane.agent !== 'shell')
  const codexTrust = useCodexTrust(api, activePane.agent === 'codex' && !codexDirect ? { mode: 'running', session: activePane.id } : null, activePane.thread ?? '')
  // A card key that Claude did not take leaves its error under the message box. Clear it when the card changes or closes.
  const card = headsUp ? `${headsUp.state}|${headsUp.text}` : ''
  useEffect(() => { if (cardError.current) { cardError.current = false; setSendError(''); setBlockedMount(null) } }, [card, pane.id])
  // A list action names a row or submits the numbered question identified by its revision.
  async function pickRow(row: number | undefined, labels: string[] | undefined, then: PickKey, revision?: string, ticked?: boolean) {
    if (acting || (!revision && !allowsKey(then))) return false
    setActing(true)
    const attention = data?.attention
    try {
      return await write('pick', { session: pane.id, thread: data?.thread ?? null, row, labels, then, heading: attention ? pickHeading(attention) : '',
        revision, ticked, holdEpoch: data?.holdEpoch, screenPrompt: revision ? undefined : attention?.screenPrompt })
    } finally { setActing(false) }
  }
  async function sendKey(key: string, options?: { screenPrompt?: string; card?: boolean; holdEpoch?: string; permissionsTab?: string }) {
    if (acting || (!options?.card && !allowsKey(key))) return false
    setActing(true); setKeysOpen(false)
    try {
      return await write('key', { session: pane.id, thread: data?.thread ?? null, key, holdEpoch: options?.card ? options.holdEpoch : data?.holdEpoch,
        screenPrompt: key === 'C-c' ? undefined : options ? options.screenPrompt : screenCard?.screenPrompt,
        permissionsTab: options?.permissionsTab, ...(options?.card ? { card: true } : {}), ...(key === 'Escape' ? { escape: 'key' } : {}),
        // Cancel on a Codex model card names that card: the server refuses it when the screen moved on.
        ...(key === 'Escape' && !options?.card && activePane.agent === 'codex' && data?.attention && codexModelCard(data.attention) ? { revision: menuRevision } : {}) })
    } finally { setActing(false) }
  }
  // Open Claude's /permissions dialog. No queued bubble: the dialog opens over the chat, even while Claude works.
  function openPermissions(tab: string | null) {
    setPermissionsTab(tab)
    return write('message', { session: pane.id, thread: data?.thread ?? null, message: '/permissions' })
  }
  // A key from a read-only panel's footer: the server resolves the action id, checks the screen again, then sends one key.
  // A refusal (the panel changed) returns its sentence to show beside the panel; the next poll shows the new panel.
  // One action of a Claude dialog card. The server reads the dialog again and sends only keys that the dialog offers.
  async function dialogAction(attention: Attention, action: DialogAction) {
    if (acting) return null
    setActing(true)
    try { await api('dialog', { session: pane.id, thread: data?.thread ?? null, title: attention.dialog?.title, mode: attention.dialog?.mode, holdEpoch: data?.holdEpoch, screenPrompt: attention.screenPrompt, ...action }); return null }
    catch (failure) { return errorText(failure) }
    finally { await refresh(); setActing(false) }
  }
  async function promptAction(attention: Attention, action: PromptAction) {
    if (acting) return null
    setActing(true)
    try {
      await api('prompt-action', { session: pane.id, thread: data?.thread ?? null, holdEpoch: data?.holdEpoch, promptId: attention.promptId, expectedRevision: attention.revision, actionId: action.id, requestId: crypto.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}` })
      return null
    } catch (failure) { return errorText(failure) }
    finally { await refresh(); setActing(false) }
  }
  async function askAnswer(ask: AskBridge, answer: AskAnswer) {
    if (acting || !writable) return 'This request is busy or read-only.'
    const thread = data?.thread ?? null
    setActing(true)
    try {
      await postAskAnswer(api, pane.id, thread, ask, answer)
      const notice = bridgeReplyNotice(ask, answer, agentNames[activePane.agent])
      await refresh()
      if (notice) setBridgeNotice({ id: ask.id, nonce: ask.nonce, pane: pane.id, thread, text: notice })
      return null
    } catch (failure) {
      return askAnswerError(failure)
    } finally { setActing(false) }
  }
  // Clears the text in the agent's own input box (for example digits that a card did not take).
  async function clearAgentInput() {
    if (acting) return
    setActing(true)
    try { if (await write('clear-draft', { session: pane.id, thread: data?.thread ?? null, holdEpoch: data?.holdEpoch })) setToast('Cleared the input box in the terminal.') } finally { setActing(false) }
  }
  // B1172: send or clear the text left in the agent's own input box. The token binds the action to the text the card
  // shows; the server refuses when the box holds anything else.
  async function inputDraftAction(action: 'send' | 'clear') {
    const shown = data?.inputDraft
    if (acting || !shown) return
    setActing(true)
    let already = false
    try {
      if (await write('input-draft', { session: pane.id, thread: data?.thread ?? null, holdEpoch: data?.holdEpoch, action, token: shown.token },
        value => { already = !!(value && typeof value === 'object' && (value as { already?: boolean }).already) }))
        setToast(already ? `${agentNames[activePane.agent]}’s input box is already empty.` : action === 'send' ? `Sent the text in ${agentNames[activePane.agent]}’s input box.` : `Cleared ${agentNames[activePane.agent]}’s input box.`)
    } finally { setActing(false) }
  }
  // Both routes verify the cursor before sending Enter.
  async function choose(kind: 'approval' | 'menu', option: Choice, approval: Approval | null, feedback?: string) {
    if (acting) return
    setActing(true)
    try {
      if (kind === 'approval' && approval?.id) await write('approval', { session: pane.id, thread: data?.thread ?? null, holdEpoch: data?.holdEpoch, approval: approval.id, choice: option.id, feedback })
      // Arrows plus Enter, checked on the screen: a digit key types text when the cursor sits on the own-answer row.
      else await write('menu', { session: pane.id, thread: data?.thread ?? null, holdEpoch: data?.holdEpoch, choice: option.id, label: option.text, revision: menuRevision })
    } finally { setActing(false) }
  }
  // An empty answer removes the typed one from a multi-select question, and its tick.
  async function clearOwnAnswer(option: Choice) {
    if (acting) return
    setActing(true)
    try { await write('menu', { session: pane.id, thread: data?.thread ?? null, holdEpoch: data?.holdEpoch, choice: option.id, answer: '', revision: menuRevision }) }
    finally { setActing(false) }
  }
  async function start(agent: 'claude' | 'codex' | 'antigravity') {
    if (acting) return
    setActing(true)
    try {
      await write('start', { session: pane.id, thread: data?.thread ?? null, agent }, value => {
        const launchNotice = value && typeof value === 'object' ? (value as { launch_notice?: string }).launch_notice : undefined
        if (launchNotice) setToast({ fullText: launchNotice })
      })
    } finally { setActing(false) }
  }
  // Copy, read aloud and share belong to a finished reply: only the last text of each turn gets them, and not while the agent still works.
  const turnEnds = useMemo(() => turnEndsOf(messages, shown === 'Working'), [messages, shown])
  const liveWork = useMemo(() => liveWorkOf(messages, shown === 'Working'), [messages, shown])
  const folded = useMemo(() => foldWatchCycles(messages), [messages])
  const runtime = useExternalStoreRuntime({ messages: folded, convertMessage, isRunning: shown === 'Working', onNew: async message => { await send(message.content.filter(part => part.type === 'text').map(part => part.text).join('\n')) } })
  // When this phone first saw the pane working. Claude prints its own timer in the spinner detail.
  const [workingSince, setWorkingSince] = useState<{ pane: string; at: number } | null>(null)
  // eslint-disable-next-line react-hooks/set-state-in-effect -- Capture the committed working transition's timestamp; deriving it during render would read the clock there.
  useEffect(() => { setWorkingSince(current => shown !== 'Working' ? null : current?.pane === pane.id ? current : { pane: pane.id, at: Date.now() }) }, [shown, pane.id])
  // A turn this page watched from its start ends: "Done in 2m 14s" with a check, for a few seconds. Short turns (under 10 s) say nothing.
  const [doneIn, setDoneIn] = useState<{ pane: string; seconds: number } | null>(null)
  const lastRun = useRef<{ pane: string; at: number; ended?: number } | null>(null)
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- Clear the completion notice in the same effect that records the run and its six-second expiry.
    if (workingSince) { lastRun.current = { ...workingSince }; setDoneIn(null); return }
    const run = lastRun.current
    if (!run || run.pane !== pane.id) { setDoneIn(null); return }
    run.ended ??= Date.now()
    const left = 6000 - (Date.now() - run.ended)
    if (left <= 0 || run.ended - run.at < 10000) return
    setDoneIn({ pane: pane.id, seconds: (run.ended - run.at) / 1000 })
    const timer = window.setTimeout(() => setDoneIn(null), left)
    return () => window.clearTimeout(timer)
  }, [workingSince, pane.id])
  function startWith(text: string) {
    setDraft(text)
    requestAnimationFrame(() => { const box = panelRef.current?.querySelector<HTMLTextAreaElement>('.composer textarea'); if (box) { box.focus(); box.setSelectionRange(text.length, text.length) } })
  }
  // A hidden notice stays hidden while the same text shows in this pane; a new notice shows again.
  const [noticeConfirm, setNoticeConfirm] = useState<{ key: string; until: number } | null>(null)
  useEffect(() => {
    if (!noticeConfirm) return
    const timer = window.setTimeout(() => setNoticeConfirm(null), Math.max(0, noticeConfirm.until - Date.now()))
    return () => window.clearTimeout(timer)
  }, [noticeConfirm])
  const [hiddenNotices, setHiddenNotices] = useState<string[]>([])
  const [dismissedLaunchNotice, setDismissedLaunchNotice] = useState('')
  const [hiddenCompactOffer, setHiddenCompactOffer] = useState('')
  const compact = (activePane.agent === 'claude' || activePane.agent === 'codex') && state === 'Idle' && writable && !sleeping && !pending.length && !headsUp
    ? compactOffer(messages, footer.context ?? (context ? { percent: Number(context) } : undefined)) : null
  const compactKey = compact ? `${activePane.id}:${data?.thread ?? ''}:${compact.key}` : ''
  const rawLaunchNotice = data?.agy_launch_notice || activePane.agy_launch_notice || ''
  const agyLaunchNotice = activePane.agent === 'antigravity' && rawLaunchNotice
    && (!rawLaunchNotice.startsWith('Started in Default:') || (agyModeRaw || 'default') === 'default')
    ? rawLaunchNotice
    : ''
  const agyLaunchKey = agyLaunchNotice ? `${activePane.id}:${agyLaunchNotice}` : ''
  const visibleNotices = (footer.notices ?? []).filter(note => !hiddenNotices.includes(note))
  const hideNotice = (note: string) => setHiddenNotices(current => [...current.filter(item => (footer.notices ?? []).includes(item)), note])
  // Thumbs down can send its note to the agent. Not while the agent asks a question: the message box would answer that question.
  // It sends only to the conversation that was rated: after a switch, the thread differs and nothing is sent.
  const tellRef = useRef<(text: string, thread: string) => Promise<boolean>>(async () => false)
  useLayoutEffect(() => { tellRef.current = (text, thread) => thread !== data?.thread || !writable || ownAnswer || data?.approval ? Promise.resolve(false) : send(text) })
  const tell = useCallback((text: string, thread: string) => tellRef.current(text, thread), [])
  const feedback = useReplyFeedback(api, activePane.agent === 'shell' ? null : data?.thread, writable ? tell : undefined)
  const renderTabs = (source: Session, stacks?: StackTabs[]) =>
    <PaneTabs ref={tabs} panelId={term ? undefined : tabPanelId} session={source} pane={task} onOpenPane={onOpenPane} onPaneActions={onPaneActions}
      onSplit={onSplit} onReorder={onReorder} onDropGroup={onDropGroup} stacks={stacks} fixedAdd={desktopCompact}
      pick={tabPick} api={api} onUpdate={onUpdate} micOk={micOk} chime={chime} onNotice={setToast} colors={tagColors} />
  const tabStrip = !workspaceTools && session && view && (grouped && groupHooks
      ? <GroupBar compact={compactChrome} desktop={desktopCompact} showTabs={showTabs} api={api} session={session} pane={pane} hooks={groupHooks} onOpenPane={onOpenPane} onUpdate={onUpdate} onNotice={setToast}>
          {stacks => showTabs && renderTabs(stacks ? session : view, stacks)}
        </GroupBar>
      : showTabs && renderTabs(session))
  const location = typeof activePane.worktree === 'string' && activePane.worktree
    || (typeof activePane.dir === 'string' && activePane.dir ? activePane.dir.split('/').filter(Boolean).pop() || '/' : '')
  const HeaderTools = compactChrome ? 'div' : Fragment
  const compactTitle = chatTitle(pane, session)
  const sayRef = useRef(send)
  useEffect(() => { sayRef.current = send })
  const captain = useContext(CaptainContext)
  const captainTitle = captain?.all ? 'All helpers' : ''
  const helpers = captain?.jobs.filter(job => job.state === 'working' || job.state === 'github').length
  const captainDetails = captain && (captain.all ? captain.name : `${captain.name} · ${agentNames[activePane.agent]} · ${helpers} ${helpers === 1 ? 'helper' : 'helpers'} working`)
  const say = useCallback((text: string) => { void sayRef.current(text) }, [])
  const compactDetails = captainDetails ? [!workspaceTools && (!showTabs || !tabStrip) && (captainTitle || compactTitle), captainDetails].filter(Boolean).join(' · ') : [!workspaceTools && (!showTabs || !tabStrip) && compactTitle, agentNames[activePane.agent], shown, context && `${context}%`, location].filter(Boolean).join(' · ')
  const foldTools = desktopCompact || !!data
  const slotBadge = slot && (!workspaceTools || !slot.zoomed) && <kbd className="slot-badge" draggable={!!slot.onDragStart}
    title={`Focus this slot: Alt+${slot.index + 1}`}>{workspaceTools ? slot.index + 1 : `⌥${slot.index + 1}`}</kbd>
  const approval = (data?.approval ?? null) as Approval | null
  const approvalKey = approval?.id ?? approval?.text_id
  return <AssistantRuntimeProvider runtime={runtime}><MediaOpener.Provider value={openMedia}><TabOpener.Provider value={tabOpener}><FilePane.Provider value={activePane.id}><PreviewOpener.Provider value={previewActions}><ReplyFeedbackProvider value={feedback}><section ref={panelRef} className={`chat-panel${activePane.agent === 'shell' && !term ? ' shell-page' : ''}${compactChrome ? ' compact-chat' : ''}`} aria-label={`Chat with ${pane.label}`} data-ui="Chat" data-pane={activePane.id} data-task-tree={children.length ? '' : undefined} {...fileDrop}>
    <div className="visually-hidden" role="status">{newestNote ? `${commandOf(newestNote.text)} ${noteVerb([newestNote])} the terminal. ${newestNote.terminal?.unconfirmed ? 'See the result there.' : 'It left no chat output.'}` : ''}</div>
    {dropping !== null && <div className={dropping ? 'chat-drop refused' : 'chat-drop'} aria-hidden="true">{dropping ? <><Ban size={22} />{dropping}</> : <><Paperclip size={22} />Drop to attach to {chatTitle(pane, session)}</>}</div>}
    <header ref={headerRef} className={workspaceTools ? 'chat-header workspace-slot-tools' : 'chat-header'} draggable={!!slot?.onDragStart}
      onFocus={event => { headerFocus.current = event.target }}
      onBlur={event => { if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget as Node)) headerFocus.current = null }}
      onPointerDown={event => {
        headerFromTouch.current = event.pointerType === 'touch'
        headerFromControl.current = (event.target as Element).closest(headerControl) !== null
        headerDragged.current = false
      }}
      onDragStart={event => {
        // A drag started by a child keeps its own payload. A button can also start a native drag on its ancestor.
        if (event.target !== event.currentTarget && !(event.target as Element).matches('.slot-badge')) return
        if (headerFromControl.current || headerFromTouch.current || headerTouch.current) event.preventDefault()
        else if (slot?.onDragStart) {
          event.currentTarget.dataset.slotDragging = ''
          slot.onDragStart(event)
        }
      }}
      onDragEnd={event => { delete event.currentTarget.dataset.slotDragging }}
      onTouchStart={headerStart} onTouchMove={headerMove} onTouchEnd={headerEnd} onTouchCancel={event => headerEnd(event, true)}
      onClickCapture={event => { if (headerDragged.current && event.detail !== 0) { event.preventDefault(); event.stopPropagation() } }}>
      <button className="icon-button mobile-menu" onClick={onMenu} aria-label={running ? `Open sessions. ${running} agents running or waiting` : 'Open sessions'}><Menu />{running > 0 && <span className="menu-count" aria-hidden="true">{running}</span>}</button>
      {!compactChrome && slotBadge}
      {compactChrome && !workspaceTools && (tabStrip || slotBadge) && <div className="chat-header-tabs">{slotBadge}{tabStrip}</div>}
      <HeaderTools {...compactChrome ? { className: 'chat-header-tools' } : {}}>
      {compactChrome ? <>
        <h1 className="visually-hidden">{compactTitle}</h1>
        {workspaceTools && slotBadge}
        <button ref={headerTitle} type="button" className="chat-title" data-ui="Session details" aria-label={`Session details: ${workspaceTools ? `${compactTitle} · ` : ''}${compactDetails}`}
          title={workspaceTools ? `${compactTitle} · ${compactDetails}` : compactDetails} onClick={() => setInfo(true)}>{desktopCompact && <Info className="chat-details-icon" size={16} aria-hidden="true" />}{workspaceTools && <strong>{captainTitle || compactTitle}</strong>}<span>{compactDetails}</span></button>
      </> : <button ref={headerTitle} type="button" className="chat-title" aria-label="Session details" onClick={() => setInfo(true)}><span className="task-phone-stack">{groupName}</span><h1><span className="task-desktop-title">{captainTitle || chatTitle(pane, session)}</span><span className="task-phone-title">{captainTitle || chatTitle(task, session)}</span></h1>{captainDetails ? <div><span className="cap-el">{captainDetails}</span></div> : <div>{grouped && session && <><bdi className="group-crumb" title={`${session.name} › ${groupName}`}>{session.name} › {groupName}</bdi><span className="header-separator">·</span></>}<AgentIcon agent={activePane.agent} icon={activePane.pane_icon} /><span className="agent-word">{agentNames[activePane.agent]}</span>{activePane.agent === 'codex' && pane.codex_profile && <span className="provider-badge" title={`Runs on codex -p ${pane.codex_profile}`}>{profileName(pane.codex_profile)}</span>}<span className="header-separator agent-word">·</span><State state={shown} />{context && <><span className="header-separator">·</span><span className={Number(context) >= 80 ? 'context-high' : ''}>{context}%<span className="context-word"> context</span></span></>}{activePane.worktree && <><span className="header-separator">·</span><WorktreeMark branch={activePane.worktree} /></>}{activePane.dir && !activePane.worktree && <><span className="header-separator">·</span><bdi className="header-folder" dir="ltr" title={activePane.dir} aria-label={`Directory: ${activePane.dir}`}>{activePane.dir.split('/').filter(Boolean).pop() || '/'}</bdi></>}{started && <span className="header-started" title={`Chat started ${started}`} aria-label={`Started ${started}`}><Clock3 size={12} aria-hidden="true" />{started}</span>}{sidePin?.pinned && <PinMark pin={sidePin} />}</div>}</button>}
      {headerExtra}
      <ReviewLinks api={api} pane={pane} panes={allPanes} onOpen={onOpenPane} onChanged={onUpdate} onToast={setToast} />
      {sidePin && activePane.agent !== 'shell' && <button type="button" className={foldTools ? 'icon-button side-pin-toggle foldable' : 'icon-button side-pin-toggle'}
        aria-pressed={sidePin.pinned} aria-label={sidePin.pinned ? 'Unpin from side tab' : 'Pin to side tab'}
        title={sidePin.pinned ? 'Unpin from side tab' : 'Pin to side tab'} onClick={sidePin.onToggle}>{sidePin.pinned ? <PinOff size={20} /> : <Pin size={20} />}</button>}
      {captain && <Suspense fallback={null}><CaptainHeadButton /></Suspense>}
      {statusChips}
      <button type="button" className={foldTools ? 'icon-button search-toggle foldable' : 'icon-button search-toggle'}
        aria-label="Search this chat" title="Search this chat" disabled={!data} onClick={() => setSearching(true)}><Search size={20} /></button>
      <button type="button" className={`icon-button terminal-toggle${term ? ' active' : ''}${foldTools ? ' foldable' : ''}`}
        aria-label={term ? 'Back to chat' : 'Open terminal'} aria-pressed={term} title={term ? 'Back to chat' : 'Open terminal'}
        onClick={() => setTerm(!term)}>{term ? <MessageSquare size={20} /> : <SquareTerminal size={20} />}</button>
      {slotPanels && <PanelTools {...slotPanels} />}
      <div className="keys-container" ref={keysRef}
        onKeyDown={event => { if (event.key === 'Escape') { setKeysOpen(false); focusKeys() } }}
        onBlur={event => { if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget as Node)) setKeysOpen(false) }}>
        <button className="icon-button" aria-label={`Session, ${words.pane} and keys`} aria-expanded={keysOpen} disabled={!foldTools}
          onClick={() => setKeysOpen(!keysOpen)}><MoreHorizontal /></button>
        {keysOpen && <div className="keys-menu" aria-label="Session and keys">
          {slot && <span className="keys-fold-slot">Slot {slot.index + 1}<kbd>Alt+{slot.index + 1}</kbd></span>}
          <button className="keys-fold" disabled={!data} onClick={() => { setKeysOpen(false); focusKeys(); setSearching(true) }}><Search size={16} />Search this chat</button>
          <button className="keys-fold" onClick={() => { setKeysOpen(false); if (term) { focusKeys(); setTerm(false) } else openTerminal() }}>
            {term ? <MessageSquare size={16} /> : <SquareTerminal size={16} />}{term ? 'Back to chat' : 'Open terminal'}
          </button>
          {slotPanels && <PanelTools {...slotPanels} onSelect={() => { setKeysOpen(false); focusKeys() }} />}
          {slot?.onPick && <button className="keys-fold-slot" onClick={() => { setKeysOpen(false); focusKeys(); slot.onPick?.() }}><ArrowLeftRight size={16} />Show another pane here</button>}
          {slot && <button className="keys-fold-slot" onClick={() => { setKeysOpen(false); focusKeys(); slot.onZoom() }}>
            {slot.zoomed ? <Minimize2 size={16} /> : <Maximize2 size={16} />}{slot.zoomed ? 'Show all slots' : 'Zoom this slot'}<kbd>Alt+Z</kbd>
          </button>}
          <button onClick={() => { setKeysOpen(false); onSessionActions(menuAnchor()) }}><Settings2 size={16} />Session options</button>
          <button onClick={() => { setKeysOpen(false); onPaneActions(activePane.id, menuAnchor()) }}><PanelTop size={16} />{words.Pane} options</button>
          <MuteItem api={api} pane={activePane.id} />
          {undoNext.undo && <button className="keys-step" onClick={() => { setKeysOpen(false); requestUndo('undo') }}><Undo2 size={16} aria-hidden="true" /><span>Undo: {undoNext.undo}</span></button>}
          {undoNext.redo && <button className="keys-step" onClick={() => { setKeysOpen(false); requestUndo('redo') }}><Redo2 size={16} aria-hidden="true" /><span>Redo: {undoNext.redo}</span></button>}
          {sidePin && activePane.agent !== 'shell' && <button onClick={() => { setKeysOpen(false); sidePin.onToggle() }}>
            {sidePin.pinned ? <PinOff size={16} /> : <Pin size={16} />}{sidePin.pinned ? 'Unpin from side tab' : 'Pin to side tab'}
          </button>}
          {activePane.agent === 'claude' && data && data.claude_name === null && claudeName && <button disabled={!writable || acting}
            onClick={() => { setKeysOpen(false); void send(`/rename ${claudeName}`) }}><Pencil size={16} />Name Claude “{claudeName}”</button>}
          {activePane.agent !== 'shell' && <button onClick={() => { setKeysOpen(false); setTools(true) }}><Blocks size={16} />Skills, plugins, MCP</button>}
          <button onClick={() => { setKeysOpen(false); focusKeys(); setPreviewPage(devServersTarget()) }}><Server size={16} />Dev servers</button>
          <button onClick={() => { setKeysOpen(false); onSplit('right') }}><Columns2 size={16} />{words.newRight}{words.tmux && <kbd>%</kbd>}</button>
          <button onClick={() => { setKeysOpen(false); onSplit('down') }}><Rows2 size={16} />{words.newBelow}{words.tmux && <kbd>"</kbd>}</button>
          {canFork(activePane) && <button onClick={() => { setKeysOpen(false); onFork() }}><GitFork size={16} />New chat from this</button>}
          <span>Send a key</span>
          {['Escape', 'C-c', 'Enter', 'Up', 'Down', 'Tab', 'y', 'n'].map(key => <button key={key} disabled={!writable || acting || !allowsKey(key)} onClick={() => void sendKey(key)}>
            {key === 'Escape' ? 'Esc' : key === 'C-c' ? 'Ctrl+C' : key}<kbd>{key === 'Up' ? '↑' : key === 'Down' ? '↓' : key === 'Enter' ? '↵' : key === 'Tab' ? '⇥' : key === 'C-c' ? '^C' : key === 'Escape' ? 'esc' : key}</kbd>
          </button>)}
        </div>}
      </div>
      {slot?.onPick && <button type="button" className="icon-button slot-button slot-pick" aria-label={`Change what slot ${slot.index + 1} shows`}
        title="Show another pane or session here" onClick={slot.onPick}><ArrowLeftRight size={16} /></button>}
      {slot && <button type="button" className="icon-button slot-button slot-zoom" aria-label={slot.zoomed ? 'Show all slots (Alt+Z)' : 'Zoom this slot (Alt+Z)'}
        title={slot.zoomed ? 'Show all slots (Alt+Z)' : 'Zoom this slot (Alt+Z)'} onClick={slot.onZoom}>{slot.zoomed ? <Minimize2 size={16} /> : <Maximize2 size={16} />}</button>}
      {slot?.onClose && <button type="button" className="icon-button slot-button" aria-label="Close this slot (Alt+X)" title="Close this slot (Alt+X)"
        onClick={slot.onClose}><X size={16} /></button>}
      </HeaderTools>
    </header>
    {!compactChrome && tabStrip}
    {children.length > 0 && <div className="task-chip-row">
      <TaskChips panelId={term ? undefined : tabPanelId} task={task} children={children} pane={pane} onOpen={onOpenPane} onActions={onPaneActions} />
      {/* Phone only (HelperTabs.css): this row replaces the tab strip there, and with it the strip's +. */}
      {onNewTab && <button type="button" className="task-chip-add" aria-label="New tab" title="New tab" aria-haspopup="dialog" onClick={event => { const box = event.currentTarget.getBoundingClientRect(); onNewTab(task, { x: box.right - 360, y: box.bottom + 6 }) }}><Plus size={18} aria-hidden="true" /></button>}
    </div>}
    {!pane.task && <OpenedBy pane={pane} panes={allPanes} onOpen={onOpenPane} />}
    {term && bridge && <AskBar key={`${bridge.id}:${bridge.nonce}`} ask={bridge} agent={agentNames[activePane.agent]} disabled={!writable || acting}
      onOpen={() => setTerm(false)} onTerminal={() => askAnswer(bridge, { choice: 'handoff' })} />}
    {captain?.all && !term ? <Suspense fallback={<Loading as="div" className="lazy-float" label="Opening All helpers…" />}><CaptainAll /></Suspense> : term ? <LiveTerminal paneId={activePane.id} onChat={() => setTerm(false)}
      onImages={activePane.agent === 'codex' ? files => { terminalPaste.current = { files, key: draftKey }; setTerm(false) } : undefined} /> : <>
    {(offline || error) && (data || !error) && <div className="reconnect-banner" role="status"><WifiOff size={15} /><span>{offline ? 'You are offline. Tether reconnects when the network is back.' : error === SLOW_ANSWER ? `${host} is slow to answer. Tether keeps trying.` : `Cannot reach ${host}. Reconnecting…`}</span><RetryButton label="Retry now" className="" onRetry={refresh} /></div>}
    {activePane.agent === 'shell' && !sleeping && <ShellStartOptions api={api} ready={!!data} disabled={!writable || acting} onStart={agent => void start(agent)} />}
    <div className="chat-pager" id={tabPanelId} role={session && showTabs ? 'tabpanel' : undefined} aria-label={session && showTabs ? chatTitle(pane, session) : undefined}><div className="chat-page" ref={page}>
    <ThreadPrimitive.Root className={opening ? 'thread opening' : 'thread'}><div className="chat-scroll" ref={viewport} onTouchStart={swipeStart} onTouchMove={swipeMove} onTouchEnd={swipeEnd} onTouchCancel={swipeCancel} onScroll={() => {
      const view = viewport.current
      if (!view) return
      if (hold.current && Date.now() < hold.current.until && Math.abs(view.scrollTop - hold.current.top) > 2) return
      const position = reading.current
      if (!hold.current && position.anchor && view.clientWidth !== position.width) return
      if (sticky.current && !hold.current) {
        if (leftBottom(view)) {
          sticky.current = false
          setJump(true)
          rememberReadingPosition()
        } else {
          // A layout scroll follows the bottom. A small scroll on the same layout stays put: it may add up to 90px.
          const saved = pin.current, layout = !saved || view.scrollHeight !== saved.height || view.clientHeight !== saved.client
          setJump(false)
          if (layout && followBottom()) toBottom(view)
          scrollByPane.set(pane.id, { top: pin.current?.top ?? view.scrollTop, bottom: true })
          return
        }
      } else if (hold.current || view.scrollTop !== position.restoredTop) {
        hold.current = null
        position.restoredTop = null
        sticky.current = view.scrollHeight - view.scrollTop - view.clientHeight < 90
        if (sticky.current) recordPin(view)
        setJump(!sticky.current)
        rememberReadingPosition()
      }
      scrollByPane.set(pane.id, { top: view.scrollTop, bottom: sticky.current })
    }}><div className="messages" ref={content}>
      {error && !data && <div className="chat-empty chat-unloaded"><WifiOff size={27} strokeWidth={1.4} aria-hidden="true" />
        <div role="alert"><h2>This chat did not load</h2>
          <p>{offline ? 'You are offline. The chat loads when the network is back.' : error === NO_ANSWER || error === SLOW_ANSWER ? `No answer from ${host} yet. Tether keeps trying.` : error}</p></div>
        <RetryButton label="Try now" className="secondary lg" onRetry={refresh} /></div>}
      {loading && <Skeleton label="Loading conversation…" className="sk-chat">
        <Bone className="sk-ask" /><div className="sk-answer"><span><Bone w="94%" /></span><span><Bone w="88%" /></span><span><Bone w="61%" /></span></div>
        <Bone className="sk-ask" w="32%" /><div className="sk-answer"><span><Bone w="90%" /></span><span><Bone w="47%" /></span></div>
      </Skeleton>}
      {started && data && !hasOlder && activePane.agent !== 'shell' && <p className="chat-started">Chat started {started}</p>}
      {hasOlder && <div className="older-rows" ref={olderRows}>{olderFailed
        ? <div className="older-failed" role="alert"><span>Older messages did not load.</span><RetryButton onRetry={() => loadOlder(oldest, joinedThread)} /></div>
        : <OlderSkeleton />}</div>}
      {data && activePane.agent !== 'shell' && !messages.length && <div className="chat-empty"><Terminal size={27} strokeWidth={1.4} /><h2>No messages yet</h2><p>{`Send a message to ${pane.label} to get started.`}</p>
        {writable && <div className="starter-actions" aria-label="Ways to start">
          <button type="button" onClick={() => startWith('Explain what this project does and how its files are laid out.')}><MessageSquare size={16} />Explain this project</button>
          <button type="button" onClick={() => startWith(gitStatusStarter(activePane.agent))}><Terminal size={16} />Check git status</button>
          <button type="button" onClick={() => startWith('/')}><Blocks size={16} />Commands & skills</button>
        </div>}</div>}

      {activePane.agent === 'shell' ? <ShellOutput key={activePane.id} folder={activePane.dir} text={messages.map(message => message.text).join('\n')} /> : <CheckPrefill.Provider value={writable ? prefillNeeds : null}><Transcript api={api} session={activePane.id} pane={pane} agent={activePane.agent} onUpdate={onUpdate} setToast={setToast}
        stoppedReview={stoppedReview} stallNotices={stallNotices} liveWork={liveWork} runningShown={!!footer.running} turnEnds={turnEnds}
        activeNeedsId={activeNeedsId} onPrefill={writable ? prefillNeeds : undefined} /></CheckPrefill.Provider>}
      {bang && <><div className="user-message"><span>{bangItem?.text ?? `!${bang.command}`}</span></div>
        <div className="assistant-message bang-run" role="status"><small><Terminal size={12} />Running{bang.seconds != null ? ` · ${bang.seconds}s` : ''}<button type="button" className="bang-stop" aria-label="Stop this command" disabled={!writable || acting} onClick={() => void sendKey('C-c')}><X size={13} />Stop</button></small><pre>{bang.output ? <Linked text={bang.output} /> : 'No output yet'}</pre></div></>}
      {shown === 'Working' && preview && <div className="assistant-message reply-preview"><small>typing</small><div>{preview}</div></div>}
      {askBar}
    </div></div>{jump && data && <button className="jump-button icon-button" aria-label="Jump to latest message" onMouseDown={keepTypingFocus} onClick={() => { sticky.current = true; setJump(false); if (viewport.current) toBottom(viewport.current, true) }}><ArrowDown size={20} /></button>}<SelectionCopy messages={messages} onBacklog={onBacklogAdd && (text => onBacklogAdd(text, pane))} />{data && activePane.agent !== 'shell' && <MineBar view={viewport} messages={messages} onReveal={revealMine} />}</ThreadPrimitive.Root>
    {searching && <SearchSheet api={api} pane={activePane} shell={activePane.agent === 'shell'} onClose={() => setSearching(false)} onPick={match => {
      setSearching(false); setTerm(false); target.current = match.id; sticky.current = false; setJump(true)
      if (oldest && !messages.some(row => row.id === match.id)) void loadOlder(oldest, joinedThread, match.id)
      setPicks(count => count + 1)
    }} />}
    {liveSheet && <LiveSheet api={api} pane={activePane} show={liveSheet} taskDetails={footer.task_details} crons={footer.crons} scheduled={data?.scheduled} onClose={() => setLiveSheet(null)} onTerminal={() => setTerm(true)} />}
    {tools && <Tools api={api} pane={activePane} onClose={() => setTools(false)} onPick={text => { setDraft(text); setTools(false) }} />}
    {data?.login_result && <p className="login-result" role={data.login_result.phase === 'failed' ? 'alert' : 'status'}>{data.login_result.message}</p>}
    {shown !== 'Working' && doneIn?.pane === pane.id && <div className="working-line done-line" role="status"><span className="done-check"><Check size={12} strokeWidth={3} /></span><span><strong>Done in {formatElapsed(doneIn.seconds)}</strong></span></div>}
    {state === 'Stopped' && <div className="working-line" role="status"><span className="state-dot" aria-hidden="true" /><span><strong>Stopped by a restart</strong><small>Send a message to continue.</small></span></div>}
    {shown === 'Working' && <div className="working-line" role="status" onMouseDown={keepTypingFocus}><span className="work-glyph" aria-hidden="true">✻</span><span><span className="working-head"><strong className="work-verb">{footer.spinner?.verb ?? 'Working…'}<span className="work-glint" aria-hidden="true"><span>{footer.spinner?.verb ?? 'Working…'}</span></span></strong>{footer.spinner?.detail ? <small>{footer.spinner.detail}</small> : workingSince && <Elapsed since={workingSince.at} />}</span>{footer.running && <span className="running-tool"><Terminal size={13} /><span><span className="running-title">{footer.running.title}{footer.running.elapsed && <small> · {footer.running.elapsed}</small>}</span>{footer.running.command && footer.running.command !== footer.running.title && <code>{footer.running.command}</code>}</span></span>}{footer.denied && <button type="button" className="running-tool denied-tool" disabled={!writable || acting} title="Open /permissions, tab Recently blocked" onClick={() => void openPermissions('Recently blocked')}><ShieldAlert size={13} /><span>{footer.denied.text}{footer.denied.reason && <small>{footer.denied.reason}</small>}</span><span className="denied-review">Review</span></button>}</span></div>}
    <StatusStack priorityKey={bridge ? `bridge:${bridge.id}` : data?.approval ? `approval:${approvalKey}` : data?.attention ? `attention:${data.attention.id}` : data?.plan ? `plan:${data.plan.id}` : headsUp ? 'heads' : browserAsk ? `browser-ask:${browserAsk.id}` : ''} chips={(footer.goal || !!footer.tasks?.length || !!footer.crons?.length || (footer.suggestion && !draft.trim() && state !== 'Working')) ? <>{(footer.goal || !!footer.tasks?.length || !!footer.crons?.length) ? <div className="live-chips">{footer.goal && <button type="button" className="live-chip" aria-haspopup="dialog" onClick={() => setLiveSheet('goal')}><Target size={14} />{footer.goal_status ? `Goal · ${goalStatusLabel(footer.goal_status)}` : `Goal active${footer.goal !== 'active' ? ` · ${footer.goal}` : ''}`}<ChevronRight size={13} /></button>}{footer.tasks?.map(task => <button type="button" key={task} className="live-chip" aria-haspopup="dialog" onClick={() => setLiveSheet('tasks')}><Layers size={14} /><span className="live-chip-text">{taskLabel(task, footer.task_details)}</span><ChevronRight size={13} /></button>)}{!!footer.crons?.length && <button type="button" className="live-chip" aria-haspopup="dialog" title={cronSummary(footer.crons)} onClick={() => setLiveSheet('crons')}><CalendarClock size={14} /><span className="live-chip-text">{cronsLabel(footer.crons)}</span><ChevronRight size={13} /></button>}</div> : null}{(footer.suggestion && !draft.trim() && state !== 'Working' ? <button type="button" className="prompt-suggestion" title="Use this suggested prompt" onClick={() => setDraft(footer.suggestion ?? '')}><CornerDownRight size={15} /><span>{footer.suggestion}</span></button> : null)}</> : null} items={[
      { id: 'action', label: bridge?.kind === 'plan' || !bridge && data?.plan ? 'Review plan' : bridge?.kind === 'ask' ? `${agentNames[activePane.agent]} asks` : bridge?.kind === 'permission' || data?.approval ? `${agentNames[activePane.agent]} needs permission` : data?.attention?.reason === 'permissions' ? 'Permissions' : data?.attention?.reason === 'side' ? 'Side question' : data?.attention?.reason === 'dialog' ? data.attention.dialog?.title ?? 'Dialog' : data?.attention?.reason === 'command-center' ? data.attention.center?.state === 'locked' ? 'Conversation open elsewhere' : data.attention.unread?.kind === 'blocked' ? 'Codex is blocked here' : 'Agent command center' : data?.attention?.reason === 'panel' || data?.attention?.reason === 'info' ? (data.attention.title ? `${agentNames[activePane.agent]} · ${data.attention.title}` : `${agentNames[activePane.agent]} panel open`) : `${agentNames[activePane.agent]} needs attention`, active: !!(data?.approval || dockAttention || data?.plan), content: <>{data && (data.approval != null || dockAttention || data.plan) && <ChoiceDock key={bridge ? 'bridge' : approvalKey ?? (typeof data.attention?.menu_verified === 'string' ? data.attention.menu_verified : undefined) ?? data.attention?.id ?? 'choice'} approval={data.approval as Approval | null} attention={dockAttention ?? null} plan={data.plan} agent={agentNames[activePane.agent]} disabled={!writable || acting} onChoose={choose} onClearAnswer={clearOwnAnswer} onKey={sendKey} screenKeys={screenKeys} onPermissionsTab={tab => sendKey('Right', { screenPrompt: dockAttention?.screenPrompt, permissionsTab: tab })} onOpenTerminal={openTerminal} permissionsTab={permissionsTab} onAction={action => promptAction(data.attention!, action)} onDialog={action => dialogAction(data.attention!, action)} onPick={pickRow} onAsk={askAnswer} onType={(text, loginUrl) => write('type', { session: activePane.id, thread: data?.thread ?? null, holdEpoch: data?.holdEpoch, screenPrompt: screenCard?.screenPrompt, text, enter: true, ...loginUrl ? { login_url: loginUrl } : {} })} />}</> },
      { id: 'heads', label: '✦ Heads up', active: !!headsUp, content: <>{headsUp && <HeadsUp card={headsUp} disabled={!writable || acting} onKey={key => headsUpKey(key, headsUp.screenPrompt, footer.holdEpoch)} onChat={note => { setDraft(note); requestAnimationFrame(() => { const box = panelRef.current?.querySelector<HTMLTextAreaElement>('.composer textarea'); box?.focus(); box?.setSelectionRange(box.value.length, box.value.length) }) }} />}</> },
      { id: 'agents', label: `${background.length} agents running`, active: background.length > 0, content: <>{background.length > 0 && <div className="agents-strip"><ul>{background.map((agent, index) => <li key={index}><strong>{agent.name}</strong><span>{agent.task}</span><small>{agent.detail}</small></li>)}</ul></div>}</> },
      { id: 'queue', label: queueLabel, active: bubbles.length + otherQueued.length > 0, content: <>{bubbles.map(item => {
        if (item.resend) return <div key={item.id} className="user-message pending-message"><SentContent {...sentContent(item.text, activePane.id)} /><small><Clock3 size={12} /><span role="status">Sending again…</span></small></div>
        if (item.failed || item.deliveryUnknown !== undefined) return <div key={item.id} className="user-message pending-message failed-message"><span>{item.text}</span><small role="alert">{item.deliveryUnknown !== undefined ? <span className="failed-reason">Delivery unknown. Check the terminal.</span> : item.offline ? <><WifiOff size={12} />Not sent</> : <span className="failed-reason">Not sent: {item.failed}</span>}
          {item.reviewDraft ? <button type="button" disabled={!data || changedThread(item, data)} className="failed-action" onClick={openTerminal}><SquareTerminal size={13} />Review in terminal</button>
            : item.deliveryUnknown === undefined && <button type="button" className="failed-action" disabled={retrying !== null || !writable} onClick={() => void retry(item)}><RotateCcw size={13} />{retrying === item.id ? 'Sending…' : 'Retry'}</button>}
          <button type="button" className="failed-action" onClick={() => editFailed(item)}><Pencil size={13} />Edit</button>
          <button type="button" aria-label={item.deliveryUnknown !== undefined ? 'Dismiss this message' : 'Delete this unsent message'} onClick={() => setPending(list => list.filter(other => other.id !== item.id))}><X size={12} /></button></small></div>
        if (item.checkUntil !== undefined) return <div key={item.id} className="user-message pending-message"><SentContent {...sentContent(item.text, activePane.id)} /><small><Clock3 size={12} /><span role="status">Checking delivery…</span></small></div>
        const match = queueMatches.get(item.id)
        const label = state === 'Working' && match ? queuedEntryLabel(match.kind)
          : /^\/btw\s/.test(item.text.trim()) ? 'Asking…' : state === 'Working' && !direct ? queuedEntryLabel() : 'Sending…'
        return <div key={item.id} className="user-message pending-message"><SentContent {...sentContent(item.text, activePane.id)} /><small><Clock3 size={12} />{label}<button type="button" aria-label={item === codexLastLocal ? 'Cancel this queued message' : cancelLabel} title={item === codexLastLocal ? 'Cancel this queued message' : cancelLabel} onClick={() => void unqueue(item.id)}><X size={12} /></button></small></div>
      })}
        {otherQueued.map((entry, index) => entry.held ? <div key={`queued-${entry.id ?? index}`} className="user-message pending-message failed-message"><span>{entry.text}</span><small role="alert">{entry.unsure ? <span className="failed-reason">The tab restarted during this send. Check the chat before you send it again.</span> : 'Not sent'}
          <button type="button" className="failed-action" disabled={!writable} onClick={() => void takeBack(entry)}><Pencil size={13} />Edit</button></small></div> : <div key={`queued-${entry.id ?? index}`} className="user-message pending-message"><SentContent {...sentContent(entry.text, activePane.id)} /><small><Clock3 size={12} />{queuedEntryLabel(entry.kind)}{(direct || activePane.agent === 'claude' || entry === codexLast) && <button type="button" aria-label={direct || entry === codexLast ? 'Cancel this queued message' : cancelLabel} title={direct || entry === codexLast ? 'Cancel this queued message' : cancelLabel} onClick={() => void (direct ? takeBack(entry) : unqueue(null))}><X size={12} /></button>}</small></div>)}</> },
      { id: 'input-draft', label: `Not sent · ${agentNames[activePane.agent]} input`, active: !!inputDraft, content: <>{inputDraft && <InputDraftCard draft={inputDraft} agent={agentNames[activePane.agent]} disabled={!writable || acting || state === 'Working'} onSend={() => void inputDraftAction('send')} onClear={() => void inputDraftAction('clear')} onOpenTerminal={openTerminal} />}</> },
      { id: 'terminal-run', label: notes.length === 1 ? `${commandOf(notes[0].text)} ${noteVerb(notes)} the terminal` : `${notes.length} commands ${noteVerb(notes)} the terminal`, active: notes.length > 0, content: notes.map(item => {
        const command = commandOf(item.text)
        const dismiss = () => setPending(list => list.filter(other => other.id !== item.id))
        return <div key={item.id} className="user-message pending-message terminal-note">
          <SentContent {...sentContent(item.text, activePane.id)} />
          <small>
            <span className="terminal-note-text"><SquareTerminal size={12} aria-hidden="true" />{item.terminal?.unconfirmed ? 'Sent, not queued. See the result in the terminal.' : 'Ran in the terminal. No chat output.'}</span>
            <button type="button" className="failed-action" aria-label={`Open terminal to see ${command}`} onClick={() => {
              dismiss()
              openTerminal()
            }}><SquareTerminal size={13} aria-hidden="true" />Open terminal</button>
            <button type="button" aria-label={`Dismiss note: ${command} ${noteVerb([item])} the terminal`} onClick={dismiss}><X size={12} aria-hidden="true" /></button>
          </small>
        </div>
      }) },
      ...stepListItems(data?.steps, shown === 'Working', { stale: !!data?.steps_stale, phone: !compactChrome }),
      ...codexRunItems(codexRuns),
      { id: 'codex-trust', label: codexTrust.status?.state === 'untrusted' ? 'Codex read-only' : 'Folder trusted', active: codexTrust.status?.state === 'untrusted' || codexTrust.status?.state === 'restart' || codexTrust.justTrusted, content: <CodexTrustCard trust={codexTrust} running /> },
      ...agentBrowserItems(api, agentBrowser, activePane.id),
      { id: 'update', label: 'Update ready', active: !!footer.update, content: <>{footer.update && <div className="cli-update" role="status"><RefreshCw size={16} /><span><strong>Claude Code update ready</strong><small>{footer.update.replace(/^[^\w/]+\s*/, '')}</small></span><button type="button" className="secondary" disabled={!writable || state === 'Working'} onClick={() => void send('/restart')}>Restart</button></div>}</> },
    ]} />
    {/* A helper's question sits above the notice tray: the tray tucks under the composer's top edge. */}
    {pane.id === task.id && <TaskNeeds api={api} task={task} children={children} onOpen={onOpenPane} onUpdate={onUpdate} />}
    {/* Notice cards and the work line, after T3 Code's banner stack and status line (see Notices.tsx). */}
    <NoticeStack items={[
      // A sleeping tab: the agent ended to free memory. A send or Wake starts it again (sleep.ts).
      ...(sleeping ? [{ id: 'asleep', group: 'environment' as const, variant: 'info' as const, icon: <Moon size={15} />, live: true,
        title: waking ? `Waking ${agentNames[sleeping.agent]}…` : `Asleep ${sleptFor(sleeping.slept_at)}`,
        detail: waking ? 'About 2 seconds.' : `${sleeping.freed_mb > 0 ? `${freedLabel(sleeping.freed_mb)} freed. ` : ''}Send a message to wake ${agentNames[sleeping.agent]}.`,
        action: { label: waking ? 'Waking…' : 'Wake now', disabled: waking, onClick: () => void wake() } }]
      : data && !writable ? [{ id: 'read-only', group: 'environment' as const, variant: 'info' as const, icon: <Info size={15} />, title: 'This pane is read-only.' }] : []),
      ...((activePane.agent_channel === 'acp' || data?.agent_channel === 'acp') && (data?.acp_note || data?.acp?.note || activePane.acp_note)
        ? [{ id: 'acp-note', group: 'environment' as const, variant: 'info' as const, icon: <Info size={15} />,
          title: data?.acp_note || data?.acp?.note || activePane.acp_note || '', wrap: true }]
        : []),
      ...(agyLaunchNotice && dismissedLaunchNotice !== agyLaunchKey
        ? [{ id: 'agy-launch-notice', group: 'environment' as const,
          variant: (agyLaunchNotice.startsWith('Sandbox check could not run:') ? 'info' : 'warning') as NoticeVariant,
          icon: agyLaunchNotice.startsWith('Sandbox check could not run:') ? <Info size={15} /> : <ShieldAlert size={15} />,
          title: agyLaunchNotice, wrap: true, dismissLabel: `Hide notice: ${agyLaunchNotice}`,
          onDismiss: () => setDismissedLaunchNotice(agyLaunchKey) }]
        : []),
      ...(compact && compactKey !== hiddenCompactOffer
        ? [{ id: 'compact-offer', group: 'environment' as const, variant: 'info' as const, icon: <Info size={15} />,
          title: compact.idle, detail: `${compact.size}. Compact first to use less of your plan.`,
          action: { label: 'Compact', hint: `Send /compact. ${agentNames[activePane.agent]} replaces the chat so far with a summary.`, disabled: acting,
            onClick: () => { setHiddenCompactOffer(compactKey); void send('/compact') } },
          dismissLabel: 'Hide the compact offer', onDismiss: () => setHiddenCompactOffer(compactKey) }]
        : []),
      ...(toast ? [{ id: 'toast', icon: <Info size={15} />, title: typeof toast === 'string' ? toast : toast.fullText,
        live: true, wrap: typeof toast !== 'string' }] : []),
      ...(replyNotice ? [{ id: `bridge:${replyNotice.id}`, icon: <Info size={15} />, title: replyNotice.text, live: true, wrap: true }] : []),
      ...visibleNotices.map((note): NoticeItem => {
        const base = { id: `notice:${note}`, dismissLabel: `Hide notice: ${note}`, onDismiss: () => hideNotice(note) }
        // Auto mode's safety check stopped a tool call. Say what Claude tried in words; the command waits behind the toggle.
        const block = autoBlock(note, footer.blocked)
        if (block) return { ...base, icon: <Shield size={15} />, title: block.title,
          detail: block.reason ? `Rule: ${block.reason}` : undefined,
          more: block.command ? <code className="notice-command">{block.command}</code> : undefined,
          action: { label: 'Review', hint: 'Open /permissions, tab Recently blocked. You can let Claude retry it once there.', disabled: !writable || acting, onClick: () => void openPermissions('Recently blocked') } }
        const found = noticeAction(note, activePane.agent)
        const confirmKey = `${activePane.id}:${data?.thread ?? ''}:${note}`
        const confirmed = noticeConfirm?.key === confirmKey  // the timer above clears it after 4 s
        const action = found ? {
          label: found.confirm && confirmed ? found.confirm : found.label,
          hint: found.hint, disabled: !writable || acting || state === 'Working',
          onClick: (): void => {
            if (!writable || acting || state === 'Working') return
            if (found.confirm && !confirmed) { setNoticeConfirm({ key: confirmKey, until: Date.now() + 4000 }); return }
            setNoticeConfirm(null)
            void send(found.command)
          },
        } : undefined
        return { ...base, action, variant: (/\b(error|failed|denied|limit)\b/i.test(note) ? 'warning' : 'default') as NoticeVariant, icon: /\b(error|failed|denied|limit)\b/i.test(note) ? <ShieldAlert size={15} /> : <Info size={15} />, title: <Linked text={note} /> }
      }),
    ]} />
    {info && <SessionDetails key={`${activePane.id} ${data?.thread ?? activePane.thread ?? ''}`} api={api} pane={activePane} session={session} stack={groupName} footer={footer} mode={activePane.agent === 'antigravity' ? agyModeLabel : activePane.agent === 'codex' ? codexModeLabel : MODES[currentMode]} model={model ?? ''} context={context} state={shown} thread={data?.thread ?? activePane.thread} onClose={() => setInfo(false)}
      onFiles={folder => { setInfo(false); window.dispatchEvent(new CustomEvent('tether:open-files', { detail: { path: folder } })) }}
      onModel={modelMenu ? () => { setInfo(false); setModelSheet(true) } : undefined}
      onUsage={activePane.agent === 'claude' || activePane.agent === 'antigravity' ? () => { setInfo(false); setPlanSheet(true) } : activePane.agent === 'codex' ? () => { setInfo(false); setUsageSheet(true) } : undefined}
      onLive={show => { setInfo(false); setLiveSheet(show) }} onTools={activePane.agent !== 'shell' ? () => { setInfo(false); setTools(true) } : undefined}
      onBacklog={query => { setInfo(false); window.dispatchEvent(new CustomEvent('tether:open-backlog', { detail: { query } })) }} onRenamed={onUpdate} />}
    {usageSheet && <Usage footer={footer} onClose={() => setUsageSheet(false)} />}
    {agentMapThread === agentThread && <AgentMap api={api} session={activePane.id} list={subAgents.data} onClose={() => setAgentMapThread(undefined)} />}
    {planSheet && <PlanUsage api={api} onClose={() => setPlanSheet(false)} />}
    {continueSheet && <ContinueWith api={api} pane={activePane} thread={data?.thread ?? null} idle={state === 'Idle' || state === 'Stopped'} onClose={() => setContinueSheet(false)} onCreated={id => { setContinueSheet(false); onContinued(id) }} />}
    {modelSheet && <ModelPicker key={`${activePane.id} ${data?.thread ?? ''}`} api={api} pane={activePane} thread={data?.thread ?? null} holdEpoch={controlEpoch} at={modelSheet === true ? undefined : modelSheet}
      currentLabel={activePane.agent === 'antigravity' ? undefined : liveModel} currentEffort={footer.effort} advisor={footer.advisor} working={state === 'Working'} onClose={() => setModelSheet(false)}
      onApplied={(message, shown, wrap) => { if (!shown) setToast(wrap ? { fullText: message } : message); readFooter.current(); if (activePane.agent === 'antigravity') { void refresh(); onUpdate() } }}
      onContinue={activePane.agent === 'claude' || activePane.agent === 'codex' ? () => { setModelSheet(false); setContinueSheet(true) } : undefined} />}
    {waitingFor && waitList && <WaitingList waiting={waitingFor} at={waitList === true ? undefined : waitList} onOpen={onOpenPane} onClose={() => setWaitList(null)} />}
    {activePane.agent === 'antigravity' && data?.usage?.billing === 'Gemini API key' && <p className="agy-billing">Gemini API key · usage in Google AI Studio</p>}
    {activePane.agent === 'antigravity' && data?.usage?.billing === 'Vertex AI · Friday Google Cloud project' && <p className="agy-billing">Vertex AI test tab · billed to the Friday Google Cloud project</p>}
    {captain && <Suspense fallback={null}><CaptainSay.Provider value={say}><CaptainDock quiet={(data?.messages.length ?? 0) > 4 && !matchMedia('(min-width: 700px)').matches} /></CaptainSay.Provider></Suspense>}
    <Composer key={draftMount} keepInputFocus={keepComposerFocus} desktopCompact={desktopCompact} recoverable={recoverable} onRecover={previous => recoverDraft(draftKey, previous)}
      onTerminalEscape={allowsKey('Escape') ? () => void sendKey('Escape') : undefined} options={activePane.agent === 'shell' ? waitPill && <span className="composer-pills">{waitPill}</span> : <span className="composer-pills">
      <button type="button" className="pill" aria-label={`Model and effort${advisorAlert ? `. Advisor ${footer.advisor?.name} is not attached` : ''}${tierLabel}`} disabled={!modelMenu} aria-haspopup="dialog" aria-expanded={!!modelSheet} onClick={event => setModelSheet(modelSheet ? false : pillAnchor(event.currentTarget))}>
        {advisorAlert && <TriangleAlert size={13} className="pill-warning" aria-hidden="true" />}
        <span className="pill-text">{model || 'Model'}</span>
        {footer.effort && <span className="pill-effort">· {footer.effort}</span>}
        {tier && <span className="pill-tier"><Zap size={12} aria-hidden="true" /><span className="pill-tier-word">{tier}</span></span>}
        <ChevronDown size={13} />
      </button>
      <AgentPill list={subAgents.data} onOpen={() => setAgentMapThread(agentThread)} />
      {waitPill}
      {activePane.agent === 'codex' && (footer.context || !!footer.windows?.length || creditsLabel(footer.credits)) && <button type="button" className="pill" aria-label="Usage and credits" aria-haspopup="dialog" onClick={() => setUsageSheet(true)}><Gauge size={13} />Usage</button>}
      {activePane.agent === 'antigravity' && agyModeLabel && <span className="mode-container" onKeyDown={event => { if (modeMenu && event.key === 'Escape') { event.stopPropagation(); setModeMenu(false); modeButton.current?.focus() } }}><button ref={modeButton} type="button" className="pill agy-mode" aria-label={`Mode: ${agyModeLabel}. Change mode`} aria-expanded={modeMenu} disabled={!writable || !!modeBusy} onClick={() => setModeMenu(!modeMenu)}><Gauge size={13} /><span className="pill-text">{modeBusy ? `${AGY_MODES[modeBusy] ?? modeBusy}…` : agyModeLabel}</span></button>
        {modeMenu && <div className="attach-menu mode-menu" role="menu">{Object.entries(AGY_MODES).map(([key, label]) => <button key={key} role="menuitemradio" aria-checked={key === agyModeRaw} type="button" onClick={() => void chooseMode(key)}>{label}{key === agyModeRaw && <Check size={16} />}</button>)}</div>}</span>}
      {codexModeLabel && <span className="mode-container" onKeyDown={event => { if (modeMenu && event.key === 'Escape') { event.stopPropagation(); setModeMenu(false); modeButton.current?.focus() } }}><button ref={modeButton} type="button" className="pill" aria-label={`Mode: ${codexModeLabel}. Change mode`} aria-expanded={modeMenu} disabled={!writable || !!modeBusy} onClick={() => setModeMenu(!modeMenu)}><Gauge size={13} /><span className="pill-text">{modeBusy ? `${codexModeLabel}…` : codexModeLabel}</span></button>
        {modeMenu && <div className="attach-menu mode-menu" role="menu">{Object.entries(CODEX_MODES).map(([key, label]) => <button key={key} role="menuitemradio" aria-checked={key === codexMode} type="button" onClick={() => void chooseMode(key)}>{label}{key === codexMode && <Check size={16} />}</button>)}</div>}</span>}
      {activePane.agent === 'claude' && (footer.observed || footer.status || footer.mode) && <span className="mode-container" onKeyDown={event => { if (modeMenu && event.key === 'Escape') { event.stopPropagation(); setModeMenu(false); modeButton.current?.focus() } }}><button ref={modeButton} type="button" className="pill" aria-label={`Mode: ${MODES[currentMode]}. Change mode`} aria-expanded={modeMenu} disabled={!writable || !!modeBusy} onClick={() => setModeMenu(!modeMenu)}><Gauge size={13} /><span className="pill-text">{modeBusy ? `${MODES[modeBusy]}…` : MODES[currentMode]}</span></button>
        {modeMenu && <div className="attach-menu mode-menu" role="menu">{Object.entries(MODES).map(([key, label]) => <button key={key} role="menuitemradio" aria-checked={key === currentMode} type="button" onClick={() => void chooseMode(key)}>{label}{key === currentMode && <Check size={16} />}</button>)}</div>}</span>}
    </span>} api={api} pane={activePane} thread={draftThread} disabled={!data || (!writable && !sleeping) || waking || menuBlocksComposer} onSend={send} error={sendError} errorAction={draftBlocked ? <button type="button" disabled={acting} onClick={() => void clearAgentInput()}>Clear {agentNames[activePane.agent]}’s input</button> : null} draft={draft} setDraft={setDraft} working={shown === 'Working'} onStop={() => void stop()} micOk={micOk} chime={chime} handsFree={handsFree && readAloud} listenRequest={listenRequest} sent={sentPrompts} onTools={() => setTools(true)} hint={ownAnswer ? data?.attention?.ask_current?.multi ? 'Add your own answer' : `Answer ${agentNames[activePane.agent]}’s question` : sleeping ? `Message wakes ${agentNames[sleeping.agent]}` : undefined} />
    </div>{nextPane && <ChatPeek id={nextPane.id} data={chatCache.get(nextPane.id)} api={api} side={1} peekRef={peekNext} />}{previousPane && <ChatPeek id={previousPane.id} data={chatCache.get(previousPane.id)} api={api} side={-1} peekRef={peekPrevious} />}</div>
    </>}
    <ImageViewer image={opened} close={() => setOpened(null)} onShow={showInFiles(opened && !opened.error ? opened.name : null, () => setOpened(null))} />
    <TextViewer file={textFile} close={() => setTextFile(null)} onShow={showInFiles(textFile?.path ?? null, () => setTextFile(null))} />
    <OfficeViewer file={officeFile} close={() => setOfficeFile(null)} onShow={showInFiles(officeFile?.path ?? null, () => setOfficeFile(null))} />
    {captain && captain.job !== null && <Suspense fallback={null}><CaptainPanel /></Suspense>}
    <PreviewDrawer api={api} session={activePane.id} target={previewPage} close={() => setPreviewPage(null)} onSource={(path, url) => setTextFile({ path, url, readOnly: true })} />
  </section></ReplyFeedbackProvider></PreviewOpener.Provider></FilePane.Provider></TabOpener.Provider></MediaOpener.Provider></AssistantRuntimeProvider>
}
