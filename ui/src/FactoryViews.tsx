// Subviews for Tether Command Center & Factory Floor:
// - QueueView: prioritized action queue (Needs you, Working, Done, Later) across projects
// - FloorView: full-width orthographic gantry (>=1024px) + phone Bay List (<1024px), Unsorted entrance, collapsible Quiet bays
// - GoalsView: Goal Bay overview cards with inline bay renaming and 6-station micro-bars
// - TaskView: rich two-column task cockpit with 6-station rail, live tabs (Wake for B577, live read-only screen), commits & proof

import { useEffect, useId, useMemo, useRef, useState } from 'react'
import type { CSSProperties } from 'react'
import { AlertTriangle, Check, ChevronDown, ChevronRight, ExternalLink, GitBranch, MessageSquare, MoonStar, OctagonX, Pencil, Play, Tag, Terminal } from 'lucide-react'
import type { Api, CollisionGroup, Footer, Pane, StallAlert } from './api'
import { errorText } from './api'
import { PHASE_NAMES, STATE_NAMES, SWEEP_NAMES, clock, deployLabel, toMs } from './factoryModel'
import type { Agent, History, Sweep, SweepKind, SweepLine } from './factoryModel'
import { STATIONS, STATION_LABEL, STATION_SHORT } from './factoryFloorModel'
import type { BayHealth, FloorBay, FloorModel, FloorTask } from './factoryFloorModel'
import { formatElapsed } from './paneState'
import { freedLabel, isAsleep, sleptFor, wakeNotice, wakeTab } from './sleep'
import { fmtDate, sameDay } from './zone'
import { VerificationCard } from './VerificationCard'
import { fetchVerificationStrict, mergeTaskReceipts } from './verificationReceipts'
import type { VerificationReceipt } from './verificationReceipts'

const SCREEN_MS = 3000

const agoShort = (ms: number, now: number) => {
  if (!ms) return ''
  const sec = Math.max(0, (now - ms) / 1000)
  return sec < 60 ? 'now' : formatElapsed(sec)
}

const whenLabel = (ms: number) => sameDay(ms, Date.now()) ? clock(ms) : `${fmtDate(ms, { day: 'numeric', month: 'short' })} ${clock(ms)}`
const sameLabel = (a: string, b: string) => a.trim().toLowerCase() === b.trim().toLowerCase()

const HEALTH_META: Record<BayHealth, { label: string; mark: string }> = {
  blocked: { label: 'Blocked', mark: '■' },
  needs: { label: 'Needs you', mark: '◆' },
  problem: { label: 'Problem', mark: '▲' },
  moving: { label: 'Moving', mark: '●' },
  quiet: { label: 'Quiet', mark: '○' },
  done: { label: 'Done', mark: '✓' },
}

const ROLE_LABEL: Record<Agent['role'], string> = {
  main: 'Parent',
  worker: 'Worker',
  reviewer: 'Reviewer',
  advisor: 'Advisor',
}

function HealthBadge({ health }: { health: BayHealth }) {
  const meta = HEALTH_META[health]
  return <span className={`ff-health is-${health}`}><span className="ff-mk" aria-hidden="true">{meta.mark}</span>{meta.label}</span>
}

function DroneDot({ agent }: { agent: Agent }) {
  const asleep = agent.state === 'asleep' || isAsleep(agent.pane)
  const displayAgent = agent.pane.sleeping?.agent ?? agent.pane.agent
  const shape = asleep
    ? 'asleep'
    : agent.role === 'reviewer'
      ? 'reviewer'
      : agent.role === 'advisor'
        ? 'advisor'
        : displayAgent === 'codex'
          ? 'codex'
          : 'worker'
  const cls = asleep
    ? 'asleep'
    : agent.state === 'prompt'
      ? (agent.pane.state === 'Approval' ? 'blocked' : 'asks')
      : agent.state === 'waits'
        ? 'asks'
        : agent.state === 'working'
          ? 'busy'
          : 'idle'
  return <i className={`ff-drone ${shape} ${cls}`} title={`${agent.name} · ${ROLE_LABEL[agent.role]} (${displayAgent}) · ${STATE_NAMES[agent.state]}`} />
}

/** Worktree sweep + swarm signal collapsible strip (read-only findings from server/sweep.py, stalls, and collisions). */
export function SweepBanner({ sweep, collisions = [], stalls }: { sweep?: Sweep; collisions?: CollisionGroup[]; stalls?: Record<string, StallAlert> }) {
  const stallEntries = stalls ? Object.entries(stalls) : []
  const hasSweep = Boolean(sweep && sweep.at)
  if (!hasSweep && !collisions.length && !stallEntries.length) return null
  const sweepCount = sweep?.lines.length ?? 0
  const parts: string[] = []
  if (hasSweep) parts.push(sweepCount ? `${sweepCount} ${sweepCount === 1 ? 'finding' : 'findings'}` : 'clean')
  if (collisions.length) parts.push(`${collisions.length} ${collisions.length === 1 ? 'collision' : 'collisions'}`)
  if (stallEntries.length) parts.push(`${stallEntries.length} ${stallEntries.length === 1 ? 'stall' : 'stalls'}`)
  return <details className="ff-sweep">
    <summary>
      <GitBranch size={14} aria-hidden="true" />
      <b>Worktree sweep</b>
      <span>{parts.join(' · ')}</span>
      {hasSweep && sweep && <span className="ff-sweep-meta">checked {whenLabel(sweep.at * 1000)} · every {Math.round(sweep.every / 60)} min</span>}
    </summary>
    {collisions.length > 0 && <ul className="ff-sweep-list">
      {collisions.map(group => <li key={`${group.repo}:${group.files.join(',')}`}>
        <b>Collision in {group.repo}:</b> {group.file_count} {group.file_count === 1 ? 'file' : 'files'} ({group.files.slice(0, 3).join(', ')}{group.files.length > 3 ? ` +${group.files.length - 3}` : ''}) · {group.panes.map(p => p.name).join(', ')}
      </li>)}
    </ul>}
    {stallEntries.length > 0 && <ul className="ff-sweep-list">
      {stallEntries.map(([paneId, alert]) => <li key={paneId}>
        <b>{alert.label} ({paneId}):</b> {alert.detail}
      </li>)}
    </ul>}
    {hasSweep && sweep ? (sweepCount ? <ul className="ff-sweep-list">{sweep.lines.map(line => <li key={line.pane + line.kind}>
      <b>{line.name}: {SWEEP_NAMES[line.kind]}</b> {line.text} {line.branch && <code>{line.branch}</code>}
    </li>)}</ul> : <p className="ff-muted">No worktree tab is behind main, failing checks, or idle over 2 h.</p>) : null}
    <p className="ff-note">Tether only reports worktree status. It never rebases or changes a branch.</p>
  </details>
}

