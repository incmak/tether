import { useCallback, useEffect, useState } from 'react'
import { ExternalLink, Pencil, Play, Plus, Trash2 } from 'lucide-react'
import { errorText } from './api'
import type { Api, GroupInfo } from './api'
import type { Session } from './Sidebar'
import { agoLabel } from './tasks'
import './Outcomes.css'

export interface OutcomeWatch {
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
  spool: string
  tab_alive: boolean
  pane_name: string
}

export interface Outcome {
  id: string
  project: string
  scope: 'project' | 'stack'
  title: string
  goal: string
  access: string
  watch_id: string | null
  status: 'unknown' | 'holding' | 'checking' | 'broken'
  status_summary: string
  auto_wake: boolean
  cwd: string
  agent: string
  last_check_at: number | null
  last_broken_at: number | null
  last_spawn_at: number | null
  created: number
  updated: number
  watch: OutcomeWatch | null
}

const STATUS_LABEL: Record<Outcome['status'], string> = {
  holding: 'Holding',
  broken: 'Broken',
  checking: 'Checking',
  unknown: 'Unchecked',
}

const WATCH_STATE: Record<OutcomeWatch['state'], string> = {
  running: 'Running',
  backoff: 'Starting',
  parked: 'Tab closed · events kept',
  off: 'Off',
  failed: 'Crashed',
}

interface Draft {
  id?: string
  title: string
  goal: string
  access: string
  auto_wake: boolean
}

const EMPTY_DRAFT: Draft = { title: '', goal: '', access: '', auto_wake: true }

function watchLine(watch: OutcomeWatch, now: number) {
  const parts = [`Watch ${watch.id}`, WATCH_STATE[watch.state]]
  if (watch.tab_alive) {
    parts.push(watch.pane_name ? `tab ${watch.pane_name}` : `${watch.agent || 'agent'} ${watch.pane}`)
  }
  const waiting = Math.max(0, watch.written - watch.delivered)
  if (waiting) parts.push(`${waiting} waiting`)
  else if (watch.written > 0) parts.push(`${watch.written} ${watch.written === 1 ? 'event' : 'events'}`)
  if (watch.last_event_at) parts.push(`last event ${agoLabel(watch.last_event_at, now)}`)
  return parts.join(' · ')
}

