import { useLayoutEffect, useRef, useState } from 'react'
import type { KeyboardEvent } from 'react'
import { X } from 'lucide-react'
import type { Pane } from './api'
import type { TabFit } from './prefs'
import { AgentIcon, paneTitle, sessionName } from './Sidebar'
import type { Session } from './Sidebar'
import { anchorOf } from './hooks'
import type { Anchor } from './hooks'
import { wheelSideways } from './wheelSideways'
import { taskChildren, taskState, taskStateLabel } from './taskTree'
import { WorkspaceTabCell, WorkspaceTabContent, WorkspaceTabIcon } from './WorkspaceTab'
import { paneRowProps } from './slotDrop'
import type { PaneSource } from './slotDrop'
import './RecentTabs.css'

interface RecentTabsProps {
  panes: Pane[]
  selected: string | undefined
  sessions: Session[]
  onOpen: (pane: Pane) => void
  onRemove: (id: string, at?: Anchor) => void
  fit?: TabFit
  /** Hide the "Recent" text label when the strip replaces the top tab row. */
  hideLabel?: boolean
  /** Tab row mode (B1107): one-line chips after the workspace tabs, behind a dashed divider. */
  inline?: boolean
  /** B1212: drag a chip into a window slot; Shift+F10 opens its tab menu. */
  source?: PaneSource
}

/** Where focus goes when no chip is left: the strip's hide button, or the Recent tabs chevron of the tab row. */
const fallbackFocus = (from: Element | null | undefined) => (from?.closest('.recent-tabs-row, .workspace-tabs') ?? document.querySelector('.workspace-tabs'))
  ?.querySelector<HTMLButtonElement>(':scope > .recent-toggle, :scope > .recent-picker-toggle')

/** The inline group needs room for at least one chip; with less, it leaves the row (the dropdown still lists the tabs).
 *  It reads the row, not the group: the group's own width changes when it hides, the row's does not. */
function watchRoom(group: HTMLElement | null) {
  const row = group?.parentElement
  if (!group || !row) return
  const check = () => {
    const chip = group.querySelector<HTMLElement>('.recent-chip')
    const divider = group.querySelector<HTMLElement>('.recent-inline-divider')
    if (!chip || !divider) return
    const style = getComputedStyle(divider)
    const need = parseFloat(getComputedStyle(chip).minWidth) + divider.offsetWidth + parseFloat(style.marginInlineStart) + parseFloat(style.marginInlineEnd) + 4
    // The group's floor in RecentTabs.css: min(118px, 25%) of the row.
    const cramped = Math.min(118, row.clientWidth * 0.25) < need
    if (cramped !== (group.dataset.cramped === 'true')) group.dataset.cramped = String(cramped)
  }
  const resize = new ResizeObserver(check)
  resize.observe(row)
  check()
  return () => resize.disconnect()
}

const scrollToChip = (button?: HTMLButtonElement) => button?.scrollIntoView({ block: 'nearest', inline: 'nearest' })

