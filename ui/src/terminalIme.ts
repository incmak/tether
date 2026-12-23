import { isAndroidBrowser } from './androidBrowser'

type ImeTerm = {
  element?: HTMLElement
  input?: (data: string, wasUserInput: boolean) => void
  _core?: { coreService?: { triggerDataEvent?: (data: string, wasUserInput: boolean) => void } }
  onKey?: (listener: (event: { domEvent: KeyboardEvent }) => void) => unknown
}

export function imeDiff(sent: string, next: string): string {
  const before = Array.from(sent), after = Array.from(next)
  let prefix = 0
  while (prefix < before.length && before[prefix] === after[prefix]) prefix++
  return '\x7f'.repeat(before.length - prefix) + after.slice(prefix).join('').replace(/\r?\n/g, '\r')
}

/** Send bytes as if the user typed them. undefined: the terminal is not ready, or ttyd/xterm changed its API. */
export function terminalInput(term: ImeTerm | undefined): ((data: string) => void) | undefined {
  if (typeof term?.input === 'function') return data => term.input?.(data, true)
  const core = term?._core?.coreService
  if (typeof core?.triggerDataEvent === 'function') return data => core.triggerDataEvent?.(data, true)
}

// The key row dispatches this on xterm's textarea after each key. The key can submit or move the cursor, so the text the
// keyboard still holds is no longer the text before the cursor: a later autocorrect must not delete from the new place.
export const KEY_SENT = 'tether-key-sent'

export function installTerminalIme(win: Window, term: ImeTerm): void {
  const marked = win as Window & { __tetherIme?: boolean }
  // Android soft keyboards send keyCode 229 even in desktop-site mode, which triggers xterm's broken textarea diff.
  if (marked.__tetherIme || !isAndroidBrowser(win.navigator)) return
  const textarea = term.element?.querySelector<HTMLTextAreaElement>('.xterm-helper-textarea')
  if (!textarea) return
  const send = terminalInput(term)
  if (!send) {
    console.warn('Android terminal IME fix is off. The ttyd/xterm input API changed (expected ttyd 1.7.4).')
    return
  }
  marked.__tetherIme = true

  // Chromium resets the caret after a commit when the helper still has its initial zero size.
  textarea.style.minWidth = '1px'
  textarea.style.minHeight = '1px'

  let sent = textarea.value
  let sentKeypress = false
  term.onKey?.(({ domEvent }) => {
    if (domEvent.type === 'keypress' && domEvent.target === textarea) sentKeypress = true
  })
  const isImeKey = (event: Event) => event.type === 'keydown' && (event as KeyboardEvent).keyCode === 229
  const capture = (event: Event) => {
    if (event.target !== textarea) return
    if (event.type === 'keydown') {
      sentKeypress = false
      if (!isImeKey(event)) return
    }
    event.stopImmediatePropagation()
    if (event.type !== 'input') return
    const next = textarea.value
    // xterm can send a hardware keypress before Chromium inserts the same character.
    if (!sentKeypress || (event as InputEvent).inputType !== 'insertText') {
      const data = imeDiff(sent, next)
      if (data) send(data)
    }
    sentKeypress = false
    sent = next
  }
  for (const type of ['compositionstart', 'compositionupdate', 'compositionend', 'input', 'keydown']) {
    win.addEventListener(type, capture, true)
  }

  const resync = (event: Event) => {
    if (event.target === textarea && !isImeKey(event)) sent = textarea.value
  }
  textarea.addEventListener('keyup', () => { sentKeypress = false })
  textarea.addEventListener(KEY_SENT, () => { textarea.value = ''; sent = '' })
  for (const type of ['keydown', 'paste', 'blur', 'focusout']) win.addEventListener(type, resync)
  // Enter and paste stop propagation in xterm, and blur does not bubble. Run after xterm on the target too.
  textarea.addEventListener('keydown', resync, true)
  textarea.addEventListener('paste', resync)
  textarea.addEventListener('blur', resync)
}
