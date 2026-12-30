// One resource group opened from Settings › Resources (server/host_stats.py group_detail, host_actions.py).
// Every action asks first. The server checks again that the process, guest and limit are still the ones shown.
import { useCallback, useState } from 'react'
import type { Api } from './api'
import { errorText } from './api'
import { useModal, usePolling } from './hooks'
import { Spinner } from './Skeleton'
import { age, bytes, program } from './resourceFormat'

export interface Pressure { some10: number | null; some60: number | null; full10: number | null }
export interface Actions { stop: boolean; limit: boolean; reclaim: boolean }
export interface Kills { count: number; last_at: number | null }
export interface Duplicate { cmd: string; count: number; rss_bytes: number }
export interface Process {
  pid: number; guest_pid: number | null; start: number; user: string | null; cmd: string; comm: string; cwd: string | null
  started_at: number | null; rss_bytes: number; cpu_pct: number | null; can_stop: boolean; why_not?: string | null
}
interface Detail {
  id: string; category: string; mem_bytes: number | null; mem_current: number | null; mem_limit: number | null
  cache_bytes: number | null; reclaimable: number | null; oom_kills: number | null; oom_recent?: Kills | null; mem_max_events: number | null
  pressure: Pressure | null; processes: Process[]; cpu_top: Process[]; duplicates: Duplicate[]; actions: Actions
  limit_bounds: { min: number; max: number; step: number } | null
}
type Ask = { kind: 'stop'; process: Process; force: boolean } | { kind: 'limit' } | { kind: 'reclaim' }

const GIB = 1024 ** 3

function Confirm({ title, effect, yes, danger = true, busy, children, onYes, onClose }: { title: string; effect: string; yes: string; danger?: boolean; busy?: boolean; children?: React.ReactNode; onYes: () => void; onClose: () => void }) {
  const modal = useModal(true, onClose)
  return <dialog {...modal} onCancel={event => { event.stopPropagation(); modal.onCancel(event) }} className="sheet resource-confirm" role="alertdialog" aria-labelledby="resource-confirm-title" aria-describedby="resource-confirm-effect">
    <div className="sheet-heading"><h2 id="resource-confirm-title">{title}</h2></div>
    <p id="resource-confirm-effect">{effect}</p>
    {children}
    <div className="sheet-buttons">
      <button type="button" className="secondary" autoFocus onClick={onClose}>Cancel</button>
      <button type="button" className={danger ? 'danger' : 'primary'} disabled={busy} onClick={onYes}>{yes}</button>
    </div>
  </dialog>
}

function LimitConfirm({ detail, name, onYes, onClose }: { detail: Detail; name: string; onYes: (limit: number) => void; onClose: () => void }) {
  const bounds = detail.limit_bounds!
  const [value, setValue] = useState(() => String(Math.min(Math.floor(bounds.max / GIB), Math.max(Math.ceil(bounds.min / GIB), Math.round((detail.mem_limit ?? 0) / GIB)))))
  const gib = Number(value)
  const valid = Number.isInteger(gib) && gib * GIB >= bounds.min && gib * GIB <= bounds.max
  const now = detail.mem_limit == null ? 'no limit' : bytes(detail.mem_limit)
  return <Confirm title={`Change the memory limit of ${name}?`} yes={valid ? `Set ${gib} GB` : 'Set limit'} danger={false} busy={!valid}
    effect={`It uses ${bytes(detail.mem_bytes)} now, with a limit of ${now}. A higher limit lets it take more of the host's memory. Tether refuses a limit below what it uses now, so no process is killed.`}
    onYes={() => valid && onYes(gib * GIB)} onClose={onClose}>
    <label className="resource-limit-field"><span>New limit (GB)</span>
      <input type="number" inputMode="numeric" min={Math.ceil(bounds.min / GIB)} max={Math.floor(bounds.max / GIB)} step={1} value={value} aria-describedby="resource-limit-range" onChange={event => setValue(event.target.value)} />
    </label>
    <p id="resource-limit-range" className="setting-note">From {Math.ceil(bounds.min / GIB)} to {Math.floor(bounds.max / GIB)} GB, in whole GB.</p>
  </Confirm>
}

