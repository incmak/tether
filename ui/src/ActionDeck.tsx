// The action deck: the asks that wait on you, one card at a time. Each card shows a compact situational context pack,
// the question, and the right bound answer control (inline approval, menu, single-question AskBridge, reply box, or
// Open tab for prompts that must be read whole in the terminal).
import { useEffect, useRef, useState } from 'react'
import { AlertTriangle, ArrowRight, Check, CircleAlert, ExternalLink, ListChecks, Send, X } from 'lucide-react'
import type { Api, Approval, AskBridge, Choice, Pane } from './api'
import { askAnswerError, bridgeOf, errorText, postAskAnswer } from './api'
import { beginAnswerPress, clearAnswerPress, takeAnswerPress } from './answerPress'
import { askAction, useNow } from './attention'
import type { Waiting } from './attention'
import { sendToTab } from './backlogSend'
import { CHECKING } from './delivery'
import { withApproval } from './approval'
import { useLife, useModal } from './hooks'
import { age, inboxItems } from './needs'
import { chatTitle } from './Sidebar'
import type { Session } from './Sidebar'
import type { ReviewEntry } from './Attention'
import { answerError, captureAnswer, sendAnswer } from './useAnswers'
import type { CapturedAnswer } from './useAnswers'
import { batchGroups, contextPackOf, fetchTriageContext } from './triageContext'
import type { BatchGroup, ContextPack, FrozenBatchTarget, TriageContextItem } from './triageContext'
import './ActionDeck.css'

const KIND: Record<string, string> = { reply: 'Asks you', approval: 'Needs approval', plan: 'Plan to approve', question: 'Asks a question', alert: 'Security alert' }

// A card's identity: its pane and its ask. Handled ends this card only; a later card of the same tab still shows.
const cardKey = (item: Waiting) => `${item.pane.id} ${item.state ? 'state' : item.ask.since}`

/** Urgent asks first, then oldest first. */
export const deckOrder = (items: Waiting[]) => [...items].sort((a, b) => Number(!!b.ask.urgent) - Number(!!a.ask.urgent) || a.ask.since - b.ask.since)