/* ==================== QUEUE VIEW ==================== */
export interface QueueViewProps {
  model: FloorModel
  projectName: string
  scopeBayId: string | null
  sweep?: Sweep
  collisions?: CollisionGroup[]
  stalls?: Record<string, StallAlert>
  now: number
  onClearBayScope: () => void
  onOpenTask: (taskId: string) => void
  onAnswer: (task: FloorTask) => void
  onTarget: (task: FloorTask) => void
  onHandled: (task: FloorTask) => void
  onLater: (task: FloorTask) => void
  onBackFromLater: (task: FloorTask) => void
  onResetFilters: () => void
  onFocusTask?: (task: FloorTask) => void
  hasFilters: boolean
}

export function QueueView({
  model,
  projectName,
  scopeBayId,
  sweep,
  collisions,
  stalls,
  now,
  onClearBayScope,
  onOpenTask,
  onAnswer,
  onTarget,
  onHandled,
  onLater,
  onBackFromLater,
  onResetFilters,
  onFocusTask,
  hasFilters,
}: QueueViewProps) {
  const scopeBay = scopeBayId ? model.allBays.find(b => b.id === scopeBayId) ?? null : null
  const items = scopeBay ? model.visibleTasks.filter(t => t.bayId === scopeBay.id) : model.visibleTasks
  const showProjChip = model.projects.length > 2
  const scopeKey = `${projectName}::${scopeBayId ?? ''}`
  const [backlogPage, setBacklogPage] = useState<{ key: string; limit: number }>({ key: scopeKey, limit: 20 })
  const waitingLimit = backlogPage.key === scopeKey ? backlogPage.limit : 20

  const needs = items
    .filter(t => t.ask)
    .sort((a, b) =>
      (a.ask!.kind === 'blocked' ? -1 : 0) - (b.ask!.kind === 'blocked' ? -1 : 0)
      || (b.ask!.urgent ? 1 : 0) - (a.ask!.urgent ? 1 : 0)
      || a.ask!.since - b.ask!.since)
  const working = items.filter(t => !t.ask && (t.agents.some(a => a.state === 'working') || t.problem))
  const waiting = items.filter(t => !t.ask && !t.agents.some(a => a.state === 'working') && !t.problem && t.stage !== 'done')
  const done = items.filter(t => !t.ask && t.stage === 'done').sort((a, b) => (b.doneAt || b.last) - (a.doneAt || a.last))
  const later = scopeBay ? model.laterTasks.filter(t => t.bayId === scopeBay.id) : model.laterTasks

  const waitingSummary = useMemo(() => {
    let hold = 0
    let ready = 0
    let triage = 0
    for (const t of waiting) {
      if (t.stage === 'hold') hold++
      else if (t.stage === 'ready') ready++
      else triage++
    }
    const parts: string[] = []
    if (ready) parts.push(`${ready} ready`)
    if (hold) parts.push(`${hold} on hold`)
    if (triage) parts.push(`${triage} triage`)
    return parts.join(' · ')
  }, [waiting])

  const metaParts = (t: FloorTask) => {
    const parts: string[] = []
    if (showProjChip) parts.push(t.projectName)
    if (!showProjChip || !sameLabel(t.bayName, t.projectName)) parts.push(t.bayName)
    parts.push(t.stage ? STATION_LABEL[t.stage] : 'Unsorted')
    return parts
  }

  const renderAskRow = (t: FloorTask, kind: 'blocked' | 'asks' | 'later', isLater = false) => {
    const ask = isLater ? t.laterAsk : t.ask
    const lead = ask?.pane ? t.agents.find(a => a.pane.id === ask.pane!.id) ?? t.agents[0] : t.agents[0]
    const canMarkAsk = Boolean(ask?.pane && ask.paneAsk && !isLater)
    const when = agoShort(ask ? ask.since : (t.doneAt || t.last), now)

    return <article
      key={`${kind}-${t.id}`}
      className={`ff-row ff-row-ask k-${kind}`}
      tabIndex={0}
      data-task={t.id}
      data-focus-task={t.id}
      aria-label={`${t.ref ? `${t.ref} ` : ''}${t.title}`}
      onFocus={() => onFocusTask?.(t)}
    >
      <div className="ff-row-body">
        <div className="ff-row-head">
          <button type="button" className="ff-row-open" data-key={`task:${t.id}`} onClick={() => onOpenTask(t.id)}>
            {t.ref && <span className="ff-id">{t.ref}</span>}
            <span className="ff-row-title">{t.title}</span>
          </button>
          {when && <span className="ff-when">{when}</span>}
        </div>

        <div className="ff-row-meta">
          <span className={`ff-row-badge ${ask?.kind === 'blocked' ? 'is-blocked' : 'is-asks'}`}>
            {ask?.kind === 'blocked'
              ? <><OctagonX size={12} aria-hidden="true" />Blocked on permission</>
              : <><MessageSquare size={12} aria-hidden="true" />Asks you</>}
          </span>
          {lead && <span className="ff-row-tab ff-mono">{lead.name}</span>}
          <span className="ff-row-crumb">{metaParts(t).join(' · ')}</span>
        </div>

        {ask && <div className="ff-row-prompt">
          <q>{ask.text}</q>
        </div>}

        {ask && <div className="ff-row-acts">
          {!isLater && <button type="button" className={`ff-btn sm ${ask.kind === 'blocked' ? 'primary' : 'ask-primary'}`} onClick={() => onAnswer(t)}>
            Answer…
          </button>}
          {lead && <button type="button" className="ff-btn sm quiet" onClick={() => onTarget(t)}>Reply in bar</button>}
          {canMarkAsk && <button type="button" className="ff-btn sm quiet" onClick={() => onHandled(t)}>Handled</button>}
          {isLater
            ? <button type="button" className="ff-btn sm quiet" onClick={() => onBackFromLater(t)}>Move back to queue</button>
            : canMarkAsk && <button type="button" className="ff-btn sm quiet" onClick={() => onLater(t)}>Later</button>}
        </div>}
      </div>
    </article>
  }

  const renderActiveCard = (t: FloorTask, kind: 'working' | 'problem' | 'done') => {
    const lead = t.agents.find(a => a.state === 'working') ?? t.agents[0]
    const when = agoShort(t.doneAt || t.last, now)
    const statusText = kind === 'done'
      ? (t.deploys[0]
          ? <>Deployed <span className="ff-mono">{t.deploys[0].commit ?? ''}</span> {deployLabel(t.deploys[0])}</>
          : t.commits[0]
            ? <>Committed <span className="ff-mono">{t.commits[0].hash}</span> {t.commits[0].subject}</>
            : <>{t.phaseWhy}</>)
      : kind === 'problem'
        ? <span className="is-blocked">{t.sweep[0] ? `${SWEEP_NAMES[t.sweep[0].kind]}: ${t.sweep[0].text}` : 'Stalled or failing check. Inspect task.'}</span>
        : lead
          ? <><span className="ff-mono">{lead.name}</span> · {lead.step || STATE_NAMES[lead.state]}</>
          : <>{t.phaseWhy}</>

    return <article
      key={`${kind}-${t.id}`}
      className={`ff-row ff-row-card k-${kind}`}
      tabIndex={0}
      data-task={t.id}
      data-focus-task={t.id}
      aria-label={`${t.ref ? `${t.ref} ` : ''}${t.title}`}
      onFocus={() => onFocusTask?.(t)}
    >
      <div className="ff-row-body">
        <div className="ff-row-head">
          <button type="button" className="ff-row-open" data-key={`task:${t.id}`} onClick={() => onOpenTask(t.id)}>
            {t.ref && <span className="ff-id">{t.ref}</span>}
            <span className="ff-row-title">{t.title}</span>
          </button>
          {when && <span className="ff-when">{when}</span>}
        </div>
        <div className="ff-row-meta">
          <span className="ff-row-crumb">{metaParts(t).join(' · ')}</span>
        </div>
        <div className="ff-row-what">{statusText}</div>
      </div>
    </article>
  }

  const renderBacklogRow = (t: FloorTask) => {
    const stageLabel = t.stage ? STATION_LABEL[t.stage] : 'Unsorted'
    const note = t.phaseWhy && !/^open item,\s*no tab works on it$/i.test(t.phaseWhy.trim()) ? t.phaseWhy : ''
    const loc = showProjChip && !sameLabel(t.bayName, t.projectName)
      ? `${t.projectName} · ${t.bayName}`
      : showProjChip ? t.projectName : t.bayName

    return <article
      key={`wait-${t.id}`}
      className="ff-backlog-row"
      tabIndex={0}
      data-task={t.id}
      data-focus-task={t.id}
      aria-label={`${t.ref ? `${t.ref} ` : ''}${t.title}`}
      onFocus={() => onFocusTask?.(t)}
    >
      <button type="button" className="ff-row-open ff-backlog-btn" data-key={`task:${t.id}`} onClick={() => onOpenTask(t.id)}>
        <div className="ff-backlog-main">
          {t.ref && <span className="ff-id">{t.ref}</span>}
          <span className="ff-backlog-title">{t.title}</span>
        </div>
        <div className="ff-backlog-sub">
          <span className="ff-backlog-loc">{loc}</span>
          <span className={`ff-backlog-stage${t.stage === 'hold' ? ' is-hold' : ''}`}>{stageLabel}</span>
          {note && <span className="ff-backlog-note">{note}</span>}
        </div>
      </button>
    </article>
  }

  const visibleWaiting = waiting.slice(0, waitingLimit)
  const remainingWaiting = Math.max(0, waiting.length - visibleWaiting.length)
  const hasWaitingCol = waiting.length > 0

  return <div className="ff-view-inner">
    <div className="ff-view-head">
      <h2 id="ff-h-queue">Queue</h2>
      <span className="ff-sub">Prioritized work needing you across {projectName}.</span>
      {scopeBay && <span className="ff-scope">
        Bay: <b>{scopeBay.name}</b>
        <button type="button" onClick={onClearBayScope}>Show all</button>
      </span>}
    </div>

    <SweepBanner sweep={sweep} collisions={collisions} stalls={stalls} />

    {items.length === 0 && later.length === 0 ? (
      <div className="ff-empty-card" role="status">
        <h3>{(hasFilters || Boolean(scopeBay)) ? 'No tasks match these filters' : 'No tasks yet'}</h3>
        <p>{(hasFilters || Boolean(scopeBay))
          ? 'Adjust or reset your filters to view the rest of the floor.'
          : `No agent tab or backlog item is open.${model.parked ? ` ${model.parked} idle ${model.parked === 1 ? 'tab' : 'tabs'} from before today are parked.` : ''}`}</p>
        {hasFilters && <button type="button" className="ff-btn primary" onClick={onResetFilters}>Reset filters</button>}
        {!hasFilters && scopeBay && <button type="button" className="ff-btn primary" onClick={onClearBayScope}>Show all bays</button>}
      </div>
    ) : <div className={`ff-q-grid${hasWaitingCol ? '' : ' is-single'}`}>
      <div className="ff-q-main">
        <section className="ff-sec" aria-label="Needs you">
          <div className="ff-sec-head"><h3>Needs you</h3><span className="ff-n">{needs.length}</span></div>
          {needs.length
            ? <div className="ff-rows">{needs.map(t => renderAskRow(t, t.ask!.kind))}</div>
            : <div className="ff-q-calm"><Check size={15} aria-hidden="true" /><span>Nothing needs you right now.</span></div>}
        </section>

        {working.length > 0 && <section className="ff-sec" aria-label="Working and active">
          <div className="ff-sec-head"><h3>Working &amp; active</h3><span className="ff-n">{working.length}</span></div>
          <div className="ff-q-active-grid">{working.map(t => renderActiveCard(t, t.problem ? 'problem' : 'working'))}</div>
        </section>}

        {done.length > 0 && <section className="ff-sec" aria-label="Done">
          <div className="ff-sec-head"><h3>Done</h3><span className="ff-n">{done.length}</span></div>
          <div className="ff-q-active-grid">{done.map(t => renderActiveCard(t, 'done'))}</div>
        </section>}

        {later.length > 0 && <section className="ff-sec" aria-label="Later">
          <div className="ff-sec-head"><h3>Later</h3><span className="ff-n">{later.length}</span></div>
          <div className="ff-rows">{later.map(t => renderAskRow(t, 'later', true))}</div>
        </section>}
      </div>

      {hasWaitingCol && <aside className="ff-q-backlog" aria-label="Queued and on hold">
        <div className="ff-sec-head ff-backlog-head">
          <h3>Queued &amp; waiting</h3>
          <span className="ff-n">{waiting.length}</span>
          {waitingSummary && <span className="ff-backlog-summary">{waitingSummary}</span>}
        </div>
        <div className="ff-backlog-list">
          {visibleWaiting.map(renderBacklogRow)}
        </div>
        {remainingWaiting > 0 && <button
          type="button"
          className="ff-btn sm quiet ff-backlog-more"
          onClick={() => setBacklogPage({ key: scopeKey, limit: waitingLimit + 30 })}
        >
          Show {Math.min(30, remainingWaiting)} more ({remainingWaiting} remaining)
        </button>}
      </aside>}
    </div>}
  </div>
}

