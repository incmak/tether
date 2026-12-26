import { useEffect, useId, useState } from 'react'
import { ChevronRight, X } from 'lucide-react'
import { errorText } from './api'
import type { Api } from './api'
import { useModal } from './hooks'
import { NoteBone, RowBones, SettingSkeleton, SwitchBone } from './SettingBones'
import { SETTINGS_GROUPS } from './settingsIndex'
import type { SettingsGroup } from './settingsIndex'
import './Optimizations.css'

// Settings › Agents › Optimizations (server: optimizations.py, optimizations_metrics.py). One master switch, then
// groups of similar optimizations. Each optimization opens a sheet: what it does, one switch per part, measured results
// and what it does not cover. Rules, built-in fixes and safety gates show here without a switch.
type Kind = 'launch' | 'server' | 'builtin' | 'rule' | 'safety'
interface Point { day: string; value: number | null; n: number }
interface Period { from: string; to: string; value: number }
export interface OptMetric {
  id: string; label: string; unit: 'tokens' | 'percent'; better: 'lower' | 'higher'; kind: 'measured'
  status: 'ready' | 'collecting' | 'no-baseline' | 'not-measured'; series: Point[]
  baseline: Period | null; current: Period | null; change_pct: number | null
}
export interface OptItem {
  id: string; name: string; agent: 'claude' | 'codex'; mechanism: string; switch: boolean; default_on: boolean; effective: boolean
  usage: { calls_30d: number; sessions_30d: number } | null; measured_tokens: number | null
}
export interface Optimization {
  id: string; name: string; kind: Kind; summary: string; description: string; source: string | null
  switch: boolean | null; effective: boolean; default_on: boolean; takes_effect: 'new-tabs' | 'live' | null; since: string | null
  settings_group: SettingsGroup | null; not_covered: string[]; note: string | null; items: OptItem[]; metrics: OptMetric[]; launches_7d: number | null
}
export interface OptGroup { id: string; name: string; about: string; switchable: boolean; on: boolean; credit: string | null; optimizations: Optimization[] }
export interface OptState {
  master: boolean; groups: OptGroup[]
  measured_connectors: { measured_on: string; agent_version: string; base_tokens: number; rows: { name: string; tokens: number }[] } | null
  launches_7d: { claude: number; codex: number }; scanned_at: string | null; scan_error: string | null
}
type Change = { target: 'master'; on: boolean } | { target: 'group' | 'optimization' | 'item'; id: string; on: boolean }

const AGENT: Record<OptItem['agent'], string> = { claude: 'Claude Code', codex: 'Codex' }
const KIND_LABEL: Record<Kind, string> = { launch: 'New tabs', server: 'At once', builtin: 'Built in', rule: 'Rule', safety: 'Safety gate' }
const switchable = (opt: Optimization) => opt.switch !== null

function tokens(value: number) {
  return value >= 1000 ? `${(value / 1000).toFixed(value >= 100000 ? 0 : 1).replace(/\.0$/, '')}K` : String(Math.round(value))
}
function amount(metric: Pick<OptMetric, 'unit'>, value: number) {
  return metric.unit === 'percent' ? `${value.toFixed(1).replace(/\.0$/, '')}%` : `${tokens(value)} tokens`
}
function day(iso: string) {
  return new Date(`${iso.slice(0, 10)}T12:00:00Z`).toLocaleDateString(undefined, { day: 'numeric', month: 'short', timeZone: 'UTC' })
}
function span(period: Period) { return period.from === period.to ? day(period.from) : `${day(period.from)} to ${day(period.to)}` }
/** "27% less", in words: color alone must not carry better or worse. */
function changeWords(metric: OptMetric) {
  const pct = metric.change_pct!
  if (Math.abs(pct) < 0.5) return 'No change'
  // A share (percent of turns) reads better as before and after than as a change of a percentage.
  if (metric.unit === 'percent' && metric.baseline && metric.current) return `Now ${amount(metric, metric.current.value)}, was ${amount(metric, metric.baseline.value)}`
  return `${Math.abs(pct).toFixed(Math.abs(pct) < 10 ? 1 : 0).replace(/\.0$/, '')}% ${pct < 0 ? 'less' : 'more'}`
}
function improved(metric: OptMetric) {
  const pct = metric.change_pct ?? 0
  return Math.abs(pct) >= 0.5 && (metric.better === 'lower' ? pct < 0 : pct > 0)
}
/** One short line for a row: the first ready result, else where the data stands. */
function headline(opt: Optimization) {
  const ready = opt.metrics.find(metric => metric.status === 'ready' && metric.change_pct !== null)
  if (ready) return { text: `${ready.label}: ${ready.unit === 'percent' ? changeWords(ready).replace(/^Now/, 'now') : changeWords(ready).toLowerCase()}`, good: improved(ready) }
  if (opt.metrics.some(metric => metric.status === 'collecting')) return { text: 'Collecting data', good: false }
  if (opt.kind === 'launch' && opt.items.length && !opt.items.some(item => item.switch)) return { text: 'No parts switched on', good: false }
  return null
}

