// The top of a chat: which tab this is, what it does, and the way to the next one that needs Mak.
import { Ellipsis, Hand, Menu } from 'lucide-react'
import Icon from './Icon'
import { useNow } from './parts'
import { openPanel, openTab } from './place'
import type { Tab } from './types'
import { turnWords } from './words'

export default function Head({ tab, waiting, wide }: { tab: Tab; waiting: readonly Tab[]; wide: boolean }) {
  const { word, line, tone } = turnWords(tab, useNow(1)), others = waiting.filter(row => row !== tab), next = others[0]
  return <header className="chat-head">
    {!wide && <button className="bare icon" aria-label="All tabs" onClick={() => openPanel(tab.id, 'tabs')}><Menu size={24} /></button>}
    <div className="chat-title">
      <h1 className="clip">{tab.name}</h1>
      <p className="small muted"><Icon tab={tab} size={13} /><span className="clip">{tab.project}</span>
        <span className={`state clip ${tone === 'attention' || tone === 'error' ? tone : ''}`}>{tab.turn.kind === 'working' && <i className="spin" aria-hidden="true" />}{tone === 'attention' ? word : line}</span></p>
    </div>
    {next !== undefined && <button className="oldest" aria-label={`Open the next of ${others.length} that need you`} title={next.name} onClick={() => openTab(next.id)}><Hand size={16} />{others.length}</button>}
    <button className="bare icon" aria-label="Tab menu" onClick={() => openPanel(tab.id, 'tab')}><Ellipsis size={24} /></button>
  </header>
}
