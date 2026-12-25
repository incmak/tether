// The page's link to the server: one event stream, one copy of the world, and the only fetch and JSON.parse in v2.
import { SHAPE } from './types'
import type { Account, Detail, Item, Json, Tab, Tool } from './types'

type Frame =
  | { kind: 'hello'; epoch: string; shape: string; reset: boolean }
  | { kind: 'tab'; id: string; seq: number; value: Tab | null }
  | { kind: 'account'; id: string; seq: number; value: Account | null }
  | { kind: 'item'; chat: string; seq: number; value: Item }
  | { kind: 'ready'; seq: number }
export type Link =
  | { kind: 'opening'; since: number } | { kind: 'live'; heard: number } | { kind: 'lost'; since: number; tries: number }
  | { kind: 'offline'; since: number } | { kind: 'signed_out' } | { kind: 'old_page' }
type LinkEvent =
  | { kind: 'frame' } | { kind: 'lost' } | { kind: 'retry' } | { kind: 'net'; online: boolean }
  | { kind: 'health'; status: number; shape: string }
export type Body = { readonly [key: string]: Json }
export type Reply = { status: number; why: string; body: Body }   // status 0 = no answer; why = '' below 300
export type ChatView = { seq: number; start: number; items: readonly Item[] }   // sorted by n; start 0 = the first record is loaded
export type World = {
  epoch: string; seq: number; link: Link
  tabs: ReadonlyMap<string, Tab>; accounts: ReadonlyMap<string, Account>; chats: ReadonlyMap<string, ChatView>
}
const API = '/mobile/api/v2/'
const SILENT = 20_000
const WAITS = [1000, 2000, 4000, 8000, 15_000]
const CHATS = 5            // the last chats stay in memory, so going back is instant

export const chatKey = (tab: string, thread: string, run: string) => `${tab}/${thread}/${run}`

const nextLink = (link: Link, event: LinkEvent, now: number): Link => {
  if (link.kind === 'old_page') return link
  switch (event.kind) {
    case 'frame': return { kind: 'live', heard: now }
    case 'lost': return link.kind === 'opening' || link.kind === 'live' ? { kind: 'lost', since: now, tries: 0 } : link
    case 'retry': return link.kind === 'lost' ? { ...link, tries: link.tries + 1 } : link
    case 'net': return event.online ? { kind: 'opening', since: now } : { kind: 'offline', since: now }
    case 'health':
      if (event.status === 401) return { kind: 'signed_out' }
      return event.shape !== '' && event.shape !== SHAPE ? { kind: 'old_page' } : link
  }
}

let now: World = {
  epoch: '', seq: 0, link: { kind: 'opening', since: Date.now() }, tabs: new Map(), accounts: new Map(), chats: new Map(),
}
const listeners = new Set<() => void>()
export const world = {
  get: () => now,
  subscribe: (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener) } },
}
const publish = (next: World) => { now = next; listeners.forEach(listener => listener()) }
const link = (event: LinkEvent) => {
  const next = nextLink(now.link, event, Date.now())
  if (next.kind === 'live' && now.link.kind === 'live') now = { ...now, link: next }   // a heartbeat redraws nothing
  else if (next !== now.link) publish({ ...now, link: next })
}

const put = <V>(map: ReadonlyMap<string, V>, id: string, value: V | null): ReadonlyMap<string, V> => {
  const next = new Map(map)
  if (value === null) next.delete(id)
  else next.set(id, value)
  return next
}
/** The server puts "Tether cannot read this chat" behind every record. It takes the note back with a plain one. */
const BEHIND = Number.MAX_SAFE_INTEGER
export const newest = (items: readonly Item[]): number | null => items.findLast(item => item.n < BEHIND)?.n ?? null
const takenBack = (item: Item): boolean => item.n === BEHIND && item.kind === 'note' && item.tone === 'plain'
const merge = (old: readonly Item[], fresh: readonly Item[]): readonly Item[] => {
  const byId = new Map(old.map(item => [item.id, item]))
  for (const item of fresh) byId.set(item.id, item)
  return [...byId.values()].filter(item => !takenBack(item)).sort((a, b) => a.n - b.n)
}
const withItems = (chats: World['chats'], chat: string, fresh: readonly Item[], seq: number, start?: number): World['chats'] => {
  const old = chats.get(chat)
  const items = merge(old?.items ?? [], fresh)
  const next = put(chats, chat, null) as Map<string, ChatView>
  next.set(chat, { seq: Math.max(seq, old?.seq ?? 0), start: start ?? old?.start ?? items[0]?.n ?? 0, items })
  while (next.size > CHATS) for (const oldest of next.keys()) { next.delete(oldest); break }
  return next
}

