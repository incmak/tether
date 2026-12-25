// All tabs by project, in v1's order. A tab keeps its place when its state changes, so Mak finds it where it was.
import { useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { ChevronDown, Plus, Search } from 'lucide-react'
import { v1 } from './links'
import { Mark, Page, Row, useNow } from './parts'
import { openTab } from './place'
import type { Tab } from './types'
import { needsYou, since, span } from './words'

const FOLDS = 'tether-v2-fold:'
/** This device remembers a fold that Mak opened or closed, if the fold has a name. */
export const Fold = ({ name, open, title, children }: { name: string; open: boolean; title: ReactNode; children: ReactNode }) =>
  <details open={(localStorage.getItem(FOLDS + name) ?? (open ? 'open' : 'closed')) === 'open'}
    onToggle={event => {
      if (name !== '' && event.target === event.currentTarget) localStorage.setItem(FOLDS + name, event.currentTarget.open ? 'open' : 'closed')
    }}>
    <summary>{title}<ChevronDown aria-hidden="true" /></summary>
    {children}
  </details>

export default function AllTabs({ tabs: all, unseen, current }: { tabs: readonly Tab[]; unseen: ReadonlySet<string>; current: string }) {
  const now = useNow(5), [find, setFind] = useState(''), words = find.toLowerCase().split(/\s+/), finding = find.trim() !== '', box = useRef<HTMLDivElement>(null)
  const found = all.filter(tab => words.every(word => `${tab.name} ${tab.group} ${tab.project}`.toLowerCase().includes(word)))
  useEffect(() => { box.current?.querySelector('[aria-current]')?.scrollIntoView({ block: 'center' }) }, [])
  const rows = (tabs: readonly Tab[]) => <ul>{tabs.map((tab, at) => <li key={tab.id}>
    {tab.group !== '' && tab.group !== tabs[at - 1]?.group && <h3 className="clip">{tab.group}</h3>}
    <Row title={tab.name} mark={<Mark tab={tab} now={now} />} end={since(tab) === 0 || tab.agent === 'shell' ? '' : span(now - since(tab))}
      heavy={needsYou(tab)} unseen={unseen.has(tab.id)} current={tab.id === current} onClick={() => openTab(tab.id)} />
  </li>)}</ul>
  const bar = <div className="dock find">
    <label><Search aria-hidden="true" /><input type="search" aria-label="Find a tab" placeholder="Find a tab" autoComplete="off" value={find} onChange={event => setFind(event.target.value)} /></label>
    <a className="icon button bare" aria-label="New tab in v1" href={v1('new', '')}><Plus /></a>
  </div>
  return <Page name="tabs" title="All tabs" dock={bar}><div ref={box}>
    {found.length === 0 && all.length > 0 && <p className="muted">No tab has this name.</p>}
    {[...Map.groupBy(found, tab => tab.project)].map(([project, tabs]) => {
      const asleep = finding ? [] : tabs.filter(tab => tab.turn.kind === 'asleep')
      return <Fold key={`${finding} ${project}`} name={finding ? '' : project} open title={<h2 className="clip">{project}</h2>}>
        {rows(tabs.filter(tab => !asleep.includes(tab)))}
        {asleep.length > 0 && <Fold name={`${project}/asleep`} open={false} title={<span className="muted">{asleep.length} asleep</span>}>{rows(asleep)}</Fold>}
      </Fold>
    })}
  </div></Page>
}
