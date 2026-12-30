// The parts of a Captain tab around its normal chat: live rows in a reply, the card above the message box, the page of all
// helpers and the page of one helper. The approved prototype is the spec (2026-12-30).
import { useContext, useEffect, useRef, useState, type CSSProperties, type FormEvent, type ReactNode } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { ArrowLeft, ArrowUp, ArrowUpToLine, Check, CircleAlert, Clock, Ellipsis, ExternalLink, Eye, GitMerge, GitPullRequest, LoaderCircle, MessageSquare, Pause, Play, RotateCw, Search, Square, SquareArrowOutUpRight, Users, X } from 'lucide-react'
import { errorText, type Pane } from './api'
import { age, CaptainContext, CaptainSay, jobAge, jobGroup, jobLine, jobName, jobPercent, jobSteps, onHold, type CaptainDetail, type CaptainJob, type CaptainView, type JobGroup } from './captainState'
import { chatTitle } from './Sidebar'
import './Captain.css'

const part = (job: CaptainJob) => ({ '--cap-p': `${jobPercent(job)}%` }) as CSSProperties
const useNowSeconds = () => {
  const [now, setNow] = useState(() => Date.now() / 1000)
  useEffect(() => { const timer = setInterval(() => setNow(Date.now() / 1000), 15000); return () => clearInterval(timer) }, [])
  return now
}
const waitsFirst = (jobs: CaptainJob[]) => jobs.filter(job => jobGroup(job) === 'you')
const inLine = (jobs: CaptainJob[]) => jobs.filter(job => job.state === 'queued').sort((a, b) => b.front - a.front || a.id - b.id)

/** Runs one action and says when it failed. `busy` names the button that waits. */
function useRun(captain: CaptainView | null) {
  const [busy, setBusy] = useState('')
  const [problem, setProblem] = useState('')
  const run = async (name: string, body: Record<string, unknown> | (() => Promise<void>), said?: string) => {
    if (!captain || busy) return false
    setBusy(name); setProblem('')
    try {
      await (typeof body === 'function' ? body() : captain.act(body))
      if (said) captain.notice(said)
      return true
    } catch (failure) { setProblem(errorText(failure)); return false } finally { setBusy('') }
  }
  return { busy, problem, run }
}
const later = (job: CaptainJob) => job.pr ? `OK. Say “merge ${job.pr.number}” when you are ready.` : 'OK. Say “show it again” when you are ready.'
const answerBody = (job: CaptainJob, text: string) => ({ action: 'answer', job: job.id, question: job.question?.id, text })

function Mark({ job }: { job: CaptainJob }) {
  if (job.state === 'working' || job.state === 'github') return <span className="cap-st live" aria-hidden="true" />
  const Icon = job.state === 'done' ? Check : job.state === 'you' || job.state === 'failed' ? CircleAlert : job.state === 'queued' || onHold(job) ? Clock : Pause
  return <span className={`cap-st ${job.state}`} aria-hidden="true"><Icon /></span>
}
function Row({ job, now }: { job: CaptainJob; now: number }) {
  const captain = useContext(CaptainContext)
  return <button type="button" className="cap-jb" onClick={() => captain?.showJob(job.id)}><Mark job={job} />
    <span><span className="cap-el">{jobName(job)}</span><small className={`cap-el${['you', 'failed', 'paused'].includes(job.state) ? ' y' : ''}`}>{jobLine(job)}</small></span><time>{jobAge(job, now)}</time></button>
}
function PaneRow({ pane }: { pane: Pane }) {
  const captain = useContext(CaptainContext)
  const said = pane.needs ? `Asks you: ${pane.needs.text}` : pane.state === 'Working' ? 'Working' : pane.state === 'Idle' ? 'Done' : pane.state
  return <button type="button" className="cap-jb" onClick={() => captain?.openPane(pane)}><MessageSquare aria-hidden="true" />
    <span><span className="cap-el">{chatTitle(pane)}</span><small className={`cap-el${pane.needs ? ' y' : ''}`}>{said}</small></span><time>Open</time></button>
}