// One batch of frames becomes one new world, so React draws once.
const applied = (before: World, frames: readonly Frame[]): World => {
  let next = before
  const items = new Map<string, Item[]>()
  let seq = before.seq
  for (const frame of frames) {
    switch (frame.kind) {
      case 'hello':
        next = frame.reset
          ? { ...next, epoch: frame.epoch, tabs: new Map(), accounts: new Map(), chats: frame.epoch === next.epoch ? next.chats : new Map() }
          : next
        break
      case 'tab': next = { ...next, tabs: put(next.tabs, frame.id, frame.value) }; break
      case 'account': next = { ...next, accounts: put(next.accounts, frame.id, frame.value) }; break
      case 'item': items.set(frame.chat, [...(items.get(frame.chat) ?? []), frame.value]); break
      case 'ready': break
    }
    if (frame.kind !== 'hello') seq = frame.seq
  }
  for (const [chat, fresh] of items) next = { ...next, chats: withItems(next.chats, chat, fresh, seq) }
  if (showing !== '' && frames.some(frame => frame.kind === 'ready') && !next.chats.has(showing)) {
    next = { ...next, chats: withItems(next.chats, showing, [], seq) }     // the server answered: this chat is empty, not loading
  }
  return { ...next, seq }
}

let source: EventSource | null = null
let draft: Frame[] | null = null       // frames before `ready`: they apply as one
let showing = ''
let timer = 0
let silent = 0

const heard = () => {
  window.clearTimeout(silent)
  silent = window.setTimeout(fail, SILENT)
  link({ kind: 'frame' })
}
const receive = (frame: Frame) => {
  heard()
  if (frame.kind === 'hello' && frame.shape !== SHAPE) {
    link({ kind: 'health', status: 200, shape: frame.shape })
    close()
    return
  }
  if (draft === null) { publish(applied(now, [frame])); return }
  draft.push(frame)
  if (frame.kind !== 'ready') return
  const frames = draft
  draft = null
  publish(applied(now, frames))
}
const close = () => { source?.close(); source = null; window.clearTimeout(silent); window.clearTimeout(timer) }

const open = () => {
  close()
  if (document.hidden || !navigator.onLine || now.link.kind === 'old_page' || now.link.kind === 'signed_out') return
  const query = new URLSearchParams({
    epoch: now.epoch, seq: String(now.seq), chat: showing, chat_seq: String(now.chats.get(showing)?.seq ?? 0),
  })
  draft = []
  source = new EventSource(`${API}events?${query}`)
  source.onmessage = event => { receive(JSON.parse(String(event.data)) as Frame) }
  source.onerror = fail
  silent = window.setTimeout(fail, SILENT)
}
// The browser's own retry repeats the old address, so the page opens each new stream itself.
const fail = () => {
  close()
  link({ kind: 'lost' })
  const tries = now.link.kind === 'lost' ? now.link.tries : 0
  timer = window.setTimeout(() => { void retry() }, WAITS[Math.min(tries, WAITS.length - 1)])
}
const retry = async () => {
  link({ kind: 'retry' })
  const reply = await request('health', {})
  const value = reply.body['value']
  const shape = typeof value === 'object' && value !== null && 'shape' in value && typeof value['shape'] === 'string' ? value['shape'] : ''
  link({ kind: 'health', status: reply.status, shape })
  if (reply.status === 200) open()
  else if (now.link.kind === 'lost') fail()
}
export const tryNow = () => { close(); void retry() }

export const show = (next: string | null) => {
  const chat = next ?? ''
  if (chat === showing) return
  showing = chat
  if (source !== null || now.link.kind !== 'lost') open()
}
export const start = () => {
  document.addEventListener('visibilitychange', () => { if (document.hidden) close(); else open() })
  window.addEventListener('online', () => { link({ kind: 'net', online: true }); open() })
  window.addEventListener('offline', () => { close(); link({ kind: 'net', online: false }) })
  open()
}

const sentence = (body: Body, status: number): string => {
  const said = body['message'] ?? body['error']
  return typeof said === 'string' && said !== '' ? said : `Tether answered ${status} without a reason.`
}
/** Never throws. A path without a leading slash is under /mobile/api/v2/. */
export const request = async (path: string, init: RequestInit): Promise<Reply> => {
  try {
    const answer = await fetch(path.startsWith('/') ? path : API + path, { credentials: 'same-origin', cache: 'no-store', ...init })
    const text = await answer.text()
    let body: Body = {}
    try { body = JSON.parse(text) as Body } catch { if (answer.ok) return { status: 0, why: 'Tether sent an answer that is not JSON.', body } }
    return { status: answer.status, why: answer.ok ? '' : sentence(body, answer.status), body }
  } catch (problem) {
    return { status: 0, why: problem instanceof DOMException && problem.name === 'TimeoutError' ? 'No answer in time.' : 'No connection to Tether.', body: {} }
  }
}

/** Loads the block before the first loaded item. '' or the reason. */
export const older = async (chat: string): Promise<string> => {
  const view = now.chats.get(chat)
  if (view === undefined || view.start === 0) return ''
  const reply = await request(`older?${new URLSearchParams({ chat, before: String(view.start) })}`, {})
  if (reply.why !== '') return reply.why
  const { items, start: first } = reply.body['value'] as unknown as { items: readonly Item[]; start: number }
  publish({ ...now, chats: withItems(now.chats, chat, items, 0, first) })
  return ''
}
/** A string is the reason why there is no detail. */
export const detail = async (chat: string, tool: Tool): Promise<Detail | string> => {
  const query = new URLSearchParams({ chat, id: tool.id, call: String(tool.call), result: String(tool.result) })
  const reply = await request(`tool?${query}`, {})
  return reply.why === '' ? reply.body['value'] as unknown as Detail : reply.why
}
