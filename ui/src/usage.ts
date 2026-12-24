import { useCallback, useEffect, useSyncExternalStore } from 'react'
import type { Api, Pane, UsageData, UsageReport, UsageWindow } from './api'
import { usePolling } from './hooks'
import { fmtDate, fmtTime, sameDay, validDateMs } from './zone'

export function contextWarning(pane: Pane) {
  const used = pane.context_percent
  if (typeof used !== 'number' || !(used >= 80 && used <= 100)) return undefined
  const value = `${Math.round(used)}%`
  return { value, label: `${value} of context used` }
}

// The rail or regular sidebar polls plan usage. Other controls can show the same report without another poll.
let latest: UsageData | undefined
const listeners = new Set<() => void>()
export function shareUsage(data: UsageData | undefined) {
  if (!data || data === latest) return
  latest = data
  listeners.forEach(listener => listener())
}
const subscribe = (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener) } }
export const useSharedUsage = () => useSyncExternalStore(subscribe, () => latest)

function validReport(report: UsageReport | null | undefined): UsageReport | null {
  if (!Array.isArray(report?.windows)) return null
  const windows = report.windows.filter(window => window && typeof window.label === 'string'
    && Number.isFinite(window.percent) && (window.resets_at === null || Number.isFinite(window.resets_at)))
  const reported = report.reported_at
  return { ...report, windows, reported_at: typeof reported === 'number' || typeof reported === 'string' ? reported : null }
}

// Codex prints "{left:.0}% left" and Rust rounds a tie to even, so 9.5% used reads "90% left" there; Math.round gave 91.
// Only Codex rows round that way. Claude and Gemini keep Math.round: their own rounding is not checked here.
const roundHalfEven = (value: number) => {
  const floor = Math.floor(value), rest = value - floor
  return rest > 0.5 || (rest === 0.5 && floor % 2 !== 0) ? floor + 1 : floor
}
export const percentLeft = (used: number, agent?: UsageAgent) =>
  Math.max(0, Math.min(100, (agent === 'codex' ? roundHalfEven : Math.round)(100 - used)))
export const percentUsed = (used: number, agent?: UsageAgent) => 100 - percentLeft(used, agent)

// Saved-account windows (server/saved_accounts.py) carry only a short label.
const LABEL_NAMES: Record<string, string> = { '5h': '5h limit', '7d': 'Weekly limit', '168h': 'Weekly limit' }
export const windowName = (window: UsageWindow) => window.name || LABEL_NAMES[window.label] || window.label

// A short window name for the sidebar meter: "Week", "Session", "5h", or a scoped row's model ("Fable").
export function shortWindow(window: UsageWindow) {
  const scoped = /\(([^)]+)\)$/.exec(windowName(window))?.[1]
  if (window.period === 'weekly_scoped' && scoped) return scoped
  return ({ weekly: 'Week', session: 'Session', five_hour: '5h' } as Record<string, string>)[window.period ?? ''] ?? window.label
}

export type UsageAgent = 'claude' | 'codex' | 'gemini'
export interface SidebarUsageRow {
  id: string
  agent: UsageAgent
  agentName: string
  windowLabel: string
  label: string
  window: UsageWindow
}

const SIDEBAR_USAGE_AGENTS: [UsageAgent, string][] = [['claude', 'Claude'], ['codex', 'Codex'], ['gemini', 'Gemini']]

/** Every plan usage row the server currently reports, in sidebar display order. */
export function sidebarUsageRows(data: UsageData | undefined | null): SidebarUsageRow[] {
  if (!data) return []
  const rows: SidebarUsageRow[] = []
  const seen = new Set<string>()
  for (const [agent, agentName] of SIDEBAR_USAGE_AGENTS) {
    const report = data[agent]
    if (!report?.windows.length) continue
    for (const window of report.windows) {
      const id = `${agent}:${window.label}`
      if (seen.has(id)) continue
      seen.add(id)
      const windowLabel = shortWindow(window)
      rows.push({ id, agent, agentName, windowLabel, label: `${agentName} ${windowLabel}`, window })
    }
  }
  return rows
}

/** Rows shown in the sidebar after applying hidden row ids. Any new row not listed in `hidden` shows by default. */
export function visibleSidebarUsageRows(data: UsageData | undefined | null, hidden: readonly string[] = []): SidebarUsageRow[] {
  const hiddenSet = new Set(hidden)
  return sidebarUsageRows(data).filter(row => !hiddenSet.has(row.id))
}

/** Return the updated hidden list after setting one sidebar usage row on (`show: true`) or off (`show: false`). */
export function toggleSidebarUsageRow(hidden: readonly string[], id: string, show: boolean): string[] {
  const next = hidden.filter(item => item !== id)
  return show ? next : [...next, id]
}

export function normalizeUsageData(data: UsageData | null | undefined): UsageData {
  return { ...data, claude: validReport(data?.claude), codex: validReport(data?.codex), gemini: validReport(data?.gemini) }
}

