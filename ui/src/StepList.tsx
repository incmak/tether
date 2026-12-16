import { Check, Circle, CircleDot, LoaderCircle, Minus, X } from 'lucide-react'
import type { ChatStep, ChatStepStatus } from './api'

const STATUS_LABEL: Record<ChatStepStatus, string> = {
  done: 'Done',
  in_progress: 'In progress',
  pending: 'Pending',
  skipped: 'Skipped',
  failed: 'Failed',
}

function StepIcon({ status, live }: { status: ChatStepStatus; live: boolean }) {
  if (status === 'done') return <Check size={14} className="step-icon done" aria-hidden="true" />
  if (status === 'in_progress') {
    return live
      ? <LoaderCircle size={14} className="step-icon active spin" aria-hidden="true" />
      : <CircleDot size={14} className="step-icon active" aria-hidden="true" />
  }
  if (status === 'skipped') return <Minus size={14} className="step-icon skipped" aria-hidden="true" />
  if (status === 'failed') return <X size={14} className="step-icon failed" aria-hidden="true" />
  return <Circle size={14} className="step-icon pending" aria-hidden="true" />
}

/** Antigravity's latest `update_steps` checklist, rendered inside StatusStack with Tether's card tokens. */
export function StepList({ steps, live }: { steps: ChatStep[]; live: boolean }) {
  return <ol className="chat-steps" aria-label="Steps">
    {steps.map((step, index) => <li key={`${index}:${step.title}`} className={`chat-step ${step.status}`}>
      <StepIcon status={step.status} live={live} />
      <span className="visually-hidden">{STATUS_LABEL[step.status]}: </span>
      <span className="chat-step-title">{step.title}</span>
    </li>)}
  </ol>
}

// eslint-disable-next-line react-refresh/only-export-components -- Paired status-stack adapter for Chat.
export function stepListItems(steps: ChatStep[] | undefined, live: boolean, { stale = false, phone = false }: { stale?: boolean; phone?: boolean } = {}) {
  const list = steps ?? []
  const done = list.filter(step => step.status === 'done').length
  const skipped = list.filter(step => step.status === 'skipped').length
  const hasOpen = list.some(step => step.status === 'in_progress' || step.status === 'pending')
  const active = !stale ? list.find(step => step.status === 'in_progress') : undefined
  const base = skipped ? `${done}/${list.length} · ${skipped} skipped` : `${done}/${list.length} steps`
  const label = active ? `${base} · ${active.title}` : base
  return [{
    id: 'steps',
    label,
    active: list.length > 0,
    autoOpen: hasOpen && live && !stale && !phone,
    content: <StepList steps={list} live={live && !stale} />,
  }]
}
