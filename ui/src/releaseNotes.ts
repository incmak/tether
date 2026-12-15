export interface ReleaseShot {
  src: string
  alt: string
  caption?: string
}

export interface ReleaseHighlight {
  id: string
  category?: string
  title: string
  description: string
  screenshots?: ReleaseShot[]
}

export interface ReleaseSection {
  title: string
  items: string[]
}

export interface ReleaseEntry {
  version: string
  date?: string
  title?: string
  summary?: string
  highlights?: ReleaseHighlight[]
  sections?: ReleaseSection[]
  url?: string
}

export interface ReleaseNotesManifest {
  latest: string
  releases: ReleaseEntry[]
}

export type InlineRun =
  | { kind: 'text'; text: string }
  | { kind: 'strong'; text: string }
  | { kind: 'code'; text: string }

// Matches CHAT_UI_TYPES in server/server.py (only .png is served as an image type under /chat/).
const LOCAL_SHOT = /^\/chat\/release-notes\/[A-Za-z0-9._-]+(?:\/[A-Za-z0-9._-]+)*\.png$/
const TRUSTED_SHOT_PREFIXES = [
  'https://raw.githubusercontent.com/incmak/tether/',
  'https://github.com/user-attachments/',
  'https://user-images.githubusercontent.com/',
  'https://objects.githubusercontent.com/',
]

export function bareVersion(value: string | null | undefined): string {
  return (value ?? '').trim().replace(/^v/i, '')
}

export function displayVersion(value: string | null | undefined): string {
  const clean = bareVersion(value)
  return clean ? `v${clean}` : ''
}

export function safeReleaseUrl(value: unknown): string {
  if (typeof value !== 'string') return ''
  const trimmed = value.trim()
  return trimmed.startsWith('https://') ? trimmed : ''
}

export function safeShotUrl(value: unknown): string {
  if (typeof value !== 'string') return ''
  const trimmed = value.trim()
  if (!trimmed || trimmed.includes('..') || trimmed.includes('\\')) return ''
  if (LOCAL_SHOT.test(trimmed)) return trimmed
  try {
    const parsed = new URL(trimmed)
    if (parsed.protocol !== 'https:') return ''
    // Check prefix AFTER URL normalization so %2e%2e segments cannot escape the allowed repo prefix.
    if (!TRUSTED_SHOT_PREFIXES.some(prefix => parsed.href.startsWith(prefix))) return ''
    if (parsed.pathname.includes('..') || parsed.pathname.toLowerCase().includes('%2e')) return ''
    return parsed.href
  } catch {
    return ''
  }
}

function cleanShot(raw: unknown): ReleaseShot | null {
  if (!raw || typeof raw !== 'object') return null
  const item = raw as Record<string, unknown>
  const src = safeShotUrl(item.src)
  if (!src) return null
  const alt = typeof item.alt === 'string' && item.alt.trim() ? item.alt.trim() : 'Tether UI screenshot'
  const caption = typeof item.caption === 'string' && item.caption.trim() ? item.caption.trim() : undefined
  return { src, alt, caption }
}

function cleanHighlight(raw: unknown, index: number): ReleaseHighlight | null {
  if (!raw || typeof raw !== 'object') return null
  const item = raw as Record<string, unknown>
  const title = typeof item.title === 'string' ? item.title.trim() : ''
  const description = typeof item.description === 'string' ? item.description.trim() : ''
  const shots = Array.isArray(item.screenshots) ? item.screenshots.map(cleanShot).filter((s): s is ReleaseShot => s !== null) : []
  if (!title && !description && !shots.length) return null
  const id = typeof item.id === 'string' && item.id.trim() ? item.id.trim() : `highlight-${index}`
  const category = typeof item.category === 'string' && item.category.trim() ? item.category.trim() : undefined
  return { id, category, title: title || 'Highlight', description, screenshots: shots.length ? shots : undefined }
}

