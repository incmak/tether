// Catch up: the sidebar view for "what needs me, and what changed?". Tabs that wait on you, grouped by goal (a stack,
// or the session), broken outcomes, stalled/looping working tabs, active file collisions, then turns that finished
// since you looked, then healthy working tabs behind one button.
import { useId, useState } from 'react'
import { AlertTriangle, Check, CheckCheck, ChevronRight, GalleryVerticalEnd, GitMerge, ListChecks } from 'lucide-react'
import type { BrokenOutcome, CollisionGroup, Pane } from './api'
import type { Prefs } from './prefs'
import { SortButton } from './Attention'
import { ReminderRows } from './Attention'
import type { DueReminders, ReviewEntry } from './Attention'
import { LATE } from './attention'
import { age } from './needs'
import { SkeletonRows } from './Skeleton'
import { catchUpGoals, finishedPanes, waitedSince, waitsOnYou } from './catchUp'
import type { Goal } from './catchUp'
import { RunningList, chatTitle, runningPanes } from './Sidebar'
import './CatchUp.css'
import type { Session } from './Sidebar'
import { ContextMark } from './ContextMark'
import { contextWarning } from './usage'
import { shownWorking } from './paneState'
import { reviewBadgeTone, verdictLabel } from './verificationReceipts'

const FINISHED_SHOWN = 5

interface Props {
  sessions: Session[]
  prefs: Prefs
  update: (change: (current: Prefs) => Partial<Prefs>) => void
  selected?: string
  loaded: boolean
  error: string
  now: number
  review?: ReviewEntry
  reminder?: DueReminders
  brokenOutcomes?: BrokenOutcome[]
  collisions?: CollisionGroup[]
  onOpen: (pane: Pane) => void
  onDeck?: () => void
}

