import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent } from 'react'
import { createPortal } from 'react-dom'
import { ArrowLeft, AudioLines, Ellipsis, Factory, Folder, Globe, Home, Images, MessageCircle, SquareTerminal } from 'lucide-react'
import { ASSISTANT } from './assistant'
import { backToV2 } from './backToV2'
import type { Screen } from './Rail'
import './ExplorerPhone.css'

// The phone's bottom tab bar: Home | Chats | Files | Terminals | More. The desktop shows the left rail instead.
// Chats and Terminals are the chat panel and its terminal view; Files is the phone explorer.
// No tab is ever disabled: with no chat open, Terminals shows an empty state with the way to a chat (Home.tsx NoTerminal).
// The bar holds five items at most (Material 3 navigation bar: three to five destinations). Share, Browser and the
// assistant open from the More menu, two taps away.
// Actions such as Undo live in the toast, the chat header's ⋯ menu and the command menu.

const TABS: { id: Screen; label: string; icon: typeof Folder }[] = [
  { id: 'home', label: 'Home', icon: Home },
  { id: 'chats', label: 'Chats', icon: MessageCircle },
  { id: 'files', label: 'Files', icon: Folder },
  { id: 'terminals', label: 'Terminals', icon: SquareTerminal },
]
const MORE_MENU = 'phone-more-menu'

/** browser: opens the shared browser full screen. busy = an agent has tabs open, asking = an agent needs the person there. */
export interface PhoneBrowser { onOpen: () => void; busy: boolean; asking: boolean }

export interface PhoneNavigationProps {
  screen: Screen
  waiting?: number
  onScreen: (screen: Screen) => void
  onLive?: (event?: { currentTarget: Element | null }) => void
  onFriday?: () => void
  onFactory?: () => void
  browser?: PhoneBrowser
}

export function PhoneTabs(props: PhoneNavigationProps) {
  return <nav className="phone-tabbar" aria-label="Tether"><PhoneNavigation {...props} /></nav>
}

