// Framed translucent-scrim overlays for Tether Command Center & Factory Floor.
// Every internal screen (Answer card, Sound Studio, Command History, Handled for you, Legend) renders as a crisp,
// elevated card/sheet over a translucent blurred backdrop so the live Factory Floor remains visible behind it
// instead of blanketing the viewport in an empty void.

import { useCallback, useEffect, useRef, useState } from 'react'
import { AlertTriangle, ArchiveRestore, Check, ExternalLink, MessageSquare, OctagonX, RotateCw, Send, Undo2, Volume2, X } from 'lucide-react'
import type { Api, Approval, Choice, Pane } from './api'
import { errorText } from './api'
import { askAction, splitToday } from './attention'
import type { AutoEntry, AutoLog } from './attention'
import { sendToTab } from './backlogSend'
import { CommandHistory } from './CommandHistory'
import type { FloorTask } from './factoryFloorModel'
import { SOUND_SPEC, playFactoryCue, unlockFactoryAudio } from './factorySound'
import type { AlertLogEntry, CueKind, SoundPrefs } from './factorySound'
import { inboxItems } from './needs'
import { answerError, captureAnswer, sendAnswer } from './useAnswers'
import { answerItem } from './work'
import { fmtDate, fmtTime, useTetherZone } from './zone'

function ModalFrame({
  title,
  kicker,
  tone,
  wide = false,
  onClose,
  children,
}: {
  title: string
  kicker?: React.ReactNode
  tone?: 'blocked' | 'asks'
  wide?: boolean
  onClose: () => void
  children: React.ReactNode
}) {
  const cardRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        event.stopPropagation()
        onClose()
      }
    }
    window.addEventListener('keydown', onKey, { capture: true })
    return () => window.removeEventListener('keydown', onKey, { capture: true })
  }, [onClose])

  useEffect(() => {
    const first = cardRef.current?.querySelector<HTMLElement>('button, textarea, input, [tabindex="0"]')
    first?.focus()
  }, [])

  return <div
    className="ff-scrim"
    role="presentation"
    onMouseDown={e => { if (e.target === e.currentTarget) onClose() }}
  >
    <div
      ref={cardRef}
      className={`ff-sheet${wide ? ' is-wide' : ''}${tone ? ` tone-${tone}` : ''}`}
      role="dialog"
      aria-modal="true"
      aria-label={title}
    >
      <div className="ff-sheet-head">
        <div className="ff-sheet-title-wrap">
          {kicker && <div className="ff-sheet-kicker">{kicker}</div>}
          <h3>{title}</h3>
        </div>
        <button type="button" className="ff-btn quiet sm" onClick={onClose} aria-label="Close overlay">
          <X size={15} aria-hidden="true" /><span>Close</span><kbd>Esc</kbd>
        </button>
      </div>
      <div className="ff-sheet-body">{children}</div>
    </div>
  </div>
}

