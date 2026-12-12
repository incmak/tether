import { Hourglass, Radar, X } from 'lucide-react'
import type { Pane, PaneWatch } from './api'
import { useNow } from './attention'
import type { Anchor } from './hooks'
import { PopoverFrame, SheetFrame } from './ModelPicker'
import { pillAnchor } from './modelOptions'
import { paneTitle } from './Sidebar'
import { TaskDot } from './TaskChips'
import { agoLabel } from './tasks'
import { type WaitingOn, waitStateLabel, waitingBadge, waitingSummary, watchStateLabel } from './waitingOn'
import './HelperTabs.css'

function watchText(watch: PaneWatch, now: number) {
  const state = watchStateLabel(watch)
  const last = watch.last_event_at ? `last event ${agoLabel(watch.last_event_at, now)}` : 'no event yet'
  return state ? `${state} · ${last}` : last
}

/** A composer pill (B1248, after the agents pill): an hourglass and how many tabs and watches this tab waits on.
 * A tab that needs you, or one that stopped, marks the pill itself, so a closed pill never hides it. */
export function WaitingPill({ waiting, open, onToggle }: { waiting: WaitingOn; open: boolean; onToggle: (at: Anchor | true | false) => void }) {
  const { total, mark, label } = waitingBadge(waiting)
  return <button type="button" className={`pill wait-pill${mark ? ` ${mark}` : ''}`} aria-haspopup="dialog" aria-expanded={open} aria-label={label} title={label}
    onClick={event => onToggle(open ? false : pillAnchor(event.currentTarget))}>
    <Hourglass size={13} aria-hidden="true" />{mark && <TaskDot state={mark} />}{total}<span className="wait-pill-word">waiting</span>
  </button>
}

/** The list the pill opens: a popover above the message box on a wide screen, a bottom sheet on a phone.
 * Each started tab opens with one click; a watch shows its last event. Up and Down move between the tabs. */
export function WaitingList({ waiting, at, onOpen, onClose }: { waiting: WaitingOn; at?: Anchor; onOpen: (pane: Pane) => void; onClose: () => void }) {
  const now = useNow()
  const Shell = at ? PopoverFrame : SheetFrame
  const keys = (event: React.KeyboardEvent<HTMLElement>) => {
    if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return
    const rows = [...event.currentTarget.querySelectorAll<HTMLButtonElement>('.wait-rows > button')]
    if (!rows.length) return
    event.preventDefault()
    const index = rows.indexOf(document.activeElement as HTMLButtonElement)
    const step = event.key === 'ArrowDown' ? 1 : rows.length - 1
    rows[index < 0 ? (step === 1 ? 0 : rows.length - 1) : (index + step) % rows.length].focus()
  }
  return <Shell className="model-pop wait-pop" label={waitingSummary(waiting)} titleId="wait-pop-title" at={at} onClose={onClose} onKeyDown={keys}>
    <div className="model-pop-head">
      <h2 id="wait-pop-title">{waitingSummary(waiting)}</h2>
      {!at && <button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button>}
    </div>
    {waiting.tabs.length > 0 && <div className="wait-rows" role="group" aria-label="Tabs">
      {waiting.tabs.map(({ pane: child, state }) => {
        const name = paneTitle(child)
        return <button key={child.id} type="button" aria-label={`Open ${name}, ${waitStateLabel[state]}`} onClick={() => { onClose(); onOpen(child) }}>
          <TaskDot state={state} /><span className="wait-name">{name}</span><span className={`wait-state ${state}`}>{waitStateLabel[state]}</span>
        </button>
      })}
    </div>}
    {waiting.watches.length > 0 && <ul className="wait-watches" aria-label="Watches">
      {waiting.watches.map(watch => <li key={watch.id} className={watch.state === 'failed' ? 'failed' : undefined} title={`Watch ${watch.id}`}>
        <Radar size={14} aria-hidden="true" /><span className="wait-name">{watch.name}</span><span className="wait-state">{watchText(watch, now)}</span>
      </li>)}
    </ul>}
  </Shell>
}