/** A ```captain block of a reply: live rows, so an old answer never shows an old state. */
export function CaptainRows({ code }: { code: string }) {
  const captain = useContext(CaptainContext), say = useContext(CaptainSay), now = useNowSeconds()
  if (!captain) return <pre><code>{code}</code></pre>
  const open = captain.jobs.filter(job => jobGroup(job)).length
  const rows: ReactNode[] = []
  let heading: ReactNode = null
  code.split('\n').forEach((text, index) => {
    const line = text.trim(), found = /^(#|job|tab|backlog|all)\b\s*(.*)$/.exec(line) ?? /^(#)\s*(.*)$/.exec(line)
    if (!found) return
    const [, kind, rest] = found
    if (kind === '#') { const [title, count] = rest.split('|'); heading = <h3 key={`h${index}`}>{title.trim()}{count && <span>{count.trim()}</span>}</h3>; return }
    const job = kind === 'job' && captain.jobs.find(item => item.id === Number(rest))
    const pane = kind === 'tab' && captain.panes.find(item => item.id === rest)
    const item = kind === 'backlog' && /^(B\d+)\s*(.*)$/.exec(rest)
    const row = job ? <Row key={index} job={job} now={now} /> : pane ? <PaneRow key={index} pane={pane} />
      : item ? <button type="button" key={index} className="cap-jb" onClick={() => say(`Start ${item[1]} ${item[2]}`.trim())}><span className="cap-ring" aria-hidden="true" />
        <span><span className="cap-el">{item[1]} {item[2]}</span><small>Backlog, not started</small></span><time>Start</time></button>
        : kind === 'all' ? <button type="button" key={index} className="cap-more" onClick={() => captain.showAll(true)}>See all {open} {open === 1 ? 'helper' : 'helpers'}</button>
          : kind === 'job' || kind === 'tab' ? <p key={index} className="cap-none">{kind === 'job' ? 'This helper is no longer in the list.' : 'This tab is closed.'}</p> : null
    if (!row) return
    if (heading) { rows.push(heading); heading = null }
    rows.push(row)
  })
  return rows.length ? <div className="cap-box">{rows}</div> : null
}

export function CaptainHeadButton() {
  const captain = useContext(CaptainContext)
  if (!captain) return null
  const open = captain.jobs.filter(job => jobGroup(job)).length
  return captain.all
    ? <button type="button" className="cap-bt sq back" aria-label="Back to Captain" onClick={() => captain.showAll(false)}><ArrowLeft aria-hidden="true" /><span className="cap-wide">Captain</span></button>
    : <button type="button" className="cap-bt sq" aria-label={`All ${open} helpers`} onClick={() => captain.showAll(true)}><Users aria-hidden="true" />{open}<span className="cap-wide">{open === 1 ? 'helper' : 'helpers'}</span></button>
}

function Proof({ job }: { job: CaptainJob }) {
  const [passed, total] = job.pr?.checks ?? [0, 0]
  return <p className="cap-ev">{job.proof.tests && <span><Check aria-hidden="true" />Tests passed</span>}
    {job.proof.checked ? <span><Check aria-hidden="true" />Checked</span> : <span>Text only, not checked</span>}
    {job.step === 'merge' && (total ? <span>{passed === total && <Check aria-hidden="true" />}GitHub: {passed} of {total}</span> : <span>GitHub runs no checks</span>)}</p>
}

/** A button that changes under the finger must not take the tap that was meant for the one before. So it waits a moment. */
function useSettled(shown: string) {
  const settled = useRef('')
  useEffect(() => { const timer = setTimeout(() => { settled.current = shown }, 500); return () => clearTimeout(timer) }, [shown])
  return () => settled.current === shown
}

/** Above the message box: suggestions, and the first thing that needs the person. */
export function CaptainDock({ quiet }: { quiet: boolean }) {
  const captain = useContext(CaptainContext), say = useContext(CaptainSay)
  const { busy, problem, run } = useRun(captain)
  const [front, setFront] = useState<number>()
  const waits = captain ? waitsFirst(captain.jobs) : []
  const job = waits.find(item => item.id === front) ?? waits[0]
  // The card stays until it is answered: a question that arrives later waits behind it.
  if (job && job.id !== front) setFront(job.id)
  const settled = useSettled(job ? `${job.id} ${job.question?.id ?? job.state}` : '')
  if (!captain || captain.all) return null
  const tap = (body: Record<string, unknown>, name: string, said?: string) => { if (settled()) void run(name, body, said) }
  const first = captain.jobs.find(item => item.state === 'working')
  const question = job?.question, at = waits.indexOf(job)
  const options = question?.options.filter(option => option.label !== 'Not yet') ?? []
  return <div className="cap-dock">
    {!(job && quiet) && <div className="cap-try">{['What’s running?', ...(first ? [`What is “${jobName(first)}” doing?`] : []), 'What’s left to do?', ...(waits.length ? ['What needs me?'] : [])]
      .map(text => <button type="button" key={text} onClick={() => say(text)}>{text}</button>)}</div>}
    {job && <section className="cap-ask" aria-label="Needs you">
      {waits.length > 1 ? <button type="button" className="cap-ask-of" title="Show the next one" onClick={() => setFront(waits[(at + 1) % waits.length].id)}>{at + 1} of {waits.length} · {jobName(job)}</button> : <small>{jobName(job)}</small>}
      <h2>{question?.text ?? 'This helper stopped by a problem'}</h2>
      {question?.kind === 'merge' || question?.kind === 'ship' ? <Proof job={job} /> : <p className="cap-ev">{!question && <span>{job.events[job.events.length - 1]?.text}</span>}</p>}
      {problem && <p className="cap-problem" role="alert">{problem}</p>}
      <div className="cap-do">
        {!question && <button type="button" className="cap-bt p" disabled={!!busy} onClick={() => tap({ action: 'resume', job: job.id }, 'resume')}><Play className="fill" aria-hidden="true" />Continue</button>}
        {options.map((option, index) => <button type="button" key={option.label} title={option.detail || undefined} className={`cap-bt${index ? '' : ' p'}${busy === option.label ? ' spin' : ''}`} disabled={!!busy}
          onClick={() => tap(answerBody(job, option.label), option.label, question?.kind === 'merge' ? `Merged pull request ${job.pr?.number}: ${jobName(job)}.` : undefined)}>
          <MainIcon job={job} label={option.label} busy={busy === option.label} />{busy === option.label && question?.kind === 'merge' ? 'Merging' : option.label}</button>)}
        <button type="button" className={`cap-bt${question && !options.length ? ' p' : ''}`} onClick={() => captain.showJob(job.id)}><Eye aria-hidden="true" />{question && !options.length ? 'Answer' : 'Details'}</button>
        {question?.options.some(option => option.label === 'Not yet') && <button type="button" className="cap-bt" disabled={!!busy} onClick={() => tap(answerBody(job, 'Not yet'), 'later', later(job))}><Clock aria-hidden="true" />Not yet</button>}
      </div></section>}
  </div>
}
function MainIcon({ job, label, busy }: { job: CaptainJob; label: string; busy: boolean }) {
  if (busy) return <LoaderCircle aria-hidden="true" />
  const kind = job.question?.kind
  return kind === 'merge' ? <GitMerge aria-hidden="true" /> : kind === 'ship' ? <GitPullRequest aria-hidden="true" /> : label === 'Run them again' || kind === 'conflict' ? <RotateCw aria-hidden="true" /> : <Check aria-hidden="true" />
}

const GROUPS: [JobGroup, string][] = [['you', 'Needs you'], ['run', 'Working'], ['line', 'Queue'], ['off', 'Paused']]
/** Every helper of the project, also when there are more than fifty: counts that filter, a search, and folded groups. */
export function CaptainAll() {
  const captain = useContext(CaptainContext), now = useNowSeconds()
  const { busy, problem, run } = useRun(captain)
  const [view, setView] = useState<JobGroup | 'all'>('all')
  const [find, setFind] = useState('')
  const [open, setOpen] = useState<string[]>([])
  if (!captain) return null
  const of = (id: JobGroup) => id === 'line' ? inLine(captain.jobs) : captain.jobs.filter(job => jobGroup(job) === id)
  const q = find.trim().toLowerCase(), hit = (job: CaptainJob) => `${jobName(job)} ${jobLine(job)}`.toLowerCase().includes(q)
  const running = captain.jobs.filter(job => job.state === 'working' || job.state === 'queued').length
  const paused = captain.jobs.some(job => job.state === 'paused' && !onHold(job))
  const project = captain.jobs[0]?.project
  const shown = GROUPS.filter(([id]) => view === 'all' || view === id).map(([id, name]) => ({ id, name, rows: of(id).filter(hit) })).filter(group => group.rows.length)
  return <div className="cap-log"><div className="cap-all">
    <div className="cap-box cap-count" role="group" aria-label="Show">{GROUPS.map(([id, name]) => <button type="button" key={id} className={id} aria-pressed={view === id} onClick={() => setView(view === id ? 'all' : id)}><b>{of(id).length}</b>{name}</button>)}</div>
    <div className="cap-tools"><label className="cap-find"><Search aria-hidden="true" /><input type="search" placeholder="Find a helper" aria-label="Find a helper" value={find} onChange={event => setFind(event.target.value)} /></label>
      {running ? <button type="button" className="cap-bt pause" disabled={!!busy} onClick={() => void run('all', { action: 'pause-all', project })}><Pause className="fill" aria-hidden="true" />Pause all {running}</button>
        : paused && <button type="button" className="cap-bt go2" disabled={!!busy} onClick={() => void run('all', { action: 'resume-all', project })}><Play className="fill" aria-hidden="true" />Continue all</button>}</div>
    {problem && <p className="cap-problem" role="alert">{problem}</p>}
    {shown.map(({ id, name, rows }) => { const most = view === id || open.includes(id) || q ? rows.length : id === 'line' ? 3 : 6
      return <div key={id} className="cap-box"><h3>{name}<span>{rows.length}</span></h3>
        {rows.slice(0, most).map(job => <ListRow key={job.id} job={job} now={now} busy={busy} run={run} />)}
        {rows.length > most && <button type="button" className="cap-more" onClick={() => setOpen([...open, id])}>Show {rows.length - most} more</button>}</div> })}
    {!shown.length && <div className="cap-box"><p className="cap-none">{q ? `No helper matches “${find}”.` : 'Nothing here now.'}</p></div>}
  </div></div>
}
type Run = ReturnType<typeof useRun>['run']
function ListRow({ job, now, busy, run }: { job: CaptainJob; now: number; busy: string; run: Run }) {
  const captain = useContext(CaptainContext)
  const runs = job.state === 'working' || job.state === 'github', off = job.state === 'paused' && !onHold(job)
  return <div className={`cap-hr${runs || off ? ' ringed' : ''}`} style={part(job)}><Row job={job} now={now} />
    {runs ? <button type="button" className="cap-bt sq pause" aria-label={`Pause ${jobName(job)}`} title="Pause" disabled={!!busy} onClick={() => void run(`${job.id}`, { action: 'pause', job: job.id })}><Pause key="pause" className="fill pop" aria-hidden="true" /></button>
      : off ? <button type="button" className="cap-bt sq go2" aria-label={`Continue ${jobName(job)}`} title="Continue" disabled={!!busy} onClick={() => void run(`${job.id}`, { action: 'resume', job: job.id })}><Play key="play" className="fill pop" aria-hidden="true" /></button>
        : job.state === 'queued' ? <button type="button" className="cap-bt sq rowtop" aria-label={`Start ${jobName(job)} next`} disabled={!!busy} onClick={() => void run(`${job.id}`, { action: 'first', job: job.id })}><ArrowUpToLine aria-hidden="true" /><span className="cap-lb">Start next</span></button>
          : jobGroup(job) === 'you' ? <button type="button" className="cap-bt sq p" onClick={() => captain?.showJob(job.id)}><Eye aria-hidden="true" />Review</button> : null}
  </div>
}

/** One helper: what it does now, what it changed, and every control for it in one place at the bottom. */
export function CaptainPanel() {
  const captain = useContext(CaptainContext)
  const job = captain?.jobs.find(item => item.id === captain.job)
  return captain && job ? <Panel key={job.id} captain={captain} job={job} /> : null
}
function Panel({ captain, job }: { captain: CaptainView; job: CaptainJob }) {
  const { api, showJob } = captain
  const now = useNowSeconds(), { busy, problem, run } = useRun(captain)
  const [tab, setTab] = useState<'now' | 'diff' | 'log'>('now')
  const [menu, setMenu] = useState(false)
  const [sure, setSure] = useState(false)
  const [note, setNote] = useState('')
  const [detail, setDetail] = useState<CaptainDetail>()
  const [first] = useState(job.state)
  const box = useRef<HTMLElement>(null)
  const live = job.state === 'working' || job.state === 'github', off = job.state === 'paused' || job.state === 'failed', you = job.state === 'you', done = job.state === 'done', hold = onHold(job)
  const { names, at } = jobSteps(job), kind = job.question?.kind
  const settled = useSettled(`${job.id} ${job.state} ${hold} ${job.question?.id ?? ''} ${sure}`)

  useEffect(() => {
    const controller = new AbortController()
    let timer: number | undefined
    const load = async () => {
      try { setDetail(await api<CaptainDetail>(`captain?job=${job.id}`, undefined, controller.signal)) } catch { /* the page still shows the state; the next look tries again */ }
      if (job.state === 'working' && !controller.signal.aborted) timer = window.setTimeout(load, tab === 'now' ? 15000 : 5000)
    }
    void load()
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [api, job.id, job.state, job.step, tab])
  useEffect(() => { box.current?.focus({ preventScroll: true }) }, [])
  useEffect(() => {
    const press = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || !box.current?.contains(document.activeElement)) return
      event.preventDefault(); event.stopPropagation()
      if (menu || sure) { setMenu(false); setSure(false) } else showJob(null)
    }
    const away = (event: PointerEvent) => { if (!(event.target as Element).closest('.cap-pm, [aria-haspopup=menu]')) setMenu(false) }
    document.addEventListener('keydown', press, true); document.addEventListener('pointerdown', away)
    return () => { document.removeEventListener('keydown', press, true); document.removeEventListener('pointerdown', away) }
  }, [menu, sure, showJob])

  const act = (action: string, said?: string) => { setMenu(false); return run(action, { action, job: job.id }, said) }
  const reply = (text: string, said?: string) => { setMenu(false); return run(text, answerBody(job, text), said) }
  const tell = async (event?: FormEvent) => {
    event?.preventDefault()
    if (note.trim() && await run('tell', { action: 'tell', job: job.id, text: note })) { setNote(''); setTab('now') }
  }
  const options = job.question?.options.filter(option => option.label !== 'Not yet') ?? []
  const pop = first !== job.state ? ' pop' : ''
  const ring = (icon: ReactNode) => <span className="cap-ringi">{icon}</span>
  const big = (look: string, icon: ReactNode, text: string, press: () => void, disabled = false) => <button type="button" className={`cap-bt big ${look}`} disabled={!!busy || disabled} onClick={() => { if (settled()) press() }}>{icon}<span className="cap-el">{text}</span></button>
  const main = you ? options.length
    ? big(`p${busy === options[0].label ? ' spin' : ''}`, <MainIcon job={job} label={options[0].label} busy={busy === options[0].label} />, busy === options[0].label && kind === 'merge' ? 'Merging' : kind === 'merge' ? `Merge pull request ${job.pr?.number}` : options[0].label,
      () => void reply(options[0].label, kind === 'merge' ? `Merged pull request ${job.pr?.number}: ${jobName(job)}.` : undefined))
    : big('p', <ArrowUp aria-hidden="true" />, 'Send answer', () => void tell(), !note.trim())
    : hold ? big('', job.pr ? <GitMerge aria-hidden="true" /> : <GitPullRequest aria-hidden="true" />, job.pr ? 'Ready to merge' : 'Ready to open', () => void act('resume'))
      : live ? big(`pause${pop}`, ring(<Pause className="fill" aria-hidden="true" />), 'Pause', () => void act('pause'))
        : off ? big(`go2${pop}`, ring(<Play className="fill" aria-hidden="true" />), 'Continue', () => void act('resume'))
          : job.state === 'queued' ? big('p', <ArrowUpToLine aria-hidden="true" />, 'Start next', () => void act('first'))
            : big('p won pop', <Check aria-hidden="true" />, job.result.startsWith('https://') ? 'Pull request opened' : job.result === 'Merged' ? 'Merged' : 'Close', () => showJob(null))
  const item = (Icon: typeof Clock, title: string, about: string, press: () => void, look = '') => <button type="button" role="menuitem" className={look} disabled={!!busy} onClick={press}><Icon aria-hidden="true" /><span>{title}<small>{about}</small></span></button>
  const again = !['ship', 'merge'].includes(job.step) && (live || off)
  const more = menu && <div className="cap-pm" role="menu">
    {job.question?.options.some(option => option.label === 'Not yet') && item(Clock, 'Not yet', 'Keep it and decide later', () => void reply('Not yet', later(job)))}
    {job.state === 'queued' && item(Pause, 'Hold it', 'It stays out of the queue', () => void act('pause'))}
    {again && item(RotateCw, 'Start this step again', 'Drops what this step did', () => void act('redo'))}
    {job.folder && job.flow !== 'review' && item(SquareArrowOutUpRight, 'Open as a tab', 'You take over from the helper', () => { setMenu(false); void run('tab', () => captain.openTab(job)) })}
    {job.pr && item(ExternalLink, `See pull request ${job.pr.number}`, 'On GitHub', () => { setMenu(false); window.open(job.pr!.url, '_blank', 'noopener') })}
    {item(Square, 'Stop for good', 'Asks first', () => { setMenu(false); setSure(true) }, 'bad')}</div>
  const count = detail?.files.length ?? job.files.length
  const hint = live ? 'Pause stops it at once and keeps its work.' : hold ? 'Only you can merge.' : off ? 'Continue repeats the step it was on.' : !you ? 'It starts when a helper is free.'
    : kind === 'merge' ? 'Only you can merge.' : kind === 'ship' ? 'Only you can send it to GitHub.' : 'Or type your own answer above.'
  const last = job.events[job.events.length - 1], doing = job.live[job.live.length - 1]?.text
  const passed = job.pr && job.step === 'merge' ? `Tests${job.proof.checked ? ', the Checker' : ''} and GitHub all passed.` : job.proof.tests ? `Tests${job.proof.checked ? ' and the Checker' : ''} passed.` : ''
  const line = live ? doing ?? jobLine(job) : hold || kind === 'merge' || kind === 'ship' ? `The fix is ready. ${passed}`.trim() : job.state === 'paused' ? 'Paused. Its work so far is saved.'
    : job.state === 'failed' ? last?.text ?? 'It stopped by a problem.' : you ? job.question?.text : done ? job.result === 'Merged' ? 'Finished and merged.' : `Finished. ${job.result.startsWith('https://') ? 'Its pull request is open.' : job.result}` : 'Waits for a free helper.'
  const told = last?.text.startsWith('“') && !you && !done
  const events = <ul>{job.events.length ? job.events.slice(tab === 'log' ? 0 : -5).map((step, index) => <li key={index}><span>{step.who}{step.text.startsWith('“') ? ': ' : ' '}{step.text}</span><time>{age(step.at, now)}</time></li>) : <li><span>Nothing yet.</span></li>}
    {told && <li><span>{live ? 'It reads this at its next step' : 'It reads this when it goes on'}</span></li>}</ul>
  return <aside ref={box} tabIndex={-1} className="cap-panel" aria-label="Helper">
    <header><div><h2>{jobName(job)}</h2><p className={off || you ? 'y' : ''}>{jobLine(job)}{live && ` · ${jobAge(job, now)}`}</p></div><button type="button" className="icon-button" aria-label="Close helper" onClick={() => showJob(null)}><X size={20} /></button></header>
    <ol className="cap-trk" aria-label="Steps" style={{ gridTemplateColumns: `repeat(${names.length}, 1fr)` }}>{names.map((name, index) => <li key={name} className={index < at ? 'd' : index === at ? `n ${off ? 'off' : you ? 'you' : ''}` : ''} aria-current={index === at ? 'step' : undefined}><i />{name}</li>)}</ol>
    <div className="cap-pbody"><div className="cap-seg" role="group" aria-label="Show">{([['now', live ? 'Now' : 'Summary'], ['diff', count ? `Changes ${count}` : 'Changes'], ['log', 'Log']] as const).map(([id, name]) => <button type="button" key={id} aria-pressed={tab === id} onClick={() => setTab(id)}>{name}</button>)}</div>
      {tab === 'now' ? <><p key={line} className={`cap-nowl${live ? ' in' : ''}`} aria-live="polite">{line}</p>
        {you && options.length > 1 && <div className="cap-box cap-options">{options.map(option => <button type="button" key={option.label} className="cap-jb" disabled={!!busy} onClick={() => { if (settled()) void reply(option.label) }}><span><span>{option.label}</span>{option.detail && <small>{option.detail}</small>}</span></button>)}</div>}
        {job.report && <Report text={job.report} />}<h3>What happened</h3>{events}</>
        : tab === 'log' ? <>{events}{!!detail?.log.length && <><h3>Every action</h3><ul>{[...detail.log].reverse().map((step, index) => <li key={`${step.at}-${index}`}><span>{step.text}</span><time>{age(step.at, now)}</time></li>)}</ul></>}</>
          : detail?.files.length ? detail.files.map(file => <div key={file.name} className="cap-df"><p><span className="cap-el" title={file.name}>{file.name}</span><span>{file.plus > 0 && `+${file.plus}`}{file.minus > 0 && ` −${file.minus}`}</span></p>
            <pre tabIndex={0} aria-label={`Changes in ${file.name}`}><code>{file.lines.map(([kind, text], index) => kind === '@' ? (index > 0 || text) && <span key={index} className="l g">{text || '⋯'}</span> : <span key={index} className={`l${kind === '+' ? ' a' : kind === '-' ? ' r' : ''}`}>{kind === '-' ? '−' : kind}{text || ' '}</span>)}{file.more > 0 && <span className="l g">{file.more} more lines</span>}</code></pre></div>)
            : <p className="cap-none">{detail ? 'No changed files yet.' : 'Reading the changes…'}</p>}</div>
    {/* A phone's page moves when the input loses focus, and the tap would miss its button. So a press here keeps the focus. */}
    <div className="cap-pd" style={part(job)} onMouseDown={event => { if (!(event.target as Element).closest('input')) event.preventDefault() }}>{more}{problem && <p className="cap-problem" role="alert">{problem}</p>}
      {sure ? <div className="cap-sure"><p>Stop this helper for good?</p><small>{count ? 'Its changed files are deleted.' : 'It has no changed files.'}{job.pr ? ` Pull request ${job.pr.number} stays on GitHub.` : ''} You can’t undo this.</small><div className="cap-ctl">
        <button type="button" className="cap-bt kill" disabled={!!busy} onClick={() => { if (settled()) void act('drop', `Stopped for good: ${jobName(job)}.`).then(ok => { if (ok) showJob(null) }) }}>Stop for good</button><button type="button" className="cap-bt" autoFocus onClick={() => setSure(false)}>Keep it</button></div></div>
        : <>{!done && <form className="cap-tell" onSubmit={event => void tell(event)}><input autoComplete="off" aria-label="Tell this helper something" placeholder={you && !['merge', 'ship'].includes(kind ?? '') ? 'Type your answer' : 'Tell this helper something'} value={note} onChange={event => setNote(event.target.value)} />{note && <button aria-label="Send" disabled={!!busy}><ArrowUp size={18} /></button>}</form>}
          <div className="cap-ctl">{main}{!done && <button type="button" className="cap-bt rnd" aria-label="More for this helper" aria-haspopup="menu" aria-expanded={menu} onClick={() => setMenu(!menu)}><Ellipsis aria-hidden="true" /></button>}</div>
          {!done && <p className="cap-hint">{hint}</p>}</>}</div>
  </aside>
}

/** Text that a helper wrote from code it read: no images, so opening it calls no address. */
function Report({ text }: { text: string }) {
  return <div className="cap-report"><ReactMarkdown remarkPlugins={[remarkGfm]} skipHtml disallowedElements={['img']} components={{ a: ({ href, children }) => <a href={href} target="_blank" rel="noopener noreferrer">{children}</a> }}>{text}</ReactMarkdown></div>
}
