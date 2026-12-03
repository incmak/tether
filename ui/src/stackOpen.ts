import { useLayoutEffect, useMemo, useSyncExternalStore } from 'react'
import type { Pane } from './api'

const keyFor = (session: string) => `tether.openStacks.${session}`
const fallback = new Map<string, string>()
const listeners = new Set<() => void>()
const shownByView = new Map<string, string>()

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

export function useOpenStacks(session: string, enabled: boolean) {
  const value = useSyncExternalStore(subscribe, () => enabled ? snapshot(keyFor(session)) : '[]')
  return useMemo(() => new Set(decode(value)), [value])
}

/** Follow the shown tab into its stack. Remember its location on reload so an explicit collapse survives it. */
export function useFollowStack({ id, tmux_session: session }: Pane, group: string, enabled: boolean, view: string) {
  useLayoutEffect(() => {
    const key = `tether.stackChat.${view}`
    const shown = JSON.stringify([session, id, group])
    let previous = shownByView.get(key)
    try { previous ??= sessionStorage.getItem(key) ?? '' } catch { /* Use the in-memory value. */ }
    if (previous === shown || (!enabled && !previous)) return
    const next = enabled ? shown : ''
    shownByView.set(key, next)
    try { sessionStorage.setItem(key, next) } catch { /* Keep it for this visit. */ }
    if (enabled) setStackOpen(session, group, true)
  }, [session, id, group, enabled, view])
}
