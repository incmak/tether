import { moveIntoTask, taskOf } from './taskTree'
import { asShown, wakeTab } from './sleep'
import { postMessage } from './delivery'
import { Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, useEffectEvent } from 'react'
import type { CSSProperties, ReactNode } from 'react'
import { flushSync } from 'react-dom'
import { Check, Plus, Terminal } from 'lucide-react'
import { ApiError, canFork, errorText, normalizeSessionBridges, request, requestIfChanged } from './api'
import { takeBootSessions } from './boot'
import type { Api, Pane, PastChat, SessionsData } from './api'
import { AutoResumeNotice } from './AutoResumeNotice'
import { ReleaseNotesDialog, UpdateReadyBanner } from './ReleaseNotes'
import { bareVersion, displayVersion, fetchReleaseNotes, fetchUpdates, findRelease, newUpdates, parseReleaseMarkdown, type ReleaseEntry, type UpdateItem } from './releaseNotes'
import { anchorOf, useModal, usePolling } from './hooks'
import { startTrial } from './lookTrial'
import { TrialBar } from './TrialBar'
import type { Anchor } from './hooks'
import type { PaneSource } from './slotDrop'
import { goBack, goForward, reloadPage, setLocalNav, setPlace, setPlaceHandler, setSearchOpener, setViewOpener, useBackStep, useNavAvailability, type Place as NavPlace } from './backNav'
import { createWorkspaceHistory, fitSnap, type Snap } from './paneHistory'
import { BACK_KEY, FORWARD_KEY, isNavKey } from './navKeys'
import { RECENT_MODES, layoutFromSync, recentModeChoice, usePrefs } from './prefs'
import { chatCache } from './chatCache'
import { chatDraftKey, editDraft, mergeDraftText, restoreDraft } from './chatDrafts'
import type { DraftEdit } from './chatDrafts'
import { resumeBackground } from './backgrounds'
import { applyPhoto, usePhotoStage } from './photoLook'
import { applyScheme } from './schemes'
import { CLASSIC, DEFAULT_LOOK, HEADER_CLEARANCE, PHOTO_URL, type Look, type PanelName, applyLayoutTheme, fitColumns, gridColumns, gridStyle, hasPanel as layoutHas, lookKey, lookLayout, themeMode, variantAttrs } from './layouts'
import { StatusColumn, WaitingPanel } from './LayoutPanels'
import './layouts.css'
import './glass.css'
import { PlanUsage, Sidebar, chatTitle, groupSessions, isArchived, isDone, needsYou, paneTitle, runningPanes, shownIndex, sortByPrefs, toggleArchive } from './Sidebar'
import type { Session } from './Sidebar'
import { hasTabRows, quietTabVisibility } from './sidebarModel'
import { withColor, withGroup } from './Organize'
import { PaneActions, ResumeChat, SessionActions } from './Sheets'
import type { SettingsStart } from './Sheets'
import { NO_SELECTION, choose, keepLive, stamp } from './tabSelection'
import type { TabPickControls, TabSelection } from './tabSelection'
import { TabSelectionBar } from './TabSelectionBar'
import type { Place } from './Sheets'
import { ProjectSheet, useProjectMarks } from './Project'
import type { ProjectMarks } from './Project'
import { useProjectScope } from './projectScope'
import { ProjectSwitch, hasProjectSwitch } from './ProjectSwitch'
import type { BacklogHold } from './Backlog'
import { RemindersSheet } from './Reminders'
import { resolveSaved, useSavedLayouts, type SavedLayout } from './savedLayouts'
import { groupReminders, useReminders } from './reminders'
import { OUTBOX_REJECTED } from './outbox'
import { orderPanes, PaneTabs, reorderPanes } from './PaneTabs'
import type { StackTabs } from './PaneTabs'
import { worktreeNotice } from './Worktree'
import { NewTask } from './NewTask'
import { isTabArchived, tabNeighbor, withTabArchived, withoutTab } from './tabArchive'
import { selectPane } from './paneSelection'
import type { SelectionSnapshot } from './paneSelection'
import { resumeChat } from './ChatPicker'
import type { ChatAgent } from './api'
import { Chat } from './Chat'
import type { SlotControls } from './Chat'
import { RecentStrip, SlotPicker, Workspace } from './Workspace'
import { RecentTabs } from './RecentTabs'
import { RecentChooser } from './RecentChooser'
import { dismissRecent, dropClosed, recordRecent, removeRecent, reorderRecent, shownRecent, syncRecentOrder, undismissRecent } from './recentTabs'
import { Inbox } from './Inbox'
import { inboxItems } from './needs'
import { AskChips, OldestButton, WaitingBox } from './Attention'
import { ActionDeck, useUrgentDeck } from './ActionDeck'
import { reviewReason, useLessonsReview } from './lessonsReview'
import { deckItems, laterAsks, useNow, visibleAsk, waitingAsks } from './attention'
import { Home, NoTerminal } from './Home'
import { hasAgents, homeGroups } from './homeGroups'
import { DRAG_SLOT, WORKSPACE_QUERY, addPanel, addSlot, deskFor, deskKeyFor, hasPanel, newPanelId, panelCols, placePane, removePanel, withDesk, withPanels, resolveSlots, splitSlot, storeSlots, swapSlots } from './workspace'
import { PanelColumn, PopMenu } from './PanelColumn'
import { MenuRadios } from './TabMenus'
import { PANELS, TOOLBAR_PANELS, extraPanels, togglePanelKind } from './panels'
import type { PanelKind, SetPanels } from './panels'
import type { Side } from './workspace'
import { withoutShells } from './sideShells'
import type { DesktopLayout, SidePin, TabFit, WaitOrder } from './prefs'
import { CommandMenu } from './CommandMenu'
import type { Command } from './CommandMenu'
import { Shortcuts } from './Shortcuts'
import { UndoCenter } from './Undo'
import { IS_MAC, toggleTerminal, toggleVoice } from './keys'
import { copyPaneName, nameKindOf } from './CopyNames'
import { DesktopLead, DesktopTopTabs, LayoutChoices, Rail } from './Rail'
import type { Screen } from './Rail'
import { mentionText } from './fileWrites'
import type { FilesTarget } from './Explorer'
import { PhoneTabs, type PhoneNavigationProps } from './PhoneTabs'
import { TabletRail } from './TabletRail'
import { waitCount } from './catchUp'
import { useKeyboardState } from './keyboardState'
import { requestUndo, useUndoNext } from './undoState'
import { ASSISTANT } from './assistant'
import { Loading } from './Skeleton'
import { CaptainContext, CaptainSender, useCaptain, type CaptainJob, type CaptainView } from './captainState'
import { TAB_START_TIMEOUT } from './backlogSend'
import { BacklogAddSheet, BacklogSheet, CleanUp, Explorer, ExplorerPhone, Factory, FridayPage, LessonsReview, Live, prefetchPanels, SavedLayoutsSheet, Settings, Share, WorkSheet } from './lazyPanels'
import { BrowserFloat, focusBrowserWindow, forwardBrowserWatch, useBrowserWindow, type BrowserWatch } from './BrowserWindow'
import { BrowserSheet, WATCH_EVENT, browserAsks, setPaneLabels, useAgentBrowser, watchTab } from './AgentBrowser'
import { AgentBubble } from './AgentBubble'
import { SidePins } from './SidePins'
import { AgentsPage } from './AgentsView'
import { choosePhoneScreen, isWorkspaceScreen, screenDestination, type WorkspaceDestination, type WorkspaceScreen } from './phoneScreen'
import { WordsContext, wordsFor } from './words'
import { GroupBar, GroupMenu } from './Groups'
import type { GroupHooks } from './Groups'
import { groupOf, groupPanes, placesOf, stepPlace, tabFor } from './groups'
import './App.css'
import './CompactChat.css'
import './screens.css'
import './TitleBar.css'
import './WorkspaceTabs.css'
import { useTitlebarGeometry, useWindowControls } from './titlebar'
import { PanelHandles } from './PanelHandles'
import { decisions as workDecisions, itemsByPane, useWork } from './work'
import { DecisionsGroup, useDecisionAnswers } from './WorkItems'
import type { WorkView } from './WorkTrigger'
import { PANELS as SIDE_PANEL_SELECTORS, RAIL_WIDTH, columnOverhead, sizeVars } from './panelEdges'
import { useActivityPing } from './activityPing'
import { useUsageLog } from './uiUsage'
import { useQuickCreate } from './QuickToast'
import { waitingIndex } from './waitingOn'
import { clearFactoryHash, isFactoryHash, onFactoryHashChange } from './factoryUrl'

const TABLET_WIDTH = '(min-width: 1024px)'
const TABLET_NARROW = '(min-width: 744px) and (min-height: 600px) and (pointer: coarse)'
const viewportWidth = () => document.documentElement.clientWidth
function subscribeViewportWidth(notify: () => void) {
  window.addEventListener('resize', notify)
  return () => window.removeEventListener('resize', notify)
}
const TABLET_PANEL_KEY = 'tether.tablet.sessions-panel'

// The installed panel's header clearance predates the wider desktop rail.
const LEFT_PANEL_HEADER_INSET = 48
const columnSelectors: Record<string, string> = { ...SIDE_PANEL_SELECTORS, activity: '.app-rail', chat: '.workspace' }

function measureColumnRoom(shell: HTMLElement, columnNames: string) {
  const shellStyle = getComputedStyle(shell)
  const px = (value: string) => parseFloat(value) || 0
  const paddingLeft = px(shellStyle.paddingLeft), paddingRight = px(shellStyle.paddingRight)
  const gap = px(shellStyle.columnGap)
  // Follow track order. A panel in a top or bottom row shares its track with a main area.
  const children = Array.from(shell.children) as HTMLElement[]
  const columns = columnNames.split(' ').flatMap(name => {
    const selector = columnSelectors[name]
    const child = children.find(element => element.dataset.area === name || (selector && element.matches(selector)))
    if (!child) return []
    const style = getComputedStyle(child)
    if (style.display === 'none' || style.position === 'absolute' || style.position === 'fixed') return []
    return [{ name, child, left: px(style.marginLeft), right: px(style.marginRight) }]
  })
  const rail = columns.find(column => column.name === 'activity')
  const railWidth = rail?.child.getBoundingClientRect().width ?? 0
  const first = columns.find(column => column !== rail)
  return {
    overhead: columnOverhead({
      padding: paddingLeft + paddingRight, gap, columns: columns.length, rail: railWidth,
      margins: columns.reduce((sum, column) => sum + column.left + column.right, 0),
    }),
    leftGutter: paddingLeft + (rail ? rail.left + rail.right + gap : 0) + (first?.left ?? 0),
    right: paddingRight + (columns[columns.length - 1]?.right ?? 0),
    margins: Object.fromEntries(columns.filter(column => column.left + column.right !== 0)
      .map(column => [column.name, column.left + column.right])),
  }
}

const focusedToggle = (shell: HTMLElement) => shell.querySelector<HTMLButtonElement>(
  '.workspace .slots > .slot.focused > .chat-panel .terminal-toggle, .pane-host-slot:not([hidden]) > .chat-panel .terminal-toggle',
)
const focusedComposer = () => document.querySelector<HTMLTextAreaElement>('.slot.focused form.composer textarea') ??
  [...document.querySelectorAll<HTMLTextAreaElement>('form.composer textarea')].find(box => box.getClientRects().length > 0)
const targetsPane = (request: WorkspaceDestination, id: string | undefined) =>
  !!id && (!request.pane || request.pane === id)
const chatPanelSelector = '.chat-panel[data-pane]'
const includesChatPanel = (node: Node) => node instanceof Element &&
  (node.matches(chatPanelSelector) || node.querySelector(chatPanelSelector) !== null)
const hasVisibleBox = (element: HTMLElement) => element.getClientRects().length > 0 && getComputedStyle(element).visibility === 'visible'
const visibleChatIds = (shell: HTMLElement) => [...new Set(
  [...shell.querySelectorAll<HTMLElement>(`${chatPanelSelector}:not(.shell-page)`)]
    .filter(panel => panel.querySelector('.chat-page') && hasVisibleBox(panel))
    .map(panel => panel.dataset.pane!),
)].sort()
const foreground = () => document.visibilityState === 'visible'
const subscribeVisibility = (notify: () => void) => {
  document.addEventListener('visibilitychange', notify)
  return () => document.removeEventListener('visibilitychange', notify)
}

const REMINDER_ID = /^R[0-9]{1,9}$/i
const browserPaneLabel = (pane: Pane) => [paneTitle(pane), shownIndex(pane)].filter(Boolean).join(' ')

// One desktop history for this browser tab (paneHistory.ts).
const workspaceHistory = createWorkspaceHistory()

