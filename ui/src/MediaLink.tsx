import { createContext, useCallback, useContext, useSyncExternalStore } from 'react'
import { fileChecks } from './fileChecks'
import { useIsMarkdownCodeBlock } from '@assistant-ui/react-markdown'
import type { Pane } from './api'
import { tabTarget } from './tabLinks'
import { PreviewOpener, artifactUrl, localUrl } from './preview'

// Paths an agent names in a reply (`shots/row-menu.png`, [clip](out/demo.mp4), src/App.tsx:42) open on the phone through
// GET /mobile/api/file. the server decides what may open: home folder only, no secrets. Media, text and Office files open in Tether;
// any other file ('file': an archive or an unsupported document) downloads.
export type Kind = 'image' | 'video' | 'audio' | 'pdf' | 'text' | 'office' | 'html' | 'file'
const KINDS: Record<string, Kind> = {
  png: 'image', jpg: 'image', jpeg: 'image', gif: 'image', webp: 'image',
  mp4: 'video', webm: 'video', mov: 'video', m4v: 'video', mp3: 'audio', m4a: 'audio', wav: 'audio', ogg: 'audio', pdf: 'pdf',
  xlsx: 'office', xlsm: 'office', xls: 'office', ods: 'office', docx: 'office', pptx: 'office' }
// Keep in step with TEXT_SUFFIXES and TEXT_NAMES in media_files.py.
for (const suffix of ('txt md markdown log json jsonl csv tsv yml yaml toml ini cfg conf py js jsx mjs cjs ts tsx css scss html htm xml svg sh zsh bash '
  + 'sql go rs java kt swift c h cc cpp hpp rb php lua diff patch tf graphql proto vue svelte ipynb lock gitignore dockerignore editorconfig').split(' ')) KINDS[suffix] = 'text'
// An HTML page opens as a page, in the preview drawer (PreviewDrawer.tsx); the drawer can show its source.
KINDS.html = 'html'
KINDS.htm = 'html'
const TEXT_NAMES = new Set(['Makefile', 'Dockerfile', 'README', 'LICENSE', 'Procfile', 'Gemfile', 'Justfile', 'CODEOWNERS'])
// A bare document or other file name needs one of these extensions, so "Node.js" or "e.g." is not a file; a path with a folder may have any.
const DOCUMENTS = new Set(('xlsx xls xlsm ods docx doc odt rtf pptx ppt odp key numbers pages epub zip tar gz tgz bz2 xz 7z rar '
  + 'dmg pkg apk ipa heic avif tiff psd sketch fig').split(' '))

const FILE_URL = /^file:\/\/(?:localhost(?=\/))?/i

