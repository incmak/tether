import { useEffect, useMemo, useRef, useState } from 'react'
import type { KeyboardEvent, ReactNode } from 'react'
import { Check, ChevronDown, ChevronLeft, ChevronRight, CircleAlert, Eye, Pin, PinOff, Plus, Search, Settings2 } from 'lucide-react'
import { errorText, SESSION_NAME, SESSION_NAME_HELP, type Api, type Pane } from './api'
import { useAutonomy } from './Autonomy'
import { jobName, type CaptainJob, type CaptainState } from './captainState'
import { useModal, usePopover, type Anchor } from './hooks'
import { ProjectIcon } from './projectIcon'
import type { Prefs } from './prefs'
import type { ProjectRow, useProjectScope } from './projectScope'
import { SelectMenu } from './SelectMenu'
import { PANE_ICONS, paneTitle } from './Sidebar'

export interface ProjectMenuActions {
  api: Api; prefs: Prefs; update: (edit: (current: Prefs) => Partial<Prefs>) => void
  captain: { state?: CaptainState; act: (body: Record<string, unknown>) => Promise<void> }; jobs: CaptainJob[]
  onOpenPane: (pane: Pane) => void; onOpenCaptain: () => void; onCaptainSettings: () => void
  onInstructions: (session: string) => void; onNew: () => void; onRenamed: () => void
}
type Props = ProjectMenuActions & { scope: ReturnType<typeof useProjectScope>; at?: Anchor; onClose: () => void }

const PROJECT_ICONS = ['folder', 'briefcase', 'inbox', 'tag', 'package', 'users', 'house', 'heart', ...Object.keys(PANE_ICONS)]
const need = (count: number) => `${count} ${count === 1 ? 'needs' : 'need'} you`
const ALERTS = [['all', 'All'], ['important', 'Important and urgent'], ['urgent', 'Urgent only'], ['off', 'Off']]
const byNeed = (a: ProjectRow, b: ProjectRow) => b.waiting - a.waiting || b.working - a.working || a.name.localeCompare(b.name)

