import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { CircleCheck, ClipboardList, CornerDownLeft, LayoutTemplate, ListPlus, MapPin, Search, SquareKanban, SquarePlus, SquareTerminal, Zap } from 'lucide-react'
import type { Api, Pane } from './api'
import { useModal } from './hooks'
import { keyLabel } from './keys'
import { agentNames, paneTitle, searchIndex, shownIndex, status } from './Sidebar'
import type { Session } from './Sidebar'
import type { Prefs } from './prefs'
import type { GroupInfo } from './api'
import { field, matchSessions, scoreWords, searchWords, wordScore } from './search'
import { STAGE_LABEL, markWords, onBoard, workScore } from './work'
import type { WorkBoard } from './work'
import { Marked } from './Marked'
import { useNow } from './attention'
import { BACKLOG_PATH } from './backlogNews'
import { parseBacklog } from './backlogItems'
import { projectGroups, queryScore } from './backlogView'
import { itemTabs } from './factoryModel'
import { SelectMenu } from './SelectMenu'
import type { MenuOption } from './SelectMenu'
import { layoutScore, tabNames, type SavedLayout } from './savedLayouts'
import { DEFAULT_SESSION, DEFAULT_STACK, placeName, placeValue, places } from './quickTab'
import type { Choice, Place } from './quickTab'
import './CommandMenu.css'

/** One command of the menu. Leave a command out when its action does not apply now. */
export interface Command { label: string; key?: string; run: () => void }

type Group = 'Panes' | 'Layouts' | 'Commands' | 'Work' | 'Backlog' | 'Create'
type Filter = 'all' | Exclude<Group, 'Create'>
/** keep: the row changes the menu and does not close it. marked: the label's words to mark; none: the query's words. */
interface Row { id: string; group: Group; label: string; hint?: string; key?: string; dot?: string; done?: boolean; keep?: boolean; marked?: string[]; run: () => void }

/** The last rows of a search: keep the query as a backlog item, or start an agent tab with it. */
export interface Create {
  onBacklog: (query: string) => void
  onTab: (query: string, choice: Choice) => void
}

interface Props {
  sessions: Session[]
  seen: Record<string, number>
  selected?: string
  /** Pane ids in slot order: their rows show the slot key. */
  slots: string[]
  commands: Command[]
  onPane: (pane: Pane) => void
  onSession: (session: Session) => void
  onClose: () => void
  /** The custom groups and each session's stacks: the menu finds the same tabs as the sidebar search. */
  groups?: Pick<Prefs, 'groups' | 'groupOf'>
  stacks?: Record<string, GroupInfo[]>
  /** Search the backlog too. `open` shows the backlog page with this search. */
  backlog?: { api: Api; open: (query: string) => void }
  /** Search the work board's items too. `open` shows the board on this search, with this item open. */
  work?: { board?: WorkBoard; error: string; open: (query: string, item?: string) => void }
  create?: Create
  /** Saved layouts (B1211, desktop only): found by name and by their tabs' names. */
  layouts?: { list: SavedLayout[]; panes: Pane[]; open: (layout: SavedLayout) => void }
}

interface BacklogHit { ref: string; text: string; project: string; done: boolean; score: number }
const ROW_LIMIT = 6
const FILTERED_ROW_LIMIT = 50
const FILTERS = ['all', 'Panes', 'Layouts', 'Work', 'Backlog', 'Commands'] as const
const GROUP_LABEL = { all: 'All', Panes: 'Tabs', Layouts: 'Layouts', Work: 'Work', Backlog: 'Backlog', Commands: 'Commands', Create: 'Create' }
const ITEM_LINK_LABEL = { doing: 'Doing', reviews: 'Reviews', named: 'Works on', notes: 'Works on' }

