import { RetryButton } from './Retry'
import { useEffect, useRef, useState, useLayoutEffect } from 'react'
import { SquareTerminal } from 'lucide-react'
import { copyText } from './clipboard'
import { Linked } from './Messages'
import { joinRows } from './terminalRows'
import { installTerminalIme, KEY_SENT, terminalInput } from './terminalIme'
import { TerminalKeys } from './TerminalKeys'
import { dragSelect, touchScroll } from './terminalMouse'



































type TtydTerm = { cols: number; rows: number; options: { fontSize: number }; element?: HTMLElement; fit: () => void; focus: () => void; onTitleChange: (listener: (title: string) => void) => unknown
  buffer?: { active: { viewportY: number; getLine: (row: number) => { isWrapped: boolean; translateToString: (trim: boolean) => string } | undefined } } }
const TERM_FONT = 13, TERM_MIN_FONT = 9
const BACK_TO_LIVE = '\x1b[<99;1;1M'  // a mouse report with a button that no mouse has: split_mouse in pane_view.py reads it

const termWindow = (frame: HTMLIFrameElement | null) => frame?.contentWindow as (Window & { term?: TtydTerm }) | null | undefined

// ttyd makes the terminal after it gets its token, so on a slow network that is long after the page loads.
function withTerm(frame: HTMLIFrameElement, run: (win: Window, term: TtydTerm) => void) {
  const win = termWindow(frame)
  if (win?.term) run(win, win.term)
  else if (frame.isConnected) setTimeout(() => withTerm(frame, run), 250)
}

// ttyd reports a lost connection only in its overlay, which hideResizeOverlay hides. After the loss it drops all input.
function lostConnection(term: TtydTerm): 'reconnecting' | 'closed' | null {
  const text = term.element?.querySelector(':scope > div[style*="xx-large"]')?.textContent ?? ''
  return text === 'Reconnecting...' ? 'reconnecting' : text === 'Connection Closed' || text === 'Press ⏎ to Reconnect' ? 'closed' : null
}

// Read this client's viewport. No terminal input, tmux setting, or shared pane changes.
// paneCols: the pane's own width (from fitPane). The terminal can be a column wider, so a full pane row would look short.
function terminalText(frame: HTMLIFrameElement, paneCols = 0): string | null {
  const term = (frame.contentWindow as (Window & { term?: TtydTerm }) | null)?.term
  const buffer = term?.buffer?.active
  if (!term || !buffer) return null
  const rows: { text: string; wrapped: boolean }[] = []
  for (let row = buffer.viewportY; row < buffer.viewportY + term.rows; row++) {
    const line = buffer.getLine(row)
    if (!line) break
    rows.push({ text: line.translateToString(true), wrapped: line.isWrapped })
  }
  return joinRows(rows, paneCols && paneCols < term.cols ? paneCols : term.cols)
}

// The pane's own width arrives in the terminal title ("tether-pane 80x24", from pane_view on the server).
// " back=12" at the end says that the view is scrolled up 12 lines.
// Make the font smaller until the pane fits the phone. Below 9 px, keep 9 px and scroll sideways.
// onTitle: the pane is on screen, scrolled up this many lines.
function fitPane(frame: HTMLIFrameElement, term: TtydTerm, box: HTMLElement, setWidth: (width: number | null) => void, paneCols: { current: number }, onTitle: (back: number) => void) {
  let cols = 0
  // grow: only a resized box may make the font bigger. A zoomed shell takes the terminal's width, so its title follows every
  // font change; if a title change could also grow the font, the two would chase each other (the 103x66 / 106x66 flicker).
  const fit = (grow: boolean) => {
    if (!cols) return
    term.fit()  // the box may have changed; the font stays
    const font = term.options.fontSize
    if (cols <= term.cols && (font === TERM_FONT || !grow)) return  // the pane fits at this font
    const inner = term.element?.clientWidth || frame.clientWidth
    const cell = inner / Math.max(1, term.cols) / font  // the width of one column for each px of font size
    const chrome = Math.max(0, frame.clientWidth - inner)
    const available = box.clientWidth - chrome
    const size = Math.floor(available / (cols * cell) * 2 + 0.01) / 2  // 0.01: float error must not drop a whole half step
    const next = size >= TERM_MIN_FONT ? Math.min(TERM_FONT, size) : TERM_MIN_FONT
    setWidth(size >= TERM_MIN_FONT ? null : Math.ceil(cols * cell * TERM_MIN_FONT + chrome + 4))
    if (next < font || (grow && next > font)) { term.options.fontSize = next; term.fit() }
  }
  term.onTitleChange(title => {
    const match = /^tether-pane (\d+)x\d+(?: back=(\d+))?$/.exec(title)
    if (match) onTitle(Number(match[2] ?? 0))
    if (match && Number(match[1]) !== cols) { cols = paneCols.current = Number(match[1]); fit(false) }
  })
  const resize = new ResizeObserver(() => fit(true))
  resize.observe(box)
  frame.contentWindow?.addEventListener('pagehide', () => resize.disconnect(), { once: true })
}