function cleanSection(raw: unknown): ReleaseSection | null {
  if (!raw || typeof raw !== 'object') return null
  const item = raw as Record<string, unknown>
  const title = typeof item.title === 'string' ? item.title.trim() : ''
  const items = Array.isArray(item.items)
    ? item.items.filter((entry): entry is string => typeof entry === 'string' && entry.trim().length > 0).map(entry => entry.trim())
    : []
  if (!title || !items.length) return null
  return { title, items }
}

export function normalizeReleaseEntry(raw: unknown): ReleaseEntry | null {
  if (!raw || typeof raw !== 'object') return null
  const item = raw as Record<string, unknown>
  const version = displayVersion(typeof item.version === 'string' ? item.version : '')
  if (!version) return null
  const highlights = Array.isArray(item.highlights)
    ? item.highlights.map(cleanHighlight).filter((entry): entry is ReleaseHighlight => entry !== null)
    : []
  const sections = Array.isArray(item.sections)
    ? item.sections.map(cleanSection).filter((entry): entry is ReleaseSection => entry !== null)
    : []
  return {
    version,
    date: typeof item.date === 'string' && item.date.trim() ? item.date.trim() : undefined,
    title: typeof item.title === 'string' && item.title.trim() ? item.title.trim() : undefined,
    summary: typeof item.summary === 'string' && item.summary.trim() ? item.summary.trim() : undefined,
    highlights: highlights.length ? highlights : undefined,
    sections: sections.length ? sections : undefined,
    url: safeReleaseUrl(item.url) || undefined,
  }
}

export function normalizeManifest(raw: unknown): ReleaseNotesManifest | null {
  if (!raw || typeof raw !== 'object') return null
  const data = raw as Record<string, unknown>
  const releases = Array.isArray(data.releases)
    ? data.releases.map(normalizeReleaseEntry).filter((entry): entry is ReleaseEntry => entry !== null)
    : []
  if (!releases.length) return null
  const latest = displayVersion(typeof data.latest === 'string' ? data.latest : releases[0].version) || releases[0].version
  return { latest, releases }
}

/**
 * Look up a release entry in the bundled manifest.
 * When an explicit version is given, returns null if that exact version is not in the manifest
 * (so callers never mislabel a newer or older version with unrelated notes).
 */
export function findRelease(manifest: ReleaseNotesManifest | null, version?: string | null): ReleaseEntry | null {
  if (!manifest?.releases.length) return null
  const target = bareVersion(version)
  if (target) {
    return manifest.releases.find(entry => bareVersion(entry.version) === target) ?? null
  }
  const latest = bareVersion(manifest.latest)
  return manifest.releases.find(entry => bareVersion(entry.version) === latest) ?? manifest.releases[0]
}

export async function fetchReleaseNotes(signal?: AbortSignal): Promise<ReleaseNotesManifest | null> {
  try {
    const response = await fetch('/chat/release-notes.json', { cache: 'no-store', signal })
    if (!response.ok) return null
    const data: unknown = await response.json()
    return normalizeManifest(data)
  } catch {
    return null
  }
}

