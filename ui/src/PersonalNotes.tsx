import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { Check, ChevronRight, Clock, FileText, Pencil, Pin, Plus, Search, Send, SquareTerminal, StickyNote, Trash2, Undo2, X } from 'lucide-react'
import type { Api, Pane } from './api'
import { errorText } from './api'
import { agentTabs, startTab } from './backlogSend'
import { usePanelPoll } from './panelProps'
import { Bone } from './Skeleton'
import { VoiceField } from './VoiceField'
import './PersonalNotes.css'

export type NoteKind = 'todo' | 'note' | 'later'

export interface NoteLink {
  pane: string
  name?: string
  agent?: string
  thread?: string
}

export interface PersonalNote {
  id: string
  rev?: number
  title: string
  body: string
  kind: NoteKind
  done: boolean
  pinned: boolean
  created_at: number
  updated_at: number
  done_at: number | null
  deleted_at?: number
  link: NoteLink | null
}

export interface PersonalNotesData {
  items: PersonalNote[]
  deleted: PersonalNote[]
  version: string
}

const PATH = 'projects/personal-notes'
const POLL_MS = 5000
const UNDO_MS = 8000
const UNLINKED_KEY = 'tether.personalNotes.unlinked'

function readUnlinked(): Record<string, UnlinkedLaunch> {
  try {
    const raw = JSON.parse(sessionStorage.getItem(UNLINKED_KEY) || '{}') as Record<string, UnlinkedLaunch>
    return raw && typeof raw === 'object' ? raw : {}
  } catch { return {} }
}

function writeUnlinked(map: Record<string, UnlinkedLaunch>) {
  try {
    if (Object.keys(map).length) sessionStorage.setItem(UNLINKED_KEY, JSON.stringify(map))
    else sessionStorage.removeItem(UNLINKED_KEY)
  } catch { /* private browsing */ }
}

const KIND_META: Record<NoteKind, { label: string; short: string }> = {
  todo: { label: 'Todo', short: 'Todo' },
  later: { label: 'Later', short: 'Later' },
  note: { label: 'Note', short: 'Note' },
}

const tabName = (pane: Pane) => pane.pane_name || pane.agent_name || pane.label || pane.id
const folderName = (dir: string) => dir.replace(/\/+$/, '').split('/').pop() || dir

function notePrompt(item: PersonalNote) {
  const head = `Personal ${item.kind} ${item.id}: ${item.title}`
  const parts = [head]
  if (item.body.trim()) parts.push('', item.body.trim())
  parts.push('', 'Started from your personal Notes tab in Tether (manual item, not in BACKLOG.md).')
  return parts.join('\n')
}

