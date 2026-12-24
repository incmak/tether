// Hands a backlog item to an agent: the Backlog sheet's Send panel and Friday's backlog_send use these.
import type { Api, ChatData, Pane } from './api'
import type { Item } from './backlogItems'
import { sendMessage } from './delivery'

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
export async function sendToTab(api: Api, pane: Pane, message: string, onChecking?: () => void) {
  const before = await api<ChatData>(`chat?session=${encodeURIComponent(pane.id)}&limit=4`).catch(() => null)
  const thread = before?.thread ?? pane.thread ?? null
  await sendMessage(api, { session: pane.id, thread, message }, onChecking)
  return thread
}

/** Start a new tab beside a chat, in its folder, with the item as its task. */
/** A tab start is not safe to repeat: the server starts the tab even when the browser stops waiting. Wait as long as a worktree start
 *  (B1241: a start beside a busy tab took about 20 s; the 10 s default showed an error while the tab started, and a retry made a second tab). */
export const TAB_START_TIMEOUT = 130000

export async function startTab(api: Api, beside: Pane, message: string) {
  const made = await api<{ pane: string; name: string }>('delegate', { session: beside.id, thread: beside.thread, agent: beside.agent, message, context: false, review: false },
    undefined, undefined, TAB_START_TIMEOUT)
  return made
}

export const agentTabs = (panes: Pane[]) => panes.filter(pane => (pane.agent === 'claude' || pane.agent === 'codex') && pane.writable)
