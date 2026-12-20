// Pure Command Center & Orthographic Factory Floor model.
// Adapts real Tether data — buildFloor() tasks (BACKLOG.md + live panes + factory tools/commits/deploys/sweep)
// AND WorkBoard items (server/work_items.py) — into multi-project Goal Bays, 6 gantry stations, an honest
// Unsorted entrance, Call Strip, composable view filters, and a read-back-safe command bar parser.
// Zero React or DOM dependencies so every rule is fast-tested in ui/test_factory_floor_model.cjs.

import type { Ask, Pane } from './api'
import type { Item, Row } from './backlogItems'
import type { Agent, Commit, Deploy, FactoryData, Floor, Phase, SweepLine, Task } from './factoryModel'
import { DAY, doneAt, paneName, toMs } from './factoryModel'
import type { Stage, WorkBoard, WorkItem, WorkProject } from './work'
import { needsYou } from './paneState'
import { isAsleep } from './sleep'

export const STATIONS = ['triage', 'ready', 'building', 'review', 'done', 'hold'] as const
export type Station = typeof STATIONS[number]

export const STATION_LABEL: Record<Station, string> = {
  triage: 'Triage',
  ready: 'Ready',
  building: 'Building',
  review: 'Review',
  done: 'Done',
  hold: 'On hold',
}

export const STATION_SHORT: Record<Station, string> = {
  triage: 'TRI',
  ready: 'RDY',
  building: 'BLD',
  review: 'REV',
  done: 'DONE',
  hold: 'HOLD',
}

export type DoneWindow = 'today' | '48h' | '7d'
export type StateFilter = 'all' | 'needs' | 'working' | 'problem' | 'asleep' | 'done'
export type AgentFilter = 'all' | 'claude' | 'codex' | 'antigravity' | 'review'

export interface FloorFilters {
  project: string          // 'all' or projectId
  state: StateFilter
  agent: AgentFilter
  doneWindow: DoneWindow
  hideQuiet: boolean
  query: string
}

export const DEFAULT_FILTERS: FloorFilters = {
  project: 'all',
  state: 'all',
  agent: 'all',
  doneWindow: 'today',
  hideQuiet: false,
  query: '',
}

export interface FloorSession {
  id: string
  name: string
}

export interface FloorProject {
  id: string
  name: string
  blocked: number
  asks: number
  total: number
}

export interface FloorAsk {
  kind: 'blocked' | 'asks'
  since: number            // Unix ms
  urgent: boolean
  text: string
  pane?: Pane
  paneAsk?: Ask | null
  workItem?: WorkItem
  options?: string[]
  inLater: boolean
}

export interface FloorTask {
  id: string
  ref?: string
  title: string
  shortTitle: string
  projectId: string
  projectName: string
  bayId: string
  bayName: string
  origBayName: string
  stage: Station | null    // null -> Unsorted entrance (no stage yet)
  rawPhase?: Phase
  phaseWhy: string
  agents: Agent[]
  ask: FloorAsk | null
  laterAsk: FloorAsk | null
  problem: boolean
  stuck: boolean
  last: number             // Unix ms
  doneAt: number           // Unix ms
  commits: Commit[]
  deploys: Deploy[]
  sweep: SweepLine[]
  item?: Item
  workItem?: WorkItem
  source: 'backlog' | 'work' | 'tab'
}

export type BayHealth = 'blocked' | 'needs' | 'problem' | 'moving' | 'quiet' | 'done'

export interface FloorBay {
  id: string
  name: string
  origName: string
  projectId: string
  projectName: string
  health: BayHealth
  tasks: FloorTask[]
  byStage: Record<Station, FloorTask[]>
  blocked: number
  asks: number
  working: number
  done: number
  last: number
}

export interface FloorCounts {
  blocked: number
  asks: number
  working: number
  asleep: number
}

export interface FloorModel {
  projects: FloorProject[]
  allTasks: FloorTask[]
  scopedTasks: FloorTask[]
  visibleTasks: FloorTask[]
  unsorted: FloorTask[]
  activeBays: FloorBay[]
  quietBays: FloorBay[]
  allBays: FloorBay[]
  calls: FloorTask[]
  laterTasks: FloorTask[]
  otherProjectBlocked: number
  counts: FloorCounts
  parked: number
}

