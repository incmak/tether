// The agents, workflows, shells and monitors that a chat started.
import { useState } from 'react'
import { chatCall, press, running, tabShows } from './calls'
import { CallLine, useCall, useNow } from './parts'
import type { Model, Post, Run, Tab } from './types'
import { ago, span } from './words'

const PAGE = 50
const rank = (run: Run): number => run.state === 'running' ? 0 : run.state === 'failed' ? 1 : 2
/** The runs below one parent, each with its own runs after it. */
const family = (runs: readonly Run[], parents: readonly Run[]): Run[] =>
  parents.toSorted((a, b) => rank(a) - rank(b) || b.since - a.since)
    .flatMap(run => [run, ...family(runs, runs.filter(child => child.parent === run.id))])

const stateWords = (run: Run, now: number): string => {
  const ended = run.ended === null ? '' : ` ${ago(run.ended, now)}`
  switch (run.state) {
    case 'running': return `Running ${span(now - run.since)}`
    case 'done': return `Done${ended}`
    case 'failed': return `Failed${ended}`
    case 'denied': return `Denied${ended}`
    case 'stopped': return `Stopped${ended}`
    case 'unknown': return 'No result recorded'
  }
}
const line = (run: Run, children: readonly Run[], models: readonly Model[], now: number): string => {
  const count = (state: Run['state']) => children.filter(child => child.state === state).length
  const failed = count('failed')
  return [
    stateWords(run, now), failed === 0 ? '' : `${failed} failed`, children.length === 0 ? '' : `${count('done')} of ${children.length} done`,
    models.find(row => row.id === run.model)?.name ?? run.model, run.tokens === 0 ? '' : `${Math.ceil(run.tokens / 1000)}k tokens`,
  ].filter(part => part !== '').join(' · ')
}

const Stop = ({ tab, run, stop }: { tab: Tab; run: Run; stop: Post }) => {
  const [asked, setAsked] = useState(false)
  const name = chatCall(tab, `stop/${run.id}`), stopping = running(useCall(name)) !== ''
  const go = () => {
    setAsked(false)
    void press(name, 'Stop', stop, {}, tabShows(tab.id, ({ runs }) => runs.find(row => row.id === run.id)?.state !== 'running'))
  }
  return <>
    {asked ? <><button className="danger" onClick={go}>Stop this {run.what}?</button><button onClick={() => setAsked(false)}>Keep</button></>
      : <button disabled={stopping} aria-label={stopping ? undefined : `Stop ${run.title}`} onClick={() => setAsked(true)}>{stopping ? 'Stopping…' : 'Stop'}</button>}
    <CallLine name={name} tab={tab.id} refused="Could not stop" unsure={`Not confirmed. This ${run.what} may still run.`} />
  </>
}

export default function Runs({ tab, runs, models, onRun }: { tab: Tab; runs: readonly Run[]; models: readonly Model[]; onRun: (run: string) => void }) {
  const now = useNow(1)
  const [shown, setShown] = useState(PAGE)
  const roots = runs.filter(run => !runs.some(other => other.id === run.parent))
  const section = (title: string, parents: readonly Run[]) => {
    const rows = family(runs, parents), rest = rows.length - shown
    return rows.length === 0 ? null : <section>
      <h3>{title}</h3>
      <ul>{rows.slice(0, shown).map(run => {
        const text = <><span className="clip">{run.title}</span>
          <span className={`small clip ${run.state === 'failed' ? 'error' : 'muted'}`}>{line(run, runs.filter(child => child.parent === run.id), models, now)}</span></>
        return <li key={run.id} className={roots.includes(run) ? '' : 'child'}>
          {run.what === 'agent' ? <button className="bare run" onClick={() => onRun(run.id)}>{text}</button> : <div className="run">{text}</div>}
          {run.state === 'running' && run.stop.kind === 'post' ? <Stop tab={tab} run={run} stop={run.stop} /> : null}
        </li>
      })}</ul>
      {rest > 0 ? <button onClick={() => setShown(shown + PAGE)}>Show {Math.min(rest, PAGE)} more</button> : null}
    </section>
  }
  return <div className="runs">
    {runs.length === 0 ? <p className="muted">Nothing runs beside this chat.</p> : null}
    {section('Running', roots.filter(run => run.state === 'running'))}
    {section('Ended', roots.filter(run => run.state !== 'running'))}
  </div>
}
