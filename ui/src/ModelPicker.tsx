import { useCallback, useEffect, useRef, useState } from 'react'
import { ArrowLeft, ArrowRightLeft, Check, ChevronRight, RotateCw, X } from 'lucide-react'
import { errorText } from './api'
import type { Api, Footer, ModelOptions, Pane } from './api'
import { useModal, usePopover } from './hooks'
import type { Anchor } from './hooks'
import { TabAdvisor } from './ClaudeAdvisor'
import { GlobalCodexLevel } from './CodexLevel'
import { SkeletonRows, Spinner } from './Skeleton'
import { cachedFor, effortIn, markCurrent, splitLabel, store } from './modelOptions'
import './ModelPicker.css'

const title = (level: string) => level[0].toUpperCase() + level.slice(1)

type Busy = { kind: 'model' | 'effort'; value: string }

/**
 * Model and effort for one tab. A popover above the composer pill on a wide screen, a bottom sheet on a phone.
 * Choosing a model or an effort level applies it at once; the terminal switch takes about a second.
 */
export function ModelPicker({ api, pane, thread, at, currentLabel, currentEffort, advisor, onClose, onApplied, onContinue }: {
  api: Api; pane: Pane; thread: string | null; at?: Anchor; currentLabel?: string; currentEffort?: string; advisor?: Footer['advisor']
  onClose: () => void; onApplied: (message: string, shown: boolean) => void; onContinue?: () => void
}) {
  const [data, setData] = useState<ModelOptions | null>(() => cachedFor(pane.agent, currentLabel, currentEffort))
  const [loading, setLoading] = useState(!data)
  const [busy, setBusy] = useState<Busy | null>(null)
  const [note, setNote] = useState<{ text: string; error?: boolean } | null>(null)
  const [view, setView] = useState<'model' | 'codex'>('model')
  const modal = useModal(true, () => onClose())
  const popover = usePopover(modal.ref, at, onClose)
  const live = useRef(true)
  useEffect(() => () => { live.current = false }, [])
  // A list read can finish after the footer moved on: mark it with the newest footer values, not the ones at the start.
  const footer = useRef({ currentLabel, currentEffort })
  useEffect(() => { footer.current = { currentLabel, currentEffort } }, [currentLabel, currentEffort])
  const helper = useRef<HTMLButtonElement>(null)
  const back = useRef(false)
  useEffect(() => { if (view === 'model' && back.current) { back.current = false; helper.current?.focus() } }, [view])
  // The footer polls the status line: follow a change made in the terminal while the popover is open.
  // React: adjust state when a prop changes. Not while a switch runs; the footer catches up after it.
  const [seen, setSeen] = useState({ currentLabel, currentEffort })
  if (!busy && (seen.currentLabel !== currentLabel || seen.currentEffort !== currentEffort)) {
    setSeen({ currentLabel, currentEffort })
    setData(list => list && markCurrent(list, currentLabel, currentEffort))
  }

  const load = useCallback(() => {
    api<ModelOptions>('model-options', { session: pane.id, thread }).then(result => {
      if (!live.current) return
      store(pane.agent, result)
      setData(markCurrent(result, footer.current.currentLabel, footer.current.currentEffort)); setLoading(false)
    }, failure => { if (live.current) { setNote({ text: errorText(failure), error: true }); setLoading(false) } })
  }, [api, pane.id, pane.agent, thread])
  const refresh = () => { setLoading(true); setNote(null); load() }
  useEffect(() => { if (!data) load() }, [])  // eslint-disable-line react-hooks/exhaustive-deps -- first open only

  const current = data?.models.find(item => item.current)
  const showEffort = !!data && data.efforts.length > 0 && current?.effort !== false
  const locked = !!busy || loading

  async function apply(next: Busy) {
    if (!data || locked) return
    const model = next.kind === 'model' ? next.value : current?.id
    if (!model) { setNote({ text: 'Could not tell which model is current. Refresh the list, then try again.', error: true }); return }
    setBusy(next); setNote(null)
    try {
      const result = await api<{ message?: string }>('model', { session: pane.id, thread, model, effort: next.kind === 'effort' ? next.value : null })
      const message = result.message || 'Model changed.'
      // Open: the note shows the result. Closed during the switch: the caller shows a toast.
      onApplied(message, live.current)
      if (!live.current) return
      const effort = effortIn(message, data.efforts) ?? (next.kind === 'effort' ? next.value : data.current_effort)
      const updated = { ...data, current_effort: effort, models: data.models.map(item => ({ ...item, current: item.id === model })) }
      setData(updated); store(pane.agent, updated)
      setNote({ text: message })
    } catch (failure) {
      if (live.current) setNote({ text: errorText(failure), error: true })
    } finally {
      if (live.current) setBusy(null)
    }
  }

  // Arrow keys move focus in a group (Left/Right for effort, Up/Down for models); Enter or Space chooses.
  const arrows = (back: string, next: string) => (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== back && event.key !== next) return
    const items = [...event.currentTarget.querySelectorAll<HTMLButtonElement>(':scope > button')]
    const index = items.indexOf(document.activeElement as HTMLButtonElement)
    if (index < 0) return
    event.preventDefault()
    items[(index + (event.key === next ? 1 : items.length - 1)) % items.length].focus()
  }

  const blocked = busy ? 'Wait for the switch to finish.' : undefined
  const className = ['sheet', at && 'popover', 'model-pop', view === 'codex' && 'model-pop-wide'].filter(Boolean).join(' ')
  if (view === 'codex') return <dialog {...modal} {...popover} className={className} aria-labelledby="model-pop-title">
    <div className="model-pop-head model-pop-back">
      <button type="button" className="icon-button" aria-label="Back to model" autoFocus onClick={() => { back.current = true; setView('model') }}><ArrowLeft size={16} /></button>
      <h2 id="model-pop-title">Codex helper</h2>
      {!at && <button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button>}
    </div>
    <div className="model-pop-codex"><GlobalCodexLevel api={api} /></div>
  </dialog>
  return <dialog {...modal} {...popover} className={className} aria-labelledby="model-pop-title" aria-busy={locked || undefined}>
    <div className="model-pop-head">
      <h2 id="model-pop-title">Model</h2>
      <button type="button" className="icon-button model-pop-refresh" aria-label="Refresh model list" title="Read the list again from the terminal" disabled={locked} onClick={refresh}>
        <RotateCw size={15} className={loading ? 'spinning' : undefined} />
      </button>
      {!at && <button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button>}
    </div>

    {!data && loading && <SkeletonRows count={4} icon={false} meta={false} label="Reading the model list from the terminal…" className="model-pop-skeleton" />}

    {data && <div className="action-list model-rows" role="group" aria-label="Model" onKeyDown={arrows('ArrowUp', 'ArrowDown')}>
      {data.models.map(item => {
        const pending = busy?.kind === 'model' && busy.value === item.id, { name, note: extra } = splitLabel(item.label)
        return <button key={item.id} type="button" aria-current={item.current || undefined} aria-disabled={locked || undefined} title={blocked}
          onClick={() => { if (!item.current) void apply({ kind: 'model', value: item.id }) }}>
          <span className="model-row-text"><span className="model-row-name">{name}</span>{extra && <span className="model-row-note">{extra}</span>}</span>
          {pending ? <Spinner size={15} /> : item.current ? <Check size={16} className="model-row-check" aria-hidden="true" /> : null}
        </button>
      })}
    </div>}

    {showEffort && <div className="model-effort">
      <div className="model-effort-label" id="model-effort-label">Effort</div>
      <div className="model-effort-track" role="group" aria-labelledby="model-effort-label" onKeyDown={arrows('ArrowLeft', 'ArrowRight')}>
        {data.efforts.map(level => {
          const on = level === data.current_effort, pending = busy?.kind === 'effort' && busy.value === level
          return <button key={level} type="button" aria-pressed={on} aria-disabled={locked || undefined} title={blocked} className={pending ? 'pending' : undefined}
            onClick={() => { if (!on) void apply({ kind: 'effort', value: level }) }}>
            {pending ? <Spinner size={13} /> : null}{title(level)}
          </button>
        })}
      </div>
    </div>}

    <p className={note?.error ? 'model-pop-note error' : 'model-pop-note'} role={note?.error ? 'alert' : 'status'}>
      {busy ? `Switching ${busy.kind === 'model' ? 'model' : 'effort'} in the terminal…` : note?.text ?? (data ? (pane.agent === 'antigravity' ? 'Applies when you choose.' : 'Applies to this session only.') : '')}
    </p>

    {pane.agent === 'claude' && advisor ? <div className="model-pop-advisor"><TabAdvisor advisor={advisor} /></div> : null}

    {(onContinue || pane.agent === 'claude') && <div className="action-list model-pop-foot">
      {onContinue && <button type="button" disabled={!!busy} onClick={onContinue}><ArrowRightLeft size={15} /><span className="model-pop-foot-text">Continue in another model…</span></button>}
      {pane.agent === 'claude' && <button type="button" ref={helper} disabled={!!busy} onClick={() => setView('codex')}><span className="model-pop-foot-text">Codex helper</span><ChevronRight size={15} /></button>}
    </div>}
  </dialog>
}
