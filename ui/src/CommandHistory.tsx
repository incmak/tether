import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { FolderOpen, Mic, RotateCw, Search, Trash2, X } from 'lucide-react'
import { ApiError, errorText } from './api'
import type { Api } from './api'
import { ASSISTANT } from './assistant'
import { useNow } from './attention'
import { useModal } from './hooks'
import { SelectMenu } from './SelectMenu'
import { SkeletonRows } from './Skeleton'
import { dayKey, fmtDate, fmtDateTime, fmtTime, sameDay, useTetherZone, useTetherZoneConfirmed, zonedTime, zoneParts } from './zone'
import { confirmation, exchanges, recordKey, rowRecords, type Exchange, type HistoryEntry } from './commandHistory'
import './ActivityLog.css'
import './CommandHistory.css'

// Settings › Command history (B515; server: command_history.py). What you said to the assistant and what it answered,
// newest first, with search and five ways to delete: one exchange, a date range, a project, a word, or all.
// The server keeps everything until you delete it and never stores audio. The list and its delete controls do not
// depend on Settings, so the Command center (B218) can mount this component as its history.
/** unreadable: stored lines that are not valid entries; only Everything deletes them. */
interface Facets { total: number; projects: { name: string; count: number }[]; oldest: number | null; newest: number | null; unreadable?: number }
interface HistoryPage { entries: HistoryEntry[]; next: string | null; facets?: Facets }
/** What a bulk delete removes. The body goes to `command-history/count` first and then to `command-history/delete`. */
type Scope = { from: string; to: string; zone: string } | { project: string } | { keyword: string } | { all: true }
type Mode = 'range' | 'project' | 'keyword' | 'all'

const ANY = ''
const CHANNEL: Record<HistoryEntry['channel'], string> = { conversation: 'Voice call', dictation: 'Dictation', typed: 'Typed' }
const plural = (count: number, one = 'entry', many = 'entries') => `${count.toLocaleString()} ${count === 1 ? one : many}`
const failed = (failure: unknown) => errorText(failure) || 'The server did not answer.'
// Deletes still waiting for the server, from any mount of the history, with the records they delete (recordKey; null:
// a bulk delete). Settings can close while one is pending; the next mount treats each one as its own when it settles
// (see the mount effect), so it never keeps showing an entry that such a delete removed.
type Tracked = { request: Promise<unknown>; records: string[] | null }
const pending = new Set<Tracked>()
function track<T>(request: Promise<T>, records: string[] | null): Promise<T> {
  const item = { request, records }
  pending.add(item)
  void request.then(() => pending.delete(item), () => pending.delete(item))
  return request
}
const UNFINISHED = 'The delete did not finish. The list shows what is left.'
const CONFLICT = 'That entry changed on the server, so nothing was deleted. Check it, then delete again.'
/** The server refused a delete because the entries changed since the count the person saw (409). */
const changed = (failure: unknown) => failure instanceof ApiError && failure.status === 409
/** The entries of a page; an older server or a proxy can answer without the list. */
const rows = (page: HistoryPage) => Array.isArray(page?.entries) ? page.entries.filter(entry => entry && typeof entry.id === 'string' && typeof entry.time === 'number') : []

function dayHeading(at: number, now: number, zone: string) {
  if (sameDay(at, now, zone)) return 'Today'
  const { year, month, date } = zoneParts(now, zone)
  if (sameDay(at, zonedTime(year, month, date - 1, 0, 0, zone), zone)) return 'Yesterday'
  return fmtDate(at, { weekday: 'short', day: 'numeric', month: 'short', year: zoneParts(at, zone).year === year ? undefined : 'numeric' })
}

