import { createContext, useCallback, useEffect, useState } from 'react'
import { errorText, type Api, type Pane } from './api'

export interface CaptainStep { who?: string; text: string; at: number }
export interface CaptainQuestion {
  id: string; kind: 'choice' | 'stuck' | 'ship' | 'plan' | 'report' | 'ticket' | 'merge' | 'checks' | 'conflict'
  text: string; options: { label: string; detail: string }[]
}
export interface CaptainJob {
  id: number; project: string; title: string; ref: string; step: 'plan' | 'look' | 'review' | 'build' | 'test' | 'check' | 'ship' | 'merge'
  flow: string; steps: string[]; report: string; repo: string; folder: string
  state: 'queued' | 'working' | 'github' | 'you' | 'paused' | 'failed' | 'done'
  question: CaptainQuestion | null; events: CaptainStep[]; live: CaptainStep[]; helper: string; changing: string; rounds: number; front: number
  pr: { number: number; url: string; checks: [number, number] } | null
  files: [string, number, number][]; proof: { tests?: boolean; checked?: boolean }; result: string; branch: string; created: number
}
/** What a helper changed, and its actions: one page asks for it. */
export interface CaptainDetail { files: { name: string; plus: number; minus: number; more: number; lines: [string, string][] }[]; log: CaptainStep[] }
export interface CaptainRepo { name: string; path: string; test: string; base: string; draft: boolean; ticket: boolean }
export interface CaptainFlow { id: string; name: string; about: string }
export interface CaptainProject { name: string; on: boolean; repos: CaptainRepo[]; off: string[] }
export interface CaptainState {
  on: boolean; limit: number; missing: string | null; flows: CaptainFlow[]; jobs: CaptainJob[]
  projects: Record<string, CaptainProject>
}

/** Sends one task from a tab to the Captain of that tab's project. Null while Captain is off. */
export const CaptainSender = createContext<((from: Pane, text: string) => Promise<void>) | null>(null)

/** One project's Captain, for the parts of its chat tab. Null in every other tab. */
export interface CaptainView {
  name: string; jobs: CaptainJob[]; panes: Pane[]; api: Api; act: (body: Record<string, unknown>) => Promise<void>
  all: boolean; showAll: (all: boolean) => void
  job: number | null; showJob: (id: number | null) => void
  openTab: (job: CaptainJob) => Promise<void>; openPane: (pane: Pane) => void; notice: (text: string) => void
}
export const CaptainContext = createContext<CaptainView | null>(null)
/** Sends a message in the Captain's own chat. */
export const CaptainSay = createContext<(text: string) => void>(() => {})

/** The Captain rows beside the tabs: its tab and the page of all its helpers. */
export interface CaptainLinks { waiting: number; running: number; queued: number; shown?: 'chat' | 'all'; onOpen: () => void; onAll: () => void }

export const jobName = (job: CaptainJob) => !job.ref || job.title.toLowerCase().startsWith(job.ref.toLowerCase()) ? job.title : `${job.ref} ${job.title}`
export type JobGroup = 'you' | 'run' | 'line' | 'off'
/** Where a helper stands on the page of all helpers; null when it is finished. */
export const jobGroup = (job: CaptainJob): JobGroup | null => ({ you: 'you', failed: 'you', working: 'run', github: 'run', queued: 'line', paused: 'off', done: null } as const)[job.state]
/** Its change is ready, and the person said Not yet. */
export const onHold = (job: CaptainJob) => job.state === 'paused' && (job.step === 'ship' || job.step === 'merge')
const changes = (job: CaptainJob) => !!job.changing || job.rounds > 0 || job.files.length > 0
const DOING = { plan: 'Builder: writing the plan', look: 'Finding the cause', review: 'Checker: reading the pull request', build: '', test: 'Running the tests', check: 'Checker: reading the change', ship: 'Sending the change to GitHub', merge: '' }

