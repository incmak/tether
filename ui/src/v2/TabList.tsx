// All tabs by project, in v1's order. A tab keeps its place when its state changes, so Mak finds it where it was.
import { useEffect, useRef } from 'react'
import type { ReactNode } from 'react'
import { Row, useNow } from './parts'
import type { Tab } from './types'
import { needsYou, since, span, turnWords } from './words'

const FOLDS = 'tether-v2-fold:'
/** This device remembers a fold that Mak opened or closed. */
const Fold = ({ name, open, title, children }: { name: string; open: boolean; title: ReactNode; children: ReactNode }) =>
  <details open={(localStorage.getItem(FOLDS + name) ?? (open ? 'open' : 'closed')) === 'open'}
    onToggle={event => {
      if (event.target === event.currentTarget) localStorage.setItem(FOLDS + name, event.currentTarget.open ? 'open' : 'closed')
    }}>
    <summary>{title}</summary>
    {children}
  </details>

type Props = { tabs: readonly Tab[]; finding: boolean; current: string; unseen: ReadonlySet<string>; onPick: (tab: string) => void }
export default function TabList({ tabs: all, finding, current, unseen, onPick }: Props) {
  const now = useNow(5), box = useRef<HTMLElement>(null)
  useEffect(() => { box.current?.querySelector('[aria-current]')?.scrollIntoView({ block: 'nearest' }) }, [current])
  const rows = (tabs: readonly Tab[]) => <ul>{tabs.map((tab, at) => {
    const { line, tone } = turnWords(tab, now), from = since(tab)
    return <li key={tab.id}>
      {tab.group !== '' && tab.group !== tabs[at - 1]?.group && <h3 className="small muted clip">{tab.group}</h3>}
      <Row title={tab.name} line={needsYou(tab) || tone === 'error' ? line : ''} end={from === 0 || tab.agent === 'shell' ? '' : span(now - from)} tone={tone}
        unseen={unseen.has(tab.id)} current={tab.id === current} onClick={() => onPick(tab.id)} />
    </li>
  })}</ul>
  return <nav ref={box} className="tabs" aria-label="Tabs">
    {[...Map.groupBy(all, tab => tab.project)].map(([project, tabs]) => {
      const asleep = finding ? [] : tabs.filter(tab => tab.turn.kind === 'asleep')
      return <Fold key={project} name={project} open title={<h2 className="clip">{project}</h2>}>
        {rows(tabs.filter(tab => !asleep.includes(tab)))}
        {asleep.length > 0 && <Fold name={`${project}/asleep`} open={false} title={<span className="small muted">{asleep.length} asleep</span>}>{rows(asleep)}</Fold>}
      </Fold>
    })}
  </nav>
}