export interface BuildCommandModelInput {
  floor: Floor
  rows: Row[]
  panes: Pane[]
  data: FactoryData | null
  board?: WorkBoard | null
  sessions?: FloorSession[]
  filters: FloorFilters
  goalRenames?: Record<string, string>
  now: number
  zone?: string
}

const SLUG_BAD = /[^a-z0-9]+/g
export const slugOf = (text: string) => (text || 'general').toLowerCase().replace(SLUG_BAD, '-').replace(/^-|-$/g, '') || 'general'

const shortTitleOf = (text: string, max = 30) => {
  const clean = text.replace(/\s+/g, ' ').trim()
  if (clean.length <= max) return clean
  return clean.slice(0, max - 1).trimEnd() + '…'
}

const folderBase = (dir: string | undefined) => (dir || '').split('/').filter(Boolean).pop() || ''

function prettyProjectName(raw: string): string {
  const clean = raw.trim()
  if (!clean) return 'General'
  if (/^[a-z0-9_-]+$/.test(clean) && clean.length <= 24) {
    return clean.split(/[-_]+/).map(word => word ? word[0].toUpperCase() + word.slice(1) : '').join(' ')
  }
  return clean
}

function projectForPane(pane: Pane | undefined, workProjects: WorkProject[], sessions: FloorSession[]): { id: string; name: string } {
  if (!pane) return { id: 'general', name: 'General' }
  const dir = pane.dir || ''
  for (const wp of workProjects) {
    if (wp.folder && dir && (dir === wp.folder || dir.startsWith(wp.folder + '/'))) {
      return { id: slugOf(wp.name), name: prettyProjectName(wp.name) }
    }
    if (wp.triage && pane.tmux_session === wp.triage) return { id: slugOf(wp.name), name: prettyProjectName(wp.name) }
    if (wp.work && pane.tmux_session === wp.work) return { id: slugOf(wp.name), name: prettyProjectName(wp.name) }
  }
  const session = sessions.find(item => item.id === pane.tmux_session)
  const label = session?.name || folderBase(dir) || 'General'
  return { id: slugOf(label), name: prettyProjectName(label) }
}

function projectForTask(task: Task, workProjects: WorkProject[], sessions: FloorSession[]): { id: string; name: string } {
  const group = task.group.trim()
  if (group && group.toLowerCase() !== 'inbox') {
    const matched = workProjects.find(wp => slugOf(wp.name) === slugOf(group))
    if (matched) return { id: slugOf(matched.name), name: prettyProjectName(matched.name) }
    if (task.item) return { id: slugOf(group), name: prettyProjectName(group) }
  }
  if (task.agents.length) return projectForPane(task.agents[0].pane, workProjects, sessions)
  if (group) return { id: slugOf(group), name: prettyProjectName(group) }
  return { id: 'general', name: 'General' }
}

function extractPaneAsk(agents: Agent[], now: number): { active: FloorAsk | null; later: FloorAsk | null } {
  let active: FloorAsk | null = null
  let later: FloorAsk | null = null
  const nowSec = now / 1000

  for (const agent of agents) {
    const { pane } = agent
    if (isAsleep(pane)) continue
    const paneAsk = pane.ask ?? null
    const snoozed = !!(paneAsk?.snoozed_until && paneAsk.snoozed_until > nowSec)
    const isPrompt = needsYou(pane.state)
    const isBlocked = pane.state === 'Approval'
      || pane.needs?.kind === 'approval'
      || paneAsk?.kind === 'approval'
      || paneAsk?.kind === 'alert'
      || Boolean(paneAsk?.urgent)

    if (isPrompt) {
      const candidate: FloorAsk = {
        kind: isBlocked ? 'blocked' : 'asks',
        since: toMs(paneAsk?.since ?? pane.since ?? 0) || now,
        urgent: Boolean(paneAsk?.urgent || isBlocked),
        text: pane.needs?.text || paneAsk?.next || (isBlocked ? 'Permission approval waits in this tab.' : 'A question waits in this tab.'),
        pane,
        paneAsk,
        inLater: false,
      }
      if (!active || (candidate.kind === 'blocked' && active.kind !== 'blocked') || (candidate.kind === active.kind && candidate.since < active.since)) {
        active = candidate
      }
      continue
    }

    if (paneAsk && !snoozed) {
      const candidate: FloorAsk = {
        kind: isBlocked ? 'blocked' : 'asks',
        since: toMs(paneAsk.since) || now,
        urgent: Boolean(paneAsk.urgent),
        text: paneAsk.next || 'Waits for your reply.',
        pane,
        paneAsk,
        inLater: Boolean(paneAsk.later),
      }
      if (paneAsk.later) {
        if (!later || candidate.since < later.since) later = candidate
      } else if (!active || (candidate.kind === 'blocked' && active.kind !== 'blocked') || (candidate.kind === active.kind && candidate.since < active.since)) {
        active = candidate
      }
    }
  }
  return { active, later }
}