/* ==================== FLOOR VIEW (ORTHOGRAPHIC GANTRY + PHONE BAY LIST) ==================== */
export interface FloorViewProps {
  model: FloorModel
  projectName: string
  sweep?: Sweep
  collisions?: CollisionGroup[]
  stalls?: Record<string, StallAlert>
  moved: Set<string>
  now: number
  hasFilters: boolean
  onOpenTask: (taskId: string) => void
  onOpenBay: (bayId: string) => void
  onAnswer: (task: FloorTask) => void
  onResetFilters: () => void
}

export function FloorView({
  model,
  projectName,
  sweep,
  collisions,
  stalls,
  moved,
  now,
  hasFilters,
  onOpenTask,
  onOpenBay,
  onAnswer,
  onResetFilters,
}: FloorViewProps) {
  const [quietOpen, setQuietOpen] = useState(false)
  const showProjTag = model.projects.length > 2
  const firstActiveId = model.activeBays[0]?.tasks[0]?.id ?? model.quietBays[0]?.tasks[0]?.id ?? model.unsorted[0]?.id

  const renderIngot = (t: FloorTask) => {
    const busy = t.agents.some(a => a.state === 'working')
    const warm = !busy && t.last > 0 && (now - t.last) < 15 * 60 * 1000 && t.stage !== 'done'
    const cls = [
      'ff-ingot',
      t.ask ? `is-${t.ask.kind}` : busy ? 'is-busy' : warm ? 'is-warm' : t.stage === 'done' ? 'is-done' : '',
      t.problem && !t.ask ? 'is-problem' : '',
      moved.has(t.id) ? 'is-moved' : '',
    ].filter(Boolean).join(' ')
    const isFirst = t.id === firstActiveId

    return <div key={t.id} className={`ff-ingot-wrap${t.ask ? ' has-beam' : ''}`}>
      {t.ask && <button
        type="button"
        className={`ff-beam is-${t.ask.kind}`}
        onClick={() => onAnswer(t)}
        aria-label={`${t.ask.kind === 'blocked' ? 'Blocked' : 'Asks'}: ${t.id}. ${t.ask.text} Open answer card.`}
      >
        {t.ask.kind === 'blocked' ? <OctagonX size={13} aria-hidden="true" /> : <MessageSquare size={13} aria-hidden="true" />}
        <span>{t.ask.kind === 'blocked' ? 'Blocked' : 'Asks'}</span>
      </button>}

      <button
        type="button"
        className={cls}
        data-nav="floor"
        data-zoom=""
        data-token={t.id}
        data-phase={t.stage ?? 'unsorted'}
        data-key={`task:${t.id}`}
        data-task={t.id}
        data-first={isFirst ? '' : undefined}
        onClick={() => onOpenTask(t.id)}
        aria-label={`${t.ref ?? t.id} ${t.title}. ${t.projectName}, ${t.stage ? STATION_LABEL[t.stage] : 'Unsorted'}${t.ask ? `. ${t.ask.kind === 'blocked' ? 'Blocked' : 'Asks you'}` : ''}.`}
      >
        <span className="ff-ingot-top">
          <span className="ff-ingot-num">{t.ref ?? t.id}</span>
          {t.agents.length > 0 && <span className="ff-drones">
            {t.agents.slice(0, 4).map(a => <DroneDot key={a.pane.id} agent={a} />)}
            {t.agents.length > 4 && <span className="ff-drones-more">+{t.agents.length - 4}</span>}
          </span>}
        </span>
        <span className="ff-ingot-nm">{t.shortTitle}</span>
        {t.deploys.length > 0 && <span className="ff-crate-pill" title={`DEPLOYED.md: ${t.deploys[0].text}`}>▣ {t.deploys[0].commit?.slice(0, 7) || 'deployed'}</span>}
      </button>
    </div>
  }

  const renderGantryBay = (bay: FloorBay) => {
    const hasBeam = bay.tasks.some(t => t.ask)
    return <section key={bay.id} className={`ff-bay${hasBeam ? ' has-beam' : ''}`} aria-label={`${bay.name}, ${HEALTH_META[bay.health].label}`}>
      <button
        type="button"
        className="ff-bay-name"
        data-nav="floor"
        data-key={`bay:${bay.id}`}
        onClick={() => onOpenBay(bay.id)}
        aria-label={`Open ${bay.name} queue (${bay.tasks.length} tasks)`}
      >
        <span className="ff-bay-title">{bay.name}</span>
        <span className="ff-bay-meta">
          {showProjTag && !sameLabel(bay.name, bay.projectName) && <span className="ff-chip proj">{bay.projectName}</span>}
          <HealthBadge health={bay.health} />
          <span className="ff-bay-count">{bay.tasks.length} {bay.tasks.length === 1 ? 'task' : 'tasks'}</span>
        </span>
      </button>

      {STATIONS.map(st => {
        const list = bay.byStage[st]
        const activeCell = list.some(t => t.agents.some(a => a.state === 'working'))
        return <div key={st} className={`ff-cell st-${st}${activeCell ? ' has-active' : ''}`}>
          {list.slice(0, 6).map(renderIngot)}
          {list.length > 6 && <button type="button" className="ff-cell-more" onClick={() => onOpenBay(bay.id)}>
            +{list.length - 6} more
          </button>}
        </div>
      })}
    </section>
  }

  const renderPhoneBayCard = (bay: FloorBay) => {
    const waitingTasks = bay.tasks.filter(t => t.ask)
    const movingTasks = bay.tasks.filter(t => !t.ask && t.agents.some(a => a.state === 'working'))
    return <article key={bay.id} className={`ff-bay-card is-${bay.health}`}>
      <div className="ff-bay-card-head">
        <button type="button" className="ff-bay-card-title" onClick={() => onOpenBay(bay.id)}>
          <span>{bay.name}</span>
        </button>
        <span className="ff-bay-card-badges">
          {showProjTag && !sameLabel(bay.name, bay.projectName) && <span className="ff-chip proj">{bay.projectName}</span>}
          <HealthBadge health={bay.health} />
        </span>
      </div>

      <div className="ff-micro-bar">
        {STATIONS.map(st => {
          const n = bay.byStage[st].length
          return <span key={st} className={`ff-micro-cell st-${st}${n ? ' has-n' : ''}`}>
            <span className="ff-micro-lbl">{STATION_SHORT[st]}</span>
            <span className="ff-micro-n">{n || '·'}</span>
          </span>
        })}
      </div>

      {waitingTasks.length > 0 && <div className="ff-bay-card-calls">
        {waitingTasks.map(t => <button key={t.id} type="button" className={`ff-mini-call is-${t.ask!.kind}`} onClick={() => onAnswer(t)}>
          {t.ask!.kind === 'blocked' ? <OctagonX size={14} aria-hidden="true" /> : <MessageSquare size={14} aria-hidden="true" />}
          <span className="ff-mono">{t.ref ?? t.id}</span>
          <span className="ff-mini-t">{t.title}</span>
          <span className="ff-mini-age">{agoShort(t.ask!.since, now)}</span>
        </button>)}
      </div>}

      {!waitingTasks.length && movingTasks.length > 0 && <div className="ff-bay-card-calls">
        {movingTasks.slice(0, 2).map(t => <button key={t.id} type="button" className="ff-mini-call is-moving" onClick={() => onOpenTask(t.id)}>
          <span className="ff-mono">{t.ref ?? t.id}</span>
          <span className="ff-mini-t">{t.title}</span>
        </button>)}
      </div>}
    </article>
  }

  return <div className="ff-view-inner">
    <div className="ff-view-head">
      <h2 id="ff-h-floor">Factory Floor</h2>
      <span className="ff-sub">Orthographic gantry · {projectName}. Beacons rise on the stage where work waits. Arrow keys move across ingots.</span>
    </div>

    <SweepBanner sweep={sweep} collisions={collisions} stalls={stalls} />

    {model.unsorted.length > 0 && <section className="ff-unsorted" aria-label="Unsorted entrance">
      <span className="ff-unsorted-title">Unsorted entrance</span>
      <span className="ff-unsorted-note">Standalone tabs without a backlog or work-item stage yet:</span>
      <div className="ff-unsorted-pills">
        {model.unsorted.map(t => <button key={t.id} type="button" className="ff-unsorted-pill" data-nav="floor" data-task={t.id} onClick={() => onOpenTask(t.id)}>
          <span className="ff-mono">{t.ref ?? t.id}</span>
          <span>{t.shortTitle}</span>
        </button>)}
      </div>
    </section>}

    {model.activeBays.length === 0 && model.quietBays.length === 0 && model.unsorted.length === 0 ? (
      <div className="ff-empty-card" role="status">
        <h3>No work on the floor</h3>
        <p>{hasFilters ? 'No tasks match your active filters.' : `No agent tab or backlog item is open.${model.parked ? ` ${model.parked} idle tabs from before today are parked.` : ''}`}</p>
        {hasFilters && <button type="button" className="ff-btn primary" onClick={onResetFilters}>Reset filters</button>}
      </div>
    ) : <>
      {/* Desktop orthographic gantry (>=1024px) */}
      <div className="ff-gantry" role="region" aria-label="Orthographic gantry, stations left to right">
        <div className="ff-stations">
          <span className="ff-st-sp">Goal bay</span>
          {STATIONS.map(st => <span key={st} className={`st-${st}`}>{STATION_LABEL[st]}</span>)}
        </div>
        {model.activeBays.map(renderGantryBay)}
        {model.quietBays.length > 0 && (model.activeBays.length === 0 ? (
          model.quietBays.map(renderGantryBay)
        ) : (
          <div className="ff-quiet-wrap">
            <button type="button" className="ff-quiet-toggle" aria-expanded={quietOpen} onClick={() => setQuietOpen(v => !v)}>
              {quietOpen ? <ChevronDown size={15} aria-hidden="true" /> : <ChevronRight size={15} aria-hidden="true" />}
              <span>Quiet &amp; done bays ({model.quietBays.length})</span>
            </button>
            {quietOpen && model.quietBays.map(renderGantryBay)}
          </div>
        ))}
      </div>

      {/* Phone & narrow Bay List (<1024px) */}
      <div className="ff-bay-list" role="region" aria-label="Goal bays">
        {model.activeBays.map(renderPhoneBayCard)}
        {model.quietBays.length > 0 && (model.activeBays.length === 0 ? (
          model.quietBays.map(renderPhoneBayCard)
        ) : (
          <>
            <button type="button" className="ff-quiet-toggle" aria-expanded={quietOpen} onClick={() => setQuietOpen(v => !v)}>
              {quietOpen ? <ChevronDown size={15} aria-hidden="true" /> : <ChevronRight size={15} aria-hidden="true" />}
              <span>Quiet &amp; done bays ({model.quietBays.length})</span>
            </button>
            {quietOpen && model.quietBays.map(renderPhoneBayCard)}
          </>
        ))}
      </div>

      {model.parked > 0 && <p className="ff-parked-note">{model.parked} idle {model.parked === 1 ? 'tab' : 'tabs'} from before today are parked off the floor.</p>}
    </>}
  </div>
}

