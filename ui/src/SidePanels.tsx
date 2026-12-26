import { Loading } from './Skeleton'
import { useCallback } from 'react'
import { Gauge, Terminal } from 'lucide-react'
import { TextMessagePartProvider } from '@assistant-ui/react'
import type { ChatData, LiveState } from './api'
import { usePolling } from './hooks'
import { Markdown } from './Messages'
import type { PanelBodyProps } from './panels'
import { agentNames, paneTitle } from './Sidebar'
import { fmtTime, useTetherZone } from './zone'
import { useTaskStop } from './taskStop'
import { ageText } from './usage'
import { useNow } from './attention'

/** The focused pane's background shells and monitors (Claude only), with Stop for a running shell or monitor. */
export function TasksPanel({ api, pane }: PanelBodyProps) {
  useTetherZone()
  const now = useNow()
  const claude = pane.agent === 'claude'
  const fetcher = useCallback((signal: AbortSignal): Promise<LiveState> => claude ? api<LiveState>(`live?session=${encodeURIComponent(pane.id)}`, undefined, signal) : Promise.resolve({ goal: null, tasks: [] }), [api, pane.id, claude])
  const { data, error, asOf, refresh } = usePolling(fetcher, 5000)
  const { stopped, button: stopButton, messages: stopMessages } = useTaskStop(api, pane, data, refresh)
  const tasks = data ? [...data.tasks.filter(task => task.state === 'running').reverse(), ...data.tasks.filter(task => task.state !== 'running').reverse().slice(0, 5)] : []
  return <div className="panel-scroll">
    <p className="panel-for">For {paneTitle(pane)}</p>
    {stopMessages}
    {data && error && <p className="live-meta" role="status">Could not refresh: {error}{asOf ? ` Last read ${ageText((now - asOf / 1000))}.` : ''}</p>}
    {!claude ? <p className="live-empty">Background tasks show for Claude chats. This pane runs {agentNames[pane.agent]}.</p>
      : !data ? error ? <p className="live-empty" role="alert">Could not load: {error}</p> : <Loading className="live-empty" />
      : !tasks.length ? <p className="live-empty">No background tasks in this conversation.</p>
      : <ul className="live-tasks">{tasks.map(task => <li key={task.id}>
          <p className="live-task-title">{task.kind === 'monitor' ? <Gauge size={15} /> : <Terminal size={15} />}<strong>{task.title || task.command}</strong></p>
          <p className="live-meta">{task.kind === 'monitor' ? 'Monitor' : 'Shell'} · {stopped.has(task.id) ? 'Stopped' : task.state === 'running' ? 'Running' : 'Ended'}{task.started ? ` · started ${fmtTime(task.started * 1000)}` : ''}</p>
          {task.title && <code className="live-command">{task.command}</code>}
          {task.output ? <pre className="live-output">{task.output}</pre> : <p className="live-meta">No output yet.</p>}
          {(task.kind === 'shell' || task.kind === 'monitor') && task.state === 'running' && stopButton(task.id, task.title || task.command)}
        </li>)}</ul>}
  </div>
}

/** The plan the focused pane's agent asks you to review, read from its chat. */
export function PlanPanel({ api, pane }: PanelBodyProps) {
  const fetcher = useCallback((signal: AbortSignal) => api<ChatData>(`chat?session=${encodeURIComponent(pane.id)}&limit=1`, undefined, signal), [api, pane.id])
  const { data, error } = usePolling(fetcher, 5000)
  const plan = data?.plan
  return <div className="panel-scroll">
    <p className="panel-for">For {paneTitle(pane)}</p>
    {plan ? <div className="plan-text assistant-message" tabIndex={0} aria-label="Plan"><TextMessagePartProvider text={plan.text}><Markdown /></TextMessagePartProvider></div>
      : null}
    {plan ? <p className="live-meta">Approve it or ask for changes in the chat.</p>
      : error ? <p className="live-empty" role="alert">Could not load: {error}</p>
      : !data ? <Loading className="live-empty" />
      : <p className="live-empty">No plan to review in this chat right now.</p>}
  </div>
}
