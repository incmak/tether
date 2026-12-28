import { uploadImageParts } from './uploadPaths'

export interface QueueEntry {
  id?: number | string
  text: string
  time: string | null
  kind?: 'steer' | 'rejected' | 'queued'
  partial?: boolean
  // Codex, partial entries only: the start that a local send must have. It ends at the first clipped token.
  prefix?: string
  // Direct tabs (B1930): the host will not send a held entry. unsure: a restart hid whether the agent got it.
  held?: boolean
  unsure?: boolean
}

const squash = (text: string) => text.replace(/\s+/g, ' ').trim()
// Claude stores a shell command "!ls" as "! ls", and "!! ls" as "! ! ls". Compare with the "!" marks joined, so a run command leaves the queue.
// Where /plan opens a sidebar, Claude stores "/plan TEXT" as "Plan: TEXT" (2.1.358, B1558).
export const sameCommand = (text: string) => text.replace(/^(?:!\s*)+/, '!').replace(/^\/plan\s+(?=\S)/, 'Plan: ')
// Claude stores a message of only uploaded pictures as "[Image #4] [Image #5]". Compare the number of pictures (B1629).
const PICTURE_LABELS = /^\[Image #\d+\](?: \[Image #\d+\])*$/
function normal(text: string) {
  const line = squash(text)
  if (PICTURE_LABELS.test(line)) return line.replace(/#\d+/g, '#')
  const { paths, rest } = uploadImageParts(line)
  if (paths.length && !rest) return paths.map(() => '[Image #]').join(' ')
  return sameCommand(line)
}

// Claude queues the shell command "!ls" as "ls", and "!! ls" as "! ls": without its first "!" (2.1.358, B1627).
const shellQueued = (text: string) => /^!\s*(\S.*)$/.exec(squash(text))?.[1]

/** B331: which queue entries this message box did not send itself. Each local bubble takes at most one entry.
 *  An exact match (whitespace aside) comes first: two prompts can share a long start, and hiding another sender's prompt
 *  is worse than showing one twice. Claude's display text equals the sent text (2124 queued prompts, 21 Nov 2026).
 *  B638: Codex cuts long entries (a "…" row, a clipped URL) and marks them partial. Only those match by prefix: the
 *  server's prefix, which ends at the first clipped token, as words can follow a clipped URL.
 *  B1627: a local shell command takes only Claude's entry without its first "!", after every exact match: the entry "! ls"
 *  is "!! ls", not "!ls". Only Codex and direct tabs set kind, and they keep the "!".
 *  The entries left came from other senders: Friday, another device or the terminal. */
export function matchQueued<T extends QueueEntry>(entries: T[], local: { text: string }[]): { foreign: T[]; matches: (T | undefined)[] } {
  const texts = entries.map(entry => normal(entry.text))
  const localTexts = local.map(item => normal(item.text))
  const used = new Set<number>()
  const commands = local.map(item => shellQueued(item.text))
  const matches = localTexts.map((text, localIndex) => {
    const index = texts.findIndex((other, at) => !used.has(at) && other === text && (entries[at].kind || !commands[localIndex]))
    if (index < 0) return undefined
    used.add(index)
    return entries[index]
  })
  commands.forEach((command, localIndex) => {
    if (matches[localIndex]) return
    const index = command ? entries.findIndex((entry, at) => !used.has(at) && !entry.kind && squash(entry.text) === command) : -1
    if (index < 0) return
    used.add(index)
    matches[localIndex] = entries[index]
  })
  const prefixes = entries.map(entry => entry.partial ? normal(entry.prefix ?? entry.text.trimEnd().replace(/…$/, '')) : '')
  localTexts.forEach((text, localIndex) => {
    if (matches[localIndex]) return
    const index = prefixes.findIndex((prefix, at) => prefix && !used.has(at) && text.startsWith(prefix))
    if (index < 0) return
    used.add(index)
    matches[localIndex] = entries[index]
  })
  return { foreign: entries.filter((_, index) => !used.has(index)), matches }
}

/** B1942: on a direct tab, a bubble that knows the id of its host entry takes only that entry, so two equal texts
 *  never swap. When that entry has left the queue, the bubble matches nothing. The other bubbles match by text. */
export function matchQueuedById<T extends QueueEntry>(entries: T[], local: { text: string; queueId?: string }[]): { foreign: T[]; matches: (T | undefined)[] } {
  const known = new Set(local.flatMap(item => item.queueId === undefined ? [] : [item.queueId]))
  const byText = matchQueued(entries.filter(entry => entry.id === undefined || !known.has(String(entry.id))), local.filter(item => item.queueId === undefined))
  let next = 0
  const matches = local.map(item => item.queueId === undefined ? byText.matches[next++] : entries.find(entry => entry.id !== undefined && String(entry.id) === item.queueId))
  const used = new Set(matches)
  return { foreign: entries.filter(entry => !used.has(entry)), matches }
}

export function foreignQueued<T extends QueueEntry>(entries: T[], local: { text: string }[]): T[] {
  return matchQueued(entries, local).foreign
}
