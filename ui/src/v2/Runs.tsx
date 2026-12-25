// The agents, workflows, shells and monitors that a chat started.
import { useState } from 'react'
import type { ReactNode } from 'react'
import { Ban, Check, ChevronRight, CircleHelp, CircleStop, LoaderCircle, Square, TriangleAlert } from 'lucide-react'
import { chatCall, press, running, tabShows } from './calls'
import { listed } from './Controls'
import { CallLine, useCall, useNow } from './parts'
import type { Account, Post, Run, Tab } from './types'
import { ago, span } from './words'

/** What runs beside the chat now, and the way to it. */
export const RunsLine = ({ runs, onOpen }: { runs: readonly Run[]; onOpen: () => void }) => {
  const now = runs.filter(run => run.state === 'running'), [first, ...others] = new Set(now.map(run => run.what))
  if (first === undefined) return null
  return <button className="bare runs-line" onClick={onOpen}><LoaderCircle className="mark spin" aria-hidden="true" />{now.length} {others.length > 0 ? 'task' : first}{now.length === 1 ? '' : 's'} running<ChevronRight aria-hidden="true" /></button>
}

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
/** 'Haiku 4.5, 21k tokens', for the head of its chat */
export const runFacts = ({ model, tokens }: Run, account: Account | undefined): string =>
  [listed(account).find(row => row.id === model)?.name ?? model, tokens === 0 ? '' : `${Math.ceil(tokens / 1000)}k tokens`].filter(part => part !== '').join(', ')

const Stop = ({ tab, run, stop }: { tab: Tab; run: Run; stop: Post }) => {
  const [asked, setAsked] = useState(false)
  const name = chatCall(tab, `stop/${run.id}`), stopping = running(useCall(name)) !== ''
  const go = () => {
    setAsked(false)
    void press(name, 'Stop', stop, {}, tabShows(tab.id, ({ runs }) => runs.find(row => row.id === run.id)?.state !== 'running'))
  }
  return <>
    {!asked && <button className="icon" disabled={stopping} aria-label={`${stopping ? 'Stopping' : 'Stop'} ${run.title}`} onClick={() => setAsked(true)}>{stopping ? <LoaderCircle className="spin" /> : <Square fill="currentColor" />}</button>}
    {asked && <div className="cells"><button className="danger" onClick={go}>Stop this {run.what}?</button><button onClick={() => setAsked(false)}>Keep</button></div>}
    <CallLine name={name} tab={tab.id} refused="Could not stop" unsure={`Not confirmed. This ${run.what} may still run.`} />
  </>
}

const ICON: Record<Run['state'], ReactNode> = {
  running: <LoaderCircle className="mark spin" />, done: <Check className="mark" />, failed: <TriangleAlert className="mark error" />,
  denied: <Ban className="mark" />, stopped: <CircleStop className="mark" />, unknown: <CircleHelp className="mark" />,
}
export default function Runs({ tab, onRun }: { tab: Tab; onRun: (run: string) => void }) {
  const { runs } = tab, now = useNow(1), [shown, setShown] = useState(PAGE)
  const roots = runs.filter(run => !runs.some(other => other.id === run.parent)), rows = family(runs, roots)
  return <div className="runs">
    {runs.length === 0 && <p className="muted">Nothing runs beside this chat.</p>}
    <ul>{rows.slice(0, shown).map(run => {
      const text = <>{ICON[run.state]}<b>{run.title}</b><small className="small muted">{stateWords(run, now)}</small></>
      const stop = run.state === 'running' && run.stop.kind === 'post' && <Stop tab={tab} run={run} stop={run.stop} />
      return <li key={run.id} className={roots.includes(run) ? '' : 'child'}>
        {run.what === 'agent' ? <button className="bare run" onClick={() => onRun(run.id)}>{text}{stop === false && <ChevronRight aria-hidden="true" />}</button> : <div className="run">{text}</div>}
        {stop}
      </li>
    })}</ul>
    {rows.length > shown && <button onClick={() => setShown(shown + PAGE)}>Show {Math.min(rows.length - shown, PAGE)} more</button>}
  </div>
}
