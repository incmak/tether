/** Parse the structured "What I need from you:" tail of an assistant reply (server/review_progress.py). */

export interface NeedsYouOption {
  letter: string
  code: string
  recommended: boolean
  text: string
}

export interface NeedsYouItem {
  num: string
  lead: string
  options: NeedsYouOption[]
  extra: string
}

export interface NeedsYouBlock {
  before: string
  heading: string
  intro: string
  items: NeedsYouItem[]
  body: string
  next?: string
  shortcut?: string
  urgent?: string
}

const HEADING = /^(?:#{1,6}[ \t]+)?[*_]*What I need from you[*_]*:[*_]*[ \t]*(.*)$/i
const STATUS = /^Needs you:\s*(yes|no)\.?$/i
const URGENT = /^(?:\*\*|__)?Urgent:(?:\*\*|__)?[ \t]+(.+)$/i
const NEXT = /^(?:\*\*|__)?Next:(?:\*\*|__)?[ \t]+(.+)$/i
const FENCE = /^[ \t]{0,3}(`{3,}|~{3,})/
const ITEM_START = /^(\d+)[.)][ \t]+(\S.*)$/
const OPTION_START = /^[ \t]*(?:[-*+•][ \t]+)?(?:\*\*|__)?([A-Z])(?:\*\*|__)?(?:[ \t]*\((recommended)\))?(?:\*\*|__)?[ \t]*(?:[:.)]|[—–-](?=[ \t]))(?:\*\*|__)?[ \t]+(.+)$/i
const TRAILING_REC = /[ \t]*\(recommended\)(\.?)[ \t]*$/i
const REPLY_SHORTCUT = /\bReply\s+([0-9]+[A-Z](?:[\s,]+[0-9]+[A-Z])*)(?=[.?!,\s]|$)/i

function stripMarks(line: string) {
  return line.replace(/[*_`]/g, '').trim()
}

function findHeadingLine(lines: string[]): { index: number; inline: string } | null {
  let fenceChar = ''
  let fenceLen = 0
  let found: { index: number; inline: string } | null = null
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]
    const fence = FENCE.exec(line)
    if (fence) {
      const ch = fence[1][0]
      if (!fenceChar) {
        fenceChar = ch
        fenceLen = fence[1].length
      } else if (ch === fenceChar && fence[1].length >= fenceLen && line.trim().length === fence[1].length) {
        fenceChar = ''
        fenceLen = 0
      }
      continue
    }
    if (fenceChar) continue
    const match = HEADING.exec(line.trim())
    if (match) found = { index: i, inline: match[1].trim() }
  }
  return found
}

function trimBlankEdges(lines: string[]) {
  let start = 0
  let end = lines.length
  while (start < end && !lines[start].trim()) start++
  while (end > start && !lines[end - 1].trim()) end--
  return lines.slice(start, end)
}

function extractShortcut(next: string | undefined, items: NeedsYouItem[]): string | undefined {
  if (next) {
    const match = REPLY_SHORTCUT.exec(stripMarks(next))
    if (match) {
      return match[1].toUpperCase().replace(/[\s,]+/g, ' ').trim()
    }
  }
  if (!items.length) return undefined
  const recs: string[] = []
  for (const item of items) {
    const found = item.options.filter(option => option.recommended)
    if (found.length !== 1) return undefined
    recs.push(found[0].code)
  }
  return recs.join(' ')
}

