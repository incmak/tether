// Panes shown as a live terminal; kept for the visit so switching panes and back keeps the mode.
export const terminalPanes = new Set<string>()
const EVENT = 'tether:terminal'

// Show the terminal view of a pane from outside its chat (Quick Reply): the next chat of this pane opens on it, and a
// chat already open on it switches to it now.
export function showTerminal(paneId: string) {
  terminalPanes.add(paneId)
  window.dispatchEvent(new CustomEvent(EVENT, { detail: paneId }))
}

export function onShowTerminal(paneId: string, show: () => void) {
  const listener = (event: Event) => { if ((event as CustomEvent<string>).detail === paneId) show() }
  window.addEventListener(EVENT, listener)
  return () => window.removeEventListener(EVENT, listener)
}
