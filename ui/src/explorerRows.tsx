import { memo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { File, Folder, Image as ImageIcon, Lock, MoreHorizontal, Package } from 'lucide-react'
import { filesUrl, formatModified, formatSize, gitText, kindLabel, pictureSources, shapeOf, thumbSources } from './files'
import type { FileEntry, Shape, SortKey } from './files'
import type { Media } from './ImageViewer'
import { Thumb } from './Thumb'

// The rows and tiles of the Files explorer. They take no handlers: the list listens for them, so a change to one row renders one row.

export interface Row extends FileEntry { full: string; where?: string }
export type TileSize = 's' | 'm' | 'l'

const ICONS: Record<Shape, typeof File> = { dir: Folder, image: ImageIcon, archive: Package, doc: File }
export function EntryIcon({ entry, size }: { entry: FileEntry; size: number }) {
  const shape = shapeOf(entry)
  const Icon = ICONS[shape]
  return <Icon size={size} aria-hidden="true" className={`fx-icon fx-icon-${shape}`} strokeWidth={size > 30 ? 1.4 : 1.8} />
}

const escaped = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
/** The name with the searched words marked. */
export function Marked({ text, query }: { text: string; query: string }) {
  const words = query.split(/[\s*?/]+/).filter(Boolean).sort((a, b) => b.length - a.length)
  if (!words.length) return text
  return text.split(new RegExp(`(${words.map(escaped).join('|')})`, 'gi')).map((part, at) => at % 2 ? <mark key={at}>{part}</mark> : part)
}

const byName = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' })
/** Search hits in another order than best match. Folders stay first, as in a folder. */
export function sortRows(rows: Row[], key: SortKey, asc: boolean): Row[] {
  const name = (a: Row, b: Row) => byName.compare(a.name, b.name) || byName.compare(a.full, b.full)
  const by: Record<SortKey, (a: Row, b: Row) => number> = {
    name, modified: (a, b) => (a.modified ?? 0) - (b.modified ?? 0) || name(a, b),
    size: (a, b) => (a.size ?? 0) - (b.size ?? 0) || name(a, b), kind: (a, b) => byName.compare(kindLabel(a), kindLabel(b)) || name(a, b),
  }
  return [...rows].sort((a, b) => Number(b.dir) - Number(a.dir) || (asc ? 1 : -1) * by[key](a, b))
}

/** What the full view shows for a picture, video or audio file. */
export function mediaOf(row: Row): Media | null {
  if (row.dir || row.secret) return null
  const kind = shapeOf(row) === 'image' ? 'image' : row.kind === 'video' || row.kind === 'audio' ? row.kind : null
  if (!kind) return null
  const pictures = kind === 'image' ? pictureSources(row.full, row) : []
  return { name: row.name, url: filesUrl.raw(row.full), kind, ...(pictures.length > 1 ? { standInUrl: pictures[0], thumbnailUrl: thumbSources(row.full, row)[0] } : {}) }
}

const Git = ({ row }: { row: Row }) => row.git ? <span className="fx-git" title={gitText(row.git)} role="img" aria-label={gitText(row.git)}>{row.git}</span> : null
interface Shown { row: Row; on: boolean; tab: boolean; cut: boolean; drop: boolean; drag: boolean; query: string; rename: ReactNode }
const look = ({ row, on, cut, drop }: Shown) => `${on ? ' selected' : ''}${row.hidden || row.secret ? ' dim' : ''}${cut ? ' cut' : ''}${drop ? ' drop' : ''}`
// hide: an option of a listbox may not hold controls for a screen reader. Space and the menu key do the same there.
const Check = ({ row, on, hide }: Shown & { hide?: boolean }) => <input type="checkbox" data-check aria-hidden={hide} tabIndex={-1} aria-label={`Select ${row.name}`} checked={on} readOnly />
const More = ({ row, hide }: Shown & { hide?: boolean }) => <button type="button" data-cell data-more aria-hidden={hide} tabIndex={-1} className="fx-ib" aria-label={`Options for ${row.name}`} title="Options"><MoreHorizontal size={15} /></button>

export const ListRow = memo(function ListRow(props: Shown & { zone: string }) {
  const { row, on, tab, drag, query, rename } = props
  return <div role="row" data-path={row.full} data-drop={row.dir && !row.secret ? row.full : undefined} aria-selected={on} tabIndex={tab ? 0 : -1} draggable={drag} className={`fx-row${look(props)}`}>
    <span role="gridcell" className="fx-c-check"><Check {...props} /></span>
    <span role="gridcell" className="fx-c-name">
      <EntryIcon entry={row} size={18} />
      {rename ?? <span className="fx-name-text"><span className="fx-name" title={row.name}><Marked text={row.name} query={query} /></span>{row.where && <span className="fx-where" title={row.where}><Marked text={row.where} query={query} /></span>}</span>}
      {row.secret && <Lock size={12} className="fx-secret" aria-label="Secret folder, read only" />}
      <Git row={row} />
    </span>
    <span role="gridcell" className="fx-c-mod">{formatModified(row.modified)}</span>
    <span role="gridcell" className="fx-c-size">{row.dir ? '—' : formatSize(row.size)}</span>
    <span role="gridcell" className="fx-c-kind">{kindLabel(row)}</span>
    <span role="gridcell" className="fx-c-more"><More {...props} /></span>
  </div>
})

export const Tile = memo(function Tile(props: Shown & { size: TileSize }) {
  const { row, on, tab, drag, query, rename, size } = props
  const picture = shapeOf(row) === 'image' && !row.secret
  const thumbs = picture ? size === 'l' ? pictureSources(row.full, row) : thumbSources(row.full, row) : []
  const icon = <EntryIcon entry={row} size={size === 's' ? 36 : size === 'm' ? 48 : 64} />
  return <div role="option" data-path={row.full} data-drop={row.dir && !row.secret ? row.full : undefined} aria-selected={on} tabIndex={tab ? 0 : -1} draggable={drag}
    title={row.where ? `${row.where}/${row.name}` : row.name} className={`fx-tile${look(props)}`}>
    <span className="fx-tile-art">{thumbs.length ? <Thumb key={thumbs[0]} sources={thumbs} fallback={icon} /> : icon}</span>
    <Check {...props} hide /><More {...props} hide />
    {rename ?? <span className="fx-tile-name"><Git row={row} /><span><Marked text={row.name} query={query} /></span></span>}
    {!rename && row.where && <span className="fx-where">{row.where}</span>}
  </div>
})

/** The name field for an inline rename. Enter or leaving the field keeps the name; Esc cancels. The stem is selected first. */
export function RenameBox({ name, onDone }: { name: string; onDone: (name: string | null) => void }) {
  const [value, setValue] = useState(name)
  const done = useRef(false)
  const finish = (next: string | null) => { if (!done.current) { done.current = true; onDone(next) } }
  return <input className="fx-rename" aria-label={`New name for ${name}`} value={value} autoFocus spellCheck={false}
    onFocus={event => { const dot = name.lastIndexOf('.'); event.target.setSelectionRange(0, dot > 0 ? dot : name.length) }}
    onClick={event => event.stopPropagation()} onDoubleClick={event => event.stopPropagation()}
    onChange={event => setValue(event.target.value)}
    onKeyDown={event => { event.stopPropagation(); if (event.key === 'Enter') { event.preventDefault(); finish(value) } else if (event.key === 'Escape') { event.preventDefault(); finish(null) } }}
    onBlur={() => finish(value)} />
}
