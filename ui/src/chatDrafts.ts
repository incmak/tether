import type { ChatData } from './api'
import type { Draft } from './prefs'

export type Drafts = Record<string, Draft>
export type DraftEdit = string | ((text: string) => string)

export function chatDraftKey(pane: string, chat: Pick<ChatData, 'thread' | 'agent' | 'pending_thread' | 'writable'>) {
  const thread = chat.thread ?? (chat.writable ? chat.pending_thread : undefined) ?? null
  return JSON.stringify(thread === null ? [pane, null, chat.agent] : [pane, thread])
}

export function editDraft(drafts: Drafts, key: string, edit: DraftEdit) {
  const previous = drafts[key]
  const before = previous?.text ?? ''
  const text = typeof edit === 'string' ? edit : edit(before)
  if (before === text) return drafts
  const at = Math.max(Date.now() / 1000, (previous?.at ?? 0) + 0.001)
  return { ...drafts, [key]: { text, at } }
}

export function previousDrafts(drafts: Drafts, pane: string, active: string) {
  const prefix = `[${JSON.stringify(pane)},`
  // A pane-only entry predates conversation keys. Its original conversation is unknown.
  return Object.entries(drafts).filter(([key, draft]) => draft.text && key !== active && (key === pane || key.startsWith(prefix)))
    .sort(([, a], [, b]) => b.at - a.at)
}

export function restoreDraft(drafts: Drafts, active: string, previous: string) {
  const text = drafts[previous]?.text
  if (!text || active === previous) return drafts
  return editDraft(editDraft(drafts, active, current => mergeDraftText(current, text)), previous, '')
}

export function mergeDraftText(current: string, restored: string) {
  return current && restored ? `${current}\n\n${restored}` : current || restored
}
