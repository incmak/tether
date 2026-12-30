import { useEffect, useState } from 'react'
import { ChevronRight, Trash2 } from 'lucide-react'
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
  parked: 'Tab closed',
  off: 'Off',
  failed: 'Stopped after repeated crashes',
}
const TOP_ROWS = 4

const waitingOf = (watch: Watch) => Math.max(0, watch.written - watch.delivered)
const needsLook = (watch: Watch) => watch.state === 'failed' || (watch.state === 'parked' && waitingOf(watch) > 0)
const rank = (watch: Watch) => needsLook(watch) ? 0 : watch.state === 'parked' ? 1 : watch.state === 'off' ? 3 : 2

function watchSummary(watch: Watch, now: number) {
  const waiting = waitingOf(watch)
  const parts = [STATE_TEXT[watch.state]]
  if (waiting) parts.push(`${waiting} ${waiting === 1 ? 'event' : 'events'} waiting`)
  parts.push(watch.last_event_at ? `last event ${agoLabel(watch.last_event_at, now)}` : 'no events yet')
  return parts.join(' · ')
}

export function Watches({ api }: { api: Api }) {
  const [watches, setWatches] = useState<Watch[]>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState('')
  const [attempt, setAttempt] = useState(0)
  const [now, setNow] = useState(0)
  const [all, setAll] = useState(false)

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
  const sorted = [...watches].sort((a, b) => rank(a) - rank(b) || (b.last_event_at ?? 0) - (a.last_event_at ?? 0))
  const short = sorted.filter((watch, index) => index < TOP_ROWS || needsLook(watch))
  const folds = sorted.length - short.length > 1
  return <div className="watch-list">
    <h3>Watches</h3>
    <p className="watch-intro">A watch runs a script without a model and wakes its tab only when the script reports an event. Agents add them with <code>tether watch add</code>.</p>
    {error && <p className="error" role="alert">{error}</p>}
    {!watches.length && <p className="watch-message">No watches yet.</p>}
    {!!watches.length && <ul>
      {(folds && !all ? short : sorted).map(watch => {
        const on = watch.enabled && watch.state !== 'failed'
        const label = `${watch.name}: ${STATE_TEXT[watch.state]}`
        return <li key={watch.id} className="watch-row" data-state={watch.state}>
          <div className="watch-head">
            <label className="switch-row">
              <span>
                <strong>{watch.name}</strong>
                <small className="watch-state">{watchSummary(watch, now)}</small>
                {watch.state === 'failed' && watch.last_error && <small className="watch-error">{watch.last_error}</small>}
              </span>
              <input type="checkbox" role="switch" aria-label={`Run ${watch.name}`} title={label}
                checked={on} disabled={busy === watch.id} onChange={event => void act(watch, event.target.checked ? 'on' : 'off')} />
            </label>
            <button type="button" className="icon-button" aria-label={`Remove ${watch.name}`} title={`Remove ${watch.name}`}
              disabled={busy === watch.id} onClick={() => void act(watch, 'remove')}><Trash2 size={16} aria-hidden="true" /></button>
          </div>
          <details className="watch-more">
            <summary><ChevronRight size={14} aria-hidden="true" />Details<span className="sr-only"> of {watch.name}</span></summary>
            {watch.state === 'parked' && <p>The script still runs and keeps its events, but the tab that gets them is closed. Remove the watch if you no longer need it.</p>}
            <p>{watch.id}{watch.outcome_id ? ` · Outcome ${watch.outcome_id}` : ''} · {watch.agent || 'agent'} tab {watch.pane} · {watch.written} {watch.written === 1 ? 'event' : 'events'} in all</p>
            <p>Runs in {watch.cwd}</p>
            <code className="watch-cmd">{watch.cmd}</code>
          </details>
        </li>
      })}
    </ul>}
    {folds && <button type="button" className="list-more" aria-expanded={all} onClick={() => setAll(value => !value)}>{all ? 'Show fewer' : `Show all ${sorted.length} watches`}</button>}
  </div>
}
