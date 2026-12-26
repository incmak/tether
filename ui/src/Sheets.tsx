import { TaskClose } from './TaskClose'
import { canMoveInto, doneByLabel, moveIntoTask, taskChildren } from './taskTree'
import { Bone, Skeleton } from './Skeleton'
import { useWords, count } from './words'
import { TAB_START_TIMEOUT } from './backlogSend'
import { useEffect, useState } from 'react'
import { Cable, SquareTerminal, FolderInput, Eye, Archive, ListChecks, ArchiveRestore, ArrowDown, ArrowLeft, ArrowRight, BookMarked, ArrowUp, Bell, Check, Columns2, GitFork, Layers, LayoutDashboard, Merge, ArrowRightLeft, Moon, Plus, PanelBottom, PanelRight, PenTool, Pencil, Pin, PinOff, Shapes, Rows2, Square, Sun, Sunrise, Trash2, Network, X } from 'lucide-react'
import { ColorRow, GroupPicker } from './Organize'
import type { SessionGroup, TagColor } from './Organize'
import { ReviewLinkPicker } from './ReviewLinks'
import { ListSearch } from './ListSearch'
import { useListSearch } from './listSearch'
import { CoordinatorPicker, canCoordinate, coordinatorLabel } from './Coordinator'
import { SelectMenu } from './SelectMenu'
import { SESSION_NAME, SESSION_NAME_HELP, canFork, creditsLabel, errorText, usageLabel } from './api'
import type { Api, Catalog, Footer, Pane, PastChat } from './api'
import { closeTab } from './tabSelection'
import { keepAwake, localSleepVeto, sleepNotice, sleepTab, wakeNotice, wakeTab } from './sleep'
import { loadCatalog } from './Suggest'
import { chatSlug, resumeChat } from './ChatPicker'
import { useModal, usePopover } from './hooks'
import type { Anchor } from './hooks'
import { AgentIcon, PANE_ICONS, agentNames, paneTitle, shownIndex } from './Sidebar'
import type { Session } from './Sidebar'
import { KeepChoice, keepNeeded } from './Project'
import type { Keep, ProjectMarks } from './Project'
import { CopyNames } from './CopyNames'
import { NewGroup, SuggestStacks, TabGroupPicker } from './Groups'
import { TabFitMenu } from './TabMenus'
import type { TabFitChoice } from './TabMenus'
import type { MainModel } from './prefs'
import { placeName } from './groups'
import { fmtDateTime, useTetherZone } from './zone'

type PaneLevel = 'all' | 'important' | 'urgent' | 'off'
type Delivery = 'sound' | 'silent' | 'off'
type Priority = 'urgent' | 'important' | 'low'
interface PushConfig { supported: boolean; publicKey: string; muted?: string[]; levels?: Record<string, PaneLevel>; delivery?: Record<Priority, Delivery> }
const PANE_LEVELS: [PaneLevel, string][] = [['all', 'All'], ['important', 'Important and urgent'], ['urgent', 'Urgent only'], ['off', 'Off']]

// Pane notification submenu. Hidden when this browser has no push subscription.
export function MuteItem({ api, pane, disabled = false }: { api: Api; pane: string; disabled?: boolean }) {
  const [level, setLevel] = useState<PaneLevel | null>(null)
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    if (!('serviceWorker' in navigator) || !('PushManager' in window)) return
    let live = true
    Promise.all([navigator.serviceWorker.ready.then(registration => registration.pushManager.getSubscription()), api<PushConfig>('push/config')])
      .then(([subscription, config]) => { if (live) setLevel(subscription ? config.levels?.[pane] ?? ((config.muted ?? []).includes(pane) ? 'off' : 'all') : null) }, () => {})
    return () => { live = false }
  }, [api, pane])
  if (level === null) return null
  async function choose(next: PaneLevel) {
    setBusy(true); setError('')
    try { const result = await api<{ levels: Record<string, PaneLevel> }>('push/level', { session: pane, level: next }); setLevel(result.levels[pane] ?? 'all') }
    catch (failure) { setError(errorText(failure)) } finally { setBusy(false) }
  }
  return <>
    <button type="button" aria-expanded={open} disabled={disabled || busy} onClick={() => setOpen(!open)}><Bell size={16} />Notifications</button>
    {open && <div className="notification-levels" role="group" aria-label="Pane notifications">
      {PANE_LEVELS.map(([value, label]) => <button type="button" key={value} aria-pressed={level === value} disabled={disabled || busy} onClick={() => void choose(value)}><span>{label}</span>{level === value && <Check size={16} />}</button>)}
    </div>}
    {error && <p className="error" role="alert">{error}</p>}
  </>
}


