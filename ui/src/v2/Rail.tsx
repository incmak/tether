// Beside a chat from 900 px: Home in small.
import { useEffect, useRef } from 'react'
import { Search } from 'lucide-react'
import Groups from './Groups'
import { Row, useNow } from './parts'
import { openHome, openPanel, openTab } from './place'
import type { Tab } from './types'
import { command, headline, since, span, turnWords } from './words'

type Props = { tabs: readonly Tab[]; waiting: readonly Tab[]; unseen: ReadonlySet<string>; current: string }
export default function Rail({ tabs, waiting, unseen, current }: Props) {
  const now = useNow(5), box = useRef<HTMLDivElement>(null)
  useEffect(() => { box.current?.querySelector('[aria-current]')?.scrollIntoView({ block: 'nearest' }) }, [current])
  return <nav className="rail" aria-label="Tabs">
    <header className="top">
      <button className="bare" aria-label={`Home. ${headline(waiting)}`} onClick={openHome}>{headline(waiting)}</button>
      <button className="bare icon" aria-label="Find a tab" onClick={() => openPanel(current, 'tabs')}><Search /></button>
    </header>
    <div className="scroll" ref={box}>
      <ul>{waiting.map(tab => <li key={tab.id}>
        <Row title={turnWords(tab, now).line} code={command(tab)} end={span(now - since(tab))} current={tab.id === current} onClick={() => openTab(tab.id)}>
          <b className="clip">{tab.project}</b><span className="clip">{tab.name}</span></Row></li>)}</ul>
      <Groups tabs={tabs} unseen={unseen} current={current} />
    </div>
  </nav>
}