function mapBuildPhaseToStation(task: Task): Station | null {
  if (task.item?.waiting?.length) return 'hold'
  if (task.phase === 'done') return 'done'
  if (task.phase === 'review' || task.phase === 'verify' || task.phase === 'deploy') return 'review'
  if (task.phase === 'build') return 'building'
  if (task.phase === 'spec') return 'ready'
  // Inbox backlog items with a section belong in Triage; unlinked standalone tabs without a backlog ref stay Unsorted.
  if (task.item) return 'triage'
  return null
}

function mapWorkStageToStation(stage: Stage, askFrom: Stage | null): Station {
  if (stage === 'needs') return askFrom && askFrom !== 'needs' ? askFrom : 'triage'
  return stage
}

const DONE_WINDOW_MS: Record<DoneWindow, number> = {
  today: DAY,
  '48h': 2 * DAY,
  '7d': 7 * DAY,
}

export function activeFilterCount(filters: FloorFilters): number {
  let n = 0
  if (filters.state !== 'all') n += 1
  if (filters.agent !== 'all') n += 1
  if (filters.doneWindow !== 'today') n += 1
  if (filters.hideQuiet) n += 1
  if (filters.query.trim()) n += 1
  return n
}

export function matchesFilters(task: FloorTask, filters: FloorFilters, now: number): boolean {
  if (filters.project !== 'all' && task.projectId !== filters.project) return false
  if (task.stage === 'done') {
    const windowMs = DONE_WINDOW_MS[filters.doneWindow]
    const stamp = task.doneAt || task.last
    if (stamp && now - stamp > windowMs) return false
  }
  if (filters.state === 'needs' && !task.ask) return false
  if (filters.state === 'working' && !task.agents.some(a => a.state === 'working')) return false
  if (filters.state === 'problem' && !task.problem) return false
  if (filters.state === 'asleep' && !task.agents.some(a => a.state === 'asleep')) return false
  if (filters.state === 'done' && task.stage !== 'done') return false

  if (filters.agent === 'review') {
    if (task.stage !== 'review' && !task.agents.some(a => a.role === 'reviewer')) return false
  } else if (filters.agent !== 'all') {
    if (!task.agents.some(a => a.pane.agent === filters.agent)) return false
  }

  const q = filters.query.trim().toLowerCase()
  if (q) {
    const hay = [
      task.id,
      task.ref ?? '',
      task.title,
      task.projectName,
      task.bayName,
      ...task.agents.map(a => a.name),
    ].join(' ').toLowerCase()
    if (!hay.includes(q)) return false
  }
  return true
}

const HEALTH_RANK: Record<BayHealth, number> = { blocked: 0, needs: 1, problem: 2, moving: 3, quiet: 4, done: 5 }

export function bayHealthOf(tasks: FloorTask[]): BayHealth {
  if (tasks.some(t => t.ask?.kind === 'blocked')) return 'blocked'
  if (tasks.some(t => t.ask)) return 'needs'
  if (tasks.some(t => t.problem)) return 'problem'
  if (tasks.some(t => t.agents.some(a => a.state === 'working'))) return 'moving'
  if (tasks.length > 0 && tasks.every(t => t.stage === 'done')) return 'done'
  return 'quiet'
}

