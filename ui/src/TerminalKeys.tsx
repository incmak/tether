// The keys a phone keyboard does not have. Each sends the bytes that the same key on a real keyboard sends.
type Key = { label: string; name: string; data: string }
const CONTROL_KEYS: Key[] = [  // ^C starts the row: it is the key furthest from Enter
  { label: '^C', name: 'Ctrl+C', data: '\x03' },
  { label: 'Esc', name: 'Escape', data: '\x1b' },
  { label: 'Tab', name: 'Tab', data: '\t' },
  { label: '⇧Tab', name: 'Shift+Tab', data: '\x1b[Z' },
]
const MOVE_KEYS: Key[] = [
  { label: '←', name: 'Left', data: '\x1b[D' },
  { label: '↑', name: 'Up', data: '\x1b[A' },
  { label: '↓', name: 'Down', data: '\x1b[B' },
  { label: '→', name: 'Right', data: '\x1b[C' },
  { label: '⏎', name: 'Enter', data: '\r' },
]

/** The key row under the live terminal on touch screens (App.css hides it elsewhere). */
export function TerminalKeys({ onKey, inert }: { onKey: (data: string) => void; inert: boolean }) {
  return <div className="terminal-keys" role="group" aria-label="Terminal keys" inert={inert}>
    {[CONTROL_KEYS, MOVE_KEYS].map(keys => <div key={keys[0].name} style={{ flex: `${keys.length} 1 ${keys.length * 50}px` }}>
      {keys.map(key => <button key={key.name} type="button" aria-label={key.name} data-ui={key.name} onClick={() => onKey(key.data)}>{key.label}</button>)}
    </div>)}
  </div>
}