export function OptimizationSettings({ api, onOpenGroup }: { api: Api; onOpenGroup: (group: SettingsGroup) => void }) {
  const [data, setData] = useState<OptState>()
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const [open, setOpen] = useState<string | null>(null)
  useEffect(() => {
    const controller = new AbortController()
    api<OptState>('optimizations', undefined, controller.signal).then(
      result => { if (!controller.signal.aborted) { setData(result); setError('') } },
      failure => { if (!controller.signal.aborted) setError(errorText(failure)) },
    )
    return () => controller.abort()
  }, [api, attempt])
  async function change(next: Change) {
    setPending(true)
    setError('')
    try { setData(await api<OptState>('optimizations', next)) }
    catch (failure) { setError(errorText(failure)) }
    finally { setPending(false) }
  }
  if (!data) return <section className="settings-group optimizations" aria-labelledby="optimizations-title"><h3 id="optimizations-title" className="visually-hidden">Agent optimizations</h3>
    {error ? <div className="optimizations-failed" role="alert"><p className="setting-note">Tether could not load the optimizations. {error}</p>
      <button type="button" className="secondary" onClick={() => { setError(''); setAttempt(attempt + 1) }}>Try again</button></div>
      : <SettingSkeleton label="Loading optimizations"><SwitchBone lines={2} /><NoteBone lines={1} /><RowBones count={3} className="helper-rows" /><RowBones count={2} className="helper-rows" /></SettingSkeleton>}
  </section>
  const all = data.groups.flatMap(group => group.optimizations.filter(switchable))
  const on = all.filter(opt => opt.effective).length
  const started = data.launches_7d.claude + data.launches_7d.codex
  const selected = data.groups.flatMap(group => group.optimizations.map(opt => ({ group, opt }))).find(entry => entry.opt.id === open)
  return <section className="settings-group optimizations" aria-labelledby="optimizations-title">
    <h3 id="optimizations-title" className="visually-hidden">Agent optimizations</h3>
    <label className="switch-row optimizations-master"><span><strong>All optimizations</strong>
      <small>Applies to tabs that Tether starts on this server, in every project. Safety gates and rules stay as they are.</small>
      <span className="preferences-scope">This server · {data.master ? `${on} of ${all.length} on` : 'All paused'}</span></span>
      <input type="checkbox" role="switch" checked={data.master} disabled={pending} onChange={event => void change({ target: 'master', on: event.target.checked })} /></label>
    <p className="setting-note optimizations-reach">{started ? `${started} tabs started with launch optimizations in the last 7 days: ${data.launches_7d.claude} Claude Code, ${data.launches_7d.codex} Codex.` : 'No tab has started with launch optimizations yet. They apply from the next tab that Tether starts.'} Launch settings cover Claude Code and Codex; guidance switches also apply to Antigravity. Not covered: agents started outside Tether’s tmux sessions and teammates’ containers.</p>
    {error && !selected && <p className="error" role="alert">{error}</p>}
    {data.scan_error && <p className="setting-note optimizations-warn">Results may be out of date: {data.scan_error}</p>}
    {data.groups.map(group => <OptimizationGroup key={group.id} group={group} master={data.master} pending={pending} onChange={change} onOpen={setOpen} />)}
    <p className="setting-note">{data.scanned_at ? `Results come from the agents’ own transcripts on this server, read ${day(data.scanned_at)}.` : 'Tether reads the agents’ transcripts within a few minutes of a restart. Results show after that.'}</p>
    {selected && <OptimizationSheet group={selected.group} opt={selected.opt} master={data.master} connectors={data.measured_connectors} pending={pending} error={error} onChange={change}
      onGo={target => { setOpen(null); onOpenGroup(target) }}
      onClose={() => { const id = open; setOpen(null); requestAnimationFrame(() => document.getElementById(`opt-row-${id}`)?.focus()) }} />}
  </section>
}

