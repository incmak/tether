import { useEffect, useState } from 'react'
import './FileToast.css'

export interface FileMessage { text: string; undo?: () => Promise<void> }

/** The message after a file action. With Undo it stays 10 seconds, and longer while the pointer or the focus is on it. */
export function FileToast({ message, className, onDone }: { message: FileMessage | null; className: string; onDone: () => void }) {
  const [held, setHeld] = useState(false)
  const [last, setLast] = useState(message)
  if (last !== message) { setLast(message); setHeld(false) }
  useEffect(() => {
    if (!message || held) return
    const timer = setTimeout(onDone, message.undo ? 10000 : Math.max(4000, message.text.length * 60))
    return () => clearTimeout(timer)
  }, [message, held, onDone])
  if (!message) return null
  return <div className={`toast app-toast file-toast ${className}`} role="status" onMouseEnter={() => setHeld(true)} onMouseLeave={() => setHeld(false)} onFocus={() => setHeld(true)} onBlur={() => setHeld(false)}>
    <span>{message.text}</span>
    {message.undo && <button type="button" onClick={() => { onDone(); void message.undo?.() }}>Undo</button>}
  </div>
}
