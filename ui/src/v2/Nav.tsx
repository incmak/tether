// The ways between the screens: a bar at the bottom of a phone, a rail at the left from 600 px.
import { Ellipsis, Gauge, House, MessageCircle, SquareTerminal } from 'lucide-react'
import { v1Pages } from './links'
import { UseV1 } from './parts'
import { lastTab, openHome, openPanel, openTab } from './place'
import type { PanelName, Place } from './place'
import type { Tab } from './types'
import './nav.css'

type Props = { here: Place; tabs: ReadonlyMap<string, Tab>; waiting: number; wide: boolean }
export default function Nav({ here, tabs, waiting, wide }: Props) {
  /** Chats and Terminal mean one chat: the open one, else the one that was open last. */
  const chat = [here.tab, lastTab()].find(id => tabs.has(id)) ?? tabs.keys().next().value ?? ''
  const at = here.panel === 'terminal' ? here.panel : here.tab === '' ? 'home' : 'chats'
  const panel = (name: PanelName) => () => { if (here.panel !== name) openPanel(name === 'terminal' ? chat : here.tab, name) }
  const items = [
    { id: 'home', label: 'Home', Mark: House, go: openHome },
    { id: 'chats', label: 'Chats', Mark: MessageCircle, go: () => openTab(chat) },
    { id: 'terminal', label: 'Terminal', Mark: SquareTerminal, go: panel('terminal') },
    { id: 'usage', label: 'Usage', Mark: Gauge, go: panel('usage') },
    { id: 'pages', label: 'More', Mark: Ellipsis, go: panel('pages') },
  ]
  return <nav className={wide ? 'rail' : 'phone-bar'} aria-label="Tether">
    {items.map(({ id, label, Mark, go }) =>
      <button key={id} className="bare" aria-current={id === at ? 'page' : undefined} disabled={chat === '' && (id === 'chats' || id === 'terminal')} onClick={go}>
        <span className="nav-mark"><Mark size={wide ? 20 : 22} aria-hidden="true" />{id === 'home' && waiting > 0 && <span className="nav-dot" role="img" aria-label={`${waiting} need you`} />}</span>
        {label}
      </button>)}
  </nav>
}

/** The pages that stay in v1. */
export const More = ({ tab }: { tab: Tab | undefined }) => <div className="menu">
  <UseV1 tab={tab} />
  {v1Pages.map(page => <a key={page.href} className="button" href={page.href}>{page.label}</a>)}
</div>
