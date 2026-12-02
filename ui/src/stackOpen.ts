import { useEffect, useMemo, useSyncExternalStore } from 'react'

const keyFor = (session: string) => `tether.openStacks.${session}`
const fallback = new Map<string, string>()
const listeners = new Set<() => void>()

function snapshot(key: string): string {
  if (fallback.has(key)) return fallback.get(key)!
  try { return localStorage.getItem(key) ?? '[]' } catch { return '[]' }
}

function decode(value: string): string[] {
  try {
    const ids: unknown = JSON.parse(value)
    if (Array.isArray(ids)) return ids.filter(id => typeof id === 'string')
  } catch { /* A bad value is the same as no saved open stacks. */ }
  return []
}

function subscribe(listener: () => void) {
  listeners.add(listener)
  window.addEventListener('storage', listener)
  return () => { listeners.delete(listener); window.removeEventListener('storage', listener) }
}

export function setStackOpen(session: string, id: string, open: boolean) {
  const key = keyFor(session)
  const ids = decode(snapshot(key))
  if (ids.includes(id) === open) return
  const value = JSON.stringify(open ? [...ids, id] : ids.filter(item => item !== id))
  try { localStorage.setItem(key, value); fallback.delete(key) } catch { fallback.set(key, value) }
  listeners.forEach(listener => listener())
}

export function useOpenStacks(session: string, current: string, enabled: boolean) {
  const value = useSyncExternalStore(subscribe, () => enabled ? snapshot(keyFor(session)) : '[]')
  useEffect(() => { if (enabled) setStackOpen(session, current, true) }, [session, current, enabled])
  return useMemo(() => new Set(decode(value)), [value])
}