export function ActionDeck({ api, items, sessions, review, onOpen, onClose, onUpdate }: { api: Api; items: Waiting[]; sessions: Session[]; review?: ReviewEntry; onOpen: (pane: Pane) => void; onClose: () => void; onUpdate: () => void }) {
  const modal = useModal(true, onClose)
  const opener = useRef(document.activeElement instanceof HTMLElement ? document.activeElement : null)
  useEffect(() => () => {
    const target = opener.current
    // After the dialog leaves, give focus back to its opener if it still exists and nothing else took focus.
    requestAnimationFrame(() => { if (target?.isConnected && (!document.activeElement || document.activeElement === document.body)) target.focus() })
  }, [])
  const now = useNow()
  // The deck keeps the order it opened with, so a card does not jump while you type. New asks join at the end.
  const [first] = useState(() => deckOrder(items).map(item => item.pane.id))
  const [done, setDone] = useState<string[]>([])
  const [index, setIndex] = useState(0)
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')
  const [contextMap, setContextMap] = useState<Record<string, TriageContextItem>>({})
  const life = useLife()
  const queue = [...first, ...deckOrder(items).map(item => item.pane.id).filter(id => !first.includes(id))]
  const live = queue.map(id => items.find(item => item.pane.id === id)).filter((item): item is Waiting => !!item && !done.includes(cardKey(item)))
  const identityKey = JSON.stringify(
    live
      .map(i => [i.pane.id, i.pane.thread ?? null, i.pane.holdEpoch ?? null, (i.pane.approval as Approval | null)?.id ?? null] as const)
      .sort((a, b) => a[0].localeCompare(b[0])),
  )

  useEffect(() => {
    const tuples = JSON.parse(identityKey) as [string, string | null, string | null, string | null][]
    if (!tuples.length) return
    const controller = new AbortController()
    const expected = new Map<string, { thread: string | null; holdEpoch: string | null; approvalId: string | null }>()
    for (const [id, thread, holdEpoch, approvalId] of tuples) {
      if (id) expected.set(id, { thread, holdEpoch, approvalId })
    }
    const ids = [...expected.keys()]
    void fetchTriageContext(api, ids, controller.signal).then(map => {
      if (controller.signal.aborted) return
      setContextMap(prev => {
        const next: Record<string, TriageContextItem> = { ...prev }
        let changed = false
        for (const [id, exp] of expected.entries()) {
          const entry = map[id]
          const matches = entry
            && (entry.approval_id ?? null) === exp.approvalId
            && (entry.thread ?? null) === exp.thread
            && (entry.hold_epoch ?? null) === exp.holdEpoch
          if (matches) {
            next[id] = entry
            changed = true
          } else if (id in next) {
            delete next[id]
            changed = true
          }
        }
        return changed ? next : prev
      })
    })
    return () => controller.abort()
  }, [api, identityKey])

  const matchedContextMap: Record<string, TriageContextItem> = {}
  for (const item of live) {
    const entry = contextMap[item.pane.id]
    if (!entry) continue
    const itemApprovalId = (item.pane.approval as Approval | null)?.id ?? null
    if ((entry.approval_id ?? null) !== itemApprovalId) continue
    if ((entry.thread ?? null) !== (item.pane.thread ?? null)) continue
    if ((entry.hold_epoch ?? null) !== (item.pane.holdEpoch ?? null)) continue
    matchedContextMap[item.pane.id] = entry
  }

  const at = Math.min(index, Math.max(0, live.length - 1))
  const card = live[at]
  const batches = batchGroups(live, matchedContextMap)

  if (!card) {
    return <dialog {...modal} className="sheet action-deck" aria-labelledby="deck-title">
      <div className="sheet-heading deck-head"><h2 id="deck-title">Waiting on you</h2><button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X size={18} /></button></div>
      <div className="deck-empty" role="status"><Check size={22} aria-hidden="true" /><p>{status || 'Nothing waits on you.'}</p>
        {review && <p className="deck-hint">Lessons are ready to review: {review.label}.</p>}</div>
      <div className="deck-actions">
        {review && <button type="button" className="secondary" onClick={() => { onClose(); review.onOpen() }}><ListChecks size={15} aria-hidden="true" />Review lessons</button>}
        <button type="button" className="primary" onClick={onClose}>Done</button></div>
    </dialog>
  }

  const { pane, ask } = card
  const session = sessions.find(item => item.id === pane.tmux_session)
  const name = chatTitle(pane, session)
  const pack = contextPackOf(pane, sessions, matchedContextMap[pane.id])
  const inbox = inboxItems([pane], {}, undefined)[0]
  const approval = pane.approval as Approval | null
  const bridge = bridgeOf(pane.attention)
  const singleAskBridge = bridge?.kind === 'ask' && bridge.questions.length === 1 && !bridge.questions[0].multiSelect ? bridge : undefined
  const showWholeApproval = pane.state === 'Approval' && Boolean(approval?.showWhole)
  const hasInlineApproval = pane.state === 'Approval' && Boolean(inbox?.kind === 'approval' && (inbox.yes || inbox.no))
  const hasInlineMenu = Boolean(!hasInlineApproval && inbox?.menu?.length)

  const next = () => { setStatus(''); setIndex(at + 1 < live.length ? at + 1 : 0) }
  async function run(work: () => Promise<unknown>, result: string, doneKeys: string[] = [cardKey(card)]) {
    setBusy(true); setStatus('')
    try {
      const said = await work()
      setStatus(typeof said === 'string' ? said : result)
      onUpdate()
      setDone(current => [...current, ...doneKeys])
    } catch (error) {
      setStatus(errorText(error))
    } finally {
      setBusy(false)
    }
  }

  const send = (text: string, remember: boolean) => void run(async () => {
    // Closing the deck ends the delivery check, so nothing below runs later behind a closed deck.
    await sendToTab(api, pane, text, { onChecking: () => setStatus(CHECKING), signal: life() })
    setStatus('')
    if (!remember) return
    // The reply went out, so the card is done even when the save fails; say so instead of offering a resend.
    try { await withApproval(api, 'autonomy/decisions', 'decision-save', { pane: pane.id, question: ask.next || '', answer: text }) }
    catch (error) { return `Sent to ${name}. Tether did not save the answer: ${errorText(error)}` }
  }, remember ? `Sent to ${name}. Saved for this project.` : `Sent to ${name}.`)

  const handled = () => void run(() => askAction(api, pane, 'handled', ask), `${name}: handled.`)

  const sendInlineChoice = async (choice: Choice, captured: CapturedAnswer) => {
    setBusy(true); setStatus('')
    try {
      await sendAnswer(api, inbox, choice, captured)
      setStatus(`Sent "${choice.text}" to ${name}.`)
      onUpdate()
      setDone(current => [...current, cardKey(card)])
    } catch (error) {
      setStatus(answerError(error))
      onUpdate()
    } finally {
      setBusy(false)
    }
  }

  const sendAskBridgeAnswer = async (targetBridge: AskBridge & { kind: 'ask' }, label: string) => {
    const q = targetBridge.questions[0]
    if (!q) return
    setBusy(true); setStatus('')
    try {
      await postAskAnswer(api, pane.id, pane.thread ?? null, targetBridge, {
        choice: 'submit',
        answers: { [q.question]: label },
      })
      setStatus(`Answered ${name}.`)
      onUpdate()
      setDone(current => [...current, cardKey(card)])
    } catch (error) {
      setStatus(askAnswerError(error))
      onUpdate()
    } finally {
      setBusy(false)
    }
  }

  const runBatch = async (group: BatchGroup, action: 'approve' | 'deny', pressedTargets?: FrozenBatchTarget[]) => {
    // Freeze target identities before any request is sent (B1709).
    const frozenTargets: FrozenBatchTarget[] = (pressedTargets ?? group.targets).map(t => Object.freeze({ ...t }))
    const verbPast = action === 'approve' ? 'approved' : 'denied'
    setBusy(true)
    setStatus('')
    let succeeded = 0
    const failures: string[] = []
    let skipped = 0
    const completedKeys: string[] = []
    for (const target of frozenTargets) {
      const choice = action === 'approve' ? target.yesChoice : target.noChoice
      if (!choice) {
        skipped += 1
        continue
      }
      try {
        await api('approval', {
          session: target.paneId,
          thread: target.thread,
          holdEpoch: target.holdEpoch,
          approval: target.approvalId,
          choice: choice.id,
        })
        succeeded += 1
        const matchingItem = live.find(item => item.pane.id === target.paneId)
        if (matchingItem) completedKeys.push(cardKey(matchingItem))
      } catch (error) {
        failures.push(`${target.paneId}: ${answerError(error)}`)
      }
    }
    const parts: string[] = []
    if (succeeded > 0) parts.push(`${succeeded} ${verbPast}`)
    if (failures.length > 0) parts.push(`${failures.length} failed (${failures.join('; ')})`)
    if (skipped > 0) parts.push(`${skipped} skipped (no ${action} option)`)
    setStatus(parts.join(' · ') || 'No approvals sent.')
    if (completedKeys.length > 0) {
      setDone(current => [...current, ...completedKeys])
    }
    onUpdate()
    setBusy(false)
  }

  return <dialog {...modal} className={ask.urgent ? 'sheet action-deck urgent' : 'sheet action-deck'} aria-labelledby="deck-title">
    <div className="sheet-heading deck-head">
      <h2 id="deck-title">Waiting on you <span className="deck-count">{at + 1} of {live.length}</span></h2>
      <button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X size={18} /></button>
    </div>

    {batches.map(group => <BatchBar key={group.key} group={group} busy={busy} onBatch={(action, targets) => void runBatch(group, action, targets)} />)}

    <article className="deck-card" aria-live="polite">
      <ContextPackBar pack={pack} />
      <p className="deck-meta">
        {ask.urgent && <span className="deck-urgent"><CircleAlert size={14} aria-hidden="true" />Urgent</span>}
        <span>{KIND[ask.kind] ?? 'Waits on you'}</span>{ask.since > 0 && <><span aria-hidden="true">·</span><span>waited {age(ask.since, now)}</span></>}
      </p>
      <h3 className="deck-tab">{name}</h3>
      <p className="deck-question">{ask.next || (card.state ? `${pane.state === 'Approval' ? 'A permission prompt' : 'A prompt'} waits in this tab. Open the tab to answer it.` : 'Open the tab to see what it needs.')}</p>
      {pane.not_checked?.trim() && <p className="deck-nc"><b>Not checked:</b> {pane.not_checked}</p>}
      {showWholeApproval && approval?.text && <pre className="deck-code">{approval.text}</pre>}

      {hasInlineApproval && inbox && <div className="deck-choices" role="group" aria-label="Approval actions">
        {inbox.yes && !showWholeApproval && <BoundChoiceButton
          identity={`deck:${pane.id}:yes:${approval?.id ?? ''}`}
          label={inbox.yes.text}
          choice={inbox.yes}
          inbox={inbox}
          primary
          disabled={busy}
          onAnswer={sendInlineChoice}
        />}
        {inbox.no && <BoundChoiceButton
          identity={`deck:${pane.id}:no:${approval?.id ?? ''}`}
          label={inbox.no.text}
          choice={inbox.no}
          inbox={inbox}
          primary={false}
          disabled={busy}
          onAnswer={sendInlineChoice}
        />}
      </div>}

      {hasInlineMenu && inbox?.menu && <div className="deck-choices" role="group" aria-label="Answer options">
        {inbox.menu.map((opt, idx) => <BoundChoiceButton
          key={opt.id}
          identity={`deck:${pane.id}:menu:${pane.attention?.menu_verified ?? ''}:${opt.id}`}
          label={`${opt.id}. ${opt.text}`}
          choice={opt}
          inbox={inbox}
          primary={idx === 0}
          disabled={busy}
          onAnswer={sendInlineChoice}
        />)}
      </div>}

      {!hasInlineApproval && !hasInlineMenu && singleAskBridge && (
        <AskBridgeBox
          key={`${pane.id}:${singleAskBridge.id}:${singleAskBridge.nonce}`}
          name={name}
          bridge={singleAskBridge}
          busy={busy}
          onAnswer={label => void sendAskBridgeAnswer(singleAskBridge, label)}
        />
      )}

      {!hasInlineApproval && !hasInlineMenu && !singleAskBridge && (ask.kind === 'reply' && !card.state
        ? <ReplyBox key={`${pane.id} ${ask.since}`} name={name} busy={busy} onSend={send} />
        : !card.state && <p className="deck-hint">{ask.kind === 'alert' ? 'Open the tab to check it, or mark Handled once you have reviewed it.' : 'This prompt waits in the tab. Open the tab to answer it.'}</p>)}
    </article>
    {status && <p className="deck-status" role="status">{status}</p>}
    <div className="deck-actions">
      <button type="button" className={card.state && !hasInlineApproval && !hasInlineMenu && !singleAskBridge ? 'primary' : 'secondary'} disabled={busy} onClick={() => { onClose(); onOpen(pane) }}><ExternalLink size={15} aria-hidden="true" />Open tab</button>
      {/* A wait by state only has no ask to mark: it ends when the prompt in the tab is answered. */}
      {!card.state && <button type="button" className="secondary" disabled={busy} onClick={handled}><Check size={15} aria-hidden="true" />Handled</button>}
      <button type="button" className="secondary" disabled={busy || live.length < 2} onClick={next}>Skip<ArrowRight size={15} aria-hidden="true" /></button>
    </div>
  </dialog>
}

