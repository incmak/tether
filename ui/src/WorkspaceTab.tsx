import type { HTMLAttributes, ReactNode } from 'react'
import type { Pane } from './api'
import { AgentIcon } from './Sidebar'
import { TaskDot } from './TaskChips'
import type { taskState } from './taskTree'

export function WorkspaceTabCell({ current, children, ...props }: { current: boolean; children: ReactNode } & HTMLAttributes<HTMLDivElement>) {
  return <div {...props} className="stack-tab workspace-tab-cell" data-current={current || undefined}>{children}</div>
}

export function WorkspaceTabContent({ children }: { children: ReactNode }) {
  return <span className="stack-tab-content">{children}</span>
}

export function WorkspaceTabIcon({ pane, state, label }: { pane: Pane; state: ReturnType<typeof taskState>; label?: string }) {
  return <span className="workspace-tab-icon" aria-hidden="true">
    <AgentIcon agent={pane.agent} icon={pane.pane_icon} size={16} />
    <TaskDot state={state} label={label} />
  </span>
}