// "src/a.png:12", "file:///x.png", and "file:///a.ts#L10-L20" name files; the line number is kept for text files.
// A file:// URL always names a file, so it needs no known extension. Its path is percent-decoded after the anchor is cut: %23 is a "#" in the name.
export function mediaPath(text: string) {
  const url = FILE_URL.test(text.trim())
  const raw = text.trim().replace(FILE_URL, '')
  const anchor = /#L(\d+)(?:-L?\d+)?$/i.exec(raw)
  const noAnchor = anchor ? raw.slice(0, anchor.index) : raw
  const colon = /:(\d+)(?::\d+)?$/.exec(noAnchor)
  const line = Number(anchor?.[1] ?? colon?.[1]) || undefined
  const named = colon ? noAnchor.slice(0, colon.index) : noAnchor
  const path = url ? safeDecode(named) : named
  if (!path || /\s/.test(path) && !path.includes('/') || /^[a-z][\w+.-]*:\/\//i.test(path) || path.length > 1024) return null
  const name = path.split('/').pop() ?? ''
  const suffix = name.includes('.') ? name.split('.').pop()!.toLowerCase() : ''
  const other = /^[a-z0-9]{1,10}$/.test(suffix) && /[a-z]/.test(suffix) && (DOCUMENTS.has(suffix) || path.includes('/'))
  const kind: Kind | undefined = TEXT_NAMES.has(name) ? 'text' : KINDS[suffix] ?? (other || url ? 'file' : undefined)
  return kind ? { path, kind, line } : null
}

// A path in plain reply text. It needs a known extension; a bare word like "Node.js" (no folder, no lowercase file name) is a name, not a file.
const TOKEN = /(^|[\s([{"'<])((?:~|\.{1,2})?\/?[\w@+-][\w.@+-]*(?:\/[\w.@+-]+)*(?::\d+(?::\d+)?)?)(?=$|[\s)\]}"'>,;!?]|[.:](?:\s|$))/g
function plainPaths(text: string) {
  const found: { start: number; end: number; raw: string }[] = []
  for (const match of text.matchAll(TOKEN)) {
    const raw = match[2].replace(/\.+$/, '')
    if (!raw.includes('/') && /^([A-Z]\w*|d3|three|chart|express)\.js$/.test(raw)) continue
    if (!mediaPath(raw)) continue
    const start = match.index! + match[1].length
    found.push({ start, end: start + raw.length, raw })
  }
  return found
}

type Node = { type: string; value?: string; url?: string; identifier?: string; children?: Node[]; data?: { hProperties?: Record<string, string> } }
// Remark plugin: turn file paths in plain text into links that Link (below) opens in Tether, and preserve
// markdown [label](file:///...) and [label][ref] links in data-path before react-markdown's defaultUrlTransform strips file:// to "".
export function remarkPaths() {
  const keep = (node: Node, url: string) => {
    node.data = { ...node.data, hProperties: { ...node.data?.hProperties, 'data-path': url } }
  }
  // The file:// target of each [ref]: definition. As in Markdown, the first definition of a name wins.
  const definitions = (node: Node, found = new Map<string, string>()) => {
    if (node.type === 'definition' && node.identifier && !found.has(node.identifier)) found.set(node.identifier, node.url?.trim() ?? '')
    node.children?.forEach(child => definitions(child, found))
    return found
  }
  let targets = new Map<string, string>()
  const walk = (node: Node) => {
    if (node.type === 'link') {
      const url = typeof node.url === 'string' ? node.url.trim() : ''
      if (FILE_URL.test(url)) {
        keep(node, url)
        node.url = '#'
      }
      return
    }
    if (node.type === 'linkReference') {
      const url = targets.get(node.identifier ?? '') ?? ''
      if (FILE_URL.test(url)) keep(node, url)
      return
    }
    if (!node.children) return
    node.children = node.children.flatMap(child => {
      if (child.type !== 'text' || !child.value) { walk(child); return [child] }
      const found = plainPaths(child.value)
      if (!found.length) return [child]
      const parts: Node[] = []
      let at = 0
      for (const item of found) {
        if (item.start > at) parts.push({ type: 'text', value: child.value.slice(at, item.start) })
        parts.push({ type: 'link', url: '#', data: { hProperties: { 'data-path': item.raw } }, children: [{ type: 'text', value: item.raw }] })
        at = item.end
      }
      if (at < child.value.length) parts.push({ type: 'text', value: child.value.slice(at) })
      return parts
    })
  }
  return (tree: Node) => { targets = definitions(tree); walk(tree) }
}

export const MediaOpener = createContext<((path: string, kind: Kind, line?: number) => void) | null>(null)

export const FilePane = createContext<string | null>(null)

/** The live tabs and how to open one, so a tab name in a reply opens that tab (tabLinks.ts). */
export const TabOpener = createContext<{ panes: Pane[]; current: Pane; open: (pane: Pane) => void } | null>(null)

function useTab(text: string) {
  const tabs = useContext(TabOpener)
  const pane = tabs && text ? tabTarget(text, tabs.panes, tabs.current) : null
  return pane && tabs ? { pane, open: () => tabs.open(pane) } : null
}

function useFileState(path: string | undefined) {
  const pane = useContext(FilePane)
  const subscribe = useCallback((listener: () => void) => pane && path
    ? fileChecks.subscribe(pane, path, listener) : () => {}, [pane, path])
  const snapshot = useCallback(() => pane && path ? fileChecks.stateOf(pane, path) : 'closed', [pane, path])
  return useSyncExternalStore(subscribe, snapshot, snapshot)
}

// Code inside a link stays plain: a second link inside it would nest one anchor in another.
const InsideLink = createContext(false)

// `always`: a file:// link opens without the check, so a missing or refused file shows the reason in the viewer.
function useOpen(text: string, always = false) {
  const open = useContext(MediaOpener)
  const media = mediaPath(text)
  const state = useFileState(always ? undefined : media?.path)
  return { media, open: open && media && (always || state === 'open' || state === 'unknown')
    ? () => open(media.path, media.kind, media.line) : null }
}

export function InlineCode(props: React.ComponentProps<'code'>) {
  const block = useIsMarkdownCodeBlock()
  const text = typeof props.children === 'string' ? props.children : ''
  const { media, open } = useOpen(block ? '' : text)
  const inLink = useContext(InsideLink)
  const tab = useTab(block || media || inLink ? '' : text)
  const preview = useContext(PreviewOpener)
  // `http://localhost:5173/` or `localhost:5173` in code: the dev server opens in the preview drawer.
  const local = preview && !block && !media && !inLink && !tab ? localUrl(text, true) : null
  if (local) return <FileLink open={() => preview!.open(local)} label={`Preview ${local.path}`}><code {...props} /></FileLink>
  if (tab) return <FileLink open={tab.open} label={`Open the tab ${text}`}><code {...props} /></FileLink>
  if (!open || inLink) return <code {...props} className={media ? [props.className, 'file-chip'].filter(Boolean).join(' ') : props.className} />
  return <FileLink open={open} label={`${media?.kind === 'file' ? 'Download' : 'Open'} ${text}`}><code {...props} /></FileLink>
}

export function Link({ href = '', children, ...props }: React.ComponentProps<'a'>) {
  const found = (props as Record<string, unknown>)['data-path'] as string | undefined
  const named = (props as Record<string, unknown>)['data-tab'] as string | undefined
  const tab = useTab(named ?? '')
  const { media, open } = useOpen(named !== undefined ? '' : found ?? (/^(https?|mailto):/i.test(href) ? '' : safeDecode(href)),
    FILE_URL.test(found ?? ''))
  if (named !== undefined) return tab ? <FileLink open={tab.open} label={`Open the tab ${named}`}>{children}</FileLink> : <>{children}</>
  if (open) return <FileLink open={open}>{children}</FileLink>
  if (found || media) return <span className="file-chip">{children}</span>
  return <WebLink {...props} href={href}>{children}</WebLink>
}

// A claude.ai artifact this chat published opens its local copy in the preview drawer. A link to a dev server on the
// agent's machine (http://localhost:5173/) opens there too: the phone cannot reach that address. Other links open in a new browser tab.
function WebLink({ href = '', children, ...props }: React.ComponentProps<'a'>) {
  const preview = useContext(PreviewOpener)
  const trimmed = href.trim()
  // Never emit <a href="" target="_blank">: browsers resolve "" to /chat/ and open a duplicate Tether window.
  if (!trimmed) return <span>{children}</span>
  const remote = artifactUrl(trimmed)
  const artifact = remote ? preview?.artifactFor(remote) : undefined
  const local = preview ? localUrl(trimmed) : null
  if (preview && local) return <FileLink open={() => preview.open(local)} label={`Preview ${local.path}`}>{children}</FileLink>
  if (preview && artifact) return <FileLink open={() => preview.open({ path: artifact.path, title: artifact.title, remote: artifact.url })} label={`Preview ${artifact.title}`}>{children}</FileLink>
  return <a {...props} href={trimmed} target="_blank" rel="noreferrer"><InsideLink.Provider value>{children}</InsideLink.Provider></a>
}

// A link, not a button: it flows and wraps with the text around it. Enter and Space both open it.
export function FileLink({ open, label, children }: { open: () => void; label?: string; children: React.ReactNode }) {
  return <a href="#" role="button" className="file-link" aria-label={label} data-ui-label="File link"
    onClick={event => { event.preventDefault(); open() }}
    onKeyDown={event => { if (event.key === ' ') { event.preventDefault(); open() } }}>
    <InsideLink.Provider value>{children}</InsideLink.Provider></a>
}

/** Save a file the server sends as an attachment. */
export function saveFile(url: string, name: string) {
  const link = document.createElement('a')
  link.href = url
  link.download = name
  document.body.appendChild(link)
  link.click()
  link.remove()
}

function safeDecode(text: string) { try { return decodeURIComponent(text) } catch { return text } }
