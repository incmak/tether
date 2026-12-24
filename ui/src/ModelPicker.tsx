import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { ArrowLeft, ArrowRightLeft, Check, ChevronRight, RotateCw, X } from 'lucide-react'
import { errorText } from './api'
import type { Api, Footer, ModelOptions, Pane } from './api'
import { useModal } from './hooks'
import type { Anchor } from './hooks'
import { TabAdvisor } from './ClaudeAdvisor'
import { GlobalCodexLevel } from './CodexLevel'
import { SkeletonRows, Spinner } from './Skeleton'
import { cachedFor, effortIn, expired, find, markCurrent, modelCacheKey, splitLabel, store } from './modelOptions'
import { ageText } from './usage'
import './ModelPicker.css'

const title = (level: string) => level[0].toUpperCase() + level.slice(1)
// A read or a switch waits until the server ends its other terminal work, so it can take longer than 10 s.
const TERMINAL_WAIT = 30_000
// Codex puts these two behind its own warning: they use the plan's limits faster.
const costly = new Set(['max', 'ultra'])

type Busy = { kind: 'model' | 'effort'; value: string }
/** A popover or sheet that a composer pill opens. `titleId` names the sheet's heading (default: the model picker's). */
export type Frame = { className: string; label: string; titleId?: string; busy?: boolean; onClose: () => void; onKeyDown?: (event: React.KeyboardEvent<HTMLElement>) => void; children: ReactNode }

/**
 * Model and effort for one tab. A popover above the composer pill on a wide screen, a bottom sheet on a phone.
 * Choosing a model or an effort level applies it at once; the terminal switch takes about a second.
 */
