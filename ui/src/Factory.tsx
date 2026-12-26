// Tether Command Center & Immersive Factory Floor.
// - Full-bleed night-shift dark (#0c1015) whenever Floor is active (zero patchwork light frame).
// - Tether native Dark/Light on Queue, Goals, and Task (toggleable locally in View Options).
// - Single calm top header (Project selector, live counts, Queue/Floor/Goals/Task, Filters, Sound, Fullscreen, More, Close)
//   + sleek scrollbar-free Call Strip + common bottom Friday & Command Bar.
// - Every internal overlay (Answer, Sound Studio, Command History, Handled for you, Legend) renders as a crisp framed
//   card over a translucent blurred scrim of the live Floor.

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { CSSProperties } from 'react'
import { createPortal } from 'react-dom'
import {
  ArrowRight, AudioLines, ChevronDown, ListFilter, Maximize2, MessageSquare,
  Mic, Minimize2, MoreVertical, OctagonX, Radio, RotateCw, Square, Trash2,
  Volume2, VolumeX, X,
} from 'lucide-react'
import { ApiError, errorText, NO_ANSWER, noResponse } from './api'
import type { Api, Approval, Choice, GroupInfo, Pane } from './api'
import { askAction } from './attention'
import { parseBacklog } from './backlogItems'
import type { Row } from './backlogItems'
import { BACKLOG_PATH } from './backlogNews'
import { useBackStep } from './backNav'
import {
  clearFactoryAiLabels,
  createFactoryBay,
  deleteFactoryBay,
  executeServerCommand,
  fetchCommandReceipt,
  fetchFactoryGoals,
  makeOpId,
  moveTaskToBay,
  recordCommandHistory,
  removeTaskBayOverride,
  renameFactoryBay,
  resetFactoryBayRename,
  routeServerCommand,
  suggestFactoryBayLabels,
} from './factoryApi'
import type {
  BayLabelInput,
  CommandRecordEntry,
  ExpectedTargetIdentity,
  FactoryAiLabel,
  FactoryCustomBay,
  FactoryGoalUndo,
  FactoryGoalsState,
  RecordChannel,
  RecordSource,
  RouteTarget,
} from './factoryApi'
import {
  DEFAULT_FILTERS,
  activeFilterCount,
  answerStatusQuery,
  buildCommandModel,
  findTaskByRef,
  parseFloorCommand,
} from './factoryFloorModel'
import type {
  AgentFilter,
  CommandLevel,
  DoneWindow,
  FloorFilters,
  FloorModel,
  FloorSession,
  FloorTask,
  StateFilter,
} from './factoryFloorModel'
import {
  computeBufferStep,
  flushBuffer,
  initialBufferState,
  isEditableTarget,
  modelFingerprint,
  resolveRowShortcut,
} from './factoryLiveBuffer'
import type { BufferState, RowShortcutAction } from './factoryLiveBuffer'
import { AnswerModal, HandledModal, HistoryModal, LegendModal, SoundStudioModal } from './FactoryModals'
import { buildFloor, clock, historyMoves, nearest } from './factoryModel'
import type { Direction, FactoryData, Phase } from './factoryModel'
import { loadSoundPrefs, playFactoryCue, saveSoundPrefs, unlockFactoryAudio } from './factorySound'
import type { AlertLogEntry, CueKind, SoundPrefs } from './factorySound'
import {
  applyFactoryHash,
  clearFactoryHash,
  onFactoryHashChange,
  readFactoryHash,
} from './factoryUrl'
import type { FactoryLocation } from './factoryUrl'
import { FloorView, GoalsView, QueueView, TaskView } from './FactoryViews'
import { useTitlebarGeometry } from './titlebar'
import {
  checkVoiceStorage,
  clearVoiceDraft,
  loadVoiceDraft,
  saveVoiceDraft,
  transcribeDraftBlob,
  voiceErrorCopy,
} from './factoryVoice'
import type { VoiceDraft } from './factoryVoice'
import { inboxItems } from './needs'
import { formatElapsed } from './paneState'
import { isAsleep } from './sleep'
import { answerError, captureAnswer, sendAnswer } from './useAnswers'
import { useDictation } from './useDictation'
import type { VoiceSource } from './useDictation'
import type { WorkBoard } from './work'
import { answerItem } from './work'
import { sendMessage } from './delivery'
import { fmtDate, sameDay, useTetherZone } from './zone'
import './Factory.css'

const FACTORY_MS = 5000
const BACKLOG_MS = 20000
const STALE_MS = 20000
const ANNOUNCE_MS = 15000
const HISTORY_KEY = 'tether-factory-history'
const RENAMES_KEY = 'tether-factory-bay-renames.v1'
const HISTORY_BATCH = 256
const PINCH_SPREAD_RATIO = 1.35
const PINCH_SQUEEZE_RATIO = 0.75
const PINCH_MIN_CHANGE = 40
const ARROWS: Record<string, Direction> = { ArrowUp: 'up', ArrowDown: 'down', ArrowLeft: 'left', ArrowRight: 'right' }
const ORDER: CommandLevel[] = ['queue', 'floor', 'goals', 'task']
const DELIVERY_UNKNOWN = 'Delivery unknown. Open the tab to check.'
const TAB_ASLEEP_MSG = 'Tab is asleep. Wake it first before sending.'
const ACTION_WRITE_CMD = /^(?:(?:mark\s+)?(?:handled|later)[.!]*|start\s+\S[\s\S]*|new\s+task\s*:\s*\S[\s\S]*)$/i
const MAX_LABEL_BAYS = 40
const MAX_LABEL_TASKS = 24

export interface FactoryProps {
  api: Api
  panes?: Pane[]
  panesLoaded?: boolean
  sessions?: FloorSession[]
  groups?: Record<string, GroupInfo[]>
  board?: WorkBoard
  onOpen: (pane: Pane) => void
  onRefresh?: () => void
  onOpenLive?: () => void
  onClose: () => void
}

type ModalKind =
  | null
  | { kind: 'answer'; taskId: string }
  | { kind: 'sound' }
  | { kind: 'history' }
  | { kind: 'handled' }
  | { kind: 'legend' }

interface InlineTurn {
  id: string
  who: 'you' | 'tether'
  time: string
  text: string
  taskId?: string
}

interface InputProvenance {
  channel: RecordChannel
  source?: RecordSource
}

interface PendingConfirm {
  task?: FloorTask
  body: string
  rawText: string
  readback?: string
  confirmToken?: string
  targetPane?: string
  targetName?: string
  targetThread?: string | null
  targetHoldEpoch?: string | number | null
  targetAskId?: string | null
  targetApprovalId?: string | null
  targetProject?: string
  routeKind?: string
  action?: 'handled' | 'later'
  focusedPane?: string | null
  candidates?: RouteTarget[]
  provenance: InputProvenance
}

interface GoalsStoreState {
  version: number
  renames: Record<string, string>
  moves: Record<string, string>
  custom_bays: Record<string, FactoryCustomBay>
  ai_labels: Record<string, FactoryAiLabel>
  synced: boolean
}

interface ToastItem {
  msg: string
  undoLabel?: string
  onUndo?: () => void
}

interface OfflineRecording {
  stream: MediaStream
  recorder: MediaRecorder
  chunks: Blob[]
  mimeType: string
  timer: ReturnType<typeof setInterval>
  cancelled: boolean
}

const reduced = () => typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches
const visible = () => typeof document === 'undefined' || document.visibilityState !== 'hidden'
const whenClock = (ms: number) => sameDay(ms, Date.now()) ? clock(ms) : `${fmtDate(ms, { day: 'numeric', month: 'short' })} ${clock(ms)}`
const agoCall = (ms: number, now: number) => {
  if (!ms) return ''
  const sec = Math.max(0, (now - ms) / 1000)
  return sec < 60 ? 'now' : formatElapsed(sec)
}
const clipText = (value: string, max: number) => (value.length > max ? value.slice(0, max) : value)

function initialListTheme(): 'dark' | 'light' {
  if (typeof document === 'undefined') return 'dark'
  const explicit = document.documentElement.dataset.theme
  if (explicit === 'light' || explicit === 'dark') return explicit
  if (typeof matchMedia === 'function' && matchMedia('(prefers-color-scheme: light)').matches) return 'light'
  return 'dark'
}

function loadRenames(): Record<string, string> {
  try {
    const raw = localStorage.getItem(RENAMES_KEY)
    const parsed = raw ? JSON.parse(raw) : {}
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed as Record<string, string> : {}
  } catch {
    return {}
  }
}