export function RecentTabs({ panes, selected, sessions, onOpen, onRemove, fit, hideLabel, inline, source }: RecentTabsProps) {
  const buttons = useRef(new Map<string, HTMLButtonElement>())
  const strip = useRef<HTMLDivElement>(null)
  const [lastFocused, setLastFocused] = useState<string>()
  const current = panes.find(pane => pane.id === selected)?.id
  const tabStop = panes.find(pane => pane.id === lastFocused)?.id ?? current ?? panes[0]?.id
  const ids = panes.map(pane => pane.id).join(' ')
  useLayoutEffect(() => {
    const active = current ? buttons.current.get(current) : undefined
    scrollToChip(active)
    if (!fit || !active || !strip.current) return
    const resize = new ResizeObserver(() => scrollToChip(active))
    resize.observe(strip.current)
    return () => resize.disconnect()
  }, [current, fit, ids])
  // A pane can close elsewhere while its chip has focus. Focus then goes to the chip that takes its place, not to the page.
  const before = useRef({ ids: [] as string[], lost: undefined as string | undefined })
  useLayoutEffect(() => {
    const { ids: old, lost } = before.current
    const now = ids ? ids.split(' ') : []
    before.current = { ids: now, lost: undefined }
    if (!lost || now.includes(lost) || buttons.current.get(lost)?.isConnected) return
    const next = now[Math.min(old.indexOf(lost), now.length - 1)]
    const target = next ? buttons.current.get(next) : fallbackFocus(strip.current)
    target?.focus()
  })

  const onKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
    const focus = (at: number) => buttons.current.get(panes[at].id)?.focus()
    switch (event.key) {
      case 'ArrowRight': focus((index + 1) % panes.length); break
      case 'ArrowLeft': focus((index - 1 + panes.length) % panes.length); break
      case 'Home': focus(0); break
      case 'End': focus(panes.length - 1); break
      case 'Delete':
      case 'Backspace':
        onRemove(panes[index].id, anchorOf(event))
        break
      default: return
    }
    event.preventDefault()
  }

  const chips = <>
    {panes.map((pane, index) => {
      const title = paneTitle(pane)
      const owner = sessions.find(item => item.id === pane.tmux_session)
      const session = owner?.name ?? sessionName(pane)
      const state = fit || inline ? taskState(pane, taskChildren(pane, owner?.panes ?? [])) : undefined
      const row = paneRowProps(pane.id, source, () => null, () => undefined, () => null)
      const content = <>
        <button type="button" className="recent-open" data-recent-pane={pane.id} aria-current={pane.id === current ? 'true' : undefined}
          aria-label={fit || inline ? `${title}, ${session}` : undefined} aria-description={state ? taskStateLabel[state] : undefined}
          title={`${title} · ${session}`} tabIndex={pane.id === tabStop ? 0 : -1}
          ref={node => {
            if (!node) return
            buttons.current.set(pane.id, node)
            return () => {
              // Runs before React removes the node, so the focused chip is still known here.
              if (document.activeElement === node) before.current.lost = pane.id
              buttons.current.delete(pane.id)
            }
          }}
          onFocus={event => { setLastFocused(pane.id); scrollToChip(event.currentTarget) }}
          {...row} aria-keyshortcuts={source ? 'Delete Shift+F10' : 'Delete'}
          onKeyDown={event => { row.onKeyDown?.(event); if (!event.defaultPrevented) onKeyDown(event, index) }} onClick={() => onOpen(pane)}>
          {inline && state ? <><WorkspaceTabIcon pane={pane} state={state} /><span className="recent-name">{title}</span></>
            : state ? <WorkspaceTabContent><WorkspaceTabIcon pane={pane} state={state} />
            <span className="recent-tab-label"><span className="recent-name pane-tab-name">{title}</span><small>{session}</small></span>
          </WorkspaceTabContent> : <><AgentIcon agent={pane.agent} icon={pane.pane_icon} size={14} /><span className="recent-name">{title}</span></>}
        </button>
        <button type="button" className="recent-remove" tabIndex={-1} aria-label={`Close or remove ${title}`}
          title="Close tab or remove from recent (Delete)" onClick={event => onRemove(pane.id, anchorOf(event))}><X size={12} strokeWidth={2.4} /></button>
      </>
      return fit ? <WorkspaceTabCell key={pane.id} current={pane.id === current}>{content}</WorkspaceTabCell>
        : <div className="recent-chip" key={pane.id} data-on={pane.id === current || undefined}>{content}</div>
    })}
  </>
  if (inline) return panes.length ? <div className="recent-inline" ref={watchRoom} onContextMenu={event => event.stopPropagation()}>
    <span className="recent-inline-divider" aria-hidden="true" />
    <div className="recent-tabs" data-inline="" role="toolbar" aria-label="Recent tabs" ref={node => { strip.current = node; return wheelSideways(node) }}>{chips}</div>
  </div> : null
  return <div className="recent-tabs" id="recent-tabs" data-tab-fit={fit} role="toolbar" aria-label="Recent tabs" ref={node => { strip.current = node; return wheelSideways(node) }}>
    {!hideLabel && <span className="recent-label" aria-hidden="true">Recent</span>}
    {chips}
    {!panes.length && <p className="recent-empty">No recent tabs</p>}
  </div>
}
