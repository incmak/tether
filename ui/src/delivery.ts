// What became of a message that Tether typed into a tab. The chat's own composer (Chat.tsx) shows this on a bubble;
// Quick reply, Backlog, Notes, the action deck, Factory and Live voice use sendMessage or postMessage (B1657, B1659).
import { ApiError, DELIVERY_UNKNOWN, noResponse, serverNow } from './api'
import type { Api, ChatData } from './api'
import { matchQueued } from './queueMatch'
import { shellCommand } from './shellCommand'
import { imagesOnly } from './uploadPaths'

// B1625: the reply to a send was lost, but the message can still arrive. Only a chat read that starts this long after the
// failure can say "Not sent", and only when the server has no send to this pane open (ChatData.sending).
export const DELIVERY_CHECK = 10000
// B1619: the server pressed Enter but saw no record in time (code 'delivery-unconfirmed'). Claude writes the record only
// after its prompt hooks end, so the check goes on this much longer while the agent works. It never ends as "Not sent".
export const HOOK_WAIT = 50000
const POLL = 1500
// Claude can record a queued prompt with a time up to 13 s before its queue time.
export const COPY_MARGIN = 30000
export const CHECKING = 'Checking delivery…'

export const squash = (text: string) => text.replace(/\s+/g, ' ').trim()
export const slashCommand = (text: string) => /^\/[^\s/]+(?:\s|$)/.test(text.trim())
// Claude stores a shell command "!ls" as "! ls", and "!! ls" as "! ! ls". Compare with the "!" marks joined, so a run command leaves the queue.
// Where /plan opens a sidebar, Claude stores "/plan TEXT" as "Plan: TEXT" (2.1.358, B1558).
export const sameCommand = (text: string) => text.replace(/^(?:!\s*)+/, '!').replace(/^\/plan\s+(?=\S)/, 'Plan: ')
// The server puts this note before the first prompt after a `!cd` (shell_log.py).
export const FOLDER_NOTE = /^\[Working directory changed to .+? Run commands and resolve relative paths there\.\] /

/** Copies of a prompt that reached the agent since `since` (server time): in the transcript or in the agent's queue.
 *  A prompt shorter than its 80-character key must match in full, so "ok" is not found in "look at the logs".
 *  Claude can wrap a slash command in other text, so a command only has to be in there. */
export function arrivals(data: ChatData, item: { text: string; key: string }, since: number) {
  const key = sameCommand(item.key), images = imagesOnly(item.text)
  const recent = data.messages.filter(message => {
    if (message.role !== 'user' || Date.parse(message.time) < since) return false
    if (images && (message.images ?? 0) > 0) return true
    const shell = shellCommand(message.text)
    const text = sameCommand(squash(shell ? `!${shell.command}` : message.text.replace(FOLDER_NOTE, '')))
    if (slashCommand(item.key)) return text.includes(key)
    return item.key.length < 80 ? text === key : text.startsWith(key)
  })
  return recent.length + (data.queued ?? []).filter(entry => matchQueued([entry], [item]).matches[0]).length
}

/** No answer came (offline, timeout, a proxy without its server): the message can still arrive. */
export const replyLost = (failure: unknown) => noResponse(failure) || !(failure instanceof ApiError) || failure.status === 502 || failure.status === 504

export const newSendId = () => crypto.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`

/** B1659, for a chat read with sends=1: the server's list has this send, or does not go back to it. */
export const inEntered = (data: ChatData, sendId?: string, postedAt = 0) => data.entered !== undefined
  && (!sendId || data.entered.includes(sendId) || postedAt < (data.enteredSince ?? 0))

interface Outgoing { session: string; thread: string | null; message: string; [field: string]: unknown }
/** onChecking runs once, when the answer is not clear and the check starts. signal ends the check, never the send. */
interface Check { onChecking?: () => void; signal?: AbortSignal }
const pause = (ms: number) => new Promise(resolve => setTimeout(resolve, ms))

/** Post a message. When the reply is lost, ask the server for up to `wait` ms if the send may have reached the agent.
 *  'unconfirmed': it may have. Rejects with the failure only when the server says that it has not. */
export async function postMessage(api: Api, body: Outgoing, { wait = DELIVERY_CHECK, onChecking, signal }: Check & { wait?: number } = {}): Promise<'submitted' | 'queued' | 'unconfirmed'> {
  const send = newSendId(), postedAt = serverNow() - 2000
  try {
    const sent = await api<{ delivery?: string }>('message', { ...body, send })
    return sent?.delivery === 'queued' ? 'queued' : 'submitted'
  } catch (failure) {
    const pressed = failure instanceof ApiError && failure.code === 'delivery-unconfirmed'
    if (!pressed && !replyLost(failure)) throw failure
    signal?.throwIfAborted()
    onChecking?.()
    if (pressed) return 'unconfirmed'
    for (const end = Date.now() + wait; ;) {
      const last = Date.now() >= end
      const data = await api<ChatData>(`chat?session=${encodeURIComponent(body.session)}&limit=1&sends=1`, undefined, signal).catch(() => null)
      signal?.throwIfAborted()
      if (data && inEntered(data, send, postedAt)) return 'unconfirmed'
      if (last) {
        if (!data) throw new Error(DELIVERY_UNKNOWN, { cause: failure })
        if (data.sending) return 'unconfirmed'
        throw failure
      }
      await pause(Math.min(POLL, Math.max(0, end - Date.now())))
      signal?.throwIfAborted()
    }
  }
}

/** The chat as it was before a send. sendMessage compares it with later reads. */
export const chatBefore = (api: Api, session: string) => api<ChatData>(`chat?session=${encodeURIComponent(session)}&limit=20`, undefined, undefined, undefined, 5000).catch(() => null)

/** Post a message and wait until the chat shows it, when the server could not see that itself. Rejects with
 *  DELIVERY_UNKNOWN when the chat does not show it in time, and with the abort reason when `signal` ends the check. */
export async function sendMessage(api: Api, body: Outgoing, { before, ...check }: Check & { before?: ChatData | null } = {}): Promise<void> {
  if (before === undefined) before = await chatBefore(api, body.session)
  const sentAt = serverNow() - 2000
  if (await postMessage(api, body, check) !== 'unconfirmed') return
  // Without the earlier chat, an equal prompt that was already there could pass for this one.
  if (!before || !Array.isArray(before.messages)) throw new Error(DELIVERY_UNKNOWN)
  const item = { text: body.message, key: squash(body.message).slice(0, 80) }
  // An equal prompt that waited in the queue can enter the chat now, or with a time before this send. Codex gives a queue entry no time.
  const waiting = (before.queued ?? []).filter(entry => entry.time && matchQueued([entry], [item]).matches[0])
  const since = Math.min(sentAt, ...waiting.map(entry => Date.parse(entry.time!) - COPY_MARGIN).filter(Number.isFinite))
  const seen = arrivals(before, item, since)
  const started = Date.now()
  for (;;) {
    const data = await api<ChatData>(`chat?session=${encodeURIComponent(body.session)}&limit=20`, undefined, check.signal).catch(() => null)
    check.signal?.throwIfAborted()
    const waited = Date.now() - started
    if (data && Array.isArray(data.messages)) {
      if (body.thread && data.thread !== body.thread) break
      if (arrivals(data, item, since) > seen) return
      if (waited >= DELIVERY_CHECK && data.state !== 'Working') break
    }
    if (waited >= DELIVERY_CHECK + HOOK_WAIT) break
    await pause(POLL)
    check.signal?.throwIfAborted()
  }
  throw new Error(DELIVERY_UNKNOWN)
}
