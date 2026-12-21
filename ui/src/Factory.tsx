// Tether Command Center & Immersive Factory Floor.
// - Full-bleed night-shift dark (#0c1015) whenever Floor is active (zero patchwork light frame).
// - Tether native Dark/Light on Queue, Goals, and Task (toggleable locally in View Options).
// - Single calm top header (Project selector, live counts, Queue/Floor/Goals/Task, Filters, Sound, Fullscreen, More, Close)
//   + sleek scrollbar-free Call Strip + common bottom Friday & Command Bar.
// - Every internal overlay (Answer, Sound Studio, Command History, Handled for you, Legend) renders as a crisp framed
//   card over a translucent blurred scrim of the live Floor.

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  ArrowRight, AudioLines, ChevronDown, ListFilter, Maximize2, Minimize2,
  MessageSquare, MoreVertical, OctagonX, Radio, Volume2, VolumeX, X,
} from 'lucide-react'
import type { Api, GroupInfo, Pane } from './api'
import { errorText } from './api'
import { askAction } from './attention'
import { parseBacklog } from './backlogItems'
import type { Row } from './backlogItems'
import { BACKLOG_PATH } from './backlogNews'
import { sendToTab } from './backlogSend'
import { useBackStep } from './backNav'
import { buildFloor, clock, historyMoves, nearest } from './factoryModel'
import type { Direction, FactoryData, Phase } from './factoryModel'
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
  FloorSession,
  FloorTask,
  StateFilter,
} from './factoryFloorModel'
import { AnswerModal, HandledModal, HistoryModal, LegendModal, SoundStudioModal } from './FactoryModals'
import { loadSoundPrefs, playFactoryCue, saveSoundPrefs, unlockFactoryAudio } from './factorySound'
import type { AlertLogEntry, CueKind, SoundPrefs } from './factorySound'
import { FloorView, GoalsView, QueueView, TaskView } from './FactoryViews'
import { formatElapsed } from './paneState'
import type { WorkBoard } from './work'
import { answerItem } from './work'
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

export interface FactoryProps {
  api: Api
  panes?: Pane[]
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

interface PendingConfirm {
  task: FloorTask
  body: string
}

const reduced = () => typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches
const visible = () => typeof document === 'undefined' || document.visibilityState !== 'hidden'
const whenClock = (ms: number) => sameDay(ms, Date.now()) ? clock(ms) : `${fmtDate(ms, { day: 'numeric', month: 'short' })} ${clock(ms)}`
const agoCall = (ms: number, now: number) => {
  if (!ms) return ''
  const sec = Math.max(0, (now - ms) / 1000)
  return sec < 60 ? 'now' : formatElapsed(sec)
}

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
    return parsed && typeof parsed === 'object' ? parsed as Record<string, string> : {}
  } catch {
    return {}
  }
}

/** Poll a read-only Tether endpoint while the tab is visible. */
function usePoll<T>(api: Api, path: string | null, every: number) {
  const [value, setValue] = useState<{ data: T | null; at: number; error: string; path: string | null }>({ data: null, at: 0, error: '', path })
  useEffect(() => {
    if (!path) return
    let live = true
    let timer: ReturnType<typeof setTimeout>
    const control = new AbortController()
    const run = () => {
      if (!visible()) { timer = setTimeout(run, every); return }
      api<T>(path, undefined, control.signal, undefined, 10000, 'low').then(
        data => { if (live) setValue({ data, at: Date.now(), error: '', path }) },
        (error: Error) => { if (live && error.name !== 'AbortError') setValue(old => ({ ...old, error: error.message || 'Server unreachable', path })) },
      ).finally(() => { if (live) timer = setTimeout(run, every) })
    }
    run()
    return () => { live = false; clearTimeout(timer); control.abort() }
  }, [api, path, every])
  return value.path === path ? value : { data: null, at: 0, error: '', path }
}

