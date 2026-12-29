import { VoiceField } from './VoiceField'
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import type { CSSProperties, FormEvent, KeyboardEvent, PointerEvent as ReactPointerEvent, ReactNode, RefObject } from 'react'
import type { LucideIcon } from 'lucide-react'
import { ArrowDownUp, Check, ChevronLeft, ChevronRight, CircleCheck, ClipboardList, FileText, GripVertical, Hash, Hourglass, Inbox, Layers, Link2, ListChecks, Maximize2, Minimize2, Pencil, Plus, Search, Send, SquareTerminal, StickyNote, Target, Timer, Trash2, UserRound, X } from 'lucide-react'
import { PersonalNotes } from './PersonalNotes'
import { ApiError, errorText } from './api'
import type { Api, Pane } from './api'
import { addItem, blockOf, moveItem, openGroups, parseBacklog, keptLength, removeItem, restoreItem, rewordItem, setDone, tabOfSource, withIds } from './backlogItems'
import type { Change, Item, Note, Source, Status } from './backlogItems'
import { copyText } from './clipboard'
import { useModal } from './hooks'
import { usePanelPoll } from './panelProps'
import { BACKLOG_PATH, highestRef, markSeen } from './backlogNews'
import { agentTabs, itemPrompt, sendToTab, startTab, chatOwner, chatUnsent, claimAndSend, ClaimRefused, tabUnsent } from './backlogSend'
import { Bone } from './Skeleton'
import { SelectMenu } from './SelectMenu'
import { DEFAULT_VIEW, SORT_LABELS, STATUS_LABELS, WHO_LABELS, canReorder, detailMatched, highlight, isFiltered, matchesStatus, matchesWho, projectCounts, projectGroups, viewGroups } from './backlogView'
import type { SortKey, StatusFilter, View, Who } from './backlogView'
import { rememberCount, rememberedCount } from './skeletonCounts'
import { sessionName } from './Sidebar'
import './Backlog.css'
import { wheelSideways } from './wheelSideways'
import { BACKLOG_CHANGED, useOutbox, useOutboxNotice } from './outbox'
import { OutboxFeedback } from './OutboxFeedback'

// The app's one backlog (server: backlog.py). People use the checklist or the text; agents use a command. Every save
// carries the version the person last saw. A checklist change applies itself again to a newer file, so only rewriting
// the text ever asks which version to keep.
interface Saved { text: string; version: string; limit: number; next_id?: number; command?: string; archived_done?: string[] }
const POLL_MS = 3000, SAVE_MS = 800, UNDO_MS = 8000, RETRIES = 5
const PATH = BACKLOG_PATH
/** A refused save says why. Anything else means the server could not be reached. */
const saveProblem = (failure: unknown) => failure instanceof ApiError ? errorText(failure) : failure instanceof Error && failure.message.startsWith('The backlog') ? failure.message : 'Cannot reach Tether.'

/** How the sidebar names a tab. */
const tabName = (pane: Pane) => pane.pane_name || pane.agent_name || pane.label || pane.id

interface Links { panes: Pane[]; onOpenPane?: (pane: Pane) => void }

/** Who added an item, or works on it, short enough to scan. An open tab opens; otherwise it copies the chat ID. The full IDs are in the title. */
function SourceTag({ source, links, verb = 'Added by' }: { source: Source; links: Links; verb?: string }) {
  const [copied, setCopied] = useState(false)
  const short = source.chat?.slice(0, 8)
  const full = [source.tmux && `tmux ${source.tmux}`, source.pane && `pane ${source.pane}`, source.chat && `chat ${source.chat}`].filter(Boolean).join(' · ')
  const tab = tabOfSource(source, links.panes)
  if (tab) {
    const open = links.onOpenPane
    const label = [source.agent, tabName(tab), sessionName(tab)].filter(Boolean).join(' · ')
    return open ? <button type="button" className="backlog-tag backlog-tag-open" title={`${full}. Open this tab.`} aria-label={`${verb} ${label}: open tab`} onClick={() => open(tab)}><SquareTerminal size={11} aria-hidden="true" /><span>{label}</span></button>
      : <span className="backlog-tag" title={full}><SquareTerminal size={11} aria-hidden="true" /><span>{label}</span></span>
  }
  // Only a Doing tag says the tab is closed: most Added-by chats ended long ago.
  const label = [source.agent, short, verb === 'In progress in' && 'tab closed'].filter(Boolean).join(' · ')
  const closed = [full, 'The tab is closed'].filter(Boolean).join('. ')
  const chat = source.chat
  if (!chat) return <span className="backlog-tag backlog-tag-closed" title={`${closed}.`}><span>{label}</span></span>
  return <button type="button" className="backlog-tag backlog-tag-closed" title={`${closed}. Click to copy the chat ID.`} aria-label={`${verb} ${label}. Copy chat ID ${short}`}
    onClick={() => { void copyText(chat).then(() => { setCopied(true); window.setTimeout(() => setCopied(false), 1500) }, () => {}) }}><span>{copied ? 'Copied' : label}</span></button>
}

/** Who works on the item now, or what came of it. */
function StatusLine({ status, links }: { status: Status; links: Links }) {
  return <div className={`backlog-state ${status.kind}`}>
    <span className="backlog-pill">{status.kind === 'doing' ? 'Doing' : 'Done'}</span>
    {status.text && <span className="backlog-result">{status.text}</span>}
    {status.source && <SourceTag source={status.source} links={links} verb={status.kind === 'doing' ? 'In progress in' : 'Done by'} />}
  </div>
}

/** The open items this one waits on. Agents' next and start skip it until they are done (backlog.py set_needs). */
function WaitsOn({ refs }: { refs: string[] }) {
  return <span className="backlog-waits" title="Agents start this item only after these are done">
    <Hourglass size={12} aria-hidden="true" />Waits on {refs.join(', ')}</span>
}

const folderName = (dir: string) => dir.replace(/\/+$/, '').split('/').pop() || dir

/** Pick a chat for an item: send it there, or start a new tab beside it. */
function SendPanel({ item, api, links, command, onSending, onSent, onRefused, onClose }: { item: Item; api: Api; links: Links; command?: string
  onSending: () => Promise<unknown>; onSent: (pane: Pane | null, name: string) => void; onRefused: (message: string) => void; onClose: () => void }) {
  // B1489: the item as it was when the picker opened. The server refuses the send when it changed since then.
  const [seen] = useState(item)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const tabs = agentTabs(links.panes)
  const run = async (key: string, work: () => Promise<void>) => {
    setBusy(key); setError('')
    try { await onSending(); await work() } catch (failure) {
      if (failure instanceof ClaimRefused) { onRefused(failure.message); return }
      setError(errorText(failure)); setBusy('')
    }
  }
  const message = itemPrompt(item, command)
  return <div className="backlog-send" role="group" aria-label={`Send ${item.ref} to a chat`} onKeyDown={event => { if (event.key === 'Escape') { event.stopPropagation(); onClose() } }}>
    <div className="backlog-send-head"><span>Send {item.ref} to</span><button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X size={14} /></button></div>
    {!tabs.length ? <p className="backlog-send-empty">No Claude or Codex tab is open.</p>
      : <ul>{tabs.map(pane => <li key={pane.id}>
          <span className="backlog-send-name"><strong>{tabName(pane)}</strong><span>{pane.agent} · {folderName(pane.dir)}</span></span>
          <button type="button" className="secondary" disabled={!!busy} autoFocus={pane === tabs[0]}
            onClick={() => void run(`send ${pane.id}`, async () => {
              await claimAndSend(api, seen, chatOwner(pane, pane.thread), async () => ({ value: null, who: chatOwner(pane, await sendToTab(api, pane, message)) }), chatUnsent)
              onSent(pane, tabName(pane))
            })}>
            <Send size={14} aria-hidden="true" />{busy === `send ${pane.id}` ? 'Sending…' : 'Send'}</button>
          <button type="button" className="secondary" disabled={!!busy || !pane.thread} title={pane.thread ? `A new ${pane.agent} tab in ${folderName(pane.dir)}` : 'This tab has no chat yet'}
            onClick={() => void run(`new ${pane.id}`, async () => {
              const made = await claimAndSend(api, seen, `${pane.agent} · new tab`, async () => {
                const made = await startTab(api, pane, message)
                return { value: made, who: `${pane.agent} · pane ${made.pane}` }
              }, tabUnsent)
              onSent(null, made.name)
            })}>
            <Plus size={14} aria-hidden="true" />{busy === `new ${pane.id}` ? 'Starting…' : 'New tab'}</button>
        </li>)}</ul>}
    {error && <p className="error" role="alert">{error}</p>}
  </div>
}

/** Where a caret goes after the server adds IDs at the ends of lines: the same place in the same line. */
function moveCaret(before: string, after: string, at: number) {
  const old = before.split('\n'), now = after.split('\n')
  if (old.length !== now.length) return Math.min(at, after.length)
  let offset = 0
  for (let line = 0; line < old.length; line += 1) {
    if (at <= old[line].length) return offset + at
    at -= old[line].length + 1
    offset += now[line].length + 1
  }
  return after.length
}

interface RowActions {
  onDone: (raw: string, line: number, done: boolean) => void
  onDelete: (item: Item) => void
  onReword: (item: Item, wording: string) => void
  onDragStart: (event: ReactPointerEvent, item: Item) => void
  onDragKey: (event: KeyboardEvent, item: Item) => void
  onSend?: (item: Item) => void
}

/** How the detail pane names an item across saves: its ID, which stays when the line changes. */
const itemKey = (item: Item) => item.ref ?? item.id

