import { useEffect, useState } from 'react'
import { ArrowUp, Eraser, SquareTerminal } from 'lucide-react'
import type { InputDraft } from './api'

// Text that sits in the agent's own input box in the terminal, typed there or left by a send that did not finish (B1172).
// The chat composer cannot show it, and Tether refuses new sends while it is there, so this card offers the same
// actions as the terminal. The server checks that the box still holds exactly this text before each key.
export function InputDraftCard({ draft, agent, disabled, onSend, onClear, onOpenTerminal }: {
  draft: InputDraft; agent: string; disabled: boolean
  onSend: () => void; onClear: () => void; onOpenTerminal: () => void
}) {
  // Clear erases text that exists nowhere else: the first tap asks, a second tap within 4 s clears.
  const [confirm, setConfirm] = useState<string | null>(null)
  useEffect(() => {
    if (confirm === null) return
    const timer = window.setTimeout(() => setConfirm(null), 4000)
    return () => window.clearTimeout(timer)
  }, [confirm])
  const confirming = confirm === draft.token
  const clearable = draft.complete && draft.keys
  const actionable = clearable && !draft.command
  const note = !draft.complete ? `Part of this text is hidden in the terminal. Open the terminal to send or clear it.`
    : !draft.keys ? `In ${agent}’s input box in the terminal. Not sent. Open the terminal to send or clear it.`
    : draft.command ? `This is a command in ${agent}’s input box. Open the terminal to run it.`
    : `In ${agent}’s input box in the terminal. Not sent.`
  return <div className="user-message pending-message input-draft" role="group" aria-label={`Text in ${agent}’s input box`}>
    <span className="input-draft-text">{draft.text}</span>
    <small>
      <span className="input-draft-note">{note}</span>
      {actionable && <button type="button" className="failed-action input-draft-send" disabled={disabled} onClick={onSend}><ArrowUp size={13} aria-hidden="true" />Send</button>}
      <button type="button" className="failed-action" onClick={onOpenTerminal}><SquareTerminal size={13} aria-hidden="true" />Open terminal</button>
      {clearable && <button type="button" className={`failed-action${confirming ? ' input-draft-confirm' : ''}`} disabled={disabled}
        aria-label={confirming ? `Clear the text in ${agent}’s input box` : `Clear ${agent}’s input box`}
        onClick={() => { if (confirming) { setConfirm(null); onClear() } else setConfirm(draft.token) }}>
        <Eraser size={13} aria-hidden="true" />{confirming ? 'Clear text?' : 'Clear'}</button>}
    </small>
  </div>
}