/* ==================== BOUND ANSWER CARD ==================== */
export function AnswerModal({
  api,
  task,
  onOpenPane,
  onOpenTask,
  onTarget,
  onRefresh,
  onToast,
  onClose,
}: {
  api: Api
  task: FloorTask
  onOpenPane: (pane: Pane) => void
  onOpenTask: (taskId: string) => void
  onTarget: (task: FloorTask) => void
  onRefresh: () => void
  onToast: (msg: string) => void
  onClose: () => void
}) {
  const ask = task.ask
  const [replyText, setReplyText] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')

  if (!ask) return null
  const pane = ask.pane
  const inbox = pane ? inboxItems([pane], {}, undefined)[0] : undefined
  const approval = (pane?.approval as Approval | null) ?? null

  // Build safe, bound choices using Tether's exact verification rules (never auto-approves showWhole/trust prompts).
  const safeChoices: { id: string; label: string; choice?: Choice; workChoice?: string; primary?: boolean }[] = []
  if (ask.workItem && ask.options?.length) {
    ask.options.forEach((opt, i) => safeChoices.push({ id: `work-${i}`, label: `${i + 1}. ${opt}`, workChoice: opt, primary: i === 0 }))
  } else if (inbox?.kind === 'approval' && inbox.yes) {
    safeChoices.push({ id: 'yes', label: `1. ${inbox.yes.text}`, choice: inbox.yes, primary: true })
    if (inbox.no) safeChoices.push({ id: 'no', label: `2. ${inbox.no.text}`, choice: inbox.no })
  } else if (inbox?.kind === 'approval' && inbox.no && approval?.showWhole) {
    // Antigravity/full-card approval: showWhole requires reading the full card before Yes, so offer No + Open tab.
    safeChoices.push({ id: 'no', label: inbox.no.text, choice: inbox.no })
  } else if (inbox?.menu?.length) {
    inbox.menu.forEach((opt, i) => safeChoices.push({ id: `menu-${opt.id}`, label: `${opt.id}. ${opt.text}`, choice: opt, primary: i === 0 }))
  }

  const canReplyFreeText = Boolean(
    ask.workItem || (pane && pane.writable && !approval && pane.state !== 'Approval' && pane.state !== 'Question'),
  )
  const needsFullTab = Boolean(
    pane && !safeChoices.length && !canReplyFreeText,
  )

  const handleChoice = async (opt: (typeof safeChoices)[number]) => {
    setBusy(true)
    setErr('')
    try {
      if (opt.workChoice && ask.workItem) {
        await answerItem(api, ask.workItem, { choice: opt.workChoice })
      } else if (opt.choice && inbox) {
        await sendAnswer(api, inbox, opt.choice, captureAnswer(inbox))
      }
      onRefresh()
      onToast(`Sent answer to ${task.ref ?? task.id}.`)
      onClose()
    } catch (error) {
      setErr(answerError(error))
    } finally {
      setBusy(false)
    }
  }

  const handleSendText = async () => {
    const clean = replyText.trim()
    if (!clean) return
    setBusy(true)
    setErr('')
    try {
      if (ask.workItem) {
        await answerItem(api, ask.workItem, { text: clean })
      } else if (pane) {
        await sendToTab(api, pane, clean)
      }
      onRefresh()
      onToast(`Sent reply to ${task.ref ?? task.id}.`)
      onClose()
    } catch (error) {
      setErr(errorText(error))
    } finally {
      setBusy(false)
    }
  }

  const handleAskAction = async (action: 'handled' | 'later') => {
    if (!pane || !ask.paneAsk) return
    setBusy(true)
    setErr('')
    try {
      await askAction(api, pane, action, ask.paneAsk)
      onRefresh()
      onToast(action === 'handled' ? `${task.ref ?? task.id} marked handled.` : `${task.ref ?? task.id} moved to Later.`)
      onClose()
    } catch (error) {
      setErr(errorText(error))
    } finally {
      setBusy(false)
    }
  }

  const kicker = <span className={`ff-ans-kicker is-${ask.kind}`}>
    {ask.kind === 'blocked' ? <OctagonX size={14} aria-hidden="true" /> : <MessageSquare size={14} aria-hidden="true" />}
    <span>{ask.kind === 'blocked' ? 'Blocked on permission' : 'Asks you'} · {task.ref ?? task.id} · {task.projectName}</span>
  </span>

  return <ModalFrame title={task.title} kicker={kicker} tone={ask.kind} onClose={onClose}>
    <div className="ff-bound-pill">
      <span>Bound target:</span>
      <code>{pane ? `pane ${pane.id}${pane.thread ? ` · thread ${pane.thread.slice(0, 12)}` : ''}` : `work item ${task.id}`}</code>
    </div>

    <p className="ff-ans-question">{ask.text}</p>
    {approval?.showWhole && approval.text && <pre className="ff-ans-code">{approval.text}</pre>}

    {err && <p className="ff-err" role="alert">{err}</p>}

    {safeChoices.length > 0 && <div className="ff-ans-opts">
      {safeChoices.map(opt => <button
        key={opt.id}
        type="button"
        disabled={busy}
        className={`ff-ans-opt${opt.primary ? ' is-primary' : ''}`}
        onClick={() => void handleChoice(opt)}
      >
        {opt.label}
      </button>)}
    </div>}

    {canReplyFreeText && <form className="ff-ans-form" onSubmit={e => { e.preventDefault(); void handleSendText() }}>
      <label className="visually-hidden" htmlFor="ff-ans-reply">Reply to {task.id}</label>
      <textarea
        id="ff-ans-reply"
        rows={3}
        disabled={busy}
        value={replyText}
        placeholder="Type your reply… (Cmd/Ctrl+Enter to send)"
        onChange={e => setReplyText(e.target.value)}
        onKeyDown={e => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); void handleSendText() } }}
      />
      <div className="ff-ans-form-row">
        <span className="ff-muted">Sends directly to the bound conversation thread.</span>
        <button type="submit" className="ff-btn primary" disabled={busy || !replyText.trim()}>
          <Send size={14} aria-hidden="true" />{busy ? 'Sending…' : 'Send reply'}
        </button>
      </div>
    </form>}

    {needsFullTab && <p className="ff-ans-note">
      This prompt must be inspected directly in its tab before confirming.
    </p>}

    <div className="ff-ans-foot">
      {pane && <button type="button" className={needsFullTab ? 'ff-btn primary sm' : 'ff-btn sm'} disabled={busy} onClick={() => { onClose(); onOpenPane(pane) }}>
        <ExternalLink size={14} aria-hidden="true" />Open tab
      </button>}
      {pane && ask.paneAsk && <>
        <button type="button" className="ff-btn quiet sm" disabled={busy} onClick={() => void handleAskAction('handled')}>Handled</button>
        <button type="button" className="ff-btn quiet sm" disabled={busy} onClick={() => void handleAskAction('later')}>Later</button>
      </>}
      {pane && <button type="button" className="ff-btn quiet sm" disabled={busy} onClick={() => { onClose(); onTarget(task) }}>Reply in bar</button>}
      <button type="button" className="ff-btn quiet sm" disabled={busy} onClick={() => { onClose(); onOpenTask(task.id) }}>Open task</button>
    </div>
  </ModalFrame>
}

