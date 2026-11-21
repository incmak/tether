// Friday's thinking chat: a Claude Opus chat in its own scratch folder that Friday talks to for Mak (B347).
// The server keeps the chat and its turns (server/friday_think.py). These are the browser halves of Friday's tools,
// the poll that speaks each reply's short form, and the list the Friday page shows.
import { useCallback, useEffect, useState } from 'react'
import { errorText, type Api } from './api'
import { replyPart } from './fridayReply'
import { speakable } from './speech'

const PATH = 'friday-think'
const POLL_MS = 3000
// The server waits 10 minutes for a reply; the watch stops a little after it.
const WATCH_MS = 11 * 60 * 1000

export type ThinkState = 'starting' | 'ready' | 'thinking' | 'failed' | 'closed'
export interface ThinkTurn {
  n: number
  said: string
  skill: string | null
  at: number
  reply: string | null
  short: string | null
  short_cut: boolean
  replied_at: number | null
}
export interface ThinkChat {
  id: string
  title: string
  state: ThinkState
  error: string | null
  folder: string
  context: string | null
  started: number
  updated: number
  closed_at: number | null
  chat: { pane: string; thread: string; name: string } | null
  asked_close: boolean
  turns: ThinkTurn[]
}
export interface ThinkList { chats: ThinkChat[]; open: string | null }

export const busy = (chat: ThinkChat) => chat.state === 'starting' || chat.state === 'thinking'
export const lastReply = (chat: ThinkChat) => [...chat.turns].reverse().find(turn => turn.reply)
const text = (value: unknown) => typeof value === 'string' ? value.trim() : ''

async function openChat(api: Api) {
  const list = await api<ThinkList>(PATH)
  return list.chats.find(chat => chat.id === list.open)
}

/** think_start: the server read back the topic and heard yes before this runs. */
export async function thinkStart(api: Api, args: Record<string, unknown>, watch: (id: string) => void) {
  const title = text(args.topic)
  const first = text(args.first)
  const chat = text(args.chat)
  if (!title || !first) return { error: 'Give a topic and your first words.' }
  try {
    const started = await api<{ id: string; state: ThinkState; chat: string }>(`${PATH}/start`, { title, first, ...(chat && { chat }) })
    watch(started.id)
    return { ok: true, topic: title, ...started }
  } catch (error) {
    return { error: errorText(error) }
  }
}

/** think_say: the server fills id, pane and thread from its grant and checks the words are the user's own. */
export async function thinkSay(api: Api, args: Record<string, unknown>, watch: (id: string) => void) {
  const { id, pane, thread } = args
  if (typeof id !== 'string' || typeof pane !== 'string' || typeof thread !== 'string') return { error: 'No thinking chat is open.' }
  const said = text(args.text)
  const skill = text(args.skill)
  if (!said) return { error: 'There is nothing to pass on.' }
  try {
    const result = await api<{ id: string; n: number; state: ThinkState }>(`${PATH}/say`, { id, pane, thread, text: said, ...(skill && { skill }) })
    watch(id)
    return { ok: true, ...result }
  } catch (error) {
    return { error: errorText(error) }
  }
}

export async function thinkClose(api: Api) {
  try {
    const chat = await openChat(api)
    if (!chat?.chat) return { error: 'No thinking chat is open.' }
    await api(`${PATH}/close`, { id: chat.id, pane: chat.chat.pane, thread: chat.chat.thread })
    return { ok: true, topic: chat.title }
  } catch (error) {
    return { error: errorText(error) }
  }
}

/** think_read: the short form, or all of the last reply in parts (offset continues a long one). */
export async function thinkRead(api: Api, args: Record<string, unknown>) {
  try {
    const list = await api<ThinkList>(PATH)
    const chat = list.chats.find(item => item.id === list.open) ?? list.chats[0]
    if (!chat) return { error: 'There is no thinking chat.' }
    const turn = lastReply(chat)
    if (!turn?.reply) return { topic: chat.title, state: chat.state, text: busy(chat) ? 'Claude is still thinking.' : 'No reply yet.' }
    if (args.which !== 'all') return { topic: chat.title, state: chat.state, turn: turn.n, text: turn.short ?? '', cut: turn.short_cut }
    const offset = typeof args.offset === 'number' ? args.offset : 0
    return { topic: chat.title, state: chat.state, turn: turn.n, ...replyPart(speakable(withoutSpeak(turn.reply)), offset) }
  } catch (error) {
    return { error: errorText(error) }
  }
}