function ItemRow({ item, actions, links, sending, locked, editing, setEditing, typed: typedRef, drop, dragged, reorder, query, project, onOpen, selected }: { item: Item; actions: RowActions; links: Links; sending?: ReactNode; locked: boolean; editing: boolean; setEditing: (id: string | null) => void; typed: RefObject<string>; drop?: 'before' | 'after'; dragged: boolean; reorder: boolean; query: string; project: string; onOpen?: (item: Item) => void; selected?: boolean }) {
  const [wording, setWording] = useState(item.text)
  // Sub-steps stay in view. Notes (the why, the files, selected chat text) fold under the title until opened.
  const [showNotes, setShowNotes] = useState(false)
  const notes = item.details.filter(detail => detail.done === undefined)
  const ended = useRef(false)
  const finish = (keep: boolean) => {
    if (ended.current) return
    ended.current = true
    typedRef.current = ''
    setEditing(null)
    if (keep && wording.trim() && wording.trim() !== item.text) actions.onReword(item, wording)
  }
  // A search shows the details that matched, so the reason for a match is in view.
  const matchedNote = detailMatched(item, query, project)
  const notesOpen = showNotes || matchedNote
  const visible = notesOpen ? item.details : item.details.filter(detail => detail.done !== undefined)
  const title = highlight(item.text, query).map(([piece, hit], at) => hit ? <mark key={at}>{piece}</mark> : piece)
  const reword = () => { if (!locked && !item.done) { setWording(item.text); setEditing(item.id) } }
  const hasMeta = !!(item.ref || item.source || item.waiting?.length || (item.status && (item.status.kind === 'done' ? item.done : !item.done)) || notes.length > 0)
  return <li data-backlog-row={item.done ? undefined : item.id} data-backlog-key={itemKey(item)} className={['backlog-row', item.done && 'done', !item.done && item.status?.kind === 'doing' && 'is-doing', !reorder && !item.done && 'fixed', drop && `drop-${drop}`, dragged && 'dragged', selected && 'selected'].filter(Boolean).join(' ')}
    style={dragged ? { opacity: 1, zIndex: 1, background: 'var(--surface)', boxShadow: '0 6px 20px rgb(0 0 0 / .2)' } : undefined}>
    <div className="backlog-row-main">
      {!item.done && reorder && <button type="button" className="backlog-grip" aria-label={`Move ${item.text}. Use the up and down arrow keys.`} title="Drag to reorder" disabled={locked}
        onPointerDown={event => actions.onDragStart(event, item)} onKeyDown={event => actions.onDragKey(event, item)}
        onTouchStart={event => event.stopPropagation()} onTouchEnd={event => event.stopPropagation()}><GripVertical size={15} aria-hidden="true" /></button>}
      <input type="checkbox" className="backlog-box" aria-label={item.text} checked={item.done} disabled={locked} onChange={event => actions.onDone(item.raw, item.line, event.target.checked)} />
      <div className="backlog-body">
        {editing
          ? <VoiceField label="backlog title" value={wording} setValue={value => { setWording(value); typedRef.current = value }} onLeave={() => finish(true)} field={{ 'aria-label': `Reword ${item.text}`, className: 'backlog-input backlog-reword', autoFocus: true,
              onFocus: event => { ended.current = false; event.target.select() },
              onKeyDown: event => { if (event.key === 'Enter') { event.preventDefault(); finish(true) } else if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); finish(false) } } }} />
          : onOpen
            // The full page: the title opens the detail pane. Arrow keys move between titles (Backlog's onKeyDown).
            ? <button type="button" className="backlog-text-line backlog-open" aria-current={selected || undefined} aria-controls={selected ? 'backlog-detail' : undefined} title="Open details" onClick={() => onOpen(item)} onDoubleClick={reword}>{title}</button>
            : <span className="backlog-text-line" onDoubleClick={reword}>{title}</span>}
        {item.target && <div className="backlog-target">
          <Target size={13} aria-hidden="true" />
          <span><strong className="backlog-target-label">Target:</strong> {highlight(item.target, query).map(([piece, hit], at) => hit ? <mark key={at}>{piece}</mark> : piece)}</span>
        </div>}
        {item.github && <div className="backlog-target backlog-github">
          <Link2 size={13} aria-hidden="true" />
          <span><strong className="backlog-github-label">GitHub:</strong> <a href={`https://github.com/${item.github.repo}/issues/${item.github.number}`} target="_blank" rel="noreferrer">{item.github.repo}#{item.github.number}</a></span>
        </div>}
        {visible.length > 0 && <ul className="backlog-details">{visible.map(detail => <li key={detail.line}>
          {detail.done === undefined ? <span>{highlight(detail.text, query, false).map(([piece, hit], at) => hit ? <mark key={at}>{piece}</mark> : piece)}</span>
            : <label className={`backlog-sub${detail.done ? ' done' : ''}`}><input type="checkbox" checked={detail.done} disabled={locked} onChange={event => actions.onDone(detail.raw, detail.line, event.target.checked)} /><span>{detail.text}</span></label>}
        </li>)}</ul>}
      </div>
    </div>
    {(hasMeta || !editing) && <div className="backlog-row-foot">
      <div className="backlog-meta-strip">
        {item.ref && <span className="backlog-ref" title="The ID agents use for this item">{item.ref}</span>}
        {!!item.waiting?.length && <WaitsOn refs={item.waiting} />}
        {item.status && (item.status.kind === 'done' ? item.done : !item.done) && <StatusLine status={item.status} links={links} />}
        {/* The Doing tag above already names the same chat. */}
        {item.source && !(!item.done && item.status?.kind === 'doing' && item.status.source?.chat && item.status.source.chat === item.source.chat) && <SourceTag source={item.source} links={links} />}
        {notes.length > 0 && <button type="button" className="backlog-done-toggle backlog-notes-toggle" aria-expanded={notesOpen} disabled={matchedNote} onClick={() => setShowNotes(!showNotes)}>
          <ChevronRight size={13} className={notesOpen ? 'open' : ''} aria-hidden="true" />Details · {notes.length}</button>}
      </div>
      {!editing && <span className="backlog-actions">
        {!item.done && actions.onSend && <button type="button" className="icon-button backlog-send-btn" aria-label={`Send ${item.text} to an agent`} title={item.waiting?.length ? `Waits on ${item.waiting.join(', ')}. Send it once that is done.` : 'Send to an agent'} disabled={locked || !item.ref || !!item.waiting?.length} onClick={() => actions.onSend!(item)}><Send size={14} /></button>}
        {!item.done && <button type="button" className="icon-button" aria-label={`Reword ${item.text}`} title="Reword" disabled={locked} onClick={() => { setWording(item.text); setEditing(item.id) }}><Pencil size={14} /></button>}
        <button type="button" className="icon-button" aria-label={`Delete ${item.text}`} title="Delete" disabled={locked} onClick={() => actions.onDelete(item)}><Trash2 size={14} /></button>
      </span>}
    </div>}
    {sending}
  </li>
}

function NoteRow({ note }: { note: Note }) {
  return <li className="backlog-free">{note.text}</li>
}

/** One item in full on the backlog page: its title, state, project, sub-steps, every note, and its actions.
 * item null: the item was deleted or changed elsewhere. */
