// Friday's thinking chat: a Claude Opus chat in its own scratch folder that Friday talks to for Mak (B347).
// The server keeps the chat and its turns (server/friday_think.py). These are the browser halves of Friday's tools,
// the poll that speaks each reply's short form, and the list the Friday page shows.
import { useCallback, useEffect, useState } from 'react'
import { errorText, type Api } from './api'
import { replyPart } from './fridayReply'
import { speakable } from './speech'

const PATH = 'friday-think'
const APPROVAL_REQUIRED = 'Friday did not approve this message.'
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
type Watch = (id: string, from?: number) => void

export async function thinkStart(api: Api, args: Record<string, unknown>, watch: Watch) {
  const { first, chat, chat_pane, chat_thread, skill, ticket } = args
  const title = text(args.topic)
  if (!title || typeof first !== 'string' || !first.trim()) return { error: 'Give a topic and your first words.' }
  if (typeof ticket !== 'string' || !ticket) return { error: APPROVAL_REQUIRED }
  try {
    const started = await api<{ id: string; state: ThinkState; chat: string }>(`${PATH}/start`, {
      title, first, ...(text(chat) && { chat, chat_pane, chat_thread }), ...(text(skill) && { skill }), ticket,
    })
    watch(started.id)
    return { ok: true, topic: title, ...started }
  } catch (error) {
    return { error: errorText(error) }
  }
}

/** think_say: the server fills id, pane and thread from its grant and checks the words are the user's own. */
export async function thinkSay(api: Api, args: Record<string, unknown>, watch: Watch) {
  const { id, pane, thread, text: said, skill, ticket } = args
  if (typeof id !== 'string' || typeof pane !== 'string' || typeof thread !== 'string') return { error: 'No thinking chat is open.' }
  if (typeof said !== 'string' || !said.trim()) return { error: 'There is nothing to pass on.' }
  if (typeof ticket !== 'string' || !ticket) return { error: APPROVAL_REQUIRED }
  try {
    const result = await api<{ id: string; n: number; state: ThinkState }>(`${PATH}/say`, {
      id, pane, thread, text: said, ...(text(skill) && { skill }), ticket,
    })
    watch(id, result.n)
    return { ok: true, ...result }
  } catch (error) {
    return { error: errorText(error) }
  }
}

/** think_close: the server resolved the chat Mak agreed to close and sends its id, pane and thread. Close only that one. */
export async function thinkClose(api: Api, args: Record<string, unknown>) {
  const { id, pane, thread } = args
  if (typeof id !== 'string' || typeof pane !== 'string' || typeof thread !== 'string') return { error: 'No thinking chat is open.' }
  try {
    await api(`${PATH}/close`, { id, pane, thread })
    return { ok: true }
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

const FENCE = /^[ \t]*(`{3,}|~{3,})(.*)$/

/**
 * The reply as Mak reads it: tether-speak blocks are for the voice, so the page and "read all" leave them out.
 * Same fence rules as the server's _short (server/friday_think.py): backticks or tildes, closed by a fence at least as long.
 */
export function withoutSpeak(reply: string) {
  const kept: string[] = []
  let fence = ''
  let speak = false
  for (const line of reply.split(/\r?\n/)) {
    if (fence) {
      const end = line.trim()
      const closes = end.length >= fence.length && [...end].every(char => char === fence[0])
      if (!speak) kept.push(line)
      if (closes) { fence = ''; speak = false }
      continue
    }
    const match = FENCE.exec(line)
    if (match) { fence = match[1]; speak = match[2].trim() === 'tether-speak' }
    if (!speak) kept.push(line)
  }
  return kept.join('\n').trimEnd()
}

/**
 * Polls one chat while Claude works and says each new reply's short form once (or why the chat stopped).
 * from: the first turn to speak; earlier replies were heard already. A failed read retries until the deadline.
 */
export function createThinkWatch(api: Api, speak: (text: string) => void) {
  const watches = new Map<string, () => void>()
  const starts = new Map<string, number>()
  const spoken = new Set<string>()
  const once = (key: string, words: string) => { if (!spoken.has(key)) { spoken.add(key); speak(words) } }
  return {
    start(id: string, from = 1) {
      // A restart keeps the earliest turn the old watch still waited for, so its reply is not lost.
      const waiting = starts.get(id)
      if (waiting !== undefined) from = Math.min(from, waiting)
      watches.get(id)?.()
      starts.set(id, from)
      const abort = new AbortController()
      let timer: ReturnType<typeof setTimeout>
      const stop = () => { abort.abort(); clearTimeout(timer); clearTimeout(deadline); watches.delete(id); starts.delete(id) }
      const poll = async () => {
        let chat: ThinkChat | undefined
        try {
          const { chats } = await api<ThinkList>(PATH, undefined, abort.signal, undefined, undefined, 'low')
          chat = chats.find(item => item.id === id)
        } catch {
          if (!abort.signal.aborted) timer = setTimeout(poll, POLL_MS)
          return
        }
        if (abort.signal.aborted) return
        // Closed is final: Mak ended the chat, so a late reply is on the Friday page, not spoken.
        if (!chat || chat.state === 'closed') { stop(); return }
        const turns = chat.turns.filter(turn => turn.n >= from)
        for (const turn of turns) {
          if (turn.reply) once(`${id}:${turn.n}`, `Claude: ${turn.short || 'replied.'}${turn.short_cut ? ' Say read all of it for the rest.' : ''}`)
        }
        if (busy(chat)) { timer = setTimeout(poll, POLL_MS); return }
        stop()
        const last = turns[turns.length - 1]
        if (chat.state === 'failed') once(`${id}:failed`, `The thinking chat about ${chat.title} stopped.${chat.error ? ` ${chat.error}` : ''}`)
        else if (last && !last.reply && chat.error) once(`${id}:${last.n}:error`, chat.error)
        else if (chat.state === 'ready' && !chat.turns.length) once(`${id}:ready`, `The thinking chat about ${chat.title} is ready.`)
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