export function ProjectOutcomes({ api, project, session, group, onChanged, onOpenPane, onStartPane }: {
  api: Api
  project: string
  session: Session
  group?: GroupInfo
  onChanged: () => void
  onOpenPane?: (pane: string) => void
  onStartPane?: (pane: string) => Promise<void> | void
}) {
  const [items, setItems] = useState<Outcome[]>()
  const [now, setNow] = useState(() => Date.now() / 1000)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState('')
  const [draft, setDraft] = useState<Draft | null>(null)
  const [confirmRemove, setConfirmRemove] = useState<string | null>(null)

  const load = useCallback((signal?: AbortSignal) =>
    api<{ outcomes: Outcome[] }>(`outcomes?project=${encodeURIComponent(project)}`, undefined, signal).then(
      result => {
        if (!signal?.aborted) {
          setItems(result.outcomes)
          setNow(Date.now() / 1000)
          setError('')
        }
      },
      failure => {
        if (!signal?.aborted) setError(errorText(failure))
      },
    ), [api, project])

  useEffect(() => {
    const controller = new AbortController()
    void load(controller.signal)
    const timer = window.setInterval(() => void load(controller.signal), 15000)
    return () => { controller.abort(); window.clearInterval(timer) }
  }, [load])

  async function saveDraft() {
    if (!draft) return
    const title = draft.title.trim()
    const goal = draft.goal.trim()
    if (!title || !goal) {
      setError('Enter both a title and a standing goal.')
      return
    }
    setBusy(draft.id ?? 'new')
    setError('')
    try {
      const payload = draft.id
        ? { action: 'edit', id: draft.id, title, goal, access: draft.access.trim(), auto_wake: draft.auto_wake }
        : { action: 'add', project, scope: group ? 'stack' : 'project', title, goal, access: draft.access.trim(), auto_wake: draft.auto_wake }
      const saved = await api<Outcome>('outcomes', payload)
      setItems(current => {
        const rows = current ?? []
        return draft.id ? rows.map(row => row.id === saved.id ? saved : row) : [...rows, saved]
      })
      setDraft(null)
      onChanged()
    } catch (failure) {
      setError(errorText(failure))
    } finally {
      setBusy('')
    }
  }

  async function toggleWatch(outcome: Outcome, on: boolean) {
    setBusy(outcome.id)
    setError('')
    try {
      const updated = await api<Outcome>('outcomes', { action: 'watch', id: outcome.id, op: on ? 'on' : 'off' })
      setItems(current => (current ?? []).map(row => row.id === updated.id ? updated : row))
    } catch (failure) {
      setError(errorText(failure))
    } finally {
      setBusy('')
    }
  }

  async function removeOutcome(outcome: Outcome) {
    setBusy(outcome.id)
    setError('')
    try {
      await api<{ id: string; removed: true }>('outcomes', { action: 'remove', id: outcome.id })
      setItems(current => (current ?? []).filter(row => row.id !== outcome.id))
      setConfirmRemove(null)
      onChanged()
    } catch (failure) {
      setError(errorText(failure))
    } finally {
      setBusy('')
    }
  }

  async function startTab(outcome: Outcome) {
    setBusy(outcome.id)
    setError('')
    try {
      const started = await api<{ id: string; pane: string; name: string }>('outcomes', {
        action: 'start-tab',
        id: outcome.id,
        session: session.id,
        group: group?.id ?? '',
      })
      onChanged()
      if (onStartPane) await onStartPane(started.pane)
      else if (onOpenPane) onOpenPane(started.pane)
      else void load()
    } catch (failure) {
      setError(errorText(failure))
    } finally {
      setBusy('')
    }
  }

  const count = items?.length ?? 0

  return <section className="settings-group outcomes-section" aria-labelledby="project-outcomes">
    <div className="outcomes-head">
      <h3 id="project-outcomes">
        Standing outcomes
        {count > 0 && <span className="outcomes-count">{count}</span>}
      </h3>
      {!draft && <button type="button" className="secondary outcomes-add-btn" disabled={!!busy}
        onClick={() => { setError(''); setConfirmRemove(null); setDraft(EMPTY_DRAFT) }}>
        <Plus size={15} aria-hidden="true" />Add
      </button>}
    </div>

    {error && <p className="error" role="alert">{error}</p>}

    {draft && <div className="outcome-form" aria-label={draft.id ? `Edit outcome ${draft.id}` : 'New standing outcome'}>
      <label className="outcome-field">
        <span>Title</span>
        <input type="text" maxLength={80} value={draft.title} disabled={!!busy}
          placeholder="Keep agent screens working across CLI updates"
          onChange={event => setDraft({ ...draft, title: event.target.value })} />
      </label>
      <label className="outcome-field">
        <span>Standing goal</span>
        <textarea rows={4} value={draft.goal} disabled={!!busy}
          placeholder="What must stay true, how to verify it, and what to do when it breaks."
          onChange={event => setDraft({ ...draft, goal: event.target.value })} />
      </label>
      <label className="outcome-field">
        <span>Wired access <small>(optional)</small></span>
        <textarea rows={3} value={draft.access} disabled={!!busy}
          placeholder="Scripts, fixtures folder, throwaway tab commands, or credentials the agent needs."
          onChange={event => setDraft({ ...draft, access: event.target.value })} />
      </label>
      <label className="outcome-check">
        <input type="checkbox" checked={draft.auto_wake} disabled={!!busy}
          onChange={event => setDraft({ ...draft, auto_wake: event.target.checked })} />
        <span>Start a new tab automatically if the owner tab closes and the watch fires</span>
      </label>
      <div className="sheet-buttons project-row-end">
        <button type="button" className="secondary" disabled={!!busy} onClick={() => { setDraft(null); setError('') }}>Cancel</button>
        <button type="button" className="primary" disabled={!!busy || !draft.title.trim() || !draft.goal.trim()}
          onClick={() => void saveDraft()}>{busy ? 'Saving…' : draft.id ? 'Save outcome' : 'Add outcome'}</button>
      </div>
    </div>}

    {items === undefined && !error && <p className="hint" role="status">Loading outcomes…</p>}
    {items && items.length === 0 && !draft && (
      <p className="hint">No standing outcomes yet. Give a tab a standing goal plus a watch that wakes it when the outcome breaks.</p>
    )}

    {items && items.length > 0 && <ul className="outcomes-list">
      {items.map(item => {
        const watch = item.watch
        const watchOn = !!watch && watch.enabled && watch.state !== 'failed'
        const isBusy = busy === item.id
        const timeNote = item.status === 'broken' && item.last_broken_at
          ? `Broke ${agoLabel(item.last_broken_at, now)}`
          : item.last_check_at
            ? `Checked ${agoLabel(item.last_check_at, now)}`
            : ''
        return <li key={item.id} className="outcome-card" data-status={item.status}>
          <div className="outcome-top">
            <span className="outcome-pill" data-status={item.status}>{STATUS_LABEL[item.status]}</span>
            <strong className="outcome-title">{item.title} <span className="outcome-id">{item.id}</span></strong>
          </div>
          <p className="outcome-goal">{item.goal}</p>
          {item.access && <details className="outcome-access">
            <summary>Wired access</summary>
            <pre>{item.access}</pre>
          </details>}
          {(item.status_summary || timeNote) && <p className="outcome-status-line">
            {item.status_summary && <span>{item.status_summary}</span>}
            {item.status_summary && timeNote && ' · '}
            {timeNote && <span>{timeNote}</span>}
          </p>}
          {watch ? <label className="switch-row outcome-watch-row" data-state={watch.state}>
            <span className="outcome-watch-meta">
              <small>{watchLine(watch, now)}</small>
              <code className="outcome-watch-cmd" title={`Runs in ${watch.cwd}`}>{watch.cmd}</code>
              {watch.state === 'failed' && watch.last_error && <small className="outcome-watch-error">{watch.last_error}</small>}
            </span>
            <input type="checkbox" role="switch" aria-label={`Run watch for ${item.title}`}
              checked={watchOn} disabled={isBusy}
              onChange={event => void toggleWatch(item, event.target.checked)} />
          </label> : <p className="outcome-no-watch">No watch attached yet — start an outcome tab or run <code>tether outcome attach {item.id}</code>.</p>}

          {confirmRemove === item.id ? <div className="confirm-box outcome-confirm" role="alertdialog" aria-labelledby={`remove-${item.id}`}>
            <p id={`remove-${item.id}`}><strong>Remove {item.title}?</strong>{watch ? ` Its linked watch (${watch.id}) will also be removed.` : ''}</p>
            <div className="sheet-buttons">
              <button type="button" className="secondary" disabled={isBusy} onClick={() => setConfirmRemove(null)}>Cancel</button>
              <button type="button" className="danger" disabled={isBusy} onClick={() => void removeOutcome(item)}>Remove</button>
            </div>
          </div> : <div className="outcome-actions">
            {watch?.tab_alive && onOpenPane ? <button type="button" className="secondary" disabled={isBusy}
              onClick={() => onOpenPane(watch.pane)}>
              <ExternalLink size={15} aria-hidden="true" />Open tab
            </button> : <button type="button" className="primary" disabled={isBusy}
              onClick={() => void startTab(item)}>
              <Play size={15} aria-hidden="true" />{isBusy ? 'Starting…' : watch ? 'Wake tab' : 'Start outcome tab'}
            </button>}
            <button type="button" className="secondary" disabled={isBusy} aria-label={`Edit ${item.title}`}
              onClick={() => { setConfirmRemove(null); setError(''); setDraft({ id: item.id, title: item.title, goal: item.goal, access: item.access, auto_wake: item.auto_wake }) }}>
              <Pencil size={15} aria-hidden="true" />Edit
            </button>
            <button type="button" className="icon-button" disabled={isBusy} aria-label={`Remove ${item.title}`} title={`Remove ${item.title}`}
              onClick={() => setConfirmRemove(item.id)}>
              <Trash2 size={16} aria-hidden="true" />
            </button>
          </div>}
        </li>
      })}
    </ul>}
  </section>
}
