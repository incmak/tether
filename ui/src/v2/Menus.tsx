// What the screens do not show: for a chat its other views, for Home the pages that stay in v1.
import { mayLeave, v1, v1Pages } from './links'
import { UseV1 } from './parts'
import { openPanel } from './place'
import type { Tab } from './types'

export const TabMenu = ({ tab }: { tab: Tab }) => {
  const leave = v1('chat', tab.id)
  return <div className="menu">
    {tab.agent !== 'shell' && <>
      <button className="bare" onClick={() => openPanel(tab.id, 'terminal')}>Terminal</button>
      <button className="bare" onClick={() => openPanel(tab.id, 'runs')}>Agents and tasks</button>
      <button className="bare" onClick={() => openPanel(tab.id, 'model')}>Model, effort and mode</button>
    </>}
    <button className="bare" onClick={() => openPanel(tab.id, 'usage')}>Usage</button>
    <a className="button bare" href={leave} onClick={event => { if (!mayLeave(tab)) event.preventDefault() }}>Rename, sleep or close in v1</a>
  </div>
}

export const HomeMenu = () => <div className="menu">
  <UseV1 tab={undefined} />
  <h3 className="muted">Open in v1</h3>
  <div className="pages">{v1Pages.map(page => <a key={page.href} className="button bare" href={page.href}>{page.label}</a>)}</div>
</div>
