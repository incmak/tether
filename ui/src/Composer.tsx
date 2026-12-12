import { terminalText } from './terminalText'
import { shortFolder } from './paneState'
import { keyLabel } from './keys'
import { history, loadHistory, remember } from './history'
import { chatTitle } from './Sidebar'
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { placeAttachLayer } from './attachLayer'
import { isAndroidBrowser } from './androidBrowser'
import { useComposerMorph } from './composerMorph'
import { ArrowUp, Blocks, Camera, ChevronRight, CornerDownLeft, FolderOpen, Smartphone, ImagePlus, Mic, Paperclip, Plus, Square, X, AtSign, Slash } from 'lucide-react'
import { errorText } from './api'
import type { Api, Pane } from './api'
import { takeShared, doneShared, releaseShared } from './shared'
import { useBackStep } from './backNav'
import { canPickFolder, forgetFolder, latestScreenshot } from './screenshot'
import { Suggestions } from './Suggest'
import type { SuggestHandle } from './Suggest'
import { ImageViewer } from './ImageViewer'
import { useDictation } from './useDictation'
import { useHost } from './host'
import { PasteChip } from './Pasted'
import { inlinePaste, joinPastes, longPaste, pasteOf } from './pasteText'
import type { Paste } from './pasteText'
import { wheelSideways } from './wheelSideways'
import type { DraftEdit } from './chatDrafts'
import type { Draft } from './prefs'












async function prepareFile(file: File): Promise<{ blob: Blob; name: string }> {
  const kind = file.type
  if (!kind.startsWith('image/') || kind === 'image/gif' || kind === 'image/svg+xml') return { blob: file, name: file.name || 'file' }
  const isPng = kind === 'image/png'
  try {
    const bitmap = await createImageBitmap(file, { imageOrientation: 'from-image' })
    const scale = Math.min(1, 2400 / Math.max(bitmap.width, bitmap.height))
    if (isPng && scale === 1 && file.size <= 4 * 1024 * 1024) { bitmap.close(); return { blob: file, name: file.name || 'screenshot.png' } }
    const canvas = document.createElement('canvas')
    canvas.width = Math.round(bitmap.width * scale); canvas.height = Math.round(bitmap.height * scale)
    canvas.getContext('2d')?.drawImage(bitmap, 0, 0, canvas.width, canvas.height)
    bitmap.close()
    const type = isPng ? 'image/png' : 'image/jpeg'
    const blob = await new Promise<Blob | null>(resolve => canvas.toBlob(resolve, type, 0.9))
    if (!blob) throw new Error('encode failed')
    return { blob, name: `${(file.name || 'photo').replace(/\.[^.]*$/, '') || 'photo'}${isPng ? '.png' : '.jpg'}` }
  } catch { return { blob: file, name: file.name || 'file' } }
}
export async function uploadFile(file: File, session: string, thread: string | null, signal?: AbortSignal): Promise<{ path: string; name: string }> {
  const { blob, name } = await prepareFile(file)
  const response = await fetch('/mobile/api/upload', { method: 'POST', body: blob, credentials: 'same-origin', signal, headers: {
    'X-Codex-Mobile': '1', 'X-Session': session, 'X-Thread': thread ?? '', 'X-Filename': encodeURIComponent(name), 'Content-Type': blob.type || 'application/octet-stream' } })
  if (!response.headers.get('content-type')?.includes('application/json')) throw new Error('Sign in again before you attach files.')
  const data = await response.json() as { path?: string; name?: string; error?: string }
  if (!response.ok || !data.path) throw new Error(data.error || 'Could not attach that file.')
  return { path: data.path, name: name }
}

interface ComposerProps { desktopCompact?: boolean; onTerminalEscape?: () => void; api: Api; pane: Pane; thread: string | null; disabled: boolean; onSend: (text: string) => Promise<boolean>; error: string; errorAction?: React.ReactNode; draft: string; setDraft: (edit: DraftEdit) => void; recoverable: [string, Draft][]; onRecover: (key: string) => void; working: boolean; onStop: () => void; micOk: boolean; hint?: string; chime: boolean; options?: React.ReactNode; onTools: () => void; handsFree: boolean; listenRequest: number; sent?: string[]; keepInputFocus: (input: HTMLTextAreaElement) => () => void }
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

function hasChatSelection(box: HTMLElement | null) {
  const selection = window.getSelection()
  if (!selection || selection.isCollapsed || !selection.toString()) return false
  return !box?.contains(selection.anchorNode)
}

function sizeMessageInput(input: HTMLTextAreaElement) {
  input.style.height = 'auto'
  // A long tab name in the placeholder must not enlarge an empty message box.
  if (input.value) input.style.height = `${Math.min(input.scrollHeight, 180)}px`
}