function attachDragSelect(win: Window, term: TtydTerm, paneCols: { current: number }, onCopied: () => void) {
  dragSelect(win, term as unknown as Parameters<typeof dragSelect>[1], () => paneCols.current, onCopied)
  installTerminalIme(win, term)
  touchScroll(win, term, data => terminalInput(term)?.(data))
  hideResizeOverlay(win.document)
}

// ttyd shows "106x66" in the middle of the terminal on every resize, and "✂" on every copy. Tether shows its own "Copied".
// ttyd builds that box with an inline style and does not expose its switch (-t disableResizeOverlay) to the page.
function hideResizeOverlay(doc: Document) {
  if (doc.getElementById('tether-no-overlay')) return
  const style = doc.createElement('style')
  style.id = 'tether-no-overlay'
  style.textContent = '.xterm > div[style*="xx-large"] { display: none !important; }'
  doc.head.append(style)
}

// The live terminal (ttyd through the server). Each tab has its own tmux window, so the view always shows the tab's pane, zoomed to fit.
// shell: Tether's own side shell (TerminalPanel). Its window holds only this pane, so the view zooms it to fit and shows no view switch.
// fixed: the window keeps its own size (btop needs a minimum), so the view never resizes it and scales the font instead.
export function LiveTerminal({ paneId, onChat, shell = false, fixed = false, onImages }: { onImages?: (files: File[]) => void; paneId: string; onChat: () => void; shell?: boolean; fixed?: boolean }) {
  const [status, setStatus] = useState<'checking' | 'ok' | 'down'>('checking')
  const [attempt, setAttempt] = useState(0)
  const [pasteHint, setPasteHint] = useState('')
  const [width, setWidth] = useState<number | null>(null)
  const arg = fixed ? paneId : 'z' + paneId
  const box = useRef<HTMLDivElement>(null)
  const frame = useRef<HTMLIFrameElement>(null)
  const paneCols = useRef(0)
  const textBox = useRef<HTMLPreElement>(null)
  const [selection, setSelection] = useState<string | null>(null)
  const [hasSelection, setHasSelection] = useState(false)
  const [copyStatus, setCopyStatus] = useState('')
  const [back, setBack] = useState(0)  // lines the view is scrolled up; 0 is the live screen
  const [keyError, setKeyError] = useState('')
  useEffect(() => {  // the message covers the last lines of the terminal
    if (!keyError) return
    const timer = setTimeout(() => setKeyError(''), 5000)
    return () => clearTimeout(timer)
  }, [keyError])
  // The terminal that has shown its pane. Before that, ttyd's socket is not open and ttyd drops all input without a word.
  const connected = useRef<TtydTerm | null>(null)
  const hadFocus = useRef(false)  // the terminal had the focus when the press on the row began
  const terminalHasFocus = () => document.activeElement === frame.current &&
    !!termWindow(frame.current)?.document.activeElement?.matches('.xterm-helper-textarea')
  const focusTerminal = () => { const win = termWindow(frame.current); win?.focus(); win?.term?.focus() }
  const send = (data: string) => {
    const term = termWindow(frame.current)?.term, input = terminalInput(term), lost = term && lostConnection(term)
    if (input && !lost && term === connected.current) { input(data); setKeyError(''); return true }
    setKeyError(`Not sent. The terminal ${lost === 'closed' ? 'was disconnected' : lost ? 'is reconnecting' : 'is still connecting'}.`)
    if (lost === 'closed') { setStatus('checking'); setAttempt(attempt + 1) }  // load it again: a phone has no other way back
    return false
  }
  const pressKey = (data: string) => {
    if (send(data)) termWindow(frame.current)?.term?.element?.querySelector('.xterm-helper-textarea')?.dispatchEvent(new Event(KEY_SENT))
    if (hadFocus.current) focusTerminal()
  }
  const backToLive = (byKeyboard: boolean) => {
    // The button goes away, so the focus moves to the terminal. On a touch screen that would open the phone keyboard.
    // Some Chromium versions report a finger tap as detail 0, as a key press does; only a key press has no pointer type.
    if (send(BACK_TO_LIVE) && (byKeyboard || hadFocus.current || matchMedia('(pointer: fine)').matches)) focusTerminal()
  }
  const [dragCopied, setDragCopied] = useState(false)  // a drag in the live terminal copied its text
  const copyTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  useEffect(() => () => { if (copyTimer.current !== null) clearTimeout(copyTimer.current) }, [])
  const [selectionFor, setSelectionFor] = useState({ arg, attempt })
  if (selectionFor.arg !== arg || selectionFor.attempt !== attempt) {
    setSelectionFor({ arg, attempt }); setSelection(null); setCopyStatus(''); setHasSelection(false)
  }
  const selectText = () => {
    if (selection !== null) { setSelection(null); setCopyStatus(''); return }
    const text = frame.current ? terminalText(frame.current, paneCols.current) : null
    if (text === null) { setCopyStatus('The terminal is still connecting. Try again.'); return }
    setSelection(text); setHasSelection(false); setCopyStatus('')
  }
  // The text selected inside the copy view, or '' when nothing there is selected.
  const pickedText = () => {
    const picked = window.getSelection(), box = textBox.current
    return picked && box && !picked.isCollapsed && box.contains(picked.anchorNode) && box.contains(picked.focusNode) ? picked.toString() : ''
  }
  useEffect(() => {
    if (selection === null) return
    const changed = () => setHasSelection(!!pickedText())
    document.addEventListener('selectionchange', changed)
    return () => document.removeEventListener('selectionchange', changed)
  }, [selection])
  const copySelection = async () => {
    if (selection === null) return
    const text = pickedText() || selection
    try { await copyText(text); setCopyStatus('Copied to clipboard.') }
    catch { setCopyStatus('Could not copy. Use the selection menu to copy the text.') }
  }
  // Load ttyd once. A separate availability check downloads its entire HTML bundle before the iframe can start.
  const paste = useRef(onImages)
  useLayoutEffect(() => { paste.current = onImages }, [onImages])
  if (status !== 'down') return <div className="live-terminal-wrap">
    <div className="terminal-bar">
      <button type="button" className={`terminal-zoom${selection !== null ? ' active' : ''}`} aria-pressed={selection !== null} onClick={selectText}>{selection !== null ? 'Back to terminal' : 'Select text'}</button>
      {selection !== null && <button type="button" className="terminal-zoom" onPointerDown={event => event.preventDefault()} onClick={() => void copySelection()}>{hasSelection ? 'Copy selection' : 'Copy all'}</button>}
      {status === 'checking' && <span role="status">Connecting to the terminal…</span>}
      {pasteHint && <span role="status">{pasteHint}</span>}</div>
    {(selection !== null || copyStatus) && <p className="terminal-selection-hint" role="status">{copyStatus || 'Drag or long-press to select text. Links open in a new tab. This copy stays still until you return to the terminal.'}</p>}
    <div ref={box} className={`live-terminal-box${selection !== null ? ' selecting' : ''}`}><iframe ref={frame} key={`${attempt}:${arg}`} className="live-terminal" title="Live terminal" style={width ? { width } : undefined} inert={selection !== null}
      src={`/terminal/live/?arg=${encodeURIComponent(arg)}`} onLoad={event => {
        const win = event.currentTarget.contentWindow
        if (!win || event.currentTarget.contentDocument?.contentType !== 'text/html') { setStatus('down'); return }
        setStatus('ok')
        setBack(0)
        setPasteHint('')
        win.addEventListener('paste', event => {
          setPasteHint('')
          const files = Array.from(event.clipboardData?.files ?? [])
          if (!files.length || !paste.current || !files.every(file => file.type.startsWith('image/'))) return
          event.preventDefault()
          event.stopImmediatePropagation()
          paste.current(files)
        }, true)
        win.addEventListener('keydown', event => {
          if (event.key !== 'Control') setPasteHint('')
          // On macOS Ctrl+V asks Codex to read the remote X11 clipboard. Cmd+V delivers the local paste event.
          if (!paste.current || !event.ctrlKey || event.metaKey || event.altKey || event.shiftKey ||
              event.key !== 'v' || !win.navigator.platform.startsWith('Mac')) return
          event.preventDefault()
          event.stopImmediatePropagation()
          setPasteHint('Use ⌘V to paste from your Mac.')
        }, true)
        paneCols.current = 0
        const loaded = event.currentTarget
        withTerm(loaded, (win, term) => {
          if (box.current) fitPane(loaded, term, box.current, setWidth, paneCols, lines => { connected.current = term; setBack(lines) })
          attachDragSelect(win, term, paneCols, () => {
            setDragCopied(true)
            if (copyTimer.current !== null) clearTimeout(copyTimer.current)
            copyTimer.current = setTimeout(() => setDragCopied(false), 2000)
          })
        })
      }} />
      {/* A wrapped view: a long URL wraps on screen and still copies as one line. */}
      {selection !== null && <pre ref={textBox} className="terminal-select-text" tabIndex={0} aria-label="Terminal text"
        onClickCapture={event => { if (pickedText()) event.preventDefault() }}  // a drag that ends on a link selects; it does not open the link
        onPointerUp={event => { if (event.pointerType === 'mouse' && pickedText()) void copySelection() }}><Linked text={selection} /></pre>}</div>
    {/* A press here must not take the focus from the terminal: the phone keyboard would close. */}
    <div className="terminal-foot" onPointerDown={event => { hadFocus.current = terminalHasFocus(); event.preventDefault() }}
      onMouseDown={event => event.preventDefault()} onKeyDown={() => { hadFocus.current = false }}>
      {/* Overlays, so the terminal does not move: a resize would clear the selection. */}
      <div className="terminal-over">
        <p className="terminal-key-error" role="status">{keyError}</p>
        {back > 0 && selection === null && <button type="button" className="terminal-live" onClick={event => backToLive(event.detail === 0 && !(event.nativeEvent as PointerEvent).pointerType)}>Back to live</button>}
      </div>
      <p className={`terminal-copied${dragCopied ? ' shown' : ''}`} role="status">{dragCopied ? 'Copied to clipboard' : ''}</p>
      {!fixed && <TerminalKeys onKey={pressKey} inert={selection !== null} />}
    </div></div>
  return <div className="live-terminal-empty">
    <SquareTerminal size={28} strokeWidth={1.4} /><p role="alert"><strong>Could not connect to the terminal.</strong></p>
    <div>{!shell && <button type="button" className="secondary" onClick={onChat}>Back to chat</button>}<RetryButton className="primary" onRetry={() => { setStatus('checking'); setAttempt(attempt + 1) }} /></div></div>
}

// Claude draws a text block and writes it to the transcript at almost the same moment, so most previews last under a second.
// Show one only after it stays for PREVIEW_HOLD_MS: a slow transcript write still shows, a flash does not.
