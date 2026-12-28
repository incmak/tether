import { RetryButton } from './Retry'
import { Loading, SkeletonRows } from './Skeleton'
import { useCallback, useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { CSSProperties, ReactNode } from 'react'
import { flushSync } from 'react-dom'
import { ArrowDown, ArrowDownUp, ArrowUp, AtSign, BookMarked, ChevronLeft, ChevronRight, ClipboardPaste, Columns2, Copy, CopyPlus, Download, Eye, Folder, FolderInput, FolderOpen, FolderPlus, FolderSearch, Home, LayoutGrid, List, Lock, MessageCircle, Pencil, Pin, PinOff, Plus, RefreshCw, Scissors, Search, SquareTerminal, Trash2, Upload, X } from 'lucide-react'
import { ApiError, errorText } from './api'
import type { Api, Pane } from './api'
import { needsYou, paneTitle } from './Sidebar'
import { anchorOf } from './hooks'
import type { Anchor } from './hooks'
import { FolderPicker, ItemMenu, TrashConfirm, UploadPanel, ZipConfirm } from './ExplorerWrites'
import type { MenuItem } from './ExplorerWrites'
import { mentionText, onUploadDone, putBack, startUploads, summary, writes } from './fileWrites'
import type { Done } from './fileWrites'
import { DRAG_FILES, clipText, plural, setFileClip, useFileClip } from './fileClipboard'
import { keepListing, peekListing } from './listingCache'
import { BACK_KEY, FORWARD_KEY, isNavKey } from './navKeys'
import type { Listing } from './listingCache'
import { ListRow, RenameBox, Tile, mediaOf, sortRows } from './explorerRows'
import type { Row, TileSize } from './explorerRows'
import { ImageViewer } from './ImageViewer'
import type { Media } from './ImageViewer'
import { PathBar } from './PathBar'
import { SourceImage } from './Thumb'
import { holdThumbs } from './thumbQueue'
import { FileToast } from './FileToast'
import type { FileMessage } from './FileToast'
import { useFolderWatch } from './folderWatch'
import { TextViewer } from './TextViewer'
import type { TextFile } from './TextViewer'
import { OfficeViewer, isOffice } from './OfficeViewer'
import type { OfficeFile } from './OfficeViewer'
import { SECRET_FILE, baseName, crumbs, filesUrl, formatSize, fullDate, gitText, joinPath, kindLabel, parentOf, pictureSources, readSecrets, secretsLeftOut, typedPath } from './files'
import type { FileEntry, FileList, FilePreview, FileSearch, FileStat, PlacesData, SecretsState, SortKey, ViewMode } from './files'
import './Explorer.css'
import { keyLabel } from './keys'
import { wheelSideways } from './wheelSideways'
import { useTetherZone } from './zone'
import { shownWorking } from './paneState'

const MENU_ICONS = { open: FolderOpen, add: AtSign, terminal: SquareTerminal, rename: Pencil, duplicate: CopyPlus, copyTo: Copy, moveTo: FolderInput, copyPath: Copy, pin: BookMarked, download: Download, trash: Trash2, cut: Scissors, paste: ClipboardPaste, inFolder: FolderSearch, pinFolder: Pin, unpinFolder: PinOff, newFolder: FolderPlus, upload: Upload, refresh: RefreshCw }

// The desktop Files screen (slices 1 to 3: browse, hand-offs, writes). Layout from Explorer.dc.html: Places, folder tabs, a toolbar, the list or grid, and a details pane.

interface Tab { id: number; path: string; back: string[]; fwd: string[] }
/** session: the chat whose folder the explorer last opened at. A different active chat moves the explorer to its folder. */
interface Stored { tabs: Tab[]; active: number; view: ViewMode; hidden: boolean; sort: SortKey; asc: boolean; tile?: TileSize; session?: string }
const STORE = 'tether-files'
const NO_ENTRIES: FileEntry[] = []
/** The File manager panel beside a chat keeps its own view settings. Its folder lives in the panel layout. */
const PANEL_STORE = 'tether-files-panel'
const HOME_TAB = (id = 1): Tab => ({ id, path: '~', back: [], fwd: [] })
function loadStored(key: string): Stored {
  const base: Stored = { tabs: [HOME_TAB()], active: 0, view: 'list', hidden: false, sort: 'name', asc: true }
  try {
    const raw = JSON.parse(localStorage.getItem(key) ?? 'null') as Partial<Stored> | null
    if (!raw) return base
    const tabs = Array.isArray(raw.tabs) ? raw.tabs.filter(tab => typeof tab?.path === 'string').slice(0, 12).map((tab, at) => ({ id: at + 1, path: tab.path, back: [], fwd: [] })) : []
    return {
      tabs: tabs.length ? tabs : base.tabs,
      active: Math.min(Math.max(0, Number(raw.active) || 0), Math.max(0, tabs.length - 1)),
      view: raw.view === 'grid' ? 'grid' : 'list', hidden: raw.hidden === true,
      sort: (['name', 'modified', 'size', 'kind'] as const).includes(raw.sort as SortKey) ? raw.sort as SortKey : 'name', asc: raw.asc !== false, tile: raw.tile === 's' || raw.tile === 'l' ? raw.tile : 'm',
      session: typeof raw.session === 'string' ? raw.session : undefined,
    }
  } catch { return base }
}


/** Copy text. the server page may be plain http on the tailnet, where navigator.clipboard is missing. */
async function copyText(text: string) {
  try { await navigator.clipboard.writeText(text); return true } catch { /* fall back */ }
  const box = document.createElement('textarea')
  box.value = text; box.setAttribute('readonly', ''); box.style.position = 'fixed'; box.style.opacity = '0'
  document.body.appendChild(box); box.select()
  let done: boolean
  try { done = document.execCommand('copy') } catch { done = false }
  box.remove()
  return done
}

/** Open this folder; with select, select that item in it ("Show in Files" from a chat). */
export interface FilesTarget { path: string; select?: string }
/** How a folder looked when the user left it. Back and Forward show it that way again. */
interface Visit { query: string; everywhere: boolean; focus: string; top: number; shown: number }
/** Rows that render at first. More follow as the list scrolls. */
const FIRST_ROWS = 300
/** Rows sit in blocks of about this many. The browser skips a whole block that is far from the screen, so a folder with thousands of files stays quick. */
const BLOCK = 60
const SORTS: { key: SortKey; label: string }[] = [{ key: 'name', label: 'Name' }, { key: 'modified', label: 'Modified' }, { key: 'size', label: 'Size' }, { key: 'kind', label: 'Kind' }]
const TILES: { size: TileSize; label: string }[] = [{ size: 's', label: 'Small tiles' }, { size: 'm', label: 'Medium tiles' }, { size: 'l', label: 'Large tiles' }]
/** New and large files are what people look for, so those orders start with them. */
const startsUp = (key: SortKey) => key === 'name' || key === 'kind'

interface Props {
  api: Api
  panes: Pane[]
  /** The active chat. The explorer starts at its folder. */
  pane?: Pane
  /** Open this folder (the panel column's "Open in Files", a chat's "Show in Files"), then call onTarget. */
  target: FilesTarget | null
  onTarget: () => void
  /** Put @paths in the active chat's message draft and go to the chat. */
  onAddToMessage: (paths: string[]) => void
  /** Open a side shell at this folder in the chat's panel column. */
  onTerminalHere: (folder: string) => void
  /** "Pin to project" for one file: the active chat's session project. */
  onPin?: { label: string; run: (path: string) => void }
  /** The full screen: show this folder in the panel beside the active chat. */
  onSplit?: (folder: string) => void
  /** Set when this is the File manager panel beside a chat: one folder, no tabs. saved: the folder its layout holds. start: where a panel without one opens. */
  panel?: { saved?: string; start: string | null; onFolder: (folder: string) => void; onFullScreen: (folder: string) => void }
}

export function Explorer({ api, panes, pane, target, onTarget, onAddToMessage, onTerminalHere, onPin, onSplit, panel }: Props) {
  const zone = useTetherZone()
  const [stored, setStored] = useState(() => panel ? { ...loadStored(PANEL_STORE), tabs: [{ ...HOME_TAB(), path: panel.saved ?? panel.start ?? '~' }], active: 0 } : loadStored(STORE))
  const [places, setPlaces] = useState<PlacesData | null>(null)
  const [placesTick, setPlacesTick] = useState(0)
  const sessionCwd = places?.sessions.find(item => item.session === pane?.id)?.cwd
  const { tabs, view, hidden, sort, asc } = stored
  const active = Math.min(stored.active, tabs.length - 1)
  const tab = tabs[active]
  const cwd = tab.path
  const store = panel ? PANEL_STORE : STORE
  useEffect(() => { try { localStorage.setItem(store, JSON.stringify({ ...stored, tabs: stored.tabs.map(item => ({ path: item.path })) })) } catch { /* private window */ } }, [store, stored])
  const patch = useCallback((change: Partial<Stored> | ((current: Stored) => Partial<Stored>)) => setStored(current => ({ ...current, ...(typeof change === 'function' ? change(current) : change) })), [])
  // A move made before the places arrive counts as this chat's visit, so the chat's folder does not replace it.
  const visited = panel ? undefined : pane?.id
  const setTab = useCallback((change: (tab: Tab) => Tab) => patch(current => ({ session: visited ?? current.session, tabs: current.tabs.map((item, at) => at === Math.min(current.active, current.tabs.length - 1) ? change(item) : item) })), [patch, visited])

  const [query, setQuery] = useState('')
  const [search, setSearch] = useState('')
  useEffect(() => { const timer = setTimeout(() => setSearch(query.trim()), 300); return () => clearTimeout(timer) }, [query])
  const [selected, setSelected] = useState<string[]>([])
  const [focusPath, setFocusPath] = useState('')
  const [toast, setToast] = useState<FileMessage | null>(null)
  const hush = useCallback(() => setToast(null), [])
  const say = (text: string, undo?: FileMessage['undo']) => setToast({ text, undo })
  /** Search all of Home, not only this folder. */
  const [everywhere, setEverywhere] = useState(false)
  const [hitSort, setHitSort] = useState<{ key: SortKey; asc: boolean } | null>(null)
  const [reloadTick, setReloadTick] = useState(0)
  const [full, setFull] = useState<{ media?: Media; path?: string; text?: TextFile; office?: OfficeFile } | null>(null)
  const focusFirst = useRef(false)
  const hadFocus = useRef(false)
  const listRef = useRef<HTMLDivElement>(null)
  const rootRef = useRef<HTMLElement>(null)

  // Navigation. Each tab keeps its own back and forward lists.
  /** The text the path bar starts with, or null while it shows the crumbs. */
  const [typing, setTyping] = useState<string | null>(null)
  // To open the path bar is a visit too: a cancelled edit stays in this folder.
  const type = (text: string) => { setTyping(text); patch(current => ({ session: visited ?? current.session })) }
  // What the user leaves behind in a folder, by tab and path. here: the same for the folder that shows now.
  const visits = useRef(new Map<string, Visit>())
  const here = useRef({ key: '', query: '', everywhere: false, focus: '', shown: FIRST_ROWS })
  /** The scroll position to set when the next rows show. */
  const scrollRef = useRef<number | null>(null)
  const [growth, setGrowth] = useState({ key: '', count: FIRST_ROWS })
  const leave = useCallback(() => {
    hadFocus.current = !!rootRef.current?.contains(document.activeElement)
    const { key, ...rest } = here.current
    visits.current.delete(key)
    visits.current.set(key, { ...rest, top: listRef.current?.scrollTop ?? 0 })
    if (visits.current.size > 100) visits.current.delete(visits.current.keys().next().value!)
  }, [])
  const reset = useCallback((visit?: Visit) => {
    setTyping(null); setSelected([]); setHitSort(null)
    setFocusPath(visit?.focus ?? ''); setQuery(visit?.query ?? ''); setSearch(visit?.query.trim() ?? ''); setEverywhere(visit?.everywhere ?? false)
    scrollRef.current = visit?.top ?? 0
  }, [])
  /** Leave this folder. to: the tab and path to show as they were. */
  const revisit = (id: number, path: string) => {
    leave()
    const visit = visits.current.get(`${id}|${path}`)
    reset(visit)
    if (visit) setGrowth({ key: `${path}|${visit.query.trim()}`, count: visit.shown })
  }
  const go = useCallback((path: string) => {
    leave(); reset()
    setTab(item => item.path === path ? item : { ...item, path, back: [...item.back, item.path].slice(-50), fwd: [] })
  }, [setTab, leave, reset])
  // The layout holds the panel's folder. A move here goes into the layout. A folder that the layout brings (a saved layout,
  // Back, another window) opens here and is not saved again. last: the layout's folder at the last look. shown: the folder both agree on.
  const inLayout = useRef({ last: panel?.saved, shown: panel?.saved })
  useEffect(() => {
    if (!panel) return
    const at = inLayout.current
    if (panel.saved !== at.last) {
      at.last = panel.saved
      if (panel.saved && panel.saved !== at.shown) { at.shown = panel.saved; go(panel.saved); return }
    }
    if (cwd !== at.shown) { at.shown = cwd; panel.onFolder(cwd) }
  }, [cwd, panel, go])
  const back = () => { if (!tab.back.length) return; revisit(tab.id, tab.back[tab.back.length - 1]); setTab(item => ({ ...item, path: item.back[item.back.length - 1], back: item.back.slice(0, -1), fwd: [item.path, ...item.fwd] })) }
  const fwd = () => { if (!tab.fwd.length) return; revisit(tab.id, tab.fwd[0]); setTab(item => ({ ...item, path: item.fwd[0], fwd: item.fwd.slice(1), back: [...item.back, item.path] })) }
  /** Go to the parent and select the folder that was open, so its place in the list is not lost. */
  const up = (focus = false) => { const parent = parentOf(cwd); if (parent) { go(parent); pointAt(cwd, focus) } }
  const pickTab = (at: number) => { if (at === active) return; revisit(tabs[at].id, tabs[at].path); patch(current => ({ session: visited ?? current.session, active: at })) }
  const newTab = (path = sessionCwd ?? '~') => { leave(); reset(); patch(current => ({ session: visited ?? current.session, tabs: [...current.tabs, { ...HOME_TAB(Math.max(...current.tabs.map(item => item.id)) + 1), path }], active: current.tabs.length })) }
  const closeTab = (at: number) => {
    if (tabs.length < 2) return
    if (at === active) reset()
    patch(current => { const next = current.tabs.filter((_, n) => n !== at); return { session: visited ?? current.session, tabs: next, active: Math.min(current.active > at || current.active === next.length ? current.active - 1 : current.active, next.length - 1) } })
  }
  // A folder in a tab: switch to the tab that shows it, or open a new tab. select: then select that item.
  const revealRef = useRef<{ path: string; focus: boolean } | null>(null)
  const pointAt = (path: string, focus = true) => { setSelected([path]); setFocusPath(path); revealRef.current = { path, focus } }
  const showIn = (folder: string, select?: string) => {
    const at = panel ? active : tabs.findIndex(item => item.path === folder)
    // The folder already shows: load it again, so the item is there to select.
    if (select && at === active && folder === cwd) setReloadTick(n => n + 1)
    if (at === active) go(folder); else if (at >= 0) pickTab(at); else newTab(folder)
    if (select) pointAt(select)
  }
  // "Open in Files" from the panel column, "Show in Files" from a chat. A chat path may be absolute: stat gives its ~ path and folder.
  useEffect(() => {
    if (!target) return
    onTarget()
    // eslint-disable-next-line react-hooks/set-state-in-effect -- Consume the external Files target in the same effect as navigation and focus.
    if (!panel && pane && stored.session !== pane.id) patch({ session: pane.id })
    if (!target.select) { showIn(target.path); return }
    api<FileStat & { parent?: string | null }>(filesUrl.stat(target.select)).then(
      stat => { if (stat.secret) say(SECRET_FILE); showIn(stat.parent ?? parentOf(stat.path) ?? '~', stat.secret ? undefined : stat.path) },
      failure => say(errorText(failure)))
  })

  // The "Show secret folders" read window. the server runs the clock; this only shows it and turns the switch off on time.
  // The state comes with every list and places answer; the switch POSTs files/secrets.
  const [secrets, setSecrets] = useState<SecretsState>({ on: false, expires: 0 })
  const [now, setNow] = useState(() => Date.now())
  const takeSecrets = useCallback((wire: FileList['secrets']) => {
    if (!wire) return
    const next = readSecrets(wire)
    setSecrets(current => current.on === next.on && current.expires === next.expires ? current : next)
  }, [])
  const switchSecrets = async (on: boolean) => {
    try {
      const next = readSecrets(await api<FileList['secrets']>(filesUrl.secrets(), { on }))
      setSecrets(next)
      say(next.on ? `Secret folders show for ${Math.round((next.expires - Date.now()) / 60000)} minutes. Read only.` : 'Secret folders are hidden again.')
    } catch (failure) { say(errorText(failure)) }
  }
  const secretsLeft = secrets.on ? Math.max(0, (secrets.expires - now) / 1000) : 0
  useEffect(() => {
    if (!secrets.on) return
    // eslint-disable-next-line react-hooks/set-state-in-effect -- Refresh the wall clock when the server's secret window changes, before the first interval tick.
    setNow(Date.now())
    const tick = setInterval(() => setNow(Date.now()), 15000)
    // the server ends the window at expires_at. Turn the switch off on time; the listing reloads without secret items.
    const end = setTimeout(() => { setSecrets({ on: false, expires: 0 }); say('Secret folders are hidden again.') }, Math.max(0, secrets.expires - Date.now()) + 250)
    return () => { clearInterval(tick); clearTimeout(end) }
  }, [secrets])

  // The folder listing, or the search results under this folder. Sort and filters run on the server.
  const [listing, setListing] = useState<Listing | null>(null)
  const base = search && everywhere ? '~' : cwd
  const listKey = search ? `${base}|${hidden}|?${search}|${secrets.on}` : `${cwd}|${hidden}|${sort}|${asc}|${secrets.on}`
  useEffect(() => {
    const controller = new AbortController()
    const url = search ? filesUrl.search(base, search, hidden) : filesUrl.list(cwd, hidden, sort, asc)
    api<FileList | FileSearch>(url, undefined, controller.signal).then(
      data => {
        if (controller.signal.aborted) return
        // The window may be open before this screen knows it: the answer says so.
        const wire = 'secrets' in data ? data.secrets : undefined
        const open = secrets.on || !!wire && readSecrets(wire).on
        setListing({ key: listKey, attempt: reloadTick, data: open ? data : keepListing(listKey, data) })
        takeSecrets(wire)
      },
      failure => {
        if (controller.signal.aborted) return
        // A refresh that cannot reach the server keeps the rows it has.
        setListing(old => old?.key === listKey && old.data && !(failure instanceof ApiError) ? { ...old, attempt: reloadTick }
          : { key: listKey, attempt: reloadTick, error: errorText(failure), status: failure instanceof ApiError ? failure.status : 0 })
      })
    return () => controller.abort()
  }, [api, cwd, base, hidden, sort, asc, search, secrets.on, listKey, reloadTick, takeSecrets])
  // A folder that was open before shows at once, and a reload keeps its rows. fresh: the server answered for this load.
  const current = listing?.key === listKey ? listing : peekListing(listKey)
  const fresh = !!current && current.attempt === reloadTick
  const loadingList = !current || !!current.error && !fresh
  const data = current?.data
  const unsearched = secretsLeftOut(data && 'skipped' in data ? data.skipped?.secret : 0)
  const entries = data ? 'hits' in data ? data.hits : data.entries : NO_ENTRIES
  const rows: Row[] = useMemo(() => {
    const all = entries.map(entry => {
      const full = entry.path ?? joinPath(cwd, entry.name)
      const where = search && entry.path ? parentOf(entry.path) ?? undefined : undefined
      return { ...entry, full, where: where && where !== base ? where.slice(base === '/' ? 1 : base.length + 1) || undefined : undefined }
    })
    return search && hitSort ? sortRows(all, hitSort.key, hitSort.asc) : all
  }, [entries, cwd, base, search, hitSort])
  // Search results do not say whether they are in a repository.
  const listRepo = data && 'repo' in data ? !!data.repo : undefined
  const [lastRows, setLastRows] = useState<Row[]>([])
  if (current && lastRows !== rows) setLastRows(rows)
  // Keep the old rows while the next folder loads, so the list does not flash empty.
  const shownRows = current ? rows : lastRows
  const byPath = useMemo(() => new Map(shownRows.map(row => [row.full, row])), [shownRows])
  const picked = selected.map(path => byPath.get(path)).filter((row): row is Row => !!row)
  const one = picked.length === 1 ? picked[0] : null
  const chosen = useMemo(() => new Set(selected), [selected])
  const focusAt = useMemo(() => shownRows.findIndex(row => row.full === focusPath), [shownRows, focusPath])
  const focused = focusAt >= 0 ? focusPath : shownRows[0]?.full ?? ''
  // The rows that render: the first ones, more after a scroll, and always the row with the focus.
  const growKey = `${cwd}|${search}`
  const shown = Math.min(shownRows.length, Math.max(growth.key === growKey ? growth.count : FIRST_ROWS, focusAt + 60))
  // A block of tiles holds full lines only, else the grid would have gaps.
  const [columns, setColumns] = useState(1)
  const perBlock = Math.ceil(BLOCK / columns) * columns
  const blocks = useMemo(() => Array.from({ length: Math.ceil(shown / perBlock) }, (_, at) => shownRows.slice(at * perBlock, Math.min(shown, (at + 1) * perBlock))), [shownRows, shown, perBlock])
  const someRows = shown > 0
  useLayoutEffect(() => {
    const root = listRef.current
    if (!root || !someRows) return
    const measure = () => {
      const grid = root.querySelector('.fx-grid .fx-block')
      setColumns(grid ? Math.max(1, getComputedStyle(grid).gridTemplateColumns.split(' ').length) : 1)
    }
    measure()
    const watch = new ResizeObserver(measure)
    watch.observe(root)
    return () => watch.disconnect()
  }, [view, stored.tile, someRows])
  const moreRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const node = moreRef.current
    if (!node) return
    const watch = new IntersectionObserver(seen => { if (seen.some(item => item.isIntersecting)) setGrowth({ key: growKey, count: shown + FIRST_ROWS }) }, { root: listRef.current, rootMargin: '1200px' })
    watch.observe(node)
    return () => watch.disconnect()
  }, [growKey, shown, view, shownRows.length])
  const tabId = tab.id
  useEffect(() => { here.current = { key: `${tabId}|${cwd}`, query, everywhere, focus: focused, shown } }, [tabId, cwd, query, everywhere, focused, shown])
  useLayoutEffect(() => {
    if (scrollRef.current === null || !current) return
    listRef.current?.scrollTo({ top: scrollRef.current })
    scrollRef.current = null
  })

  // "Show in Files": scroll the selected item into view once its folder has loaded.
  useEffect(() => {
    const want = revealRef.current
    if (!want || !current) return
    const node = listRef.current?.querySelector<HTMLElement>(`[data-path="${CSS.escape(want.path)}"]`)
    // Rows from an earlier visit may not have the item yet: wait for the new ones.
    if (node || fresh) revealRef.current = null
    if (!node) return
    // A new folder shows its name field: focus that, not the row, or the field loses focus and keeps the name.
    if (want.focus) (node.querySelector<HTMLElement>('.fx-rename') ?? node).focus()
    node.scrollIntoView({ block: 'center' })
  }, [current, fresh])
  useEffect(() => {
    if (!current) return
    // The row that had the focus is gone with its folder. The keys still belong to this list.
    const lost = hadFocus.current && document.activeElement === document.body
    hadFocus.current = false
    if (!focusFirst.current && !lost) return
    focusFirst.current = false
    ;(listRef.current?.querySelector<HTMLElement>('[data-path][tabindex="0"]') ?? listRef.current)?.focus({ preventScroll: true })
  }, [current])

  const reloadNow = useCallback(() => setReloadTick(n => n + 1), [])
  useFolderWatch(api, cwd, !search && !current?.error, rootRef, reloadNow)

  // Places: pinned folders, a folder for each session at its cwd, and the disk.
  useEffect(() => {
    const controller = new AbortController()
    const load = () => api<PlacesData>(filesUrl.places(), undefined, controller.signal).then(data => { setPlaces(data); takeSecrets(data.secrets) }, () => {})
    void load()
    const timer = setInterval(load, 60000)
    // Back from another tab or app: the secrets window may have ended or opened elsewhere.
    const again = () => { if (document.visibilityState === 'visible') void load() }
    document.addEventListener('visibilitychange', again)
    return () => { clearInterval(timer); controller.abort(); document.removeEventListener('visibilitychange', again) }
  }, [api, takeSecrets, placesTick])

  // Details: stat and preview of the one selected item.
  const [detail, setDetail] = useState<{ path: string; stat?: FileStat; preview?: FilePreview; error?: string } | null>(null)
  const detailPath = one?.full ?? ''
  const detailDir = !!one?.dir
  const [detailFor, setDetailFor] = useState({ api, path: detailPath, dir: detailDir })
  if (detailFor.api !== api || detailFor.path !== detailPath || detailFor.dir !== detailDir) {
    setDetailFor({ api, path: detailPath, dir: detailDir })
    if (detailPath) setDetail({ path: detailPath })
  }
  useEffect(() => {
    if (!detailPath) return
    const controller = new AbortController()
    const signal = controller.signal
    api<FileStat>(filesUrl.stat(detailPath), undefined, signal).then(stat => setDetail(old => old?.path === detailPath ? { ...old, stat } : old),
      failure => { if (!signal.aborted) setDetail(old => old?.path === detailPath ? { ...old, error: errorText(failure) } : old) })
    if (!detailDir) api<FilePreview>(filesUrl.preview(detailPath), undefined, signal).then(preview => setDetail(old => old?.path === detailPath ? { ...old, preview } : old),
      failure => { if (!signal.aborted) setDetail(old => old?.path === detailPath ? { ...old, preview: { kind: 'none', reason: errorText(failure) } } : old) })
    return () => controller.abort()
  }, [api, detailPath, detailDir])
  const shownDetail = detail?.path === detailPath ? detail : null

  // Is this folder itself secret? Only possible while the window is open; then stat tells. Until it answers, treat it as secret.
  const [cwdStat, setCwdStat] = useState<{ path: string; secret: boolean } | null>(null)
  useEffect(() => {
    if (!secrets.on) return
    const controller = new AbortController()
    api<FileStat>(filesUrl.stat(cwd), undefined, controller.signal).then(stat => setCwdStat({ path: cwd, secret: !!stat.secret }), () => {})
    return () => controller.abort()
  }, [api, cwd, secrets.on])
  const inSecret = secrets.on && (cwdStat?.path !== cwd || cwdStat.secret)
  // Secret items never go into a message, a download or a write.
  const plain = (items: Row[]) => !inSecret && items.length > 0 && !items.some(row => row.secret)
  const addLabel = pane ? `Add to ${paneTitle(pane)} message` : 'Add to message'
  const addToMessage = (items: Row[]) => { if (plain(items)) onAddToMessage(items.map(row => row.full)) }
  const terminalHere = (folder: string) => { if (!inSecret) onTerminalHere(folder) }

  // Actions.
  const copyPath = async (path: string) => say(await copyText(path) ? `Copied ${path}` : 'Could not copy. Select the path and copy it.')
  const openFull = (row: Row, inRepo?: boolean, loaded?: FilePreview) => {
    if (row.dir) { go(row.full); return }
    const preview = loaded ?? (shownDetail?.path === row.full ? shownDetail.preview : undefined)
    if (row.secret || shownDetail?.path === row.full && shownDetail.stat?.secret) return
    if (isOffice(row.name)) { setFull({ office: { path: row.full, url: filesUrl.raw(row.full) } }); return }
    if (preview?.kind === 'none') return
    const media = mediaOf(row)
    if (media) setFull({ media, path: row.full })
    else if (row.kind === 'pdf') window.open(filesUrl.raw(row.full), '_blank', 'noopener')
    else if (preview?.kind === 'text' || row.kind === 'code' || row.kind === 'text') setFull({ text: { path: row.full, url: filesUrl.raw(row.full), repo: inRepo ?? listRepo } })
  }
  // The path bar. A folder opens in this tab; a file opens too, with its folder behind it.
  const openTyped = async (text: string, signal: AbortSignal) => {
    const stat = await api<FileStat & { parent?: string | null }>(filesUrl.stat(typedPath(text, cwd)), undefined, signal)
    if (signal.aborted) return
    focusFirst.current = !!stat.dir
    if (stat.dir) { if (stat.path === cwd) closeTyping(true); else go(stat.path); return }
    if (stat.secret && !secrets.on) throw new Error(SECRET_FILE)
    const folder = stat.parent ?? parentOf(stat.path) ?? '~'
    const name = stat.name ?? baseName(stat.path)
    const kind = stat.kind ?? 'other'
    // The name does not say what this file is (NOTICE, .env.example): the preview does. Without one, the details pane says why.
    const preview = kind === 'other' && !isOffice(name) ? await api<FilePreview>(filesUrl.preview(stat.path), undefined, signal).catch(() => undefined) : undefined
    if (signal.aborted) return
    go(folder)
    if (name.startsWith('.')) patch({ hidden: true })
    reload([stat.path])
    openFull({ name, dir: false, size: stat.size, modified: stat.modified, kind, secret: stat.secret, full: stat.path }, !!stat.git, preview)
  }
  const closeTyping = (refocus: boolean) => {
    setTyping(null)
    if (refocus) requestAnimationFrame(() => (listRef.current?.querySelector<HTMLElement>('[data-path][tabindex="0"]') ?? rootRef.current?.querySelector<HTMLElement>('[data-nav="edit"]'))?.focus())
  }
  // A full view gets every connection: thumbnail loads wait until it closes.
  const viewing = !!full
  const fullRow = full?.path ? byPath.get(full.path) : undefined
  // Next and previous in the full view: every picture, video and audio file here, in the order of the list.
  const gallery = useMemo(() => shownRows.flatMap(row => { const media = mediaOf(row); return media ? [{ media, path: row.full }] : [] }), [shownRows])
  const galleryMedia = useMemo(() => gallery.map(item => item.media), [gallery])
  useEffect(() => viewing ? holdThumbs() : undefined, [viewing])
  const activate = (row: Row, keyboard = false) => {
    if (row.dir) { if (keyboard) focusFirst.current = true; go(row.full) }
    else { setSelected([row.full]); setFocusPath(row.full) }
  }
  /** Where a Shift selection starts. */
  const anchorRef = useRef('')
  const toggleSelect = (row: Row) => { setFocusPath(row.full); anchorRef.current = row.full; setSelected(current => current.includes(row.full) ? current.filter(path => path !== row.full) : [...current, row.full]) }
  const selectTo = (path: string, add = false) => {
    if (!byPath.has(anchorRef.current)) anchorRef.current = focused
    const from = shownRows.findIndex(row => row.full === anchorRef.current), to = shownRows.findIndex(row => row.full === path)
    const range = shownRows.slice(Math.min(from, to), Math.max(from, to) + 1).map(row => row.full)
    setSelected(current => add ? [...new Set([...current, ...range])] : range)
  }
  const sortBy = (key: SortKey) => {
    // Search results: first this order, then the other way, then best match again.
    if (search) setHitSort(now => now?.key !== key ? { key, asc: startsUp(key) } : now.asc === startsUp(key) ? { key, asc: !now.asc } : null)
    else patch(current => ({ sort: key, asc: current.sort === key ? !current.asc : startsUp(key) }))
  }

  // Writes (slice 3). Every write reloads the folder and selects what it made. Secret items never get a write.
  const [menu, setMenu] = useState<{ at: Anchor; title: string; items: MenuItem[] } | null>(null)
  const clip = useFileClip()
  const cutPaths = useMemo(() => new Set(clip?.move ? clip.paths : []), [clip])
  /** The folder under a drag. */
  const [dropAt, setDropAt] = useState('')
  const dragged = useRef<string[]>([])
  const [renaming, setRenaming] = useState('')
  const [trash, setTrash] = useState<Row[] | null>(null)
  const [zip, setZip] = useState<string[] | null>(null)
  const [picker, setPicker] = useState<{ move: boolean; rows: Row[] } | null>(null)
  const [dropping, setDropping] = useState(false)
  const uploadInput = useRef<HTMLInputElement>(null)
  const reload = (select?: string[]) => {
    setReloadTick(n => n + 1)
    if (select) { setSelected(select); setFocusPath(select[0] ?? ''); revealRef.current = select[0] ? { path: select[0], focus: true } : null }
  }
  const writable = (items: Row[]) => !inSecret && plain(items)
  const canUpload = !inSecret && !search && !current?.error
  // Reload this folder when an upload into it ends. Uploads keep going on other screens.
  const cwdRef = useRef(cwd)
  useEffect(() => { cwdRef.current = cwd }, [cwd])
  useEffect(() => {
    return onUploadDone(upload => { if (upload.folder === cwdRef.current) setReloadTick(n => n + 1) })
  }, [])
  const upload = (list: File[], folder = cwd) => { if (canUpload && list.length) startUploads(folder, list) }
  const newFolder = async () => {
    try { const made = await writes.mkdir(api, cwd, 'New folder'); reload([made.path]); setRenaming(made.path) }
    catch (failure) { say(errorText(failure)) }
  }
  const rename = async (row: Row, name: string) => {
    const wanted = name.trim()
    if (!wanted || wanted === row.name) { setRenaming(''); return }
    try { const done = await writes.rename(api, row.full, wanted); setRenaming(''); reload([done.path])
      say(`Renamed to ${done.name}.`, undoMove([{ from: row.full, path: done.path }])) }
    catch (failure) { setRenaming(''); say(errorText(failure)) }
  }
  const duplicate = async (row: Row) => {
    try {
      const made = await writes.duplicate(api, row.full)
      say(`Made ${made.name}.${made.skipped?.secret ? ` ${made.skipped.secret} secret items were left out.` : ''}`)
      reload([made.path])
    } catch (failure) { say(errorText(failure)) }
  }
  const undoMove = (done: Done[]) => async () => {
    try {
      const back = await putBack(api, done)
      say(summary('Put back', back))
      reload(back.done.filter(path => parentOf(path) === cwdRef.current))
    } catch (failure) { say(errorText(failure)); reload() }
  }
  /** Returns an error for the dialog, or null when it can close. */
  const transfer = async (move: boolean, paths: string[], folder: string) => {
    try {
      const result = await (move ? writes.move : writes.copy)(api, paths, folder)
      if (!result.done.length && result.failed.length) return summary('', result)
      setPicker(null)
      say(summary(`${move ? 'Moved' : 'Copied'} to ${baseName(folder)}:`, result), move && result.done.length ? undoMove(result.done) : undefined)
      reload(folder === cwd ? result.done.map(item => item.path) : move ? [] : undefined)
      return null
    } catch (failure) { return errorText(failure) }
  }
  const send = async (move: boolean, paths: string[], folder: string) => { const failure = await transfer(move, paths, folder); if (failure) say(failure); return !failure }
  const toTrash = async (rows: Row[]) => {
    try {
      const result = await writes.trash(api, rows.map(row => row.full))
      if (!result.done.length && result.failed.length) return summary('', result)
      setTrash(null)
      say(summary('Moved to the trash:', result), async () => {
        try {
          const back = await writes.restore(api, result.done)
          say(summary('Restored', back))
          reload(back.done.map(item => item.path).filter(path => parentOf(path) === cwdRef.current))
        } catch (failure) { say(errorText(failure)) }
      })
      reload([])
      return null
    } catch (failure) { return errorText(failure) }
  }
  const inPanel = !!panel
  // Copy, cut and paste. The system clipboard gets the paths as text, so they also paste into a message or a terminal.
  const toClip = (rows: Row[], move: boolean) => {
    const paths = rows.map(row => row.full)
    setFileClip({ paths, move })
    say(`${move ? 'Cut' : 'Copied'} ${paths.length === 1 ? rows[0].name : plural(paths.length)}. Open a folder and paste.`)
    return clipText(paths)
  }
  const paste = async (folder = cwd) => {
    if (!clip || inSecret) return
    const paths = clip.move ? clip.paths.filter(path => parentOf(path) !== folder) : clip.paths
    if (!paths.length) { setFileClip(null); return }
    if (await send(clip.move, paths, folder) && clip.move) setFileClip(null)
  }
  /** These keys also work when the focus is on a place, a crumb or nothing. A field, a dialog and a hidden screen keep their own. */
  const notMine = (event: ClipboardEvent) => !(event.target instanceof Element) || !!event.target.closest('input, textarea, [contenteditable]') || !!document.querySelector('dialog[open]') || !rootRef.current?.offsetParent
  const onClip = useEffectEvent((event: ClipboardEvent) => {
    if (notMine(event) || !event.clipboardData || !window.getSelection()?.isCollapsed) return
    const cutting = event.type === 'cut'
    const rows = picked.length ? picked : focusAt >= 0 && listRef.current?.contains(event.target as Element) ? [shownRows[focusAt]] : []
    if (!(cutting ? writable(rows) : plain(rows))) return
    event.preventDefault()
    event.clipboardData.setData('text/plain', toClip(rows, cutting))
  })
  const onPaste = useEffectEvent((event: ClipboardEvent) => {
    if (notMine(event) || !event.clipboardData) return
    const files = [...event.clipboardData.files]
    // A newer copy from another app wins over files cut or copied here earlier.
    if (files.length) { event.preventDefault(); if (canUpload) upload(files); return }
    if (clip && event.clipboardData.getData('text/plain').replace(/\r/g, '') === clipText(clip.paths)) { event.preventDefault(); void paste() }
  })
  useEffect(() => {
    // The panel takes them only while the focus is in it: the chat beside it has its own.
    const area: HTMLElement | Window | null = inPanel ? rootRef.current : window
    const clipKey = (event: Event) => onClip(event as ClipboardEvent), pasteKey = (event: Event) => onPaste(event as ClipboardEvent)
    area?.addEventListener('copy', clipKey); area?.addEventListener('cut', clipKey); area?.addEventListener('paste', pasteKey)
    return () => { area?.removeEventListener('copy', clipKey); area?.removeEventListener('cut', clipKey); area?.removeEventListener('paste', pasteKey) }
  }, [inPanel])
  // Drag items onto a folder, a crumb or a place. Ctrl or Alt copies.
  const canDrop = (folder: string, copy: boolean) => !inSecret && !!folder && dragged.current.length > 0 && !dragged.current.some(path => path === folder || folder.startsWith(`${path}/`)) && (copy || dragged.current.some(path => parentOf(path) !== folder))
  const onDragStart = (event: React.DragEvent) => {
    const row = rowOf(event.target)
    if (!row) return
    const rows = chosen.has(row.full) ? picked : [row]
    if (!plain(rows)) { event.preventDefault(); return }
    dragged.current = rows.map(item => item.full)
    event.dataTransfer.setData(DRAG_FILES, JSON.stringify(dragged.current))
    event.dataTransfer.setData('text/plain', mentionText(dragged.current))
    event.dataTransfer.effectAllowed = 'copyMove'
    const badge = document.createElement('div')
    badge.className = 'fx-drag'; badge.textContent = rows.length === 1 ? row.name : plural(rows.length)
    document.body.appendChild(badge)
    event.dataTransfer.setDragImage(badge, -12, -8)
    setTimeout(() => badge.remove())
  }
  const dropFolder = (event: React.DragEvent) => (event.target as Element).closest<HTMLElement>('[data-drop]')?.dataset.drop ?? ''
  const onDragOver = (event: React.DragEvent) => {
    if (!event.dataTransfer.types.includes(DRAG_FILES)) return
    const folder = dropFolder(event), copy = event.ctrlKey || event.altKey
    const ok = canDrop(folder, copy)
    setDropAt(ok ? folder : '')
    if (ok) { event.preventDefault(); event.dataTransfer.dropEffect = copy ? 'copy' : 'move' }
  }
  const onDrop = (event: React.DragEvent) => {
    setDropAt('')
    if (!event.dataTransfer.types.includes(DRAG_FILES)) return
    const folder = dropFolder(event), copy = event.ctrlKey || event.altKey
    if (!canDrop(folder, copy)) return
    event.preventDefault()
    void send(!copy, copy ? dragged.current : dragged.current.filter(path => parentOf(path) !== folder), folder)
  }
  // Pinned folders are a synced setting.
  const pins = (places?.pinned ?? []).map(item => typeof item === 'string' ? item : item.path)
  const setPins = async (next: string[]) => {
    try { await api('prefs', { changes: { 'files.pinned': next } }); setPlacesTick(n => n + 1) }
    catch (failure) { say(errorText(failure)) }
  }
  const pinItem = (path: string): MenuItem | null => path === '~' || !places ? null : pins.includes(path)
    ? { label: 'Unpin from Places', icon: MENU_ICONS.unpinFolder, run: () => void setPins(pins.filter(item => item !== path)) }
    : { label: 'Pin to Places', icon: MENU_ICONS.pinFolder, run: () => void setPins([...pins, path]) }
  const download = (rows: Row[]) => {
    if (!plain(rows)) return
    if (rows.length === 1 && !rows[0].dir) {
      const link = document.createElement('a')
      link.href = filesUrl.raw(rows[0].full, true); link.download = rows[0].name; link.click()
      return
    }
    setZip(rows.map(row => row.full))
  }
  const askTrash = (rows: Row[]) => { if (writable(rows)) setTrash(rows) }
  const startRename = (row: Row) => { if (writable([row])) { setSelected([row.full]); setFocusPath(row.full); setRenaming(row.full) } }
  const menuItems = (row: Row): MenuItem[] => {
    const rows = selected.includes(row.full) && picked.length > 1 ? picked : [row]
    const many = rows.length > 1
    const canChange = writable(rows)
    const items: MenuItem[] = []
    if (!many) items.push({ label: row.dir ? 'Open folder' : 'Open', icon: MENU_ICONS.open, run: () => row.dir ? go(row.full) : openFull(row) })
    if (!many && search) items.push({ label: 'Show in its folder', icon: MENU_ICONS.inFolder, run: () => { go(parentOf(row.full) ?? '~'); pointAt(row.full) } })
    if (plain(rows)) items.push({ label: addLabel, icon: MENU_ICONS.add, run: () => addToMessage(rows) })
    if (!many && !inSecret && !row.secret) items.push({ label: 'Terminal here', icon: MENU_ICONS.terminal, run: () => terminalHere(row.dir ? row.full : parentOf(row.full) ?? cwd) })
    if (canChange && !many) items.push({ label: 'Rename', icon: MENU_ICONS.rename, key: 'F2', gap: true, run: () => startRename(row) })
    if (canChange && !many) items.push({ label: 'Duplicate', icon: MENU_ICONS.duplicate, run: () => void duplicate(row) })
    if (canChange) items.push({ label: 'Cut', icon: MENU_ICONS.cut, key: keyLabel('⌘X'), gap: true, run: () => void copyText(toClip(rows, true)) })
    if (plain(rows)) items.push({ label: 'Copy', icon: MENU_ICONS.copyTo, key: keyLabel('⌘C'), gap: !canChange, run: () => void copyText(toClip(rows, false)) })
    if (canChange && !many && row.dir && clip) items.push({ label: `Paste ${plural(clip.paths.length)} into it`, icon: MENU_ICONS.paste, run: () => void paste(row.full) })
    if (canChange) items.push({ label: 'Copy to…', icon: MENU_ICONS.copyTo, run: () => setPicker({ move: false, rows }) })
    if (canChange) items.push({ label: 'Move to…', icon: MENU_ICONS.moveTo, run: () => setPicker({ move: true, rows }) })
    if (!many) items.push({ label: 'Copy path', icon: MENU_ICONS.copyPath, gap: !canChange, run: () => void copyPath(row.full) })
    const pin = !many && row.dir && plain([row]) ? pinItem(row.full) : null
    if (pin) items.push(pin)
    if (!many && !row.dir && !row.secret && !inSecret && onPin) items.push({ label: onPin.label, icon: MENU_ICONS.pin, run: () => onPin.run(row.full) })
    if (plain(rows)) items.push({ label: many || row.dir ? 'Download as .zip' : 'Download', icon: MENU_ICONS.download, run: () => download(rows) })
    if (canChange) items.push({ label: 'Move to trash', icon: MENU_ICONS.trash, key: 'Del', danger: true, gap: true, run: () => askTrash(rows) })
    return items
  }
  const folderItems = (): MenuItem[] => {
    const pin = inSecret ? null : pinItem(cwd)
    return [
      ...canUpload ? [{ label: 'New folder', icon: MENU_ICONS.newFolder, run: () => void newFolder() }, { label: 'Upload files', icon: MENU_ICONS.upload, run: () => uploadInput.current?.click() }] : [],
      ...canUpload && clip ? [{ label: `Paste ${plural(clip.paths.length)}`, icon: MENU_ICONS.paste, key: keyLabel('⌘V'), run: () => void paste() }] : [],
      ...!inSecret ? [{ label: 'Terminal here', icon: MENU_ICONS.terminal, run: () => terminalHere(cwd) }] : [],
      { label: 'Refresh', icon: MENU_ICONS.refresh, gap: true, run: () => reload() },
      { label: 'Copy folder path', icon: MENU_ICONS.copyPath, run: () => void copyPath(cwd) },
      ...pin ? [pin] : [],
    ]
  }
  const viewItems = (): MenuItem[] => [
    ...search ? [{ label: 'Best match', checked: !hitSort, run: () => setHitSort(null) }] : [],
    ...SORTS.map(({ key, label }) => { const on = search ? hitSort?.key === key : sort === key; return { label, checked: on, icon: on ? (search ? hitSort?.asc : asc) ? ArrowUp : ArrowDown : undefined, run: () => sortBy(key) } }),
    ...view === 'grid' ? TILES.map(({ size, label }, at) => ({ label, checked: (stored.tile ?? 'm') === size, gap: !at, run: () => patch({ tile: size }) })) : [],
  ]
  const menuAtFocus = (row: Row) => {
    const box = listRef.current?.querySelector<HTMLElement>(`[data-path="${CSS.escape(row.full)}"]`)?.getBoundingClientRect()
    if (box) setMenu({ at: { x: box.left + 40, y: box.bottom + 2 }, title: row.name, items: menuItems(row) })
  }
  const rowOf = (target: EventTarget) => { const path = (target as Element).closest<HTMLElement>('[data-path]')?.dataset.path; return path ? byPath.get(path) : undefined }
  const openMenu = (event: React.MouseEvent, row?: Row) => {
    event.preventDefault(); event.stopPropagation()
    if (row && !chosen.has(row.full)) { setSelected([row.full]); anchorRef.current = row.full }
    if (row) setFocusPath(row.full); else setSelected([])
    setMenu({ at: anchorOf(event), title: row?.name ?? baseName(cwd), items: row ? menuItems(row) : folderItems() })
  }
  const onListClick = (event: React.MouseEvent) => {
    const target = event.target as Element
    const row = rowOf(target)
    if (!row) { if (!target.closest('button, input, a')) setSelected([]); return }
    if (target.closest('[data-more]')) { openMenu(event, row); return }
    if (event.shiftKey) { selectTo(row.full, event.metaKey || event.ctrlKey); moveFocus(row.full, 'focus'); return }
    setFocusPath(row.full)
    if (target.closest('[data-check]') || event.metaKey || event.ctrlKey) { toggleSelect(row); return }
    // The second click of a double click may land on a row of the folder that the first one opened.
    if (event.detail > 1) return
    anchorRef.current = row.full
    activate(row)
  }
  const onListDouble = (event: React.MouseEvent) => {
    const target = event.target as Element
    const row = rowOf(target)
    if (row && !row.dir && row.full === anchorRef.current && !target.closest('[data-more], [data-check]') && !event.shiftKey && !event.metaKey && !event.ctrlKey) openFull(row)
  }

  // Keys in the list or grid: arrows move, Shift extends, letters jump to a name, Enter opens, Backspace goes up, Space checks, ⌘A selects all, Esc clears.
  const moveFocus = (path: string | undefined, mode: 'select' | 'extend' | 'focus' = 'select') => {
    if (!path) return
    // Look at the row's place first: a search through 5000 drawn rows takes 12 ms, and each key needs two (B1609).
    const index = shownRows.findIndex(row => row.full === path)
    const find = () => {
      const list = listRef.current?.querySelector('.fx-block')?.parentElement
      const block = [...list?.children ?? []].filter(node => node.classList.contains('fx-block'))[Math.floor(index / perBlock)]
      const node = block?.children[index % perBlock]
      return node instanceof HTMLElement && node.dataset.path === path ? node : listRef.current?.querySelector<HTMLElement>(`[data-path="${CSS.escape(path)}"]`)
    }
    if (mode === 'select') { anchorRef.current = path; setSelected([path]) } else if (mode === 'extend') selectTo(path)
    // A row far down the list renders once it has the focus path.
    if (find()) setFocusPath(path); else flushSync(() => setFocusPath(path))
    const node = find()
    node?.focus({ preventScroll: true }); node?.scrollIntoView({ block: 'nearest' })
  }
  const jump = useRef({ text: '', at: 0 })
  const jumpTo = (key: string, now: number) => {
    const text = now - jump.current.at < 800 ? jump.current.text + key : key
    jump.current = { text, at: now }
    // The same letter again goes to the next name that starts with it.
    const same = [...text].every(letter => letter === text[0])
    const want = same ? text[0] : text
    const at = Math.max(0, focusAt)
    const order = [...shownRows.slice(at + (same ? 1 : 0)), ...shownRows.slice(0, at + 1)]
    moveFocus(order.find(row => row.name.toLowerCase().startsWith(want))?.full)
  }
  const onListKey = (event: React.KeyboardEvent) => {
    // From the checkbox or the options of a row the keys work as from the row. Space and Enter press the control.
    const control = (event.target as Element).closest('input, button')
    if (control && (!control.matches('[data-check], [data-more]') || event.key === ' ' || event.key === 'Enter')) return
    const at = shownRows.findIndex(row => row.full === focused)
    const row = shownRows[at]
    const step = view === 'list' ? 1 : columns
    const mod = event.metaKey || event.ctrlKey
    const mode = event.shiftKey ? 'extend' : 'select'
    const page = () => step * Math.max(1, Math.floor((listRef.current?.clientHeight ?? 400) / (listRef.current?.querySelector('[data-path]')?.clientHeight || 38)) - 1)
    const to = (index: number) => moveFocus(shownRows[Math.max(0, Math.min(shownRows.length - 1, index))]?.full, mode)
    const keys: Record<string, () => void> = {
      ArrowDown: () => to(at + step),
      ArrowUp: () => to(at - step),
      ArrowRight: () => { if (view === 'grid') to(at + 1) },
      ArrowLeft: () => { if (view === 'grid') to(at - 1) },
      PageDown: () => to(at + page()),
      PageUp: () => to(at - page()),
      Home: () => to(0),
      End: () => to(shownRows.length - 1),
      Enter: () => { if (row) { if (row.dir) activate(row, true); else openFull(row) } },
      Backspace: () => { if (parentOf(cwd)) up(true) },
      ' ': () => { if (event.timeStamp - jump.current.at < 800) jumpTo(' ', event.timeStamp); else if (row) toggleSelect(row) },
      Escape: () => setSelected([]),
      F2: () => { if (row) startRename(row) },
      Delete: () => askTrash(picked.length ? picked : row ? [row] : []),
      ContextMenu: () => { if (row) menuAtFocus(row) },
    }
    if (mod && event.key.toLowerCase() === 'a') { event.preventDefault(); setSelected(shownRows.map(item => item.full)); return }
    if (mod && event.key === 'Backspace') { event.preventDefault(); askTrash(picked.length ? picked : row ? [row] : []); return }
    if (event.shiftKey && event.key === 'F10') { event.preventDefault(); if (row) menuAtFocus(row); return }
    if (mod || event.altKey) return
    // As in a desktop file manager: / and ~ start a path.
    const action = keys[event.key] ?? (event.key === '/' || event.key === '~' ? () => type(event.key) : event.key.length === 1 ? () => jumpTo(event.key.toLowerCase(), event.timeStamp) : undefined)
    if (!action) return
    // Escape with nothing selected stays free: it restores an expanded panel.
    if (event.key === 'Escape' && !selected.length) return
    event.preventDefault(); event.stopPropagation()
    action()
  }
  // A dialog gives the focus back to what opened it. A file opened from the path bar has no such place: use its row.
  const closeFull = () => {
    const path = full?.path && byPath.has(full.path) ? full.path : ''
    const moved = !!path && path !== focusPath
    setFull(null)
    if (path) { setSelected([path]); setFocusPath(path) }
    requestAnimationFrame(() => { if (moved || document.activeElement === document.body) moveFocus(path || focusPath, 'focus') })
  }
  // Ctrl+F searches, Alt+←/→ go back and forward and Alt+D types a path, as in a browser. Only while this screen shows and no dialog is open.
  useEffect(() => {
    const key = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && event.code === 'KeyF' && !document.querySelector('dialog[open]')) {
        const field = rootRef.current?.querySelector<HTMLInputElement>('.fx-search input')
        if (field && rootRef.current?.offsetParent) { event.preventDefault(); event.stopPropagation(); field.focus(); field.select() }
        return
      }
      const alt = event.altKey && !event.ctrlKey && !event.metaKey
      const nav = isNavKey(event) ?? (alt ? isNavKey(event, false) : null)
      const name = alt && event.code === 'KeyD' && !event.shiftKey ? 'edit' : nav === 'back' ? 'back' : nav ? 'fwd' : ''
      const button = name ? rootRef.current?.querySelector<HTMLButtonElement>(`[data-nav="${name}"]`) : null
      // With no folder left to go to, the key goes to Tether's own Back and Forward. A held key stops here first.
      if (!button?.offsetParent || (button.disabled && !event.repeat) || document.querySelector('dialog[open]')) return
      event.preventDefault(); event.stopPropagation()
      button.click()
    }
    // The panel takes these keys only while the focus is in it. The screen takes them before the app's own Back does.
    const area = inPanel ? rootRef.current : window
    area?.addEventListener('keydown', key as EventListener, !inPanel)
    return () => area?.removeEventListener('keydown', key as EventListener, !inPanel)
  }, [inPanel])

  // Start at the active chat's folder: on the first visit, and when the active chat changed since the last visit.
  // Wait while a path is typed: the move would close the path bar.
  useLayoutEffect(() => {
    if (panel || !places || !pane || typing !== null || stored.session === pane.id) return
    // eslint-disable-next-line react-hooks/set-state-in-effect -- Follows the active chat once, when the places have loaded. The patch below ends it.
    if (sessionCwd && !target) { const at = tabs.findIndex(item => item.path === sessionCwd); if (at >= 0) pickTab(at); else if (cwd !== sessionCwd) go(sessionCwd) }
    patch({ session: pane.id })
  })

  const pinned = (places?.pinned ?? []).map(item => typeof item === 'string' ? { path: item, label: baseName(item) } : { path: item.path, label: item.path === '~' ? 'Home' : item.name || baseName(item.path) }).filter(item => item.path !== '~')
  const sessionDot = (id: string) => {
    const own = panes.filter(item => item.id === id)
    if (own.some(item => needsYou(item.state))) return { kind: 'approval', label: 'Needs you' }
    if (own.some(shownWorking)) return { kind: 'working', label: 'Working' }
    if (own.some(item => item.state === 'Unknown')) return { kind: 'unknown', label: 'Unknown' }
    return { kind: 'idle', label: own.length ? 'Idle' : 'Ended' }
  }
  const place = (path: string, label: string, icon: ReactNode, extra?: ReactNode) => <li key={`${label}|${path}`} className="fx-place-row">
    <button type="button" className="fx-place" data-drop={path} data-over={dropAt === path || undefined} aria-current={cwd === path ? 'page' : undefined} title={path} onClick={() => go(path)}>{icon}<span className="fx-place-name">{label}</span>{extra}</button>
    {pins.includes(path) && !extra && path !== '~' && <button type="button" className="fx-ib fx-unpin" aria-label={`Unpin ${label}`} title="Unpin from Places" onClick={() => void setPins(pins.filter(item => item !== path))}><PinOff size={13} /></button>}
  </li>
  const disk = places?.disk
  const diskFree = disk ? disk.free ?? Math.max(0, disk.total - disk.used) : 0

  const folderName = baseName(cwd)
  const count = current ? entries.length : shownRows.length
  const totalSize = picked.reduce((sum, row) => sum + (row.dir ? 0 : row.size ?? 0), 0)
  const truncated = !!current?.data?.truncated
  const orderKey = search ? hitSort?.key : sort, orderUp = search ? !!hitSort?.asc : asc
  const arrow = (key: SortKey) => orderKey === key ? orderUp ? <ArrowUp size={12} aria-hidden="true" /> : <ArrowDown size={12} aria-hidden="true" /> : null
  const ariaSort = (key: SortKey) => orderKey === key ? orderUp ? 'ascending' as const : 'descending' as const : 'none' as const
  const head = (key: SortKey, label: string, className: string) => <span role="columnheader" aria-sort={ariaSort(key)} className={className}>
    <button type="button" data-cell onClick={() => sortBy(key)}>{label}{arrow(key)}</button>
  </span>
  const failed = current?.error
  const timedOut = !!search && !!data && 'timed_out' in data && !!data.timed_out
  const searchedIn = baseName(base)
  const sortLabel = SORTS.find(item => item.key === orderKey)?.label ?? 'Best match'
  const allChosen = shownRows.length > 0 && chosen.size >= shownRows.length
  const emptyText = search ? timedOut ? `No match for “${search}” in the first 5 seconds. Search in a smaller folder.` : `Nothing in ${searchedIn} matches “${search}”.` : 'This folder is empty.'

  const rowProps = (row: Row) => ({
    row, on: chosen.has(row.full), tab: row.full === focused, cut: cutPaths.has(row.full), drop: dropAt === row.full, drag: !inSecret && !row.secret && renaming !== row.full, query: search,
    rename: renaming === row.full ? <RenameBox name={row.name} onDone={name => { if (name === null) { setRenaming(''); moveFocus(row.full, 'focus') } else void rename(row, name) }} /> : null,
  })

  return <section ref={rootRef} tabIndex={-1} className={panel ? 'explorer in-panel' : 'explorer'} aria-label={panel ? 'File manager' : 'Files'}
    onDragOver={onDragOver} onDrop={onDrop} onDragEnd={() => { setDropAt(''); dragged.current = [] }}>
    <aside className="fx-places" aria-label="Places">
      {!panel && <header className="fx-places-head"><h1 className="fx-title">Files</h1></header>}
      <div className="fx-places-scroll">
        <h2 className="fx-group">Pinned</h2>
        <ul className="fx-place-list">
          {place('~', 'Home', <Home size={15} aria-hidden="true" className="fx-icon-dir-line" />)}
          {pinned.map(item => place(item.path, item.label, <Folder size={15} aria-hidden="true" className="fx-icon-dir-line" />))}
        </ul>
        {!!places?.sessions.length && <>
          <h2 className="fx-group">Session folders</h2>
          <ul className="fx-place-list">
            {places.sessions.map(item => { const dot = sessionDot(item.session); return place(item.cwd, item.name || baseName(item.cwd), <MessageCircle size={15} aria-hidden="true" className="fx-muted-icon" />,
              <span className="state-slot"><span className={`state-dot ${dot.kind}`} role="img" aria-label={dot.label} title={dot.label} /></span>) })}
          </ul>
        </>}
      </div>
      {disk && disk.total > 0 && <div className="fx-disk">
        <div className="fx-disk-head"><span>Disk</span><span>{formatSize(diskFree)} free</span></div>
        <div className="fx-meter" role="meter" aria-label="Disk used" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(disk.used / disk.total * 100)}><span style={{ width: `${Math.min(100, disk.used / disk.total * 100).toFixed(1)}%` }} /></div>
        <div className="fx-disk-note">{formatSize(disk.used)} used of {formatSize(disk.total)}</div>
      </div>}
    </aside>

    <div className="fx-main" onDragOver={event => {
        if (!canUpload || !event.dataTransfer.types.includes('Files')) return
        event.preventDefault(); event.dataTransfer.dropEffect = 'copy'; setDropping(true)
        setDropAt((event.target as Element).closest<HTMLElement>('.fx-content [data-drop]')?.dataset.drop ?? '')
      }} onDragLeave={event => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) { setDropping(false); setDropAt('') } }}
      onDrop={event => { if (!canUpload || !event.dataTransfer.files.length) return; event.preventDefault(); setDropping(false); upload([...event.dataTransfer.files], (event.target as Element).closest<HTMLElement>('.fx-content [data-drop]')?.dataset.drop) }}>
      {dropping && <div className="fx-drop" aria-hidden="true"><Upload size={22} />Drop to upload to {dropAt ? baseName(dropAt) : folderName}</div>}
      <input ref={uploadInput} type="file" multiple hidden onChange={event => { upload([...event.target.files ?? []]); event.target.value = '' }} />
      {!panel && <div ref={wheelSideways} className="fx-tabs" role="tablist" aria-label="Folder tabs">
        {tabs.map((item, at) => <div key={item.id} className="fx-tab" data-on={at === active || undefined}>
          <button type="button" role="tab" aria-selected={at === active} className="fx-tab-label" title={item.path} onClick={() => pickTab(at)}>{baseName(item.path)}</button>
          {tabs.length > 1 && <button type="button" className="fx-ib fx-tab-close" aria-label={`Close tab ${baseName(item.path)}`} onClick={() => closeTab(at)}><X size={12} strokeWidth={2.4} /></button>}
        </div>)}
        <button type="button" className="fx-ib fx-tab-new" aria-label="New tab" title="New tab" onClick={() => newTab()}><Plus size={15} /></button>
      </div>}

      <div className="fx-navbar">
        <button type="button" className="fx-ib" data-nav="back" aria-label="Previous folder" title={`Previous folder (${keyLabel(BACK_KEY)})`} disabled={!tab.back.length} onClick={back}><ChevronLeft size={16} /></button>
        <button type="button" className="fx-ib" data-nav="fwd" aria-label="Next folder" title={`Next folder (${keyLabel(FORWARD_KEY)})`} disabled={!tab.fwd.length} onClick={fwd}><ChevronRight size={16} /></button>
        <button type="button" className="fx-ib" aria-label="Parent folder" title="Parent folder (Backspace)" disabled={!parentOf(cwd)} onClick={() => up()}><ArrowUp size={16} /></button>
        <button type="button" className="fx-ib" aria-label="Refresh" title="Refresh" data-busy={!fresh || undefined} onClick={() => reload()}><RefreshCw size={14} /></button>
        <nav className="fx-path" aria-label="Path" data-typing={typing !== null || undefined} onClick={event => { if (typing === null && !(event.target as Element).closest('button')) type(cwd) }}>
          {typing !== null ? <PathBar start={typing} onOpen={openTyped} onClose={closeTyping} /> : <><ol>{crumbs(cwd).map((crumb, at, all) => <li key={crumb.path}>
            {at === all.length - 1 ? <span className="fx-crumb" aria-current="page">{crumb.label}</span>
              : <button type="button" className="fx-crumb" data-drop={crumb.path} data-over={dropAt === crumb.path || undefined} onClick={() => go(crumb.path)}>{crumb.label}</button>}
          </li>)}</ol>
          <button type="button" className="fx-ib fx-copy" data-nav="edit" aria-label="Type a path" title={`Type a path (${keyLabel('⌥D')})`} onClick={() => type(cwd)}><Pencil size={13} /></button>
          <button type="button" className="fx-ib fx-copy" aria-label="Copy folder path" title="Copy folder path" onClick={() => void copyPath(cwd)}><Copy size={14} /></button></>}
        </nav>
        <label className="fx-search" title={`Search (${keyLabel('⌘F')})`}>
          <Search size={14} aria-hidden="true" />
          <span className="fx-sr">Search files</span>
          <input type="search" value={query} placeholder={`Search in ${folderName}`} spellCheck={false} autoComplete="off" onChange={event => { scrollRef.current = 0; setQuery(event.target.value) }}
            onKeyDown={event => {
              if (event.key === 'Escape' && query) { event.preventDefault(); event.stopPropagation(); setQuery(''); setSearch('') }
              else if (event.key === 'ArrowDown' || event.key === 'Enter' && search === query.trim()) { event.preventDefault(); if (search === query.trim()) moveFocus(focused) }
              else if (event.key === 'Enter') setSearch(query.trim())
            }} />
        </label>
      </div>

      <div className="fx-toolbar">
        <div className="fx-tb-actions">
        {picked.length > 0 ? <>
          <span className="fx-selcount">{picked.length} selected</span>
          {plain(picked) && <button type="button" className="fx-tb fx-tb-primary" title={addLabel} onClick={() => addToMessage(picked)}><AtSign size={14} aria-hidden="true" /><span className="fx-tb-text">{addLabel}</span></button>}
          {plain(picked) && <button type="button" className="fx-tb" title="Download" onClick={() => download(picked)}><Download size={14} aria-hidden="true" /><span className="fx-tb-text">Download</span></button>}
          {writable(picked) && <>
            <button type="button" className="fx-tb" title="Copy to…" onClick={() => setPicker({ move: false, rows: picked })}><Copy size={14} aria-hidden="true" /><span className="fx-tb-text">Copy to…</span></button>
            <button type="button" className="fx-tb" title="Move to…" onClick={() => setPicker({ move: true, rows: picked })}><FolderInput size={14} aria-hidden="true" /><span className="fx-tb-text">Move to…</span></button>
            <button type="button" className="fx-tb fx-tb-danger" title="Move to trash (Delete)" onClick={() => askTrash(picked)}><Trash2 size={14} aria-hidden="true" /><span className="fx-tb-text">Move to trash</span></button>
          </>}
          <button type="button" className="fx-tb fx-tb-quiet" onClick={() => setSelected([])}>Clear</button>
        </> : !search ? <>
          {canUpload && <>
            <button type="button" className="fx-tb" title="New folder" onClick={() => void newFolder()}><FolderPlus size={14} aria-hidden="true" /><span className="fx-tb-text">New folder</span></button>
            <button type="button" className="fx-tb" title="Upload files to this folder. You can also drop files here." onClick={() => uploadInput.current?.click()}><Upload size={14} aria-hidden="true" /><span className="fx-tb-text">Upload</span></button>
            {clip && <button type="button" className="fx-tb" title={`${clip.move ? 'Move' : 'Copy'} ${plural(clip.paths.length)} here (${keyLabel('⌘V')})`} onClick={() => void paste()}><ClipboardPaste size={14} aria-hidden="true" /><span className="fx-tb-text">Paste {plural(clip.paths.length)}</span></button>}
          </>}
          {!inSecret && <button type="button" className="fx-tb" title="Open a terminal in this folder, beside the chat" onClick={() => terminalHere(cwd)}><SquareTerminal size={14} aria-hidden="true" /><span className="fx-tb-text">Terminal here</span></button>}
        </> : <>
          {cwd !== '~' && <div className="fx-scope" role="group" aria-label="Search in">
            <button type="button" aria-pressed={!everywhere} title={cwd} onClick={() => setEverywhere(false)}>{folderName}</button>
            <button type="button" aria-pressed={everywhere} onClick={() => setEverywhere(true)}>Home</button>
          </div>}
          <span className="fx-toolbar-note" role="status">{loadingList ? 'Searching…' : `${count}${truncated || timedOut ? '+' : ''} ${count === 1 ? 'match' : 'matches'}${cwd === '~' ? ' in Home and its folders' : ''}`}</span>
        </>}
        </div>
        <div className="fx-tb-fixed">
        <button type="button" className="fx-tb" aria-pressed={hidden} title="Show hidden files" onClick={() => patch({ hidden: !hidden })}>{panel && <Eye size={14} aria-hidden="true" />}<span className="fx-tb-text">Hidden files</span></button>
        <button type="button" className="fx-tb" aria-pressed={secrets.on} title="Show folders that hold keys and tokens, read only, for 10 minutes" onClick={() => void switchSecrets(!secrets.on)}>
          <Lock size={13} aria-hidden="true" /><span className="fx-tb-text">{secrets.on ? 'Secret folders' : 'Show secret folders'}</span>{secrets.on && <span className="fx-tb-time">{Math.max(1, Math.ceil(secretsLeft / 60))} min left</span>}
        </button>
        <button type="button" className="fx-tb fx-sort" aria-haspopup="menu" title="Sort and tile size" onClick={event => setMenu({ at: anchorOf(event), title: 'Sort and view', items: viewItems() })}><ArrowDownUp size={13} aria-hidden="true" /><span className="fx-tb-text">{sortLabel}</span></button>
        <div className="fx-viewswitch" role="group" aria-label="View">
          <button type="button" className="fx-ib" aria-label="List view" aria-pressed={view === 'list'} onClick={() => patch({ view: 'list' })}><List size={15} /></button>
          <button type="button" className="fx-ib" aria-label="Grid view" aria-pressed={view === 'grid'} onClick={() => patch({ view: 'grid' })}><LayoutGrid size={15} /></button>
        </div>
        {onSplit && <button type="button" className="fx-tb" title="Show this folder in a panel beside the chat" onClick={() => onSplit(cwd)}><Columns2 size={14} aria-hidden="true" />Beside chat</button>}
        {panel && <button type="button" className="fx-tb fx-full" aria-label="Open full screen" title="Open this folder on the Files screen" onClick={() => panel.onFullScreen(cwd)}><FolderOpen size={14} aria-hidden="true" /><span className="fx-tb-text">Full screen</span></button>}
        </div>
      </div>

      <div className="fx-body">
        <div className="fx-content" ref={listRef} onKeyDown={onListKey} aria-busy={loadingList || undefined} onClick={onListClick} onDoubleClick={onListDouble}
          onContextMenu={event => { if (!(event.target as Element).closest('.fx-rename, .fx-head')) openMenu(event, rowOf(event.target)) }}
          onFocus={event => { const path = (event.target as HTMLElement).dataset.path; if (path) setFocusPath(path) }}
          onMouseDown={event => { if (event.shiftKey && rowOf(event.target)) event.preventDefault() }}
          onDragStart={onDragStart} tabIndex={shownRows.length ? undefined : -1}>
          {failed ? <div className="fx-empty" role="alert">
              <p>{failed}</p>
              <div className="fx-empty-actions">
                <RetryButton className="fx-tb" busy={loadingList} onRetry={() => setReloadTick(n => n + 1)} />
                {cwd !== '~' && <button type="button" className="fx-tb" onClick={() => go('~')}>Go to Home</button>}
              </div>
            </div>
          : view === 'list' ? <div role="grid" aria-label={search ? `Search results in ${searchedIn}` : `Contents of ${folderName}`} aria-multiselectable="true" aria-rowcount={shownRows.length + 1} className="fx-list">
              <div role="row" className="fx-row fx-head">
                <span role="columnheader" className="fx-c-check"><input type="checkbox" aria-label="Select all" checked={allChosen} disabled={!shownRows.length} ref={node => { if (node) node.indeterminate = chosen.size > 0 && !allChosen }} onChange={() => setSelected(allChosen ? [] : shownRows.map(row => row.full))} /></span>
                {head('name', 'Name', 'fx-c-name')}
                {head('modified', 'Modified', 'fx-c-mod')}
                {head('size', 'Size', 'fx-c-size')}
                {head('kind', 'Kind', 'fx-c-kind')}
                <span role="columnheader" className="fx-c-more"><span className="fx-sr">Options</span></span>
              </div>
              {blocks.map((rows, at) => <div key={at} role="rowgroup" className="fx-block" style={{ '--lines': rows.length } as CSSProperties}>{rows.map(row => <ListRow key={row.full} {...rowProps(row)} zone={zone} />)}</div>)}
              {shown < shownRows.length && <div ref={moreRef} className="fx-more" />}
              {loadingList && !shownRows.length && <SkeletonRows count={8} label="Loading files" className="fx-skeleton" icon={18} meta={false} />}
              {!loadingList && !shownRows.length && <div className="fx-empty">{emptyText}</div>}
            </div>
          : <div className="fx-grid" data-size={stored.tile ?? 'm'} role="listbox" aria-label={search ? `Search results in ${searchedIn}` : `Contents of ${folderName}`} aria-multiselectable="true">
              {blocks.map((rows, at) => <div key={at} role="presentation" className="fx-block" style={{ '--lines': Math.ceil(rows.length / columns) } as CSSProperties}>{rows.map(row => <Tile key={row.full} {...rowProps(row)} size={stored.tile ?? 'm'} />)}</div>)}
              {shown < shownRows.length && <div ref={moreRef} className="fx-more" />}
              {loadingList && !shownRows.length && <SkeletonRows count={8} label="Loading files" className="fx-skeleton" icon={18} meta={false} />}
              {!loadingList && !shownRows.length && <div className="fx-empty">{emptyText}</div>}
            </div>}
        </div>

        <aside className="fx-details" aria-label="Details" data-empty={!picked.length || undefined}>
          {one ? <Details row={one} detail={shownDetail} onOpen={() => openFull(one)} onCopy={() => void copyPath(one.full)} add={plain([one]) ? { label: addLabel, run: () => addToMessage([one]) } : undefined} />
            : picked.length > 1 ? <div className="fx-details-head">
                <h2>{picked.length} items selected</h2>
                <p className="fx-sub">{formatSize(totalSize)} in total{picked.some(row => row.dir) ? ', not counting folders' : ''}</p>
                <ul className="fx-selnames">{picked.slice(0, 12).map(row => <li key={row.full}>{row.name}</li>)}{picked.length > 12 && <li className="fx-sub">and {picked.length - 12} more</li>}</ul>
                {plain(picked) && <div className="fx-details-actions"><button type="button" className="fx-tb fx-tb-wide" onClick={() => download(picked)}><Download size={14} aria-hidden="true" />Download as .zip</button></div>}
              </div>
            : <div className="fx-details-head">
                <h2>{folderName}</h2>
                <p className="fx-sub">{loadingList ? 'Loading…' : `${count}${truncated ? '+' : ''} ${count === 1 ? 'item' : 'items'}`}</p>
                <p className="fx-sub fx-hint">Select a file to see a preview here.</p>
              </div>}
        </aside>
      </div>

      <footer className="fx-status">
        <span>{loadingList ? 'Loading…' : `${count}${truncated ? '+' : ''} ${count === 1 ? 'item' : 'items'}`}</span>
        {picked.length > 0 && <span>{picked.length} selected · {formatSize(totalSize)}</span>}
        {truncated && <span>{search ? 'Showing the best 500 matches.' : 'Showing the first items only.'}</span>}
        {unsearched && <span role="status">{unsearched}</span>}
        {timedOut && <span>The search stopped after 5 seconds. Some folders were not searched.</span>}
        <span className="fx-spacer" />
        {inSecret && <span>Read only</span>}
      </footer>
    </div>
    <FileToast message={toast} className="fx-toast" onDone={hush} />
    <ImageViewer image={full?.media ?? null} close={closeFull} items={galleryMedia} onSelect={media => setFull({ media, path: gallery.find(item => item.media.url === media.url)?.path })}
      onAdd={pane && fullRow && plain([fullRow]) ? { label: addLabel, run: () => { setFull(null); addToMessage([fullRow]) } } : undefined} />
    <TextViewer file={full?.text ?? null} close={closeFull} />
    <OfficeViewer file={full?.office ?? null} close={closeFull} />
    <UploadPanel />
    {menu && <ItemMenu at={menu.at} title={menu.title} items={menu.items} onClose={() => setMenu(null)} />}
    {trash && <TrashConfirm names={trash.map(row => row.name)} onCancel={() => setTrash(null)} onConfirm={() => toTrash(trash)} />}
    {zip && <ZipConfirm api={api} paths={zip} onClose={() => setZip(null)} />}
    {picker && <FolderPicker api={api} move={picker.move} names={picker.rows.map(row => row.name)} start={cwd} sources={picker.rows.map(row => row.full)} onCancel={() => setPicker(null)} onPick={folder => transfer(picker.move, picker.rows.map(row => row.full), folder)} />}
  </section>
}