export function PhoneNavigation({ screen, waiting = 0, onScreen, onLive, onFriday, onFactory, browser, rail = false }: PhoneNavigationProps & { rail?: boolean }) {
  const [moreTarget, setMoreTarget] = useState<Element | 'inline' | null>(null)
  const more = moreTarget !== null
  const moreButton = useRef<HTMLButtonElement>(null)
  const menu = useRef<HTMLDivElement>(null)
  // The menu opens with its first row in focus, so the arrow keys and a screen reader start inside it.
  useEffect(() => { if (more) menu.current?.querySelector<HTMLButtonElement>('[role="menuitem"]')?.focus() }, [more])

  useLayoutEffect(() => {
    const anchor = moreButton.current, popup = menu.current
    if (!rail || !more || !anchor || !popup) return
    const scroller = anchor.closest('.tablet-rail')
    const position = () => {
      const box = anchor.getBoundingClientRect()
      popup.style.left = `${box.right + 8}px`
      popup.style.top = `${Math.max(8, Math.min(box.top, window.innerHeight - popup.offsetHeight - 8))}px`
    }
    const closeOnRailAction = (event: Event) => {
      const target = event.target
      if (target instanceof Element && !anchor.contains(target) && !popup.contains(target)) setMoreTarget(null)
    }
    position()
    const size = new ResizeObserver(position)
    size.observe(popup)
    scroller?.addEventListener('scroll', position)
    scroller?.addEventListener('click', closeOnRailAction)
    window.addEventListener('resize', position)
    return () => {
      size.disconnect()
      scroller?.removeEventListener('scroll', position)
      scroller?.removeEventListener('click', closeOnRailAction)
      window.removeEventListener('resize', position)
    }
  }, [rail, more])

  const browserState = browser?.asking ? 'an agent needs you' : browser?.busy ? 'agents are using it' : ''
  // Focus goes back to More first: a dialog that the row opens (Browser, the assistant) returns focus there when it closes.
  const choose = (run: () => void) => { setMoreTarget(null); moreButton.current?.focus(); run() }
  const onMenuKey = (event: KeyboardEvent<HTMLDivElement>) => {
    const rows = [...(menu.current?.querySelectorAll<HTMLButtonElement>('[role="menuitem"]') ?? [])]
    const at = rows.indexOf(document.activeElement as HTMLButtonElement)
    if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); setMoreTarget(null); moreButton.current?.focus(); return }
    // Resume native Tab order from More. In the rail, Shift+Tab stops on More itself.
    if (event.key === 'Tab') {
      if (rail && event.shiftKey) event.preventDefault()
      moreButton.current?.focus()
      setMoreTarget(null)
      return
    }
    const next = event.key === 'ArrowDown' ? rows[(at + 1) % rows.length] : event.key === 'ArrowUp' ? rows[(at - 1 + rows.length) % rows.length]
      : event.key === 'Home' ? rows[0] : event.key === 'End' ? rows[rows.length - 1] : undefined
    if (next) { event.preventDefault(); next.focus() }
  }

  const railClass = rail ? ' rail' : ''
  const popup = more && <>
    <div className={`phone-more-backdrop${railClass}`} aria-hidden="true" onClick={() => setMoreTarget(null)} />
    <div ref={menu} id={MORE_MENU} className={`phone-more-menu${railClass}`} role="menu" aria-label="More" onKeyDown={onMenuKey}>
      {backToV2 && <button type="button" role="menuitem" onClick={backToV2}>
        <span className="phone-tab-icon"><ArrowLeft size={22} aria-hidden="true" /></span><span>Back to v2</span>
      </button>}
      <button type="button" role="menuitem" aria-current={screen === 'share' ? 'page' : undefined} onClick={() => choose(() => onScreen('share'))}>
        <span className="phone-tab-icon"><Images size={22} aria-hidden="true" /></span><span>Share</span>
      </button>
      {browser && <button type="button" role="menuitem" className="phone-tab-browser" data-ui="Browser" aria-label={browserState ? `Browser, ${browserState}` : undefined} onClick={() => choose(browser.onOpen)}>
        <span className="phone-tab-icon"><Globe size={22} aria-hidden="true" />{browserState && <span className={`phone-tab-dot${browser.asking ? ' asking' : ''}`} aria-hidden="true" />}</span>
        <span>Browser</span>{browserState && <small>{browser.asking ? 'An agent needs you' : 'Agents are using it'}</small>}
      </button>}
      {/* The assistant's page (B347), with its call button; without it, the call panel grows from the More tab. */}
      {(onFriday || onLive) && <button type="button" role="menuitem" onClick={() => choose(() => onFriday ? onFriday() : onLive?.({ currentTarget: moreButton.current }))}>
        <span className="phone-tab-icon"><AudioLines size={22} aria-hidden="true" /></span><span>{ASSISTANT}</span>
      </button>}
      {/* Tablet shows Factory directly on its rail, so only the phone More menu includes it. */}
      {!rail && onFactory && <button type="button" role="menuitem" aria-label="Factory view" onClick={() => choose(onFactory)}>
        <span className="phone-tab-icon"><Factory size={22} aria-hidden="true" /></span><span>Factory</span>
      </button>}
    </div>
  </>

  const iconSize = rail ? 20 : 22
  return <>
    {TABS.map(({ id, label, icon: Icon }) => <button key={id} type="button" aria-current={screen === id ? 'page' : undefined}
      aria-label={id === 'home' && waiting ? `${label}, ${waiting} need you` : undefined} onClick={() => { setMoreTarget(null); onScreen(id) }}><span className="phone-tab-icon"><Icon size={iconSize} aria-hidden="true" />{id === 'home' && waiting > 0 && <span className="phone-tab-dot asking" aria-hidden="true" />}</span><span>{label}</span></button>)}
    {/* More is current while one of its pages shows. Its dot and name carry the browser's state, as the Browser tab did. */}
    <button ref={moreButton} type="button" className="phone-tab-more" data-ui="More" aria-haspopup="menu" aria-expanded={more} aria-controls={more ? MORE_MENU : undefined}
      aria-current={screen === 'share' ? 'page' : undefined} aria-label={browserState ? `More, Browser: ${browserState}` : undefined}
      onClick={event => {
        const target = rail ? event.currentTarget.closest('.app-shell') ?? document.body : 'inline'
        setMoreTarget(open => open === null ? target : null)
      }}>
      <span className="phone-tab-icon"><Ellipsis size={iconSize} aria-hidden="true" />{browser?.asking && <span className="phone-tab-dot asking" aria-hidden="true" />}</span>
      <span>More</span>
    </button>
    {moreTarget === 'inline' ? popup : moreTarget && createPortal(popup, moreTarget)}
  </>
}
