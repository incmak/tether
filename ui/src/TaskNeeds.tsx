import { Fragment, useId, useRef, useState } from 'react'
import { ArrowUp, ArrowUpRight } from 'lucide-react'
import { OptionPreview } from './ChoiceExtras'
import { Spinner } from './Skeleton'
import { ASK_NO_LONGER_WAITING, BRIDGE_UPDATE_TEXT, askAnswerError, bridgeOf, bridgePromptText, errorText, postAskAnswer } from './api'
import type { Api, Approval, Pane } from './api'
import { paneTitle } from './Sidebar'
import { needsMak } from './helperTabs'
import { taskIdentity } from './taskTree'

export function TaskNeeds({ api, task, children, onOpen, onUpdate }: {
  api: Api; task: Pane; children: Pane[]; onOpen: (pane: Pane) => void; onUpdate: () => void
}) {
  const waiting = children.filter(needsMak).sort((a, b) => (b.ask?.since ?? b.since ?? 0) - (a.ask?.since ?? a.since ?? 0))
  if (!waiting.length) return null
  return <div className="task-answers">{waiting.map(child =>
    <TaskAnswer key={taskIdentity(child)} api={api} task={task} child={child} onOpen={() => onOpen(child)} onUpdate={onUpdate} />
  )}</div>
}

