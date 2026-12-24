// The messages on their way to an agent, and the texts not sent yet. Both survive a reload.
import { send } from './post'
import type { Json, Tab } from './types'
import { chatKey, request, world } from './wire'
import type { Reply } from './wire'

export type OpState =
  | { kind: 'sending' } | { kind: 'accepted' } | { kind: 'refused'; why: string } | { kind: 'unconfirmed'; why: string }
/** `after`: the last record of the chat when the message left. Only a later record can be this message. */
export type Op = { id: string; tab: string; thread: string; text: string; at: number; after: number; state: OpState }
type OpEvent =
  | { kind: 'reply'; status: number; why: string }
  | { kind: 'receipt'; found: boolean; status: number; why: string }
  | { kind: 'gone' }                                      // its text shows in the chat, or Mak dismissed it

const OP = 'tether-v2-op:', DRAFT = 'tether-v2-draft:'     // one key per message: two windows never overwrite each other
const COMMAND = /^\/[\w:-]+(\s|$)/                         // /compact and its kind never show as a message
const PATIENCE = 45_000

const nextOp = (op: Op, event: OpEvent): Op | null => {
  switch (event.kind) {
    case 'gone': return null
    case 'reply':
      if (event.status >= 200 && event.status < 300) return COMMAND.test(op.text) ? null : { ...op, state: { kind: 'accepted' } }
      return { ...op, state: { kind: event.status >= 400 && event.status < 500 ? 'refused' : 'unconfirmed', why: event.why } }
    case 'receipt':
      if (event.found) return nextOp(op, { kind: 'reply', status: event.status, why: event.why })
      return { ...op, state: { kind: 'unconfirmed', why: event.why === '' ? 'Tether has no record of it.' : event.why } }
  }
}

const keep = (key: string, text: string) => {
  try { if (text === '') localStorage.removeItem(key); else localStorage.setItem(key, text) }
  catch (problem) { console.warn('Tether could not save this text in the browser.', problem) }
}
const isOp = (value: unknown): value is Op => typeof value === 'object' && value !== null && 'after' in value && 'state' in value
const saved = (): Op[] => Object.keys(localStorage).filter(key => key.startsWith(OP)).flatMap(key => {
  try { const op: unknown = JSON.parse(localStorage.getItem(key) ?? ''); return isOp(op) ? [op] : [] } catch { return [] }
})

let list: readonly Op[] = saved().sort((a, b) => a.at - b.at)
const listeners = new Set<() => void>()
export const ops = {
  get: () => list,
  subscribe: (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener) } },
}
const publish = (next: readonly Op[]) => { list = next; listeners.forEach(listener => listener()) }

const settle = (op: Op, event: OpEvent): Op => {
  const next = nextOp(op, event)
  // An accepted message is in the agent's own record, so only the others must survive a reload.
  keep(OP + op.id, next === null || next.state.kind === 'accepted' ? '' : JSON.stringify(next))
  publish(list.flatMap(old => old.id !== op.id ? [old] : next === null ? [] : [next]))
  return next ?? { ...op, state: { kind: 'accepted' } }
}

const post = async (tab: Tab, op: Op): Promise<Op> => {
  keep(OP + op.id, JSON.stringify(op))
  publish([...list.filter(old => old.id !== op.id), op])
  const reply: Reply = tab.send.kind === 'post'
    ? await send(tab.send, { message: op.text, op_id: op.id }, AbortSignal.timeout(PATIENCE))
    : { status: 409, why: tab.send.why, body: {} }
  return settle(op, { kind: 'reply', status: reply.status, why: reply.why })
}
const fresh = (tab: Tab, text: string): Op => {
  const view = world.get().chats.get(chatKey(tab.id, tab.thread, ''))
  const after = view === undefined ? Number.MAX_SAFE_INTEGER : view.items.at(-1)?.n ?? -1
  return { id: crypto.randomUUID(), tab: tab.id, thread: tab.thread, text, at: Date.now() / 1000, after, state: { kind: 'sending' } }
}
export const sendMessage = (tab: Tab, text: string): Promise<Op> => post(tab, fresh(tab, text))

const inside = (value: Json | undefined, key: string): Json | undefined =>
  typeof value === 'object' && value !== null ? new Map(Object.entries(value)).get(key) : undefined
const receipt = async (op: Op): Promise<OpEvent & { kind: 'receipt' }> => {
  const reply = await request(`/mobile/api/command/receipt?${new URLSearchParams({ op: op.id })}`, {})
  const result = inside(reply.body['receipt'], 'result')
  const status = inside(result, '_http_status') ?? 200, why = inside(result, 'error')
  return {
    kind: 'receipt', found: reply.body['found'] === true, status: Number(status),
    why: reply.why !== '' ? reply.why : typeof why === 'string' ? why : '',
  }
}
export const checkOp = async (op: Op): Promise<void> => { settle(op, await receipt(op)) }

/** Only from a tap. The same id is safe while no receipt exists; v1 repeats a stored failure for an old id. */
export const sendAgain = async (tab: Tab, op: Op): Promise<Op> => {
  const known = await receipt(op)
  if (known.why !== '' && !known.found) return settle(op, known)      // the receipt itself is out of reach
  if (known.found && known.status < 300) return settle(op, known)
  const again = { ...fresh(tab, op.text), at: op.at }
  if (!known.found) return post(tab, { ...again, id: op.id })
  settle(op, { kind: 'gone' })
  return post(tab, again)
}
export const dismissOp = (op: Op) => { settle(op, { kind: 'gone' }) }

const shows = (op: Op): boolean => {
  const { tabs, chats } = world.get(), tab = tabs.get(op.tab)
  if (tab === undefined) return false
  const same = (text: string) => text.trim() === op.text.trim()
  return (chats.get(chatKey(op.tab, op.thread === '' ? tab.thread : op.thread, ''))?.items
    .some(item => item.kind === 'say' && item.who === 'you' && item.n > op.after && same(item.text)) ?? false)
    || (tab.held.kind === 'known' && tab.held.value.some(held => held.where === 'queue' && same(held.text)))
}
world.subscribe(() => list.filter(shows).forEach(dismissOp))
for (const op of list) if (op.state.kind === 'sending') void checkOp(op)

export const draft = {
  get: (tab: string, thread: string) => localStorage.getItem(`${DRAFT}${tab}/${thread}`) ?? '',
  set: (tab: string, thread: string, text: string) => { keep(`${DRAFT}${tab}/${thread}`, text) },
}
