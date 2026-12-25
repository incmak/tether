// The first screen: what waits for Mak, then what works, then the replies that he has not seen.
import { useState } from 'react'
import type { ReactNode } from 'react'
import { Menu, Plus } from 'lucide-react'
import Icon from './Icon'
import { v1 } from './links'
import { Row, useNow } from './parts'
import { openPanel } from './place'
import { markSeen } from './seen'
import type { Tab } from './types'
import { queue, since, span, turnWords } from './words'

const FIRST = 5          // so that the groups below the to-dos stay in reach
const Card = ({ tab, now, onPick }: { tab: Tab; now: number; onPick: (tab: string) => void }) =>
  <li><button className="card" onClick={() => onPick(tab.id)}>
    <span className="card-top small muted"><Icon tab={tab} size={14} /><span className="clip">{tab.project}</span><b className="attention">{span(now - since(tab))}</b></span>
    <strong>{tab.name}</strong>
    <span className="card-text small">{turnWords(tab, now).line}</span>
  </button></li>

const Group = ({ title, action, children }: { title: string; action?: ReactNode; children: ReactNode }) =>
  <section><header><h2>{title}</h2>{action}</header><ul>{children}</ul></section>

type Props = { tabs: readonly Tab[]; unseen: ReadonlySet<string>; wide: boolean; onPick: (tab: string) => void }
export default function Home({ tabs, unseen, wide, onPick }: Props) {
  const now = useNow(5), [all, setAll] = useState(false), waiting = queue(tabs)
  const questions = waiting.filter(tab => tab.turn.kind === 'waiting'), todo = waiting.filter(tab => tab.turn.kind !== 'waiting')
  const rest = tabs.filter(tab => !waiting.includes(tab)), working = rest.filter(tab => tab.turn.kind === 'working')
  const later = rest.filter(tab => tab.need?.later === true && tab.turn.kind !== 'working')
  const replies = rest.filter(tab => unseen.has(tab.id) && !later.includes(tab))
  const cards = (rows: readonly Tab[]) => rows.map(tab => <Card key={tab.id} tab={tab} now={now} onPick={onPick} />)
  const lines = (rows: readonly Tab[], line: (tab: Tab) => string) => rows.map(tab => <li key={tab.id}>
    <Row title={tab.name} line={line(tab)} end={span(now - since(tab))} tone={turnWords(tab, now).tone} current={false} unseen={false} onClick={() => onPick(tab.id)} /></li>)
  if (tabs.length === 0) return <p className="empty">No tabs yet. <a className="button" href={v1('new', '')}>New tab in v1</a></p>
  return <>
    <header className="home-head">
      {!wide && <button className="bare icon" aria-label="All tabs" onClick={() => openPanel('', 'tabs')}><Menu size={24} /></button>}
      <h1>{waiting.length === 0 ? 'Nothing needs you' : `${waiting.length} ${waiting.length === 1 ? 'needs' : 'need'} you`}</h1>
      {!wide && <a className="icon" aria-label="New tab in v1" href={v1('new', '')}><Plus size={22} /></a>}
    </header>
    <div className="home-groups">
      {questions.length > 0 && <Group title="Questions">{cards(questions)}</Group>}
      {todo.length > 0 && <Group title="To do">
        {cards(all ? todo : todo.slice(0, FIRST))}
        {!all && todo.length > FIRST && <li><button className="bare more" onClick={() => setAll(true)}>Show {todo.length - FIRST} more</button></li>}
      </Group>}
      {replies.length > 0 && <Group title="New replies" action={<button className="bare small" onClick={() => markSeen(replies)}>Mark all read</button>}>
        {lines(replies, tab => turnWords(tab, now).tone === 'error' ? turnWords(tab, now).line : tab.project)}</Group>}
      {working.length > 0 && <Group title="Working">{lines(working, tab => tab.project)}</Group>}
      {later.length > 0 && <Group title="Later">{lines(later, tab => tab.need?.text ?? '')}</Group>}
    </div>
  </>
}