function showMessageCaret(input: HTMLTextAreaElement) {
  if (input.scrollHeight <= input.clientHeight) return
  const style = getComputedStyle(input)
  const caret = input.selectionDirection === 'backward' ? input.selectionStart : input.selectionEnd
  const paddingTop = parseFloat(style.paddingTop), paddingBottom = parseFloat(style.paddingBottom)
  const paddingLeft = parseFloat(style.paddingLeft), paddingRight = parseFloat(style.paddingRight)
  const borders = parseFloat(style.borderLeftWidth) + parseFloat(style.borderRightWidth)
  // A split desk slot can make the input 368.5 px wide. clientWidth rounds that to 369, and a line then fits one more word
  // than in the input. Use the fractional used width, less the scrollbar (whole pixels).
  const scrollbar = Math.max(0, Math.round(input.offsetWidth - input.clientWidth - borders))
  const width = style.boxSizing === 'border-box'
    ? parseFloat(style.width) - borders - scrollbar - paddingLeft - paddingRight
    : input.clientWidth - paddingLeft - paddingRight
  const mirror = document.createElement('div')
  mirror.setAttribute('aria-hidden', 'true')
  Object.assign(mirror.style, {
    position: 'absolute', top: '0', left: '0', visibility: 'hidden', pointerEvents: 'none', overflow: 'hidden',
    height: 'auto', boxSizing: 'content-box', border: '0', width: `${width}px`,
  })
  const layoutProperties = [
    'padding-top', 'padding-right', 'padding-bottom', 'padding-left', 'line-height', 'letter-spacing', 'word-spacing',
    'text-transform', 'text-indent', 'text-align', 'direction', 'unicode-bidi', 'white-space', 'white-space-collapse',
    'text-wrap-mode', 'text-wrap-style', 'overflow-wrap', 'word-break', 'line-break', 'hyphens', 'tab-size', 'text-rendering',
  ]
  for (let index = 0; index < style.length; index++) {
    const property = style.item(index)
    if (property.startsWith('font-')) mirror.style.setProperty(property, style.getPropertyValue(property))
  }
  for (const property of layoutProperties) mirror.style.setProperty(property, style.getPropertyValue(property))
  const language = input.closest('[lang]')?.getAttribute('lang') ?? ''
  const bodyLanguage = document.body.closest('[lang]')?.getAttribute('lang') ?? ''
  if (language !== bodyLanguage) mirror.lang = language

  const tail = document.createElement('span')
  // Keep the text after the caret in the same wrapping context.
  tail.textContent = input.value.slice(caret) || '\u200b'
  mirror.append(document.createTextNode(input.value.slice(0, caret)), tail)
  let top: number, bottom: number
  try {
    document.body.append(mirror)
    const rect = tail.getClientRects()[0]
    if (!rect) return
    const center = (rect.top + rect.bottom) / 2 - mirror.getBoundingClientRect().top
    const lineHeight = style.lineHeight === 'normal' ? rect.height : parseFloat(style.lineHeight)
    top = center - lineHeight / 2
    bottom = center + lineHeight / 2
  } finally {
    mirror.remove()
  }
  if (bottom > input.scrollTop + input.clientHeight) input.scrollTop = bottom + paddingBottom - input.clientHeight
  else if (top < input.scrollTop) input.scrollTop = top - paddingTop
}

