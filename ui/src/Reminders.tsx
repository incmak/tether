import { useEffect, useEffectEvent, useId, useMemo, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { AlarmClock, BellRing, Check, ChevronDown, ChevronRight, ClipboardList, Clock, Pencil, Plus, Repeat as RepeatIcon, RotateCcw, SquareTerminal, Trash2, Undo2, X } from 'lucide-react'
import type { Api } from './api'
import { CLOCK_CHANGED, errorText, noResponse, serverNow } from './api'
import type { Pane } from './api'
import { useModal } from './hooks'
import { Bone } from './Skeleton'
import { SelectMenu } from './SelectMenu'
import { chatTitle } from './Sidebar'
import { sourceOfCreator, tabOfSource } from './backlogItems'
import { agentTabs, startTab } from './backlogSend'
import { act, choiceLabel, choiceOf, choiceValid, deviceWallTime, fullLabel, groupReminders, INTERVAL_MAX, NO_REPEAT, parseWhen, quickPicks, reminderZoneLabel, repeatBody, repeatLabel, repeatOptions, sameChoice, snoozePicks, TEXT_LIMIT, unitName, whenLabel } from './reminders'
import type { Listing, Pick, Reminder, RepeatChoice, RepeatPick, RepeatRule, RepeatUnit, ResolvedTime, Schedule, useReminders, WallOffset } from './reminders'
import { TodosPanel } from './Todos'
import { useTasks } from './tasks'
import { useTetherZone } from './zone'
import { OutboxFeedback } from './OutboxFeedback'
import { capturePickClick, isClockRefusal, useOutbox, useOutboxNotice } from './outbox'
import type { PickClick } from './outbox'
import './Reminders.css'

type Polled = ReturnType<typeof useReminders>
const UNDO_MS = 8000
const nowSeconds = () => serverNow() / 1000
const WHO: Record<string, string> = { you: '', codex: 'Codex', claude: 'Claude', antigravity: 'Antigravity' }
const byLabel = (by: string) => by === 'you' ? '' : `Set by ${WHO[by.split(/[: ]/)[0]] || by}`
const folderName = (dir: string) => dir.replace(/\/+$/, '').split('/').pop() || dir

/** The reminder as a tab sees it: its ID, text, time and who set it, so the agent can act on it and mark it done. */
function reminderContext(item: Reminder, full = false) {
  const head = `Tether reminder ${item.id} (${fullLabel(item.due, item.due_local)}): ${item.text}`
  if (!full) return head
  const who = item.by === 'you' ? 'you, in Reminders' : item.by
  const facts = [`Set by: ${who}`, item.link?.item && `Backlog item: ${item.link.item}`, item.link?.project && `Project: ${item.link.project}`]
  return [head, ...facts.filter(Boolean).map(fact => `- ${fact}`), '',
    `This tab is for this reminder. When it is finished, mark ${item.id} done in Tether (Reminders, or the reminder command \`done ${item.id}\`).`].join('\n')
}

/** The tab a reminder belongs to: the tab it links, else the tab whose agent set it. A stored thread follows its
 * conversation (it can move tabs); when no tab shows it any more, the tab is gone rather than the pane's new chat. */
function reminderTab(item: Reminder, panes: Pane[]): { pane?: Pane; known: boolean; linked: boolean } {
  const link = item.link
  if (link?.pane) return { pane: link.thread ? panes.find(entry => entry.thread === link.thread) : panes.find(entry => entry.id === link.pane), known: true, linked: true }
  const creator = sourceOfCreator(item.by)
  return { pane: creator && tabOfSource(creator, panes), known: !!creator, linked: false }
}

/** Start a new tab for a reminder, beside a chosen chat and in its folder. */
/** A notification's link (focus is its tap number): bring the row into view and move focus to it. */
function useFocusRow(focus: number | undefined) {
  const ref = useRef<HTMLLIElement>(null)
  useEffect(() => {
    if (!focus || !ref.current) return
    ref.current.scrollIntoView({ block: 'center' })
    ref.current.focus({ preventScroll: true })
  }, [focus])
  return ref
}

function StartPanel({ item, api, panes, onStarted, onClose }: { item: Reminder; api: Api; panes: Pane[]; onStarted: (pane: string, note: string) => void; onClose: () => void }) {
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const tabs = agentTabs(panes)
  const start = async (beside: Pane) => {
    setBusy(beside.id); setError('')
    try {
      const made = await startTab(api, beside, reminderContext(item, true))
      // Link the new tab, so the next tap on this reminder (or its notification) opens it. Keep the item and project links.
      const link = { pane: made.pane, item: item.link?.item, project: item.link?.project }
      // The tab runs either way; say so when the reminder could not link to it yet.
      const note = await act(api, 'edit', { id: item.id, link }, item.text)
        .then(result => result.queued ? ` ${item.id} links to it when the server answers.` : '')
        .catch(failure => ` ${item.id} is not linked to it: ${errorText(failure)}`)
      onStarted(made.pane, `Started ${made.name} for ${item.id}.${note}`)
    } catch (failure) { setError(errorText(failure)); setBusy('') }
  }
  return <div className="reminder-start" role="group" aria-label={`Start a tab for ${item.id}`} onKeyDown={event => { if (event.key === 'Escape') { event.stopPropagation(); onClose() } }}>
    <div className="reminder-start-head"><span>New tab beside</span><button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X size={14} /></button></div>
    {!tabs.length ? <p className="reminder-start-empty">No Claude or Codex tab is open. A new tab starts beside one: open one, then come back.</p>
      : <ul>{tabs.map(pane => <li key={pane.id}>
          <span className="reminder-start-name"><strong>{chatTitle(pane)}</strong><span>{pane.agent} · {folderName(pane.dir)}</span></span>
          <button type="button" className="secondary" disabled={!!busy} autoFocus={pane === tabs[0]} onClick={() => void start(pane)}
            aria-label={`New ${pane.agent} tab in ${folderName(pane.dir)}, beside ${chatTitle(pane)}`}>
            <Plus size={14} aria-hidden="true" />{busy === pane.id ? 'Starting…' : 'New tab'}</button>
        </li>)}</ul>}
    {error && <p className="error" role="alert">{error}</p>}
  </div>
}

/** Keep the steady click time and a fallback estimate until the text changes. */
export interface When { text: string; picked?: { steady: number; at: number; click?: PickClick } }
const EMPTY: When = { text: '' }

function pickedAt(picked: NonNullable<When['picked']>, now = nowSeconds()) {
  return Number.isFinite(picked.steady) ? now - (performance.now() - picked.steady) / 1000 : picked.at
}

function pickedSchedule(when: When, zone: string, reference?: WallOffset | null, now?: number): Schedule | null {
  if (when.picked === undefined) return null
  const at = pickedAt(when.picked, now)
  return quickPicks(at, zone, reference).find(pick => pick.typed === when.text)?.schedule
    ?? parseWhen(when.text, at, zone, reference)
}

function useSchedule(api: Api, when: When, now: number, onClock: (now: number) => void, zone: string, reference?: WallOffset | null) {
  const request = useMemo(() => pickedSchedule(when, zone, reference) ?? parseWhen(when.text, now, zone, reference),
    [when, now, zone, reference])
  const elapsed = request && 'due' in request ? request : null
  const wallTime = request && 'when' in request ? request : null
  const wall = wallTime?.when, wallZone = wallTime?.zone
  const resolveZone = wallZone ?? zone
  const [attempt, setAttempt] = useState(0)
  const key = elapsed ? `elapsed ${zone} ${Math.floor(elapsed.due / 60)} ${attempt}`
    : wallTime ? `${wallZone} ${wall} ${attempt}` : null
  const [preview, setPreview] = useState<{ key: string; input: When; elapsedZone?: string; time?: ResolvedTime; error?: string; unavailable?: boolean }>()
  const elapsedDue = useEffectEvent(() => elapsed?.due)
  useEffect(() => {
    if (key === null || !resolveZone) return
    const due = elapsedDue()
    const controller = new AbortController()
    const timer = window.setTimeout(async () => {
      try {
        const time = await api<ResolvedTime>('reminders/resolve', {
          when: due === undefined ? wall : new Date(due * 1000).toISOString(), zone: resolveZone,
        }, controller.signal)
        if (controller.signal.aborted) return
        if (due === undefined) {
          if (!Number.isFinite(time?.due)) throw new Error('Tether did not return a time.')
          onClock(nowSeconds())
          setPreview({ key, input: when, time })
        } else {
          const local = time?.due_local
          if (local?.zone !== resolveZone || !Number.isFinite(local.offset)) throw new Error('Tether did not return an offset.')
          setPreview({ key, input: when, elapsedZone: resolveZone, time: { due, due_local: local } })
        }
      } catch (error) {
        if (controller.signal.aborted) return
        setPreview(due === undefined ? { key, input: when, error: errorText(error), unavailable: noResponse(error) }
          : { key, input: when, elapsedZone: resolveZone, unavailable: true })
      }
    }, 250)
    return () => { window.clearTimeout(timer); controller.abort() }
  }, [api, key, wall, resolveZone, when, onClock])
  const resolved = preview?.key === key && preview.input === when ? preview : undefined
  const elapsedPreview = elapsed && preview?.elapsedZone === zone && preview.input === when ? preview : undefined
  const offline = (elapsed ? elapsedPreview : resolved)?.unavailable === true
  const dated = wall?.includes('T')
  const estimate = offline && dated && wallTime ? deviceWallTime(wallTime) : null
  const time: ResolvedTime | undefined = elapsed
    ? { due: elapsed.due, due_local: elapsedPreview?.time?.due_local } : estimate ?? resolved?.time
  const previewTime = elapsedPreview?.time ?? time
  const nextClockTime = wall && !dated ? resolved?.time?.due : undefined
  useEffect(() => {
    if (nextClockTime === undefined) return
    const remaining = (nextClockTime - nowSeconds()) * 1000
    const timer = window.setTimeout(() => setAttempt(value => value + 1), remaining > 0 ? remaining + 50 : 15000)
    return () => window.clearTimeout(timer)
  }, [nextClockTime])
  // A bare clock time means "next". Keep the occurrence the user saw in the preview if the clock advances before Save.
  const body = nextClockTime !== undefined && wallZone
    ? { when: new Date(nextClockTime * 1000).toISOString(), zone: wallZone }
    : request
  // Keep the device instant from this render. Elapsed times need the clock estimate at submit.
  const save = (submittedAt: number) => estimate ?? (body && 'due' in body ? parseWhen(when.text, submittedAt, zone, reference) ?? body : body)
  return { time, previewTime, save, wallTime, invalid: !!when.text.trim() && request === null,
    pending: wallTime !== null && resolved === undefined, unavailable: wallTime !== null && offline && !dated,
    checkingOffset: elapsed !== null && elapsedPreview === undefined,
    offline, estimateZone: elapsed ? zone : estimate?.zone,
    error: resolved?.error, retry: () => setAttempt(value => value + 1) }
}

/** The "When" field: typed text, its parsed time below it, and quick picks that fill it. */
function WhenField({ id, when, onChange, schedule, now, label, picks, disabled = false }: {
  id: string; when: When; onChange: (when: When) => void; schedule: ReturnType<typeof useSchedule>; now: number; label: string; picks?: Pick[]; disabled?: boolean
}) {
  const value = when.text
  const { time, previewTime, invalid, pending, checkingOffset, offline, estimateZone, error, retry } = schedule
  const input = useRef<HTMLInputElement>(null)
  const hint = `${id}-hint`
  const message = invalid ? 'Not a time. Try "tomorrow 10:00" or "in 2 h".'
    : time && time.due <= now ? 'That time has passed.'
    : offline ? `${time ? `${fullLabel(time.due, null, estimateZone)}. ` : ''}Tether checks this time when the server answers.`
    : error ?? (pending || checkingOffset ? 'Checking time…' : !previewTime ? 'Type a time, or pick one.'
      : fullLabel(previewTime.due, previewTime.due_local, previewTime.due_local?.zone))
  return <div className="reminder-when">
    <label htmlFor={id}>When <span className="reminder-zone">({label})</span></label>
    <input id={id} ref={input} type="text" value={value} disabled={disabled} autoComplete="off" enterKeyHint="done" placeholder="tomorrow 10:00, in 2 h, fri 18:00"
      aria-describedby={hint} aria-invalid={invalid} onChange={event => onChange({ text: event.target.value })} />
    <p id={hint} className={invalid || error ? 'reminder-parsed bad' : 'reminder-parsed'} aria-live="polite">{message}</p>
    {error && <button type="button" className="secondary sm" disabled={disabled} onClick={() => { retry(); input.current?.focus() }}>Retry time check</button>}
    {picks && <div className="reminder-picks" role="group" aria-label="Quick times">
      {picks.map(pick => <button key={pick.label} type="button" className="secondary sm reminder-pick" disabled={disabled}
        aria-pressed={when.picked !== undefined && value === pick.typed} onClick={() => {
          const steady = performance.now()
          const click = 'due' in pick.schedule ? capturePickClick(steady) : undefined
          onChange({ text: pick.typed, picked: { steady, at: nowSeconds(), click } })
        }}>{pick.label}</button>)}
    </div>}
  </div>
}

const UNITS: RepeatUnit[] = ['day', 'week', 'month', 'year']

/** Repeat: a menu of common rules; Custom adds "Every [N] [unit]" below it, with the rule in words.
 *  rule: the kept rule of an edit whose time stays, so a clamped copy (28 Feb of a 31st series) still names the 31st. */
function RepeatField({ id, value, at, local, rule, onChange, disabled = false }: {
  id: string; value: RepeatChoice; at: number | null; local?: WallOffset | null; rule?: RepeatRule | null; onChange: (value: RepeatChoice) => void; disabled?: boolean
}) {
  const custom = value.pick === 'custom'
  const valid = choiceValid(value)
  const hint = `${id}-every-hint`
  return <div className="reminder-repeat-field">
    <span className="reminder-field-label" id={`${id}-label`}>Repeat</span>
    <SelectMenu id={id} value={value.pick} label="Repeat" minWidth={240} disabled={disabled} className="sm-field reminder-repeat-select"
      icon={<RepeatIcon size={14} aria-hidden="true" />} options={repeatOptions(at, rule, value.pick, local)} onChange={next => onChange({ ...value, pick: next as RepeatPick })} />
    {custom && <div className="reminder-every" role="group" aria-labelledby={`${id}-every-label`}>
      <span id={`${id}-every-label`}>Every</span>
      <input id={`${id}-every`} type="number" inputMode="numeric" min={1} max={INTERVAL_MAX[value.unit]} step={1} disabled={disabled} aria-label="Repeat every"
        aria-describedby={hint} aria-invalid={!valid} value={Number.isNaN(value.interval) ? '' : value.interval}
        onChange={event => onChange({ ...value, interval: event.target.value === '' ? NaN : Number(event.target.value) })} />
      <SelectMenu id={`${id}-unit`} value={value.unit} label="Repeat unit" minWidth={140} disabled={disabled} className="sm-field reminder-unit-select"
        options={UNITS.map(unit => ({ value: unit, label: unitName(unit, Number.isNaN(value.interval) ? 2 : value.interval) }))}
        onChange={next => onChange({ ...value, unit: next as RepeatUnit })} />
    </div>}
    {custom && value.unit === 'month' && <label className="reminder-link-tab reminder-every-last">
      <input type="checkbox" checked={value.lastDay} disabled={disabled} aria-describedby={hint} onChange={event => onChange({ ...value, lastDay: event.target.checked })} />
      On the last day of the month
    </label>}
    {custom && <p id={hint} className={valid ? 'reminder-parsed reminder-every-hint' : 'reminder-parsed reminder-every-hint bad'} aria-live="polite">
      {!valid ? `Type a number from 1 to ${INTERVAL_MAX[value.unit]}.` : at === null ? 'Pick a time to start from.' : choiceLabel(value, at, rule, local)}
    </p>}
  </div>
}

function ReminderTime({ item, now, reference }: { item: Reminder; now: number; reference?: WallOffset | null }) {
  const label = fullLabel(item.due, item.due_local)
  return <time dateTime={new Date(item.due * 1000).toISOString()} title={label} aria-label={label}>
    {whenLabel(item.due, now, item.due_local, reference)}
  </time>
}

/** One reminder: text, time, links and actions. Editing swaps the row for a small form. */
function Row({ item, now, zone, zoneName, reference, panes, tabsReady, api, focus, onOpenPane, onOpenWith, onOpenNew, onOpenItem, onDelete, onError, onClock }: {
  item: Reminder; now: number; zone: string; zoneName: string; reference?: WallOffset | null
  panes: Pane[]; tabsReady: boolean; api: Api; focus?: number; onOpenPane?: (pane: Pane) => void; onOpenWith?: (pane: Pane, context: string) => void
  onOpenNew?: (pane: string, note: string) => void; onOpenItem?: (ref: string) => void
  onDelete: (item: Reminder) => void; onError: (text: string) => void; onClock: (now: number) => void
}) {
  const [editing, setEditing] = useState(false)
  const [starting, setStarting] = useState(false)
  const rowRef = useFocusRow(focus)
  const [text, setText] = useState(item.text)
  const [when, setWhen] = useState<When>(EMPTY)
  // null until the user picks: the picker then follows the latest polled rule, and Save leaves the rule alone.
  const [repeatDraft, setRepeatDraft] = useState<RepeatChoice | null>(null)
  const repeat = repeatDraft ?? choiceOf(item.repeat)
  const [busy, setBusy] = useState(false)
  const formId = useId()
  const schedule = useSchedule(api, editing ? when : EMPTY, now, onClock, zone, reference)
  const run = async (work: () => Promise<unknown>) => {
    setBusy(true)
    try { await work(); return true } catch (error) {
      if (isClockRefusal(error)) onClock(nowSeconds())
      onError(errorText(error))
      return false
    } finally { setBusy(false) }
  }
  const tab = reminderTab(item, panes)
  const pane = tab.pane
  const done = item.state === 'done'
  if (editing) {
    const typed = !!when.text.trim()
    const at = schedule.time?.due ?? null
    const changedTime = at !== null && at !== item.due
    const ready = !busy && !!text.trim() && (!typed || (at !== null ? at > now : schedule.unavailable)) && choiceValid(repeat)
    const save = async (event: FormEvent) => {
      event.preventDefault()
      if (!ready) return
      const submittedAt = nowSeconds()
      const timing = schedule.save(submittedAt)
      const due = timing && 'due' in timing ? timing.due : at
      if (due !== null && due <= submittedAt) { onClock(submittedAt); return }
      const body: Record<string, unknown> = { id: item.id, ...timing }
      if (text.trim() !== item.text) body.text = text.trim()
      if (repeatDraft !== null && !sameChoice(repeatDraft, choiceOf(item.repeat))) body.repeat = repeatBody(repeatDraft)
      if (Object.keys(body).length === 1 || await run(() => act(api, 'edit', body, text.trim()))) setEditing(false)
    }
    return <li className="reminder-row editing">
      <form onSubmit={save} aria-label={`Edit reminder: ${item.text}`}>
        <label htmlFor={`${formId}-text`}>Reminder</label>
        <textarea id={`${formId}-text`} rows={2} maxLength={TEXT_LIMIT} value={text} onChange={event => setText(event.target.value)} autoFocus />
        <WhenField id={`${formId}-when`} when={when} onChange={next => { onClock(nowSeconds()); setWhen(next) }} schedule={schedule} now={now} label={zoneName} />
        <p className="reminder-keep">{typed ? '' : `Leave When empty to keep ${whenLabel(item.due, now, item.due_local, reference)}.`}</p>
        {/* A kept due (blank or re-typed) can be a snoozed time; the server keeps the rule's own occurrence then. */}
        {/* A new time gives the rule a new day; a kept time keeps the rule's own day and month. */}
        <RepeatField id={`${formId}-repeat`} value={repeat} at={changedTime ? schedule.previewTime?.due ?? at : item.repeat?.anchor ?? item.due}
          local={changedTime ? schedule.time?.due_local : item.repeat && item.repeat.anchor !== item.due ? undefined : item.due_local}
          rule={changedTime ? null : item.repeat} onChange={setRepeatDraft} />
        {item.repeat && (repeat.pick !== 'never'
          ? <button type="button" className="link-button reminder-stop-repeat" onClick={() => setRepeatDraft(NO_REPEAT)}>Stop repeating</button>
          : <p className="reminder-keep">Repeating stops when you save.</p>)}
        <div className="sheet-buttons">
          <button type="button" className="secondary" onClick={() => { setEditing(false); setText(item.text); setWhen(EMPTY) }}>Cancel</button>
          <button type="submit" className="primary" disabled={!ready}>Save</button>
        </div>
      </form>
    </li>
  }
  const snoozes = snoozePicks(now, zone, reference)
  const snooze = (value: string) => {
    const pick = snoozePicks(nowSeconds(), zone, reference)[Number(value)]
    if (pick) void run(() => act(api, 'snooze', { id: item.id, occ: item.occ, ...pick.body }, item.text))
  }
  const who = byLabel(item.by)
  const label = repeatLabel(item.repeat, item)
  const openTab = pane && (onOpenWith ? () => onOpenWith(pane, reminderContext(item)) : onOpenPane && (() => onOpenPane(pane)))
  // Until the first tab list arrives, an open tab looks closed: show neither the closed label nor Start a tab.
  const canStart = tabsReady && !done && !pane && !!onOpenNew
  const closedKnown = tabsReady && tab.known
  return <li ref={rowRef} tabIndex={-1} className={`reminder-row ${item.state}${focus ? ' focused' : ''}`} aria-current={focus ? 'true' : undefined}>
    <div className="reminder-main">
      <div className="reminder-meta">
        <span className={`reminder-time-pill${item.state === 'due' ? ' due' : ''}`}>
          <Clock size={11} aria-hidden="true" />
          <ReminderTime item={item} now={now} reference={reference} />
        </span>
        {label && <span className="reminder-repeat" title={`Repeats: ${label}`}><RepeatIcon size={11} aria-hidden="true" /><span className="visually-hidden">Repeats: </span>{label}</span>}
        {item.state === 'due' && item.late && <span className="reminder-late">Sent late</span>}
        {item.snoozes > 0 && !done && <span className="reminder-chip">Snoozed {item.snoozes}×</span>}
        {who && <span className="reminder-who">{who}</span>}
        {item.source?.label && <span className="reminder-who">From {item.source.label}</span>}
      </div>
      <p className="reminder-text">{item.text}</p>
    </div>
    <div className="reminder-foot">
      <div className="reminder-links">
        {openTab
          ? <button type="button" className="reminder-link-chip open" onClick={openTab} title={onOpenWith ? 'Open this tab with the reminder in its message box' : undefined}>
            <SquareTerminal size={12} aria-hidden="true" /><span>{chatTitle(pane)}</span></button>
          : closedKnown && <span className="reminder-link-closed" title={tab.linked ? 'No open tab shows this conversation' : 'The tab that set this reminder is closed'}>
            <SquareTerminal size={12} aria-hidden="true" /><span>{tab.linked ? 'Conversation closed' : 'Its tab is closed'}</span></span>}
        {canStart && <button type="button" className="reminder-link-chip start" aria-expanded={starting} onClick={() => setStarting(!starting)}>
          <Plus size={12} aria-hidden="true" /><span>Start a tab</span></button>}
        {item.link?.item && (onOpenItem
          ? <button type="button" className="reminder-link-chip" onClick={() => onOpenItem(item.link!.item!)}><ClipboardList size={12} aria-hidden="true" /><span>{item.link.item}</span></button>
          : <span className="reminder-link-chip">{item.link.item}</span>)}
        {item.link?.project && <span className="reminder-project">{item.link.project}</span>}
      </div>
      <div className="reminder-actions">
        {done
          ? <button type="button" className="icon-button" aria-label={`Reopen: ${item.text}`} title="Reopen" disabled={busy} onClick={() => void run(() => act(api, 'reopen', { id: item.id }, item.text))}><RotateCcw size={15} /></button>
          : <>
            <button type="button" className="icon-button reminder-done" aria-label={`Done: ${item.text}`} title="Done" disabled={busy} onClick={() => void run(() => act(api, 'done', { id: item.id, occ: item.occ }, item.text))}><Check size={16} /></button>
            <SelectMenu value="" label="Snooze" triggerLabel="" triggerTitle={item.text} className="icon-button reminder-snooze" minWidth={180} disabled={busy}
              icon={<AlarmClock size={15} aria-hidden="true" />} onChange={snooze}
              options={snoozes.map((pick, index) => ({ value: String(index), label: pick.label }))} />
            <button type="button" className="icon-button" aria-label={`Edit: ${item.text}`} title="Edit" disabled={busy} onClick={() => { setText(item.text); setWhen(EMPTY); setRepeatDraft(null); setEditing(true) }}><Pencil size={14} /></button>
          </>}
        <button type="button" className="icon-button" aria-label={`Delete: ${item.text}`} title="Delete" disabled={busy} onClick={() => onDelete(item)}><Trash2 size={14} /></button>
      </div>
    </div>
    {canStart && starting && <StartPanel item={item} api={api} panes={panes} onClose={() => setStarting(false)}
      onStarted={(id, note) => { setStarting(false); onOpenNew!(id, note) }} />}
  </li>
}

function Section<T extends Reminder>({ title, items, children, folded = false, note, reveal }: { title: string; items: T[]; children: (item: T) => React.ReactNode; folded?: boolean; note?: string; reveal?: number }) {
  const id = useId()
  const [open, setOpen] = useState(!folded)
  // A notification for a row in a folded section unfolds it, once for each tap.
  const [revealed, setRevealed] = useState<number | undefined>()
  if (reveal && reveal !== revealed) { setRevealed(reveal); setOpen(true) }
  if (!items.length) return null
  return <section className="reminder-section" aria-labelledby={id}>
    <h3 id={id}>{folded
      ? <button type="button" className="reminder-fold" aria-expanded={open} onClick={() => setOpen(!open)}><ChevronRight className="reminder-fold-icon" size={14} aria-hidden="true" />{title} <span className="reminder-count">{items.length}</span></button>
      : <>{title} <span className="reminder-count">{items.length}</span></>}</h3>
    {open && note && <p className="reminder-deleted-note">{note}</p>}
    {open && <ul>{items.map(children)}</ul>}
  </section>
}

/** Reminders: add one, and see what is due, upcoming and done in the Tether time zone. */
export function RemindersSheet({ api, polled, panes, tabsReady = true, current, focus, onOpenPane, onOpenWith, onOpenNew, onOpenItem, onClose }: {
  api: Api; polled: Polled; panes: Pane[]; tabsReady?: boolean; current?: Pane; focus?: { id: string; seq: number }
  onOpenPane?: (pane: Pane) => void; onOpenWith?: (pane: Pane, context: string) => void; onOpenNew?: (pane: string, note: string) => void
  onOpenItem?: (ref: string) => void; onClose: () => void
}) {
  const modal = useModal(true, onClose, undefined, { view: 'reminders' })
  const zone = useTetherZone()
  const { data, error, loading, refresh } = polled
  const [tab, setTab] = useState<'reminders' | 'todos'>('reminders')
  // A notification tap while the sheet shows Todos: switch to Reminders (once for each tap).
  const [shown, setShown] = useState(focus?.seq ?? 0)
  if (focus && focus.seq !== shown) { setShown(focus.seq); setTab('reminders') }
  const tasks = useTasks(api)
  // An older server or a bad body has no lists: the Reminders tab must still work.
  const todoCount = Array.isArray(tasks.data?.tasks) && Array.isArray(tasks.data?.sources)
    ? tasks.data.tasks.filter(task => tasks.data!.sources.some(source => source.id === task.source && source.enabled)).length : null
  const strip = useRef<HTMLDivElement>(null)
  const [now, setNow] = useState(nowSeconds)
  useEffect(() => {
    const tick = () => setNow(nowSeconds())
    const timer = setInterval(tick, 15000)
    // A corrected clock estimate moves quick picks, "has passed" checks and labels at once, not on the next tick.
    window.addEventListener(CLOCK_CHANGED, tick)
    return () => { clearInterval(timer); window.removeEventListener(CLOCK_CHANGED, tick) }
  }, [])
  const [text, setText] = useState('')
  const [when, setWhen] = useState<When>(EMPTY)
  const [repeat, setRepeat] = useState<RepeatChoice>(NO_REPEAT)
  const [linkTab, setLinkTab] = useState(false)
  const [composerOpen, setComposerOpen] = useState(false)
  const [saving, setSaving] = useState(false)
  const [savedCount, setSavedCount] = useState(0)
  const refocusAfterSave = useRef(false)
  const [problem, setProblem] = useState('')
  const [notice, setNotice] = useState('')
  useOutboxNotice('reminders', setNotice)
  const waiting = useOutbox('reminders')
  const waitingIds = new Set(waiting.map(entry => entry.body.id))
  const [undo, setUndo] = useState<null | { label: string; back: () => Promise<unknown> }>(null)
  const textRef = useRef<HTMLTextAreaElement>(null)
  const ids = useId()
  useEffect(() => {
    if (!saving && refocusAfterSave.current) {
      refocusAfterSave.current = false
      textRef.current?.focus()
    }
  }, [saving, savedCount])
  useEffect(() => {
    if (!undo) return
    const timer = window.setTimeout(() => setUndo(null), UNDO_MS)
    return () => window.clearTimeout(timer)
  }, [undo])
  const groups = useMemo(() => groupReminders(data?.reminders ?? []), [data])
  const reference = data?.now_local
  const zoneName = reminderZoneLabel(zone, now, reference)
  const schedule = useSchedule(api, when, now, setNow, zone, reference)
  const at = schedule.time?.due ?? null
  const picked = when.picked
  const ready = !!text.trim() && (at !== null ? at > now : schedule.unavailable) && choiceValid(repeat)
  const add = async (event: FormEvent) => {
    event.preventDefault()
    if (!ready || saving) return
    const submittedAt = nowSeconds()
    const elapsedPick = picked?.click ? picked : undefined
    const shown = schedule.wallTime
    if (picked && shown) {
      const current = pickedSchedule(when, zone, reference, submittedAt)
      if (!current || !('when' in current) || current.when !== shown.when || current.zone !== shown.zone) {
        setNow(submittedAt)
        setWhen({ ...when })
        setProblem('')
        setNotice('The date changed after a clock update. Check it, then press Add again.')
        return
      }
    }
    const timing = elapsedPick ? { pick: when.text, picked_at: pickedAt(elapsedPick, submittedAt), zone } : schedule.save(submittedAt)
    const due = timing && 'due' in timing ? timing.due : at
    if (!elapsedPick && due !== null && due <= submittedAt) { setNow(submittedAt); return }
    setSaving(true); setProblem(''); setNotice('')
    try {
      const link = linkTab && current ? { pane: current.id, thread: current.thread || undefined } : undefined
      const result = await act(api, 'add', { text: text.trim(), ...timing, link, repeat: repeatBody(repeat) }, text.trim(), elapsedPick?.click)
      if (result.queued) setNotice('Saved on this device. Tether sends it when the server answers. It cannot remind you until then.')
      setText(''); setWhen(EMPTY); setRepeat(NO_REPEAT); setLinkTab(false)
      refocusAfterSave.current = true
      setSavedCount(count => count + 1)
    } catch (error) {
      if (isClockRefusal(error)) setNow(nowSeconds())
      setProblem(errorText(error))
    } finally { setSaving(false) }
  }
  const remove = async (item: Reminder) => {
    setProblem('')
    try {
      const result = await act(api, 'delete', { id: item.id }, item.text)
      if (!result.queued) setUndo({ label: 'Reminder deleted.', back: () => act(api, 'restore', { id: item.id }, item.text) })
    } catch (error) { setProblem(errorText(error)) }
  }
  const restore = async (item: Reminder) => {
    setProblem('')
    try { await act(api, 'restore', { id: item.id }, item.text) } catch (error) { setProblem(errorText(error)) }
  }
  const deleted = useMemo(() => [...(data?.deleted ?? [])].sort((a, b) => b.deleted_at - a.deleted_at), [data])
  // The reminder a notification named. Once the list loads, say so when it is gone or deleted (once for each tap).
  const focused = focus && tab === 'reminders' ? focus : undefined
  const [told, setTold] = useState(0)
  if (focused && data && told !== focused.seq) {
    setTold(focused.seq)
    if (deleted.some(item => item.id === focused.id)) setNotice(`Reminder ${focused.id} is deleted. Restore it from Recently deleted.`)
    else if (!data.reminders.some(item => item.id === focused.id)) setNotice(`Reminder ${focused.id} is gone. Tether keeps deleted reminders for 30 days.`)
  }
  // Done shows the newest 20; a linked older one joins them, so the link always reaches its row.
  const older = focused && !groups.done.some(item => item.id === focused.id) && data?.reminders.find(item => item.id === focused.id && item.state === 'done')
  const done = older ? [...groups.done, older] : groups.done
  const has = (items: Reminder[]) => focused && items.some(item => item.id === focused.id) ? focused.seq : undefined
  const row = (item: Reminder) => <Row key={item.id} item={item} now={now} zone={zone} zoneName={zoneName} reference={reference} panes={panes} tabsReady={tabsReady} api={api} onDelete={item => void remove(item)} onError={setProblem} onClock={setNow}
    focus={focused?.id === item.id ? focused.seq : undefined}
    onOpenPane={onOpenPane && (pane => { onClose(); onOpenPane(pane) })} onOpenItem={onOpenItem && (ref => { onClose(); onOpenItem(ref) })}
    onOpenWith={onOpenWith && ((pane, context) => { onClose(); onOpenWith(pane, context) })}
    onOpenNew={onOpenNew && ((id, note) => { onClose(); onOpenNew(id, note) })} />
  const list: Listing | undefined = data
  const activeCount = groups.due.length + groups.upcoming.length
  const showComposerBody = composerOpen || !!text.trim() || !!when.text.trim() || (list !== undefined && activeCount === 0)
  return <dialog {...modal} className="sheet settings-sheet reminders-sheet" aria-labelledby={`${ids}-title`}>
    <div className="sheet-heading">
      <div className="reminders-title-wrap">
        <h2 id={`${ids}-title`}>Reminders</h2>
        <span className="reminders-tz-pill" title={`Times are in ${zoneName}${zoneName === zone ? '' : ` (${zone})`}`}>{zoneName}</span>
      </div>
      <button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button>
    </div>
    <div className="agent-tabs reminders-tabs" role="tablist" aria-label="Reminders and todos" ref={strip} onKeyDown={event => {
      if (event.key !== 'ArrowRight' && event.key !== 'ArrowLeft') return
      event.preventDefault()
      const next = tab === 'reminders' ? 'todos' : 'reminders'
      setTab(next)
      strip.current?.querySelector<HTMLButtonElement>(`[data-tab="${next}"]`)?.focus()
    }}>
      {([['reminders', 'Reminders', activeCount], ['todos', 'Todos', todoCount]] as const).map(([key, label, count]) =>
        <button key={key} type="button" role="tab" data-tab={key} id={`${ids}-tab-${key}`} aria-selected={tab === key} aria-controls={`${ids}-panel`} tabIndex={tab === key ? 0 : -1} onClick={() => setTab(key)}>
          {label}{count !== null && <span className={`agent-tab-count${key === 'reminders' && groups.due.length > 0 ? ' attention' : ''}`}>{count}</span>}
        </button>)}
    </div>
    <div role="tabpanel" id={`${ids}-panel`} aria-labelledby={`${ids}-tab-${tab}`} tabIndex={0} className="reminders-panel">
    {tab === 'todos' ? <TodosPanel api={api} polled={tasks} onOpenItem={onOpenItem && (ref => { onClose(); onOpenItem(ref) })} /> : <>
    <form className={`reminder-add${showComposerBody ? ' expanded' : ' compact'}`} onSubmit={add} aria-label="New reminder">
      <div className="reminder-add-head">
        <label htmlFor={`${ids}-text`} className={showComposerBody ? '' : 'visually-hidden'}>Remind me to</label>
        {showComposerBody && activeCount > 0 && !text.trim() && !when.text.trim() && (
          <button type="button" className="reminder-collapse-btn" onClick={() => { setComposerOpen(false); setRepeat(NO_REPEAT); setLinkTab(false) }} aria-label="Collapse new reminder">
            <ChevronDown size={14} aria-hidden="true" />Hide
          </button>
        )}
      </div>
      <div className="reminder-input-wrap">
        <textarea id={`${ids}-text`} ref={textRef} rows={showComposerBody ? 2 : 1} maxLength={TEXT_LIMIT} value={text} disabled={saving}
          placeholder={showComposerBody ? 'Check the deploy' : 'Remind me to…'}
          onFocus={() => setComposerOpen(true)}
          onChange={event => { setText(event.target.value); if (!composerOpen) setComposerOpen(true) }}
          onKeyDown={event => { if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) void add(event) }} />
        {!showComposerBody && (
          <button type="button" className="secondary sm reminder-expand-btn" onClick={() => { setComposerOpen(true); textRef.current?.focus() }}>
            <Plus size={14} aria-hidden="true" />New
          </button>
        )}
      </div>
      {showComposerBody && <div className="reminder-add-body">
        <WhenField id={`${ids}-when`} when={when} disabled={saving} onChange={next => {
          setNow(nowSeconds())
          setWhen(next)
        }} schedule={schedule} now={now} label={zoneName} picks={quickPicks(now, zone, reference)} />
        <RepeatField id={`${ids}-repeat`} value={repeat} disabled={saving} at={schedule.previewTime?.due ?? null} local={schedule.time?.due_local} onChange={setRepeat} />
        {current && <label className="reminder-link-tab"><input type="checkbox" checked={linkTab} disabled={saving} onChange={event => setLinkTab(event.target.checked)} />
          <span>Link to this tab: {chatTitle(current)}</span></label>}
        <div className="reminder-submit-row">
          <button type="submit" className="primary reminder-submit" disabled={!ready || saving}><BellRing size={15} aria-hidden="true" />{saving ? 'Adding…' : 'Add reminder'}</button>
          <span className="reminder-tz-note">{zoneName}{zoneName === zone ? '' : ` · ${zone}`}</span>
        </div>
      </div>}
    </form>
    {problem && <p className="error reminder-error" role="alert">{problem}</p>}
    <p className="reminder-stale outbox-notice" role="status">{notice}</p>
    <div className="reminder-lists" aria-busy={loading && !list && !waiting.length}>
      {waiting.length > 0 && <ul className="reminder-waiting" aria-label="Reminders saved on this device">{waiting.map(entry => <li className="reminder-row" key={entry.op}>
        <div className="reminder-main">
          <p className="reminder-text">{entry.label}</p>
          <OutboxFeedback entry={entry} change={entry.path !== 'reminders/add'} />
        </div>
      </li>)}</ul>}
      {loading && !list && <ul className="reminder-skeleton" aria-label="Loading reminders">{[0, 1, 2].map(key => <li key={key}><Bone w="70%" h={14} /><Bone w="35%" h={12} /></li>)}</ul>}
      {error && !list && <div className="reminder-load-error" role="alert"><p>Cannot load reminders: {error}</p><button type="button" className="secondary" onClick={() => void refresh()}>Retry</button></div>}
      {error && list && <p className="reminder-stale" role="status">Not up to date: {error}</p>}
      {list && !list.reminders.length && !deleted.length && !waiting.length && <p className="reminder-empty">No reminders yet. Add one above, or ask an agent: “remind me tomorrow at 10 to check the deploy”.</p>}
      <Section title="Due" items={groups.due.filter(item => !waitingIds.has(item.id))}>{row}</Section>
      <Section title="Upcoming" items={groups.upcoming.filter(item => !waitingIds.has(item.id))}>{row}</Section>
      <Section title="Done" items={done.filter(item => !waitingIds.has(item.id))} folded reveal={has(done)}>{row}</Section>
      <Section title="Recently deleted" items={deleted.filter(item => !waitingIds.has(item.id))} folded reveal={has(deleted)} note="Kept for 30 days.">{item =>
        <DeletedRow key={item.id} item={item} now={now} reference={reference} focus={focused?.id === item.id ? focused.seq : undefined} onRestore={item => void restore(item)} />}</Section>
    </div>
    </>}
    </div>
    {undo && <div className="backlog-undo reminder-undo" role="status"><span>{undo.label} It stays in Recently deleted for 30 days.</span>
      <button type="button" className="link-button" onClick={() => { const back = undo.back; setUndo(null); back().catch(error => setProblem(errorText(error))) }}>Undo</button>
      <button type="button" className="icon-button" aria-label="Dismiss" onClick={() => setUndo(null)}><X size={14} /></button></div>}
  </dialog>
}

