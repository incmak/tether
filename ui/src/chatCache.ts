import type { ChatData } from './api'

// The last chat snapshot of each pane also serves as the initial data when the pane reopens.
const snapshots = new Map<string, ChatData>()
export const chatCache: ReadonlyMap<string, ChatData> = snapshots

export function cacheChat(pane: string, data: ChatData) {
  snapshots.delete(pane)
  snapshots.set(pane, data)
  if (snapshots.size > 24) {
    const oldest = snapshots.keys().next().value
    if (oldest !== undefined) snapshots.delete(oldest)
  }
}