function Row({ exchange, asking, busy, error, onAsk, onCancel, onDelete }: {
  exchange: Exchange; asking: boolean; busy: boolean; error: string
  onAsk: () => void; onCancel: () => void; onDelete: () => void
}) {
  const first = exchange.entries[0]
  const date = new Date(first.time)
  const cancel = useRef<HTMLButtonElement>(null)
  const ask = useRef<HTMLButtonElement>(null)
  // A row that mounts with its question open (its day group changed) leaves focus where it is.
  const wasAsking = useRef(asking)
  const row = useRef<HTMLLIElement>(null)
  // Focus follows the question: to Cancel when it opens, back to the delete button when it closes, unless focus has
  // moved on (to another row's question, say).
  useEffect(() => {
    const active = document.activeElement
    if (asking && !wasAsking.current) cancel.current?.focus()
    else if (!asking && wasAsking.current && (!active || active === document.body || row.current?.contains(active))) ask.current?.focus()
    wasAsking.current = asking
  }, [asking])
  const what = exchange.entries.length === 1 ? 'entry' : 'exchange'
  const outcome = exchange.entries.map(entry => entry.result).find(result => result?.status === 'refused' || result?.status === 'cancelled')
  const target = exchange.entries.map(entry => entry.route?.target || entry.route?.task).find(Boolean)
  const project = exchange.entries.map(entry => entry.project).find(Boolean)
  const labelId = useId()
  return <li ref={row} className="audit-row history-row" data-key={exchange.key} data-asking={asking || undefined}>
    <time className="audit-time" dateTime={date.toISOString()} title={fmtDateTime(date)}>{fmtTime(date, { hour: 'numeric', minute: '2-digit' })}</time>
    <div className="audit-text history-text" id={labelId}>
      {exchange.entries.map(entry => <p key={recordKey(entry)} className={entry.text ? 'history-said' : 'history-answer'}>
        <span className="history-who">{entry.text ? 'You' : entry.source === 'friday' || entry.channel === 'conversation' ? ASSISTANT : 'Answer'}</span>
        <span className="history-words">{entry.text || entry.answer || <i>No words</i>}</span>
      </p>)}
      <small className="audit-meta">
        <span>{first.channel === 'conversation' && <Mic size={12} aria-hidden="true" />}{CHANNEL[first.channel] ?? first.channel}</span>
        {project && <span><FolderOpen size={12} aria-hidden="true" />{project}</span>}
        {target && <span>To {target}</span>}
        {outcome && <span className="history-failed">{outcome.status === 'refused' ? 'Refused' : 'Cancelled'}{outcome.reason ? `: ${outcome.reason}` : ''}</span>}
      </small>
      {asking && <div className="history-ask" role="group" aria-label={`Delete this ${what}?`}>
        <span>Delete this {what} for good?</span>
        <button ref={cancel} type="button" className="secondary" disabled={busy} onClick={onCancel}>Cancel</button>
        <button type="button" className="danger" disabled={busy} onClick={onDelete}>{busy ? 'Deleting…' : 'Delete'}</button>
        {error && <p className="error" role="alert">Could not delete. {error}</p>}
      </div>}
    </div>
    {!asking && <button ref={ask} type="button" className="icon-button history-delete" aria-label={`Delete this ${what}`} aria-describedby={labelId} title={`Delete this ${what}`} onClick={onAsk}><Trash2 size={16} aria-hidden="true" /></button>}
  </li>
}

