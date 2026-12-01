import { useCallback, useEffect, useSyncExternalStore } from 'react'
import type { Api, Pane, UsageData, UsageReport } from './api'
import { usePolling } from './hooks'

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

export function usePlanUsage(api: Api) {
  const fetcher = useCallback(async (signal: AbortSignal) => {
    const data = await api<UsageData | null>('usage', undefined, signal)
    return { ...data, claude: validReport(data?.claude), codex: validReport(data?.codex) }
  }, [api])
  const polled = usePolling(fetcher, 60000)
  useEffect(() => shareUsage(polled.data), [polled.data])
  return polled
}
