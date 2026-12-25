// Every message that Mak sends. It survives a reload until the chat shows it.
import { called, cell, PATIENCE } from './calls'
import type { Call } from './calls'
import { send } from './post'
import type { Json, Say, Tab } from './types'
import { chatKey, newest, request, world } from './wire'
import type { Body, Reply } from './wire'

/** `after`: the last record of the chat when the message left. null = the chat was not loaded then. */
export type Op = { id: string; tab: string; thread: string; text: string; at: number; after: number | null; state: Call }
export type Receipt =
  | { kind: 'found'; reply: Reply } | { kind: 'running' } | { kind: 'missing' } | { kind: 'expired' } | { kind: 'unreachable' }
export type OpEvent = { kind: 'reply'; reply: Reply } | { kind: 'receipt'; receipt: Receipt } | { kind: 'gone' }

export const NO_RECORD = 'Tether has no record of it.'
const received = (state: Call, receipt: Receipt): Call => {
  switch (receipt.kind) {
    case 'found': return called(receipt.reply)
    case 'running': return { kind: 'sending' }
    case 'missing': return { kind: 'unconfirmed', why: NO_RECORD }
    case 'expired': return { kind: 'unconfirmed', why: 'Too old to check. Look at the chat before you send it again.' }
    case 'unreachable': return state.kind === 'sending' ? { kind: 'unconfirmed', why: 'No answer from Tether.' } : state
  }
}
const nextOp = (op: Op, event: OpEvent): Op | null => {
  switch (event.kind) {
    case 'gone': return null
    case 'reply': return { ...op, state: called(event.reply) }
    case 'receipt': return { ...op, state: received(op.state, event.receipt) }
  }
}
const fits = (op: Op, row: Say): boolean => row.who === 'you' && row.text.trim() === op.text.trim()
  && (op.after === null ? row.at >= op.at - 5 : row.n > op.after)
/** One chat row settles one message: an accepted one first, else the oldest. `waiting` = the Ops of this chat, oldest first. */
const settled = (waiting: readonly Op[], rows: readonly Say[]): readonly Op[] => rows.reduce((left, row) => {
  const hits = left.filter(op => fits(op, row))
  const hit = hits.find(op => op.state.kind === 'accepted') ?? hits[0]
  return left.filter(op => op !== hit).map(op => hits.includes(op) ? { ...op, after: Math.max(op.after ?? -1, row.n) } : op)
}, waiting)

/** The conversation that a message, a file or a draft belongs to. A tab gets another one with /clear or a resume. */
export type Place = { tab: string; thread: string }
const NO_CHAT = /^(pending-|$)/                           // from before the agent gave the chat its id
export const inChat = (tab: Tab, { tab: id, thread }: Place): boolean =>
  id === tab.id && (thread === tab.thread || (NO_CHAT.test(thread) && NO_CHAT.test(tab.thread)))
/** What was made before the chat had its id moves to that id once, so it cannot move on to a later chat. */
export const placed = <T extends Place>(row: T): T => {
  const thread = world.get().tabs.get(row.tab)?.thread ?? ''
  return NO_CHAT.test(row.thread) && !NO_CHAT.test(thread) ? { ...row, thread } : row
}
const OP = 'tether-v2-op:', DRAFT = 'tether-v2-draft:'     // one key per message: two windows never overwrite each other
const COMMAND = /^\/[\w:-]+(\s|$)/                         // /compact and its kind never show as a message
/** v1 forgets a receipt after 600 s. An older message can no longer be checked. */
export const checkable = (op: Op, now: number): boolean => now - op.at < 540

const keep = (key: string, text: string) => {
  try { if (text === '') localStorage.removeItem(key); else localStorage.setItem(key, text) }
  catch (problem) { console.warn('Tether could not save this text in the browser.', problem) }
}
const isOp = (value: unknown): value is Op => typeof value === 'object' && value !== null && 'after' in value && 'state' in value
const saved = (): Op[] => Object.keys(localStorage).filter(key => key.startsWith(OP)).flatMap(key => {
  try { const op: unknown = JSON.parse(localStorage.getItem(key) ?? ''); return isOp(op) ? [op] : [] } catch { return [] }
})
/** An accepted message is in the agent's own record, so only the others must survive a reload. */
const store = (op: Op) => { keep(OP + op.id, op.state.kind === 'accepted' ? '' : JSON.stringify(op)) }

export const ops = cell<readonly Op[]>(saved().sort((a, b) => a.at - b.at))

