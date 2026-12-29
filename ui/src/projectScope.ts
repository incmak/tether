import { useCallback, useEffect, useMemo } from 'react'
import type { Pane } from './api'
import { waitsOnYou } from './catchUp'
import { shownWorking } from './paneState'
import type { Prefs } from './prefs'
import type { ProjectMarks } from './Project'
import type { Session } from './Sidebar'

/** The project a window shows. Each tmux session is one project (server/projects.py): id outlives a tmux restart,
 *  session finds it before the marks load. {} shows all projects. */
export interface ProjectScope { id?: string; session?: string }
/** What waits on you outside the tab states: tabs with a browser or work-board question, and one project id per Captain question. */
export interface ProjectAsks { panes: string[]; captain: string[] }
export interface ProjectRow { id: string; session: Session; name: string; waiting: number; working: number; waits: Pane[]; off: boolean }

export function useProjectScope({ sessions, marks, pane, prefs, update, now, asks }: {
  asks: ProjectAsks
  sessions: Session[]; marks: ProjectMarks; pane?: Pane; prefs: Prefs; update: (edit: (current: Prefs) => Partial<Prefs>) => void; now: number
}) {
  const { project: saved, projectMode, projectsOff, attention } = prefs
  const waiting = useCallback((panes: Pane[]) => panes.filter(item => waitsOnYou(item, now, attention) || asks.panes.includes(item.id)), [now, attention, asks])
  /** Every project, also the ones that are switched off. */
  const all = useMemo<ProjectRow[]>(() => projectMode ? sessions.flatMap(session => {
    const id = marks[session.id]?.project
    if (!id) return []
    const waits = waiting(session.panes)
    return [{ id, session, name: session.name, waits, waiting: waits.length + asks.captain.filter(project => project === id).length,
      working: session.panes.filter(item => item.agent !== 'shell' && shownWorking(item) && !waits.includes(item)).length, off: projectsOff.includes(id) }]
  }) : [], [projectMode, sessions, marks, projectsOff, waiting, asks])
  const rows = useMemo(() => all.filter(row => !row.off), [all])
  const loaded = Object.keys(marks).length > 0
  // A closed or switched-off project falls back to all projects, so its tabs never vanish.
  const session = !projectMode || !saved.id ? undefined
    : loaded ? rows.find(row => row.id === saved.id)?.session : sessions.find(item => item.id === saved.session)
  const scope = session?.id
  // A tab opened from a notification, the search or a link can be in another project: the window follows the tab.
  const owner = pane?.tmux_session
  const followed = owner && scope && owner !== scope ? rows.find(row => row.session.id === owner) ?? null : undefined
  const followedId = followed === undefined ? undefined : followed?.id ?? ''
  useEffect(() => {
    if (!loaded || followedId === undefined) return
    update(() => ({ project: followedId && owner ? { id: followedId, session: owner } : {} }))
  }, [loaded, followedId, owner, update])
  const shown = useMemo(() => scope ? sessions.filter(item => item.id === scope) : sessions, [scope, sessions])
  const total = useMemo(() => waiting(sessions.flatMap(item => item.panes)).length + asks.captain.length, [sessions, waiting, asks])
  const pick = (id: string) => update(current => {
    const row = all.find(item => item.id === id)
    if (!row) return { project: {} }
    const last = row.session.panes.find(item => item.id === current.lastPane[row.session.id]) ?? row.session.panes[0]
    // A hidden project that the search found comes back to the list: a switched-off project cannot be the window's project.
    return { project: { id, session: row.session.id }, selected: last.id, ...row.off && { projectsOff: current.projectsOff.filter(item => item !== id) } }
  })
  return { all, rows, scope, id: scope ? saved.id : undefined, name: session?.name, sessions: shown, total, pick }
}
