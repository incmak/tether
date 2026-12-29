import { useCallback, useEffect, useState } from 'react'
import { errorText, type Api, type SessionsData } from './api'
import type { Prefs } from './prefs'
import type { ProjectMarks } from './Project'
import { Toggle } from './Settings'
import { groupSessions } from './Sidebar'

/** The project switcher's main switch, and one switch for each project. */
export function ProjectSettings({ api, prefs, update }: { api: Api; prefs: Prefs; update: (edit: (current: Prefs) => Partial<Prefs>) => void }) {
  const [rows, setRows] = useState<{ id: string; name: string }[]>()
  const [error, setError] = useState('')
  const load = useCallback((signal: AbortSignal) => Promise.all([api<ProjectMarks>('projects/marks', undefined, signal), api<SessionsData>('sessions', undefined, signal)]).then(([marks, data]) => {
    if (!signal.aborted) setRows(groupSessions(data.sessions).flatMap(session => marks[session.id] ? [{ id: marks[session.id].project, name: session.name }] : []))
  }, failure => { if (!signal.aborted) setError(errorText(failure)) }), [api])
  useEffect(() => { const controller = new AbortController(); void load(controller.signal); return () => controller.abort() }, [load])
  return <>
    <Toggle title="Projects" note="Choose a project above your tabs. Tabs, Catch up, Home, Needs you, the backlog and Captain then show only that project." checked={prefs.projectMode} onChange={projectMode => update(() => ({ projectMode }))} />
    {prefs.projectMode && rows?.map(row => <Toggle key={row.id} title={row.name} note="Off: not in the project list. Its tabs stay in All projects." checked={!prefs.projectsOff.includes(row.id)}
      onChange={on => update(current => ({ projectsOff: on ? current.projectsOff.filter(id => id !== row.id) : [...current.projectsOff, row.id] }))} />)}
    {error && <p className="setting-note" role="alert">{error}</p>}
  </>
}