const settle = (op: Op, event: OpEvent): Op => {
  const now = ops.get().find(row => row.id === op.id), next = nextOp(now ?? op, event)
  const gone = now === undefined ||      // the chat showed it before the answer came
    next === null || (next.state.kind === 'accepted' && COMMAND.test(op.text))
  if (gone) keep(OP + op.id, ''); else store(next)
  ops.set(ops.get().flatMap(old => old.id !== op.id ? [old] : gone ? [] : [next]))
  return next ?? op
}
export const dismissOp = (op: Op) => { settle(op, { kind: 'gone' }) }

const inside = (value: Json | undefined): Body => typeof value === 'object' && value !== null ? Object.fromEntries(Object.entries(value)) : {}
const receipt = async (op: Op): Promise<Receipt> => {
  const { status, body } = await request(`/mobile/api/command/receipt?${new URLSearchParams({ op: op.id })}`, {})
  if (status !== 200) return { kind: 'unreachable' }
  const record = inside(body['receipt']), result = inside(record['result']), why = result['error']
  if (body['running'] === true) return { kind: 'running' }
  if (body['found'] !== true) return { kind: checkable(op, Date.now() / 1000) ? 'missing' : 'expired' }
  return { kind: 'found', reply: { status: Number(result['_http_status'] ?? 200), why: typeof why === 'string' ? why : '', body: result } }
}
/** Takes the answer in. While v1 still types the message, its receipt is read every 2 seconds. */
const follow = async (op: Op, event: OpEvent): Promise<Op> => {
  const next = settle(op, event)
  if (next.state.kind !== 'sending') return next
  await new Promise(done => { setTimeout(done, 2000) })
  return ops.get().some(row => row.id === op.id) ? follow(next, { kind: 'receipt', receipt: await receipt(next) }) : next
}
export const checkOp = async (op: Op): Promise<void> => { await follow(op, { kind: 'receipt', receipt: await receipt(op) }) }

const post = async (tab: Tab, op: Op): Promise<Op> => {
  store(op)
  ops.set([...ops.get().filter(old => old.id !== op.id), op])
  const reply: Reply = tab.send.kind === 'post'
    ? await send(tab.send, { message: op.text, op_id: op.id }, AbortSignal.timeout(PATIENCE))
    : { status: 409, why: tab.send.why, body: {} }
  return follow(op, { kind: 'reply', reply })
}
const fresh = (tab: Tab, text: string): Op => ({
  id: crypto.randomUUID(), tab: tab.id, thread: tab.thread, text, at: Date.now() / 1000, state: { kind: 'sending' },
  after: newest(world.get().chats.get(chatKey(tab.id, tab.thread, ''))?.items ?? []),
})
export const sendMessage = (tab: Tab, text: string): Promise<Op> => post(tab, fresh(tab, text))

/** Only from a tap. The same id is safe while v1 has no receipt; v1 repeats a stored failure for an old id. */
export const sendAgain = async (tab: Tab, op: Op): Promise<Op> => {
  if (!inChat(tab, op)) return op
  const known = await receipt(op)
  if (known.kind === 'missing') return post(tab, { ...op, state: { kind: 'sending' } })
  if (known.kind !== 'found' || called(known.reply).kind === 'accepted') return follow(op, { kind: 'receipt', receipt: known })
  dismissOp(op)
  return post(tab, fresh(tab, op.text))
}

/** Messages that the chat shows now need no line of their own. */
const sweepOps = () => {
  const { chats } = world.get(), all = ops.get(), now = all.map(placed)
  const chat = (op: Op) => chatKey(op.tab, op.thread, '')
  const left = [...new Set(now.map(chat))].flatMap(key =>
    settled(now.filter(op => chat(op) === key), (chats.get(key)?.items ?? []).filter(item => item.kind === 'say')))
  if (left.length === all.length && left.every(op => all.includes(op))) return
  for (const op of all) if (!left.some(row => row.id === op.id)) keep(OP + op.id, '')
  left.filter(op => !all.includes(op)).forEach(store)
  ops.set(left.toSorted((a, b) => a.at - b.at))
}

world.subscribe(sweepOps)
for (const op of ops.get()) if (op.state.kind !== 'refused') void checkOp(op)

const draftKey = (tab: string, thread: string) => `${DRAFT}${tab}/${NO_CHAT.test(thread) ? '' : thread}`
export const draft = {
  /** Text from before the chat had its id moves to that id. */
  open: (tab: string, thread: string): string => {
    const early = draft.get(tab, '')
    if (early !== '' && !NO_CHAT.test(thread)) { draft.set(tab, thread, draft.get(tab, thread) || early); draft.set(tab, '', '') }
    return draft.get(tab, thread)
  },
  get: (tab: string, thread: string) => localStorage.getItem(draftKey(tab, thread)) ?? '',
  set: (tab: string, thread: string, text: string) => { keep(draftKey(tab, thread), text) },
}