/* ==================== SOUND & ALERTS STUDIO ==================== */
function CueIcon({ kind }: { kind: CueKind }) {
  if (kind === 'blocked') return <OctagonX size={16} aria-hidden="true" />
  if (kind === 'asks') return <MessageSquare size={16} aria-hidden="true" />
  if (kind === 'done' || kind === 'deploy') return <Check size={16} aria-hidden="true" />
  return <AlertTriangle size={16} aria-hidden="true" />
}

export function SoundStudioModal({
  prefs,
  log,
  onChangePrefs,
  onTestCue,
  onOpenTask,
  onClose,
}: {
  prefs: SoundPrefs
  log: AlertLogEntry[]
  onChangePrefs: (next: SoundPrefs) => void
  onTestCue: (kind: CueKind) => void
  onOpenTask: (taskId: string) => void
  onClose: () => void
}) {
  const [firing, setFiring] = useState<CueKind | null>(null)
  useTetherZone()

  const toggleMaster = () => {
    unlockFactoryAudio()
    const next = { ...prefs, master: !prefs.master }
    onChangePrefs(next)
    if (next.master) playFactoryCue('asks', next, { force: true })
  }

  const fireTest = (kind: CueKind) => {
    unlockFactoryAudio()
    setFiring(kind)
    setTimeout(() => setFiring(cur => cur === kind ? null : cur), 650)
    onTestCue(kind)
  }

  return <ModalFrame title="Sound & alerts" wide onClose={onClose}>
    <div className="ff-snd-top">
      <div className="ff-sw-row">
        <button
          type="button"
          role="switch"
          className="ff-switch"
          aria-checked={prefs.master}
          aria-label="Sound alerts master switch"
          onClick={toggleMaster}
        />
        <span>Sound alerts are <b>{prefs.master ? 'on' : 'off'}</b></span>
      </div>

      <label className="ff-vol-ctrl">
        <Volume2 size={15} aria-hidden="true" />
        <span>Volume</span>
        <input
          type="range"
          min={10}
          max={100}
          value={prefs.volume}
          aria-label="Alert volume"
          onChange={e => onChangePrefs({ ...prefs, volume: Number(e.target.value) })}
        />
        <span className="ff-mono">{prefs.volume}%</span>
      </label>

      <div className="ff-sw-row">
        <button
          type="button"
          role="switch"
          className="ff-switch"
          aria-checked={prefs.quietDuringLive}
          aria-label="Mute alerts while Friday Live mode is open"
          onClick={() => onChangePrefs({ ...prefs, quietDuringLive: !prefs.quietDuringLive })}
        />
        <span>Quiet during Friday</span>
      </div>
    </div>

    <p className="ff-muted">Each event uses a distinct WebAudio tone paired with its status badge and a header ripple. Burst updates coalesce within 600 ms.</p>

    <div className="ff-snd-list">
      {SOUND_SPEC.map(ev => <div key={ev.id} className={`ff-snd-row${firing === ev.id ? ' is-firing' : ''}`}>
        <span className={`ff-snd-badge is-${ev.id}`}><CueIcon kind={ev.id} /></span>
        <div className="ff-snd-info">
          <b>{ev.name}</b>
          <span>{ev.sig}</span>
        </div>
        <button type="button" className="ff-btn quiet sm" data-test-sound={ev.id} onClick={() => fireTest(ev.id)}>Test</button>
        <button
          type="button"
          role="switch"
          className="ff-switch"
          aria-checked={prefs.events[ev.id]}
          aria-label={`${ev.name} sound`}
          onClick={() => onChangePrefs({ ...prefs, events: { ...prefs.events, [ev.id]: !prefs.events[ev.id] } })}
        />
      </div>)}
    </div>

    <div className="ff-snd-hist-head">
      <h4>Recent visual &amp; audio cues</h4>
    </div>
    {log.length ? <ul className="ff-log-list">
      {log.slice(0, 15).map(entry => <li key={entry.id} className="ff-log-row">
        <span className="ff-mono ff-log-t">{fmtTime(entry.at, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })}</span>
        <span className={`ff-snd-badge sm is-${entry.kind}`}><CueIcon kind={entry.kind} /></span>
        <span className="ff-log-msg">{entry.text}</span>
        {entry.taskId && <button type="button" className="ff-link-id" onClick={() => { onClose(); onOpenTask(entry.taskId!) }}>{entry.taskId}</button>}
      </li>)}
    </ul> : <p className="ff-muted">Live blocked prompts, asks, completions, and deploys will appear here.</p>}
  </ModalFrame>
}