function persistRenames(renames: Record<string, string>) {
  try { localStorage.setItem(RENAMES_KEY, JSON.stringify(renames)) } catch { /* storage blocked */ }
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function extractGoalsState(raw: unknown): (FactoryGoalsState & { ai_labels: Record<string, FactoryAiLabel> }) | null {
  if (!isPlainObject(raw)) return null
  const candidate = isPlainObject(raw.state) ? raw.state : raw
  if (typeof candidate.version !== 'number' || !Number.isFinite(candidate.version)) return null
  if (!isPlainObject(candidate.renames) || !isPlainObject(candidate.moves) || !isPlainObject(candidate.custom_bays)) return null
  const renames: Record<string, string> = {}
  for (const [k, v] of Object.entries(candidate.renames)) {
    if (typeof v === 'string') renames[k] = v
  }
  const moves: Record<string, string> = {}
  for (const [k, v] of Object.entries(candidate.moves)) {
    if (typeof v === 'string') moves[k] = v
  }
  const custom_bays: Record<string, FactoryCustomBay> = {}
  for (const [k, v] of Object.entries(candidate.custom_bays)) {
    if (isPlainObject(v) && typeof v.name === 'string') {
      custom_bays[k] = { name: v.name, project: typeof v.project === 'string' ? v.project : 'all' }
    }
  }
  const ai_labels: Record<string, FactoryAiLabel> = {}
  if (isPlainObject(candidate.ai_labels)) {
    for (const [k, v] of Object.entries(candidate.ai_labels)) {
      if (isPlainObject(v) && typeof v.name === 'string' && typeof v.summary === 'string') {
        ai_labels[k] = {
          name: v.name,
          summary: v.summary,
          source: typeof v.source === 'string' && v.source.trim() ? v.source.trim() : 'rules',
          updated_at: typeof v.updated_at === 'number' && Number.isFinite(v.updated_at) ? v.updated_at : undefined,
        }
      }
    }
  }
  return {
    version: Math.max(0, Math.floor(candidate.version)),
    renames,
    moves,
    custom_bays,
    ai_labels,
    updated_at: typeof candidate.updated_at === 'number' ? candidate.updated_at : undefined,
  }
}

function startedTabLabel(
  res: { started?: unknown; result?: unknown; body?: unknown },
  fallback: string,
): string {
  const started = isPlainObject(res.started)
    ? res.started
    : isPlainObject(res.result)
      ? (isPlainObject(res.result.started) ? res.result.started : res.result)
      : null
  const name = typeof started?.name === 'string' ? started.name.trim() : ''
  const pane = typeof started?.pane === 'string' ? started.pane.trim() : ''
  const body = typeof res.body === 'string' ? res.body.trim() : ''
  return name || pane || body || fallback
}

function taskLabelUrgency(task: FloorTask): number {
  if (task.ask?.kind === 'blocked') return 0
  if (task.ask) return 1
  if (task.stage === 'review') return 2
  if (task.stage === 'building' || task.agents.some(a => a.state === 'working')) return 3
  if (task.stage === 'ready') return 4
  if (task.stage === 'triage') return 5
  if (task.stage === 'hold') return 6
  if (task.stage !== 'done') return 7
  return 8
}

function serializeBaysForLabeling(
  bays: FloorModel['allBays'],
  manualRenames: Record<string, string>,
): BayLabelInput[] {
  return bays.slice(0, MAX_LABEL_BAYS).map(bay => {
    const orderedTasks = bay.tasks.length > MAX_LABEL_TASKS
      ? [...bay.tasks].sort((a, b) => taskLabelUrgency(a) - taskLabelUrgency(b)).slice(0, MAX_LABEL_TASKS)
      : bay.tasks
    const manual = Object.prototype.hasOwnProperty.call(manualRenames, bay.id) ? manualRenames[bay.id] : ''
    return {
      id: bay.id,
      name: manual || bay.origName || bay.name,
      project: bay.projectId || bay.projectName,
      tasks: orderedTasks.map(task => ({
        id: task.id,
        title: task.title,
        stage: task.stage ?? 'unsorted',
        ...(task.ask?.kind === 'blocked' ? { blocked: true } : {}),
        ...(task.ask?.kind === 'asks' ? { asking: true } : {}),
        ...(task.agents.some(a => a.state === 'working') ? { working: true } : {}),
      })),
    }
  })
}

function paneIdentity(pane: Pane | undefined): ExpectedTargetIdentity | undefined {
  if (!pane) return undefined
  const approval = (pane.approval as Approval | null) ?? null
  return {
    pane: pane.id,
    thread: pane.thread ?? undefined,
    hold_epoch: pane.holdEpoch ?? undefined,
    ask_id: pane.ask?.id ?? undefined,
    approval_id: approval?.id ?? undefined,
  }
}

function pickAwakeTargetPane(task: FloorTask, forFocus = false): { pane?: Pane; allAsleep: boolean } {
  const askPane = task.ask?.pane && !isAsleep(task.ask.pane) ? task.ask.pane : undefined
  const awakeAgents = task.agents.filter(a => !isAsleep(a.pane))
  const awakeWritable = (askPane?.writable ? askPane : undefined)
    ?? awakeAgents.find(a => a.pane.writable)?.pane
  const pane = forFocus
    ? (awakeWritable ?? (askPane && askPane.agent !== 'shell' ? askPane : undefined))
    : (awakeWritable ?? askPane ?? awakeAgents[0]?.pane)
  if (pane) return { pane, allAsleep: false }
  const hasAsleep = task.agents.some(a => isAsleep(a.pane)) || Boolean(task.ask?.pane && isAsleep(task.ask.pane))
  return { pane: undefined, allAsleep: hasAsleep }
}

function isUnknownDeliveryError(err: unknown): boolean {
  if (!err || typeof err !== 'object') return false
  const rec = err as { delivery?: unknown; deliveryUnknown?: unknown; message?: unknown }
  if (rec.delivery === 'unknown' || rec.deliveryUnknown !== undefined) return true
  return typeof rec.message === 'string' && /delivery\s+unknown/i.test(rec.message)
}

function hasTopNestedOverlay(): boolean {
  if (typeof document === 'undefined') return false
  if (document.querySelector('dialog[open]:not(.factory)')) return true
  try {
    if (document.querySelector('[popover]:popover-open')) return true
  } catch {
    /* ignore environments without :popover-open support */
  }
  return false
}

function preferredAudioMime(): string {
  if (typeof MediaRecorder === 'undefined' || typeof MediaRecorder.isTypeSupported !== 'function') return 'audio/webm'
  return ['audio/webm;codecs=opus', 'audio/ogg;codecs=opus', 'audio/mp4', 'audio/webm']
    .find(kind => MediaRecorder.isTypeSupported(kind)) || 'audio/webm'
}

/** Poll a read-only Tether endpoint while the tab is visible. */
function usePoll<T>(api: Api, path: string | null, every: number) {
  const [value, setValue] = useState<{ data: T | null; at: number; error: string; offline: boolean; path: string | null }>({
    data: null,
    at: 0,
    error: '',
    offline: false,
    path,
  })
  useEffect(() => {
    if (!path) return
    let live = true
    let timer: ReturnType<typeof setTimeout>
    const control = new AbortController()
    const run = () => {
      if (!visible()) { timer = setTimeout(run, every); return }
      api<T>(path, undefined, control.signal, undefined, 10000, 'low').then(
        data => { if (live) setValue({ data, at: Date.now(), error: '', offline: false, path }) },
        (error: unknown) => {
          if (live && !control.signal.aborted) {
            const text = errorText(error)
            setValue(old => ({ ...old, error: text, offline: text === NO_ANSWER, path }))
          }
        },
      ).finally(() => { if (live) timer = setTimeout(run, every) })
    }
    run()
    return () => { live = false; clearTimeout(timer); control.abort() }
  }, [api, path, every])
  return value.path === path ? value : { data: null, at: 0, error: '', offline: false, path }
}

export function Factory({ api, panes, panesLoaded, sessions, groups, board, onOpen, onRefresh, onOpenLive, onClose }: FactoryProps) {
  const zone = useTetherZone()
  const dialogRef = useRef<HTMLDialogElement>(null)
  const workRef = useRef<HTMLDivElement>(null)
  const viewRef = useRef<HTMLDivElement>(null)
  const callsRef = useRef<HTMLDivElement>(null)
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const cmdRef = useRef<HTMLTextAreaElement>(null)
  const quickFilterRef = useRef<HTMLInputElement>(null)
  const projTriggerRef = useRef<HTMLButtonElement>(null)
  const moreTriggerRef = useRef<HTMLButtonElement>(null)
  const projMenuRef = useRef<HTMLDivElement>(null)
  const moreMenuRef = useRef<HTMLDivElement>(null)
  const filterTriggerRef = useRef<HTMLButtonElement>(null)
  const fridayTriggerRef = useRef<HTMLButtonElement>(null)

  const mountedRef = useRef(true)
  const abortRef = useRef<AbortController>(new AbortController())
  const offlineStartingRef = useRef(false)
  const retryingDraftRef = useRef(false)
  const autoRetriedDraftIdRef = useRef<string | null>(null)
  const chimeFlashTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  useEffect(() => {
    mountedRef.current = true
    if (abortRef.current.signal.aborted) {
      abortRef.current = new AbortController()
    }
    return () => {
      mountedRef.current = false
      abortRef.current.abort()
    }
  }, [])

  // Deep-link initial location from URL hash (factoryUrl.ts)
  const [initialLoc] = useState<FactoryLocation | null>(() => readFactoryHash())

  // Filters & navigation state
  const [filters, setFilters] = useState<FloorFilters>(() => initialLoc?.filters ?? DEFAULT_FILTERS)
  const [level, setLevelState] = useState<CommandLevel>(() => initialLoc?.level ?? 'floor')
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(() => initialLoc?.taskId ?? null)
  const [focusTaskId, setFocusTaskId] = useState<string | null>(() => initialLoc?.taskId ?? null)
  const [scopeBayId, setScopeBayId] = useState<string | null>(() => initialLoc?.bayId ?? null)
  const [listTheme, setListTheme] = useState<'dark' | 'light'>(initialListTheme)
  const [wallMode, setWallMode] = useState(false)
  const [paused, setPaused] = useState(false)
  const [fullscreen, setFullscreen] = useState(false)
  const [filterOpen, setFilterOpen] = useState(false)
  const [openMenu, setOpenMenu] = useState<'project' | 'more' | null>(null)
  const [modal, setModal] = useState<ModalKind>(null)

  // Server-persisted Goal Bays (factory_goals.py) with local fallback
  const [goalsState, setGoalsState] = useState<GoalsStoreState>(() => ({
    version: 0,
    renames: loadRenames(),
    moves: {},
    custom_bays: {},
    ai_labels: {},
    synced: false,
  }))
  const [autoLabelBusy, setAutoLabelBusy] = useState(false)
  const [autoLabelSource, setAutoLabelSource] = useState<string | undefined>(undefined)
  const autoLabelBusyRef = useRef(false)
  const goalsStateRef = useRef(goalsState)
  const goalsSeqRef = useRef(0)
  useEffect(() => { goalsStateRef.current = goalsState }, [goalsState])

  const commitGoalsState = useCallback((next: GoalsStoreState, persist = false) => {
    goalsStateRef.current = next
    setGoalsState(next)
    if (persist) persistRenames(next.renames)
  }, [])

  const updateGoalsState = useCallback((updater: (cur: GoalsStoreState) => GoalsStoreState, persist = false) => {
    const next = updater(goalsStateRef.current)
    goalsStateRef.current = next
    setGoalsState(next)
    if (persist) persistRenames(next.renames)
    return next
  }, [])

  // Sound & alerts state
  const [soundPrefs, setSoundPrefs] = useState<SoundPrefs>(loadSoundPrefs)
  const [alertLog, setAlertLog] = useState<AlertLogEntry[]>([])
  const [chimeFlash, setChimeFlash] = useState(false)
  const [announce, setAnnounce] = useState('')

  // Focus & interaction state for buffered live updates
  const [workFocused, setWorkFocused] = useState(false)
  const [cmdFocused, setCmdFocused] = useState(false)

  // Bottom Friday & command bar state
  const [cmdText, setCmdText] = useState('')
  const [pinnedTargetId, setPinnedTargetId] = useState<string | null>(null)
  const [fridayOpen, setFridayOpen] = useState(false)
  const [turns, setTurns] = useState<InlineTurn[]>([])
  const [pendingConfirm, setPendingConfirm] = useState<PendingConfirm | null>(null)
  const [sendingCmd, setSendingCmd] = useState(false)
  const [inputProvenance, setInputProvenance] = useState<InputProvenance>({ channel: 'typed' })

  // Voice draft recovery (IndexedDB via factoryVoice.ts) + offline MediaRecorder
  const [voiceDraft, setVoiceDraft] = useState<VoiceDraft | null>(null)
  const [voiceDraftSaved, setVoiceDraftSaved] = useState(false)
  const [voiceNotice, setVoiceNotice] = useState('')
  const [retryingDraft, setRetryingDraft] = useState(false)
  const [offlineRecording, setOfflineRecording] = useState(false)
  const [offlineSeconds, setOfflineSeconds] = useState(0)
  const offlineRecRef = useRef<OfflineRecording | null>(null)
  const dictationSourceRef = useRef<VoiceSource | null>(null)
  const voiceDraftRef = useRef<VoiceDraft | null>(voiceDraft)
  useEffect(() => { voiceDraftRef.current = voiceDraft }, [voiceDraft])

  const [toast, setToast] = useState<ToastItem | null>(null)
  const toastTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const toastHoldRef = useRef({ hover: false, focus: false })

  const clearToastTimer = useCallback(() => {
    if (toastTimer.current !== null) {
      clearTimeout(toastTimer.current)
      toastTimer.current = null
    }
  }, [])

  const scheduleToastDismiss = useCallback((ms: number) => {
    clearToastTimer()
    toastTimer.current = setTimeout(() => {
      toastTimer.current = null
      setToast(null)
    }, ms)
  }, [clearToastTimer])

  const dismissToast = useCallback(() => {
    clearToastTimer()
    toastHoldRef.current = { hover: false, focus: false }
    setToast(null)
  }, [clearToastTimer])

  const showToast = useCallback((msg: string, undo?: { label?: string; onUndo: () => void }) => {
    toastHoldRef.current = { hover: false, focus: false }
    setToast(undo ? { msg, undoLabel: undo.label ?? 'Undo', onUndo: undo.onUndo } : { msg })
    setAnnounce(prev => prev === msg ? `${msg}\u00A0` : msg)
    scheduleToastDismiss(undo ? 6000 : 3200)
  }, [scheduleToastDismiss])
  useEffect(() => () => { clearToastTimer() }, [clearToastTimer])

  const closingRef = useRef(false)
  const closeFactory = useCallback(() => {
    closingRef.current = true
    clearFactoryHash()
    onClose()
  }, [onClose])

  // Record command history silently (never blocks UX or fails in minimal fixtures)
  const recordHistorySafely = useCallback((entry: CommandRecordEntry) => {
    void recordCommandHistory(api, entry).catch(() => undefined)
  }, [api])

  // Load server-persisted Goal Bays on mount (graceful fallback on 403/404/offline)
  const refreshGoalsFromServer = useCallback(async (signal?: AbortSignal): Promise<boolean> => {
    const seq = ++goalsSeqRef.current
    const effectiveSignal = signal ?? abortRef.current.signal
    try {
      const raw = await fetchFactoryGoals(api, effectiveSignal)
      if (effectiveSignal.aborted || !mountedRef.current) return false
      if (seq !== goalsSeqRef.current) return false
      const parsed = extractGoalsState(raw)
      if (!parsed) return false
      commitGoalsState({ ...parsed, synced: true }, true)
      return true
    } catch {
      return false
    }
  }, [api, commitGoalsState])

  useEffect(() => {
    const ctrl = new AbortController()
    void refreshGoalsFromServer(ctrl.signal)
    return () => ctrl.abort()
  }, [refreshGoalsFromServer])

  // Load any pending IndexedDB voice draft on mount
  useEffect(() => {
    let alive = true
    void loadVoiceDraft().then(draft => {
      if (alive && mountedRef.current && draft) {
        setVoiceDraft(draft)
        setVoiceDraftSaved(true)
      }
    })
    return () => { alive = false }
  }, [])

  // Clean up any active offline recording on unmount
  useEffect(() => () => {
    const rec = offlineRecRef.current
    if (!rec) return
    rec.cancelled = true
    clearInterval(rec.timer)
    try { if (rec.recorder.state !== 'inactive') rec.recorder.stop() } catch { /* ignore */ }
    rec.stream.getTracks().forEach(t => t.stop())
    offlineRecRef.current = null
  }, [])

  // Push-to-talk dictation hook (reuses Tether's browser speech + server fallback)
  const handleDictatedText = useCallback((next: string) => {
    setCmdText(next)
    setInputProvenance({
      channel: 'dictation',
      source: dictationSourceRef.current === 'server' ? 'backup recording' : 'browser speech',
    })
  }, [])

  const dictation = useDictation({
    text: cmdText,
    setText: handleDictatedText,
    chime: false,
    onFinished: () => cmdRef.current?.focus(),
  })

  useEffect(() => {
    dictationSourceRef.current = dictation.source
  }, [dictation.source])

  const startOfflineVoiceBackup = async () => {
    if (offlineStartingRef.current || offlineRecRef.current) return
    offlineStartingRef.current = true
    try {
      const storage = await checkVoiceStorage()
      if (!mountedRef.current) return
      if (!storage.ok) {
        const reason = storage.reason || 'Not saved: storage is full'
        setVoiceNotice(reason)
        showToast(reason)
        return
      }
      if (typeof MediaRecorder === 'undefined' || !navigator.mediaDevices?.getUserMedia) {
        const msg = voiceErrorCopy('audio-capture')
        setVoiceNotice(msg)
        showToast(msg)
        return
      }
      let stream: MediaStream
      try {
        stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } })
      } catch (err) {
        if (!mountedRef.current) return
        const code = err instanceof DOMException ? err.name : 'audio-capture'
        const msg = voiceErrorCopy(code)
        setVoiceNotice(msg)
        showToast(msg)
        return
      }
      if (!mountedRef.current) {
        stream.getTracks().forEach(t => t.stop())
        return
      }
      const mimeType = preferredAudioMime()
      let recorder: MediaRecorder
      try {
        recorder = new MediaRecorder(stream, MediaRecorder.isTypeSupported(mimeType) ? { mimeType } : undefined)
      } catch {
        stream.getTracks().forEach(t => t.stop())
        const msg = voiceErrorCopy('audio-capture')
        setVoiceNotice(msg)
        showToast(msg)
        return
      }
      const chunks: Blob[] = []
      const started = Date.now()
      const timer = setInterval(() => {
        if (!mountedRef.current) {
          clearInterval(timer)
          return
        }
        const elapsed = Math.floor((Date.now() - started) / 1000)
        setOfflineSeconds(elapsed)
        if (elapsed >= 180 && recorder.state !== 'inactive') recorder.stop()
      }, 250)
      const state: OfflineRecording = { stream, recorder, chunks, mimeType: recorder.mimeType || mimeType, timer, cancelled: false }
      offlineRecRef.current = state
      recorder.ondataavailable = e => { if (e.data.size) chunks.push(e.data) }
      recorder.onstop = () => {
        clearInterval(timer)
        stream.getTracks().forEach(t => t.stop())
        if (offlineRecRef.current === state) offlineRecRef.current = null
        if (mountedRef.current) {
          setOfflineRecording(false)
          setOfflineSeconds(0)
        }
        if (state.cancelled || !mountedRef.current) return
        if (!chunks.length) {
          setVoiceNotice('The recording is empty.')
          return
        }
        const draft: VoiceDraft = {
          id: makeOpId(),
          createdAt: Date.now(),
          mimeType: state.mimeType,
          chunks,
          status: 'offline',
          error: voiceErrorCopy('network'),
        }
        void saveVoiceDraft(draft).then(saved => {
          if (!mountedRef.current) return
          if (saved.saved) {
            setVoiceDraft(draft)
            setVoiceDraftSaved(true)
            setVoiceNotice('')
            showToast('Voice draft saved locally for retry.')
          } else {
            const msg = saved.error || 'Not saved: storage is full'
            setVoiceDraft({ ...draft, error: msg })
            setVoiceDraftSaved(false)
            setVoiceNotice(msg)
            showToast(msg)
          }
        })
      }
      setVoiceNotice('')
      setOfflineSeconds(0)
      setOfflineRecording(true)
      recorder.start(1000)
    } finally {
      offlineStartingRef.current = false
    }
  }

  const stopOfflineVoiceBackup = () => {
    const rec = offlineRecRef.current
    if (rec && rec.recorder.state !== 'inactive') rec.recorder.stop()
  }

  const handleDictateClick = async () => {
    if (offlineRecording) {
      stopOfflineVoiceBackup()
      return
    }
    if (dictation.transcribing) {
      dictation.cancelConverting()
      return
    }
    if (dictation.listening) {
      dictation.stop()
      return
    }
    if (offlineStartingRef.current) return
    setVoiceNotice('')
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      await startOfflineVoiceBackup()
      return
    }
    if (!dictation.canRecord) {
      const msg = voiceErrorCopy('audio-capture')
      setVoiceNotice(msg)
      showToast(msg)
      return
    }
    offlineStartingRef.current = true
    try {
      const storage = await checkVoiceStorage()
      if (!mountedRef.current) return
      if (!storage.ok && storage.reason) {
        setVoiceNotice(storage.reason)
      }
      void dictation.toggle()
    } finally {
      offlineStartingRef.current = false
    }
  }

  const handleRetryVoiceDraft = useCallback(async (targetDraft?: VoiceDraft) => {
    const draft = targetDraft ?? voiceDraftRef.current
    const signal = abortRef.current.signal
    if (!draft || retryingDraftRef.current || !mountedRef.current || signal.aborted) return
    retryingDraftRef.current = true
    setRetryingDraft(true)
    setVoiceNotice('')
    try {
      const text = await transcribeDraftBlob(api, draft, signal)
      if (!mountedRef.current || signal.aborted) return
      await clearVoiceDraft()
      if (!mountedRef.current || signal.aborted) return
      setVoiceDraft(null)
      setVoiceDraftSaved(false)
      if (text) {
        setCmdText(prev => `${prev.trimEnd()}${prev.trimEnd() ? ' ' : ''}${text}`)
        setInputProvenance({ channel: 'dictation', source: 'backup recording' })
        cmdRef.current?.focus()
        showToast('Voice draft converted. Review before sending.')
      } else {
        showToast('No speech heard in saved draft.')
      }
    } catch (err) {
      if (!mountedRef.current || signal.aborted) return
      const offline = noResponse(err)
      const msg = offline ? voiceErrorCopy('network') : errorText(err)
      const updated: VoiceDraft = {
        ...draft,
        status: offline ? 'offline' : 'failed',
        error: msg,
      }
      const saved = await saveVoiceDraft(updated)
      if (!mountedRef.current || signal.aborted) return
      const toastMsg = saved.saved ? msg : (saved.error || msg)
      setVoiceDraft(saved.saved ? updated : { ...updated, error: toastMsg })
      setVoiceDraftSaved(saved.saved)
      setVoiceNotice(saved.saved ? '' : toastMsg)
      showToast(toastMsg)
    } finally {
      retryingDraftRef.current = false
      if (mountedRef.current) setRetryingDraft(false)
    }
  }, [api, showToast])

  // Auto-retry a pending offline voice draft once when network returns
  useEffect(() => {
    const onOnline = () => {
      if (!mountedRef.current || abortRef.current.signal.aborted) return
      const draft = voiceDraftRef.current
      if (!draft || draft.status !== 'offline' || retryingDraftRef.current) return
      if (autoRetriedDraftIdRef.current === draft.id) return
      autoRetriedDraftIdRef.current = draft.id
      void handleRetryVoiceDraft(draft)
    }
    window.addEventListener('online', onOnline)
    return () => window.removeEventListener('online', onOnline)
  }, [handleRetryVoiceDraft])

  const handleDeleteVoiceDraft = async () => {
    await clearVoiceDraft()
    if (!mountedRef.current) return
    setVoiceDraft(null)
    setVoiceDraftSaved(false)
    setVoiceNotice('')
    showToast('Voice draft deleted.')
  }

  // Poll factory + backlog data (template literal keeps route statically verifiable by test_verify_server.py)
  const factoryDays = filters.doneWindow === '7d' ? 7 : 2
  const factoryPoll = usePoll<FactoryData>(api, `factory?days=${factoryDays}`, FACTORY_MS)
  const backlogPoll = usePoll<{ text: string }>(api, BACKLOG_PATH, BACKLOG_MS)
  const rows: Row[] = useMemo(() => parseBacklog(backlogPoll.data?.text ?? ''), [backlogPoll.data])

  const [now, setNow] = useState(() => Date.now())
  useEffect(() => { const timer = setInterval(() => setNow(Date.now()), 15000); return () => clearInterval(timer) }, [])

  const stackName = useCallback((pane: Pane) => Object.values(groups ?? {}).flat().find(group => group.id === pane.group)?.name, [groups])
  const panesReady = panesLoaded !== false
  const backlogSettled = Boolean(backlogPoll.data) || Boolean(backlogPoll.error)
  const ready = panesReady && Boolean(factoryPoll.data) && backlogSettled
  const rawFloor = useMemo(
    () => ready ? buildFloor({ panes: panes ?? [], rows, data: factoryPoll.data, groupName: stackName, now, zone }) : null,
    [ready, panes, rows, factoryPoll.data, stackName, now, zone],
  )

  const liveModel = useMemo(() => {
    if (!rawFloor) return null
    return buildCommandModel({
      floor: rawFloor,
      rows,
      panes: panes ?? [],
      data: factoryPoll.data,
      board,
      sessions,
      filters,
      goalRenames: goalsState.renames,
      goalMoves: goalsState.moves,
      customBays: goalsState.custom_bays,
      goalAiLabels: goalsState.ai_labels,
      now,
      zone,
    })
  }, [rawFloor, rows, panes, factoryPoll.data, board, sessions, filters, goalsState, now, zone])

  // Buffered live updates: hold non-disruptive incoming poll updates while interacting
  const liveFingerprint = useMemo(() => liveModel ? modelFingerprint(liveModel) : '', [liveModel])
  const localControlsKey = useMemo(
    () => JSON.stringify({ filters, goals: goalsState }),
    [filters, goalsState],
  )
  const [buf, setBuf] = useState<{
    state: BufferState<FloorModel>
    lastIncoming: FloorModel | null
    lastControlsKey: string
  }>(() => ({
    state: initialBufferState<FloorModel>(),
    lastIncoming: null,
    lastControlsKey: localControlsKey,
  }))

  const controlsChanged = buf.lastControlsKey !== localControlsKey
  const preModel = controlsChanged ? liveModel : (buf.state.displayed ?? liveModel)
  const preAnswerTask = modal?.kind === 'answer' && preModel
    ? preModel.allTasks.find(t => t.id === modal.taskId) ?? null
    : null
  const preActiveModal: ModalKind = modal?.kind === 'answer' && !preAnswerTask?.ask ? null : modal
  const held = workFocused || cmdFocused || cmdText.trim().length > 0 || preActiveModal !== null
  const nextBufState = liveModel === buf.lastIncoming && !controlsChanged
    ? buf.state
    : computeBufferStep(
      controlsChanged ? null : buf.state.displayed,
      liveModel,
      liveFingerprint,
      controlsChanged ? false : (held || buf.state.pendingCount > 0),
      buf.state,
    )
  if (nextBufState !== buf.state || liveModel !== buf.lastIncoming || controlsChanged) {
    setBuf({ state: nextBufState, lastIncoming: liveModel, lastControlsKey: localControlsKey })
  }

  const model = nextBufState.displayed ?? liveModel
  const pendingUpdates = nextBufState.pendingCount

  const handleShowUpdates = () => {
    setBuf(prev => ({ ...prev, state: flushBuffer(prev.state) }))
  }

  const history = factoryPoll.data?.history ?? {}
  const activeTask = useMemo(() => {
    if (!selectedTaskId || !model) return null
    return model.allTasks.find(t => t.id === selectedTaskId) ?? findTaskByRef(model.allTasks, selectedTaskId) ?? null
  }, [selectedTaskId, model])
  const answerTask = useMemo(
    () => (modal?.kind === 'answer' && model ? model.allTasks.find(t => t.id === modal.taskId) ?? null : null),
    [modal, model],
  )
  const activeModal: ModalKind = modal?.kind === 'answer' && !answerTask?.ask ? null : modal
  if (modal?.kind === 'answer' && model && !answerTask?.ask) {
    setModal(null)
  }
  const effectiveLevel: CommandLevel = level === 'task' && !activeTask ? 'floor' : level

  useLayoutEffect(() => {
    if (viewRef.current) viewRef.current.scrollTop = 0
  }, [effectiveLevel, selectedTaskId])

  const taskBayOptions = useMemo(() => {
    if (!model) return []
    const seen = new Set<string>()
    const list: { id: string; name: string }[] = []
    for (const bay of model.allBays) {
      if (!seen.has(bay.id)) {
        seen.add(bay.id)
        list.push({ id: bay.id, name: bay.name })
      }
    }
    for (const [id, spec] of Object.entries(goalsState.custom_bays)) {
      if (!seen.has(id)) {
        seen.add(id)
        list.push({ id, name: goalsState.renames[id] || goalsState.ai_labels[id]?.name || spec.name })
      }
    }
    return list
  }, [model, goalsState.custom_bays, goalsState.renames, goalsState.ai_labels])

  // Sync URL deep-link hash onto Factory's own history entry (registered after useBackStep below).
  const syncLevel: CommandLevel = model && level === 'task' && !activeTask ? 'floor' : level
  const desiredLoc = useMemo<FactoryLocation>(() => ({
    level: syncLevel,
    taskId: syncLevel === 'task' ? (activeTask?.id ?? selectedTaskId) : null,
    bayId: scopeBayId,
    filters,
  }), [syncLevel, activeTask, selectedTaskId, scopeBayId, filters])
  const desiredLocRef = useRef<FactoryLocation>(desiredLoc)
  const prevStepFlagsRef = useRef({ task: effectiveLevel === 'task', modal: activeModal !== null })
  const pendingHashSyncRef = useRef(false)
  const hashSyncTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  // Clean up deprecated browser-local history key on first mount.
  useEffect(() => {
    try { localStorage.removeItem(HISTORY_KEY) } catch { /* ignore */ }
  }, [])

  // Open native top-layer <dialog> on mount.
  useEffect(() => {
    const box = dialogRef.current
    if (box && !box.open) box.showModal()
  }, [])

  // Fullscreen state tracking.
  const canFullscreen = typeof document !== 'undefined'
    && (Boolean(document.fullscreenEnabled) || Boolean((document as Document & { webkitFullscreenEnabled?: boolean }).webkitFullscreenEnabled))
  useEffect(() => {
    const onFs = () => setFullscreen(Boolean(document.fullscreenElement))
    document.addEventListener('fullscreenchange', onFs)
    return () => document.removeEventListener('fullscreenchange', onFs)
  }, [])

  const toggleFullscreen = () => {
    const target = dialogRef.current
    if (!target) return
    if (document.fullscreenElement) {
      void document.exitFullscreen?.().catch(() => undefined)
    } else if (typeof target.requestFullscreen === 'function') {
      void target.requestFullscreen({ navigationUI: 'hide' }).catch(() => showToast('Fullscreen unavailable in this browser.'))
    }
  }

  // Trigger visual + audio cue
  useEffect(() => () => {
    if (chimeFlashTimerRef.current !== null) {
      clearTimeout(chimeFlashTimerRef.current)
      chimeFlashTimerRef.current = null
    }
  }, [])

  const fireCue = useCallback((kind: CueKind, text: string, taskId?: string, force = false) => {
    setAlertLog(prev => [{ id: `${Date.now()}-${Math.random().toString(36).slice(2, 6)}`, at: Date.now(), kind, text, taskId }, ...prev].slice(0, 30))
    const played = playFactoryCue(kind, soundPrefs, { force })
    if (played || force) {
      if (chimeFlashTimerRef.current !== null) clearTimeout(chimeFlashTimerRef.current)
      setChimeFlash(true)
      chimeFlashTimerRef.current = setTimeout(() => {
        chimeFlashTimerRef.current = null
        setChimeFlash(false)
      }, 750)
    }
  }, [soundPrefs])

  // Server phase history reporting + live cue detection + screen-reader announcements (always uses liveModel)
  const announceQueue = useRef<string[]>([])
  const reportRef = useRef<{ data: FactoryData; inFlight: boolean } | null>(null)
  const pendingMoves = useRef(new Map<string, Phase>())
  const seenTasks = useRef(new Set<string>())
  const prevPhases = useRef<Map<string, Phase> | null>(null)
  const prevBlocked = useRef<Set<string> | null>(null)
  const prevAsks = useRef<Set<string> | null>(null)
  const prevDeploys = useRef<Set<string> | null>(null)
  const [moved, setMoved] = useState<Set<string>>(new Set())

  useEffect(() => {
    if (!rawFloor || !liveModel || !panes) return
    const data = factoryPoll.data
    const previous = prevPhases.current
    const decision = data?.history
      ? historyMoves(data.history, data.now * 1000, previous, seenTasks.current, rawFloor.tasks, pendingMoves.current)
      : null
    if (decision) pendingMoves.current = decision.pending
    for (const task of rawFloor.tasks) seenTasks.current.add(task.id)

    const changes = rawFloor.tasks.filter(task => previous?.has(task.id) && previous.get(task.id) !== task.phase)
    const same = !!previous && previous.size === rawFloor.tasks.length && rawFloor.tasks.every(task => previous.get(task.id) === task.phase)
    prevPhases.current = new Map(rawFloor.tasks.map(task => [task.id, task.phase]))
    if (!same) setMoved(new Set(changes.map(task => task.id)))

    for (const t of changes) {
      announceQueue.current.push(`${t.ref ?? t.title} moved to ${t.phase}.`)
      if (t.phase === 'done') fireCue('done', `${t.ref ?? t.title} moved to Done`, t.id)
    }

    const curBlocked = new Set(liveModel.allTasks.filter(t => t.ask?.kind === 'blocked').map(t => t.id))
    const curAsks = new Set(liveModel.allTasks.filter(t => t.ask?.kind === 'asks').map(t => t.id))
    const curDeploys = new Set((data?.deployed ?? []).map(d => `${d.at}:${d.commit ?? d.text.slice(0, 24)}`))

    if (prevBlocked.current) {
      for (const id of curBlocked) {
        if (!prevBlocked.current.has(id)) {
          const t = liveModel.allTasks.find(x => x.id === id)
          if (t) {
            announceQueue.current.push(`${t.ref ?? t.title} is blocked.`)
            fireCue('blocked', `Blocked: ${t.ref ?? t.title}: ${t.ask?.text ?? ''}`, t.id)
          }
        }
      }
    }
    if (prevAsks.current) {
      for (const id of curAsks) {
        if (!prevAsks.current.has(id)) {
          const t = liveModel.allTasks.find(x => x.id === id)
          if (t) {
            announceQueue.current.push(`${t.ref ?? t.title} asks you.`)
            fireCue('asks', `Asks you: ${t.ref ?? t.title}: ${t.ask?.text ?? ''}`, t.id)
          }
        }
      }
    }
    if (prevDeploys.current) {
      for (const key of curDeploys) {
        if (!prevDeploys.current.has(key)) {
          const dep = (data?.deployed ?? []).find(d => `${d.at}:${d.commit ?? d.text.slice(0, 24)}` === key)
          if (dep) fireCue('deploy', `Deployed: ${dep.commit ? dep.commit + ' ' : ''}${dep.text.slice(0, 80)}`, dep.refs[0])
        }
      }
    }
    prevBlocked.current = curBlocked
    prevAsks.current = curAsks
    prevDeploys.current = curDeploys

    // Shared server phase history reporting (one attempt per Factory response).
    if (!data || !decision || reportRef.current?.data === data || reportRef.current?.inFlight) return
    const { moves } = decision
    const attempt = { data, inFlight: moves.length > 0 }
    reportRef.current = attempt
    if (!attempt.inFlight) return
    void (async () => {
      try {
        for (let start = 0; start < moves.length; start += HISTORY_BATCH) {
          const batch = moves.slice(start, start + HISTORY_BATCH).filter(move => pendingMoves.current.get(move.task) === move.phase)
          if (batch.length) await api('factory/history', { moves: batch })
        }
      } catch { /* keep pending moves for next poll */ }
      finally { attempt.inFlight = false }
    })()
  }, [api, factoryPoll.data, rawFloor, liveModel, panes, fireCue])

  useEffect(() => {
    const timer = setInterval(() => {
      if (!announceQueue.current.length) return
      const items = announceQueue.current.splice(0)
      setAnnounce(items.length > 3 ? `${items.slice(0, 3).join(' ')} And ${items.length - 3} more changes.` : items.join(' '))
    }, ANNOUNCE_MS)
    return () => clearInterval(timer)
  }, [])

  // Call strip overflow detection (smooth fade + More button, zero ugly scrollbar)
  const [callsOverflow, setCallsOverflow] = useState(false)
  const [callsAtEnd, setCallsAtEnd] = useState(false)
  const updateCallsOverflow = useCallback(() => {
    const el = callsRef.current
    if (!el) return
    setCallsOverflow(el.scrollWidth > el.clientWidth + 2)
    setCallsAtEnd(el.scrollLeft + el.clientWidth >= el.scrollWidth - 4)
  }, [])
  useLayoutEffect(() => { updateCallsOverflow() }, [model?.calls, updateCallsOverflow])
  useEffect(() => {
    const el = workRef.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const obs = new ResizeObserver(() => updateCallsOverflow())
    obs.observe(el)
    return () => obs.disconnect()
  }, [updateCallsOverflow])

  // Close popovers on outside click + ARIA menu initial focus
  useEffect(() => {
    if (!openMenu) return
    const onDown = (e: MouseEvent) => {
      const target = e.target as HTMLElement | null
      if (openMenu === 'project' && target?.closest('.ff-proj-wrap')) return
      if (openMenu === 'more' && target?.closest('.ff-more-wrap')) return
      setOpenMenu(null)
    }
    window.addEventListener('mousedown', onDown)
    return () => window.removeEventListener('mousedown', onDown)
  }, [openMenu])

  useEffect(() => {
    if (!openMenu) return
    const container = openMenu === 'project' ? projMenuRef.current : moreMenuRef.current
    if (!container) return
    const items = [...container.querySelectorAll<HTMLButtonElement>('[role^="menuitem"]:not([disabled])')]
    if (!items.length) return
    const active = openMenu === 'project'
      ? items.find(el => el.getAttribute('aria-checked') === 'true') ?? items[0]
      : items[0]
    active.focus()
  }, [openMenu])

  useEffect(() => {
    if (filterOpen) quickFilterRef.current?.focus()
  }, [filterOpen])

  const onMenuKeyDown = (menu: 'project' | 'more', event: React.KeyboardEvent<HTMLDivElement>) => {
    const container = menu === 'project' ? projMenuRef.current : moreMenuRef.current
    const trigger = menu === 'project' ? projTriggerRef.current : moreTriggerRef.current
    if (event.key === 'Escape') {
      event.preventDefault()
      event.stopPropagation()
      setOpenMenu(null)
      trigger?.focus()
      return
    }
    if (event.key === 'Tab') {
      setOpenMenu(null)
      return
    }
    if (!container) return
    const items = [...container.querySelectorAll<HTMLButtonElement>('[role^="menuitem"]:not([disabled])')]
    if (!items.length) return
    const idx = items.indexOf(document.activeElement as HTMLButtonElement)
    if (event.key === 'ArrowDown') {
      event.preventDefault()
      items[idx < 0 ? 0 : (idx + 1) % items.length].focus()
    } else if (event.key === 'ArrowUp') {
      event.preventDefault()
      items[idx < 0 ? items.length - 1 : (idx - 1 + items.length) % items.length].focus()
    } else if (event.key === 'Home') {
      event.preventDefault()
      items[0].focus()
    } else if (event.key === 'End') {
      event.preventDefault()
      items[items.length - 1].focus()
    }
  }

  // View transitions & navigation helpers
  const setLevel = useCallback((next: CommandLevel, opts?: { taskId?: string | null; bayId?: string | null }) => {
    const apply = () => {
      if (opts?.taskId !== undefined) {
        setSelectedTaskId(opts.taskId)
        setFocusTaskId(opts.taskId)
      } else {
        setFocusTaskId(null)
      }
      if (opts?.bayId !== undefined) setScopeBayId(opts.bayId)
      setLevelState(next)
    }
    const start = (document as Document & { startViewTransition?: (update: () => void) => unknown }).startViewTransition
    if (start && !reduced() && !paused) start.call(document, apply)
    else apply()
  }, [paused])

  const zoom = useCallback((dir: 1 | -1) => {
    if (dir === 1) {
      if (effectiveLevel === 'queue') setLevel('floor')
      else if (effectiveLevel === 'floor') setLevel('goals')
      else if (effectiveLevel === 'goals') {
        const candidate = focusTaskId ?? selectedTaskId ?? model?.visibleTasks[0]?.id ?? null
        if (candidate) setLevel('task', { taskId: candidate })
      }
    } else {
      if (effectiveLevel === 'task') setLevel('floor')
      else if (effectiveLevel === 'goals') setLevel('floor')
      else if (effectiveLevel === 'floor' && scopeBayId) setScopeBayId(null)
      else if (effectiveLevel === 'queue' && scopeBayId) setScopeBayId(null)
      else if (effectiveLevel === 'floor') setLevel('queue')
    }
  }, [effectiveLevel, focusTaskId, selectedTaskId, model, scopeBayId, setLevel])

  // Phone Back navigation (registered BEFORE URL hash sync so openOverlay pushes Factory's own history entry first)
  useBackStep(true, closeFactory, { view: 'factory' })
  useBackStep(effectiveLevel === 'task', () => setLevel('floor'))
  useBackStep(activeModal !== null, () => setModal(null))

  useEffect(() => {
    desiredLocRef.current = desiredLoc
    if (closingRef.current) return
    const prev = prevStepFlagsRef.current
    const curTask = effectiveLevel === 'task'
    const curModal = activeModal !== null
    prevStepFlagsRef.current = { task: curTask, modal: curModal }

    const st = (typeof window !== 'undefined' ? window.history.state : null) as { tether?: number; layer?: number; view?: string } | null
    const layer = typeof st?.layer === 'number' ? st.layer : 0
    const unwindingPrevOverlay = Boolean(st?.tether === 1 && layer > 0 && st.view !== 'factory' && !curTask && !curModal)
    const unwindingOwnStep = ((prev.task && !curTask) || (prev.modal && !curModal)) && layer >= 2

    if (hashSyncTimerRef.current) { clearTimeout(hashSyncTimerRef.current); hashSyncTimerRef.current = null }
    if (unwindingPrevOverlay || unwindingOwnStep) {
      pendingHashSyncRef.current = true
      hashSyncTimerRef.current = setTimeout(() => {
        hashSyncTimerRef.current = null
        if (closingRef.current || !pendingHashSyncRef.current) return
        pendingHashSyncRef.current = false
        applyFactoryHash(desiredLocRef.current, true)
      }, 150)
      return
    }
    pendingHashSyncRef.current = false
    applyFactoryHash(desiredLoc, true)
  }, [desiredLoc, effectiveLevel, activeModal])

  useEffect(() => {
    const onPop = () => {
      if (closingRef.current || !pendingHashSyncRef.current) return
      if (hashSyncTimerRef.current) { clearTimeout(hashSyncTimerRef.current); hashSyncTimerRef.current = null }
      pendingHashSyncRef.current = false
      applyFactoryHash(desiredLocRef.current, true)
    }
    window.addEventListener('popstate', onPop)
    return () => {
      window.removeEventListener('popstate', onPop)
      if (hashSyncTimerRef.current) { clearTimeout(hashSyncTimerRef.current); hashSyncTimerRef.current = null }
    }
  }, [])

  // Respond to external hashchange navigation while Factory is open
  useEffect(() => onFactoryHashChange(loc => {
    if (closingRef.current || pendingHashSyncRef.current) return
    setFilters(loc.filters)
    setScopeBayId(loc.bayId)
    setSelectedTaskId(loc.taskId)
    setFocusTaskId(loc.level === 'task' ? loc.taskId : null)
    setLevelState(loc.level)
  }), [])

  // Ctrl+wheel zoom on work area
  const wheelAt = useRef(0)
  useEffect(() => {
    const box = workRef.current
    if (!box) return
    const onWheel = (event: WheelEvent) => {
      if (!event.ctrlKey) return
      event.preventDefault()
      if (Date.now() - wheelAt.current < 450 || Math.abs(event.deltaY) < 4) return
      wheelAt.current = Date.now()
      if (event.deltaY > 0) zoom(-1)
      else {
        const ingot = (event.target as HTMLElement).closest<HTMLElement>('[data-task]')
        if (ingot?.dataset.task) setLevel('task', { taskId: ingot.dataset.task })
        else zoom(1)
      }
    }
    box.addEventListener('wheel', onWheel, { passive: false })
    return () => box.removeEventListener('wheel', onWheel)
  }, [zoom, setLevel])

  // Touch two-finger pinch zoom on work area
  const pinch = useRef({
    pointers: new Map<number, { x: number; y: number }>(),
    start: null as { first: number; second: number; distance: number; taskId: string | null } | null,
  })
  useEffect(() => {
    const box = workRef.current
    if (!box) return
    const st = pinch.current
    const down = (event: PointerEvent) => {
      if (event.pointerType !== 'touch' || st.pointers.has(event.pointerId)) return
      st.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY })
      if (st.pointers.size !== 2) return
      const [[first, a], [second, b]] = st.pointers
      const el = document.elementFromPoint((a.x + b.x) / 2, (a.y + b.y) / 2)?.closest<HTMLElement>('[data-task]')
      st.start = { first, second, distance: Math.hypot(a.x - b.x, a.y - b.y), taskId: el?.dataset.task ?? null }
    }
    const move = (event: PointerEvent) => {
      if (event.pointerType !== 'touch' || !st.pointers.has(event.pointerId)) return
      st.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY })
      if (!st.start || st.pointers.size !== 2) return
      const a = st.pointers.get(st.start.first), b = st.pointers.get(st.start.second)
      if (!a || !b) return
      const dist = Math.hypot(a.x - b.x, a.y - b.y)
      if (Math.abs(dist - st.start.distance) < PINCH_MIN_CHANGE) return
      if (dist >= st.start.distance * PINCH_SPREAD_RATIO) {
        const target = st.start.taskId
        st.start = null
        if (target) setLevel('task', { taskId: target })
        else zoom(1)
      } else if (dist <= st.start.distance * PINCH_SQUEEZE_RATIO) {
        st.start = null
        zoom(-1)
      }
    }
    const end = (event: PointerEvent) => {
      if (event.pointerType !== 'touch') return
      st.pointers.delete(event.pointerId)
      if (st.pointers.size < 2) st.start = null
    }
    const touchmove = (event: TouchEvent) => { if (event.touches.length >= 2 && event.cancelable) event.preventDefault() }
    box.addEventListener('pointerdown', down, { passive: true })
    box.addEventListener('pointermove', move, { passive: true })
    window.addEventListener('pointerup', end, { capture: true, passive: true })
    window.addEventListener('pointercancel', end, { capture: true, passive: true })
    box.addEventListener('touchmove', touchmove, { passive: false })
    return () => {
      box.removeEventListener('pointerdown', down)
      box.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', end, { capture: true })
      window.removeEventListener('pointercancel', end, { capture: true })
      box.removeEventListener('touchmove', touchmove)
    }
  }, [zoom, setLevel])

  // Canvas warm ember atmosphere on Floor only (stops completely when paused, reduced-motion, or off Floor)
  useEffect(() => {
    const cv = canvasRef.current
    const wrap = workRef.current
    if (!cv || !wrap) return
    const ctx = cv.getContext('2d')
    if (!ctx) return
    if (effectiveLevel !== 'floor') {
      ctx.clearRect(0, 0, cv.width, cv.height)
      return
    }

    let w = 0, h = 0, dpr = 1, raf = 0, lastScan = 0
    let hot: { x: number; y: number; w: number }[] = []
    let sparks: { x: number; y: number; vx: number; vy: number; life: number }[] = []

    const resize = () => {
      const r = wrap.getBoundingClientRect()
      dpr = Math.min(2, window.devicePixelRatio || 1)
      w = r.width
      h = r.height
      cv.width = Math.max(1, Math.round(w * dpr))
      cv.height = Math.max(1, Math.round(h * dpr))
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
      lastScan = 0
    }
    const scanHot = () => {
      const wr = wrap.getBoundingClientRect()
      hot = [...wrap.querySelectorAll<HTMLElement>('.ff-ingot.is-busy')]
        .filter(el => el.offsetParent)
        .map(el => {
          const r = el.getBoundingClientRect()
          return { x: r.left + r.width / 2 - wr.left, y: r.top + r.height / 2 - wr.top, w: r.width }
        })
        .filter(p => p.y > -40 && p.y < h + 40)
    }
    const drawStatic = () => {
      ctx.clearRect(0, 0, w, h)
      scanHot()
      for (const p of hot) {
        const g = ctx.createRadialGradient(p.x, p.y, 0, p.x, p.y, 64)
        g.addColorStop(0, 'rgba(255, 165, 60, 0.14)')
        g.addColorStop(1, 'rgba(255, 165, 60, 0)')
        ctx.fillStyle = g
        ctx.fillRect(p.x - 75, p.y - 75, 150, 150)
      }
    }

    resize()
    if (reduced() || paused) {
      drawStatic()
      const obs = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(drawStatic) : null
      obs?.observe(wrap)
      return () => obs?.disconnect()
    }

    const tick = (ts: number) => {
      if (!document.hidden) {
        if (ts - lastScan > 600) { scanHot(); lastScan = ts }
        ctx.clearRect(0, 0, w, h)
        for (const p of hot) {
          const g = ctx.createRadialGradient(p.x, p.y, 0, p.x, p.y, 62 + Math.sin(ts / 550 + p.x) * 6)
          g.addColorStop(0, 'rgba(255, 165, 60, 0.16)')
          g.addColorStop(1, 'rgba(255, 165, 60, 0)')
          ctx.fillStyle = g
          ctx.fillRect(p.x - 80, p.y - 80, 160, 160)
          if (Math.random() < 0.16) {
            sparks.push({ x: p.x + (Math.random() - 0.5) * p.w * 0.5, y: p.y, vx: (Math.random() - 0.5) * 1.0, vy: -Math.random() * 1.5 - 0.4, life: 1 })
          }
        }
        sparks = sparks.filter(s => s.life > 0)
        for (const s of sparks) {
          s.x += s.vx
          s.y += s.vy
          s.vy += 0.04
          s.life -= 0.028
          ctx.strokeStyle = `rgba(255, ${185 + Math.round(55 * s.life)}, 95, ${s.life * 0.8})`
          ctx.lineWidth = 1.3
          ctx.beginPath()
          ctx.moveTo(s.x, s.y)
          ctx.lineTo(s.x - s.vx * 2.5, s.y - s.vy * 2.5)
          ctx.stroke()
        }
        if (sparks.length > 120) sparks.splice(0, sparks.length - 120)
      }
      raf = requestAnimationFrame(tick)
    }
    raf = requestAnimationFrame(tick)
    const obs = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(resize) : null
    obs?.observe(wrap)
    const onScroll = () => { lastScan = 0 }
    wrap.addEventListener('scroll', onScroll, true)
    return () => {
      cancelAnimationFrame(raf)
      obs?.disconnect()
      wrap.removeEventListener('scroll', onScroll, true)
    }
  }, [effectiveLevel, paused, model])

  // Real Tether actions (Handled, Later, Back, Answer shortcuts, Send)
  const triggerRefresh = useCallback(() => { onRefresh?.() }, [onRefresh])

  const handleHandled = async (task: FloorTask) => {
    const ask = task.ask
    if (!ask?.pane || !ask.paneAsk) return
    try {
      await askAction(api, ask.pane, 'handled', ask.paneAsk)
      const label = task.ref ?? task.id
      recordHistorySafely({
        channel: 'typed',
        text: `Mark ${label} handled`,
        answer: `${label} marked handled.`,
        ...(task.projectName ? { project: clipText(task.projectName, 200) } : {}),
        route: {
          kind: 'queue_action',
          task: clipText(label, 200),
          target: clipText(ask.pane.pane_name || ask.pane.label || ask.pane.id, 200),
          pane: ask.pane.id,
          ...(ask.pane.thread ? { conversation: clipText(ask.pane.thread, 200) } : {}),
          ...(ask.paneAsk.id ? { ask: clipText(ask.paneAsk.id, 200) } : {}),
        },
        result: { status: 'answered' },
      })
      triggerRefresh()
      showToast(`${label} marked handled.`)
    } catch (err) {
      showToast(errorText(err))
    }
  }

  const handleLater = async (task: FloorTask) => {
    const ask = task.ask
    if (!ask?.pane || !ask.paneAsk) return
    try {
      await askAction(api, ask.pane, 'later', ask.paneAsk)
      const label = task.ref ?? task.id
      recordHistorySafely({
        channel: 'typed',
        text: `Move ${label} to Later`,
        answer: `${label} moved to Later.`,
        ...(task.projectName ? { project: clipText(task.projectName, 200) } : {}),
        route: {
          kind: 'queue_action',
          task: clipText(label, 200),
          target: clipText(ask.pane.pane_name || ask.pane.label || ask.pane.id, 200),
          pane: ask.pane.id,
          ...(ask.pane.thread ? { conversation: clipText(ask.pane.thread, 200) } : {}),
          ...(ask.paneAsk.id ? { ask: clipText(ask.paneAsk.id, 200) } : {}),
        },
        result: { status: 'answered' },
      })
      triggerRefresh()
      showToast(`${label} moved to Later.`)
    } catch (err) {
      showToast(errorText(err))
    }
  }

  const handleBackFromLater = async (task: FloorTask) => {
    const ask = task.laterAsk
    if (!ask?.pane || !ask.paneAsk) return
    try {
      await askAction(api, ask.pane, 'back', ask.paneAsk)
      triggerRefresh()
      showToast(`${task.ref ?? task.id} returned to queue.`)
    } catch (err) {
      showToast(errorText(err))
    }
  }

  // WCAG 2.1.4 focus-scoped row answer shortcut (Y/N/1-3): strictly respects showWhole & bound choices
  const handleRowAnswerShortcut = async (
    task: FloorTask,
    shortcut: Extract<RowShortcutAction, { action: 'answer' }>,
  ) => {
    const ask = task.ask
    if (!ask) return
    const label = task.ref ?? task.id

    // WorkBoard options (1-3)
    if ('index' in shortcut && ask.workItem && ask.options?.[shortcut.index]) {
      const choiceText = ask.options[shortcut.index]
      try {
        await answerItem(api, ask.workItem, { choice: choiceText })
        recordHistorySafely({
          channel: 'typed',
          text: clipText(choiceText, 4000),
          answer: `Sent answer to ${label}.`,
          ...(task.projectName ? { project: clipText(task.projectName, 200) } : {}),
          route: { kind: 'work_answer', task: clipText(label, 200), target: clipText(label, 200) },
          result: { status: 'sent' },
        })
        triggerRefresh()
        showToast(`Sent “${choiceText}” to ${label}.`)
      } catch (err) {
        showToast(errorText(err))
      }
      return
    }

    // Pane approval / menu choice (never auto-approves showWhole cards)
    const pane = ask.pane
    const inbox = pane ? inboxItems([pane], {}, undefined)[0] : undefined
    let chosen: Choice | undefined
    if (inbox) {
      if ('key' in shortcut) {
        chosen = shortcut.key === 'yes' ? inbox.yes : inbox.no
      } else {
        chosen = inbox.menu?.find(c => c.id === shortcut.index + 1)
          ?? (inbox.kind === 'approval' && shortcut.index === 0 ? inbox.yes : undefined)
          ?? (inbox.kind === 'approval' && shortcut.index === 1 ? inbox.no : undefined)
      }
    }

    if (inbox && chosen) {
      try {
        await sendAnswer(api, inbox, chosen, captureAnswer(inbox))
        recordHistorySafely({
          channel: 'typed',
          text: clipText(chosen.text, 4000),
          answer: `Sent answer to ${label}.`,
          ...(task.projectName ? { project: clipText(task.projectName, 200) } : {}),
          route: {
            kind: inbox.kind === 'approval' ? 'approval' : 'answer',
            task: clipText(label, 200),
            target: clipText(pane?.pane_name || pane?.label || label, 200),
            ...(pane?.id ? { pane: pane.id } : {}),
            ...(pane?.thread ? { conversation: clipText(pane.thread, 200) } : {}),
          },
          result: { status: 'sent' },
        })
        triggerRefresh()
        showToast(`Sent “${chosen.text}” to ${label}.`)
      } catch (err) {
        showToast(answerError(err))
      }
      return
    }

    // Fallback: open bound Answer card so showWhole / free-text asks can be reviewed safely
    setModal({ kind: 'answer', taskId: task.id })
  }

  // Shared Escape hierarchy (invoked by both keydown inside dialog and native dialog cancel)
  const handleEscape = (target: EventTarget | null) => {
    if (hasTopNestedOverlay()) return
    if (activeModal) { setModal(null); return }
    const el = target instanceof HTMLElement ? target : null
    const inInput = isEditableTarget(target)
    if (openMenu) {
      const trigger = openMenu === 'project' ? projTriggerRef.current : moreTriggerRef.current
      setOpenMenu(null)
      trigger?.focus()
      return
    }
    if (pendingConfirm) {
      setPendingConfirm(null)
      cmdRef.current?.focus()
      return
    }
    if (fridayOpen) {
      setFridayOpen(false)
      fridayTriggerRef.current?.focus()
      return
    }
    if (filterOpen && !inInput) {
      setFilterOpen(false)
      filterTriggerRef.current?.focus()
      return
    }
    if (inInput) {
      const fallback = el?.closest('.ff-filter-drawer')
        ? (filterTriggerRef.current ?? dialogRef.current)
        : dialogRef.current
      fallback?.focus({ preventScroll: true })
      return
    }
    if (effectiveLevel === 'task') {
      setLevel('floor')
      dialogRef.current?.focus({ preventScroll: true })
      return
    }
    if (scopeBayId) { setScopeBayId(null); return }
    if (effectiveLevel !== 'floor') { setLevel('floor'); return }
    closeFactory()
  }

  const onDialogCancel = (event: React.SyntheticEvent<HTMLDialogElement>) => {
    event.preventDefault()
    handleEscape(document.activeElement)
  }

  // Keyboard shortcuts (scoped cleanly so typing inside inputs never triggers floor or row keys)
  const onDialogKeyDown = (event: React.KeyboardEvent<HTMLDialogElement>) => {
    if (activeModal || event.defaultPrevented) return
    if (event.key.toLowerCase() === 'k' && (event.metaKey || event.ctrlKey) && !event.altKey && !event.shiftKey) {
      event.preventDefault()
      cmdRef.current?.focus()
      return
    }
    const target = event.target as HTMLElement | null
    const inInput = isEditableTarget(event.target)

    if (event.key === 'Escape') {
      if (hasTopNestedOverlay()) return
      event.preventDefault()
      handleEscape(event.target)
      return
    }

    // Alt+= / Alt++ and Alt+- zoom levels without unmodified single-character global shortcuts (WCAG 2.1.4)
    if (!inInput && event.altKey && !event.metaKey && !event.ctrlKey) {
      const code = event.nativeEvent.code
      if (event.key === '=' || event.key === '+' || code === 'Equal' || code === 'NumpadAdd') {
        event.preventDefault()
        zoom(1)
        return
      }
      if (event.key === '-' || event.key === '_' || code === 'Minus' || code === 'NumpadSubtract') {
        event.preventDefault()
        zoom(-1)
        return
      }
    }

    if (inInput || event.metaKey || event.ctrlKey || event.altKey) return

    // WCAG 2.1.4 focus-scoped row shortcuts (H, L, Y, N, 1-3): active ONLY when focus is inside a [data-focus-task] row
    const rowEl = target?.closest<HTMLElement>('[data-focus-task]')
    if (rowEl?.dataset.focusTask && model) {
      const focusedRowTask = model.allTasks.find(t => t.id === rowEl.dataset.focusTask) ?? null
      const shortcut = resolveRowShortcut({
        code: event.nativeEvent.code,
        key: event.key,
        ctrlKey: event.ctrlKey,
        metaKey: event.metaKey,
        altKey: event.altKey,
        shiftKey: event.shiftKey,
        repeat: event.repeat,
        isComposing: event.nativeEvent.isComposing,
        defaultPrevented: event.defaultPrevented,
        target: event.target,
      }, focusedRowTask)
      if (shortcut && focusedRowTask) {
        event.preventDefault()
        if (shortcut.action === 'handled') void handleHandled(focusedRowTask)
        else if (shortcut.action === 'later') void handleLater(focusedRowTask)
        else void handleRowAnswerShortcut(focusedRowTask, shortcut)
        return
      }
    }

    const dir = ARROWS[event.key]
    if (dir && effectiveLevel === 'floor' && target && workRef.current?.contains(target)) {
      const items = [...workRef.current.querySelectorAll<HTMLElement>('[data-nav="floor"]')].filter(el => el.getClientRects().length)
      if (!items.length) return
      event.preventDefault()
      const idx = items.indexOf(document.activeElement as HTMLElement)
      if (idx < 0) { items[0].focus(); return }
      const boxes = items.map(el => el.getBoundingClientRect())
      const next = nearest(boxes[idx], boxes, dir)
      if (next >= 0) { items[next].focus(); items[next].scrollIntoView({ block: 'nearest', inline: 'nearest' }) }
    }
  }

  const pushTurn = (who: 'you' | 'tether', text: string, taskId?: string) => {
    setTurns(prev => [...prev, { id: `${Date.now()}-${Math.random()}`, who, time: clock(Date.now()), text, taskId }].slice(-24))
  }

  const dispatchBoundSend = async (task: FloorTask, body: string, provenance: InputProvenance) => {
    setSendingCmd(true)
    const label = task.ref ?? task.id
    try {
      let sentPane: Pane | undefined
      if (task.ask?.workItem) {
        await answerItem(api, task.ask.workItem, { text: body })
      } else {
        const { pane: targetPane, allAsleep } = pickAwakeTargetPane(task)
        if (!targetPane) {
          const msg = allAsleep
            ? TAB_ASLEEP_MSG
            : `${label} has no live writable tab. Open the task to inspect or start one.`
          if (mountedRef.current) {
            pushTurn('tether', msg, task.id)
            setFridayOpen(true)
            showToast(msg)
          }
          return
        }
        sentPane = targetPane
        await sendMessage(api, {
          session: targetPane.id,
          thread: targetPane.thread ?? null,
          message: body,
          ...(targetPane.holdEpoch ? { holdEpoch: targetPane.holdEpoch } : {}),
        })
      }
      const answer = `Sent to ${label} (${task.projectName}).`
      recordHistorySafely({
        channel: provenance.channel,
        ...(provenance.source ? { source: provenance.source } : {}),
        text: clipText(`@${label} ${body}`, 4000),
        answer,
        ...(task.projectName ? { project: clipText(task.projectName, 200) } : {}),
        route: {
          kind: task.ask?.workItem ? 'work_answer' : 'send',
          task: clipText(label, 200),
          target: clipText(sentPane?.pane_name || sentPane?.label || task.agents[0]?.name || label, 200),
          ...(sentPane?.id ? { pane: sentPane.id } : {}),
          ...(sentPane?.thread ? { conversation: clipText(sentPane.thread, 200) } : {}),
        },
        result: { status: 'sent' },
      })
      triggerRefresh()
      if (!mountedRef.current) return
      pushTurn('you', `@${label} ${body}`, task.id)
      pushTurn('tether', answer, task.id)
      showToast(`Sent to ${label}.`)
    } catch (err) {
      triggerRefresh()
      if (!mountedRef.current) return
      const unknown = noResponse(err) || isUnknownDeliveryError(err)
      const msg = unknown ? DELIVERY_UNKNOWN : errorText(err)
      pushTurn('tether', unknown ? DELIVERY_UNKNOWN : `Could not send to ${label}: ${msg}`, task.id)
      setFridayOpen(true)
      showToast(msg)
    } finally {
      if (mountedRef.current) setSendingCmd(false)
    }
  }

  const runServerExecute = async (opts: {
    text: string
    displayYou: string
    targetLabel: string
    project?: string
    taskId?: string
    confirmToken?: string
    focusedPane?: string | null
    expected?: ExpectedTargetIdentity
    provenance: InputProvenance
    fallbackTask?: FloorTask
    fallbackBody?: string
  }) => {
    setSendingCmd(true)
    const opId = makeOpId()
    try {
      const res = await executeServerCommand(api, {
        text: opts.text,
        op_id: opId,
        confirm_token: opts.confirmToken,
        focused_pane: opts.focusedPane ?? undefined,
        project: opts.project,
        expected: opts.expected,
        channel: opts.provenance.channel,
        source: opts.provenance.source,
      })
      if (res?.delivery === 'unknown') {
        triggerRefresh()
        if (!mountedRef.current) return
        pushTurn('tether', DELIVERY_UNKNOWN, opts.taskId)
        setFridayOpen(true)
        showToast(DELIVERY_UNKNOWN)
        return
      }
      if (res && res.ok === false) {
        triggerRefresh()
        if (!mountedRef.current) return
        const msg = res.error || 'Command failed.'
        pushTurn('tether', msg, opts.taskId)
        setFridayOpen(true)
        showToast(msg)
        return
      }
      // Genuine command/execute payload carries `kind`; minimal fixtures return `{ ok: true }` without `kind`.
      if (res && res.ok && typeof res.kind === 'string') {
        let reply: string
        if (res.kind === 'queue_action') {
          reply = `Marked ${opts.targetLabel} ${res.action ?? 'updated'}.`
        } else if (res.kind === 'start_preview') {
          const startedName = startedTabLabel(res, opts.targetLabel)
          const proj = res.project || opts.project
          reply = `Started tab ${startedName}${proj ? ` (${proj})` : ''}.`
        } else if (res.kind === 'status') {
          reply = res.answer?.trim() || 'Checked status.'
        } else {
          reply = `Sent to ${opts.targetLabel}${opts.project ? ` (${opts.project})` : ''}.`
        }
        triggerRefresh()
        if (!mountedRef.current) return
        pushTurn('you', opts.displayYou, opts.taskId)
        pushTurn('tether', reply, opts.taskId)
        showToast(reply)
        return
      }
      // Minimal 200 stub fixture fallback (NEVER used on HTTP errors)
      if (opts.fallbackTask && opts.fallbackBody) {
        if (mountedRef.current) setSendingCmd(false)
        await dispatchBoundSend(opts.fallbackTask, opts.fallbackBody, opts.provenance)
        return
      }
      triggerRefresh()
      if (!mountedRef.current) return
      pushTurn('you', opts.displayYou, opts.taskId)
      pushTurn('tether', `Sent to ${opts.targetLabel}.`, opts.taskId)
      showToast(`Sent to ${opts.targetLabel}.`)
    } catch (err) {
      if (noResponse(err)) {
        const receipt = await fetchCommandReceipt(api, opId, abortRef.current.signal).catch(() => null)
        triggerRefresh()
        if (!mountedRef.current) return
        if (receipt?.found) {
          const recRes = isPlainObject(receipt.receipt?.result) ? receipt.receipt.result : null
          if (recRes?.delivery === 'unknown' || recRes?.ok === false) {
            const msg = recRes?.delivery === 'unknown'
              ? DELIVERY_UNKNOWN
              : (typeof recRes?.error === 'string' && recRes.error ? recRes.error : DELIVERY_UNKNOWN)
            pushTurn('tether', msg, opts.taskId)
            setFridayOpen(true)
            showToast(msg)
            return
          }
          const recProj = (typeof recRes?.project === 'string' && recRes.project) || opts.project
          const reply = recRes?.kind === 'start_preview'
            ? `Started tab ${startedTabLabel(recRes, opts.targetLabel)}${recProj ? ` (${recProj})` : ''}.`
            : recRes?.kind === 'queue_action'
              ? `Confirmed ${opts.targetLabel} marked ${typeof recRes.action === 'string' ? recRes.action : 'updated'}.`
              : `Confirmed delivered to ${opts.targetLabel}.`
          pushTurn('you', opts.displayYou, opts.taskId)
          pushTurn('tether', reply, opts.taskId)
          showToast(reply)
          return
        }
        pushTurn('tether', DELIVERY_UNKNOWN, opts.taskId)
        setFridayOpen(true)
        showToast(DELIVERY_UNKNOWN)
        return
      }
      if (isUnknownDeliveryError(err)) {
        triggerRefresh()
        if (!mountedRef.current) return
        pushTurn('tether', DELIVERY_UNKNOWN, opts.taskId)
        setFridayOpen(true)
        showToast(DELIVERY_UNKNOWN)
        return
      }
      if (err instanceof ApiError && err.status === 503) {
        const receipt = await fetchCommandReceipt(api, opId, abortRef.current.signal).catch(() => null)
        triggerRefresh()
        if (!mountedRef.current) return
        const recRes = receipt?.found && isPlainObject(receipt.receipt?.result) ? receipt.receipt.result : null
        const msg = recRes?.delivery === 'unknown' ? DELIVERY_UNKNOWN : errorText(err)
        pushTurn('tether', msg, opts.taskId)
        setFridayOpen(true)
        showToast(msg)
        return
      }
      // Surface HTTP 404/409/501/5xx directly and refresh state (NEVER fall back to dispatchBoundSend on 404)
      triggerRefresh()
      if (!mountedRef.current) return
      const msg = errorText(err)
      pushTurn('tether', msg, opts.taskId)
      setFridayOpen(true)
      showToast(msg)
    } finally {
      if (mountedRef.current) setSendingCmd(false)
    }
  }

  const parsedCmd = useMemo(
    () => model ? parseFloorCommand(cmdText, model, pinnedTargetId) : null,
    [cmdText, model, pinnedTargetId],
  )

  const handleNavigateCommand = (argRaw: string, rawInput: string) => {
    if (!model) return
    const arg = argRaw.trim()
    const lower = arg.toLowerCase()
    const task = arg ? findTaskByRef(model.allTasks, arg) : undefined
    if (task) { setLevel('task', { taskId: task.id }); showToast(`Opened ${task.ref ?? task.id}.`); return }
    if (ORDER.includes(lower as CommandLevel) && (lower !== 'task' || selectedTaskId || focusTaskId)) {
      setLevel(lower as CommandLevel, { taskId: lower === 'task' ? (selectedTaskId ?? focusTaskId) : undefined })
      return
    }
    const proj = model.projects.find(p => p.id === lower || p.name.toLowerCase().includes(lower))
    if (proj) { setFilters(f => ({ ...f, project: proj.id })); setFocusTaskId(null); showToast(`Project: ${proj.name}`); return }
    const bay = model.allBays.find(b => b.name.toLowerCase().includes(lower))
    if (bay) { setLevel('queue', { bayId: bay.id }); return }
    pushTurn('you', rawInput)
    pushTurn('tether', `No view, project, bay, or task matches “${arg}”. Try >queue, >floor, >goals, or >B286.`)
    setFridayOpen(true)
  }

  const submitCommand = async () => {
    if (!model || !parsedCmd || sendingCmd) return
    if (parsedCmd.kind === 'empty') return
    if (parsedCmd.kind === 'empty-body') { showToast(parsedCmd.hint); return }

    const raw = cmdText.trim()
    const provenance = inputProvenance
    const activeProjectFilter = filters.project !== 'all' ? filters.project : undefined
    // Derive focusedPaneId ONLY from an explicitly pinned target or active Task view (never stale focusTaskId on Floor/Goals)
    const explicitPinned = pinnedTargetId ? findTaskByRef(model.allTasks, pinnedTargetId) ?? null : null
    const focusedTaskObj = explicitPinned ?? (effectiveLevel === 'task' ? activeTask : null)
    const focusedPaneId = focusedTaskObj ? (pickAwakeTargetPane(focusedTaskObj, true).pane?.id ?? null) : null

    setCmdText('')
    setInputProvenance({ channel: 'typed' })
    if (cmdRef.current) cmdRef.current.style.height = 'auto'

    // 1. Local navigation (`> ...`)
    if (parsedCmd.kind === 'navigate') {
      handleNavigateCommand(parsedCmd.arg, raw)
      return
    }

    // 2. Explicit target send (`@B71 ...` or pinned target chip)
    if (parsedCmd.kind === 'send') {
      setPinnedTargetId(null)
      const task = parsedCmd.task
      const label = task.ref ?? task.id
      if (task.ask?.workItem) {
        await dispatchBoundSend(task, parsedCmd.body, provenance)
        return
      }
      const { pane: targetPane, allAsleep } = pickAwakeTargetPane(task)
      if (!targetPane) {
        const msg = (allAsleep || parsedCmd.asleep)
          ? TAB_ASLEEP_MSG
          : `${label} has no live writable tab. Open the task to inspect or start one.`
        pushTurn('tether', msg, task.id)
        setFridayOpen(true)
        showToast(msg)
        return
      }
      await runServerExecute({
        text: `@${targetPane.id} ${parsedCmd.body}`,
        displayYou: `@${label} ${parsedCmd.body}`,
        targetLabel: label,
        project: task.projectName,
        taskId: task.id,
        expected: paneIdentity(targetPane),
        provenance,
        fallbackTask: task,
        fallbackBody: parsedCmd.body,
      })
      return
    }

    // 3. Server-routed commands (status queries, guessed replies with HMAC confirm_token, queue actions, ambiguous, bad_target)
    const signal = abortRef.current.signal
    if (!mountedRef.current || signal.aborted) return
    setSendingCmd(true)
    let routed = null
    let routeError: unknown = null
    try {
      const candidate = await routeServerCommand(api, raw, {
        focused_pane: focusedPaneId,
        project: activeProjectFilter,
      }, signal)
      if (!mountedRef.current || signal.aborted) return
      if (candidate && typeof candidate.kind === 'string') routed = candidate
    } catch (err) {
      if (!mountedRef.current || signal.aborted) return
      routeError = err
    } finally {
      if (mountedRef.current) setSendingCmd(false)
    }
    if (!mountedRef.current || signal.aborted) return

    if (routed) {
      if (routed.kind === 'navigate') {
        handleNavigateCommand(routed.arg ?? '', raw)
        return
      }
      if (routed.needs_confirm) {
        const targetPaneId = routed.target?.pane
        const livePane = targetPaneId ? panes?.find(p => p.id === targetPaneId) : undefined
        const matchedTask = targetPaneId
          ? model.allTasks.find(t => t.ask?.pane?.id === targetPaneId || t.agents.some(a => a.pane.id === targetPaneId))
          : undefined
        const liveApproval = (livePane?.approval as Approval | null) ?? null
        const binding = isPlainObject(routed.confirm_binding) ? routed.confirm_binding : null
        const bindingThread = typeof binding?.thread === 'string' && binding.thread ? binding.thread : null
        const bindingHoldEpoch = (typeof binding?.hold_epoch === 'string' && binding.hold_epoch)
          || (typeof binding?.hold_epoch === 'number' && Number.isFinite(binding.hold_epoch))
          ? binding.hold_epoch
          : null
        const bindingAskId = typeof binding?.ask_id === 'string' && binding.ask_id ? binding.ask_id : null
        const bindingApprovalId = typeof binding?.approval_id === 'string' && binding.approval_id ? binding.approval_id : null
        setPendingConfirm({
          task: matchedTask,
          body: routed.body ?? raw,
          rawText: raw,
          readback: routed.readback,
          confirmToken: routed.confirm_token,
          targetPane: targetPaneId,
          targetName: routed.target?.name,
          targetThread: bindingThread ?? routed.target?.thread ?? livePane?.thread ?? null,
          targetHoldEpoch: bindingHoldEpoch ?? livePane?.holdEpoch ?? null,
          targetAskId: bindingAskId ?? routed.target?.ask_id ?? livePane?.ask?.id ?? null,
          targetApprovalId: bindingApprovalId ?? liveApproval?.id ?? null,
          targetProject: routed.project || activeProjectFilter,
          routeKind: routed.kind,
          action: routed.action,
          focusedPane: focusedPaneId,
          provenance,
        })
        return
      }
      if (routed.kind === 'ambiguous' && routed.candidates?.length) {
        setPendingConfirm({
          body: routed.body ?? raw,
          rawText: raw,
          readback: routed.error || 'Multiple tabs match. Pick one target before sending.',
          candidates: routed.candidates,
          routeKind: 'ambiguous',
          action: routed.action,
          provenance,
        })
        return
      }
      if (routed.kind === 'bad_target') {
        const errMsg = routed.error || (parsedCmd.kind === 'bad-target' ? parsedCmd.hint : 'No matching target.')
        pushTurn('you', raw)
        pushTurn('tether', errMsg)
        setFridayOpen(true)
        recordHistorySafely({
          channel: provenance.channel,
          ...(provenance.source ? { source: provenance.source } : {}),
          text: clipText(raw, 4000),
          answer: clipText(errMsg, 4000),
          ...(activeProjectFilter ? { project: activeProjectFilter } : {}),
          route: { kind: 'bad_target', ...(routed.ref ? { target: clipText(routed.ref, 200) } : {}) },
          result: { status: 'refused', reason: clipText(errMsg, 500) },
        })
        return
      }
      if (routed.write && !routed.needs_confirm) {
        if (!mountedRef.current || signal.aborted) return
        const targetPaneId = routed.target?.pane
        const livePane = targetPaneId ? panes?.find(p => p.id === targetPaneId) : undefined
        if (livePane && isAsleep(livePane)) {
          pushTurn('tether', TAB_ASLEEP_MSG)
          setFridayOpen(true)
          showToast(TAB_ASLEEP_MSG)
          return
        }
        const matchedTask = targetPaneId
          ? model.allTasks.find(t => t.ask?.pane?.id === targetPaneId || t.agents.some(a => a.pane.id === targetPaneId))
          : undefined
        await runServerExecute({
          text: raw,
          displayYou: raw,
          targetLabel: matchedTask?.ref ?? matchedTask?.id ?? routed.target?.name ?? targetPaneId ?? 'tab',
          project: matchedTask?.projectName ?? activeProjectFilter,
          taskId: matchedTask?.id,
          focusedPane: focusedPaneId,
          expected: paneIdentity(livePane) ?? (targetPaneId ? { pane: targetPaneId, thread: routed.target?.thread ?? undefined, ask_id: routed.target?.ask_id ?? undefined } : undefined),
          provenance,
        })
        return
      }
      // Server returned read-only status — still enforce local B356 confirm-guess for multi-word imperative replies (e.g. "yes allow")
      if (parsedCmd.kind === 'confirm-guess') {
        setPendingConfirm({
          task: parsedCmd.task,
          body: parsedCmd.body,
          rawText: raw,
          provenance,
        })
        return
      }
      const answer = routed.answer?.trim() || (parsedCmd.kind === 'status' ? answerStatusQuery(parsedCmd.query, model) : '')
      pushTurn('you', raw)
      pushTurn('tether', answer)
      setFridayOpen(true)
      recordHistorySafely({
        channel: provenance.channel,
        ...(provenance.source ? { source: provenance.source } : {}),
        text: clipText(raw, 4000),
        answer: clipText(answer, 4000),
        ...(activeProjectFilter ? { project: activeProjectFilter } : {}),
        route: { kind: 'status' },
        result: { status: 'answered' },
      })
      return
    }

    // 4. Local offline/fixture fallbacks
    if (ACTION_WRITE_CMD.test(raw)) {
      const msg = routeError ? errorText(routeError) : 'Could not route command. Try again when the server is reachable.'
      pushTurn('you', raw)
      pushTurn('tether', msg)
      setFridayOpen(true)
      showToast(msg)
      return
    }
    if (parsedCmd.kind === 'bad-target') {
      pushTurn('you', raw)
      pushTurn('tether', parsedCmd.hint)
      setFridayOpen(true)
      recordHistorySafely({
        channel: provenance.channel,
        ...(provenance.source ? { source: provenance.source } : {}),
        text: clipText(raw, 4000),
        answer: parsedCmd.hint,
        route: { kind: 'bad_target', target: parsedCmd.ref },
        result: { status: 'refused', reason: parsedCmd.hint },
      })
      return
    }
    if (parsedCmd.kind === 'status') {
      const answer = answerStatusQuery(parsedCmd.query, model)
      pushTurn('you', raw)
      pushTurn('tether', answer)
      setFridayOpen(true)
      recordHistorySafely({
        channel: provenance.channel,
        ...(provenance.source ? { source: provenance.source } : {}),
        text: clipText(raw, 4000),
        answer: clipText(answer, 4000),
        ...(activeProjectFilter ? { project: activeProjectFilter } : {}),
        route: { kind: 'status' },
        result: { status: 'answered' },
      })
      return
    }
    if (parsedCmd.kind === 'confirm-guess') {
      // B356 read-back rule: NEVER silently send to a guessed target.
      setPendingConfirm({ task: parsedCmd.task, body: parsedCmd.body, rawText: raw, provenance })
    }
  }

  // Server-persisted Goal Bay mutations with optimistic updates + Undo toast + 409 conflict refresh
  const applyGoalUndo = useCallback(async (undo: FactoryGoalUndo) => {
    const seq = ++goalsSeqRef.current
    const cur = goalsStateRef.current
    const ver = cur.synced ? cur.version : undefined
    try {
      let res
      if (undo.action === 'rename' && undo.bay_id && undo.name) {
        res = await renameFactoryBay(api, undo.bay_id, undo.name, ver)
      } else if (undo.action === 'reset_rename' && undo.bay_id) {
        res = await resetFactoryBayRename(api, undo.bay_id, ver)
      } else if (undo.action === 'move' && undo.task_id && undo.bay_id) {
        res = await moveTaskToBay(api, undo.task_id, undo.bay_id, ver)
      } else if (undo.action === 'remove_move' && undo.task_id) {
        res = await removeTaskBayOverride(api, undo.task_id, ver)
      } else if (undo.action === 'create_bay' && undo.name) {
        res = await createFactoryBay(api, undo.name, undo.project || 'all', ver)
      } else if (undo.action === 'delete_bay' && undo.bay_id) {
        res = await deleteFactoryBay(api, undo.bay_id, ver)
      } else if (undo.action === 'clear_ai_labels') {
        res = await clearFactoryAiLabels(api, ver)
      }
      if (!mountedRef.current) return
      const next = extractGoalsState(res)
      if (next && seq === goalsSeqRef.current) {
        commitGoalsState({ ...next, synced: true }, true)
      }
      if (undo.action === 'clear_ai_labels') setAutoLabelSource(undefined)
      showToast('Undone.')
    } catch (err) {
      if (!mountedRef.current) return
      if (err instanceof ApiError && err.status === 409) {
        const refreshed = await refreshGoalsFromServer(abortRef.current.signal)
        if (!mountedRef.current) return
        showToast(refreshed ? 'Goal bays changed elsewhere. Refreshed.' : errorText(err))
      } else {
        showToast(errorText(err))
      }
    }
  }, [api, commitGoalsState, refreshGoalsFromServer, showToast])

  const handleRenameBay = async (bayId: string, nextName: string) => {
    const seq = ++goalsSeqRef.current
    const prev = goalsStateRef.current
    const prevName = prev.renames[bayId]
    const optimisticRenames = { ...prev.renames, [bayId]: nextName }
    commitGoalsState({ ...prev, renames: optimisticRenames }, true)

    const revertLocal = (toastMsg?: string) => {
      ++goalsSeqRef.current
      updateGoalsState(cur => {
        if (cur.renames[bayId] !== nextName) return cur
        const nextRenames = { ...cur.renames }
        if (prevName === undefined) delete nextRenames[bayId]
        else nextRenames[bayId] = prevName
        return { ...cur, renames: nextRenames }
      }, true)
      if (toastMsg) showToast(toastMsg)
    }

    try {
      const res = await renameFactoryBay(api, bayId, nextName, prev.synced ? prev.version : undefined)
      if (!mountedRef.current) return
      const serverState = extractGoalsState(res)
      if (serverState) {
        if (seq === goalsSeqRef.current) {
          commitGoalsState({ ...serverState, synced: true }, true)
        }
        showToast(
          `Bay renamed to “${nextName}”.`,
          res?.undo ? { onUndo: () => void applyGoalUndo(res.undo!) } : undefined,
        )
      } else {
        showToast(`Bay renamed to “${nextName}”.`, { onUndo: () => revertLocal('Bay rename undone.') })
      }
    } catch (err) {
      if (!mountedRef.current) return
      if (err instanceof ApiError && err.status === 409) {
        const refreshed = await refreshGoalsFromServer(abortRef.current.signal)
        if (!mountedRef.current) return
        if (refreshed) {
          showToast('Goal bays changed elsewhere. Refreshed.')
        } else {
          revertLocal()
          showToast(errorText(err))
        }
      } else if ((err instanceof ApiError && (err.status === 403 || err.status === 404)) || noResponse(err)) {
        showToast('Server unreachable: renamed on this browser only; will not sync', {
          onUndo: () => revertLocal('Bay rename undone.'),
        })
      } else {
        revertLocal()
        showToast(errorText(err))
      }
    }
  }

  const handleMoveTask = async (taskId: string, bayId: string) => {
    const seq = ++goalsSeqRef.current
    const prev = goalsStateRef.current
    const prevMove = prev.moves[taskId]
    const targetBayName = taskBayOptions.find(b => b.id === bayId)?.name ?? bayId
    commitGoalsState({ ...prev, moves: { ...prev.moves, [taskId]: bayId } })

    const revertLocal = (toastMsg?: string) => {
      ++goalsSeqRef.current
      updateGoalsState(cur => {
        if (cur.moves[taskId] !== bayId) return cur
        const nextMoves = { ...cur.moves }
        if (prevMove === undefined) delete nextMoves[taskId]
        else nextMoves[taskId] = prevMove
        return { ...cur, moves: nextMoves }
      })
      if (toastMsg) showToast(toastMsg)
    }

    try {
      const res = await moveTaskToBay(api, taskId, bayId, prev.synced ? prev.version : undefined)
      if (!mountedRef.current) return
      const serverState = extractGoalsState(res)
      if (serverState) {
        if (seq === goalsSeqRef.current) {
          commitGoalsState({ ...serverState, synced: true })
        }
        showToast(
          `Moved ${taskId} to ${targetBayName}.`,
          res?.undo ? { onUndo: () => void applyGoalUndo(res.undo!) } : undefined,
        )
      } else {
        showToast(`Moved ${taskId} to ${targetBayName}.`, { onUndo: () => revertLocal('Task move undone.') })
      }
    } catch (err) {
      if (!mountedRef.current) return
      if (err instanceof ApiError && err.status === 409) {
        const refreshed = await refreshGoalsFromServer(abortRef.current.signal)
        if (!mountedRef.current) return
        if (refreshed) {
          showToast('Goal bays changed elsewhere. Refreshed.')
        } else {
          revertLocal()
          showToast(errorText(err))
        }
      } else {
        // Moves are server-persisted only (not stored in localStorage); revert optimistic edit honestly
        revertLocal()
        showToast(errorText(err))
      }
    }
  }

  const handleRemoveOverride = async (taskId: string) => {
    const seq = ++goalsSeqRef.current
    const prev = goalsStateRef.current
    const prevMove = prev.moves[taskId]
    const optimisticMoves = { ...prev.moves }
    delete optimisticMoves[taskId]
    commitGoalsState({ ...prev, moves: optimisticMoves })

    const revertLocal = (toastMsg?: string) => {
      ++goalsSeqRef.current
      updateGoalsState(cur => {
        if (cur.moves[taskId] !== undefined) return cur
        const nextMoves = { ...cur.moves }
        if (prevMove === undefined) delete nextMoves[taskId]
        else nextMoves[taskId] = prevMove
        return { ...cur, moves: nextMoves }
      })
      if (toastMsg) showToast(toastMsg)
    }

    try {
      const res = await removeTaskBayOverride(api, taskId, prev.synced ? prev.version : undefined)
      if (!mountedRef.current) return
      const serverState = extractGoalsState(res)
      if (serverState) {
        if (seq === goalsSeqRef.current) {
          commitGoalsState({ ...serverState, synced: true })
        }
        showToast(
          `Returned ${taskId} to its default bay.`,
          res?.undo ? { onUndo: () => void applyGoalUndo(res.undo!) } : undefined,
        )
      } else {
        showToast(`Returned ${taskId} to its default bay.`, prevMove ? { onUndo: () => revertLocal('Override restored.') } : undefined)
      }
    } catch (err) {
      if (!mountedRef.current) return
      if (err instanceof ApiError && err.status === 409) {
        const refreshed = await refreshGoalsFromServer(abortRef.current.signal)
        if (!mountedRef.current) return
        if (refreshed) {
          showToast('Goal bays changed elsewhere. Refreshed.')
        } else {
          revertLocal()
          showToast(errorText(err))
        }
      } else {
        revertLocal()
        showToast(errorText(err))
      }
    }
  }

  const handleClearAiLabels = useCallback(async () => {
    const seq = ++goalsSeqRef.current
    const cur = goalsStateRef.current
    const ver = cur.synced ? cur.version : undefined
    try {
      const res = await clearFactoryAiLabels(api, ver)
      if (!mountedRef.current) return
      const next = extractGoalsState(res)
      if (next) {
        if (seq === goalsSeqRef.current) {
          commitGoalsState({ ...next, synced: true }, true)
        } else {
          void refreshGoalsFromServer(abortRef.current.signal)
        }
        setAutoLabelSource(undefined)
        showToast('Cleared AI bay labels.')
      } else {
        showToast('Could not clear AI bay labels.')
      }
    } catch (err) {
      if (!mountedRef.current) return
      if (err instanceof ApiError && err.status === 409) {
        const refreshed = await refreshGoalsFromServer(abortRef.current.signal)
        if (!mountedRef.current) return
        showToast(refreshed ? 'Goal bays changed elsewhere. Refreshed.' : errorText(err))
      } else {
        showToast(errorText(err))
      }
    }
  }, [api, commitGoalsState, refreshGoalsFromServer, showToast])

  const handleAutoLabelBays = useCallback(async () => {
    if (!model || !model.allBays.length || autoLabelBusyRef.current) return
    autoLabelBusyRef.current = true
    setAutoLabelBusy(true)
    const seq = ++goalsSeqRef.current
    const cur = goalsStateRef.current
    const payload = serializeBaysForLabeling(model.allBays, cur.renames)
    try {
      const res = await suggestFactoryBayLabels(api, payload, {
        version: cur.synced ? cur.version : undefined,
      })
      if (!mountedRef.current) return
      const serverState = extractGoalsState(res)
      if (!serverState) {
        showToast('Could not update goal bay labels.')
        return
      }
      if (seq === goalsSeqRef.current) {
        commitGoalsState({ ...serverState, synced: true }, true)
      } else {
        void refreshGoalsFromServer(abortRef.current.signal)
      }
      const source = typeof res?.source === 'string' && res.source.trim()
        ? res.source.trim()
        : Object.values(serverState.ai_labels)[0]?.source
      setAutoLabelSource(source)
      const hasLabels = Object.keys(serverState.ai_labels).length > 0
      showToast(
        source === 'rules'
          ? 'Updated goal bay labels and summaries using rules.'
          : 'Updated goal bay labels and summaries.',
        hasLabels ? { onUndo: () => void handleClearAiLabels() } : undefined,
      )
    } catch (err) {
      if (!mountedRef.current) return
      if (err instanceof ApiError && err.status === 409) {
        const refreshed = await refreshGoalsFromServer(abortRef.current.signal)
        if (!mountedRef.current) return
        showToast(refreshed ? 'Goal bays changed elsewhere. Refreshed.' : errorText(err))
      } else if (noResponse(err)) {
        showToast('Server unreachable: could not auto-label goal bays.')
      } else {
        showToast(errorText(err))
      }
    } finally {
      autoLabelBusyRef.current = false
      if (mountedRef.current) setAutoLabelBusy(false)
    }
  }, [api, commitGoalsState, handleClearAiLabels, model, refreshGoalsFromServer, showToast])

  const effectiveAutoLabelSource = useMemo(() => {
    const entries = Object.values(goalsState.ai_labels)
    if (!entries.length) return undefined
    return autoLabelSource || entries[0]?.source || undefined
  }, [goalsState.ai_labels, autoLabelSource])

  const resetFilters = () => {
    setFilters(DEFAULT_FILTERS)
    setScopeBayId(null)
    setFocusTaskId(null)
  }

  const filterBadge = activeFilterCount(filters)
  const hasAnyFilter = filterBadge > 0 || filters.project !== 'all'
  const activeProject = model?.projects.find(p => p.id === filters.project) ?? { id: 'all', name: 'All projects', blocked: 0, asks: 0, total: 0 }
  const dataAge = factoryPoll.at ? now - factoryPoll.at : 0
  const pinnedTask = pinnedTargetId && model ? findTaskByRef(model.allTasks, pinnedTargetId) ?? null : null
  const surface = effectiveLevel === 'floor' ? 'gantry' : 'list'
  const titlebar = useTitlebarGeometry()
  const titlebarStyle = useMemo<CSSProperties | undefined>(() => (titlebar ? {
    '--ff-wco-l': `${titlebar.left}px`,
    '--ff-wco-r': `${titlebar.right}px`,
    '--ff-wco-h': `${titlebar.height}px`,
  } as CSSProperties : undefined), [titlebar])

  useEffect(() => {
    if (!titlebar) return
    const metas = Array.from(document.querySelectorAll<HTMLMetaElement>('meta[name="theme-color"]'))
    if (!metas.length) return
    const prev = metas.map(m => m.content)
    const colour = surface === 'gantry' ? '#0c1015' : listTheme === 'light' ? '#f7f5f0' : '#10141b'
    metas.forEach(m => { if (m.content !== colour) m.content = colour })
    return () => { metas.forEach((m, i) => { m.content = prev[i] }) }
  }, [titlebar, surface, listTheme])

  const isListening = dictation.listening || offlineRecording
  const isConverting = dictation.transcribing || retryingDraft
  const showVoiceBar = isListening || isConverting || Boolean(voiceDraft) || Boolean(dictation.error) || Boolean(voiceNotice)

  return createPortal(
    <dialog
      ref={dialogRef}
      className="factory"
      tabIndex={-1}
      aria-label="Factory view"
      data-surface={surface}
      data-list-theme={listTheme}
      data-wall={wallMode ? 'true' : 'false'}
      data-paused={paused ? 'true' : 'false'}
      data-wco={titlebar ? 'true' : undefined}
      style={titlebarStyle}
      onCancel={onDialogCancel}
      onKeyDown={onDialogKeyDown}
    >
      <div className="ff-shell" inert={activeModal !== null || undefined}>
        {/* ==================== SINGLE CALM HEADER ==================== */}
        <header className="ff-top">
          <div className="ff-brand">
            <h1>Tether</h1>
            <span className="ff-slash" aria-hidden="true">/</span>
            <div className="ff-proj-wrap">
              <button
                ref={projTriggerRef}
                type="button"
                className="ff-proj-trigger"
                aria-haspopup="menu"
                aria-expanded={openMenu === 'project'}
                onClick={() => setOpenMenu(cur => cur === 'project' ? null : 'project')}
              >
                <span>{activeProject.name}</span>
                {model && model.otherProjectBlocked > 0 && (
                  <span className="ff-pt-alert" title={`${model.otherProjectBlocked} blocked in another project`}>
                    +{model.otherProjectBlocked}!
                  </span>
                )}
                <ChevronDown size={14} className="ff-chev" aria-hidden="true" />
              </button>

              {openMenu === 'project' && model && <div
                ref={projMenuRef}
                className="ff-menu ff-proj-menu"
                role="menu"
                aria-label="Choose project"
                onKeyDown={e => onMenuKeyDown('project', e)}
              >
                {model.projects.map(p => <button
                  key={p.id}
                  type="button"
                  className="ff-proj-opt"
                  role="menuitemradio"
                  aria-checked={filters.project === p.id}
                  onClick={() => {
                    setFilters(f => ({ ...f, project: p.id }))
                    setScopeBayId(null)
                    setFocusTaskId(null)
                    setOpenMenu(null)
                    projTriggerRef.current?.focus()
                  }}
                >
                  <span>{p.name}</span>
                  <span className="ff-po-meta">
                    {p.blocked > 0 && <span className="ff-po-blk">{p.blocked}!</span>}
                    {p.asks > 0 && <span className="ff-po-ask">{p.asks}</span>}
                    <span>{p.total}</span>
                  </span>
                </button>)}
              </div>}
            </div>
          </div>

          {model && <div className="ff-counts" aria-live="polite">
            <span className={`ff-count is-blocked${model.counts.blocked === 0 ? ' is-zero' : ''}`}><OctagonX size={13} aria-hidden="true" /><b>{model.counts.blocked}</b> blocked</span>
            <span className={`ff-count is-ask${model.counts.asks === 0 ? ' is-zero' : ''}`}><MessageSquare size={13} aria-hidden="true" /><b>{model.counts.asks}</b> ask you</span>
            <span className={`ff-count is-working${model.counts.working === 0 ? ' is-zero' : ''}`}><b>{model.counts.working}</b> working</span>
            {model.counts.asleep > 0 && <span className="ff-count is-sleep"><b>{model.counts.asleep}</b> asleep</span>}
          </div>}

          <div className="ff-spacer" />

          <nav className="ff-levels" aria-label="View level">
            <button type="button" aria-pressed={effectiveLevel === 'queue'} onClick={() => setLevel('queue')}>Queue</button>
            <button type="button" aria-pressed={effectiveLevel === 'floor'} onClick={() => setLevel('floor')}>Floor</button>
            <button type="button" aria-pressed={effectiveLevel === 'goals'} onClick={() => setLevel('goals')}>Goals</button>
            <button
              type="button"
              aria-pressed={effectiveLevel === 'task'}
              disabled={!selectedTaskId && !focusTaskId}
              onClick={() => {
                const target = selectedTaskId ?? focusTaskId
                if (target) setLevel('task', { taskId: target })
              }}
            >
              Task
            </button>
          </nav>

          <div className="ff-tools">
            <button
              ref={filterTriggerRef}
              type="button"
              className={`ff-tool${filterBadge > 0 ? ' is-filter-on' : ''}`}
              aria-expanded={filterOpen}
              aria-label={filterBadge ? `View filters (${filterBadge} active)` : 'View filters'}
              onClick={() => setFilterOpen(v => !v)}
            >
              <ListFilter size={16} aria-hidden="true" />
              {filterBadge > 0 && <span className="ff-t-badge">{filterBadge}</span>}
            </button>

            <button
              type="button"
              className={`ff-tool ff-sound-btn${soundPrefs.master ? ' is-sound-on' : ''}${chimeFlash ? ' is-flash' : ''}`}
              aria-haspopup="dialog"
              aria-label={`Sound alerts: ${soundPrefs.master ? 'on' : 'off'}`}
              onClick={() => { unlockFactoryAudio(); setModal({ kind: 'sound' }) }}
            >
              {soundPrefs.master ? <Volume2 size={16} aria-hidden="true" /> : <VolumeX size={16} aria-hidden="true" />}
              <span className="ff-sound-dot" aria-hidden="true" />
            </button>

            {canFullscreen && <button
              type="button"
              className="ff-tool"
              aria-pressed={fullscreen}
              aria-label="Fullscreen"
              onClick={toggleFullscreen}
            >
              {fullscreen ? <Minimize2 size={16} aria-hidden="true" /> : <Maximize2 size={16} aria-hidden="true" />}
            </button>}

            <div className="ff-more-wrap">
              <button
                ref={moreTriggerRef}
                type="button"
                className="ff-tool"
                aria-haspopup="menu"
                aria-expanded={openMenu === 'more'}
                aria-label="View options: wall mode, pause, theme, legend"
                onClick={() => setOpenMenu(cur => cur === 'more' ? null : 'more')}
              >
                <MoreVertical size={16} aria-hidden="true" />
              </button>

              {openMenu === 'more' && <div
                ref={moreMenuRef}
                className="ff-menu ff-more-menu"
                role="menu"
                aria-label="View options"
                onKeyDown={e => onMenuKeyDown('more', e)}
              >
                <button
                  type="button"
                  className="ff-menu-item"
                  role="menuitemcheckbox"
                  aria-checked={wallMode}
                  onClick={() => {
                    const next = !wallMode
                    setWallMode(next)
                    if (next && effectiveLevel !== 'floor') setLevel('floor')
                    setOpenMenu(null)
                    moreTriggerRef.current?.focus()
                    showToast(next ? 'Wall display mode on.' : 'Wall display mode off.')
                  }}
                >
                  <span>Wall display mode</span>
                  <span className="ff-mi-val">{wallMode ? 'On' : 'Off'}</span>
                </button>
                <button
                  type="button"
                  className="ff-menu-item"
                  role="menuitemcheckbox"
                  aria-checked={paused}
                  onClick={() => {
                    setPaused(p => !p)
                    setOpenMenu(null)
                    moreTriggerRef.current?.focus()
                  }}
                >
                  <span>Pause floor motion</span>
                  <span className="ff-mi-val">{paused ? 'Paused' : 'Live'}</span>
                </button>
                <button
                  type="button"
                  className="ff-menu-item"
                  role="menuitem"
                  title="Applies to Queue, Goals, and Task views. Floor always stays night-shift dark."
                  onClick={() => {
                    const next = listTheme === 'dark' ? 'light' : 'dark'
                    setListTheme(next)
                    setOpenMenu(null)
                    moreTriggerRef.current?.focus()
                    showToast(`List views set to Tether ${next}. Floor stays night-shift dark.`)
                  }}
                >
                  <span>List theme</span>
                  <span className="ff-mi-val">{listTheme === 'dark' ? 'Dark' : 'Light'}</span>
                </button>
                <button
                  type="button"
                  className="ff-menu-item"
                  role="menuitem"
                  onClick={() => {
                    setOpenMenu(null)
                    moreTriggerRef.current?.focus()
                    setModal({ kind: 'legend' })
                  }}
                >
                  <span>Legend &amp; shortcuts</span>
                  <span className="ff-mi-val">?</span>
                </button>
              </div>}
            </div>

            <button
              type="button"
              className="ff-tool ff-close-btn"
              aria-label="Close the Factory view"
              onClick={closeFactory}
            >
              <X size={16} aria-hidden="true" />
            </button>
          </div>
        </header>

        {/* ==================== ON-DEMAND FILTER DRAWER (HIDDEN AT REST) ==================== */}
        {filterOpen && <div className="ff-filter-drawer" role="region" aria-label="View filters">
          <label className="visually-hidden" htmlFor="ff-quick-filter">Filter displayed tasks</label>
          <input
            ref={quickFilterRef}
            id="ff-quick-filter"
            className="ff-quick-filter"
            type="search"
            value={filters.query}
            placeholder="Filter ID, title, tab…"
            onChange={e => setFilters(f => ({ ...f, query: e.target.value }))}
          />

          <div className="ff-fgroup" role="group" aria-label="Filter by state">
            <span className="ff-flbl">State</span>
            {([
              ['all', 'All'], ['needs', 'Needs you'], ['working', 'Working'],
              ['problem', 'Problems'], ['asleep', 'Asleep'], ['done', 'Done'],
            ] as [StateFilter, string][]).map(([val, lbl]) => <button
              key={val}
              type="button"
              className="ff-fchip"
              aria-pressed={filters.state === val}
              onClick={() => setFilters(f => ({ ...f, state: val }))}
            >{lbl}</button>)}
          </div>

          <div className="ff-fgroup" role="group" aria-label="Filter by agent">
            <span className="ff-flbl">Agent</span>
            {([
              ['all', 'All'], ['claude', 'Claude'], ['codex', 'Codex'],
              ['antigravity', 'Antigravity'], ['review', 'In review'],
            ] as [AgentFilter, string][]).map(([val, lbl]) => <button
              key={val}
              type="button"
              className="ff-fchip"
              aria-pressed={filters.agent === val}
              onClick={() => setFilters(f => ({ ...f, agent: val }))}
            >{lbl}</button>)}
          </div>

          <div className="ff-fgroup" role="group" aria-label="Done window">
            <span className="ff-flbl">Done</span>
            {([['today', 'Today'], ['48h', '48 h'], ['7d', '7 d']] as [DoneWindow, string][]).map(([val, lbl]) => <button
              key={val}
              type="button"
              className="ff-fchip"
              aria-pressed={filters.doneWindow === val}
              onClick={() => setFilters(f => ({ ...f, doneWindow: val }))}
            >{lbl}</button>)}
          </div>

          <button
            type="button"
            className="ff-fchip"
            aria-pressed={filters.hideQuiet}
            onClick={() => setFilters(f => ({ ...f, hideQuiet: !f.hideQuiet }))}
          >Hide quiet bays</button>

          {hasAnyFilter && <button type="button" className="ff-btn quiet sm ff-reset-btn" onClick={resetFilters}>Reset filters</button>}
        </div>}

        {/* ==================== SLEEK CALL STRIP (NO SCROLLBAR) ==================== */}
        {model && <div className={`ff-calls-wrap${callsOverflow ? ' is-overflowing' : ''}${callsAtEnd ? ' is-at-end' : ''}`}>
          <div
            ref={callsRef}
            className={`ff-calls${callsOverflow ? ' has-overflow' : ''}${callsAtEnd ? ' at-end' : ''}`}
            role="region"
            aria-label="Needs you"
            onScroll={updateCallsOverflow}
          >
            {model.calls.length ? model.calls.map(t => {
              const ask = t.ask!
              const lead = ask.pane ? t.agents.find(a => a.pane.id === ask.pane!.id) ?? t.agents[0] : t.agents[0]
              return <button
                key={t.id}
                type="button"
                className={`ff-call is-${ask.kind}`}
                onClick={() => setModal({ kind: 'answer', taskId: t.id })}
                aria-label={`${ask.kind === 'blocked' ? 'Blocked prompt' : 'Asks you'}: ${t.ref ?? t.id} ${lead?.name ?? t.shortTitle}. Open answer card.`}
              >
                {ask.kind === 'blocked' ? <OctagonX size={14} aria-hidden="true" /> : <MessageSquare size={14} aria-hidden="true" />}
                <span className="ff-call-id">{t.ref ?? t.id}</span>
                <span className="ff-call-t">{ask.kind === 'blocked' ? 'Blocked · ' : ''}{lead?.name ?? t.shortTitle}</span>
                <span className="ff-call-age">{agoCall(ask.since, now)}</span>
              </button>
            }) : (
              <span className="ff-calls-empty">Nothing waits on you{filters.project !== 'all' ? ` in ${activeProject.name}` : ''}. The floor runs on its own.</span>
            )}
          </div>
          <button
            type="button"
            className="ff-calls-more"
            aria-label="Scroll to more items needing you"
            onClick={() => callsRef.current?.scrollBy({ left: 220, behavior: reduced() ? 'auto' : 'smooth' })}
          >
            More ›
          </button>
        </div>}

        {/* Stale / network notices */}
        {factoryPoll.error && model && <p className="ff-stale" role="alert">
          {factoryPoll.offline
            ? `Offline: ${factoryPoll.error}`
            : `Could not refresh factory data: ${factoryPoll.error}`}
          {factoryPoll.at ? ` Shown from ${whenClock(factoryPoll.at)}.` : ''}
        </p>}
        {!factoryPoll.error && dataAge > STALE_MS && model && <p className="ff-stale" role="status">
          The data is late. Shown from {whenClock(factoryPoll.at)}.
        </p>}
        {backlogPoll.error && model && <p className="ff-stale" role="alert">
          {backlogPoll.offline
            ? `Backlog offline: ${backlogPoll.error}`
            : `Backlog could not refresh: ${backlogPoll.error}`}
          {backlogPoll.at ? ` Shown from ${whenClock(backlogPoll.at)}.` : ''}
        </p>}

        {/* Buffered live updates bar (only appears when incoming updates are held during active interaction) */}
        {pendingUpdates > 0 && <div className="ff-updates-bar" role="status" aria-live="polite">
          <span>{pendingUpdates === 1 ? '1 new update ready' : `${pendingUpdates} new updates ready`}</span>
          <button type="button" className="ff-btn ask-primary sm" onClick={handleShowUpdates}>Show</button>
        </div>}

        {/* ==================== MAIN FULL-WIDTH WORK AREA ==================== */}
        <main
          ref={workRef}
          className="ff-work"
          aria-label="Command center work area"
          onFocusCapture={() => setWorkFocused(true)}
          onBlurCapture={e => {
            if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setWorkFocused(false)
          }}
        >
          <canvas ref={canvasRef} className="ff-atmo" aria-hidden="true" />
          <div ref={viewRef} className="ff-view">
            {!model && factoryPoll.error ? (
              <div className="ff-empty-card" role="alert">
                <h3>{factoryPoll.offline ? 'The server does not answer' : 'Could not load the factory floor'}</h3>
                <p>{factoryPoll.error} The view retries automatically.</p>
              </div>
            ) : !model ? (
              <p className="ff-loading" role="status">Loading the factory floor…</p>
            ) : effectiveLevel === 'queue' ? (
              <QueueView
                model={model}
                projectName={activeProject.name}
                scopeBayId={scopeBayId}
                sweep={factoryPoll.data?.sweep}
                collisions={factoryPoll.data?.collisions}
                stalls={factoryPoll.data?.stalls}
                now={now}
                hasFilters={hasAnyFilter}
                onClearBayScope={() => setScopeBayId(null)}
                onOpenTask={id => setLevel('task', { taskId: id })}
                onAnswer={t => setModal({ kind: 'answer', taskId: t.id })}
                onTarget={t => { setPinnedTargetId(t.id); cmdRef.current?.focus() }}
                onHandled={t => void handleHandled(t)}
                onLater={t => void handleLater(t)}
                onBackFromLater={t => void handleBackFromLater(t)}
                onFocusTask={t => setFocusTaskId(t.id)}
                onResetFilters={resetFilters}
              />
            ) : effectiveLevel === 'goals' ? (
              <GoalsView
                model={model}
                projectName={activeProject.name}
                now={now}
                hasFilters={hasAnyFilter}
                onOpenBay={bayId => setLevel('queue', { bayId })}
                onRenameBay={(bayId, nextName) => void handleRenameBay(bayId, nextName)}
                onResetFilters={resetFilters}
                onAutoLabelBays={() => void handleAutoLabelBays()}
                autoLabelBusy={autoLabelBusy}
                autoLabelSource={effectiveAutoLabelSource}
              />
            ) : effectiveLevel === 'task' && activeTask ? (
              <TaskView
                api={api}
                task={activeTask}
                history={history[activeTask.id] ?? []}
                now={now}
                bays={taskBayOptions}
                onMoveTask={(taskId, bayId) => void handleMoveTask(taskId, bayId)}
                onRemoveOverride={taskId => void handleRemoveOverride(taskId)}
                onOpenPane={pane => { onOpen(pane); closeFactory() }}
                onAnswer={t => setModal({ kind: 'answer', taskId: t.id })}
                onTarget={t => { setPinnedTargetId(t.id); cmdRef.current?.focus() }}
                onRefresh={triggerRefresh}
                onBack={() => setLevel('floor')}
              />
            ) : (
              <FloorView
                model={model}
                projectName={activeProject.name}
                sweep={factoryPoll.data?.sweep}
                collisions={factoryPoll.data?.collisions}
                stalls={factoryPoll.data?.stalls}
                moved={moved}
                now={now}
                hasFilters={hasAnyFilter}
                onOpenTask={id => setLevel('task', { taskId: id })}
                onOpenBay={bayId => setLevel('queue', { bayId })}
                onAnswer={t => setModal({ kind: 'answer', taskId: t.id })}
                onResetFilters={resetFilters}
              />
            )}
          </div>
        </main>

        {/* ==================== COMMON BOTTOM FRIDAY + COMMAND BAR ==================== */}
        <footer className="ff-dock" aria-label="Command and Friday bar">
          {pendingConfirm && <div className="ff-confirm-card" role="region" aria-label="Confirm write target">
            <div className="ff-cc-head">
              {pendingConfirm.candidates ? 'Choose target tab' : 'Read-back required before sending'}
            </div>
            <div className="ff-cc-body">
              {pendingConfirm.readback ? pendingConfirm.readback : <>
                Target: <b>{pendingConfirm.task?.ref ?? pendingConfirm.task?.id ?? pendingConfirm.targetName ?? pendingConfirm.targetPane}</b>
                {pendingConfirm.task && <> ({pendingConfirm.task.projectName})</>}
                {(pendingConfirm.task?.ask?.pane?.id ?? pendingConfirm.targetPane) && <> · <code>{pendingConfirm.task?.ask?.pane?.id ?? pendingConfirm.targetPane}</code></>}
                {': '}send “{pendingConfirm.body}”?
              </>}
            </div>
            {pendingConfirm.candidates ? <div className="ff-cc-acts ff-confirm-candidates">
              {pendingConfirm.candidates.map(cand => <button
                key={cand.pane}
                type="button"
                className="ff-btn sm"
                disabled={sendingCmd}
                onClick={() => {
                  const cfg = pendingConfirm
                  setPendingConfirm(null)
                  setPinnedTargetId(null)
                  if (cfg.routeKind === 'ambiguous' && (cfg.action === 'handled' || cfg.action === 'later')) {
                    const livePane = panes?.find(p => p.id === cand.pane)
                    if (livePane && isAsleep(livePane)) {
                      pushTurn('tether', TAB_ASLEEP_MSG)
                      setFridayOpen(true)
                      showToast(TAB_ASLEEP_MSG)
                      return
                    }
                    const matchedTask = model?.allTasks.find(t => t.ask?.pane?.id === cand.pane || t.agents.some(a => a.pane.id === cand.pane))
                    void runServerExecute({
                      text: cfg.action,
                      displayYou: `${cfg.action} (${cand.name || cand.pane})`,
                      targetLabel: matchedTask?.ref ?? matchedTask?.id ?? cand.name ?? cand.pane,
                      project: matchedTask?.projectName ?? (filters.project !== 'all' ? filters.project : undefined),
                      taskId: matchedTask?.id,
                      focusedPane: cand.pane,
                      expected: paneIdentity(livePane) ?? {
                        pane: cand.pane,
                        thread: cand.thread ?? undefined,
                        ask_id: cand.ask_id ?? undefined,
                      },
                      provenance: cfg.provenance,
                    })
                    return
                  }
                  setCmdText(`@${cand.pane} ${cfg.body}`)
                  cmdRef.current?.focus()
                }}
              >
                {cand.name} ({cand.pane})
              </button>)}
              <button
                type="button"
                className="ff-btn quiet sm"
                onClick={() => { setPendingConfirm(null); cmdRef.current?.focus() }}
              >
                Cancel
              </button>
            </div> : <div className="ff-cc-acts">
              <button
                type="button"
                className="ff-btn primary sm"
                disabled={sendingCmd}
                onClick={() => {
                  const cfg = pendingConfirm
                  setPendingConfirm(null)
                  if (cfg.confirmToken) {
                    const label = cfg.task?.ref ?? cfg.task?.id ?? cfg.targetName ?? cfg.targetPane
                      ?? (cfg.routeKind === 'start_preview' ? cfg.body : 'tab')
                    void runServerExecute({
                      text: cfg.rawText,
                      displayYou: cfg.rawText,
                      targetLabel: label,
                      project: cfg.targetProject ?? cfg.task?.projectName ?? (filters.project !== 'all' ? filters.project : undefined),
                      taskId: cfg.task?.id,
                      confirmToken: cfg.confirmToken,
                      focusedPane: cfg.focusedPane,
                      expected: cfg.targetPane ? {
                        pane: cfg.targetPane,
                        thread: cfg.targetThread ?? undefined,
                        hold_epoch: cfg.targetHoldEpoch ?? undefined,
                        ask_id: cfg.targetAskId ?? undefined,
                        approval_id: cfg.targetApprovalId ?? undefined,
                      } : undefined,
                      provenance: cfg.provenance,
                    })
                  } else if (cfg.task) {
                    void dispatchBoundSend(cfg.task, cfg.body, cfg.provenance)
                  }
                }}
              >
                {pendingConfirm.routeKind === 'start_preview' ? 'Yes, start' : pendingConfirm.routeKind === 'queue_action' ? 'Yes, confirm' : 'Yes, send'}
              </button>
              <button
                type="button"
                className="ff-btn quiet sm"
                onClick={() => {
                  const cfg = pendingConfirm
                  setPendingConfirm(null)
                  recordHistorySafely({
                    channel: cfg.provenance.channel,
                    ...(cfg.provenance.source ? { source: cfg.provenance.source } : {}),
                    text: clipText(cfg.rawText, 4000),
                    route: {
                      kind: cfg.routeKind || 'send',
                      ...(cfg.task?.ref ? { task: clipText(cfg.task.ref, 200) } : {}),
                      ...(cfg.targetPane ? { pane: cfg.targetPane } : {}),
                    },
                    result: { status: 'cancelled', reason: 'Cancelled before sending.' },
                  })
                  cmdRef.current?.focus()
                }}
              >
                Cancel
              </button>
            </div>}
          </div>}

          {showVoiceBar && <div
            className={`ff-voice-bar${isListening ? ' is-live' : (voiceNotice || dictation.error) ? ' is-error' : voiceDraft ? ' is-draft' : ''}`}
            role={dictation.error || voiceNotice ? 'alert' : 'status'}
          >
            <span className="ff-voice-bar-msg">
              {offlineRecording
                ? `Recording offline draft · ${offlineSeconds}s`
                : dictation.preparing ? 'Starting the mic…' : dictation.listening
                  ? `Listening (${dictation.source === 'server' ? 'server' : 'browser'}) · ${dictation.seconds}s`
                  : isConverting
                    ? 'Converting recording…'
                    : voiceNotice
                      ? voiceNotice
                      : voiceDraft
                        ? `${voiceDraftSaved ? 'Saved voice draft' : 'Unsaved voice recording'} (${voiceDraft.status === 'offline' ? 'offline' : 'conversion failed'})${voiceDraft.error ? `: ${voiceDraft.error}` : ''}`
                        : dictation.error}
            </span>
            <div className="ff-voice-bar-acts">
              {offlineRecording && <button type="button" className="ff-btn primary sm" onClick={stopOfflineVoiceBackup}>Stop &amp; save</button>}
              {dictation.listening && <button type="button" className="ff-btn primary sm" onClick={() => dictation.stop()}>Stop</button>}
              {dictation.transcribing && <button type="button" className="ff-btn quiet sm" onClick={() => dictation.cancelConverting()}>Cancel</button>}
              {voiceDraft && !isListening && <>
                <button type="button" className="ff-btn primary sm" disabled={retryingDraft} onClick={() => void handleRetryVoiceDraft()}>
                  <RotateCw size={13} aria-hidden="true" />{retryingDraft ? 'Converting…' : 'Retry'}
                </button>
                <button type="button" className="ff-btn quiet sm" disabled={retryingDraft} onClick={() => void handleDeleteVoiceDraft()}>
                  <Trash2 size={13} aria-hidden="true" />Delete
                </button>
              </>}
              {!isListening && !isConverting && !voiceDraft && (dictation.error || voiceNotice) && (
                <button type="button" className="ff-btn quiet sm" onClick={() => { dictation.setError(''); setVoiceNotice('') }}>Dismiss</button>
              )}
            </div>
          </div>}

          {fridayOpen && <div className="ff-friday-sheet" role="region" aria-label="Friday inline status">
            <div className="ff-friday-head">
              <AudioLines size={15} aria-hidden="true" />
              <b>Friday</b>
              <span className="ff-muted">Quick status &amp; routing · full-screen Live voice stays separate</span>
              {onOpenLive && <button type="button" className="ff-btn ask-primary sm" onClick={() => { closeFactory(); onOpenLive() }}>
                <Radio size={13} aria-hidden="true" />Open Live voice
              </button>}
              <button type="button" className="ff-btn quiet sm" onClick={() => setFridayOpen(false)}>Hide</button>
            </div>
            <div className="ff-friday-log" role="log" aria-label="Command status replies">
              {turns.length ? turns.map(turn => <div key={turn.id} className={`ff-turn is-${turn.who}`}>
                <span className="ff-turn-meta">{turn.who === 'you' ? 'You' : 'Tether'} · {turn.time}</span>
                <span>{turn.text}</span>
                {turn.taskId && <button type="button" className="ff-link-id" onClick={() => setLevel('task', { taskId: turn.taskId })}>{turn.taskId}</button>}
              </div>) : (
                <p className="ff-muted">Ask <code>? what needs me</code>, jump with <code>&gt;payments</code> or <code>&gt;queue</code>, or message a tab with <code>@B123 your reply</code>.</p>
              )}
            </div>
          </div>}

          <div className="ff-cmd-bar">
            <button
              ref={fridayTriggerRef}
              type="button"
              className="ff-friday-pill"
              aria-label="Friday"
              aria-expanded={fridayOpen}
              onClick={() => setFridayOpen(v => !v)}
            >
              <AudioLines size={16} aria-hidden="true" />
              <span className="ff-fp-lbl">Friday</span>
            </button>

            {pinnedTask && <span className="ff-target-chip">
              <span>To: {pinnedTask.ref ?? pinnedTask.id}</span>
              <button type="button" aria-label="Remove target" onClick={() => setPinnedTargetId(null)}>×</button>
            </span>}

            <label className="visually-hidden" htmlFor="ff-cmd-input">Command or status question</label>
            <textarea
              ref={cmdRef}
              id="ff-cmd-input"
              className="ff-cmd-input"
              rows={1}
              value={cmdText}
              disabled={sendingCmd}
              readOnly={isListening || dictation.transcribing}
              placeholder="Say or type a command…"
              onFocus={() => { setCmdFocused(true); setFocusTaskId(null) }}
              onBlur={() => setCmdFocused(false)}
              onChange={e => {
                const v = e.target.value
                if (!v.trim()) setInputProvenance({ channel: 'typed' })
                const match = /^@([A-Z]{1,3}-?\d{1,6})\s/i.exec(v)
                if (match && model) {
                  const found = findTaskByRef(model.allTasks, match[1])
                  if (found) {
                    setPinnedTargetId(found.id)
                    setCmdText(v.slice(match[0].length))
                    return
                  }
                }
                setCmdText(v)
                e.target.style.height = 'auto'
                e.target.style.height = Math.min(e.target.scrollHeight, 100) + 'px'
              }}
              onKeyDown={e => {
                if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); void submitCommand() }
                else if (e.key === 'Backspace' && !cmdText && pinnedTargetId) setPinnedTargetId(null)
              }}
            />

            <button
              type="button"
              className={`ff-mic-btn${isListening ? ' is-listening' : isConverting ? ' is-converting' : ''}`}
              disabled={sendingCmd || retryingDraft}
              {...(dictation.transcribing ? {} : { 'aria-pressed': isListening })}
              aria-label={dictation.transcribing ? 'Stop converting' : 'Dictate'}
              title={isListening ? 'Stop recording' : dictation.transcribing ? 'Stop converting' : 'Dictate command'}
              onMouseDown={e => e.preventDefault()}
              onClick={() => void handleDictateClick()}
            >
              {dictation.transcribing
                ? <X size={16} aria-hidden="true" />
                : isListening
                  ? <Square size={15} aria-hidden="true" />
                  : <Mic size={17} aria-hidden="true" />}
            </button>

            <button
              type="button"
              className="ff-send-btn"
              disabled={sendingCmd || !cmdText.trim()}
              aria-label="Send command"
              onClick={() => void submitCommand()}
            >
              <ArrowRight size={17} aria-hidden="true" />
            </button>
          </div>

          <div className="ff-dock-meta">
            <span className="ff-route">↳ {parsedCmd?.hint ?? 'Cmd/Ctrl+K command · @B123 target · ? status · > view'}</span>
            <div className="ff-dock-links">
              <button type="button" className="ff-dock-link" onClick={() => setModal({ kind: 'history' })}>History</button>
              <button type="button" className="ff-dock-link is-done" onClick={() => setModal({ kind: 'handled' })}>
                Handled for you{model && model.laterTasks.length > 0 ? ` (${model.laterTasks.length})` : ''}
              </button>
            </div>
          </div>
        </footer>
      </div>

      {/* ==================== FRAMED TRANSLUCENT-SCRIM INTERNAL SCREENS ==================== */}
      {activeModal?.kind === 'answer' && answerTask && <AnswerModal
        api={api}
        task={answerTask}
        onOpenPane={pane => { onOpen(pane); closeFactory() }}
        onOpenTask={id => setLevel('task', { taskId: id })}
        onTarget={t => { setPinnedTargetId(t.id); cmdRef.current?.focus() }}
        onRefresh={triggerRefresh}
        onToast={msg => showToast(msg)}
        onRecordHistory={recordHistorySafely}
        onClose={() => setModal(cur => cur?.kind === 'answer' ? null : cur)}
      />}

      {activeModal?.kind === 'sound' && <SoundStudioModal
        prefs={soundPrefs}
        log={alertLog}
        onChangePrefs={next => { setSoundPrefs(next); saveSoundPrefs(next) }}
        onTestCue={kind => {
          fireCue(kind, `Test cue: ${kind}`, undefined, true)
          showToast(`Played ${kind} cue.`)
        }}
        onOpenTask={id => setLevel('task', { taskId: id })}
        onClose={() => setModal(null)}
      />}

      {activeModal?.kind === 'history' && <HistoryModal api={api} onClose={() => setModal(null)} />}

      {activeModal?.kind === 'handled' && <HandledModal
        api={api}
        laterTasks={model?.laterTasks ?? []}
        onOpenPane={pane => { onOpen(pane); closeFactory() }}
        onRefresh={triggerRefresh}
        onToast={msg => showToast(msg)}
        onClose={() => setModal(null)}
      />}

      {activeModal?.kind === 'legend' && <LegendModal onClose={() => setModal(null)} />}

      {toast && <div
        className="ff-toast"
        onMouseEnter={() => {
          if (toast.onUndo) {
            toastHoldRef.current.hover = true
            clearToastTimer()
          }
        }}
        onMouseLeave={() => {
          if (toast.onUndo) {
            toastHoldRef.current.hover = false
            if (!toastHoldRef.current.focus) scheduleToastDismiss(3000)
          }
        }}
        onFocusCapture={() => {
          if (toast.onUndo) {
            toastHoldRef.current.focus = true
            clearToastTimer()
          }
        }}
        onBlurCapture={e => {
          if (toast.onUndo && !e.currentTarget.contains(e.relatedTarget as Node | null)) {
            toastHoldRef.current.focus = false
            if (!toastHoldRef.current.hover) scheduleToastDismiss(3000)
          }
        }}
      >
        <span>{toast.msg}</span>
        {toast.onUndo && <>
          <button
            type="button"
            className="ff-toast-undo"
            onClick={() => {
              const fn = toast.onUndo
              dismissToast()
              fn?.()
            }}
          >
            {toast.undoLabel ?? 'Undo'}
          </button>
          <button
            type="button"
            className="ff-toast-close"
            aria-label="Dismiss notification"
            onClick={dismissToast}
          >
            ×
          </button>
        </>}
      </div>}
      <p className="visually-hidden" aria-live="polite" aria-atomic="true">{announce}</p>
    </dialog>,
    document.body,
  )
}
