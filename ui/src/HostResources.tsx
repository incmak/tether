import { Bone, Skeleton } from './Skeleton'
import { NoteBone } from './SettingBones'
import { rememberCount, rememberedCount } from './skeletonCounts'
import { useCallback, useEffect, useRef, useState } from 'react'
import type { Api } from './api'
import { errorText, SLOW_ANSWER } from './api'
import { usePolling } from './hooks'
import { LiveTerminal } from './Terminal'
import { ChevronRight, TriangleAlert } from 'lucide-react'
import type { Actions, Duplicate, Kills, Pressure } from './ResourceDetail'
import { ResourceDetail } from './ResourceDetail'
import { age, bytes } from './resourceFormat'
import { useNow } from './attention'

// 80 columns at the smallest terminal font (9 px) need about this many pixels.
const COMPACT_BELOW = 480

// The fields after pids come from the B1059 server; an older server leaves them out.
interface Group {
  kind: string; name: string; cpu_pct: number | null; cpu_limit: number | null
  mem_bytes: number | null; mem_limit: number | null; io_read: number; io_write: number; pids: number | null
  id?: string; category?: Category; oom_kills?: number | null; oom_recent?: Kills | null; pressure?: Pressure | null; duplicates?: Duplicate[]; actions?: Actions
}
type Category = 'guests' | 'me' | 'users' | 'docker' | 'system'
const CATEGORIES: [Category, string][] = [['guests', 'Guests'], ['me', 'You'], ['users', 'Other users'], ['docker', 'Docker'], ['system', 'System']]
const categoryOf = (group: Group): Category => group.category ?? (group.kind === 'lxc' ? 'guests' : group.kind === 'docker' ? 'docker' : group.kind === 'user' ? 'users' : 'system')
const idOf = (group: Group) => group.id ?? `${group.kind}:${group.name}`
const sum = (values: (number | null)[]) => values.some(value => value != null) ? values.reduce<number>((total, value) => total + (value ?? 0), 0) : null
/** What needs a look: near a memory limit, kills for lack of memory, and the same command many times. */
function warnings(groups: Group[]) {
  return groups.flatMap(group => {
    const parts: string[] = []
    if (group.mem_limit && group.mem_bytes != null && group.mem_bytes / group.mem_limit > 0.9) parts.push(`uses ${Math.round(group.mem_bytes / group.mem_limit * 100)}% of its ${bytes(group.mem_limit)} memory limit`)
    // Without the kernel log there are no times, only the count since the group started.
    const kills = group.oom_recent ? group.oom_recent.count : group.oom_kills
    const when = group.oom_recent ? `in the last 24 hours, ${kills === 1 ? '' : 'the last '}${age(group.oom_recent.last_at)} ago` : `since ${group.kind === 'lxc' ? 'the guest started' : 'it started'}`
    if (kills) parts.push(`${kills === 1 ? 'one process was' : `${kills} processes were`} killed for lack of memory ${when}`)
    for (const item of group.duplicates ?? []) parts.push(`${item.count} copies of one command use ${bytes(item.rss_bytes)}`)
    return parts.length ? [{ id: idOf(group), name: group.name, parts }] : []
  })
}
const TOP_ROWS = 3
/** The largest groups, plus each one that has a warning or is open. The rest stay behind "Show all". */
function shortList(rows: Group[], keep: Set<string>) {
  const short = rows.filter((group, index) => index < TOP_ROWS || keep.has(idOf(group)))
  return rows.length - short.length > 1 ? short : rows
}
interface Stats {
  host: { cpu_pct: number | null; cpus: number; mem_bytes: number | null; mem_total: number | null; disk_bytes: number | null; disk_total: number | null; load: number[]; uptime: number | null }
  // The server samples in the background (host_stats.py). collecting: no sample yet; failed: the newest sample failed.
  state?: 'collecting' | 'ready' | 'failed'; age_seconds?: number | null
  groups: Group[]; btop: boolean; glances?: boolean; actions?: boolean; processes?: { pid: number; name: string; cpu_pct: number }[]
}
const percent = (value: number | null) => value == null ? '—' : `${value.toFixed(1)}%`
const cpuUsage = (value: number | null, cores: number) => value == null ? '—' : `${(value / 100).toFixed(1)} cores · ${Math.round(value / cores)}%`
function Memory({ used, total, hostTotal }: { used: number | null; total: number | null; hostTotal: number | null }) {
  const ceiling = total ?? hostTotal
  return <><span>{bytes(used)} / {total == null ? 'unlimited' : bytes(total)}</span>{used != null && ceiling != null && ceiling > 0 && <div className="resource-meter" role="meter" aria-label={total == null ? "Memory used relative to host" : "Memory used"} aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.min(100, used / ceiling * 100)}><span style={{ width: `${Math.min(100, used / ceiling * 100)}%` }} /></div>}</>
}
const now = () => Date.now()
export function HostResources({ api, terminal }: { api: Api; terminal: boolean }) {
  const fetcher = useCallback((signal: AbortSignal) => api<Stats>('host-stats', undefined, signal, undefined, 30000), [api])
  const { data: answer, error, asOf, refresh } = usePolling(fetcher, 5000)
  const data = answer?.state === 'collecting' ? undefined : answer
  useNow()  // moves the age below while nothing else changes
  const sampled = age((asOf && error ? asOf : now()) / 1000 - (data?.age_seconds ?? 0))
  const old = (data?.age_seconds ?? 0) > 60
  const trouble = error || (data?.state === 'failed' ? 'The server could not measure again.' : '')
  const [openId, setOpenId] = useState<string | null>(null)
  const [full, setFull] = useState<Category[]>([])
  const alerts = data ? warnings(data.groups) : []
  const keep = new Set([...alerts.map(item => item.id), ...(openId ? [openId] : [])])
  const reveal = (id: string) => { setOpenId(id); requestAnimationFrame(() => document.getElementById(`resource-row-${id}`)?.focus()) }
  const groups = rememberedCount('resources.groups', 4, 12)
  useEffect(() => { if (data) rememberCount('resources.groups', data.groups.length) }, [data])
  const [shell, setShell] = useState<string | null>(null)
  const [showTerminal, setShowTerminal] = useState(false)
  const [busy, setBusy] = useState(false)
  const [shellError, setShellError] = useState('')
  const monitor = useRef<{ live: boolean; pane: string | null; compact: boolean }>({ live: true, pane: null, compact: false })
  const section = useRef<HTMLElement>(null)
  useEffect(() => {
    const own = monitor.current
    own.live = true
    return () => {
      own.live = false
      if (own.pane) void api('side-shell/end', { pane: own.pane }).catch(() => {})
    }
  }, [api])
  async function open() {
    setBusy(true); setShellError('')
    try {
      // btop needs 80 columns for every box. A narrow screen gets its CPU and process boxes (60 columns) at a readable font.
      const compact = (section.current?.clientWidth ?? 0) < COMPACT_BELOW
      const own = monitor.current
      const keep = own.pane && own.compact === compact ? shell : null
      if (own.pane && !keep) void api('side-shell/end', { pane: own.pane }).catch(() => {})
      const pane = (await api<{ pane: string }>('side-shell', { program: 'btop', pane: keep, compact })).pane
      if (!monitor.current.live) { void api('side-shell/end', { pane }).catch(() => {}); return }
      own.pane = pane; own.compact = compact
      setShell(pane); setShowTerminal(true)
    } catch (failure) { if (monitor.current.live) setShellError(errorText(failure)) } finally { if (monitor.current.live) setBusy(false) }
  }
  return <section ref={section} className="settings-group host-resources" aria-labelledby="settings-resources">
    <div className="resource-heading"><h3 id="settings-resources">Resources</h3>{data?.btop && terminal && <button type="button" className="secondary" disabled={busy} onClick={() => showTerminal ? setShowTerminal(false) : void open()}>{showTerminal ? 'Back to resources' : busy ? 'Opening…' : 'Open btop'}</button>}</div>
    {data ? (trouble || old) && <p className="setting-note" role="status">{trouble} These figures are {sampled} old.</p>
      : error && <p className={error === SLOW_ANSWER ? 'setting-note' : 'error'} role={error === SLOW_ANSWER ? 'status' : 'alert'}>{error} Tether keeps trying.</p>}{shellError && <p className="error" role="alert">{shellError}</p>}
    {showTerminal && shell ? <div className="resources-terminal"><LiveTerminal paneId={shell} onChat={() => setShowTerminal(false)} shell fixed /></div> : data ? <>
      <dl className="resource-summary"><div><dt>CPU</dt><dd>{data.host.cpu_pct == null ? '—' : `${Math.round(data.host.cpu_pct)}% of ${data.host.cpus} cores`}</dd></div><div><dt>Memory</dt><dd>{bytes(data.host.mem_bytes)}<small> / {bytes(data.host.mem_total)}</small></dd></div><div><dt>Disk</dt><dd>{bytes(data.host.disk_bytes)}<small> / {bytes(data.host.disk_total)}</small></dd></div></dl>
      <p className="setting-note">Load {data.host.load.map(n => n.toFixed(2)).join(' · ') || '—'} · Uptime {data.host.uptime == null ? '—' : age(now() / 1000 - data.host.uptime)}</p>
      {alerts.length > 0 && <ul className="resource-warnings" aria-label="Warnings">{alerts.map(item => <li key={item.id}>
        <button type="button" className="resource-warning" onClick={() => reveal(item.id)}><TriangleAlert size={14} aria-hidden="true" />
          <span><strong>{item.name}</strong> {item.parts.join('; ')}.</span><ChevronRight size={14} aria-hidden="true" /></button></li>)}</ul>}
      <table className="resource-table"><caption className="sr-only">Host groups by kind, largest memory first. Open a group to see its processes. CPU shows cores used and the share of the CPU limit or host cores. Memory excludes file cache the kernel can free.</caption><thead><tr><th scope="col">Group</th><th scope="col">CPU</th><th scope="col" title="Excludes file cache the kernel can free">Memory</th></tr></thead>
        {CATEGORIES.map(([category, title]) => {
          const rows = data.groups.filter(group => categoryOf(group) === category).sort((a, b) => (b.mem_bytes ?? -1) - (a.mem_bytes ?? -1) || a.name.localeCompare(b.name))
          if (!rows.length) return null
          const short = shortList(rows, keep), all = full.includes(category), shown = all ? rows : short
          const cpu = sum(rows.map(group => group.cpu_pct)), memory = sum(rows.map(group => group.mem_bytes))
          return <tbody key={category}>
            <tr className="resource-category"><th scope="rowgroup" colSpan={3}><div><span>{title}</span><small>{rows.length > 1 && `${rows.length} · `}{cpu == null ? '—' : `${(cpu / 100).toFixed(1)} cores`} · {bytes(memory)}</small></div></th></tr>
            {shown.flatMap(group => { const id = idOf(group), expanded = openId === id, detail = `resource-detail-${id.replace(/[^\w-]/g, '_')}`
              return [<tr key={id} className={expanded ? 'open' : undefined}>
                <th scope="row"><button type="button" id={`resource-row-${id}`} className="resource-open" aria-expanded={expanded} aria-controls={expanded ? detail : undefined} onClick={() => setOpenId(expanded ? null : id)}>
                  <ChevronRight size={14} aria-hidden="true" className="resource-chevron" /><span className="resource-name" title={group.name}>{group.name}</span></button></th>
                <td className="resource-cpu" title={`${group.cpu_limit ?? data.host.cpus} CPU cores allowed`}>{cpuUsage(group.cpu_pct, group.cpu_limit ?? data.host.cpus)}</td>
                <td className="resource-memory"><Memory used={group.mem_bytes} total={group.mem_limit} hostTotal={data.host.mem_total} /></td>
              </tr>, expanded && <tr key={`${id}:detail`} className="resource-detail"><td colSpan={3} id={detail}>
                <ResourceDetail api={api} id={id} name={group.name} actionsOn={!!data.actions} onChanged={() => void refresh()} /></td></tr>] })}
            {short.length < rows.length && <tr className="resource-more"><td colSpan={3}><button type="button" className="list-more" aria-expanded={all} onClick={() => setFull(old => all ? old.filter(item => item !== category) : [...old, category])}>{all ? 'Show fewer' : `Show all ${rows.length}`}<span className="sr-only"> in {title}</span></button></td></tr>}
          </tbody>
        })}
      </table>
      {!data.groups.length && <p className="setting-note">No cgroup v2 groups found.</p>}
      {data.glances && <div className="glances-extras"><h3>Glances detected</h3>{data.processes?.length ? <ul>{data.processes.map(process => <li key={process.pid}><span>{process.name}</span><span>{percent(process.cpu_pct)}</span></li>)}</ul> : <p className="setting-note">No process samples available.</p>}</div>}
    </> : (!error || error === SLOW_ANSWER) && <Skeleton label="Loading resources…"><div aria-hidden="true"><dl className="resource-summary">{['CPU', 'Memory', 'Disk'].map(name => <div key={name}><dt>{name}</dt><dd><Bone w="70%" /><small><Bone w="45%" /></small></dd></div>)}</dl><NoteBone lines={1} phone={0} />
      <table className="resource-table"><thead><tr><th>Group</th><th>CPU</th><th>Memory</th></tr></thead><tbody>{Array.from({ length: groups }, (_, index) => <tr key={index}>
        <th><span className="resource-kind"><Bone w="3em" /></span><span className="resource-name"><Bone w={index % 2 ? '60%' : '80%'} /></span></th><td><Bone w="70%" /></td><td><Bone w="60%" /></td></tr>)}</tbody></table></div></Skeleton>}
  </section>
}