function OptimizationGroup({ group, master, pending, onChange, onOpen }: { group: OptGroup; master: boolean; pending: boolean; onChange: (change: Change) => void; onOpen: (id: string) => void }) {
  const id = `opt-group-${group.id}`
  const paused = group.switchable && (!master || !group.on)
  return <div className="optimization-group" role="group" aria-labelledby={id}>
    <div className="optimization-group-head">
      <div><h4 id={id}>{group.name}</h4><p>{group.about}</p></div>
      {group.switchable && <input type="checkbox" className="switch" role="switch" aria-label={`${group.name}: all in this group`} checked={group.on} disabled={pending || !master} onChange={event => onChange({ target: 'group', id: group.id, on: event.target.checked })} />}
    </div>
    {group.credit && <p className="setting-note optimization-credit">{group.credit}</p>}
    <ul className="helper-rows optimization-rows">{group.optimizations.map(opt => {
      const line = headline(opt)
      const state = switchable(opt) ? (paused ? 'Paused' : opt.switch ? (opt.takes_effect === 'live' ? 'On' : 'On for new tabs') : 'Off') : KIND_LABEL[opt.kind]
      return <li key={opt.id} className={switchable(opt) && (paused || !opt.switch) ? 'is-off' : undefined}>
        <button type="button" id={`opt-row-${opt.id}`} className="helper-row optimization-row" aria-haspopup="dialog" onClick={() => onOpen(opt.id)}>
          <span><strong>{opt.name}</strong><small>{opt.summary}</small>
            <span className="optimization-meta"><span>{state}</span>{line && <span className={line.good ? 'is-good' : undefined}>{line.text}</span>}</span></span>
          <ChevronRight size={18} aria-hidden="true" /></button>
        {switchable(opt) && <input type="checkbox" className="switch" role="switch" aria-label={opt.name} data-ui={opt.name} checked={!!opt.switch} disabled={pending || paused} onChange={event => onChange({ target: 'optimization', id: opt.id, on: event.target.checked })} />}
      </li>
    })}</ul>
  </div>
}