/** The backlog, read once when the menu opens. text null: still loading; failed: why it did not load. */
function useBacklogText(api: Api | undefined) {
  const [text, setText] = useState<string | null>(null)
  const [failed, setFailed] = useState('')
  useEffect(() => {
    if (!api) return
    const stop = new AbortController()
    api<{ text: string }>(BACKLOG_PATH, undefined, stop.signal)
      .then(data => setText(data.text))
      .catch(() => { if (!stop.signal.aborted) setFailed('The backlog did not load.') })
    return () => stop.abort()
  }, [api])
  return { text, failed }
}

const TYPE: Record<Group, string> = { Panes: 'Tab', Layouts: 'Layout', Commands: 'Command', Work: 'Work item', Backlog: 'Backlog', Create: 'New' }
const defaultName = `${DEFAULT_SESSION} · ${DEFAULT_STACK}`

/** The picker's rows: Tether's choice, the default, then each session with its stacks. */
function placeOptions(sessions: Session[]): { options: MenuOption[]; byValue: Map<string, Place> } {
  const byValue = new Map<string, Place>()
  const options: MenuOption[] = [
    { value: 'auto', label: 'Let Tether choose', detail: 'Picks the session and stack for the task', group: 'Tether' },
    { value: 'default', label: defaultName, detail: sessions.some(session => session.name === DEFAULT_SESSION) ? 'The default place' : 'The default place. Tether makes the General session.', group: 'Tether' },
  ]
  for (const place of places(sessions)) {
    const value = placeValue(place)
    byValue.set(value, place)
    options.push({ value, label: place.groupName || 'Tabs in no stack', detail: place.groupName ? undefined : place.sessionName, group: place.sessionName, search: placeName(place) })
  }
  return { options, byValue }
}

