import { ClipboardList } from 'lucide-react'
import type { Api } from './api'
import { useBacklogNews } from './backlogNews'
import { useOutbox } from './outbox'

/** The sidebar's way in: how many items are open, and how many agents added since you last looked. */
export function BacklogButton({ api, onOpen }: { api: Api; onOpen: () => void }) {
  const { open, fresh } = useBacklogNews(api)
  const entries = useOutbox('projects')
  const waiting = entries.filter(entry => entry.state === 'pending').length
  const failed = entries.length - waiting
  const label = ['Backlog', open && `${open} open`, fresh.length && `${fresh.length} new from agents`, waiting && `${waiting} waiting`, failed && `${failed} not sent`].filter(Boolean).join(', ')
  return <button type="button" className="sidebar-backlog" aria-label={label} onClick={onOpen}>
    <ClipboardList size={16} aria-hidden="true" /><span>Backlog</span>
    {fresh.length > 0 && <span className="sidebar-backlog-new" title={`${fresh.length} new from agents`}>{fresh.length} new</span>}
    {open > 0 && <span className="sidebar-backlog-count">{open}</span>}
    {waiting > 0 && <span className="sidebar-backlog-count">+{waiting} waiting</span>}
    {failed > 0 && <span className="sidebar-backlog-count">{failed} not sent</span>}
  </button>
}

/** Home's line about items agents added since you last looked. Nothing new: no line. */
export function BacklogNews({ api, onOpen }: { api: Api; onOpen: () => void }) {
  const { fresh } = useBacklogNews(api)
  if (!fresh.length) return null
  const shown = fresh.slice(-3).reverse()
  return <section className="home-backlog" aria-label="New backlog items">
    <ClipboardList size={15} aria-hidden="true" />
    <span className="home-backlog-title">{fresh.length} new in backlog</span>
    <ul>{shown.map(item => <li key={item.id}><span className="backlog-ref">{item.ref}</span><span className="home-backlog-text" title={item.text}>{item.text}</span></li>)}</ul>
    <button type="button" className="ghost sm" onClick={onOpen}>Open backlog</button>
  </section>
}