export function CatchUp({
  sessions,
  prefs,
  update,
  selected,
  loaded,
  error,
  now,
  review,
  reminder,
  brokenOutcomes = [],
  collisions = [],
  onOpen,
  onDeck,
}: Props) {
  const ids = { needs: useId(), finished: useId(), working: useId(), collisions: useId() }
  const [allFinished, setAllFinished] = useState(false)
  const [showWorking, setShowWorking] = useState(false)
  const [openReviews, setOpenReviews] = useState<Record<string, boolean>>({})
  // A finished row you open stays in its place while that turn is open, so the keyboard and focus keep their place.
  // Leaving the tab ends it: the turn is read then.
  const [kept, setKept] = useState<{ id: string; finished: number }>()
  const [was, setWas] = useState(selected)
  if (selected !== was) { setWas(selected); if (kept?.id === was) setKept(undefined) }
  if (!loaded) return error ? null : <SkeletonRows count={4} label="Finding what needs you…" className="sidebar-skeleton" meta={false} />
  const allPanes = sessions.flatMap(session => session.panes)
  const paneById = new Map(allPanes.map(pane => [pane.id, pane]))
  const nameOf = (pane: Pane) => chatTitle(pane, sessions.find(session => session.id === pane.tmux_session))
  const newest = prefs.waitingOrder === 'newest'
  const goals = catchUpGoals(sessions, now, prefs.attention)
  const shownGoals = newest ? [...goals].reverse().map(goal => ({ ...goal, panes: [...goal.panes].reverse() })) : goals
  const waiting = goals.reduce((sum, goal) => sum + goal.panes.length, 0)
  const unread = finishedPanes(sessions, prefs.seen, selected, now, prefs.attention)
  // Only the same finished turn stays, and only while the tab neither works nor waits on you.
  const keptPane = kept && kept.id === selected && !unread.some(pane => pane.id === kept.id) ? allPanes
    .find(pane => pane.id === kept.id && pane.finished === kept.finished && pane.state !== 'Working' && !waitsOnYou(pane, now, prefs.attention)) : undefined
  const finished = keptPane ? [...unread, keptPane].sort((a, b) => (b.finished ?? 0) - (a.finished ?? 0)) : unread
  // The deck shows each tab that waits: an ask as its card, a wait by state only (an approval with no ask) as a card that opens the tab.
  const asks = prefs.attention ? waiting : 0
  const working = runningPanes(sessions).filter(item => shownWorking(item.pane))
  const stalledWorking = working.filter(item => Boolean(item.pane.stall))
  const healthyWorking = working.filter(item => !item.pane.stall)
  const markRead = () => update(current => ({ seen: { ...current.seen, ...Object.fromEntries(unread.map(pane => [pane.id, pane.finished ?? now])) } }))
  // The open row always shows, also past the first five.
  const folded = finished.filter((pane, at) => at < FINISHED_SHOWN || pane.id === selected), hidden = finished.length - folded.length
  const shownFinished = allFinished ? finished : folded
  const needsCount = waiting + brokenOutcomes.length + (reminder?.items.length ?? 0)
  return <div className="catchup">
    {waiting > 0 || brokenOutcomes.length > 0 || review || reminder ? <section className="catchup-part" aria-labelledby={ids.needs}>
      <h2 className="catchup-head" id={ids.needs}><span className="catchup-mark need" aria-hidden="true" />Needs you<span className="catchup-count">· {needsCount}</span>
        {waiting > 1 && <SortButton order={prefs.waitingOrder ?? 'oldest'} onOrder={waitingOrder => update(() => ({ waitingOrder }))} />}
        {onDeck && asks > 0 && <button type="button" className="icon-button waiting-sort" aria-label="Answer one by one" title="Answer one by one" onClick={onDeck}><GalleryVerticalEnd size={15} aria-hidden="true" /></button>}
      </h2>
      {shownGoals.map(goal => <GoalBlock key={goal.key} goal={goal} now={now} selected={selected} paneById={paneById} openReviews={openReviews} setOpenReviews={setOpenReviews} nameOf={nameOf} onOpen={onOpen} />)}
      {brokenOutcomes.length > 0 && <ul className="catchup-rows catchup-outcomes">
        {brokenOutcomes.map(item => <li key={item.id} className="catchup-outcome">
          <AlertTriangle size={14} className="catchup-outcome-icon" aria-hidden="true" />
          <span className="catchup-outcome-body">
            <span className="catchup-outcome-title">Broken outcome: {item.title}</span>
            {item.summary && <span className="catchup-outcome-summary">{item.summary}</span>}
          </span>
        </li>)}
      </ul>}
      {review && <button type="button" className="catchup-row catchup-review" aria-label={`Review lessons: ${review.label}`} title={review.label} onClick={review.onOpen}>
        <ListChecks size={14} className="catchup-icon" aria-hidden="true" /><span className="catchup-name">Review lessons</span></button>}
      {reminder && <ReminderRows due={reminder} now={now} className="catchup-row catchup-review" list />}
    </section> : null}
    {collisions.length > 0 && <section className="catchup-part catchup-collisions" aria-labelledby={ids.collisions}>
      <h2 className="catchup-head" id={ids.collisions}><GitMerge size={13} className="catchup-collision-icon" aria-hidden="true" />File collisions<span className="catchup-count">· {collisions.length}</span></h2>
      <ul className="catchup-collision-list">
        {collisions.map(group => <li key={`${group.repo}:${group.files.join(',')}`} className={`catchup-collision-item is-${group.severity}`}>
          <div className="catchup-collision-head">
            <span className="catchup-collision-repo">{group.repo}</span>
            <span className="catchup-collision-meta">{group.file_count} {group.file_count === 1 ? 'file' : 'files'}{group.same_checkout ? ' · same checkout' : ''}</span>
          </div>
          {group.files.length > 0 && <p className="catchup-collision-files">{group.files.slice(0, 3).join(', ')}{group.files.length > 3 ? ` +${group.files.length - 3}` : ''}</p>}
          <div className="catchup-collision-panes">
            {group.panes.map(peer => {
              const target = paneById.get(peer.pane)
              if (!target) return <span key={peer.pane} className="catchup-collision-peer">{peer.name}</span>
              return <button key={peer.pane} type="button" className="catchup-collision-btn" onClick={() => onOpen(target)}>{peer.name}</button>
            })}
          </div>
        </li>)}
      </ul>
    </section>}
    {finished.length > 0 && <section className="catchup-part" aria-labelledby={ids.finished}>
      <h2 className="catchup-head" id={ids.finished}><span className="catchup-mark done" aria-hidden="true" />Finished since you looked<span className="catchup-count">· {finished.length}</span>
        {unread.length > 0 && <button type="button" className="icon-button waiting-sort" aria-label="Mark all finished as read" title="Mark all as read" onClick={markRead}><CheckCheck size={15} aria-hidden="true" /></button>}
      </h2>
      <ul className="catchup-rows">{shownFinished.map(pane => {
        const hasReviewInfo = reviewParts(pane).length > 0
        const sessionName = sessions.find(session => session.id === pane.tmux_session)?.name
        if (!hasReviewInfo) {
          return <li key={pane.id}><button type="button" className="catchup-row" aria-current={pane.id === selected ? 'page' : undefined} onClick={() => { setKept({ id: pane.id, finished: pane.finished ?? 0 }); onOpen(pane) }}>
            <span className="catchup-dot done" aria-hidden="true" />
            <span className="catchup-tab"><span className="catchup-name">{nameOf(pane)}</span><ContextMark warning={contextWarning(pane)} /></span>
            <span className="catchup-age"><span className="visually-hidden">finished </span>{age(pane.finished ?? now, now)}</span>
            <span className="catchup-next">{sessionName}</span>
          </button></li>
        }
        const expanded = Boolean(openReviews[pane.id])
        return <li key={pane.id} className="catchup-has-review-line">
          <button type="button" className="catchup-row" aria-current={pane.id === selected ? 'page' : undefined} onClick={() => { setKept({ id: pane.id, finished: pane.finished ?? 0 }); onOpen(pane) }}>
            <span className="catchup-dot done" aria-hidden="true" />
            <span className="catchup-tab"><span className="catchup-name">{nameOf(pane)}</span><ContextMark warning={contextWarning(pane)} /></span>
            <span className="catchup-age"><span className="visually-hidden">finished </span>{age(pane.finished ?? now, now)}</span>
            <span className="catchup-next">{sessionName}</span>
          </button>
          <ReviewBar pane={pane} name={nameOf(pane)} expanded={expanded} paneById={paneById}
            onToggle={() => setOpenReviews(prev => ({ ...prev, [pane.id]: !prev[pane.id] }))} onOpen={onOpen} />
        </li>
      })}</ul>
      {hidden > 0 && <button type="button" className="catchup-more" aria-expanded={allFinished} onClick={() => setAllFinished(!allFinished)}>{allFinished ? 'Show fewer' : `+${hidden} more`}</button>}
    </section>}
    {!waiting && !brokenOutcomes.length && !collisions.length && !review && !reminder && !finished.length && !stalledWorking.length && <p className="catchup-empty"><Check size={16} aria-hidden="true" />You are caught up.</p>}
    {working.length > 0 && <section className="catchup-part">
      {stalledWorking.length > 0 && <ul className="catchup-rows catchup-stalls" aria-label="Stalled or looping working tabs">
        {stalledWorking.map(({ pane }) => {
          const stall = pane.stall!
          const name = nameOf(pane)
          return <li key={pane.id}><button type="button" className="catchup-row catchup-stall-row" aria-current={pane.id === selected ? 'page' : undefined}
            aria-label={`${name}, ${stall.label}. ${stall.detail}`} onClick={() => onOpen(pane)}>
            <AlertTriangle size={14} className="catchup-stall-icon" aria-hidden="true" />
            <span className="catchup-tab"><span className="catchup-name">{name}</span></span>
            <span className="catchup-age late">{stall.label}</span>
            <span className="catchup-next" title={stall.detail}>{stall.detail}</span>
          </button></li>
        })}
      </ul>}
      {healthyWorking.length > 0 && <>
        <button type="button" className="catchup-toggle" aria-expanded={showWorking} aria-controls={ids.working} onClick={() => setShowWorking(!showWorking)}>
          <span className="catchup-mark working" aria-hidden="true" />{showWorking ? 'Hide' : 'Show'} {healthyWorking.length} working<ChevronRight size={14} className="chevron" aria-hidden="true" />
        </button>
        {showWorking && <div id={ids.working}><RunningList running={healthyWorking} selected={selected} seen={prefs.seen} onOpen={onOpen} /></div>}
      </>}
    </section>}
  </div>
}

