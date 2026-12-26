import { formatElapsed } from './paneState'
export { formatElapsed } from './paneState'
// Notice cards and the work timer, adapted from T3 Code (github.com/pingdotgg/t3code):
// ComposerBannerStack, ComposerBanner and AgentElapsed. MIT License, Copyright (c) 2026 T3 Tools Inc.
// Tether keeps plain CSS and a tap-to-expand row in place of T3's hover popover.
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { ChevronDown, X } from 'lucide-react'
import './Notices.css'

export type NoticeVariant = 'default' | 'info' | 'warning' | 'error'
// The machine comes first, then what needs you. The order is fixed, so rows never trade places.
export type NoticeGroup = 'environment' | 'attention'
export interface NoticeItem {
  id: string
  variant?: NoticeVariant
  group?: NoticeGroup
  icon: ReactNode
  title: ReactNode
  detail?: ReactNode  // muted text after the title: what happens next
  more?: ReactNode  // shown under the row only while it is open, such as the full command
  action?: { label: string; onClick: () => void; disabled?: boolean; hint?: string }
  dismissLabel?: string
  onDismiss?: () => void
  live?: boolean  // a status that changes, read by screen readers as it changes
  wrap?: boolean  // keep a short instruction visible at narrow widths
}

const GROUPS: NoticeGroup[] = ['environment', 'attention']

// One line per notice. Text that does not fit gets a "Show all" toggle; the toggle stays while it is open.
function NoticeCard({ item }: { item: NoticeItem }) {
  const text = useRef<HTMLSpanElement>(null)
  const [overflow, setOverflow] = useState(false)
  const [open, setOpen] = useState(false)
  useLayoutEffect(() => {
    const element = text.current
    if (!element) return
    const measure = () => setOverflow(element.scrollWidth > element.clientWidth + 1)
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    return () => observer.disconnect()
  }, [item.title, item.detail, item.wrap])
  const variant = item.variant ?? 'default'
  return <div className={`notice-card ${variant}${open ? ' open' : ''}${item.wrap ? ' wrap' : ''}`} role={variant === 'error' || variant === 'warning' ? 'alert' : item.live ? 'status' : undefined}>
    <span className="notice-icon" aria-hidden="true">{item.icon}</span>
    <span ref={text} className="notice-text">{item.detail ? <><span className="notice-title">{item.title}</span><span className="notice-detail">{item.detail}</span></> : item.title}</span>
    {item.action && <button type="button" className="notice-action" disabled={item.action.disabled} title={item.action.hint} onClick={item.action.onClick}>{item.action.label}</button>}
    {(overflow || open || item.more) && <button type="button" className="notice-button" aria-expanded={open} aria-label={open ? 'Show less' : 'Show all'} onClick={() => setOpen(!open)}><ChevronDown size={15} /></button>}
    {item.onDismiss && <button type="button" className="notice-button" aria-label={item.dismissLabel ?? 'Hide notice'} onClick={item.onDismiss}><X size={14} /></button>}
    {open && item.more && <div className="notice-more">{item.more}</div>}
  </div>
}

export function NoticeStack({ items }: { items: NoticeItem[] }) {
  const ordered = GROUPS.flatMap(group => items.filter(item => (item.group ?? 'attention') === group))
  if (!ordered.length) return null
  // On narrow screens the tab bar hides while the message box has the focus. A press on a button would move the focus, the bar
  // would return, and the button would move away before the click. So a press on a button or link leaves the focus in the box.
  return <div className="notice-stack" onMouseDown={event => {
    if (event.button === 0 && document.activeElement?.matches('.composer textarea') && (event.target as Element).closest('button, a')) event.preventDefault()
  }}>{ordered.map(item => <NoticeCard key={item.id} item={item} />)}</div>
}

// Time since `since` (ms), updated each second without a React render.
export function Elapsed({ since }: { since: number }) {
  const ref = useRef<HTMLSpanElement>(null)
  useEffect(() => {
    let timer: number
    const tick = () => {
      clearTimeout(timer)
      if (document.hidden || !ref.current) return
      const elapsed = Date.now() - since
      const label = formatElapsed(elapsed / 1000)
      // Replacing the child on every tick invalidates ancestor selectors across the workspace.
      const text = ref.current.firstChild
      if (!text) ref.current.append(label)
      else if (text.nodeValue !== label) text.nodeValue = label
      // After one hour the label shows only hours and minutes.
      const step = elapsed >= 3600000 ? 60000 : 1000
      timer = window.setTimeout(tick, step - elapsed % step)
    }
    tick()
    document.addEventListener('visibilitychange', tick)
    return () => { clearTimeout(timer); document.removeEventListener('visibilitychange', tick) }
  }, [since])
  return <span ref={ref} className="elapsed" />
}
