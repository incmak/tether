import { useEffect, useState } from 'react'
import { rememberCount, rememberedCount } from './skeletonCounts'
import { Check, Globe, ListChecks, Pencil, Trash2 } from 'lucide-react'
import { Bone } from './Skeleton'
import { BoneLines, NoteBone, SettingSkeleton, SwitchBone } from './SettingBones'
import { errorText } from './api'
import type { Api } from './api'
import { withApproval } from './approval'
import { useAutonomy } from './Autonomy'
import type { Learning, Lesson, VerifiedWin } from './Autonomy'
import { LessonsReview } from './LessonsReview'
import { reviewReason } from './lessonsReview'
import { fmtDate, useTetherZone } from './zone'

// Learning from feedback (server: lessons.py, agent_lessons_cli.py). When the user corrects an agent, the agent writes
// an "avoid" lesson; when the user confirms a choice, a "keep" lesson. The autonomy hook gives the best lessons to
// Claude and Codex with each prompt. Agents write project lessons only; a lesson for all projects needs a passkey.

const DAY = 24 * 60 * 60
const SOURCE: Record<Lesson['source'], string> = { user: 'From your feedback', reviewer: 'From a review', agent: 'From the agent' }
const AGENT: Record<string, string> = { claude: 'Claude', codex: 'Codex' }

function when(seconds: number) {
  return fmtDate(seconds * 1000, { day: 'numeric', month: 'short' })
}

function meta(lesson: Lesson, where?: string) {
  const parts = where ? [where] : []
  parts.push(SOURCE[lesson.source] ?? 'From the agent')
  if (lesson.tab) parts.push(`in ${lesson.tab}`)
  if (AGENT[lesson.agent]) parts.push(`written by ${AGENT[lesson.agent]}`)
  parts.push(lesson.hits > 1 ? `${lesson.hits} times, last ${when(lesson.last_hit)}` : when(lesson.created))
  return parts.join(' · ')
}

function winMeta(win: VerifiedWin, showProject = false) {
  const parts: string[] = []
  if (showProject && win.project_name) parts.push(win.project_name)
  if (win.tab) parts.push(`in ${win.tab}`)
  if (AGENT[win.agent]) parts.push(`written by ${AGENT[win.agent]}`)
  parts.push(when(win.created))
  return parts.join(' · ')
}

export function WinText({ win, showProject }: { win: VerifiedWin; showProject?: boolean }) {
  useTetherZone()
  return <span className="lesson-text">
    <span className="lesson-tags"><span className="lesson-kind lesson-keep">Verified win</span>
      {win.disputed && <span className="lesson-flag lesson-stuck">Questioned</span>}</span>
    <strong>{win.text}</strong>
    <small className="lesson-quote">Verified: {win.proof}</small>
    <small>{winMeta(win, showProject)}</small>
  </span>
}

/** Over a soft limit (B1394) a list still takes new lessons; this line asks the person to prune it. The status
 *  region stays mounted, so a screen reader hears each change (WCAG 2.2 SC 4.1.3). A removed line is not announced
 *  (aria-relevant defaults to additions and text), so a list that comes back to its limit adds a hidden line that says so. */
function LessonLimit({ count, limit }: { count: number; limit?: number }) {
  const over = !!limit && count > limit
  const [wasOver, setWasOver] = useState(over)
  const [back, setBack] = useState(false)
  if (over !== wasOver) { setWasOver(over); setBack(!over) }
  return (
    <div role="status" className="lesson-limit">
      {over ? <p className="provider-warning">{count} lessons, more than the {limit} Tether suggests. Review them and remove the ones you no longer need.</p>
        : back ? <p className="visually-hidden">{count} lessons, within the {limit} Tether suggests.</p> : null}
    </div>
  )
}

