// The ways to the features that stay in v1.
import type { Tab } from './types'
import { draft } from './ops'

const PAGES = {
  new: 'New tab', search: 'Search', attention: 'Needs you', agents: 'Agents', backlog: 'Backlog', reminders: 'Reminders',
  board: 'Work board', work: 'Home', factory: 'Factory', cleanup: 'Clean up', usage: 'Usage', 'spend-limits': 'Spend limits',
  notifications: 'Notifications',
}
export type V1Page = 'chat' | keyof typeof PAGES
export const v1 = (page: V1Page, tab: string): string =>
  page === 'chat' ? `/chat/?ui=v1&session=${encodeURIComponent(tab)}` : `/chat/?ui=v1&go=${page}`
export const v1Pages = Object.entries(PAGES).map(([page, label]) => ({ label, href: `/chat/?ui=v1&go=${page}` }))
export const terminal = (tab: string): string => `/terminal/live/?arg=${encodeURIComponent(`z${tab}`)}`

/** Drafts are separate in v1 and v2, so leaving with unsent text asks first. */
export const mayLeave = (tab: Tab | undefined): boolean =>
  tab === undefined || draft.get(tab.id, tab.thread) === '' || window.confirm('Your text stays in v2. Open v1?')
