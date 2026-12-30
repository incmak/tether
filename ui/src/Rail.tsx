import { useLayoutEffect, useRef, useState, type MouseEvent, type ReactNode, type Ref } from 'react'
import {
  AudioLines, BellRing, Check, ClipboardList, Columns2, Columns3, Compass, Ellipsis, Factory, Folder,
  FolderCog, Hand, Home, Images, Inbox, LayoutDashboard, LayoutGrid, LayoutTemplate, ListFilter, MessageCircle, PanelLeft, PanelsTopLeft,
  Rows2, Save, Settings, Square, SquareKanban, SquareSplitHorizontal, SquareSplitVertical, SquareTerminal, WifiOff,
} from 'lucide-react'
import type { Api, Pane } from './api'
import { ASSISTANT } from './assistant'
import { useBacklogNews } from './backlogNews'
import { HistoryButtons } from './HistoryButtons'
import type { Anchor } from './hooks'
import { keyLabel } from './keys'
import { MOD } from './needs'
import { useOutbox } from './outbox'
import { PopMenu } from './PanelColumn'
import { PANELS, TOOLBAR_PANELS, extraPanels, togglePanelKind, type SetPanels } from './panels'
import type { DesktopLayout, PanelKind } from './prefs'
import type { SavedLayout } from './savedLayouts'
import { RunningList, runningPanes, runningSummary, type Session } from './Sidebar'
import { useNow } from './attention'
import { planUsageMeters, sidebarUsageRows, usePlanUsage } from './usage'
import { useWords } from './words'
import type { WorkLinks } from './WorkTrigger'
import { hasPanel, panelCols } from './workspace'
import { useTetherZone } from './zone'
import { shownWorking } from './paneState'
import type { CaptainLinks } from './captainState'

export type Screen = 'home' | 'chats' | 'files' | 'terminals' | 'share'

const SCREENS = [
  { id: 'home', label: 'Home', key: '⌥H', icon: Home },
  { id: 'chats', label: 'Chats', key: '⌘1', icon: MessageCircle },
  { id: 'files', label: 'Files', key: '⌘2', icon: Folder },
  { id: 'terminals', label: 'Terminals', key: '⌘3', icon: SquareTerminal },
] as const

const LAYOUTS = [
  { count: 1, stack: false, label: 'Show 1 pane', icon: Square },
  { count: 2, stack: false, label: 'Show 2 side by side (⌘\\ adds one)', icon: Columns2 },
  { count: 2, stack: true, label: 'Show 2, one above the other', icon: Rows2 },
  { count: 3, stack: false, label: 'Show 3 side by side', icon: Columns3 },
  { count: 4, stack: false, label: 'Show 4 in a grid (⌘⇧\\)', icon: LayoutGrid },
] as const

interface RailWorkspace {
  pane: Pane
  zoomed: boolean
  onCount: (count: DesktopLayout['count'], stack: boolean) => void
  showSession?: { name: string; onOpen: () => void }
  recent?: { open: boolean; onToggle: () => void }
  onSplit: (direction: 'right' | 'down') => void
  setPanels: SetPanels
  onSideChat: () => void
  /** Saved layouts (B1211): the recent ones open from the menu; the sheet saves and manages them. */
  saved?: { list: SavedLayout[]; onOpen: (layout: SavedLayout) => void; onSave: () => void; onManage: () => void }
}

interface RailProps {
  api: Api
  screen: Screen
  desk: DesktopLayout
  workspace?: RailWorkspace
  waiting: number
  inboxCount: number
  oldest?: { count: number; onOpen: () => void }
  loading: boolean
  error: string
  sessions: Session[]
  selected?: string
  onOpenPane: (pane: Pane) => void
  onScreen: (screen: Screen) => void
  onLive: (event: { currentTarget: Element | null }) => void
  layoutButton: Ref<HTMLButtonElement>
  onToggleInbox: () => void
  onBacklog: () => void
  reminders: { due: number; onOpen: () => void }
  work?: WorkLinks
  captain?: CaptainLinks
  onFactory?: () => void
  factoryCount?: number
  usageOpen: boolean
  usageHidden: readonly string[]
  onUsage: () => void
  onSettings: () => void
}