function App() {
  const [unauthorized, setUnauthorized] = useState(false)
  const [backlogHolds, setBacklogHolds] = useState(false)
  // Typed backlog text does not re-render App, so the check reads it when a 401 arrives.
  const backlogCheck = useRef<() => boolean>(() => false)
  const holdBacklog = useCallback<BacklogHold>((held, check) => { backlogCheck.current = check; setBacklogHolds(held) }, [])
  // eslint-disable-next-line react-hooks/refs -- read at render on purpose: typed text lives in refs
  const showSignIn = unauthorized && !backlogHolds && !backlogCheck.current()
  useKeyboardState()
  useWindowControls(!showSignIn)
  const api: Api = useCallback(async <T,>(...[path, body, signal, method, timeout, priority, op]: Parameters<Api>) => {
    try {
      const data = await request<T>(path, body, signal, method, timeout, priority, op)
      setUnauthorized(false)
      return data
    } catch (error) {
      // The outbox reports a rejection only after it applies the first-send outcome.
      if (!op && error instanceof ApiError && error.status === 401) setUnauthorized(true)
      throw error
    }
  }, [])
  useEffect(() => {
    const rejected = (event: Event) => {
      if ((event as CustomEvent<ApiError>).detail?.status === 401) setUnauthorized(true)
    }
    window.addEventListener(OUTBOX_REJECTED, rejected)
    return () => window.removeEventListener(OUTBOX_REJECTED, rejected)
  }, [])
  // The list moves no bytes while it is unchanged (ETag and 304), and the first one comes from index.html (B24).
  const lastSessions = useRef<{ tag?: string; data?: SessionsData }>({})
  const fetchSessions = useCallback(async (signal: AbortSignal) => {
    const early = await takeBootSessions()
    if (early) {
      const data = normalizeSessionBridges(early.data as SessionsData)
      lastSessions.current = { tag: early.tag ?? undefined, data }
      setUnauthorized(false)
      return data
    }
    try {
      const data = await requestIfChanged<SessionsData>('sessions', lastSessions.current, signal)
      setUnauthorized(false)
      return data
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) setUnauthorized(true)
      throw error
    }
  }, [])
  const { data, error, loading, refresh } = usePolling(fetchSessions, 4000)
  const [prefs, update, rejectedZone] = usePrefs()
  useEffect(() => {
    const pending = resumeBackground(api)
    if (pending) void pending.promise.then(item => applyPhoto(item, update)).catch(() => { /* A resumed job can expire or disappear after a server restart. */ })
  }, [api, update])
  const [drawer, setDrawer] = useState(false)
  // New session: false = closed; at = the popover anchor on a desk, none = a sheet.
  const [newSession, setNewSession] = useState<false | { at?: Anchor }>(false)
  const [newStack, setNewStack] = useState<{ pane: Pane; at?: Anchor } | null>(null)
  const [actions, setActions] = useState<string | null>(null)
  const [actionsDelete, setActionsDelete] = useState(false)
  const [paneActions, setPaneActions] = useState<string | null>(null)
  // The stack menu opened from a sidebar stack heading (session id, stack id).
  const [stackMenu, setStackMenu] = useState<{ session: string; stack: string; at?: Anchor } | null>(null)
  // The × on a tab opens the tab menu at its close question (PaneActions startClose).
  const [paneClose, setPaneClose] = useState<false | 'close' | 'recent'>(false)
  const [recentMenuAt, setRecentMenuAt] = useState<Anchor | null>(null)
  // Several chosen tabs (tabSelection.ts); choosing = the touch "Select" mode, where a tap picks.
  const [tabPickState, setTabPick] = useState<TabSelection>(NO_SELECTION)
  const [choosing, setChoosing] = useState(false)
  // Where the actions menu opens on the desktop. Without it (the phone) the actions show as a sheet.
  const [menuAt, setMenuAt] = useState<Anchor>()
  // The sidebar row's +: the same New task popover as the tab strip's +, for that session's last pane.
  const [tabTask, setTabTask] = useState<{ pane: Pane; at: Anchor } | null>(null)
  const [resume, setResume] = useState<PastChat | null>(null)
  const [notice, setNotice] = useState('')
  const [settings, setSettings] = useState<boolean | SettingsStart>(false)
  // The backlog: a sheet, or a full page with views and projects. `query` opens it on a search (the command menu does this).
  const [backlog, setBacklog] = useState<null | { mode: 'sheet' | 'page'; query?: string }>(null)
  const [remindersOpen, setRemindersOpen] = useState(false)
  // Saved layouts (B1211): the sheet, opened on its list or on its name field.
  const [savedSheet, setSavedSheet] = useState<null | 'list' | 'save'>(null)
  // The reminder a notification named (?go=reminders&reminder=R36): the sheet opens on that row. seq lets a second tap on
  // the same reminder scroll to it again.
  const [reminderFocus, setReminderFocus] = useState<{ id: string; seq: number } | null>(null)
  const focusReminder = (id: unknown) => { if (typeof id === 'string' && REMINDER_ID.test(id)) setReminderFocus(current => ({ id: id.toUpperCase(), seq: (current?.seq ?? 0) + 1 })) }
  const reminderList = useReminders(api)
  const dueReminders = useMemo(() => groupReminders(reminderList.data?.reminders ?? []).due, [reminderList.data])
  const menuBacklog = useMemo(() => ({ api, open: (query: string) => setBacklog({ mode: 'page', query }) }), [api])
  const [backlogAdd, setBacklogAdd] = useState<{ text: string; pane: Pane } | null>(null)
  // The Project sheet for a tmux session, with a file from Files to pin when it came from there.
  const [project, setProject] = useState<{ session: string; pin?: string; group?: string } | null>(null)
  const [planSheet, setPlanSheet] = useState(false)
  const [liveMode, setLive] = useState(false)
  const marksRef = useRef<ProjectMarks>({})
  const [fridayPage, setFridayPage] = useState(false)  // More › Friday: the thinking chat in full (B347)
  const [liveReveal, setLiveReveal] = useState(0)  // a new ask while Friday runs as a bubble opens its window again
  const [liveFrom, setLiveFrom] = useState<DOMRect | null>(null)  // the button that opened Friday: the window grows out of it
  const openLive = (event?: unknown) => {
    const button = event && typeof event === 'object' && 'currentTarget' in event && event.currentTarget instanceof Element ? event.currentTarget : null
    if (!liveMode) setLiveFrom(button?.getBoundingClientRect() ?? null)
    setLive(true); setLiveReveal(n => n + 1)
  }
  // Phone (or no workspace): "Watch" on an agent's browser card opens the browser full screen.
  const [browserSheet, setBrowserSheet] = useState(false)
  // The ⌘K command menu, or the ⌘/ shortcuts sheet (any screen).
  const [menu, setMenu] = useState<'commands' | 'shortcuts' | null>(null)
  const [undoHistory, setUndoHistory] = useState(false)
  const undoNext = useUndoNext()
  // Home-screen shortcuts open /chat/?go=attention|new|usage (manifest.webmanifest).
  const [go, setGo] = useState(() => new URL(location.href).searchParams.get('go'))
  // The Agents page (Active and Unread tabs). Tether's summary notification opens it with /chat/?go=agents.
  // 'message' opens it on the "Message sessions" box (sidebar button, command menu).
  const [agentsPage, setAgentsPage] = useState<false | 'list' | 'message'>(false)
  const [factory, setFactory] = useState(() => isFactoryHash(location.hash))
  const closingFactory = useRef(false)
  const closingFactoryTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const closeFactory = useCallback(() => {
    closingFactory.current = true
    if (closingFactoryTimer.current) clearTimeout(closingFactoryTimer.current)
    clearFactoryHash()
    setFactory(false)
    closingFactoryTimer.current = setTimeout(() => { closingFactory.current = false }, 250)
  }, [])
  useEffect(() => () => { if (closingFactoryTimer.current) clearTimeout(closingFactoryTimer.current) }, [])
  useEffect(() => onFactoryHashChange(() => {
    if (closingFactory.current) { clearFactoryHash(); return }
    setDrawer(false)
    setFactory(true)
  }), [])
  const [cleanup, setCleanup] = useState(false)  // the clean-up sheet, from its weekly notification (/chat/?go=cleanup)
  // The work page (WorkBoard.tsx): the sidebar, the command menu and /chat/?go=board open it.
  const [workSheet, setWorkSheet] = useState<false | WorkView>(false)
  // ⌘K opens the board on a search, with one item's drawer open.
  const [workFind, setWorkFind] = useState<{ query: string; item?: string } | undefined>()
  const markRead = useCallback((ids: string[]) => {
    const now = Date.now() / 1000
    update(current => ({ seen: { ...current.seen, ...Object.fromEntries(ids.map(id => [id, now])) } }))
  }, [update])
  // A layout with its own colours also sets light or dark to match them (layouts.ts).
  const [wide, setWide] = useState(() => typeof matchMedia === 'function' && matchMedia(WORKSPACE_QUERY).matches)
  const [tabletWidth, setTabletWidth] = useState(() => matchMedia(TABLET_WIDTH).matches)
  const [tabletNarrow, setTabletNarrow] = useState(() => matchMedia(TABLET_NARROW).matches)
  const tablet = !wide && (tabletWidth || tabletNarrow)
  const tabletSessionsOverlay = tablet && !tabletWidth
  const compactChrome = tablet || wide
  const [tabletPanel, setTabletPanel] = useState(() => {
    try { return localStorage.getItem(TABLET_PANEL_KEY) !== 'closed' } catch { return true }
  })
  const setTabletPanelOpen = (open: boolean) => {
    setTabletPanel(open)
    try { localStorage.setItem(TABLET_PANEL_KEY, open ? 'open' : 'closed') } catch { /* storage blocked */ }
  }
  const look = prefs.look ?? DEFAULT_LOOK
  const lookShown = lookLayout(look)
  const lookKeep = !wide && lookShown.phone === 'keep'
  const deviceLook = lookKeep ? (prefs.myLook ?? DEFAULT_LOOK) : look
  const lookTheme = JSON.stringify(lookKeep ? null : lookShown.theme)
  const themeShown = !lookKeep && lookShown.theme ? themeMode(lookShown.theme) : prefs.theme
  useEffect(() => {
    const root = document.documentElement
    if (themeShown === 'system') delete root.dataset.theme; else root.dataset.theme = themeShown
    root.dataset.textSize = prefs.textSize
  }, [themeShown, prefs.textSize])
  useLayoutEffect(() => { applyScheme(prefs.scheme); applyLayoutTheme(JSON.parse(lookTheme)) }, [prefs.scheme, lookTheme])
  // Synced drafts belong to one conversation. Tombstones also sync when a draft is sent or restored.
  const reload = reloadPage
  const setDraft = (key: string, edit: DraftEdit) => update(current => ({ drafts: editDraft(current.drafts, key, edit) }))
  const recoverDraft = useCallback((key: string, previous: string) => update(current => ({ drafts: restoreDraft(current.drafts, key, previous) })), [update])
  // An installed app on Android resumes instead of reloading. When it comes back to the front, check for a newer build.
  const [updated, setUpdated] = useState(false)
  const [updateDismissed, setUpdateDismissed] = useState(false)
  const [updateVersion, setUpdateVersion] = useState('')
  const [updateRelease, setUpdateRelease] = useState<ReleaseEntry | null>(null)
  const [updateItems, setUpdateItems] = useState<UpdateItem[] | null>(null)
  const [updateReleaseLoading, setUpdateReleaseLoading] = useState(false)
  const [releaseNotesOpen, setReleaseNotesOpen] = useState(false)
  const latestAssetRef = useRef<string | null>(null)
  const bootVersionRef = useRef<string | null>(null)
  useEffect(() => {
    void request<{ current?: string }>('update').then(info => {
      if (info?.current && !bootVersionRef.current) bootVersionRef.current = bareVersion(info.current)
    }, () => {})
  }, [])
  const loadUpdateRelease = useCallback(() => {
    setUpdateReleaseLoading(true)
    void Promise.all([
      request<{ current?: string; latest?: string | null; url?: string; notes?: string }>('update').catch(() => null),
      fetchReleaseNotes(),
      fetchUpdates(),
    ]).then(([info, manifest, changes]) => {
      setUpdateItems(newUpdates(changes))
      const serverVersion = bareVersion(info?.current)
      const changedVersion = Boolean(serverVersion && bootVersionRef.current && serverVersion !== bootVersionRef.current)
      const matched = serverVersion ? findRelease(manifest, serverVersion) : null
      setUpdateVersion(changedVersion ? displayVersion(serverVersion) : '')
      if (matched) {
        setUpdateRelease(matched)
      } else if (serverVersion) {
        const fallbackUrl = info?.latest && bareVersion(info.latest) === serverVersion ? info.url : `https://github.com/incmak/tether/releases/tag/v${serverVersion}`
        const fallbackNotes = info?.latest && bareVersion(info.latest) === serverVersion ? (info.notes ?? '') : ''
        setUpdateRelease(parseReleaseMarkdown(serverVersion, fallbackNotes, fallbackUrl))
      } else {
        setUpdateRelease(null)
      }
      setUpdateReleaseLoading(false)
    })
  }, [])
  useEffect(() => {
    const current = document.querySelector<HTMLScriptElement>('script[type="module"][src*="/assets/"]')?.getAttribute('src')
    if (!current) return
    const check = () => {
      if (document.visibilityState !== 'visible') return
      fetch('/chat/', { cache: 'no-store' }).then(response => response.text()).then(html => {
        const latest = /src="([^"]*\/assets\/index-[^"]+\.js)"/.exec(html)?.[1]
        if (latest && latest !== current) {
          if (latestAssetRef.current !== latest) {
            latestAssetRef.current = latest
            setUpdateDismissed(false)
            loadUpdateRelease()
          }
          setUpdated(true)
        }
      }, () => {})
    }
    document.addEventListener('visibilitychange', check)
    const timer = setInterval(check, 300000)
    return () => { document.removeEventListener('visibilitychange', check); clearInterval(timer) }
  }, [loadUpdateRelease])
  // A sleeping tab shows as its agent, asleep (sleep.ts).
  const panes = useMemo(() => (data?.sessions ?? []).map(asShown), [data])
  const paneThreads = useMemo(() => new Map(panes.map(item => [item.id, item.thread ?? null])), [panes])
  const paneThreadsRef = useRef(paneThreads)
  useEffect(() => { paneThreadsRef.current = paneThreads }, [paneThreads])
  const tabPick = useMemo(() => keepLive(tabPickState, paneThreads), [tabPickState, paneThreads])
  const clearPick = useCallback(() => { setTabPick(NO_SELECTION); setChoosing(false) }, [])
  const sessions = useMemo(() => {
    const selectedTask = panes.find(item => item.id === prefs.selected)?.task ?? prefs.selected
    const hidden = new Set(panes.filter(item => item.id !== prefs.selected && item.id !== selectedTask && isTabArchived(item, prefs.archivedTabs)).map(item => item.id))
    return groupSessions(panes, item => hidden.has(item.id) || (!!item.task && hidden.has(item.task)))
      .map(item => ({ ...item, panes: orderPanes(item.panes, prefs.paneOrder[item.id]), groups: data?.groups?.[item.id], unstackedAt: data?.unstacked_at?.[item.id] }))
  }, [panes, data?.groups, data?.unstacked_at, prefs.archivedTabs, prefs.selected, prefs.paneOrder])
  const waitsOn = useMemo(() => waitingIndex(panes), [panes])  // what each tab waits on, for the sidebar and Home (B1244)
  const archivedTabs = useMemo(() => groupSessions(panes).flatMap(session => session.panes.filter(item => isTabArchived(item, prefs.archivedTabs) && item.id !== prefs.selected)), [panes, prefs.archivedTabs, prefs.selected])
  const livePins = useMemo(() => prefs.sidePins.flatMap(pin => { const pane = panes.find(item => item.id === pin.pane && item.agent !== 'shell'); return pane ? [{ pin, pane }] : [] }), [prefs.sidePins, panes])
  const pinKeys = useRef<(dir: 1 | -1) => boolean>(() => false)
  const groupKeys = useRef<(dir: 1 | -1) => boolean>(() => false)
  const previousSelection = useRef<SelectionSnapshot>({ sessions: [] })
  const orderedSessions = useMemo(() => sortByPrefs(sessions, prefs.order), [sessions, prefs.order])
  // eslint-disable-next-line react-hooks/refs -- selectPane needs the previous render's selection to move a closed tab's focus to a neighbour; the layout effect below stores it after commit.
  const pane = selectPane(orderedSessions, prefs.selected, previousSelection.current, data?.default_thread, prefs.lastPane)
  useActivityPing(api, prefs.activity)
  useUsageLog(prefs.uiUsage)
  useLayoutEffect(() => {
    if (!data) return
    const previous = previousSelection.current
    previousSelection.current = { sessions: orderedSessions, selected: pane?.id }
    // Persist a close fallback once. A pending new-tab selection must wait for its refresh.
    const wanted = prefs.selected ?? previous.selected
    if (previous.selected !== wanted || !previous.sessions.some(session => session.panes.some(item => item.id === wanted)) || panes.some(item => item.id === wanted)) return
    update(current => current.selected !== prefs.selected ? {} : {
      selected: pane?.id ?? null,
      ...(pane && { lastPane: { ...current.lastPane, [pane.tmux_session]: pane.id } }),
    })
  }, [data, orderedSessions, pane, panes, prefs.selected, update])
  // Desktop workspace: on only at desktop width with a mouse or trackpad. The phone keeps one pane.
  useEffect(() => {
    const query = matchMedia(WORKSPACE_QUERY), tabletQuery = matchMedia(TABLET_WIDTH), narrowQuery = matchMedia(TABLET_NARROW)
    let lastWidth = viewportWidth()
    const change = () => {
      const width = viewportWidth()
      setWide(query.matches)
      setTabletWidth(tabletQuery.matches)
      // The software keyboard can shrink the same tablet viewport. A rotation can change its width.
      if (narrowQuery.matches || width !== lastWidth || !document.documentElement.hasAttribute('data-keyboard')) {
        setTabletNarrow(narrowQuery.matches)
      }
      lastWidth = width
    }
    const queries = [query, tabletQuery, narrowQuery]
    for (const media of queries) media.addEventListener('change', change)
    window.addEventListener('resize', change)
    const keyboard = new MutationObserver(change)
    keyboard.observe(document.documentElement, { attributeFilter: ['data-keyboard'] })
    return () => {
      for (const media of queries) media.removeEventListener('change', change)
      window.removeEventListener('resize', change)
      keyboard.disconnect()
    }
  }, [])
  const [zoomed, setZoomed] = useState(false)
  // Desktop rail: Chats and Terminals are the workspace (chat or terminal view of the focused slot); Files is the explorer.
  // A device with no chosen pane starts on Home, unless a link names a pane or a place.
  const [destination, setScreen] = useState<Screen | WorkspaceDestination>(() => prefs.selected || new URL(location.href).searchParams.has('session') || new URL(location.href).searchParams.get('go') === 'attention' ? 'chats' : 'home')
  const requestMode = typeof destination === 'string' ? null : destination
  const route = typeof destination === 'string' ? destination : destination.screen
  const workspaceRoute = isWorkspaceScreen(route)
  const shellRef = useRef<HTMLElement>(null)
  const appliedMode = useRef<WorkspaceDestination | null>(null)
  const [workspace, setWorkspace] = useState<{ pane?: string; mode?: WorkspaceScreen; chats: string[] }>({ chats: [] })
  const focusedMode = workspace.pane === pane?.id ? workspace.mode : undefined
  const screen = workspaceRoute ? focusedMode ?? route : route
  const documentVisible = useSyncExternalStore(subscribeVisibility, foreground)
  // The overlay starts closed and does not change the saved panel state for a wider tablet.
  const tabletCover = tablet && (tabletSessionsOverlay || screen === 'files' || screen === 'share')
  // A narrow overlay belongs to the chat it covers. A selection change dismisses it through any entry point.
  const overlayPlace = { screen, pane: tabletSessionsOverlay ? pane?.id : undefined }
  const [tabletOverlay, setTabletOverlay] = useState<typeof overlayPlace | null>(null)
  const overlayHere = tabletOverlay?.screen === screen && tabletOverlay.pane === overlayPlace.pane
  if (tabletOverlay && (!tabletCover || !overlayHere)) setTabletOverlay(null)
  const tabletPanelShown = tabletCover ? overlayHere : tabletPanel
  const hideTabletOverlay = useCallback(() => {
    setTabletOverlay(null)
    document.querySelector<HTMLElement>('.tablet-shell [aria-controls="tablet-sessions"]')?.focus({ preventScroll: true })
  }, [])
  const tabletOverlayShown = tabletSessionsOverlay && tabletPanelShown
  useBackStep(tabletOverlayShown, hideTabletOverlay)
  useLayoutEffect(() => {
    if (tabletOverlayShown) shellRef.current?.querySelector<HTMLElement>('#tablet-sessions .side-modes button[aria-pressed="true"]')?.focus({ preventScroll: true })
  }, [tabletOverlayShown])
  useEffect(() => {
    if (!tabletOverlayShown) return
    const close = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || document.querySelector('dialog[open]')) return
      event.preventDefault()
      hideTabletOverlay()
    }
    window.addEventListener('keydown', close)
    return () => window.removeEventListener('keydown', close)
  }, [tabletOverlayShown, hideTabletOverlay])
  const toggleTabletPanel = () => {
    if (tabletSessionsOverlay && tabletPanelShown) hideTabletOverlay()
    else if (tabletCover) setTabletOverlay(tabletPanelShown ? null : overlayPlace)
    else setTabletPanelOpen(!tabletPanel)
  }
  const showSessions = () => {
    if (!tablet) { setDrawer(true); return }
    flushSync(() => { if (tabletCover) setTabletOverlay(overlayPlace); else setTabletPanelOpen(true) })
    document.querySelector<HTMLInputElement>('#tablet-sessions .sidebar-search input')?.focus()
  }
  // Home takes over when you pick it, and when there is no pane to show. Nothing is on screen behind it, so no pane counts as open.
  // Phone: Terminals with no pane is its own screen, with an empty state. The tab is always enabled (Apple HIG, tab bars).
  const noTerminal = !wide && !pane && screen === 'terminals'
  const home = screen === 'home' || (!pane && screen !== 'files' && screen !== 'share' && !noTerminal)
  const openId = workspaceRoute && !home ? pane?.id : undefined
  const exposedIds = workspaceRoute && !home && !unauthorized ? workspace.chats : []
  const readingId = documentVisible && openId && exposedIds.includes(openId) ? openId : undefined
  const revealWorkspace = useCallback(() => setScreen('chats'), [])
  const [filesTarget, setFilesTarget] = useState<FilesTarget | null>(null)
  // The same for the File manager panel beside a chat.
  const [panelTarget, setPanelTarget] = useState<FilesTarget | null>(null)
  const files = wide && screen === 'files'
  const phoneFiles = !wide && screen === 'files'
  const share = screen === 'share'
  const [shareOpened, setShareOpened] = useState(share)
  if (share && !shareOpened) setShareOpened(true)
  const chooseScreen = useCallback((next: Screen) => {
    setScreen(screenDestination(next))
  }, [])
  const screenKeys = useRef<{ files: boolean; home: boolean; choose: (next: Screen) => void; toggleSidebar: () => void } | null>(null)
  // Once the first sessions list is in, fetch the Files and Share chunks in idle time (B26). Once per page load.
  const loaded = !!data
  const prefetched = useRef(false)
  useEffect(() => { if (loaded && !prefetched.current) { prefetched.current = true; prefetchPanels(wide) } }, [loaded, wide])
  useEffect(() => {
    const open = (event: Event) => { const { path, select } = (event as CustomEvent<Partial<FilesTarget>>).detail ?? {}; if (!path) return
      // An open File manager panel takes it, so the chat stays in view.
      if (document.querySelector('.panel-column .explorer')?.getClientRects().length) { setPanelTarget({ path, select }); return }
      setFilesTarget({ path, select }); setScreen('files') }
    window.addEventListener('tether:open-files', open)
    return () => window.removeEventListener('tether:open-files', open)
  }, [])
  // Session details → a linked backlog item: the backlog page, searched for its ID.
  useEffect(() => {
    const open = (event: Event) => { const query = (event as CustomEvent<{ query?: string }>).detail?.query; setBacklog({ mode: 'page', query }) }
    window.addEventListener('tether:open-backlog', open)
    return () => window.removeEventListener('tether:open-backlog', open)
  }, [])
  const live = useMemo(() => new Set(sessions.flatMap(session => session.panes.map(item => item.id))), [sessions])
  const owner = pane ? sessions.find(item => item.id === pane.tmux_session) : undefined
  const [marks, loadMarks] = useProjectMarks(api, panes.length > 0)
  useLayoutEffect(() => { marksRef.current = marks })
  // Files → "Pin to project": the open chat's session gets the file.
  const pinTarget = owner ? { label: `Pin to ${owner.name} project`, run: (path: string) => setProject({ session: owner.id, pin: path }) } : undefined
  // Each tmux session keeps its own layout. Selecting a pane that the current layout shows only moves focus;
  // selecting any other pane opens its own session's layout, so other sessions never land in this split.
  const deskKey = deskKeyFor(prefs.layout, pane?.id, owner?.id, sessions.map(item => item.id))
  const desk = deskFor(prefs.layout, deskKey)
  // Slots show only the layout session's panes, plus panes of other sessions the user placed (desk.guests).
  const deskSession = sessions.find(item => item.id === deskKey) ?? owner
  const sameSession = deskSession ? deskSession.panes.map(item => item.id).filter(id => id !== pane?.id) : []
  const deskView = data && pane ? resolveSlots(desk, pane.id, live, sameSession) : null
  const view = wide ? deskView : null
  const savedLayouts = useSavedLayouts(api, !!view)
  const shownPaneId = openId
  const desked = !!view
  const tabPickControls = useMemo<TabPickControls>(() => ({
    picked: new Set(tabPick.ids), choosing,
    onPick: (id, mode, order, open) => setTabPick(current => choose(current, paneThreadsRef.current, id, mode, order, open)),
    onCloseTab: (id, at) => { setDrawer(false); setMenuAt(desked || tablet ? at : undefined); setPaneClose('close'); setPaneActions(id) },
  }), [tabPick.ids, choosing, desked, tablet])
  const deskSlotPanes = deskView ? deskView.slots.map(id => panes.find(item => item.id === id)).filter((item): item is Pane => !!item) : []
  const slotPanes = view ? deskSlotPanes : []
  const multi = slotPanes.length > 1
  const slotKey = view ? `${view.slots.join(',')}|${view.focus}` : ''
  // Each Chat owns its terminal toggle. Read the committed workspace for the rail, history and seen state.
  useLayoutEffect(() => {
    const shell = shellRef.current
    const host = shell?.querySelector(':scope > :is(.workspace, .pane-host)')
    if (!shell || !host || !workspaceRoute || home) return
    const sync = () => {
      const toggle = focusedToggle(shell)
      const panel = toggle?.closest<HTMLElement>('.chat-panel')
      const id = panel?.dataset.pane
      const mode = toggle ? (toggle.getAttribute('aria-pressed') === 'true' ? 'terminals' : 'chats') : undefined
      if (requestMode && appliedMode.current !== requestMode && toggle && targetsPane(requestMode, id)) {
        if (mode !== requestMode.screen) {
          toggle.click()
          return
        }
        appliedMode.current = requestMode
        if (requestMode.focus && panel) {
          panel.tabIndex = -1
          panel.focus({ preventScroll: true })
        }
      }
      const chats = visibleChatIds(shell)
      setWorkspace(current => current.pane === id && current.mode === mode && current.chats.join() === chats.join() ? current : { pane: id, mode, chats })
    }
    // Mounted panels can change mode. Added and removed panels can use any workspace wrapper.
    const observer = new MutationObserver(records => {
      const affected = records.some(({ type, target, addedNodes, removedNodes }) => {
        if (target instanceof Element &&
          target.matches(`.terminal-toggle, .slots, .pane-host-slots, .panel-column, .panel-stack, ${chatPanelSelector}`)) return true
        return type === 'childList' && [...addedNodes, ...removedNodes].some(includesChatPanel)
      })
      if (affected) sync()
    })
    observer.observe(host, { subtree: true, childList: true, attributes: true, attributeFilter: ['aria-pressed', 'class'] })
    sync()
    return () => observer.disconnect()
  }, [workspaceRoute, home, requestMode, pane?.id, slotKey, zoomed, unauthorized])
  const panesRef = useRef(panes)
  useLayoutEffect(() => { panesRef.current = panes })
  // Back or Forward onto a browser entry. On the desktop it brings back the session layout the entry showed (B1207).
  const restoreLayout = useRef<((place: NavPlace) => boolean) | null>(null)
  useEffect(() => {
    setPlaceHandler(place => {
      const id = panesRef.current.find(item => item.id === place.pane)?.id
      if (!restoreLayout.current?.(place) && id) update(() => ({ selected: id }))
      setScreen(screenDestination(place.screen, id))
    })
    return () => setPlaceHandler(null)
  }, [update])
  const [reviewing, setReviewing] = useState(false)
  // Forward opens a view again after Back closed it. The names come from the views' useModal calls.
  useEffect(() => {
    setViewOpener(view => {
      setDrawer(false)
      if (view === 'backlog:page' || view === 'backlog:sheet') setBacklog({ mode: view === 'backlog:page' ? 'page' : 'sheet' })
      else if (view === 'work:board' || view === 'work:needs') setWorkSheet(view === 'work:board' ? 'board' : 'needs')
      else if (view === 'settings') setSettings(true)
      else if (view === 'agents') setAgentsPage('list')
      else if (view === 'friday') setFridayPage(true)
      else if (view === 'factory') setFactory(true)
      else if (view === 'lessons') setReviewing(true)
      else if (view === 'cleanup') setCleanup(true)
      else if (view === 'reminders') setRemindersOpen(true)
      else return false
      return true
    })
    return () => setViewOpener(null)
  }, [])
  // The extension's "Open Tether search" key (#search) opens search like ⌥Space; /chat/?go=search does too.
  useEffect(() => { setSearchOpener(() => setGo('search')); return () => setSearchOpener(null) }, [])
  // Mouse buttons 4 and 5 go Back and Forward inside Tether. Stop the browser's own step, so it cannot leave the app.
  useEffect(() => {
    const mouse = (event: MouseEvent) => {
      if (event.button !== 3 && event.button !== 4) return
      event.preventDefault()
      if (event.type === 'mouseup') { if (event.button === 3) goBack(); else goForward() }
    }
    window.addEventListener('mousedown', mouse)
    window.addEventListener('mouseup', mouse)
    return () => { window.removeEventListener('mousedown', mouse); window.removeEventListener('mouseup', mouse) }
  }, [])
  const navAvailable = useNavAvailability()
  const historyScreen = workspaceRoute && pane && !focusedMode ? undefined : screen
  const previousPlace = useRef<{ pane?: string; screen: Screen; slots: string[] }>({ screen, slots: [] })
  // Desktop history (paneHistory.ts): each window's own steps and the layout steps, kept for this browser tab.
  const shownSnap: Snap | null = view && pane ? {
    desk: deskKey, selected: pane.id, count: view.slots.length as DesktopLayout['count'], stack: !!desk.stack && view.slots.length === 2, panes: view.slots, focus: view.focus,
    guests: desk.guests?.filter(id => view.slots.includes(id)), cols: desk.cols, row: desk.row, panels: desk.panels,
  } : null
  const shownKey = shownSnap ? JSON.stringify(shownSnap) : ''
  const seenLayout = useRef(prefs.layout)
  useEffect(() => {
    // Only the focused pane's mode request can delay recording its history.
    if (!historyScreen || (requestMode && requestMode !== appliedMode.current && targetsPane(requestMode, pane?.id))) return
    const snap: Snap | null = shownKey ? JSON.parse(shownKey) : null
    const synced = seenLayout.current !== prefs.layout && layoutFromSync(prefs.layout)
    seenLayout.current = prefs.layout
    const write = workspaceHistory.observe(snap ? { desk: snap.desk, screen: historyScreen, snap } : null, synced)
    const last = previousPlace.current
    // Off the desktop workspace: a focus move between two windows that show is not an entry.
    const focusOnly = last.screen === historyScreen && last.pane !== pane?.id && !!last.pane && !!pane?.id && last.slots.includes(last.pane) && last.slots.includes(pane.id)
    setPlace({ pane: pane?.id, screen: historyScreen, snap: snap ?? undefined }, write ?? { push: !focusOnly }, write?.at)
  }, [pane, historyScreen, requestMode, shownKey, prefs.layout])
  useEffect(() => { if (historyScreen) previousPlace.current = { pane: pane?.id, screen: historyScreen, slots: view?.slots ?? [] } })
  // Show a stored layout (Back or Forward, or a saved layout). Closed tabs drop out; with none open, nothing changes.
  const showSnap = useRef<((snap: Snap) => Snap | null) | null>(null)
  useLayoutEffect(() => {
    const isLive = (id: string) => live.has(id)
    const show = (snap: Snap) => {
      const shown = fitSnap(snap, isLive, id => panesRef.current.find(item => item.id === id)?.tmux_session)
      if (!shown) return null
      setZoomed(false)
      update(current => {
        const stored = deskFor(current.layout, shown.desk)
        return { selected: shown.selected, layout: withDesk(current.layout, shown.desk, { ...stored, count: shown.count, stack: shown.stack, panes: storeSlots(stored.panes, shown.panes),
          focus: shown.focus, guests: shown.guests, cols: shown.cols ?? stored.cols, row: shown.row ?? stored.row, panels: shown.panels }) }
      })
      return shown
    }
    workspaceHistory.connect({ show, live: isLive })
    showSnap.current = show
    restoreLayout.current = place => !!place.snap && workspaceHistory.restore(place.snap as Snap, place.screen)
  })
  // The in-app Back and Forward (buttons, keys, mouse) first take the focused window's own steps (backNav drain).
  useEffect(() => {
    setLocalNav(workspaceHistory.nav)
    return () => setLocalNav(null)
  }, [])
  // Desktop "Needs you" list (Inbox.tsx). Its show/hide switch is the shared layout.desktop.inbox pref.
  const desktop = !!view
  const agentBrowser = useAgentBrowser(api)
  const asks = useMemo(() => browserAsks(agentBrowser), [agentBrowser])
  // Ages belong to their views. Only snoozed asks can change shell decisions on a clock.
  const trackSnoozes = prefs.attention && panes.some(item => !!item.ask?.snoozed_until)
  const now = useNow(trackSnoozes)
  // Captain: one marked chat tab for each project (captain_tab.py), with the page of its helpers over the chat.
  const [captainAt, setCaptainAt] = useState<{ project: string; all: boolean; job: number | null }>({ project: '', all: false, job: null })
  const captain = useCaptain(api, !!pane?.captain && documentVisible)
  const [captainGo, setCaptainGo] = useState(false)
  const captainOpening = useRef('')
  const captainProject = useRef((id: string) => id)
  /** Opens the project's Captain, or only sends it a text. Tether starts the tab when the project has none. */
  const askCaptain = async (project: string, text?: string) => {
    if (captainOpening.current) throw new Error('Captain is starting. Try again in a moment.')
    captainOpening.current = project
    try {
      const open = panes.find(item => item.captain === project && item.agent !== 'shell')
      const near = panes.find(item => marksRef.current[item.tmux_session]?.project === project) ?? pane
      const made = open ? { pane: open.id, thread: open.thread, new: false }
        : await api<{ pane: string; thread: string | null; new: boolean }>('captain-tab', { project, ...(text ? { text } : {}), ...(near ? { near: near.id } : {}) }, undefined, undefined, TAB_START_TIMEOUT)
      if (text && !made.new) {
        if (open?.sleeping && (await wakeTab(api, open)).state !== 'awake') throw new Error('Captain is still waking up. Send it again in a moment.')
        await postMessage(api, { session: made.pane, thread: made.thread, message: text })
      }
      return made
    } finally { captainOpening.current = '' }
  }
  const captainOn = !!captain.state?.on
  const sendCaptain = useRef<(from: Pane, text: string) => Promise<void>>(async () => {})
  useEffect(() => { sendCaptain.current = async (from, text) => {
    const project = captainProject.current(marksRef.current[from.tmux_session]?.project ?? '')
    if (!captain.state?.projects[project]?.on) throw new Error('Captain is off for this project. Switch it on in Settings › Captain.')
    await askCaptain(project, `${text}\n\n(Sent from the tab “${chatTitle(from)}”, which works in ${from.dir}.)`)
    setNotice('Sent to Captain. It works in the background.')
  } })
  const toCaptain = useMemo(() => captainOn ? (from: Pane, text: string) => sendCaptain.current(from, text) : null, [captainOn])
  // The project switcher: every list below shows the chosen project only. Writes and lookups keep the full lists.
  const work = useWork(api)
  // The jobs of the projects whose Captain is on.
  const captainRows = useMemo(() => captain.state?.on ? captain.state.jobs.filter(job => captain.state?.projects[job.project]?.on) : [], [captain.state])
  const projectAsks = useMemo(() => ({
    panes: [...asks.map(ask => ask.pane), ...workDecisions(work.data).map(item => item.ask?.pane)].filter(id => id != null),
    captain: captainRows.filter(job => job.state === 'you').map(job => job.project),
  }), [asks, work.data, captainRows])
  const projectScope = useProjectScope({ sessions, marks, pane, prefs, update, now, asks: projectAsks })
  const { scope: scopeId, sessions: scopedSessions } = projectScope
  const captainOf = (id: string) => {
    const has = (item: string) => !!captain.state?.projects[item]?.on, root = projectScope.root(id)
    // A chosen project without Captain opens the first of its parts that has one.
    return has(id) ? id : has(root) ? root : projectScope.all.find(row => row.id === id)?.parts.find(part => has(part.id))?.id ?? root
  }
  useEffect(() => { captainProject.current = captainOf })
  /** The project whose Captain the sidebar shows: of the chosen project, else of the open tab, else the first that is on. */
  const captainHere = (() => {
    const on = (id?: string) => id && captain.state?.projects[id]?.on ? id : undefined
    if (projectScope.id) return on(captainOf(projectScope.id))
    return pane?.captain ?? on(captainOf(marks[pane?.tmux_session ?? '']?.project ?? '')) ?? Object.keys(captain.state?.projects ?? {}).find(on)
  })()
  const scopedPanes = useMemo(() => scopeId ? panes.filter(item => scopeId.has(item.tmux_session)) : panes, [scopeId, panes])
  const scopedAsks = useMemo(() => scopeId ? asks.filter(ask => scopedPanes.some(item => item.id === ask.pane)) : asks, [scopeId, asks, scopedPanes])
  const inbox = useMemo(() => desktop ? inboxItems(scopedPanes, prefs.seen, readingId, scopedAsks) : [], [desktop, scopedPanes, prefs.seen, readingId, scopedAsks])
  // The work board: items whose agent asked Mak something show first in Home and in the Needs you panel.
  // A question without a live tab has no project, so it always shows.
  const scopedBoard = useMemo(() => {
    if (!work.data || !scopeId) return work.data
    const elsewhere = new Set(panes.filter(item => !scopeId.has(item.tmux_session)).map(item => item.id))
    return { ...work.data, items: work.data.items.filter(item => !item.ask || !elsewhere.has(item.ask.pane)) }
  }, [work.data, scopeId, panes])
  const decisionCount = workDecisions(scopedBoard).length
  const decisionAnswers = useDecisionAnswers(api, work.refresh)
  const openWork = (view: WorkView) => { setDrawer(false); setWorkSheet(view) }
  const menuWork = useMemo(() => ({ board: work.data, error: work.error, open: (query: string, item?: string) => { setDrawer(false); setWorkFind({ query, item }); setWorkSheet('board') } }), [work.data, work.error])
  const decisionsGroup = (compact?: boolean) => <DecisionsGroup board={scopedBoard} error={work.error} panes={panes} answers={decisionAnswers} compact={compact} onRefresh={work.refresh} onOpen={openPane} onShow={item => menuWork.open('', item.id)} onBoard={() => openWork('board')} />
  const workMarks = useMemo(() => itemsByPane(work.data), [work.data])
  const workLinks = work.data && (work.data.projects.length > 0 || work.data.items.length > 0)
    ? { open: work.data.items.filter(item => item.stage !== 'done' && item.stage !== 'hold').length, asking: decisionCount, marks: workMarks, onOpen: () => openWork('board') } : undefined
  const groups = useMemo(() => homeGroups(scopedPanes, scopedSessions, prefs.seen, readingId, scopedAsks), [scopedPanes, scopedSessions, prefs.seen, readingId, scopedAsks])
  // Attention mode: the tabs whose ask waits on you (oldest first). The Home badge counts them with the open prompts.
  const [quietShown, setQuietShown] = useState<string[]>([])
  const { activeOnly, archived, attention, pinned, seen } = prefs
  const quietTabs = useMemo(() => {
    const tabs = new Map<string, ReturnType<typeof quietTabVisibility>>()
    if (!activeOnly) return tabs
    for (const session of sessions) {
      if (hasTabRows(session) && !pinned.includes(session.id) && !isArchived(session, archived)) {
        tabs.set(session.id, quietTabVisibility(session, { seen, attention }, openId, now, quietShown.includes(session.id)))
      }
    }
    return tabs
  }, [activeOnly, archived, attention, pinned, seen, sessions, openId, now, quietShown])
  const onToggleQuietTabs = (id: string) => setQuietShown(shown => shown.includes(id) ? shown.filter(other => other !== id) : [...shown, id])
  const visibleSidebarTab = useCallback((tab: Pane) => quietTabs.get(tab.tmux_session)?.visible(tab) ?? true, [quietTabs])
  const waitSort = { order: prefs.waitingOrder ?? 'oldest', onOrder: (waitingOrder: WaitOrder) => update(() => ({ waitingOrder })) }
  // Only the visible tabs count, like Catch up: an archived tab never opens the deck or gets a card.
  const visiblePanes = useMemo(() => scopedSessions.flatMap(item => item.panes), [scopedSessions])
  // An urgent ask opens the deck from any project.
  const waitingAll = useMemo(() => prefs.attention ? waitingAsks(sessions.flatMap(item => item.panes), now) : [], [prefs.attention, sessions, now])
  const waiting = useMemo(() => prefs.attention ? waitingAsks(visiblePanes, now) : [], [prefs.attention, visiblePanes, now])
  const later = useMemo(() => prefs.attention ? laterAsks(visiblePanes) : null, [prefs.attention, visiblePanes])
  const [deck, setDeck] = useUrgentDeck(waitingAll, prefs.attention, factory)
  // The deck also shows the tabs that wait by their state only, as cards that open the tab.
  // An urgent ask of another project opened the deck, so its card is there too.
  const deckCards = useMemo(() => prefs.attention ? [...deckItems(visiblePanes, now), ...waitingAll.filter(item => item.ask.urgent && !visiblePanes.includes(item.pane))]
    .sort((a, b) => a.ask.since - b.ask.since) : [], [prefs.attention, visiblePanes, waitingAll, now])
  // The lessons review joins Waiting on you as one quiet row; it never opens by itself.
  const { data: lessonsReview, error: reviewError, refresh: refreshReview } = useLessonsReview(api, prefs.attention)
  const review = lessonsReview?.due ? { label: reviewReason(lessonsReview), onOpen: () => { setDrawer(false); setReviewing(true) } } : undefined
  // Due reminders join Waiting on you as one row, like the lessons review.
  const reminderEntry = dueReminders.length
    ? { items: dueReminders, reference: reminderList.data?.now_local, onOpen: () => { setDrawer(false); setRemindersOpen(true) } }
    : undefined
  const waitingCount = new Set([...groups.needs.map(item => item.pane.id), ...waiting.map(item => item.pane.id)]).size
  const stacked = !!desk.stack && slotPanes.length === 2
  // Keep the stored slots in step with what shows, so focus moves and pane picks survive a reload.
  useEffect(() => {
    if (!slotKey) return
    const [ids, at] = slotKey.split('|')
    const visible = ids.split(','), focus = Number(at)
    update(current => {
      const stored = deskFor(current.layout, deskKey)
      const list = storeSlots(stored.panes, visible)
      // A guest that left the screen is no longer placed here.
      const guests = stored.guests?.filter(id => visible.includes(id))
      if (list.join() === stored.panes.join() && stored.focus === focus && (guests?.length ?? 0) === (stored.guests?.length ?? 0)) return {}
      return { layout: withDesk(current.layout, deskKey, { ...stored, panes: list, focus, guests }) }
    })
  }, [slotKey, deskKey, update])
  const setDesk = (patch: Partial<DesktopLayout>) => update(current => ({ layout: withDesk(current.layout, deskKey, { ...deskFor(current.layout, deskKey), ...patch }) }))
  useEffect(() => { screenKeys.current = wide ? { files: files || share, home, choose: chooseScreen, toggleSidebar: () => setDesk({ sidebar: !desk.sidebar }) } : null })
  // A layout that starts with the sidebar closed (Zed) closes it once, when you choose it. ⌘B shows it again.
  const lookId = lookKey(lookShown)
  const lookClosesSidebar = !!lookShown.grid.sessionsClosed
  const lastLook = useRef(lookId)
  useEffect(() => {
    if (lastLook.current === lookId) return
    lastLook.current = lookId
    if (lookClosesSidebar) update(current => ({ layout: withDesk(current.layout, deskKey, { ...deskFor(current.layout, deskKey), sidebar: false }) }))
  }, [lookId, lookClosesSidebar, deskKey, update])
  // The panel column beside the slots (PanelColumn.tsx), saved with this session's layout.
  const setPanels: SetPanels = change => update(current => { const stored = deskFor(current.layout, deskKey); return { layout: withDesk(current.layout, deskKey, { ...stored, ...withPanels(stored, change(stored)) }) } })
  // "Watch" in a chat's browser card (AgentBrowser.tsx): show the Browser panel, or the full-screen sheet without a workspace.
  const watchRef = useRef({ panel: false, open: false, sheet: false, setPanels })
  useLayoutEffect(() => { watchRef.current = { panel: !!view, open: hasPanel(panelCols(desk), 'browser'), sheet: browserSheet, setPanels } })
  const paneLabels = useMemo(() => panes.map(item => ({ id: item.id, label: browserPaneLabel(item) })), [panes])
  const dockBrowser = () => {
    const { open, setPanels: change } = watchRef.current
    if (!open) togglePanelKind(change, 'browser')
  }
  const browserInWindow = useBrowserWindow({
    pane: pane?.id ?? null, label: pane ? browserPaneLabel(pane) : '', labels: paneLabels, theme: themeShown, onDock: dockBrowser, onNotice: setNotice,
  })
  const openBrowserSheet = useCallback(() => {
    if (!focusBrowserWindow('app')) setBrowserSheet(true)
  }, [])
  useEffect(() => {
    const onWatch = (event: Event) => {
      const detail = (event as CustomEvent<BrowserWatch>).detail
      const { panel, open, sheet, setPanels: change } = watchRef.current
      if (detail && forwardBrowserWatch(detail, panel && open ? 'panel' : 'app')) return
      // A replay comes from the pop-out's return: the browser that shows now has not mounted its own Watch listener.
      if (detail?.tab && (detail.replay || (panel ? !open : !sheet))) {
        const browser = detail.browser ?? 'test'
        try { localStorage.setItem('tether-browser-which', browser) } catch { /* private mode */ }
        // The panel does not exist yet to receive the user's explicit Watch action.
        if (browser !== 'chrome') void api('browser/show', { tab: detail.tab, browser }).catch(error => setNotice(errorText(error)))
      }
      if (!panel) openBrowserSheet()
      else if (!open) togglePanelKind(change, 'browser')
    }
    window.addEventListener(WATCH_EVENT, onWatch)
    return () => window.removeEventListener(WATCH_EVENT, onWatch)
  }, [api, openBrowserSheet])
  useEffect(() => setPaneLabels(paneLabels), [paneLabels])
  const focusSlot = (index: number) => {
    const target = slotPanes[index]
    if (!view || !target) return
    setZoomed(false)
    update(current => {
      const stored = deskFor(current.layout, deskKey)
      return { selected: target.id, lastPane: { ...current.lastPane, [target.tmux_session]: target.id }, layout: withDesk(current.layout, deskKey, { ...stored, panes: storeSlots(stored.panes, view.slots), focus: index }) }
    })
  }
  const setCount = (count: DesktopLayout['count'], stack = false) => {
    if (!view || !pane) return
    setZoomed(false)
    update(current => {
      const stored = deskFor(current.layout, deskKey)
      const list = storeSlots([...sameSession, ...stored.panes], view.slots)
      const at = Math.max(0, list.indexOf(pane.id))
      if (at >= count) [list[at], list[count - 1]] = [list[count - 1], list[at]]
      return { layout: withDesk(current.layout, deskKey, { ...stored, count, stack, panes: list, focus: Math.min(at, count - 1) }) }
    })
  }
  const closeSlot = (index: number) => {
    if (!view || !pane || view.slots.length < 2) return
    setZoomed(false)
    const out = view.slots[index], rest = view.slots.filter(id => id !== out)
    const next = index === view.focus ? rest[Math.max(0, index - 1)] : pane.id
    update(current => {
      const stored = deskFor(current.layout, deskKey)
      // The closed pane is remembered right after the visible ones, so the next split brings it back.
      const list = [...rest, out, ...stored.panes.filter(id => !view.slots.includes(id))].slice(0, 4)
      return { selected: next, layout: withDesk(current.layout, deskKey, { ...stored, count: rest.length as DesktopLayout['count'], panes: list, focus: rest.indexOf(next) }) }
    })
  }
  const toggleZoom = () => { if (multi || zoomed) setZoomed(!zoomed) }
  /** The layout's guests after the user places pane `id` here: a pane of another session is remembered as placed on purpose. */
  const guestsWith = (stored: DesktopLayout, id: string) => {
    const from = panes.find(item => item.id === id)?.tmux_session
    return from && from !== deskKey && !stored.guests?.includes(id) ? [...(stored.guests ?? []), id] : stored.guests
  }
  // Manual picks: one pane into one slot, or every pane of a session across the slots.
  const showInSlot = (id: string, index: number) => {
    if (!view) return
    setZoomed(false)
    const list = placePane(view.slots, id, index)
    update(current => { const stored = deskFor(current.layout, deskKey); return { selected: id, layout: withDesk(current.layout, deskKey, { ...stored, panes: storeSlots(list, list), focus: index, guests: guestsWith(stored, id) }) } })
  }
  // A tab clicked in a slot's own tab strip (or a link inside that chat) opens in that slot. The plain openPane would
  // open the tab's own session layout, so a split that shows a tab of another session collapsed to one slot.
  // A tab that already shows in another slot gets the focus. A zoomed slot stays zoomed.
  const openInSlot = (target: Pane, index: number) => {
    if (!view || !live.has(target.id)) return openPane(target)
    const at = view.slots.indexOf(target.id)
    if (at >= 0) { setZoomed(false); return focusSlot(at) }
    const list = placePane(view.slots, target.id, index)
    update(current => { const stored = deskFor(current.layout, deskKey); return { selected: target.id, lastPane: { ...current.lastPane, [target.tmux_session]: target.id }, layout: withDesk(current.layout, deskKey, { ...stored, panes: storeSlots(stored.panes, list), focus: index, guests: guestsWith(stored, target.id) }) } })
  }
  // Open a saved layout. It records a layout step, so Back returns to the layout before it.
  const openSaved = (layout: SavedLayout) => {
    if (!view) return
    const { snap, missing } = resolveSaved(layout, panes)
    const shown = snap && showSnap.current?.(snap)
    if (!shown) { setNotice(`None of the tabs in “${layout.name}” is open.`); return }
    setScreen(screenDestination('chats', shown.selected, true))
    savedLayouts.run('opened', { id: layout.id }).catch(() => undefined)
    const total = layout.snap.panes.length
    const closed = missing.map(tab => tab.name || 'a tab')
    setNotice(!closed.length ? `Opened “${layout.name}”.`
      : `Opened “${layout.name}” with ${total - closed.length} of ${total} tabs. ${closed.length === 1 ? `${closed[0]} is` : `${closed.slice(0, -1).join(', ')} and ${closed[closed.length - 1]} are`} closed.`)
  }
  useEffect(() => { if (menu === 'commands' && view) void savedLayouts.load() }, [menu])  // eslint-disable-line react-hooks/exhaustive-deps
  const showSession = (target: Session, fromSearch = false) => {
    if (!view) {
      const tab = target.panes.find(item => item.id === prefs.lastPane[target.id]) ?? target.panes[0]
      if (tab) openPane(tab, 'chats', fromSearch)
      return
    }
    setZoomed(false)
    const ids = target.panes.slice(0, 4).map(item => item.id)
    const focus = Math.max(0, ids.indexOf(pane?.id ?? ''))
    update(current => ({ selected: ids[focus], layout: withDesk(current.layout, target.id, { ...deskFor(current.layout, target.id), count: ids.length as DesktopLayout['count'], stack: false, panes: ids, focus }) }))
    if (fromSearch) setScreen(screenDestination('chats', ids[focus], true))
  }
  const [picking, setPicking] = useState<number | null>(null)
  // Drag and drop: a sidebar pane into a slot (or beside it), a session across the slots, or one slot onto another.
  // A side that does not fit the layout shows the pane in the slot instead.
  const dropPane = (id: string, index: number, side: Side | null) => {
    if (!view || !live.has(id)) return
    const shape = side && splitSlot(view.slots, stacked, index, side, id)
    if (!shape) return showInSlot(id, index)
    setZoomed(false)
    update(current => { const stored = deskFor(current.layout, deskKey); return { selected: id, layout: withDesk(current.layout, deskKey, { ...stored, ...shape, focus: shape.panes.indexOf(id), guests: guestsWith(stored, id) }) } })
  }
  // A past chat dropped on a slot: it opens as a tab of the slot's session, then shows there once the list has it.
  const pendingDrop = useRef<{ id: string; index: number; side: Side | null } | null>(null)
  useEffect(() => {
    const waiting = pendingDrop.current
    if (waiting && live.has(waiting.id)) { pendingDrop.current = null; dropPane(waiting.id, waiting.index, waiting.side) }
  })
  const dropChat = (data: string, index: number, side: Side | null) => {
    let chat: { id: string; agent: ChatAgent }
    try { chat = JSON.parse(data) } catch { return }
    const beside = view?.slots[index] ?? pane?.id
    if (!beside) return
    setNotice('Opening the chat…')
    resumeChat(api, chat, { after: beside }).then(opened => { pendingDrop.current = { id: opened.id, index, side }; setNotice(''); void refresh() }, failure => setNotice(errorText(failure)))
  }
  // The "Show in this window" items of the actions menu: each one only when it fits the layout.
  const placeFor = (id: string, all?: Session): Place | undefined => {
    if (!view) return undefined
    const fits = (side: Side) => splitSlot(view.slots, stacked, view.focus, side, id) ? () => dropPane(id, view.focus, side) : undefined
    if (all && all.panes.length > 1) return { all: () => showSession(all) }
    return { here: view.slots[view.focus] === id ? undefined : () => showInSlot(id, view.focus), right: fits('right'), below: fits('bottom') }
  }
  const dropSession = (id: string) => { const target = sessions.find(item => item.id === id); if (target) showSession(target) }
  const swap = (from: number, to: number) => {
    if (!view || !pane) return
    const list = swapSlots(view.slots, from, to)
    update(current => ({ layout: withDesk(current.layout, deskKey, { ...deskFor(current.layout, deskKey), panes: storeSlots(list, list), focus: list.indexOf(pane.id) }) }))
  }
  // The global key handler reads the workspace through this ref, so it does not re-subscribe on each render.
  const workspaceKeys = useRef<{ count: number; focus: number; focusSlot: (index: number) => void; setCount: (count: DesktopLayout['count']) => void; closeSlot: (index: number) => void; toggleZoom: () => void; toggleSidebar: () => void; togglePanel: (kind: PanelKind) => void; sideChat: () => void; pane?: Pane } | null>(null)
  useEffect(() => {
    const open = (id: unknown) => {
      if (typeof id !== 'string' || !id) return
      update(() => ({ selected: id }))
      setScreen(screenDestination('chats', id))
      setDrawer(false)
      void refresh()
      const url = new URL(location.href)
      url.searchParams.delete('session')
      history.replaceState(history.state, '', url)
    }
    open(new URL(location.href).searchParams.get('session'))
    const message = (event: MessageEvent) => {
      if (event.data?.go) { if (event.data.go === 'reminders') focusReminder(event.data.reminder); setGo(String(event.data.go)) } else open(event.data?.session)
    }
    if ('serviceWorker' in navigator) navigator.serviceWorker.addEventListener('message', message)
    return () => { if ('serviceWorker' in navigator) navigator.serviceWorker.removeEventListener('message', message) }
  }, [update, refresh])
  useEffect(() => {
    // The attention link waits for the lesson review too: a digest can be about a due review alone.
    if (!go || (go === 'attention' && (!data || (lessonsReview === undefined && !reviewError)))) return
    const url = new URL(location.href)
    url.searchParams.delete('go')
    const reminder = url.searchParams.get('reminder')
    url.searchParams.delete('reminder')
    history.replaceState(history.state, '', url)
    // eslint-disable-next-line react-hooks/set-state-in-effect -- Consume the external navigation request after session data arrives and update history once.
    setGo(null)
    if (go === 'new') setNewSession({})
    else if (go === 'usage') setPlanSheet(true)
    else if (go === 'work') { setDrawer(false); setScreen('home') }
    else if (go === 'board') { setDrawer(false); setWorkSheet('board') }
    else if (go === 'factory') { setDrawer(false); setFactory(true) }
    else if (go === 'captain') setCaptainGo(true)
    else if (go === 'cleanup') { setDrawer(false); setCleanup(true) }
    else if (go === 'backlog') { setDrawer(false); setBacklog({ mode: 'page' }) }
    else if (go === 'reminders') { setDrawer(false); if (reminder) focusReminder(reminder); setRemindersOpen(true) }
    // A framed Tether's notification hint opens this server's own window here (SettingsControls.tsx).
    else if (go === 'notifications') { setDrawer(false); setSettings('notifications') }
    // A paid route paused at its daily limit (spend_guard.py): its push opens the limits, where Mak can raise one.
    else if (go === 'spend-limits') { setDrawer(false); setSettings('spend-limits') }
    // Like ⌥Space: inside another dialog (Settings), search does not open over it.
    else if (go === 'search') setMenu(current => document.querySelector('dialog[open]') ? current : 'commands')
    else if (go === 'agents') {
      setDrawer(false); setAgentsPage('list')
      void navigator.serviceWorker?.getRegistration('/chat/').then(async registration => (await registration?.getNotifications({ tag: 'tether-summary' }))?.forEach(item => item.close())).catch(() => {})
    }
    else if (go === 'attention') {
      const target = waiting[0]?.pane ?? panes.find(item => needsYou(item.state)) ?? panes.find(item => isDone(item, prefs.seen, readingId))
      if (target) { update(() => ({ selected: target.id })); setScreen(screenDestination('chats', target.id)) }
      else if (lessonsReview?.due) { setDrawer(false); setReviewing(true) }
      else setNotice('Nothing needs you right now.')
    }
  }, [go, data, panes, waiting, readingId, prefs.seen, update, lessonsReview, reviewError])
  // A reply counts as seen only while its chat is on screen in the foreground.
  const watched = panes.filter(item => exposedIds.includes(item.id))
    .map(item => `${item.id} ${item.finished ?? ''}`).join('|')
  useEffect(() => {
    if (!watched || !documentVisible || !foreground() || !shellRef.current) return
    const ids = new Set(visibleChatIds(shellRef.current))
    const seen = watched.split('|').map(item => item.split(' ')[0]).filter(id => ids.has(id))
    if (!seen.length) return
    markRead(seen)
    if (!('serviceWorker' in navigator)) return
    let current = true
    void navigator.serviceWorker.getRegistration('/chat/').then(async registration => {
      if (!registration || !current) return
      const results = await Promise.all(seen.map(async id => ({ id, notifications: await registration.getNotifications({ tag: 'session-' + id }) })))
      if (!current || !foreground() || !shellRef.current) return
      const visible = new Set(visibleChatIds(shellRef.current))
      for (const { id, notifications } of results) if (visible.has(id)) notifications.forEach(item => item.close())
    }).catch(() => {})
    return () => { current = false }
  }, [watched, documentVisible, markRead])
  // Restore default: Classic, flat, at once, with Undo for 10 seconds (lookTrial.ts).
  const restoreClassic = () => {
    if (lookKey(lookShown) === 'classic' && look.surface !== 'glass') return setNotice('Classic is already on.')
    startTrial(prefs.look ?? null, 'undo', 'Classic')
    update(() => ({ look: DEFAULT_LOOK }))
  }
  const revertLook = useCallback((previous: Look | null) => update(() => ({ look: previous ?? DEFAULT_LOOK })), [update])
  const lookKeys = useRef<{ maker: () => void; classic: () => void } | null>(null)
  useEffect(() => { lookKeys.current = { maker: () => { setDrawer(false); setSettings('layout-maker') }, classic: restoreClassic } })
  // Desktop keys: Ctrl/Cmd+K searches sessions, Alt+Up/Down opens the session above or below,
  // and typing with nothing focused goes to the message box.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const typing = (event.target as Element | null)?.closest('input, textarea, select, [contenteditable="true"], dialog')
      // Back and Forward: ⌘[ ⌘] on a Mac, Alt+← Alt+→ elsewhere. Not in a text field or the terminal: there the keys edit text.
      const nav = isNavKey(event)
      if (nav) {
        event.preventDefault()
        if (nav === 'back') goBack()
        else goForward()
        return
      }
      const rail = screenKeys.current
      // The workspace behind Home takes no keys. ⌘K then searches the sidebar.
      const slots = rail?.home ? null : workspaceKeys.current
      // ⌘1–4 (Ctrl off a Mac) pick Chats, Files, Terminals or Share. A browser tab may keep these keys; an installed app window gets them.
      const screenKey = /^Digit([1-4])$/.exec(event.code)
      if (rail && screenKey && (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && !document.querySelector('dialog[open]')) {
        event.preventDefault()
        rail.choose((['chats', 'files', 'terminals', 'share'] as const)[Number(screenKey[1]) - 1])
        return
      }
      // ⌥Space and ⌘K open search from anywhere, like Spotlight; the same key again closes it. ⌘Space stays with the Mac.
      // Inside another dialog (Settings) that dialog keeps ⌘K.
      const commandK = (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && event.key.toLowerCase() === 'k'
      if (commandK || (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && event.code === 'Space')) {
        event.preventDefault()
        setMenu(current => current === 'commands' ? null : document.querySelector('dialog[open]') ? current : 'commands')
        return
      }
      // ⌘/ opens or closes the keyboard shortcuts from any screen, also over another sheet: no sheet uses the key. ⌘? stays with the Mac Help menu.
      // Off a Mac, Ctrl+/ in the terminal stays there: it is undo (^_) in a shell.
      if ((event.ctrlKey || event.metaKey) && !event.altKey && event.code === 'Slash' && (IS_MAC || !(event.target as Element | null)?.closest?.('.xterm'))) {
        event.preventDefault()
        setMenu(current => current === 'shortcuts' ? null : 'shortcuts')
        return
      }
      // ⌥B opens the backlog sheet and ⌥⇧B the backlog page, also from a text field. ⌘B is the sidebar. Read event.code: Alt+B types ∫ on a Mac.
      if (event.altKey && !event.ctrlKey && !event.metaKey && event.code === 'KeyB' && !document.querySelector('dialog[open]')) {
        event.preventDefault()
        setDrawer(false)
        setBacklog({ mode: event.shiftKey ? 'page' : 'sheet' })
        return
      }
      if (rail && event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && event.code === 'KeyH' && !document.querySelector('dialog[open]')) {
        event.preventDefault()
        rail.choose('home')
        return
      }
      // ⌥⇧] and ⌥⇧[ go to the next or previous group of the focused tab's session. Read event.code: on a Mac the keys type ” and “,
      // so a text field or an open dialog keeps them and gets the character.
      if (event.altKey && event.shiftKey && !event.ctrlKey && !event.metaKey && (event.code === 'BracketRight' || event.code === 'BracketLeft')) {
        const target = event.target as HTMLElement | null
        const typing = !!target && (target.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName))
        if (!typing && !document.querySelector('dialog[open]') && groupKeys.current(event.code === 'BracketRight' ? 1 : -1)) event.preventDefault()
        return
      }
      if (event.altKey && !event.ctrlKey && !event.metaKey && (event.code === 'BracketRight' || event.code === 'BracketLeft')) {
        if (pinKeys.current(event.code === 'BracketRight' ? 1 : -1)) { event.preventDefault(); return }
      }
      // ⌥V turns voice input on or off, also while typing. Read event.code: Alt+V types √ on a Mac.
      // ⌥L makes a layout (Settings › Appearance); ⌥⇧L goes back to Classic from anywhere, even from a broken layout.
      if (event.altKey && !event.ctrlKey && !event.metaKey && event.code === 'KeyL' && !document.querySelector('dialog[open]')) {
        event.preventDefault()
        if (event.shiftKey) lookKeys.current?.classic()
        else lookKeys.current?.maker()
        return
      }
      if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && event.code === 'KeyV' && !document.querySelector('dialog[open]')) {
        if (toggleVoice()) event.preventDefault()
        return
      }
      // The Files and Share screens handle its own keys; the hidden workspace must not take them.
      if (rail?.files) return
      if (rail && !document.querySelector('dialog[open]')) {
        const mod = event.ctrlKey || event.metaKey
        const act = (run: () => void) => { event.preventDefault(); run() }
        if (mod && !event.altKey && !event.shiftKey && event.code === 'KeyB') return act(rail.toggleSidebar)
        if (event.altKey && !mod && !event.shiftKey && event.code === 'KeyN') return act(() => setNewSession({}))
      }
      if (slots && !document.querySelector('dialog[open]')) {
        // Browsers keep Cmd+1-9, Cmd+W and Cmd+N, so slot keys use Alt. Read event.code: Alt+letter types a symbol on a Mac.
        const mod = event.ctrlKey || event.metaKey
        const act = (run: () => void) => { event.preventDefault(); run() }
        if (mod && !event.altKey && event.code === 'Backslash') return act(() => slots.setCount(event.shiftKey ? 4 : Math.min(3, Math.max(2, slots.count + 1)) as DesktopLayout['count']))
        if (mod && !event.altKey && !event.shiftKey && event.code === 'Period') return act(() => slots.togglePanel('terminal'))
        if (mod && !event.altKey && !event.shiftKey && event.code === 'Semicolon') return act(slots.sideChat)
        if (event.altKey && !mod && !event.shiftKey) {
          const digit = /^Digit([1-4])$/.exec(event.code)
          // Leave the old slot's message box, so typing goes to the newly focused slot.
          if (digit && Number(digit[1]) <= slots.count) return act(() => { (document.activeElement as HTMLElement | null)?.blur(); slots.focusSlot(Number(digit[1]) - 1) })
          if (event.code === 'KeyZ') return act(slots.toggleZoom)
          if (event.code === 'KeyX' && slots.count > 1) return act(() => slots.closeSlot(slots.focus))
          if (event.code === 'KeyT') return act(toggleTerminal)
        }
        // ⌥⇧S, C, P and T copy a name of the focused pane: the pane menu's Copy name keys (CopyNames.tsx).
        const copyKind = event.altKey && event.shiftKey && !mod ? nameKindOf(event.code) : undefined
        if (copyKind && slots.pane) { const target = slots.pane; return act(() => void copyPaneName(target, copyKind).then(setNotice)) }
      }
      if (event.altKey && !event.ctrlKey && !event.metaKey && (event.key === 'ArrowUp' || event.key === 'ArrowDown') && !document.querySelector('dialog[open]')) {
        // Every row that opens a pane: one-pane sessions, the pane rows under a session with several panes, and the Catch up rows (also its working list).
        const rows = [...document.querySelectorAll<HTMLButtonElement>('.sidebar .session-groups .session-row:not(.session-head) .session-main, .sidebar .session-groups .pane-children button[data-select-pane], .sidebar .session-groups .catchup-row:not(.catchup-review), .sidebar .session-groups .catchup .running-list button')].filter(row => row.offsetParent && !row.closest('[inert]'))
        const at = rows.findIndex(row => row.getAttribute('aria-current') === 'page')
        const next = rows[at < 0 ? 0 : at + (event.key === 'ArrowDown' ? 1 : -1)]
        // Focus follows a row that had focus: the old row can unmount when its folded stack closes again.
        if (next) { const follow = !!document.activeElement?.closest('.session-groups'); event.preventDefault(); next.click(); if (follow) next.focus({ preventScroll: true }); next.scrollIntoView({ block: 'nearest' }) }
        return
      }
      if (!typing && event.key.length === 1 && event.key !== ' ' && !event.ctrlKey && !event.metaKey && !event.altKey && !document.querySelector('dialog[open]')) {
        const box = focusedComposer()
        if (box && !box.disabled && !box.readOnly) box.focus()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])
  if (tablet && drawer) setDrawer(false)
  const drawerModal = useModal(!tablet && drawer, () => setDrawer(false), tablet ? undefined : { onInterrupt: showSessions })
  const [drawerPresent, setDrawerPresent] = useState(false)
  if (drawer && !drawerPresent) setDrawerPresent(true)
  useEffect(() => { if (!notice) return; const timer = setTimeout(() => setNotice(''), 5000); return () => clearTimeout(timer) }, [notice])
  const appendMentions = (target: Pane, paths: string[]) => {
    // Use the snapshot the composer shows. The pane list can lag after a native reset.
    setDraft(chatDraftKey(target.id, chatCache.get(target.id) ?? target), current =>
      current + (current && !/\s$/.test(current) ? ' ' : '') + mentionText(paths))
  }
  // Files explorer → chat: "Add to message" puts @paths in the active chat's draft; "Terminal here" opens a side shell at a folder.
  const addToMessage = (paths: string[]) => {
    if (!pane || !paths.length) return setNotice('Open a chat first. Then add files to its message.')
    appendMentions(pane, paths)
    chooseScreen('chats')
    setNotice(`Added ${paths.length === 1 ? paths[0] : `${paths.length} items`} to the message for ${paneTitle(pane)}.`)
    setTimeout(() => {
      const box = focusedComposer()
      if (box) { box.focus(); box.setSelectionRange(box.value.length, box.value.length) }
    }, 50)
  }
  const terminalHere = (folder: string) => {
    if (!view) return setNotice('Open a chat first. The terminal opens in the panel beside it.')
    setPanels(current => ({ cols: addPanel(panelCols(current), { id: newPanelId(), kind: 'terminal', folder, fresh: true }) }))
    chooseScreen('chats')
  }
  // Files explorer → "Beside chat": the same folder in the File manager panel.
  const filesBeside = (folder: string) => {
    if (!view || !pane) return setNotice('Open a chat first. The file manager opens in the panel beside it.')
    if (hasPanel(panelCols(desk), 'explorer')) setPanelTarget({ path: folder })
    else {
      const item = { id: newPanelId(), kind: 'explorer' as const, folder }
      if (!hasPanel(addPanel(panelCols(desk), item), 'explorer')) return setNotice('The panels beside the chat are full. Close one first.')
      setPanels(current => ({ cols: addPanel(panelCols(current), item) }))
    }
    chooseScreen('chats')
  }
  // The sidebar Shells list: show a shell in a Terminal panel (once), and close the panels of shells that ended.
  const openShell = (shell: string) => {
    setPanels(current => panelCols(current).some(col => col.items.some(item => item.kind === 'terminal' && item.pane === shell)) ? {}
      : { cols: addPanel(panelCols(current), { id: newPanelId(), kind: 'terminal', pane: shell }) })
    chooseScreen('chats')
  }
  const shellsEnded = (panes: string[]) => setPanels(current => withoutShells(current, panes))
  const dismissSessionsForChat = () => {
    setDrawer(false)
    if (tabletOverlayShown) hideTabletOverlay()
  }
  const openPane = (target: Pane, mode?: WorkspaceScreen, focus = false) => {
    update(current => ({ selected: target.id, lastPane: { ...current.lastPane, [target.tmux_session]: target.id } }))
    dismissSessionsForChat()
    if (mode) setScreen(screenDestination(mode, target.id, focus))
    else if (!pane && route === 'terminals') setScreen(screenDestination('terminals', target.id))
    else if (route === 'files' || route === 'share') setScreen(screenDestination('chats', target.id))
    else revealWorkspace()
  }
  const onShowPane = (id: string): string | null => {
    const target = panes.find(item => item.id === id)
    if (!target) return 'That chat is gone.'
    const mode = screen === 'terminals' ? 'terminals' : 'chats'
    // Friday sends the tool result as soon as this callback returns.
    flushSync(() => openPane(target, mode))
    const toggle = shellRef.current && focusedToggle(shellRef.current)
    const panel = toggle?.closest<HTMLElement>('.chat-panel')
    if (!panel || panel.dataset.pane !== id || !hasVisibleBox(panel) ||
        (toggle?.getAttribute('aria-pressed') === 'true') !== (mode === 'terminals')) return 'That chat could not open.'
    return null
  }
  const onShowSession = (id: string) => {
    const session = sessions.find(item => item.id === id)
    if (!session) return { error: 'That session is gone.' }
    const target = session.panes.find(item => item.id === prefs.lastPane[session.id]) ?? session.panes[0]
    if (!target) return { error: 'That session has no tabs.' }
    const error = onShowPane(target.id)
    return error === null ? { pane: target.id } : { error }
  }
  // The search menu's "Add to the backlog" and "Start a new tab" rows, and their toast.
  const quick = useQuickCreate({ api, agent: prefs.mainModel, sessions, onOpen: openPane })
  const archiveTab = (target: Pane) => {
    const owner = sessions.find(session => session.panes.some(item => item.id === target.id))
    if (!owner) return
    if (owner.panes.length <= 1) { update(toggleArchive(owner)); return }
    const neighbor = tabNeighbor(owner, target.id)!
    update(current => ({
      archivedTabs: withTabArchived(current.archivedTabs, target, new Set(panes.map(item => item.id))),
      ...(pane?.id === target.id && { selected: neighbor.id }),
      ...((pane?.id === target.id || current.lastPane[owner.id] === target.id) && { lastPane: { ...current.lastPane, [owner.id]: neighbor.id } }),
    }))
  }
  const restoreTab = (target: Pane) => {
    update(current => {
      const archivedTabs = withoutTab(current.archivedTabs, target.id)
      const owner = groupSessions(panes, item => isTabArchived(item, archivedTabs) && item.id !== current.selected).find(session => session.id === target.tmux_session)
      return { archivedTabs, ...(owner && owner.panes.length === 1 && isArchived(owner, current.archived) ? toggleArchive(owner)(current) : {}) }
    })
  }
  const pinPane = (id: string) => {
    if (prefs.sidePins.some(pin => pin.pane === id)) return
    // At the cap, pins of closed panes make room; they cannot be unpinned from the tab.
    const room = (pins: SidePin[]) => pins.length < 40 ? pins : pins.filter(pin => panes.some(item => item.id === pin.pane))
    if (room(prefs.sidePins).length >= 40) { setNotice('Up to 40 chats can be pinned.'); return }
    update(current => { const kept = room(current.sidePins); return kept.some(pin => pin.pane === id) || kept.length >= 40 ? {} : { sidePins: [{ pane: id }, ...kept] } })
    setNotice('Pinned to the side tab')
  }
  const unpinPane = (id: string) => {
    update(current => ({ sidePins: current.sidePins.filter(pin => pin.pane !== id) }))
    setNotice('Unpinned from the side tab')
  }
  const notePin = (id: string, text: string) => update(current => ({ sidePins: current.sidePins.map(pin => pin.pane === id ? { pane: id, ...(text ? { note: text.slice(0, 60) } : {}) } : pin) }))
  const movePin = (id: string, to: string) => update(current => {
    const sidePins = [...current.sidePins], from = sidePins.findIndex(pin => pin.pane === id), at = sidePins.findIndex(pin => pin.pane === to)
    if (from < 0 || at < 0 || from === at) return {}
    sidePins.splice(at, 0, sidePins.splice(from, 1)[0])
    return { sidePins }
  })
  const stepPin = (dir: 1 | -1, from = pane?.id) => {
    if (!livePins.length) return false
    const at = livePins.findIndex(item => item.pane.id === from)
    openPane(livePins[at < 0 ? 0 : (at + dir + livePins.length) % livePins.length].pane, 'chats')
    setAgentsPage(false)
    return true
  }
  useEffect(() => { pinKeys.current = stepPin })
  // The next group (with a tab) of the focused tab's session; it opens the tab last open there on this device.
  const stepGroup = (dir: 1 | -1) => {
    const owner = pane && sessions.find(item => item.id === pane.tmux_session)
    if (!pane || !owner?.groups?.length) return false
    const next = stepPlace(placesOf(owner.panes, owner.groups).filter(place => place.panes.length), groupOf(taskOf(pane, owner.panes), owner.groups), dir)
    const target = next && tabFor(owner.id, next)
    if (!target || target.id === pane.id) return false
    openPane(target)
    return true
  }
  useEffect(() => { groupKeys.current = stepGroup })
  const openById = (id: string) => {
    update(() => ({ selected: id }))
    dismissSessionsForChat()
    setScreen(screenDestination('chats', id))
    void refresh()
  }
  const showCaptain = async (project: string | undefined, { all = false, job = null }: { all?: boolean; job?: number | null } = {}) => {
    setDrawer(false)
    if (!project) { setSettings('captain'); return }
    try {
      const { pane: id } = await askCaptain(project)
      setCaptainAt({ project, all, job })
      const open = panes.find(item => item.id === id)
      if (open) openPane(open, 'chats')
      else openById(id)
    } catch (failure) { setNotice(errorText(failure)) }
  }
  // A notification opens the Captain whose helper asks, once the page knows the helpers.
  const captainState = captain.state
  const openAsked = useEffectEvent(() => void showCaptain(captainState?.jobs.find(job => job.state === 'you')?.project ?? captainHere))
  useEffect(() => {
    if (!captainGo || !captainState) return
    // eslint-disable-next-line react-hooks/set-state-in-effect -- Consume the external navigation request once.
    setCaptainGo(false)
    openAsked()
  }, [captainGo, captainState])
  // A new tmux pane. On the desktop workspace it opens in a new slot beside the focused one, on the same side as the tmux split.
  // The list is fetched first so the slot keeps it.
  const openNewPane = async (id: string, direction: 'right' | 'down' = 'right') => {
    if (!workspaceRoute) revealWorkspace()
    if (!view) return openById(id)
    setDrawer(false)
    await refresh()
    const shape = splitSlot(view.slots, stacked, view.focus, direction === 'down' ? 'bottom' : 'right', id)
    const next = shape ? { ...shape, focus: shape.panes.indexOf(id) } : { ...addSlot(view.slots, view.focus, id), stack: false }
    setZoomed(false)
    update(current => ({ selected: id, layout: withDesk(current.layout, deskKey, { ...deskFor(current.layout, deskKey), ...next }) }))
  }
  // `group` puts the new tab in that group ('' = Unstacked); without it the tab joins the group of `target`.
  async function split(direction: 'right' | 'down', target = pane, group?: string) {
    if (!target) return
    try { await openNewPane((await api<{ pane: string }>('split', { session: target.id, direction, ...(group !== undefined ? { group } : {}) })).pane, direction) } catch (error) { setNotice(errorText(error)) }
  }
  // A copy of the chat with its full history, in a new window of the same tmux session (claude --fork-session, codex fork).
  async function fork(target: Pane) {
    try {
      const result = await api<{ pane: string; name: string }>('fork', { session: target.id })
      await openNewPane(result.pane, 'right')
      setNotice(`Opened “${result.name}” with this chat’s history.`)
    } catch (error) { setNotice(errorText(error)) }
  }
  // ⌘; and ⋯ › Side chat: a fork of the focused chat, shown in the panel column instead of a slot. Again closes the panel; the fork keeps running.
  async function sideChat() {
    if (!view || !pane) return
    if (hasPanel(panelCols(desk), 'chat')) return setPanels(current => ({ cols: panelCols(current).flatMap(col => col.items).filter(item => item.kind === 'chat').reduce((out, item) => removePanel(out, item.id), panelCols(current)) }))
    if (!canFork(pane)) return setNotice('A side chat needs a Claude or Codex chat with a first message.')
    try {
      const result = await api<{ pane: string; name: string }>('fork', { session: pane.id })
      await refresh()
      setPanels(current => ({ cols: addPanel(panelCols(current), { id: newPanelId(), kind: 'chat', pane: result.pane }) }))
      setNotice(`Opened “${result.name}” beside this chat, with its history.`)
    } catch (error) { setNotice(errorText(error)) }
  }
  useEffect(() => {
    workspaceKeys.current = view ? { count: slotPanes.length, focus: view.focus, focusSlot, setCount, closeSlot, toggleZoom, toggleSidebar: () => setDesk({ sidebar: !desk.sidebar }), togglePanel: kind => togglePanelKind(setPanels, kind), sideChat: () => void sideChat(), pane } : null
  })
  const actionSession = sessions.find(item => item.id === actions)
  const ordered = sortByPrefs(sessions, prefs.order).map(item => item.id)
  // Sessions a pane or a session can move into from the ⋯ menus (the keyboard path for drag to merge).
  const moveTargets = sortByPrefs(sessions, prefs.order).filter(item => !isArchived(item, prefs.archived))
  const move = (id: string, step: -1 | 1) => update(current => {
    const order = sortByPrefs(sessions, current.order).map(item => item.id)
    const at = order.indexOf(id), to = at + step
    if (at < 0 || to < 0 || to >= order.length) return {}
    ;[order[at], order[to]] = [order[to], order[at]]
    return { order }
  })
  const pickPastChat = (chat: PastChat) => {
    const open = chat.live ? panes.find(item => item.id === chat.pane) ?? panes.find(item => item.thread === chat.id) : undefined
    if (open) openPane(open)
    else { setDrawer(false); setResume(chat) }
  }
  const moveTabToStack = (session: string, pane: string, group: string) => {
    api('groups/move', { session, pane, group: group || null }).then(() => refresh(), error => setNotice(errorText(error)))
  }
  const canMessage = sessions.some(item => item.panes.some(p => p.agent !== 'shell' && p.writable))
  const words = useMemo(() => wordsFor(prefs.tmuxWords), [prefs.tmuxWords])
  const addSessionTab = (item: Session, at: Anchor) => {
    setDrawer(false)
    setTabTask({ pane: item.panes.find(entry => entry.id === prefs.lastPane[item.id]) ?? item.panes[0], at })
  }
  // Open as a tab: the server gives the job's folder and hands the job over; the tab opens in the job's project.
  const openCaptainJob = async (job: CaptainJob) => {
    const home = sessions.find(item => marks[item.id]?.project === job.project) ?? sessions.find(item => projectScope.root(marks[item.id]?.project ?? '') === job.project)
    const from = home?.panes[0]
    if (!from) throw new Error('Open a tab of this project first. Nothing changed.')
    const made = await api<{ pane: string; warning?: string }>('delegate', { session: from.id, thread: from.thread, agent: 'claude', context: false, review: false, captain_job: job.id }, undefined, undefined, TAB_START_TIMEOUT)
    if (made.warning) setNotice(made.warning)
    await openNewPane(made.pane)
  }
  const captainJobs = captainRows.filter(job => job.project === captainHere)
  // The Captain row stands for its tab. The tab itself shows in the list only when it waits on an answer there.
  const sidebarSessions = !captainOn ? scopedSessions : scopedSessions.map(item => {
    const rest = item.panes.filter(entry => !entry.captain || entry.captain !== captainHere || !!entry.needs || !!entry.ask)
    return rest.length && rest.length < item.panes.length ? { ...item, panes: rest } : item
  })
  const countJobs = (...states: CaptainJob['state'][]) => captainJobs.filter(job => states.includes(job.state)).length
  const captainShown = workspaceRoute && !home && pane?.captain && pane.captain === captainHere ? captainAt.all && captainAt.project === captainHere ? 'all' as const : 'chat' as const : undefined
  const captainLinks = captainOn ? { waiting: countJobs('you', 'failed'), running: countJobs('working', 'github'), queued: countJobs('queued'), shown: captainShown,
    onOpen: () => void showCaptain(captainHere), onAll: () => void showCaptain(captainHere, { all: true }) } : undefined
  /** What the parts of a Captain tab need. Null in every other tab. */
  const captainView = (target: Pane): CaptainView | null => {
    const id = target.captain
    if (!id || !captainOn || !captain.state?.projects[id]) return null
    const at = captainAt.project === id ? captainAt : { project: id, all: false, job: null }
    return { name: captain.state.projects[id].name, jobs: captainRows.filter(job => job.project === id), panes, api, act: captain.act,
      all: at.all, showAll: all => setCaptainAt({ project: id, all, job: null }), job: at.job, showJob: job => setCaptainAt({ ...at, job }),
      openTab: openCaptainJob, openPane: item => openPane(item), notice: setNotice }
  }
  const projectSwitch = hasProjectSwitch(projectScope) ? <ProjectSwitch scope={projectScope} api={api} prefs={prefs} update={update} captain={captain} jobs={captainRows}
    onOpenPane={target => { setDrawer(false); openPane(target) }} onOpenCaptain={job => { setDrawer(false); void showCaptain(job.project, { job: job.id }) }} onCaptainSettings={() => { setDrawer(false); setSettings('captain') }}
    onInstructions={session => { setDrawer(false); setProject({ session }) }} onNew={() => { setDrawer(false); setNewSession({}) }} onRenamed={() => void refresh()} /> : undefined
  const sidebarProps = { captain: captainLinks, waitsOn, quietTabs, onToggleQuietTabs, brokenOutcomes: data?.broken_outcomes, collisions: data?.collisions, onStackActions: (item: Session, stack: string, at?: Anchor) => { setDrawer(false); setStackMenu({ session: item.id, stack, at: view ? at : undefined }) }, onTaskMove: (source: Pane, target: Pane) => { void moveIntoTask(api, source, target).then(() => refresh(), error => setNotice(errorText(error))) }, now: trackSnoozes ? now : undefined, onDeck: () => setDeck(true), review, archivedTabs: scopeId ? archivedTabs.filter(item => scopeId.has(item.tmux_session)) : archivedTabs, stacks: data?.groups, onRestoreTab: restoreTab, api, projectSwitch, sessions: sidebarSessions, marks, onMarks: loadMarks, selected: openId, slots: multi && !home ? view?.slots : undefined, drag: !!view && !home, onDropPane: view && !home ? dropPane : undefined, onDropSession: view && !home ? dropSession : undefined, onDropChat: view && !home ? dropChat : undefined, prefs, update, loading, loaded: !!data, error, onRetry: () => refresh(), onReload: reload, onOpen: openPane, onNew: (at?: Anchor) => { setDrawer(false); setNewSession({ at: view ? at : undefined }) }, onActions: (item: Session, remove?: boolean, at?: Anchor) => { if (remove) setDrawer(false); setMenuAt(view ? at : undefined); setActionsDelete(!!remove); setActions(item.id) }, onPaneActions: (item: Pane, at?: Anchor) => { setDrawer(false); setMenuAt(view ? at : undefined); setPaneClose(false); setPaneActions(item.id) }, tabPick: tabPickControls, onPastChat: pickPastChat, onSettings: () => { setDrawer(false); setSettings(true) }, onUndoHistory: () => { setDrawer(false); setUndoHistory(true) }, onBacklog: () => { setDrawer(false); setBacklog({ mode: 'sheet' }) }, reminders: { due: dueReminders.length, onOpen: () => { setDrawer(false); setRemindersOpen(true) } }, reminder: reminderEntry, work: workLinks, onCommandMenu: view && !home ? () => setMenu('commands') : undefined, onFactory: () => { setDrawer(false); setFactory(true) }, onMessageAll: canMessage ? () => { setDrawer(false); setAgentsPage('message') } : undefined, onOpenShell: view ? openShell : undefined, onShellsEnded: shellsEnded, onAddPane: addSessionTab }
  // The command menu runs the same actions as the keys. A command shows only when it would do something now.
  const desktopKeys = wide && !files && !share
  const slotCommands: Command[] = view ? [
    ...(slotPanes.length < 3 ? [{ label: 'Split right', key: '⌘\\', run: () => setCount(Math.max(2, slotPanes.length + 1) as DesktopLayout['count']) }] : []),
    ...(slotPanes.length < 4 ? [{ label: 'Grid of four', key: '⌘⇧\\', run: () => setCount(4) }] : []),
    ...(multi || zoomed ? [{ label: zoomed ? 'Restore the split' : 'Zoom the focused slot', key: '⌥Z', run: toggleZoom }] : []),
    ...(multi ? [{ label: 'Close the focused slot', key: '⌥X', run: () => closeSlot(view.focus) }] : []),
    { label: 'Terminal view of the focused pane', key: '⌥T', run: toggleTerminal },
    ...(pane ? [...TOOLBAR_PANELS.map(({ kind, key }) => ({ label: `${hasPanel(panelCols(desk), kind) ? 'Hide' : 'Show'} the ${PANELS[kind].title.toLowerCase()} panel`, key, run: () => togglePanelKind(setPanels, kind) })),
      ...extraPanels(desk, pane).map(({ kind, key, open }) => ({ label: open ? `Hide the ${PANELS[kind].title.toLowerCase()} panel` : kind === 'chat' ? 'Side chat: fork this chat beside it' : `Show ${PANELS[kind].title.toLowerCase()}`, key, run: () => kind === 'chat' ? void sideChat() : togglePanelKind(setPanels, kind) }))] : []),
  ] : []
  const sidebarCommand = { label: desk.sidebar ? 'Hide the sidebar' : 'Show the sidebar', key: desktopKeys ? '⌘B' : undefined, run: () => setDesk({ sidebar: !desk.sidebar }) }
  // Only the wide workspace uses the look's grid and its choice of chat tabs.
  const lookGrid = !lookKeep && lookShown.id !== 'classic' && !!view && !home && !files && !share
  const showChatTabs = !lookGrid || layoutHas(lookShown, 'agents')
  const sharedTabs = (desked || tablet) && !!owner && showChatTabs && !home && !files && !phoneFiles && !share
  const recentOnly = prefs.recentMode === 'only'
  const hideUpperTabs = sharedTabs && recentOnly
  // Tab row mode never shows the Strip: without a tab row (a layout without chats), it shows no recent tabs.
  const recentOpen = !!shownPaneId && (recentOnly ? true : prefs.recentStrip && (sharedTabs ? prefs.recentMode === 'strip' : prefs.recentMode !== 'inline'))
  // Tab row mode (B1107): the recent tabs sit in the workspace tab row, after its + button.
  const recentInline = !!shownPaneId && prefs.recentStrip && sharedTabs && prefs.recentMode === 'inline'
  const recentShown = recentOpen || recentInline
  // Show recent tabs: in Tab row mode it toggles the group; in Strip only mode it restores the upper tab bar; where there is no tab row, it switches to the Strip.
  const toggleRecent = () => update(current => current.recentMode === 'only'
    ? { recentMode: 'dropdown', recentStrip: false }
    : current.recentMode === 'inline'
    ? sharedTabs ? { recentStrip: !current.recentStrip } : { recentMode: 'strip', recentStrip: true }
    : sharedTabs ? { recentMode: 'strip', recentStrip: current.recentMode !== 'strip' || !current.recentStrip }
      : { recentStrip: !current.recentStrip })
  const layoutButton = useRef<HTMLButtonElement>(null)
  const recentButton = useRef<HTMLButtonElement>(null)
  const hideRecent = () => {
    update(() => ({ recentStrip: false }))
    const opener = recentButton.current ?? layoutButton.current
    opener?.focus({ preventScroll: true })
  }
  const showPaneActions = (id: string, at?: Anchor) => { setMenuAt(view || tablet ? at : undefined); setPaneClose(false); setPaneActions(id) }
  const askRemoveRecent = (id: string, at?: Anchor) => {
    setDrawer(false)
    setMenuAt(desked || tablet ? at : undefined)
    setPaneClose('recent')
    setPaneActions(id)
  }
  // B1212: rows of the Agents, Pinned and Recent popovers drag into window slots; the tab menu is their keyboard path.
  const paneSource: PaneSource = { drag: !!view, onActions: showPaneActions }
  const openRecentPanes = useMemo(() => {
    const archivedSessions = new Set(sessions.filter(session => isArchived(session, prefs.archived)).map(session => session.id))
    return orderedSessions.flatMap(session => session.panes).filter(item => item.id === shownPaneId || !archivedSessions.has(item.tmux_session))
  }, [orderedSessions, sessions, prefs.archived, shownPaneId])
  const knownTabs = useRef<ReadonlyMap<string, string | null>>(undefined)
  useEffect(() => {
    if (!compactChrome || !paneThreads.size) return
    const known = knownTabs.current
    knownTabs.current = paneThreads
    update(current => {
      let recentDismissed = dropClosed(current.recentDismissed, paneThreads, known)
      if (shownPaneId) recentDismissed = undismissRecent(recentDismissed, shownPaneId)
      let recentTabs = syncRecentOrder(dropClosed(current.recentTabs, paneThreads, known), openRecentPanes, recentDismissed)
      if (shownPaneId) recentTabs = recordRecent(recentTabs, shownPaneId)
      return recentTabs === current.recentTabs && recentDismissed === current.recentDismissed ? {} : { recentTabs, recentDismissed }
    })
  }, [compactChrome, openRecentPanes, paneThreads, shownPaneId, update])
  const recentTabs = sharedTabs || (view && recentOpen) ? {
    panes: shownRecent(prefs.recentTabs, scopeId ? openRecentPanes.filter(item => scopeId.has(item.tmux_session)) : openRecentPanes, prefs.archivedTabs, shownPaneId, prefs.recentDismissed), selected: shownPaneId, sessions,
    onOpen: openPane, onRemove: askRemoveRecent, source: paneSource,
  } : null
  const removeFromRecent = (id: string) => {
    // Read the chips on screen: Tab row mode has its own group, which leaves out tabs the row already shows.
    const recentStrip = () => document.querySelector<HTMLElement>('#recent-tabs, .recent-inline:not([data-cramped="true"]) > .recent-tabs')
    const list = [...recentStrip()?.querySelectorAll<HTMLElement>('.recent-open') ?? []].map(chip => chip.dataset.recentPane)
    const idx = list.indexOf(id)
    const nextId = idx >= 0 ? (list[idx + 1] ?? list[idx - 1]) : undefined
    update(current => ({
      recentTabs: removeRecent(current.recentTabs, id),
      recentDismissed: dismissRecent(current.recentDismissed, id),
    }))
    requestAnimationFrame(() => {
      const stripEl = recentStrip()
      const recentToggle = document.querySelector<HTMLButtonElement>('.recent-picker-toggle')
      if (stripEl) {
        const nextBtn = nextId ? stripEl.querySelector<HTMLButtonElement>(`.recent-open[data-recent-pane="${CSS.escape(nextId)}"]`) : null
        const fallback = stripEl.querySelector<HTMLButtonElement>('.recent-open')
          ?? stripEl.closest('.recent-tabs-row')?.querySelector<HTMLButtonElement>(':scope > .recent-toggle, :scope > .recent-picker-toggle')
          ?? recentToggle
        ;(nextBtn ?? fallback)?.focus()
      } else {
        recentToggle?.focus()
      }
    })
  }
  const commandList: Command[] = [
    ...(!home ? [{ label: 'Home', key: wide ? '⌥H' : undefined, run: () => chooseScreen('home') }] : []),
    ...(desktopKeys && !home ? slotCommands : slotCommands.map(command => ({ ...command, key: undefined }))),
    ...(view && pane && placesOf(sessions.find(item => item.id === pane.tmux_session)?.panes ?? [], sessions.find(item => item.id === pane.tmux_session)?.groups).filter(place => place.panes.length).length > 1 ? [{ label: 'Next stack', key: '⌥⇧]', run: () => stepGroup(1) }, { label: 'Previous stack', key: '⌥⇧[', run: () => stepGroup(-1) }] : []),
    ...(view && livePins.length > 1 ? [{ label: 'Next pinned chat', key: '⌥]', run: () => stepPin(1) }, { label: 'Previous pinned chat', key: '⌥[', run: () => stepPin(-1) }] : []),
    { label: 'New session', key: desktopKeys ? '⌥N' : undefined, run: () => setNewSession({}) },
    ...(view ? [sidebarCommand] : []),
    ...(sharedTabs || (view && !home && !files && !share) ? [{ label: recentShown ? 'Hide recent tabs' : 'Show recent tabs', run: toggleRecent }] : []),
    // After the menu closes: its own entry goes first, then the step.
    ...(navAvailable.back ? [{ label: 'Back', key: BACK_KEY, run: () => setTimeout(goBack, 0) }] : []),
    ...(navAvailable.forward ? [{ label: 'Forward', key: FORWARD_KEY, run: () => setTimeout(goForward, 0) }] : []),
    { label: 'Keyboard shortcuts', key: '⌘/', run: () => setMenu('shortcuts') },
    // The newest step, named. The chat header's ⋯ menu (Chat.tsx) has the same two entries for the phone.
    ...(undoNext.undo ? [{ label: `Undo: ${undoNext.undo}`, key: '⌘Z', run: () => requestUndo('undo') }] : []),
    ...(undoNext.redo ? [{ label: `Redo: ${undoNext.redo}`, key: '⌘⇧Z', run: () => requestUndo('redo') }] : []),
    { label: 'Undo history', run: () => setUndoHistory(true) },
    ...(view ? [
      ...(shownSnap ? [{ label: 'Save this layout…', run: () => setSavedSheet('save') }] : []),
      { label: 'Saved layouts', run: () => setSavedSheet('list') },
      { label: 'Make a layout', key: '⌥L', run: () => setSettings('layout-maker') },
      { label: 'Restore the default layout', key: '⌥⇧L', run: restoreClassic },
    ] : []),
    { label: 'Plan usage', run: () => setPlanSheet(true) },
    { label: 'Backlog', key: '⌥B', run: () => setBacklog({ mode: 'sheet' }) },
    { label: 'Backlog page', key: '⌥⇧B', run: () => setBacklog({ mode: 'page' }) },
    { label: 'Reminders', run: () => setRemindersOpen(true) },
    { label: 'Work board', run: () => setWorkSheet('board') },
    { label: 'Agents page', run: () => setAgentsPage('list') },
    { label: 'Factory view', run: () => setFactory(true) },
    ...(canMessage ? [{ label: 'Message all sessions', run: () => setAgentsPage('message') }] : []),
    { label: `${ASSISTANT} Live mode: talk hands-free`, run: openLive },
    { label: `${ASSISTANT} page`, run: () => setFridayPage(true) },
  ]
  // The phone shows no key hints: its sheets have no shortcut keys to learn.
  const commands = wide ? commandList : commandList.map(command => ({ ...command, key: undefined }))
  const running = runningPanes(sessions).length
  const groupHooksFor = (owner: Session | undefined): GroupHooks | undefined => owner?.groups?.length ? {
    seen: prefs.seen, selected: openId, hidden: archivedTabs.filter(item => item.tmux_session === owner.id),
    onStart: (group, from) => void split('right', from, group),
    onContext: group => setProject({ session: owner.id, group: group.id }),
    onNewStack: (from, at) => setNewStack({ pane: from, at: view || tablet ? at : undefined }),
    mainModel: prefs.mainModel,
  } : undefined
  const showTabletChips = tablet && !!pane && !home && !phoneFiles && !share
  const showDesktopChips = !!view && desk.count === 1 && !zoomed && !home && !files && !share
  const showStatusChips = showTabletChips || showDesktopChips
  // The Files screens have controls down the whole right edge, where the bubble docks.
  const showAgentControl = !home && !files && !phoneFiles && prefs.agentBubble && sessions.some(item => item.panes.some(p => p.agent !== 'shell'))
  const agentControl = (chip = false) => showAgentControl && <AgentBubble chip={chip} sessions={sessions} seen={prefs.seen} selected={readingId}
    onOpen={openPane} onMarkRead={markRead} onPage={() => setAgentsPage('list')} source={paneSource}
    onHide={() => { update(() => ({ agentBubble: false })); setNotice(`Agents ${chip ? 'chip' : 'bubble'} hidden. Turn it on in Settings › Appearance.`) }} />
  const pinsControl = (chip = false) => livePins.length > 0 && <SidePins chip={chip} api={api} pins={prefs.sidePins} sessions={sessions}
    seen={prefs.seen} selected={openId} onOpen={openPane} onPin={pinPane} onUnpin={unpinPane} onNote={notePin} onMove={movePin} onUpdate={() => void refresh()} source={paneSource} />
  const tabFit = { fit: prefs.tabFit, onFit: (tabFit: TabFit) => update(() => ({ tabFit })) }
  const reorderTabs = (session: Session, ids: string[]) => update(current => ({
    paneOrder: { ...current.paneOrder, [session.id]: reorderPanes(
      groupSessions(panes).find(item => item.id === session.id)?.panes ?? [], current.paneOrder[session.id], ids,
    ) },
  }))
  const tabMoves = (target: Pane, session: Session | undefined) => {
    if (!tablet || !sharedTabs || !session || target.task) return
    const ids = groupPanes(session.panes, session.groups, target).filter(item => !item.task).map(item => item.id)
    const at = ids.indexOf(target.id)
    if (at < 0 || ids.length < 2) return
    const move = (by: number) => {
      const next = [...ids]
      next.splice(at, 1)
      next.splice(at + by, 0, target.id)
      reorderTabs(session, next)
    }
    return { left: at > 0 ? () => move(-1) : undefined, right: at < ids.length - 1 ? () => move(1) : undefined }
  }
  let workspaceRow: ReactNode
  if (sharedTabs && !hideUpperTabs && pane && owner) {
    const shownTasks = slotPanes.map(item => taskOf(item, panes))
    const guests = shownTasks.filter((item, index) => item.tmux_session !== owner.id && shownTasks.indexOf(item) === index)
    const groupHooks = groupHooksFor(owner)
    const openWorkspaceTab = (target: Pane) => {
      if (!view) { openPane(target); return }
      const elsewhere = view.slots.indexOf(target.id)
      if (elsewhere >= 0 && elsewhere !== view.focus) showInSlot(target.id, view.focus)
      else openInSlot(target, view.focus)
    }
    const row = (stacks?: StackTabs[]) => <PaneTabs session={owner} pane={taskOf(pane, owner.panes)}
      panelId={`workspace-slot-${view?.focus ?? 0}`} onOpenPane={openWorkspaceTab} onPaneActions={showPaneActions}
      onSplit={direction => void split(direction, pane)} onReorder={ids => reorderTabs(owner, ids)}
      onDropGroup={(id, group) => moveTabToStack(owner.id, id, group)} stacks={stacks} fixedAdd
      workspace={{ ...tabFit, slots: multi && !zoomed ? shownTasks.map(item => item.id) : [], focus: view?.focus ?? 0, guests,
        swipe: prefs.headerSwipe, touch: tablet, onDismissActions: () => setPaneActions(null),
        onNewStack: at => setNewStack({ pane, at }),
        recent: recentTabs ? onHold => <RecentChooser {...recentTabs} buttonRef={recentButton} mode={prefs.recentMode} stripOpen={recentOpen}
          showSession={prefs.recentShowSession} onShowSession={recentShowSession => update(() => ({ recentShowSession }))}
          onToggleStrip={toggleRecent} onMode={recentMode => update(() => recentModeChoice(recentMode))} onHold={onHold} /> : undefined,
        // Only tabs that the row does not show already: never the current tab, a tab of this session, or a guest.
        recentInline: recentInline && recentTabs ? shown => <RecentTabs {...recentTabs} inline
          panes={recentTabs.panes.filter(item => !shown.has(item.id) && !shown.has(taskOf(item, panes).id))} /> : undefined }}
      pick={tabPickControls} api={api} onUpdate={() => void refresh()} micOk={!prefs.voiceOff} chime={prefs.voiceSound} onNotice={setNotice} colors={prefs.colors} />
    workspaceRow = groupHooks ? <GroupBar key={owner.id} compact desktop showTabs api={api} session={owner} pane={pane}
      hooks={groupHooks} onOpenPane={openWorkspaceTab} onUpdate={() => void refresh()} onNotice={setNotice}>{row}</GroupBar> : row()
  }
  const chatFor = (target: Pane, slot?: SlotControls, chips = showTabletChips, sidePanel?: string) => {
    const owner = sessions.find(item => item.id === target.tmux_session)
    const at = livePins.findIndex(item => item.pane.id === target.id)
    const sidePin = target.agent !== 'shell' ? { pinned: at >= 0, index: at, total: livePins.length, note: at >= 0 ? livePins[at].pin.note ?? '' : '', onToggle: () => at >= 0 ? unpinPane(target.id) : pinPane(target.id), onNote: (text: string) => notePin(target.id, text), onStep: (dir: 1 | -1) => stepPin(dir, target.id) } : undefined
    // An ask in Later shows its own chips (Back to the queue), so the tab says why it left the queue.
    const ask = prefs.attention ? visibleAsk(target, now) ?? (target.ask?.later ? target.ask : null) : null
    const groupHooks = groupHooksFor(owner)
    const onDropGroup = owner ? (id: string, group: string) => moveTabToStack(owner.id, id, group) : undefined
    return <CaptainContext.Provider key={target.id} value={captainView(target)}><Chat tagColors={prefs.colors} inWorkspace={desked} compactChrome={compactChrome} tablet={tablet} showTabs={showChatTabs} workspaceTools={sharedTabs && !sidePanel} sidePanel={sidePanel} statusChips={chips && <>{agentControl(true)}{pinsControl(true)}</>}
      slotPanels={wide && view && !sidePanel ? { desk, setPanels } : undefined}
      onBacklogAdd={(text, from) => setBacklogAdd({ text, pane: from })} headerExtra={wide ? undefined : <OldestButton compact sort={waitSort} onDeck={() => setDeck(true)} items={waiting} sessions={sessions} selected={openId} onOpen={openPane} />}
      drafts={prefs.drafts} editDraft={setDraft} recoverDraft={recoverDraft}
      groupHooks={groupHooks} onDropGroup={onDropGroup} askBar={ask && target.writable ? <AskChips api={api} pane={target} ask={ask} onDone={setNotice} onUpdate={() => void refresh()} /> : undefined} allPanes={panes} sidePin={sidePin} liveReplyPreview={prefs.liveReplyPreview} headerSwipe={prefs.headerSwipe} key={target.id} pane={target} session={owner} api={api} onMenu={showSessions} onUpdate={refresh} onOpenPane={slot ? (next: Pane) => openInSlot(next, slot.index) : openPane} onSessionActions={at => { if (owner) { setMenuAt(view ? at : undefined); setActionsDelete(false); setActions(owner.id) } }} onPaneActions={showPaneActions} tabPick={tabPickControls} onNewTab={wide ? undefined : (from, at) => setTabTask({ pane: from, at })} onSplit={direction => void split(direction, target)} onFork={() => void fork(target)} onContinued={id => void openNewPane(id).catch(error => setNotice(errorText(error)))} onReorder={ids => { if (owner) reorderTabs(owner, ids) }} micOk={!prefs.voiceOff} chime={prefs.voiceSound} readAloud={prefs.readAloud} handsFree={prefs.handsFree} slot={slot} running={running} /></CaptainContext.Provider>
  }
  // Panel sizes and closed panels (PanelHandles.tsx), per layout on this device. Only the wide workspace uses them.
  const panelsOn = wide && !!view && !home && !files && !share
  const width = useSyncExternalStore(subscribeViewportWidth, viewportWidth)
  const titlebar = useTitlebarGeometry()
  const gap = lookGrid ? lookShown.style.gap : 0
  const glass = deviceLook.surface === 'glass'
  const savedSizes = prefs.panelSizes[lookId]
  const closedPanels = lookGrid ? prefs.panelsClosed[lookId] : undefined
  const panelsClosed = (closedPanels ?? []).filter(name => layoutHas(lookShown, name as PanelName))
  const fitLayout = lookGrid ? lookShown : CLASSIC
  const tabsInTitlebar = wide && !glass && !gap && !fitLayout.grid.columns.some(column => column.main === 'chat' && column.top)
  const shown = { rail: wide, sessions: desk.sidebar && layoutHas(fitLayout, 'sessions'), inbox: desk.inbox, closed: panelsClosed }
  const columns = panelsOn ? gridColumns(fitLayout, shown) : []
  const columnNames = columns.map(column => column.main).join(' ')
  const [measured, setMeasured] = useState<ReturnType<typeof measureColumnRoom> | null>(null)
  useLayoutEffect(() => {
    if (!panelsOn || !shellRef.current) return
    const next = measureColumnRoom(shellRef.current, columnNames)
    // Match the committed shell geometry before paint.
    setMeasured(current => JSON.stringify(current) === JSON.stringify(next) ? current : next)
  }, [panelsOn, columnNames, lookId, closedPanels, gap, glass, width, unauthorized])
  const overhead = measured?.overhead ?? columnOverhead({ padding: 2 * gap, margins: 0, gap, columns: columns.length, rail: RAIL_WIDTH })
  const fit = panelsOn ? fitColumns(fitLayout, shown, {
    available: width - overhead,
    inbox: Math.min(320, Math.max(240, 0.22 * width)),
    inboxMin: lookGrid || !titlebar ? undefined : titlebar.right + HEADER_CLEARANCE,
    controlReach: titlebar ? {
      left: titlebar.left - LEFT_PANEL_HEADER_INSET - (measured?.leftGutter ?? 2 * gap),
      right: titlebar.right - (measured?.right ?? gap),
    } : undefined,
  }, savedSizes) : { caps: {}, needs: {} }
  const panelStyle = {
    ...panelsOn ? sizeVars(savedSizes) : {},
    ...Object.fromEntries(Object.entries(fit.needs).map(([name, size]) => [`--need-${name}`, `${size}px`])),
    ...Object.fromEntries(Object.entries(fit.caps).map(([name, size]) => [`--fit-${name}`, `${size}px`])),
  }
  const showPanel = (name: PanelName) => lookGrid && layoutHas(lookShown, name) && !panelsClosed.includes(name)
  const lookStyle = lookKeep || lookShown.id === 'classic' ? panelStyle as CSSProperties : {
    '--l-radius': `${lookShown.style.radius}px`, '--l-gap': `${gap}px`, ...lookShown.grid.chatWidth ? { '--l-chat': `${lookShown.grid.chatWidth}px` } : {}, ...panelStyle,
    ...lookGrid ? gridStyle(lookShown, shown, measured?.margins) : {},
  } as CSSProperties
  // Glass options (Settings › Style): only safe values reach CSS. The photo URL must be one of Tether's own backgrounds.
  const tint = glass && deviceLook.tint && /^#[0-9a-f]{6}$/i.test(deviceLook.tint) ? deviceLook.tint : undefined
  const photo = glass && deviceLook.backdrop === 'photo' && deviceLook.photo && PHOTO_URL.test(deviceLook.photo.url) ? deviceLook.photo.url : undefined
  const fill = glass && typeof deviceLook.fill === 'number' ? Math.min(0.9, Math.max(0.3, deviceLook.fill)) : undefined
  const blur = glass && typeof deviceLook.blur === 'number' ? Math.min(40, Math.max(0, Math.round(deviceLook.blur))) : undefined
  const photoStage = usePhotoStage(api, photo ? deviceLook.photo : undefined, update)
  const glassVars = { ...tint ? { '--g-tint': tint } : {}, ...photoStage, ...fill !== undefined ? { '--g-alpha': `${Math.round(fill * 100)}%` } : {}, ...blur !== undefined ? { '--g-blur': `${blur}px` } : {} }
  const titlebarVars = wide && titlebar ? {
    '--desktop-wco-l': `${titlebar.left}px`, '--desktop-wco-r': `${titlebar.right}px`, '--desktop-wco-h': `${titlebar.height}px`,
  } : undefined
  const shellStyle = titlebarVars || Object.keys(glassVars).length ? { ...lookStyle, ...glassVars, ...titlebarVars } as CSSProperties : lookStyle
  const backdrop = deviceLook.backdrop === 'photo' ? (photo ? 'photo' : 'ember') : ['graphite', 'dusk', 'colour'].includes(deviceLook.backdrop) ? deviceLook.backdrop : 'ember'
  const lookAttrs = {
    ...variantAttrs(lookKeep ? { ...lookShown, variants: undefined } : lookShown),
    'data-layout': lookShown.id === 'classic' || !wide ? undefined : lookId.startsWith('custom:') ? 'custom' : lookShown.id,
    'data-grid': lookGrid ? '' : undefined, 'data-gap': gap > 0 ? '' : undefined,
    'data-tabs': showChatTabs ? undefined : 'off', 'data-centre': lookGrid && lookShown.grid.chatWidth ? '' : undefined,
    'data-activity': lookGrid && layoutHas(lookShown, 'activity') ? '' : undefined,
    'data-sessions': lookGrid && !layoutHas(lookShown, 'sessions') ? 'off' : undefined,
    'data-waiting': lookGrid && layoutHas(lookShown, 'waiting') ? '' : undefined,
    'data-surface': deviceLook.surface === 'glass' ? 'glass' : undefined, 'data-backdrop': glass ? backdrop : undefined,
    'data-tint': tint ? '' : undefined, 'data-fill': fill !== undefined ? '' : undefined,
  }
  if (showSignIn) return <main className="signin"><Terminal size={32} strokeWidth={1.4} /><h1>Sign in</h1><p>Sign in to access your terminal sessions.</p><a className="primary" href="/mobile/login?next=/chat/">Sign in</a></main>
  const stackOwner = stackMenu ? sessions.find(item => item.id === stackMenu.session) : undefined
  const stackHooks = groupHooksFor(stackOwner)
  const stackPlaces = stackOwner ? placesOf(stackOwner.panes, stackOwner.groups) : []
  const stackPlace = stackPlaces.find(item => item.id === stackMenu?.stack)
  const stackFrom = stackOwner?.panes.find(item => item.id === openId) ?? stackPlace?.panes[0] ?? stackOwner?.panes[0]
  const stackMenuView = stackMenu && stackOwner && stackHooks && stackPlace && stackFrom
    ? <GroupMenu api={api} session={stackOwner} place={stackPlace} order={stackPlaces.filter(item => item.id).map(item => item.id)} at={stackMenu.at}
        from={stackFrom} hooks={stackHooks} onClose={() => setStackMenu(null)} onDone={() => { setStackMenu(null); void refresh() }} />
    : null
  const phoneNavigation: PhoneNavigationProps | null = wide ? null : {
    screen: home ? 'home' : screen, waiting: waitingCount, onScreen: chooseScreen, onLive: openLive,
    onFriday: () => setFridayPage(true),
    onFactory: () => setFactory(true),
    browser: pane ? {
      // An open ask goes straight to the agent's page. Otherwise the browser opens on the last tab.
      onOpen: () => { const ask = asks.find(item => item.tab); if (ask?.tab && ask.pane) watchTab(ask.tab, ask.pane); else openBrowserSheet() },
      busy: Array.isArray(agentBrowser?.agents) && agentBrowser.agents.some(agent => Array.isArray(agent?.tabs) && agent.tabs.length > 0),
      asking: asks.length > 0,
    } : undefined,
  }
  const onSharedUsage = compactChrome ? () => setPlanSheet(true) : undefined
  const shellClass = ['app-shell', (view || (wide && home)) && !desk.sidebar && 'no-sidebar', wide && 'with-rail', compactChrome && 'compact-chrome',
    files && 'screen-files', wide && share && 'screen-share', home && wide && 'screen-home', (home || noTerminal) && !wide && 'phone-home',
    tablet ? 'tablet-shell' : !wide && 'phone-tabs', phoneFiles && 'phone-files', !wide && share && 'phone-share'].filter(Boolean).join(' ')
  const bareDeskFocus = deskView?.focus ?? 0
  const keepBareSlots = !!pane && deskSlotPanes[bareDeskFocus]?.id === pane.id
  const bareSlots = keepBareSlots ? deskSlotPanes : pane ? [pane] : []
  // Build the bare chats during render, not in a slot callback:
  // the React Compiler lint then reads App as before and keeps checking it.
  const bareChats = !view ? new Map(bareSlots.map(target => [target.id, chatFor(target)])) : undefined
  const recentStrip = recentOpen && recentTabs ? <RecentStrip topOnly={hideUpperTabs}
    lead={hideUpperTabs ? <RecentChooser {...recentTabs} buttonRef={recentButton} mode={prefs.recentMode} stripOpen={recentOpen}
      showSession={prefs.recentShowSession} onShowSession={recentShowSession => update(() => ({ recentShowSession }))}
      onToggleStrip={toggleRecent} onMode={recentMode => update(() => recentModeChoice(recentMode))} /> : undefined}
    add={hideUpperTabs && owner ? <button type="button" className="tab-add" aria-label={`New ${words.pane}`} title={`New ${words.pane}`}
      onClick={event => addSessionTab(owner, anchorOf(event))}><Plus size={16} aria-hidden="true" /></button> : undefined}
    onHide={hideUpperTabs ? undefined : hideRecent}
    onContextMenu={event => {
      if (event.defaultPrevented || (event.target as Element | null)?.closest('.layout-switch, .recent-toggle, .tab-add')) return
      event.preventDefault()
      setRecentMenuAt(anchorOf(event))
    }}
    choices={view && <LayoutChoices desk={desk} zoomed={zoomed && multi} onCount={setCount} onSaved={() => setSavedSheet('list')} />}
    strip={<RecentTabs {...recentTabs} fit={sharedTabs || view ? 'scroll' : undefined} hideLabel={hideUpperTabs}
      showSession={prefs.recentShowSession} colors={prefs.colors}
      onReorder={ids => update(current => ({ recentTabs: reorderRecent(current.recentTabs, ids) }))} />} /> : undefined
  return <WordsContext.Provider value={words}><CaptainSender.Provider value={toCaptain}><main ref={shellRef} className={shellClass} data-background={!documentVisible || undefined} data-tablet-panel={tablet && !tabletPanelShown ? 'closed' : undefined}
    data-tablet-overlay={tabletSessionsOverlay || undefined} style={shellStyle} {...lookAttrs}>
    {wide && <DesktopLead panelOpen={desk.sidebar} catchUp={waitCount(visiblePanes, now, prefs.attention)}
      onToggle={() => setDesk({ sidebar: !desk.sidebar })} />}
    {wide && <Rail api={api} screen={home ? 'home' : screen} desk={desk}
      workspace={view && pane && !home && !files && !share ? {
        pane, zoomed: zoomed && multi, onCount: setCount,
        showSession: owner && owner.panes.length > 1 ? { name: owner.name, onOpen: () => showSession(owner) } : undefined,
        recent: { open: recentShown, onToggle: toggleRecent },
        onSplit: direction => void split(direction), setPanels, onSideChat: () => void sideChat(),
        saved: { list: savedLayouts.layouts ?? [], onOpen: openSaved, onSave: () => setSavedSheet('save'), onManage: () => setSavedSheet('list') },
      } : undefined}
      waiting={waitingCount} inboxCount={inbox.length + decisionCount}
      oldest={waiting.length ? { count: waiting.length, onOpen: () => openPane(waiting[0].pane) } : undefined}
      loading={loading} error={error} sessions={scopedSessions} selected={openId} onOpenPane={openPane}
      onScreen={chooseScreen} onLive={openLive} layoutButton={layoutButton}
      onToggleInbox={() => setDesk({ inbox: !desk.inbox })}
      onBacklog={sidebarProps.onBacklog} reminders={sidebarProps.reminders} work={workLinks} captain={sidebarProps.captain} onFactory={() => setFactory(true)}
      usageOpen={planSheet} usageHidden={prefs.sidebarUsageHidden} onUsage={() => setPlanSheet(true)} onSettings={sidebarProps.onSettings} />}
    {tablet && phoneNavigation && <TabletRail api={api} navigation={phoneNavigation} panelOpen={tabletPanelShown} onTogglePanel={toggleTabletPanel}
      catchUp={waitCount(visiblePanes, now, prefs.attention)} sessions={scopedSessions} selected={openId} onOpenPane={openPane}
      onBacklog={sidebarProps.onBacklog} reminders={sidebarProps.reminders} work={workLinks} captain={sidebarProps.captain} onFactory={() => setFactory(true)}
      usageOpen={planSheet} usageHidden={prefs.sidebarUsageHidden} onOpenUsage={() => setPlanSheet(true)} onCloseUsage={() => setPlanSheet(false)} onSettings={sidebarProps.onSettings} />}
    {tabletOverlayShown && <div className="tablet-panel-backdrop" aria-hidden="true" onClick={hideTabletOverlay} />}
    <aside className="sidebar" id={tablet ? 'tablet-sessions' : wide ? 'desktop-sessions' : undefined}>
      <Sidebar {...sidebarProps} compact={compactChrome} onDropStack={view && !home ? moveTabToStack : undefined} />
    </aside>
    <dialog {...drawerModal} className="drawer" aria-label="Sessions" onClick={event => { const box = event.currentTarget.getBoundingClientRect(); if (event.target === event.currentTarget && (event.clientX > box.right || event.clientX < box.left || event.clientY < box.top || event.clientY > box.bottom)) setDrawer(false) }} onClose={() => setDrawerPresent(false)}>{(drawer || drawerPresent) && <Sidebar {...sidebarProps} onSharedUsage={onSharedUsage} onClose={() => setDrawer(false)} />}</dialog>
    {wide && <DesktopTopTabs recent={tabsInTitlebar && !hideUpperTabs ? recentStrip : undefined} columnOrder={columnNames}>
      {tabsInTitlebar ? (hideUpperTabs ? recentStrip : workspaceRow) : undefined}
    </DesktopTopTabs>}
    {pane && <Workspace bare={!view} inert={tabletOverlayShown || undefined} layout={desk} slots={view ? slotPanes : bareSlots} focus={view?.focus ?? (keepBareSlots ? bareDeskFocus : 0)} zoomed={!!view && zoomed && multi}
      tabs={tabsInTitlebar ? undefined : workspaceRow} tabsOnTop={tabsInTitlebar && (!!workspaceRow || (hideUpperTabs && !!recentStrip))}
      onFocus={focusSlot} onLayout={setDesk}
      renderSlot={view ? (target, index, shown) => chatFor(target, shown > 1 || (zoomed && multi) ? {
        index, zoomed, onZoom: toggleZoom, onClose: () => closeSlot(index), onPick: () => setPicking(index),
        onSwapTo: to => swap(index, to),
        onDragStart: event => { event.dataTransfer.setData(DRAG_SLOT, String(index)); event.dataTransfer.effectAllowed = 'move' },
      } : undefined, showDesktopChips) : target => bareChats?.get(target.id)}
      onDropPane={dropPane} onDropSession={dropSession} onDropChat={dropChat} onSwap={swap}
      recent={tabsInTitlebar ? undefined : recentStrip}
      panels={deskView ? hidden => <PanelColumn hidden={hidden} api={api} desk={desk} pane={pane} setPanels={setPanels} renderChat={(id, panel) => { const target = panes.find(item => item.id === id); return target ? chatFor(target, undefined, undefined, panel) : null }}
        renderFiles={(item, onItem) => <Suspense fallback={<PanelLoading label="File manager" />}><Explorer api={api} panes={panes} pane={pane} target={panelTarget} onTarget={() => setPanelTarget(null)} onAddToMessage={addToMessage} onTerminalHere={terminalHere} onPin={pinTarget}
          panel={{ saved: item.folder, start: pane.dir || null, onFolder: folder => onItem({ folder }), onFullScreen: folder => { setFilesTarget({ path: folder }); setScreen('files') } }} /></Suspense>} /> : undefined} />}
    {pane && view && wide && <BrowserFloat api={api} pane={pane} onDock={dockBrowser} onClose={() => { if (hasPanel(panelCols(desk), 'browser')) togglePanelKind(setPanels, 'browser') }} />}
    {showPanel('waiting') && <WaitingPanel api={api} cards={groups.needs} asks={(prefs.attention && (waiting.length || review)) || reminderEntry ? <WaitingBox items={waiting} sessions={sessions} selected={openId} limit={0} sort={waitSort} review={prefs.attention ? review : undefined} reminder={reminderEntry} onOpen={openPane} onDeck={() => setDeck(true)} /> : undefined} edge={lookShown.grid.columns.some(column => (column.top === 'waiting' || column.bottom === 'waiting') && (column.main !== 'sessions' || desk.sidebar))} onOpen={openPane} onUpdate={() => void refresh()} />}
    {showPanel('status') && <StatusColumn groups={groups} panes={scopedPanes} sessions={scopedSessions} selected={openId} onOpen={openPane} />}
    {home && <Home projectSwitch={(wide && desk.sidebar) || (tablet && tabletPanelShown) ? undefined : projectSwitch} api={api} waitsOn={waitsOn} inert={tabletOverlayShown || undefined} groups={groups} asks={waiting} later={later} reminders={reminderEntry} sessions={sessions} sort={waitSort} decisions={decisionsGroup()} decisionCount={decisionCount} hasAgents={hasAgents(panes)} loaded={!!data} loading={loading} error={error} onRetry={() => void refresh()} onOpen={openPane} onMarkRead={markRead} onUpdate={() => void refresh()} onNew={() => setNewSession({})} onMenu={showSessions} onBacklog={() => setBacklog({ mode: 'sheet' })} />}
    {noTerminal && <NoTerminal inert={tabletOverlayShown || undefined} loaded={!!data} loading={loading} error={error} onRetry={() => void refresh()} onMenu={showSessions} />}
    {files && <Suspense fallback={<PanelLoading label="Files" />}><Explorer api={api} panes={panes} pane={pane} target={filesTarget} onTarget={() => setFilesTarget(null)} onAddToMessage={addToMessage} onTerminalHere={terminalHere} onPin={pinTarget} onSplit={filesBeside} /></Suspense>}
    {(share || shareOpened) && <Suspense fallback={share && <PanelLoading label="Share" cover={!wide} />}><Share active={share} inert={tabletOverlayShown || undefined} openShare={() => chooseScreen('share')} wide={wide} onAddToMessage={wide ? addToMessage : pane ? paths => {
      appendMentions(pane, paths)
      choosePhoneScreen('chats', setScreen)
    } : undefined} /></Suspense>}
    {phoneFiles && <Suspense fallback={<PanelLoading label="Files" cover />}><ExplorerPhone api={api} inert={tabletOverlayShown || undefined} target={filesTarget?.path ?? null} onTarget={() => setFilesTarget(null)} onPin={pinTarget} chatName={pane ? (pane.pane_name || owner?.name || pane.label) : undefined}
      onAddToChat={pane ? paths => {
        // "Add to chat": append @~/path to the open chat's unsent draft, then go back to the chat.
        appendMentions(pane, paths)
        choosePhoneScreen('chats', setScreen)
        setNotice(paths.length === 1 ? `Added ${paths[0]} to the message.` : `Added ${paths.length} paths to the message.`)
      } : undefined} /></Suspense>}
    {!showStatusChips && agentControl()}
    {!showStatusChips && pinsControl()}
    {!tablet && phoneNavigation && <PhoneTabs {...phoneNavigation} />}
    {browserSheet && pane && !browserInWindow && <BrowserSheet api={api} pane={pane} onClose={() => setBrowserSheet(false)} />}
    {reviewing && <Suspense fallback={<Loading as="div" className="lazy-float" label="Opening lessons review…" />}><LessonsReview api={api} onClose={() => { setReviewing(false); void refreshReview() }} /></Suspense>}
    {cleanup && <Suspense fallback={<Loading as="div" className="lazy-float" label="Opening clean-up…" />}><CleanUp api={api} onClose={() => setCleanup(false)} /></Suspense>}
    {deck && <ActionDeck api={api} items={deckCards} sessions={sessions} review={review} onOpen={openPane} onClose={() => setDeck(false)} onUpdate={() => void refresh()} />}
    {liveMode && <Suspense fallback={<Loading as="div" className="lazy-float" label={`Opening ${ASSISTANT}…`} />}><Live api={api} panes={panes} sessions={sessions} visibleSidebarTab={visibleSidebarTab} home={groups} chatsLoading={loading} attention={{ asks: waiting, count: waitingCount }} selected={pane} acts={prefs.fridayActs} onShowPane={onShowPane} onShowSession={onShowSession} commands={view ? commands.filter(item => !item.label.includes('Live mode')) : []} onClose={() => setLive(false)} onBacklog={() => setBacklog({ mode: 'sheet' })} onPage={() => setFridayPage(true)} reveal={liveReveal} from={liveFrom} /></Suspense>}
    {fridayPage && <Suspense fallback={<Loading as="div" className="lazy-float" label={`Opening the ${ASSISTANT} page…`} />}><FridayPage api={api} calling={liveMode} onCall={() => { setFridayPage(false); openLive() }} onClose={() => setFridayPage(false)} /></Suspense>}
    {view && <Inbox api={api} items={inbox} sessions={scopedSessions} selected={openId} open={desk.inbox} decisions={decisionsGroup(true)} decisionCount={decisionCount} onToggle={() => { if (!home) setDesk({ inbox: !desk.inbox }) }} onOpen={openPane} onUpdate={() => void refresh()} />}
    {panelsOn && <PanelHandles grid={fitLayout.grid} closed={panelsClosed}
      onSize={(key, size) => update(current => { const sizes = { ...current.panelSizes[lookId] }; if (size === null) delete sizes[key]; else sizes[key] = size; return { panelSizes: { ...current.panelSizes, [lookId]: sizes } } })}
      onClose={name => { if (name === 'sessions') setDesk({ sidebar: false }); else if (name === 'inbox') setDesk({ inbox: false }); else update(current => ({ panelsClosed: { ...current.panelsClosed, [lookId]: [...new Set([...(current.panelsClosed[lookId] ?? []), name])] } })) }}
      onOpen={name => update(current => ({ panelsClosed: { ...current.panelsClosed, [lookId]: (current.panelsClosed[lookId] ?? []).filter(item => item !== name) } }))} />}
    {view && picking !== null && picking < view.slots.length && <SlotPicker index={picking} sessions={sortByPrefs(sessions, prefs.order).filter(item => !isArchived(item, prefs.archived))} slots={view.slots} onPane={id => { showInSlot(id, picking); setPicking(null) }} onSession={target => { showSession(target); setPicking(null) }} onClose={() => setPicking(null)} />}
    {project && sessions.some(item => item.id === project.session && (!project.group || item.groups?.some(group => group.id === project.group))) && <ProjectSheet key={`${project.session}/${project.group ?? ''}`} api={api} session={sessions.find(item => item.id === project.session)!} group={project.group ? sessions.find(item => item.id === project.session)!.groups?.find(item => item.id === project.group) : undefined} mark={marks[project.session]} pin={project.pin} onChanged={() => { loadMarks(); void refresh() }} onOpenPane={id => { if (onShowPane(id)) void openNewPane(id) }} onStartPane={id => openNewPane(id)} onClose={() => setProject(null)} />}
    {backlog && <Suspense fallback={<Loading as="div" className="lazy-float" label="Opening backlog…" />}><BacklogSheet project={projectScope.name} api={api} panes={panes} onOpenPane={openPane} page={backlog.mode === 'page'} query={backlog.query} onHold={holdBacklog}
      onResize={() => setBacklog({ ...backlog, mode: backlog.mode === 'page' ? 'sheet' : 'page' })} onClose={() => setBacklog(null)} /></Suspense>}
    {remindersOpen && <RemindersSheet api={api} polled={reminderList} panes={panes} tabsReady={!!data} current={panes.find(item => item.id === openId)} onOpenPane={openPane}
      onOpenItem={query => setBacklog({ mode: 'page', query })} onClose={() => { setRemindersOpen(false); setReminderFocus(null) }} focus={reminderFocus ?? undefined}
      onOpenWith={(target, context) => {
        // The reminder goes into the tab's message box, never sent: the user reads it and decides.
        // The cached chat keys the draft only while it is still the tab's conversation (not after /clear).
        const cached = chatCache.get(target.id)
        const chat = cached && (cached.sleeping?.thread ?? cached.thread ?? null) === (target.sleeping?.thread ?? target.thread ?? null) ? cached : target
        setDraft(chatDraftKey(target.id, chat), current => current.includes(context) ? current : mergeDraftText(current, context))
        openPane(target)
        setNotice(`Added the reminder to the message for ${paneTitle(target)}. Nothing is sent.`)
      }}
      onOpenNew={(id, note) => { setNotice(note); void openNewPane(id).catch(error => setNotice(errorText(error))) }} />}
    {backlogAdd && <Suspense fallback={<Loading as="div" className="lazy-float" label="Opening backlog…" />}><BacklogAddSheet key={backlogAdd.text} api={api} text={backlogAdd.text} pane={backlogAdd.pane} onClose={() => setBacklogAdd(null)} onAdded={setNotice} /></Suspense>}
    {settings && <Suspense fallback={<Loading as="div" className="lazy-float" label="Opening settings…" />}><Settings key={String(settings)} api={api} prefs={prefs} update={update} rejectedZone={rejectedZone} onReload={reload} onClose={() => setSettings(false)} onOpenUsage={() => { setSettings(false); setPlanSheet(true) }} start={settings === true ? undefined : settings || undefined} /></Suspense>}
    {!settings && <TrialBar onRevert={revertLook} />}
    {tabTask && <NewTask api={api} pane={tabTask.pane} at={tabTask.at} micOk={!prefs.voiceOff} chime={prefs.voiceSound} mainModel={prefs.mainModel} onClose={() => setTabTask(null)}
      onEmpty={() => { const target = tabTask.pane; setTabTask(null); void split('right', target) }}
      onCreated={(_id, made, warning) => { setTabTask(null); void refresh(); if (warning || made) setNotice([warning, made && worktreeNotice(made)].filter(Boolean).join(' ')) }}
      onOpen={item => { setTabTask(null); void refresh(); openPane(item) }} onMoved={item => { setTabTask(null); void refresh(); openPane(item) }} />}
    {newSession && <NewTask kind="session" api={api} at={newSession.at} micOk={!prefs.voiceOff} chime={prefs.voiceSound} mainModel={prefs.mainModel} taken={sessions.map(item => item.name)}
      onClose={() => setNewSession(false)} onCreated={() => setNewSession(false)} onOpen={item => { setNewSession(false); void refresh(); openPane(item) }}
      onSession={(created, made, warning) => { setNewSession(false); void refresh(); openPane(created); if (warning || made) setNotice([warning, made && worktreeNotice(made)].filter(Boolean).join(' ')) }} />}
    {newStack && (() => {
      const owner = sessions.find(item => item.id === newStack.pane.tmux_session)
      return owner && <NewTask kind="stack" api={api} pane={newStack.pane} session={owner} at={newStack.at} micOk={!prefs.voiceOff} chime={prefs.voiceSound} mainModel={prefs.mainModel}
        onClose={() => setNewStack(null)} onStack={() => { setNewStack(null); void refresh() }}
        onCreated={(id, made, warning) => { setNewStack(null); update(current => ({ selected: id, lastPane: { ...current.lastPane, [owner.id]: id } })); void refresh(); if (warning || made) setNotice([warning, made && worktreeNotice(made)].filter(Boolean).join(' ')) }}
        onOpen={item => { setNewStack(null); void refresh(); openPane(item) }} />
    })()}
    {actionSession && pane && <SessionActions mainModel={prefs.mainModel} key={`${actionSession.id}-${actionsDelete}`} tabCount={panes.filter(item => item.tmux_session === actionSession.id).length} startDelete={actionsDelete} at={actionsDelete ? undefined : menuAt} place={placeFor(actionSession.panes[0].id, actionSession)} api={api} session={actionSession} pane={actionSession.panes.find(item => item.id === pane.id)?.id ?? actionSession.panes[0].id} pinned={prefs.pinned.includes(actionSession.id)} archived={isArchived(actionSession, prefs.archived)} canMoveUp={ordered.indexOf(actionSession.id) > 0} canMoveDown={ordered.indexOf(actionSession.id) < ordered.length - 1} targets={moveTargets} marks={marks} onMarks={loadMarks}
      onNewTab={tablet && !drawer ? at => { setActions(null); addSessionTab(actionSession, at) } : undefined}
      onTabActions={tablet && !drawer && actionSession.panes.length === 1 && actionSession.panes[0].agent !== 'shell'
        ? () => { setActions(null); sidebarProps.onPaneActions(actionSession.panes[0]) } : undefined}
      onPin={() => update(current => ({ pinned: current.pinned.includes(actionSession.id) ? current.pinned.filter(id => id !== actionSession.id) : [...current.pinned, actionSession.id] }))}
      onArchive={() => update(toggleArchive(actionSession))}
      color={prefs.colors?.[actionSession.id]} onColor={color => update(current => ({ colors: withColor(current.colors, actionSession.id, color) }))}
      groups={prefs.groups} group={prefs.groupOf?.[actionSession.id]}
      onGroup={(group, created) => update(current => ({ groups: created ? [...current.groups, created] : current.groups, groupOf: withGroup(current.groupOf, actionSession.id, group?.id), ...current.groupBy === 'custom' || !group ? {} : { groupBy: 'custom' as const } }))}
      onMove={step => move(actionSession.id, step)} onProject={() => { setActions(null); setProject({ session: actionSession.id }) }} onClose={() => setActions(null)} onDone={(newPane, direction) => { setActions(null); if (newPane) void openNewPane(newPane, direction); else void refresh() }} />}
    {stackMenuView}
    {paneActions && panes.find(item => item.id === paneActions) && (() => { const target = panes.find(item => item.id === paneActions)!; const shown = sessions.find(item => item.id === target.tmux_session); const archived = isTabArchived(target, prefs.archivedTabs) || (!!shown && shown.panes.length <= 1 && isArchived(shown, prefs.archived)); return <PaneActions key={`${target.id}-${paneClose}`} startClose={!!paneClose} onRemoveRecent={paneClose === 'recent' ? () => { removeFromRecent(target.id); setPaneActions(null) } : undefined} drafts={prefs.drafts} onNotice={setNotice} tabFit={sharedTabs && !hideUpperTabs ? tabFit : undefined} tabMoves={tabMoves(target, shown)} onSelect={() => { setTabPick(stamp({ ids: [target.id], anchor: target.id }, paneThreads)); setChoosing(true) }} api={api} mainModel={prefs.mainModel} panes={panes} tabCount={panes.filter(item => item.tmux_session === target.tmux_session).length} archived={archived} onArchive={() => archived ? restoreTab(target) : archiveTab(target)} pane={target} color={prefs.colors?.[target.id]} onColor={color => update(current => ({ colors: withColor(current.colors, target.id, color) }))} at={menuAt} place={placeFor(target.id)} session={shown} targets={moveTargets} onClose={() => setPaneActions(null)} onFork={() => { setPaneActions(null); void fork(target) }} onDone={(newPane, direction) => { setPaneActions(null); if (newPane) void openNewPane(newPane, direction); else void refresh() }} /> })()}
    {recentMenuAt && <PopMenu at={recentMenuAt} label="Recent tabs mode" onClose={() => setRecentMenuAt(null)}>
      <div className="action-list" role="menu" aria-label="Recent tabs mode">
        <MenuRadios label="Show recent tabs as" options={RECENT_MODES} value={prefs.recentMode}
          onChange={recentMode => { update(() => recentModeChoice(recentMode)); setRecentMenuAt(null) }} />
        <hr />
        <button type="button" role="menuitemcheckbox" aria-checked={prefs.recentShowSession}
          onClick={() => { update(current => ({ recentShowSession: !current.recentShowSession })); setRecentMenuAt(null) }}>
          <Check size={16} aria-hidden="true" style={{ visibility: prefs.recentShowSession ? 'visible' : 'hidden' }} />Show session name
        </button>
      </div>
    </PopMenu>}
    {(choosing || tabPick.ids.length > 0) && <TabSelectionBar api={api} panes={panes} drafts={prefs.drafts} sessions={sessions} ids={tabPick.ids} threads={tabPick.threads} choosing={choosing} mainModel={prefs.mainModel} onKeep={ids => setTabPick(current => ({ ids, anchor: ids[0] ?? null, threads: current.threads }))} onClear={clearPick} onDone={() => void refresh()} />}
    {resume && <ResumeChat api={api} chat={resume} sessions={sessions} onClose={() => setResume(null)} onOpened={id => { setResume(null); openById(id) }} />}
    {notice && <div className="toast app-toast" role="status">{notice}</div>}
    {planSheet && !tablet && <PlanUsage api={api} onClose={() => setPlanSheet(false)} />}
    {menu === 'commands' && <CommandMenu sessions={sortByPrefs(sessions, prefs.order).filter(item => !isArchived(item, prefs.archived))} seen={prefs.seen} selected={readingId} slots={view && multi ? view.slots : []} commands={commands} onPane={target => openPane(target, 'chats', true)} onSession={target => showSession(target, true)} onClose={() => setMenu(null)} groups={prefs} stacks={data?.groups} backlog={menuBacklog} work={menuWork} create={quick.create}
      layouts={view && savedLayouts.layouts ? { list: savedLayouts.layouts, panes, open: openSaved } : undefined} />}
    {savedSheet && view && <Suspense fallback={<Loading as="div" className="lazy-float" label="Opening saved layouts…" />}><SavedLayoutsSheet saved={savedLayouts} panes={panes} current={shownSnap} saving={savedSheet === 'save'} onOpen={openSaved} onClose={() => setSavedSheet(null)} /></Suspense>}
    {quick.toast}
    {menu === 'shortcuts' && <Shortcuts onClose={() => setMenu(null)} />}
    <UndoCenter api={api} onChanged={() => void refresh()} history={undoHistory} onHistory={setUndoHistory} current={pane?.id}
      onOpenPane={id => { const target = panes.find(item => item.id === id); if (target) openPane(target, 'chats'); else openById(id) }} />
    {workSheet && <Suspense fallback={<Loading as="div" className="lazy-float" label="Opening work board…" />}><WorkSheet api={api} board={work.data} error={work.error} panes={panes} answers={decisionAnswers} start={workSheet} find={workFind} onRefresh={work.refresh} onOpen={openPane} onClose={() => { setWorkSheet(false); setWorkFind(undefined) }}
      onBacklog={query => setBacklog({ mode: 'page', query })} /></Suspense>}
    {factory && <Suspense fallback={<Loading as="div" className="lazy-float" label="Opening factory…" />}><Factory api={api} panes={data ? panes : undefined} panesLoaded={data !== undefined} sessions={sessions} groups={data?.groups} board={work.data} onOpen={openPane} onRefresh={() => { void refresh(); work.refresh() }} onOpenLive={openLive} onClose={closeFactory} /></Suspense>}
    {agentsPage && <AgentsPage api={api} sessions={agentsPage === 'message' ? sessions : scopedSessions} seen={prefs.seen} selected={readingId} onOpen={openPane} onMarkRead={markRead} startMessaging={agentsPage === 'message'} onClose={() => setAgentsPage(false)} />}
    {updated && !updateDismissed && <UpdateReadyBanner
      release={updateVersion ? updateRelease : null}
      updates={updateItems}
      versionLabel={updateVersion}
      onDetails={() => { if ((!updateRelease || !updateItems) && !updateReleaseLoading) loadUpdateRelease(); setReleaseNotesOpen(true) }}
      onReload={reload}
      onDismiss={() => setUpdateDismissed(true)} />}
    {releaseNotesOpen && <ReleaseNotesDialog
      open={releaseNotesOpen}
      release={updateVersion ? updateRelease : null}
      updates={{ title: 'Changes in this update', items: (updateItems ?? []).filter(item => !updateVersion || !item.released) }}
      emptyText={updateVersion ? undefined : updateItems ? 'This update has internal changes only. It lists nothing that you would notice.' : 'The list of changes did not load. Close this and open Details again.'}
      loading={updateReleaseLoading}
      actionLabel="Reload now"
      onAction={reload}
      onClose={() => setReleaseNotesOpen(false)} />}
    {(!updated || updateDismissed) && !!data?.auto_resume?.failed && <AutoResumeNotice api={api} data={data.auto_resume} onChange={refresh} />}
  </main></CaptainSender.Provider></WordsContext.Provider>
}
export default App

/** Holds a screen's place while its chunk loads (B26): same surface and position as the screen, with one Loading line. */
function PanelLoading({ label, cover = false }: { label: string; cover?: boolean }) {
  return <section className={cover ? 'lazy-panel cover' : 'lazy-panel'} aria-label={label}><Loading label={`Loading ${label}…`} /></section>
}
