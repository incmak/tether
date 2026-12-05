import { useRef, useState } from 'react'
import { errorText } from './api'
import { resolveFailed, waitsForPickOrigin } from './outbox'
import type { Entry } from './outbox'
import './OutboxFeedback.css'

export function OutboxFeedback({ entry, change, discardOnly, focusOnDiscard }: {
  entry: Entry; change?: boolean; discardOnly?: boolean; focusOnDiscard?: () => void
}) {
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const status = useRef<HTMLParagraphElement>(null)
  const failed = entry.state === 'failed'
  const discarding = entry.state === 'discarding'
  const foreignPick = waitsForPickOrigin(entry)
  const waiting = entry.state === 'pending' && foreignPick
  const message = discarding ? 'Discarding…'
    : failed ? entry.discardOnly ? entry.error : `Not sent: ${entry.error}`
    : waiting ? 'Waiting for the tab where you added it. Open that tab, or discard this and add it again.'
    : change ? 'Change not sent yet' : 'Not sent yet'
  const send = async (retry: boolean) => {
    if (!retry && !window.confirm(`Discard the saved change for “${entry.label}”?`)) return
    setBusy(true)
    setError('')
    if (retry) status.current?.focus()
    else if (focusOnDiscard) focusOnDiscard()
    else status.current?.closest('dialog')?.querySelector<HTMLElement>('.sheet-heading button')?.focus()
    try { await resolveFailed(entry.op, retry) } catch (error) { setError(errorText(error)) } finally { setBusy(false) }
  }
  return <>
    <p className="outbox-status" ref={status} tabIndex={-1} role="status">
      {message}
      {entry.state === 'pending' && !waiting && entry.error === 'Sign in to send' && <> · {entry.error}</>}
    </p>
    {(failed || waiting) && <div className="outbox-actions">
      {failed && !foreignPick && !discardOnly && !entry.expiredTime && !entry.discardOnly && <button type="button" className="secondary sm" aria-label={`Try again: ${entry.label}`} disabled={busy} onClick={() => void send(true)}>Try again</button>}
      <button type="button" className="secondary sm danger-text" aria-label={`Discard: ${entry.label}`} disabled={busy} onClick={() => void send(false)}>Discard</button>
    </div>}
    {error && <p className="error" role="alert">{error}</p>}
  </>
}
