// The hub: the first tab that waits for Mak with its answers, then the others, then what the rest do.
import { useLayoutEffect, useRef, useState } from 'react'
import type { MouseEvent } from 'react'
import { flushSync } from 'react-dom'
import { ChevronRight, Ellipsis, LoaderCircle, Plus, Search, TriangleAlert } from 'lucide-react'
import Answer from './Answer'
import Groups, { Group } from './Groups'
import './home.css'
import { v1 } from './links'
import { Boundary, Row, useEarly, useNow } from './parts'
import { openPanel, openTab } from './place'
import type { Tab } from './types'
import { age, command, headline, turnWords } from './words'

const isAsk = (tab: Tab) => tab.turn.kind === 'waiting'
/** Three choices with a few words each stand side by side. */
const inOneRow = ({ turn }: Tab): boolean => turn.kind === 'waiting' && turn.prompt.kind === 'form' && turn.prompt.questions.every(({ options }) =>
  options.length === 3 && options.every(({ label, text }) => label.length <= 8 && text.length <= 30))

/** Which tab asks. */
const Who = ({ tab }: { tab: Tab }) => <><b className="clip">{tab.project}</b><span className="clip">{tab.name}</span></>

/** One waiting tab with its answers. The first one is the lead: it alone has the filled colour. */
const Tile = ({ tab, lead, now }: { tab: Tab; lead: boolean; now: number }) => <article className={`tile ${lead ? 'lead' : ''} ${inOneRow(tab) ? 'chips' : ''}`}>
  <button className="bare open" onClick={() => openTab(tab.id)}>
    <strong>{turnWords(tab, now).line}</strong>
    <span className="sub"><Who tab={tab} /><span className="num">{age(tab, now)}</span><ChevronRight aria-hidden="true" /></span>
  </button>
  <Boundary region="Question" tab={tab.id}><Answer tab={tab} where="tile" /></Boundary>
</article>

const still = matchMedia('(prefers-reduced-motion: reduce)')
type Early = (event: MouseEvent) => void
type Answered = { button: Element; at: number; tall: number }
/** After an answer the next tile comes up into the free place and takes the focus. For a moment no tap counts there. */
type TilesProps = { tiles: readonly Tab[]; shown: string; early: Early; wide: boolean; now: number }
const Tiles = ({ tiles, shown, early, wide, now }: TilesProps) => {
  const box = useRef<HTMLDivElement>(null), last = useRef<Answered>(null)
  useLayoutEffect(() => {
    const node = box.current, answered = last.current
    if (node === null || answered === null || answered.button.isConnected) return
    last.current = null
    const places = [...node.children], next = places[Math.min(answered.at, places.length - 1)], from = Math.max(24, answered.tall - node.offsetHeight)
    if (document.activeElement === document.body) (next?.querySelector<HTMLElement>('.open') ?? document.querySelector<HTMLElement>('.screen'))?.focus()
    if (!still.matches) for (const part of wide ? places.slice(answered.at) : [node, node.nextElementSibling])
      part?.animate([{ transform: `translateY(${from}px)` }, { transform: 'none' }], { duration: 240, easing: 'cubic-bezier(.2, .85, .25, 1)' })
  }, [shown, wide])
  const press = (event: MouseEvent<HTMLDivElement>) => {
    early(event)
    const { target: button, currentTarget: node } = event
    if (button instanceof Element) last.current = { button, at: [...node.children].findIndex(tile => tile.contains(button)), tall: node.offsetHeight }
  }
  return <div className="tiles" ref={box} onClickCapture={press}>{tiles.map((tab, at) => <Tile key={tab.id} tab={tab} lead={at === 0} now={now} />)}</div>
}

const Menu = () => <button className="bare icon" aria-label="Menu" onClick={() => openPanel('', 'menu')}><Ellipsis /></button>

/** What the others do. A tap goes to their group. */
const State = ({ tabs, now }: { tabs: readonly Tab[]; now: number }) => {
  const failed = tabs.filter(tab => turnWords(tab, now).tone === 'error').length, working = tabs.filter(tab => tab.turn.kind === 'working').length
  const jump = () => document.getElementById(failed > 0 ? 'Failed' : 'Working')?.scrollIntoView({ behavior: still.matches ? 'auto' : 'smooth' })
  return failed + working > 0 && <button className="bare" onClick={jump}>
    {failed > 0 && <span className="error"><TriangleAlert aria-hidden="true" />{failed} failed</span>}
    {working > 0 && <span><LoaderCircle className="spin" aria-hidden="true" />{working} working</span>}
  </button>
}

/** The box of All tabs in its place: a tap opens that page, ready to type. */
const find = () => { flushSync(() => openPanel('', 'tabs')); document.querySelector<HTMLElement>('.find input')?.focus() }
const Find = ({ dock }: { dock: boolean }) => <div className={dock ? 'dock box find' : 'box find'}>
  <button className="bare" onClick={find}><Search aria-hidden="true" />Find a tab</button>
  <a className="icon button bare" aria-label="New tab in v1" href={v1('new', '')}><Plus /></a>
</div>

let top = 0              // how far Mak had scrolled when he left Home
type Props = { tabs: readonly Tab[]; waiting: readonly Tab[]; unseen: ReadonlySet<string>; wide: boolean; full: boolean }
export default function Home({ tabs, waiting, unseen, wide, full }: Props) {
  const now = useNow(5), box = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => { box.current?.scrollTo(0, top) }, [])
  const tiles = waiting.filter((tab, at) => at === 0 || (wide && isAsk(tab))), left = waiting.filter(tab => !tiles.includes(tab)), todo = left.filter(tab => !isAsk(tab))
  const shown = tiles.map(({ id, turn, need }) => `${id} ${turn.kind === 'waiting' ? turn.prompt.id : need?.id ?? ''}`).join(), [first] = useState(shown), early = useEarly(shown)
  const row = (tab: Tab, big: boolean) => <li key={tab.id}>
    <Row title={turnWords(tab, now).line} big={big} code={command(tab)} end={age(tab, now)} onClick={() => openTab(tab.id)}><Who tab={tab} /></Row></li>
  return <main className="screen home" tabIndex={-1}>
    <div className="scroll" ref={box} onScroll={event => { top = event.currentTarget.scrollTop }}>
      <header className="top">
        <h1 aria-live="polite">{headline(waiting)}</h1>
        {wide && <Find dock={false} />}
        <button className="usage-pill" onClick={() => openPanel('', 'usage')}>{full && <TriangleAlert role="img" aria-label="A limit is almost used up" />}Usage</button>
        {wide && <Menu />}
      </header>
      <div className="state"><State tabs={tabs} now={now} />{!wide && <Menu />}</div>
      <Tiles tiles={tiles} shown={shown} early={early} wide={wide} now={now} />
      {/* After an answer the list moves up under the finger too. */}
      <div className="plane rest" onClickCapture={shown === first ? undefined : early}>
        <ul>{left.filter(isAsk).map(tab => row(tab, true))}</ul>
        {todo.length > 0 && <Group title="To do">{todo.map(tab => row(tab, false))}</Group>}
        <Groups tabs={tabs} unseen={unseen} current="" />
        {tabs.length === 0 && <p className="muted">No tabs yet.</p>}
      </div>
    </div>
    {!wide && <Find dock />}
  </main>
}