function relativeTime(ts: number, now: number) {
  const diff = Math.max(0, Math.floor(now - ts))
  if (diff < 60) return 'Just now'
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`
  const days = Math.floor(diff / 86400)
  if (days === 1) return 'Yesterday'
  if (days < 14) return `${days}d ago`
  return new Date(ts * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
}

function linkedPane(link: NoteLink | null, panes: Pane[]): Pane | undefined {
  if (!link) return undefined
  if (link.thread) return panes.find(pane => pane.thread === link.thread)
  return panes.find(pane => pane.id === link.pane)
}

const KINDS: readonly NoteKind[] = ['todo', 'later', 'note']

function KindRadioGroup({ value, onChange, label }: { value: NoteKind; onChange: (kind: NoteKind) => void; label: string }) {
  const groupRef = useRef<HTMLDivElement>(null)
  const onKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    const step = event.key === 'ArrowRight' || event.key === 'ArrowDown' ? 1
      : event.key === 'ArrowLeft' || event.key === 'ArrowUp' ? -1 : 0
    if (!step) return
    event.preventDefault()
    const next = KINDS[(KINDS.indexOf(value) + step + KINDS.length) % KINDS.length]
    onChange(next)
    groupRef.current?.querySelector<HTMLButtonElement>(`[data-kind="${next}"]`)?.focus()
  }
  return <div ref={groupRef} className="pnote-kind-row" role="radiogroup" aria-label={label} onKeyDown={onKeyDown}>
    {KINDS.map(k => (
      <button key={k} type="button" role="radio" data-kind={k} aria-checked={value === k} tabIndex={value === k ? 0 : -1}
        className={`pnote-kind-chip${value === k ? ' active' : ''}`}
        onClick={() => onChange(k)}>
        {k === 'todo' && <Check size={12} aria-hidden="true" />}
        {k === 'later' && <Clock size={12} aria-hidden="true" />}
        {k === 'note' && <StickyNote size={12} aria-hidden="true" />}
        {KIND_META[k].label}
      </button>
    ))}
  </div>
}

/** Send directly to the conversation thread shown in the picker; the server rejects a changed thread (409). */
async function sendBoundToTab(api: Api, pane: Pane, message: string) {
  if (!pane.thread) throw new Error('This tab has no active conversation yet.')
  await api('message', { session: pane.id, thread: pane.thread, message })
  return pane.thread
}

function StartTabPanel({ item, api, panes, pendingKey, onPendingChange, onStarted, onClose }: {
  item: PersonalNote; api: Api; panes: Pane[]
  pendingKey: string
  onPendingChange: (key: string) => void
  onStarted: (link: NoteLink, label: string, pane: Pane | null) => Promise<void>
  onClose: () => void
}) {
  const [error, setError] = useState('')
  const tabs = agentTabs(panes)
  const message = notePrompt(item)

  const run = async (key: string, work: () => Promise<void>) => {
    if (pendingKey) return
    onPendingChange(key); setError('')
    try {
      await work()
    } catch (failure) {
      setError(errorText(failure))
    } finally {
      onPendingChange('')
    }
  }

  return <div className="pnote-start" role="group" aria-label={`Start a tab for ${item.title}`}
    onKeyDown={event => { if (event.key === 'Escape') { event.stopPropagation(); onClose() } }}>
    <div className="pnote-start-head">
      <span>Send or start a tab</span>
      <button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X size={14} /></button>
    </div>
    {!tabs.length
      ? <p className="pnote-start-empty">No Claude or Codex tab is open. Open one first to start a tab beside it.</p>
      : <ul>{tabs.map(pane => <li key={pane.id}>
          <span className="pnote-start-name">
            <strong>{tabName(pane)}</strong>
            <span>{pane.agent} · {folderName(pane.dir)}</span>
          </span>
          <button type="button" className="secondary" disabled={!!pendingKey || !pane.thread} autoFocus={pane === tabs[0]}
            title={pane.thread ? `Send to ${tabName(pane)}` : 'This tab has no chat yet'}
            onClick={() => void run(`send ${pane.id}`, async () => {
              const thread = await sendBoundToTab(api, pane, message)
              await onStarted({ pane: pane.id, name: tabName(pane), agent: pane.agent, thread }, `Sent to ${tabName(pane)}`, pane)
            })}>
            <Send size={13} aria-hidden="true" />{pendingKey === `send ${pane.id}` ? 'Sending…' : 'Send'}
          </button>
          <button type="button" className="secondary" disabled={!!pendingKey || !pane.thread}
            title={pane.thread ? `Start a new ${pane.agent} tab in ${folderName(pane.dir)}` : 'This tab has no chat yet'}
            onClick={() => void run(`new ${pane.id}`, async () => {
              const made = await startTab(api, pane, message)
              await onStarted({ pane: made.pane, name: made.name, agent: pane.agent }, `Started ${made.name}`, null)
            })}>
            <Plus size={13} aria-hidden="true" />{pendingKey === `new ${pane.id}` ? 'Starting…' : 'New tab'}
          </button>
        </li>)}</ul>}
    {error && <p className="error" role="alert">{error}</p>}
  </div>
}

interface EditDraft {
  id: string
  title: string
  body: string
  kind: NoteKind
  baseRev: number
  error: string
}

interface UnlinkedLaunch {
  link: NoteLink
  label: string
  error: string
}

function NoteCard({ item, now, panes, api, busy, starting, pendingLaunch, unlinkedLaunch, editDraft, onStartEdit, onChangeEdit, onCancelEdit, onSaveEdit, onPendingLaunch, onRetryLink, onDismissUnlinked, onStartToggle, onOpenPane, onToggle, onPin, onDelete, onTabLinked }: {
  item: PersonalNote; now: number; panes: Pane[]; api: Api; busy: boolean
  starting: boolean; pendingLaunch: string; unlinkedLaunch?: UnlinkedLaunch
  editDraft: EditDraft | null
  onStartEdit: () => void
  onChangeEdit: (patch: Partial<EditDraft>) => void
  onCancelEdit: () => void
  onSaveEdit: () => Promise<void>
  onPendingLaunch: (key: string) => void
  onRetryLink: () => void
  onDismissUnlinked: () => void
  onStartToggle: () => void; onOpenPane?: (pane: Pane) => void
  onToggle: (done: boolean) => void; onPin: (pinned: boolean) => void
  onDelete: () => void
  onTabLinked: (link: NoteLink, label: string, pane: Pane | null) => Promise<void>
}) {
  const [expanded, setExpanded] = useState(false)
  const [saving, setSaving] = useState(false)
  const formId = useId()

  const pane = linkedPane(item.link, panes)
  const unlinkedPane = unlinkedLaunch ? linkedPane(unlinkedLaunch.link, panes) : undefined
  const longBody = item.body.length > 180 || item.body.split('\n').length > 3

  const saveEdit = async (event: FormEvent) => {
    event.preventDefault()
    if (!editDraft || !editDraft.title.trim() || saving) return
    setSaving(true)
    await onSaveEdit()
    setSaving(false)
  }

  if (editDraft) {
    return <li className="pnote-card editing">
      <form onSubmit={saveEdit} aria-label={`Edit note: ${item.title}`}>
        <KindRadioGroup value={editDraft.kind} onChange={kind => onChangeEdit({ kind })} label="Item type" />
        <label className="visually-hidden" htmlFor={`${formId}-title`}>Title</label>
        <input id={`${formId}-title`} type="text" className="pnote-edit-title" value={editDraft.title} maxLength={500}
          onChange={e => onChangeEdit({ title: e.target.value })} autoFocus placeholder="Title" />
        <label className="visually-hidden" htmlFor={`${formId}-body`}>Details</label>
        <textarea id={`${formId}-body`} className="pnote-edit-body" rows={3} value={editDraft.body} maxLength={10000}
          onChange={e => onChangeEdit({ body: e.target.value })} placeholder="Notes, links, context…" />
        {editDraft.error && <p className="error pnotes-error" role="alert">{editDraft.error}</p>}
        <div className="sheet-buttons">
          <button type="button" className="secondary" disabled={saving} onClick={onCancelEdit}>Cancel</button>
          <button type="submit" className="primary" disabled={saving || !editDraft.title.trim()}>{saving ? 'Saving…' : 'Save'}</button>
        </div>
      </form>
    </li>
  }

  return <li className={`pnote-card kind-${item.kind}${item.done ? ' done' : ''}${item.pinned ? ' pinned' : ''}`}>
    <div className="pnote-top">
      <input type="checkbox" className="backlog-box pnote-check" checked={item.done} disabled={busy}
        aria-label={item.title} onChange={e => onToggle(e.target.checked)} />
      <div className="pnote-content">
        <div className="pnote-title-line">
          <span className="pnote-title" onDoubleClick={() => { if (!item.done) onStartEdit() }}>{item.title}</span>
          {item.pinned && !item.done && <Pin size={12} className="pnote-pin-mark" aria-label="Pinned" />}
        </div>
        {item.body && (
          <div className={`pnote-body${longBody && !expanded ? ' clamped' : ''}`}>
            <p>{item.body}</p>
            {longBody && (
              <button type="button" className="link-button pnote-more" onClick={() => setExpanded(!expanded)}>
                {expanded ? 'Show less' : 'Show more'}
              </button>
            )}
          </div>
        )}
      </div>
    </div>
    <div className="pnote-footer">
      <div className="pnote-meta">
        {item.kind !== 'todo' && <span className={`pnote-badge kind-${item.kind}`}>
          {item.kind === 'later' ? <Clock size={11} aria-hidden="true" /> : <StickyNote size={11} aria-hidden="true" />}
          {KIND_META[item.kind].short}
        </span>}
        <span className="pnote-time">{relativeTime(item.updated_at || item.created_at, now)}</span>
        {pane && onOpenPane ? (
          <button type="button" className="pnote-tab-chip open" onClick={() => onOpenPane(pane)} title="Open linked tab">
            <SquareTerminal size={12} aria-hidden="true" /><span>{tabName(pane)}</span>
          </button>
        ) : item.link ? (
          <span className="pnote-tab-chip closed" title="The linked tab is closed">
            <SquareTerminal size={12} aria-hidden="true" /><span>{item.link.name || item.link.pane} · closed</span>
          </span>
        ) : null}
      </div>
      <div className="pnote-actions">
        {!item.done && (
          <button type="button" className={`pnote-start-btn${starting ? ' active' : ''}`}
            aria-expanded={starting} aria-label={`Start a tab for ${item.title}`}
            title={unlinkedLaunch ? 'Finish linking the started tab first' : 'Send or start in a tab'}
            disabled={busy || !!unlinkedLaunch} onClick={onStartToggle}>
            <Send size={13} aria-hidden="true" /><span>Tab</span>
          </button>
        )}
        {!item.done && (
          <button type="button" className={`icon-button${item.pinned ? ' pnote-pinned-btn' : ''}`}
            aria-label={item.pinned ? `Unpin ${item.title}` : `Pin ${item.title}`} title={item.pinned ? 'Unpin' : 'Pin to top'}
            disabled={busy} onClick={() => onPin(!item.pinned)}>
            <Pin size={14} />
          </button>
        )}
        {!item.done && (
          <button type="button" className="icon-button" aria-label={`Edit ${item.title}`} title="Edit"
            disabled={busy} onClick={onStartEdit}>
            <Pencil size={14} />
          </button>
        )}
        <button type="button" className="icon-button" aria-label={`Delete ${item.title}`} title="Delete"
          disabled={busy} onClick={onDelete}>
          <Trash2 size={14} />
        </button>
      </div>
    </div>
    {unlinkedLaunch && (
      <div className="backlog-undo" role="status">
        <span>{unlinkedLaunch.label} — link not saved ({unlinkedLaunch.error})</span>
        <button type="button" className="link-button" disabled={busy} onClick={onRetryLink}>Retry link</button>
        {unlinkedPane && onOpenPane && <button type="button" className="link-button" onClick={() => onOpenPane(unlinkedPane)}>Open</button>}
        <button type="button" className="icon-button" aria-label="Dismiss" onClick={onDismissUnlinked}><X size={14} /></button>
      </div>
    )}
    {starting && !item.done && !unlinkedLaunch && (
      <StartTabPanel item={item} api={api} panes={panes} pendingKey={pendingLaunch} onPendingChange={onPendingLaunch} onClose={onStartToggle} onStarted={onTabLinked} />
    )}
  </li>
}

export function PersonalNotes({ api, panes = [], active = true, onOpenPane, onCountChange, onDirtyChange }: {
  api: Api; panes?: Pane[]; active?: boolean
  onOpenPane?: (pane: Pane) => void
  onCountChange?: (openCount: number) => void
  onDirtyChange?: (dirty: boolean) => void
}) {
  const [data, setData] = useState<PersonalNotesData | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [title, setTitle] = useState('')
  const [body, setBody] = useState('')
  const [kind, setKind] = useState<NoteKind>('todo')
  const [showBody, setShowBody] = useState(false)
  const [voiceBusy, setVoiceBusy] = useState(false)
  const [filter, setFilter] = useState<'all' | NoteKind>('all')
  const [query, setQuery] = useState('')
  const [startFor, setStartFor] = useState<string | null>(null)
  const [pendingLaunches, setPendingLaunches] = useState<Record<string, string>>({})
  const [unlinkedLaunches, setUnlinkedLaunches] = useState<Record<string, UnlinkedLaunch>>(readUnlinked)
  const [editDrafts, setEditDrafts] = useState<Record<string, EditDraft>>({})
  const [showDone, setShowDone] = useState(false)
  const [showDeleted, setShowDeleted] = useState(false)
  const [undo, setUndo] = useState<null | { label: string; back: () => Promise<void> }>(null)
  const [sent, setSent] = useState<null | { label: string; link: NoteLink }>(null)
  const [now, setNow] = useState(() => Date.now() / 1000)
  const addRef = useRef<HTMLInputElement>(null)

  const updateUnlinked = useCallback((updater: (cur: Record<string, UnlinkedLaunch>) => Record<string, UnlinkedLaunch>) => {
    setUnlinkedLaunches(cur => {
      const next = updater(cur)
      writeUnlinked(next)
      return next
    })
  }, [])

  const hasDirtyEdit = Object.values(editDrafts).some(draft => {
    const item = data?.items.find(entry => entry.id === draft.id)
    return !item || draft.title.trim() !== item.title || draft.body.trim() !== item.body || draft.kind !== item.kind
  })
  const hasPendingLaunch = Object.values(pendingLaunches).some(Boolean) || Object.keys(unlinkedLaunches).length > 0
  useEffect(() => {
    onDirtyChange?.(!!title.trim() || !!body.trim() || hasDirtyEdit || hasPendingLaunch)
  }, [title, body, hasDirtyEdit, hasPendingLaunch, onDirtyChange])
  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange])

  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now() / 1000), 30000)
    return () => clearInterval(timer)
  }, [])

  useEffect(() => {
    if (!undo) return
    const timer = window.setTimeout(() => setUndo(null), UNDO_MS)
    return () => window.clearTimeout(timer)
  }, [undo])

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      const next = await api<PersonalNotesData>(PATH, undefined, signal)
      if (!signal?.aborted) {
        setData(next)
        setError('')
      }
    } catch (failure) {
      if (!signal?.aborted) setError(errorText(failure))
    }
  }, [api])

  usePanelPoll(load, POLL_MS, active)

  const openItems = useMemo(() => (data?.items ?? []).filter(item => !item.done), [data])
  const doneItems = useMemo(() => (data?.items ?? []).filter(item => item.done), [data])
  const deletedItems = data?.deleted ?? []

  useEffect(() => {
    if (data && onCountChange) onCountChange(openItems.length)
  }, [data, openItems.length, onCountChange])

  const post = async (payload: Record<string, unknown>, quiet = false) => {
    setBusy(true); if (!quiet) setError('')
    try {
      const next = await api<PersonalNotesData & { cleared_ids?: string[] }>(PATH, payload)
      setData({ items: next.items, deleted: next.deleted, version: next.version })
      return { ok: true as const, data: next }
    } catch (failure) {
      const msg = errorText(failure)
      if (!quiet) setError(msg)
      return { ok: false as const, error: msg }
    } finally {
      setBusy(false)
    }
  }

  const add = async (event: FormEvent) => {
    event.preventDefault()
    if (!title.trim() || voiceBusy || busy) return
    const res = await post({ action: 'add', title: title.trim(), body: body.trim(), kind })
    if (res.ok) {
      setTitle(''); setBody(''); setShowBody(false)
      addRef.current?.focus()
    }
  }

  const matches = useCallback((item: PersonalNote) => {
    if (filter !== 'all' && item.kind !== filter) return false
    const q = query.trim().toLowerCase()
    if (!q) return true
    return item.title.toLowerCase().includes(q) || item.body.toLowerCase().includes(q) || item.id.toLowerCase().includes(q)
  }, [filter, query])

  const visibleOpen = useMemo(() => openItems.filter(matches), [openItems, matches])
  const pinnedOpen = useMemo(() => visibleOpen.filter(item => item.pinned), [visibleOpen])
  const unpinnedOpen = useMemo(() => visibleOpen.filter(item => !item.pinned), [visibleOpen])
  const visibleDone = useMemo(() => doneItems.filter(matches), [doneItems, matches])

  const counts = useMemo(() => ({
    all: openItems.length,
    todo: openItems.filter(i => i.kind === 'todo').length,
    later: openItems.filter(i => i.kind === 'later').length,
    note: openItems.filter(i => i.kind === 'note').length,
  }), [openItems])

  const renderCard = (item: PersonalNote) => (
    <NoteCard
      key={item.id}
      item={item}
      now={now}
      panes={panes}
      api={api}
      busy={busy}
      starting={startFor === item.id}
      pendingLaunch={pendingLaunches[item.id] ?? ''}
      unlinkedLaunch={unlinkedLaunches[item.id]}
      editDraft={editDrafts[item.id] ?? null}
      onStartEdit={() => setEditDrafts(cur => cur[item.id] ? cur : { ...cur, [item.id]: { id: item.id, title: item.title, body: item.body, kind: item.kind, baseRev: item.rev ?? 1, error: '' } })}
      onChangeEdit={patch => setEditDrafts(cur => cur[item.id] ? { ...cur, [item.id]: { ...cur[item.id], ...patch } } : cur)}
      onCancelEdit={() => setEditDrafts(cur => { const next = { ...cur }; delete next[item.id]; return next })}
      onSaveEdit={async () => {
        const draft = editDrafts[item.id]
        if (!draft) return
        const res = await post({
          action: 'edit', id: item.id,
          title: draft.title.trim(), body: draft.body.trim(), kind: draft.kind,
          expected_rev: draft.baseRev,
        }, true)
        if (res.ok) setEditDrafts(cur => { const next = { ...cur }; delete next[item.id]; return next })
        else { void load(); setEditDrafts(cur => cur[item.id] ? { ...cur, [item.id]: { ...cur[item.id], error: res.error } } : cur) }
      }}
      onPendingLaunch={key => setPendingLaunches(cur => {
        if (key) return { ...cur, [item.id]: key }
        const next = { ...cur }
        delete next[item.id]
        return next
      })}
      onRetryLink={() => {
        const pending = unlinkedLaunches[item.id]
        if (!pending) return
        void post({ action: 'edit', id: item.id, link: pending.link }, true).then(res => {
          if (res.ok) {
            updateUnlinked(cur => { const next = { ...cur }; delete next[item.id]; return next })
            setSent({ label: pending.label, link: pending.link })
          } else {
            updateUnlinked(cur => ({ ...cur, [item.id]: { ...pending, error: res.error } }))
          }
        })
      }}
      onDismissUnlinked={() => updateUnlinked(cur => { const next = { ...cur }; delete next[item.id]; return next })}
      onStartToggle={() => { setSent(null); setStartFor(cur => cur === item.id ? null : item.id) }}
      onOpenPane={onOpenPane}
      onToggle={done => {
        void post({ action: 'toggle', id: item.id, done }).then(res => {
          if (res.ok) setUndo({ label: done ? `Done: ${item.title}` : `Reopened: ${item.title}`, back: async () => { await post({ action: 'toggle', id: item.id, done: !done }) } })
        })
      }}
      onPin={pinned => void post({ action: 'edit', id: item.id, pinned })}
      onDelete={() => {
        void post({ action: 'delete', id: item.id }).then(res => {
          if (res.ok) setUndo({ label: `Deleted: ${item.title}`, back: async () => { await post({ action: 'restore', id: item.id }) } })
        })
      }}
      onTabLinked={async (link, label) => {
        setStartFor(null)
        const res = await post({ action: 'edit', id: item.id, link }, true)
        if (res.ok) {
          updateUnlinked(cur => { const next = { ...cur }; delete next[item.id]; return next })
          setSent({ label, link })
        } else {
          updateUnlinked(cur => ({ ...cur, [item.id]: { link, label, error: res.error } }))
        }
      }}
    />
  )

  return <div className="pnotes">
    <form className="pnotes-composer" onSubmit={add} aria-label="New personal note or todo">
      <div className="pnotes-add-row">
        <VoiceField label="new personal note" onBusyChange={setVoiceBusy} value={title} setValue={setTitle} fieldRef={addRef}
          field={{ 'aria-label': 'New personal note or todo', className: 'pnotes-input', type: 'text', disabled: busy, placeholder: 'Jot a note, manual todo, or later action…', enterKeyHint: 'done' }} />
        <button type="submit" className="primary pnotes-add-btn" disabled={busy || voiceBusy || !title.trim()}>Add</button>
      </div>
      <div className="pnotes-composer-bar">
        <KindRadioGroup value={kind} onChange={setKind} label="Note type" />
        <button type="button" className={`pnotes-details-toggle${showBody ? ' active' : ''}`}
          aria-expanded={showBody} onClick={() => setShowBody(!showBody)}>
          <FileText size={13} aria-hidden="true" />{showBody ? 'Hide details' : 'Details'}
        </button>
      </div>
      {showBody && (
        <textarea className="pnotes-body-input" rows={3} maxLength={10000} value={body} disabled={busy}
          onChange={e => setBody(e.target.value)} placeholder="Extra details, links, or context (optional)…" />
      )}
    </form>

    {data && (data.items.length > 0 || query) && (
      <div className="pnotes-tools">
        <div className="pnotes-pills" role="group" aria-label="Filter notes">
          {([['all', 'All'], ['todo', 'Todo'], ['later', 'Later'], ['note', 'Notes']] as const).map(([key, label]) => (
            <button key={key} type="button" className="pnotes-pill" aria-pressed={filter === key}
              onClick={() => setFilter(key)}>
              {label}<span className="pnotes-pill-count">{counts[key]}</span>
            </button>
          ))}
        </div>
        <label className="backlog-search pnotes-search">
          <Search size={14} aria-hidden="true" />
          <input type="search" value={query} placeholder="Search notes" aria-label="Search personal notes"
            onChange={e => setQuery(e.target.value)}
            onKeyDown={e => { if (e.key === 'Escape' && query) { e.preventDefault(); e.stopPropagation(); setQuery('') } }} />
        </label>
      </div>
    )}

    {error && <p className="error pnotes-error" role="alert">{error}</p>}

    <div className="pnotes-list" aria-busy={!data && !error}>
      {!data && !error && (
        <ul className="pnotes-skeleton" aria-label="Loading notes">
          {[0, 1, 2].map(k => <li key={k}><Bone w="72%" h={14} /><Bone w="40%" h={11} /></li>)}
        </ul>
      )}

      {data && !data.items.length && !deletedItems.length && (
        <div className="backlog-empty pnotes-empty">
          <StickyNote size={26} aria-hidden="true" />
          <p><strong>Your manual space</strong></p>
          <p>Keep personal todos, quick notes, and later action items here. Agents never auto-pick from this tab — tap <strong>Tab</strong> on any item when you want to hand it off.</p>
        </div>
      )}

      {data && data.items.length > 0 && !visibleOpen.length && (
        query || filter !== 'all'
          ? <div className="backlog-empty" role="status">
              <Search size={22} aria-hidden="true" />
              <p><strong>Nothing matches</strong></p>
              <button type="button" className="secondary" onClick={() => { setFilter('all'); setQuery('') }}>Show all</button>
            </div>
          : <p className="backlog-clear"><Check size={16} aria-hidden="true" />All caught up.</p>
      )}

      {pinnedOpen.length > 0 && (
        <section className="pnotes-group" aria-label="Pinned">
          <h3 className="pnotes-heading"><Pin size={12} aria-hidden="true" /><span>Pinned</span><span className="pnotes-count">{pinnedOpen.length}</span></h3>
          <ul>{pinnedOpen.map(renderCard)}</ul>
        </section>
      )}

      {unpinnedOpen.length > 0 && (
        <section className="pnotes-group" aria-label="Open items">
          {pinnedOpen.length > 0 && <h3 className="pnotes-heading"><span>Active</span><span className="pnotes-count">{unpinnedOpen.length}</span></h3>}
          <ul>{unpinnedOpen.map(renderCard)}</ul>
        </section>
      )}

      {visibleDone.length > 0 && (
        <div className="backlog-done pnotes-done">
          <div className="backlog-done-bar">
            <button type="button" className="backlog-done-toggle" aria-expanded={showDone} onClick={() => setShowDone(!showDone)}>
              <ChevronRight size={15} className={showDone ? 'open' : ''} aria-hidden="true" />Done · {visibleDone.length}
            </button>
            {showDone && filter === 'all' && !query && (
              <button type="button" className="link-button backlog-clear-done" disabled={busy}
                onClick={() => void post({ action: 'clear_done' })}>Clear done</button>
            )}
          </div>
          {showDone && <ul>{visibleDone.map(renderCard)}</ul>}
        </div>
      )}

      {deletedItems.length > 0 && !query && filter === 'all' && (
        <div className="backlog-done pnotes-deleted">
          <div className="backlog-done-bar">
            <button type="button" className="backlog-done-toggle" aria-expanded={showDeleted} onClick={() => setShowDeleted(!showDeleted)}>
              <ChevronRight size={15} className={showDeleted ? 'open' : ''} aria-hidden="true" />Recently deleted · {deletedItems.length}
            </button>
          </div>
          {showDeleted && (
            <ul>{deletedItems.map(item => (
              <li key={item.id} className="pnote-card deleted">
                <div className="pnote-deleted-row">
                  <span className="pnote-title">{item.title}</span>
                  <button type="button" className="icon-button" aria-label={`Restore ${item.title}`} title="Restore"
                    disabled={busy} onClick={() => void post({ action: 'restore', id: item.id })}>
                    <Undo2 size={15} />
                  </button>
                </div>
              </li>
            ))}</ul>
          )}
        </div>
      )}
    </div>

    {sent && !undo && (() => {
      const targetPane = linkedPane(sent.link, panes)
      return <div className="backlog-undo" role="status">
        <span>{sent.label}</span>
        {targetPane && onOpenPane && <button type="button" className="link-button" onClick={() => onOpenPane(targetPane)}>Open</button>}
        <button type="button" className="icon-button" aria-label="Dismiss" onClick={() => setSent(null)}><X size={14} /></button>
      </div>
    })()}
    {undo && (
      <div className="backlog-undo" role="status">
        <span>{undo.label}</span>
        <button type="button" className="link-button" onClick={() => { const back = undo.back; setUndo(null); void back() }}>Undo</button>
        <button type="button" className="icon-button" aria-label="Dismiss" onClick={() => setUndo(null)}><X size={14} /></button>
      </div>
    )}
  </div>
}