function OptimizationSheet({ group, opt, master, connectors, pending, error, onChange, onGo, onClose }: {
  group: OptGroup; opt: Optimization; master: boolean; connectors: OptState['measured_connectors']; pending: boolean; error: string
  onChange: (change: Change) => void; onGo: (group: SettingsGroup) => void; onClose: () => void
}) {
  const modal = useModal(true, onClose)
  const id = useId()
  const paused = !master ? 'The master switch is off, so this is paused.' : group.switchable && !group.on ? `${group.name} is off, so this is paused.` : ''
  const connectorItems = opt.items.some(item => item.usage)
  const effect = opt.takes_effect === 'live' ? 'A change applies at once.' : opt.takes_effect === 'new-tabs' ? 'A change applies to tabs that start or restart after it. Open tabs keep what they started with.' : ''
  const place = switchable(opt) ? (opt.takes_effect === 'new-tabs' ? 'New tabs' : 'At once') : KIND_LABEL[opt.kind]
  return <dialog {...modal} className="sheet helper-sheet optimization-sheet" aria-labelledby={`${id}-title`} aria-describedby={`${id}-summary`}>
    <div className="sheet-heading"><h2 id={`${id}-title`}>{opt.name}</h2><button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button></div>
    <p className="optimization-place">{group.name} · {place}{opt.source ? ` · ${opt.source}` : ''}</p>
    <p id={`${id}-summary`} className="helper-purpose">{opt.description}</p>
    {switchable(opt) && <div className="optimization-switch">
      <label className="switch-row"><span><strong>Use {opt.name}</strong><small>{paused || effect}</small></span>
        <input type="checkbox" role="switch" checked={!!opt.switch} disabled={pending || !!paused} onChange={event => onChange({ target: 'optimization', id: opt.id, on: event.target.checked })} /></label>
    </div>}
    {/* The page behind the modal sheet is inert, so a failed change shows its error here (review round 1). */}
    {error && <p className="error optimization-error" role="alert">{error}</p>}
    {opt.settings_group && <button type="button" className="secondary optimization-go" onClick={() => onGo(opt.settings_group!)}>Open {SETTINGS_GROUPS.find(group => group.id === opt.settings_group)?.title ?? 'its'} settings<ChevronRight size={16} aria-hidden="true" /></button>}
    {opt.note && <p className="setting-note">{opt.note}</p>}

    {opt.items.length > 0 && <section className="optimization-section" aria-labelledby={`${id}-parts`}>
      <h3 id={`${id}-parts`}>{connectorItems ? 'Connectors' : 'What it changes'}</h3>
      {connectorItems && <p className="setting-note">Switch a connector off to leave it out of new tabs. Calls are from the last 30 days, in every agent tab on this server.</p>}
      <ul className="optimization-items">{opt.items.map(item => <li key={item.id}>
        <label className="switch-row"><span>
          <strong>{item.name}</strong>
          <small>{AGENT[item.agent]}{item.usage ? ` · ${item.usage.calls_30d.toLocaleString()} ${item.usage.calls_30d === 1 ? 'call' : 'calls'} in ${item.usage.sessions_30d.toLocaleString()} ${item.usage.sessions_30d === 1 ? 'tab' : 'tabs'}` : ''}{item.measured_tokens !== null ? ` · saves ${item.measured_tokens.toLocaleString()} tokens per turn (measured)` : ''}</small>
          <code>{item.mechanism}</code></span>
          {/* A connector item is "unplug this connector", so its switch shows the opposite: on = the connector stays in. */}
          <input type="checkbox" role="switch" aria-label={item.usage ? `${item.name} in new tabs` : undefined} checked={item.usage ? !item.switch : item.switch} disabled={pending || !opt.switch || !!paused}
            onChange={event => onChange({ target: 'item', id: item.id, on: item.usage ? !event.target.checked : event.target.checked })} /></label>
      </li>)}</ul>
    </section>}

    {opt.metrics.length > 0 && <section className="optimization-section" aria-labelledby={`${id}-results`}>
      <h3 id={`${id}-results`}>Results</h3>
      {opt.metrics.map(metric => <MetricBlock key={metric.id} metric={metric} since={opt.since} />)}
      <p className="setting-note">Measured from every turn on this server, not only tabs with this optimization. Other changes in the same days count too.</p>
    </section>}

    {connectorItems && connectors && <section className="optimization-section" aria-labelledby={`${id}-measured`}>
      <h3 id={`${id}-measured`}>What a connector costs</h3>
      <p className="setting-note">Measured on {day(connectors.measured_on)} with {connectors.agent_version}: one turn started at {connectors.base_tokens.toLocaleString()} tokens. Switching off:</p>
      <table className="optimization-table"><thead><tr><th scope="col">Connector</th><th scope="col">Tokens saved per turn</th></tr></thead>
        <tbody>{connectors.rows.map(row => <tr key={row.name}><th scope="row">{row.name}</th><td>{row.tokens.toLocaleString()} ({(row.tokens / connectors.base_tokens * 100).toFixed(row.tokens / connectors.base_tokens < .001 ? 2 : 1)}%)</td></tr>)}</tbody></table>
    </section>}

    {opt.not_covered.length > 0 && <section className="optimization-section" aria-labelledby={`${id}-limits`}>
      <h3 id={`${id}-limits`}>Good to know</h3>
      <ul className="optimization-limits">{opt.not_covered.map(text => <li key={text}>{text}</li>)}</ul>
    </section>}
    {opt.launches_7d !== null && <p className="setting-note">{opt.launches_7d ? `${opt.launches_7d} tabs started with it in the last 7 days.` : 'No tab has started with it in the last 7 days.'}</p>}
    <p className="visually-hidden" role="status">{pending ? 'Saving' : ''}</p>
    <button type="button" className="primary create-button" onClick={onClose}>Done</button>
  </dialog>
}