/** The window a single figure shows: the agent's own pick, else the most used one. */
export function headlineWindow(report: UsageReport) {
  return report.windows.find(window => window.headline)
    ?? report.windows.reduce<UsageWindow | undefined>((top, window) => !top || window.percent > top.percent ? window : top, undefined)
}

/** Claude grades its own rows (severity); Codex sends no grade, so Tether uses the sheet's 70% and 90% marks. */
export function usageTone(window: UsageWindow, agent?: UsageAgent) {
  if (window.severity === 'critical') return 'high'
  if (window.severity === 'warning') return 'warn'
  if (window.severity) return 'normal'
  const used = percentUsed(window.percent, agent)
  return used >= 90 ? 'high' : used >= 70 ? 'warn' : 'normal'
}

/** Seconds since the reply, or null when the time is unknown. */
export function reportAge(report: UsageReport, now: number) {
  const value = report.reported_at
  const reported = typeof value === 'number' ? value : Date.parse(value ?? '') / 1000
  return Number.isFinite(reported) ? Math.max(0, now - reported) : null
}

// The server checks again every 10 minutes while a page is open; a reply older than 30 minutes means checks fail.
export const STALE_AFTER = 30 * 60

/** "just now", "3 min ago", "2 hr ago", "1 day ago", or null when the time is unknown. */
export function ageText(age: number | null) {
  if (age === null) return null
  const minutes = Math.floor(age / 60), hours = Math.floor(age / 3600), days = Math.floor(age / 86400)
  return minutes === 0 ? 'just now' : days ? `${days} ${days === 1 ? 'day' : 'days'} ago` : hours ? `${hours} hr ago` : `${minutes} min ago`
}

export const checkedLabel = (age: number | null) => age === null ? 'Check time unknown' : `Checked ${ageText(age)}`

/** Why an agent's figures can be old: their age and the reason the last check failed. '' while they are current. */
export function usageProblem(data: UsageData | undefined | null, agent: UsageAgent, now: number) {
  const report = data?.[agent], reason = data?.live_errors?.[agent]
  const age = report ? reportAge(report, now) : null
  if (!reason && (!report || (age !== null && age <= STALE_AFTER))) return ''
  return [report && `${checkedLabel(age)}.`, reason].filter(Boolean).join(' ')
}

function resetLabel(reset: number | null, now: number) {
  if (reset === null || !validDateMs(reset * 1000)) return 'reset time not reported'
  const at = reset * 1000
  const time = fmtTime(at, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
  return sameDay(at, now * 1000) ? `resets ${time}` : `resets ${fmtDate(at, { weekday: 'short', day: 'numeric', month: 'short' })} ${time}`
}

/** One rail figure per agent: the headline window's percent used. The label names every visible window, used and left, its reset and the check time. */
export function planUsageMeters(data: UsageData | undefined, now: number, hidden: readonly string[] = []) {
  const hiddenSet = new Set(hidden)
  return SIDEBAR_USAGE_AGENTS.flatMap(([id, name]) => {
    const report = validReport(data?.[id])
    if (!report) return []
    const visible = report.windows.filter(window => !hiddenSet.has(`${id}:${window.label}`))
    const top = headlineWindow({ ...report, windows: visible })
    if (!top) return []
    const age = reportAge(report, now)
    const stale = age === null || age > STALE_AFTER
    const used = percentUsed(top.percent, id)
    const tone = stale ? 'stale' : usageTone(top, id)
    const windows = visible.map(window =>
      `${windowName(window)} ${percentUsed(window.percent, id)}% used, ${percentLeft(window.percent, id)}% left, ${resetLabel(window.resets_at, now)}.`)
    return [{ id, name, used, tone, label: `${name} plan usage: ${windows.join(' ')} ${usageProblem(data, id, now) || `${checkedLabel(age)}.`}` }]
  })
}

/** Highest headline percent across visible agents, for the tablet rail's single Used figure. */
export function highestPlanUsage(data: UsageData | undefined | null, hidden: readonly string[] = []): number | null {
  const hiddenSet = new Set(hidden)
  const headlines = SIDEBAR_USAGE_AGENTS.flatMap(([id]) => {
    const report = validReport(data?.[id])
    if (!report) return []
    const visible = report.windows.filter(window => !hiddenSet.has(`${id}:${window.label}`))
    const top = headlineWindow({ ...report, windows: visible })
    return top ? [percentUsed(top.percent, id)] : []
  })
  return headlines.length ? Math.max(...headlines) : null
}

/** The server waits at most 15 s for the agents; the rest is for a slow connection. */
export const LIVE_CHECK_WAIT = 60_000

export function usePlanUsage(api: Api) {
  const fetcher = useCallback(async (signal: AbortSignal) => {
    const data = await api<UsageData | null>('usage', undefined, signal)
    return normalizeUsageData(data)
  }, [api])
  const polled = usePolling(fetcher, 60000)
  useEffect(() => shareUsage(polled.data), [polled.data])
  return polled
}
