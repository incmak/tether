import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { LayoutTemplate, Pencil, RefreshCw, Save, Trash2, X } from 'lucide-react'
import { ApiError, errorText, type Pane } from './api'
import { useModal } from './hooks'
import type { Snap } from './paneHistory'
import { clashOf, cleanName, MAX_NAME, suggestName, tabNames, tabsOf, type SavedLayout, type SavedLayouts } from './savedLayouts'
import { Bone } from './Skeleton'
import './SavedLayouts.css'

interface Props {
  saved: SavedLayouts
  panes: Pane[]
  /** The layout on screen now; null when no chat shows (nothing to save). */
  current: Snap | null
  /** Open with the name field focused. */
  saving: boolean
  onOpen: (layout: SavedLayout) => void
  onClose: () => void
}

interface Undo { label: string; back: () => Promise<unknown> }

/** Saved layouts (B1211): save the layout on screen under a name, and open, rename, update or delete saved ones. */
export function SavedLayoutsSheet({ saved, panes, current, saving, onOpen, onClose }: Props) {
  const modal = useModal(true, onClose, undefined, { view: 'saved-layouts' })
  const ids = useId()
  const { layouts, error, load, run } = saved
  const list = layouts ?? []
  const currentTabs = current ? tabsOf(current, panes) : []
  // Until the user types, the name follows the list: a suggestion must not repeat a saved name.
  const [typed, setTyped] = useState<string | null>(null)
  const name = typed ?? (current ? suggestName(currentTabs, list) : '')
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState('')
  const [clash, setClash] = useState<SavedLayout | null>(null)
  const [editing, setEditing] = useState<string | null>(null)
  const [undo, setUndo] = useState<Undo | null>(null)
  const nameRef = useRef<HTMLInputElement>(null)
  useEffect(() => { void load() }, [load])
  useEffect(() => { if (saving && current) { nameRef.current?.focus(); nameRef.current?.select() } }, [saving])  // eslint-disable-line react-hooks/exhaustive-deps

  const act = async (work: () => Promise<unknown>, after?: () => void) => {
    setBusy(true); setProblem('')
    try { await work(); after?.() } catch (failure) { setProblem(errorText(failure)) } finally { setBusy(false) }
  }
  const save = (event: FormEvent, replace?: SavedLayout) => {
    event.preventDefault()
    if (!current) return
    const clean = cleanName(name)
    if (!clean) { setProblem('Give the layout a name.'); return }
    const same = clashOf(list, clean)
    if (same && !replace) { setClash(same); setProblem(''); return }
    setClash(null)
    void act(async () => {
      let made: SavedLayout | undefined
      try {
        made = await run('save', { name: clean, snap: current, tabs: currentTabs, ...replace ? { replace: replace.id } : {} })
      } catch (failure) {
        // Another device saved the same name first: ask about that layout. Else (the layout to replace is gone) say why.
        const same = failure instanceof ApiError && failure.status === 409 ? clashOf(await load() ?? [], clean) : undefined
        if (same && same.id !== replace?.id) { setClash(same); return }
        throw failure
      }
      setUndo(replace ? { label: `Replaced “${replace.name}”.`, back: async () => {
        await run('update', { id: replace.id, snap: replace.snap, tabs: replace.tabs })
        if (made && made.name !== replace.name) await run('rename', { id: replace.id, name: replace.name })
      } }
        : made ? { label: `Saved “${made.name}”.`, back: () => run('delete', { id: made.id }) } : null)
      setTyped(null)
    })
  }
  const remove = (layout: SavedLayout) => void act(() => run('delete', { id: layout.id }),
    () => setUndo({ label: `Deleted “${layout.name}”.`, back: () => run('restore', { layout }) }))
  const update = (layout: SavedLayout) => current && void act(() => run('update', { id: layout.id, snap: current, tabs: currentTabs }),
    () => setUndo({ label: `Updated “${layout.name}” to this layout.`, back: () => run('update', { id: layout.id, snap: layout.snap, tabs: layout.tabs }) }))

  return <dialog {...modal} className="sheet settings-sheet saved-layouts-sheet" aria-labelledby={`${ids}-title`}>
    <div className="sheet-heading">
      <h2 id={`${ids}-title`}>Saved layouts</h2>
      <button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button>
    </div>
    <p className="sheet-sub sheet-note">A saved layout keeps the split, its tabs and its panels. Every device you use sees it.</p>
    {current ? <form className="saved-layout-save" onSubmit={event => save(event)} aria-label="Save this layout">
      <label htmlFor={`${ids}-name`}>Save this layout as</label>
      <div className="saved-layout-save-row">
        <input id={`${ids}-name`} ref={nameRef} value={name} maxLength={MAX_NAME} autoComplete="off" spellCheck={false}
          aria-describedby={clash ? `${ids}-clash` : undefined} aria-invalid={!!clash || undefined}
          onChange={event => { setTyped(event.target.value); setClash(null) }} />
        <button type="submit" className="primary" disabled={busy || !cleanName(name)}><Save size={15} aria-hidden="true" />Save</button>
      </div>
      <p className="saved-layout-tabs-line">{currentTabs.map(tab => tab.name || 'Untitled tab').join(' · ')}</p>
      {clash && <div className="saved-layout-clash" id={`${ids}-clash`} role="alert">
        <span>A saved layout is already named “{clash.name}”.</span>
        <button type="button" className="secondary" disabled={busy} onClick={event => save(event, clash)}>Replace it</button>
        <button type="button" className="link-button" onClick={() => { setClash(null); nameRef.current?.focus() }}>Change the name</button>
      </div>}
    </form> : <p className="saved-layout-none">Open a chat to save its layout.</p>}
    {problem && <p className="error saved-layout-error" role="alert">{problem}</p>}
    <div className="saved-layout-list" aria-busy={!layouts && !error}>
      {!layouts && !error && <ul className="saved-layout-skeleton" aria-label="Loading saved layouts">{[0, 1].map(key => <li key={key}><Bone w="45%" h={14} /><Bone w="70%" h={12} /></li>)}</ul>}
      {error && !layouts && <div className="saved-layout-load-error" role="alert"><p>Cannot load saved layouts: {error}</p>
        <button type="button" className="secondary" onClick={() => void load()}>Retry</button></div>}
      {error && layouts && <p className="saved-layout-stale" role="status">Not up to date: {error}</p>}
      {layouts && !layouts.length && <p className="saved-layout-empty">No saved layouts yet. Arrange the chats you want side by side, then save the layout above. ⌘K finds it again.</p>}
      {list.length > 0 && <ul aria-label="Saved layouts">{list.map(layout => editing === layout.id
        ? <RenameRow key={layout.id} layout={layout} list={list} busy={busy}
          onCancel={() => setEditing(null)}
          onSave={next => act(() => run('rename', { id: layout.id, name: next }), () => {
            setEditing(null)
            setUndo({ label: `Renamed to “${next}”.`, back: () => run('rename', { id: layout.id, name: layout.name }) })
          })} />
        : <LayoutRow key={layout.id} layout={layout} panes={panes} busy={busy} canUpdate={!!current}
          onOpen={() => { onClose(); onOpen(layout) }} onRename={() => { setEditing(layout.id); setProblem('') }}
          onUpdate={() => update(layout)} onDelete={() => remove(layout)} />)}</ul>}
    </div>
    {undo && <div className="saved-layout-undo" role="status"><span>{undo.label}</span>
      <button type="button" className="link-button" disabled={busy} onClick={() => { const back = undo.back; setUndo(null); void act(back) }}>Undo</button>
      <button type="button" className="icon-button" aria-label="Dismiss" onClick={() => setUndo(null)}><X size={14} /></button></div>}
  </dialog>
}