function TaskAnswer({ api, task, child, onOpen, onUpdate }: {
  api: Api; task: Pane; child: Pane; onOpen: () => void; onUpdate: () => void
}) {
  const id = useId()
  const [draft, setDraft] = useState<{ text: string; prompt?: string }>({ text: '' })
  const [busy, setBusy] = useState(false)
  const [sent, setSent] = useState<string | null>(null)
  const [failure, setFailure] = useState<{ prompt: string; message: string } | null>(null)
  const writing = useRef(false)
  const nativeRequest = useRef<{ key: string; id: string } | null>(null)
  const name = paneTitle(child)
  const bridge = bridgeOf(child.attention)
  const bridgeMismatch = child.attention?.bridgeMismatch
  const approval = bridge ? null : child.approval as Approval | null
  // The Codex folder trust card has no quick answers: open the helper to read the folder (B1170).
  const menu = !bridge && child.attention?.reason === 'menu' && child.answer_digest && !child.attention.trust ? child.attention : null
  const native = bridge?.kind === 'ask' && bridge.questions.length === 1 && !bridge.questions[0].multiSelect ? bridge.questions[0] : undefined
  const choicePrompt = child.state === 'Approval' && approval?.actionable && approval.id ? approval : menu
  const options = (choicePrompt?.options ?? []).filter(option => !option.free && (option.kind ? option.kind !== 'chat' : option.text !== 'Chat about this'))
  const question = bridge ? bridgePromptText(bridge) : approval?.text || menu?.question || child.ask?.next || child.needs?.text || child.attention?.question || 'Open the helper to review its request.'
  const promptId = bridge?.id ?? approval?.text_id ?? approval?.id ?? child.answer_digest
  const prompt = promptId ? JSON.stringify([child.id, child.thread, promptId, bridge?.nonce]) : undefined
  if (sent && sent !== prompt) setSent(null)
  const answered = !!prompt && sent === prompt
  const draftPrompt = native ? JSON.stringify([bridge?.id, bridge?.nonce, native.question]) : child.answer_digest
  const staleDraft = !!draft.text.trim() && draft.prompt !== draftPrompt
  const canType = !!native || (!bridge && !bridgeMismatch && !!child.answer_digest && (!menu || !!menu.options?.some(option => option.free)))
  const error = failure?.prompt === prompt ? failure?.message : undefined
  const disabled = !child.writable || !child.thread || busy || answered || error === ASK_NO_LONGER_WAITING
  const answerLabel = `Answer ${name}`
  async function send(answer: { text: string } | { choice: number } | { nativeChoice: string }) {
    if (disabled || writing.current || !prompt || !child.thread || (bridge && !native)) return
    writing.current = true
    setBusy(true)
    setFailure(null)
    try {
      if (bridge && native && ('text' in answer || 'nativeChoice' in answer)) {
        const value = 'text' in answer ? answer.text : answer.nativeChoice
        const key = JSON.stringify([bridge.id, bridge.nonce, native.question, value])
        if (nativeRequest.current?.key !== key) {
          nativeRequest.current = { key, id: crypto.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}` }
        }
        await postAskAnswer(api, child.id, child.thread, bridge,
          { choice: 'answer', answers: { [native.question]: value } }, nativeRequest.current.id)
      } else if ('choice' in answer && approval && choicePrompt === approval) {
        await api('approval', { session: child.id, thread: child.thread, holdEpoch: child.holdEpoch, approval: approval.id, choice: answer.choice })
      } else {
        await api('task-tree/answer', { pane: child.id, thread: child.thread, holdEpoch: child.holdEpoch, digest: child.answer_digest, ...answer })
      }
      setSent(prompt)
      setDraft({ text: '' })
      onUpdate()
    } catch (error) {
      const message = bridge ? askAnswerError(error) : errorText(error)
      setFailure({ prompt, message })
      if (message !== ASK_NO_LONGER_WAITING) onUpdate()
    } finally {
      writing.current = false
      setBusy(false)
    }
  }
  return <section className="task-answer" aria-label={`${name} needs you`}>
    <div className="task-answer-head">
      <span className="choice-mark" aria-hidden="true" />
      <span className="task-answer-who"><strong>{name}</strong> needs you</span>
      <button type="button" className="task-answer-open" aria-label={`Open ${name}`} onClick={onOpen}>Open<ArrowUpRight size={14} aria-hidden="true" /></button>
    </div>
    <p className="task-question" role={bridgeMismatch ? 'status' : undefined}>{bridgeMismatch ? BRIDGE_UPDATE_TEXT : question}</p>
    {native && <p className="task-question">{native.question}</p>}
    {!bridgeMismatch && (canType || !!draft.text) && <form className="task-answer-field" onSubmit={event => {
      event.preventDefault()
      if (!canType || disabled || !draft.text.trim()) return
      if (staleDraft) setDraft({ ...draft, prompt: draftPrompt })
      else void send({ text: draft.text.trim() })
    }}>
      <input value={draft.text} onChange={event => setDraft({ text: event.target.value, prompt: draft.text.trim() ? draft.prompt : draftPrompt })}
        aria-label={answerLabel} aria-describedby={[(!bridge || native) && `${id}-destination`, staleDraft && `${id}-changed`].filter(Boolean).join(' ') || undefined}
        placeholder="Your answer…" maxLength={native ? 2000 : 20000} disabled={disabled || !canType} />
      <button type="submit" className="task-answer-send" disabled={disabled || !canType || !draft.text.trim()} aria-label={`Send to ${name}`} title={`Send to ${name}`}>{busy ? <Spinner size={14} /> : <ArrowUp size={16} aria-hidden="true" />}</button>
    </form>}
    <div id={`${id}-changed`} className="task-draft-change" aria-live="polite">{!bridgeMismatch && staleDraft && 'The question changed. Check your answer, then send it again.'}</div>
    {(!!native?.options.length || options.length > 0) && <div className="task-answer-actions">
      {native?.options.map((option, index) => <Fragment key={option.label}>
        <button type="button" className={index ? 'secondary' : 'primary'} disabled={disabled}
          aria-describedby={`${id}-destination`} onClick={() => void send({ nativeChoice: option.label })}>{option.label}</button>
        <OptionPreview text={option.preview} label={option.label} />
      </Fragment>)}
      {options.map((option, index) => <button type="button" key={option.id} className={index ? 'secondary' : 'primary'} disabled={disabled}
        aria-describedby={`${id}-destination`} onClick={() => void send({ choice: option.id })}>{option.text}</button>)}
    </div>}
    {!bridgeMismatch && (!bridge || native) && <p id={`${id}-destination`} className="task-destination">Your answer goes to this helper, not to {paneTitle(task)}.</p>}
    {answered && <p role="status">Sent to {name}.</p>}
    {error && <p className="error" role="alert">{error}</p>}
  </section>
}