function ContextPackBar({ pack }: { pack: ContextPack }) {
  const peerCount = pack.collision?.peers.length ?? 0
  return <div className="deck-context" role="group" aria-label="Situational context">
    <div className="deck-context-line">
      <span className="deck-lineage">{pack.mission} <span aria-hidden="true">›</span> {pack.slice}</span>
      {pack.branch && <code className="deck-branch">{pack.branch}</code>}
    </div>
    <div className="deck-context-tags">
      <span className={`deck-blast is-${pack.blastRadius}`}>{pack.blastLabel}</span>
      {pack.diffStat && <code className="deck-diff">{pack.diffStat}</code>}
      {pack.collision && <span className={`deck-collision is-${pack.collision.severity}`}>
        <AlertTriangle size={12} aria-hidden="true" />
        {peerCount} {peerCount === 1 ? 'peer' : 'peers'} · {pack.collision.file_count} {pack.collision.file_count === 1 ? 'file' : 'files'} in {pack.collision.repo}
      </span>}
    </div>
  </div>
}

function BatchBar({ group, busy, onBatch }: { group: BatchGroup; busy: boolean; onBatch: (action: 'approve' | 'deny', targets: FrozenBatchTarget[]) => void }) {
  const canDenyAll = group.targets.every(t => Boolean(t.noChoice))
  const identity = `batch:${JSON.stringify([group.key, group.targets.map(t => [t.paneId, t.thread, t.holdEpoch ?? '', t.approvalId]).sort()])}`
  const freezeTargets = () => group.targets.map(t => Object.freeze({ ...t }))
  const handleBatchClick = (action: 'approve' | 'deny') => {
    const taken = takeAnswerPress<FrozenBatchTarget[]>(identity)
    if (!taken.ok) return
    onBatch(action, taken.payload ?? freezeTargets())
  }
  return <section className="deck-batch" aria-label={`${group.targets.length} identical approvals in ${group.repo}`}>
    <div className="deck-batch-head">
      <strong>{group.targets.length} identical approvals in {group.repo}</strong>
      <span className="deck-batch-label">{group.label}</span>
    </div>
    {group.fullText && <code className="deck-batch-text">{group.fullText}</code>}
    <ul className="deck-batch-list">
      {group.targets.map(t => <li key={`${t.paneId}:${t.approvalId}`}>
        <span>{t.name}</span>
        {t.worktree && <span className="deck-batch-wt"> · {t.worktree}</span>}
      </li>)}
    </ul>
    <div className="deck-batch-actions">
      <button
        type="button"
        className="primary"
        disabled={busy}
        onPointerDown={event => beginAnswerPress(event.currentTarget, identity, freezeTargets())}
        onKeyDown={event => {
          if ((event.key === ' ' || event.key === 'Enter') && !event.repeat) beginAnswerPress(event.currentTarget, identity, freezeTargets())
        }}
        onPointerCancel={event => clearAnswerPress(event.currentTarget)}
        onClick={() => handleBatchClick('approve')}
      >Approve all {group.targets.length}</button>
      {canDenyAll && <button
        type="button"
        className="secondary"
        disabled={busy}
        onPointerDown={event => beginAnswerPress(event.currentTarget, identity, freezeTargets())}
        onKeyDown={event => {
          if ((event.key === ' ' || event.key === 'Enter') && !event.repeat) beginAnswerPress(event.currentTarget, identity, freezeTargets())
        }}
        onPointerCancel={event => clearAnswerPress(event.currentTarget)}
        onClick={() => handleBatchClick('deny')}
      >Deny all {group.targets.length}</button>}
    </div>
  </section>
}

