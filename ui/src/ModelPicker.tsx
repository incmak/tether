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
import { cachedFor, effortIn, expired, find, markCurrent, modelCacheKey, readsTerminal, splitLabel, store } from './modelOptions'
import { ageText } from './usage'
import './ModelPicker.css'

const title = (level: string) => level[0].toUpperCase() + level.slice(1)
// A read or a switch waits until the server ends its other terminal work, so it can take longer than 10 s.
const TERMINAL_WAIT = 30_000
// Codex puts these two behind its own warning: they use the plan's limits faster.
const costly = new Set(['max', 'ultra'])

type Busy = { kind: 'model' | 'effort'; value: string } | { kind: 'ultracode'; value: boolean }
/** A popover or sheet that a composer pill opens. `titleId` names the sheet's heading (default: the model picker's). */
export type Frame = { className: string; label: string; titleId?: string; busy?: boolean; onClose: () => void; onKeyDown?: (event: React.KeyboardEvent<HTMLElement>) => void; children: ReactNode }

/**
 * Model and effort for one tab. A popover above the composer pill on a wide screen, a bottom sheet on a phone.
 * Choosing a model or an effort level applies it at once; the terminal switch takes about a second.
 */
export function ModelPicker({ api, pane, thread, holdEpoch, at, currentLabel, currentEffort, advisor, working, onClose, onApplied, onContinue }: {
  api: Api; pane: Pane; thread: string | null; holdEpoch?: string; at?: Anchor; currentLabel?: string; currentEffort?: string; advisor?: Footer['advisor']
  working?: boolean  // the agent is in a turn: the menu shows everything, but the server refuses each change
  onClose: () => void; onApplied: (message: string, shown: boolean, wrap: boolean) => void; onContinue?: () => void
}) {
  const cacheScope = modelCacheKey(pane, thread), terminal = readsTerminal(pane)
  const [saved] = useState(() => cachedFor(cacheScope, currentLabel, currentEffort))
  const [data, setData] = useState<ModelOptions | null>(saved?.options ?? null)
  const readAt = useRef(saved?.at ?? 0)
  const [optionsEpoch, setOptionsEpoch] = useState(holdEpoch)
  const [loading, setLoading] = useState(!terminal || !saved || expired(saved.at))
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
  const changes = useRef(0)
  const load = useCallback((refresh = false) => {
    const before = changes.current, started = { label: footer.current.currentLabel, effort: footer.current.currentEffort }
    reread.current = started.label
    api<ModelOptions>('model-options', { session: pane.id, thread, holdEpoch, refresh }, undefined, undefined, TERMINAL_WAIT).then(result => {
      if (!result.models.length) throw new Error('The agent sent an empty model list.')
      store(cacheScope, result, Date.now())  // also after the menu closed, for the next time
      return result
    }).then(result => {
      if (!live.current) return
      readAt.current = Date.now()
      reread.current = footer.current.currentLabel  // this read already looked for the live model
      // A switch finished during this read: the read can still name the old model.
      if (changes.current !== before) { setLoading(false); return }
      setOptionsEpoch(holdEpoch)
      const moved = footer.current.currentLabel !== started.label || footer.current.currentEffort !== started.effort
      const hasCurrent = result.models.some(item => item.current)
      // The server knows the live model by its id, so its mark wins over the footer's label. The terminal list does not.
      const next = !terminal && !moved && hasCurrent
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
  }, [api, pane.id, terminal, cacheScope, thread, holdEpoch])
  const refresh = () => { setLoading(true); setNote(null); load(true) }
  useEffect(() => { if (loading) load() }, [])  // eslint-disable-line react-hooks/exhaustive-deps -- first open only
  // The live model left the list (changed in the terminal): read the list once more for that model.
  useEffect(() => {
    if (!data || loading || busy || !currentLabel || find(data, currentLabel) || reread.current === currentLabel) return
    reread.current = currentLabel
    setLoading(true); setNote(null); load()
  }, [data, loading, busy, currentLabel, load])

  const current = data?.models.find(item => item.current)
  const offered = current?.efforts ?? data?.efforts ?? []
  // Codex can run at Max or Ultra where Tether does not offer them (B1345: Codex before 0.177.3, or a profile tab):
  // show the level that is on.
  const levels = pane.agent === 'codex' && offered.length && data?.current_effort && costly.has(data.current_effort) && !offered.includes(data.current_effort) ? [...offered, data.current_effort] : offered
  const showEffort = levels.length > 0 && current?.effort !== false
  // The saved list never has the Ultracode state. Keep its place during the read, so no row moves under the pointer.
  const ultracode = data?.ultracode ?? (pane.agent === 'claude' && loading && levels.includes('xhigh') ? { supported: true, state: null, reason: 'Reading…' } : undefined)
  const locked = !!busy || !!working  // not during a read: the server does one after the other

  async function apply(next: Busy) {
    if (!data || locked) return
    if (next.kind === 'ultracode') {
      await change(next, { ultracode: next.value }, () => setData(old => old && { ...old, ultracode: { supported: true, state: next.value } }))
      return
    }
    const model = next.kind === 'model' ? next.value : current?.id
    // Row ids are positions in the agent's list, which change between versions. The label lets the server refuse
    // when the row at that id is now another model.
    const row = data.models.find(item => item.id === model), label = row?.label
    if (!model || !row || !label) { setNote({ text: 'Could not tell which model is current. Refresh the list, then try again.', error: true }); return }
    // active: an effort pick keeps the current model. The server refuses when that row is no longer current.
    await change(next, { model, label, active: next.kind === 'effort', effort: next.kind === 'effort' ? next.value : null }, message => {
      const efforts = row.efforts ?? data.efforts
      const effort = effortIn(message, efforts) ?? (next.kind === 'effort' ? next.value : data.current_effort)
      // A read behind the menu can have brought a newer list during the switch.
      const updated = markCurrent(cachedFor(cacheScope)?.options ?? data, label, effort ?? undefined)
      store(cacheScope, updated, readAt.current)
      setData({ ...updated, ultracode: pane.agent !== 'claude' ? undefined : { supported: row.effort !== false && efforts.includes('xhigh'), state: null, reason: 'Not known after this change. Refresh to check.' } })
    })
  }

  async function change(next: Busy, body: object, done: (message: string) => void) {
    setBusy(next); setNote(null)
    try {
      // Only the terminal list is tied to the screen it was read from. The other rows are checked by name.
      const result = await api<{ message?: string; note?: string }>('model', { session: pane.id, thread, holdEpoch: terminal ? optionsEpoch : holdEpoch, ...body }, undefined, undefined, TERMINAL_WAIT)
      const message = result.message || 'Model changed.'
      const feedback = result.note ? `${message} · ${result.note}` : message
      changes.current++
      // Open: the note shows the result. Closed during the switch: the caller shows a toast.
      onApplied(feedback, live.current, !!result.note)
      if (!live.current) return
      done(message)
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

  const blocked = busy ? 'Wait for the switch to finish.' : working ? 'You can change this when the turn ends.' : undefined
  const shown = busy ? { text: busy.kind === 'ultracode' ? `Turning Ultracode ${busy.value ? 'on' : 'off'} in the terminal…` : `Switching ${busy.kind} in the terminal…` }
    : working && data ? { ...note, text: `${note ? `${note.text} ` : ''}You can change this when the turn ends.` }
      : note ?? { text: data ? (pane.agent === 'antigravity' ? 'Applies when you choose. Also changes your default.' : 'Applies to this session only.') : '' }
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
  return <Shell {...frame} at={at} busy={!!busy || (loading && !data)}>
    <div className="model-pop-head">
      <h2 id="model-pop-title">Model</h2>
      <button type="button" className="icon-button model-pop-refresh" aria-label="Refresh model list" title={terminal ? 'Read the list again from the terminal' : 'Read the list again'} disabled={!!busy || loading || (working && terminal)} onClick={refresh}>
        <RotateCw size={15} className={loading ? 'spinning' : undefined} />
      </button>
      {!at && <button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button>}
    </div>

    {!data && loading && <SkeletonRows count={4} icon={false} meta={false} label={terminal ? 'Reading the model list from the terminal…' : 'Reading the model list…'} className="model-pop-skeleton" />}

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
        {levels.map(level => {
          const on = level === data?.current_effort, pending = busy?.kind === 'effort' && busy.value === level
          return <button key={level} type="button" aria-pressed={on} aria-disabled={locked || undefined} title={blocked ?? (pane.agent === 'codex' && costly.has(level) ? 'Uses usage limits faster' : undefined)} className={pending ? 'pending' : undefined}
            onClick={() => { if (!on) void apply({ kind: 'effort', value: level }) }}>
            {pending ? <Spinner size={13} /> : null}{title(level)}
          </button>
        })}
      </div>
    </div>}

    {ultracode?.supported && <><div className="model-effort">
      <div className="model-effort-label" id="model-ultracode-label">Ultracode</div>
      <div className="model-effort-track" role="group" aria-labelledby="model-ultracode-label" aria-describedby="model-ultracode-note">
        {[true, false].map(on => {
          const pressed = ultracode.state === on, pending = busy?.kind === 'ultracode' && busy.value === on
          return <button key={String(on)} type="button" aria-pressed={ultracode.state == null ? undefined : pressed} aria-disabled={locked || undefined} title={blocked} className={pending ? 'pending' : undefined}
            onClick={() => { if (!pressed) void apply({ kind: 'ultracode', value: on }) }}>
            {pending ? <Spinner size={13} /> : null}{on ? 'On' : 'Off'}
          </button>
        })}
      </div>
    </div>
    <p className="model-pop-note" id="model-ultracode-note">{ultracode.reason ? `${ultracode.reason} ` : ''}Uses many more tokens.</p></>}

    <p className={shown.error ? 'model-pop-note error' : 'model-pop-note'} role={shown.error ? 'alert' : 'status'}>{shown.text}</p>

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
