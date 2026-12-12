import type { GroupInfo, Pane } from './api'
import { isQuiet } from './catchUp'
import { placesOf } from './groups'
import type { Prefs } from './prefs'
import type { Session } from './Sidebar'
import { doneByLabel, taskChildren, taskRole, taskState, taskStateLabel } from './taskTree'

export const DONE_FOLD_LABEL = 'Done'
export const allTabsVisible = () => true

export function hasTabRows(session: Session) {
  const first = session.panes[0]
  return session.panes.length > 1 || !!session.groups?.length || !!(first?.done || first?.from)
}

export function quietTabVisibility(session: Session, prefs: Pick<Prefs, 'seen' | 'attention'>, selected: string | undefined, now: number, showQuiet: boolean) {
  const quiet = new Set(session.panes.filter(pane => isQuiet(pane, prefs.seen, selected, now, prefs.attention)).map(pane => pane.id))
  // An active helper keeps its task row visible as context.
  for (const pane of session.panes) {
    if (pane.task && !quiet.has(pane.id)) quiet.delete(pane.task)
  }
  return { quietCount: quiet.size, showQuiet, visible: (pane: Pane) => showQuiet || !quiet.has(pane.id) }
}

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

export function sidebarModel(sessions: Session[], paneTitle: (pane: Pane) => string, visible: (pane: Pane) => boolean = allTabsVisible) {
  const row = (pane: Pane, children?: Pane[]) => ({
    id: pane.id, title: paneTitle(pane), agent: pane.agent, thread: pane.thread,
    state: taskStateLabel[taskState(pane, children)], doneBy: doneByLabel(pane),
    role: pane.task ? taskRole(pane) : undefined,
  })
  const rows = ({ task, children }: TaskBranch) => ({ task: row(task, children), children: children.map(child => row(child)) })
  return sessions.map(session => ({
    id: session.id, name: session.name, stacked: !!session.groups?.length,
    stacks: sidebarPlaces(session.panes, session.groups).map(place => {
      const { open, done } = splitTaskBranches(taskBranches(place.panes.filter(visible)))
      return { id: place.id, name: place.name, open: open.map(rows), done: done.map(rows) }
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
  const places = model.flatMap(session => session.stacks.map(stack => ({ session, stack })))
  const stackNames = new Map<string, number>()
  for (const { session, stack } of places) {
    if (!session.stacked) continue
    const name = stack.name.toLowerCase()
    stackNames.set(name, (stackNames.get(name) ?? 0) + 1)
  }
  const doneGroups: ChatGroup[] = [], stackGroups: ChatGroup[] = []
  for (const { session, stack } of places) {
    const path = `${session.name} › ${stack.name}`
    const done = stack.done.filter(({ task }) => task.agent !== 'shell')
    if (done.length) doneGroups.push({
      name: `Sessions: ${session.stacked ? path : session.name}: ${DONE_FOLD_LABEL}`,
      members: done.map(({ task }) => task),
      annotations: done.flatMap(({ task, children }) => [
        { id: task.id, detail: task.doneBy }, ...children.map(child => ({ id: child.id, detail: child.role ?? '' })),
      ]),
    })
    if (!session.stacked) continue
    const members = [...stack.open, ...stack.done].flatMap(({ task, children }) => [task, ...children]).filter(row => row.agent !== 'shell')
    if (members.length) stackGroups.push({ name: `Stack: ${stackNames.get(stack.name.toLowerCase()) === 1 ? stack.name : path}`, members })
  }
  return [...doneGroups, ...stackGroups]
}