export function ModelPicker({ api, pane, thread, holdEpoch, at, currentLabel, currentEffort, advisor, onClose, onApplied, onContinue }: {
  api: Api; pane: Pane; thread: string | null; holdEpoch?: string; at?: Anchor; currentLabel?: string; currentEffort?: string; advisor?: Footer['advisor']
  onClose: () => void; onApplied: (message: string, shown: boolean, wrap: boolean) => void; onContinue?: () => void
}) {
  const cacheScope = modelCacheKey(pane, thread)
  const [saved] = useState(() => cachedFor(cacheScope, currentLabel, currentEffort))
  const [data, setData] = useState<ModelOptions | null>(saved?.options ?? null)
  const readAt = useRef(saved?.at ?? 0)
  const [optionsEpoch, setOptionsEpoch] = useState(holdEpoch)
  const [loading, setLoading] = useState(!saved || expired(saved.at) || pane.agent_channel === 'acp')
  const [busy, setBusy] = useState<Busy | null>(null)
  const [note, setNote] = useState<{ text: string; error?: boolean } | null>(null)
  const [view, setView] = useState<'model' | 'codex'>('model')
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

  const hasList = useRef(!!data)
  useEffect(() => { hasList.current = !!data }, [data])
  const reread = useRef<string | undefined>(undefined)
  const load = useCallback(() => {
    const started = { label: footer.current.currentLabel, effort: footer.current.currentEffort }
    reread.current = started.label
    api<ModelOptions>('model-options', { session: pane.id, thread, holdEpoch }, undefined, undefined, TERMINAL_WAIT).then(result => {
      if (!result.models.length) throw new Error('The agent sent an empty model list.')
      store(cacheScope, result, Date.now())  // also after the menu closed, for the next time
      return result
    }).then(result => {
      if (!live.current) return
      readAt.current = Date.now()
      reread.current = footer.current.currentLabel  // this read already looked for the live model
      setOptionsEpoch(holdEpoch)
      const moved = footer.current.currentLabel !== started.label || footer.current.currentEffort !== started.effort
      const hasCurrent = result.models.some(item => item.current)
      // Freshly fetched live ACP options win over any pre-fetch label; non-ACP only receives live status-line labels.
      const next = pane.agent_channel === 'acp' && !moved && hasCurrent
        ? result
        : markCurrent(result, footer.current.currentLabel, footer.current.currentEffort)
      setData(next); setLoading(false)
    }, failure => {
      if (!live.current) return
      const text = errorText(failure), age = readAt.current ? `is from ${ageText((Date.now() - readAt.current) / 1000)}` : 'can be out of date'
      // The list on screen still works: the server checks the row before it switches.
      setNote(old => old ?? (hasList.current ? { text: `Could not read the list again. ${text} This list ${age}.` } : { text, error: true }))
      setLoading(false)
    })
  }, [api, pane.id, pane.agent_channel, cacheScope, thread, holdEpoch])
  const refresh = () => { setLoading(true); setNote(null); load() }
  useEffect(() => { if (loading) load() }, [])  // eslint-disable-line react-hooks/exhaustive-deps -- first open only
  // The live model left the list (changed in the terminal): read the list once more for that model.
  useEffect(() => {
    if (!data || loading || busy || !currentLabel || find(data, currentLabel) || reread.current === currentLabel) return
    reread.current = currentLabel
    setLoading(true); setNote(null); load()
  }, [data, loading, busy, currentLabel, load])

  const current = data?.models.find(item => item.current)
  const showEffort = !!data && data.efforts.length > 0 && current?.effort !== false
  const locked = !!busy  // not during a read: the server does one after the other

  async function apply(next: Busy) {
    if (!data || locked) return
    const model = next.kind === 'model' ? next.value : current?.id
    // Row ids are positions in the agent's list, which change between versions. The label lets the server refuse
    // when the row at that id is now another model.
    const label = data.models.find(item => item.id === model)?.label
    if (!model || !label) { setNote({ text: 'Could not tell which model is current. Refresh the list, then try again.', error: true }); return }
    setBusy(next); setNote(null)
    try {
      // active: an effort pick keeps the current model. The server refuses when that row is no longer current.
      const result = await api<{ message?: string; note?: string }>('model', { session: pane.id, thread, holdEpoch: optionsEpoch, model, label, active: next.kind === 'effort', effort: next.kind === 'effort' ? next.value : null }, undefined, undefined, TERMINAL_WAIT)
      const message = result.message || 'Model changed.'
      const feedback = result.note ? `${message} · ${result.note}` : message
      // Open: the note shows the result. Closed during the switch: the caller shows a toast.
      onApplied(feedback, live.current, !!result.note)
      if (!live.current) return
      const effort = effortIn(message, data.efforts) ?? (next.kind === 'effort' ? next.value : data.current_effort)
      // A read behind the menu can have brought a newer list during the switch.
      const list = cachedFor(cacheScope)?.options ?? data
      const updated = markCurrent(list, label, effort ?? undefined)
      setData(updated); store(cacheScope, updated, readAt.current)
      setNote({ text: feedback })
    } catch (failure) {
      if (live.current) setNote({ text: errorText(failure), error: true })
    } finally {
      if (live.current) setBusy(null)
    }
  }

  // One key handler for the whole picker: Up/Down move through the rows and the footer actions, Left/Right through
  // the effort levels. Enter or Space chooses.
  const onKeyDown = (event: React.KeyboardEvent<HTMLElement>) => {
    const effort = (event.target as HTMLElement).closest('.model-effort-track')
    const keys = effort ? ['ArrowLeft', 'ArrowRight'] : ['ArrowUp', 'ArrowDown']
    if (!keys.includes(event.key)) return
    const items = [...(effort ?? event.currentTarget).querySelectorAll<HTMLButtonElement>(effort ? ':scope > button' : '.action-list > button:not(:disabled)')]
    if (!items.length) return
    event.preventDefault()
    const index = items.indexOf(document.activeElement as HTMLButtonElement)
    const step = event.key === keys[1] ? 1 : items.length - 1
    items[index < 0 ? (step === 1 ? 0 : items.length - 1) : (index + step) % items.length].focus()
  }

  const blocked = busy ? 'Wait for the switch to finish.' : undefined
  const Shell = at ? PopoverFrame : SheetFrame
  const frame = { className: ['model-pop', view === 'codex' && 'model-pop-wide'].filter(Boolean).join(' '), label: view === 'codex' ? 'Codex helper' : 'Model', onClose, onKeyDown }
  if (view === 'codex') return <Shell {...frame} at={at}>
    <div className="model-pop-head model-pop-back">
      <button type="button" className="icon-button" aria-label="Back to model" autoFocus onClick={() => { back.current = true; setView('model') }}><ArrowLeft size={16} /></button>
      <h2 id="model-pop-title">Codex helper</h2>
      {!at && <button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button>}
    </div>
    <div className="model-pop-codex"><GlobalCodexLevel api={api} /></div>
  </Shell>
  return <Shell {...frame} at={at} busy={locked || (loading && !data)}>
    <div className="model-pop-head">
      <h2 id="model-pop-title">Model</h2>
      <button type="button" className="icon-button model-pop-refresh" aria-label="Refresh model list" title="Read the list again from the terminal" disabled={locked || loading} onClick={refresh}>
        <RotateCw size={15} className={loading ? 'spinning' : undefined} />
      </button>
      {!at && <button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button>}
    </div>

    {!data && loading && <SkeletonRows count={4} icon={false} meta={false} label="Reading the model list from the terminal…" className="model-pop-skeleton" />}

    {data && <div className="action-list model-rows" role="group" aria-label="Model">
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
      <div className="model-effort-track" role="group" aria-labelledby="model-effort-label">
        {data.efforts.map(level => {
          const on = level === data.current_effort, pending = busy?.kind === 'effort' && busy.value === level
          return <button key={level} type="button" aria-pressed={on} aria-disabled={locked || undefined} title={blocked ?? (pane.agent === 'codex' && costly.has(level) ? 'Uses usage limits faster' : undefined)} className={pending ? 'pending' : undefined}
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
  </Shell>
}

/** Phone: the app's modal bottom sheet. */
export function SheetFrame({ className, titleId = 'model-pop-title', busy, onClose, onKeyDown, children }: Frame & { at?: Anchor }) {
  const modal = useModal(true, () => onClose())
  return <dialog {...modal} className={`sheet ${className}`} aria-labelledby={titleId} aria-busy={busy || undefined} onKeyDown={onKeyDown}>{children}</dialog>
}

/**
 * Wide screen: a non-modal popover in the browser's top layer (like the attach menu), so the chat stays usable and no
 * chat overlay draws over it. It sits above the message box and scrolls when the space above is short.
 * Escape, a click outside, or a window resize closes it; focus goes back to the control that opened it.
 */
export function PopoverFrame({ at, className, label, busy, onClose, onKeyDown, children }: Frame & { at?: Anchor }) {
  const ref = useRef<HTMLDivElement>(null)
  const close = useRef(onClose)
  useLayoutEffect(() => { close.current = onClose })
  useLayoutEffect(() => {
    const box = ref.current
    if (!box || !at) return
    const opener = document.activeElement instanceof HTMLElement && document.activeElement !== document.body ? document.activeElement : null
    box.showPopover?.()
    box.style.setProperty('--pop-left', `${Math.round(at.x)}px`)
    box.style.setProperty('--pop-bottom', `${Math.round(innerHeight - at.y)}px`)
    box.style.setProperty('--pop-room', `${Math.round(at.y - 8)}px`)
    box.focus({ preventScroll: true })
    const key = (event: KeyboardEvent) => { if (event.key === 'Escape' && !event.defaultPrevented) { event.preventDefault(); close.current() } }
    // The pill that opened the popover toggles it itself.
    const outside = (event: PointerEvent) => {
      const target = event.target as Element | null
      if (target && !box.contains(target) && !target.closest?.('[aria-haspopup="dialog"][aria-expanded="true"]')) close.current()
    }
    const resized = () => close.current()
    document.addEventListener('keydown', key)
    document.addEventListener('pointerdown', outside, true)
    window.addEventListener('resize', resized)
    return () => {
      document.removeEventListener('keydown', key)
      document.removeEventListener('pointerdown', outside, true)
      window.removeEventListener('resize', resized)
      const active = document.activeElement
      if (opener?.isConnected && (!active || active === document.body || box.contains(active) || !active.isConnected)) opener.focus({ preventScroll: true })
    }
  }, [at])
  return <div ref={ref} popover="manual" role="dialog" aria-label={label} aria-busy={busy || undefined} tabIndex={-1}
    className={`sheet popover ${className}`} onKeyDown={onKeyDown}>{children}</div>
}
