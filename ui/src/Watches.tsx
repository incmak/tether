import { useEffect, useState } from 'react'
import { Trash2 } from 'lucide-react'
import { errorText } from './api'
import type { Api } from './api'
import { agoLabel } from './tasks'
import './Watches.css'

// Agents add watches with `tether watch add`. The browser can only turn them on or off, or remove them.
export interface Watch {
  id: string
  name: string
  cmd: string
  cwd: string
  pane: string
  agent: string
  enabled: boolean
  state: 'running' | 'backoff' | 'parked' | 'off' | 'failed'
  last_event_at: number | null
  last_wake_at: number | null
  delivered: number
  written: number
  last_error: string
  outcome_id?: string | null
}

const STATE_TEXT: Record<Watch['state'], string> = {
  running: 'Running',
  backoff: 'Starting',
  parked: 'Its tab is closed. Events are kept.',
  off: 'Off',
  failed: 'Stopped after repeated crashes',
}

function watchSummary(watch: Watch, now: number) {
  const waiting = Math.max(0, watch.written - watch.delivered)
  const events = `${watch.written} ${watch.written === 1 ? 'event' : 'events'}`
  const parts = [`${watch.agent || 'agent'} tab ${watch.pane}`, waiting ? `${events}, ${waiting} waiting` : events]
  if (watch.last_event_at) parts.push(`last event ${agoLabel(watch.last_event_at, now)}`)
  return parts.join(' · ')
}

export function Watches({ api }: { api: Api }) {
  const [watches, setWatches] = useState<Watch[]>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState('')
  const [attempt, setAttempt] = useState(0)
  const [now, setNow] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    const load = () => api<{ watches: Watch[] }>('watches', undefined, controller.signal).then(
      result => { if (!controller.signal.aborted) { setWatches(result.watches); setNow(Date.now() / 1000); setError('') } },
      failure => { if (!controller.signal.aborted) setError(errorText(failure)) },
    )
    void load()
    const timer = window.setInterval(() => void load(), 15000)
    return () => { controller.abort(); window.clearInterval(timer) }
  }, [api, attempt])

  async function act(watch: Watch, action: 'on' | 'off' | 'remove') {
    if (action === 'remove' && !window.confirm(`Remove the watch “${watch.name}” and its event log?`)) return
    setBusy(watch.id)
    setError('')
    try {
      const result = await api<Watch | { id: string; removed: true }>('watches', { action, id: watch.id })
      setWatches(current => (current ?? []).flatMap(row => row.id !== watch.id ? [row] : 'removed' in result ? [] : [result as Watch]))
    } catch (failure) { setError(errorText(failure)) }
    finally { setBusy('') }
  }

  if (watches === undefined) {
    return error
      ? <div className="watch-message"><p className="error" role="alert">Could not load watches. {error}</p><button type="button" className="secondary" onClick={() => setAttempt(value => value + 1)}>Try again</button></div>
      : <p className="watch-message" role="status">Loading watches…</p>
  }
  return <div className="watch-list">
    <p className="watch-intro">A watch runs a script without a model and wakes its tab only when the script reports an event. Agents add them with <code>tether watch add</code>.</p>
    {error && <p className="error" role="alert">{error}</p>}
    {!watches.length && <p className="watch-message">No watches yet.</p>}
    {!!watches.length && <ul>
      {watches.map(watch => {
        const on = watch.enabled && watch.state !== 'failed'
        const label = `${watch.name}: ${STATE_TEXT[watch.state]}`
        return <li key={watch.id} className="watch-row" data-state={watch.state}>
          <label className="switch-row">
            <span>
              <strong>{watch.name} <span className="watch-id">{watch.id}{watch.outcome_id ? ` · Outcome ${watch.outcome_id}` : ''}</span></strong>
              <small className="watch-state">{STATE_TEXT[watch.state]}</small>
              <small>{watchSummary(watch, now)}</small>
              <code className="watch-cmd" title={`Runs in ${watch.cwd}`}>{watch.cmd}</code>
              {watch.state === 'failed' && watch.last_error && <small className="watch-error">{watch.last_error}</small>}
            </span>
            <input type="checkbox" role="switch" aria-label={`Run ${watch.name}`} title={label}
              checked={on} disabled={busy === watch.id} onChange={event => void act(watch, event.target.checked ? 'on' : 'off')} />
          </label>
          <button type="button" className="icon-button" aria-label={`Remove ${watch.name}`} title={`Remove ${watch.name}`}
            disabled={busy === watch.id} onClick={() => void act(watch, 'remove')}><Trash2 size={16} aria-hidden="true" /></button>
        </li>
      })}
    </ul>}
  </div>
}