function DeletedRow({ item, now, reference, focus, onRestore }: { item: Reminder; now: number; reference?: WallOffset | null; focus?: number; onRestore: (item: Reminder) => void }) {
  const rowRef = useFocusRow(focus)
  return <li ref={rowRef} tabIndex={-1} className={`reminder-row deleted${focus ? ' focused' : ''}`} aria-current={focus ? 'true' : undefined}>
    <div className="reminder-deleted-inner">
      <div className="reminder-main">
        <p className="reminder-text">{item.text}</p>
        <p className="reminder-meta"><ReminderTime item={item} now={now} reference={reference} /></p>
      </div>
      <div className="reminder-actions"><button type="button" className="icon-button" aria-label={`Restore: ${item.text}`} title="Restore" onClick={() => onRestore(item)}><Undo2 size={15} /></button></div>
    </div>
  </li>
}

/** The sidebar's way in, under Backlog: how many reminders are due now. */
export function RemindersButton({ due, onOpen }: { due: number; onOpen: () => void }) {
  const entries = useOutbox('reminders')
  const waiting = entries.filter(entry => entry.state === 'pending').length
  const failed = entries.length - waiting
  const label = ['Reminders', due && `${due} due`, waiting && `${waiting} waiting`, failed && `${failed} not sent`].filter(Boolean).join(', ')
  return <button type="button" className="sidebar-backlog sidebar-reminders" aria-label={label} onClick={onOpen}>
    <BellRing size={16} aria-hidden="true" /><span>Reminders</span>
    {due > 0 && <span className="sidebar-backlog-new">{due} due</span>}
    {waiting > 0 && <span className="sidebar-backlog-count">+{waiting} waiting</span>}
    {failed > 0 && <span className="sidebar-backlog-count">{failed} not sent</span>}
  </button>
}