export function parseNeedsYou(text: string): NeedsYouBlock | null {
  if (!text || !text.trim()) return null
  const rawLines = text.replace(/\r\n?/g, '\n').split('\n')

  // Inspect trailing status line ("Needs you: yes|no"). Never highlight "Needs you: no".
  const lines = [...rawLines]
  while (lines.length && !lines[lines.length - 1].trim()) lines.pop()
  if (!lines.length) return null

  const statusMatch = STATUS.exec(stripMarks(lines[lines.length - 1]))
  if (statusMatch) {
    if (statusMatch[1].toLowerCase() === 'no') return null
    lines.pop()
    while (lines.length && !lines[lines.length - 1].trim()) lines.pop()
  }

  const heading = findHeadingLine(lines)
  if (!heading) return null

  const before = lines.slice(0, heading.index).join('\n').trimEnd()
  const tail = trimBlankEdges(lines.slice(heading.index + 1))

  let urgent: string | undefined
  if (tail.length) {
    const urgentMatch = URGENT.exec(tail[tail.length - 1].trim())
    if (urgentMatch) {
      urgent = urgentMatch[1].trim()
      tail.pop()
      while (tail.length && !tail[tail.length - 1].trim()) tail.pop()
    }
  }

  let next: string | undefined
  if (tail.length) {
    const nextMatch = NEXT.exec(tail[tail.length - 1].trim())
    if (nextMatch) {
      next = nextMatch[1].trim()
      tail.pop()
      while (tail.length && !tail[tail.length - 1].trim()) tail.pop()
    }
  }

  // Parse numbered items and nested A/B/C options.
  const introLines: string[] = []
  const items: NeedsYouItem[] = []
  let currentItem: NeedsYouItem | null = null
  let currentOption: NeedsYouOption | null = null
  const extraLines: string[] = []
  let inFence = false

  const flushExtra = () => {
    if (currentItem && extraLines.length) {
      const joined = trimBlankEdges(extraLines).join('\n')
      if (joined) currentItem.extra = currentItem.extra ? `${currentItem.extra}\n${joined}` : joined
      extraLines.length = 0
    }
  }

  for (const line of tail) {
    if (FENCE.test(line)) inFence = !inFence
    if (!inFence) {
      const itemMatch = ITEM_START.exec(line.trimEnd())
      if (itemMatch && !/^[ \t]/.test(line)) {
        flushExtra()
        currentOption = null
        currentItem = { num: itemMatch[1], lead: itemMatch[2].trim(), options: [], extra: '' }
        items.push(currentItem)
        continue
      }
      if (currentItem) {
        const optMatch = OPTION_START.exec(line)
        if (optMatch) {
          flushExtra()
          const letter = optMatch[1].toUpperCase()
          let recommended = Boolean(optMatch[2])
          let optText = optMatch[3].trim()
          if (!recommended) {
            const trail = TRAILING_REC.exec(optText)
            if (trail) {
              recommended = true
              optText = `${optText.slice(0, trail.index).trimEnd()}${trail[1]}`
            }
          }
          currentOption = {
            letter,
            code: `${currentItem.num}${letter}`,
            recommended,
            text: optText,
          }
          currentItem.options.push(currentOption)
          continue
        }
      }
    }
    if (!currentItem) {
      introLines.push(line)
    } else if (currentOption && line.trim() && /^[ \t]{2,}/.test(line) && !/^[ \t]*[-*+•][ \t]/.test(line)) {
      currentOption.text = `${currentOption.text} ${line.trim()}`
    } else {
      currentOption = null
      extraLines.push(line)
    }
  }
  flushExtra()

  const intro = trimBlankEdges(introLines).join('\n')
  const body = items.length ? '' : trimBlankEdges([heading.inline, ...tail].filter(Boolean)).join('\n')
  if (!items.length && !body && !next) return null

  const shortcut = extractShortcut(next, items)
  return {
    before,
    heading: 'What I need from you',
    intro: items.length ? trimBlankEdges([heading.inline, intro].filter(Boolean)).join('\n') : '',
    items,
    body,
    next,
    shortcut,
    urgent,
  }
}

export function formatNeedsYouReply(items: NeedsYouItem[], picks: Record<string, string | null>): string {
  return items.map(item => picks[item.num]).filter((code): code is string => Boolean(code)).join(' ')
}

export function parseShortcutPicks(shortcut: string, items: NeedsYouItem[]): Record<string, string> {
  const picks: Record<string, string> = {}
  const byCode = new Map<string, string>()
  for (const item of items) {
    for (const option of item.options) byCode.set(option.code.toUpperCase(), item.num)
  }
  for (const token of shortcut.toUpperCase().split(/[\s,]+/)) {
    const num = byCode.get(token)
    if (num) picks[num] = token
  }
  return picks
}

/** Update only the choice-code prefix written by NeedsYouCard, preserving any text the user already typed. */
export function mergeNeedsYouDraft(current: string, previousCodes: string, nextCodes: string): string {
  const prev = previousCodes.trim()
  const next = nextCodes.trim()
  if (!current) return next
  if (prev && current.startsWith(prev)) {
    const after = current.slice(prev.length)
    if (after === '') return next
    if (/^[\s]/.test(after)) {
      if (!next) return after.replace(/^(?:\r?\n|[ \t]+)/, '')
      return `${next}${after}`
    }
  }
  if (!next) return current
  return `${next}\n${current}`
}