function ProcessRow({ process, guest, state, reasons, onStop }: { process: Process; guest: boolean; state?: string; reasons: boolean; onStop: (force: boolean) => void }) {
  const started = age(process.started_at)
  const meta = [process.user, process.cwd, started && `started ${started} ago`, `pid ${guest && process.guest_pid != null ? process.guest_pid : process.pid}`].filter(Boolean).join(' · ')
  return <li className="resource-process">
    <div className="resource-process-main">
      <span className="resource-process-name">{program(process.cmd, process.comm)}</span>
      <code className="resource-process-cmd" title={process.cmd}>{process.cmd || process.comm}</code>
      <small className="resource-process-meta">{meta}</small>
    </div>
    <div className="resource-process-use"><span>{bytes(process.rss_bytes)}</span><small>{process.cpu_pct == null ? '—' : `${(process.cpu_pct / 100).toFixed(1)} cores`}</small></div>
    <div className="resource-process-action">
      {state === 'stopping' ? <Spinner label="Stopping" /> : process.can_stop
        ? <button type="button" className={state === 'alive' ? 'danger' : 'secondary'} aria-label={`${state === 'alive' ? 'Force stop' : 'Stop'} ${program(process.cmd, process.comm)}, pid ${guest && process.guest_pid != null ? process.guest_pid : process.pid}`} onClick={() => onStop(state === 'alive')}>{state === 'alive' ? 'Force stop' : 'Stop'}</button>
        : reasons && process.why_not ? <small className="resource-process-why">{process.why_not}</small> : null}
    </div>
  </li>
}