/* ==================== GOALS VIEW ==================== */
export interface GoalsViewProps {
  model: FloorModel
  projectName: string
  now: number
  hasFilters?: boolean
  onOpenBay: (bayId: string) => void
  onRenameBay: (bayId: string, nextName: string) => void
  onResetFilters?: () => void
  onAutoLabelBays?: () => void
  autoLabelBusy?: boolean
  autoLabelSource?: string
}

export function GoalsView({
  model,
  projectName,
  now,
  hasFilters = false,
  onOpenBay,
  onRenameBay,
  onResetFilters,
  onAutoLabelBays,
  autoLabelBusy = false,
  autoLabelSource,
}: GoalsViewProps) {
  const [editing, setEditing] = useState<string | null>(null)
  const [draft, setDraft] = useState('')
  const inputRef = useRef<HTMLInputElement>(null)
  const renameBtnRefs = useRef<Map<string, HTMLButtonElement>>(new Map())
  const committedRef = useRef<string | null>(null)

  useEffect(() => {
    if (editing) {
      inputRef.current?.focus()
      inputRef.current?.select()
    }
  }, [editing])

  const commit = (bay: FloorBay, save: boolean, restoreFocus = false) => {
    if (editing !== bay.id || committedRef.current === bay.id) return
    committedRef.current = bay.id
    const next = draft.trim()
    setEditing(null)
    if (save && next && next !== bay.name) onRenameBay(bay.id, next)
    if (restoreFocus) renameBtnRefs.current.get(bay.id)?.focus()
  }

  return <div className="ff-view-inner">
    <div className="ff-view-head">
      <h2 id="ff-h-goals">Goals</h2>
      <span className="ff-sub">{model.visibleTasks.length} matching tasks across {model.allBays.length} bays ({projectName}).</span>
      {(onAutoLabelBays || autoLabelSource) && <div className="ff-goals-head-actions">
        {autoLabelSource && <span className="ff-chip" title={`Bay labels from ${autoLabelSource}`}>{autoLabelSource}</span>}
        {onAutoLabelBays && <button
          type="button"
          className="ff-btn sm"
          aria-label="Auto-label bays"
          aria-busy={autoLabelBusy || undefined}
          disabled={autoLabelBusy || model.allBays.length === 0}
          onClick={onAutoLabelBays}
        >
          <Tag size={13} aria-hidden="true" />
          <span>{autoLabelBusy ? 'Labeling…' : 'Auto-label bays'}</span>
        </button>}
      </div>}
    </div>

    {model.allBays.length === 0 ? (
      <div className="ff-empty-card" role="status">
        <h3>{hasFilters ? 'No goal bays match these filters' : 'No goal bays yet'}</h3>
        <p>{hasFilters
          ? 'Reset filters or switch to All projects to see all goal bays.'
          : 'No agent tab or backlog item is open in a goal bay yet.'}</p>
        {hasFilters && onResetFilters && <button type="button" className="ff-btn primary" onClick={onResetFilters}>Reset filters</button>}
      </div>
    ) : <div className="ff-goals-grid">
      {model.allBays.map(bay => <article key={bay.id} className={`ff-goal-card is-${bay.health}`}>
        <div className="ff-goal-top">
          {editing === bay.id ? (
            <input
              ref={inputRef}
              className="ff-rename-input"
              aria-label="Goal bay name"
              value={draft}
              onChange={e => setDraft(e.target.value)}
              onKeyDown={e => {
                if (e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); commit(bay, true, true) }
                else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); commit(bay, false, true) }
              }}
              onBlur={() => commit(bay, true, false)}
            />
          ) : <h3>{bay.name}</h3>}
          <HealthBadge health={bay.health} />
        </div>

        <div className="ff-goal-stats">
          <span className="ff-chip proj">{bay.projectName}</span>
          <span><b>{bay.blocked}</b> blocked</span>
          <span><b>{bay.asks}</b> ask you</span>
          <span><b>{bay.working}</b> working</span>
          <span><b>{bay.done}</b> done</span>
        </div>

        {bay.summary && <p className="ff-goal-summary">{bay.summary}</p>}

        <div className="ff-micro-bar">
          {STATIONS.map(st => {
            const n = bay.byStage[st].length
            return <span key={st} className={`ff-micro-cell st-${st}${n ? ' has-n' : ''}`}>
              <span className="ff-micro-lbl">{STATION_SHORT[st]}</span>
              <span className="ff-micro-n">{n || '·'}</span>
            </span>
          })}
        </div>

        <div className="ff-goal-foot">
          <span className="ff-muted">{bay.last ? `Last change ${agoShort(bay.last, now)}` : 'No recent movement'}</span>
          <div className="ff-goal-acts">
            <button
              ref={el => {
                if (el) renameBtnRefs.current.set(bay.id, el)
                else renameBtnRefs.current.delete(bay.id)
              }}
              type="button"
              className="ff-btn quiet sm"
              onClick={() => { committedRef.current = null; setEditing(bay.id); setDraft(bay.name) }}
            >
              <Pencil size={13} aria-hidden="true" />Rename
            </button>
            <button type="button" className="ff-btn primary sm" onClick={() => onOpenBay(bay.id)}>Open</button>
          </div>
        </div>
      </article>)}
    </div>}
  </div>
}