export function Usage({ footer, onClose }: { footer: Footer; onClose: () => void }) {
  useTetherZone()
  const modal = useModal(true, onClose)
  const context = footer.context
  const credits = creditsLabel(footer.credits)
  return <dialog {...modal} className="sheet" aria-labelledby="usage-title">
    <div className="sheet-heading"><h2 id="usage-title">Usage</h2><button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button></div>
    {footer.model && <p className="sheet-sub">{footer.model}{footer.effort && ` · ${footer.effort}`}{footer.tier && ` · ${footer.tier}`}</p>}
    <div className="usage-detail">
      {context && <div className="usage-row"><div><strong>Context</strong><span>{context.percent.toFixed(1)}% used · {(100 - context.percent).toFixed(1)}% left</span></div>
        {context.tokens != null && context.limit != null && <small>{context.tokens.toLocaleString()} / {context.limit.toLocaleString()} tokens</small>}</div>}
      {footer.windows?.map(window => <div className="usage-row" key={window.label}><div><strong>{window.name ?? usageLabel(window.label)}</strong><span>{window.percent}% used</span></div>
        <div className="meter-bar" role="meter" aria-label={`${window.name ?? usageLabel(window.label)} used`} aria-valuenow={window.percent} aria-valuemin={0} aria-valuemax={100}><span style={{ width: `${Math.max(0, Math.min(100, window.percent))}%` }} /></div>
        {window.resets_at != null && <small>Resets {fmtDateTime(window.resets_at * 1000)}</small>}</div>)}
      {credits && <dl className="info-list"><div><dt>Credits</dt><dd>{credits}</dd></div></dl>}
    </div>
  </dialog>
}

/** Desktop workspace moves for a pane or session: each one is there only when it fits the current layout. */
export interface Place { here?: () => void; right?: () => void; below?: () => void; all?: () => void }

function PlaceItems({ place, pending, onClose }: { place: Place | undefined; pending: boolean; onClose: () => void }) {
  if (!place || !(place.here || place.right || place.below || place.all)) return null
  const item = (run: (() => void) | undefined, icon: React.ReactNode, label: string) => run && <button disabled={pending} onClick={() => { run(); onClose() }}>{icon}{label}</button>
  return <>
    <p className="action-label">Show in this window</p>
    {item(place.all, <LayoutDashboard size={18} />, 'Show all panes')}
    {item(place.here, <Square size={18} />, 'Show in the focused slot')}
    {item(place.right, <PanelRight size={18} />, 'Open to the right')}
    {item(place.below, <PanelBottom size={18} />, 'Open below')}
    <hr />
    <p className="action-label">tmux</p>
  </>
}

/** The keyboard path for drag to merge: a list of the other sessions to choose from. */
function SessionPicker({ label, targets, pending, extra, onPick, onCancel }: { label: string; targets: Session[]; pending: boolean; extra?: React.ReactNode; onPick: (target: Session) => void; onCancel: () => void }) {
  const search = useListSearch(targets, target => [target.name, target.dir, ...target.panes.map(paneTitle)])
  const { shown, query, setQuery, input, setList, listKeys, searchable } = search
  return <div role="group" aria-label={label} data-ui-label="Session picker">
    <p className="action-label">{label}</p>
    <ListSearch search={search} label="Find a session" noun="sessions" pick />
    {!targets.length && !extra && <p className="hint">There is no other session.</p>}
    {!!targets.length && !shown.length && <p className="hint list-search-none">No session matches “{query.trim()}”. <button type="button" className="link-button" onClick={() => { setQuery(''); input?.focus() }}>Clear search</button></p>}
    <div ref={setList} className="action-list" onKeyDown={listKeys}>
      {shown.map((target, at) => <button key={target.id} autoFocus={!searchable && at === 0} disabled={pending} onClick={() => onPick(target)}>{target.name}<small>{target.panes.length === 1 ? '1 pane' : `${target.panes.length} panes`}</small></button>)}
      {extra}
      <hr />
      <button data-search-skip disabled={pending} onClick={onCancel}>Cancel</button>
    </div>
  </div>
}

function TaskMovePicker({ pane, targets, pending, onPick, onBack }: { pane: Pane; targets: Pane[]; pending: boolean; onPick: (target: Pane) => void; onBack: () => void }) {
  const search = useListSearch(targets, target => [paneTitle(target), target.label, target.dir])
  const { shown, query, setQuery, input, setList, listKeys } = search
  return <>
    <p className="hint">Move {paneTitle(pane)} into a task in this stack.</p>
    <ListSearch search={search} label="Find a task" noun="tasks" pick />
    {!targets.length ? <p className="hint">There are no other tasks in this stack.</p>
      : !shown.length && <p className="hint list-search-none">No task matches “{query.trim()}”. <button type="button" className="link-button" onClick={() => { setQuery(''); input?.focus() }}>Clear search</button></p>}
    <div ref={setList} className="action-list" onKeyDown={listKeys}>
      {shown.map(target => <button key={target.id} type="button" disabled={pending} onClick={() => onPick(target)}><FolderInput size={18} aria-hidden="true" />{paneTitle(target)}</button>)}
      <div className="sheet-buttons"><button type="button" className="secondary" data-search-skip disabled={pending} onClick={onBack}>Back</button></div>
    </div>
  </>
}

/** A sheet on the phone; a popover at `at` on the desktop. The popover closes on Esc or a click outside it. */
export function useActionsDialog(at: Anchor | undefined, close: () => void) {
  const modal = useModal(true, close)
  const popover = usePopover(modal.ref, at, close)
  return { ...modal, ...popover, className: at ? 'sheet popover' : 'sheet' }
}