/** Settings › Learning & upkeep: the switch and the lessons for all projects. */
export function LearningSettings({ api }: { api: Api }) {
  const { data, error, refresh } = useAutonomy(api)
  const [busy, setBusy] = useState('')
  const [failure, setFailure] = useState('')
  const learning = data?.learning
  const [now] = useState(() => Date.now() / 1000)
  const [review, setReview] = useState(false)
  const lessons = rememberedCount('learning.lessons', 0, 5)
  useEffect(() => { if (learning) rememberCount('learning.lessons', learning.global.length) }, [learning])
  async function send(key: string, body: Record<string, unknown>) {
    setBusy(key); setFailure('')
    try { await api('autonomy/lessons', body); await refresh() }
    catch (caught) { setFailure(errorText(caught)) }
    finally { setBusy('') }
  }
  return <section className="settings-group" aria-labelledby="settings-learning"><h3 id="settings-learning">Learning from feedback</h3>
    {(failure || (data && error)) && <p className="error" role="alert">{failure || error}</p>}
    {!learning ? error && !data ? <p className="setting-note" role="alert">{error}</p> : <SettingSkeleton label="Loading learning settings"><SwitchBone lines={3} phone={2} /><NoteBone lines={3} phone={3} /><div className="review-entry"><span><strong><Bone w="9em" /></strong><small><BoneLines count={2} phone={1} /></small></span><Bone w={92} h={36} /></div><h4 className="helper-group-title"><Bone w="11em" /></h4>
      {lessons ? <ul className="lesson-list">{Array.from({ length: lessons }, (_, index) => <li key={index} className="lesson"><span className="lesson-text"><span className="lesson-tags"><Bone w="5em" /></span><strong><BoneLines count={1} phone={1} from={index} /></strong><small><Bone w="40%" /></small></span></li>)}</ul> : <p className="hint"><BoneLines count={1} phone={1} /></p>}</SettingSkeleton> : <>
      <label className="switch-row"><span><strong>Learn from your feedback</strong>
        <small>When you correct an agent, it saves a lesson to avoid the mistake. When you confirm a choice, it saves a lesson to keep doing it. Claude and Codex get the lessons of the project with each prompt.</small></span>
        <input type="checkbox" role="switch" checked={learning.enabled} disabled={!!busy} onChange={event => void send('enabled', { enabled: event.target.checked })} /></label>
      <p className="setting-note">Lessons are hints. They never give agents more power, and your request and the safety rules always win. A lesson seen once counts less until it repeats or you keep it. When your correction conflicts with the docs or tests, the agent says so and does not save a lesson until you confirm.</p>
      <div className="review-entry"><span><strong>Review all lessons</strong><small>{learning.review?.due ? `${reviewReason(learning.review)}. ` : ''}Tether asks you every 14 days, after 5 new lessons, or when an agent questions one.</small></span>
        <button type="button" className={learning.review?.due ? 'primary' : 'secondary'} onClick={() => setReview(true)}><ListChecks size={15} aria-hidden="true" />Review</button></div>
      {review && <LessonsReview api={api} onClose={() => setReview(false)} onChange={() => void refresh()} />}
      <h4 className="helper-group-title" id="lessons-global">Lessons for all projects</h4>
      <LessonLimit count={learning.global.length} limit={learning.limits?.global} />
      {learning.global.length ? <ul className="lesson-list" aria-labelledby="lessons-global">{learning.global.map(lesson => <li key={lesson.id} className="lesson">
        <LessonText lesson={lesson} now={now} />
        <div className="lesson-actions"><button type="button" className="icon-button" aria-label={`Remove the lesson: ${lesson.text}`} disabled={!!busy} onClick={() => void send(lesson.id, { remove_global: lesson.id })}><Trash2 size={16} aria-hidden="true" /></button></div>
      </li>)}</ul> : <p className="hint">None yet. In a project, choose “Use in all projects” on a lesson to add it here.</p>}
      <h4 className="helper-group-title" id="wins-global">Verified wins for all projects</h4>
      {learning.global_wins?.length ? <ul className="lesson-list" aria-labelledby="wins-global">{learning.global_wins.map(win => <li key={win.id} className="lesson">
        <WinText win={win} showProject />
        <div className="lesson-actions"><button type="button" className="icon-button" aria-label={`Remove the verified win: ${win.text}`} disabled={!!busy} onClick={() => void send(win.id, { remove_global_win: win.id })}><Trash2 size={16} aria-hidden="true" /></button></div>
      </li>)}</ul> : <p className="hint">None yet. In a project, choose “Use in all projects” on a proposed win to share it in new tabs.</p>}
    </>}
  </section>
}

