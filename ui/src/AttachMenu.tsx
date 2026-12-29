import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { AtSign, Blocks, Camera, ChevronRight, Compass, FolderOpen, ImagePlus, Paperclip, Plus, Slash, Smartphone, X } from 'lucide-react'
import { isAndroidBrowser } from './androidBrowser'
import { errorText } from './api'
import { placeAttachLayer } from './attachLayer'
import { useBackStep } from './backNav'
import { canPickFolder, forgetFolder, latestScreenshot } from './screenshot'

// With no accept list, Chrome on Android opens the system app chooser (Camera, Camcorder, Media picker).
// showOpenFilePicker (Chrome 132+ on Android) opens the Files app directly, with every file type.
// Older Android Chrome falls back to a list of document types, which also skips the chooser.
const ANDROID = typeof navigator !== 'undefined' && isAndroidBrowser(navigator)
const FILES_ACCEPT = ANDROID ? 'application/*,text/*' : undefined
type OpenPicker = (options: { multiple: boolean }) => Promise<{ getFile(): Promise<File> }[]>
const openPicker = () => ANDROID ? (window as unknown as { showOpenFilePicker?: OpenPicker }).showOpenFilePicker : undefined

function attachmentItems(menu: HTMLElement) {
  return [...menu.querySelectorAll<HTMLButtonElement>('button[role="menuitem"]:not(:disabled)')]
    .filter(item => item.getClientRects().length > 0)
}

interface AttachMenuOptions {
  disabled: boolean
  attach: (files: File[]) => Promise<unknown>
  setError: (text: string) => void
  /** Start an "@" or "/" suggestion in the text box. Without it, the menu leaves those rows out. */
  insertTrigger?: (mark: '@' | '/') => void
  onTools?: () => void
  /** Hands the typed task to Captain. `ready` is false until something is typed. Without it, the menu leaves the row out. */
  onCaptain?: { ready: boolean; send: () => void }
}

