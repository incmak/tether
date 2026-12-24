// All tabs: those that need Mak first, then each project in v1's order.
import { Row, useNow } from './parts'
import type { Tab } from './types'
import { AGENT, turnWords } from './words'

export type Section = { title: string; tabs: readonly Tab[] }
const NEEDS = 'Needs you'
export const sections = (tabs: Iterable<Tab>): Section[] => {
  const found = new Map<string, Tab[]>([[NEEDS, []]])
  for (const tab of [...tabs].sort((a, b) => a.order - b.order)) {
    const title = tab.turn.kind === 'waiting' ? NEEDS : tab.project
    found.set(title, [...(found.get(title) ?? []), tab])
  }
  return [...found].filter(([, rows]) => rows.length > 0).map(([title, rows]) => ({ title, tabs: rows }))
}

type Props = { sections: readonly Section[]; current: string; onPick: (tab: string) => void }
export default function TabList({ sections, current, onPick }: Props) {
  const now = useNow(5)
  return <nav className="tabs" aria-label="Tabs">
    {sections.map(({ title, tabs }) => <section key={title}>
      <h2 className={`small ${title === NEEDS ? 'attention' : 'muted'}`}>{title}</h2>
      <ul>{tabs.map((tab, at) => {
        const words = turnWords(tab, now)
        const stack = title !== NEEDS && tab.group !== '' && tab.group !== tabs[at - 1]?.group ? tab.group : ''
        return <li key={tab.id}>
          {stack !== '' && <h3 className="small muted clip">{stack}</h3>}
          <Row title={tab.name} line={words.line} end={AGENT[tab.agent]} tone={words.tone}
            current={tab.id === current} onClick={() => onPick(tab.id)} />
        </li>
      })}</ul>
    </section>)}
  </nav>
}
