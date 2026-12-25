// The shared texts. Times are seconds, as the server sends them.
import type { Agent, Fact, Idle, Tab } from './types'
import type { Link } from './wire'

export type Words = { line: string; tone: 'attention' | 'error' | 'done' | 'plain' | 'muted' }
export const AGENT: Record<Agent, string> = { claude: 'Claude', codex: 'Codex', antigravity: 'Antigravity', shell: 'Shell' }
export const AGENTS = Object.keys(AGENT)      // the order of the plans

/** '12s', '4m', '2h', '3d' */
export const span = (seconds: number): string => {
  const s = Math.max(0, Math.floor(seconds))
  if (s < 60) return `${s}s`
  if (s < 3600) return `${Math.floor(s / 60)}m`
  return s < 86_400 ? `${Math.floor(s / 3600)}h` : `${Math.floor(s / 86_400)}d`
}
export const ago = (at: number, now: number): string => now - at < 60 ? 'just now' : `${span(now - at)} ago`

const format = (options: Intl.DateTimeFormatOptions) => new Intl.DateTimeFormat('en-GB', options)
const TIME = format({ hour: '2-digit', minute: '2-digit' }), DAY = format({ weekday: 'short' }), DATE = format({ day: 'numeric', month: 'short' })
/** '14:02' today, 'Tue 14:00' within six days, else '3 Jan 14:00' */
export const clock = (at: number): string => {
  const day = new Date(at * 1000), away = Math.abs(at - Date.now() / 1000)
  const today = day.toDateString() === new Date().toDateString()
  return today ? TIME.format(day) : `${(away < 6 * 86_400 ? DAY : DATE).format(day)} ${TIME.format(day)}`
}

const idleWords = (tab: Tab, turn: Idle, now: number): Words => {
  const running = tab.runs.filter(run => run.state === 'running').length
  const when = (word: string) => turn.since === 0 ? word : `${word} ${ago(turn.since, now)}`
  switch (turn.last) {
    case 'failed': return { line: turn.detail || 'The turn failed', tone: 'error' }
    case 'limit': return { line: turn.detail || 'Limit reached', tone: 'error' }
    case 'signed_out': return { line: turn.detail || 'Signed out', tone: 'error' }
    case 'stopped': return { line: when('Stopped'), tone: 'muted' }
    case 'none': return { line: 'Ready', tone: 'muted' }
    case 'done': return {
      tone: 'done', line: running === 0 ? when('Done') : `Reply done, ${running} ${running === 1 ? 'task still runs' : 'tasks still run'}`,
    }
  }
}
/** Mak must answer a question, or an agent ended with "Needs you: yes". */
export const needsYou = (tab: Tab): boolean => tab.turn.kind === 'waiting' || (tab.need !== null && !tab.need.later && tab.turn.kind !== 'working')
/** A question stops an agent, so questions come first. Then the oldest first. */
const urgency = (tab: Tab): number => tab.turn.kind === 'waiting' ? tab.turn.since - 1e12 : tab.need?.since ?? 0
export const queue = (tabs: Iterable<Tab>): Tab[] => [...tabs].filter(needsYou).sort((a, b) => urgency(a) - urgency(b))
export const headline = (waiting: readonly Tab[]): string =>
  `${waiting.length} ${waiting.length === 1 ? 'needs' : 'need'} you`
/** An effort in Mak's words. The value for the agent stays as it is. */
export const effortWord = (effort: string): string => effort === 'xhigh' ? 'Extra high' : effort.charAt(0).toUpperCase() + effort.slice(1)
/** "Run this command?" alone does not say which one: the first line of the command. '' = the title says all. */
export const command = ({ turn }: Tab): string =>
  turn.kind !== 'waiting' || turn.prompt.kind === 'form' || turn.prompt.format === 'markdown' ? '' : turn.prompt.text.trim().split('\n', 1)[0] ?? ''
/** When the state began that the list shows. 0 = nobody knows. */
export const since = (tab: Tab): number => tab.turn.kind !== 'waiting' && needsYou(tab) ? tab.need?.since ?? 0 : tab.turn.kind === 'unknown' ? 0 : tab.turn.since
/** How long that state lasts. '' = nobody knows. */
export const age = (tab: Tab, now: number): string => since(tab) === 0 ? '' : span(now - since(tab))
export const turnWords = (tab: Tab, now: number): Words => {
  const { turn, need } = tab
  if (turn.kind === 'waiting') return { line: turn.prompt.title, tone: 'attention' }
  if (need !== null && needsYou(tab)) return { line: need.text, tone: 'attention' }
  if (turn.kind === 'asleep') return { line: turn.since === 0 ? 'Asleep' : `Asleep since ${clock(turn.since)}`, tone: 'muted' }
  if (tab.agent === 'shell') return { line: tab.folder.split('/').at(-1) || tab.folder, tone: 'muted' }
  switch (turn.kind) {
    case 'idle': return idleWords(tab, turn, now)
    case 'working': return { line: turn.since === 0 ? 'Working' : `Working ${span(now - turn.since)}`, tone: 'plain' }
    case 'unknown': return { line: turn.why, tone: 'muted' }
  }
}

/** How sure a value is, in one line. '' why = nothing was read yet. */
export const factWords = (fact: Fact<unknown>, what: string, now: number): string => {
  switch (fact.kind) {
    case 'known': return `Checked ${ago(fact.at, now)}`
    case 'unknown': return fact.why || `Loading ${what}…`
    case 'unsupported': return fact.why
  }
}

/** '' = the link works, or the trouble is too short to mention. */
export const linkWords = (link: Link, now: number): string => {
  if (link.kind === 'live') return ''
  if (link.kind === 'signed_out') return 'Sign in again. Your text is saved.'
  if (link.kind === 'old_page') return 'A new version is ready.'
  const since = link.since / 1000
  if (now - since < 2) return ''
  switch (link.kind) {
    case 'opening': return 'Connecting…'
    case 'offline': return 'You are offline.'
    case 'lost': return now - since < 30
      ? `Tether is restarting or slow. Showing data from ${clock(since)}.` : `No answer since ${clock(since)}.`
  }
}