export function SessionActions({ api, session, tabCount, pane, pinned, archived, canMoveUp, canMoveDown, startDelete = false, at, place, targets, marks, onMarks, onPin, onArchive, onMove, onProject, onDone, onClose, color, onColor, groups = [], group, onGroup, mainModel, onNewTab, onTabActions }: {
  mainModel?: MainModel
  color?: string; onColor?: (color: TagColor | null) => void; groups?: SessionGroup[]; group?: string; onGroup?: (group: SessionGroup | null, created?: SessionGroup) => void
  api: Api; session: Session; tabCount: number; pane: string; pinned: boolean; archived: boolean; canMoveUp: boolean; canMoveDown: boolean; startDelete?: boolean; at?: Anchor; place?: Place; targets: Session[]; marks?: ProjectMarks; onMarks?: () => void
  onNewTab?: (at: Anchor) => void; onTabActions?: () => void
  onPin: () => void; onArchive: () => void; onMove: (step: -1 | 1) => void; onProject: () => void; onDone: (newPane?: string, direction?: 'right' | 'down') => void; onClose: () => void
}) {
  const words = useWords()
  const [renaming, setRenaming] = useState(false)
  const [confirming, setConfirming] = useState(startDelete)
  // "Merge into…": choose a session, then confirm, as a drop of the whole session asks first.
  const [merging, setMerging] = useState<Session | 'pick' | null>(null)
  const [grouping, setGrouping] = useState(false)
  const [stacking, setStacking] = useState(false)
  const [keep, setKeep] = useState<Keep | null>(null)  // which project a merge keeps, when both sessions have one
  const [name, setName] = useState(session.name)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const dialog = useActionsDialog(at, () => { if (!pending) onClose() })
  async function run(action: () => Promise<string | undefined>, direction?: 'right' | 'down') {
    setPending(true); setError('')
    try { onDone(await action(), direction) } catch (failure) { setError(errorText(failure)); onMarks?.() } finally { setPending(false) }
  }
  const rename = (event: React.FormEvent) => {
    event.preventDefault()
    const clean = name.trim()
    if (!SESSION_NAME.test(clean)) { setError(SESSION_NAME_HELP); return }
    // A busy agent keeps its own name: say so, and keep the sheet open.
    void (async () => {
      setPending(true); setError('')
      try {
        const target = session.panes.find(item => item.id === pane)
        const saved = await api<{ note?: string }>('rename', { pane, name: clean, thread: target?.thread, holdEpoch: target?.holdEpoch })
        if (saved.note) setError(`Saved. ${saved.note}`); else onDone(undefined)
      }
      catch (failure) { setError(errorText(failure)); onMarks?.() } finally { setPending(false) }
    })()
  }
  const split = (direction: 'right' | 'down') => run(async () => (await api<{ pane: string }>('split', { session: pane, direction })).pane, direction)
  return <dialog {...dialog} aria-labelledby="actions-title">
    <div className="sheet-heading"><h2 id="actions-title">{session.name}</h2>{!at && <button type="button" className="icon-button" aria-label="Close" disabled={pending} onClick={onClose}><X /></button>}</div>
    <p className="sheet-sub">{count(words, tabCount)} · {session.dir}</p>
    {stacking
      ? <SuggestStacks api={api} session={session} mainModel={mainModel} onBack={() => setStacking(false)} onDone={() => onDone(undefined)} />
      : grouping && onGroup
      ? <GroupPicker groups={groups} value={group} onPick={(picked, created) => { onGroup(picked, created); onClose() }} onBack={() => setGrouping(false)} />
      : merging === 'pick'
      ? <SessionPicker label={`Merge ${session.name} into`} targets={targets.filter(target => target.id !== session.id)} pending={pending} onPick={target => { setKeep(null); setMerging(target) }} onCancel={() => setMerging(null)} />
      : merging
      ? <div className="confirm-box" role="alertdialog" aria-labelledby="merge-session-title">
          <p id="merge-session-title"><strong>Merge {session.name} into {merging.name}?</strong> {tabCount === 1 ? `Its ${words.pane} moves` : `Its ${count(words, tabCount)} move`} there, and {session.name} closes.</p>
          {keepNeeded(marks, session.id, merging.id) && <KeepChoice source={session} target={merging} value={keep} disabled={pending} onChange={setKeep} />}
          <div className="sheet-buttons"><button type="button" className="secondary" autoFocus disabled={pending} onClick={() => setMerging('pick')}>Cancel</button><button type="button" className="primary" disabled={pending || (keepNeeded(marks, session.id, merging.id) && !keep)} onClick={() => void run(async () => { await api('merge', { kind: 'session', source: session.id, target: merging.id, ...(keep && { keep }) }); return undefined })}>{pending ? 'Merging…' : 'Merge'}</button></div>
        </div>
      : confirming
      ? <div className="confirm-box" role="alertdialog" aria-labelledby="delete-session-title">
          <p id="delete-session-title"><strong>Delete {session.name}?</strong> This ends {tabCount === 1 ? `its ${words.pane}` : `all ${count(words, tabCount)}`} and stops anything running in them. You cannot undo this.</p>
          <div className="sheet-buttons"><button type="button" className="secondary" disabled={pending} onClick={() => setConfirming(false)}>Cancel</button><button type="button" className="danger" disabled={pending} onClick={() => void run(async () => { await api('tmux-sessions', { session: session.id }, undefined, 'DELETE'); return undefined })}>{pending ? 'Deleting…' : 'Delete session'}</button></div>
        </div>
      : renaming
      ? <form className="rename-form" onSubmit={rename}>
          <label htmlFor="rename-input">New name</label>
          <input id="rename-input" autoFocus value={name} maxLength={64} disabled={pending} autoComplete="off" onChange={event => setName(event.target.value)} />
          <p className="hint">This renames the tmux session too.</p>
          <div className="sheet-buttons"><button type="button" className="secondary" disabled={pending} onClick={() => setRenaming(false)}>Cancel</button><button className="primary" disabled={pending}>{pending ? 'Renaming…' : 'Rename'}</button></div>
        </form>
      : <div className="action-list">
          {onNewTab && <button disabled={pending} onClick={event => {
            const box = event.currentTarget.getBoundingClientRect()
            onNewTab({ x: box.left, y: box.bottom + 6 })
          }}><Plus size={18} />{words.newRight}…</button>}
          {onTabActions && <button disabled={pending} onClick={onTabActions}><Square size={18} />{words.Pane} actions…</button>}
          {onColor && <ColorRow value={color} disabled={pending} onChange={onColor} />}
          <button disabled={pending} onClick={() => { onPin(); onClose() }}>{pinned ? <PinOff size={18} /> : <Pin size={18} />}{pinned ? 'Unpin' : 'Pin to top'}</button>
          <button disabled={pending} onClick={() => { onArchive(); onClose() }}>{archived ? <ArchiveRestore size={18} /> : <Archive size={18} />}{archived ? 'Restore from archive' : 'Archive'}</button>
          <button disabled={pending} onClick={() => setRenaming(true)}><Pencil size={18} />Rename</button>
          <CopyNames pane={session.panes.find(item => item.id === pane) ?? session.panes[0]} disabled={pending} onCopied={onClose} />
          <button disabled={pending} onClick={onProject}><BookMarked size={18} />Project…</button>
          {onGroup && <button disabled={pending} onClick={() => setGrouping(true)}><FolderInput size={18} />{group && groups.some(item => item.id === group) ? `Group: ${groups.find(item => item.id === group)!.name}` : 'Add to group…'}</button>}
          <button disabled={pending || !canMoveUp} onClick={() => onMove(-1)}><ArrowUp size={18} />Move up</button>
          <button disabled={pending || !canMoveDown} onClick={() => onMove(1)}><ArrowDown size={18} />Move down</button>
          <button disabled={pending} onClick={() => setMerging('pick')}><Merge size={18} />Merge into…</button>
          {session.panes.length > 1 && <button disabled={pending} onClick={() => setStacking(true)}><Layers size={18} aria-hidden="true" />Suggest stacks…</button>}
          <hr />
          <PlaceItems place={place} pending={pending} onClose={onClose} />
          <button disabled={pending} onClick={() => void split('right')}><Columns2 size={18} />{words.newRight}{words.tmux && <kbd>Ctrl-b %</kbd>}</button>
          <button disabled={pending} onClick={() => void split('down')}><Rows2 size={18} />{words.newBelow}{words.tmux && <kbd>Ctrl-b "</kbd>}</button>
          <hr />
          <button className="danger-item" disabled={pending} onClick={() => setConfirming(true)}><Trash2 size={18} />Delete session</button>
        </div>}
    {error && <p className="error" role="alert">{error}</p>}
  </dialog>
}

/** tab-channel's answer when the person must decide. Nothing changed; the same request with confirmed: token switches once. */
interface SwitchAsk { status: 'confirm'; reasons: string[]; token: string; changed?: boolean }

export function PaneActions({ api, session, tabCount, archived, pane, panes, at, place, targets, onArchive, onFork, onDone, onClose, color, onColor, mainModel, startClose = false, onRemoveRecent, onSelect, tabFit, tabMoves, drafts, onNotice }: {
  mainModel?: MainModel
  startClose?: boolean  // the × on a tab opens this sheet at the close question; Cancel then closes the sheet
  onRemoveRecent?: () => void  // when opened from × in Recent tabs: let the user remove from Recent instead of closing the tab
  onSelect?: () => void  // "Select tabs": start choosing several tabs (the way to multi-select on touch)
  tabFit?: TabFitChoice
  tabMoves?: { left?: () => void; right?: () => void }
  drafts?: Record<string, { text: string }>  // the page's drafts: Sleep refuses a tab with unsent text
  onNotice?: (text: string) => void  // tell what Wake or Sleep found (a question, a slow start, a leftover process)
  color?: string; onColor?: (color: TagColor | null) => void
  api: Api; session: Session | undefined; tabCount: number; archived: boolean; pane: Pane; panes: Pane[]; at?: Anchor; place?: Place; targets: Session[]; onArchive: () => void; onFork?: () => void; onDone: (newPane?: string, direction?: 'right' | 'down') => void; onClose: () => void
}) {
  const words = useWords()
  const [mode, setMode] = useState<'menu' | 'rename' | 'icon' | 'close' | 'move' | 'review' | 'coordinator' | 'group' | 'new-group' | 'task-move' | 'direct'>(startClose ? 'close' : 'menu')
  // The chat the Coordinator picker opened for, and the menu item that gets focus back after Back.
  const [coordinatorThread, setCoordinatorThread] = useState<string | null>(null)
  const [backFrom, setBackFrom] = useState<'coordinator' | null>(null)
  // The server's question when it cannot rule out hidden work in a Codex tab (server/restart_tab.py).
  const [switchAsk, setSwitchAsk] = useState<SwitchAsk | null>(null)
  const [name, setName] = useState(pane.pane_name ?? '')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const dialog = useActionsDialog(at, () => { if (!pending) onClose() })
  const [initialPane] = useState(pane)
  const [hadChildren] = useState(() => taskChildren(pane, panes).length > 0)
  const closeTree = !initialPane.task && (hadChildren || taskChildren(pane, panes).length > 0)
  const cancelClose = () => startClose ? onClose() : setMode('menu')
  const moveTask = (target: Pane | null) => void run(async () => { await moveIntoTask(api, initialPane, target); return undefined })
  const last = tabCount <= 1
  // A sleeping tab (sleep.ts) has no running agent: only Wake and the tab's own place and name apply.
  const asleep = !!initialPane.sleeping
  // A direct tab has no terminal screen. It cannot sleep, and Claude and Codex can move back to the terminal.
  const direct = initialPane.agent_channel === 'acp'
  async function run(action: () => Promise<string | undefined>, direction?: 'right' | 'down') {
    setPending(true); setError('')
    try { onDone(await action(), direction) } catch (failure) { setError(errorText(failure)) } finally { setPending(false) }
  }
  // A busy agent keeps its own name: say so, and keep the sheet open.
  async function rename() {
    setPending(true); setError('')
    try { const saved = await api<{ note?: string }>('pane-name', { pane: pane.id, name, thread: pane.thread, holdEpoch: pane.holdEpoch }); if (saved.note) setError(`Saved in Tether. ${saved.note}`); else onDone(undefined) }
    catch (failure) { setError(errorText(failure)) } finally { setPending(false) }
  }
  async function switchChannel(confirmed?: string) {
    setPending(true); setError('')
    try {
      const result = await api<{ status?: undefined; warning?: string } | SwitchAsk>('tab-channel', { pane: initialPane.id, thread: initialPane.thread,
        channel: direct ? 'tui' : 'acp', ...(confirmed ? { confirmed } : {}) }, undefined, undefined, TAB_START_TIMEOUT)
      if (result.status === 'confirm') { setSwitchAsk(result); setMode('direct'); return }
      if (result.warning) onNotice?.(result.warning)
      onDone(undefined)
    } catch (failure) { setError(errorText(failure)) } finally { setPending(false) }
  }
  const split = (direction: 'right' | 'down') => run(async () => (await api<{ pane: string }>('split', { session: pane.id, direction })).pane, direction)
  const title = [paneTitle(pane), shownIndex(pane)].filter(Boolean).join(' · ')
  const closingTask = mode === 'close' && closeTree
  return <dialog {...dialog} className={closingTask ? `${dialog.className} task-close-sheet` : dialog.className} aria-labelledby={closingTask ? 'task-close-title' : 'pane-title'}>
    {!closingTask && <>
      <div className="sheet-heading"><h2 id="pane-title">{title}</h2>{!at && <button type="button" className="icon-button" aria-label="Close" disabled={pending} onClick={onClose}><X /></button>}</div>
      <p className="sheet-sub">{words.Pane} in {session?.name ?? pane.label} · {pane.dir}</p>
    </>}
    {mode === 'task-move'
      ? <TaskMovePicker pane={initialPane} targets={panes.filter(target => canMoveInto(pane, target, panes, session?.groups))} pending={pending} onPick={moveTask} onBack={() => setMode('menu')} />
      : mode === 'move'
      ? <SessionPicker label={`Move this ${words.pane} to`} targets={targets.filter(target => target.id !== pane.tmux_session)} pending={pending} onCancel={() => setMode('menu')}
          onPick={target => void run(async () => { await api('merge', { kind: 'pane', source: pane.id, target: target.id }); return undefined })}
          extra={!last && <button data-search-skip disabled={pending} onClick={() => void run(async () => { await api('merge', { kind: 'break', source: pane.id }); return undefined })}><Plus size={18} />New session</button>} />
      : mode === 'rename'
      ? <form className="rename-form" onSubmit={event => { event.preventDefault(); void rename() }}>
          <label htmlFor="pane-name-input">{words.Pane} name</label>
          <input id="pane-name-input" autoFocus value={name} maxLength={40} disabled={pending} autoComplete="off" placeholder={paneTitle({ ...pane, pane_name: '' })} onChange={event => setName(event.target.value)} />
          <p className="hint">{pane.agent === 'claude' || pane.agent === 'codex' ? `${agentNames[pane.agent]} gets the same name. ` : ''}{last ? 'The session takes it too. ' : ''}Leave it empty to show the agent name again.</p>
          <div className="sheet-buttons"><button type="button" className="secondary" disabled={pending} onClick={() => setMode('menu')}>Cancel</button><button className="primary" disabled={pending}>{pending ? 'Saving…' : 'Save'}</button></div>
        </form>
      : mode === 'group' && session
      ? <TabGroupPicker api={api} session={session} panes={[pane]} pending={pending} run={run} onNew={() => setMode('new-group')} onBack={() => setMode('menu')} />
      : mode === 'new-group' && session
      ? <NewGroup api={api} session={session} panes={[pane]} mainModel={mainModel} onClose={() => setMode('group')} onDone={() => onDone(undefined)} />
      : mode === 'review'
      ? <ReviewLinkPicker pane={pane} panes={panes} pending={pending} onBack={() => setMode('menu')} onPick={(worker, reviewer) => void run(async () => { await api('review-link', { worker, reviewer }); return undefined })} />
      : mode === 'coordinator'
      ? <CoordinatorPicker pane={pane} panes={panes} thread={coordinatorThread} pending={pending} error={error} onBack={() => { setError(''); setBackFrom('coordinator'); setMode('menu') }} onPick={(choice, take) => void run(async () => { await api('coordinator-role', { pane: pane.id, thread: coordinatorThread, mode: choice, take }); return undefined })} />
      : mode === 'icon'
      ? <IconPicker api={api} pane={pane} pending={pending} run={run} onBack={() => setMode('menu')} />
      : closingTask
      ? <TaskClose api={api} pane={initialPane} pending={pending} run={run} onCancel={cancelClose} onRemoveRecent={onRemoveRecent} />
      : mode === 'close'
      ? <div className="confirm-box" role="alertdialog" aria-labelledby="close-pane-title">
          {onRemoveRecent
            ? <p id="close-pane-title"><strong>Close this {words.pane}, or remove it from Recent?</strong> Removing hides it from Recent without stopping it. {last ? `Closing also ends the session ${session?.name ?? ''}.` : 'Closing stops anything running in it.'} You cannot undo closing.</p>
            : <p id="close-pane-title"><strong>Close this {words.pane}?</strong> {last ? `It is the last ${words.pane}, so this also ends the session ${session?.name ?? ''}.` : 'This stops anything running in it.'} You cannot undo this.</p>}
          <div className="sheet-buttons">
            <button type="button" className="secondary" disabled={pending} onClick={cancelClose}>Cancel</button>
            {onRemoveRecent && <button type="button" className="secondary" disabled={pending} onClick={onRemoveRecent}>Remove from recent</button>}
            <button type="button" className="danger" disabled={pending} onClick={() => void run(async () => { await closeTab(api, initialPane); return undefined })}>{pending ? 'Closing…' : `Close ${words.pane}`}</button>
          </div>
        </div>
      : mode === 'direct' && switchAsk
      ? <div className="confirm-box" role="alertdialog" aria-labelledby="direct-title" aria-describedby="direct-reasons direct-warning">
          <p id="direct-title"><strong>Switch without a full check?</strong>{switchAsk.changed && ' Tether checked the tab again. Read the reasons again.'}</p>
          <ul id="direct-reasons" className="undo-effects">{switchAsk.reasons.map(line => <li key={line}>{line}</li>)}</ul>
          <p id="direct-warning" className="restart-warning">If a temporary side chat, a reviewer or a script still runs in this tab, the switch ends it.</p>
          <div className="sheet-buttons">
            <button type="button" className="secondary" autoFocus disabled={pending} onClick={() => { setError(''); setMode('menu') }}>Cancel</button>
            <button type="button" className="danger" disabled={pending} onClick={() => void switchChannel(switchAsk.token)}>{pending ? 'Switching…' : 'Switch anyway'}</button>
          </div>
        </div>
      : <div className="action-list">
          {onColor && <ColorRow value={color} disabled={pending} onChange={onColor} />}
          <button disabled={pending} onClick={() => setMode('rename')}><Pencil size={18} />Rename {words.pane}</button>
          <CopyNames pane={pane} disabled={pending} onCopied={onClose} />
          <button disabled={pending} onClick={() => setMode('icon')}><Shapes size={18} />Change icon</button>
          {pane.task && <button disabled={pending} onClick={() => moveTask(null)}><ArrowRightLeft size={18} />Move out of task</button>}
          {pane.agent !== 'shell' && !asleep && !taskChildren(pane, panes).length && !pane.coordinator && <button disabled={pending} onClick={() => setMode('task-move')}><FolderInput size={18} />Move into task…</button>}
          {!pane.task && pane.agent !== 'shell' && !asleep && <button disabled={pending || !initialPane.thread} onClick={() => void run(async () => {
            await api('task-tree/done', { pane: initialPane.id, thread: initialPane.thread, done: !(initialPane.done || initialPane.done_mark) })
            return undefined
          })}><Check size={18} />{initialPane.done || initialPane.done_mark ? <>Reopen<small>{doneByLabel(initialPane)}</small></> : 'Mark done'}</button>}
          <button disabled={pending} onClick={() => setMode('move')}><ArrowRightLeft size={18} />Move to session…</button>
          {session && <button disabled={pending} onClick={() => setMode('group')}><FolderInput size={18} />Move to stack…{!!session.groups?.length && <small>{placeName(pane.group ?? '', session.groups)}</small>}</button>}
          {tabMoves?.left && <button disabled={pending} onClick={() => { tabMoves.left?.(); onClose() }}><ArrowLeft size={18} />Move {words.pane} left</button>}
          {tabMoves?.right && <button disabled={pending} onClick={() => { tabMoves.right?.(); onClose() }}><ArrowRight size={18} />Move {words.pane} right</button>}
          {(pane.agent === 'claude' || pane.agent === 'codex' || (pane.agent === 'antigravity' && pane.agy_credential !== 'vertex')) && !asleep && <button disabled={pending} onClick={() => setMode('review')}><Eye size={18} />Link a review…</button>}
          {canCoordinate(pane) && !asleep && <button disabled={pending} autoFocus={backFrom === 'coordinator'} onClick={() => { setError(''); setCoordinatorThread(pane.thread); setMode('coordinator') }}><Network size={18} />Coordinator…{pane.coordinator && <small>{coordinatorLabel(pane.coordinator)}</small>}</button>}
          <hr />
          <PlaceItems place={place} pending={pending} onClose={onClose} />
          <button disabled={pending} onClick={() => void split('right')}><Columns2 size={18} />{words.newRight}{words.tmux && <kbd>Ctrl-b %</kbd>}</button>
          <button disabled={pending} onClick={() => void split('down')}><Rows2 size={18} />{words.newBelow}{words.tmux && <kbd>Ctrl-b "</kbd>}</button>
          {onFork && canFork(pane) && !asleep && <button disabled={pending} onClick={onFork}><GitFork size={18} />New chat from this</button>}
          <hr />
          {onSelect && <button disabled={pending} onClick={() => { onSelect(); onClose() }}><ListChecks size={18} />Select {words.panes}</button>}
          {asleep
            ? <button disabled={pending} onClick={() => void run(async () => { const woke = await wakeTab(api, initialPane); const text = wakeNotice(woke, agentNames[initialPane.sleeping!.agent]); if (text) onNotice?.(text); return undefined })}><Sunrise size={18} />{pending ? 'Waking…' : `Wake ${words.pane}`}<small>{agentNames[initialPane.sleeping!.agent]}</small></button>
            : (pane.agent === 'claude' || pane.agent === 'codex') && !direct && <button disabled={pending} onClick={() => void run(async () => { const veto = localSleepVeto(initialPane, drafts); if (veto) throw new Error(veto); const text = sleepNotice(await sleepTab(api, initialPane)); if (text) onNotice?.(text); return undefined })}><Moon size={18} />{pending ? 'Putting to sleep…' : `Sleep ${words.pane}`}<small>frees memory</small></button>}
          {!asleep && (pane.agent === 'claude' || pane.agent === 'codex') && (direct || pane.can_direct) && <button disabled={pending || !initialPane.thread} onClick={() => void switchChannel()}>{direct ? <SquareTerminal size={18} /> : <Cable size={18} />}{direct ? 'Switch to terminal' : 'Switch to direct'}<small>{direct ? 'on: direct' : 'pilot'}</small></button>}
          {!asleep && !direct && (pane.agent === 'claude' || pane.agent === 'codex') && <button disabled={pending} aria-pressed={!!initialPane.keep_awake} onClick={() => void run(async () => { await keepAwake(api, initialPane, !initialPane.keep_awake); return undefined })}><Sun size={18} />Keep awake<small>{initialPane.keep_awake ? 'on: never sleeps' : 'off'}</small></button>}
          <button disabled={pending} onClick={() => { onArchive(); onClose() }}>{archived ? <ArchiveRestore size={18} /> : <Archive size={18} />}{archived ? 'Restore' : 'Archive'} {words.pane}</button>
          <button className="danger-item" disabled={pending} onClick={() => setMode('close')}><Trash2 size={18} />Close {words.pane}{words.tmux && <kbd>Ctrl-b x</kbd>}</button>
          {tabFit && <><hr /><div role="menu" aria-label="Tab fit"><TabFitMenu fit={tabFit.fit} onFit={fit => { tabFit.onFit(fit); onClose() }} /></div></>}
        </div>}
    {error && mode !== 'coordinator' && <p className="error" role="alert">{error}</p>}
  </dialog>
}

// Pick a pane icon: suggested ones, a search over all lucide icons, or one Claude draws (server/pane_icons.py, about 10 s).
function IconPicker({ api, pane, pending, run, onBack }: { api: Api; pane: Pane; pending: boolean; run: (action: () => Promise<string | undefined>) => Promise<void>; onBack: () => void }) {
  const [query, setQuery] = useState('')
  const [names, setNames] = useState<string[]>([])
  const [hint, setHint] = useState('')
  const [drawing, setDrawing] = useState(false)
  useEffect(() => { if (query && !names.length) void import('lucide-react/dynamic').then(module => setNames(module.iconNames)) }, [query, names.length])
  const words = query.trim().toLowerCase().split(/\s+/).filter(Boolean)
  const found = words.length ? names.filter(name => words.every(word => name.includes(word))).slice(0, 96) : []
  const choices: [string, string][] = words.length ? found.map(name => [name, name.replace(/-/g, ' ')])
    : [['', 'Agent icon'], ...(pane.pane_icon?.startsWith('svg-') ? [[pane.pane_icon, 'Drawn by Claude'] as [string, string]] : []), ...Object.keys(PANE_ICONS).map(key => [key, key] as [string, string])]
  const pick = (icon: string) => void run(async () => { await api('pane-icon', { pane: pane.id, icon }); return undefined })
  async function draw() {
    setDrawing(true)
    try { await run(async () => { await api('pane-icon/draw', { pane: pane.id, label: paneTitle(pane), hint }); return undefined }) } finally { setDrawing(false) }
  }
  const busy = pending || drawing
  return <div className="icon-picker">
    <input type="search" aria-label="Search icons" placeholder="Search 1,600 icons" value={query} disabled={busy} onChange={event => setQuery(event.target.value)} />
    <div className={words.length ? 'icon-grid scroll' : 'icon-grid'} role="group" aria-label="Pane icon">
      {choices.map(([key, label]) =>
        <button key={key || 'agent'} type="button" title={label} aria-label={label} aria-pressed={(pane.pane_icon ?? '') === key} disabled={busy} onClick={() => pick(key)}>
          <AgentIcon agent={pane.agent} icon={key} size={20} />
        </button>)}
    </div>
    {words.length > 0 && !found.length && <p className="hint">{names.length ? 'No icon has that name. Ask Claude to draw one.' : 'Loading icons…'}</p>}
    <form className="icon-draw" onSubmit={event => { event.preventDefault(); void draw() }}>
      <input aria-label="Describe the icon for Claude" placeholder={`Describe it, or leave empty for “${paneTitle(pane)}”`} maxLength={200} value={hint} disabled={busy} onChange={event => setHint(event.target.value)} />
      <button className="primary" disabled={busy}><PenTool size={16} aria-hidden="true" />{drawing ? 'Drawing…' : 'Draw'}</button>
    </form>
    <p className="hint">Claude Haiku draws it in about 10 s.</p>
    <div className="sheet-buttons"><button type="button" className="secondary" disabled={busy} onClick={onBack}>Back</button></div>
  </div>
}

export function ResumeChat({ api, chat, sessions, onClose, onOpened }: { api: Api; chat: PastChat; sessions: { id: string; name: string; panes: Pane[] }[]; onClose: () => void; onOpened: (pane: string) => void }) {
  const [name, setName] = useState(() => chatSlug(chat.title))
  const [place, setPlace] = useState('')  // '' is a new tmux session; otherwise the session that gets the new tab
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const modal = useModal(true, () => { if (!pending) onClose() })
  const target = sessions.find(session => session.id === place)
  async function resume(event: React.FormEvent) {
    event.preventDefault()
    const clean = name.trim()
    if (!target && !SESSION_NAME.test(clean)) { setError(SESSION_NAME_HELP); return }
    setPending(true); setError('')
    try {
      const created = await resumeChat(api, chat, target ? { after: target.panes[target.panes.length - 1].id } : { name: clean })
      onOpened(created.id)
    } catch (failure) { setError(errorText(failure)) } finally { setPending(false) }
  }
  return <dialog {...modal} className="sheet" aria-labelledby="resume-title">
    <form onSubmit={resume}>
      <div className="sheet-heading"><h2 id="resume-title">Resume chat</h2><button type="button" className="icon-button" aria-label="Close" disabled={pending} onClick={onClose}><X /></button></div>
      <p className="sheet-sub"><AgentIcon agent={chat.agent} size={14} /><span className="sheet-sub-text">{chat.title || 'Untitled chat'}</span></p>
      <p className="hint">Runs <code>{chat.agent === 'codex' ? 'codex resume' : 'claude --resume'}</code> in {chat.dir ?? 'your home folder'}.</p>
      <label htmlFor="resume-place">Open in</label>
      <SelectMenu id="resume-place" className="sm-field resume-place" value={place} disabled={pending} onChange={setPlace} options={[{ value: '', label: 'New session' }, ...sessions.map(session => ({ value: session.id, label: `New tab in ${session.name}` }))]} />
      {!target && <><label htmlFor="resume-name">Session name</label>
      <input id="resume-name" autoFocus value={name} maxLength={64} disabled={pending} autoComplete="off" onChange={event => setName(event.target.value)} /></>}
      {error && <p className="error" role="alert">{error}</p>}
      <button className="primary create-button" disabled={pending}>{pending ? 'Starting…' : 'Resume'}</button>
    </form>
  </dialog>
}

export type { SettingsStart } from './Settings'

// Everything the agent in this pane can use: tap a command or skill to put it in the message box.
export function Tools({ api, pane, agent, onPick, onClose }: { api: Api; pane: Pane; agent?: string; onPick: (text: string) => void; onClose: () => void }) {
  const modal = useModal(true, onClose)
  const [catalog, setCatalog] = useState<Catalog | null>(null)
  const [error, setError] = useState('')
  useEffect(() => { loadCatalog(api, pane.id, agent).then(setCatalog, failure => setError(errorText(failure))) }, [api, pane.id, agent])
  const groups = catalog ? [
    { title: 'Skills', items: catalog.commands.filter(item => item.kind === 'skill') },
    { title: 'Commands', items: catalog.commands.filter(item => item.kind !== 'skill') },
  ] : []
  const insert = (name: string) => name.startsWith('$') ? name + ' ' : '/' + name + ' '
  return <dialog {...modal} className="sheet tools-sheet" aria-labelledby="tools-title">
    <div className="sheet-heading"><h2 id="tools-title">Skills, plugins and MCP</h2><button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button></div>
    <p className="sheet-sub">{paneTitle(pane)} in {pane.dir}</p>
    <p className="hint">In the message box, type <code>/</code> for commands and skills{pane.agent === 'codex' ? <>, <code>$</code> for skills</> : null}, or <code>@</code> for files.</p>
    {error && <p className="error" role="alert">{error}</p>}
    {!catalog && !error && <Skeleton label="Loading tools"><div aria-hidden="true">{['MCP servers', 'Plugins', 'Skills', 'Commands'].map(name => <div key={name} className="tools-group"><div className="sk-summary"><Bone w="7em" /></div></div>)}</div></Skeleton>}
    {catalog && <>
      <details className="tools-group"><summary>MCP servers <span className="group-count">{catalog.mcp.length}</span></summary>
        <ul>{catalog.mcp.map(server => <li key={server.name + server.source}><strong>{server.name}</strong><small>{server.source}</small></li>)}</ul>
        {catalog.note && <p className="hint">{catalog.note}</p>}
      </details>
      {catalog.plugins.length > 0 && <details className="tools-group"><summary>Plugins <span className="group-count">{catalog.plugins.filter(plugin => plugin.enabled).length} on</span></summary>
        <ul>{catalog.plugins.map(plugin => <li key={plugin.name}><strong>{plugin.name}</strong><small>{plugin.enabled ? 'On' : 'Off'} · {plugin.source}</small></li>)}</ul>
      </details>}
      {groups.map(group => <details key={group.title} className="tools-group"><summary>{group.title} <span className="group-count">{group.items.length}</span></summary>
        <ul>{group.items.map(item => <li key={item.name}><button type="button" onClick={() => onPick(insert(item.name))}><strong>{item.name.startsWith('$') ? item.name : '/' + item.name}</strong>{item.description && <small>{item.description}</small>}</button></li>)}</ul>
      </details>)}
    </>}
  </dialog>
}
