import { closePlanChanged, closeTask, loadClosePlan, TaskCloseChoices } from './TaskClose'
import type { ClosePlan } from './TaskClose'
import { useEffect, useRef, useState } from 'react'
import { FolderInput, Moon, Trash2, X } from 'lucide-react'
import type { Api, Pane } from './api'
import { errorText } from './api'
import { useActionsDialog } from './Sheets'
import { Loading } from './Skeleton'
import type { MainModel } from './prefs'
import { NewGroup, TabGroupPicker } from './Groups'
import { needsYou, paneTitle, shownIndex } from './Sidebar'
import type { Session } from './Sidebar'
import { closeTabs } from './tabSelection'
import { checkSleep, freedLabel, localSleepVeto, sleepTab } from './sleep'
import type { SleepCheck } from './sleep'
import { count, useWords } from './words'
import './TabSelectionBar.css'

const nameOf = (pane: Pane) => [paneTitle(pane), shownIndex(pane)].filter(Boolean).join(' ')

/**
 * The bar for several chosen tabs (strip or sidebar): Group and Close, each with its own question first.
 * Close asks once for all the tabs, then closes them one by one with the single close route, so each close keeps
 * the stale-chat check. A tab that fails stays chosen, with its error.
 */
export function TabSelectionBar({ api, panes, sessions, ids, threads, choosing, mainModel, drafts, onKeep, onClear, onDone }: {
  api: Api
  /** The page's drafts: Sleep refuses a tab with unsent text before the page saves it. */
  drafts?: Record<string, { text: string }>
  /** Every live tab, also archived ones: a session ends when all its tabs close. */
  panes: Pane[]
  sessions: Session[]
  ids: string[]
  /** The chat each tab held when it was chosen: the close names it, so a tab that changed chat is refused. */
  threads?: Record<string, string | null>
  choosing: boolean
  mainModel?: MainModel
  /** Keep only these tabs chosen (the ones that failed to close). */
  onKeep: (ids: string[]) => void
  onClear: () => void
  onDone: () => void
}) {
  const words = useWords()
  const [ask, setAsk] = useState<'close' | 'group' | 'sleep' | null>(null)
  const [notice, setNotice] = useState('')
  const bar = useRef<HTMLDivElement>(null)
  const chosen = ids.flatMap(id => panes.find(pane => pane.id === id) ?? [])
  const homes = new Set(chosen.map(pane => pane.tmux_session))
  const home = homes.size === 1 ? sessions.find(session => session.id === [...homes][0]) : undefined
  // Esc clears the choice, unless a dialog is open or the key is for a text field.
  useEffect(() => {
    const keys = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || document.querySelector('dialog[open]')) return
      const target = event.target as HTMLElement | null
      if (target?.closest('input, textarea, select, [contenteditable="true"]')) return
      event.preventDefault(); onClear()
    }
    document.addEventListener('keydown', keys)
    return () => document.removeEventListener('keydown', keys)
  }, [onClear])
  useEffect(() => { if (!notice) return; const timer = setTimeout(() => setNotice(''), 6000); return () => clearTimeout(timer) }, [notice])
  // A toolbar: Left and Right move between its buttons (WAI-ARIA toolbar pattern); Tab still reaches each one.
  const arrows = (event: React.KeyboardEvent) => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight' && event.key !== 'Home' && event.key !== 'End') return
    const buttons = [...bar.current?.querySelectorAll<HTMLButtonElement>('button') ?? []]
    const at = buttons.indexOf(document.activeElement as HTMLButtonElement)
    if (at < 0) return
    event.preventDefault()
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1 : (at + (event.key === 'ArrowRight' ? 1 : -1) + buttons.length) % buttons.length
    buttons[next].focus()
  }
  const status = chosen.length ? `${count(words, chosen.length)} selected` : `Tap ${words.panes} to select them`
  const groupHint = `Stacks hold the ${words.panes} of one session. Choose ${words.panes} from one session.`
  return <>
    <div className="tab-select-bar" role="toolbar" aria-label={`Selected ${words.panes}`} ref={bar} onKeyDown={arrows}>
      <span className="tab-select-count" role="status">{status}</span>
      <button type="button" className="secondary" aria-disabled={chosen.length < 1 || !home} title={home ? `Move to a stack` : groupHint}
        onClick={() => { if (!chosen.length) return; if (!home) setNotice(groupHint); else setAsk('group') }}><FolderInput size={16} aria-hidden="true" /><span className="tab-select-label">Group…</span></button>
      <button type="button" className="secondary" aria-disabled={chosen.length < 1} title="End the agents to free memory. The tabs stay; Wake brings each one back." onClick={() => { if (chosen.length) setAsk('sleep') }}><Moon size={16} aria-hidden="true" /><span className="tab-select-label">Sleep…</span></button>
      <button type="button" className="secondary danger-text" aria-disabled={chosen.length < 1} onClick={() => { if (chosen.length) setAsk('close') }}><Trash2 size={16} aria-hidden="true" /><span className="tab-select-label">Close…</span></button>
      <button type="button" className="icon-button tab-select-done" aria-label={choosing ? 'Done selecting' : 'Clear selection'} title={choosing ? 'Done (Esc)' : 'Clear (Esc)'} onClick={onClear}><X size={18} aria-hidden="true" /></button>
      {notice && <p className="tab-select-notice" role="alert">{notice}</p>}
    </div>
    {ask === 'close' && <CloseTabs api={api} chosen={chosen} threads={threads} panes={panes} sessions={sessions} onClose={() => setAsk(null)}
      onDone={failed => { setAsk(null); onDone(); if (failed.length) onKeep(failed); else onClear() }} />}
    {ask === 'sleep' && <SleepTabs api={api} chosen={chosen} threads={threads} drafts={drafts} onClose={() => setAsk(null)}
      onDone={failed => { setAsk(null); onDone(); if (failed.length) onKeep(failed); else onClear() }} />}
    {ask === 'group' && home && <GroupTabs api={api} session={home} chosen={chosen} mainModel={mainModel} onClose={() => setAsk(null)} onDone={() => { setAsk(null); onDone(); onClear() }} />}
  </>
}

