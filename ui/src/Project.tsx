import { Bone, Skeleton } from './Skeleton'
import { VoiceField } from './VoiceField'
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { SelectMenu } from './SelectMenu'
import { ArrowLeft, Eye, EyeOff, FileText, Link2, Trash2, X } from 'lucide-react'
import { ApiError, errorText } from './api'
import type { Api, GroupInfo } from './api'
import { assignSessionGroups, confirmedGroupOf, groupOfSession } from './areas'
import { useModal } from './hooks'
import type { SessionGroup } from './Organize'
import type { Prefs } from './prefs'
import { ProjectCodexLevel } from './CodexLevel'
import { ProjectCommitGate } from './CommitGate'
import { ProjectClaudeAdvisor } from './ClaudeAdvisor'
import { ProjectAutonomy } from './Autonomy'
import { LevelUndoProvider } from './LevelUndo'
import type { Session } from './Sidebar'
import { AdvisorDecision, AdvisorLog, useAdvisorLog } from './AdvisorLog'
import type { AdvisorRow } from './AdvisorLog'
import { fmtDateTime, useTetherZone } from './zone'

// The session's project (server: projects.py). Agents that start in the session get its text: Claude through a
// SessionStart hook, Codex through developer_instructions. All projects include the built-in guidance.
interface Pinned { name: string; kind: 'copy' | 'link'; path: string; size: number | null; missing: boolean }
interface Note { name: string; title: string; size: number; mtime: number; new: boolean }
export interface ContextParent { kind: 'group' | 'session'; id: string; name: string; pid: string }
export interface ProjectState {
  id: string; name: string; revision: number; budget: number; budget_min: number; budget_max: number; usable_budget_max: number
  instructions: string; pins: Pinned[]; notes: Note[]; preview: string; chars: number; fixed_chars: number; folder: string; session_name?: string
  inherits?: ContextParent[]; new_bundle?: boolean
}
/** One session in GET projects/marks: context, stale panes and which of them started in another project. */
export interface ProjectMark { project: string; revision: number; context: boolean; stale: string[]; moved?: string[] }
export type ProjectMarks = Record<string, ProjectMark>

const SIZES = [1000, 2000, 4000, 6000, 8000, 10000]

/** Which project a session merge keeps (server: tmux_merge.py). */
export type Keep = 'source' | 'target'
/** A merge asks only when both sessions give agents text. Otherwise the server keeps the one with text. */
export function keepNeeded(marks: ProjectMarks | undefined, source: string, target: string) {
  const ours = marks?.[source], theirs = marks?.[target]
  return !!(ours?.context && theirs?.context && ours.project !== theirs.project)
}

export function KeepChoice({ source, target, value, disabled, onChange }: { source: Session; target: Session; value: Keep | null; disabled?: boolean; onChange: (keep: Keep) => void }) {
  return <fieldset className="choice keep-choice" disabled={disabled}>
    <legend>Both sessions have a project. Keep which one?</legend>
    <div className="segmented">{([['source', source], ['target', target]] as const).map(([key, item]) => <label key={key}>
      <input type="radio" name="merge-keep" value={key} checked={value === key} onChange={() => onChange(key)} /><span title={item.name}>{item.name}</span>
    </label>)}</div>
    <p className="hint">The other project goes to the archive folder. Restart agents that used it.</p>
  </fieldset>
}

/** Sidebar marks, read every 15 s. Read only: it never gives a session a project. */
export function useProjectMarks(api: Api, ready: boolean) {
  const [marks, setMarks] = useState<ProjectMarks>({})
  const load = useCallback(() => { api<ProjectMarks>('projects/marks', undefined, undefined, undefined, undefined, 'low').then(setMarks, () => {}) }, [api])
  useEffect(() => {
    if (!ready) return
    load()
    const timer = setInterval(load, 15000)
    return () => clearInterval(timer)
  }, [load, ready])
  return [marks, load] as const
}

