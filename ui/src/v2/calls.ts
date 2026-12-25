// Every button that writes: what became of the press, until the page shows the result.
import { send } from './post'
import type { Act, Tab } from './types'
import { world } from './wire'
import type { Body, Reply } from './wire'

export type Call =
  | { kind: 'sending' } | { kind: 'accepted' } | { kind: 'refused'; why: string } | { kind: 'unconfirmed'; why: string }
const UNSURE: readonly unknown[] = ['unconfirmed', 'delivery-unconfirmed', 'v2-fault']
/** What an answer proves about a write. The only place that tells "refused" from "may have happened". */
export const called = ({ status, why, body }: Reply): Call => {
  if (status >= 200 && status < 300) return { kind: 'accepted' }
  if (body['reason'] === 'in_progress') return { kind: 'sending' }
  if (status === 0 || status === 502 || status === 504) return { kind: 'unconfirmed', why: why === '' ? 'No answer from Tether.' : why }
  const said = 'error' in body || 'message' in body
  const unsure = body['delivery'] === 'unknown' || UNSURE.includes(body['code']) || (status >= 500 && !said)
  return { kind: unsure ? 'unconfirmed' : 'refused', why }
}
export const PATIENCE = 45_000

/** One value that React can read. */
export const cell = <T>(value: T) => {
  const listeners = new Set<() => void>()
  return {
    get: () => value,
    set: (next: T) => { value = next; listeners.forEach(listener => listener()) },
    subscribe: (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener) } },
  }
}

/** One press. `what` = the button. `shown` tells that the page already shows what the press asked for. */
export type Pressed = { what: string; call: Call }
type Shown = (call: Call) => boolean
export const calls = cell<ReadonlyMap<string, Pressed>>(new Map())
const watched = new Map<string, Shown>()
const put = (key: string, pressed: Pressed) => { calls.set(new Map(calls.get()).set(key, pressed)) }
export const endCall = (key: string) => {
  watched.delete(key)
  calls.set(new Map([...calls.get()].filter(([other]) => other !== key)))
}
const sweep = () => {
  for (const [key, shown] of watched) {
    const call = calls.get().get(key)?.call
    if (call !== undefined && call.kind !== 'sending' && shown(call)) endCall(key)
  }
}
world.subscribe(sweep)

export const running = (pressed: Pressed | undefined): string =>
  pressed?.call.kind === 'sending' || pressed?.call.kind === 'accepted' ? pressed.what : ''
/** The names of the presses of one chat start with this. */
export const chatCall = (tab: Tab, name: string): string => `${tab.id}/${tab.thread}/${name}`
/** A tab that is gone has nothing more to show. */
export const tabShows = (id: string, test: (tab: Tab) => boolean) => (): boolean => {
  const tab = world.get().tabs.get(id)
  return tab === undefined || test(tab)
}

let pressedAt = 0
/** Whether Mak has just pressed something here. What comes next takes its place, so a second tap would meet a thing that he has not read. */
export const justPressed = () => Date.now() - pressedAt < 3000

/** null = the same button is still at work, or it cannot be pressed. */
export const press = async (key: string, what: string, act: Act, add: Body, shown: Shown): Promise<Reply | null> => {
  if (act.kind === 'unsupported' || running(calls.get().get(key)) !== '') return null
  pressedAt = Date.now()
  watched.set(key, shown)
  put(key, { what, call: { kind: 'sending' } })
  const reply = await send(act, add, AbortSignal.timeout(PATIENCE)), said = called(reply)
  const done: Pressed = { what, call: said.kind === 'sending' ? { kind: 'unconfirmed', why: 'Tether still works on it.' } : said }
  if (watched.get(key) !== shown) return reply      // closed while it was on its way
  put(key, done)
  sweep()
  setTimeout(() => {
    if (done.call.kind === 'accepted' && calls.get().get(key) === done) put(key, { what, call: { kind: 'unconfirmed', why: 'The page does not show the change yet.' } })
  }, PATIENCE)
  return reply
}
