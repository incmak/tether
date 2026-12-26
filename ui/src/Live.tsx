import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { ArrowDown, ArrowUp, AudioLines, BookOpenText, Check, ChevronDown, GripHorizontal, Maximize2, Mic, MicOff, Minimize2, Minus, PhoneOff, Square } from 'lucide-react'
import { chatMessages, errorText, prefixedErrorText, SESSION_NAME, type Api, type Approval, type ChatData, type Choice, type Pane, type SessionsData } from './api'
import { beginAnswerPress, clearAnswerPress, takeAnswerPress } from './answerPress'
import { audioLevel } from './audioLevel'
import type { Command } from './CommandMenu'
import { agentNames, groupSessions, paneTitle, type Session } from './Sidebar'
import { agentReady, FridayAgent, FridayRefused, UNBOUND_APPROVAL, UNBOUND_SEND, type AgentChats, type AgentEvent, type AgentThinking, type ToolHandler } from './fridayAgent'
import type { Waiting } from './attention'
import { findPane, findSession, fridayHomePane, sessionChoice, sessionPanes, spokenForm, spokenName } from './fridayNames'
import { fridayChatList } from './fridaySessions'
import { HOME_GROUPS, type HomeGroups } from './homeGroups'
import { sidebarChatGroups, sidebarModel, type ChatGroup } from './sidebarModel'
import { fridayChatFolder } from './fridayFolders'
import { findLastReply, isReply, replyPage } from './fridayReply'
import { LiveVoice, sentences } from './liveVoice'
import { useBackStep } from './backNav'
import { useFloatingWindow, type Edge, type FloatMode, type Point, type Rect } from './floatingWindow'
import { bloomFromBubble, foldToBubble, openFrom, popBubble, settle } from './liveMotion'
import { holdReadAloud, speakable } from './speech'
import { BACKLOG_PATH } from './backlogNews'
import { addReminders, listReminders } from './fridayReminders'
import { closeChats } from './fridayClose'
import { closeDraft, createDraftWatch, dropNotes, editPrompt, holdNotes, makePrompt, readNotes, sendPrompt, useHeldNotes } from './fridayNotes'
import { HeldNotes, type HeldDraftRequest } from './HeldNotes'
import { LiveRelay } from './LiveRelay'
import { askToClose, createThinkWatch, thinkClose, thinkRead, thinkSay, thinkStart } from './fridayThink'
import { parseBacklog, type Item } from './backlogItems'
import { itemPrompt, chatOwner, chatUnsent, claimAndSend, ClaimRefused } from './backlogSend'
import { reportVoice } from './voiceLog'
import { ASSISTANT } from './assistant'
import { answered, heard, remember, type Hero, type Line, type Spoken } from './liveHistory'
import './Live.css'
import { zoneParts } from './zone'
import { shownWorking } from './paneState'
import { postMessage } from './delivery'

// Live mode: talk to the agents hands-free. The orb listens, the words go to the target pane,
// and the reply comes back as one or two spoken sentences. Colors come from the Settings color scheme.

/** The tmux session that holds the chats Friday creates, one tab each. */
const FRIDAY_SESSION = 'Friday chats'

// Like a phone call: the mic stays open and each pause sends the phrase. 'paused' is the person's own pause button.
// 'thinking' is the Friday agent's gap between the end of speech and its voice.
type Phase = 'starting' | 'idle' | 'paused' | 'listening' | 'converting' | 'thinking' | 'sending' | 'speaking'
interface Watch { lastId: string | null; since: number; name: string }
interface Brief { speech: string }

const STATUS: Record<Phase, string> = { starting: 'Starting', idle: 'Tap to talk', paused: 'Paused', listening: 'Listening', converting: 'Converting', thinking: 'Thinking', sending: 'Sending', speaking: 'Speaking' }
const PANELS: Record<string, string> = { preview: 'browser', browser: 'browser', terminal: 'terminal', changes: 'changes', diff: 'changes', file: 'files', files: 'files', sidebar: 'sidebar', backlog: 'backlog' }
const ACTS_OFF = 'Friday cannot change the screen: Friday can act in Tether is off in Settings.'

const approvalOf = (pane: Pane) => {
  const approval = pane.approval as Approval | null
  return approval?.id && approval.options?.length ? approval : null
}
// The floating window opens at the bottom right on a wide screen, and across the bottom on a phone, above the tab bar.
const BUBBLE = { w: 92, h: 56 }
const EDGES: Edge[] = ['n', 's', 'e', 'w', 'ne', 'nw', 'se', 'sw']
const firstRect = (): Rect => {
  const vw = window.innerWidth, vh = window.innerHeight
  if (vw < 600) { const h = Math.min(520, Math.round(vh * 0.62)); return { x: 8, y: Math.max(8, vh - h - 80), w: vw - 16, h } }
  const w = Math.min(400, vw - 32), h = Math.min(600, vh - 48)
  return { x: vw - w - 24, y: vh - h - 24, w, h }
}
// The bubble must not cover a message box: on a phone chat its default spot sits on the composer.
// When it would, it moves up to just above that composer.
const clearOfComposer = (at: Point): Point => {
  let y = at.y
  for (const form of document.querySelectorAll<HTMLElement>('form.composer')) {
    const box = form.getBoundingClientRect()
    if (!box.width || !box.height) continue
    const covers = at.x < box.right && at.x + BUBBLE.w > box.left && y < box.bottom && y + BUBBLE.h > box.top
    if (covers) y = box.top - 8 - BUBBLE.h
  }
  return { x: at.x, y }
}
const name = (pane: Pane) => `${paneTitle(pane)} · ${agentNames[pane.agent]}`
const lastReply = (data: ChatData) => [...chatMessages(data)].reverse().find(isReply) ?? null
const shortText = (text: string, limit: number) => { const plain = speakable(text); return plain.length > limit ? `${plain.slice(0, limit).replace(/\s+\S*$/, '')}…` : plain }
// The rows Approve and Deny answer with, for every agent, and only on a card the server can answer (actionable).
// Approve: a row that starts with "Yes" and that the server also names as Approve (answers.approve). Deny: a row that
// starts with "No" and that the server names as reject. Any other row (Cancel, Reject, a renamed row, a trust card's
// Yes) gets no button: answer it in the tab (B1391 r1 #5, r2 #3).
const answerRow = (approval: Approval, id: number | null | undefined, label: RegExp) => !approval.actionable || id == null
  ? null : approval.options?.find(option => !option.free && Number(option.id) === id && label.test(option.text)) ?? null
const yesOption = (approval: Approval) => answerRow(approval, approval.answers?.approve, /^yes\b/i)
const noOption = (approval: Approval) => answerRow(approval, approval.answers?.reject, /^no\b/i)
const UNCONFIRMED_NOTE = 'Not confirmed yet. Do not send it again. Check the chat first.'
// Voice and Friday cannot show the whole request: Approve for a card that must be read whole is a tap on the card.
const NEEDS_THE_CARD = 'Read the whole request on the card, then tap Approve.'
// eslint-disable-next-line react-refresh/only-export-components -- The approval selector is exported for unit tests.
export function approvalTarget(agents: Pane[], chat: string): Pane | { error: string } {
  const waiting = agents.filter(approvalOf)
  const fullName = spokenForm(chat)
  const strippedName = spokenName(chat)
  const matches = chat ? waiting.filter(pane => {
    const title = spokenForm(paneTitle(pane))
    return title === fullName || title === strippedName
  }) : waiting
  if (matches.length === 1) return matches[0]
  if (matches.length > 1) return { error: `Multiple chats are waiting for approval: ${matches.map(paneTitle).join(', ')}. Ask which one.` }
  if (chat) return { error: `No chat called ${chat} is waiting for approval. Waiting: ${waiting.map(paneTitle).join(', ') || 'none'}.` }
  return { error: 'No chat is waiting for approval.' }
}

type ApprovalEpoch = { id: string | null; thread: Pane['thread']; holdEpoch?: string; n: number }
type ApprovalEpochs = ReadonlyMap<string, ApprovalEpoch>

// eslint-disable-next-line react-refresh/only-export-components -- Test approval identity across pane updates.
export function approvalEpochs(previous: ApprovalEpochs, agents: Pane[]): ApprovalEpochs {
  const next = new Map<string, ApprovalEpoch>()
  for (const pane of agents) {
    const epoch = previous.get(pane.id)
    const id = approvalOf(pane)?.id ?? null
    const thread = pane.thread ?? null
    const holdEpoch = pane.holdEpoch
    next.set(pane.id, epoch && epoch.id === id && epoch.thread === thread && epoch.holdEpoch === holdEpoch
      ? epoch : { id, thread, holdEpoch, n: (epoch?.n ?? 0) + 1 })
  }
  // A removed pane also lost its request. Keep its counter in case its id returns.
  for (const [pane, epoch] of previous) {
    if (!next.has(pane)) next.set(pane, epoch.id === null ? epoch : { ...epoch, id: null, n: epoch.n + 1 })
  }
  return next
}

const approvalBinding = (epochs: ApprovalEpochs, pane: Pane, id: string) => {
  const epoch = epochs.get(pane.id)
  if (epoch?.id !== id || epoch.thread !== (pane.thread ?? null) || epoch.holdEpoch !== pane.holdEpoch) return null
  // The hold epoch also distinguishes tickets across a reconnect that resets the local counter.
  const ticket = [id, epoch.n, epoch.holdEpoch].filter(part => part !== undefined).join(':')
  return { ticket, thread: epoch.thread, holdEpoch: epoch.holdEpoch }
}

// eslint-disable-next-line react-refresh/only-export-components -- Test the guard before Friday writes.
export function boundApproval(agents: Pane[], epochs: ApprovalEpochs, paneId: unknown, ticket: unknown, chat: string):
  { pane: Pane; approval: Approval; id: string; thread: Pane['thread']; holdEpoch?: string } | { error: string } {
  if (typeof paneId !== 'string' || !paneId || typeof ticket !== 'string' || !ticket) {
    return { error: UNBOUND_APPROVAL }
  }
  const pane = agents.find(pane => pane.id === paneId)
  const approval = pane && approvalOf(pane)
  const id = approval?.id
  if (pane && approval && id) {
    const bound = approvalBinding(epochs, pane, id)
    if (bound?.ticket === ticket) return { pane, approval, id, thread: bound.thread, holdEpoch: bound.holdEpoch }
  }
  return { error: `The request in ${pane ? paneTitle(pane) : chat} changed after I asked. Nothing was decided.` }
}

