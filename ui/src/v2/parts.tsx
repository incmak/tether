// The parts that every region shares.
import { Component, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import type { MouseEvent, ReactNode } from 'react'
import { X } from 'lucide-react'
import { v1 } from './links'
import { send } from './post'
import type { Action, Fact } from './types'
import type { Body, Reply } from './wire'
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
type PanelProps = { title: string; open: boolean; onClose: () => void; children: ReactNode }
const Sheet = ({ title, onClose, children }: Omit<PanelProps, 'open'>) => {
  const dialog = useRef<HTMLDialogElement>(null)
  useLayoutEffect(() => {
    const node = dialog.current
    if (node === null) return
    if (pressed !== null) place(node, pressed)
    node.showModal()
    return () => node.close()                                 // gives the focus back
  }, [])
  const outside = (event: MouseEvent) => { if (event.target === dialog.current) onClose() }
  return <dialog ref={dialog} className="panel" aria-label={title} onCancel={onClose} onClick={outside}>
    <div className="panel-body">
      <header><h2>{title}</h2><button className="bare icon" aria-label="Close" onClick={onClose}><X size={18} /></button></header>
      {children}
    </div>
  </dialog>
}
/** A sheet from the bottom on a phone, a popover beside its button from 600 px. */
export const Panel = ({ open, ...sheet }: PanelProps) => open ? <Sheet {...sheet} /> : null

export const ActButton = ({ action, add = {}, onReply }: { action: Action; add?: Body; onReply: (reply: Reply) => void }) => {
  const [sending, setSending] = useState(false)
  const { act, label, tone } = action
  if (act.kind === 'unsupported') return <span className="act"><button className={tone} disabled>{label}</button><small className="muted small">{act.why}</small></span>
  const press = async () => {
    setSending(true)
    const reply = await send(act, add)
    setSending(false)
    onReply(reply)
  }
  return <button className={tone} disabled={sending} onClick={() => void press()}>{sending ? 'Sending…' : label}</button>
}

export const Freshness = ({ fact, what }: { fact: Fact<unknown>; what: string }) => {
  const now = useNow(10), old = fact.kind === 'known' && fact.problem !== ''
  return <p className={`small ${old ? 'attention' : 'muted'}`}>{factWords(fact, what, now)}</p>
}

type RowProps = { title: string; line: string; end: string; tone: string; current?: boolean; onClick: () => void }
export const Row = ({ title, line, end, tone, current = false, onClick }: RowProps) =>
  <button className="row bare" aria-current={current || undefined} onClick={onClick}>
    <span className={`mark ${tone}`} aria-hidden="true" />
    <span className="row-title clip">{title}</span>
    <span className="row-end small muted">{end}</span>
    <span className={`row-line small clip ${tone === 'attention' || tone === 'error' ? tone : 'muted'}`}>{line}</span>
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