function BoundChoiceButton({
  identity,
  label,
  choice,
  inbox,
  primary,
  disabled,
  onAnswer,
}: {
  identity: string
  label: string
  choice: Choice
  inbox: ReturnType<typeof inboxItems>[number]
  primary: boolean
  disabled: boolean
  onAnswer: (choice: Choice, captured: CapturedAnswer) => void
}) {
  const captured = captureAnswer(inbox)
  return <button
    type="button"
    className={primary ? 'primary' : 'secondary'}
    disabled={disabled}
    onPointerDown={event => beginAnswerPress(event.currentTarget, identity, captured)}
    onKeyDown={event => {
      if ((event.key === ' ' || event.key === 'Enter') && !event.repeat) beginAnswerPress(event.currentTarget, identity, captured)
    }}
    onPointerCancel={event => clearAnswerPress(event.currentTarget)}
    onClick={() => {
      const taken = takeAnswerPress<CapturedAnswer>(identity)
      if (!taken.ok) return
      void onAnswer(choice, taken.payload ?? captured)
    }}
  >{label}</button>
}

function AskBridgeBox({
  name,
  bridge,
  busy,
  onAnswer,
}: {
  name: string
  bridge: AskBridge & { kind: 'ask' }
  busy: boolean
  onAnswer: (label: string) => void
}) {
  const [custom, setCustom] = useState('')
  const q = bridge.questions[0]
  if (!q) return null
  const submitCustom = () => {
    const clean = custom.trim()
    if (clean) onAnswer(clean)
  }
  return <div className="deck-bridge">
    {q.header && <p className="deck-bridge-header">{q.header}</p>}
    {q.question && <p className="deck-bridge-q">{q.question}</p>}
    {q.options.length > 0 && <div className="deck-choices" role="group" aria-label={q.question || 'Options'}>
      {q.options.map((opt, idx) => <button
        key={opt.label}
        type="button"
        className={idx === 0 ? 'primary' : 'secondary'}
        disabled={busy}
        title={opt.description || undefined}
        onClick={() => onAnswer(opt.label)}
      >{opt.label}</button>)}
    </div>}
    <form className="deck-bridge-custom" onSubmit={event => { event.preventDefault(); submitCustom() }}>
      <label htmlFor="deck-bridge-input" className="visually-hidden">Custom answer for {name}</label>
      <input
        id="deck-bridge-input"
        type="text"
        value={custom}
        disabled={busy}
        placeholder="Or type another answer"
        onChange={event => setCustom(event.target.value)}
      />
      <button type="submit" className="secondary" disabled={busy || !custom.trim()}>Send</button>
    </form>
  </div>
}