function outboxCounts(entries: ReturnType<typeof useOutbox>) {
  const waiting = entries.filter(entry => entry.state === 'pending').length
  const failed = entries.length - waiting
  return { waiting, failed, labels: [waiting && `${waiting} waiting`, failed && `${failed} not sent`] }
}

const badgeText = (count: number) => count > 99 ? '99+' : count
// Three narrow characters fit beside the rail icon: "+3" and "9+" waiting, "!2" and "!9+" not sent. The failed
// chip keeps its "!" so it does not depend on color. The button's accessible name has the exact counts.
const waitingText = (count: number) => count > 9 ? '9+' : `+${count}`
const failedText = (count: number) => `!${count > 9 ? '9+' : count}`

function Figure({ children, count = 0, outbox }: { children: ReactNode; count?: number; outbox?: ReturnType<typeof outboxCounts> }) {
  return <span className="desktop-rail-figure" aria-hidden="true">
    {children}
    {count > 0 && <span className="desktop-rail-badge">{badgeText(count)}</span>}
    {outbox && (outbox.waiting > 0 || outbox.failed > 0) && <span className="desktop-rail-outbox">
      {outbox.waiting > 0 && <span className="desktop-rail-waiting">{waitingText(outbox.waiting)}</span>}
      {outbox.failed > 0 && <span className="desktop-rail-failed">{failedText(outbox.failed)}</span>}
    </span>}
  </span>
}

export function DesktopLead({ panelOpen, catchUp, onToggle }: { panelOpen: boolean; catchUp: number; onToggle: () => void }) {
  return <div className="desktop-top-lead">
    <button type="button" className="desktop-panel-toggle"
      aria-label={!panelOpen && catchUp ? `Sessions panel, ${catchUp} in Catch up` : 'Sessions panel'}
      title={`Sessions panel (${keyLabel('⌘B')})`} aria-expanded={panelOpen} aria-controls="desktop-sessions" onClick={onToggle}>
      <Figure count={panelOpen ? 0 : catchUp}><PanelLeft size={18} /></Figure>
    </button>
    <HistoryButtons />
  </div>
}

export function DesktopTopTabs({ children, recent, columnOrder }: { children: ReactNode; recent: ReactNode; columnOrder: string }) {
  const ref = useRef<HTMLDivElement>(null)
  const hasTabs = !!children
  const hasRecent = !!recent
  useLayoutEffect(() => {
    const row = ref.current
    const shell = row?.parentElement
    if (!row || !shell) return
    const sidebar = shell.querySelector(':scope > .sidebar')
    const workspace = hasTabs || hasRecent ? shell.querySelector<HTMLElement>(':scope > .workspace') : null
    const strip = row.querySelector(':scope > .recent-tabs-row:not([data-top-only])')
    const properties = ['--desktop-panel-edge', '--desktop-workspace-inset', '--desktop-recent-top', '--desktop-recent-left', '--desktop-recent-height']
    const align = () => {
      const bounds = shell.getBoundingClientRect()
      const panel = sidebar?.getBoundingClientRect()
      const chat = workspace?.getBoundingClientRect()
      const left = panel?.width ? (chat?.left ?? panel.right) - bounds.left : 0
      const right = chat ? bounds.right - chat.right : 0
      shell.style.setProperty('--desktop-panel-edge', `${left}px`)
      shell.style.setProperty('--desktop-workspace-inset', `${right}px`)
      if (strip && workspace && chat) {
        const origin = row.getBoundingClientRect()
        shell.style.setProperty('--desktop-recent-top', `${chat.top + workspace.clientTop - origin.top}px`)
        shell.style.setProperty('--desktop-recent-left', `${chat.left + workspace.clientLeft - origin.left}px`)
        shell.style.setProperty('--desktop-recent-height', `${strip.getBoundingClientRect().height}px`)
      }
    }
    // Live panel resizing changes the chat track before the new width is saved.
    const sizes = new ResizeObserver(align)
    sizes.observe(shell)
    if (sidebar) sizes.observe(sidebar)
    if (workspace) sizes.observe(workspace)
    if (strip) sizes.observe(strip)
    align()
    return () => {
      sizes.disconnect()
      for (const property of properties) shell.style.removeProperty(property)
    }
  }, [hasTabs, hasRecent, columnOrder])
  return <div className="desktop-top-tabs" ref={ref}>{recent}{children}</div>
}