// "N linked" (waiting) says nothing you can act on, so it does not earn a control.
const reviewParts = (pane: Pane) => [
  pane.review_summary && pane.review_summary.status !== 'waiting' ? pane.review_summary.label : '',
  pane.not_checked?.trim() ? 'Not checked' : '',
].filter(Boolean)

function ReviewBar({
  pane,
  name,
  compact = false,
  expanded,
  paneById,
  onToggle,
  onOpen,
}: {
  pane: Pane
  name: string
  compact?: boolean
  expanded: boolean
  paneById: Map<string, Pane>
  onToggle: () => void
  onOpen: (pane: Pane) => void
}) {
  const detailId = useId()
  const rs = pane.review_summary
  const nc = pane.not_checked?.trim()
  const summary = reviewParts(pane).join(' · ')
  const canExpand = Boolean(nc || (rs && rs.reviewers.length > 0))
  if (!summary || !canExpand) return null
  const alert = Boolean(rs && reviewBadgeTone(rs.status) === 'danger')
  return <>
    <button
      type="button"
      className={`catchup-rev-toggle${alert ? ' is-danger' : ''}`}
      title={summary}
      aria-expanded={expanded}
      aria-controls={expanded ? detailId : undefined}
      aria-label={`${summary}, review details for ${name}`}
      onClick={onToggle}
    >
      {alert && <AlertTriangle size={13} aria-hidden="true" />}
      {!compact && <span>{summary}</span>}
      <ChevronRight size={14} className="chevron" aria-hidden="true" />
    </button>
    {expanded && <div id={detailId} className="catchup-rev-details">
      {nc && <p className="catchup-rev-nc"><b>Not checked:</b> {nc}</p>}
      {rs && rs.reviewers.length > 0 && <ul className="catchup-rev-list">
        {rs.reviewers.map(rev => {
          const target = paneById.get(rev.pane)
          const tone = reviewBadgeTone(rev.verdict)
          const revLabel = rev.label || verdictLabel(rev.verdict)
          return <li key={rev.pane || `${rev.agent}:${rev.name}`} className="catchup-rev-item">
            <span className="catchup-rev-agent">{rev.agent}</span>
            {target ? (
              <button
                type="button"
                className="catchup-rev-link"
                aria-label={`Open ${rev.agent} reviewer ${rev.name || rev.pane}, ${revLabel}`}
                onClick={() => onOpen(target)}
              >{rev.name || rev.pane}</button>
            ) : (
              <span className="catchup-rev-name">{rev.name || rev.pane}</span>
            )}
            <span className={`catchup-rev-chip is-${tone}`}>{revLabel}</span>
          </li>
        })}
      </ul>}
    </div>}
  </>
}