/** The answer box. Keyed by the ask, so each card starts empty. Ctrl/Cmd+Enter sends. */
function ReplyBox({ name, busy, onSend }: { name: string; busy: boolean; onSend: (text: string, remember: boolean) => void }) {
  const [text, setText] = useState('')
  const [remember, setRemember] = useState(false)
  const box = useRef<HTMLTextAreaElement>(null)
  // The dialog's showModal() runs after this mounts and moves focus to the first button; take it back a frame later.
  useEffect(() => { const frame = requestAnimationFrame(() => box.current?.focus()); return () => cancelAnimationFrame(frame) }, [])
  const send = () => { if (text.trim()) onSend(text.trim(), remember) }
  return <form className="deck-reply" onSubmit={event => { event.preventDefault(); send() }}>
    <label htmlFor="deck-text" className="visually-hidden">Your answer to {name}</label>
    <textarea ref={box} id="deck-text" rows={3} value={text} disabled={busy} placeholder="Your answer"
      onChange={event => setText(event.target.value)}
      onKeyDown={event => { if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) { event.preventDefault(); send() } }} />
    <div className="deck-reply-row">
      <label className="deck-remember"><input type="checkbox" checked={remember} disabled={busy} onChange={event => setRemember(event.target.checked)} />Remember for this project</label>
      <button type="submit" className="primary" disabled={busy || !text.trim()}><Send size={15} aria-hidden="true" />Send</button>
    </div>
  </form>
}

/** Opens the deck by itself once for each urgent ask it has not shown yet, also on page load. */
/** held: a full-screen view (the Factory view) is open; new urgent asks wait and open the deck when it closes. */
export function useUrgentDeck(items: Waiting[], enabled: boolean, held = false) {
  const [open, setOpen] = useState(false)
  const [seen, setSeen] = useState<string[]>([])
  const fresh = items.filter(item => item.ask.urgent).map(item => `${item.pane.id} ${item.ask.since}`).filter(key => !seen.includes(key))
  if (fresh.length && !held) { // adjust state while rendering (React's pattern for state derived from props)
    setSeen([...seen, ...fresh])
    if (enabled) setOpen(true)
  }
  return [open, setOpen] as const
}
