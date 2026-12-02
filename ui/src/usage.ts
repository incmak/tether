import { useCallback, useEffect, useSyncExternalStore } from 'react'
import type { Api, Pane, UsageData, UsageReport } from './api'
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

const WINDOW_LABEL: Record<string, string> = { '5h': '5-hour', '7d': '7-day' }

function resetLabel(reset: number | null, now: number) {
  if (reset === null || !validDateMs(reset * 1000)) return 'reset time unavailable'
  const at = reset * 1000
  const time = fmtTime(at, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
  return sameDay(at, now * 1000) ? `resets ${time}` : `resets ${fmtDate(at, { weekday: 'short' })} ${time}`
}

export function planUsageMeters(data: UsageData | undefined, now: number) {
  return Object.entries(data ?? {}).flatMap(([id, value]) => {
    const report = validReport(value)
    if (!report?.windows.length) return []
    const name = id.charAt(0).toUpperCase() + id.slice(1)
    const reported = typeof report.reported_at === 'number' ? report.reported_at : Date.parse(report.reported_at ?? '') / 1000
    const age = Number.isFinite(reported) ? Math.max(0, now - reported) : null
    const stale = age === null || age > 6 * 3600
    const hours = Math.floor((age ?? 0) / 3600)
    const minutes = Math.floor((age ?? 0) / 60)
    const updated = age === null ? 'Last report time unavailable' : stale ? `Last report ${hours} hours ago`
      : minutes === 0 ? 'Updated just now' : `Updated ${hours ? `${hours} hr` : `${minutes} min`} ago`
    const left = Math.min(...report.windows.map(window => percentLeft(window.percent)))
    const tone = stale ? 'stale' : left <= 10 ? 'high' : left <= 30 ? 'warn' : 'normal'
    const windows = report.windows.map(window =>
      `${WINDOW_LABEL[window.label] ?? window.label} ${percentLeft(window.percent)}% left, ${resetLabel(window.resets_at, now)}.`)
    return [{ id, name, left, tone, label: `${name}: ${windows.join(' ')} ${updated}.` }]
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
