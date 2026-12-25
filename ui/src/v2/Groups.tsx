// The tabs that do not wait for Mak, by what they do. Home and the rail both draw this.
import type { ReactNode } from 'react'
import { Clock } from 'lucide-react'
import { Fold } from './AllTabs'
import { Mark, Row, useNow } from './parts'
import { openPanel, openTab } from './place'
import { markSeen } from './seen'
import type { Tab } from './types'
import { age, needsYou, since, turnWords } from './words'

export const Group = ({ title, action, children }: { title: string; action?: ReactNode; children: ReactNode }) =>
  <section className="group" id={title}><header><h2>{title}</h2>{action}</header><ul>{children}</ul></section>

const RECENT = 5         // finished tabs shown before "Show all"
type Kind = 'Failed' | 'State not known' | 'New replies' | 'Working' | 'Later' | 'Finished' | 'Asleep' | ''
/** Every tab is in one group. '' = a shell or a chat with no reply yet: only All tabs shows it. */
const kindOf = (tab: Tab, now: number, unseen: boolean): Kind => {
  if (needsYou(tab)) return ''
  if (tab.turn.kind === 'working') return 'Working'
  if (turnWords(tab, now).tone === 'error') return 'Failed'
  if (tab.need !== null) return 'Later'
  if (tab.turn.kind === 'asleep') return 'Asleep'
  if (tab.turn.kind === 'unknown') return 'State not known'
  if (unseen) return 'New replies'
  return tab.turn.kind === 'idle' && tab.turn.last !== 'none' ? 'Finished' : ''
}

type Props = { tabs: readonly Tab[]; unseen: ReadonlySet<string>; current: string }
export default function Groups({ tabs, unseen, current }: Props) {
  const now = useNow(5), groups = Map.groupBy(tabs, tab => kindOf(tab, now, unseen.has(tab.id))), of = (kind: Kind) => groups.get(kind) ?? []
  const rows = (kind: Kind, under: (tab: Tab) => ReactNode, list = of(kind)) => list.map(tab => <li key={tab.id}>
    <Row title={tab.name} end={age(tab, now)} current={tab.id === current} onClick={() => openTab(tab.id)}>{under(tab)}</Row></li>)
  const group = (kind: Kind, under: (tab: Tab) => ReactNode, action?: ReactNode) => of(kind).length > 0 && <Group title={kind} action={action}>{rows(kind, under)}</Group>
  const finished = of('Finished').toSorted((a, b) => since(b) - since(a))
  return <>
    {group('Failed', tab => <><Mark tab={tab} now={now} /><span className="clip">{turnWords(tab, now).line}</span></>)}
    {group('State not known', tab => <><Mark tab={tab} now={now} /><span className="clip">{turnWords(tab, now).line}</span></>)}
    {group('New replies', tab => tab.project, <button className="bare" onClick={() => markSeen(of('New replies'))}>Mark all read</button>)}
    {group('Working', tab => <><Mark tab={tab} now={now} />{tab.project}</>)}
    {group('Later', tab => <><Clock aria-hidden="true" /><span className="clip">{tab.need?.text}</span></>)}
    {finished.length > 0 && <Group title="Finished" action={finished.length > RECENT && <button className="bare" onClick={() => openPanel(current, 'tabs')}>Show all</button>}>{rows('Finished', tab => tab.project, finished.slice(0, RECENT))}</Group>}
    {of('Asleep').length > 0 && <div className="group"><Fold name="/Asleep" open={false} title={<h2>Asleep</h2>}><ul>{rows('Asleep', tab => tab.project)}</ul></Fold></div>}
  </>
}