export function Factory({ api, panes, sessions, groups, board, onOpen, onRefresh, onOpenLive, onClose }: FactoryProps) {
  const zone = useTetherZone()
  const dialogRef = useRef<HTMLDialogElement>(null)
  const workRef = useRef<HTMLDivElement>(null)
  const callsRef = useRef<HTMLDivElement>(null)
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const cmdRef = useRef<HTMLTextAreaElement>(null)
  const quickFilterRef = useRef<HTMLInputElement>(null)

  // Filters & navigation state
  const [filters, setFilters] = useState<FloorFilters>(DEFAULT_FILTERS)
  const [level, setLevelState] = useState<CommandLevel>('floor')
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null)
  const [focusTaskId, setFocusTaskId] = useState<string | null>(null)
  const [scopeBayId, setScopeBayId] = useState<string | null>(null)
  const [listTheme, setListTheme] = useState<'dark' | 'light'>(initialListTheme)
  const [wallMode, setWallMode] = useState(false)
  const [paused, setPaused] = useState(false)
  const [fullscreen, setFullscreen] = useState(false)
  const [filterOpen, setFilterOpen] = useState(false)
  const [openMenu, setOpenMenu] = useState<'project' | 'more' | null>(null)
  const [modal, setModal] = useState<ModalKind>(null)
  const [goalRenames, setGoalRenames] = useState<Record<string, string>>(loadRenames)

  // Sound & alerts state
  const [soundPrefs, setSoundPrefs] = useState<SoundPrefs>(loadSoundPrefs)
  const [alertLog, setAlertLog] = useState<AlertLogEntry[]>([])
  const [chimeFlash, setChimeFlash] = useState(false)

  // Bottom Friday & command bar state
  const [cmdText, setCmdText] = useState('')
  const [pinnedTargetId, setPinnedTargetId] = useState<string | null>(null)
  const [fridayOpen, setFridayOpen] = useState(false)
  const [turns, setTurns] = useState<InlineTurn[]>([])
  const [pendingConfirm, setPendingConfirm] = useState<PendingConfirm | null>(null)
  const [sendingCmd, setSendingCmd] = useState(false)
  const [toastMsg, setToastMsg] = useState<string | null>(null)
  const toastTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

  const showToast = useCallback((msg: string) => {
    setToastMsg(msg)
    if (toastTimer.current) clearTimeout(toastTimer.current)
    toastTimer.current = setTimeout(() => setToastMsg(null), 3200)
  }, [])
  useEffect(() => () => { if (toastTimer.current) clearTimeout(toastTimer.current) }, [])

  // Poll factory + backlog data (template literal keeps route statically verifiable by test_verify_server.py)
  const factoryDays = filters.doneWindow === '7d' ? 7 : 2
  const factoryPoll = usePoll<FactoryData>(api, `factory?days=${factoryDays}`, FACTORY_MS)
  const backlogPoll = usePoll<{ text: string }>(api, BACKLOG_PATH, BACKLOG_MS)
  const rows: Row[] = useMemo(() => parseBacklog(backlogPoll.data?.text ?? ''), [backlogPoll.data])

  const [now, setNow] = useState(() => Date.now())
  useEffect(() => { const timer = setInterval(() => setNow(Date.now()), 15000); return () => clearInterval(timer) }, [])

  const stackName = useCallback((pane: Pane) => Object.values(groups ?? {}).flat().find(group => group.id === pane.group)?.name, [groups])
  const ready = !!factoryPoll.data && !!backlogPoll.data
  const rawFloor = useMemo(
    () => ready ? buildFloor({ panes: panes ?? [], rows, data: factoryPoll.data, groupName: stackName, now, zone }) : null,
    [ready, panes, rows, factoryPoll.data, stackName, now, zone],
  )

  const model = useMemo(() => {
    if (!rawFloor) return null
    return buildCommandModel({
      floor: rawFloor,
      rows,
      panes: panes ?? [],
      data: factoryPoll.data,
      board,
      sessions,
      filters,
      goalRenames,
      now,
      zone,
    })
  }, [rawFloor, rows, panes, factoryPoll.data, board, sessions, filters, goalRenames, now, zone])

  const history = factoryPoll.data?.history ?? {}
  const activeTask = useMemo(
    () => (selectedTaskId && model ? model.allTasks.find(t => t.id === selectedTaskId) ?? null : null),
    [selectedTaskId, model],
  )
  const answerTask = useMemo(
    () => (modal?.kind === 'answer' && model ? model.allTasks.find(t => t.id === modal.taskId) ?? null : null),
    [modal, model],
  )
  const effectiveLevel: CommandLevel = level === 'task' && !activeTask ? 'floor' : level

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
  const fireCue = useCallback((kind: CueKind, text: string, taskId?: string, force = false) => {
    setAlertLog(prev => [{ id: `${Date.now()}-${Math.random().toString(36).slice(2, 6)}`, at: Date.now(), kind, text, taskId }, ...prev].slice(0, 30))
    const played = playFactoryCue(kind, soundPrefs, { force })
    if (played || force) {
      setChimeFlash(true)
      setTimeout(() => setChimeFlash(false), 750)
    }
  }, [soundPrefs])

  // Server phase history reporting + live cue detection + screen-reader announcements
  const [announce, setAnnounce] = useState('')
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
    if (!rawFloor || !model || !panes) return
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

    const curBlocked = new Set(model.allTasks.filter(t => t.ask?.kind === 'blocked').map(t => t.id))
    const curAsks = new Set(model.allTasks.filter(t => t.ask?.kind === 'asks').map(t => t.id))
    const curDeploys = new Set((data?.deployed ?? []).map(d => `${d.at}:${d.commit ?? d.text.slice(0, 24)}`))

    if (prevBlocked.current) {
      for (const id of curBlocked) {
        if (!prevBlocked.current.has(id)) {
          const t = model.allTasks.find(x => x.id === id)
          if (t) {
            announceQueue.current.push(`${t.ref ?? t.title} is blocked.`)
            fireCue('blocked', `Blocked: ${t.ref ?? t.title} — ${t.ask?.text ?? ''}`, t.id)
          }
        }
      }
    }
    if (prevAsks.current) {
      for (const id of curAsks) {
        if (!prevAsks.current.has(id)) {
          const t = model.allTasks.find(x => x.id === id)
          if (t) {
            announceQueue.current.push(`${t.ref ?? t.title} asks you.`)
            fireCue('asks', `Asks you: ${t.ref ?? t.title} — ${t.ask?.text ?? ''}`, t.id)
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
  }, [api, factoryPoll.data, rawFloor, model, panes, fireCue])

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

  // Close popovers on outside click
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

  // View transitions & navigation helpers
  const setLevel = useCallback((next: CommandLevel, opts?: { taskId?: string | null; bayId?: string | null }) => {
    const apply = () => {
      if (opts?.taskId !== undefined) {
        setSelectedTaskId(opts.taskId)
        if (opts.taskId) setFocusTaskId(opts.taskId)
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

  // Phone Back navigation
  useBackStep(true, onClose, { view: 'factory' })
  useBackStep(effectiveLevel === 'task', () => setLevel('floor'))
  useBackStep(modal !== null, () => setModal(null))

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

  // Keyboard shortcuts (scoped cleanly so typing inside inputs never triggers floor keys)
  const onDialogKeyDown = (event: React.KeyboardEvent<HTMLDialogElement>) => {
    if (modal) return
    if (event.key.toLowerCase() === 'k' && (event.metaKey || event.ctrlKey)) {
      event.preventDefault()
      cmdRef.current?.focus()
      return
    }
    const target = event.target as HTMLElement
    const inInput = Boolean(target.closest('input, textarea, select, [contenteditable="true"]'))

    if (event.key === 'Escape') {
      event.preventDefault()
      if (openMenu) { setOpenMenu(null); return }
      if (pendingConfirm) { setPendingConfirm(null); return }
      if (fridayOpen) { setFridayOpen(false); return }
      if (filterOpen && !inInput) { setFilterOpen(false); return }
      if (inInput) { target.blur(); return }
      if (effectiveLevel === 'task') { setLevel('floor'); return }
      if (scopeBayId) { setScopeBayId(null); return }
      if (effectiveLevel !== 'floor') { setLevel('floor'); return }
      onClose()
      return
    }

    if (inInput || event.metaKey || event.ctrlKey || event.altKey) return
    if (event.key === '/') { event.preventDefault(); cmdRef.current?.focus(); return }
    if (event.key === '+' || event.key === '=') { event.preventDefault(); zoom(1); return }
    if (event.key === '-' || event.key === '_') { event.preventDefault(); zoom(-1); return }

    const dir = ARROWS[event.key]
    if (dir && effectiveLevel === 'floor' && workRef.current?.contains(target)) {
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

  // Real Tether actions (Handled, Later, Back, Send)
  const triggerRefresh = useCallback(() => { onRefresh?.() }, [onRefresh])

  const handleHandled = async (task: FloorTask) => {
    const ask = task.ask
    if (!ask?.pane || !ask.paneAsk) return
    try {
      await askAction(api, ask.pane, 'handled', ask.paneAsk)
      triggerRefresh()
      showToast(`${task.ref ?? task.id} marked handled.`)
    } catch (err) {
      showToast(errorText(err))
    }
  }

  const handleLater = async (task: FloorTask) => {
    const ask = task.ask
    if (!ask?.pane || !ask.paneAsk) return
    try {
      await askAction(api, ask.pane, 'later', ask.paneAsk)
      triggerRefresh()
      showToast(`${task.ref ?? task.id} moved to Later.`)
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

  const pushTurn = (who: 'you' | 'tether', text: string, taskId?: string) => {
    setTurns(prev => [...prev, { id: `${Date.now()}-${Math.random()}`, who, time: clock(Date.now()), text, taskId }].slice(-24))
  }

  const dispatchBoundSend = async (task: FloorTask, body: string) => {
    setSendingCmd(true)
    try {
      if (task.ask?.workItem) {
        await answerItem(api, task.ask.workItem, { text: body })
      } else {
        const targetPane = task.ask?.pane ?? task.agents.find(a => a.pane.writable)?.pane ?? task.agents[0]?.pane
        if (!targetPane) {
          pushTurn('tether', `${task.ref ?? task.id} has no live writable tab. Open the task to inspect or start one.`, task.id)
          setFridayOpen(true)
          return
        }
        await sendToTab(api, targetPane, body)
      }
      pushTurn('you', `@${task.ref ?? task.id} ${body}`, task.id)
      pushTurn('tether', `Sent to ${task.ref ?? task.id} (${task.projectName}).`, task.id)
      triggerRefresh()
      showToast(`Sent to ${task.ref ?? task.id}.`)
    } catch (err) {
      const msg = errorText(err)
      pushTurn('tether', `Could not send to ${task.ref ?? task.id}: ${msg}`, task.id)
      setFridayOpen(true)
      showToast(msg)
    } finally {
      setSendingCmd(false)
    }
  }

  const parsedCmd = useMemo(
    () => model ? parseFloorCommand(cmdText, model, pinnedTargetId) : null,
    [cmdText, model, pinnedTargetId],
  )

  const submitCommand = async () => {
    if (!model || !parsedCmd || sendingCmd) return
    if (parsedCmd.kind === 'empty') return
    if (parsedCmd.kind === 'empty-body') { showToast(parsedCmd.hint); return }
    if (parsedCmd.kind === 'bad-target') {
      pushTurn('you', cmdText.trim())
      pushTurn('tether', parsedCmd.hint)
      setFridayOpen(true)
      return
    }
    const raw = cmdText.trim()
    setCmdText('')
    if (cmdRef.current) cmdRef.current.style.height = 'auto'

    if (parsedCmd.kind === 'navigate') {
      const arg = parsedCmd.arg.toLowerCase()
      const task = parsedCmd.arg ? findTaskByRef(model.allTasks, parsedCmd.arg) : undefined
      if (task) { setLevel('task', { taskId: task.id }); showToast(`Opened ${task.ref ?? task.id}.`); return }
      if (ORDER.includes(arg as CommandLevel) && (arg !== 'task' || selectedTaskId || focusTaskId)) {
        setLevel(arg as CommandLevel, { taskId: arg === 'task' ? (selectedTaskId ?? focusTaskId) : undefined })
        return
      }
      const proj = model.projects.find(p => p.id === arg || p.name.toLowerCase().includes(arg))
      if (proj) { setFilters(f => ({ ...f, project: proj.id })); showToast(`Project: ${proj.name}`); return }
      const bay = model.allBays.find(b => b.name.toLowerCase().includes(arg))
      if (bay) { setLevel('queue', { bayId: bay.id }); return }
      pushTurn('you', raw)
      pushTurn('tether', `No view, project, bay, or task matches “${parsedCmd.arg}”. Try >queue, >floor, >goals, or >B286.`)
      setFridayOpen(true)
      return
    }

    if (parsedCmd.kind === 'status') {
      pushTurn('you', raw)
      pushTurn('tether', answerStatusQuery(parsedCmd.query, model))
      setFridayOpen(true)
      return
    }

    if (parsedCmd.kind === 'confirm-guess') {
      // B356 read-back rule: NEVER silently send to a guessed target.
      setPendingConfirm({ task: parsedCmd.task, body: parsedCmd.body })
      return
    }

    if (parsedCmd.kind === 'send') {
      setPinnedTargetId(null)
      await dispatchBoundSend(parsedCmd.task, parsedCmd.body)
    }
  }

  const handleRenameBay = (bayId: string, nextName: string) => {
    setGoalRenames(prev => {
      const next = { ...prev, [bayId]: nextName }
      try { localStorage.setItem(RENAMES_KEY, JSON.stringify(next)) } catch { /* ignore */ }
      return next
    })
    showToast(`Bay renamed to “${nextName}”.`)
  }

  const resetFilters = () => {
    setFilters(DEFAULT_FILTERS)
    setScopeBayId(null)
  }

  const filterBadge = activeFilterCount(filters)
  const hasAnyFilter = filterBadge > 0 || filters.project !== 'all'
  const activeProject = model?.projects.find(p => p.id === filters.project) ?? { id: 'all', name: 'All projects', blocked: 0, asks: 0, total: 0 }
  const dataAge = factoryPoll.at ? now - factoryPoll.at : 0
  const pinnedTask = pinnedTargetId && model ? findTaskByRef(model.allTasks, pinnedTargetId) ?? null : null
  const surface = effectiveLevel === 'floor' ? 'gantry' : 'list'

  return createPortal(
    <dialog
      ref={dialogRef}
      className="factory"
      aria-label="Factory view"
      data-surface={surface}
      data-list-theme={listTheme}
      data-wall={wallMode ? 'true' : 'false'}
      data-paused={paused ? 'true' : 'false'}
      onCancel={event => event.preventDefault()}
      onKeyDown={onDialogKeyDown}
    >
      <div className="ff-shell">
        {/* ==================== SINGLE CALM HEADER ==================== */}
        <header className="ff-top">
          <div className="ff-brand">
            <h1>Tether</h1>
            <span className="ff-slash" aria-hidden="true">/</span>
            <div className="ff-proj-wrap">
              <button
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

              {openMenu === 'project' && model && <div className="ff-menu ff-proj-menu" role="menu" aria-label="Choose project">
                {model.projects.map(p => <button
                  key={p.id}
                  type="button"
                  className="ff-proj-opt"
                  role="menuitemradio"
                  aria-checked={filters.project === p.id}
                  onClick={() => {
                    setFilters(f => ({ ...f, project: p.id }))
                    setScopeBayId(null)
                    setOpenMenu(null)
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
            <span className="ff-count is-blocked"><OctagonX size={13} aria-hidden="true" /><b>{model.counts.blocked}</b> blocked</span>
            <span className="ff-count is-ask"><MessageSquare size={13} aria-hidden="true" /><b>{model.counts.asks}</b> ask you</span>
            <span className="ff-count is-working"><b>{model.counts.working}</b> working</span>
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
              type="button"
              className={`ff-tool${filterBadge > 0 ? ' is-filter-on' : ''}`}
              aria-expanded={filterOpen}
              aria-label={filterBadge ? `View filters (${filterBadge} active)` : 'View filters'}
              onClick={() => {
                setFilterOpen(v => !v)
                setTimeout(() => quickFilterRef.current?.focus(), 0)
              }}
            >
              <ListFilter size={16} aria-hidden="true" />
              {filterBadge > 0 && <span className="ff-t-badge">{filterBadge}</span>}
            </button>

            <button
              type="button"
              className={`ff-tool ff-sound-btn${chimeFlash ? ' is-flash' : ''}`}
              aria-pressed={soundPrefs.master}
              aria-label={`Sound alerts (${soundPrefs.master ? 'on' : 'off'})`}
              onClick={() => { unlockFactoryAudio(); setModal({ kind: 'sound' }) }}
            >
              {soundPrefs.master ? <Volume2 size={16} aria-hidden="true" /> : <VolumeX size={16} aria-hidden="true" />}
              <span className="ff-sound-dot" aria-hidden="true" />
            </button>

            {canFullscreen && <button
              type="button"
              className="ff-tool"
              aria-pressed={fullscreen}
              aria-label={fullscreen ? 'Exit fullscreen' : 'Enter fullscreen'}
              onClick={toggleFullscreen}
            >
              {fullscreen ? <Minimize2 size={16} aria-hidden="true" /> : <Maximize2 size={16} aria-hidden="true" />}
            </button>}

            <div className="ff-more-wrap">
              <button
                type="button"
                className="ff-tool"
                aria-haspopup="menu"
                aria-expanded={openMenu === 'more'}
                aria-label="View options: wall mode, pause, theme, legend"
                onClick={() => setOpenMenu(cur => cur === 'more' ? null : 'more')}
              >
                <MoreVertical size={16} aria-hidden="true" />
              </button>

              {openMenu === 'more' && <div className="ff-menu ff-more-menu" role="menu" aria-label="View options">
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
                  onClick={() => { setPaused(p => !p); setOpenMenu(null) }}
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
                  onClick={() => { setOpenMenu(null); setModal({ kind: 'legend' }) }}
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
              onClick={onClose}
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
        {model && <div className={`ff-calls-wrap${callsOverflow ? ' is-overflowing' : ''}`}>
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
        {(factoryPoll.error || dataAge > STALE_MS) && model && <p className="ff-stale" role="status">
          {factoryPoll.error ? 'The server does not answer.' : 'The data is late.'} Shown from {whenClock(factoryPoll.at)}.
        </p>}
        {backlogPoll.error && backlogPoll.data && <p className="ff-stale" role="status">
          Backlog could not refresh. Shown from {whenClock(backlogPoll.at)}.
        </p>}

        {/* ==================== MAIN FULL-WIDTH WORK AREA ==================== */}
        <main ref={workRef} className="ff-work" aria-label="Command center work area">
          <canvas ref={canvasRef} className="ff-atmo" aria-hidden="true" />
          <div className="ff-view">
            {!model && (factoryPoll.error || backlogPoll.error) ? (
              <div className="ff-empty-card" role="status">
                <h3>The server does not answer</h3>
                <p>{factoryPoll.error || backlogPoll.error}. The view retries automatically.</p>
              </div>
            ) : !model ? (
              <p className="ff-loading" role="status">Loading the factory floor…</p>
            ) : effectiveLevel === 'queue' ? (
              <QueueView
                model={model}
                projectName={activeProject.name}
                scopeBayId={scopeBayId}
                now={now}
                hasFilters={hasAnyFilter}
                onClearBayScope={() => setScopeBayId(null)}
                onOpenTask={id => setLevel('task', { taskId: id })}
                onAnswer={t => setModal({ kind: 'answer', taskId: t.id })}
                onTarget={t => { setPinnedTargetId(t.id); cmdRef.current?.focus() }}
                onHandled={t => void handleHandled(t)}
                onLater={t => void handleLater(t)}
                onBackFromLater={t => void handleBackFromLater(t)}
                onResetFilters={resetFilters}
              />
            ) : effectiveLevel === 'goals' ? (
              <GoalsView
                model={model}
                projectName={activeProject.name}
                now={now}
                onOpenBay={bayId => setLevel('queue', { bayId })}
                onRenameBay={handleRenameBay}
              />
            ) : effectiveLevel === 'task' && activeTask ? (
              <TaskView
                api={api}
                task={activeTask}
                history={history[activeTask.id] ?? []}
                now={now}
                onOpenPane={pane => { onOpen(pane); onClose() }}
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
            <div className="ff-cc-head">Read-back required before sending</div>
            <div className="ff-cc-body">
              Target: <b>{pendingConfirm.task.ref ?? pendingConfirm.task.id}</b> ({pendingConfirm.task.projectName})
              {pendingConfirm.task.ask?.pane && <> · <code>{pendingConfirm.task.ask.pane.id}</code></>} — send “{pendingConfirm.body}”?
            </div>
            <div className="ff-cc-acts">
              <button
                type="button"
                className="ff-btn primary sm"
                disabled={sendingCmd}
                onClick={() => {
                  const cfg = pendingConfirm
                  setPendingConfirm(null)
                  void dispatchBoundSend(cfg.task, cfg.body)
                }}
              >
                Yes, send
              </button>
              <button type="button" className="ff-btn quiet sm" onClick={() => { setPendingConfirm(null); cmdRef.current?.focus() }}>
                Cancel
              </button>
            </div>
          </div>}

          {fridayOpen && <div className="ff-friday-sheet" role="region" aria-label="Friday inline status">
            <div className="ff-friday-head">
              <AudioLines size={15} aria-hidden="true" />
              <b>Friday</b>
              <span className="ff-muted">Quick status &amp; routing · full-screen Live voice stays separate</span>
              {onOpenLive && <button type="button" className="ff-btn ask-primary sm" onClick={() => { onClose(); onOpenLive() }}>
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
              type="button"
              className="ff-friday-pill"
              aria-pressed={fridayOpen}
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
              placeholder="Say or type a command…"
              onChange={e => {
                const v = e.target.value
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
      {modal?.kind === 'answer' && answerTask && <AnswerModal
        api={api}
        task={answerTask}
        onOpenPane={pane => { onOpen(pane); onClose() }}
        onOpenTask={id => setLevel('task', { taskId: id })}
        onTarget={t => { setPinnedTargetId(t.id); cmdRef.current?.focus() }}
        onRefresh={triggerRefresh}
        onToast={showToast}
        onClose={() => setModal(null)}
      />}

      {modal?.kind === 'sound' && <SoundStudioModal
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

      {modal?.kind === 'history' && <HistoryModal api={api} onClose={() => setModal(null)} />}

      {modal?.kind === 'handled' && <HandledModal
        api={api}
        laterTasks={model?.laterTasks ?? []}
        onOpenPane={pane => { onOpen(pane); onClose() }}
        onRefresh={triggerRefresh}
        onToast={showToast}
        onClose={() => setModal(null)}
      />}

      {modal?.kind === 'legend' && <LegendModal onClose={() => setModal(null)} />}

      {toastMsg && <div className="ff-toast" role="status">{toastMsg}</div>}
      <p className="visually-hidden" aria-live="polite">{announce}</p>
    </dialog>,
    document.body,
  )
}