/* ==================== TASK VIEW ==================== */
export interface TaskViewProps {
  api: Api
  task: FloorTask
  history: History[string]
  now: number
  bays?: { id: string; name: string }[]
  onMoveTask?: (taskId: string, bayId: string) => void
  onRemoveOverride?: (taskId: string) => void
  onOpenPane: (pane: Pane) => void
  onAnswer: (task: FloorTask) => void
  onTarget: (task: FloorTask) => void
  onRefresh: () => void
  onBack: () => void
}

const TASK_WHY_ROW_STYLE: CSSProperties = {
  display: 'flex',
  alignItems: 'center',
  flexWrap: 'wrap',
  gap: '0.45rem 0.85rem',
  minWidth: 0,
}

const TASK_WHY_TEXT_STYLE: CSSProperties = {
  minWidth: 0,
  overflowWrap: 'anywhere',
}

const MOVE_GROUP_STYLE: CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  flexWrap: 'wrap',
  gap: '0.4rem',
  minWidth: 0,
  maxWidth: '100%',
}

const MOVE_LABEL_STYLE: CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: '0.35rem',
  minWidth: 0,
  maxWidth: '100%',
}

const MOVE_TITLE_STYLE: CSSProperties = {
  fontWeight: 600,
  whiteSpace: 'nowrap',
}