function GroupMembers({ api, area, sessions, prefs, refresh, onChanged }: {
  api: Api; area: SessionGroup; sessions: Session[]; prefs: Pick<Prefs, 'groups' | 'groupOf'>
  refresh: () => Promise<unknown>; onChanged: () => void
}) {
  const title = useRef<HTMLHeadingElement>(null)
  const [confirming, setConfirming] = useState(false)
  const [result, setResult] = useState('')
  const [failures, setFailures] = useState<string[]>([])
  const confirmed = sessions.filter(session => confirmedGroupOf(session, prefs) === area.id)
  const legacy = sessions.filter(session => !session.area && groupOfSession(session, prefs) === area.id)

  async function confirm(button: HTMLButtonElement) {
    if (confirming) return
    setConfirming(true)
    setResult('')
    setFailures([])
    try {
      const failed = await assignSessionGroups(api, legacy.map(session => ({ session, group: area.id })))
      const count = legacy.length - failed.length
      if (!failed.length && document.activeElement === button) title.current?.focus()
      await refresh()
      onChanged()
      setFailures(failed)
      if (count) setResult(count === 1 ? 'Confirmed 1 session.' : `Confirmed ${count} sessions.`)
    } catch (failure) { setFailures([errorText(failure)]) }
    finally { setConfirming(false) }
  }

  return <section className="settings-group">
    <h3 ref={title} tabIndex={-1}>Member sessions</h3>
    {confirmed.length
      ? <ul className="context-members">{confirmed.map(session => <li key={session.id}>{session.name}</li>)}</ul>
      : <p className="hint">No confirmed sessions.</p>}
    {legacy.length > 0 && <>
      <h3>Shown here but not confirmed</h3>
      <ul className="context-members">{legacy.map(session => <li key={session.id}>{session.name}</li>)}</ul>
      <button type="button" className="secondary" aria-disabled={confirming} onClick={event => void confirm(event.currentTarget)}>{confirming ? 'Confirming…' : 'Confirm all'}</button>
    </>}
    <p className={result ? 'setting-note' : 'visually-hidden'} role="status">{result}</p>
    {failures.length > 0 && <div className="error" role="alert">
      <p>Could not confirm these sessions.</p>
      <ul className="context-members">{failures.map((failure, index) => <li key={index}>{failure}</li>)}</ul>
    </div>}
  </section>
}

type ProjectTarget = { session: Session; group?: GroupInfo; area?: never } | {
  area: SessionGroup; session?: never; group?: never; sessions: Session[]
  prefs: Pick<Prefs, 'groups' | 'groupOf'>; refresh: () => Promise<unknown>
}