/** The project list. On a desk the project under the pointer shows beside it; on a phone its settings are a second step. */
export function ProjectMenu({ scope, at, onClose, ...actions }: Props) {
  const { prefs, update } = actions
  const modal = useModal(true, onClose)
  const popover = usePopover(modal.ref, at, onClose)
  const [query, setQuery] = useState('')
  const [quiet, setQuiet] = useState(false)
  const [active, setActive] = useState(scope.id ?? '')
  const [step, setStep] = useState<string | null>(null)  // phone: the project whose settings show
  const [shown, setShown] = useState(() => scope.id ?? [...scope.rows].sort(byNeed)[0]?.id ?? scope.all[0]?.id)
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const list = useRef<HTMLDivElement>(null)
  useEffect(() => () => clearTimeout(timer.current), [])

  const words = query.trim().toLowerCase()
  const groups = useMemo<[string, ProjectRow[]][]>(() => {
    if (words) return [['', scope.all.filter(row => row.name.toLowerCase().includes(words)).sort(byNeed)]]
    const pinned = (row: ProjectRow) => prefs.pinned.includes(row.session.id), busy = (row: ProjectRow) => row.waiting + row.working > 0
    const rows = [...scope.rows].sort(byNeed)
    return [['Pinned', rows.filter(pinned)], ['Active', rows.filter(row => !pinned(row) && busy(row))], ['Quiet', rows.filter(row => !pinned(row) && !busy(row))]]
  }, [words, scope.all, scope.rows, prefs.pinned])
  // Without an active project, the quiet ones are the list: there is nothing to fold them under.
  const folded = !words && !quiet && groups.some(([title, rows]) => title !== 'Quiet' && rows.length > 0)
  const visible = [...(words ? [] : ['']), ...groups.flatMap(([title, rows]) => title === 'Quiet' && folded ? [] : rows.map(row => row.id))]
  const current = visible.includes(active) ? active : visible[0]
  const hidden = scope.all.filter(row => row.off)

  // An open form (rename, Captain set-up) stays until the person chooses another project's settings.
  const typing = () => !!modal.ref.current?.querySelector('.pm-detail form')
  const show = (id: string, wait = 0) => { clearTimeout(timer.current); if (id && id !== shown) timer.current = setTimeout(() => setShown(id), wait) }
  // A pointer on its way to the details crosses other rows: the details change only when it rests on one.
  const over = (id: string) => { setActive(id); if (!typing()) show(id, 110) }
  const arrive = () => clearTimeout(timer.current)
  const search = (text: string) => {
    setQuery(text); setActive('')
    const word = text.trim().toLowerCase(), first = word && scope.all.filter(row => row.name.toLowerCase().includes(word)).sort(byNeed)[0]
    if (first && !typing()) show(first.id)
  }
  const pick = (id: string) => { scope.pick(id); onClose() }
  const pin = (row: ProjectRow) => update(now => ({ pinned: now.pinned.includes(row.session.id) ? now.pinned.filter(id => id !== row.session.id) : [...now.pinned, row.session.id] }))
  const keys = (event: KeyboardEvent) => {
    if (event.nativeEvent.isComposing) return
    if (event.key === 'Enter') { event.preventDefault(); if (current !== undefined) pick(current); return }
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return
    event.preventDefault(); event.stopPropagation()
    const next = visible[Math.max(0, Math.min(visible.length - 1, visible.indexOf(current) + (event.key === 'ArrowDown' ? 1 : -1)))]
    setActive(next); if (!typing()) show(next)
    list.current?.querySelector(`[data-project="${next}"]`)?.scrollIntoView({ block: 'nearest' })
  }

  const line = (row: ProjectRow) => <>{row.waiting > 0 && <b>{need(row.waiting)}</b>}{row.waiting > 0 && row.working > 0 && ' · '}{row.working > 0 && `${row.working} working`}{row.off && 'Hidden from the list'}</>
  const item = (row: ProjectRow) => {
    const pinned = prefs.pinned.includes(row.session.id)
    return <div key={row.id} data-project={row.id} className={`pm-row ${current === row.id ? 'on' : ''}`} onPointerMove={event => { if (event.pointerType !== 'touch') over(row.id) }}>
      <button type="button" className="pm-go" title={row.name} aria-current={scope.id === row.id || undefined} onClick={() => pick(row.id)}>
        <ProjectIcon id={row.id} name={row.name} icons={prefs.projectIcons} />
        <span className="pm-text"><span className="pm-name">{row.name}</span>{(row.waiting > 0 || row.working > 0 || row.off) && <small>{line(row)}</small>}</span>
        {scope.id === row.id && <Check className="pm-check" size={16} aria-hidden="true" />}
      </button>
      <span className="pm-actions">
        {at && <button type="button" aria-label={`${pinned ? 'Unpin' : 'Pin'} ${row.name}`} title={pinned ? 'Unpin' : 'Pin to top'} aria-pressed={pinned} onClick={() => pin(row)}>{pinned ? <PinOff size={15} aria-hidden="true" /> : <Pin size={15} aria-hidden="true" />}</button>}
        <button type="button" aria-label={`Settings for ${row.name}`} title="Project settings" onClick={() => { if (at) { clearTimeout(timer.current); setShown(row.id); requestAnimationFrame(() => modal.ref.current?.querySelector<HTMLElement>('.pm-detail button, .pm-detail input')?.focus()) } else setStep(row.id) }}><Settings2 size={15} aria-hidden="true" /></button>
      </span>
    </div>
  }
  const detailRow = scope.all.find(row => row.id === (at ? shown : step))
  const detail = detailRow && <ProjectDetail key={detailRow.id} row={detailRow} {...actions} pinned={prefs.pinned.includes(detailRow.session.id)} onPin={() => pin(detailRow)}
    onLeave={onClose} head={at ? <h3>{detailRow.name}</h3> : undefined} />
  const phoneStep = !at && detail

  return <dialog {...modal} {...popover} className={at ? 'sheet popover project-menu wide' : 'sheet project-menu'} aria-label="Projects">
    {phoneStep ? <><div className="pm-head"><button type="button" className="icon-button" aria-label="Back to projects" autoFocus onClick={() => setStep(null)}><ChevronLeft size={20} /></button><h2>{detailRow.name}</h2></div>{detail}</> : <>
      <div className="pm-side">
        <label className="pm-search"><Search size={16} aria-hidden="true" /><input type="search" value={query} autoFocus={!!at} placeholder="Find a project" aria-label="Find a project" autoComplete="off" onChange={event => search(event.target.value)} onKeyDown={keys} /></label>
        <div className="pm-list" ref={list} onPointerLeave={arrive}>
          {!words && <div data-project="" className={`pm-row ${current === '' ? 'on' : ''}`} onPointerMove={() => setActive('')}>
            <button type="button" className="pm-go" aria-current={!scope.id || undefined} onClick={() => pick('')}><ProjectIcon name="" icons={{}} />
              <span className="pm-text"><span className="pm-name">All projects</span>{scope.total > 0 && <small><b>{need(scope.total)}</b></small>}</span>{!scope.id && <Check className="pm-check" size={16} aria-hidden="true" />}</button></div>}
          {groups.map(([title, rows]) => rows.length > 0 && <div key={title} role="group" aria-label={title || 'Projects'}>
            {title === 'Quiet' && (folded || quiet) ? <button type="button" className="pm-more" aria-expanded={quiet} onClick={() => setQuiet(!quiet)}>{quiet ? <ChevronDown size={16} aria-hidden="true" /> : <ChevronRight size={16} aria-hidden="true" />}{rows.length} quiet</button>
              : title && <p className="pm-title">{title}</p>}
            {!(title === 'Quiet' && folded) && rows.map(item)}
          </div>)}
          {!!words && !groups[0][1].length && <p className="pm-title" role="status">No project matches “{query.trim()}”.</p>}
        </div>
        <div className="pm-foot">
          <button type="button" className="pm-more" onClick={() => { onClose(); actions.onNew() }}><Plus size={16} aria-hidden="true" />New project</button>
          {hidden.length > 0 && <button type="button" className="pm-more" onClick={() => update(() => ({ projectsOff: [] }))}><Eye size={16} aria-hidden="true" />Show {hidden.length} hidden</button>}
        </div>
      </div>
      {at && detail && <div className="pm-detail" onPointerEnter={arrive}>{detail}</div>}
    </>}
  </dialog>
}

