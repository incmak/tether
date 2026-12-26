import { useEffect, useId, useRef, useState } from 'react'
import { errorText } from './api'
import './PathBar.css'

/** The path as text. Enter opens it, Escape goes back to the crumbs. onOpen throws when the path does not open. */
export function PathBar({ start, onOpen, onClose }: { start: string; onOpen: (text: string, signal: AbortSignal) => Promise<void>; onClose: (refocus: boolean) => void }) {
  const id = useId()
  const input = useRef<HTMLInputElement>(null)
  const request = useRef<AbortController | null>(null)
  const [text, setText] = useState(start)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    const node = input.current!
    node.focus()
    // A key that opened the bar starts a new path. Any other way in selects the old one, ready to replace.
    if (node.value.length > 1) node.select(); else node.setSelectionRange(1, 1)
    return () => request.current?.abort()
  }, [])
  const submit = async () => {
    if (!text.trim()) { onClose(true); return }
    request.current?.abort()
    const controller = request.current = new AbortController()
    setBusy(true); setError('')
    try { await onOpen(text, controller.signal) }
    catch (failure) { if (!controller.signal.aborted) { setError(errorText(failure)); input.current?.focus() } }
    finally { if (request.current === controller) setBusy(false) }
  }
  return <form className="fx-path-form" onSubmit={event => { event.preventDefault(); void submit() }}>
    <input ref={input} type="text" value={text} aria-label="File or folder path" placeholder="~/folder or a file path" spellCheck={false} autoComplete="off" autoCapitalize="off" autoCorrect="off" enterKeyHint="go"
      aria-invalid={error ? true : undefined} aria-describedby={error ? id : undefined} aria-busy={busy || undefined}
      onChange={event => { setText(event.target.value); setError('') }}
      onKeyDown={event => { if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); onClose(true) } }}
      onBlur={() => { if (!busy && text === start) onClose(false) }} />
    {error && <p id={id} className="fx-path-error" role="alert">{error}</p>}
  </form>
}