// `group` is a stack. `area` is a sidebar group.
export function ProjectSheet(props: ProjectTarget & {
  api: Api; mark?: ProjectMark; pin?: string; onChanged: () => void; onClose: () => void
  onInherit?: (parent: ContextParent, opener: HTMLButtonElement) => void
}) {
  const { api, session, group, area, mark, pin, onChanged, onClose, onInherit } = props
  const id = useId()
  useTetherZone()
  const [project, setProject] = useState<ProjectState | null>(null)
  const [text, setText] = useState('')
  const [noteVoiceBusy, setNoteVoiceBusy] = useState(false)
  const [instructionsVoiceBusy, setInstructionsVoiceBusy] = useState(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [retry, setRetry] = useState<'load' | 'stale' | null>(null)
  const [pinPath, setPinPath] = useState(pin)
  const [note, setNote] = useState<{ name: string; text: string; saved: string } | null>(null)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [preview, setPreview] = useState(false)
  const [decision, setDecision] = useState<AdvisorRow | null>(null)
  const [decisionFocus, setDecisionFocus] = useState<string>()  // the row that opened the last entry, focused on Back

  const modal = useModal(true, onClose)
  const sessionId = session?.id
  const groupId = group?.id
  const areaId = area?.id
  const kind = area ? 'group' : group ? 'stack' : 'session'
  const name = area?.name ?? group?.name ?? session?.name
  const advisorLog = useAdvisorLog(api, kind === 'session' ? project?.id : undefined)
  const load = useCallback((signal?: AbortSignal) => {
    const query = `session=${encodeURIComponent(sessionId ?? '')}`
    const request = areaId
      ? api<ProjectState>('areas/context', { group: areaId }, signal)
      : api<ProjectState>(groupId ? `groups/context?${query}&group=${encodeURIComponent(groupId)}` : `projects/project?${query}`, undefined, signal)
    return request.then(next => {
      if (signal?.aborted) return
      setProject(next)
      setText(next.instructions.replace(/\n$/, ''))
      setError('')
      setRetry(null)
    }).catch(failure => {
      if (signal?.aborted) return
      setError(errorText(failure))
      setRetry('load')
    })
  }, [api, sessionId, groupId, areaId])
  useEffect(() => {
    const controller = new AbortController()
    void load(controller.signal)
    return () => controller.abort()
  }, [load])

  async function reload() {
    setPending(true)
    setError('')
    setRetry(null)
    try { await load() } finally { setPending(false) }
  }

  async function post(path: string, body: Record<string, unknown>, keepText = true) {
    if (!project) return null
    setPending(true); setError(''); setRetry(null)
    try {
      const target = areaId ? { area: areaId }
        : groupId ? { session: sessionId, stack: groupId }
        : { session: sessionId, new_bundle: project.new_bundle }
      const next = await api<ProjectState>(`projects/${path}`, { project: project.id, revision: project.revision, session_name: name, ...target, ...body })
      setProject(current => ({ ...next, inherits: next.inherits ?? current?.inherits }))
      if (!keepText) setText(next.instructions.replace(/\n$/, ''))
      onChanged()
      return next
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 409 && (failure.data as { code?: string } | undefined)?.code !== 'context_removed') setRetry('stale')
      setError(errorText(failure))
      return null
    } finally { setPending(false) }
  }

  async function openNote(name: string) {
    if (!project) return
    setPending(true); setError(''); setRetry(null); setConfirmDelete(false)
    try { const found = await api<{ name: string; text: string }>(`projects/note?project=${project.id}&name=${encodeURIComponent(name)}`); setNote({ ...found, saved: found.text }) }
    catch (failure) { setError(errorText(failure)) } finally { setPending(false) }
  }

  const dirty = !!project && text.trim() !== project.instructions.trim()
  const fresh = project?.notes.filter(item => item.new).length ?? 0
  const contentLimit = project ? Math.min(project.budget, project.usable_budget_max) : 0
  const budgetSizes = project
    ? [...new Set([...SIZES.filter(size => size <= project.usable_budget_max), contentLimit, project.usable_budget_max])].sort((a, b) => a - b)
    : []
  const level = project && contentLimit > 0 ? project.chars / contentLimit : 0
  const contentSize = project && `${project.chars.toLocaleString()} / ${contentLimit.toLocaleString()} characters`
  // The session mark lists stale tabs by pane. A group sheet counts only the tabs in its group.
  const countMarked = (ids: string[] = []) => area || !mark || !project ? 0
    : group ? ids.filter(id => session?.panes.some(item => item.id === id && item.group === group.id)).length
    : mark.project === project.id ? ids.length : 0
  const staleCount = countMarked(mark?.stale)
  const movedCount = countMarked(mark?.moved)
  const olderCount = staleCount - movedCount
  const pinName = pinPath?.split('/').pop()

  return <dialog {...modal} className="sheet settings-sheet project-sheet" aria-labelledby={`${id}-title`}>
    <LevelUndoProvider>
    <div className="sheet-heading">
      <h2 id={`${id}-title`}>{note ? note.name : decision ? 'Advisor decision' : area ? 'Group context' : group ? 'Stack context' : 'Session context'}</h2>
      <button type="button" className="icon-button" aria-label="Close" disabled={pending} onClick={onClose}><X /></button>
    </div>
    {area && <p className="sheet-sub sheet-note">Every session in this group gets this text before its own session context.</p>}
    <p className={area ? 'sheet-sub sheet-note' : 'sheet-sub'}>{group ? `${session?.name} › ${group.name}` : name}</p>
    {!project && !error && <Skeleton label={`Loading ${kind} context`}><div aria-hidden="true">{['Instructions', 'Pinned files', 'Notes from agents'].map((name, index) => <section key={name} className="settings-group"><h3>{name}</h3>{index ? <p className="hint"><Bone w={index === 1 ? '72%' : '54%'} /></p> : <Bone h={128} className="project-text" />}</section>)}</div></Skeleton>}
    {error && <p className="error" role="alert">{error}{retry && <> <button type="button" className="link-button" disabled={pending} onClick={() => void reload()}>{retry === 'stale' ? 'Reload' : 'Retry'}</button></>}</p>}

    {project && note ? <section className="settings-group project-note" aria-label={`Note ${note.name}`}>
      <button type="button" className="link-button project-back" disabled={pending} onClick={() => { setNote(null); setConfirmDelete(false) }}><ArrowLeft size={16} />All notes</button>
      <label htmlFor={`${id}-note-text`} className="visually-hidden">Note text</label>
      <VoiceField multiline label="note" value={note.text} setValue={text => setNote(current => current && { ...current, text })} onBusyChange={setNoteVoiceBusy}
        field={{ id: `${id}-note-text`, className: 'project-text', disabled: pending, rows: 12, spellCheck: true }} />
      {confirmDelete
        ? <div className="confirm-box" role="alertdialog" aria-labelledby={`${id}-note-delete`}><p id={`${id}-note-delete`}><strong>Delete {note.name}?</strong> Agents stop getting it. A copy stays in the notes trash folder.</p>
            <div className="sheet-buttons"><button type="button" className="secondary" autoFocus disabled={pending} onClick={() => setConfirmDelete(false)}>Cancel</button>
              <button type="button" className="danger" disabled={pending} onClick={async () => { if (await post('note-delete', { name: note.name })) setNote(null) }}>Delete note</button></div></div>
        : <div className="sheet-buttons project-row-end">
            <button type="button" className="secondary danger-text" disabled={pending} onClick={() => setConfirmDelete(true)}><Trash2 size={16} />Delete</button>
            <button type="button" className="primary" disabled={pending || noteVoiceBusy || note.text === note.saved} onClick={async () => { if (await post('note', { name: note.name, text: note.text })) setNote({ ...note, saved: note.text }) }}>{pending ? 'Saving…' : 'Save note'}</button>
          </div>}
    </section>

    : project && decision ? <AdvisorDecision api={api} project={project.id} row={decision} onBack={() => { setDecisionFocus(decision.id); setDecision(null) }} />

    : project && <>
      {(olderCount > 0 || movedCount > 0) && <p className="project-stale" role="status">
        {olderCount > 0 && <>{olderCount === 1 ? '1 agent' : `${olderCount} agents`} in this {kind} started with older context. Restart {olderCount === 1 ? 'it' : 'them'} to apply the change.</>}
        {olderCount > 0 && movedCount > 0 && ' '}
        {movedCount > 0 && <>{movedCount === 1 ? '1 agent' : `${movedCount} agents`} in this {kind} moved here from another project. Restart {movedCount === 1 ? 'it' : 'them'} to get access to this project's folder. <code>/clear</code> does not give that access.</>}
      </p>}
      {pinPath && <div className="confirm-box project-pin" role="alertdialog" aria-labelledby={`${id}-pin-title`}>
        <p id={`${id}-pin-title`}><strong>Pin {pinName}?</strong> A link always shows the current file. A copy keeps this version (1 MB at most).</p>
        <div className="sheet-buttons"><button type="button" className="secondary" disabled={pending} onClick={() => setPinPath(undefined)}>Cancel</button>
          <button type="button" className="secondary" disabled={pending} onClick={async () => { if (await post('pin', { path: pinPath, mode: 'copy' })) setPinPath(undefined) }}>Pin a copy</button>
          <button type="button" className="primary" autoFocus disabled={pending} onClick={async () => { if (await post('pin', { path: pinPath, mode: 'link' })) setPinPath(undefined) }}>Pin a link</button></div>
      </div>}
      {!project.instructions.trim() && !project.pins.length && !project.notes.length && !pinPath && <p className="hint">{area
        ? 'This group has no context yet. Add instructions to give its sessions shared context.'
        : group ? 'Add instructions to give agents in this stack more context.' : 'Add instructions or pin a file to give agents more context.'}</p>}
      {!!project.inherits?.length && <div className="context-inherits">
        {project.inherits.map(parent => <button key={`${parent.kind}:${parent.id}`} type="button" className="link-button" disabled={pending} onClick={event => onInherit?.(parent, event.currentTarget)}>
          Inherits from {parent.kind} {parent.name}
        </button>)}
        <p className="hint">When these conflict, the closest wins: stack, then session, then group.</p>
      </div>}

      <section className="settings-group" aria-labelledby={`${id}-instructions`}><h3 id={`${id}-instructions`}>Instructions</h3>
        <label htmlFor={`${id}-text`} className="visually-hidden">Instructions for every agent in this {kind}</label>
        <VoiceField multiline label="context instructions" value={text} setValue={setText} onBusyChange={setInstructionsVoiceBusy}
          field={{ id: `${id}-text`, className: 'project-text', rows: 6, disabled: pending, placeholder: 'For example: Use pnpm. Run the tests before you say done.' }} />
        <div className="sheet-buttons project-row-end">
          {dirty && <button type="button" className="secondary" disabled={pending} onClick={() => setText(project.instructions.replace(/\n$/, ''))}>Undo</button>}
          <button type="button" className="primary" disabled={pending || instructionsVoiceBusy || !dirty} onClick={() => void post('instructions', { text }, false)}>{pending && dirty ? 'Saving…' : 'Save'}</button>
        </div>
      </section>

      {props.area && <GroupMembers api={api} area={props.area} sessions={props.sessions} prefs={props.prefs} refresh={props.refresh} onChanged={onChanged} />}

      <section className="settings-group" aria-labelledby={`${id}-files`}><h3 id={`${id}-files`}>Pinned files</h3>
        {project.pins.length ? <ul className="project-list">{project.pins.map(item => <li key={item.name}>
          {item.kind === 'link' ? <Link2 size={16} aria-label="Link" /> : <FileText size={16} aria-label="Copy" />}
          <span className="project-item"><strong>{item.name}</strong><small>{item.missing ? 'The file is gone' : item.kind === 'link' ? item.path : 'Copy in the project folder'}</small></span>
          <button type="button" className="secondary" disabled={pending} aria-label={`Unpin ${item.name}`} onClick={() => void post('unpin', { name: item.name })}>Unpin</button>
        </li>)}</ul> : <p className="hint">No files.{kind === 'session' && ` To pin one, open Files, open the file’s menu, then choose “Pin to ${name} session context”.`}</p>}
      </section>

      <section className="settings-group" aria-labelledby={`${id}-notes`}><h3 id={`${id}-notes`}>Notes from agents{fresh > 0 && <span className="project-new">{fresh} new</span>}</h3>
        {project.notes.length ? <ul className="project-list">{project.notes.map(item => <li key={item.name}>
          <button type="button" className="project-open" disabled={pending} onClick={() => void openNote(item.name)}>
            <span className="project-item"><strong>{item.title}{item.new && <span className="project-dot" aria-label="New" />}</strong><small>{item.name} · {fmtDateTime(item.mtime)}</small></span>
          </button>
        </li>)}</ul> : <p className="hint">No notes yet. Agents save project facts here, and you review them.</p>}
        {fresh > 0 && <div className="sheet-buttons project-row-end"><button type="button" className="secondary" disabled={pending} onClick={() => void post('seen', {})}>Mark all as read</button></div>}
      </section>

      {kind === 'session' && session && <>
        <AdvisorLog log={advisorLog} disabled={pending} focus={decisionFocus} onOpen={row => { setDecisionFocus(undefined); setDecision(row) }} />

        <ProjectAutonomy api={api} project={project.id} />

        <ProjectClaudeAdvisor api={api} project={project.id} />

        <ProjectCodexLevel api={api} project={project.id} panes={session.panes.map(item => item.id)} />

        <ProjectCommitGate api={api} project={project.id} />
      </>}

      <section className="settings-group" aria-labelledby={`${id}-size`}><h3 id={`${id}-size`}>Project content</h3>
        <p className="setting-note">{contentSize}</p>
        <div className={`meter-bar ${level > .95 ? 'high' : level > .8 ? 'warn' : ''}`} role="meter" aria-label="Project content size" aria-valuetext={contentSize || undefined} aria-valuenow={project.chars} aria-valuemin={0} aria-valuemax={contentLimit}><span style={{ width: `${Math.min(100, level * 100)}%` }} /></div>
        <div className="project-size-row">
          <label htmlFor={`${id}-budget`}>Limit</label>
          <SelectMenu id={`${id}-budget`} label="Content limit" value={String(contentLimit)} disabled={pending} onChange={size => void post('budget', { chars: Number(size) })} options={budgetSizes.map(size => ({ value: String(size), label: `${size.toLocaleString()} characters` }))} />
          <button type="button" className="secondary" disabled={!project.preview} aria-expanded={preview} onClick={() => setPreview(!preview)}>{preview ? <EyeOff size={16} /> : <Eye size={16} />}{preview ? 'Hide' : 'Preview'}</button>
        </div>
        {area && <p className="setting-note">This limit applies to the group’s instructions, pinned files, and notes in each member session. The session’s limit can reduce them further.</p>}
        <p className="setting-note">Tether adds {project.fixed_chars.toLocaleString()} characters of built-in guidance. The full preview has a {project.budget_max.toLocaleString()}-character limit.</p>
        {preview && project.preview && <pre className="project-preview" tabIndex={0} aria-label="What agents get">{project.preview}</pre>}
      </section>
    </>}
    </LevelUndoProvider>
  </dialog>
}