/** Parse simple inline **bold** and `code` spans safely into structured runs (no HTML injection). */
export function parseInlineRuns(text: string): InlineRun[] {
  const runs: InlineRun[] = []
  const pattern = /(\*\*([^*]+)\*\*|`([^`]+)`)/g
  let cursor = 0
  let match: RegExpExecArray | null
  while ((match = pattern.exec(text)) !== null) {
    if (match.index > cursor) runs.push({ kind: 'text', text: text.slice(cursor, match.index) })
    if (match[2] !== undefined) runs.push({ kind: 'strong', text: match[2] })
    else if (match[3] !== undefined) runs.push({ kind: 'code', text: match[3] })
    cursor = match.index + match[0].length
  }
  if (cursor < text.length) runs.push({ kind: 'text', text: text.slice(cursor) })
  return runs.length ? runs : [{ kind: 'text', text }]
}

/** Parse a GitHub release Markdown body into a structured ReleaseEntry, preserving allowlisted screenshots. */
export function parseReleaseMarkdown(version: string, markdown: string, url?: string): ReleaseEntry {
  const label = displayVersion(version) || 'Update'
  const lines = (markdown || '').replace(/\r\n/g, '\n').split('\n')
  let title: string | undefined
  const summaryLines: string[] = []
  const highlights: ReleaseHighlight[] = []
  const sections: ReleaseSection[] = []
  let activeSection: ReleaseSection | null = null
  let activeHighlight: ReleaseHighlight | null = null
  let inHighlights = false

  const flushSection = () => {
    if (activeSection && activeSection.items.length) sections.push(activeSection)
    activeSection = null
  }
  const flushHighlight = () => {
    if (activeHighlight && (activeHighlight.title || activeHighlight.description || activeHighlight.screenshots?.length)) {
      highlights.push(activeHighlight)
    }
    activeHighlight = null
  }

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i].trim()
    if (!line) continue
    if (line.startsWith('**Full Changelog**:')) continue

    const h1 = /^#\s+(.+)$/.exec(line)
    if (h1 && !title) {
      title = h1[1].trim()
      continue
    }

    const h2 = /^##\s+(.+)$/.exec(line)
    if (h2) {
      flushHighlight()
      flushSection()
      const heading = h2[1].trim()
      inHighlights = /^highlights?\b|^what.?s new\b|^ui\b/i.test(heading)
      if (!inHighlights) activeSection = { title: heading, items: [] }
      continue
    }

    const h3 = /^###\s+(.+)$/.exec(line)
    if (h3) {
      flushHighlight()
      if (inHighlights) {
        activeHighlight = {
          id: `md-h-${highlights.length}`,
          title: h3[1].trim(),
          description: '',
        }
      } else {
        flushSection()
        activeSection = { title: h3[1].trim(), items: [] }
      }
      continue
    }

    const img = /^!\[([^\]]*)\]\(([^)\s]+)(?:\s+"([^"]*)")?\)$/.exec(line)
    if (img) {
      const src = safeShotUrl(img[2])
      if (src) {
        let caption = img[3]?.trim() || undefined
        const nextLine = lines[i + 1]?.trim() ?? ''
        const italic = /^\*([^*]+)\*$/.exec(nextLine)
        if (!caption && italic) {
          caption = italic[1].trim()
          i += 1
        }
        const shot: ReleaseShot = { src, alt: img[1].trim() || 'Tether screenshot', caption }
        if (activeHighlight) {
          activeHighlight.screenshots = [...(activeHighlight.screenshots ?? []), shot]
        } else {
          highlights.push({
            id: `md-shot-${highlights.length}`,
            category: 'UI',
            title: activeSection?.title || shot.alt,
            description: '',
            screenshots: [shot],
          })
        }
      }
      continue
    }

    const bullet = /^[-*]\s+(.+)$/.exec(line)
    if (bullet) {
      if (inHighlights && activeHighlight) {
        activeHighlight.description = activeHighlight.description
          ? `${activeHighlight.description} ${bullet[1].trim()}`
          : bullet[1].trim()
      } else {
        if (!activeSection) activeSection = { title: 'Changes', items: [] }
        activeSection.items.push(bullet[1].trim())
      }
      continue
    }

    if (inHighlights && activeHighlight) {
      activeHighlight.description = activeHighlight.description
        ? `${activeHighlight.description} ${line}`
        : line
    } else if (!activeSection && !highlights.length && !sections.length) {
      summaryLines.push(line)
    } else if (activeSection) {
      activeSection.items.push(line)
    }
  }

  flushHighlight()
  flushSection()

  return {
    version: label,
    title,
    summary: summaryLines.join(' ') || undefined,
    highlights: highlights.length ? highlights : undefined,
    sections: sections.length ? sections : undefined,
    url: safeReleaseUrl(url) || undefined,
  }
}

export function formatReleaseDate(iso?: string): string {
  if (!iso) return ''
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso.trim())
  if (!match) return iso
  const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
  const month = months[Number(match[2]) - 1]
  if (!month) return iso
  return `${month} ${Number(match[3])}, ${match[1]}`
}