function menuAnchor(event: MouseEvent<HTMLButtonElement>): Anchor {
  const rail = event.currentTarget.closest('nav')!.getBoundingClientRect()
  return { x: rail.right + 8, y: event.currentTarget.getBoundingClientRect().top }
}

function RailDivider() {
  return <span className="desktop-rail-divider" aria-hidden="true" />
}

export function LayoutChoices({ desk, zoomed, onCount, onSaved, label = 'Layout choices' }: {
  desk: DesktopLayout; zoomed: boolean; onCount: RailWorkspace['onCount']; onSaved?: () => void; label?: string
}) {
  return <div className="layout-switch" role="group" aria-label={label} onKeyDown={event => {
    if ((event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
    const buttons = Array.from(event.currentTarget.querySelectorAll('button'))
    const index = buttons.findIndex(button => button === event.target)
    if (index < 0) return
    event.preventDefault()
    const step = event.key === 'ArrowLeft' ? -1 : 1
    buttons[(index + step + buttons.length) % buttons.length].focus()
  }}>
    {LAYOUTS.map(({ count, stack, label, icon: Icon }) =>
      <button key={label} type="button" aria-label={label} title={label}
        aria-pressed={!zoomed && desk.count === count && (count !== 2 || !!desk.stack === stack)}
        onClick={() => onCount(count, stack)}><Icon size={16} aria-hidden="true" /></button>)}
    {onSaved && <button type="button" aria-label="Saved layouts" title="Save this layout or open a saved one" aria-haspopup="dialog"
      onClick={onSaved}><Save size={16} aria-hidden="true" /></button>}
  </div>
}

const SAVED_SHOWN = 5

function LayoutMenu({ at, workspace, desk, close }: { at: Anchor; workspace: RailWorkspace; desk: DesktopLayout; close: () => void }) {
  const { zoomed, showSession, onCount, onSplit, recent, saved } = workspace
  const { newRight, newBelow, tmux } = useWords()
  const button = (direction: 'right' | 'down', name: string, title: string, icon: ReactNode) =>
    <button type="button" aria-label={name} title={title} data-ui={name} onClick={() => { close(); onSplit(direction) }}>{icon}{name}</button>
  return <PopMenu at={at} label="Layout" onClose={close} className="desktop-rail-menu">
    <div className="sheet-heading"><h2>Layout</h2></div>
    <div className="action-list">
      <LayoutChoices desk={desk} zoomed={zoomed} onCount={(count, stack) => { close(); onCount(count, stack) }} />
      <hr />
      {showSession && <button type="button" data-ui="Show session panes" title={`Show all panes of ${showSession.name}`}
        onClick={() => { close(); showSession.onOpen() }}><LayoutDashboard size={17} aria-hidden="true" />Show all panes of {showSession.name}</button>}
      {button('right', newRight, tmux ? 'New pane right (tmux split, opens in a new slot)' : 'New tab, opens in a new slot', <SquareSplitHorizontal size={17} aria-hidden="true" />)}
      {button('down', newBelow, tmux ? 'New pane below (tmux split, opens in a new slot)' : 'New tab below, opens in a new slot', <SquareSplitVertical size={17} aria-hidden="true" />)}
      {saved && <>
        <hr />
        <p className="rail-menu-label" id="rail-saved-layouts">Saved layouts</p>
        <div role="group" aria-labelledby="rail-saved-layouts" className="rail-saved-layouts">
          {saved.list.slice(0, SAVED_SHOWN).map(layout => <button key={layout.id} type="button" title={`Open ${layout.name}`} onClick={() => { close(); saved.onOpen(layout) }}>
            <LayoutTemplate size={16} aria-hidden="true" /><span className="rail-saved-name">{layout.name}</span></button>)}
          <button type="button" onClick={() => { close(); saved.onSave() }}><Save size={16} aria-hidden="true" /><span>Save this layout…</span></button>
          <button type="button" onClick={() => { close(); saved.onManage() }}><FolderCog size={16} aria-hidden="true" />
            <span>{saved.list.length > SAVED_SHOWN ? `All ${saved.list.length} saved layouts…` : 'Manage saved layouts…'}</span></button>
        </div>
      </>}
      {recent && <>
        <hr />
        <button type="button" aria-pressed={recent.open} onClick={() => { close(); recent.onToggle() }}>
          <ListFilter size={16} aria-hidden="true" /><span>Tabs and layout strip</span>
          {recent.open && <Check size={15} className="panel-menu-check" aria-hidden="true" />}
        </button>
      </>}
    </div>
  </PopMenu>
}

function PanelsMenu({ at, workspace, desk, close }: { at: Anchor; workspace: RailWorkspace; desk: DesktopLayout; close: () => void }) {
  const cols = panelCols(desk)
  const extras = extraPanels(desk, workspace.pane)
  const button = (kind: PanelKind, key?: string) => {
    const { title, icon: Icon } = PANELS[kind]
    const open = hasPanel(cols, kind)
    const label = key ? `${title} (${keyLabel(key)})` : title
    return <button key={kind} type="button" aria-label={label} title={label} aria-pressed={open}
      onClick={() => {
        if (kind === 'chat' && !open) { close(); workspace.onSideChat() }
        else togglePanelKind(workspace.setPanels, kind)
      }}>
      <Icon size={16} aria-hidden="true" /><span>{title}</span>
      {open && <Check size={15} className="panel-menu-check" aria-hidden="true" />}
      {key && <kbd aria-hidden="true">{keyLabel(key)}</kbd>}
    </button>
  }
  return <PopMenu at={at} label="Panels" onClose={close} className="desktop-rail-menu">
    <div className="sheet-heading"><h2>Panels</h2></div>
    <div className="action-list">
      {TOOLBAR_PANELS.map(({ kind, key }) => button(kind, key))}
      <hr />
      {extras.map(({ kind, key }) => button(kind, key))}
      {!extras.length && <p className="panel-menu-empty">Nothing more for this pane. Side chat needs a Claude or Codex chat with a first message.</p>}
    </div>
  </PopMenu>
}

export function Rail({ api, screen, desk, workspace, waiting, inboxCount, oldest, loading, error, sessions, selected,
  onOpenPane, onScreen, onLive, layoutButton, onToggleInbox, onBacklog, reminders, work, captain, onFactory, factoryCount, usageOpen, usageHidden, onUsage, onSettings }: RailProps) {
  const [menu, setMenu] = useState<{ kind: 'more' | 'layout' | 'panels' | 'running'; at: Anchor } | null>(null)
  const moreButton = useRef<HTMLButtonElement>(null)
  const close = () => setMenu(null)
  const { open: backlog, fresh } = useBacklogNews(api)
  const backlogOutbox = outboxCounts(useOutbox('projects'))
  const reminderOutbox = outboxCounts(useOutbox('reminders'))
  const backlogName = ['Backlog', fresh.length && `${fresh.length} new`, backlog && `${backlog} open`, ...backlogOutbox.labels].filter(Boolean).join(', ')
  const reminderName = ['Reminders', reminders.due && `${reminders.due} due`, ...reminderOutbox.labels].filter(Boolean).join(', ')
  const { data: usage } = usePlanUsage(api)
  useTetherZone()
  const meters = planUsageMeters(usage, useNow(), usageHidden)
  const allUsageHidden = sidebarUsageRows(usage).length > 0 && meters.length === 0
  const running = runningPanes(sessions)
  const working = running.filter(item => shownWorking(item.pane)).length
  const runningName = `Running now: ${runningSummary(running)}`
  const tone = running.length > working ? 'attention' : working ? 'working' : ''
  const layout = LAYOUTS.find(choice => choice.count === desk.count && (choice.count !== 2 || choice.stack === !!desk.stack)) ?? LAYOUTS[0]
  const LayoutIcon = layout.icon
  const layoutName = `Layout: ${layout.label}`
  const panelCount = panelCols(desk).reduce((count, column) => count + column.items.length, 0)
  const panelsName = panelCount ? `Panels, ${panelCount} open` : 'Panels'
  const inboxName = `Needs you${inboxCount ? `, ${inboxCount}` : ''} (${MOD}I)`
  const oldestName = oldest && `Waiting, open the oldest waiting tab, ${oldest.count} waiting`
  const connectionName = error ? 'Reconnecting…' : loading ? 'Connecting…' : null
  return <>
    <nav className="app-rail" aria-label="Tether">
      <div className="desktop-rail-scroll">
        {SCREENS.map(({ id, label, key, icon: Icon }) =>
          <button key={id} type="button" className="app-rail-button" aria-label={id === 'home' && waiting ? `${label}, ${waiting} need you` : label}
            title={`${label}  ${keyLabel(key)}`} aria-current={screen === id ? 'page' : undefined} onClick={() => onScreen(id)}>
            <Figure count={id === 'home' ? waiting : 0}><Icon /></Figure><span className="desktop-rail-label">{label}</span>
          </button>)}
        <button ref={moreButton} type="button" className="app-rail-button" title="More" aria-haspopup="dialog"
          aria-expanded={menu?.kind === 'more'} aria-current={screen === 'share' ? 'page' : undefined}
          onClick={event => setMenu({ kind: 'more', at: menuAnchor(event) })}>
          <Ellipsis aria-hidden="true" /><span className="desktop-rail-label">More</span>
        </button>
        <RailDivider />
        <button ref={layoutButton} type="button" className="app-rail-button" aria-label={layoutName} title={layoutName}
          aria-haspopup="dialog" aria-expanded={menu?.kind === 'layout' && !!workspace} aria-disabled={!workspace}
          onClick={event => { if (workspace) setMenu({ kind: 'layout', at: menuAnchor(event) }) }}>
          <LayoutIcon aria-hidden="true" /><span className="desktop-rail-label">Layout</span>
        </button>
        <button type="button" className="app-rail-button" aria-label={panelsName} title={panelsName}
          aria-haspopup="dialog" aria-expanded={menu?.kind === 'panels' && !!workspace} aria-disabled={!workspace} data-selected={panelCount > 0 || undefined}
          onClick={event => { if (workspace) setMenu({ kind: 'panels', at: menuAnchor(event) }) }}>
          <PanelsTopLeft aria-hidden="true" /><span className="desktop-rail-label">Panels</span>
        </button>
        <button type="button" className="app-rail-button" aria-label={inboxName} title={inboxName} aria-pressed={desk.inbox}
          aria-disabled={!workspace} onClick={() => { if (workspace) onToggleInbox() }}>
          <Figure count={inboxCount}><Inbox /></Figure><span className="desktop-rail-label">Needs you</span>
        </button>
        <RailDivider />
        <button type="button" className="app-rail-button" aria-label={backlogName}
          title={`Backlog (${keyLabel('⌥B')})`} aria-haspopup="dialog" onClick={onBacklog}>
          <Figure count={fresh.length} outbox={backlogOutbox}><ClipboardList /></Figure><span className="desktop-rail-label">Backlog</span>
        </button>
        <button type="button" className="app-rail-button" aria-label={reminderName}
          title="Reminders" aria-haspopup="dialog" onClick={reminders.onOpen}>
          <Figure count={reminders.due} outbox={reminderOutbox}><BellRing /></Figure><span className="desktop-rail-label">Reminders</span>
        </button>
        {work && <button type="button" className="app-rail-button" aria-label={['Work board', work.asking && `${work.asking} need you`, work.open && `${work.open} open`].filter(Boolean).join(', ')}
          title="Work board" onClick={work.onOpen}>
          <Figure count={work.asking}><SquareKanban /></Figure><span className="desktop-rail-label">Board</span>
        </button>}
        {captain && <button type="button" className="app-rail-button" aria-label={captain.waiting ? `Captain, ${captain.waiting} need you` : 'Captain'} title="Captain" aria-current={captain.shown ? 'page' : undefined} onClick={captain.onOpen}>
          <Figure count={captain.waiting}><Compass /></Figure><span className="desktop-rail-label">Captain</span>
        </button>}
        {onFactory && <button type="button" className="app-rail-button" aria-label={factoryCount ? `Factory view, ${factoryCount} need you` : 'Factory view'}
          title="Factory view" aria-haspopup="dialog" onClick={onFactory}>
          <Figure count={factoryCount}><Factory /></Figure><span className="desktop-rail-label">Factory</span>
        </button>}
      </div>
      <div className="desktop-rail-bottom">
        {connectionName && <span className="app-rail-button desktop-rail-connection" role="status" aria-label={connectionName}
          title={error || connectionName}><WifiOff aria-hidden="true" /></span>}
        {oldest && <button type="button" className="app-rail-button desktop-rail-oldest" aria-label={oldestName} title={oldestName}
          onClick={oldest.onOpen}><Figure count={oldest.count}><Hand /></Figure><span className="desktop-rail-label">Waiting</span></button>}
        <button type="button" className="app-rail-button desktop-rail-running" aria-label={runningName} title={runningName}
          aria-haspopup="dialog" aria-expanded={menu?.kind === 'running'}
          onClick={event => setMenu({ kind: 'running', at: menuAnchor(event) })}>
          <Figure><span className={`running-mark ${tone}`} />{working}</Figure><span className="desktop-rail-label">Running</span>
        </button>
        {meters.length ? meters.map(({ id, name, used, tone, label }) =>
          <button key={id} type="button" className="app-rail-button desktop-rail-usage" data-tone={tone}
            aria-label={label} title={label} aria-haspopup="dialog" aria-expanded={usageOpen} onClick={onUsage}>
            <strong>{used === null ? '–' : `${used}%`}</strong>
            <span className={`meter-bar ${tone}`} aria-hidden="true"><span style={{ width: `${used ?? 0}%` }} /></span>
            {meters.length > 1 && <small>{name}</small>}
            <span className="desktop-rail-label">Used</span>
          </button>) : !allUsageHidden && <button type="button" className="app-rail-button desktop-rail-usage" aria-label="Plan usage"
            title="Plan usage" aria-haspopup="dialog" aria-expanded={usageOpen} onClick={onUsage}>
            <span aria-hidden="true">–</span><span className="desktop-rail-label">Usage</span>
          </button>}
        <button type="button" className="app-rail-button desktop-rail-settings" aria-label="Settings" title="Settings"
          aria-haspopup="dialog" onClick={onSettings}>
          <Settings aria-hidden="true" /><span className="desktop-rail-label">Settings</span>
        </button>
      </div>
    </nav>
    {menu?.kind === 'more' && <PopMenu at={menu.at} label="More" onClose={close} className="desktop-rail-menu">
      <div className="action-list">
        <button type="button" aria-current={screen === 'share' ? 'page' : undefined} title={`Share  ${keyLabel('⌘4')}`}
          onClick={() => { close(); onScreen('share') }}>
          <Images size={17} aria-hidden="true" />Share<kbd aria-hidden="true">{keyLabel('⌘4')}</kbd>
        </button>
        <button type="button" title={`${ASSISTANT} Live mode: talk hands-free`}
          onClick={() => { close(); onLive({ currentTarget: moreButton.current }) }}>
          <AudioLines size={17} aria-hidden="true" />{ASSISTANT} Live mode
        </button>
      </div>
    </PopMenu>}
    {menu?.kind === 'layout' && workspace && <LayoutMenu at={menu.at} workspace={workspace} desk={desk} close={close} />}
    {menu?.kind === 'panels' && workspace && <PanelsMenu at={menu.at} workspace={workspace} desk={desk} close={close} />}
    {menu?.kind === 'running' && <PopMenu at={menu.at} label="Running now" onClose={close} className="desktop-rail-menu">
      <div className="sheet-heading"><h2>Running now</h2></div>
      {running.length ? <div className="action-list"><RunningList running={running} selected={selected} onOpen={pane => { close(); onOpenPane(pane) }} /></div>
        : <p className="panel-menu-empty">No agent is working. All are idle.</p>}
    </PopMenu>}
  </>
}
