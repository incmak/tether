// Which replies Mak has not seen on this device.
import { useEffect, useSyncExternalStore } from 'react'
import { cell } from './calls'
import type { Tab } from './types'

type Seen = { readonly [chat: string]: number }      // the end of the last reply that was on the screen
const KEY = 'tether-v2-seen'
const isSeen = (value: unknown): value is Seen => typeof value === 'object' && value !== null && Object.values(value).every(at => typeof at === 'number')
const load = (): Seen => {
  try { const old: unknown = JSON.parse(localStorage.getItem(KEY) ?? '{}'); return isSeen(old) ? old : {} } catch { return {} }
}
const seen = cell<Seen>(load())
const chat = (tab: Tab): string => `${tab.id}/${tab.thread}`
const replied = (tab: Tab): number => tab.turn.kind === 'idle' && tab.turn.last !== 'none' ? tab.turn.since : 0

const save = (next: Seen) => {
  const text = JSON.stringify(next)
  if (text === JSON.stringify(seen.get())) return
  try { localStorage.setItem(KEY, text) } catch (problem) { console.warn('Tether could not save which replies you saw.', problem) }
  seen.set(next)
}
export const markSeen = (tabs: readonly Tab[]) => { save({ ...seen.get(), ...Object.fromEntries(tabs.map(tab => [chat(tab), replied(tab)])) }) }

const visible = {
  get: () => document.visibilityState === 'visible',
  subscribe: (listener: () => void) => { document.addEventListener('visibilitychange', listener); return () => { document.removeEventListener('visibilitychange', listener) } },
}
/** The tabs with a reply that Mak has not seen. A chat that this browser meets for the first time counts as seen. */
export const useUnseen = (tabs: ReadonlyMap<string, Tab>, open: string): ReadonlySet<string> => {
  const known = useSyncExternalStore(seen.subscribe, seen.get), looking = useSyncExternalStore(visible.subscribe, visible.get)
  useEffect(() => {
    if (tabs.size === 0) return
    const old = seen.get()
    save(Object.fromEntries([...tabs.values()].map(tab => {
      const before = old[chat(tab)], now = replied(tab)
      return [chat(tab), before === undefined || (looking && tab.id === open) ? Math.max(before ?? 0, now) : before]
    })))
  }, [tabs, open, looking])
  return new Set([...tabs.values()].filter(tab => replied(tab) > (known[chat(tab)] ?? Infinity) && !(looking && tab.id === open)).map(tab => tab.id))
}