// eslint-disable-next-line react-refresh/only-export-components -- Test the guard before Friday writes.
export function boundSend(agents: Pane[], paneId: unknown, thread: unknown, chat: string):
  { pane: Pane; thread: string } | { error: string } {
  if (typeof paneId !== 'string' || !paneId || typeof thread !== 'string' || !thread) {
    return { error: UNBOUND_SEND }
  }
  const pane = agents.find(pane => pane.id === paneId)
  if (pane?.thread === thread) return { pane, thread }
  return { error: `${pane ? paneTitle(pane) : chat} changed after I read it back. Nothing was sent.` }
}

const chatState = (pane: Pane) => approvalOf(pane) ? 'needs approval' : pane.needs ? `needs ${pane.needs.kind}` : pane.state.toLowerCase()
const needsOf = (pane: Pane) => pane.needs?.text ?? (approvalOf(pane) ? shortText(approvalOf(pane)!.text, 140) : '')
const waitingText = (ask: Waiting['ask']) => shortText(ask.next, 140)
const wait = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms))

interface LiveAttention { asks: Waiting[]; count: number }
interface FridayChats extends AgentChats {
  waiting: { chat: string; kind: Waiting['ask']['kind']; text: string }[]
  waiting_count: number
}
const GROUP_CLOSE_LIMIT = 30 // Matches CLOSE_GROUP_LIMIT in friday_agent.py.

// eslint-disable-next-line react-refresh/only-export-components -- Tests use the same groups for state and list_chats.
export function chatGroups(home: HomeGroups, sessions: Session[], visibleSidebarTab?: (pane: Pane) => boolean): ChatGroup[] {
  return [
    ...HOME_GROUPS.map(({ key, label }) => ({
      name: `Catch up: ${label}`,
      members: home[key].map(({ pane }) => ({ id: pane.id, title: paneTitle(pane), thread: pane.thread })),
    })),
    ...sidebarChatGroups(sidebarModel(sessions, paneTitle, visibleSidebarTab)),
  ]
}

/** The prompt gets a sample. The close tool gets the whole group when it fits the server's close limit. */
// eslint-disable-next-line react-refresh/only-export-components -- Test the same facts that Friday receives.
export function chats(agents: Pane[], target: Pane | undefined, attention: LiveAttention, epochs: ApprovalEpochs, groups: ChatGroup[]): FridayChats {
  const needs = agents.flatMap(pane => {
    const text = needsOf(pane)
    return text ? [{ chat: paneTitle(pane), needs: text }] : []
  })
  const waiting = attention.asks.filter(({ pane }) => !needsOf(pane))
    .map(({ pane, ask }) => ({ chat: paneTitle(pane), kind: ask.kind, text: waitingText(ask) }))
  const approvals = agents.flatMap(pane => {
    const id = approvalOf(pane)?.id
    const bound = id && approvalBinding(epochs, pane, id)
    return bound ? [{ chat: paneTitle(pane), pane: pane.id, ticket: bound.ticket }] : []
  })
  return { target: target ? paneTitle(target) : '', needs, approvals, waiting, waiting_count: attention.count,
    groups: groups.map(({ name, members }) => ({ name, count: members.length, chats: members.slice(0, 8).map(member => member.title) })),
    group_members: Object.fromEntries(groups.filter(({ members }) => members.length > 0 && members.length <= GROUP_CLOSE_LIMIT)
      .map(({ name, members }) => [name, members.map(({ id, title, thread }) => ({ chat: title, pane: id, thread: thread ?? null }))])),
  }
}

/** Every chat, one short line each, with the sidebar's session name. */
// eslint-disable-next-line react-refresh/only-export-components -- Test the tool result without starting a call.
export function chatList(agents: Pane[], panes: Pane[], target: Pane | undefined, attention: LiveAttention, home: HomeGroups, groups: ChatGroup[], session?: string) {
  const waiting = new Map(attention.asks.map(({ pane, ask }) => [pane.id, ask]))
  const doneIds = new Set(home.done.map(({ pane }) => pane.id))
  return fridayChatList(agents.map(pane => {
    const needs = needsOf(pane)
    const ask = needs ? undefined : waiting.get(pane.id)
    const text = ask ? waitingText(ask) : ''
    const done = doneIds.has(pane.id)
    const state = needs ? 'needs you' : ask ? `waiting on you (${ask.kind}${text ? `: ${text}` : ''})`
      : done ? 'done (finished, not opened yet)' : chatState(pane)
    return { id: pane.id, session: pane.tmux_session, chat: paneTitle(pane), agent: agentNames[pane.agent], state,
      busy: !needs && !ask && !done && state !== 'idle' }
  }), groupSessions(panes), target ? paneTitle(target) : '', session, groups)
}

interface LiveProps {
  api: Api
  panes: Pane[]
  sessions: Session[]
  visibleSidebarTab: (pane: Pane) => boolean
  home: HomeGroups
  chatsLoading?: boolean
  attention: LiveAttention
  selected?: Pane
  commands: Command[]
  acts: boolean
  onShowPane: (id: string) => string | null
  onShowSession: (sessionId: string) => { pane: string } | { error: string }
  onClose: () => void
  onBacklog?: () => void
  /** Opens the Friday page: the thinking chat in full, held notes, earlier chats. */
  onPage?: () => void
  reveal?: number
  from?: DOMRect | null
}

