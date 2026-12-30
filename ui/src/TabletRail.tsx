import { useState, type ReactNode } from 'react'
import { BellRing, ClipboardList, Compass, Factory, PanelLeft, Settings, SquareKanban, X } from 'lucide-react'
import type { Api, Pane } from './api'
import { useModal } from './hooks'
import { useBacklogNews } from './backlogNews'
import { PhoneNavigation, type PhoneNavigationProps } from './PhoneTabs'
import { RunningList, UsageSheet, runningPanes, runningSummary, type Session } from './Sidebar'
import { planUsageMeters, sidebarUsageRows, usageProblem, usePlanUsage, visibleSidebarUsageRows } from './usage'
import { useNow } from './attention'
import type { WorkLinks } from './WorkTrigger'
import './TabletRail.css'
import { shownWorking } from './paneState'
import type { CaptainLinks } from './captainState'

interface Props {
  api: Api
  navigation: PhoneNavigationProps
  panelOpen: boolean
  onTogglePanel: () => void
  catchUp: number
  sessions: Session[]
  selected?: string
  onOpenPane: (pane: Pane) => void
  onBacklog: () => void
  reminders: { due: number; onOpen: () => void }
  work?: WorkLinks
  captain?: CaptainLinks
  onFactory?: () => void
  usageOpen: boolean
  usageHidden: readonly string[]
  onOpenUsage: () => void
  onCloseUsage: () => void
  onSettings: () => void
}

function Badge({ count = 0 }: { count?: number }) {
  return count > 0 ? <span className="sidebar-backlog-new tablet-rail-badge" aria-hidden="true">{count > 99 ? '99+' : count}</span> : null
}

function RailItem({ label, nameLabel, figure, count, onClick }: { label: string; nameLabel?: string; figure: ReactNode; count?: number; onClick: () => void }) {
  return <button type="button" aria-label={nameLabel} data-ui-label={label} aria-haspopup="dialog" onClick={onClick}>
    <span className="tablet-rail-figure" aria-hidden="true">{figure}<Badge count={count} /></span>
    <span>{label}</span>
  </button>
}

function RunningSheet({ running, selected, onOpen, onClose }: { running: ReturnType<typeof runningPanes>; selected?: string; onOpen: (pane: Pane) => void; onClose: () => void }) {
  const modal = useModal(true, onClose)
  return <dialog {...modal} className="sheet tablet-running-sheet" aria-labelledby="tablet-running-title">
    <div className="sheet-heading"><h2 id="tablet-running-title">Running now</h2><button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button></div>
    {running.length ? <RunningList running={running} selected={selected} onOpen={pane => { onClose(); onOpen(pane) }} />
      : <p className="hint">No agent is working. All are idle.</p>}
  </dialog>
}

const NO_USAGE = { claude: null, codex: null, gemini: null }

export function TabletRail({ api, navigation, panelOpen, onTogglePanel, catchUp, sessions, selected, onOpenPane, onBacklog, reminders, work, captain, onFactory, usageOpen, usageHidden, onOpenUsage, onCloseUsage, onSettings }: Props) {
  const { open, fresh } = useBacklogNews(api)
  const usage = usePlanUsage(api)
  const [showRunning, setShowRunning] = useState(false)
  const hasAgents = sessions.some(session => session.panes.some(pane => pane.agent !== 'shell'))
  const running = runningPanes(sessions)
  const working = running.filter(item => shownWorking(item.pane)).length
  const runningTone = running.length > working ? 'attention' : working ? 'working' : ''
  // The highest of the visible agents' headline figures, matching the desktop rail.
  const now = useNow()
  const meters = planUsageMeters(usage.data, now, usageHidden)
  const figures = meters.flatMap(meter => meter.used ?? [])
  const highest = figures.length ? Math.max(...figures) : null
  const top = meters.find(meter => meter.used === highest)
  const problem = top && usageProblem(usage.data, top.id, now)
  const allUsageHidden = sidebarUsageRows(usage.data).length > 0 && visibleSidebarUsageRows(usage.data, usageHidden).length === 0

  return <>
    <nav className="tablet-rail" aria-label="Tether">
      <div className="tablet-rail-panel">
        <button type="button" aria-label={!panelOpen && catchUp ? `Sessions panel, ${catchUp} in Catch up` : 'Sessions panel'}
          aria-expanded={panelOpen} aria-controls="tablet-sessions" onClick={onTogglePanel}>
          <span className="tablet-rail-figure" aria-hidden="true">
            <PanelLeft size={18} />
            {!panelOpen && <Badge count={catchUp} />}
          </span>
        </button>
      </div>
      <PhoneNavigation {...navigation} rail />
      <span className="tablet-rail-divider" aria-hidden="true" />
      <RailItem label="Backlog" nameLabel={['Backlog', fresh.length && `${fresh.length} new`, open && `${open} open`].filter(Boolean).join(', ')}
        figure={<ClipboardList size={20} />} count={fresh.length} onClick={onBacklog} />
      <RailItem label="Reminders" nameLabel={reminders.due ? `Reminders, ${reminders.due} due` : undefined}
        figure={<BellRing size={20} />} count={reminders.due} onClick={reminders.onOpen} />
      {work && <RailItem label="Board" nameLabel={['Work board', work.asking && `${work.asking} need you`, work.open && `${work.open} open`].filter(Boolean).join(', ')}
        figure={<SquareKanban size={20} />} count={work.asking} onClick={work.onOpen} />}
      {captain && <RailItem label="Captain" nameLabel={captain.waiting ? `Captain, ${captain.waiting} need you` : 'Captain'} figure={<Compass size={20} />} count={captain.waiting} onClick={captain.onOpen} />}
      {onFactory && <RailItem label="Factory" nameLabel="Factory view" figure={<Factory size={20} />} onClick={onFactory} />}
      <span className="tablet-rail-spacer" aria-hidden="true" />
      {hasAgents && <RailItem label="Running" nameLabel={`Running now: ${runningSummary(running)}`}
        figure={<><span className={`running-mark ${runningTone}`} />{working}</>} onClick={() => setShowRunning(true)} />}
      {!allUsageHidden && <RailItem label="Used" nameLabel={highest === null ? 'Plan usage' : `Plan usage, highest ${highest}% used${problem ? `. ${top?.name}: ${problem}` : ''}`}
        figure={highest === null ? '–' : <span className={top?.tone === 'stale' ? 'tablet-rail-stale' : highest >= 80 ? 'tablet-rail-attention' : undefined}>{highest}%</span>} onClick={onOpenUsage} />}
      <RailItem label="Settings" figure={<Settings size={20} />} onClick={onSettings} />
    </nav>
    {hasAgents && showRunning && <RunningSheet running={running} selected={selected} onOpen={onOpenPane} onClose={() => setShowRunning(false)} />}
    {usageOpen && <UsageSheet data={usage.data ?? NO_USAGE} api={api} onDone={usage.refresh} onClose={onCloseUsage} error={usage.error} pending={usage.loading} />}
  </>
}