function CloseTabs({ api, chosen: now, threads, panes, sessions, onClose, onDone }: { api: Api; chosen: Pane[]; threads?: Record<string, string | null>; panes: Pane[]; sessions: Session[]; onClose: () => void; onDone: (failed: string[]) => void }) {
  const words = useWords()
  // The tabs the question names. A refresh while it is open does not change what Close closes.
  const [chosen] = useState(now)
  const [remainingRoots, setRemainingRoots] = useState(() => now.filter(task => !task.task && panes.some(child => child.task === task.id)))
  const [roots] = useState(remainingRoots)
  const cancel = useRef<HTMLButtonElement>(null)
  const [planNotice, setPlanNotice] = useState('')
  const [plans, setPlans] = useState<ClosePlan[]>([])
  const [planError, setPlanError] = useState('')
  const [attempt, setAttempt] = useState(0)
  const [checked, setChecked] = useState<string[]>([])
  const waitingForPlans = plans.length !== remainingRoots.length
  useEffect(() => {
    if (!remainingRoots.length) return
    const controller = new AbortController()
    Promise.all(remainingRoots.map(pane => loadClosePlan(api, pane.id, controller.signal))).then(
      result => { if (!controller.signal.aborted) setPlans(result) },
      failure => { if (!controller.signal.aborted) setPlanError(errorText(failure)) },
    )
    return () => controller.abort()
  }, [api, remainingRoots, attempt])
  const [pending, setPending] = useState(false)
  const [failed, setFailed] = useState<{ pane: Pane; error: string }[]>([])
  const dialog = useActionsDialog(undefined, () => { if (!pending) { if (failed.length) onDone(failed.map(item => item.pane.id)); else onClose() } })
  const rootIds = new Set(roots.map(pane => pane.id))
  const individual = chosen.filter(pane => !rootIds.has(pane.id) && (!pane.task || !rootIds.has(pane.task)))
  const busy = [...individual, ...remainingRoots].filter(pane => pane.state === 'Working' || needsYou(pane.state))
  const chosenIds = new Set(chosen.map(pane => pane.id))
  // A session whose every tab is chosen ends with them, as the last tab's close ends its session.
  const ending = roots.length ? [] : [...new Set(chosen.map(pane => pane.tmux_session))].filter(id => panes.every(pane => pane.tmux_session !== id || chosenIds.has(pane.id)))
    .map(id => sessions.find(session => session.id === id)?.name ?? id)
  async function close() {
    setPending(true)
    setPlanNotice('')
    const taskFailures: typeof failed = []
    const closed = new Set<string>()
    for (const pane of remainingRoots) {
      const plan = plans.find(item => item.task.pane === pane.id)
      if (!plan) continue
      const thread = threads && pane.id in threads ? threads[pane.id] : pane.thread
      try {
        await closeTask(api, { id: pane.id, thread }, plan, checked)
        closed.add(pane.id)
      } catch (failure) {
        if (closePlanChanged(failure) && !taskFailures.length) {
          setRemainingRoots(remainingRoots.filter(root => !closed.has(root.id)))
          setPlans([])
          setChecked([])
          setPlanNotice(errorText(failure))
          setAttempt(attempt + 1)
          setPending(false)
          return
        }
        taskFailures.push({ pane, error: errorText(failure) })
      }
    }
    const result = await closeTabs(api, individual, threads)
    const failures = [...taskFailures, ...result.failed]
    setPending(false)
    if (failures.length) setFailed(failures)
    else onDone([])
  }
  useEffect(() => { if (planNotice && !pending) cancel.current?.focus() }, [planNotice, pending])
  const n = count(words, remainingRoots.length + individual.length)
  return <dialog {...dialog} aria-labelledby="close-tabs-title">
    <div className="sheet-heading"><h2 id="close-tabs-title">Close {n}?</h2><button type="button" className="icon-button" aria-label="Cancel" disabled={pending} onClick={failed.length ? () => onDone(failed.map(item => item.pane.id)) : onClose}><X /></button></div>
    {failed.length
      ? <div className="confirm-box" role="alert">
          <p><strong>{count(words, failed.length)} did not close.</strong> {!roots.length && chosen.length - failed.length > 0 && `The other ${count(words, chosen.length - failed.length)} closed. `}They stay selected.</p>
          <ul className="tab-select-list">{failed.map(item => <li key={item.pane.id}><strong>{nameOf(item.pane)}</strong>: {item.error}</li>)}</ul>
          <div className="sheet-buttons"><button type="button" className="primary" onClick={() => onDone(failed.map(item => item.pane.id))}>OK</button></div>
        </div>
      : <div className="confirm-box" role="alertdialog" aria-labelledby="close-tabs-title" aria-describedby="close-tabs-what">
          <div id="close-tabs-what">
            <ul className="tab-select-list">{[...remainingRoots, ...individual].map(pane => <li key={pane.id}>{nameOf(pane)}{(pane.state === 'Working' || needsYou(pane.state)) && <small> · {pane.state === 'Working' ? 'working' : 'needs you'}</small>}</li>)}</ul>
            <p>{busy.length > 0 && `${count(words, busy.length)} still ${busy.length === 1 ? 'runs' : 'run'}; closing stops ${busy.length === 1 ? 'it' : 'them'}. `}
              {ending.length > 0 && `This also ends ${ending.length === 1 ? 'the session' : 'the sessions'} ${ending.join(', ')}. `}
              {individual.length > 0 && 'Individual tab closes cannot be undone.'}</p>
            {planNotice && <p className="error" role="alert">{planNotice}</p>}
            {waitingForPlans && !planError && <p role="status">Loading helpers…</p>}
            {planError && <><p className="error" role="alert">{planError}</p><button type="button" className="secondary" onClick={() => { setPlanError(''); setAttempt(attempt + 1) }}>Try again</button></>}
            {plans.map(plan => <section key={plan.task.pane} className="task-close-confirm">
              <h3>{plan.task.name}</h3><TaskCloseChoices plan={plan} pending={pending} checked={checked} setChecked={setChecked} />
            </section>)}
          </div>
          <div className="sheet-buttons"><button ref={cancel} type="button" className="secondary" disabled={pending} onClick={onClose}>Cancel</button><button type="button" className="danger" disabled={pending || waitingForPlans} onClick={() => void close()}>{pending ? 'Closing…' : `Close ${n}`}</button></div>
        </div>}
  </dialog>
}

