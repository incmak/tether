import { useCallback, useEffect, useMemo } from 'react'
import type { Pane } from './api'
import { waitsOnYou } from './catchUp'
import { shownWorking } from './paneState'
import type { Prefs } from './prefs'
import type { ProjectMarks } from './Project'
import type { Session } from './Sidebar'

/** The project a window shows. Each tmux session is one project (server/projects.py), and a project can be part of
 *  another one, so a chosen project can hold several sessions. id outlives a tmux restart,
 *  session finds it before the marks load. {} shows all projects. */
export interface ProjectScope { id?: string; session?: string }
/** What waits on you outside the tab states: tabs with a browser or work-board question, and one project id per Captain question. */
export interface ProjectAsks { panes: string[]; captain: string[] }
/** session: the project's own one. parts: the projects that are part of it. */
export interface ProjectRow { id: string; session: Session; parts: { id: string; session: Session }[]; name: string; waiting: number; working: number; waits: Pane[]; off: boolean }

/** The project that this one counts as: its parent while that one is open and has no parent itself, else itself. */
export function projectRoot(id: string, parents: Record<string, string>, open: (id: string) => boolean) {
  const parent = parents[id]
  return parent && parent !== id && open(parent) && !(parents[parent] && open(parents[parent])) ? parent : id
}

export function useProjectScope({ sessions, marks, pane, prefs, update, now, asks }: {
  asks: ProjectAsks
  sessions: Session[]; marks: ProjectMarks; pane?: Pane; prefs: Prefs; update: (edit: (current: Prefs) => Partial<Prefs>) => void; now: number
}) {
  const { project: saved, projectMode, projectsOff, projectParents, attention } = prefs
  const waiting = useCallback((panes: Pane[]) => panes.filter(item => waitsOnYou(item, now, attention) || asks.panes.includes(item.id)), [now, attention, asks])
  /** Every project, also the ones that are switched off. */
  const all = useMemo<ProjectRow[]>(() => {
    if (!projectMode) return []
    const own = sessions.flatMap(session => { const id = marks[session.id]?.project; return id ? [{ id, session }] : [] })
    const root = (id: string) => projectRoot(id, projectParents, other => own.some(item => item.id === other))
    return own.filter(item => root(item.id) === item.id).map(({ id, session }) => {
      const parts = own.filter(item => item.id !== id && root(item.id) === id), panes = [session, ...parts.map(item => item.session)].flatMap(item => item.panes)
      const waits = waiting(panes)
      return { id, session, parts, name: session.name, waits, waiting: waits.length + asks.captain.filter(project => root(project) === id).length,
        working: panes.filter(item => item.agent !== 'shell' && shownWorking(item) && !waits.includes(item)).length, off: projectsOff.includes(id) }
    })
  }, [projectMode, sessions, marks, projectsOff, projectParents, waiting, asks])
  const rows = useMemo(() => all.filter(row => !row.off), [all])
  const loaded = Object.keys(marks).length > 0
  // A closed or switched-off project falls back to all projects, so its tabs never vanish.
  const chosen = projectMode && saved.id && loaded ? rows.find(row => row.id === saved.id || row.parts.some(part => part.id === saved.id)) : undefined
  const session = !projectMode || !saved.id ? undefined : loaded ? chosen?.session : sessions.find(item => item.id === saved.session)
  /** The tmux sessions that the window shows; null shows all. */
  const scope = useMemo(() => session ? new Set([session.id, ...(chosen?.parts ?? []).map(part => part.session.id)]) : null, [session, chosen])
  // A tab opened from a notification, the search or a link can be in another project: the window follows the tab.
  const owner = pane?.tmux_session
  const followed = owner && scope && !scope.has(owner) ? rows.find(row => row.session.id === owner || row.parts.some(part => part.session.id === owner)) ?? null : undefined
  const followedId = followed === undefined ? undefined : followed?.id ?? ''
  const followedSession = followed?.session.id
  useEffect(() => {
    if (!loaded || followedId === undefined) return
    update(() => ({ project: followedId && followedSession ? { id: followedId, session: followedSession } : {} }))
  }, [loaded, followedId, followedSession, update])
  const shown = useMemo(() => scope ? sessions.filter(item => scope.has(item.id)) : sessions, [scope, sessions])
  const total = useMemo(() => waiting(sessions.flatMap(item => item.panes)).length + asks.captain.length, [sessions, waiting, asks])
  const pick = (id: string) => update(current => {
    const row = all.find(item => item.id === id)
    if (!row) return { project: {} }
    const last = row.session.panes.find(item => item.id === current.lastPane[row.session.id]) ?? row.session.panes[0]
    // A hidden project that the search found comes back to the list: a switched-off project cannot be the window's project.
    return { project: { id, session: row.session.id }, selected: last.id, ...row.off && { projectsOff: current.projectsOff.filter(item => item !== id) } }
  })
  const root = useCallback((id: string) => projectRoot(id, projectParents, other => sessions.some(item => marks[item.id]?.project === other)), [projectParents, sessions, marks])
  return { all, rows, root, scope, id: scope ? chosen?.id ?? saved.id : undefined, name: session?.name, sessions: shown, total, pick }
}
