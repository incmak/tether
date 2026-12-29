// Captain: one chat per project. Its helpers have no tab; each job is a row here, and a job opens to show what happened.
import { useEffect, useRef, useState, type FormEvent } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { ArrowUp, Check, Hand, Menu, MessageSquare, X } from 'lucide-react'
import { errorText } from './api'
import { jobLine, jobName, type CaptainJob, type CaptainState, type useCaptain } from './captainState'
import { useModal } from './hooks'
import { SelectMenu } from './SelectMenu'
import { Loading } from './Skeleton'
import './Captain.css'

const minutes = (from: number, now: number) => `${Math.max(0, Math.round((now - from) / 60))}m`

function Ring({ job }: { job: CaptainJob }) {
  if (job.state === 'done') return <span className="cap-ring done" role="img" aria-label="Finished"><Check size={13} strokeWidth={3} /></span>
  const { steps } = job, at = steps.indexOf(job.step)
  return <svg className={`cap-ring ${job.state}`} viewBox="0 0 24 24" role="img" aria-label={`${at} of ${steps.length} steps done`}>
    <circle cx="12" cy="12" r="9" opacity=".4" /><circle className="cap-part" cx="12" cy="12" r="4.5" pathLength={100} strokeDasharray={`${at / steps.length * 100} 100`} transform="rotate(-90 12 12)" />
  </svg>
}

const LAST = 'tether-captain-project'
const lastProject = () => { try { return localStorage.getItem(LAST) ?? undefined } catch { return undefined } }