function Switch({ label, note, checked, disabled, onChange }: { label: string; note?: string; checked: boolean; disabled?: boolean; onChange: (on: boolean) => void }) {
  return <label className="pm-set"><span>{label}{note && <small>{note}</small>}</span><input type="checkbox" role="switch" className="switch" checked={checked} disabled={disabled} onChange={event => onChange(event.target.checked)} /></label>
}
function Go({ label, note, onClick, expanded }: { label: string; note?: string; onClick: () => void; expanded?: boolean }) {
  return <button type="button" className="pm-set" aria-expanded={expanded} onClick={onClick}><span>{label}{note && <small>{note}</small>}</span>{expanded ? <ChevronDown size={16} aria-hidden="true" /> : <ChevronRight size={16} aria-hidden="true" />}</button>
}

function ProjectDetail({ row, head, api, prefs, update, captain, jobs, pinned, onPin, onLeave, onOpenPane, onOpenCaptain, onCaptainSettings, onInstructions, onRenamed }: ProjectMenuActions & { row: ProjectRow; head?: ReactNode; pinned: boolean; onPin: () => void; onLeave: () => void }) {
  const [part, setPart] = useState<'icon' | 'rename' | 'captain' | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const autonomy = useAutonomy(api, row.id)
  const levels = autonomy.data?.levels ?? [], own = autonomy.data?.project?.override ? String(autonomy.data.project.level) : ''
  const setup = captain.state?.projects[row.id]
  const questions = jobs.filter(job => job.project === row.id && job.state === 'you')
  const leave = (go: () => void) => () => { onLeave(); go() }
  const toggle = (next: typeof part) => () => { setError(''); setPart(part === next ? null : next) }
  async function run(action: () => Promise<unknown>) {
    setBusy(true); setError('')
    try { await action(); return true } catch (failure) { setError(errorText(failure)); return false } finally { setBusy(false) }
  }
  const choose = (key: 'projectAlerts' | 'projectIcons', value: string | null) => update(now => {
    const next = { ...now[key] }
    if (value === null) delete next[row.id]; else next[row.id] = value
    return { [key]: next }
  })
  const named = (level?: number) => level === undefined ? '' : `${level} ${levels[level]?.name ?? ''}`.trim()
  return <div className="pm-body">
    {head}
    {row.waiting > 0 ? <div role="group" aria-label="Needs you"><p className="pm-title">Needs you</p>
      {row.waits.map(pane => <button key={pane.id} type="button" className="pm-more pm-wait" onClick={leave(() => onOpenPane(pane))}><CircleAlert size={16} aria-hidden="true" /><span>{paneTitle(pane)}</span><ChevronRight size={16} aria-hidden="true" /></button>)}
      {questions.map(job => <button key={`job-${job.id}`} type="button" className="pm-more pm-wait" onClick={leave(onOpenCaptain)}><CircleAlert size={16} aria-hidden="true" /><span>Captain: {jobName(job)}</span><ChevronRight size={16} aria-hidden="true" /></button>)}
    </div> : <p className="pm-title">{row.working ? `${row.working} working. Nothing needs you.` : 'Nothing needs you.'}</p>}
    <hr />
    <Switch label="Pin to top" checked={pinned} onChange={onPin} />
    <Switch label="Show in the list" note="A hidden project still counts in All projects." checked={!row.off} onChange={on => update(now => ({ projectsOff: on ? now.projectsOff.filter(id => id !== row.id) : [...now.projectsOff, row.id] }))} />
    <div className="pm-set"><span>Alerts</span><SelectMenu label="Alerts" className="sm-field pm-field" value={prefs.projectAlerts[row.id] ?? 'all'} options={ALERTS.map(([value, label]) => ({ value, label }))} onChange={value => choose('projectAlerts', value === 'all' ? null : value)} /></div>
    <hr />
    <div className="pm-set"><span>Autonomy</span><SelectMenu label="Autonomy" className="sm-field pm-field" disabled={!levels.length || !!autonomy.pending} value={own} triggerLabel={named(autonomy.data?.level)}
      options={[{ value: '', label: `Same as Settings (${named(autonomy.data?.global)})` }, ...levels.map(item => ({ value: String(item.level), label: named(item.level), detail: item.summary }))]}
      onChange={value => void autonomy.save({ project: row.id, override: !!value, level: value ? Number(value) : autonomy.data?.project?.level ?? autonomy.data?.global })} /></div>
    {!captain.state?.on ? <Go label="Captain" note="Off in Settings" onClick={leave(onCaptainSettings)} />
      : setup ? <Switch label="Captain" note="Runs tasks in helpers, without tabs." checked={setup.on} disabled={busy} onChange={on => void run(() => captain.act({ action: 'switch', project: row.id, on }))} />
      : <Go label="Captain" note="Not set up" expanded={part === 'captain'} onClick={toggle('captain')} />}
    {part === 'captain' && !setup && <CaptainSetup folder={row.session.dir} busy={busy} onSave={(repo, test) => void run(async () => {
      await captain.act({ action: 'project', project: row.id, name: row.name, repo, test })
      await captain.act({ action: 'switch', project: row.id, on: true })
      setPart(null)
    })} />}
    <hr />
    <Go label="Icon" expanded={part === 'icon'} onClick={toggle('icon')} />
    {part === 'icon' && <div className="pm-icons" role="group" aria-label="Project icon">{PROJECT_ICONS.map(icon => <button key={icon} type="button" aria-label={icon} title={icon} aria-pressed={prefs.projectIcons[row.id] === icon}
      onClick={() => choose('projectIcons', prefs.projectIcons[row.id] === icon ? null : icon)}><ProjectIcon id="x" name="" icons={{ x: icon }} size={18} /></button>)}</div>}
    <Go label="Rename" expanded={part === 'rename'} onClick={toggle('rename')} />
    {part === 'rename' && <form className="pm-form" onSubmit={event => {
      event.preventDefault()
      const name = String(new FormData(event.currentTarget).get('name')).trim()
      if (!SESSION_NAME.test(name)) { setError(SESSION_NAME_HELP); return }
      void run(async () => {
        const target = row.session.panes[0]
        const saved = await api<{ note?: string }>('rename', { pane: target.id, name, thread: target.thread, holdEpoch: target.holdEpoch })
        onRenamed(); setPart(null)
        if (saved.note) throw new Error(`Saved. ${saved.note}`)
      })
    }}><label>New name<input name="name" defaultValue={row.name} maxLength={64} autoComplete="off" autoFocus disabled={busy} /></label><small>This renames the tmux session too.</small><button className="primary" disabled={busy}>Rename</button></form>}
    <Go label="Instructions and notes" onClick={leave(() => onInstructions(row.session.id))} />
    {(error || autonomy.error) && <p className="error" role="alert">{error || autonomy.error}</p>}
  </div>
}

function CaptainSetup({ folder, busy, onSave }: { folder: string; busy: boolean; onSave: (repo: string, test: string) => void }) {
  return <form className="pm-form" onSubmit={event => { event.preventDefault(); const data = new FormData(event.currentTarget); onSave(String(data.get('repo')).trim(), String(data.get('test')).trim()) }}>
    <label>Repository folder<input name="repo" required defaultValue={folder} autoComplete="off" spellCheck={false} disabled={busy} /></label>
    <label>Command that runs the tests<input name="test" required placeholder="npm test" autoComplete="off" spellCheck={false} disabled={busy} /></label>
    <button className="primary" disabled={busy}>Set up and turn on</button>
  </form>
}