/** The bulk delete: choose what, see how many entries match, then delete. */
function DeleteDialog({ api, zone, zoneReady, facets, start, onClose, onDeleted, onFailed }: {
  api: Api; zone: string; zoneReady: boolean; facets: Facets | null; start: { mode: Mode; keyword: string; project: string }
  onClose: () => void; onDeleted: (removed: number, unreadable: number) => void; onFailed: (conflict: boolean) => void
}) {
  const now = useNow() * 1000
  const today = dayKey(now, zone)
  const projects = facets?.projects ?? []
  const [mode, setMode] = useState<Mode>(start.mode)
  // Null means not touched: today in Tether's zone, worked out at each render, so it follows the zone once the server
  // confirms it. A picked day stays, and a cleared field stays empty.
  const [fromPick, setFrom] = useState<string | null>(null)
  const [toPick, setTo] = useState<string | null>(null)
  const from = fromPick ?? today, to = toPick ?? today
  const [project, setProject] = useState(start.project || projects[0]?.name || '')
  const [keyword, setKeyword] = useState(start.keyword)
  // A count answers one round. Each change starts a new round and asks again, even when the scope comes out the same
  // (Days → Everything → Days, or spaces around a word), so an earlier answer never stands for a later choice.
  const [count, setCount] = useState<{ key: string; round: number; matches?: number; unreadable?: number; confirm?: string; error?: string } | null>(null)
  const [round, setRound] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const change = <T,>(set: (value: T) => void) => (value: T) => { setRound(value => value + 1); setError(''); set(value) }
  const modal = useModal(true, () => { if (!busy) onClose() })
  const ids = { title: useId(), text: useId(), noProject: useId() }

  let scope: Scope | null = null, problem = ''
  if (mode === 'range') {
    // Whole days in Tether's time zone: the server compares each entry's own local date (command_history
    // _days_selector), so a day with a repeated hour never takes an entry from the day before. Until the server
    // confirms the zone, it is this browser's guess.
    if (!zoneReady) problem = 'Loading Tether’s time zone…'
    else if (!/^\d{4}-\d{2}-\d{2}$/.test(from) || !/^\d{4}-\d{2}-\d{2}$/.test(to)) problem = 'Choose both days.'
    else if (from > to) problem = 'The first day must come before the last day.'
    else scope = { from, to, zone }
  } else if (mode === 'project') {
    if (project) scope = { project }; else problem = 'No entry names a project yet.'
  } else if (mode === 'keyword') {
    if (keyword.trim()) scope = { keyword: keyword.trim() }; else problem = 'Enter a word.'
  } else scope = { all: true }
  const key = scope ? JSON.stringify(scope) : ''

  // Count what the delete would remove. Typing waits 250 ms; an old answer never shows under a new choice.
  useEffect(() => {
    if (!scope) return
    const controller = new AbortController()
    const timer = setTimeout(() => {
      api<{ matches: number; unreadable?: number; confirm: string }>('command-history/count', scope, controller.signal).then(
        answer => setCount({ key, round, matches: answer.matches, unreadable: answer.unreadable ?? 0, confirm: answer.confirm }),
        failure => { if (!controller.signal.aborted) setCount({ key, round, error: failed(failure) }) })
    }, mode === 'keyword' ? 250 : 0)
    return () => { clearTimeout(timer); controller.abort() }
  // scope is derived from key; key changes whenever scope does.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, key, mode, round])
  const counted = count?.key === key && count.round === round ? count : null
  const matches = counted?.matches
  const unreadable = counted?.unreadable ?? 0
  const lines = (matches ?? 0) + unreadable

  async function go() {
    if (!scope || !lines || !counted?.confirm || busy) return
    setBusy(true); setError('')
    try {
      // The token names the records that were counted; the server deletes only while exactly those match
      // (command_history._delete).
      const answer = await track(api<{ removed: number; unreadable?: number }>('command-history/delete', { ...scope, confirm: counted.confirm }), null)
      onDeleted(answer.removed, answer.unreadable ?? 0)
    } catch (failure) {
      // Count again either way: a 409 means the records changed, and an error part way can leave some deleted
      // (the server says how many). The list behind the dialog reloads too.
      setRound(value => value + 1)
      onFailed(changed(failure))
      setError(changed(failure) ? 'The history changed since the count. Check the new count, then delete again.' : failed(failure))
      setBusy(false)
    }
  }

  const choices: [Mode, string][] = [['range', 'Days'], ['project', 'A project'], ['keyword', 'A word'], ['all', 'Everything']]
  const button = !scope || matches === undefined ? 'Delete'
    : mode === 'all' ? (unreadable ? 'Delete everything' : `Delete all ${plural(matches)}`) : `Delete ${plural(matches)}`
  const damaged = plural(unreadable, 'unreadable line', 'unreadable lines')
  return <dialog {...modal} onCancel={event => { event.stopPropagation(); modal.onCancel(event) }} className="sheet history-dialog" aria-labelledby={ids.title} aria-describedby={ids.text}>
    <div className="confirm-box">
      <h2 id={ids.title}>Delete history</h2>
      <p id={ids.text}>Deleted entries are gone for good. There is no undo.</p>
      <fieldset className="history-modes" disabled={busy}>
        <legend>What to delete</legend>
        {choices.map(([value, label]) => <label key={value}>
          <input type="radio" name="history-mode" value={value} checked={mode === value} onChange={() => change(setMode)(value)} />
          {label}
        </label>)}
      </fieldset>
      {mode === 'range' && <fieldset className="history-range" disabled={busy}>
        <legend className="visually-hidden">Days in Tether's time zone</legend>
        <label><span>From</span><input type="date" value={from} max={to || today} onChange={event => change(setFrom)(event.target.value)} required /></label>
        <label><span>To</span><input type="date" value={to} min={from || undefined} max={today} onChange={event => change(setTo)(event.target.value)} required /></label>
      </fieldset>}
      {mode === 'project' && (projects.length
        ? <SelectMenu label="Project" value={project} icon={<FolderOpen size={14} aria-hidden="true" />} className="sm-field audit-filter" minWidth={220} searchLabel="Find a project"
            disabled={busy} onChange={change(setProject)} options={projects.map(item => ({ value: item.name, label: `${item.name} · ${plural(item.count)}` }))} />
        : <p className="setting-note" id={ids.noProject}>No entry names a project yet. Entries without a project can be deleted by day, by word, one at a time, or all at once.</p>)}
      {mode === 'keyword' && <label className="history-keyword"><span>Word or text</span>
        <input type="text" value={keyword} autoComplete="off" disabled={busy} onChange={event => change(setKeyword)(event.target.value)} placeholder="For example: reminder" />
        <small className="setting-note">Matches part of a word, in your words, the answers and the targets. Case does not matter.</small>
      </label>}
      <p className="history-count" role="status" aria-live="polite">{problem
        || (counted?.error ? `Could not count the entries. ${counted.error}`
          : matches === undefined ? 'Counting…'
            : !lines ? 'No entry matches. Nothing to delete.'
              : !unreadable ? `${plural(matches)} will be deleted.`
                : matches ? `${plural(matches)} and ${damaged} will be deleted.` : `${damaged} will be deleted.`)}</p>
      {error && <p className="error" role="alert">Could not delete. {error}</p>}
      <div className="sheet-buttons">
        <button type="button" className="secondary" disabled={busy} onClick={onClose}>Cancel</button>
        <button type="button" className="danger" disabled={busy || !lines} onClick={() => void go()}>{busy ? 'Deleting…' : button}</button>
      </div>
    </div>
  </dialog>
}

/** The history list with search, a project filter and the delete controls. */
export function CommandHistory({ api }: { api: Api }) {
  const zone = useTetherZone()
  const zoneReady = useTetherZoneConfirmed()
  const now = useNow() * 1000
  const [text, setText] = useState('')
  const [query, setQuery] = useState('')
  const [project, setProject] = useState(ANY)
  // held: how many rows were on screen before a delete took them all off (forget), so the reload asks for as many.
  const [page, setPage] = useState<{ query: string; key: string; entries: HistoryEntry[]; next: string | null; held?: number } | null>(null)
  // Text that a delete removed, or may have removed, never shows as the list after that delete settles:
  // - A delete that succeeded takes its rows off at once (a bulk delete: all rows, until the reload answers).
  // - A row delete that failed with anything but 409 (a 503 part way, a 500, no answer) may have removed records. Its
  //   rows stay while the reload is pending (the row shows its error); if that reload fails, they leave (unsure) and
  //   the error with Retry shows. A bulk delete that failed so names no rows on screen: all rows leave at once, as on
  //   success (the dialog shows the error). A 409 deleted nothing, so the rows stay.
  const forget = () => setPage(current => current && { ...current, entries: [], next: null, held: current.held ?? current.entries.length })
  const drop = (records: string[]) => setPage(current => current && { ...current, entries: current.entries.filter(entry => !records.includes(recordKey(entry))) })
  const unsure = useRef(false)
  const [facets, setFacets] = useState<Facets | null>(null)
  // The load error and the Load more state belong to one query; a new query starts without them.
  const [failure, setFailure] = useState<{ key: string; text: string } | null>(null)
  // ticket: the Load more request that set this state; only that request's answer changes it again.
  const [moreState, setMoreState] = useState<{ key: string; state: string; ticket: number } | null>(null)
  const moreTicket = useRef(0)
  // Row questions by row and its exact records (rowRecords): if Load more or a reload changes the row's records, the
  // question closes instead of growing to cover records the person did not see. Each row keeps its own delete, so one
  // row's answer never closes or moves focus from another row's question.
  type Question = { busy: boolean; error: string }
  const [questions, setQuestions] = useState<Record<string, Question>>({})
  const question = (key: string, value: Question | null) => setQuestions(current => {
    const next = { ...current }
    if (value) next[key] = value; else delete next[key]
    return next
  })
  // Opening a question closes the others that are not deleting; so does a new search or filter.
  const closeIdle = (keep?: string) => setQuestions(current => Object.fromEntries(Object.entries(current).filter(([key, value]) => value.busy || key === keep)))
  const [dialog, setDialog] = useState<{ mode: Mode; keyword: string; project: string } | null>(null)
  const [notice, setNotice] = useState('')
  // The latest success notice. A failure never replaces it: the failures below follow it in the page status.
  // Each failed delete request (id), with its row (exchange key), the records its question belongs to and its page
  // status line. Two requests of one row can be pending at once (the whole row, and part of it under a search), so
  // each keeps its own line. The row alert shows the server's words while that question shows the error; otherwise
  // the page status shows the line, after the notice. So a count like "1 entry was deleted before an error" stays on
  // screen exactly once, also when other deletes finish meanwhile. A line goes only after the person acts on it: when
  // a new delete of that row starts, or when a bulk delete that the person opened while the line was in the page
  // status succeeds (dialogSaw). The end of another request never removes it. A line whose row is gone stays until
  // Settings closes.
  type Failure = { id: number; row: string; records: string; line: string; conflict: boolean }
  const [failures, setFailures] = useState<Failure[]>([])
  const failureId = useRef(0)
  const dialogSaw = useRef<number[]>([])
  // Each load of the list has its own number: a reload, and every change of the search or the project, starts a new
  // one, also when the list comes back to an earlier search. The load error, the Load more state and the page belong
  // to one load (key), so nothing from an earlier load shows on a new one.
  const [load, setLoad] = useState({ list: '', n: 0 })
  // Bumped at once with each new load: a Load more answer asked for before it belongs to an old list and is dropped.
  const generation = useRef(0)
  const reloadList = () => { generation.current += 1; setLoad(value => ({ ...value, n: value.n + 1 })) }
  const heading = useRef<HTMLHeadingElement>(null)
  // Settings keeps the history mounted but hidden while another page or a Settings search shows. Focus waits until it
  // shows again.
  const hidden = () => !!heading.current?.closest('[hidden]')
  // After a delete, the control that had focus can leave the page (the last row, or the tools of an empty list).
  // Then focus goes to the heading instead of the page body.
  const refocus = useRef(false)
  useEffect(() => {
    if (!refocus.current || hidden()) return
    if (!document.activeElement || document.activeElement === document.body) { heading.current?.focus(); refocus.current = false }
  })

  // After a failed row delete, focus never stays on the page body (the disabled Delete button, a reload that moves
  // the row to another day and so remounts it). It goes to the row: its delete button, or the first enabled button of
  // its open question. If the reload removed the row, it goes to the heading. Focus moved elsewhere stays there.
  const refocusRow = useRef('')
  useEffect(() => {
    const key = refocusRow.current
    if (!key || hidden()) return
    const rows = heading.current?.closest('section')?.querySelectorAll<HTMLElement>('.history-row') ?? []
    const row = [...rows].find(item => item.dataset.key === key)
    const active = document.activeElement
    if (active && active !== document.body) { if (!row?.contains(active)) refocusRow.current = ''; return }
    if (!row) { heading.current?.focus(); refocusRow.current = ''; return }
    const target = row.querySelector<HTMLButtonElement>('.history-delete') ?? [...row.querySelectorAll<HTMLButtonElement>('button')].find(button => !button.disabled)
    target?.focus()
  })
  useEffect(() => { const timer = setTimeout(() => setQuery(text.trim()), 250); return () => clearTimeout(timer) }, [text])
  const path = useCallback((before?: string) => {
    const params = new URLSearchParams()
    if (query) params.set('q', query)
    if (project) params.set('project', project)
    if (before) params.set('before', before); else params.set('facets', '1')
    return `command-history?${params}`
  }, [query, project])
  // A reload (Retry, after a delete) asks again for the same list and keeps it on screen until the answer comes.
  const list = `${query}\n${project}`
  if (load.list !== list) setLoad({ list, n: load.n + 1 })
  const key = `${list}\n${load.n}`
  useLayoutEffect(() => { generation.current += 1 }, [key])
  // Shown again after Settings hid it: ask for the list again, so it is not older than a fresh open would be, unless
  // a load (a delete's reload, say) started while it was hidden.
  const hiddenAt = useRef<number | null>(null)
  useLayoutEffect(() => {
    const now = hidden()
    if (now && hiddenAt.current === null) hiddenAt.current = generation.current
    if (!now && hiddenAt.current !== null) {
      if (hiddenAt.current === generation.current) reloadList()
      hiddenAt.current = null
    }
  })
  // Deletes from an earlier mount (Settings closed meanwhile) can still be pending. Each one, when it settles, follows
  // the rule at the page state, as in this mount: a success takes its rows off; a failure but 409 marks a row delete's
  // rows unsure and takes all rows off for a bulk delete. Then it reloads: a held delete never delays another.
  useEffect(() => {
    let alive = true
    for (const { request, records } of pending) void request.then(
      () => { if (!alive) return; if (records) drop(records); else forget(); reloadList() },
      failure => {
        if (!alive) return
        if (!changed(failure)) { if (records) unsure.current = true; else forget() }
        reloadList()
      })
    return () => { alive = false }
  }, [])  // once per mount: the deletes pending when it mounts

  // How many rows of this list are on screen: a reload (after a delete, say) asks for as many again, so rows from
  // Load more and their open questions stay.
  const loaded = useRef<{ list: string; count: number } | null>(null)
  useEffect(() => { loaded.current = page ? { list: page.query, count: page.held ?? page.entries.length } : null }, [page])
  useEffect(() => {
    const controller = new AbortController()
    // A list answer (or failure) whose request started before a delete settled never changes the page: it can list
    // records that delete removed. Every delete that settles reloads at once (reloadList bumps generation in the same
    // step), so such an answer is from an older load; the newer load decides. The abort alone is too late: React
    // aborts this request only when it renders the new load, and an answer can land before that.
    const started = generation.current
    const superseded = () => controller.signal.aborted || generation.current !== started
    const want = loaded.current?.list === list ? loaded.current.count : 0
    void (async () => {
      const answer = await api<HistoryPage>(path(), undefined, controller.signal)
      let entries = rows(answer), next = answer.next ?? null
      while (next && entries.length < want) {
        const more = await api<HistoryPage>(path(next), undefined, controller.signal)
        const seen = new Set(entries.map(recordKey))
        entries = [...entries, ...rows(more).filter(entry => !seen.has(recordKey(entry)))]
        next = more.next ?? null
      }
      if (superseded()) return
      setPage({ query: list, key, entries, next })
      unsure.current = false
      setFailure(null)
      if (answer.facets && Array.isArray(answer.facets.projects)) setFacets(answer.facets)
    })().catch(reason => {
      if (superseded()) return
      setFailure({ key, text: failed(reason) })
      if (unsure.current) forget()
    })
    return () => controller.abort()
  }, [api, path, list, key])

  const live = page?.query === list ? page : null
  const error = failure?.key === key ? failure.text : ''
  const more = moreState?.key === key ? moreState.state : ''
  async function loadMore() {
    // Never on a list that is still being refreshed (its answer would belong to the old page and be dropped, so the
    // click would be lost): the button waits, disabled, until the refreshed list shows.
    if (!live?.next || more === 'loading' || live.key !== key) return
    const cursor = live.next, from = live.key, asked = generation.current, ticket = ++moreTicket.current
    // Only this request's answer changes the state it set; an older request never resets a newer one.
    const settle = (state: string | null) => setMoreState(current => current?.ticket !== ticket ? current : state === null ? null : { ...current, state })
    setMoreState({ key, state: 'loading', ticket })
    try {
      const answer = await api<HistoryPage>(path(cursor))
      // A delete or a reload since the request: this page can hold records that are gone. The reload shows the truth.
      if (generation.current !== asked) { settle(null); return }
      setPage(current => current && current.key === from && current.next === cursor
        ? { ...current, entries: [...current.entries, ...rows(answer).filter(entry => !current.entries.some(old => recordKey(old) === recordKey(entry)))], next: answer.next ?? null }
        : current)
      settle('')
    } catch (failure) { settle(generation.current === asked ? failed(failure) : null) }
  }

  /** unreadable: lines only Everything removes (command_history._erase). */
  function deleted(removed: number, unreadable = 0) {
    refocus.current = true
    const lines = plural(unreadable, 'unreadable line', 'unreadable lines')
    setNotice(unreadable ? (removed ? `Deleted ${plural(removed)} and ${lines}.` : `Deleted ${lines}.`)
      : removed ? `Deleted ${plural(removed)}.` : 'Nothing was deleted: no entry matched any more.')
    reloadList()
  }
  async function deleteOne(exchange: Exchange, at: number) {
    const records = rowRecords(exchange)
    const confirm = confirmation(exchange.entries)
    if (!confirm) { question(records, { busy: false, error: 'This entry came without its check. Reload the list, then try again.' }); return }
    question(records, { busy: true, error: '' })
    setFailures(current => current.filter(item => item.row !== exchange.key))
    refocusRow.current = ''
    try {
      // Each shown record by id and time, with their token: the server deletes these and nothing else.
      const shown = exchange.entries.map(entry => ({ id: entry.id, time: entry.time }))
      const answer = await track(api<{ removed: number }>('command-history/delete', { entries: shown, confirm }), exchange.entries.map(recordKey))
      // Move focus only when it was on this row or got lost; a person who moved on (to Search or another row's
      // question) keeps it.
      const active = document.activeElement
      const owned = !active || active === document.body || active.closest<HTMLElement>('.history-row')?.dataset.key === exchange.key
      question(records, null)
      drop(exchange.entries.map(recordKey))
      deleted(answer.removed)
      refocus.current = owned
      // Focus moves to the delete button of the row that took this one's place, so several rows go one after another.
      if (owned) requestAnimationFrame(() => {
        if (hidden()) return
        const buttons = heading.current?.closest('section')?.querySelectorAll<HTMLButtonElement>('.history-delete')
        const next = buttons?.[Math.min(at, buttons.length - 1)]
        if (next) next.focus(); else heading.current?.focus()
      })
    } catch (failure) {
      // The reload can change the row's records; the question then closes, so the page status says it too.
      // Any failure reloads: an error part way can still have deleted some records (the server says how many).
      // Focus was in this row (its disabled Delete button leaves it on the page body): see refocusRow.
      const active = document.activeElement
      refocusRow.current = !active || active === document.body || active.closest<HTMLElement>('.history-row')?.dataset.key === exchange.key ? exchange.key : ''
      const conflict = changed(failure)
      const line = conflict ? CONFLICT : `The delete did not finish. ${failed(failure)}`
      const id = ++failureId.current
      setFailures(current => [...current, { id, row: exchange.key, records, line, conflict }])
      // Anything but 409 may have removed records: if the reload fails, the row leaves (see unsure).
      if (!conflict) unsure.current = true
      reloadList()
      question(records, { busy: false, error: changed(failure) ? 'This entry changed on the server. The list is reloading.' : failed(failure) })
    }
  }

  const filtered = !!query || !!project
  const clear = () => { closeIdle(); setText(''); setQuery(''); setProject(ANY) }
  const projects = facets?.projects ?? []
  // One group for each local date, newest first. A clock set back at midnight makes the dates of exchanges go back
  // and forth; they still join their date's group, so each date (and its React key) shows once.
  const days = new Map<string, Exchange[]>()
  for (const exchange of live ? exchanges(live.entries) : []) {
    const date = dayKey(exchange.time, zone)
    const same = days.get(date)
    if (same) same.push(exchange); else days.set(date, [exchange])
  }
  const groups = [...days.values()].flat()
  const total = facets?.total ?? 0
  const unreadable = facets?.unreadable ?? 0
  const showing = (item: Failure) => !!questions[item.records]?.error
  const openDialog = (mode?: Mode) => { refocus.current = false; dialogSaw.current = failures.filter(item => !showing(item)).map(item => item.id); setDialog({ mode: mode ?? (query ? 'keyword' : project ? 'project' : 'range'), keyword: query, project }) }
  // A row question belongs to records on screen. When they leave (a search, a filter, a reload), it closes for good,
  // so it cannot come back by itself when they show again. A question that is deleting stays until its answer.
  const shown = new Set(groups.map(rowRecords))
  if (Object.entries(questions).some(([key, value]) => !value.busy && !shown.has(key))) {
    setQuestions(current => Object.fromEntries(Object.entries(current).filter(([key, value]) => value.busy || shown.has(key))))
  }

  // An empty list is true only for an answered load of this list (page.key). A delete removes its row at once and
  // reloads: until that answer comes, no rows mean loading; if it fails, the error with Retry. Neither shows the old
  // total next to an empty list.
  const answered = live?.key === key
  const stale = !!error && !groups.length
  const waiting = !!live && !answered && !groups.length && !error
  const counted = !stale && !waiting
  // Retry leaves the page with the error; focus then goes to the heading, not the page body.
  const retry = () => { refocus.current = true; reloadList() }

  // The page status: the latest success notice; then, while a row shows its error, the general failure line; then
  // each failed delete whose row does not show its error (its question closed, or opened again without it; see
  // failures). Such a line already says what happened, so the general line then gives way to it; the row alert says
  // the rest. The conflict line names no count, so it shows once however many requests got it.
  const closed = failures.filter(item => !showing(item)).map(item => item.line).filter((line, at, all) => line !== CONFLICT || all.indexOf(line) === at)
  const open = failures.filter(showing)
  const general = !open.length || closed.length ? '' : open.some(item => !item.conflict) ? UNFINISHED : CONFLICT
  const status = [notice, general, ...closed].filter(Boolean).join(' ')

  let body
  // A failed load shows its error and Retry whenever no rows are on screen: an empty list from before the failure
  // (a delete removed the last row) is not known to be empty.
  if (stale) body = <div className="audit-state" role="alert"><p className="error">Could not load the command history. {error}</p><button type="button" className="secondary" onClick={retry}><RotateCw size={15} aria-hidden="true" />Retry</button></div>
  else if (!live || waiting) body = <SkeletonRows count={5} label="Loading the command history" className="audit-skeleton" icon={false} />
  else if (!groups.length && !filtered && unreadable) body = <div className="audit-state audit-empty">
    <h4>No readable commands</h4>
    <p>{plural(unreadable, 'line', 'lines')} of history cannot be read. Delete everything to remove {unreadable === 1 ? 'it' : 'them'}.</p>
    <button type="button" className="secondary history-bulk" onClick={() => openDialog('all')}><Trash2 size={15} aria-hidden="true" />Delete…</button>
  </div>
  else if (!groups.length && !filtered) body = <div className="audit-state audit-empty">
    <h4>No commands yet</h4>
    <p>When you talk to {ASSISTANT}, each thing you say and each answer shows here.</p>
  </div>
  else if (!groups.length) body = <div className="audit-state audit-empty" role="status">
    <h4>No matching commands</h4>
    <p>{query ? `No command or answer contains “${query}”.` : 'No command matches this filter.'}</p>
    <button type="button" className="secondary" onClick={clear}>Clear search</button>
  </div>
  else body = <>
    {error && <p className="error audit-stale" role="alert">Could not refresh. {error} <button type="button" className="link-button" onClick={retry}>Retry</button></p>}
    <ol className="audit-days">{[...days].map(([date, day]) => <li key={date} className="audit-day">
      <h4>{dayHeading(day[0].time, now, zone)}</h4>
      <ul className="audit-list">{day.map(exchange => <Row key={exchange.key} exchange={exchange}
        asking={!!questions[rowRecords(exchange)]} busy={!!questions[rowRecords(exchange)]?.busy} error={questions[rowRecords(exchange)]?.error ?? ''}
        onAsk={() => { refocus.current = false; refocusRow.current = ''; setNotice(''); closeIdle(); question(rowRecords(exchange), { busy: false, error: '' }) }} onCancel={() => question(rowRecords(exchange), null)} onDelete={() => void deleteOne(exchange, groups.indexOf(exchange))} />)}</ul>
    </li>)}</ol>
    {more && more !== 'loading' && <p className="error" role="alert">Could not load more. {more}</p>}
    {live.next ? <button type="button" className="secondary audit-more" disabled={more === 'loading' || !answered} onClick={() => void loadMore()}>{more === 'loading' ? 'Loading…' : more ? 'Try again' : 'Load more'}</button>
      : <p className="setting-note audit-end">{filtered ? 'End of the matching commands.' : 'That is all of your command history.'}</p>}
  </>

  const since = facets?.oldest ? fmtDate(facets.oldest, { day: 'numeric', month: 'short', year: zoneParts(facets.oldest, zone).year === zoneParts(now, zone).year ? undefined : 'numeric' }) : ''
  return <section className="settings-group activity-log command-history" aria-labelledby="settings-command-history">
    <h3 id="settings-command-history" ref={heading} tabIndex={-1}>Command history</h3>
    <p className="setting-note">Newest first. Tether keeps your words and {ASSISTANT}'s answers on this server until you delete them. It never stores audio.{counted && total ? ` ${plural(total)}${since ? ` since ${since}` : ''}.` : ''}{counted && total > 0 && unreadable > 0 ? ` ${plural(unreadable, 'line', 'lines')} cannot be read.` : ''}</p>
    {!(live && answered && !error && !filtered && !text && !groups.length) && <div className="audit-tools">
      <label className="audit-search"><Search size={15} aria-hidden="true" /><span className="visually-hidden">Search the command history</span>
        <input type="search" placeholder="Search history…" value={text} autoComplete="off" onChange={event => { closeIdle(); setText(event.target.value) }} />
      </label>
      {projects.length > 0 && <div className="audit-filters">
        <SelectMenu label="Project" value={project} icon={<FolderOpen size={14} aria-hidden="true" />} className="sm-field audit-filter" minWidth={200} searchLabel="Find a project" triggerLabel={project || 'All projects'}
          onChange={value => { closeIdle(); setProject(value) }} options={[{ value: ANY, label: 'All projects' }, ...projects.map(item => ({ value: item.name, label: item.name }))]} />
      </div>}
      {(filtered || text) && <button type="button" className="link-button audit-clear" onClick={clear}><X size={14} aria-hidden="true" />Clear search</button>}
      <button type="button" className="secondary history-bulk" disabled={!total && !unreadable} onClick={() => openDialog()}><Trash2 size={15} aria-hidden="true" />Delete…</button>
    </div>}
    <p className={status ? 'history-notice' : 'visually-hidden'} role="status">{status || (live ? `${plural(groups.length, 'exchange', 'exchanges')}${live.next ? ' or more' : ''}` : '')}</p>
    {body}
    {dialog && <DeleteDialog api={api} zone={zone} zoneReady={zoneReady} facets={facets} start={dialog} onClose={() => setDialog(null)} onDeleted={(removed, unreadable) => { setDialog(null); setFailures(current => current.filter(item => !dialogSaw.current.includes(item.id))); forget(); deleted(removed, unreadable) }} onFailed={conflict => { if (!conflict) forget(); reloadList() }} />}
  </section>
}
