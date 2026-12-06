import { errorText, type Api, type Pane } from './api'
import { closeTab } from './tabSelection'

export const UNBOUND_CLOSE = 'This close has no confirmed chats. Nothing was closed.'

type Target = [pane: string, thread: string, name: string]

const isTarget = (value: unknown): value is Target =>
  Array.isArray(value) && value.length === 3 && value.every(part => typeof part === 'string' && part.length > 0)

/**
 * Friday's close_chats (B613): close only the chats the user heard read back, each in the pane and conversation
 * Friday resolved then. The server closes a chat only while it is idle and needs nothing (DELETE session, if_idle);
 * a chat that changed or started work stays open, and the others still close.
 */
export async function closeChats(api: Api, agents: Pane[], targets: unknown, title: (pane: Pane) => string) {
  if (!Array.isArray(targets) || !targets.length || !targets.every(isTarget)) return { error: UNBOUND_CLOSE }
  const closed: string[] = [], failed: { chat: string; error: string }[] = []
  for (const [id, thread, name] of targets) {
    const pane = agents.find(item => item.id === id)
    if (!pane || pane.thread !== thread) {
      failed.push({ chat: name, error: `${name} changed after I read it back, so it stays open.` })
      continue
    }
    try {
      await closeTab(api, { id, thread }, { ifIdle: true })
      closed.push(title(pane))
    } catch (failure) {
      // Friday speaks only the reasons: each one names its chat ("This task has helpers." does not).
      const reason = errorText(failure)
      failed.push({ chat: name, error: reason.includes(name) ? reason : `${name} stayed open. ${reason}` })
    }
  }
  if (!closed.length) return { error: failed.map(item => item.error).join(' ') }
  return { ok: true, closed, failed }
}