/** The reply as Mak reads it: the tether-speak block is for the voice, so the page and "read all" leave it out. */
export function withoutSpeak(reply: string) {
  return reply.replace(/\n?```tether-speak[^\n]*\n[\s\S]*?```\s*$/, '').trimEnd()
}

/**
 * Polls one chat until its reply lands, then says the short form once (or why it stopped).
 */
export function createThinkWatch(api: Api, speak: (text: string) => void) {
  const watches = new Map<string, () => void>()
  const spoken = new Set<string>()
  return {
    start(id: string) {
      watches.get(id)?.()
      const abort = new AbortController()
      let timer: ReturnType<typeof setTimeout>
      const stop = () => { abort.abort(); clearTimeout(timer); clearTimeout(deadline); watches.delete(id) }
      const poll = async () => {
        try {
          const { chats } = await api<ThinkList>(PATH, undefined, abort.signal, undefined, undefined, 'low')
          if (abort.signal.aborted) return
          const chat = chats.find(item => item.id === id)
          if (chat && busy(chat)) { timer = setTimeout(poll, POLL_MS); return }
          stop()
          if (!chat) return
          const turn = chat.turns[chat.turns.length - 1]
          const key = `${id}:${turn?.n ?? 0}:${chat.state}`
          if (spoken.has(key)) return
          spoken.add(key)
          if (chat.state === 'failed') speak(`The thinking chat about ${chat.title} stopped.${chat.error ? ` ${chat.error}` : ''}`)
          else if (turn?.reply) speak(`Claude: ${turn.short || 'replied.'}${turn.short_cut ? ' Say read all of it for the rest.' : ''}`)
          else if (chat.error) speak(chat.error)
          else if (chat.state === 'ready' && !turn) speak(`The thinking chat about ${chat.title} is ready.`)
        } catch {
          if (!abort.signal.aborted) stop()
        }
      }
      timer = setTimeout(poll, POLL_MS)
      const deadline = setTimeout(stop, WATCH_MS)
      watches.set(id, stop)
    },
    clear() { for (const stop of [...watches.values()]) stop() },
  }
}

/** Once per open chat: a call that starts with one still open asks whether to close it (Mak, design Q10). */
export async function askToClose(api: Api) {
  try {
    const chat = await openChat(api)
    if (!chat || chat.asked_close) return null
    const { ask_close } = await api<{ ask_close: boolean }>(`${PATH}/asked`, { id: chat.id })
    return ask_close ? chat : null
  } catch {
    return null
  }
}

/** The Friday page's list. It polls fast while Claude works and slowly otherwise; a failed poll keeps the last list. */
export function useThinkChats(api: Api) {
  const [list, setList] = useState<ThinkList | null>(null)
  const [error, setError] = useState('')
  // Bumped by reload(): the effect starts a fresh poll loop.
  const [round, setRound] = useState(0)
  useEffect(() => {
    let live = true
    let timer: ReturnType<typeof setTimeout> | undefined
    let pending = false  // one request at a time: a visibility change during a request must not start a second loop
    const poll = () => {
      if (pending) return
      clearTimeout(timer)
      pending = true
      api<ThinkList>(PATH, undefined, undefined, undefined, undefined, 'low').then(fresh => {
        if (!live) return
        setList(fresh); setError('')
        return fresh.chats.some(busy) ? POLL_MS : 20000
      }, failure => {
        if (live) setError(errorText(failure))
        return 20000
      }).then(next => {
        pending = false
        if (live && next && document.visibilityState === 'visible') timer = setTimeout(poll, next)
      })
    }
    poll()
    const show = () => { if (document.visibilityState === 'visible') poll() }
    document.addEventListener('visibilitychange', show)
    return () => { live = false; clearTimeout(timer); document.removeEventListener('visibilitychange', show) }
  }, [api, round])
  const reload = useCallback(() => setRound(n => n + 1), [])
  return { list, error, reload }
}