export function buildCommandModel({
  floor,
  rows,
  panes,
  data,
  board,
  sessions = [],
  filters,
  goalRenames = {},
  now,
  zone,
}: BuildCommandModelInput): FloorModel {
  const workProjects = board?.projects ?? []
  const panesById = new Map(panes.map(pane => [pane.id, pane]))
  const allTasks: FloorTask[] = []
  const seenIds = new Set<string>()

  // 1. Convert buildFloor() tasks (live tabs + BACKLOG.md items).
  for (const task of floor.tasks) {
    seenIds.add(task.id)
    const proj = projectForTask(task, workProjects, sessions)
    const origBayName = task.group && task.group !== 'Inbox' ? prettyProjectName(task.group) : proj.name
    const bayId = `${proj.id}::${slugOf(origBayName)}`
    const bayName = goalRenames[bayId] || origBayName
    const { active, later } = extractPaneAsk(task.agents, now)
    const stage = mapBuildPhaseToStation(task)
    const failedTool = task.agents.some(a => a.tools.slice(-2).some(tool => tool.error))
    const doneStamp = task.phase === 'done'
      ? Math.max(task.item ? doneAt(task.item, zone) : 0, ...task.deploys.map(d => d.at * 1000), task.last)
      : 0

    allTasks.push({
      id: task.id,
      ref: task.ref,
      title: task.title,
      shortTitle: shortTitleOf(task.title),
      projectId: proj.id,
      projectName: proj.name,
      bayId,
      bayName,
      origBayName,
      stage,
      rawPhase: task.phase,
      phaseWhy: task.why,
      agents: task.agents,
      ask: active,
      laterAsk: later,
      problem: task.stuck || task.sweep.length > 0 || failedTool,
      stuck: task.stuck,
      last: task.last,
      doneAt: doneStamp,
      commits: task.commits,
      deploys: task.deploys,
      sweep: task.sweep,
      item: task.item,
      source: task.item ? 'backlog' : 'tab',
    })
  }

  // 2. Include older checked-off backlog items up to 7 days so the 48 h / 7 d Done window works on real BACKLOG.md history.
  let heading = ''
  for (const row of rows) {
    if (row.kind === 'note' && row.heading) { heading = row.text; continue }
    if (row.kind !== 'item' || !row.done || !row.ref || seenIds.has(row.ref)) continue
    const checkedOff = doneAt(row, zone)
    const deploys = (data?.deployed ?? []).filter(line => line.refs.includes(row.ref!))
    const stamp = Math.max(checkedOff, ...deploys.map(d => d.at * 1000))
    if (!stamp || now - stamp > 7 * DAY) continue
    seenIds.add(row.ref)
    const projName = prettyProjectName(heading || 'General')
    const projId = slugOf(projName)
    const origBayName = projName
    const bayId = `${projId}::${slugOf(origBayName)}`
    allTasks.push({
      id: row.ref,
      ref: row.ref,
      title: row.text,
      shortTitle: shortTitleOf(row.text),
      projectId: projId,
      projectName: projName,
      bayId,
      bayName: goalRenames[bayId] || origBayName,
      origBayName,
      stage: 'done',
      rawPhase: 'done',
      phaseWhy: row.status?.text ? `Done: ${row.status.text}` : 'Checked off in backlog',
      agents: [],
      ask: null,
      laterAsk: null,
      problem: false,
      stuck: false,
      last: stamp,
      doneAt: stamp,
      commits: (data?.commits ?? []).filter(c => c.refs.includes(row.ref!)),
      deploys,
      sweep: [],
      item: row,
      source: 'backlog',
    })
  }

  // 3. Merge real WorkBoard items (server/work_items.py) — gives genuine multi-project stage data!
  for (const item of board?.items ?? []) {
    if (seenIds.has(item.id)) continue
    const wp = workProjects.find(p => p.name === item.project || p.prefix === item.project)
    const projName = prettyProjectName(wp?.name || item.project || 'Work')
    const projId = slugOf(projName)
    const origBayName = projName
    const bayId = `${projId}::${slugOf(origBayName)}`
    const linkedAgents: Agent[] = []
    for (const tab of item.tabs) {
      const pane = panesById.get(tab.pane)
      if (!pane || pane.agent === 'shell') continue
      const tools = data?.tools[pane.id] ?? []
      linkedAgents.push({
        pane,
        name: paneName(pane),
        role: tab.role === 'review' ? 'reviewer' : 'worker',
        state: isAsleep(pane) ? 'asleep' : needsYou(pane.state) ? 'prompt' : pane.state === 'Working' ? 'working' : 'idle',
        step: pane.needs?.text || tools[tools.length - 1]?.title || tools[tools.length - 1]?.name || '',
        tools,
        last: Math.max(toMs(pane.finished ?? 0), item.updated * 1000),
        sweep: (data?.sweep?.lines ?? []).filter(line => line.pane === pane.id),
      })
    }
    const { active: paneActive, later: paneLater } = extractPaneAsk(linkedAgents, now)
    const workAsk: FloorAsk | null = item.ask ? {
      kind: 'asks',
      since: toMs(item.ask.at) || now,
      urgent: false,
      text: item.ask.q,
      pane: item.ask.pane ? panesById.get(item.ask.pane) : linkedAgents[0]?.pane,
      workItem: item,
      options: item.ask.options,
      inLater: false,
    } : null
    const ask = paneActive?.kind === 'blocked' ? paneActive : (workAsk ?? paneActive)
    const stage = mapWorkStageToStation(item.stage, item.askFrom)
    const doneStamp = item.stage === 'done' ? toMs(item.doneAt ?? item.updated) : 0
    if (stage === 'done' && doneStamp && now - doneStamp > 7 * DAY) continue

    const deploys = (data?.deployed ?? []).filter(line => line.text.includes(item.id))
    const commits = (data?.commits ?? []).filter(c => c.subject.includes(item.id))
    seenIds.add(item.id)
    allTasks.push({
      id: item.id,
      ref: item.id,
      title: item.title,
      shortTitle: shortTitleOf(item.title),
      projectId: projId,
      projectName: projName,
      bayId,
      bayName: goalRenames[bayId] || origBayName,
      origBayName,
      stage,
      phaseWhy: `Work board stage: ${STATION_LABEL[stage]}`,
      agents: linkedAgents,
      ask,
      laterAsk: paneLater,
      problem: linkedAgents.some(a => a.sweep.length > 0),
      stuck: false,
      last: Math.max(item.updated * 1000, ...linkedAgents.map(a => a.last)),
      doneAt: doneStamp,
      commits,
      deploys,
      sweep: linkedAgents.flatMap(a => a.sweep),
      workItem: item,
      source: 'work',
    })
  }

  // Build project list (always 'all' first, plus every project with at least 1 task or registered in WorkBoard).
  const projMap = new Map<string, FloorProject>()
  for (const wp of workProjects) {
    const id = slugOf(wp.name)
    if (!projMap.has(id)) projMap.set(id, { id, name: prettyProjectName(wp.name), blocked: 0, asks: 0, total: 0 })
  }
  for (const t of allTasks) {
    const entry = projMap.get(t.projectId) ?? { id: t.projectId, name: t.projectName, blocked: 0, asks: 0, total: 0 }
    entry.total += 1
    if (t.ask?.kind === 'blocked') entry.blocked += 1
    else if (t.ask) entry.asks += 1
    projMap.set(t.projectId, entry)
  }
  const realProjects = [...projMap.values()]
    .filter(p => p.total > 0)
    .sort((a, b) => (b.blocked - a.blocked) || (b.asks - a.asks) || (b.total - a.total) || a.name.localeCompare(b.name))
  const totalBlocked = realProjects.reduce((n, p) => n + p.blocked, 0)
  const totalAsks = realProjects.reduce((n, p) => n + p.asks, 0)
  const projects: FloorProject[] = [
    { id: 'all', name: 'All projects', blocked: totalBlocked, asks: totalAsks, total: allTasks.length },
    ...realProjects,
  ]

  const effectiveProject = projects.some(p => p.id === filters.project) ? filters.project : 'all'
  const effectiveFilters: FloorFilters = { ...filters, project: effectiveProject }

  const scopedTasks = allTasks.filter(t => effectiveProject === 'all' || t.projectId === effectiveProject)
  const otherProjectBlocked = effectiveProject === 'all'
    ? 0
    : allTasks.filter(t => t.projectId !== effectiveProject && t.ask?.kind === 'blocked').length

  const visibleTasks = allTasks.filter(t => matchesFilters(t, effectiveFilters, now))
  const unsorted = visibleTasks.filter(t => t.stage === null)

  // Group staged visible tasks into Goal Bays.
  const bayMap = new Map<string, FloorTask[]>()
  for (const t of visibleTasks) {
    if (t.stage === null) continue
    const list = bayMap.get(t.bayId)
    if (list) list.push(t)
    else bayMap.set(t.bayId, [t])
  }

  const allBays: FloorBay[] = [...bayMap.entries()].map(([id, tasks]) => {
    const first = tasks[0]
    const byStage: Record<Station, FloorTask[]> = { triage: [], ready: [], building: [], review: [], done: [], hold: [] }
    for (const t of tasks) if (t.stage) byStage[t.stage].push(t)
    for (const st of STATIONS) {
      byStage[st].sort((a, b) =>
        (a.ask?.kind === 'blocked' ? -1 : 0) - (b.ask?.kind === 'blocked' ? -1 : 0)
        || (a.ask ? -1 : 0) - (b.ask ? -1 : 0)
        || (b.agents.some(x => x.state === 'working') ? 1 : 0) - (a.agents.some(x => x.state === 'working') ? 1 : 0)
        || b.last - a.last)
    }
    return {
      id,
      name: first.bayName,
      origName: first.origBayName,
      projectId: first.projectId,
      projectName: first.projectName,
      health: bayHealthOf(tasks),
      tasks,
      byStage,
      blocked: tasks.filter(t => t.ask?.kind === 'blocked').length,
      asks: tasks.filter(t => t.ask?.kind === 'asks').length,
      working: tasks.reduce((n, t) => n + t.agents.filter(a => a.state === 'working').length, 0),
      done: byStage.done.length,
      last: Math.max(0, ...tasks.map(t => t.last)),
    }
  }).sort((a, b) => HEALTH_RANK[a.health] - HEALTH_RANK[b.health] || b.last - a.last || a.name.localeCompare(b.name))

  const activeBays = allBays.filter(b => b.health !== 'quiet' && b.health !== 'done')
  const quietBays = filters.hideQuiet ? [] : allBays.filter(b => b.health === 'quiet' || b.health === 'done')

  // Call strip: all open asks in the active project scope (never hidden by state/agent filters so urgent prompts stay reachable).
  const calls = scopedTasks
    .filter(t => t.ask)
    .sort((a, b) =>
      (a.ask!.kind === 'blocked' ? -1 : 0) - (b.ask!.kind === 'blocked' ? -1 : 0)
      || (b.ask!.urgent ? 1 : 0) - (a.ask!.urgent ? 1 : 0)
      || a.ask!.since - b.ask!.since)

  const laterTasks = scopedTasks.filter(t => t.laterAsk && !t.ask)

  // Live header counts reflect the active project scope (deduplicated by pane for working/asleep).
  const workingPanes = new Set<string>()
  const asleepPanes = new Set<string>()
  for (const t of scopedTasks) {
    for (const a of t.agents) {
      if (a.state === 'working') workingPanes.add(a.pane.id)
      else if (a.state === 'asleep') asleepPanes.add(a.pane.id)
    }
  }
  const counts: FloorCounts = {
    blocked: calls.filter(t => t.ask!.kind === 'blocked').length,
    asks: calls.filter(t => t.ask!.kind === 'asks').length,
    working: workingPanes.size,
    asleep: asleepPanes.size,
  }

  return {
    projects,
    allTasks,
    scopedTasks,
    visibleTasks,
    unsorted,
    activeBays,
    quietBays,
    allBays,
    calls,
    laterTasks,
    otherProjectBlocked,
    counts,
    parked: floor.parked,
  }
}

