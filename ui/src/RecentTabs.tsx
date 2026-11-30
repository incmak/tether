import { useLayoutEffect, useRef, useState } from 'react'
import type { KeyboardEvent } from 'react'
import { X } from 'lucide-react'
import type { Pane } from './api'
import { AgentIcon, paneTitle, sessionName } from './Sidebar'
import type { Session } from './Sidebar'
import { wheelSideways } from './wheelSideways'
import './RecentTabs.css'

interface RecentTabsProps {
  panes: Pane[]
  selected: string | undefined
  sessions: Session[]
  onOpen: (pane: Pane) => void
  onRemove: (id: string) => void
}

const scrollToChip = (button?: HTMLButtonElement) => button?.scrollIntoView({ block: 'nearest', inline: 'nearest' })

export function RecentTabs({ panes, selected, sessions, onOpen, onRemove }: RecentTabsProps) {
  const buttons = useRef(new Map<string, HTMLButtonElement>())
  const strip = useRef<HTMLDivElement>(null)
  const [lastFocused, setLastFocused] = useState<string>()
  const current = panes.find(pane => pane.id === selected)?.id
  const tabStop = panes.find(pane => pane.id === lastFocused)?.id ?? current ?? panes[0]?.id
  useLayoutEffect(() => {
    if (current) scrollToChip(buttons.current.get(current))
  }, [current])
  // A pane can close elsewhere while its chip has focus. Focus then goes to the chip that takes its place, not to the page.
  const ids = panes.map(pane => pane.id).join(' ')
  const before = useRef({ ids: [] as string[], lost: undefined as string | undefined })
  useLayoutEffect(() => {
    const { ids: old, lost } = before.current
    const now = ids ? ids.split(' ') : []
    before.current = { ids: now, lost: undefined }
    if (!lost || now.includes(lost) || buttons.current.get(lost)?.isConnected) return
    const next = now[Math.min(old.indexOf(lost), now.length - 1)]
    const target = next ? buttons.current.get(next) : strip.current?.closest('.workspace')?.querySelector<HTMLButtonElement>('.recent-toggle')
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
        if (panes.length > 1) focus(index < panes.length - 1 ? index + 1 : index - 1)
        else event.currentTarget.closest('.workspace')?.querySelector<HTMLButtonElement>('.recent-toggle')?.focus()
        onRemove(panes[index].id)
        break
      default: return
    }
    event.preventDefault()
  }

  return <div className="recent-tabs" id="recent-tabs" role="toolbar" aria-label="Recent tabs" ref={node => { strip.current = node; return wheelSideways(node) }}>
    <span className="recent-label" aria-hidden="true">Recent</span>
    {panes.map((pane, index) => {
      const title = paneTitle(pane)
      const session = sessions.find(item => item.id === pane.tmux_session)?.name ?? sessionName(pane)
      return <div className="recent-chip" key={pane.id} data-on={pane.id === current || undefined}>
        <button type="button" className="recent-open" aria-current={pane.id === current ? 'true' : undefined} aria-keyshortcuts="Delete"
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
          onKeyDown={event => onKeyDown(event, index)} onClick={() => onOpen(pane)}>
          <AgentIcon agent={pane.agent} icon={pane.pane_icon} size={14} /><span className="recent-name">{title}</span>
        </button>
        <button type="button" className="recent-remove" tabIndex={-1} aria-label={`Remove ${title} from recent tabs`}
          title="Remove from recent tabs (Delete)" onClick={() => onRemove(pane.id)}><X size={12} strokeWidth={2.4} /></button>
      </div>
    })}
    {!panes.length && <p className="recent-empty">No recent tabs yet. A tab you open shows here.</p>}
  </div>
}