/** from: the project of the window or its open tab; the page starts there. */
export function CaptainPage({ captain, project: from, onOpenTab, onClose }: { onOpenTab: (job: CaptainJob) => Promise<void>; captain: ReturnType<typeof useCaptain>; project?: string; onClose: () => void }) {
  const modal = useModal(true, onClose, undefined, { view: 'captain' })
  const { state, error, act } = captain
  const [picked, setPicked] = useState(from)
  const [last] = useState(lastProject)
  const pick = (id: string) => { setPicked(id); try { localStorage.setItem(LAST, id) } catch { /* private mode */ } }
  const [jobId, setJobId] = useState<number | null>(null)
  const [list, setList] = useState(false)
  const [front, setFront] = useState<number>()  // the job whose question shows; it stays until that question closes
  const [text, setText] = useState('')
  const [target, setTarget] = useState('')  // the question that the typed text answers, '' for a message to Captain
  const [flow, setFlow] = useState('')  // the workflow for the next message, '' when Captain chooses
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState('')
  const [now, setNow] = useState(() => Date.now() / 1000)
  const log = useRef<HTMLDivElement>(null)
  const projects = Object.entries(state?.projects ?? {}).filter(([, row]) => row.on)
  const project = projects.some(([id]) => id === picked) ? picked : projects.some(([id]) => id === last) ? last : projects[0]?.[0]
  const lines = (project && state?.chats[project]) || []
  const jobs = state?.jobs ?? []
  const waiting = jobs.filter(job => job.state === 'you' && projects.some(([id]) => id === job.project))
  const here = waiting.filter(job => job.project === project)
  const asked = here.find(item => item.id === front) ?? here[0]
  if (asked && asked.id !== front) setFront(asked.id)
  const question = asked?.question?.id
  const flows = project && state ? state.flows.filter(item => !state.projects[project].off.includes(item.id)) : []
  const chosen = flows.some(item => item.id === flow) ? flow : ''
  const settled = useRef<string>(undefined)
  const job = jobs.find(item => item.id === jobId)
  const talking = !!project && !!state?.talking.includes(project)

  useEffect(() => { const timer = setInterval(() => setNow(Date.now() / 1000), 15000); return () => clearInterval(timer) }, [])
  useEffect(() => { const box = log.current; if (box) box.scrollTop = box.scrollHeight }, [lines.length, project, talking])

  // A new card can arrive under a finger that aims at the old one, so it takes taps only after a moment.
  useEffect(() => { const timer = setTimeout(() => { settled.current = question }, 500); return () => clearTimeout(timer) }, [question])

  const run = async (body: Record<string, unknown>) => {
    setBusy(true); setProblem('')
    try { await act(body); return true } catch (failure) { setProblem(errorText(failure)); return false } finally { setBusy(false) }
  }
  const openTab = async (item: CaptainJob) => {
    setBusy(true); setProblem('')
    try { await onOpenTab(item) } catch (failure) { setProblem(errorText(failure)); setBusy(false) }
  }
  const answer = async (item: CaptainJob, reply: string) => settled.current === item.question?.id && await run({ action: 'answer', job: item.id, question: item.question?.id, text: reply })
  const current = asked && asked.question?.kind !== 'ship' ? asked.question?.id ?? '' : ''
  const typedAnswer = !!current
  const send = async (event: FormEvent) => {
    event.preventDefault()
    if (!text.trim() || busy) return
    if (target !== current) {
      setTarget(current)
      setProblem(target ? 'The question you typed this for is closed. Nothing was sent. Send again to use it here.' : 'A question came while you typed. Nothing was sent. Send again to use this as its answer.')
      return
    }
    if (typedAnswer && asked ? await answer(asked, text) : await run({ action: 'send', project, text, ...chosen && { flow: chosen } })) { setText(''); if (!typedAnswer) setFlow('') }
  }
  const row = (item: CaptainJob, state: CaptainState) => <button type="button" key={item.id} className="cap-job" onClick={() => setJobId(item.id)}>
    <Ring job={item} /><span><b>{jobName(item)}</b><small className={item.state === 'you' ? 'you' : ''}>{jobLine(item, state.limit)}</small></span><small>{minutes(item.created, now)}</small></button>

  return <dialog {...modal} className={`captain-page${list ? ' list-open' : ''}`} aria-labelledby="captain-title">
    <aside className="cap-side" aria-label="Projects and jobs">
      <div className="cap-count"><b className={waiting.length ? 'you' : ''}>{waiting.length} {waiting.length === 1 ? 'needs' : 'need'} you</b><span>{jobs.filter(item => item.state === 'working').length} running</span></div>
      {projects.map(([id, item]) => <section key={id}><h3>{item.name}</h3>
        <button type="button" className="cap-row" aria-current={id === project && !job} onClick={() => { pick(id); setJobId(null); setList(false) }}><MessageSquare size={18} aria-hidden="true" /><span>Captain</span></button>
        {state && jobs.filter(other => other.project === id && other.state !== 'done').map(other => <button type="button" key={other.id} className="cap-row kid" aria-current={other.id === jobId}
          onClick={() => { pick(id); setJobId(other.id); setList(false) }}><Ring job={other} /><span>{jobName(other)}</span><small>{minutes(other.created, now)}</small></button>)}
      </section>)}
      <button type="button" className="cap-row cap-back" onClick={onClose}><X size={18} aria-hidden="true" /><span>Back to your tabs</span></button>
    </aside>
    {list && <button type="button" className="cap-shade" aria-label="Close list" onClick={() => setList(false)} />}
    <section className="cap-main">
      <header>
        <button type="button" className="icon-button cap-menu" aria-label="Projects and jobs" onClick={() => setList(true)}><Menu size={20} /></button>
        <div><h2 id="captain-title">Captain</h2><p>{project ? state?.projects[project].name : 'No project is on'}</p></div>
        {waiting.length > 0 && <button type="button" className="cap-hand" aria-label={`${waiting.length} need you. Show the next one`} onClick={() => {
          const next = waiting[(waiting.findIndex(item => item.id === asked?.id) + 1) % waiting.length]
          pick(next.project); setJobId(null); setFront(next.id)
        }}><Hand size={18} aria-hidden="true" />{waiting.length}</button>}
        <button type="button" className="icon-button" aria-label="Close Captain" onClick={onClose}><X size={20} /></button>
      </header>
      <div className="cap-log" ref={log}>
        {!state && !error && <Loading label="Loading Captain…" />}
        {state && !project && <p className="cap-note">Turn on a project in Settings, under Autonomy.</p>}
        {state && project && !lines.length && <p className="cap-note">Tell Captain what you want done. It starts helpers without opening tabs, and asks you before a pull request.</p>}
        {state && lines.map((line, index) => <div key={index} className="cap-turn"><p className={line.who === 'you' ? 'cap-me' : 'cap-it'}>{line.text}</p>
          {line.jobs.length > 0 && <div className="cap-jobs">{line.jobs.flatMap(id => jobs.filter(item => item.id === id)).map(item => row(item, state))}</div>}</div>)}
        {talking && <p className="cap-note" role="status">Captain is thinking…</p>}
      </div>
      <div className="cap-dock">
        {(problem && !job || error) && <p className="cap-problem" role="alert">{job ? error : problem || error}</p>}
        {asked?.question && state && <section className="cap-ask" aria-label="Needs you">
          <div className="cap-ask-head"><Ring job={asked} /><span>{jobName(asked)}</span>{here.length > 1 && <button type="button" onClick={() => setFront(here[(here.indexOf(asked) + 1) % here.length].id)}>{here.indexOf(asked) + 1} of {here.length}</button>}</div>
          <h3>{asked.question.text}</h3>
          {(asked.question.kind === 'plan' || asked.question.kind === 'report') && <Report text={asked.report} />}
          {asked.question.kind === 'ship' ? <><Proof job={asked} /><div className="cap-buttons">
            <button type="button" className="primary" disabled={busy} onClick={() => void answer(asked, asked.question!.options[0].label)}>Open pull request</button>
            <button type="button" onClick={() => setJobId(asked.id)}>Details</button>
            <button type="button" className="plain" disabled={busy} onClick={() => void answer(asked, 'Not yet')}>Not yet</button></div></>
            : asked.question.options.map((option, index) => <button type="button" key={option.label} className="cap-option" disabled={busy} onClick={() => void answer(asked, option.label)}>
              <i>{'ABCD'[index]}</i><span>{option.label}{option.detail && <small>{option.detail}</small>}</span></button>)}
        </section>}
        <form className={`cap-composer${!typedAnswer && flows.length > 1 ? ' two' : ''}`} onSubmit={send}><input aria-label="Message" value={text} disabled={!project} onChange={event => { if (!text) setTarget(current); setText(event.target.value) }} placeholder={typedAnswer ? 'Or type your own answer' : 'Message Captain'} autoComplete="off" />
          {!typedAnswer && flows.length > 1 && <SelectMenu label="Workflow" className="cap-flow" minWidth={300} value={chosen} onChange={setFlow} triggerLabel={flows.find(item => item.id === chosen)?.name ?? 'Captain picks the workflow'}
          options={[{ value: '', label: 'Captain picks the workflow' }, ...flows.map(item => ({ value: item.id, label: item.name, detail: item.about }))]} />}
          <button type="submit" aria-label="Send" disabled={!text.trim() || busy || talking && !typedAnswer}><ArrowUp size={20} /></button></form>
      </div>
    </section>
    {job && state && <aside className="cap-panel" aria-label="Job">
      <header><p>{state.flows.find(item => item.id === job.flow)?.name}{(state.projects[job.project]?.repos.length ?? 0) > 1 && ` · ${job.repo.split('/').pop()}`}</p><button type="button" className="icon-button" aria-label="Close job" onClick={() => setJobId(null)}><X size={20} /></button></header>
      <div className="cap-panel-body"><h2>{jobName(job)}</h2><p>{jobLine(job, state.limit)}</p>
        {job.result.startsWith('https://') && <a href={job.result} target="_blank" rel="noopener noreferrer">Open the pull request</a>}
        <div className="cap-buttons">
          {(job.state === 'working' || job.state === 'queued') && <button type="button" disabled={busy} onClick={() => void run({ action: 'pause', job: job.id })}>Pause</button>}
          {(job.state === 'paused' || job.state === 'failed') && <button type="button" className="primary" disabled={busy} onClick={() => void run({ action: 'resume', job: job.id })}>Continue</button>}
          {job.state === 'you' && <button type="button" className="primary" onClick={() => { pick(job.project); setFront(job.id); setJobId(null) }}>Answer</button>}
          {(job.state === 'you' || job.state === 'paused' || job.state === 'failed') && job.folder && job.flow !== 'review' && <button type="button" disabled={busy} onClick={() => void openTab(job)}>Open as a tab</button>}
        </div>
        {problem && <p className="cap-problem" role="alert">{problem}</p>}
        {job.report && <><h3>{job.flow === 'plan' || job.step === 'plan' ? 'Plan' : 'Report'}</h3><Report text={job.report} /></>}
        {job.live.length > 0 && <><h3>{job.helper} now</h3><ol className="cap-live">{job.live.slice(-8).map((step, index) => <li key={`${step.at}-${index}`}>{step.text}</li>)}</ol></>}
        <h3>What happened</h3>
        {job.events.length ? <ol className="cap-events">{job.events.map((step, index) => <li key={index}><Check size={16} aria-hidden="true" /><span><b>{step.who}</b> {step.text}</span><time>{minutes(step.at, now)}</time></li>)}</ol> : <p>Nothing yet.</p>}
        {job.files.length > 0 && <><h3>Changed files</h3><ul className="cap-files">{job.files.map(([name, plus, minus]) => <li key={name}><span title={name}>{name}</span><span className="plus">+{plus}</span><span className="minus">−{minus}</span></li>)}</ul></>}
      </div></aside>}
  </dialog>
}

/** Text that a helper wrote from code it read: no images, so opening it calls no address. */
function Report({ text }: { text: string }) {
  return <div className="cap-report"><ReactMarkdown remarkPlugins={[remarkGfm]} skipHtml disallowedElements={['img']} components={{ a: ({ href, children }) => <a href={href} target="_blank" rel="noopener noreferrer">{children}</a> }}>{text}</ReactMarkdown></div>
}

function Proof({ job }: { job: CaptainJob }) {
  const plus = job.files.reduce((sum, file) => sum + file[1], 0), minus = job.files.reduce((sum, file) => sum + file[2], 0)
  return <p className="cap-proof">{job.proof.tests && <span><Check size={16} aria-hidden="true" />Tests passed</span>}
    {job.proof.checked ? <span><Check size={16} aria-hidden="true" />Checked</span> : <span>Text only, not checked</span>}
    <span><span className="plus">+{plus}</span> <span className="minus">−{minus}</span></span></p>
}