function LayoutRow({ layout, panes, busy, canUpdate, onOpen, onRename, onUpdate, onDelete }: {
  layout: SavedLayout; panes: Pane[]; busy: boolean; canUpdate: boolean; onOpen: () => void; onRename: () => void; onUpdate: () => void; onDelete: () => void
}) {
  const tabs = tabNames(layout, panes)
  const open = tabs.filter(tab => tab.open).length
  return <li className="saved-layout-row">
    <button type="button" className="saved-layout-open" onClick={onOpen} disabled={!open}
      aria-label={`Open ${layout.name}: ${open} of ${tabs.length} tabs open`}>
      <LayoutTemplate size={17} aria-hidden="true" />
      <span className="saved-layout-text">
        <span className="saved-layout-name">{layout.name}</span>
        <span className="saved-layout-meta">{tabs.map((tab, at) => <span key={at} className={tab.open ? undefined : 'closed'}>{tab.name}{tab.open ? '' : ' (closed)'}</span>)}</span>
      </span>
      <span className="saved-layout-count">{open === tabs.length ? `${tabs.length} ${tabs.length === 1 ? 'tab' : 'tabs'}` : open ? `${open} of ${tabs.length} open` : 'No tab open'}</span>
    </button>
    <div className="saved-layout-actions">
      <button type="button" className="icon-button" disabled={busy} aria-label={`Rename ${layout.name}`} title="Rename" onClick={onRename}><Pencil size={15} /></button>
      {canUpdate && <button type="button" className="icon-button" disabled={busy} aria-label={`Update ${layout.name} to the layout on screen`} title="Update to the layout on screen" onClick={onUpdate}><RefreshCw size={15} /></button>}
      <button type="button" className="icon-button" disabled={busy} aria-label={`Delete ${layout.name}`} title="Delete" onClick={onDelete}><Trash2 size={15} /></button>
    </div>
  </li>
}

function RenameRow({ layout, list, busy, onSave, onCancel }: { layout: SavedLayout; list: SavedLayout[]; busy: boolean; onSave: (name: string) => Promise<void>; onCancel: () => void }) {
  const [name, setName] = useState(layout.name)
  const id = useId()
  const clean = cleanName(name)
  const same = clean ? clashOf(list, clean, layout.id) : undefined
  return <li className="saved-layout-row editing">
    <form onSubmit={event => { event.preventDefault(); if (clean && !same) void onSave(clean) }} onKeyDown={event => { if (event.key === 'Escape') { event.stopPropagation(); event.preventDefault(); onCancel() } }}>
      <label htmlFor={id}>Rename “{layout.name}”</label>
      <div className="saved-layout-save-row">
        <input id={id} autoFocus value={name} maxLength={MAX_NAME} autoComplete="off" spellCheck={false} aria-invalid={!!same || undefined}
          aria-describedby={same ? `${id}-clash` : undefined} onChange={event => setName(event.target.value)} onFocus={event => event.target.select()} />
        <button type="submit" className="primary" disabled={busy || !clean || !!same || clean === layout.name}>Save</button>
        <button type="button" className="secondary" onClick={onCancel}>Cancel</button>
      </div>
      {same && <p className="saved-layout-hint" id={`${id}-clash`}>“{same.name}” is taken.</p>}
    </form>
  </li>
}
