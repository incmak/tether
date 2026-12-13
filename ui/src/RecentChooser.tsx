import { useRef, useState } from 'react'
import type { RefObject } from 'react'
import { Check, ChevronDown, Search, X } from 'lucide-react'
import type { Pane } from './api'
import { HOLD_MS } from './gesture'
import { anchorOf } from './hooks'
import type { Anchor } from './hooks'
import { matchesQuery } from './listSearch'
import { PopMenu } from './PanelColumn'
import { RECENT_MODES } from './prefs'
import type { RecentMode } from './prefs'
import { paneTitle, sessionName } from './Sidebar'
import type { Session } from './Sidebar'
import { MenuRadios } from './TabMenus'
import { taskChildren, taskState, taskStateLabel } from './taskTree'
import { WorkspaceTabIcon } from './WorkspaceTab'
import type { StartWorkspaceHold } from './useWorkspaceHold'
import { paneRowProps } from './slotDrop'
import type { PaneSource } from './slotDrop'

const below = (button: HTMLButtonElement): Anchor => {
  const box = button.getBoundingClientRect()
  return { x: box.left, y: box.bottom + 4 }
}

interface RecentItems {
  panes: Pane[]
  sessions: Session[]
  selected?: string
  onOpen: (pane: Pane) => void
  onRemove: (id: string, at?: Anchor) => void
  /** B1212: Shift+F10 on a row opens its tab menu. The menu is modal, so its rows cannot be dragged. */
  source?: PaneSource
}

function RecentDropdown({ panes, sessions, selected, onOpen, onRemove, source, at, onClose, back }: RecentItems & { at: Anchor; onClose: () => void; back: () => HTMLElement | null }) {
  const [query, setQuery] = useState('')
  const input = useRef<HTMLInputElement>(null)
  const list = useRef<HTMLUListElement>(null)
  const results = panes.map(pane => {
    const owner = sessions.find(item => item.id === pane.tmux_session)
    return { pane, owner, title: paneTitle(pane), session: owner?.name ?? sessionName(pane) }
  }).filter(item => matchesQuery(query, item.title, item.session))
  const choices = () => [...(list.current?.querySelectorAll<HTMLButtonElement>('.recent-pick') ?? [])]
  const open = (pane: Pane) => { onClose(); onOpen(pane) }
  const remove = (index: number, at?: Anchor) => {
    onClose()
    onRemove(results[index].pane.id, at)
  }

  return <PopMenu at={at} label="Recent tabs" onClose={onClose} className="recent-picker">
    <label className="recent-search">
      <span>Recent tabs, all sessions</span>
      <span><Search size={15} aria-hidden="true" />
        <input type="search" autoFocus ref={input} placeholder="Search tabs" aria-label="Search tabs"
          aria-controls="recent-results" value={query} autoComplete="off" onChange={event => setQuery(event.target.value)}
          onKeyDown={event => {
            if (event.nativeEvent.isComposing) return
            if (event.key === 'Escape') { event.preventDefault(); onClose() }
            if (event.key === 'ArrowDown') { event.preventDefault(); choices()[0]?.focus() }
            if (event.key === 'Enter' && results[0]) { event.preventDefault(); open(results[0].pane) }
          }} />
      </span>
    </label>
    <ul id="recent-results" ref={list} onKeyDown={event => {
      const rows = choices()
      const index = rows.indexOf(document.activeElement as HTMLButtonElement)
      if (index < 0) return
      if (event.key === 'ArrowDown') { event.preventDefault(); rows[Math.min(index + 1, rows.length - 1)]?.focus() }
      if (event.key === 'ArrowUp') { event.preventDefault(); (rows[index - 1] ?? input.current)?.focus() }
      if (event.key === 'Delete') {
        event.preventDefault()
        remove(index, anchorOf(event))
      }
    }}>
      {results.map(({ pane, owner, title, session }, index) => {
        const state = taskState(pane, taskChildren(pane, owner?.panes ?? []))
        return <li key={pane.id}>
          <button type="button" className="recent-pick" aria-current={pane.id === selected ? 'true' : undefined}
            aria-description={taskStateLabel[state]} title={`${title} · ${session}`} onClick={() => open(pane)}
            {...paneRowProps(pane.id, source && { ...source, drag: false }, () => null, onClose, back)} aria-keyshortcuts={source ? 'Delete Shift+F10' : 'Delete'}>
            <WorkspaceTabIcon pane={pane} state={state} /><span>{title}</span><small>{session}</small>
          </button>
          <button type="button" className="recent-pick-remove icon-button" aria-label={`Close or remove ${title}`}
            title="Close tab or remove from recent (Delete)" onClick={event => remove(index, anchorOf(event))}><X size={14} aria-hidden="true" /></button>
        </li>
      })}
    </ul>
    <p role="status" className={results.length ? 'visually-hidden' : 'recent-search-empty'}>
      {results.length ? `${results.length} recent ${results.length === 1 ? 'tab' : 'tabs'}` : panes.length ? 'No matching tabs' : 'No recent tabs'}
    </p>
  </PopMenu>
}

