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

export const percentLeft = (used: number) => Math.max(0, Math.min(100, Math.round(100 - used)))
export const percentUsed = (used: number) => 100 - percentLeft(used)

// Saved-account windows (server/saved_accounts.py) carry only a short label.
const LABEL_NAMES: Record<string, string> = { '5h': '5h limit', '7d': 'Weekly limit', '168h': 'Weekly limit' }
export const windowName = (window: UsageWindow) => window.name || LABEL_NAMES[window.label] || window.label

/** The window a single figure shows: the agent's own pick, else the most used one. */
export function headlineWindow(report: UsageReport) {
  return report.windows.find(window => window.headline)
    ?? report.windows.reduce<UsageWindow | undefined>((top, window) => !top || window.percent > top.percent ? window : top, undefined)
}

/** Claude grades its own rows (severity); Codex sends no grade, so Tether uses the sheet's 70% and 90% marks. */
export function usageTone(window: UsageWindow) {
  if (window.severity === 'critical') return 'high'
  if (window.severity === 'warning') return 'warn'
  if (window.severity) return 'normal'
  const used = percentUsed(window.percent)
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

function resetLabel(reset: number | null, now: number) {
  if (reset === null || !validDateMs(reset * 1000)) return 'reset time not reported'
  const at = reset * 1000
  const time = fmtTime(at, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
  return sameDay(at, now * 1000) ? `resets ${time}` : `resets ${fmtDate(at, { weekday: 'short', day: 'numeric', month: 'short' })} ${time}`
}

/** One rail figure per agent: the headline window's percent used. The label names every window, used and left, its reset and the check time. */
export function planUsageMeters(data: UsageData | undefined, now: number) {
  return Object.entries(data ?? {}).flatMap(([id, value]) => {
    const report = validReport(value)
    const top = report && headlineWindow(report)
    if (!report || !top) return []
    const name = id.charAt(0).toUpperCase() + id.slice(1)
    const age = reportAge(report, now)
    const stale = age === null || age > STALE_AFTER
    const used = percentUsed(top.percent)
    const tone = stale ? 'stale' : usageTone(top)
    const windows = report.windows.map(window =>
      `${windowName(window)} ${percentUsed(window.percent)}% used, ${percentLeft(window.percent)}% left, ${resetLabel(window.resets_at, now)}.`)
    return [{ id, name, used, tone, label: `${name} plan usage: ${windows.join(' ')} ${checkedLabel(age)}.` }]
  })
}

export function usePlanUsage(api: Api) {
  const fetcher = useCallback(async (signal: AbortSignal) => {
    const data = await api<UsageData | null>('usage', undefined, signal)
    return { ...data, claude: validReport(data?.claude), codex: validReport(data?.codex) }
  }, [api])
  const polled = usePolling(fetcher, 60000)
  useEffect(() => shareUsage(polled.data), [polled.data])
  return polled
}
