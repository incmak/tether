import { useCallback, useEffect, useMemo } from 'react'
import type { Pane } from './api'
import { waitsOnYou } from './catchUp'
import type { Prefs } from './prefs'
import type { ProjectMarks } from './Project'
import type { Session } from './Sidebar'

/** The project a window shows. Each tmux session is one project (server/projects.py): id outlives a tmux restart,
 *  session finds it before the marks load. {} shows all projects. */
export interface ProjectScope { id?: string; session?: string }
/** What waits on you outside the tab states: tabs with a browser or work-board question, and one project id per Captain question. */
export interface ProjectAsks { panes: string[]; captain: string[] }
export interface ProjectRow { id: string; session: Session; name: string; waiting: number }

export function useProjectScope({ sessions, marks, pane, prefs, update, now, asks }: {
  asks: ProjectAsks
  sessions: Session[]; marks: ProjectMarks; pane?: Pane; prefs: Prefs; update: (edit: (current: Prefs) => Partial<Prefs>) => void; now: number
}) {
  const { project: saved, projectMode, projectsOff, attention } = prefs
  const count = useCallback((panes: Pane[]) => panes.filter(item => waitsOnYou(item, now, attention) || asks.panes.includes(item.id)).length, [now, attention, asks])
  const rows = useMemo<ProjectRow[]>(() => projectMode ? sessions.flatMap(session => {
    const id = marks[session.id]?.project
    return id && !projectsOff.includes(id) ? [{ id, session, name: session.name, waiting: count(session.panes) + asks.captain.filter(project => project === id).length }] : []
  }) : [], [projectMode, sessions, marks, projectsOff, count, asks])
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
  const total = useMemo(() => count(sessions.flatMap(item => item.panes)) + asks.captain.length, [sessions, count, asks])
  const pick = (id: string) => update(current => {
    const row = rows.find(item => item.id === id)
    if (!row) return { project: {} }
    const last = row.session.panes.find(item => item.id === current.lastPane[row.session.id]) ?? row.session.panes[0]
    return { project: { id, session: row.session.id }, selected: last.id }
  })
  return { rows, scope, id: scope ? saved.id : undefined, name: session?.name, sessions: shown, total, pick }
}