export function RecentChooser({ mode, stripOpen, onToggleStrip, onMode, showSession, onShowSession, buttonRef, onHold, ...items }: RecentItems & {
  mode: RecentMode; stripOpen: boolean; onToggleStrip: () => void; onMode: (mode: RecentMode) => void
  showSession?: boolean; onShowSession?: (show: boolean) => void
  buttonRef: RefObject<HTMLButtonElement | null>
  onHold?: StartWorkspaceHold
}) {
  const [popup, setPopup] = useState<{ kind: 'tabs' | 'mode'; at: Anchor } | null>(null)
  const touch = useRef<{ id: number; x: number; y: number; started: number } | null>(null)
  const skipClick = useRef(false)
  const strip = mode === 'strip'
  const expanded = strip ? stripOpen : popup?.kind === 'tabs'
  const openModes = (button: HTMLButtonElement, at: Anchor) => {
    button.focus({ preventScroll: true })
    setPopup({ kind: 'mode', at })
  }
  return <>
    <button ref={buttonRef} type="button" className="recent-picker-toggle" aria-label="Recent tabs" title="Recent tabs"
      aria-expanded={expanded} aria-haspopup={strip ? undefined : 'dialog'} aria-controls={strip && stripOpen ? 'tabs-and-layout-strip' : undefined}
      onClick={event => {
        if (event.detail && skipClick.current) return
        event.currentTarget.focus({ preventScroll: true })
        if (strip) onToggleStrip()
        else setPopup(expanded ? null : { kind: 'tabs', at: below(event.currentTarget) })
      }}
      onContextMenu={event => {
        event.preventDefault()
        if (touch.current) { touch.current = null; skipClick.current = true }
        openModes(event.currentTarget, anchorOf(event))
      }}
      onKeyDown={event => {
        if (event.key !== 'ContextMenu' && !(event.shiftKey && event.key === 'F10')) return
        event.preventDefault(); openModes(event.currentTarget, anchorOf(event))
      }}
      onPointerDown={event => {
        skipClick.current = false
        touch.current = null
        if (onHold) {
          const button = event.currentTarget
          onHold(event, { open: at => openModes(button, at) })
          return
        }
        if (event.pointerType === 'touch' && event.isPrimary) touch.current = {
          id: event.pointerId, x: event.clientX, y: event.clientY, started: performance.now(),
        }
      }}
      onPointerMove={event => {
        const start = touch.current
        if (start && Math.hypot(event.clientX - start.x, event.clientY - start.y) > 8) touch.current = null
      }}
      onPointerCancel={() => { touch.current = null }}
      onPointerUp={event => {
        const start = touch.current
        touch.current = null
        if (!start || event.pointerId !== start.id || performance.now() - start.started < HOLD_MS) return
        skipClick.current = true
        openModes(event.currentTarget, below(event.currentTarget))
      }}>
      <ChevronDown size={16} aria-hidden="true" />
    </button>
    {popup?.kind === 'tabs' && !strip && <RecentDropdown {...items} at={popup.at} onClose={() => setPopup(null)} back={() => buttonRef.current} />}
    {popup?.kind === 'mode' && <PopMenu at={popup.at} label="Recent tabs mode" onClose={() => setPopup(null)}>
      <div className="action-list" role="menu" aria-label="Recent tabs mode">
        <MenuRadios label="Show recent tabs as" options={RECENT_MODES} value={mode}
          onChange={value => { onMode(value); setPopup(null) }} />
        {onShowSession && <>
          <hr />
          <button type="button" role="menuitemcheckbox" aria-checked={showSession !== false}
            onClick={() => { onShowSession(showSession === false); setPopup(null) }}>
            <Check size={16} aria-hidden="true" style={{ visibility: showSession !== false ? 'visible' : 'hidden' }} />Show session name
          </button>
        </>}
      </div>
    </PopMenu>}
  </>
}