function ItemDetail({ item, project, actions, links, locked, sending, feedback, typed: typedRef, onAdd, onClose, overlay, headingRef }: {
  item: Item | null; project: string; actions: RowActions; links: Links; locked: boolean; sending?: ReactNode
  /** Save errors and Undo. On a narrow screen the pane covers the list, so they show here. */
  feedback?: ReactNode
  typed: RefObject<string>; onAdd: (text: string) => void; onClose: () => void; overlay: boolean; headingRef: RefObject<HTMLHeadingElement | null>
}) {
  const [editing, setEditing] = useState(false)
  const [wording, setWording] = useState('')
  const [copied, setCopied] = useState(false)
  // The item's line when Reword started. If an agent saves a new line meanwhile, Tether asks before it writes over it.
  const [base, setBase] = useState({ raw: '', text: '' })
  const [clash, setClash] = useState(false)
  const stop = () => { typedRef.current = ''; setEditing(false); setClash(false) }
  const close = <button type="button" className={overlay ? 'secondary backlog-detail-back' : 'icon-button'} aria-label={overlay ? 'Back to the list' : 'Close details'} title={overlay ? undefined : 'Close details (Esc)'} onClick={onClose}>
    {overlay ? <><ChevronLeft size={16} aria-hidden="true" />Back</> : <X size={16} />}</button>
  // A Reword in progress keeps its words when the item goes, so the person can add them back or let them go.
  const kept = editing && wording.trim() && wording.trim() !== base.text ? wording.trim() : ''
  if (!item) return <aside id="backlog-detail" className={`backlog-detail${overlay ? ' overlay' : ''}`} aria-label="Item details">
    <div className="backlog-detail-bar">{close}</div>
    <div className="backlog-empty" role="status"><ClipboardList size={24} aria-hidden="true" /><p><strong>This item is gone</strong></p><p>It was deleted, or an agent changed it.</p></div>
    {kept && <div className="backlog-detail-kept" role="group" aria-labelledby="backlog-detail-kept">
      <p id="backlog-detail-kept"><strong>Your new wording was not saved:</strong></p>
      <p className="backlog-detail-note">{kept}</p>
      <div className="backlog-detail-actions">
        <button type="button" className="secondary" disabled={locked} onClick={() => { onAdd(kept); stop() }}><Plus size={14} aria-hidden="true" />Add as a new item</button>
        <button type="button" className="secondary" onClick={() => { void copyText(kept).then(() => { setCopied(true); window.setTimeout(() => setCopied(false), 1500) }, () => {}) }}>{copied ? 'Copied' : 'Copy'}</button>
        <button type="button" className="secondary danger-text" onClick={stop}>Discard</button>
      </div>
    </div>}
    {feedback}
  </aside>
  const steps = item.details.filter(detail => detail.done !== undefined)
  const notes = item.details.filter(detail => detail.done === undefined)
  const finished = steps.filter(step => step.done).length
  const finish = (keep: boolean, force = false) => {
    const changed = keep && !!wording.trim() && wording.trim() !== item.text
    if (changed && item.raw !== base.raw && !force) { setClash(true); return }
    stop()
    if (changed) actions.onReword(item, wording)
  }
  const reword = () => { setWording(item.text); setBase({ raw: item.raw, text: item.text }); setClash(false); setEditing(true) }
  const copyRef = () => { if (item.ref) void copyText(item.ref).then(() => { setCopied(true); window.setTimeout(() => setCopied(false), 1500) }, () => {}) }
  return <aside id="backlog-detail" className={`backlog-detail${overlay ? ' overlay' : ''}${item.done ? ' done' : ''}`} aria-labelledby="backlog-detail-title">
    <div className="backlog-detail-bar">
      {overlay && close}
      {item.ref && <button type="button" className="backlog-tag" title="Copy the ID agents use for this item" aria-label={`Copy ID ${item.ref}`} onClick={copyRef}>{copied ? 'Copied' : item.ref}</button>}
      <span className="backlog-detail-project">{project ? <Hash size={13} aria-hidden="true" /> : <Inbox size={13} aria-hidden="true" />}{projectLabel(project)}</span>
      {!overlay && close}
    </div>
    {editing
      ? <VoiceField label="backlog title" value={wording} setValue={value => { setWording(value); typedRef.current = value }} onLeave={() => finish(true)} multiline field={{ 'aria-label': `Reword ${item.text}`, className: 'backlog-input backlog-detail-reword', autoFocus: true, rows: 3,
          onFocus: event => event.target.select(),
          onKeyDown: event => { if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); finish(true) } else if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); finish(false) } } }} />
      : <h3 id="backlog-detail-title" ref={headingRef} tabIndex={-1} className="backlog-detail-title">{item.text}</h3>}
    {editing && clash && <div className="confirm-box" role="alertdialog" aria-labelledby="backlog-detail-clash">
      <p id="backlog-detail-clash"><strong>An agent changed this item while you typed.</strong> The title is now “{item.text}”.</p>
      <div className="sheet-buttons">
        <button type="button" className="secondary" disabled={locked} onMouseDown={event => event.preventDefault()} onClick={() => finish(true, true)}>Save my wording</button>
        <button type="button" className="secondary" onMouseDown={event => event.preventDefault()} onClick={stop}>Keep theirs</button>
      </div>
    </div>}
    <label className="backlog-detail-done"><input type="checkbox" className="backlog-box" checked={item.done} disabled={locked} onChange={event => actions.onDone(item.raw, item.line, event.target.checked)} />Done</label>
    {item.status && (item.status.kind === 'done' ? item.done : !item.done) && <StatusLine status={item.status} links={links} />}
    <div className="backlog-detail-field"><span>Added by</span>{item.source ? <SourceTag source={item.source} links={links} /> : <span>You</span>}</div>
    {!!item.needs?.length && <section className="backlog-detail-part backlog-detail-needs" aria-labelledby="backlog-detail-needs">
      <h4 id="backlog-detail-needs"><Hourglass size={13} aria-hidden="true" />{item.waiting?.length ? 'Waits on' : 'Needed'}</h4>
      <p className="backlog-detail-note">{item.done ? `${item.needs.join(', ')}.` : !item.waiting?.length
        ? `${item.needs.join(', ')}: done, so nothing holds it.`
        : `${item.waiting.join(', ')}. Agents start this item only after ${item.waiting.length === 1 ? 'it is' : 'they are'} done.`
          + (item.needs.length > item.waiting.length ? ` Done already: ${item.needs.filter(ref => !item.waiting!.includes(ref)).join(', ')}.` : '')}</p>
    </section>}
    {item.github && <section className="backlog-detail-part backlog-detail-github" aria-labelledby="backlog-detail-github">
      <h4 id="backlog-detail-github"><Link2 size={13} aria-hidden="true" />Synced with GitHub</h4>
      <p className="backlog-detail-note"><a href={`https://github.com/${item.github.repo}/issues/${item.github.number}`} target="_blank" rel="noreferrer">{item.github.repo}#{item.github.number}</a>. New notes and the done result post there as comments within a minute, also when you edit here. Comments from the repository’s people, and a close or merge, come back within 5 minutes.</p>
    </section>}
    {item.target && <section className="backlog-detail-part backlog-detail-target" aria-labelledby="backlog-detail-target">
      <h4 id="backlog-detail-target"><Target size={13} aria-hidden="true" />Target</h4>
      <p className="backlog-detail-note">{item.target}</p>
    </section>}
    {steps.length > 0 && <section className="backlog-detail-part" aria-labelledby="backlog-detail-steps">
      <h4 id="backlog-detail-steps">Steps <span className="backlog-count">{finished} of {steps.length}</span></h4>
      <ul className="backlog-details">{steps.map(step => <li key={step.line}><label className={`backlog-sub${step.done ? ' done' : ''}`}>
        <input type="checkbox" checked={step.done} disabled={locked} onChange={event => actions.onDone(step.raw, step.line, event.target.checked)} /><span>{step.text}</span></label></li>)}</ul>
    </section>}
    {notes.length > 0 && <section className="backlog-detail-part" aria-labelledby="backlog-detail-notes">
      <h4 id="backlog-detail-notes">Notes</h4>
      {notes.map(note => <p key={note.line} className="backlog-detail-note">{note.text}</p>)}
    </section>}
    {!item.target && !item.github && !item.needs?.length && !steps.length && !notes.length && <p className="backlog-detail-none">No notes yet. Agents add the why and the files under the item.</p>}
    {!editing && <div className="backlog-detail-actions">
      {!item.done && actions.onSend && <button type="button" className="secondary" disabled={locked || !item.ref || !!item.waiting?.length} onClick={() => actions.onSend!(item)}><Send size={14} aria-hidden="true" />Send to an agent</button>}
      {!item.done && <button type="button" className="secondary" disabled={locked} onClick={reword}><Pencil size={14} aria-hidden="true" />Reword</button>}
      <button type="button" className="secondary danger-text" disabled={locked} onClick={() => actions.onDelete(item)}><Trash2 size={14} aria-hidden="true" />Delete</button>
    </div>}
    {sending}
    {feedback}
  </aside>
}

/** The checklist before the first load. The status line below the list says it is loading; these shapes are hidden from
 * screen readers. They copy the last visit's groups and open rows, in the real row classes, so nothing moves when it lands. */
const BONE_WIDTHS = ['78%', '56%', '88%', '64%', '72%', '48%', '83%', '60%']
function BacklogBones() {
  const rows = rememberedCount('backlog.rows', 6, 8), headed = rememberedCount('backlog.groups', 2, 3)
  const parts = Math.max(1, Math.min(headed, rows))
  const groups = Array.from({ length: parts }, (_, index) => Math.ceil((rows - index) / parts))
  const first = (group: number) => groups.slice(0, group).reduce((sum, count) => sum + count, 0)
  return <div className="skeleton backlog-bones" aria-hidden="true">
    {groups.map((count, group) => <section key={group} className="backlog-group">
      {headed > 0 && <div className="backlog-heading"><span><Bone w={group % 2 ? '7em' : '9em'} /></span><span className="backlog-count"><Bone w="1.2em" /></span></div>}
      <ul>{Array.from({ length: count }, (_, row) => first(group) + row).map(index => <li key={index} className="backlog-row">
        <span />
        <Bone className="backlog-box" />
        <span className="backlog-body">
          <span className="backlog-text-line">{index % 3 === 1 ? <Bone w={BONE_WIDTHS[index % BONE_WIDTHS.length]} /> : <><Bone w="96%" /><br /><Bone w={BONE_WIDTHS[index % BONE_WIDTHS.length]} /></>}</span>
          <span className="backlog-meta"><span className="backlog-ref"><Bone w="4ch" /></span><span className="backlog-tag"><Bone w={index % 3 ? '10ch' : '7ch'} /></span></span>
        </span>
        <span className="backlog-actions" />
      </li>)}</ul>
    </section>)}
  </div>
}

interface Undo { label: string; change: Change }
/** Wait for saves before leaving, or ask before discarding unsaved changes. */
type BacklogGuard = RefObject<(leave: () => void, confirm?: () => void) => void>
/** Reports whether the backlog holds work a full-page Sign in would lose. `check` reads it at once, for typed text that renders nothing here. */
export type BacklogHold = (held: boolean, check: () => boolean) => void

// The order and "Added by" stay per browser. Search, status and project start fresh each time.
// A search from the command menu ignores the saved "Added by", so the item it names is not hidden.
const VIEW_KEY = 'tether.backlogView'
function readView(query: string): View {
  // A search for one ID also looks in Done: the command menu opens the backlog this way for any item.
  const start: View = { ...DEFAULT_VIEW, query, status: /^\s*b\d+\s*$/i.test(query) ? 'all' : 'open' }
  try {
    const saved = JSON.parse(localStorage.getItem(VIEW_KEY) || '{}') as Record<string, unknown>
    return { ...start, ...(typeof saved.sort === 'string' && saved.sort in SORT_LABELS ? { sort: saved.sort as SortKey } : {}), ...(!query.trim() && typeof saved.who === 'string' && saved.who in WHO_LABELS ? { who: saved.who as Who } : {}) }
  } catch { return start }
}
const typingIn = (target: EventTarget | null) => target instanceof HTMLElement && (target.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName))
const projectLabel = (name: string) => name || 'Inbox'
const DETAIL_BESIDE = '(min-width: 1200px)'
function useMedia(query: string) {
  const [matches, setMatches] = useState(() => window.matchMedia(query).matches)
  useEffect(() => {
    const list = window.matchMedia(query), changed = () => setMatches(list.matches)
    changed()
    list.addEventListener('change', changed)
    return () => list.removeEventListener('change', changed)
  }, [query])
  return matches
}
// A project in a menu: every project, the inbox (no heading), or one heading.
const ALL = '*all', INBOX = '*inbox'
const projectValue = (project: string | null) => project === null ? ALL : project === '' ? INBOX : `p:${project}`
const projectOf = (value: string) => value === ALL ? null : value === INBOX ? '' : value.slice(2)
const STATUS_ICONS: Record<StatusFilter, LucideIcon> = { open: Inbox, doing: Timer, done: CircleCheck, all: Layers }