export type CommandLevel = 'queue' | 'floor' | 'goals' | 'task'

export type ParsedFloorCommand =
  | { kind: 'empty'; hint: string }
  | { kind: 'navigate'; arg: string; hint: string }
  | { kind: 'status'; query: string; hint: string }
  | { kind: 'bad-target'; ref: string; hint: string }
  | { kind: 'empty-body'; ref: string; hint: string }
  | { kind: 'send'; task: FloorTask; body: string; explicit: boolean; hint: string }
  | { kind: 'confirm-guess'; task: FloorTask; body: string; hint: string }

const REF_TOKEN = /^@([A-Z]{1,3}-?\d{1,6})\b\s*(.*)$/i
const REPLY_LEAD = /^(yes|approve|allow|ship|ok|go|skip|no|deny|continue)\b/i

export function findTaskByRef(tasks: FloorTask[], ref: string): FloorTask | undefined {
  const up = ref.toUpperCase()
  return tasks.find(t => t.id.toUpperCase() === up || t.ref?.toUpperCase() === up)
}

export function parseFloorCommand(
  raw: string,
  model: FloorModel,
  pinnedTaskId: string | null,
): ParsedFloorCommand {
  const s = raw.trim()
  if (!s) {
    return { kind: 'empty', hint: 'Cmd/Ctrl+K command · @B123 target · ? status · > view or project' }
  }
  if (s.startsWith('>')) {
    const arg = s.slice(1).trim()
    return { kind: 'navigate', arg, hint: `Move view to ${arg || 'queue | floor | goals | project | task ID'}` }
  }
  if (s.startsWith('?')) {
    return { kind: 'status', query: s.slice(1).trim(), hint: 'Read-only status question (nothing sent to any tab)' }
  }
  const at = REF_TOKEN.exec(s)
  if (at) {
    const ref = at[1].toUpperCase()
    const body = at[2].trim()
    const task = findTaskByRef(model.allTasks, ref)
    if (!task) return { kind: 'bad-target', ref, hint: `No task ${ref} on the floor right now.` }
    if (!body) return { kind: 'empty-body', ref: task.id, hint: `Add a message after @${task.id} before sending.` }
    const lead = task.ask?.pane ? paneName(task.ask.pane) : task.agents[0]?.name
    return {
      kind: 'send',
      task,
      body,
      explicit: true,
      hint: lead ? `Send to ${task.id} · ${lead} (bound thread)` : `${task.id} has no live tab — open task to start one`,
    }
  }
  if (pinnedTaskId) {
    const task = findTaskByRef(model.allTasks, pinnedTaskId)
    if (task) {
      const lead = task.ask?.pane ? paneName(task.ask.pane) : task.agents[0]?.name
      return {
        kind: 'send',
        task,
        body: s,
        explicit: true,
        hint: lead ? `Send to ${task.id} · ${lead} (bound thread)` : `${task.id} has no live tab`,
      }
    }
  }
  if (REPLY_LEAD.test(s) && model.calls.length > 0) {
    const guess = model.calls[0]
    return {
      kind: 'confirm-guess',
      task: guess,
      body: s,
      hint: `Guessed target ${guess.id} — requires read-back confirmation before sending.`,
    }
  }
  return {
    kind: 'status',
    query: s,
    hint: 'Read-only status query (prefix @B123 to target a tab, or open Friday Live mode)',
  }
}

