import { useEffect, useRef, useState } from 'react'
import { ArrowDown, ArrowUp, BookMarked, Pencil, Trash2, X } from 'lucide-react'
import { errorText } from './api'
import { confirmedGroupOf, groupOfSession } from './areas'
import { useModal } from './hooks'
import type { Anchor } from './hooks'
import type { SaveGroups, SessionGroup } from './Organize'
import type { Prefs, RemoveGroup } from './prefs'
import { useActionsDialog } from './Sheets'
import type { Session } from './Sidebar'

export function GroupActions({ group, prefs, sessions, saveGroups, removeGroup, refresh, at, onContext, onArchiveFailure, onClose }: {
  group: SessionGroup; prefs: Prefs; sessions: Session[]; saveGroups: SaveGroups; removeGroup: RemoveGroup; refresh: () => Promise<unknown>
  at?: Anchor; onContext: (opener: HTMLButtonElement) => void; onArchiveFailure: (path: string) => void; onClose: () => void
}) {
  const [mode, setMode] = useState<'menu' | 'rename' | 'remove'>('menu')
  const [name, setName] = useState(group.name)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const renameTrigger = useRef<HTMLButtonElement>(null)
  const removeTrigger = useRef<HTMLButtonElement>(null)
  const dialog = useActionsDialog(at, () => { if (!pending) onClose() })
  const index = prefs.groups.findIndex(item => item.id === group.id)
  const members = sessions.filter(session => confirmedGroupOf(session, prefs) === group.id)
  // The count the user sees under the heading, legacy members included: they also fall back to Ungrouped.
  const shown = sessions.filter(session => groupOfSession(session, prefs) === group.id).length
  const upButton = useRef<HTMLButtonElement>(null)
  const downButton = useRef<HTMLButtonElement>(null)
  const moved = useRef<-1 | 1 | 0>(0)
  useEffect(() => {
    // After a move the buttons are enabled again; focus the same direction, or the other one at an end of the list.
    if (pending || !moved.current) return
    const first = moved.current < 0 ? upButton.current : downButton.current
    const other = moved.current < 0 ? downButton.current : upButton.current
    moved.current = 0
    ;(first && !first.disabled ? first : other)?.focus()
  }, [pending, index])

  async function run(action: () => Promise<void>, close = true) {
    setPending(true); setError('')
    try { await action(); if (close) onClose() }
    catch (failure) { setError(errorText(failure)) }
    finally { setPending(false) }
  }

  function rename(event: React.FormEvent) {
    event.preventDefault()
    const clean = name.trim()
    if (!clean || Array.from(clean).length > 40) { setError('Enter a group name of 1 to 40 characters.'); return }
    void run(async () => {
      await saveGroups(current => {
        if (current.groups.some(item => item.id !== group.id && item.name.toLowerCase() === clean.toLowerCase())) {
          throw new Error(`A group named “${clean}” already exists.`)
        }
        return { groups: current.groups.map(item => item.id === group.id ? { ...item, name: clean } : item) }
      })
    })
  }

  function move(step: -1 | 1) {
    void run(async () => {
      await saveGroups(current => {
        const groups = [...current.groups]
        const from = groups.findIndex(item => item.id === group.id)
        const to = from + step
        if (from < 0 || to < 0 || to >= groups.length) return {}
        const moved = groups.splice(from, 1)[0]
        groups.splice(to, 0, moved)
        return { groups }
      })
      // Keep the menu open so a keyboard user can move the group again; the effect below puts focus back.
      moved.current = step
    }, false)
  }

  function remove() {
    void run(async () => {
      try {
        const result = await removeGroup(group.id, members.map(({ id, name }) => ({ session: id, name })))
        if ('error' in result) {
          onArchiveFailure(result.path)
        } else if (!result.ok) {
          throw new Error(result.failed.map(({ session, error }) => {
            const name = sessions.find(item => item.id === session)?.name ?? session
            return `${name}: ${error}`
          }).join(' '))
        }
      } finally {
        await refresh()
      }
    })
  }

  const cancel = () => {
    const trigger = mode === 'rename' ? renameTrigger : removeTrigger
    setMode('menu'); setError('')
    requestAnimationFrame(() => trigger.current?.focus())
  }
  return <dialog {...dialog} className={`${dialog.className} group-actions-sheet`} aria-labelledby="group-actions-title">
    <div className="sheet-heading"><h2 id="group-actions-title">{group.name}</h2>{!at && <button type="button" className="icon-button" aria-label="Close" disabled={pending} onClick={onClose}><X /></button>}</div>
    {mode === 'rename' ? <form className="rename-form" onSubmit={rename}>
      <label htmlFor="group-rename-input">New name</label>
      <input id="group-rename-input" autoFocus value={name} disabled={pending} autoComplete="off" onChange={event => { setName(event.target.value); setError('') }} />
      <div className="sheet-buttons"><button type="button" className="secondary" disabled={pending} onClick={cancel}>Cancel</button><button className="primary" disabled={pending}>{pending ? 'Renaming…' : 'Rename'}</button></div>
    </form> : mode === 'remove' ? <div className="confirm-box" role="alertdialog" aria-labelledby="group-remove-title">
      <p id="group-remove-title"><strong>Remove the group {group.name}?</strong> {shown === 1 ? 'Its 1 session goes' : `Its ${shown} sessions go`} to No group. They stop getting its context. The context goes to the archive folder.</p>
      <div className="sheet-buttons"><button type="button" className="secondary" autoFocus disabled={pending} onClick={cancel}>Cancel</button><button type="button" className="danger" disabled={pending} onClick={remove}>{pending ? 'Removing…' : 'Remove group'}</button></div>
    </div> : <div className="action-list">
      <button type="button" disabled={pending} onClick={event => onContext(event.currentTarget)}><BookMarked size={18} />Group context…</button>
      <button type="button" ref={renameTrigger} disabled={pending} onClick={() => { setName(group.name); setMode('rename') }}><Pencil size={18} />Rename group</button>
      <button type="button" ref={upButton} disabled={pending || index <= 0} onClick={() => move(-1)}><ArrowUp size={18} />Move up</button>
      <button type="button" ref={downButton} disabled={pending || index < 0 || index === prefs.groups.length - 1} onClick={() => move(1)}><ArrowDown size={18} />Move down</button>
      <button type="button" ref={removeTrigger} className="danger-item" disabled={pending} onClick={() => { setError(''); setMode('remove') }}><Trash2 size={18} />Remove group</button>
    </div>}
    {error && <p className="error" role="alert">{error}</p>}
  </dialog>
}

export function GroupArchiveFailure({ path, onClose }: { path: string; onClose: () => void }) {
  const modal = useModal(true, onClose)
  return <dialog {...modal} className="sheet group-actions-sheet" role="alertdialog" aria-labelledby="group-archive-title" aria-describedby="group-archive-message">
    <div className="sheet-heading"><h2 id="group-archive-title">Context folder</h2></div>
    <div className="confirm-box">
      <p id="group-archive-message">Group removed, but its context folder could not be archived. It is still at <code>{path}</code>.</p>
      <div className="sheet-buttons"><button type="button" className="primary" autoFocus onClick={onClose}>Close</button></div>
    </div>
  </dialog>
}