export function Live({ api, panes, sessions, visibleSidebarTab, home, chatsLoading, attention, selected, commands, acts, onShowPane, onShowSession, onClose, onBacklog, onPage, reveal = 0, from = null }: LiveProps) {
  // The floating window refits on viewport resize; its minimum must fit the same viewport too.
  const viewport = window.visualViewport
  const { ref: attachWindow, mode, setMode, moving, bubble, windowStyle, bubbleStyle, move, resize, bubbleHandlers } = useFloatingWindow('tether.live-window.v1', { minW: Math.min(300, (viewport?.width ?? window.innerWidth) - 16), minH: Math.min(360, (viewport?.height ?? window.innerHeight) - 16), bubble: BUBBLE, initial: firstRect, initialMode: 'window' })
  const root = useRef<HTMLDivElement>(null)
  const bubbleButton = useRef<HTMLButtonElement>(null)
  // Motion between window, bubble and full screen. The fold plays first, then the mode changes; the layout
  // effect below plays the arrival before the browser paints the new mode.
  const folding = useRef<Animation | null>(null)
  const folded = useRef(false)
  const focusBubble = useRef(false)
  function shrink(focus = false) {
    if (mode === 'bubble' || folding.current) return
    const spot = clearOfComposer(bubble)
    const fold = foldToBubble(root.current, spot, BUBBLE)
    let fallback = 0, over = false
    const done = () => {
      if (over) return
      over = true
      window.clearTimeout(fallback)
      folded.current = !!fold
      focusBubble.current = focus
      setMode('bubble', spot)
    }
    if (!fold) { done(); return }
    folding.current = fold
    fallback = window.setTimeout(done, 500)  // a hidden tab may never finish the animation
    fold.finished.then(done, () => window.clearTimeout(fallback))
  }
  const shown = useRef<{ mode: FloatMode | null; bubble: Point }>({ mode: null, bubble })
  const openedFrom = useRef(from)  // the button that opened Friday; only the first open grows out of it
  useLayoutEffect(() => {
    const el = root.current, prev = shown.current
    shown.current = { mode, bubble }
    if (prev.mode === null) { if (openedFrom.current && mode !== 'bubble') openFrom(el, openedFrom.current); else settle(el, true); return }
    if (prev.mode === mode) return  // The drag hook owns bubble snap motion.
    folding.current?.cancel(); folding.current = null
    if (mode === 'bubble') { popBubble(el, folded.current); folded.current = false; if (focusBubble.current) bubbleButton.current?.focus(); focusBubble.current = false }
    else if (prev.mode === 'bubble') bloomFromBubble(el, bubble, BUBBLE)
    else settle(el)
  }, [mode, bubble, moving])
  const agents = panes.filter(pane => pane.agent !== 'shell')
  const [targetId, setTargetId] = useState('')
  const resolvedId = targetId || (selected && selected.agent !== 'shell' ? selected : agents[0])?.id || ''
  if (!targetId && resolvedId) setTargetId(resolvedId)
  const target = agents.find(pane => pane.id === resolvedId)
  const asking = agents.filter(approvalOf)
  const approvalPane = target && approvalOf(target) ? target : asking[0]
  const approval = approvalPane ? approvalOf(approvalPane) : null
  const approvalKey = approval?.text_id ?? approval?.id
  const [phase, setPhase] = useState<Phase>('starting')
  const [said, setSaid] = useState('')
  const [reply, setReply] = useState({ who: ASSISTANT, text: '' })
  // The hero shows the newest exchange; earlier lines stay above it, so the call scrolls back.
  const [past, setPast] = useState<Line[]>([])
  const hero = useRef<Hero>({ said: '', reply: { who: ASSISTANT, text: '' } })
  const lineId = useRef(0)
  // Plain refs and setters only, so the voice callbacks can hold these for the whole call.
  const lines = useRef({
    keep(step: { hero: Hero; keep: Omit<Line, 'id'>[] }) {
      hero.current = step.hero
      if (step.keep.length) setPast(old => remember(old, step.keep, () => ++lineId.current))
      setSaid(step.hero.said)
      setReply(step.hero.reply)
    },
    said(text: string) { lines.current.keep(heard(hero.current, text)) },
    reply(next: Spoken, fresh = false) { lines.current.keep(answered(hero.current, next, fresh)) },
  })
  const showSaid = (text: string) => lines.current.said(text)
  /** A whole line Friday or a chat says: always a new reply. */
  const showReply = (next: Spoken) => lines.current.reply(next, true)
  const [muted, setMuted] = useState(false)
  const [awake, setAwake] = useState(false)
  const [problem, setProblem] = useState('')
  const [typed, setTyped] = useState('')
  const [attempt, setAttempt] = useState(0)  // Start again after a start that gave up runs the start effect again
  const [stopped, setStopped] = useState(false)
  const notes = useHeldNotes(api)
  const [shownDraft, setShownDraft] = useState<HeldDraftRequest | null>(null)
  const draftWatches = useRef<ReturnType<typeof createDraftWatch> | null>(null)
  // The thinking chat (B347): its watch speaks each reply's short form; `thinking` shows while Friday passes words to it.
  const thinkWatches = useRef<ReturnType<typeof createThinkWatch> | null>(null)
  const [thinking, setThinking] = useState<AgentThinking | null>(null)
  const held = useRef(notes.refresh)
  held.current = notes.refresh
  const [menu, setMenu] = useState(false)
  const [watching, setWatching] = useState(0)
  const voice = useRef<LiveVoice | null>(null)
  const agent = useRef<FridayAgent | null>(null)  // set when the local Friday worker runs; else `voice` does the old phrase loop
  const [agentOn, setAgentOn] = useState(false)
  const [voiceKind, setVoiceKind] = useState<'kokoro' | 'system' | null>(null)
  const canvas = useRef<HTMLCanvasElement>(null)
  const lit = useRef<HTMLElement>(null)  // the light in the Interrupt pill, or in the bubble
  const words = useRef<HTMLDivElement>(null)
  // Follow the newest words, unless the person scrolled back to read; then offer a way back down.
  const following = useRef(true)
  const jumping = useRef(false)
  const lastTop = useRef(0)
  const [behind, setBehind] = useState(false)
  useEffect(() => {
    const box = words.current
    if (!box) return
    if (following.current) box.scrollTop = box.scrollHeight
    else setBehind(true)
  }, [said, reply.text, problem, approvalKey, past.length])
  const hasPast = past.length > 0
  // Keep the newest line in view while the box or its lines change size, for example when the orb shrinks.
  useEffect(() => {
    const box = words.current
    if (!box || typeof ResizeObserver === 'undefined') return
    const pin = new ResizeObserver(() => { if (following.current) box.scrollTop = box.scrollHeight })
    pin.observe(box)
    for (const child of Array.from(box.children)) pin.observe(child)
    return () => pin.disconnect()
  }, [hasPast])
  const onWordsScroll = () => {
    const box = words.current
    if (!box) return
    const top = box.scrollTop
    const bottom = box.scrollHeight - top - box.clientHeight < 32
    // Any drop counts, so a slow scroll of 1 px steps stops following too. A layout clamp
    // (the box grows) also lowers scrollTop, but it lands at the bottom, which is handled first.
    const up = top < lastTop.current
    lastTop.current = top
    // A smooth jump to the latest line passes through "not at the bottom": keep following until it lands.
    if (jumping.current) { if (bottom) jumping.current = false; return }
    if (bottom) { following.current = true; setBehind(false); return }
    // Only the person scrolling up stops following. A layout change (the orb resizing) only moves the bottom.
    if (up) { following.current = false; setBehind(true) }
    else if (following.current) box.scrollTop = box.scrollHeight
  }
  /** The person scrolls again during a jump: they take over. */
  const stopJump = () => { jumping.current = false }
  const toLatest = () => {
    const box = words.current
    if (!box) return
    following.current = true
    jumping.current = true
    // The button goes away on use: keep keyboard focus in the conversation, not on the page body.
    if (document.activeElement instanceof HTMLElement && document.activeElement.classList.contains('live-latest')) box.focus({ preventScroll: true })
    setBehind(false)
    const still = window.matchMedia('(prefers-reduced-motion: reduce)').matches
    box.scrollTo({ top: box.scrollHeight, behavior: still ? 'auto' : 'smooth' })
  }
  const talkButton = useRef<HTMLButtonElement>(null)
  // When the held-notes chip goes away under the focus, focus moves to the call controls.
  const focusControls = useCallback(() => {
    const talkNow = talkButton.current
    ;(talkNow && !talkNow.disabled ? talkNow : root.current?.querySelector<HTMLElement>('.live-controls button:not(:disabled)'))?.focus()
  }, [])
  const phaseNow = useRef<Phase>('starting')
  const talking = useRef(false)  // the person is mid-phrase: hold announcements until they pause
  const speechApproval = useRef<Pane[] | null>(null)
  const queue = useRef<{ who: string; text: string }[]>([])
  const watches = useRef(new Map<string, Watch>())
  const announced = useRef(new Set<string>())
  const epochs = useRef<ApprovalEpochs>(new Map())
  const groups = useMemo(() => chatGroups(home, sessions, visibleSidebarTab), [home, sessions, visibleSidebarTab])
  const live = useRef({ agents, panes, target, attention, home, groups, chatFacts: null as FridayChats | null, chatsKey: '',
    approval, commands, api, acts, onShowPane, onShowSession, onClose, onBacklog })
  useLayoutEffect(() => {
    epochs.current = approvalEpochs(epochs.current, agents)
    const chatFacts = chats(agents, target, attention, epochs.current, groups)
    const chatsKey = JSON.stringify(chatFacts)
    const changed = chatsKey !== live.current.chatsKey
    live.current = { agents, panes, target, attention, home, groups, chatFacts, chatsKey,
      approval, commands, api, acts, onShowPane, onShowSession, onClose, onBacklog }
    if (changed) agent.current?.state(chatFacts)
  })
  const go = (next: Phase) => { phaseNow.current = next; setPhase(next) }

  // Every step reads the latest panes and commands through `live`, so the voice callbacks never go stale.
  const flow = useRef({
    // The Live window steps aside so the chat shows (set below, next to the window code).
    shown() {},
    async say(who: string, text: string) {
      if (!text.trim()) return
      if (agent.current) { showReply({ who, text }); agent.current.say(text); return }
      if (!voice.current) return
      showReply({ who, text })
      go('speaking')
      const done = await voice.current.speak(sentences(text))
      if (done) flow.current.next()
    },
    /** Speak now, unless the person is talking or a reply is on its way; then after it. */
    announce(who: string, text: string, news?: Omit<AgentEvent, 'chat' | 'text'>) {
      if (agent.current) { agent.current.event({ id: news?.id ?? `${who}-${Date.now()}`, kind: news?.kind ?? 'done', priority: news?.priority ?? 'idle', chat: who, text }); return }
      const phase = phaseNow.current
      if (phase === 'listening' && !talking.current) voice.current?.cancelListening()
      else if (phase !== 'idle' && phase !== 'paused') { queue.current.push({ who, text }); return }
      void flow.current.say(who, text)
    },
    /** After speech: the next queued line, else listen again. */
    next() {
      const line = queue.current.shift()
      if (line) { void flow.current.say(line.who, line.text); return }
      flow.current.listen(true)
    },
    /** Open the mic for the next phrase. The tone marks "your turn" after Friday speaks. */
    listen(tone = false) {
      if (agent.current) { go(agent.current.muted ? 'paused' : 'listening'); return }
      const engine = voice.current
      talking.current = false
      if (engine?.listening) { go('listening'); return }
      if (engine?.listen()) { if (tone) engine.cue('listen'); go('listening') }
      else go(engine?.muted ? 'paused' : 'idle')
    },
    /** Nothing to say: the next queued line, else keep listening. */
    rest() {
      if (queue.current.length) flow.current.next()
      else flow.current.listen()
    },
    async phrase(audio: Blob) {
      const approvalAgents = speechApproval.current ?? live.current.agents
      speechApproval.current = null
      go('converting')
      try {
        const response = await fetch('/mobile/api/transcribe', { method: 'POST', body: audio, credentials: 'same-origin', signal: AbortSignal.timeout(60000), headers: { 'X-Codex-Mobile': '1', 'X-Recording': `live-${Date.now()}`, 'X-Live-Phrase': '1', 'Content-Type': audio.type } })
        const data = await response.json().catch(() => ({})) as { text?: string; error?: string }
        if (!response.ok) throw new Error(data.error || 'Voice-to-text failed.')
        const text = (data.text ?? '').trim()
        if (!text) { flow.current.rest(); return }
        showSaid(text)
        setProblem('')
        await flow.current.act(text, approvalAgents)
      } catch (failure) {
        setProblem(errorText(failure))
        flow.current.rest()
      }
    },
    /** Commands Live mode runs itself; anything else goes to the target pane. */
    async act(text: string, approvalAgents: Pane[]) {
      const { agents, target } = live.current
      const words = text.toLowerCase().replace(/[.!?,]/g, '').trim()
      if (/^(stop|cancel|quiet|be quiet|never ?mind|shh+)$/.test(words)) { flow.current.rest(); return }
      if (/^(end|exit|close|stop) (live|live mode|session)$|^(goodbye|bye)\b/.test(words)) { live.current.onClose(); return }
      if (/\b(what'?s|what is) (running|happening|going on)\b|^(status|brief me|catch me up|briefing)$/.test(words)) { await flow.current.brief(); return }
      const approvalPane = approvalTarget(approvalAgents, '')
      if (!('error' in approvalPane)) {
        const approval = approvalOf(approvalPane)!
        if (/^(approve|approved|yes|yeah|yep|allow|go ahead|do it|accept|ok(ay)?)\b/.test(words)) {
          const yes = yesOption(approval)
          if (approval.showWhole) await flow.current.say(ASSISTANT, NEEDS_THE_CARD)
          else if (!yes) await flow.current.say(ASSISTANT, 'This request has no Approve. Say deny, or answer it in the tab.')
          else await flow.current.choose(approvalPane, approval, yes, 'Approved.')
          return
        }
        if (/^(deny|denied|no|nope|reject|don'?t|do not|decline)\b/.test(words)) {
          const no = noOption(approval)
          if (!no) await flow.current.say(ASSISTANT, 'This request has no Deny. Answer it in the tab.')
          else await flow.current.choose(approvalPane, approval, no, 'Denied.')
          return
        }
      }
      const panel = words.match(/\b(open|show|close|hide)\b.*?\b(preview|browser|terminal|changes|diff|files?|sidebar|backlog)\b/)
      if (panel) { flow.current.panel(panel[1], PANELS[panel[2]]); return }
      const pick = words.match(/^(switch|talk|go|change|send it) to (.+)$/)
      if (pick) {
        const wanted = pick[2].replace(/^the /, '').replace(/ (pane|chat|tab)$/, '')
        const found = agents.find(pane => paneTitle(pane).toLowerCase() === wanted) ?? agents.find(pane => paneTitle(pane).toLowerCase().includes(wanted) || pane.agent === wanted)
        if (found) { setTargetId(found.id); await flow.current.say(ASSISTANT, `Now talking to ${paneTitle(found)}.`) }
        else await flow.current.say(ASSISTANT, `I can't find a chat called ${wanted}.`)
        return
      }
      if (!target) { await flow.current.say(ASSISTANT, 'Pick a chat first.'); return }
      await flow.current.send(target, text)
    },
    /** Type the words into the pane, then watch it for the reply. */
    async deliver(
      pane: Pane,
      text: string,
      thread?: string,
      auth?: { confirm_token?: string; op_id?: string; backlog_item?: string },
    ) {
      const before = await live.current.api<ChatData>(`chat?session=${encodeURIComponent(pane.id)}&limit=4`).catch(() => null)
      const targetThread = thread ?? before?.thread ?? pane.thread ?? null
      const holdEpoch = before?.thread === targetThread ? before.holdEpoch : pane.holdEpoch
      // Friday waits 30 seconds for a tool, so look for a lost reply only briefly.
      const delivery = await postMessage(live.current.api, {
        session: pane.id, thread: targetThread, holdEpoch, message: text,
        ...(auth?.confirm_token ? { confirm_token: auth.confirm_token } : {}),
        ...(auth?.op_id ? { op_id: auth.op_id } : {}),
        ...(auth?.backlog_item ? { backlog_item: auth.backlog_item } : {}),
      }, { wait: 5000 })
      watches.current.set(pane.id, { lastId: before ? lastReply(before)?.id ?? null : null, since: Date.now(), name: paneTitle(pane) })
      setWatching(watches.current.size)
      // 'queued': the agent was busy, so the prompt waits in its input queue until the current step ends.
      // 'unconfirmed': Tether pressed Enter, but the agent has not shown the message yet.
      return delivery
    },
    async send(pane: Pane, text: string) {
      go('sending')
      try {
        const delivery = await flow.current.deliver(pane, text)
        if (delivery === 'unconfirmed') { await flow.current.say(ASSISTANT, 'Sent, but not confirmed yet.'); return }
        voice.current?.cue('sent')
        showReply({ who: name(pane), text: '' })
        flow.current.listenOrWork()
      } catch (failure) {
        await flow.current.say(ASSISTANT, prefixedErrorText(failure, 'That did not send. '))
      }
    },
    /** After a send: keep the floor open for the next command while the agent works. */
    listenOrWork() { flow.current.rest() },
    async answer(
      pane: Pane,
      thread: Pane['thread'],
      approvalId: Approval['id'],
      option: Choice,
      holdEpoch?: string,
      auth?: { confirm_token?: string; op_id?: string; decision?: 'approve' | 'deny' },
    ) {
      await live.current.api('approval', {
        session: pane.id, thread, holdEpoch, approval: approvalId, choice: option.id,
        ...(auth?.confirm_token ? { confirm_token: auth.confirm_token } : {}),
        ...(auth?.op_id ? { op_id: auth.op_id } : {}),
        ...(auth?.decision ? { decision: auth.decision } : {}),
      })
      if (!watches.current.has(pane.id)) watches.current.set(pane.id, { lastId: null, since: Date.now(), name: paneTitle(pane) })
      setWatching(watches.current.size)
    },
    async choose(pane: Pane, approval: Approval, option: Choice, spoken: string) {
      go('sending')
      try {
        await flow.current.answer(pane, pane.thread ?? null, approval.id, option, pane.holdEpoch)
        if (agent.current) { agent.current.note(`You ${spoken === 'Approved.' ? 'approved' : 'denied'} the request in ${paneTitle(pane)}.`); flow.current.listen(); return }
        await flow.current.say(ASSISTANT, spoken)
      } catch (failure) { await flow.current.say(ASSISTANT, prefixedErrorText(failure, 'That did not go through. ')) }
    },
    /** Show or hide a panel. Returns what happened, in words. */
    toggle(open: boolean, kind: string) {
      const { commands, onBacklog: showBacklog } = live.current
      if (kind === 'backlog') {
        if (!open) return { ok: false, words: 'Close the backlog on the screen, so no typing is lost.' }
        if (!showBacklog) return { ok: false, words: 'The backlog cannot open here.' }
        showBacklog()
        return { ok: true, words: 'Opened the backlog.' }
      }
      if (!commands.length) return { ok: false, words: 'Panels work on the desktop only.' }
      const label = kind === 'sidebar' ? 'the sidebar' : `the ${kind === 'browser' ? 'browser' : kind}`
      const command = commands.find(item => item.label.toLowerCase().includes(label) && item.label.startsWith(open ? 'Show' : 'Hide'))
      const other = commands.find(item => item.label.toLowerCase().includes(label))
      const spokenName = kind === 'browser' ? 'preview' : kind
      if (command) { command.run(); return { ok: true, words: `${open ? 'Opened' : 'Closed'} the ${spokenName}.` } }
      if (other) return { ok: true, words: `The ${spokenName} is already ${open ? 'open' : 'closed'}.` }
      return { ok: false, words: `There is no ${spokenName} panel for this chat.` }
    },
    panel(verb: string, kind: string) {
      void flow.current.say(ASSISTANT, flow.current.toggle(verb === 'open' || verb === 'show', kind).words)
    },
    /** A new tab in the "Friday chats" session with an agent in it; the first prompt goes in when the agent is up. */
    async create(wanted: string, kind: 'claude' | 'codex', prompt: string, project?: string) {
      const folder = fridayChatFolder(live.current.panes, live.current.target, project, FRIDAY_SESSION)
      if ('error' in folder) throw new Error(folder.error)
      const { api } = live.current
      const { hour, minute } = zoneParts(Date.now())
      const stamp = `${String(hour).padStart(2, '0')}${String(minute).padStart(2, '0')}`
      const clean = wanted.replace(/[^A-Za-z0-9 _-]+/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 40).replace(/[ ]+$/, '') || `${kind} ${stamp}`
      if (!SESSION_NAME.test(clean)) throw new Error('Use letters, numbers, spaces or hyphens for the chat name.')
      const { pane: id } = await fridayHomePane(api, FRIDAY_SESSION, folder.dir, wait)
      await api('pane-name', { pane: id, name: clean, keep_session: true })
      await api('start', { session: id, thread: null, agent: kind })
      const made = { name: clean }
      if (prompt.trim()) void (async () => {
        // The agent takes a few seconds to start; type the prompt once the pane shows it.
        for (let tries = 0; tries < 40; tries++) {
          await wait(750)
          const ready = (await api<SessionsData>('sessions').catch(() => null))?.sessions.find(item => item.id === id && item.agent === kind)
          if (ready) { await flow.current.deliver(ready, prompt).catch(failure => flow.current.announce(ASSISTANT, prefixedErrorText(failure, `The prompt did not reach ${made.name}. `), { id: `new-${id}`, kind: 'error', priority: 'idle' })); return }
        }
        flow.current.announce(ASSISTANT, `${made.name} did not start in time, so the prompt was not sent.`, { id: `new-${id}`, kind: 'error', priority: 'idle' })
      })()
      setTargetId(id)
      return { chat: made.name, folder: folder.dir }
    },
    async brief() {
      const { agents } = live.current
      const data = await live.current.api<Brief>('live/brief').catch(() => null)
      const working = agents.filter(shownWorking).map(paneTitle)
      const waiting = agents.filter(approvalOf).map(paneTitle)
      const local = !agents.length ? 'No chats are open.'
        : [waiting.length ? `${waiting.join(', ')} ${waiting.length > 1 ? 'need' : 'needs'} your OK.` : '', working.length ? `${working.join(', ')} ${working.length > 1 ? 'are' : 'is'} working.` : '',
          !waiting.length && !working.length ? `All ${agents.length} chats are idle.` : ''].filter(Boolean).join(' ')
      await flow.current.say(ASSISTANT, data?.speech || local)
    },
  })

  // The tools Friday's brain calls. They run here, with the page's own sign-in, and reply in short facts.
  const tools = useRef<Record<string, ToolHandler>>({
    list_chats: async ({ session }) => {
      const { agents, panes, target, attention, home, groups } = live.current
      return { ...chatList(agents, panes, target, attention, home, groups, typeof session === 'string' && session.trim() ? session : undefined) }
    },
    send_to_chat: async ({ chat, prompt, pane: paneId, thread, confirm_token, op_id }) => {
      const bound = boundSend(live.current.agents, paneId, thread, String(chat ?? ''))
      if ('error' in bound) return bound
      if (!String(prompt ?? '').trim()) return { error: 'The prompt is empty.' }
      const auth = (typeof confirm_token === 'string' && confirm_token) || (typeof op_id === 'string' && op_id)
        ? {
            ...(typeof confirm_token === 'string' && confirm_token ? { confirm_token } : {}),
            ...(typeof op_id === 'string' && op_id ? { op_id } : {}),
          }
        : undefined
      const delivery = await flow.current.deliver(bound.pane, String(prompt), bound.thread, auth)
      return { ok: true, chat: paneTitle(bound.pane), delivery, ...(delivery === 'unconfirmed' && { note: UNCONFIRMED_NOTE }) }
    },
    answer_approval: async ({ chat, decision, pane: paneId, ticket, confirm_token, op_id }) => {
      const bound = boundApproval(live.current.agents, epochs.current, paneId, ticket, String(chat ?? ''))
      if ('error' in bound) return bound
      const { pane, approval, id, thread, holdEpoch } = bound
      const approve = decision === 'approve'
      if (approve && approval.showWhole) return { error: NEEDS_THE_CARD }
      const option = approve ? yesOption(approval) : noOption(approval)
      if (!option) return { error: `This request has no ${approve ? 'Approve' : 'Deny'}. Answer it in the tab.` }
      const auth = (typeof confirm_token === 'string' && confirm_token) || (typeof op_id === 'string' && op_id)
        ? {
            ...(typeof confirm_token === 'string' && confirm_token ? { confirm_token } : {}),
            ...(typeof op_id === 'string' && op_id ? { op_id } : {}),
            decision: approve ? 'approve' as const : 'deny' as const,
          }
        : undefined
      await flow.current.answer(pane, thread, id, option, holdEpoch, auth)
      return { ok: true, chat: paneTitle(pane), decision: approve ? 'approve' : 'deny' }
    },
    read_last_reply: async ({ chat, offset, reply_id }) => {
      const choice = sessionChoice(live.current.agents, String(chat ?? ''))
      if (choice) return choice
      const pane = findPane(live.current.agents, String(chat ?? '')) ?? (chat ? undefined : live.current.target)
      if (!pane) return { error: `No chat called ${chat}.` }
      const { message, searchedAll } = await findLastReply(limit => live.current.api<ChatData>(`chat?session=${encodeURIComponent(pane.id)}&limit=${limit}`))
      if (!message) return { chat: paneTitle(pane), text: searchedAll ? 'No reply yet.' : 'No reply in the last 2000 messages.' }
      const part = replyPage(speakable(message.text), message.id, typeof offset === 'number' ? offset : undefined, typeof reply_id === 'string' ? reply_id : undefined)
      return { chat: paneTitle(pane), ...part }
    },
    new_chat: async ({ name: wanted, agent: kind, prompt, project }) => {
      const made = await flow.current.create(String(wanted ?? ''), kind === 'codex' ? 'codex' : 'claude', String(prompt ?? ''), String(project ?? ''))
      return { ok: true, chat: made.chat, folder: made.folder }
    },
    switch_chat: async ({ chat }) => {
      const choice = sessionChoice(live.current.agents, String(chat ?? ''))
      if (choice) return choice
      const pane = findPane(live.current.agents, String(chat ?? ''))
      if (!pane) return { error: `No chat called ${chat}.` }
      setTargetId(pane.id)
      return { ok: true, chat: paneTitle(pane) }
    },
    show_chat: async ({ chat }) => {
      const { acts, agents, panes } = live.current
      if (!acts) return { error: ACTS_OFF }
      const wanted = String(chat ?? '')
      const pane = findPane(agents, wanted)
      if (pane) return showChatPane(pane, wanted)
      const [match] = sessionPanes(agents, wanted)
      const session = match && groupSessions(panes).find(item => item.id === match.tmux_session)
      return session ? showSessionPane(session) : showChatPane(undefined, wanted)
    },
    show_session: async ({ session }) => {
      const { acts, agents, panes } = live.current
      if (!acts) return { error: ACTS_OFF }
      const wanted = String(session ?? '')
      const found = findSession(groupSessions(panes), wanted)
      if (!found) return showChatPane(findPane(agents, wanted), wanted)
      if ('error' in found) return found
      return showSessionPane(found)
    },
    open_panel: async ({ panel, open }) => {
      if (!live.current.acts) return { error: ACTS_OFF }
      const kind = PANELS[String(panel ?? '').toLowerCase()]
      if (!kind) return { error: `No panel called ${panel}.` }
      const done = flow.current.toggle(open !== false, kind)
      return done.ok ? { ok: true } : { error: done.words }
    },
    backlog_list: async () => {
      const open = await openItems()
      return { count: open.length, items: open.slice(0, 10).map(item => `${item.ref ?? ''} ${shortText(item.text, 140)}${item.status?.kind === 'doing' ? ' (in progress)' : ''}`.trim()) }
    },
    backlog_add: async ({ text }) => {
      if (!String(text ?? '').trim()) return { error: 'The item is empty.' }
      const made = await live.current.api<{ ref: string }>(`${BACKLOG_PATH}-add`, { text: String(text) })
      return { ok: true, id: made.ref }
    },
    backlog_send: async ({ item: wanted, chat, pane: paneId, thread, confirm_token, op_id, backlog_item }) => {
      const bound = boundSend(live.current.agents, paneId, thread, String(chat ?? ''))
      if ('error' in bound) return bound
      const { pane } = bound
      if (pane.agent !== 'claude' && pane.agent !== 'codex') return { error: `No Claude or Codex chat called ${chat}.` }
      const data = await live.current.api<{ text: string; command?: string; archived_done?: string[] }>(BACKLOG_PATH)
      const open = parseBacklog(data.text, data.archived_done).filter((row): row is Item => row.kind === 'item' && !row.done)
      const words = String(wanted ?? '').trim()
      const ref = /^#?b\s*(\d+)$/i.exec(words)
      const found = ref ? open.filter(item => item.ref === `B${ref[1]}`) : open.filter(item => item.text.toLowerCase().includes(words.toLowerCase()))
      if (!words || !found.length) return { error: `No open backlog item matches ${wanted}.` }
      if (found.length > 1) return { error: `Several items match: ${found.slice(0, 3).map(item => item.ref).join(', ')}. Ask which one.` }
      const item = found[0]
      if (item.waiting?.length) return { error: `${item.ref} waits on ${item.waiting.join(', ')}, which ${item.waiting.length === 1 ? 'is' : 'are'} not done. Send another item.` }
      const auth = (typeof confirm_token === 'string' && confirm_token) || (typeof op_id === 'string' && op_id)
        ? {
            ...(typeof confirm_token === 'string' && confirm_token ? { confirm_token } : {}),
            ...(typeof op_id === 'string' && op_id ? { op_id } : {}),
            backlog_item: typeof backlog_item === 'string' && backlog_item.trim() ? backlog_item.trim() : item.ref,
          }
        : undefined
      let delivery: Awaited<ReturnType<typeof flow.current.deliver>>
      try {
        delivery = await claimAndSend(live.current.api, item, chatOwner(pane, bound.thread),
          async () => ({ value: await flow.current.deliver(pane, itemPrompt(item, data.command), bound.thread, auth) }), chatUnsent)
      } catch (failure) {
        if (failure instanceof ClaimRefused) return { error: failure.message }
        throw failure
      }
      return { ok: true, item: item.ref, chat: paneTitle(pane), delivery, ...(delivery === 'unconfirmed' && { note: UNCONFIRMED_NOTE }) }
    },
    reminder_add: async ({ reminders: asked }) => addReminders(live.current.api, asked),
    reminder_list: async () => listReminders(live.current.api),
    hold_note: args => holdNotes(live.current.api, args).finally(() => void held.current()),
    read_notes: args => readNotes(live.current.api, args),
    drop_notes: args => dropNotes(live.current.api, args).finally(() => void held.current()),
    make_prompt: args => startDraft(makePrompt, args),
    edit_prompt: args => startDraft(editPrompt, args),
    send_prompt: args => sendPrompt(live.current.api, args).finally(() => void held.current()),
    close_draft: args => closeDraft(live.current.api, args).finally(() => void held.current()),
    close_chats: async ({ targets }) => closeChats(live.current.api, live.current.agents, targets, paneTitle),
    think_start: args => thinkStart(live.current.api, args, watchThink),
    think_say: args => thinkSay(live.current.api, args, watchThink),
    think_close: args => thinkClose(live.current.api, args),
    think_read: args => thinkRead(live.current.api, args),
  })
  function watchThink(id: string, from?: number) { thinkWatches.current?.start(id, from) }
  function startDraft(tool: typeof makePrompt, args: Record<string, unknown>) {
    const watches = draftWatches.current
    return tool(live.current.api, args, id => {
      if (watches === draftWatches.current) watches?.start(id)
    }).finally(() => void held.current())
  }
  function showChatPane(pane: Pane | undefined, wanted: string) {
    if (!pane) return { error: `No chat called ${wanted}.` }
    const error = live.current.onShowPane(pane.id)
    if (error !== null) return { error }
    setTargetId(pane.id)
    flow.current.shown()
    return { ok: true, chat: paneTitle(pane) }
  }
  function showSessionPane(session: Session) {
    const opened = live.current.onShowSession(session.id)
    if ('error' in opened) return opened
    const pane = live.current.panes.find(pane => pane.id === opened.pane)
    if (!pane) return { error: 'That chat is gone.' }
    if (pane.agent !== 'shell') setTargetId(pane.id)
    flow.current.shown()
    return { ok: true, session: session.name, chat: paneTitle(pane) }
  }
  /** The open backlog items, in list order. */
  async function openItems() {
    const data = await live.current.api<{ text: string }>(BACKLOG_PATH)
    return parseBacklog(data.text).filter((row): row is Item => row.kind === 'item' && !row.done)
  }
  // Start: the Friday agent when its worker runs, else the phrase loop. Then a short briefing.
  useEffect(() => {
    const { release: releaseReadAloud, ready: readAloudReady } = holdReadAloud()
    let gone = false
    const watches = createDraftWatch(live.current.api, (text, show) => {
      if (show) setShownDraft(show)
      else void held.current()
      if (agent.current) agent.current.say(text)
      else flow.current.announce(ASSISTANT, text)
    })
    draftWatches.current = watches
    // A thinking chat reply is the active planning work: it speaks after answers to Mak, before other news.
    const thinks = createThinkWatch(live.current.api, text => {
      if (agent.current) agent.current.say(text, 'plan')
      else flow.current.announce(ASSISTANT, text)
    })
    thinkWatches.current = thinks
    const stopDraftWatches = () => {
      draftWatches.current = null
      watches.clear()
      thinkWatches.current = null
      thinks.clear()
    }
    window.addEventListener('pagehide', stopDraftWatches)
    const blocked = (failure: unknown) => failure instanceof DOMException && failure.name === 'NotAllowedError'
    const classic = () => {
      const engine = new LiveVoice({
      onPhrase: audio => { talking.current = false; void flow.current.phrase(audio) },
      onSpeech: () => { talking.current = true; speechApproval.current = live.current.agents },
      onBargeIn: () => { engine.stopSpeaking(); flow.current.listen() },
      })
      voice.current = engine
      engine.open().then(() => { if (!gone) void flow.current.brief() }, failure => {
        if (gone) return
        setProblem(blocked(failure) ? 'The microphone is blocked. Allow it in the browser, then start Live mode again.' : errorText(failure))
        go('idle')
      })
    }
    void agentReady().then(async ready => {
      const readAloud = await readAloudReady
      if (gone) return
      if (readAloud !== 'quiet') {
        releaseReadAloud()
        setProblem(readAloud === 'busy'
          ? 'Another Tether tab is still playing audio. Stop it there, then press Start again.'
          : 'Live could not check for audio in other Tether tabs. Press Start again.')
        setStopped(true)
        go('idle')
        return
      }
      if (!ready.ok) {
        if (ready.error) {
          setProblem(`${ready.error} Using the basic voice instead.`)
          reportVoice({ kind: 'friday', event: 'start-failed', detail: ready.error })
        }
        classic()
        return
      }
      const friday = new FridayAgent({
        tools: tools.current,
        onTurn: turn => {
          if (turn === 'listening') flow.current.listen()
          else go(turn)
        },
        onUserText: (text, final) => { if (final) { lines.current.said(text); setProblem('') } },
        onBotText: (text, fresh) => lines.current.reply({ who: ASSISTANT, text }, fresh),
        onMetrics: metrics => console.debug('Friday turn', metrics),
        onVoice: kind => { if (!gone) setVoiceKind(kind) },
        onShowDraft: ({ id, rev }, onShown) => {
          if (!gone && agent.current === friday) setShownDraft({ id, rev, onShown })
        },
        onThinking: next => { if (!gone && agent.current === friday) setThinking(next) },
        onThinkWatch: (id, n) => { if (!gone && agent.current === friday) watchThink(id, n) },
        onApprovalBinding: () => {
          if (!gone && agent.current === friday && live.current.chatFacts) friday.state(live.current.chatFacts)
        },
        onClosed: reason => {
          reportVoice({ kind: 'friday', event: 'closed', detail: String(reason) })
          if (gone || agent.current !== friday) return
          agent.current = null
          setAgentOn(false)
          setThinking(null)
          friday.close('transport')
          setProblem(`${reason} Using the basic voice instead.`)
          classic()
        },
        onWarning: reason => reportVoice({ kind: 'friday', event: 'warning', detail: String(reason) }),
      })
      agent.current = friday
      setAgentOn(true)
      try {
        await friday.open()
        if (gone) return
        // No spoken briefing: Friday has the chat state and answers when asked.
        if (live.current.chatFacts) friday.state(live.current.chatFacts)
        go('listening')
        // Mak, design Q10: ask once to close a thinking chat left open; otherwise it closes after 7 quiet days.
        void askToClose(live.current.api).then(open => {
          if (open && !gone && agent.current === friday) friday.say(`Your thinking chat about ${open.title} is still open. Should I close the thinking chat?`, 'plan')
        })
      } catch (failure) {
        reportVoice({ kind: 'friday', event: 'start-failed', detail: errorText(failure) })
        if (gone || agent.current !== friday) return
        agent.current = null
        setAgentOn(false)
        friday.close('start-failed')
        if (blocked(failure)) { setProblem('The microphone is blocked. Allow it in the browser, then start Live mode again.'); go('idle'); return }
        console.error('Friday could not start', failure)
        setProblem(failure instanceof FridayRefused
          ? `${failure.message} Using the basic voice instead.`
          : `Friday could not start: ${errorText(failure)} Using the basic voice instead.`)
        classic()
      }
    })
    return () => {
      gone = true
      window.removeEventListener('pagehide', stopDraftWatches)
      stopDraftWatches()
      agent.current?.close('ended'); agent.current = null; voice.current?.close(); voice.current = null
      releaseReadAloud()
    }
  }, [attempt])

  // Keep the screen on. The browser drops the lock when the page hides, so ask again when it shows.
  useEffect(() => {
    let lock: WakeLockSentinel | null = null
    let gone = false
    const ask = () => {
      if (gone || document.visibilityState !== 'visible' || !('wakeLock' in navigator)) return
      navigator.wakeLock.request('screen').then(sentinel => {
        if (gone) { void sentinel.release(); return }
        lock = sentinel
        setAwake(true)
        sentinel.addEventListener('release', () => setAwake(false))
      }, () => setAwake(false))
    }
    ask()
    document.addEventListener('visibilitychange', ask)
    return () => { gone = true; document.removeEventListener('visibilitychange', ask); void lock?.release() }
  }, [])

  // New approvals on any chat: say them once.
  useEffect(() => {
    for (const pane of asking) {
      const item = approvalOf(pane)!
      const id = item.text_id ?? item.id!
      if (announced.current.has(id)) continue
      announced.current.add(id)
      if (phaseNow.current === 'starting') continue  // the briefing covers it
      if (agent.current) flow.current.announce(paneTitle(pane), shortText(item.text, 200), { id, kind: 'approval', priority: 'now' })
      else flow.current.announce(ASSISTANT, `${paneTitle(pane)} needs your OK: ${shortText(item.text, 140)} Say approve or deny.`)
    }
  })

  // Watch each chat we sent to. When it stops working with a new reply, say a short version of it.
  useEffect(() => {
    if (!watching) return
    const timer = window.setInterval(() => {
      for (const [id, watch] of watches.current) {
        void api<ChatData>(`chat?session=${encodeURIComponent(id)}&limit=6`).then(async data => {
          if (!watches.current.has(id)) return
          const message = lastReply(data)
          const done = (!data.busy || data.backgroundWait === true) && !shownWorking(data) && Date.now() - watch.since > 1500
          if (Date.now() - watch.since > 15 * 60000) { watches.current.delete(id); setWatching(watches.current.size); return }
          if (!done || !message || message.id === watch.lastId || data.approval) return
          watches.current.delete(id)
          setWatching(watches.current.size)
          // Friday's own brain shortens the reply; the old loop asks the server for a summary.
          if (agent.current) { flow.current.announce(watch.name, shortText(message.text, 600), { id: message.id, kind: 'done', priority: 'idle' }); return }
          const result = await api<{ summary: string }>('live/summary', { text: message.text, pane: watch.name }).catch(() => null)
          const summary = result?.summary || sentences(message.text).slice(0, 2).join(' ')
          flow.current.announce(watch.name, summary)
        }, () => undefined)
      }
    }, 2500)
    return () => window.clearInterval(timer)
  }, [api, watching])

  // The voice shape, the window's glow and the lit pill all follow the voice level. Colors follow the Settings scheme.
  useEffect(() => {
    const element = canvas.current
    const context = element?.getContext('2d')
    if (!element || !context) return
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches
    const probe = document.createElement('canvas').getContext('2d')!
    const rgb = (token: string, fallback: string) => {
      probe.fillStyle = fallback
      probe.fillStyle = getComputedStyle(element).getPropertyValue(token).trim() || fallback
      const value = probe.fillStyle
      const hex = value.startsWith('#') ? parseInt(value.slice(1), 16) : 0
      return value.startsWith('#') ? [hex >> 16 & 255, hex >> 8 & 255, hex & 255] : (value.match(/\d+/g) ?? ['200', '100', '66']).slice(0, 3).map(Number)
    }
    // The agent's color: the accent's hue turned half way round, a little lighter, so it reads on both themes.
    const opposite = ([r, g, b]: number[]) => {
      const max = Math.max(r, g, b) / 255, min = Math.min(r, g, b) / 255, light = (max + min) / 2, delta = max - min
      const sat = delta ? delta / (1 - Math.abs(2 * light - 1)) : 0
      let hue = !delta ? 0 : max === r / 255 ? ((g - b) / 255 / delta) % 6 : max === g / 255 ? (b - r) / 255 / delta + 2 : (r - g) / 255 / delta + 4
      hue = (hue * 60 + 360 + 180) % 360
      const l = Math.min(0.68, Math.max(0.5, light)), s2 = Math.max(0.35, Math.min(0.55, sat))
      const c = (1 - Math.abs(2 * l - 1)) * s2, x = c * (1 - Math.abs((hue / 60) % 2 - 1)), m = l - c / 2
      const [r1, g1, b1] = hue < 60 ? [c, x, 0] : hue < 120 ? [x, c, 0] : hue < 180 ? [0, c, x] : hue < 240 ? [0, x, c] : hue < 300 ? [x, 0, c] : [c, 0, x]
      return [r1, g1, b1].map(v => Math.round((v + m) * 255))
    }
    let width = 0, height = 0, smooth = 0, frame = 0
    let aurora: HTMLElement | null = null
    // Layout size, not getBoundingClientRect: that shrinks with the open animation's scale, and a resize observer does not fire again when it ends.
    const size = () => { const ratio = Math.min(devicePixelRatio || 1, 3); width = element.width = Math.round(element.clientWidth * ratio); height = element.height = Math.round(element.clientHeight * ratio) }
    // The orb changes size when words appear. Resize in the draw loop: a resize here would blank the canvas until the next frame.
    let stale = false
    const observer = new ResizeObserver(() => { stale = true })
    observer.observe(element)
    size()
    const color = { you: [0, 0, 0], agent: [0, 0, 0], ask: [0, 0, 0], light: true }
    const read = () => {
      color.you = rgb('--accent', '#c96442'); color.agent = opposite(color.you); color.ask = rgb('--attention', '#e8a33d')
      element.closest<HTMLElement>('.live')?.style.setProperty('--live-agent', `rgb(${color.agent.join(',')})`)
      const [r, g, b] = rgb('--bg', '#ffffff'); color.light = (r * 0.299 + g * 0.587 + b * 0.114) > 140
      const shell = element.closest<HTMLElement>('.live')
      if (shell) shell.dataset.tone = color.light ? 'light' : 'dark'
    }
    read()
    const scheme = new MutationObserver(read)
    scheme.observe(document.documentElement, { attributes: true, attributeFilter: ['style', 'data-theme', 'class'] })
    const current = [...color.you], second = [...color.agent]
    const mix = (from: number[], to: number[], k: number) => from.map((v, i) => Math.round(v + (to[i] - v) * k))
    const rgba = (c: number[], alpha: number) => `rgba(${c.join(',')},${alpha})`
    const glowSpot = (x: number, y: number, r: number, tint: number[], alpha: number) => {
      const fill = context.createRadialGradient(x, y, 0, x, y, r)
      fill.addColorStop(0, rgba(tint, alpha))
      fill.addColorStop(1, rgba(tint, 0))
      context.fillStyle = fill
      context.fillRect(x - r, y - r, r * 2, r * 2)
    }
    /** A solid sphere with a clean edge. Inside it, soft lights drift; only gradients, so no layer shows an edge. */
    const sphere = (cx: number, cy: number, r: number, t: number, amp: number, tint: number[], other: number[]) => {
      context.beginPath()
      for (let i = 0; i <= 120; i++) {
        const a = i / 120 * Math.PI * 2
        const d = 1 + amp * (Math.sin(a * 2 + t * 0.9) * 0.6 + Math.sin(a * 3 - t * 1.2 + 1.7) * 0.4)
        const x = cx + Math.cos(a) * r * d, y = cy + Math.sin(a) * r * d
        if (i) context.lineTo(x, y); else context.moveTo(x, y)
      }
      context.closePath()
      // A dark accent (light themes) would read as a heavy ball, so lift it first.
      const base = color.light ? mix(tint, [255, 255, 255], 0.22) : tint
      const body = context.createRadialGradient(cx - r * 0.25, cy - r * 0.35, 0, cx, cy, r * 1.05)
      body.addColorStop(0, rgba(mix(base, [255, 255, 255], 0.3), 1))
      body.addColorStop(0.6, rgba(base, 1))
      body.addColorStop(1, rgba(mix(base, [0, 0, 0], 0.16), 1))
      context.fillStyle = body
      context.fill()
      context.save()
      context.clip()
      glowSpot(cx + Math.cos(t * 0.6) * r * 0.5, cy + Math.sin(t * 0.8) * r * 0.3 + r * 0.4, r * 0.9, mix(other, base, 0.45), color.light ? 0.3 : 0.5)
      glowSpot(cx - Math.sin(t * 0.5) * r * 0.5, cy + Math.cos(t * 0.7) * r * 0.2 - r * 0.2, r * 0.85, mix(base, [255, 255, 255], 0.55), 0.3)
      context.restore()
    }
    const draw = (now: number) => {
      frame = requestAnimationFrame(draw)
      const t = now / 1000
      const state = phaseNow.current
      const level = audioLevel(agent.current?.level() ?? voice.current?.level() ?? 0)
      let wanted = 0.06
      if (state === 'listening') wanted = Math.max(0.12, level)
      else if (state === 'speaking') wanted = Math.max(0.15, level)
      else if (state === 'converting' || state === 'thinking' || state === 'sending') wanted = 0.22
      else if (state === 'paused') wanted = 0.02
      if (state === 'listening' && watches.current.size) wanted = Math.max(wanted, 0.1 + 0.04 * Math.sin(t * 2))
      smooth += (wanted - smooth) * (reduced ? 1 : 0.18)
      if (!Number.isFinite(smooth)) smooth = 0
      // Set the light's own transform: a CSS variable on an ancestor would restyle the whole Live screen each frame.
      aurora ??= element.closest('.live')?.querySelector<HTMLElement>('.live-aurora') ?? null
      // A slow breath keeps the light alive in silence. It stays still for reduced motion.
      const glow = reduced ? 0.25 : Math.min(0.6, smooth) + 0.025 * Math.sin(t * 1.6)
      const dim = state === 'paused' || state === 'idle' || state === 'starting'
      if (aurora) {
        aurora.style.transform = `scaleY(${(0.76 + glow * 0.8).toFixed(3)})`
        aurora.style.opacity = dim ? '0.35' : Math.min(1, 0.72 + glow * 0.6).toFixed(3)
      }
      if (lit.current) {
        lit.current.style.transform = `scaleY(${(0.9 + glow * 0.4).toFixed(3)})`
        lit.current.style.opacity = dim ? '0.4' : '1'
      }
      if (stale) { stale = false; size() }
      // The bubble hides the canvas. With no size there is nothing to draw, and a negative radius would throw.
      if (!width || !height) return
      const [first, next] = state === 'speaking' ? [color.agent, color.you] : live.current.approval ? [color.ask, color.you] : [color.you, color.agent]
      for (let i = 0; i < 3; i++) { current[i] += (first[i] - current[i]) * 0.06; second[i] += (next[i] - second[i]) * 0.06 }
      context.clearRect(0, 0, width, height)
      // Everything must end inside the canvas: a gradient cut by the edge shows as a hard square.
      // Largest reach: 0.5 × 1.25 (level) × 1.08 (wobble) ≈ 0.68 of the half width; the halo stops at the edge.
      const cx = width / 2, cy = height / 2, half = Math.min(width, height) / 2
      const tt = reduced ? 0 : t * (state === 'converting' ? 2.6 : state === 'paused' ? 0.4 : 1)
      const r = half * 0.5 * (1 + (reduced ? 0 : Math.min(1, smooth) * 0.25))
      const amp = reduced ? 0.01 : 0.012 + Math.min(1, smooth) * 0.04
      const one = current.map(Math.round), two = second.map(Math.round)
      const reach = Math.min(r * 2, half)
      const halo = context.createRadialGradient(cx, cy, r * 0.8, cx, cy, reach)
      halo.addColorStop(0, rgba(one, 0.2 + smooth * 0.3))
      halo.addColorStop(1, rgba(one, 0))
      context.fillStyle = halo
      context.beginPath(); context.arc(cx, cy, reach, 0, Math.PI * 2); context.fill()
      sphere(cx, cy, r, tt, amp, one, two)
      if ((state === 'converting' || state === 'thinking' || state === 'sending') && !reduced) {
        context.lineWidth = Math.max(2, width / 180)
        context.strokeStyle = rgba(one, 0.8)
        context.lineCap = 'round'
        context.beginPath(); context.arc(cx, cy, Math.min(r * 1.3, half - context.lineWidth), t * 4, t * 4 + 1.1); context.stroke()
      }
    }
    frame = requestAnimationFrame(draw)
    return () => { cancelAnimationFrame(frame); observer.disconnect(); scheme.disconnect() }
  }, [])

  function talk() {
    if (stopped) { setStopped(false); setProblem(''); go('starting'); setAttempt(count => count + 1); return }
    if (agent.current) {  // Friday hears all the time: this only stops its reply. The mic button mutes.
      if (phase === 'speaking' || phase === 'thinking') agent.current.interrupt('tap', phase)
      // A tap while Friday thinks drops the answer it was about to give, so say so.
      if (phase === 'thinking') showReply({ who: ASSISTANT, text: 'Stopped. Say it again.' })
      return
    }
    const engine = voice.current
    if (!engine || phase === 'starting') return
    if (phase === 'speaking') { engine.stopSpeaking(); flow.current.listen(); return }
    if (phase === 'listening') { engine.finishListening(); return }
    if (phase === 'paused') { togglePause(); return }
    if (phase === 'idle') flow.current.listen(true)
  }
  /** Pause: the mic stops; Friday still reads replies and approvals. Resume: listen again. */
  function togglePause() {
    const friday = agent.current
    if (friday) { friday.muted = !muted; setMuted(friday.muted); go(friday.muted ? 'paused' : 'listening'); return }
    const engine = voice.current
    if (!engine) return
    engine.muted = !muted
    setMuted(engine.muted)
    if (engine.muted) { engine.cancelListening(); if (phaseNow.current === 'listening') go('paused') }
    else if (phaseNow.current === 'paused' || phaseNow.current === 'idle') flow.current.listen(true)
  }
  // The hint names only the buttons the card shows: a card with no button says to answer in the tab.
  const approvalYes = approval && yesOption(approval), approvalNo = approval && noOption(approval)
  const approvalHint = !approval ? '' : !approvalYes && !approvalNo ? 'Answer it in the tab.'
    : approval.showWhole && approvalYes ? 'Read the whole request, then tap.'
    : approvalYes && approvalNo ? 'Say approve or deny, or tap.' : approvalNo ? 'Say deny, or tap.' : 'Say approve, or tap.'
  const liveApprovalKey = approval && approvalPane
    ? `${approvalPane.id}:${approvalPane.thread ?? ''}:${approvalPane.holdEpoch ?? ''}:${approval.id}`
    : ''
  const livePressId = (yes: boolean) => `live:${liveApprovalKey}:${yes ? 'approve' : 'deny'}`
  function beginApprovalPress(yes: boolean, target: EventTarget) {
    if (!approval || !approvalPane || !liveApprovalKey) return
    const option = yes ? approvalYes : approvalNo
    if (!option) return
    beginAnswerPress(target, livePressId(yes), { pane: approvalPane, approval, option, yes })
  }
  function clearApprovalPress(target: EventTarget) {
    clearAnswerPress(target)
  }
  function tapApproval(yes: boolean) {
    const taken = takeAnswerPress<{ pane: Pane; approval: Approval; option: Choice; yes: boolean }>(livePressId(yes))
    if (!taken.ok) return
    if (taken.payload) {
      const { pane: targetPane, approval: targetApproval, option, yes: approved } = taken.payload
      voice.current?.stopSpeaking()
      void flow.current.choose(targetPane, targetApproval, option, approved ? 'Approved.' : 'Denied.')
      return
    }
    if (!approval || !approvalPane) return
    const option = yes ? approvalYes : approvalNo
    if (!option) return
    voice.current?.stopSpeaking()
    void flow.current.choose(approvalPane, approval, option, yes ? 'Approved.' : 'Denied.')
  }

  function submitTyped(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const text = typed.trim()
    if (!text || stopped || phase === 'starting') return
    setTyped('')
    setProblem('')
    showSaid(text)
    if (agent.current) {
      agent.current.sendText(text)
      return
    }
    voice.current?.stopSpeaking()
    void flow.current.act(text, live.current.agents)
  }

  // Space talks. Esc steps down: full screen to window, window to bubble. Only End stops the call.
  // Outside full screen Tether stays usable, so the keys work only while focus is inside Friday.
  useEffect(() => {
    const key = (event: KeyboardEvent) => {
      const target = event.target as Element
      if (mode !== 'full' && !root.current?.contains(target)) return
      // A dialog over Live (the Friday page) owns its keys: Esc closes it, not the Live window behind it.
      // Also when focus fell to the body (a poll removed the focused control): any open dialog outside Live wins.
      if ([...document.querySelectorAll('dialog[open]')].some(dialog => !root.current?.contains(dialog))) return
      if (event.key === 'Escape') { event.preventDefault(); if (menu) setMenu(false); else if (mode === 'full') setMode('window'); else if (mode === 'window') shrink(true) }
      else if (event.key === ' ' && mode !== 'bubble' && !target.closest('input, textarea, button, [role="menu"]')) { event.preventDefault(); talkButton.current?.click() }
    }
    window.addEventListener('keydown', key)
    return () => window.removeEventListener('keydown', key)
  }, [menu, mode, setMode])
  // The rail button or the command menu asks again while the call runs: bring the window back.
  // The bubble button goes away when the window opens: move focus into the window, not to the page.
  const lastMode = useRef(mode)
  useEffect(() => { if (lastMode.current === 'bubble' && mode !== 'bubble') root.current?.focus(); lastMode.current = mode }, [mode])
  // Back shrinks Friday to its bubble, like a call app. Only End stops the call.
  useBackStep(mode !== 'bubble', () => shrink())
  // After Friday shows a chat, the window steps aside so the chat is in view. The call stays on.
  // A phone window covers most of the screen, so it folds to the bubble; a desktop full screen steps down to a window.
  useLayoutEffect(() => {
    flow.current.shown = () => {
      if (window.innerWidth < 600) shrink()  // the phone breakpoint of firstRect
      else if (mode === 'full') setMode('window')
    }
  })
  const revealed = useRef(reveal)
  useEffect(() => { if (reveal !== revealed.current) { revealed.current = reveal; if (mode === 'bubble') setMode('window') } }, [reveal, mode, setMode])
  useEffect(() => { talkButton.current?.focus() }, [])

  const working = agents.filter(shownWorking).length
  const status = stopped ? 'Not started' : STATUS[phase]
  const talkLabel = stopped ? 'Start again' : agentOn ? 'Interrupt' : phase === 'speaking' ? 'Interrupt' : phase === 'listening' ? 'Send now' : phase === 'paused' ? 'Resume' : 'Talk'
  const picker = agents.map(pane => <button key={pane.id} type="button" role="menuitemradio" aria-checked={pane.id === resolvedId} className="live-pane" data-state={approvalOf(pane) ? 'asking' : shownWorking(pane) ? 'working' : 'idle'} onClick={() => { setTargetId(pane.id); setMenu(false) }}>
    <i aria-hidden="true" /><span><b>{paneTitle(pane)}</b><small>{agentNames[pane.agent]}{approvalOf(pane) ? ' · needs your OK' : shownWorking(pane) ? ' · working' : ''}</small></span><Check size={15} className="live-check" aria-hidden="true" />
  </button>)

  const asks = !!(approval && approvalPane)
  const interruptable = phase === 'speaking' || phase === 'thinking'
  const voiceInfo = voiceKind === 'kokoro' ? 'Voice: this device' : voiceKind === 'system' ? 'Voice: device basic' : 'Voice: server'
  const bubbleLabel = `Open ${ASSISTANT}: ${status}${asks ? ', a chat needs your OK' : ''}`
  return <div ref={el => { root.current = el; attachWindow(el) }} className={`live live-${mode}${moving ? ' moving' : ''}`} style={mode === 'window' ? windowStyle : mode === 'bubble' ? bubbleStyle : undefined}
    tabIndex={-1} role="dialog" aria-modal={mode === 'full'} aria-label={`${ASSISTANT} Live mode`} data-phase={phase} data-asking={asks}>
    {mode === 'bubble' && <button ref={bubbleButton} type="button" className="live-bubble-hit" aria-label={bubbleLabel} title={bubbleLabel} {...bubbleHandlers}><i ref={lit} className="live-lit" aria-hidden="true" /></button>}
    {mode === 'window' && EDGES.map(edge => <span key={edge} className={`live-edge live-edge-${edge}`} aria-hidden="true" {...resize(edge)} />)}
    {mode === 'window' && <button type="button" className="live-grip-resize" aria-label="Resize Friday window. Use the arrow keys." title="Drag to resize" {...resize('se')} />}
    <aside className="live-rail" aria-label="Commands go to">
      <h2>Commands go to</h2>
      <div role="menu" aria-label="Send voice commands to">{picker}</div>
      <p className="live-note">{agentOn ? 'Just talk. Friday sends your requests to the chats, answers questions, and tells you when a chat finishes or needs you.' : 'Just talk: each pause sends what you said. Say “switch to” and a chat name to change it, or “what\'s running” for a briefing.'}</p>
    </aside>
    <section className="live-stage" inert={mode === 'bubble'} {...(mode === 'window' ? { onPointerDown: move.onPointerDown, onPointerMove: move.onPointerMove, onPointerUp: move.onPointerUp, onPointerCancel: move.onPointerCancel } : {})}>
      <div className="live-aurora" aria-hidden="true" />
      <header className="live-top">
        {mode === 'window' && <button type="button" className="live-icon live-grip" data-float-grip aria-label="Move Friday window. Use the arrow keys." title="Drag to move" onKeyDown={move.onKeyDown}><GripHorizontal size={16} aria-hidden="true" /></button>}
        <span className="live-target-wrap">
          <button type="button" className="live-target" aria-haspopup="menu" aria-expanded={menu} aria-label={target ? `Choose chat: ${name(target)}` : 'Choose chat'} onClick={() => setMenu(open => !open)}>
            {target ? <><b>{paneTitle(target)}</b><span>{agentNames[target.agent]}</span></> : <b>{chatsLoading ? 'Loading chats…' : 'No chat'}</b>}<ChevronDown size={15} aria-hidden="true" />
          </button>
          {menu && <div className="live-popover" role="menu" aria-label="Send voice commands to"><h3>Commands go to</h3>{picker.length ? picker : <p className="live-note">No agent chats are open.</p>}</div>}
        </span>
        <span className="live-info" title={awake ? 'The screen stays on while Live mode runs.' : 'This browser can turn the screen off.'}>{awake ? 'Screen on' : 'Screen may sleep'}</span>
        {agentOn && <span className="live-info" title={voiceKind ? 'This device speaks Friday’s replies, so a busy server cannot break the voice.' : 'The server speaks Friday’s replies.'}>{voiceInfo}</span>}
        <span className="live-window-buttons">
          {onPage && <button type="button" className="live-icon" aria-label={`Open the ${ASSISTANT} page`} title={`${ASSISTANT} page: thinking chats in full, held notes`} onClick={onPage}><BookOpenText size={17} aria-hidden="true" /></button>}
          <button type="button" className="live-icon" aria-label="Shrink Friday to a bubble" title="Shrink to a bubble (Esc). The call stays on." onClick={() => shrink()}><Minus size={18} aria-hidden="true" /></button>
          {mode === 'full'
            ? <button type="button" className="live-icon" aria-label="Show Friday in a window" title="Window" onClick={() => setMode('window')}><Minimize2 size={16} aria-hidden="true" /></button>
            : <button type="button" className="live-icon" aria-label="Show Friday full screen" title="Full screen" onClick={() => setMode('full')}><Maximize2 size={16} aria-hidden="true" /></button>}
        </span>
      </header>

      <div className="live-center">
        <div className="live-orb">
          <canvas ref={canvas} aria-hidden="true" onClick={talk} />
        </div>
        <div className="live-status" aria-live="polite" title={`${awake ? 'Screen on' : 'Screen may sleep'}${agentOn ? ` · ${voiceInfo}` : ''}`}>{status}{working ? <span> · {working} working</span> : null}</div>
        {thinking && <LiveRelay thinking={thinking} onPage={onPage} />}
        <HeldNotes api={api} topics={notes.topics} read={notes.read} sent={notes.sent} refresh={notes.refresh} onEmpty={focusControls} show={shownDraft} />
        <div ref={words} className="live-words" data-no-drag tabIndex={past.length ? 0 : undefined} role={past.length ? 'region' : undefined} aria-label={past.length ? 'Conversation' : undefined} onScroll={onWordsScroll} onWheel={stopJump} onTouchStart={stopJump} onKeyDown={stopJump}>
          {past.length > 0 && <ol className="live-past" aria-label="Earlier in this call">
            {past.map(line => <li key={line.id} data-you={line.you}><span className="live-who">{line.you ? 'You' : line.who}</span>{line.text}</li>)}
          </ol>}
          <div className="live-now" aria-live="polite">
            {said && <p className="live-said" data-small={!!reply.text}>{said}</p>}
            {reply.text && <p className="live-reply" data-long={reply.text.length > 110}>{reply.who !== ASSISTANT && <span className="live-who">{reply.who}</span>}{reply.text}</p>}
            {problem && <p className="live-problem" role="alert">{problem}</p>}
          </div>
        </div>
        {behind && <button type="button" className="live-latest" data-no-drag onClick={toLatest}><ArrowDown size={14} aria-hidden="true" />Latest</button>}
      </div>

      {approval && approvalPane && <div key={liveApprovalKey} className="live-approval" data-no-drag role="group" aria-label={`${paneTitle(approvalPane)} needs your OK`}>
        <h4>Needs your OK <span>{name(approvalPane)}</span></h4>
        {approval.showWhole ? <p className="live-whole">{approval.text}</p> : <p>{shortText(approval.text, 220)}</p>}
        {/* Small windows hide the hint beside buttons; a card with no button keeps it: it is the only direction. */}
        <small data-only={!approvalYes && !approvalNo || undefined}>{approvalHint}</small>
        {(approvalYes || approvalNo) && <div key={liveApprovalKey} className="live-row">
          {approvalNo && <button key={`${liveApprovalKey}:deny:${approvalNo.id}`} type="button" className="live-deny"
            onPointerDown={event => beginApprovalPress(false, event.currentTarget)}
            onPointerCancel={event => clearApprovalPress(event.currentTarget)}
            onBlur={event => clearApprovalPress(event.currentTarget)}
            onKeyDown={event => { if ((event.key === ' ' || event.key === 'Enter') && !event.repeat) beginApprovalPress(false, event.currentTarget) }}
            onClick={() => tapApproval(false)}>Deny</button>}
          {approvalYes && <button key={`${liveApprovalKey}:approve:${approvalYes.id}`} type="button" className="live-approve"
            onPointerDown={event => beginApprovalPress(true, event.currentTarget)}
            onPointerCancel={event => clearApprovalPress(event.currentTarget)}
            onBlur={event => clearApprovalPress(event.currentTarget)}
            onKeyDown={event => { if ((event.key === ' ' || event.key === 'Enter') && !event.repeat) beginApprovalPress(true, event.currentTarget) }}
            onClick={() => tapApproval(true)}>Approve</button>}
        </div>}
      </div>}

      <div className="live-footer">
        <form className="live-type" data-no-drag onSubmit={submitTyped}>
          <label className="sr-only" htmlFor="live-type-input">Type a message to {ASSISTANT}</label>
          <input
            id="live-type-input"
            type="text"
            className="live-type-input"
            value={typed}
            onChange={event => setTyped(event.target.value)}
            onKeyDown={event => {
              if (event.key === 'Escape') {
                event.stopPropagation()
                if (typed) setTyped('')
                else event.currentTarget.blur()
              }
            }}
            placeholder={`Type to ${ASSISTANT}…`}
            autoComplete="off"
            disabled={stopped || phase === 'starting'}
          />
          <button
            type="submit"
            className="live-type-send"
            aria-label={`Send typed message to ${ASSISTANT}`}
            disabled={!typed.trim() || stopped || phase === 'starting'}
          >
            <ArrowUp size={16} aria-hidden="true" />
          </button>
        </form>
        <div className="live-controls">
          <div className="live-ctl"><button type="button" className="live-round" aria-pressed={muted} aria-label={agentOn ? 'Mute microphone' : muted ? 'Resume listening' : 'Pause listening'} onClick={togglePause} disabled={phase === 'starting' || stopped}>{muted ? <MicOff size={22} aria-hidden="true" /> : <Mic size={22} aria-hidden="true" />}</button><span>{agentOn ? (muted ? 'Unmute' : 'Mute') : muted ? 'Paused' : 'Pause'}</span></div>
          <div className="live-ctl live-talk"><button ref={talkButton} type="button" className="live-pill" aria-label={talkLabel} onClick={talk} disabled={agentOn ? !interruptable : phase === 'starting'}>
            {mode !== 'bubble' && <i ref={lit} className="live-lit" aria-hidden="true" />}
            {phase === 'speaking' || (agentOn && interruptable) ? <Square size={20} fill="currentColor" aria-hidden="true" /> : agentOn ? null : phase === 'listening' ? <ArrowUp size={24} aria-hidden="true" /> : phase === 'paused' ? <Mic size={22} aria-hidden="true" /> : <AudioLines size={24} aria-hidden="true" />}
          </button><span>{talkLabel} <kbd>Space</kbd></span></div>
          <div className="live-ctl live-end"><button type="button" className="live-round" aria-label="End Live mode" onClick={onClose}><PhoneOff size={22} aria-hidden="true" /></button><span>End</span></div>
        </div>
      </div>
    </section>
  </div>
}
