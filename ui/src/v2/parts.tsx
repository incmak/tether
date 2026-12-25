// The parts that every region shares.
import { Component, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import type { MouseEvent, ReactNode } from 'react'
import { ArrowLeft, Check, CircleHelp, LoaderCircle, MessageCircle, Moon, SquareTerminal, TriangleAlert, X } from 'lucide-react'
import { calls, endCall, justPressed, press, running } from './calls'
import type { Call, Pressed } from './calls'
import { mayLeave, terminal, v1 } from './links'
import { back } from './place'
import type { Action, Fact, Tab } from './types'
import type { Reply } from './wire'
import { factWords, turnWords } from './words'

const ticks = new Set<() => void>()
setInterval(() => ticks.forEach(tick => tick()), 1000)
const everySecond = (tick: () => void) => { ticks.add(tick); return () => { ticks.delete(tick) } }
/** The time in seconds. It moves, and draws again, only every `seconds`. */
export const useNow = (seconds: number): number =>
  useSyncExternalStore(everySecond, () => Math.floor(Date.now() / 1000 / seconds) * seconds)

/** For an answer that has just appeared, or a list that has just changed (`shown`): a tap that was meant for what stood here before does nothing. */
export const useEarly = (shown = '', settle = 400) => {
  const ready = useRef(0)
  useLayoutEffect(() => { ready.current = Date.now() + (justPressed() ? Math.max(settle, 1000) : settle) }, [shown, settle])
  return (event: MouseEvent) => {
    if (Date.now() > ready.current) return
    event.preventDefault()
    event.stopPropagation()
  }
}

/** A button that goes away takes the focus with it. When `at` changes, `take` gets the lost focus, so the next key press starts there. */
export const useFocus = (at: string, take: () => HTMLElement | null | undefined) => {
  const last = useRef(at)
  useEffect(() => {
    if (last.current !== at && document.activeElement?.matches('body, :disabled') !== false) take()?.focus()
    last.current = at
  })
}

/** The place of a tab in the queue (0 = not in it), and its neighbours. The queue goes round. An answered tab keeps its place, so Next goes on from there. */
export const useStep = (waiting: readonly Tab[], tab: Tab): { at: number; next: Tab | undefined; prev: Tab | undefined } => {
  const at = waiting.indexOf(tab) + 1, [last, setLast] = useState(at)
  if (at > 0 && at !== last) setLast(at)
  const other = (index: number) => { const found = waiting.at(index); return found === tab ? undefined : found }
  return { at, next: other((at > 0 ? at : Math.max(0, last - 1)) % Math.max(1, waiting.length)), prev: other((at || last || 1) - 2) }
}

// A panel opens beside the button that was pressed, or beside the button of the menu that led to it. A key press has no button: the panel is then in the middle.
let pressed: Element | null = null
addEventListener('click', ({ target }) => {
  const button = target instanceof Element ? target.closest('button, a') : null
  if (!button?.closest('dialog')) pressed = button
}, true)
addEventListener('keydown', () => { pressed = null }, true)

const place = (dialog: HTMLDialogElement, button: Element) => {
  const { left, top, bottom } = button.getBoundingClientRect(), above = top > innerHeight / 2
  dialog.style.setProperty('--left', `${Math.max(8, Math.min(left, innerWidth - 508))}px`)
  dialog.style.setProperty('--top', above ? 'auto' : `${bottom + 6}px`)
  dialog.style.setProperty('--bottom', above ? `${innerHeight - top + 6}px` : 'auto')
  dialog.style.setProperty('--room', `${(above ? top : innerHeight - bottom) - 14}px`)
  dialog.dataset['placed'] = above ? 'above' : 'below'
}
type PanelProps = { title: string; open: boolean; onClose: () => void; children: ReactNode }
const Sheet = ({ title, onClose, children }: Omit<PanelProps, 'open'>) => {
  const dialog = useRef<HTMLDialogElement>(null), early = useEarly()
  useLayoutEffect(() => {
    const node = dialog.current
    if (node === null) return
    const button = pressed, beside = () => { if (button?.isConnected) place(node, button) }
    beside()
    node.showModal()
    addEventListener('resize', beside)
    return () => { removeEventListener('resize', beside); node.close() }      // close gives the focus back
  }, [])
  const outside = (event: MouseEvent) => { if (event.target === dialog.current) onClose() }
  return <dialog ref={dialog} aria-label={title} onCancel={onClose} onClickCapture={early} onClick={outside}>
    <div className="sheet">
      <header><h2>{title}</h2><button className="bare icon" aria-label="Close" onClick={onClose}><X /></button></header>
      {children}
    </div>
  </dialog>
}
/** A sheet from the bottom on a phone, a popover beside its button from 900 px. */
export const Panel = ({ open, ...sheet }: PanelProps) => open ? <Sheet {...sheet} /> : null

/** A whole page with a way back. `dock` stands over the end of the page. */
export const Page = ({ name, title, dock, children }: { name: string; title: string; dock?: ReactNode; children: ReactNode }) =>
  <main className={`screen page ${name}`} tabIndex={-1}>
    <header className="top"><button className="bare icon" aria-label="Back" onClick={back}><ArrowLeft /></button><h1>{title}</h1></header>
    <div className="scroll">{children}</div>
    {dock}
  </main>

export const useCall = (key: string): Pressed | undefined => useSyncExternalStore(calls.subscribe, () => calls.get().get(key))

type CallLineProps = { name: string; tab?: string; refused: string; unsure: string }
/** What Mak must know after a press. After an unsure one the terminal is the place to look. */
export const CallLine = ({ name, tab, refused, unsure }: CallLineProps) => {
  const call = useCall(name)?.call, box = useRef<HTMLDivElement>(null)
  useFocus(call?.kind ?? '', () => box.current)         // the pressed button was off while it worked
  if (call?.kind !== 'refused' && call?.kind !== 'unconfirmed') return null
  return <div className="notice" role="status" ref={box} tabIndex={-1}>
    <p className={call.kind === 'refused' ? 'error' : 'attention'}>{call.kind === 'refused' ? `${refused}: ${call.why}` : `${unsure} ${call.why}`}</p>
    {call.kind === 'unconfirmed' && tab !== undefined && <a className="button" href={terminal(tab)} target="_blank" rel="noopener">Open terminal</a>}
    <button className="bare icon" aria-label="Hide this message" onClick={() => endCall(name)}><X /></button>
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
  const now = useNow(10), problem = fact.kind === 'known' ? fact.problem.replace(/\.$/, '') : ''
  return <p className={`small ${fact.kind === 'unknown' && fact.why !== '' ? 'error' : 'muted'}`}>{problem !== '' && <span className="error">{problem}. </span>}{factWords(fact, what, now)}</p>
}

export const UseV1 = ({ tab }: { tab: Tab | undefined }) =>
  <form method="post" action="/mobile/ui" onSubmit={event => { if (!mayLeave(tab)) event.preventDefault() }}>
    <button name="ui" value="v1">Switch back to v1</button>
  </form>

/** What a tab does, as a picture. */
export const Mark = ({ tab, now }: { tab: Tab; now: number }) => {
  const { tone } = turnWords(tab, now)
  if (tone === 'attention') return <MessageCircle className="mark attention" fill="currentColor" aria-hidden="true" />
  if (tone === 'error') return <TriangleAlert className="mark error" aria-hidden="true" />
  if (tab.turn.kind === 'working') return <LoaderCircle className="mark spin" aria-hidden="true" />
  if (tab.turn.kind === 'asleep') return <Moon className="mark" aria-hidden="true" />
  if (tab.turn.kind === 'unknown') return <CircleHelp className="mark" aria-hidden="true" />
  if (tab.agent === 'shell') return <SquareTerminal className="mark" aria-hidden="true" />
  return <Check className="mark" aria-hidden="true" />
}

type RowProps = { title: string; mark?: ReactNode; end?: string; big?: boolean; heavy?: boolean; code?: string; current?: boolean; unseen?: boolean; onClick: () => void; children?: ReactNode }
/** One tab in a list. The whole row opens it. `mark` stands before the title, `children` below it. */
export const Row = ({ title, mark, end = '', big = false, heavy = false, code = '', current = false, unseen = false, onClick, children }: RowProps) =>
  <button className={`bare row ${big ? 'big' : ''} ${heavy ? 'heavy' : ''} ${mark === undefined ? '' : 'marked'}`} aria-current={current || undefined} onClick={onClick}>
    {mark}
    <b>{title}</b>
    <span className="end">{unseen && <span className="new" role="img" aria-label="New reply" />}{end}</span>
    {code !== '' && <code className="clip">{code}</code>}
    {children !== undefined && <span className="sub">{children}</span>}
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
