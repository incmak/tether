// What became of a message that Tether typed into a tab. The chat's own composer (Chat.tsx) shows this on a bubble;
// Quick reply, Backlog, Notes, the action deck, Factory and Live voice use sendMessage or postMessage (B1657, B1659).
import { ApiError, noResponse, readDelivery, serverNow } from './api'
import type { AntigravityDelivery, Api, ChatData } from './api'
import { fetchCommandReceipt, makeOpId } from './factoryApi'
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
const KEEP_OP = 540000  // the server keeps a receipt for 10 minutes
export const CHECKING = 'Checking delivery…'
export const DELIVERY_UNKNOWN = 'Delivery unknown. Open the chat to check before you send it again.'

export const squash = (text: string) => text.replace(/\s+/g, ' ').trim()
export const slashCommand = (text: string) => /^\/[^\s/]+(?:\s|$)/.test(text.trim())
// Claude stores a shell command "!ls" as "! ls", and "!! ls" as "! ! ls". Compare with the "!" marks joined, so a run command leaves the queue.
export const sameCommand = (text: string) => text.replace(/^(?:!\s*)+/, '!')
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

/** The server's own record of a send. `none`: the server did not send it, or it no longer knows. */
export type SendReceipt = { state: 'accepted'; queued: boolean } | { state: 'unconfirmed' } | { state: 'unknown'; error: string; evidence: AntigravityDelivery | null } | { state: 'none' }

/** null: the server could not be asked. Ask again. */
export async function readSendReceipt(api: Api, op: string): Promise<SendReceipt | null> {
  try {
    const { found, receipt } = await fetchCommandReceipt(api, op)
    const result = found ? receipt?.result as Record<string, unknown> | undefined : undefined
    if (result?.accepted === true) return { state: 'accepted', queued: result.delivery === 'queued' }
    if (result?.code === 'delivery-unconfirmed') return { state: 'unconfirmed' }
    if (result?.delivery === 'unknown') return { state: 'unknown', error: typeof result.error === 'string' ? result.error : DELIVERY_UNKNOWN, evidence: readDelivery(result.evidence) }
    return { state: 'none' }
  } catch (failure) {
    return failure instanceof ApiError && failure.status < 500 ? { state: 'none' } : null
  }
}

/** No answer came (offline, timeout, a proxy without its server): the message can still arrive. */
export const replyLost = (failure: unknown) => noResponse(failure) || !(failure instanceof ApiError) || failure.status === 502 || failure.status === 504

interface Outgoing { session: string; thread: string | null; message: string; [field: string]: unknown }
// The ids of sends without an answer. The same text to the same chat uses its id again, so the server cannot send it twice.
const lostOps = new Map<string, { op: string; at: number }>()
const pause = (ms: number) => new Promise(resolve => setTimeout(resolve, ms))

/** Post a message with an operation id. When the reply is lost, ask the server what it did with that id. */
export async function postMessage(api: Api, body: Outgoing, op?: string, wait = DELIVERY_CHECK): Promise<'submitted' | 'queued' | 'unconfirmed'> {
  const key = JSON.stringify([body.session, body.thread, body.message])
  for (const [old, { at }] of lostOps) if (Date.now() - at > KEEP_OP) lostOps.delete(old)
  const id = op ?? lostOps.get(key)?.op ?? makeOpId()
  lostOps.delete(key)
  try {
    const sent = await api<{ delivery?: string }>('message', { ...body, op_id: id })
    return sent?.delivery === 'queued' ? 'queued' : 'submitted'
  } catch (failure) {
    if (failure instanceof ApiError && failure.code === 'delivery-unconfirmed') return 'unconfirmed'
    if (!replyLost(failure)) throw failure
    lostOps.set(key, { op: id, at: Date.now() })
    for (const end = Date.now() + wait; ;) {
      const receipt = await readSendReceipt(api, id)
      if (receipt && receipt.state !== 'none') {
        lostOps.delete(key)
        if (receipt.state === 'accepted') return receipt.queued ? 'queued' : 'submitted'
        if (receipt.state === 'unconfirmed') return 'unconfirmed'
        throw new ApiError(503, receipt.error, false, false, undefined, receipt.evidence)
      }
      if (Date.now() + POLL > end) throw failure
      await pause(POLL)
    }
  }
}

/** Post a message and wait until the chat shows it, when the server could not see that itself. Rejects with
 *  DELIVERY_UNKNOWN when the chat does not show it in time. */
export async function sendMessage(api: Api, body: Outgoing, onChecking?: () => void): Promise<void> {
  const since = serverNow() - 2000
  if (await postMessage(api, body) !== 'unconfirmed') return
  onChecking?.()
  const item = { text: body.message, key: squash(body.message).slice(0, 80) }
  const started = Date.now()
  for (;;) {
    const data = await api<ChatData>(`chat?session=${encodeURIComponent(body.session)}&limit=20`).catch(() => null)
    const waited = Date.now() - started
    if (data && Array.isArray(data.messages)) {
      if (body.thread && data.thread !== body.thread) break
      // An equal prompt that was in the queue before this send is not this one.
      const queued = data.queued?.filter(entry => !entry.time || Date.parse(entry.time) >= since)
      if (arrivals({ ...data, queued }, item, since)) return
      if (waited >= DELIVERY_CHECK && data.state !== 'Working') break
    }
    if (waited >= DELIVERY_CHECK + HOOK_WAIT) break
    await pause(POLL)
  }
  throw new Error(DELIVERY_UNKNOWN)
}