export function jobLine(job: CaptainJob) {
  const pull = job.pr ? `Pull request ${job.pr.number}` : ''
  if (job.state === 'done') return job.result.startsWith('https://') ? 'Pull request opened' : job.result
  if (job.state === 'failed') return 'Stopped by a problem'
  if (job.state === 'paused') return onHold(job) ? 'Waits until you ask for it' : 'Paused by you'
  if (job.state === 'queued') return job.front ? 'Starts next' : 'Waits for a free helper'
  if (job.state === 'github') return `GitHub checks pull request ${job.pr?.number}${job.pr?.checks[1] ? `: ${job.pr.checks[0]} of ${job.pr.checks[1]} passed` : ''}`
  if (job.state === 'you') return { merge: `${pull} is ready to merge`, ship: job.pr ? 'The new change is ready' : 'Ready to open a pull request', plan: 'The plan is ready', report: 'The report is ready',
    checks: `${pull}: checks failed`, conflict: `${pull} has a conflict`, ticket: 'Needs a ticket number', choice: 'Has a question', stuck: 'Has a question' }[job.question?.kind ?? 'choice']
  if (job.step === 'build') return job.changing ? `Builder: changing ${job.changing}` : changes(job) ? 'Builder: changing the code' : 'Finding the cause'
  return DOING[job.step]
}

const NAMES = { cause: ['Find', 'You'], review: ['Read', 'Report'] } as Record<string, string[]>
/** The steps as the person sees them, and the one that the helper is on. -1 before the first, past the end when it is finished. */
export function jobSteps(job: CaptainJob): { names: string[]; at: number } {
  const names = NAMES[job.flow] ?? [job.flow === 'plan' ? 'Plan' : 'Find', 'Change', 'Test', 'Check', 'You']
  if (job.state === 'done') return { names, at: names.length }
  if (job.state === 'queued' && !job.folder) return { names, at: -1 }
  if (names.length === 2) return { names, at: job.state === 'you' ? 1 : 0 }
  const at = { plan: 0, look: 0, review: 0, build: changes(job) || job.flow === 'plan' ? 1 : 0, test: 2, check: 3, ship: 4, merge: job.state === 'github' ? 3 : 4 }[job.step]
  return { names, at }
}
export function jobPercent(job: CaptainJob) {
  const { names, at } = jobSteps(job)
  return at < 0 ? 0 : Math.min(100, Math.round((at + .5) / names.length * 100))
}
/** The words after the time that a row shows: nothing for a job that has not started. */
export const jobAge = (job: CaptainJob, now: number) => job.state === 'queued' || job.state === 'done' ? '' : age(job.created, now)
export const age = (from: number, now: number) => {
  const minutes = Math.max(0, Math.round((now - from) / 60))
  return minutes < 1 ? 'now' : minutes < 60 ? `${minutes}m` : minutes < 2880 ? `${Math.round(minutes / 60)}h` : `${Math.round(minutes / 1440)}d`
}

/** The server's Captain state. It reads often while a Captain tab shows, and slowly otherwise. */
export function useCaptain(api: Api, open: boolean) {
  const [state, setState] = useState<CaptainState>()
  const [error, setError] = useState('')
  // An answer without projects and jobs (an older server, an empty reply) must not take the whole page down.
  const take = useCallback((next?: CaptainState) => { if (next?.projects && next.jobs) setState(next) }, [])
  const load = useCallback((signal?: AbortSignal) => api<CaptainState>('captain', undefined, signal).then(
    next => { if (!signal?.aborted) { take(next); setError('') } },
    failure => { if (!signal?.aborted) setError(errorText(failure)) }), [api, take])
  useEffect(() => {
    const controller = new AbortController()
    let timer: number | undefined
    const run = async () => {
      if (document.visibilityState === 'visible') await load(controller.signal)
      if (!controller.signal.aborted) timer = window.setTimeout(run, open ? 1500 : 20000)
    }
    void run()
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [load, open])
  const act = useCallback(async (body: Record<string, unknown>) => { take(await api<CaptainState>('captain', body)); setError('') }, [api, take])
  return { state, error, load, act }
}
