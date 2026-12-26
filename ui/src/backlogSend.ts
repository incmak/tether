// Hands a backlog item to an agent: the Backlog sheet's Send panel and Friday's backlog_send use these.
import { ApiError, noResponse } from './api'
import type { Api, Pane } from './api'
import type { Item } from './backlogItems'
import { chatBefore, sendMessage } from './delivery'
import { BACKLOG_CHANGED } from './outbox'

/** What a chat gets with an item: the item, its details, and how to close it. */
export function itemPrompt(item: Item, command?: string) {
  return [
    `Backlog item ${item.ref}: ${item.text}`,
    ...(item.target ? [`- Target: ${item.target}`] : []),
    ...item.details.map(detail => `- ${detail.text}`),
    '',
    command ? `When it is finished, run \`${command} done ${item.ref} "what you did: the commit, PR or outcome"\`.`
      : `When it is finished, mark ${item.ref} done in the backlog with what you did.`,
  ].join('\n')
}

/** Send a message to a tab's current chat, as Friday does: the server refuses a chat that changed. */
export async function sendToTab(api: Api, pane: Pane, message: string, check?: { onChecking: () => void; signal: AbortSignal }) {
  const before = await chatBefore(api, pane.id)
  const thread = before?.thread ?? pane.thread ?? null
  await sendMessage(api, { session: pane.id, thread, message }, { ...check, before })
  return thread
}

/** Who works on an item, as its Doing line names a chat. */
export const chatOwner = (pane: Pane, thread?: string | null) => `${pane.agent} · pane ${pane.id}${thread ? ` · chat ${thread}` : ''}`

/** Start a new tab beside a chat, in its folder, with the item as its task. */
/** A tab start is not safe to repeat: the server starts the tab even when the browser stops waiting. Wait as long as a worktree start
 *  (B1241: a start beside a busy tab took about 20 s; the 10 s default showed an error while the tab started, and a retry made a second tab). */
export const TAB_START_TIMEOUT = 130000

export async function startTab(api: Api, beside: Pane, message: string) {
  const made = await api<{ pane: string; name: string }>('delegate', { session: beside.id, thread: beside.thread, agent: beside.agent, message, context: false, review: false },
    undefined, undefined, TAB_START_TIMEOUT)
  return made
}

/** The server refused the claim, so nothing was sent. */
export class ClaimRefused extends Error {}

/** True only when a failed send surely did not reach the chat; after any other failure a second send could repeat the
 *  task. postMessage rethrows a lost reply (no response, 502, 504) only after a chat read shows that nothing entered.
 *  A 503 is safe only for a draft that blocked the paste. */
export const chatUnsent = (failure: unknown) => failure instanceof ApiError
  ? failure.status < 500 || failure.status === 502 || failure.status === 504
    || (failure.status === 503 && failure.draft && !failure.code && !failure.deliveryUnknown)
  : noResponse(failure)
export const tabUnsent = (failure: unknown) => !noResponse(failure) && failure instanceof ApiError && failure.status < 500

/** B1489: claim the item on the server, then send it, so an item that is done, waits or was taken meanwhile reaches no
 *  chat. seen: the item as the sender saw it. who: the chat that gets it; send can name it more exactly. A send that
 *  surely failed gives the claim back. After an unknown result the claim stays. */
export async function claimAndSend<T>(api: Api, seen: Item, who: string, send: () => Promise<{ value: T; who?: string }>, unsent: (failure: unknown) => boolean) {
  const item = seen.ref
  const changed = () => window.dispatchEvent(new Event(BACKLOG_CHANGED))
  const made = await api<{ claim: string; previous: string[] }>('projects/backlog-claim', { item, who, expect: seen.status?.kind === 'doing' ? seen.status.raw : '' })
    .catch(failure => {
      if (failure instanceof ApiError && failure.status === 400) { changed(); throw new ClaimRefused(failure.message) }
      throw failure
    })
  try {
    const sent = await send().catch(async failure => {
      if (unsent(failure)) await api('projects/backlog-claim', { item, claim: made.claim, previous: made.previous }).catch(() => null)
      throw failure
    })
    // The message is out. If this fails, the claim still shows the item as taken.
    await api('projects/backlog-claim', { item, claim: made.claim, who: sent.who ?? who }).catch(() => null)
    return sent.value
  } finally { changed() }
}

export const agentTabs = (panes: Pane[]) => panes.filter(pane => (pane.agent === 'claude' || pane.agent === 'codex') && pane.writable)