export function LessonText({ lesson, now, where, showProposed }: { lesson: Lesson; now: number; where?: string; showProposed?: boolean }) {
  useTetherZone()
  const fresh = now - lesson.created < DAY
  const trial = lesson.status === 'trial'
  return <span className="lesson-text">
    <span className="lesson-tags"><span className={`lesson-kind lesson-${lesson.kind}`}>{lesson.kind === 'avoid' ? 'Avoid' : 'Keep doing'}</span>
      {trial && <span className="lesson-flag" title="Counts less until it repeats or you keep it">Seen once</span>}
      {showProposed && lesson.proposed_global && <span className="lesson-flag">Proposed for all</span>}
      {fresh && <span className="lesson-flag">New</span>}
      {lesson.disputed && <span className="lesson-flag lesson-stuck">Questioned</span>}
      {lesson.stuck && <span className="lesson-flag lesson-stuck">Did not stick</span>}</span>
    <strong>{lesson.text}</strong>
    {lesson.quote && <small className="lesson-quote">You said: “{lesson.quote}”</small>}
    <small>{meta(lesson, where)}</small>
    {lesson.stuck && <small className="lesson-hint">You corrected this {lesson.hits} times. A rule in the project's AGENTS.md or CLAUDE.md is stronger than a lesson.</small>}
  </span>
}

/** The Project sheet: the lessons agents saved in this project. */
export function ProjectLessons({ api, project, learning, onChange }: { api: Api; project: string; learning: Learning; onChange: () => void }) {
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [editing, setEditing] = useState<{ id: string; text: string } | null>(null)
  const lessons = learning.lessons ?? []
  const wins = learning.wins ?? []
  const [now] = useState(() => Date.now() / 1000)
  async function send(id: string, body: Record<string, unknown>, approval = false) {
    setBusy(id); setError('')
    try {
      if (approval) await withApproval(api, 'autonomy/lessons', 'lesson-promote', body)
      else await api('autonomy/lessons', body)
      setEditing(null); onChange()
    } catch (failure) { setError(errorText(failure)) }
    finally { setBusy('') }
  }
  return <section className="settings-group" aria-labelledby="project-lessons"><h3 id="project-lessons">Lessons</h3>
    <p className="setting-note">{learning.enabled ? 'Agents saved these from your feedback in this project. They get the most important ones with each prompt.' : 'Learning is off in Settings › Learning & upkeep, so agents do not get these lessons now.'}</p>
    <LessonLimit count={lessons.length} limit={learning.limits?.project} />
    {error && <p className="error" role="alert">{error}</p>}
    {lessons.length ? <ul className="lesson-list">{lessons.map(lesson => <li key={lesson.id} className="lesson">
      {editing?.id === lesson.id ? <form className="lesson-edit" onSubmit={event => { event.preventDefault(); void send(lesson.id, { project, edit: lesson.id, text: editing.text }) }}>
        <label htmlFor={`lesson-edit-${lesson.id}`} className="visually-hidden">Lesson text</label>
        <textarea id={`lesson-edit-${lesson.id}`} value={editing.text} maxLength={200} rows={3} autoFocus onChange={event => setEditing({ id: lesson.id, text: event.target.value })} onKeyDown={event => { if (event.key === 'Escape') { event.stopPropagation(); setEditing(null) } }} />
        <small className="hint">Start with “When”. One line, up to 200 characters.</small>
        <div className="lesson-edit-actions"><button type="button" onClick={() => setEditing(null)}>Cancel</button><button type="submit" className="primary" disabled={!!busy || !editing.text.trim()}>Save</button></div>
      </form> : <>
        <LessonText lesson={lesson} now={now} showProposed />
        <div className="lesson-actions">
          <button type="button" className="icon-button" aria-label={`Edit the lesson: ${lesson.text}`} disabled={!!busy} onClick={() => setEditing({ id: lesson.id, text: lesson.text })}><Pencil size={16} aria-hidden="true" /></button>
          {(lesson.status === 'trial' || lesson.disputed) && <button type="button" className="icon-button" aria-label={`Keep the lesson: ${lesson.text}`} title="Keep: it still holds" disabled={!!busy} onClick={() => void send(lesson.id, { project, keep: lesson.id })}><Check size={16} aria-hidden="true" /></button>}
          <button type="button" className="icon-button" aria-label={`Use in all projects: ${lesson.text}`} title={lesson.status === 'trial' || lesson.disputed ? 'Keep the lesson first' : 'Use in all projects'} disabled={!!busy || lesson.status === 'trial' || !!lesson.disputed} onClick={() => void send(lesson.id, { project, promote: lesson.id }, true)}><Globe size={16} aria-hidden="true" /></button>
          <button type="button" className="icon-button" aria-label={`Remove the lesson: ${lesson.text}`} disabled={!!busy} onClick={() => void send(lesson.id, { project, remove: lesson.id })}><Trash2 size={16} aria-hidden="true" /></button>
        </div>
      </>}
    </li>)}</ul> : <p className="hint">No lessons yet. When you correct an agent here, or confirm a choice it made, it saves a lesson.</p>}
    <h4 className="helper-group-title" id="project-wins">Proposed verified wins</h4>
    {wins.length ? <ul className="lesson-list" aria-labelledby="project-wins">{wins.map(win => <li key={win.id} className="lesson">
      <WinText win={win} />
      <div className="lesson-actions">
        <button type="button" className="icon-button" aria-label={`Use in all projects: ${win.text}`} title={win.disputed ? 'A questioned win cannot be shared' : 'Use in all projects'} disabled={!!busy || !!win.disputed} onClick={() => void send(win.id, { project, promote_win: win.id }, true)}><Globe size={16} aria-hidden="true" /></button>
        <button type="button" className="icon-button" aria-label={`Remove the verified win: ${win.text}`} disabled={!!busy} onClick={() => void send(win.id, { project, remove_win: win.id })}><Trash2 size={16} aria-hidden="true" /></button>
      </div>
    </li>)}</ul> : <p className="hint">None yet. Agents propose short verified wins here; approve one with your passkey to share it in new tabs.</p>}
  </section>
}