export function Backlog({ api, guard: guardRef, active = true, panes = [], onOpenPane, layout = 'sheet', initialQuery = '', initialProject, onHold, onCountChange }: { initialProject?: string; api: Api; guard?: BacklogGuard; active?: boolean; panes?: Pane[]; onOpenPane?: (pane: Pane) => void; layout?: 'sheet' | 'page'; initialQuery?: string; onHold?: BacklogHold; onCountChange?: (openCount: number) => void }) {
  const page = layout === 'page'
  const [previousQuery, setPreviousQuery] = useState(initialQuery)
  const [view, setViewState] = useState(() => readView(initialQuery))
  const [startProject, setStartProject] = useState(initialProject)
  const setView = (patch: Partial<View>) => setViewState(current => {
    const next = { ...current, ...patch }
    if (patch.sort || patch.who) try { localStorage.setItem(VIEW_KEY, JSON.stringify({ sort: next.sort, who: next.who })) } catch { /* private window: the choice lasts until the sheet closes */ }
    return next
  })
  const searchBox = useRef<HTMLInputElement>(null)
  const [saved, setSaved] = useState<Saved | null>(null)
  const [changes, setChanges] = useState<Change[]>([])  // made in the checklist, not saved yet
  const [draft, updateDraft] = useState<string | null>(null)  // the text while the person edits it as text
  const [item, updateItem] = useState('')
  const [itemVoice, setItemVoice] = useState(false)
  const [textVoice, setTextVoice] = useState(false)
  const [error, setError] = useState('')
  const [failed, updateFailed] = useState('')  // saving failed for a reason that a retry can fix
  const [failedSignedOut, setFailedSignedOut] = useState(false)
  const [saving, setSaving] = useState(false)
  const [editingRow, setEditingRow] = useState<string | null>(null)
  const [showDone, setShowDone] = useState(false)
  const [conflict, updateConflict] = useState<Saved | null>(null)  // the newer file, while the person chooses
  const [undo, setUndo] = useState<Undo | null>(null)
  const [drag, setDrag] = useState<{ item: Item; target: string | null; after: boolean } | null>(null)
  const [sendFor, setSendFor] = useState<string | null>(null)  // the row whose Send panel is open
  const [sent, setSent] = useState<{ label: string; pane: Pane | null } | null>(null)
  // The page's detail pane shows this item (itemKey). Beside the list on a wide screen; over it, with Back, on a narrow one.
  const [selected, setSelected] = useState<string | null>(null)
  // A new Backlog link changes the checklist view while the text editor keeps its draft and any pending save.
  if (initialQuery !== previousQuery) {
    setPreviousQuery(initialQuery)
    setViewState(readView(initialQuery))
    setSelected(null)
    setSendFor(null)
  }
  const beside = useMedia(DETAIL_BESIDE)
  const detailHeading = useRef<HTMLHeadingElement>(null)
  const textBox = useRef<HTMLTextAreaElement>(null)
  const modeButton = useRef<HTMLButtonElement>(null)
  const caret = useRef<number | null>(null)
  const typedRow = useRef('')
  const addBox = useRef<HTMLInputElement>(null)
  const list = useRef<HTMLDivElement>(null)
  const refocus = useRef<string | null>(null)
  const reveal = useRef<string | null>(null)
  const queue = useRef<{ change: Change; key: string }[]>([])
  const queueRun = useRef<Promise<boolean> | null>(null)
  const saves = useRef(0)  // a load that started before a save has old text
  const loads = useRef(0)
  const current = useRef<Saved | null>(null)
  const draftSave = useRef<Promise<boolean> | null>(null)
  const draftAttempt = useRef<{ value: string; key: string } | null>(null)
  const latest = useRef({ draft, conflict, failed, item })
  // A save reply can arrive before React commits the last edit or error.
  const setDraft = useCallback((value: string | null) => { latest.current.draft = value; updateDraft(value) }, [])
  const setConflict = useCallback((value: Saved | null) => { latest.current.conflict = value; updateConflict(value) }, [])
  const setItem = useCallback((value: string) => { latest.current.item = value; updateItem(value) }, [])
  const setFailed = useCallback((value: string, cause?: unknown) => {
    latest.current.failed = value
    updateFailed(value)
    setFailedSignedOut(cause instanceof ApiError && cause.status === 401)
  }, [])

  const shown = saved ? changes.reduce((text, change) => change(text) ?? text, saved.text) : ''
  const dirty = !!saved && draft !== null && draft !== saved.text
  const tooLong = !!saved && draft !== null && keptLength(draft) > saved.limit
  const unsaved = changes.length > 0 || dirty || (draft !== null && (!!conflict || !!failed))

  const remember = useCallback((next: Saved) => { current.current = next; setSaved(next) }, [])
  const fetchLatest = useCallback((signal?: AbortSignal) => api<Saved>(PATH, undefined, signal), [api])

  // The same typed text the Close guard asks about, plus every save in flight or held.
  const holding = useCallback(() => {
    const { item, draft, conflict, failed } = latest.current
    const text = current.current?.text
    return !!item.trim() || !!typedRow.current.trim() || queue.current.length > 0 || !!queueRun.current || !!draftSave.current
      || (draft !== null && (draft !== text || !!conflict || !!failed))
  }, [])

  const work = useCallback(() => {
    if (queueRun.current) return queueRun.current
    // Publish the hold before the first request can report a 401.
    onHold?.(true, holding)
    setSaving(true)
    const pending = (async () => {
      let applied = true
      try {
        while (queue.current.length && current.current) {
          const { change, key } = queue.current[0]
          let base: Saved = current.current
          let settled = false
          for (let attempt = 0; attempt < RETRIES && !settled; attempt += 1) {
            const value = change(base.text)
            if (value === null) {
              setError('That item was changed elsewhere, so your change was not applied.')
              applied = false
              settled = true
              break
            }
            if (value === base.text) { settled = true; break }
            try {
              remember(await api<Saved>(PATH, { text: value, version: base.version, save: key }))
              saves.current += 1
              settled = true
            } catch (failure) {
              if (failure instanceof ApiError && failure.status === 409) {
                base = await fetchLatest()
                remember(base)
              } else if (failure instanceof ApiError && failure.status < 500 && failure.status !== 401 && failure.status !== 403) {
                setError(errorText(failure))
                applied = false
                settled = true
              } else throw failure
            }
          }
          if (!settled) throw new Error('The backlog keeps changing. Your change is not saved yet.')
          queue.current.shift()
          setChanges(queue.current.map(queued => queued.change))
        }
        setFailed('')
        return applied && queue.current.length === 0
      } catch (failure) {
        setFailed(saveProblem(failure), failure)
        return false
      }
    })().finally(() => { queueRun.current = null; setSaving(false) })
    queueRun.current = pending
    return pending
  }, [api, fetchLatest, holding, onHold, remember, setFailed])

  /** Show a checklist change now and save it in order. false: it cannot be made, and nothing changed. */
  const change = useCallback((made: Change, offer?: Undo) => {
    if (!current.current) return false
    // The server numbers new items. Numbering here too shows the saved lines, so a later change finds them.
    const next: Change = text => { const value = made(text); return value === null ? null : withIds(value, current.current?.next_id) }
    const text = queue.current.reduce((value, queued) => queued.change(value) ?? value, current.current.text)
    const value = next(text)
    if (value === null) { setError('That item was changed elsewhere. Check the list and try again.'); return false }
    if (keptLength(value) > current.current.limit) { setError(`The backlog is full (${current.current.limit.toLocaleString()} characters). Delete some items first.`); return false }
    setError('')
    queue.current.push({ change: next, key: crypto.randomUUID() })
    setChanges(queue.current.map(queued => queued.change))
    setUndo(offer ?? null)
    void work()
    return true
  }, [work])

  const saveDraft = useCallback((over?: Saved) => {
    if (draftSave.current) return draftSave.current
    const { draft: value, conflict, failed } = latest.current
    const base = over ?? current.current
    if (!base || value === null || (conflict && !over) || keptLength(value) > base.limit) return Promise.resolve(false)
    if (value === base.text && !failed && !over) return Promise.resolve(true)
    const attempt = draftAttempt.current?.value === value ? draftAttempt.current : { value, key: crypto.randomUUID() }
    draftAttempt.current = attempt
    onHold?.(true, holding)
    setSaving(true)
    saves.current += 1
    const pending = (async () => {
      try {
        const next = await api<Saved>(PATH, { text: value, version: base.version, save: attempt.key })
        draftAttempt.current = null
        saves.current += 1
        remember(next); setConflict(null); setFailed('')
        // The server numbered new items. Show the numbers only if this is still the same draft.
        if (latest.current.draft === value && next.text !== value) {
          const box = textBox.current
          if (box && document.activeElement === box) caret.current = moveCaret(value, next.text, box.selectionStart)
          setDraft(next.text)
        }
        return true
      } catch (failure) {
        if (failure instanceof ApiError && failure.status === 409) {
          try {
            setConflict(await fetchLatest())
            setFailed('')
          } catch (again) { setFailed(saveProblem(again), again) }
        } else setFailed(saveProblem(failure), failure)
        return false
      }
    })().finally(() => { draftSave.current = null; setSaving(false) })
    draftSave.current = pending
    return pending
  }, [api, fetchLatest, holding, onHold, remember, setConflict, setDraft, setFailed])

  const load = useCallback(async (signal: AbortSignal) => {
    const started = saves.current
    const sequence = ++loads.current
    try {
      const next = await fetchLatest(signal)
      const now = latest.current
      if (signal.aborted || sequence !== loads.current || started !== saves.current || queueRun.current || draftSave.current || now.conflict) return
      if (now.failed) {
        if (queue.current.length) void work()
        else if (now.draft !== null) void saveDraft()
        return
      }
      if (!current.current) { setError(''); remember(next); return }
      if (next.version === current.current.version) return
      if (now.draft === null) remember(next)
      else if (now.draft === current.current.text) { remember(next); setDraft(next.text) }
    } catch (failure) {
      if (!signal.aborted && sequence === loads.current && !current.current) setError(errorText(failure))
    }
  }, [fetchLatest, remember, saveDraft, setDraft, work])
  usePanelPoll(load, POLL_MS, active)
  const waiting = useOutbox('projects')
  const [outboxNotice, setOutboxNotice] = useState('')
  useOutboxNotice('projects', setOutboxNotice)
  useEffect(() => {
    if (!active) return
    let controller: AbortController | undefined
    const changed = () => {
      controller?.abort()
      controller = new AbortController()
      void load(controller.signal)
    }
    window.addEventListener(BACKLOG_CHANGED, changed)
    return () => { controller?.abort(); window.removeEventListener(BACKLOG_CHANGED, changed) }
  }, [active, load])

  const settle = useCallback(async (leave: () => void, blocked?: () => boolean) => {
    for (;;) {
      const pending = queueRun.current ?? draftSave.current
      if (pending) {
        if (!await pending) return
        continue
      }
      const { draft, conflict, failed } = latest.current
      if (blocked?.() || queue.current.length || conflict) return
      if (draft === null || (!failed && draft === current.current?.text)) { leave(); return }
      // A newer edit uses the version returned by the last successful save.
      if (!await saveDraft()) return
    }
  }, [saveDraft])

  useEffect(() => {
    if (!saved || !dirty || tooLong || saving || conflict || failed) return
    const timer = window.setTimeout(() => void saveDraft(), SAVE_MS)
    return () => window.clearTimeout(timer)
  }, [saved, dirty, tooLong, saving, conflict, failed, draft, saveDraft])

  useLayoutEffect(() => {
    const at = caret.current
    caret.current = null
    if (at !== null) textBox.current?.setSelectionRange(at, at)
  }, [draft])

  useEffect(() => {
    if (!undo) return
    const timer = window.setTimeout(() => setUndo(null), UNDO_MS)
    return () => window.clearTimeout(timer)
  }, [undo])

  useLayoutEffect(() => {
    if (!guardRef) return
    guardRef.current = (leave, confirm) => {
      void settle(leave, () => {
        const { item, draft, conflict, failed } = latest.current
        const tooLong = current.current && draft !== null && keptLength(draft) > current.current.limit
        const blocked = queue.current.length > 0 || conflict || (failed && draft !== null)
        if (!item.trim() && !typedRow.current.trim() && !tooLong && !blocked) return false
        confirm?.()
        return true
      })
    }
  }, [settle, guardRef])

  useEffect(() => {
    onHold?.(holding(), holding)
  })
  useEffect(() => () => onHold?.(false, () => false), [onHold])

  // A page close can stop a save that has not reached the server.
  useEffect(() => {
    if (!unsaved && !saving) return
    const warn = (event: BeforeUnloadEvent) => event.preventDefault()
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [unsaved, saving])

  // The add box is disabled until the list loads, so the cursor goes there then. A phone keeps its keyboard closed.
  // A backlog opened on a search keeps the cursor in the search.
  const loaded = !!saved
  useEffect(() => {
    if (loaded && window.matchMedia('(pointer: fine)').matches) (initialQuery ? searchBox.current : addBox.current)?.focus()
  }, [loaded, initialQuery])

  // "/" goes to the search from anywhere in the backlog. On the full page, Ctrl/Cmd+F does too.
  useEffect(() => {
    if (!active) return
    const onKey = (event: globalThis.KeyboardEvent) => {
      const find = page && (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && event.code === 'KeyF'
      if (!find && (event.key !== '/' || event.ctrlKey || event.metaKey || event.altKey || typingIn(event.target))) return
      if (!searchBox.current) return
      event.preventDefault()
      searchBox.current.focus(); searchBox.current.select()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [active, page])

  useEffect(() => {
    if ((!refocus.current && !reveal.current) || !list.current) return
    const rows = [...list.current.querySelectorAll<HTMLElement>('[data-backlog-row]')]
    rows.find(row => row.dataset.backlogRow === refocus.current)?.querySelector<HTMLElement>('.backlog-grip')?.focus()
    rows.filter(row => reveal.current && row.dataset.backlogRow?.startsWith(reveal.current)).pop()?.scrollIntoView({ block: 'nearest' })
    refocus.current = reveal.current = null
  })

  const add = (event: FormEvent) => {
    event.preventDefault()
    if (!itemVoice && item.trim() && change(addItem(item))) { reveal.current = `- [ ] ${item.trim().replace(/\s*\n\s*/g, ' ')}\n`; setItem('') }
  }
  const rows = parseBacklog(shown, saved?.archived_done)
  const allItems = rows.filter((row): row is Item => row.kind === 'item')
  const done = allItems.filter(row => row.done)
  const groups = openGroups(rows)
  const highest = highestRef(allItems)
  useEffect(() => { if (active && highest) markSeen(highest) }, [active, highest])
  const hasHeadings = groups.some(group => group.heading)
  const allOpen = groups.flatMap(group => group.rows.filter((row): row is Item => row.kind === 'item'))
  const locked = !saved || !!conflict
  const headings = groups.filter(group => group.heading || hasHeadings).length
  useEffect(() => { if (saved) { rememberCount('backlog.rows', allOpen.length); rememberCount('backlog.groups', headings); onCountChange?.(allOpen.length) } }, [saved, allOpen.length, headings, onCountChange])
  // The saved order with nothing filtered: the plain checklist, with its free-text notes. Anything else: the filtered groups.
  const plain = !isFiltered(view) && view.sort === 'manual'
  const filtered = plain ? [] : viewGroups(rows, view)
  // While the list shows open items, the matching done items wait in the folded Done part below it.
  const doneShown = view.status === 'open' ? viewGroups(rows, view, 'done').flatMap(group => group.items) : []
  const openItems = plain ? allOpen : filtered.flatMap(group => group.items.filter(row => !row.done))
  const reorder = canReorder(view)
  const shownCount = plain ? allOpen.length : filtered.reduce((sum, group) => sum + group.items.length, 0)
  const projects = projectCounts(rows)
  // The window's project (projectScope.ts) starts the filter when the backlog has a heading with its name.
  if (startProject && projects.length) {
    setStartProject(undefined)
    const match = projects.find(entry => entry.name.toLowerCase() === startProject.toLowerCase())
    if (match && !initialQuery) setViewState(current => ({ ...current, project: match.name }))
  }
  const narrowed = projects.length > 1 || hasHeadings
  const statusCount = (status: StatusFilter) => allItems.filter(row => matchesStatus(row, status)).length
  const whoCount = (who: Who) => allItems.filter(row => matchesStatus(row, view.status) && matchesWho(row, who)).length
  const clearFilters = () => setView({ query: '', status: 'open', project: null, who: 'any' })
  const statuses = Object.keys(STATUS_LABELS) as StatusFilter[]
  const projectOptions = [{ value: ALL, label: 'All projects', count: allOpen.length }, ...projects.map(entry => ({ value: projectValue(entry.name), label: projectLabel(entry.name), count: entry.open }))]

  const short = (text: string) => text.length > 40 ? `${text.slice(0, 40)}…` : text
  const actions: RowActions = {
    onDone: (raw, line, value) => {
      const after = raw.replace(/^(\s*[-*] \[)[ xX](\] )/, `$1${value ? 'x' : ' '}$2`)
      const row = rows.find((one): one is Item => one.kind === 'item' && one.raw === raw)
      change(setDone(raw, line, value), { label: value ? `Done: ${short(row?.text ?? 'item')}` : `Reopened: ${short(row?.text ?? 'item')}`, change: setDone(after, line, !value) })
    },
    onDelete: target => {
      const removed = blockOf(shown, target.raw, target.line)
      if (removed) change(removeItem(target.raw, target.line), { label: `Deleted: ${short(target.text)}`, change: restoreItem(removed) })
    },
    onReword: (target, wording) => { change(rewordItem(target, wording)) },
    onSend: target => { setSent(null); setSendFor(now => now === target.id ? null : target.id) },
    onDragStart: (event, target) => {
      if (event.button !== 0 || !(event.currentTarget instanceof HTMLElement)) return
      const box = list.current
      const row = box?.querySelector<HTMLElement>(`[data-backlog-row="${CSS.escape(target.id)}"]`)
      if (!box || !row) return
      event.preventDefault()
      const grip = event.currentTarget, pointer = event.pointerId
      grip.setPointerCapture(pointer)
      const startY = event.clientY, startScroll = box.scrollTop
      const area = row.getBoundingClientRect()
      const places = [...box.querySelectorAll<HTMLElement>('[data-backlog-row]')]
      const min = places[0].getBoundingClientRect().top - area.top
      const max = places[places.length - 1].getBoundingClientRect().bottom - area.bottom
      // eslint-disable-next-line react-hooks/purity -- Runs in the row's pointerdown handler, not during render.
      let offset = 0, lastY = startY, lastAt = performance.now(), speed = 0
      let destination: { target: string | null; after: boolean } = { target: null, after: false }
      row.style.transition = 'none'
      const locate = (y: number) => {
        let found: { target: string | null; after: boolean } = { target: null, after: false }
        for (const place of places) {
          const rect = place.getBoundingClientRect()
          // The lifted row keeps its original slot for hit testing.
          const center = rect.top + rect.height / 2 - (place === row ? offset : 0)
          if (y < center) { found = { target: place.dataset.backlogRow!, after: false }; break }
        }
        if (!found.target && places.length) found = { target: places[places.length - 1].dataset.backlogRow!, after: true }
        if (found.target !== destination.target || found.after !== destination.after) {
          destination = found
          setDrag({ item: target, ...found })
        }
      }
      const moved = (at: PointerEvent) => {
        if (at.pointerId !== pointer) return
        const now = performance.now()
        if (now > lastAt) speed = speed * .4 + (at.clientY - lastY) / (now - lastAt) * .6
        lastY = at.clientY; lastAt = now
        const edges = box.getBoundingClientRect()
        if (at.clientY < edges.top + 36) box.scrollTop -= 8
        else if (at.clientY > edges.bottom - 36) box.scrollTop += 8
        const y = at.clientY - startY + box.scrollTop - startScroll
        const bound = Math.max(min, Math.min(max, y))
        offset = bound + (y - bound) * .25
        row.style.transform = `translateY(${offset}px)`
        locate(at.clientY)
      }
      const finish = (ended: PointerEvent) => {
        if (ended.pointerId !== pointer) return
        grip.removeEventListener('pointermove', moved)
        grip.removeEventListener('pointerup', finish)
        grip.removeEventListener('pointercancel', finish)
        grip.removeEventListener('lostpointercapture', finish)
        if (ended.type === 'pointerup' && !matchMedia('(prefers-reduced-motion: reduce)').matches && performance.now() - lastAt < 80 && Math.abs(speed) > .4 && Math.sign(speed) === Math.sign(lastY - startY)) {
          const direction = Math.sign(speed), neighbor = places[places.indexOf(row) + direction]?.getBoundingClientRect()
          const edge = neighbor ? neighbor.top + neighbor.height / 2 + direction : lastY
          locate(direction > 0 ? Math.max(edge, lastY + speed * 100) : Math.min(edge, lastY + speed * 100))
        }
        const place = openItems.find(item => item.id === destination.target)
        if (place && ended.type === 'pointerup' && place.id !== target.id) change(moveItem(target.raw, target.line, place.raw, place.line, destination.after))
        row.style.transform = ''; row.style.transition = ''
        setDrag(null)
      }
      setDrag({ item: target, target: null, after: false })
      grip.addEventListener('pointermove', moved)
      grip.addEventListener('pointerup', finish)
      grip.addEventListener('pointercancel', finish)
      grip.addEventListener('lostpointercapture', finish)
    },
    onDragKey: (event, target) => {
      if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return
      event.preventDefault()
      const at = openItems.findIndex(row => row.id === target.id)
      const up = event.key === 'ArrowUp'
      const next = openItems[at + (up ? -1 : 1)]
      if (!next) return
      refocus.current = target.id
      change(moveItem(target.raw, target.line, next.raw, next.line, !up))
    },
  }
  const links: Links = { panes, onOpenPane }
  const inText = draft !== null
  // The detail pane: undefined when closed, null when its item is gone.
  const detailOpen = page && selected !== null && !inText && !!saved
  const detailItem = detailOpen ? allItems.find(row => itemKey(row) === selected) ?? null : undefined
  const overlay = detailOpen && !beside
  const sendPanel = (row: Item) => <SendPanel item={row} api={api} links={links} command={saved?.command} onClose={() => setSendFor(null)}
    onSending={async () => {
      if ((queue.current.length || queueRun.current) && !await work()) throw new Error('Your last change is not saved, so nothing was sent. Try again.')
    }}
    onRefused={message => { setSendFor(null); setError(message) }}
    onSent={(pane, name) => { setSendFor(null); setSent({ label: `Sent ${row.ref} to ${name}`, pane }) }} />
  const rowButton = (key: string) => list.current?.querySelector<HTMLButtonElement>(`[data-backlog-key="${CSS.escape(key)}"] .backlog-open`)
  const openDetail = (target: Item) => { setSendFor(null); setSelected(itemKey(target)) }
  const closeDetail = () => {
    const key = selected
    setSendFor(null); setSelected(null)
    if (key) requestAnimationFrame(() => rowButton(key)?.focus())
  }
  // A narrow screen covers the list with the pane, so the cursor moves into it. A wide one keeps the cursor in the list.
  useEffect(() => { if (selected !== null && !beside) detailHeading.current?.focus() }, [selected, beside])
  // On the page: Esc closes the pane, and ↑ ↓ (or J K) move between titles. The grip and the menus keep their own arrows.
  const pageKeys = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return
    const target = event.target as HTMLElement
    if (event.key === 'Escape' && detailOpen && !target.closest('.backlog-send, [role="alertdialog"]')) {
      event.preventDefault(); event.stopPropagation(); closeDetail(); return
    }
    const step = ({ ArrowDown: 1, ArrowUp: -1, j: 1, k: -1 } as Record<string, number>)[event.key]
    if (!step || event.shiftKey || typingIn(target) || target.closest('.backlog-grip, .backlog-send, .backlog-nav, .backlog-tools')) return
    if (!target.closest('.backlog-open') && !detailOpen) return
    const titles = [...(list.current?.querySelectorAll<HTMLButtonElement>('.backlog-open') ?? [])]
    if (!titles.length) return
    const from = titles.indexOf(target as HTMLButtonElement) >= 0 ? titles.indexOf(target as HTMLButtonElement) : titles.findIndex(title => title.getAttribute('aria-current') === 'true')
    const next = titles[from < 0 ? 0 : Math.max(0, Math.min(titles.length - 1, from + step))]
    event.preventDefault()
    next.scrollIntoView({ block: 'nearest' })
    if (!overlay) next.focus()
    const key = next.closest<HTMLElement>('[data-backlog-key]')?.dataset.backlogKey
    if (detailOpen && key && key !== selected) { setSendFor(null); setSelected(key) }
  }
  // The project of each item, for the search fields (a project name matches its items).
  const itemProject = new Map(view.query.trim() ? projectGroups(rows).flatMap(group => group.items.map(item => [item.id, group.name] as const)) : [])
  const showRow = (row: Item | Note) => row.kind === 'note'
    ? <NoteRow key={row.id} note={row} />
    : <ItemRow key={row.id} item={row} actions={actions} links={links} locked={locked}
        sending={sendFor === row.id && !row.done && !row.waiting?.length && !(detailOpen && itemKey(row) === selected) ? sendPanel(row) : undefined} editing={editingRow === row.id} setEditing={setEditingRow} typed={typedRow} dragged={drag?.item.id === row.id}
        drop={drag?.target === row.id && drag.item.id !== row.id ? (drag.after ? 'after' : 'before') : undefined} reorder={reorder} query={view.query} project={itemProject.get(row.id) ?? ''}
        onOpen={page ? openDetail : undefined} selected={detailOpen && itemKey(row) === selected} />
  const clearDone = () => {
    const blocks = done.map(row => blockOf(shown, row.raw, row.line)).filter(block => block !== null).sort((a, b) => a.line - b.line)
    const remove: Change = text => done.reduce<string | null>((value, row) => { if (value === null) return null; return removeItem(row.raw, row.line)(value) ?? value }, text)
    const restore: Change = text => blocks.reduce<string | null>((value, block) => value === null ? null : restoreItem(block)(value), text)
    change(remove, { label: `Cleared ${done.length} done`, change: restore })
    setShowDone(false)
  }
  const leaveText = () => settle(() => {
    if (document.activeElement === textBox.current) modeButton.current?.focus()
    setDraft(null)
  })
  const retry = () => {
    if (inText) void saveDraft(conflict ?? undefined)
    else { setFailed(''); void work() }
  }

  const sizeError = tooLong && saved ? `Keep it under ${saved.limit.toLocaleString()} characters.` : ''
  const status = !saved ? (error ? '' : 'Loading backlog…')
    : sizeError ? sizeError
    : unsaved || saving ? 'Saving…'
    : !rows.length ? ''
    : plain ? `${allOpen.length} open · Saved`
    : `${shownCount} shown · ${allOpen.length} open · Saved`

  const doneList = plain ? done : doneShown
  const tools = !inText && saved && rows.length > 0 && <div className="backlog-tools">
    <label className="backlog-search"><Search size={15} aria-hidden="true" />
      <input ref={searchBox} type="search" value={view.query} placeholder={page ? 'Search titles, IDs, details' : 'Search'} aria-label="Search the backlog" aria-keyshortcuts="/" autoComplete="off" spellCheck={false}
        onChange={event => setView({ query: event.target.value })}
        onKeyDown={event => { if (event.key === 'Escape' && view.query) { event.preventDefault(); event.stopPropagation(); setView({ query: '' }) } }} />
      {!view.query && <kbd aria-hidden="true">/</kbd>}
    </label>
    <div className="backlog-filters">
      {!page && <SelectMenu label="Show" value={view.status} className={`sm-field backlog-filter${view.status !== 'open' ? ' filtered' : ''}`} minWidth={180} onChange={value => setView({ status: value as StatusFilter })}
        options={statuses.map(value => ({ value, label: STATUS_LABELS[value], count: statusCount(value) }))} />}
      {!page && narrowed && <SelectMenu label="Project" value={projectValue(view.project)} className={`sm-field backlog-filter${view.project !== null ? ' filtered' : ''}`} minWidth={200} searchLabel="Find a project" onChange={value => setView({ project: projectOf(value) })}
        options={projectOptions} />}
      <SelectMenu label="Added by" value={view.who} icon={<UserRound size={14} aria-hidden="true" />} triggerLabel={view.who === 'any' ? (page ? 'Anyone' : 'Who') : WHO_LABELS[view.who]} className={`sm-field backlog-filter${view.who !== 'any' ? ' filtered' : ''}`} minWidth={180}
        onChange={value => setView({ who: value as Who })} options={(Object.keys(WHO_LABELS) as Who[]).map(value => ({ value, label: WHO_LABELS[value], count: whoCount(value) }))} />
      <SelectMenu label="Order" value={view.sort} icon={<ArrowDownUp size={14} aria-hidden="true" />} triggerLabel={view.sort === 'manual' && !page ? 'Order' : SORT_LABELS[view.sort]} className={`sm-field backlog-filter${view.sort !== 'manual' ? ' filtered' : ''}`} minWidth={180}
        onChange={value => setView({ sort: value as SortKey })} options={(Object.keys(SORT_LABELS) as SortKey[]).map(value => ({ value, label: SORT_LABELS[value], detail: value === 'manual' ? 'Drag to reorder' : undefined }))} />
    </div>
  </div>
  const nav = page && <nav ref={wheelSideways} className="backlog-nav" aria-label="Backlog views" inert={overlay}>
    <h3 className="backlog-nav-head">Views</h3>
    <ul>{statuses.map(value => { const Icon = STATUS_ICONS[value]; return <li key={value}>
      <button type="button" aria-pressed={view.status === value} onClick={() => setView({ status: value })}><Icon size={15} aria-hidden="true" /><span>{STATUS_LABELS[value]}</span><span className="backlog-nav-count">{saved ? statusCount(value) : ''}</span></button>
    </li> })}</ul>
    {narrowed && <>
      <h3 className="backlog-nav-head">Projects</h3>
      <ul>{projectOptions.map(option => <li key={option.value}>
        <button type="button" aria-pressed={projectValue(view.project) === option.value} onClick={() => setView({ project: projectOf(option.value) })}>{option.value === ALL ? <Layers size={15} aria-hidden="true" /> : option.value === INBOX ? <Inbox size={15} aria-hidden="true" /> : <Hash size={15} aria-hidden="true" />}<span>{option.label}</span><span className="backlog-nav-count">{option.count}</span></button>
      </li>)}</ul>
    </>}
  </nav>

  // Save errors, retries and Undo. On a narrow screen the detail pane covers the list, so it shows them instead.
  const saveError = !tooLong && failed && unsaved ? <p className="error" role="alert"><strong>Not saved.</strong>{' '}
    {failedSignedOut ? <>You are signed out. <a href="/mobile/login?next=/chat/" target="_blank" rel="noopener" className="link-button">Sign in</a> in a new tab, then </>
      : <>{failed} {!conflict && 'Tether will keep trying. '}</>}
    <button type="button" className="link-button" disabled={saving} onClick={retry}>Try now</button>{failedSignedOut && '.'}
  </p> : null
  const feedback = <>
    <p className="outbox-status outbox-notice" role="status">{outboxNotice}</p>
    {sent && !undo && !inText && <div className="backlog-undo" role="status"><span>{sent.label}</span>{sent.pane && onOpenPane && <button type="button" className="link-button" onClick={() => onOpenPane(sent.pane!)}>Open</button>}<button type="button" className="icon-button" aria-label="Dismiss" onClick={() => setSent(null)}><X size={14} /></button></div>}
    {undo && !inText && <div className="backlog-undo" role="status"><span>{undo.label}</span><button type="button" className="link-button" onClick={() => { const back = undo.change; setUndo(null); change(back) }}>Undo</button><button type="button" className="icon-button" aria-label="Dismiss" onClick={() => setUndo(null)}><X size={14} /></button></div>}
    {conflict ? <div className="confirm-box" role="alertdialog" aria-labelledby="backlog-conflict">
      <p id="backlog-conflict"><strong>The backlog changed while you were editing.</strong> An agent or another tab saved a newer version.</p>
      {sizeError && <p className="error" role="status">{sizeError}</p>}
      <div className="sheet-buttons">
        <button type="button" className="secondary" disabled={saving} onClick={() => { remember(conflict); setDraft(conflict.text); setConflict(null); setFailed('') }}>Use the newer version</button>
        <button type="button" className="secondary danger-text" disabled={saving || tooLong} onClick={() => void saveDraft(conflict)}>Keep mine</button>
      </div>
    </div>
    : saveError ?? (
      !tooLong && error ? <p className="error" role="alert">{error} <button type="button" className="link-button" onClick={() => setError('')}>Dismiss</button></p>
      : <p className={`backlog-status${tooLong ? ' error' : ''}${saved ? '' : ' loading'}`} role="status">{status}{!plain && saved && !inText && !overlay && <> · <button type="button" className="link-button" onClick={clearFilters}>Clear filters</button></>}</p>
    )}
    {conflict && saveError}
  </>

  return <div className={['backlog', page && 'page', detailOpen && 'with-detail'].filter(Boolean).join(' ')} onKeyDown={page ? pageKeys : undefined}>
    {nav}
    <div className="backlog-main" inert={overlay}>
    <div className="backlog-top">
      {inText
        ? <p className="backlog-mode">Editing as text. Items are Markdown lines like <code>- [ ] Item</code>.</p>
        : <form className="backlog-add" onSubmit={add}>
            <VoiceField label="new backlog item" onBusyChange={setItemVoice} value={item} setValue={setItem} fieldRef={addBox} field={{ 'aria-label': 'New backlog item', className: 'backlog-input', type: 'text', disabled: locked, placeholder: 'Add an item', enterKeyHint: 'done' }} />
            <button type="submit" className="secondary" disabled={locked || itemVoice || !item.trim()}>Add</button>
          </form>}
      <button ref={modeButton} type="button" className="icon-button" aria-pressed={inText} disabled={!saved || itemVoice || textVoice || (!inText && changes.length > 0)} aria-label={inText ? 'Show checklist' : 'Edit as text'} title={inText ? 'Show checklist' : 'Edit as text'}
        onClick={() => { if (inText) void leaveText(); else { setUndo(null); setDraft(shown) } }}>{inText ? <ListChecks size={17} /> : <FileText size={16} />}</button>
    </div>
    {tools}
    {inText
      ? <VoiceField label="backlog text" onBusyChange={setTextVoice} value={draft} setValue={setDraft} multiline fieldRef={textBox} field={{ 'aria-label': 'Backlog text', className: 'backlog-text', readOnly: !!conflict, spellCheck: true }} />
      : <div className="backlog-list" ref={list} aria-busy={!saved && !error && !waiting.length}>
          {waiting.length > 0 && <ul aria-label="Backlog items saved on this device">{waiting.map(entry => <li className="backlog-row backlog-waiting" key={entry.op}>
            <div className="backlog-text-line">{entry.label}</div>
            <OutboxFeedback entry={entry} />
          </li>)}</ul>}
          {!saved && !error && <BacklogBones />}
          {saved && !rows.length && !waiting.length && <div className="backlog-empty"><ClipboardList size={26} aria-hidden="true" /><p><strong>Nothing here yet</strong></p><p>Add what you want to remember. Agents add follow-ups they find, and fill in items you point them to.</p></div>}
          {saved && plain && !!rows.length && !openItems.length && <p className="backlog-clear"><Check size={16} aria-hidden="true" />All done.</p>}
          {saved && !plain && !shownCount && <div className="backlog-empty" role="status"><Search size={24} aria-hidden="true" /><p><strong>Nothing matches</strong></p>
            <p>{view.query.trim() ? <>No {view.status === 'all' ? '' : `${STATUS_LABELS[view.status].toLowerCase()} `}item has “{view.query.trim()}”.</> : 'No item fits these filters.'}{doneList.length > 0 && ` ${doneList.length} done below.`}</p>
            <button type="button" className="secondary" onClick={clearFilters}>Clear filters</button></div>}
          {plain && groups.map(group => <section key={group.heading?.id ?? 'inbox'} className="backlog-group">
            {(group.heading || hasHeadings) && <h3 className="backlog-heading"><span className="backlog-heading-name">{group.heading ? <Hash size={12} aria-hidden="true" /> : <Inbox size={12} aria-hidden="true" />}{group.heading?.text ?? 'Inbox'}</span><span className="backlog-count">{group.rows.filter(row => row.kind === 'item').length}</span></h3>}
            <ul>{group.rows.map(row => showRow(row as Item | Note))}</ul>
          </section>)}
          {!plain && filtered.map(group => <section key={group.key} className="backlog-group">
            {narrowed && <h3 className="backlog-heading"><span className="backlog-heading-name">{group.name ? <Hash size={12} aria-hidden="true" /> : <Inbox size={12} aria-hidden="true" />}{projectLabel(group.name)}</span><span className="backlog-count">{group.items.length}</span></h3>}
            <ul>{group.items.map(showRow)}</ul>
          </section>)}
          {doneList.length > 0 && <div className="backlog-done">
            <div className="backlog-done-bar">
              <button type="button" className="backlog-done-toggle" aria-expanded={showDone} onClick={() => setShowDone(!showDone)}><ChevronRight size={15} className={showDone ? 'open' : ''} aria-hidden="true" />Done · {doneList.length}</button>
              {showDone && plain && <button type="button" className="link-button backlog-clear-done" disabled={locked} onClick={clearDone}>Clear done</button>}
            </div>
            {showDone && <ul>{doneList.map(showRow)}</ul>}
          </div>}
        </div>}
    {!overlay && feedback}
    </div>
    {detailItem !== undefined && <ItemDetail key={selected} item={detailItem} project={detailItem ? projectGroups(rows).find(group => group.items.some(row => row.id === detailItem.id))?.name ?? '' : ''}
      actions={actions} links={links} locked={locked} typed={typedRow} onClose={closeDetail} overlay={overlay} headingRef={detailHeading}
      onAdd={text => change(addItem(text))} feedback={overlay ? feedback : undefined}
      sending={detailItem && sendFor === detailItem.id && !detailItem.done && !detailItem.waiting?.length ? sendPanel(detailItem) : undefined} />}
  </div>
}

/** The sheet the sidebar opens. Closing asks first only when text would be lost. */
// The sheet's size, kept per browser. A phone sheet sits on the bottom edge, so only its height changes. A wider screen
// centres the sheet, so a drag of the corner grows it on both sides: twice the pointer's move keeps the corner under it.
const SIZE_KEY = 'tether.backlogSize'
const WIDE = '(min-width: 600px)'
interface SheetSize { width?: number; height?: number; phoneHeight?: number }
const clamp = (value: number, low: number, high: number) => Math.round(Math.max(low, Math.min(value, Math.max(low, high))))
function readSize(): SheetSize {
  try {
    const saved = JSON.parse(localStorage.getItem(SIZE_KEY) || '{}') as Record<string, unknown>
    const size: SheetSize = {}
    for (const key of ['width', 'height', 'phoneHeight'] as const) if (typeof saved[key] === 'number' && saved[key] > 0) size[key] = saved[key]
    return size
  } catch { return {} }
}
function useSheetSize() {
  const [size, setSize] = useState(readSize)
  const [wide, setWide] = useState(() => window.matchMedia(WIDE).matches)
  useEffect(() => {
    const query = window.matchMedia(WIDE), changed = () => setWide(query.matches)
    query.addEventListener('change', changed)
    return () => query.removeEventListener('change', changed)
  }, [])
  const save = (next: SheetSize) => { setSize(next); try { localStorage.setItem(SIZE_KEY, JSON.stringify(next)) } catch { /* private window: the size lasts until reload */ } }
  const px = (value?: number) => value ? `${value}px` : undefined
  const style = (wide ? { '--backlog-w': px(size.width), '--backlog-h': px(size.height) } : { '--backlog-h': px(size.phoneHeight) }) as unknown as CSSProperties
  return { size, wide, style, save }
}

/** A grabber on the phone's top edge, or a grip in the wide sheet's corner. Arrow keys resize too; a double click resets. */
function SheetResize({ sheet, sizing, resized }: { sheet: RefObject<HTMLDialogElement | null>; sizing: ReturnType<typeof useSheetSize>; resized: RefObject<number> }) {
  const { size, wide, save } = sizing
  const limits = () => ({ width: [360, window.innerWidth - 32], height: [wide ? 320 : 240, window.innerHeight - (wide ? 32 : 24)] }) as const
  const fit = (width: number, height: number): SheetSize => {
    const { width: w, height: h } = limits()
    return wide ? { ...size, width: clamp(width, w[0], w[1]), height: clamp(height, h[0], h[1]) } : { ...size, phoneHeight: clamp(height, h[0], h[1]) }
  }
  const begin = (event: ReactPointerEvent<HTMLButtonElement>) => {
    const box = sheet.current?.getBoundingClientRect()
    if (!box || event.button !== 0) return
    event.preventDefault()
    const handle = event.currentTarget, from = { x: event.clientX, y: event.clientY, width: box.width, height: box.height }
    handle.setPointerCapture(event.pointerId)
    let last = size, frame = 0
    const paint = () => {
      frame = 0
      if (!sheet.current) return
      if (wide) sheet.current.style.maxWidth = `${last.width ?? box.width}px`
      sheet.current.style.height = `${(wide ? last.height : last.phoneHeight) ?? box.height}px`
    }
    const move = (moved: PointerEvent) => {
      const dx = moved.clientX - from.x, dy = moved.clientY - from.y
      last = wide ? fit(from.width + 2 * dx, from.height + 2 * dy) : fit(from.width, from.height - dy)
      if (!frame) frame = requestAnimationFrame(paint)
    }
    const end = () => {
      cancelAnimationFrame(frame)
      save(last)
      sheet.current?.style.removeProperty('max-width')
      sheet.current?.style.removeProperty('height')
      resized.current = Date.now()
      handle.removeEventListener('pointermove', move); handle.removeEventListener('pointerup', end); handle.removeEventListener('pointercancel', end)
    }
    handle.addEventListener('pointermove', move); handle.addEventListener('pointerup', end); handle.addEventListener('pointercancel', end)
  }
  const key = (event: KeyboardEvent<HTMLButtonElement>) => {
    const box = sheet.current?.getBoundingClientRect()
    const step = { ArrowUp: [0, wide ? -24 : 24], ArrowDown: [0, wide ? 24 : -24], ArrowLeft: [-24, 0], ArrowRight: [24, 0] }[event.key]
    if (!box || !step || (!wide && step[0])) return
    event.preventDefault()
    save(fit(box.width + step[0], box.height + step[1]))
  }
  const reset = () => save(wide ? { phoneHeight: size.phoneHeight } : { width: size.width, height: size.height })
  // A drag down from the phone's grabber must not reach the sheet's swipe-to-close.
  const stop = (event: React.TouchEvent) => event.stopPropagation()
  return <button type="button" className={wide ? 'backlog-resize corner' : 'backlog-resize top'} aria-label="Resize the backlog"
    title={wide ? 'Drag to resize. Double-click to reset.' : 'Drag to resize'} onPointerDown={begin} onKeyDown={key} onDoubleClick={reset} onTouchStart={stop} onTouchEnd={stop}>
    {wide && <svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><path d="M11 4 4 11M11 8 8 11" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" /></svg>}
  </button>
}

/** The backlog as a sheet, or as a full page with a side list of views and projects. Closing asks first only when text would be lost. */
export function BacklogSheet({ project, api, onClose, panes, onOpenPane, page = false, query = '', onResize, onHold }: {
  api: Api; onClose: () => void; panes?: Pane[]; onOpenPane?: (pane: Pane) => void
  /** The window's project, by name. */ project?: string
  page?: boolean; query?: string; onResize?: () => void; onHold?: BacklogHold
}) {
  const tabIds = useId()
  const [sheetTab, setSheetTab] = useState<'backlog' | 'notes'>('backlog')
  const [lastQuery, setLastQuery] = useState(query)
  if (query && query !== lastQuery) { setLastQuery(query); setSheetTab('backlog') }
  const [backlogCount, setBacklogCount] = useState<number | null>(null)
  const [notesCount, setNotesCount] = useState<number | null>(null)
  const notesDirty = useRef(false)
  const setNotesDirty = useCallback((dirty: boolean) => { notesDirty.current = dirty }, [])
  const tabStrip = useRef<HTMLDivElement>(null)
  const guard: BacklogGuard = useRef(leave => leave())
  // What waits for "Leave anyway": closing. The switch between the sheet and the page keeps this component, so nothing is lost.
  const [asking, setAsking] = useState<null | (() => void)>(null)
  const leave = useCallback(() => {
    // Removing a focused input skips focusout. React's selection handler then
    // retains the entire closed list until another text field gets focus.
    const field = document.activeElement
    if ((field instanceof HTMLInputElement || field instanceof HTMLTextAreaElement) && field.closest('.backlog-sheet')) field.blur()
    onClose()
  }, [onClose])
  const close = useCallback(() => {
    if (notesDirty.current) { setAsking(() => leave); return }
    guard.current(leave, () => setAsking(() => leave))
  }, [leave])
  const modal = useModal(true, close, undefined, { view: page ? 'backlog:page' : 'backlog:sheet' })
  useEffect(() => {
    // Repeated Escape can make the native cancel event non-cancelable. Route the key through Close first.
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing || !modal.ref.current?.open) return
      if ([...document.querySelectorAll('dialog[open]')].pop() !== modal.ref.current) return
      event.preventDefault()
      event.stopPropagation()
      close()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [close, modal.ref])
  const sizing = useSheetSize()
  const resized = useRef(0)
  // A resize that ends outside the sheet sends its click to the backdrop. That click must not close the sheet.
  const onClick = (event: React.MouseEvent<HTMLDialogElement>) => { if (page || Date.now() - resized.current > 300) modal.onClick(event) }
  return <dialog {...modal} onClick={onClick} style={page ? undefined : sizing.style} className={`sheet settings-sheet backlog-sheet${page ? ' backlog-page' : ''}`} aria-labelledby="backlog-title">
    {!page && <SheetResize sheet={modal.ref} sizing={sizing} resized={resized} />}
    <div className="sheet-heading">
      <h2 id="backlog-title">{sheetTab === 'notes' ? 'Notes' : 'Backlog'}</h2>
      <span className="backlog-heading-buttons">
        {onResize && <button type="button" className="icon-button" aria-label={page ? 'Show as a sheet' : 'Open full page'} title={page ? 'Show as a sheet (⌥B)' : 'Open full page (⌥⇧B)'} onClick={onResize}>{page ? <Minimize2 size={17} /> : <Maximize2 size={17} />}</button>}
        <button type="button" className="icon-button" aria-label="Close" onClick={close}><X /></button>
      </span>
    </div>
    <div className="agent-tabs backlog-sheet-tabs" role="tablist" aria-label="Backlog and personal notes" ref={tabStrip} onKeyDown={event => {
      if (event.key !== 'ArrowRight' && event.key !== 'ArrowLeft') return
      event.preventDefault()
      const next = sheetTab === 'backlog' ? 'notes' : 'backlog'
      setSheetTab(next)
      tabStrip.current?.querySelector<HTMLButtonElement>(`[data-tab="${next}"]`)?.focus()
    }}>
      {([['backlog', 'Backlog', ClipboardList, backlogCount], ['notes', 'Notes', StickyNote, notesCount]] as const).map(([key, label, Icon, count]) => (
        <button key={key} type="button" role="tab" data-tab={key} id={`${tabIds}-tab-${key}`}
          aria-selected={sheetTab === key} aria-controls={`${tabIds}-panel-${key}`} tabIndex={sheetTab === key ? 0 : -1}
          onClick={() => setSheetTab(key)}>
          <Icon size={14} aria-hidden="true" />
          <span>{label}</span>
          {count !== null && <span className="agent-tab-count">{count}</span>}
        </button>
      ))}
    </div>
    <div role="tabpanel" id={`${tabIds}-panel-backlog`} aria-labelledby={`${tabIds}-tab-backlog`} hidden={sheetTab !== 'backlog'} className="backlog-tab-panel">
      <Backlog api={api} guard={guard} active={sheetTab === 'backlog'} panes={panes} layout={page ? 'page' : 'sheet'} initialProject={project} initialQuery={query} onHold={onHold} onCountChange={setBacklogCount} onOpenPane={onOpenPane && (pane => { guard.current(leave); onOpenPane(pane) })} />
    </div>
    <div role="tabpanel" id={`${tabIds}-panel-notes`} aria-labelledby={`${tabIds}-tab-notes`} hidden={sheetTab !== 'notes'} className="backlog-tab-panel">
      <PersonalNotes api={api} active={sheetTab === 'notes'} panes={panes} onCountChange={setNotesCount} onDirtyChange={setNotesDirty}
        onOpenPane={onOpenPane && (pane => {
          const open = () => { leave(); onOpenPane(pane) }
          if (notesDirty.current) { setAsking(() => open); return }
          guard.current(open, () => setAsking(() => open))
        })} />
    </div>
    {asking && <div className="confirm-box backlog-leave" role="alertdialog" aria-labelledby="backlog-leave">
      <p id="backlog-leave"><strong>Some text is not saved.</strong> Leave and lose it?</p>
      <div className="sheet-buttons">
        <button type="button" className="secondary" autoFocus onClick={() => setAsking(null)}>Keep editing</button>
        <button type="button" className="secondary danger-text" onClick={asking}>Leave anyway</button>
      </div>
    </div>}
  </dialog>
}
