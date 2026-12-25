// All tabs: those that need Mak first, then each project in v1's order, its sleeping tabs in a fold.
import type { ReactNode } from 'react'
import { Row, useNow } from './parts'
import type { Tab } from './types'
import { AGENT, needsYou, turnWords } from './words'

export type Section = { title: string; tabs: readonly Tab[] }
const NEEDS = 'Needs you', FOLDS = 'tether-v2-fold:'
/** A question stops an agent, so questions come first. Then the oldest first. */
const urgency = (tab: Tab): number => tab.turn.kind === 'waiting' ? tab.turn.since - 1e12 : tab.need?.since ?? 0
export const sections = (tabs: Iterable<Tab>): Section[] => {
  const found = new Map<string, Tab[]>([[NEEDS, []]])
  for (const tab of [...tabs].sort((a, b) => a.order - b.order)) {
    const title = needsYou(tab) ? NEEDS : tab.project
    found.set(title, [...(found.get(title) ?? []), tab])
  }
  found.get(NEEDS)?.sort((a, b) => urgency(a) - urgency(b))
  return [...found].filter(([, rows]) => rows.length > 0).map(([title, rows]) => ({ title, tabs: rows }))
}

/** This device remembers a fold that Mak opened or closed. */
const Fold = ({ name, open, title, children }: { name: string; open: boolean; title: ReactNode; children: ReactNode }) =>
  <details open={(localStorage.getItem(FOLDS + name) ?? (open ? 'open' : 'closed')) === 'open'}
    onToggle={event => {
      if (event.target === event.currentTarget) localStorage.setItem(FOLDS + name, event.currentTarget.open ? 'open' : 'closed')
    }}>
    <summary className="small muted">{title}</summary>
    {children}
  </details>

type Props = { sections: readonly Section[]; current: string; unseen: ReadonlySet<string>; onPick: (tab: string) => void }
export default function TabList({ sections, current, unseen, onPick }: Props) {
  const now = useNow(5)
  const rows = (tabs: readonly Tab[], stacks: boolean) => <ul>{tabs.map((tab, at) => {
    const words = turnWords(tab, now), stack = stacks && tab.group !== '' && tab.group !== tabs[at - 1]?.group ? tab.group : ''
    return <li key={tab.id}>
      {stack !== '' && <h3 className="small muted clip">{stack}</h3>}
      <Row title={tab.name} line={words.line} end={AGENT[tab.agent]} tone={words.tone} unseen={unseen.has(tab.id)}
        current={tab.id === current} onClick={() => onPick(tab.id)} />
    </li>
  })}</ul>
  return <nav className="tabs" aria-label="Tabs">
    {sections.map(({ title, tabs }) => {
      if (title === NEEDS) return <section key={title}><h2 className="small attention">{title}</h2>{rows(tabs, false)}</section>
      const asleep = tabs.filter(tab => tab.turn.kind === 'asleep'), awake = tabs.filter(tab => tab.turn.kind !== 'asleep')
      return <section key={title}><Fold name={title} open title={<><h2 className="clip">{title}</h2><span>{tabs.length}</span></>}>
        {rows(awake, true)}
        {asleep.length > 0 && <Fold name={`${title}/asleep`} open={false} title={`Asleep (${asleep.length})`}>{rows(asleep, true)}</Fold>}
      </Fold></section>
    })}
  </nav>
}
