import { Bone, Skeleton } from './Skeleton'
import { VoiceField } from './VoiceField'
import { useCallback, useEffect, useState } from 'react'
import { SelectMenu } from './SelectMenu'
import { ArrowLeft, Eye, EyeOff, FileText, Link2, Trash2, X } from 'lucide-react'
import { ApiError, errorText } from './api'
import type { Api, GroupInfo } from './api'
import { useModal } from './hooks'
import { ProjectCodexLevel } from './CodexLevel'
import { ProjectCommitGate } from './CommitGate'
import { ProjectClaudeAdvisor } from './ClaudeAdvisor'
import { ProjectAutonomy } from './Autonomy'
import { LevelUndoProvider } from './LevelUndo'
import type { Session } from './Sidebar'
import { AdvisorDecision, AdvisorLog, useAdvisorLog } from './AdvisorLog'
import type { AdvisorRow } from './AdvisorLog'
import { ProjectOutcomes } from './Outcomes'
import { fmtDateTime, useTetherZone } from './zone'

// The session's project (server: projects.py). Agents that start in the session get its text: Claude through a
// SessionStart hook, Codex through developer_instructions. All projects include the built-in guidance.
interface Pinned { name: string; kind: 'copy' | 'link'; path: string; size: number | null; missing: boolean }
interface Note { name: string; title: string; size: number; mtime: number; new: boolean }
interface OpenNote { name: string; text: string; revision: string | null; read_only?: string }
export interface ProjectState {
  id: string; name: string; revision: number; budget: number; budget_min: number; budget_max: number; usable_budget_max: number
  instructions: string; pins: Pinned[]; notes: Note[]; preview: string; chars: number; fixed_chars: number; folder: string; session_name?: string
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

// With `group`, the sheet edits that group's own context (server/groups.py), which agents get after the session's.
export function ProjectSheet({ api, session, group, mark, pin, onChanged, onOpenPane, onStartPane, onClose }: { api: Api; session: Session; group?: GroupInfo; mark?: ProjectMark; pin?: string; onChanged: () => void; onOpenPane?: (pane: string) => void; onStartPane?: (pane: string) => Promise<void> | void; onClose: () => void }) {
  useTetherZone()
  const [project, setProject] = useState<ProjectState | null>(null)
  const [text, setText] = useState('')
  const [noteVoiceBusy, setNoteVoiceBusy] = useState(false)
  const [instructionsVoiceBusy, setInstructionsVoiceBusy] = useState(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [stale, setStale] = useState(false)  // another tab saved first (409)
  const [pinPath, setPinPath] = useState(pin)
  const [note, setNote] = useState<(OpenNote & { saved: string }) | null>(null)
  const [noteConflict, setNoteConflict] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [preview, setPreview] = useState(false)
  const [decision, setDecision] = useState<AdvisorRow | null>(null)
  const [decisionFocus, setDecisionFocus] = useState<string>()  // the row that opened the last entry, focused on Back
  const noteDirty = !!note && note.text !== note.saved
  const canLeaveNote = () => !pending && (!noteDirty || confirm('Discard unsaved note edits?'))
  const close = () => { if (canLeaveNote()) onClose() }
  const modal = useModal(true, close)
  useEffect(() => {
    if (!noteDirty) return
    const warn = (event: BeforeUnloadEvent) => event.preventDefault()
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [noteDirty])

  const show = (next: ProjectState, keepText = false) => { setProject(next); if (!keepText) setText(next.instructions.replace(/\n$/, '')) }
  const groupId = group?.id
  // The advisor log belongs to the session's project; a stack sheet has none of its own.
  const advisorLog = useAdvisorLog(api, groupId ? undefined : project?.id)
  const load = useCallback((notesOnly = false) =>
    api<ProjectState>(groupId ? `groups/context?session=${encodeURIComponent(session.id)}&group=${encodeURIComponent(groupId)}` : `projects/project?session=${encodeURIComponent(session.id)}`)
      .then(next => {
        if (!notesOnly) { show(next); return }
        // Keep the base revision of any instructions draft while refreshing the note list.
        setProject(current => {
          if (current?.id !== next.id) return current
          return current.revision === next.revision ? next : { ...current, notes: next.notes }
        })
      }).catch(failure => { setError(errorText(failure)) }),
  [api, session.id, groupId])
  const [previousLoad, setPreviousLoad] = useState(() => load)
  if (load !== previousLoad) { setPreviousLoad(() => load); setError(''); setStale(false) }
  useEffect(() => { void load() }, [load])

  async function post(path: string, body: Record<string, unknown>, keepText = true) {
    if (!project) return null
    setPending(true); setError('')
    try {
      const next = await api<ProjectState>(`projects/${path}`, { project: project.id, revision: project.revision, session_name: group?.name ?? session.name, ...body })
      show(next, keepText)
      onChanged()
      return next
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 409) setStale(true)
      setError(errorText(failure))
      return null
    } finally { setPending(false) }
  }

  async function openNote(name: string) {
    if (!project || !canLeaveNote()) return
    setPending(true); setError(''); setStale(false); setConfirmDelete(false)
    try {
      const found = await api<OpenNote>(`projects/note?project=${project.id}&name=${encodeURIComponent(name)}`)
      setNote({ ...found, saved: found.text })
      setNoteConflict(false)
    }
    catch (failure) { setError(errorText(failure)) } finally { setPending(false) }
  }

  function closeNote() {
    setNote(null); setNoteConflict(false); setConfirmDelete(false); setError('')
    void load(true)
  }

  async function changeNote(remove: boolean) {
    if (!project || !note?.revision || noteConflict || noteVoiceBusy || pending) return
    setPending(true); setError('')
    const target = { project: project.id, name: note.name, note_revision: note.revision }
    try {
      if (remove) {
        await api('projects/note-delete', target)
        setProject({ ...project, notes: project.notes.filter(item => item.name !== note.name) })
        closeNote()
      } else {
        const saved = await api<{ revision: string }>('projects/note', { ...target, text: note.text })
        setNote(current => current && { ...current, revision: saved.revision, saved: note.text })
      }
      onChanged()
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 409) {
        setNoteConflict(true)
        setConfirmDelete(false)
      }
      setError(errorText(failure))
    } finally { setPending(false) }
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
  const countMarked = (ids: string[] = []) => !mark || !project ? 0
    : group ? ids.filter(id => session.panes.some(item => item.id === id && item.group === group.id)).length
    : mark.project === project.id ? ids.length : 0
  const staleCount = countMarked(mark?.stale)
  const movedCount = countMarked(mark?.moved)
  const olderCount = staleCount - movedCount
  const place = group ? 'stack' : 'session'
  const pinName = pinPath?.split('/').pop()

  return <dialog {...modal} className="sheet settings-sheet project-sheet" aria-labelledby="project-title">
    <LevelUndoProvider>
    <div className="sheet-heading">
      <h2 id="project-title">{note ? note.name : decision ? 'Advisor decision' : group ? 'Stack context' : 'Project'}</h2>
      <button type="button" className="icon-button" aria-label="Close" disabled={pending} onClick={close}><X /></button>
    </div>
    <p className="sheet-sub">{group ? `${session.name} › ${group.name}` : session.name}</p>
    {!project && !error && <Skeleton label="Loading project"><div aria-hidden="true">{['Instructions', 'Pinned files', 'Notes from agents'].map((name, index) => <section key={name} className="settings-group"><h3>{name}</h3>{index ? <p className="hint"><Bone w={index === 1 ? '72%' : '54%'} /></p> : <Bone h={128} className="project-text" />}</section>)}</div></Skeleton>}
    {error && !note && <p className="error" role="alert">{error}{stale && <> <button type="button" className="link-button" onClick={() => { setError(''); setStale(false); void load() }}>Reload</button></>}</p>}

    {project && note ? <section className="settings-group project-note" aria-label={`Note ${note.name}`}>
      <button type="button" className="link-button project-back" disabled={pending} onClick={() => { if (canLeaveNote()) closeNote() }}><ArrowLeft size={16} />All notes</button>
      <label htmlFor="project-note-text" className="visually-hidden">Note text</label>
      {note.revision ? <VoiceField multiline label="note" value={note.text} setValue={text => setNote(current => current && { ...current, text })} onBusyChange={setNoteVoiceBusy}
        field={{ id: 'project-note-text', className: 'project-text', disabled: pending, rows: 12, spellCheck: true }} />
        : <>
          <p id="project-note-read-only" className="hint">{note.read_only ? `${note.read_only} Read-only preview. Open the file in the project folder to see the original.` : 'Reopen the Project sheet after Tether finishes updating to edit this note.'}</p>
          <textarea id="project-note-text" className="project-text" aria-describedby="project-note-read-only" rows={12} value={note.text} readOnly />
        </>}
      {error && <p id="project-note-error" className="error" role="alert">{error}{noteConflict && noteDirty && ' Your draft is still here. Copy your edits to keep them.'}</p>}
      {noteConflict ? <div key="note-conflict" className="sheet-buttons project-row-end">
          <button type="button" className="secondary" autoFocus aria-describedby={error ? 'project-note-error' : undefined} disabled={pending || noteVoiceBusy} onClick={() => void openNote(note.name)}>Reopen note</button>
        </div>
        : !note.revision ? null
        : confirmDelete ? <div className="confirm-box" role="alertdialog" aria-labelledby="project-note-delete"><p id="project-note-delete"><strong>Delete {note.name}?</strong> Agents stop getting it. A copy stays in the notes trash folder.{noteDirty && ' Your unsaved edits will be discarded.'}</p>
            <div className="sheet-buttons"><button type="button" className="secondary" autoFocus disabled={pending} onClick={() => setConfirmDelete(false)}>Cancel</button>
              <button type="button" className="danger" disabled={pending || noteVoiceBusy} onClick={() => void changeNote(true)}>Delete note</button></div></div>
        : <div className="sheet-buttons project-row-end">
            <button type="button" className="secondary danger-text" disabled={pending || noteVoiceBusy} onClick={() => setConfirmDelete(true)}><Trash2 size={16} />Delete</button>
            <button type="button" className="primary" disabled={pending || noteVoiceBusy || !noteDirty} onClick={() => void changeNote(false)}>{pending ? 'Saving…' : 'Save note'}</button>
          </div>}
    </section>

    : project && decision ? <AdvisorDecision api={api} project={project.id} row={decision} onBack={() => { setDecisionFocus(decision.id); setDecision(null) }} />

    : project && <>
      {(olderCount > 0 || movedCount > 0) && <p className="project-stale" role="status">
        {olderCount > 0 && <>{olderCount === 1 ? '1 agent' : `${olderCount} agents`} in this {place} started with an older version. Restart {olderCount === 1 ? 'it' : 'them'} to apply the change. In Claude, <code>/clear</code> also applies it.</>}
        {olderCount > 0 && movedCount > 0 && ' '}
        {movedCount > 0 && <>{movedCount === 1 ? '1 agent' : `${movedCount} agents`} in this {place} moved here from another project. Restart {movedCount === 1 ? 'it' : 'them'} to get access to this project's folder. <code>/clear</code> does not give that access.</>}
      </p>}
      {pinPath && <div className="confirm-box project-pin" role="alertdialog" aria-labelledby="project-pin-title">
        <p id="project-pin-title"><strong>Pin {pinName}?</strong> A link always shows the current file. A copy keeps this version (1 MB at most).</p>
        <div className="sheet-buttons"><button type="button" className="secondary" disabled={pending} onClick={() => setPinPath(undefined)}>Cancel</button>
          <button type="button" className="secondary" disabled={pending} onClick={async () => { if (await post('pin', { path: pinPath, mode: 'copy' })) setPinPath(undefined) }}>Pin a copy</button>
          <button type="button" className="primary" autoFocus disabled={pending} onClick={async () => { if (await post('pin', { path: pinPath, mode: 'link' })) setPinPath(undefined) }}>Pin a link</button></div>
      </div>}
      {!project.instructions.trim() && !project.pins.length && !project.notes.length && !pinPath && <p className="hint">Agents here get only Tether's standard guide. Add instructions or pin a file to give them more.</p>}

      <section className="settings-group" aria-labelledby="project-instructions"><h3 id="project-instructions">Instructions</h3>
        <label htmlFor="project-text" className="visually-hidden">Instructions for every agent in this {group ? 'stack' : 'session'}</label>
        <VoiceField multiline label="project instructions" value={text} setValue={setText} onBusyChange={setInstructionsVoiceBusy}
          field={{ id: 'project-text', className: 'project-text', rows: 6, disabled: pending, placeholder: 'For example: Use pnpm. Run the tests before you say done.' }} />
        <div className="sheet-buttons project-row-end">
          {dirty && <button type="button" className="secondary" disabled={pending} onClick={() => setText(project.instructions.replace(/\n$/, ''))}>Undo</button>}
          <button type="button" className="primary" disabled={pending || instructionsVoiceBusy || !dirty} onClick={() => void post('instructions', { text }, false)}>{pending && dirty ? 'Saving…' : 'Save'}</button>
        </div>
      </section>

      <ProjectOutcomes api={api} project={project.id} session={session} group={group} onChanged={onChanged}
        onOpenPane={onOpenPane ? paneId => { onOpenPane(paneId); onClose() } : undefined}
        onStartPane={onStartPane ? async paneId => { await onStartPane(paneId); onClose() } : undefined} />

      <section className="settings-group" aria-labelledby="project-files"><h3 id="project-files">Pinned files</h3>
        {project.pins.length ? <ul className="project-list">{project.pins.map(item => <li key={item.name}>
          {item.kind === 'link' ? <Link2 size={16} aria-label="Link" /> : <FileText size={16} aria-label="Copy" />}
          <span className="project-item"><strong>{item.name}</strong><small>{item.missing ? 'The file is gone' : item.kind === 'link' ? item.path : 'Copy in the project folder'}</small></span>
          <button type="button" className="secondary" disabled={pending} aria-label={`Unpin ${item.name}`} onClick={() => void post('unpin', { name: item.name })}>Unpin</button>
        </li>)}</ul> : <p className="hint">No files. To pin one, open Files, open the file’s menu, then choose “Pin to project”.</p>}
      </section>

      <section className="settings-group" aria-labelledby="project-notes"><h3 id="project-notes">Notes from agents{fresh > 0 && <span className="project-new">{fresh} new</span>}</h3>
        {project.notes.length ? <ul className="project-list">{project.notes.map(item => <li key={item.name}>
          <button type="button" className="project-open" disabled={pending} onClick={() => void openNote(item.name)}>
            <span className="project-item"><strong>{item.title}{item.new && <span className="project-dot" aria-label="New" />}</strong><small>{item.name} · {fmtDateTime(item.mtime)}</small></span>
          </button>
        </li>)}</ul> : <p className="hint">No notes yet. Agents save project facts here, and you review them.</p>}
        {fresh > 0 && <div className="sheet-buttons project-row-end"><button type="button" className="secondary" disabled={pending} onClick={() => void post('seen', {})}>Mark all as read</button></div>}
      </section>

      {!group && <AdvisorLog log={advisorLog} disabled={pending} focus={decisionFocus} onOpen={row => { setDecisionFocus(undefined); setDecision(row) }} />}

      <ProjectAutonomy api={api} project={project.id} />

      <ProjectClaudeAdvisor api={api} project={project.id} />

      <ProjectCodexLevel api={api} project={project.id} panes={session.panes.map(item => item.id)} />

      {!group && <ProjectCommitGate api={api} project={project.id} />}

      <section className="settings-group" aria-labelledby="project-size"><h3 id="project-size">Project content</h3>
        <p className="setting-note">{contentSize}</p>
        <div className={`meter-bar ${level > .95 ? 'high' : level > .8 ? 'warn' : ''}`} role="meter" aria-label="Project content size" aria-valuetext={contentSize || undefined} aria-valuenow={project.chars} aria-valuemin={0} aria-valuemax={contentLimit}><span style={{ width: `${Math.min(100, level * 100)}%` }} /></div>
        <div className="project-size-row">
          <label htmlFor="project-budget">Limit</label>
          <SelectMenu id="project-budget" label="Content limit" value={String(contentLimit)} disabled={pending} onChange={size => void post('budget', { chars: Number(size) })} options={budgetSizes.map(size => ({ value: String(size), label: `${size.toLocaleString()} characters` }))} />
          <button type="button" className="secondary" disabled={!project.preview} aria-expanded={preview} onClick={() => setPreview(!preview)}>{preview ? <EyeOff size={16} /> : <Eye size={16} />}{preview ? 'Hide' : 'Preview'}</button>
        </div>
        <p className="setting-note">Tether adds {project.fixed_chars.toLocaleString()} characters of built-in guidance. The full preview has a {project.budget_max.toLocaleString()}-character limit.</p>
        {preview && project.preview && <pre className="project-preview" tabIndex={0} aria-label="What agents get">{project.preview}</pre>}
      </section>
    </>}
    </LevelUndoProvider>
  </dialog>
}
