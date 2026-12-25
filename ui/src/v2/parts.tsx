// The parts that every region shares.
import { Component, useLayoutEffect, useRef, useSyncExternalStore } from 'react'
import type { MouseEvent, ReactNode } from 'react'
import { X } from 'lucide-react'
import { calls, endCall, press, running } from './calls'
import type { Call, Pressed } from './calls'
import { mayLeave, terminal, v1 } from './links'
import type { Action, Fact, Tab } from './types'
import type { Reply } from './wire'
import { factWords } from './words'

const ticks = new Set<() => void>()
setInterval(() => ticks.forEach(tick => tick()), 1000)
const everySecond = (tick: () => void) => { ticks.add(tick); return () => { ticks.delete(tick) } }
/** The time in seconds. It moves, and draws again, only every `seconds`. */
export const useNow = (seconds: number): number =>
  useSyncExternalStore(everySecond, () => Math.floor(Date.now() / 1000 / seconds) * seconds)

// A panel opens beside the button that was pressed. A key press has no button: the panel is then in the middle.
let pressed: Element | null = null
addEventListener('click', event => { pressed = event.target instanceof Element ? event.target.closest('button, a') : null }, true)
addEventListener('keydown', () => { pressed = null }, true)

const place = (dialog: HTMLDialogElement, button: Element) => {
  const { left, top, bottom } = button.getBoundingClientRect(), above = top > innerHeight / 2
  dialog.style.setProperty('--left', `${Math.max(8, Math.min(left, innerWidth - 368))}px`)
  dialog.style.setProperty('--top', above ? 'auto' : `${bottom + 6}px`)
  dialog.style.setProperty('--bottom', above ? `${innerHeight - top + 6}px` : 'auto')
  dialog.style.setProperty('--room', `${(above ? top : innerHeight - bottom) - 14}px`)
  dialog.dataset['placed'] = above ? 'above' : 'below'
}
type PanelProps = { title: string; open: boolean; drawer?: boolean; onClose: () => void; children: ReactNode }
const Sheet = ({ title, onClose, children, drawer = false }: Omit<PanelProps, 'open'>) => {
  const dialog = useRef<HTMLDialogElement>(null)
  useLayoutEffect(() => {
    const node = dialog.current
    if (node === null) return
    if (pressed !== null && !drawer) place(node, pressed)
    node.showModal()
    return () => node.close()                                 // gives the focus back
  }, [drawer])
  const outside = (event: MouseEvent) => { if (event.target === dialog.current) onClose() }
  return <dialog ref={dialog} className={drawer ? 'drawer' : 'panel'} aria-label={title} onCancel={onClose} onClick={outside}>
    {drawer ? children : <div className="panel-body">
      <header><h2>{title}</h2><button className="bare icon" aria-label="Close" onClick={onClose}><X size={18} /></button></header>
      {children}
    </div>}
  </dialog>
}
/** A sheet from the bottom on a phone, a popover beside its button from 600 px. A drawer comes from the left and has its own head. */
export const Panel = ({ open, ...sheet }: PanelProps) => open ? <Sheet {...sheet} /> : null

export const useCall = (key: string): Pressed | undefined => useSyncExternalStore(calls.subscribe, () => calls.get().get(key))

type CallLineProps = { name: string; tab?: string; refused: string; unsure: string }
/** What Mak must know after a press. After an unsure one the terminal is the place to look. */
export const CallLine = ({ name, tab, refused, unsure }: CallLineProps) => {
  const call = useCall(name)?.call
  if (call?.kind !== 'refused' && call?.kind !== 'unconfirmed') return null
  return <div className="notice" role="status">
    <p className={`small ${call.kind === 'refused' ? 'error' : 'attention'}`}>{call.kind === 'refused' ? `${refused}: ${call.why}` : `${unsure} ${call.why}`}</p>
    {call.kind === 'unconfirmed' && tab !== undefined && <a className="button" href={terminal(tab)} target="_blank" rel="noopener">Open terminal</a>}
    <button className="bare icon" aria-label="Hide this message" onClick={() => endCall(name)}><X size={16} /></button>
  </div>
}

type ActButtonProps = { name: string; action: Action; shown: (call: Call) => boolean; busy?: string; onReply?: (reply: Reply) => void }
/** A button that the server prepared. `name` = its key in `calls`; buttons with one name never run at the same time. */
export const ActButton = ({ name, action, shown, busy = 'Sending…', onReply }: ActButtonProps) => {
  const now = running(useCall(name)), { act, label, tone } = action
  if (act.kind === 'unsupported') return <span className="act"><button className={tone} disabled>{label}</button><small className="muted small">{act.why}</small></span>
  const go = async () => { const reply = await press(name, label, act, {}, shown); if (reply !== null) onReply?.(reply) }
  return <button className={tone} disabled={now !== ''} onClick={() => void go()}>{now === label ? busy : label}</button>
}

export const Freshness = ({ fact, what }: { fact: Fact<unknown>; what: string }) => {
  const now = useNow(10), old = fact.kind === 'known' && fact.problem !== ''
  return <p className={`small ${old ? 'attention' : 'muted'}`}>{factWords(fact, what, now)}</p>
}

export const UseV1 = ({ tab }: { tab: Tab | undefined }) =>
  <form method="post" action="/mobile/ui" onSubmit={event => { if (!mayLeave(tab)) event.preventDefault() }}>
    <button className="bare" name="ui" value="v1">Switch back to v1</button>
  </form>

type RowProps = { title: string; line: string; end: string; tone: string; current: boolean; unseen: boolean; onClick: () => void }
export const Row = ({ title, line, end, tone, current, unseen, onClick }: RowProps) =>
  <button className={`row bare ${unseen ? 'unseen' : ''}`} aria-current={current || undefined} onClick={onClick}>
    <span className={`mark ${tone}`} aria-hidden="true" />
    <span className="row-title clip">{title}</span>
    <span className="row-end small muted">{unseen && <span className="new" role="img" aria-label="New reply" />}{end}</span>
    {line !== '' && <span className={`row-line small clip ${tone === 'error' ? tone : 'muted'}`}>{line}</span>}
  </button>

type BoundaryProps = { region: string; tab: string; children: ReactNode }
/** One region that throws never blanks the page. */
export class Boundary extends Component<BoundaryProps, { stopped: boolean }> {
  override state = { stopped: false }
  static getDerivedStateFromError() { return { stopped: true } }
  override render() {
    const { region, tab, children } = this.props
    if (!this.state.stopped) return children
    return <section className="stopped" role="alert" aria-label={region}>
      <p>This panel stopped.</p>
      <button onClick={() => this.setState({ stopped: false })}>Open it again</button>
      <a className="button" href={v1('chat', tab)}>Open in v1</a>
    </section>
  }
}