function GroupTabs({ api, session, chosen, mainModel, onClose, onDone }: { api: Api; session: Session; chosen: Pane[]; mainModel?: MainModel; onClose: () => void; onDone: () => void }) {
  const words = useWords()
  const [making, setMaking] = useState(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const dialog = useActionsDialog(undefined, () => { if (!pending) onClose() })
  async function run(action: () => Promise<string | undefined>) {
    setPending(true); setError('')
    try { await action(); onDone() } catch (failure) { setError(errorText(failure)) } finally { setPending(false) }
  }
  return <dialog {...dialog} aria-labelledby="group-tabs-title">
    <div className="sheet-heading"><h2 id="group-tabs-title">Move {count(words, chosen.length)} to a stack</h2><button type="button" className="icon-button" aria-label="Cancel" disabled={pending} onClick={onClose}><X /></button></div>
    <p className="sheet-sub">{session.name}</p>
    {making
      ? <NewGroup api={api} session={session} panes={chosen} mainModel={mainModel} onClose={() => setMaking(false)} onDone={onDone} />
      : <TabGroupPicker api={api} session={session} panes={chosen} pending={pending} run={run} onNew={() => setMaking(true)} onBack={onClose} />}
    {error && <p className="error" role="alert">{error}</p>}
  </dialog>
}

/**
 * Put several tabs to sleep (sleep.ts). The server checks each tab first and says why a tab cannot sleep: it works,
 * waits on you, runs background jobs, or is part of a review. Only the tabs that pass sleep; the rest stay as they are.
 * Sleep ends no work and keeps each chat, so it asks once and needs no undo: Wake brings a tab back.
 */
function SleepTabs({ api, chosen: now, threads, drafts, onClose, onDone }: { api: Api; chosen: Pane[]; threads?: Record<string, string | null>; drafts?: Record<string, { text: string }>; onClose: () => void; onDone: (failed: string[]) => void }) {
  const words = useWords()
  const [chosen] = useState(now)
  const awake = chosen.filter(pane => !pane.sleeping)
  const already = chosen.length - awake.length
  const identity = (pane: Pane) => ({ id: pane.id, agent: pane.agent, thread: threads && pane.id in threads ? threads[pane.id] : pane.thread })
  // Shells, tabs without a chat and tabs with a draft on this page stay awake without a server check.
  const [local] = useState(() => new Map(awake.flatMap(pane => { const veto = localSleepVeto(identity(pane), drafts); return veto ? [[pane.id, veto] as const] : [] })))
  const asked = awake.filter(pane => !local.has(pane.id))
  const [checks, setChecks] = useState<SleepCheck[] | null>(() => asked.length ? null : [])
  const [checkError, setCheckError] = useState('')
  const [attempt, setAttempt] = useState(0)
  const [pending, setPending] = useState(false)
  const [progress, setProgress] = useState(0)
  const [result, setResult] = useState<{ freed: number; slept: number; failed: { pane: Pane; error: string }[]; warnings: { pane: Pane; text: string }[] } | null>(null)
  useEffect(() => {
    let live = true
    if (!asked.length) return
    checkSleep(api, asked.map(identity)).then(found => { if (live) setChecks(found) }, failure => { if (live) setCheckError(errorText(failure)) })
    return () => { live = false }
    // The list is fixed when the dialog opens; Try again runs the check once more.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, attempt])
  const ok = new Set(checks?.filter(item => item.ok).map(item => item.pane) ?? [])
  const ready = asked.filter(pane => ok.has(pane.id))
  const refused = awake.flatMap(pane => { const veto = local.get(pane.id); if (veto) return [{ pane, reason: veto }]; const check = checks?.find(item => item.pane === pane.id); return check && !check.ok ? [{ pane, reason: check.reasons[0] ?? 'It cannot sleep now.' }] : [] })
  const close = () => { if (pending) return; if (result) onDone([...result.failed.map(item => item.pane.id), ...refused.map(item => item.pane.id)]); else onClose() }
  const dialog = useActionsDialog(undefined, close)
  async function sleepAll() {
    setPending(true)
    let freed = 0, slept = 0
    const failed: { pane: Pane; error: string }[] = [], warnings: { pane: Pane; text: string }[] = []
    for (const [index, pane] of ready.entries()) {
      setProgress(index + 1)
      try {
        const done = await sleepTab(api, identity(pane))
        freed += done.freed_mb; slept += 1
        if (done.warning) warnings.push({ pane, text: done.warning })
      } catch (failure) { failed.push({ pane, error: errorText(failure) }) }
    }
    setPending(false)
    setResult({ freed, slept, failed, warnings })
  }
  const n = count(words, ready.length)
  return <dialog {...dialog} aria-labelledby="sleep-tabs-title">
    <div className="sheet-heading"><h2 id="sleep-tabs-title">{result ? 'Sleep finished' : `Sleep ${count(words, awake.length)}?`}</h2><button type="button" className="icon-button" aria-label={result ? 'Close' : 'Cancel'} disabled={pending} onClick={close}><X /></button></div>
    {result
      ? <div className="confirm-box" role="status">
          <p><strong>{result.slept ? `${count(words, result.slept)} asleep. About ${freedLabel(result.freed)} freed.` : `No ${words.pane} went to sleep.`}</strong></p>
          {result.warnings.length > 0 && <><p>Check {result.warnings.length === 1 ? 'this' : 'these'} {result.warnings.length === 1 ? words.pane : words.panes}:</p>
            <ul className="tab-select-list">{result.warnings.map(item => <li key={item.pane.id}><strong>{nameOf(item.pane)}</strong>: {item.text}</li>)}</ul></>}
          {(result.failed.length > 0 || refused.length > 0) && <><p>{count(words, result.failed.length + refused.length)} {result.failed.length + refused.length === 1 ? 'stays awake and stays' : 'stay awake and stay'} selected:</p>
            <ul className="tab-select-list">{[...result.failed.map(item => ({ pane: item.pane, reason: item.error })), ...refused].map(item => <li key={item.pane.id}><strong>{nameOf(item.pane)}</strong>: {item.reason}</li>)}</ul></>}
          <div className="sheet-buttons"><button type="button" className="primary" onClick={close}>OK</button></div>
        </div>
      : <div className="confirm-box" aria-describedby="sleep-tabs-what">
          <div id="sleep-tabs-what">
            <p>Sleep ends each agent and frees its memory. The {words.panes} and their chats stay. Open a {words.pane} and send a message, or choose Wake, to start its agent again.</p>
            {already > 0 && <p className="hint">{count(words, already)} already {already === 1 ? 'sleeps' : 'sleep'}.</p>}
            {!checks && !checkError && <Loading label={`Checking ${count(words, asked.length)}…`} />}
            {checkError && <><p className="error" role="alert">{checkError}</p><button type="button" className="secondary" onClick={() => { setCheckError(''); setAttempt(attempt + 1) }}>Try again</button></>}
            {checks && ready.length > 0 && <><h3 className="tab-select-heading">Can sleep</h3><ul className="tab-select-list">{ready.map(pane => <li key={pane.id}>{nameOf(pane)}</li>)}</ul></>}
            {checks && refused.length > 0 && <><h3 className="tab-select-heading">Stay awake</h3><ul className="tab-select-list">{refused.map(item => <li key={item.pane.id}>{nameOf(item.pane)}<small> · {item.reason}</small></li>)}</ul></>}
            {pending && <p role="status">Putting {progress} of {ready.length} to sleep…</p>}
          </div>
          <div className="sheet-buttons"><button type="button" className="secondary" disabled={pending} onClick={onClose}>Cancel</button><button type="button" className="primary" disabled={pending || !ready.length} onClick={() => void sleepAll()}>{pending ? 'Sleeping…' : ready.length ? `Sleep ${n}` : `No ${words.pane} can sleep`}</button></div>
        </div>}
  </dialog>
}