const MOVE_SELECT_STYLE: CSSProperties = {
  minHeight: '1.85rem',
  minWidth: 0,
  maxWidth: '100%',
  padding: '0.15rem 0.55rem',
  borderRadius: '8px',
  border: '1px solid var(--ff-ctrl)',
  backgroundColor: 'var(--ff-bg)',
  color: 'var(--ff-ink)',
  fontFamily: 'var(--ff-body)',
  fontSize: '0.8125rem',
  fontWeight: 600,
  lineHeight: 1.35,
}

const MOVE_OPTION_STYLE: CSSProperties = {
  backgroundColor: 'var(--ff-surface)',
  color: 'var(--ff-ink)',
}

function LiveAgentScreen({ id, api, agent }: { id?: string; api: Api; agent: Agent }) {
  const [screen, setScreen] = useState<{ text: string; error: string }>({ text: '', error: '' })
  const [footer, setFooter] = useState<Footer | null>(null)
  const paneId = agent.pane.id
  const paneAgent = agent.pane.agent
  const asleep = isAsleep(agent.pane)

  useEffect(() => {
    if (asleep) return
    let live = true
    let timer: ReturnType<typeof setTimeout>
    const ctrl = new AbortController()
    const encodedId = encodeURIComponent(paneId)
    const load = () => {
      api<{ text: string }>(`screen?session=${encodedId}&lines=60`, undefined, ctrl.signal, undefined, 8000, 'low').then(
        res => { if (live) setScreen({ text: res.text, error: '' }) },
        err => { if (live && (err as Error).name !== 'AbortError') setScreen(old => ({ ...old, error: errorText(err) })) },
      ).finally(() => { if (live) timer = setTimeout(load, SCREEN_MS) })
    }
    load()
    if (paneAgent !== 'shell') {
      api<Footer>(`footer?session=${encodedId}`, undefined, ctrl.signal, undefined, 8000, 'low').then(
        res => { if (live) setFooter(res) },
        () => undefined,
      )
    }
    return () => { live = false; clearTimeout(timer); ctrl.abort() }
  }, [api, paneId, paneAgent, asleep])

  const contextPct = footer?.context?.percent ?? agent.pane.context_percent
  return <div id={id} className="ff-live-screen">
    <div className="ff-live-screen-head">
      <Terminal size={14} aria-hidden="true" />
      <b>Live screen</b>
      <span>{agent.name} · {agent.pane.agent}{footer?.model ? ` · ${footer.model}` : ''}{contextPct != null ? ` · ${Math.round(contextPct)}% ctx` : ''}</span>
      <span className="ff-live-ro">read-only</span>
    </div>
    {screen.error && <p className="ff-err" role="alert">{screen.error}</p>}
    {screen.text
      ? <pre className="ff-screen-pre" tabIndex={0} aria-label={`Live screen of ${agent.name}`}>{screen.text}</pre>
      : <p className="ff-muted">{screen.error ? 'Could not read screen.' : 'Loading live screen…'}</p>}
  </div>
}