export function answerStatusQuery(query: string, model: FloorModel): string {
  const q = query.trim()
  const refMatch = /\b([A-Z]{1,3}-?\d{1,6})\b/i.exec(q)
  if (refMatch) {
    const task = findTaskByRef(model.allTasks, refMatch[1])
    if (task) {
      const stage = task.stage ? STATION_LABEL[task.stage] : 'Unsorted'
      const tabs = task.agents.length ? task.agents.map(a => `${a.name} (${a.state})`).join(', ') : 'no live tab'
      return `${task.id} (${task.projectName}) is in ${stage}: ${tabs}. ${task.ask ? `Waiting: “${task.ask.text}”` : task.phaseWhy}`
    }
  }
  if (!q || /need|wait|ask|block|stuck|urgent/i.test(q)) {
    if (!model.calls.length) return 'Nothing waits on you in this view. The floor runs on its own.'
    const top = model.calls.slice(0, 5).map(t => `${t.id} (${t.ask!.kind === 'blocked' ? 'blocked' : 'asks'})`).join(', ')
    return `${model.calls.length} ${model.calls.length === 1 ? 'task waits' : 'tasks wait'} on you: ${top}${model.calls.length > 5 ? ` +${model.calls.length - 5} more` : ''}.`
  }
  return `${model.counts.working} working, ${model.counts.blocked} blocked, ${model.counts.asks} asking you${model.counts.asleep ? `, ${model.counts.asleep} asleep` : ''}.`
}