export function ResourceDetail({ api, id, name, actionsOn, onChanged }: { api: Api; id: string; name: string; actionsOn: boolean; onChanged: () => void }) {
  const fetcher = useCallback((signal: AbortSignal) => api<Detail>(`host-stats/group?id=${encodeURIComponent(id)}`, undefined, signal), [api, id])
  const { data, error, asOf, refresh } = usePolling(fetcher, 5000)
  const [sort, setSort] = useState<'memory' | 'cpu'>('memory')
  const [ask, setAsk] = useState<Ask | null>(null)
  const [busy, setBusy] = useState(false)
  const [rows, setRows] = useState<Record<string, string>>({})  // `${pid}:${start}` → stopping | alive
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null)
  const guest = id.startsWith('lxc:')
  async function act(body: Record<string, unknown>, done: (answer: Record<string, unknown>) => string, key?: string) {
    setAsk(null); setBusy(true); setResult(null)
    if (key) setRows(old => ({ ...old, [key]: 'stopping' }))
    try {
      const answer = await api<Record<string, unknown>>('host-stats/action', { id, ...body }, undefined, undefined, 30000)
      if (key) setRows(old => { const next = { ...old }; if (answer.alive) next[key] = 'alive'; else delete next[key]; return next })
      setResult({ ok: true, text: done(answer) })
    } catch (failure) {
      if (key) setRows(old => { const next = { ...old }; delete next[key]; return next })
      setResult({ ok: false, text: errorText(failure) })
    } finally { setBusy(false); void refresh(); onChanged() }
  }
  if (!data) return error ? <p className="error" role="alert">{error}</p> : <div className="resource-detail-loading"><Spinner label={`Loading ${name}`} /></div>
  const list = sort === 'memory' ? data.processes : data.cpu_top
  const limitPct = data.mem_limit && data.mem_bytes != null ? Math.round(data.mem_bytes / data.mem_limit * 100) : null
  const pressure = data.pressure?.some60
  const anyAction = data.actions.limit || data.actions.reclaim
  return <div className="resource-detail-body">
    {error && <p className="setting-note" role="status">Could not refresh: {error} The list below is {age(asOf / 1000)} old.</p>}
    <dl className="resource-facts">
      <div><dt>Memory</dt><dd>{bytes(data.mem_bytes)} of {data.mem_limit == null ? 'no limit' : bytes(data.mem_limit)}{limitPct != null && ` (${limitPct}%)`}</dd></div>
      <div><dt>File cache</dt><dd>{bytes(data.cache_bytes)}</dd></div>
      <div><dt title="Share of the last minute in which programs waited for memory">Waiting for memory</dt><dd>{pressure == null ? '—' : `${pressure.toFixed(pressure < 10 ? 1 : 0)}% of the last minute`}</dd></div>
      <div><dt>Out-of-memory kills</dt><dd>{data.oom_kills == null ? '—' : `${data.oom_kills} since ${guest ? 'the guest started' : 'the group started'}${data.oom_recent ? `, ${data.oom_recent.count} in the last 24 hours` : ''}`}</dd></div>
    </dl>
    {data.duplicates.map(item => <p key={item.cmd} className="resource-warning resource-duplicate"><strong>{item.count} copies use {bytes(item.rss_bytes)}:</strong> <code title={item.cmd}>{item.cmd}</code> Several agents may run the same check at once.</p>)}
    {actionsOn && anyAction && <div className="resource-actions">
      {data.actions.limit && data.limit_bounds && <button type="button" className="secondary" disabled={busy} onClick={() => setAsk({ kind: 'limit' })}>Change limit…</button>}
      {data.actions.reclaim && <button type="button" className="secondary" disabled={busy} onClick={() => setAsk({ kind: 'reclaim' })}>Free {bytes(data.cache_bytes)} of cache…</button>}
    </div>}
    {result && <p className={result.ok ? 'setting-note resource-result' : 'error'} role={result.ok ? 'status' : 'alert'}>{result.text}</p>}
    <div className="resource-process-head">
      <h4 id={`resource-processes-${id}`}>Top processes</h4>
      <div className="segmented" role="radiogroup" aria-label="Sort processes by">{(['memory', 'cpu'] as const).map(key => <label key={key}>
        <input type="radio" name={`resource-sort-${id}`} checked={sort === key} onChange={() => setSort(key)} /><span>{key === 'memory' ? 'Memory' : 'CPU'}</span>
      </label>)}</div>
    </div>
    {list.length ? <ul className="resource-processes" aria-labelledby={`resource-processes-${id}`}>{list.map(process => <ProcessRow key={`${process.pid}:${process.start}`} process={process} guest={guest}
      state={rows[`${process.pid}:${process.start}`]} reasons={actionsOn && data.actions.stop} onStop={force => setAsk({ kind: 'stop', process, force })} />)}</ul>
      : <p className="setting-note">No processes run in this group.</p>}
    {!actionsOn ? <p className="setting-note">View only. To stop processes and change limits here, start Tether with <code>TETHER_RESOURCE_ACTIONS=1</code>.</p>
      : !data.actions.stop && <p className="setting-note">View only. Tether stops processes in guests and in your own user, not in {data.category === 'docker' ? 'Docker containers' : data.category === 'system' ? 'system services' : 'other host users'}.</p>}
    {ask?.kind === 'stop' && (() => {
      const process = ask.process, label = program(process.cmd, process.comm), key = `${process.pid}:${process.start}`
      const owner = guest ? ` in ${name}${process.user ? `, run by ${process.user}` : ''}` : ''
      return <Confirm title={`${ask.force ? 'Force stop' : 'Stop'} ${label}${guest ? ` in ${name}` : ''}?`} yes={ask.force ? 'Force stop' : 'Stop'} busy={busy}
        effect={ask.force ? `It did not stop when asked. A force stop ends it at once${owner}: it cannot save, and its unsaved work is lost.` : `Tether asks it to quit${owner}. It frees ${bytes(process.rss_bytes)}. A program that is working loses unsaved work.`}
        onYes={() => void act({ action: 'stop', pid: process.pid, start: process.start, signal: ask.force ? 'KILL' : 'TERM' }, answer => answer.alive ? `${label} has not stopped yet. Force stop it if it stays.` : `${label} stopped.`, key)}
        onClose={() => setAsk(null)}><code className="resource-confirm-cmd">{process.cmd}</code></Confirm>
    })()}
    {ask?.kind === 'limit' && data.limit_bounds && <LimitConfirm detail={data} name={name} onClose={() => setAsk(null)}
      onYes={limit => void act({ action: 'limit', limit_bytes: limit }, answer => `The limit of ${name} is ${bytes(answer.mem_limit as number ?? limit)} now.`)} />}
    {ask?.kind === 'reclaim' && <Confirm title={`Free the file cache of ${name}?`} yes="Free cache" danger={false} busy={busy}
      effect={`The kernel drops up to ${bytes(data.cache_bytes)} of cached files. Programs keep running and lose nothing, but files they read again load more slowly for a while. It helps when the group is near its limit; process memory stays as it is.`}
      onYes={() => void act({ action: 'reclaim' }, answer => `Freed ${bytes(answer.freed_bytes as number)} of cache.`)} onClose={() => setAsk(null)} />}
  </div>
}