/** ⌘K or ⌥Space: go to a pane or session, run a command, or find a backlog item. Each command row shows its key, so the menu teaches the keys. */
export function CommandMenu({ sessions, seen, selected, slots, commands, onPane, onSession, onClose, groups, stacks, backlog, work, create, layouts }: Props) {
  // Opening the menu keeps the Forward steps, so its Forward command can use them.
  const modal = useModal(true, onClose, undefined, { keepForward: true })
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState<Filter>('all')
  const [activeId, setActiveId] = useState<string | null>(null)
  const [picking, setPicking] = useState(false)
  const input = useRef<HTMLInputElement>(null)
  const list = useRef<HTMLDivElement>(null)
  const previousSelection = useRef<{ id: string | null; index: number } | null>(null)
  const { text: backlogText, failed: backlogFailed } = useBacklogText(backlog?.api)
  const now = useNow()
  const backlogRows = useMemo(() => backlogText === null ? [] : parseBacklog(backlogText), [backlogText])
  // Each item with its project, so a search for a project name finds its items.
  const backlogItems = useMemo(() => projectGroups(backlogRows).flatMap(group => group.items.map(item => ({ item, project: group.name }))), [backlogRows])
  const tabLinks = useMemo(() => itemTabs(sessions.flatMap(session => session.panes), backlogRows), [sessions, backlogRows])
  // The same index and scores as the sidebar search, built once while the menu is open.
  const index = useMemo(() => {
    const linked = new Map([...tabLinks].map(([id, links]) => [id, [...new Set(links.flatMap(link => [link.ref, link.title]))]]))
    return searchIndex(sessions, [], groups ?? { groups: [], groupOf: {} }, stacks, linked)[0]
  }, [sessions, groups, stacks, tabLinks])
  const { rows, counts } = useMemo(() => {
    const words = query.trim()
    const wordList = searchWords(words)
    const doing = new Set<string>()
    const panes: Row[] = sessions.flatMap(session => {
      const one = session.panes.length === 1
      const paneRows = session.panes.map(pane => {
        const state = status([pane], seen, selected)
        const at = slots.indexOf(pane.id)
        const stack = stacks?.[session.id]?.find(group => group.id === pane.group)?.name
        const matches = new Map<string, keyof typeof ITEM_LINK_LABEL>()
        for (const link of tabLinks.get(pane.id) ?? []) {
          if (link.why === 'doing' && (words.toUpperCase() === link.ref || words === link.ref.slice(1))) doing.add(pane.id)
          const current = matches.get(link.ref)
          if (current === 'doing' || (current && link.why !== 'reviews')) continue
          const fieldOfLink = field(1, link.ref, link.title)
          if (wordList.some(word => wordScore(fieldOfLink, word) !== null)) matches.set(link.ref, link.why)
        }
        const first = matches.entries().next().value
        const reason = first ? `${ITEM_LINK_LABEL[first[1]]} ${first[0]}${matches.size > 1 ? ` +${matches.size - 1}` : ''}` : undefined
        const hint = [reason, stack, agentNames[pane.agent], state.label].filter(Boolean).join(' · ')
        // The only tab of a session shows its own name too, or a search for that name looks like a wrong result.
        const plain = one && (shownIndex(pane) || paneTitle(pane) === session.name)
        return { id: pane.id, group: 'Panes' as const, label: plain ? session.name : `${session.name} · ${[paneTitle(pane), shownIndex(pane)].filter(Boolean).join(' ')}`, hint, key: at < 0 ? undefined : `⌥${at + 1}`, dot: state.kind, run: () => onPane(pane) }
      })
      return one ? paneRows : [{ id: `session:${session.id}`, group: 'Panes' as const, label: session.name, hint: `Show all ${Math.min(4, session.panes.length)} tabs`, run: () => onSession(session) }, ...paneRows]
    })
    const commandRows: Row[] = commands.map(command => ({ id: `command:${command.label}`, group: 'Commands', ...command }))
    const layoutRow = (layout: SavedLayout): Row => {
      const tabs = tabNames(layout, layouts!.panes)
      const open = tabs.filter(tab => tab.open).length
      return { id: `layout:${layout.id}`, group: 'Layouts', label: layout.name, marked: wordList,
        hint: [tabs.map(tab => tab.name).join(', '), open === tabs.length ? '' : open ? `${open} of ${tabs.length} open` : 'No tab open'].filter(Boolean).join(' · '),
        run: () => layouts!.open(layout) }
    }
    // With no search: the recently used layouts, so a saved one is two keys away.
    if (!words) return { rows: [...commandRows, ...(layouts?.list ?? []).slice(0, ROW_LIMIT).map(layoutRow), ...panes], counts: null }
    // Panes rank by the sidebar's scores: a session row by its own fields, a pane row by its tab and session.
    // For a backlog ID, the Doing tab comes before its reviewers and other matches.
    const found = matchSessions(index, wordList)
    const tabScores = new Map([...found.values()].flatMap(match => [...match.tabScores]))
    const paneScore = (row: Row) => row.id.startsWith('session:') ? found.get(row.id.slice('session:'.length))?.own ?? null : tabScores.get(row.id) ?? null
    const ranked = (list: Row[], score: (row: Row) => number | null) => list
      .map(row => ({ row, score: score(row) }))
      .filter((item): item is { row: Row; score: number } => item.score !== null)
      .sort((a, b) => Number(doing.has(b.row.id)) - Number(doing.has(a.row.id)) || b.score - a.score)
      .map(item => item.row)
    const paneRows = ranked(panes, paneScore)
    const layoutHits = (layouts?.list ?? []).flatMap(layout => { const score = layoutScore(layout, layouts!.panes, words); return score === null ? [] : [{ layout, score }] })
      .sort((a, b) => b.score - a.score)
    const layoutRows = layoutHits.slice(0, filter === 'Layouts' ? FILTERED_ROW_LIMIT : ROW_LIMIT).map(hit => layoutRow(hit.layout))
    const matchedCommands = ranked(commandRows, row => scoreWords([field(2, row.label)], wordList))
    // Backlog items match on every word, like the backlog's own search. Open items rank above done ones.
    const hits: BacklogHit[] = !backlog ? [] : backlogItems.flatMap(({ item, project }) => {
      const score = item.ref ? queryScore(item, words, project) : null
      return score === null ? [] : [{ ref: item.ref!, text: item.text, project, done: item.done, score: score - (item.done ? 100 : 0) }]
    }).sort((a, b) => b.score - a.score)
    const backlogLimit = filter === 'Backlog' ? FILTERED_ROW_LIMIT : ROW_LIMIT
    const backlogRows: Row[] = hits.slice(0, backlogLimit).map(hit => ({ id: `backlog:${hit.ref}`, group: 'Backlog', label: hit.text, marked: wordList.filter(word => !/^b\d+$/.test(word)), hint: [hit.ref, hit.project || 'Inbox', hit.done && 'Done'].filter(Boolean).join(' · '), done: hit.done, run: () => backlog!.open(hit.ref) }))
    if (backlog && backlogText !== null) backlogRows.push({ id: 'backlog:search', group: 'Backlog', label: hits.length > backlogLimit ? `See all ${hits.length} in the backlog` : `Search the backlog for “${words}”`, run: () => backlog.open(words) })
    // Work items on the board match like the board's own search. Done items rank below open ones.
    const workHits = (work?.board?.items ?? []).filter(item => onBoard(item, now)).flatMap(item => {
      const score = workScore(item, wordList)
      return score === null ? [] : [{ item, score: score - (item.stage === 'done' ? 100 : 0) }]
    }).sort((a, b) => b.score - a.score)
    const workLimit = filter === 'Work' ? FILTERED_ROW_LIMIT : ROW_LIMIT
    const workRows: Row[] = workHits.slice(0, workLimit).map(({ item }) => ({ id: `work:${item.id}`, group: 'Work', label: item.title, marked: markWords(item, wordList).title,
      hint: [item.id, item.project, STAGE_LABEL[item.stage]].join(' · '), done: item.stage === 'done', run: () => work!.open(words, item.id) }))
    // No match: no "Search the work board" row. It would find nothing, and Enter would pick it over the backlog hits.
    if (work && workHits.length) workRows.push({ id: 'work:search', group: 'Work', label: workHits.length > workLimit ? `See all ${workHits.length} on the work board` : `Search the work board for “${words}”`, run: () => work.open(words) })
    const createRows: Row[] = !create ? [] : [
      { id: 'create:backlog', group: 'Create', label: `Add “${words}” to the backlog`, run: () => create.onBacklog(words) },
      { id: 'create:tab', group: 'Create', label: `Start a new tab for “${words}”`, hint: 'Tether picks the place', run: () => create.onTab(words, { kind: 'auto' }) },
      { id: 'create:place', group: 'Create', label: `Start a new tab for “${words}” in…`, hint: 'Choose the session and stack', keep: true, run: () => setPicking(true) },
    ]
    const grouped = { Panes: paneRows, Layouts: layoutRows, Commands: matchedCommands, Work: workRows, Backlog: backlogRows }
    const counts = { Panes: paneRows.length, Layouts: layoutHits.length, Commands: matchedCommands.length, Work: workHits.length, Backlog: hits.length,
      all: paneRows.length + layoutHits.length + matchedCommands.length + workHits.length + hits.length }
    return { rows: [...(filter === 'all' ? Object.values(grouped).flat() : grouped[filter]), ...createRows], counts }
  }, [sessions, seen, selected, slots, commands, onPane, onSession, stacks, tabLinks, query, filter, backlog, backlogItems, backlogText, index, work, now, create, layouts])
  // Backlog results can arrive while the person moves through the list.
  const at = Math.max(0, rows.findIndex(row => row.id === activeId))
  const rowId = rows[at]?.id
  useLayoutEffect(() => {
    const previous = previousSelection.current
    previousSelection.current = { id: activeId, index: at }
    if (rowId === activeId && previous?.id === activeId && previous.index !== at) {
      document.getElementById(`command-${at}`)?.scrollIntoView({ block: 'nearest' })
    }
  }, [activeId, at, rowId])
  const words = query.trim()
  const shownFilters = counts ? FILTERS.filter(id => id === filter || counts[id] > 0) : []
  const selectFilter = (id: Filter) => {
    setFilter(id)
    setActiveId(null)
    if (list.current) list.current.scrollTop = 0
    input.current?.focus()
  }
  const pick = (row: Row | undefined) => { if (!row) return; if (!row.keep) onClose(); row.run() }
  const { options: placeRows, byValue } = useMemo(() => placeOptions(sessions), [sessions])
  const choose = (value: string) => {
    const place = byValue.get(value)
    const choice: Choice = value === 'default' ? { kind: 'default' } : place ? { kind: 'place', place } : { kind: 'auto' }
    onClose()
    create?.onTab(words, choice)
  }
  const move = (to: number) => {
    const next = (to + rows.length) % rows.length
    setActiveId(rows[next].id)
    document.getElementById(`command-${next}`)?.scrollIntoView({ block: 'nearest' })
  }
  const icon = (row: Row) => row.group === 'Panes' ? (row.dot ? <span className={`state-dot ${row.dot}`} /> : <SquareTerminal size={16} />)
    : row.group === 'Layouts' ? <LayoutTemplate size={16} />
    : row.group === 'Work' ? (row.id === 'work:search' ? <Search size={16} /> : row.done ? <CircleCheck size={16} /> : <SquareKanban size={16} />)
    : row.group === 'Backlog' ? (row.id === 'backlog:search' ? <Search size={16} /> : row.done ? <CircleCheck size={16} /> : <ClipboardList size={16} />)
    : row.group === 'Create' ? (row.id === 'create:backlog' ? <ListPlus size={16} /> : row.id === 'create:place' ? <MapPin size={16} /> : <SquarePlus size={16} />)
    : <Zap size={16} />
  const searching = !!words
  const matched = counts ? counts[filter] > 0 : rows.length > 0
  const tabsWord = layouts ? 'tabs, layouts' : 'tabs'
  const placeholder = backlog && work ? `Search ${tabsWord}, commands, work and backlog` : backlog ? `Search ${tabsWord}, commands and backlog` : `Search ${tabsWord} and commands`
  const wordList = searchWords(words)
  return <dialog {...modal} className="sheet command-menu" aria-label="Search">
    <label className="command-search"><Search size={20} aria-hidden="true" />
      <input ref={input} autoFocus role="combobox" aria-expanded="true" aria-controls="command-list" aria-autocomplete="list" aria-activedescendant={rows.length ? `command-${at}` : undefined}
        aria-label={placeholder} placeholder={placeholder} value={query} autoComplete="off" spellCheck={false}
        onChange={event => { setQuery(event.target.value); setActiveId(null); if (!event.target.value.trim()) setFilter('all') }}
        onKeyDown={event => {
          if (shownFilters.length && event.ctrlKey && !event.altKey && !event.metaKey && (event.key === ']' || event.key === '[')) {
            event.preventDefault()
            const next = shownFilters.indexOf(filter) + (event.key === ']' ? 1 : -1)
            selectFilter(shownFilters[(next + shownFilters.length) % shownFilters.length])
            return
          }
          if (!rows.length) return
          if (event.key === 'ArrowDown' || event.key === 'ArrowUp') { event.preventDefault(); move(at + (event.key === 'ArrowDown' ? 1 : -1)) }
          else if (event.key === 'Home' && event.ctrlKey) { event.preventDefault(); move(0) }
          else if (event.key === 'End' && event.ctrlKey) { event.preventDefault(); move(rows.length - 1) }
          else if (event.key === 'Enter' && !event.nativeEvent.isComposing) { event.preventDefault(); pick(rows[at]) }
          // → at the end of the text, or Tab, on a "Start a new tab" row opens the place picker.
          else if (create && rows[at]?.id.startsWith('create:') && rows[at].id !== 'create:backlog' && !event.shiftKey && (event.key === 'Tab' || (event.key === 'ArrowRight' && event.currentTarget.selectionStart === event.currentTarget.value.length))) { event.preventDefault(); setPicking(true) }
        }} />
    </label>
    {counts && <div className="command-filters" role="group" aria-label="Show results">
      {shownFilters.map(id => <button key={id} type="button" aria-pressed={filter === id} className="command-filter" onMouseDown={event => event.preventDefault()} onClick={() => selectFilter(id)}>
        {GROUP_LABEL[id]}<span className="command-filter-count">{counts[id]}</span></button>)}
    </div>}
    {picking && create && words && <div className="command-place">
      <span className="command-place-label" id="command-place-label">Start “{words}” in</span>
      <SelectMenu openOnMount value="" options={placeRows} onChange={choose} label="Place for the new tab" className="sm-field command-place-field" minWidth={300}
        searchLabel="Search sessions and stacks" emptyText="No session or stack matches." triggerLabel="Choose a place" icon={<MapPin size={13} aria-hidden="true" />}
        onClosed={() => { setPicking(false); requestAnimationFrame(() => input.current?.focus()) }} />
    </div>}
    <div ref={list} id="command-list" role="listbox" tabIndex={-1} aria-label="Results" className="command-list">
      {searching && !matched && rows.length > 0 && <p className="command-empty command-none">Nothing matches “{words}”.</p>}
      {rows.map((row, index) => <div key={row.id} role="presentation">
        {(index === 0 || rows[index - 1].group !== row.group) && <div className="command-group" role="presentation">{GROUP_LABEL[row.group]}</div>}
        <div id={`command-${index}`} role="option" aria-selected={index === at} className={`command-row${index === at ? ' active' : ''}${row.done ? ' done' : ''}`}
          onMouseMove={() => { if (index !== at) setActiveId(row.id) }} onMouseDown={event => event.preventDefault()} onClick={() => pick(row)}>
          <span className="command-icon" aria-hidden="true">{icon(row)}</span>
          <span className="command-label">{row.group === 'Create' || row.id.endsWith(':search') ? row.label : <Marked text={row.label} words={row.marked ?? wordList} />}</span>
          {row.hint && <span className={`command-hint${row.dot ? ' command-tab-hint' : ''}`}>{row.hint}</span>}
          {row.key ? <kbd>{keyLabel(row.key)}</kbd> : <span className="command-type" aria-hidden="true">{TYPE[row.group]}</span>}
        </div>
      </div>)}
      {!rows.length && <p className="command-empty">Nothing matches “{query.trim()}”.</p>}
      {searching && (filter === 'all' || filter === 'Work') && work && !work.board && <p className="command-note" role="status">{work.error ? 'Work items did not load.' : 'Searching work items…'}</p>}
      {searching && (filter === 'all' || filter === 'Backlog') && backlog && backlogText === null && <p className="command-note" role="status">{backlogFailed || 'Searching the backlog…'}</p>}
    </div>
    <div className="command-foot" aria-hidden="true">
      <span><kbd>↑</kbd><kbd>↓</kbd> Move</span>
      <span><kbd><CornerDownLeft size={11} /></kbd> {rows[at]?.group === 'Create' ? 'Run' : 'Open'}</span>
      {rows[at]?.id.startsWith('create:') && rows[at].id !== 'create:backlog' && <span><kbd>→</kbd> Choose place</span>}
      {searching && <span><kbd>Ctrl</kbd><kbd>]</kbd> Filter</span>}
      <span><kbd>Esc</kbd> Close</span>
    </div>
  </dialog>
}
