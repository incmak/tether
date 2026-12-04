import { installTerminalIme } from './terminalIme'
export { installTerminalIme } from './terminalIme'

type TerminalWindow = Window & { term?: Parameters<typeof installTerminalIme>[1] }

const attached = new WeakSet<HTMLIFrameElement>()

export function attachTerminalIme(frame: HTMLIFrameElement): void {
  if (attached.has(frame)) return
  attached.add(frame)

  let timer: ReturnType<typeof setTimeout> | undefined
  const check = (tries: number) => {
    clearTimeout(timer)
    timer = undefined
    if (!frame.isConnected) return

    let win: TerminalWindow | null
    let frameDocument: Document
    try {
      win = frame.contentWindow
      if (!win) return
      frameDocument = win.document
      if (frameDocument.URL === 'about:blank') return
    } catch {
      return // A cross-origin frame cannot expose its terminal.
    }

    const poll = () => {
      if (!frame.isConnected) return
      let term: TerminalWindow['term']
      try {
        // A WindowProxy can stay the same when the iframe navigates.
        if (frame.contentWindow !== win || win.document !== frameDocument) return
        term = win.term
      } catch {
        return
      }
      if (term) installTerminalIme(win, term)
      else if (--tries > 0) timer = setTimeout(poll, 250)
    }
    poll()
  }
  frame.addEventListener('load', () => check(20))
  check(1)
}
