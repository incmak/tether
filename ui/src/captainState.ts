import { createContext, useCallback, useEffect, useState } from 'react'
import { errorText, type Api, type Pane } from './api'

export interface CaptainStep { who?: string; text: string; at: number }
export interface CaptainQuestion { id: string; kind: 'choice' | 'stuck' | 'ship' | 'plan' | 'report' | 'ticket'; text: string; options: { label: string; detail: string }[] }
export interface CaptainJob {
  id: number; project: string; title: string; ref: string; step: 'plan' | 'look' | 'review' | 'build' | 'test' | 'check' | 'ship'
  flow: string; steps: string[]; report: string; repo: string; folder: string
  state: 'queued' | 'working' | 'you' | 'paused' | 'failed' | 'done'
  question: CaptainQuestion | null; events: CaptainStep[]; live: CaptainStep[]; helper: string
  files: [string, number, number][]; proof: { tests?: boolean; checked?: boolean }; result: string; branch: string; created: number
}
export interface CaptainRepo { name: string; path: string; test: string; base: string; draft: boolean; ticket: boolean }
export interface CaptainFlow { id: string; name: string; about: string }
export interface CaptainProject { name: string; on: boolean; repos: CaptainRepo[]; off: string[] }
export interface CaptainLine { who: 'you' | 'captain'; text: string; jobs: number[]; at: number }
export interface CaptainState {
  on: boolean; limit: number; missing: string | null; flows: CaptainFlow[]; talking: string[]; jobs: CaptainJob[]
  projects: Record<string, CaptainProject>
  chats: Record<string, CaptainLine[]>
}

/** Sends one task from a tab to the Captain of that tab's project. Null while Captain is off. */
export const CaptainSender = createContext<((from: Pane, text: string) => Promise<void>) | null>(null)

const DOING = { plan: 'Builder is writing the plan', look: 'Builder is looking for the cause', review: 'Checker is reading the pull request', build: 'Builder is working', test: 'Running the tests', check: 'Checker is reading the change', ship: 'Opening the pull request' }
export const jobName = (job: CaptainJob) => `${job.ref ? job.ref + ' ' : ''}${job.title}`
export function jobLine(job: CaptainJob, limit: number) {
  if (job.state === 'done') return job.result.startsWith('https://') ? 'Pull request opened' : job.result
  if (job.state === 'failed') return 'Stopped by a problem'
  if (job.state === 'paused') return 'Paused'
  if (job.state === 'queued') return `Waiting: ${limit} helpers work at once`
  if (job.state === 'you') return { ship: 'Ready to open a pull request', plan: 'The plan is ready', report: 'The report is ready' }[job.question?.kind as string] ?? 'Has a question'
  return job.live.length ? `${job.helper}: ${job.live[job.live.length - 1].text}` : DOING[job.step]
}

/** The server's Captain state. It reads often while the page is open or a job works, and slowly otherwise. */
export function useCaptain(api: Api, open: boolean) {
  const [state, setState] = useState<CaptainState>()
  const [error, setError] = useState('')
  const load = useCallback((signal?: AbortSignal) => api<CaptainState>('captain', undefined, signal).then(
    next => { if (!signal?.aborted) { setState(next); setError('') } },
    failure => { if (!signal?.aborted) setError(errorText(failure)) }), [api])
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
  const act = useCallback(async (body: Record<string, unknown>) => { setState(await api<CaptainState>('captain', body)); setError('') }, [api])
  return { state, error, load, act }
}
