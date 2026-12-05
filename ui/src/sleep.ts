import type { Api, Pane, SessionsData } from './api'
import { paneHasDraft } from './chatDrafts'

/**
 * A sleeping tab (B577, server/sleep_tabs.py): Tether ended its agent to free memory and keeps the tab.
 * The pane runs an inert placeholder; the chat history stays readable; Wake starts the agent again with its resume
 * command. agent and thread name the chat that sleeps. slept_at: Unix seconds. freed_mb: memory freed at sleep.
 */
export interface Sleeping { agent: 'claude' | 'codex'; thread: string; profile?: string | null; slept_at: number; freed_mb: number }

/** The state the UI shows for a sleeping tab. The server keeps it a shell that takes no input. */
export const ASLEEP = 'Asleep'

/**
 * Show a sleeping tab as its agent, asleep: it keeps its Claude or Codex icon and group, and it takes no input.
 * Its thread is the saved chat, so a close or another write names that chat; the server refuses any other thread
 * for a sleeper (server.py), and a stale list cannot close a tab that now sleeps with another chat.
 */
export function asShown(pane: Pane): Pane {
  const sleeping = pane.sleeping
  if (!sleeping) return pane
  return { ...pane, agent: sleeping.agent, thread: sleeping.thread, state: ASLEEP, writable: false }
}

export function showSleeping(data: SessionsData): SessionsData {
  return data.sessions.some(pane => pane.sleeping) ? { ...data, sessions: data.sessions.map(asShown) } : data
}

export const isAsleep = (pane: Pick<Pane, 'sleeping'>) => !!pane.sleeping

/** "3 d", "5 h", "12 min": how long ago a Unix second was, short. */
export function sleptFor(at: number, now = Date.now()) {
  const minutes = Math.max(1, Math.round((now / 1000 - at) / 60))
  if (minutes < 60) return `${minutes} min`
  if (minutes < 60 * 24) return `${Math.round(minutes / 60)} h`
  return `${Math.round(minutes / 60 / 24)} d`
}

export const freedLabel = (mb: number) => mb >= 1024 ? `${(mb / 1024).toFixed(1)} GB` : `${Math.max(0, Math.round(mb))} MB`

/**
 * Why the page itself refuses Sleep before it asks the server, or null. The server checks the saved draft, but the
 * page saves a draft 400 ms after the last key (prefs.ts), so the page checks its own copy too.
 */
export function localSleepVeto(pane: Pick<Pane, 'id' | 'agent' | 'thread'>, drafts: Record<string, { text: string }> = {}) {
  if (pane.agent !== 'claude' && pane.agent !== 'codex') return 'Only Claude and Codex tabs can sleep.'
  if (!pane.thread) return 'This tab has no chat yet.'
  if (paneHasDraft(drafts, pane.id)) return 'Clear or send the draft in Tether first.'
  return null
}

export interface SleepCheck { pane: string; ok: boolean; reasons: string[] }
export interface WakeResult { pane: string; state: 'awake' | 'needs_input' | 'starting'; prompt?: string; warning?: string }

/** Which tabs can sleep now, and why the others cannot. Reads only. */
export async function checkSleep(api: Api, panes: Pick<Pane, 'id' | 'thread'>[]) {
  const { results } = await api<{ results: SleepCheck[] }>('sleep', { action: 'check', panes: panes.map(pane => ({ pane: pane.id, thread: pane.thread })) })
  return results
}

export function sleepTab(api: Api, pane: Pick<Pane, 'id' | 'thread'>) {
  return api<{ pane: string; slept: true; freed_mb: number; warning?: string }>('sleep', { action: 'sleep', pane: pane.id, thread: pane.thread }, undefined, undefined, 60000)
}

/** Wake waits until the agent holds the same chat again, about 2 s, at most 30 s on the server. */
export function wakeTab(api: Api, pane: Pick<Pane, 'id' | 'sleeping'>) {
  return api<WakeResult>('sleep', { action: 'wake', pane: pane.id, thread: pane.sleeping?.thread ?? null }, undefined, undefined, 45000)
}

export function keepAwake(api: Api, pane: Pick<Pane, 'id' | 'thread'>, on: boolean) {
  return api<{ pane: string; keep_awake: boolean }>('sleep', { action: 'keep_awake', pane: pane.id, thread: pane.thread, on })
}

/** The words for a wake that did not end with an idle agent. Empty when it did. */
/** What to tell after Sleep: the server warns when processes may still run (sleep_tabs.py). */
export const sleepNotice = (result: { warning?: string }) => result.warning ?? ''

export function wakeNotice(result: WakeResult, agent: string) {
  if (result.state === 'needs_input') return `${agent} is awake and asks something first${result.prompt ? `: ${result.prompt}` : ''}. Answer it, then send your message.`
  if (result.state === 'starting') return result.warning || `${agent} is still starting. Wait a moment, then send again.`
  return result.warning ?? ''
}