// One goal: its name (and its session, for a stack), then each tab that waits, with the ask and its age.
function GoalBlock({
  goal,
  now,
  selected,
  paneById,
  openReviews,
  setOpenReviews,
  nameOf,
  onOpen,
}: {
  goal: Goal
  now: number
  selected?: string
  paneById: Map<string, Pane>
  openReviews: Record<string, boolean>
  setOpenReviews: React.Dispatch<React.SetStateAction<Record<string, boolean>>>
  nameOf: (pane: Pane) => string
  onOpen: (pane: Pane) => void
}) {
  const id = useId()
  return <section className="catchup-goal" aria-labelledby={id}>
    <h3 className="catchup-goal-head" id={id}><span className="catchup-goal-name">{goal.name}</span>{goal.stack && <span className="catchup-goal-session"><span className="visually-hidden">, stack in </span>{goal.session}</span>}<span className="catchup-goal-count">{goal.panes.length}<span className="visually-hidden"> waiting</span></span></h3>
    <ul className="catchup-rows">{goal.panes.map(pane => {
      const since = waitedSince(pane), waited = age(since, now), name = nameOf(pane), urgent = !!pane.ask?.urgent
      const next = pane.ask?.next || (pane.state === 'Approval' ? 'Approval' : 'Question')
      const context = contextWarning(pane)
      const parts = reviewParts(pane)
      const canExpand = Boolean(pane.not_checked?.trim() || (pane.review_summary && pane.review_summary.reviewers.length > 0))
      const hasReviewInfo = parts.length > 0 && canExpand
      const rowExtra = hasReviewInfo ? `. ${parts.join(', ')}` : ''
      return <li key={pane.id} className={hasReviewInfo ? 'catchup-has-review' : undefined}>
        <button type="button" className="catchup-row" aria-current={pane.id === selected ? 'page' : undefined}
          aria-label={`${urgent ? 'Urgent: ' : ''}${name}${context ? `, ${context.label}` : ''}, waited ${waited}. ${next}${rowExtra}`} onClick={() => onOpen(pane)}>
          <span className={`catchup-dot need${pane.ask?.opened ? ' opened' : ''}${urgent ? ' urgent' : ''}`} aria-hidden="true" />
          <span className="catchup-tab"><span className="catchup-name">{name}</span><ContextMark warning={context} /></span>
          <span className={since && now - since >= LATE ? 'catchup-age late' : 'catchup-age'}>{waited}</span>
          <span className="catchup-next" title={next}>{next}</span>
        </button>
        {hasReviewInfo && <ReviewBar pane={pane} name={name} compact expanded={Boolean(openReviews[pane.id])} paneById={paneById}
          onToggle={() => setOpenReviews(prev => ({ ...prev, [pane.id]: !prev[pane.id] }))} onOpen={onOpen} />}
      </li>
    })}</ul>
  </section>
}
