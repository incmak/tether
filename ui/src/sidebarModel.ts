import type { GroupInfo, Pane } from './api'
import { placesOf } from './groups'
import type { Session } from './Sidebar'
import { doneByLabel, taskChildren, taskRole, taskState, taskStateLabel } from './taskTree'

export const DONE_FOLD_LABEL = 'Done'

interface TaskBranch { task: Pane; children: Pane[] }

export function taskBranches(panes: Pane[]): TaskBranch[] {
  return panes.filter(pane => !pane.task).map(task => ({ task, children: taskChildren(task, panes) }))
}

export function splitTaskBranches(branches: TaskBranch[]) {
  const open: TaskBranch[] = [], done: TaskBranch[] = []
  for (const branch of branches) {
    const group = taskState(branch.task, branch.children) === 'done' ? done : open
    group.push(branch)
  }
  return { open, done }
}

export function sidebarPlaces(panes: Pane[], groups?: GroupInfo[]) {
  return groups?.length ? placesOf(panes, groups) : [{ id: '', name: 'Unstacked', panes }]
}

export function sidebarModel(sessions: Session[], paneTitle: (pane: Pane) => string) {
  const row = (pane: Pane, children?: Pane[]) => ({
    id: pane.id, title: paneTitle(pane), agent: pane.agent, thread: pane.thread,
    state: taskStateLabel[taskState(pane, children)], doneBy: doneByLabel(pane),
    role: pane.task ? taskRole(pane) : undefined,
  })
  const rows = ({ task, children }: TaskBranch) => ({ task: row(task, children), children: children.map(child => row(child)) })
  return sessions.map(session => ({
    id: session.id, name: session.name,
    stacks: sidebarPlaces(session.panes, session.groups).map(place => {
      const { open, done } = splitTaskBranches(taskBranches(place.panes))
      return { id: place.id, name: place.name, shown: !!session.groups?.length && place.panes.length > 0,
        open: open.map(rows), done: done.map(rows) }
    }),
  }))
}

export interface GroupMember { id: string; title: string; thread: Pane['thread'] }
export interface ChatGroup {
  name: string
  members: GroupMember[]
  // A Done branch counts once. Its helpers also appear inside the fold.
  annotations?: { id: string; detail: string }[]
}

export function sidebarChatGroups(model: ReturnType<typeof sidebarModel>): ChatGroup[] {
  const stacks = model.flatMap(session => session.stacks)
  const done = stacks.flatMap(stack => stack.done).filter(({ task }) => task.agent !== 'shell')
  return [
    { name: `Sessions: ${DONE_FOLD_LABEL}`, members: done.map(({ task }) => task),
      annotations: done.flatMap(({ task, children }) => [
        { id: task.id, detail: task.doneBy }, ...children.map(child => ({ id: child.id, detail: child.role ?? '' })),
      ]) },
    ...stacks.filter(stack => stack.shown).map(stack => ({
      name: `Stack: ${stack.name}`,
      members: [...stack.open, ...stack.done].flatMap(({ task, children }) => [task, ...children]).filter(row => row.agent !== 'shell'),
    })),
  ]
}