/* ==================== COMMAND HISTORY (MOUNTS REAL B515 COMPONENT) ==================== */
export function HistoryModal({ api, onClose }: { api: Api; onClose: () => void }) {
  return <ModalFrame title="Command history" wide onClose={onClose}>
    <div className="ff-mounted-history">
      <CommandHistory api={api} />
    </div>
  </ModalFrame>
}

/* ==================== HANDLED FOR YOU (REAL B335 ATTENTION LOG + UNDO) ==================== */
export function HandledModal({
  api,
  laterTasks,
  onOpenPane,
  onRefresh,
  onToast,
  onClose,
}: {
  api: Api
  laterTasks: FloorTask[]
  onOpenPane: (pane: Pane) => void
  onRefresh: () => void
  onToast: (msg: string) => void
  onClose: () => void
}) {
  const [log, setLog] = useState<AutoLog | null>(null)
  const [error, setError] = useState('')
  const [busyId, setBusyId] = useState('')
  useTetherZone()

  const load = useCallback((signal?: AbortSignal) => {
    return api<AutoLog>('attention/log', undefined, signal).then(
      res => { setError(''); setLog(res) },
      err => { if ((err as Error).name !== 'AbortError') setError(errorText(err)) },
    )
  }, [api])

  useEffect(() => {
    const ctrl = new AbortController()
    void load(ctrl.signal)
    return () => ctrl.abort()
  }, [load])

  const undoEntry = async (entry: AutoEntry) => {
    if (!entry.undo || busyId) return
    setBusyId(entry.id)
    try {
      await api('attention/back', entry.undo)
      onToast('Restored ask back to the queue.')
      onRefresh()
      await load()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusyId('')
    }
  }

  const backFromLater = async (task: FloorTask) => {
    const ask = task.laterAsk
    if (!ask?.pane || !ask.paneAsk || busyId) return
    setBusyId(task.id)
    try {
      await askAction(api, ask.pane, 'back', ask.paneAsk)
      onToast(`${task.ref ?? task.id} returned to the queue.`)
      onRefresh()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusyId('')
    }
  }

  const split = log ? splitToday(log.entries, log.today_start) : { today: [], older: [] }
  const fmtEntryTime = (at: number, isToday: boolean) => isToday
    ? fmtTime(at * 1000, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
    : `${fmtDate(at * 1000, { day: 'numeric', month: 'short' })} ${fmtTime(at * 1000, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })}`

  return <ModalFrame title="Handled for you" wide onClose={onClose}>
    <p className="ff-muted">Routine attention items Tether moved quietly (B335). Undo puts any eligible ask straight back in the queue.</p>

    <section className="ff-handled-sec">
      <h4>Later ({laterTasks.length})</h4>
      {laterTasks.length ? <ul className="ff-log-list">
        {laterTasks.map(task => <li key={task.id} className="ff-log-row">
          <span className="ff-mono">{task.ref ?? task.id}</span>
          <span className="ff-log-msg"><b>{task.title}</b> — {task.laterAsk?.text}</span>
          {task.laterAsk?.pane && <button type="button" className="ff-btn quiet sm" onClick={() => { onClose(); onOpenPane(task.laterAsk!.pane!) }}>Open</button>}
          <button type="button" className="ff-btn sm" disabled={busyId === task.id} onClick={() => void backFromLater(task)}>
            <ArchiveRestore size={13} aria-hidden="true" />Back
          </button>
        </li>)}
      </ul> : <p className="ff-muted">Nothing in Later.</p>}
    </section>

    <section className="ff-handled-sec">
      <h4>Today ({log ? log.handled_today : '…'})</h4>
      {error && <div className="ff-err-row" role="alert">
        <span>{error}</span>
        <button type="button" className="ff-btn quiet sm" onClick={() => void load()}><RotateCw size={13} aria-hidden="true" />Retry</button>
      </div>}
      {!log && !error && <p className="ff-muted" role="status">Loading automation log…</p>}
      {log && (split.today.length ? <ul className="ff-log-list">
        {split.today.map(entry => <li key={entry.id} className="ff-log-row">
          <span className="ff-mono ff-log-t">{fmtEntryTime(entry.at, true)}</span>
          <span className="ff-log-msg">{entry.summary}</span>
          {entry.undo ? <button type="button" className="ff-btn quiet sm" disabled={busyId === entry.id} onClick={() => void undoEntry(entry)}>
            <Undo2 size={13} aria-hidden="true" />{busyId === entry.id ? 'Undoing…' : 'Undo'}
          </button> : entry.undone ? <span className="ff-chip">Undone</span> : null}
        </li>)}
      </ul> : <p className="ff-muted">Nothing was handled automatically today.</p>)}
    </section>

    {split.older.length > 0 && <section className="ff-handled-sec">
      <h4>Last 7 days</h4>
      <ul className="ff-log-list">
        {split.older.slice(0, 20).map(entry => <li key={entry.id} className="ff-log-row">
          <span className="ff-mono ff-log-t">{fmtEntryTime(entry.at, false)}</span>
          <span className="ff-log-msg">{entry.summary}</span>
          {entry.undo ? <button type="button" className="ff-btn quiet sm" disabled={busyId === entry.id} onClick={() => void undoEntry(entry)}>
            <Undo2 size={13} aria-hidden="true" />Undo
          </button> : entry.undone ? <span className="ff-chip">Undone</span> : null}
        </li>)}
      </ul>
    </section>}
  </ModalFrame>
}

/* ==================== LEGEND & SHORTCUTS ==================== */
export function LegendModal({ onClose }: { onClose: () => void }) {
  return <ModalFrame title="Legend & shortcuts" onClose={onClose}>
    <p className="ff-muted">Floor enters full-bleed night-shift dark; Queue, Goals, and Task follow Tether’s Dark/Light theme.</p>
    <div className="ff-legend-grid">
      <div className="ff-lg"><span className="ff-sw is-busy" /><span><b>Hot ingot</b><small>Tab actively working right now.</small></span></div>
      <div className="ff-lg"><span className="ff-sw is-warm" /><span><b>Warm ingot</b><small>Idle now, moved in the last 15 min.</small></span></div>
      <div className="ff-lg"><span className="ff-sw is-asks" /><span><b>Cyan beam</b><small>Tab asks you (Needs you: yes).</small></span></div>
      <div className="ff-lg"><span className="ff-sw is-blocked" /><span><b>Red dashed</b><small>Blocked on a permission prompt.</small></span></div>
      <div className="ff-lg"><i className="ff-drone worker busy" /><span><b>● Worker / Parent</b><small>Amber busy, steel idle.</small></span></div>
      <div className="ff-lg"><i className="ff-drone reviewer idle" /><span><b>○ Reviewer</b><small>Linked code reviewer tab.</small></span></div>
      <div className="ff-lg"><i className="ff-drone advisor idle" /><span><b>▲ Advisor</b><small>Advisory helper tab.</small></span></div>
      <div className="ff-lg"><i className="ff-drone asleep" /><span><b>◌ Asleep (B577)</b><small>Sleeping tab; wake inside Task view.</small></span></div>
    </div>
    <p className="ff-muted">
      Keys: <kbd>Cmd/Ctrl+K</kbd> command bar · <kbd>Arrows</kbd> move across ingots · <kbd>+</kbd>/<kbd>-</kbd> zoom · <kbd>/</kbd> focus command bar · <kbd>Esc</kbd> close overlay or zoom out.
    </p>
  </ModalFrame>
}