export function TaskView({
  api,
  task,
  history,
  now,
  bays,
  onMoveTask,
  onRemoveOverride,
  onOpenPane,
  onAnswer,
  onTarget,
  onRefresh,
  onBack,
}: TaskViewProps) {
  const moveSelectId = useId()
  const liveScreenId = useId()
  const [inspectPaneId, setInspectPaneId] = useState<string | null>(null)
  const [waking, setWaking] = useState<string | null>(null)
  const [wakeMsg, setWakeMsg] = useState('')
  const [tabFilter, setTabFilter] = useState<'all' | 'asleep'>('all')

  const bayOptions = useMemo(() => {
    if (!bays?.length) return []
    const seen = new Set<string>()
    const out: { id: string; name: string }[] = []
    for (const bay of bays) {
      if (!bay.id || seen.has(bay.id)) continue
      seen.add(bay.id)
      out.push({ id: bay.id, name: bay.name || bay.id })
    }
    if (task.bayId && !seen.has(task.bayId)) {
      seen.add(task.bayId)
      out.unshift({ id: task.bayId, name: task.bayName || task.bayId })
    }
    if (task.origBayId && !seen.has(task.origBayId)) {
      seen.add(task.origBayId)
      out.push({ id: task.origBayId, name: task.origBayName || task.origBayId })
    }
    return out
  }, [bays, task.bayId, task.bayName, task.origBayId, task.origBayName])

  const showMoveSelect = Boolean(onMoveTask && bayOptions.length > 0)
  const showRemoveOverride = Boolean(task.overriddenBay && onRemoveOverride)

  const asleepCount = task.agents.filter(a => a.state === 'asleep' || isAsleep(a.pane)).length
  const visibleAgents = tabFilter === 'asleep' ? task.agents.filter(a => a.state === 'asleep' || isAsleep(a.pane)) : task.agents
  const inspected = task.agents.find(a => a.pane.id === inspectPaneId && !isAsleep(a.pane) && a.pane.agent_channel !== 'acp') ?? null
  const proofTools = task.agents.flatMap(agent =>
    agent.tools.filter(tool => /(test|unittest|tsc -b|eslint|screenshot|SHOTS=|playwright)/i.test(`${tool.name} ${tool.title}`))
      .map(tool => ({ agent: agent.name, tool })),
  )
  const sortedPaneIds = useMemo(() => {
    const workers = task.agents.filter(a => a.role !== 'reviewer').map(a => a.pane.id)
    const ids = workers.length ? workers : task.agents.map(a => a.pane.id)
    return [...new Set(ids.filter(Boolean))].sort()
  }, [task.agents])
  const verifyKey = `${task.id}|${sortedPaneIds.join(',')}`
  const [verifyState, setVerifyState] = useState<{
    key: string
    receipt: VerificationReceipt | null
    stale: boolean
  }>({ key: '', receipt: null, stale: false })

  useEffect(() => {
    const paneIds = verifyKey.slice(verifyKey.indexOf('|') + 1).split(',').filter(Boolean)
    if (!paneIds.length) return
    let active = true
    const ctrl = new AbortController()
    fetchVerificationStrict(api, paneIds, ctrl.signal).then(
      map => {
        if (!active) return
        setVerifyState({
          key: verifyKey,
          receipt: mergeTaskReceipts(map, paneIds),
          stale: false,
        })
      },
      err => {
        if (!active || (err as Error)?.name === 'AbortError') return
        setVerifyState(prev => (
          prev.key === verifyKey && prev.receipt
            ? { ...prev, stale: true }
            : { key: verifyKey, receipt: null, stale: true }
        ))
      },
    )
    return () => {
      active = false
      ctrl.abort()
    }
  }, [api, verifyKey])

  const receipt = verifyState.key === verifyKey ? verifyState.receipt : null
  const receiptStale = verifyState.key === verifyKey && verifyState.stale
  const receiptLoading = sortedPaneIds.length > 0 && verifyState.key !== verifyKey
  const backlogDone = task.item?.status?.kind === 'done' ? task.item.status.text : null
  const backlogNotes = useMemo(
    () => (task.item?.details ?? [])
      .filter(d => /screenshot|shots|test|proof|verified/i.test(d.text))
      .map(d => ({ key: String(d.line), text: d.text })),
    [task.item],
  )
  const canOpenReviewerPane = (paneId: string) => task.agents.some(a => a.pane.id === paneId)
  const openReviewerPane = (paneId: string) => {
    const match = task.agents.find(a => a.pane.id === paneId)
    if (match) onOpenPane(match.pane)
  }

  const handleWake = async (agent: Agent) => {
    setWaking(agent.pane.id)
    setWakeMsg('')
    try {
      const res = await wakeTab(api, agent.pane)
      const note = wakeNotice(res, agent.name)
      setWakeMsg(note || `Woke ${agent.name} on the same session.`)
      onRefresh()
    } catch (err) {
      setWakeMsg(errorText(err))
    } finally {
      setWaking(null)
    }
  }

  return <div className="ff-view-inner ff-task-view">
    <div className="ff-task-crumbs">
      <button type="button" className="ff-btn quiet sm" onClick={onBack}>← Back</button>
      <span className="ff-chip proj">{task.projectName}</span>
      {!sameLabel(task.bayName, task.projectName) && <span className="ff-chip">{task.bayName}</span>}
      <span className={`ff-chip ${task.stage ? 'stage' : 'unsorted'}`}>{task.stage ? STATION_LABEL[task.stage] : 'Unsorted'}</span>
    </div>

    <div className="ff-task-head">
      <h2 id="ff-h-task">
        {task.ref && <span className="ff-task-ref">{task.ref}</span>}
        <span>{task.title}</span>
      </h2>
      {(() => {
        const stalls = task.agents.filter(a => a.pane.stall).map(a => a.pane.stall!)
        const collisions = task.agents.filter(a => a.pane.collision).map(a => a.pane.collision!)
        if (!stalls.length && !collisions.length) return null
        return <div className="ff-swarm-tags">
          {stalls[0] && <span className="ff-signal-tag is-stall"><AlertTriangle size={12} aria-hidden="true" />{stalls[0].label}</span>}
          {collisions[0] && <span className={`ff-signal-tag is-collision${collisions[0].severity === 'high' ? ' is-high' : ''}`}>
            <GitBranch size={12} aria-hidden="true" />{collisions[0].file_count} {collisions[0].file_count === 1 ? 'file' : 'files'} overlap in {collisions[0].repo}
          </span>}
        </div>
      })()}
      <div className="ff-task-why" style={(showMoveSelect || showRemoveOverride) ? TASK_WHY_ROW_STYLE : undefined}>
        <span style={TASK_WHY_TEXT_STYLE}><b>Why here:</b> {task.phaseWhy}</span>
        {(showMoveSelect || showRemoveOverride) && <span style={MOVE_GROUP_STYLE}>
          {showMoveSelect && <span style={MOVE_LABEL_STYLE}>
            <label htmlFor={moveSelectId} style={MOVE_TITLE_STYLE}>Move to:</label>
            <select
              id={moveSelectId}
              style={MOVE_SELECT_STYLE}
              value={task.bayId}
              onChange={e => {
                const nextBayId = e.target.value
                if (!nextBayId || nextBayId === task.bayId) return
                if (task.overriddenBay && nextBayId === task.origBayId && onRemoveOverride) {
                  onRemoveOverride(task.id)
                } else {
                  onMoveTask?.(task.id, nextBayId)
                }
              }}
            >
              {bayOptions.map(bay => <option key={bay.id} value={bay.id} style={MOVE_OPTION_STYLE}>{bay.name}</option>)}
            </select>
          </span>}
          {showRemoveOverride && <button
            type="button"
            className="ff-btn quiet sm"
            title={`Return to ${task.origBayName}`}
            onClick={() => onRemoveOverride?.(task.id)}
          >
            Remove override
          </button>}
        </span>}
      </div>
    </div>

    {/* 6-station pipeline rail */}
    <ol className="ff-rail" aria-label="Task stage">
      {STATIONS.map(st => {
        const cur = task.stage === st
        return <li key={st} className={`ff-rail-step${cur ? ' is-current' : ''}`} aria-current={cur ? 'step' : undefined}>
          {cur && <span aria-hidden="true">▸ </span>}{STATION_LABEL[st]}
        </li>
      })}
    </ol>

    {/* Urgent ask callout if task currently waits on you */}
    {task.ask && <div className={`ff-task-ask is-${task.ask.kind}`}>
      <div className="ff-task-ask-copy">
        <span className="ff-task-ask-kicker">
          {task.ask.kind === 'blocked' ? <OctagonX size={15} aria-hidden="true" /> : <MessageSquare size={15} aria-hidden="true" />}
          <b>{task.ask.kind === 'blocked' ? 'Blocked on permission' : 'Asks you'}</b>
          <span>· waited {agoShort(task.ask.since, now)}</span>
        </span>
        <p>{task.ask.text}</p>
      </div>
      <div className="ff-task-ask-acts">
        <button type="button" className={`ff-btn ${task.ask.kind === 'blocked' ? 'primary' : 'ask-primary'}`} onClick={() => onAnswer(task)}>Answer…</button>
        {task.ask.pane && <button type="button" className="ff-btn quiet" onClick={() => onOpenPane(task.ask!.pane!)}>
          <ExternalLink size={14} aria-hidden="true" />Open tab
        </button>}
      </div>
    </div>}

    {wakeMsg && <p className="ff-status-banner" role="status">{wakeMsg}</p>}

    <div className="ff-task-grid">
      {/* Left column: Tabs & Live screen */}
      <section className="ff-panel" aria-labelledby="ff-tabs-h">
        <div className="ff-panel-head">
          <h3 id="ff-tabs-h">Tabs on this task ({task.agents.length})</h3>
          {asleepCount > 0 && <div className="ff-seg-mini">
            <button type="button" aria-pressed={tabFilter === 'all'} onClick={() => setTabFilter('all')}>All ({task.agents.length})</button>
            <button type="button" aria-pressed={tabFilter === 'asleep'} onClick={() => setTabFilter('asleep')}>
              <MoonStar size={12} aria-hidden="true" />Asleep ({asleepCount})
            </button>
          </div>}
        </div>

        {visibleAgents.length ? <div className="ff-tab-list">
          {visibleAgents.map(agent => {
            const asleep = agent.state === 'asleep' || isAsleep(agent.pane)
            const isAcp = agent.pane.agent_channel === 'acp'
            const displayAgent = agent.pane.sleeping?.agent ?? agent.pane.agent
            const active = !asleep && !isAcp && inspectPaneId === agent.pane.id
            return <div key={agent.pane.id} className={`ff-tab-card${active ? ' is-inspected' : ''}`}>
              <div className="ff-tab-top">
                <DroneDot agent={agent} />
                <b>{agent.name}</b>
                <span className="ff-chip">{ROLE_LABEL[agent.role]} · {displayAgent}</span>
                <span className={`ff-tab-state is-${agent.state}`}>{STATE_NAMES[agent.state]}</span>
              </div>
              <p className="ff-tab-step">
                {asleep && agent.pane.sleeping
                  ? `Asleep for ${sleptFor(agent.pane.sleeping.slept_at, now)} · freed ${freedLabel(agent.pane.sleeping.freed_mb)}`
                  : agent.step}
              </p>
              <div className="ff-tab-acts">
                <button type="button" className="ff-btn primary sm" onClick={() => onOpenPane(agent.pane)}>
                  <ExternalLink size={13} aria-hidden="true" />Open tab
                </button>
                {asleep ? (
                  <button type="button" className="ff-btn sm" disabled={waking === agent.pane.id} onClick={() => void handleWake(agent)}>
                    <Play size={13} aria-hidden="true" />{waking === agent.pane.id ? 'Waking…' : 'Wake'}
                  </button>
                ) : !isAcp && (
                  <button
                    type="button"
                    className="ff-btn quiet sm"
                    aria-expanded={active}
                    aria-controls={active ? liveScreenId : undefined}
                    onClick={() => setInspectPaneId(active ? null : agent.pane.id)}
                  >
                    <Terminal size={13} aria-hidden="true" />Live screen
                  </button>
                )}
                {!asleep && <button type="button" className="ff-btn quiet sm" onClick={() => onTarget(task)}>Reply in bar</button>}
              </div>

              {agent.tools.length > 0 && <details className="ff-tools-details">
                <summary>Recent steps ({agent.tools.length})</summary>
                <ol className="ff-proof-list" reversed>
                  {[...agent.tools].reverse().slice(0, 8).map((tool, i) => <li key={i} className={tool.error ? 'is-err' : ''}>
                    <b>{tool.name}</b> {tool.title} {tool.at ? <span className="ff-mono">{clock(toMs(tool.at))}</span> : null}
                  </li>)}
                </ol>
              </details>}
            </div>
          })}
        </div> : <p className="ff-muted">No tab works on this item yet.</p>}

        {inspected && <LiveAgentScreen key={inspected.pane.id} id={liveScreenId} api={api} agent={inspected} />}
      </section>

      {/* Right column: Reviews & Verification, Commits, Worktree sweep, Phase history */}
      <div className="ff-task-side">
        <VerificationCard
          receipt={receipt}
          loading={receiptLoading}
          stale={receiptStale}
          deploys={task.deploys}
          fallbackProofTools={proofTools}
          backlogDone={backlogDone}
          backlogNotes={backlogNotes}
          onOpenPane={openReviewerPane}
          canOpenPane={canOpenReviewerPane}
        />

        <section className="ff-panel" aria-labelledby="ff-commits-h">
          <div className="ff-panel-head"><h3 id="ff-commits-h">Commits ({task.commits.length})</h3></div>
          {task.commits.length ? <ul className="ff-proof-list">
            {task.commits.map(c => <li key={c.hash + c.repo}>
              <code className="ff-commit-hash">{c.hash}</code>
              <span>{c.subject} <small className="ff-muted">{c.repo} · {clock(c.at * 1000)}</small></span>
            </li>)}
          </ul> : <p className="ff-muted">{task.ref ? `No recent commit names ${task.ref}.` : 'Standalone tabs have no linked commits.'}</p>}
        </section>

        {task.sweep.length > 0 && <section className="ff-panel" aria-labelledby="ff-sweep-h">
          <div className="ff-panel-head"><h3 id="ff-sweep-h"><AlertTriangle size={14} aria-hidden="true" />Worktree sweep</h3></div>
          <ul className="ff-proof-list">{task.sweep.map((line: SweepLine) => <li key={line.pane + line.kind}>
            <span><b>{SWEEP_NAMES[line.kind as SweepKind]}</b> {line.text} {line.branch && <code>{line.branch}</code>}</span>
          </li>)}</ul>
        </section>}

        <section className="ff-panel" aria-labelledby="ff-hist-h">
          <div className="ff-panel-head"><h3 id="ff-hist-h">Phase history</h3></div>
          {history.length ? <ol className="ff-timeline">
            {history.map((entry, i) => <li key={i}><b>{PHASE_NAMES[entry.phase]}</b> <span>from {whenLabel(entry.at)}</span></li>)}
          </ol> : <p className="ff-muted">No phase transitions recorded yet.</p>}
        </section>
      </div>
    </div>
  </div>
}