const NO_PREVIEW: Record<string, string> = {
  'too-large': 'Too large to preview. Download it or open it in a terminal.',
  binary: 'No preview for this kind of file. Download it to open it.',
  secret: 'Secret file. Only text shows here, and download stays off.',
  unreadable: 'Tether cannot read this file. Check its permissions.',
  folder: 'This is a folder.',
}

function Details({ row, detail, onOpen, onCopy, add }: { row: Row; detail: { stat?: FileStat; preview?: FilePreview; error?: string } | null; onOpen: () => void; onCopy: () => void; add?: { label: string; run: () => void } }) {
  const stat = detail?.stat
  const preview = detail?.preview
  const size = row.dir ? stat?.items != null ? `${stat.items} ${stat.items === 1 ? 'item' : 'items'}` : 'Folder' : formatSize(stat?.size ?? row.size)
  const image = preview?.kind === 'image'
  const media = preview && (preview.kind === 'video' || preview.kind === 'audio' || preview.kind === 'pdf') ? preview : null
  const secret = row.secret || stat?.secret
  const office = !row.dir && !secret && isOffice(row.name)
  const canFull = !row.dir && !secret && (office || image || !!media || preview?.kind === 'text')
  const gitLine = stat ? stat.git ? gitText(stat.git.state) : 'Not in a repository' : row.git ? gitText(row.git) : '…'
  return <>
    <div className="fx-details-head">
      <h2 className="fx-details-name">{row.name}</h2>
      <p className="fx-sub">{kindLabel(row)} · {size}</p>
    </div>
    {!row.dir && (!detail || !preview ? detail?.error ? null : <Loading className="fx-preview fx-preview-note" label="Loading preview…" />
      : preview.kind === 'text' ? <div className="fx-preview fx-code" tabIndex={0} aria-label={`Preview of ${row.name}`}>
          {preview.lines.length ? preview.lines.map((line, at) => <div key={at} className="fx-line"><span className="fx-ln" aria-hidden="true">{at + 1}</span><span className="fx-lt">{line || ' '}</span></div>)
            : <p className="fx-preview-note">This file is empty.</p>}
          {preview.truncated && <p className="fx-preview-note">The preview shows the start of the file.</p>}
        </div>
      : image ? <button type="button" className="fx-preview fx-image fx-zoom" title="Open in full view" disabled={!canFull} onClick={onOpen}><SourceImage key={pictureSources(row.full, row)[0]} sources={pictureSources(row.full, row)} alt={`Preview of ${row.name}`} /></button>
      : media?.kind === 'video' ? <div className="fx-preview fx-image"><video src={media.url} controls preload="metadata" aria-label={`Preview of ${row.name}`} /></div>
      : media?.kind === 'audio' ? <div className="fx-preview fx-audio"><audio src={media.url} controls preload="metadata" aria-label={`Preview of ${row.name}`} /></div>
      : media ? <div className="fx-preview fx-preview-note">PDF file. Open it in full view to read it.</div>
      : office ? <div className="fx-preview fx-preview-note">Open in full view to read it.</div>
      : preview.kind === 'none' && <div className="fx-preview fx-preview-note">{NO_PREVIEW[preview.reason] ?? preview.reason}</div>)}
    {detail?.error && <p className="fx-preview-note error" role="alert">{detail.error}</p>}
    <dl className="fx-facts">
      <dt>Path</dt><dd className="fx-mono">{stat?.path ?? row.full}</dd>
      <dt>Modified</dt><dd>{fullDate(stat?.modified ?? row.modified)}</dd>
      <dt>Owner</dt><dd className="fx-mono">{stat ? `${stat.owner ?? '?'} · ${stat.mode ?? '?'}` : '…'}</dd>
      <dt>Git</dt><dd>{gitLine}{stat?.git?.repo && <span className="fx-sub fx-repo">{stat.git.repo}{stat.git.branch ? ` on ${stat.git.branch}` : ''}</span>}</dd>
    </dl>
    <div className="fx-details-actions">
      {add && !secret && <button type="button" className="fx-tb fx-tb-wide fx-tb-primary" onClick={add.run}><AtSign size={14} aria-hidden="true" /><span className="fx-tb-text">{add.label}</span></button>}
      {row.dir ? <button type="button" className="fx-tb fx-tb-wide" onClick={onOpen}><FolderOpen size={14} aria-hidden="true" />Open folder</button>
        : canFull && <button type="button" className="fx-tb fx-tb-wide" onClick={onOpen}>Open in full view</button>}
      {!row.dir && !secret && <a className="fx-tb fx-tb-wide" href={filesUrl.raw(row.full, true)} download={row.name}><Download size={14} aria-hidden="true" />Download</a>}
      <button type="button" className="fx-tb fx-tb-wide" onClick={onCopy}><Copy size={14} aria-hidden="true" />Copy path</button>
      {secret && <p className="fx-sub">Secret folders are read only. Download and writes stay off.</p>}
    </div>
  </>
}