// The + button and its "Add to message" sheet, shared by the chat composer and New task. A hook, not a component:
// the composer moves the button between two places in its form, and the open menu must survive that move.
// Render `button` once and `inputs` (the hidden file inputs) anywhere that stays mounted while the menu is in use.
export function useAttachMenu({ disabled, attach, setError, insertTrigger, onTools, onCaptain }: AttachMenuOptions) {
  const [menu, setMenu] = useState<'first' | 'last' | false>(false)
  const menuId = useId()
  const attachButton = useRef<HTMLButtonElement>(null)
  const closeMenu = () => { setMenu(false); attachButton.current?.focus({ preventScroll: true }) }
  useBackStep(!!menu, closeMenu)
  const camera = useRef<HTMLInputElement>(null)
  const photos = useRef<HTMLInputElement>(null)
  const picker = useRef<HTMLInputElement>(null)
  const alive = useRef(false)
  useLayoutEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  const menuRef = useRef<HTMLDivElement>(null)
  const movedAttach = useRef<HTMLButtonElement | null>(null)  // the + button that the last move removed
  useEffect(() => {
    if (!menu) return
    // The click that opened the menu can end on this composer's old +, which the move took out of the page (attachFirst).
    // Focus that lands outside the menu and its + closes it too (APG menu button), for example a typed letter that App sends
    // to the message box, also after a shortcut such as Alt+1 left focus on the page (B745).
    const dismiss = (event: Event) => {
      const target = event.target as Node
      if (!menuRef.current?.contains(target) && !movedAttach.current?.contains(target)) setMenu(false)
    }
    document.addEventListener('click', dismiss)
    document.addEventListener('focusin', dismiss)
    return () => { document.removeEventListener('click', dismiss); document.removeEventListener('focusin', dismiss) }
  }, [menu])
  // The sheet sits in the top layer, above every chat overlay on every layout (attachLayer.ts).
  const layer = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const box = layer.current, anchor = menuRef.current
    if (!menu || !box || !anchor) return
    const place = () => placeAttachLayer(box, anchor, innerHeight)
    place()
    const items = attachmentItems(box)
    items[menu === 'last' ? items.length - 1 : 0]?.focus()
    window.addEventListener('resize', place)
    return () => window.removeEventListener('resize', place)
  }, [menu])
  function menuKey(event: React.KeyboardEvent<HTMLDivElement>) {
    if (event.key === 'Escape' || event.key === 'Tab') {
      if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation() }
      // Tab continues in either direction from the trigger.
      closeMenu()
      return
    }
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
        !['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return
    const items = attachmentItems(event.currentTarget)
    const at = items.indexOf(event.target as HTMLButtonElement)
    if (at < 0) return
    event.preventDefault()
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1
      : (at + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length
    items[next].focus()
  }
  // Gboard's image history cannot reach a web text box, so read the newest file in the Screenshots folder instead.
  const [hasFolder, setHasFolder] = useState(() => { try { return localStorage.getItem('tether-screenshot-folder') === '1' } catch { return false } })
  // Moving + re-creates its button. React detaches the old button's ref before it removes the button,
  // so keyboard focus that was on it moves to the new one.
  const refocusAttach = useRef(false)
  const holdAttach = useCallback((button: HTMLButtonElement) => {
    attachButton.current = button
    if (refocusAttach.current) button.focus({ preventScroll: true })
    refocusAttach.current = false
    return () => { refocusAttach.current = document.activeElement === button; movedAttach.current = button; attachButton.current = null }
  }, [])
  useLayoutEffect(() => { refocusAttach.current = false })
  async function attachLatest() {
    closeMenu()
    if (!canPickFolder()) { photos.current?.click(); return }
    try {
      const file = await latestScreenshot()
      if (!file || !alive.current) return
      try { localStorage.setItem('tether-screenshot-folder', '1') } catch { /* private mode */ }
      setHasFolder(true)
      await attach([file])
    } catch (failure) { if (alive.current) setError(errorText(failure)) }
  }
  const filesFallback = useRef(false)
  async function pickFiles() {
    closeMenu()
    const open = openPicker()
    if (!open || filesFallback.current) { picker.current?.click(); return }
    // Step names show where it stops: the phone gives no other trace, and nothing reaches the server.
    let step = 'open the Files app'
    try {
      const handles = await open.call(window, { multiple: true })
      if (!alive.current) return
      step = `read ${handles.length} file(s)`
      const chosen = await Promise.all(handles.map(handle => handle.getFile()))
      if (!chosen.length) throw new Error('No file came back')
      await attach(chosen)
    } catch (failure) {
      if (!alive.current) return
      const name = (failure as Error)?.name || 'Error'
      // Cancel and failure both look like AbortError on some phones, so say it and use the plain picker next time.
      filesFallback.current = true
      setError(`Files could not ${step} (${name}: ${(failure as Error)?.message || errorText(failure)}). Tap Files again to use the other picker.`)
    }
  }
  async function changeFolder() {
    await forgetFolder()
    if (!alive.current) return
    try { localStorage.removeItem('tether-screenshot-folder') } catch { /* private mode */ }
    setHasFolder(false)
    await attachLatest()
  }
  const button = <div className="attach-container" ref={menuRef}>
    <button ref={holdAttach} type="button" className="icon-button attach" aria-label="Add photos and files" aria-haspopup="menu" aria-expanded={!!menu} aria-controls={menu ? menuId : undefined} disabled={disabled}
      onClick={() => { if (menu) closeMenu(); else setMenu('first') }}
      onKeyDown={event => {
        if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || (event.key !== 'ArrowDown' && event.key !== 'ArrowUp')) return
        event.preventDefault()
        setMenu(event.key === 'ArrowDown' ? 'first' : 'last')
      }}><Plus size={21} /></button>
    {menu && <div className="attach-layer" popover="manual" ref={layer} onTouchStart={event => event.stopPropagation()}><div className="attach-backdrop" aria-hidden="true" onClick={() => setMenu(false)} /><div id={menuId} className="attach-menu" role="menu" aria-label="Add to message" onKeyDown={menuKey}>
      <span className="attach-grip" aria-hidden="true" />
      <div className="attach-head" role="none"><button role="menuitem" type="button" tabIndex={-1} className="icon-button" aria-label="Close" onClick={closeMenu}><X size={22} /></button><strong aria-hidden="true">Add to message</strong></div>
      <div className="attach-tiles" role="group" aria-label="Photos and files">
        <button role="menuitem" type="button" tabIndex={-1} onClick={() => { closeMenu(); camera.current?.click() }}><span><Camera size={24} /></span>Camera</button>
        <button role="menuitem" type="button" tabIndex={-1} onClick={() => { closeMenu(); photos.current?.click() }}><span><ImagePlus size={24} /></span>Photos</button>
        <button role="menuitem" type="button" tabIndex={-1} onClick={() => void pickFiles()}><span><Paperclip size={24} /></span>Files</button>
      </div>
      <div className="attach-group" role="group" aria-label="Screenshots">
        <button role="menuitem" type="button" tabIndex={-1} onClick={() => void attachLatest()}><span className="attach-well"><Smartphone size={18} /></span><span className="attach-label">Latest screenshot</span></button>
        {hasFolder && <button role="menuitem" type="button" tabIndex={-1} onClick={() => void changeFolder()}><span className="attach-well"><FolderOpen size={18} /></span><span className="attach-label">Change screenshot folder</span><ChevronRight className="attach-chevron" size={18} /></button>}
      </div>
      {onCaptain && <div className="attach-group" role="group" aria-label="Captain">
        <button role="menuitem" type="button" tabIndex={-1} aria-disabled={!onCaptain.ready} onClick={() => { if (onCaptain.ready) { closeMenu(); onCaptain.send() } }}><span className="attach-well"><Compass size={18} /></span><span className="attach-label">{onCaptain.ready ? 'Send to Captain' : 'Send to Captain: type a task first'}</span></button>
      </div>}
      {(insertTrigger || onTools) && <div className="attach-group" role="group" aria-label="Context">
        {insertTrigger && <button role="menuitem" type="button" tabIndex={-1} onClick={() => { setMenu(false); insertTrigger('@') }}><span className="attach-well"><AtSign size={18} /></span><span className="attach-label">Mention a file</span></button>}
        {insertTrigger && <button role="menuitem" type="button" tabIndex={-1} onClick={() => { setMenu(false); insertTrigger('/') }}><span className="attach-well"><Slash size={18} /></span><span className="attach-label">Commands & skills</span></button>}
        {onTools && <button role="menuitem" type="button" tabIndex={-1} onClick={() => { closeMenu(); onTools() }}><span className="attach-well"><Blocks size={18} /></span><span className="attach-label">Plugins & MCP</span><ChevronRight className="attach-chevron" size={18} /></button>}
      </div>}
    </div></div>}
  </div>
  const inputs = <>
    <input ref={picker} type="file" multiple accept={FILES_ACCEPT} hidden onChange={event => { const chosen = Array.from(event.target.files ?? []); event.target.value = ''; void attach(chosen) }} />
    <input ref={photos} type="file" multiple accept="image/*,video/*" hidden onChange={event => { const chosen = Array.from(event.target.files ?? []); event.target.value = ''; void attach(chosen) }} />
    <input ref={camera} type="file" accept="image/*" capture="environment" hidden onChange={event => { const chosen = Array.from(event.target.files ?? []); event.target.value = ''; void attach(chosen) }} />
  </>
  return { open: !!menu, button, inputs }
}