export function Composer({ desktopCompact, onTerminalEscape, api, pane, thread, disabled, onSend, error, errorAction, draft, setDraft, recoverable, onRecover, working, onStop, micOk, chime, options, onTools, hint, handsFree, listenRequest, sent = [], keepInputFocus }: ComposerProps) {
  const host = useHost()
  const [menu, setMenu] = useState<'first' | 'last' | false>(false)
  const menuId = useId()
  const attachButton = useRef<HTMLButtonElement>(null)
  const closeMenu = () => { setMenu(false); attachButton.current?.focus({ preventScroll: true }) }
  useBackStep(!!menu, closeMenu)
  const hintId = useId()
  const camera = useRef<HTMLInputElement>(null)
  const photos = useRef<HTMLInputElement>(null)
  const textarea = useRef<HTMLTextAreaElement>(null)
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
  // Start a "/" or "@" suggestion from the menu: "/" only works at the start, "@" goes after the text.
  function insertTrigger(mark: '@' | '/') {
    setMenu(false)
    setDraft(mark === '/' ? '/' + draft.replace(/^\//, '') : draft + (draft && !/\s$/.test(draft) ? ' ' : '') + '@')
    requestAnimationFrame(() => { const box = textarea.current; if (box) { box.focus(); box.setSelectionRange(mark === '/' ? 1 : box.value.length, mark === '/' ? 1 : box.value.length) } })
  }
  // Gboard's image history cannot reach a web text box, so read the newest file in the Screenshots folder instead.
  const [hasFolder, setHasFolder] = useState(() => { try { return localStorage.getItem('tether-screenshot-folder') === '1' } catch { return false } })
  const [files, setFiles] = useState<{ name: string; path: string; url?: string }[]>([])
  const [viewing, setViewing] = useState<{ name: string; url: string } | null>(null)
  const [uploading, setUploading] = useState('')
  const picker = useRef<HTMLInputElement>(null)
  const suggest = useRef<SuggestHandle>(null)
  // A line that starts with "!" runs as a shell command in the agent's terminal on the server. The box shows it as a terminal prompt.
  const shellMode = pane.agent !== 'shell' && draft.startsWith('!')
  const terminalInput = shellMode || pane.agent === 'shell'
  const canAttach = pane.agent !== 'shell' && pane.writable && !shellMode
  // Long pastes wait as badges above the box. Tap one to read it in place.
  const [pastes, setPastes] = useState<Paste[]>([])
  const [openPaste, setOpenPaste] = useState<number | null>(null)
  // Chat mounts a new composer for each conversation. Cancel work and release previews when this one leaves.
  const lifetime = useRef<AbortController | null>(null)
  const uploadThread = useRef(thread)
  useLayoutEffect(() => { uploadThread.current = thread }, [thread])
  const previewUrls = useRef(new Set<string>())
  const displayedUrls = useRef(new Set<string>())
  useLayoutEffect(() => {
    const saveFocus = textarea.current ? keepInputFocus(textarea.current) : undefined
    const scope = new AbortController()
    const urls = previewUrls.current
    lifetime.current = scope
    return () => {
      saveFocus?.()
      scope.abort()
      for (const url of urls) URL.revokeObjectURL(url)
      urls.clear()
    }
  }, [keepInputFocus])
  useLayoutEffect(() => {
    const shown = new Set(files.flatMap(file => file.url ? [file.url] : []))
    if (viewing) shown.add(viewing.url)
    for (const url of displayedUrls.current) {
      if (!shown.has(url) && previewUrls.current.delete(url)) URL.revokeObjectURL(url)
    }
    displayedUrls.current = shown
  }, [files, viewing])
  const [sending, setSending] = useState(false)
  const form = useRef<HTMLFormElement>(null)
  const dictation = useDictation({ text: draft, setText: text => { if (lifetime.current?.signal.aborted === false) setDraft(text) }, chime, handsFree,
    onHandsFreeDone: () => form.current?.requestSubmit(), onFinished: () => textarea.current?.focus() })
  const { listening, transcribing, source, seconds, error: speechError, setError: setSpeechError, canRecord, toggle: toggleMic } = dictation
  // A phone shows an idle, empty box as one pill row (+, the text field, the mic), as the Claude app does.
  // A tap opens the full box with the model and mode pills. Focus that moves into a sheet the box opened keeps it open.
  const [focused, setFocused] = useState(false)
  // While a press is in flight outside the composer (or chat text is selected), hold the expanded height
  // until release so collapsing on mousedown does not jump a Copy button, drag-select, or double-click.
  const outsidePress = useRef({ pointer: false, mouse: false, inMessages: false, pointerType: '' })
  const pendingCollapse = useRef(false)
  const collapseTimer = useRef<number | null>(null)
  useEffect(() => {
    if (!focused) return
    const clearTimer = () => {
      if (collapseTimer.current !== null) { window.clearTimeout(collapseTimer.current); collapseTimer.current = null }
    }
    const tryCollapse = () => {
      clearTimer()
      const press = outsidePress.current
      if (!pendingCollapse.current || press.pointer || press.mouse) return
      if (form.current?.contains(document.activeElement)) { pendingCollapse.current = false; return }
      if (hasChatSelection(form.current)) return
      pendingCollapse.current = false
      press.pointerType = ''
      setFocused(false)
    }
    const scheduleCollapse = (delay: number) => {
      clearTimer()
      if (!pendingCollapse.current) return
      collapseTimer.current = window.setTimeout(tryCollapse, delay)
    }
    const onPointerDown = (event: PointerEvent) => {
      clearTimer()
      if (form.current?.contains(event.target as Node)) {
        outsidePress.current = { pointer: false, mouse: false, inMessages: false, pointerType: '' }
        pendingCollapse.current = false
        return
      }
      const target = event.target instanceof Element ? event.target : null
      outsidePress.current = {
        pointer: true,
        mouse: outsidePress.current.mouse,
        inMessages: !!target?.closest('.messages, .status-content') && !target.closest('a, button, summary'),
        pointerType: event.pointerType,
      }
    }
    const onMouseDown = (event: MouseEvent) => {
      clearTimer()
      if (form.current?.contains(event.target as Node)) {
        outsidePress.current.mouse = false
        pendingCollapse.current = false
        return
      }
      const target = event.target instanceof Element ? event.target : null
      outsidePress.current.mouse = true
      outsidePress.current.inMessages = !!target?.closest('.messages, .status-content') && !target.closest('a, button, summary')
      if (!outsidePress.current.pointerType) outsidePress.current.pointerType = 'mouse'
    }
    const onRelease = (kind: 'pointer' | 'mouse') => {
      const press = outsidePress.current
      if (kind === 'pointer') press.pointer = false
      else press.mouse = false
      if (press.pointer || press.mouse || !pendingCollapse.current) return
      scheduleCollapse(press.pointerType === 'mouse' && press.inMessages ? 300 : 0)
    }
    const onPointerUp = () => onRelease('pointer')
    const onMouseUp = () => onRelease('mouse')
    const onWindowBlur = () => {
      outsidePress.current = { pointer: false, mouse: false, inMessages: false, pointerType: '' }
      tryCollapse()
    }
    const onSelectionChange = () => {
      if (collapseTimer.current === null) tryCollapse()
    }
    document.addEventListener('pointerdown', onPointerDown, true)
    window.addEventListener('pointerup', onPointerUp, true)
    window.addEventListener('pointercancel', onPointerUp, true)
    document.addEventListener('mousedown', onMouseDown, true)
    window.addEventListener('mouseup', onMouseUp, true)
    window.addEventListener('blur', onWindowBlur)
    document.addEventListener('selectionchange', onSelectionChange)
    return () => {
      clearTimer()
      outsidePress.current = { pointer: false, mouse: false, inMessages: false, pointerType: '' }
      pendingCollapse.current = false
      document.removeEventListener('pointerdown', onPointerDown, true)
      window.removeEventListener('pointerup', onPointerUp, true)
      window.removeEventListener('pointercancel', onPointerUp, true)
      document.removeEventListener('mousedown', onMouseDown, true)
      window.removeEventListener('mouseup', onMouseUp, true)
      window.removeEventListener('blur', onWindowBlur)
      document.removeEventListener('selectionchange', onSelectionChange)
    }
  }, [focused])
  // A removed element fires no blur. Check focus after the sheet closes and collapse the idle box if focus left it.
  useEffect(() => {
    if (menu) return
    const frame = requestAnimationFrame(() => { if (!form.current?.contains(document.activeElement)) setFocused(false) })
    return () => cancelAnimationFrame(frame)
  }, [menu])
  const compact = !focused && !menu && !draft && !files.length && !pastes.length && !listening && !transcribing && !uploading && pane.agent !== 'shell'
  // The one-row tablet and desktop box (CompactChat.css, 640 px and wider) shows + left of the text field.
  // There + also comes first in the form, so Tab and Shift+Tab follow what is on screen (WCAG 2.4.3).
  // The CSS sets --attach-leads where that row applies; the phone pill and every two-row box keep + after the field.
  const [attachLeads, setAttachLeads] = useState(false)
  useLayoutEffect(() => {
    const box = form.current, area = box?.parentElement
    if (!box || !area || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(() => setAttachLeads(getComputedStyle(box).getPropertyValue('--attach-leads').trim() === '1'))
    observer.observe(area)
    return () => observer.disconnect()
  }, [])
  const attachFirst = canAttach && compact && attachLeads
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
  useComposerMorph(form, !desktopCompact && compact)
  // Upload files in order and return how many worked. onSaved runs after each good upload.
  // A second batch (another drop during an upload) waits for the first, so Send stays off until all files are in.
  const uploadQueue = useRef<Promise<unknown>>(Promise.resolve())
  function attach(list: FileList | File[], onSaved?: (index: number) => void): Promise<number> {
    const signal = lifetime.current?.signal
    const chosen = Array.from(list)
    if (!signal || signal.aborted || !chosen.length) return Promise.resolve(0)
    setUploading(current => current || `Uploading ${chosen[0].name || 'file'}…`)
    const run = uploadQueue.current.then(() => attachNow(chosen, signal, onSaved)).finally(() => {
      if (!signal.aborted && uploadQueue.current === run) {
        setUploading('')
        textarea.current?.focus()
      }
    })
    uploadQueue.current = run
    return run
  }
  async function attachNow(chosen: File[], signal: AbortSignal, onSaved?: (index: number) => void): Promise<number> {
    if (signal.aborted) return 0
    setSpeechError('')
    let count = 0
    try {
      for (const [index, file] of chosen.entries()) {
        if (signal.aborted) break
        setUploading(`Uploading ${chosen.length > 1 ? `${index + 1}/${chosen.length} ` : ''}${file.name || 'file'}…`)
        const saved = await uploadFile(file, pane.id, uploadThread.current, signal)
        if (signal.aborted) break
        const url = file.type.startsWith('image/') ? URL.createObjectURL(file) : undefined
        if (url) previewUrls.current.add(url)
        setFiles(current => [...current, { ...saved, url }])
        onSaved?.(index); count++
      }
    } catch (failure) { if (!signal.aborted) setSpeechError(errorText(failure)) }
    return count
  }
  async function attachLatest() {
    closeMenu()
    if (!canPickFolder()) { photos.current?.click(); return }
    try {
      const file = await latestScreenshot()
      if (!file || lifetime.current?.signal.aborted) return
      try { localStorage.setItem('tether-screenshot-folder', '1') } catch { /* private mode */ }
      setHasFolder(true)
      await attach([file])
    } catch (failure) { if (!lifetime.current?.signal.aborted) setSpeechError(errorText(failure)) }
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
      if (lifetime.current?.signal.aborted) return
      step = `read ${handles.length} file(s)`
      const chosen = await Promise.all(handles.map(handle => handle.getFile()))
      if (!chosen.length) throw new Error('No file came back')
      await attach(chosen)
    } catch (failure) {
      if (lifetime.current?.signal.aborted) return
      const name = (failure as Error)?.name || 'Error'
      // Cancel and failure both look like AbortError on some phones, so say it and use the plain picker next time.
      filesFallback.current = true
      setSpeechError(`Files could not ${step} (${name}: ${(failure as Error)?.message || errorText(failure)}). Tap Files again to use the other picker.`)
    }
  }
  async function changeFolder() {
    await forgetFolder()
    if (lifetime.current?.signal.aborted) return
    try { localStorage.removeItem('tether-screenshot-folder') } catch { /* private mode */ }
    setHasFolder(false)
    await attachLatest()
  }
  // Attach files shared from another app (Gallery → Share → Tether) once a session that takes files is open.
  // Wait until the chat has loaded (disabled is false), so the upload carries the current thread.
  useEffect(() => {
    const signal = lifetime.current?.signal
    if (!canAttach || disabled || !signal) return
    void takeShared().then(async shared => {
      const saved = signal.aborted ? 0 : await attach(shared.map(item => item.file), index => void doneShared(shared[index]))
      releaseShared(shared.slice(saved))
    })
  }, [canAttach, disabled, pane.id, thread]) // eslint-disable-line react-hooks/exhaustive-deps
  // Images from a side panel (the browser panel's "Send to chat") arrive as a 'tether-attach' event for this pane.
  // Cancel the event so the panel knows a composer took the files.
  useLayoutEffect(() => {
    const take = (event: Event) => { const detail = (event as CustomEvent<{ pane: string; files: File[] }>).detail; if (detail?.pane !== pane.id || !canAttach || disabled) return; event.preventDefault(); void attach(detail.files) }
    window.addEventListener('tether-attach', take)
    return () => window.removeEventListener('tether-attach', take)
  }, [canAttach, disabled, pane.id, thread]) // eslint-disable-line react-hooks/exhaustive-deps
  useLayoutEffect(() => {
    if (textarea.current) sizeMessageInput(textarea.current)
  }, [draft])
  // A draft can wrap differently when the same chat moves between layouts.
  useEffect(() => {
    const input = textarea.current
    if (!input) return
    let width = input.offsetWidth
    const observer = new ResizeObserver(() => {
      const next = input.offsetWidth
      if (next === width) return
      width = next
      if (width && input.value) {
        sizeMessageInput(input)
        if (document.activeElement === input) showMessageCaret(input)
      }
    })
    observer.observe(input)
    return () => observer.disconnect()
  }, [])
  // Hands-free: a read-aloud reply asks for the mic (listenRequest). A pause after speech stops it and sends.
  const dictationRef = useRef(dictation)
  useLayoutEffect(() => { dictationRef.current = dictation })
  const heardRequest = useRef(listenRequest)
  useEffect(() => {
    if (heardRequest.current === listenRequest) return
    heardRequest.current = listenRequest
    if (!dictationRef.current.active() && micOk) void dictationRef.current.toggle()
  }, [listenRequest, micOk])
  // own: text to send instead of the box (a command picked with Enter). force: skip the unknown-command check.
  async function submit(event?: React.FormEvent, own?: string, force = false) {
    event?.preventDefault()
    const signal = lifetime.current?.signal
    if (!signal || signal.aborted) return
    const waiting = own === undefined ? dictation.finalText() : null
    const typed = own ?? draft
    if (disabled || sending || uploading || (!typed.trim() && !files.length && !pastes.length && !waiting) || (shellMode && !typed.slice(1).trim())) return
    if (!force && !waiting && suggest.current?.check(typed)) return
    dictation.stop()
    const typing = document.activeElement === textarea.current
    setSending(true)
    try {
      const submitted = waiting ? await waiting : typed
      if (signal.aborted) return
      const body = submitted.trim()
      const text = [...files.map(file => file.path), joinPastes(body, pastes)].filter(Boolean).join(' ')
      if (text && await onSend(text)) {
        if (body) remember(historyKind, body)
        setDraft(current => current === submitted ? '' : current)
        if (signal.aborted) return
        browse.current = null
        setFiles(current => current.filter(file => !files.includes(file)))
        setPastes(current => current.filter(paste => !pastes.includes(paste)))
        setOpenPaste(current => pastes.some(paste => paste.id === current) ? null : current)
        if (coarse?.matches) navigator.vibrate?.(10)
      }
    } finally {
      if (!signal.aborted) {
        setSending(false)
        if (typing) requestAnimationFrame(() => textarea.current?.focus())
      }
    }
  }
  // Up on the first line goes to the previous sent prompt; Down on the last line goes forward, then back to the draft.
  // The list: this session's own prompts from the chat (any device, older ones too), then recent sends from this browser
  // that the chat does not show (slash commands, shell lines).
  const historyKind = pane.id
  const browse = useRef<{ at: number; list: string[]; draft: string } | null>(null)
  function walk(event: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || event.nativeEvent.isComposing) return false
    const box = event.currentTarget, start = box.selectionStart, end = box.selectionEnd
    if (start !== end || box.readOnly) return false
    if (event.key === 'ArrowUp' && !draft.slice(0, start).includes('\n')) {
      const state = browse.current ?? { at: -1, list: history(sent, loadHistory(historyKind)), draft }
      const at = state.at === -1 ? state.list.length - 1 : state.at - 1
      if (at < 0 || !state.list.length) return false
      browse.current = { ...state, at }
      setDraft(state.list[at])
      requestAnimationFrame(() => textarea.current?.setSelectionRange(0, 0))
      return true
    }
    if (event.key === 'ArrowDown' && browse.current && !draft.slice(end).includes('\n')) {
      const state = browse.current, at = state.at + 1
      const text = at < state.list.length ? state.list[at] : state.draft
      browse.current = at < state.list.length ? { ...state, at } : null
      setDraft(text)
      requestAnimationFrame(() => textarea.current?.setSelectionRange(text.length, text.length))
      return true
    }
    return false
  }
  // A tap on a button in the composer keeps the focus in the text box. Without this, on a phone the tap first closes
  // the keyboard, the layout jumps, and the tap misses the button. On a desktop the box keeps the caret.
  function keepFocus(event: React.MouseEvent) {
    if (document.activeElement === textarea.current && event.target !== textarea.current && (event.target as HTMLElement).closest('button')) event.preventDefault()
  }
  function terminalKey(key: string) {
    const box = textarea.current
    if (!box || disabled || sending || box.readOnly) return
    box.focus()
    if (key === 'Escape') { onTerminalEscape?.(); return }
    if (key === 'C-c') { onStop(); return }
    if (key === 'ArrowUp' || key === 'ArrowDown') {
      box.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true })); return
    }
    const start = box.selectionStart, end = box.selectionEnd
    if (key === 'Tab') {
      setDraft(draft.slice(0, start) + '\t' + draft.slice(end))
      requestAnimationFrame(() => box.setSelectionRange(start + 1, start + 1))
    } else {
      const at = key === 'ArrowLeft' ? Math.max(0, start - (start === end ? 1 : 0)) : Math.min(draft.length, end + (start === end ? 1 : 0))
      box.setSelectionRange(at, at)
    }
  }
  const attachTools = canAttach && <div className="attach-container" ref={menuRef}>
      <button ref={holdAttach} type="button" className="icon-button attach" aria-label="Add photos and files" aria-haspopup="menu" aria-expanded={!!menu} aria-controls={menu ? menuId : undefined} disabled={disabled || sending || !!uploading}
        onClick={() => { if (menu) closeMenu(); else setMenu('first') }}
        onKeyDown={event => {
          if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || (event.key !== 'ArrowDown' && event.key !== 'ArrowUp')) return
          event.preventDefault()
          setMenu(event.key === 'ArrowDown' ? 'first' : 'last')
        }}><Plus size={21} /></button>
      {menu && <div className="attach-layer" popover="manual" ref={layer}><div className="attach-backdrop" aria-hidden="true" onClick={() => setMenu(false)} /><div id={menuId} className="attach-menu" role="menu" aria-label="Add to message" onKeyDown={menuKey}>
        <span className="attach-grip" aria-hidden="true" />
        <div className="attach-head" role="none"><button role="menuitem" type="button" tabIndex={-1} className="icon-button" aria-label="Close" onClick={closeMenu}><X size={22} /></button><h2 aria-hidden="true">Add to message</h2></div>
        <div className="attach-tiles" role="group" aria-label="Photos and files">
          <button role="menuitem" type="button" tabIndex={-1} onClick={() => { closeMenu(); camera.current?.click() }}><span><Camera size={24} /></span>Camera</button>
          <button role="menuitem" type="button" tabIndex={-1} onClick={() => { closeMenu(); photos.current?.click() }}><span><ImagePlus size={24} /></span>Photos</button>
          <button role="menuitem" type="button" tabIndex={-1} onClick={() => void pickFiles()}><span><Paperclip size={24} /></span>Files</button>
        </div>
        <div className="attach-group" role="group" aria-label="Screenshots">
          <button role="menuitem" type="button" tabIndex={-1} onClick={() => void attachLatest()}><span className="attach-well"><Smartphone size={18} /></span><span className="attach-label">Latest screenshot</span></button>
          {hasFolder && <button role="menuitem" type="button" tabIndex={-1} onClick={() => void changeFolder()}><span className="attach-well"><FolderOpen size={18} /></span><span className="attach-label">Change screenshot folder</span><ChevronRight className="attach-chevron" size={18} /></button>}
        </div>
        {pane.agent !== 'shell' && <div className="attach-group" role="group" aria-label="Context">
          <button role="menuitem" type="button" tabIndex={-1} onClick={() => insertTrigger('@')}><span className="attach-well"><AtSign size={18} /></span><span className="attach-label">Mention a file</span></button>
          <button role="menuitem" type="button" tabIndex={-1} onClick={() => insertTrigger('/')}><span className="attach-well"><Slash size={18} /></span><span className="attach-label">Commands & skills</span></button>
          <button role="menuitem" type="button" tabIndex={-1} onClick={() => { closeMenu(); onTools() }}><span className="attach-well"><Blocks size={18} /></span><span className="attach-label">Plugins & MCP</span><ChevronRight className="attach-chevron" size={18} /></button>
        </div>}
      </div></div>}
    </div>
  return <div className="composer-area">{!disabled && recoverable.length > 0 && <details className="draft-recovery">
    <summary>Recover drafts</summary>
    <ul>{recoverable.map(([key, saved], index) => {
      const id = `${hintId}-draft-${index}`
      const preview = saved.text.trim()
      return <li key={key}>
        <span id={id} dir="auto">{preview.length > 120 ? `${preview.slice(0, 120)}…` : preview || 'Whitespace draft'}</span>
        <button type="button" aria-describedby={id} onClick={() => { onRecover(key); textarea.current?.focus() }}>Restore draft</button>
      </li>
    })}</ul>
  </details>}{pane.agent === 'shell' && <div ref={wheelSideways} className="shell-key-strip" role="group" aria-label="Terminal keys" onMouseDown={keepFocus}>
    {([['Escape', 'esc', 'Send Escape to terminal'], ['Tab', 'tab', 'Insert tab'], ['C-c', 'ctrl+c', 'Stop command'], ['ArrowUp', '↑', 'Previous command'], ['ArrowDown', '↓', 'Next command'], ['ArrowLeft', '←', 'Move cursor left'], ['ArrowRight', '→', 'Move cursor right']] as const).map(([key, label, title]) => <button key={key} type="button" title={title} aria-label={title} disabled={disabled || sending || listening || transcribing} onClick={() => terminalKey(key)}>{label}</button>)}
  </div>}<Suggestions ref={suggest} api={api} pane={pane} draft={draft} setDraft={setDraft} focus={() => textarea.current?.focus()} run={text => { setDraft(text); void submit(undefined, text, true) }} sendAnyway={() => void submit(undefined, undefined, true)} /><form className={`composer${shellMode ? ' shell-mode' : ''}${compact ? ' compact' : ''}`} ref={form} onSubmit={submit} onMouseDown={keepFocus}
    onFocus={event => {
      if (collapseTimer.current !== null) { window.clearTimeout(collapseTimer.current); collapseTimer.current = null }
      pendingCollapse.current = false
      // Keep an idle desktop control in place between pointer down and click.
      // A leading + keeps the one row too, so the next Tab goes on to the text field beside it. So do the
      // Waiting pill and the mic button, which the phone's one row also shows: moving the mic on focus
      // shifts it under the tap before click fires (listening expands the box itself).
      if (event.target.matches('.composer-input > textarea') || (!desktopCompact && !(attachFirst && event.target as Element === attachButton.current) && !event.target.closest('.wait-pill, button.mic'))) setFocused(true)
    }} onBlur={event => {
      const next = event.relatedTarget as HTMLElement | null
      if (next && (event.currentTarget.contains(next) || next.closest('dialog') || next.hasAttribute('data-clipboard'))) return
      if (outsidePress.current.pointer || outsidePress.current.mouse || hasChatSelection(form.current)) {
        pendingCollapse.current = true
        return
      }
      setFocused(false)
    }}>
    {files.length + pastes.length > 0 && <ul className="attachments" aria-label="Attached files and pasted text">{files.map((file, index) => <li key={file.path} className="chip">{file.url ? <button type="button" className="chip-view" aria-label={`View ${file.name}`} onClick={() => setViewing({ name: file.name, url: file.url! })}><img src={file.url} alt="" /><span>{file.name}</span></button> : <><Paperclip size={13} /><span>{file.name}</span></>}<button type="button" aria-label={`Remove ${file.name}`} onClick={() => setFiles(current => current.filter((_, at) => at !== index))}><X size={14} /></button></li>)}{pastes.map(paste => <PasteChip key={paste.id} paste={paste} open={openPaste === paste.id} onToggle={() => setOpenPaste(openPaste === paste.id ? null : paste.id)} onEdit={() => { setDraft(inlinePaste(draft, paste)); setPastes(current => current.filter(item => item.id !== paste.id)); setOpenPaste(null); textarea.current?.focus() }} onRemove={() => { setPastes(current => current.filter(item => item.id !== paste.id)); textarea.current?.focus() }} />)}</ul>}
    <ImageViewer image={viewing} close={() => setViewing(null)} items={files.flatMap(file => file.url ? [{ name: file.name, url: file.url }] : [])} onSelect={setViewing} />
    {canAttach && <>
      <input ref={picker} type="file" multiple accept={FILES_ACCEPT} hidden onChange={event => { const chosen = Array.from(event.target.files ?? []); event.target.value = ''; void attach(chosen) }} />
      <input ref={photos} type="file" multiple accept="image/*,video/*" hidden onChange={event => { const chosen = Array.from(event.target.files ?? []); event.target.value = ''; void attach(chosen) }} />
      <input ref={camera} type="file" accept="image/*" capture="environment" hidden onChange={event => { const chosen = Array.from(event.target.files ?? []); event.target.value = ''; void attach(chosen) }} />
    </>}{attachFirst && attachTools}
    <div className="composer-input">{pane.agent === 'shell' && <span className="terminal-sigil" aria-hidden="true">$</span>}{shellMode && <span className="shell-prompt" title={pane.dir ? `Runs in ${pane.dir}` : undefined}><span className="shell-folder">{shortFolder(pane.dir)}</span><span aria-hidden="true">$</span></span>}
    <textarea className={terminalInput ? 'shell-input' : undefined} onKeyDown={event => {
      if (browse.current && walk(event)) event.preventDefault()
      else if (suggest.current?.key(event)) event.preventDefault()
      else if (walk(event)) event.preventDefault()
      else if (shellMode && event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); setDraft(draft.slice(1)) }
      else if (shellMode && event.key === 'Backspace' && !draft.slice(1).trim() && event.currentTarget.selectionEnd <= 1) { event.preventDefault(); setDraft(draft.slice(1)) }
      else if (sendsOnEnter(event)) { event.preventDefault(); event.currentTarget.form?.requestSubmit() } }} onPaste={event => { if (canAttach && event.clipboardData.files.length) { event.preventDefault(); void attach(event.clipboardData.files); return }
      const raw = event.clipboardData.getData('text/plain'), pasted = terminalText(raw), box = event.currentTarget
      if (canAttach && !box.readOnly && longPaste(pasted)) { event.preventDefault(); setPastes(current => [...current, pasteOf(pasted, !draft.slice(0, box.selectionStart).trim())]) }
      else if (!box.readOnly && pasted !== raw) { event.preventDefault(); const start = box.selectionStart, end = box.selectionEnd; setDraft(draft.slice(0, start) + pasted + draft.slice(end)); requestAnimationFrame(() => { box.setSelectionRange(start + pasted.length, start + pasted.length) }) } }} ref={textarea} aria-label={pane.agent === 'shell' ? 'Run a command' : shellMode ? 'Shell command' : `Message ${chatTitle(pane)}`} aria-describedby={shellMode ? hintId : undefined} spellCheck={!terminalInput} autoCapitalize={terminalInput ? 'none' : undefined} autoCorrect={terminalInput ? 'off' : undefined} placeholder={hint ?? (pane.agent === 'shell' ? 'Run a command' : `Message ${chatTitle(pane)}`)} rows={1} value={draft} readOnly={listening || transcribing || sending} disabled={disabled} onChange={event => setDraft(event.target.value)} /></div>
    <div className="composer-controls"><div>{!attachFirst && attachTools}{!uploading && !listening && !transcribing && options}<span className="composer-status" aria-live="polite">{uploading || (listening ? `${source === 'server' ? 'Server voice' : 'Browser voice'} · ${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}` : transcribing ? 'Converting (server)…' : pane.agent === 'shell' ? 'Terminal input' : shellMode ? 'Shell mode' : '')}</span>{!draft && !files.length && !pastes.length && pane.agent !== 'shell' && !listening && !transcribing && !uploading && <span className="composer-keys" aria-hidden="true"><span><kbd>↵</kbd> send</span><span><kbd>⇧↵</kbd> new line</span><span><kbd>/</kbd> commands</span><span><kbd>!</kbd> shell</span></span>}</div><div>
      {micOk && canRecord && (transcribing
        ? <button type="button" className="icon-button mic active" aria-label="Stop converting and keep the live text" onClick={() => dictation.cancelConverting()}><X size={19} /></button>
        : <button type="button" className={`icon-button mic ${listening ? 'active' : ''}`} aria-label={listening ? 'Stop recording' : 'Start voice input'} aria-pressed={listening} aria-keyshortcuts="Alt+V" title={`${listening ? 'Stop recording' : 'Voice input'} (${keyLabel('⌥V')})`} disabled={disabled || sending} onClick={() => void toggleMic()}>{listening ? <Square size={18} /> : <Mic size={20} />}</button>)}
      {working && !draft.trim() && !files.length && !pastes.length
        ? <button type="button" className="primary send-button stop-button" aria-label={pane.agent === 'shell' ? 'Stop command (Ctrl+C)' : 'Stop response (Esc)'} disabled={disabled} onClick={onStop}><Square size={15} fill="currentColor" /></button>
        : shellMode
          ? <button className="primary send-button run-button" aria-label="Run command" disabled={disabled || sending || !!uploading || !draft.slice(1).trim()}><CornerDownLeft size={16} />Run</button>
          : <button className="primary send-button" aria-label={pane.agent === 'shell' ? 'Run command' : 'Send message'} disabled={disabled || sending || !!uploading || (!draft.trim() && !files.length && !pastes.length)}><ArrowUp size={21} /></button>}
    </div></div>
  </form>{shellMode && <p className="shell-hint" id={hintId}>Runs on {host} · Esc or Backspace on empty leaves shell mode</p>}{(error || speechError) && <p className="composer-error error" role="alert" tabIndex={0}>{error || speechError}{error && errorAction}</p>}</div>
}

// Desktop (a mouse or trackpad): Enter sends, Shift+Enter adds a line. Phone soft keyboard: Enter adds a line, as before.
// Ctrl/Cmd+Enter sends everywhere. An open IME composition (Chinese, Japanese input) keeps its Enter.
const desktop = typeof matchMedia === 'function' ? matchMedia('(hover: hover) and (pointer: fine)') : null
const coarse = typeof matchMedia === 'function' ? matchMedia('(pointer: coarse)') : null  // a phone: a light tap on send
function sendsOnEnter(event: React.KeyboardEvent) {
  if (event.key !== 'Enter' || event.nativeEvent.isComposing || event.shiftKey || event.altKey) return false
  return event.ctrlKey || event.metaKey || !!desktop?.matches
}
