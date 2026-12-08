import { Hourglass, Radar } from 'lucide-react'
import type { Pane, PaneWatch } from './api'
import { useNow } from './attention'
import { paneTitle } from './Sidebar'
import { TaskDot } from './TaskChips'
import { agoLabel } from './tasks'
import { waitStateLabel, waitingOn, waitingSummary, watchStateLabel } from './waitingOn'
import './HelperTabs.css'

function watchText(watch: PaneWatch, now: number) {
  const state = watchStateLabel(watch)
  const last = watch.last_event_at ? `last event ${agoLabel(watch.last_event_at, now)}` : 'no event yet'
  return state ? `${state} · ${last}` : last
}

/** Above the composer: the tabs this tab started that still work for it, and its watches (B1244). Each tab opens. */
export function WaitingLine({ pane, panes, onOpen }: { pane: Pane; panes: Pane[]; onOpen: (pane: Pane) => void }) {
  const now = useNow()
  const waiting = waitingOn(pane, panes)
  if (!waiting) return null
  const summary = waitingSummary(waiting)
  return <section className="waiting-line" aria-label={summary}>
    <span className="wait-head"><Hourglass size={13} aria-hidden="true" />Waiting on</span>
    <ul>
      {waiting.tabs.map(({ pane: child, state }) => {
        const name = paneTitle(child)
        return <li key={child.id}>
          <button type="button" className="wait-tab" onClick={() => onOpen(child)} aria-label={`Open ${name}, ${waitStateLabel[state]}`} title={`Open ${name}`}>
            <TaskDot state={state} /><span className="wait-name">{name}</span><span className={`wait-state ${state}`}>{waitStateLabel[state]}</span>
          </button>
        </li>
      })}
      {waiting.watches.map(watch => <li key={watch.id} className="wait-watch" title={`Watch ${watch.id}`}>
        <Radar size={12} aria-hidden="true" /><span className="wait-name">{watch.name}</span><span className="wait-state">{watchText(watch, now)}</span>
      </li>)}
    </ul>
  </section>
}