function MetricBlock({ metric, since }: { metric: OptMetric; since: string | null }) {
  const status = metric.status === 'ready' && metric.change_pct !== null ? null
    : metric.status === 'collecting' ? 'Collecting data. A result shows after 2 full days and 200 turns.'
      : metric.status === 'no-baseline' ? 'Not enough data from before the change to compare.' : 'Not measured yet.'
  return <div className="optimization-metric">
    <div className="optimization-metric-head">
      <h4>{metric.label}</h4>
      {status ? <p className="optimization-figure is-waiting">{metric.status === 'collecting' ? 'Collecting' : 'No result'}</p>
        : <p className={`optimization-figure${improved(metric) ? ' is-good' : ''}`}>{changeWords(metric)}</p>}
    </div>
    <Chart metric={metric} since={since} />
    <p className="setting-note">
      {metric.baseline && <>Before: {amount(metric, metric.baseline.value)}, {span(metric.baseline)}. </>}
      {metric.current && <>Since: {amount(metric, metric.current.value)}, {span(metric.current)}. </>}
      {status}
    </p>
    <DailyNumbers metric={metric} since={since} />
  </div>
}

/** 28 daily bars. Days before the change are grey, days after it are accent. A dashed line marks the baseline. */
function Chart({ metric, since }: { metric: OptMetric; since: string | null }) {
  const points = metric.series
  const values = points.map(point => point.value).filter((value): value is number => value !== null)
  if (!values.length) return null
  const max = Math.max(...values, metric.baseline?.value ?? 0) || 1
  const width = 280, height = 56, gap = 2, bar = (width - gap * (points.length - 1)) / points.length
  const start = since?.slice(0, 10)
  const base = metric.baseline ? height - metric.baseline.value / max * (height - 4) : null
  return <figure className="optimization-chart">
    <svg viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none" aria-hidden="true">
      {points.map((point, index) => point.value === null ? null : <rect key={point.day} className={start && point.day >= start ? 'after' : 'before'}
        x={index * (bar + gap)} width={bar} y={height - Math.max(1, point.value / max * (height - 4))} height={Math.max(1, point.value / max * (height - 4))} rx={1} />)}
      {base !== null && <line x1={0} x2={width} y1={base} y2={base} />}
    </svg>
    <figcaption><span>{day(points[0].day)}</span><span>{start ? `Change on ${day(start)}` : ''}</span><span>{day(points[points.length - 1].day)}</span></figcaption>
  </figure>
}

/** The chart's numbers as a table, for screen readers and for anyone who wants the exact values. */
function DailyNumbers({ metric, since }: { metric: OptMetric; since: string | null }) {
  const start = since?.slice(0, 10)
  const rows = metric.series.filter(point => point.value !== null)
  if (!rows.length) return null
  return <details className="optimization-days"><summary>Daily numbers</summary>
    <table className="optimization-table"><thead><tr><th scope="col">Day</th><th scope="col">{metric.unit === 'percent' ? 'Share' : 'Average'}</th><th scope="col">Turns</th></tr></thead>
      <tbody>{rows.slice().reverse().map(point => <tr key={point.day}><th scope="row">{day(point.day)}{start && point.day >= start ? '' : ' (before)'}</th><td>{amount(metric, point.value!)}</td><td>{point.n.toLocaleString()}</td></tr>)}</tbody></table>
  </details>
}
