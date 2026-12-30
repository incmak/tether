import { useState } from 'react'
import { errorText, type Api } from './api'
import { useCaptain } from './captainState'
import { Toggle } from './Settings'

/** Captain's main switch, and one switch for each project. */
export function CaptainSettings({ api }: { api: Api }) {
  const { state, error, act } = useCaptain(api, false)
  const [problem, setProblem] = useState('')
  const change = (body: Record<string, unknown>) => { setProblem(''); void act({ action: 'switch', ...body }).catch(failure => setProblem(errorText(failure))) }
  return <>
    <Toggle scope="This server" title="Captain" note="One chat for each project. Helpers do the work without opening tabs. Off: queued jobs wait; a running step finishes first." checked={!!state?.on} disabled={!state || !!state.missing} onChange={on => change({ on })} />
    {state?.on && Object.entries(state.projects).map(([id, row]) => <Toggle key={id} scope="This server" title={row.name} note={row.repos.map(repo => repo.name).join(', ')} checked={row.on} onChange={on => change({ on, project: id })} />)}
    {state?.on && !Object.keys(state.projects).length && <p className="setting-note">No project is set up yet.</p>}
    {state?.on && <p className="setting-note">To add a project, open the project list above your tabs, then the settings of that project, then Captain.</p>}
    {(problem || error || state?.missing) && <p className="setting-note" role="alert">{problem || error || state?.missing}</p>}
  </>
}
