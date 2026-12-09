import { useCallback, useId, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { errorText } from './api'
import type { Api } from './api'
import { withApproval } from './approval'
import { usePolling } from './hooks'
import { NoteBone, SettingSkeleton, SwitchBone } from './SettingBones'
import { MAX_USD, MIN_USD, parseUsd, perDay, raisesSpend, spendText, whole } from './spendLimits'
import type { LimitScope, RouteLimit, RouteSpend, SpendLimitsState } from './spendLimits'
import './SpendLimits.css'

export function SpendLimits({ api }: { api: Api }) {
  // Spend grows while paid tabs run: read it again each minute.
  const fetcher = useCallback((signal: AbortSignal) => api<SpendLimitsState>('roles', undefined, signal), [api])
  const { data, error, loading, refresh } = usePolling(fetcher, 60_000)
  if (!data) {
    if (loading) return <SettingSkeleton label="Loading spend limits"><SwitchBone /><NoteBone /><SwitchBone /></SettingSkeleton>
    return <div className="spend-limits">
      <p className="error" role="alert">Tether could not read the spend limits. {error}</p>
      <button type="button" className="secondary" onClick={() => void refresh()}>Try again</button>
    </div>
  }
  const routes = data.paid_signins.filter(route => data.spend[route])
  return <div className="spend-limits">
    <p className="setting-note">At the limit, new paid launches pause until midnight, Tether time. Tabs that already run go on. Raising a limit or turning it off asks for your passkey.</p>
    {routes.length === 0 && <p className="setting-note">No paid sign-ins on this server.</p>}
    {routes.map(route => <RouteLimitForm key={route} api={api} route={route} row={data.spend[route]} onSaved={refresh} />)}
    {error && <p className="error" role="alert">Tether could not read the spend again. The figures above may be old. {error}</p>}
  </div>
}

function RouteLimitForm({ api, route, row, onSaved }: { api: Api; route: string; row: RouteSpend; onSaved: () => Promise<void> }) {
  const id = useId()
  const input = useRef<HTMLInputElement>(null)
  // A draft only while Mak edits: else the form shows the server's values, also after a refresh.
  const [draft, setDraft] = useState<{ on: boolean; amount: string } | null>(null)
  const [scope, setScope] = useState<LimitScope>('today')
  const [pending, setPending] = useState(false)
  const [checked, setChecked] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const on = draft?.on ?? row.limit
  const amount = draft?.amount ?? String(row.limit_usd)
  const parsed = parseUsd(amount)
  const usd = on ? parsed : (parsed ?? row.limit_usd)
  const next = usd === null ? null : { limit: on, usd }
  const now = { limit: row.limit, usd: row.limit_usd }
  const differs = (limit: RouteLimit) => next !== null && (next.limit !== limit.limit || next.usd !== limit.usd)
  const changed = draft !== null && (differs(now) || (scope === 'every-day' && !!row.every_day && differs(row.every_day)))
  const canSave = draft !== null && (next === null || changed)  // an amount out of range shows its error on Save
  const asks = next !== null && raisesSpend(row, next, scope)
  const invalid = checked && on && parsed === null
  const percent = row.limit && !row.unknown ? Math.min(100, Math.round(row.usd / row.limit_usd * 100)) : null

  function edit(change: Partial<{ on: boolean; amount: string }>) {
    setDraft({ on, amount, ...change }); setError(''); setNotice('')
  }

  async function send(body: { route: string; limit: boolean; usd: number; scope: LimitScope }, done: string) {
    setPending(true); setError(''); setNotice('')
    try {
      await withApproval(api, 'roles', 'spend-raise', body)
      setNotice(done)
    } catch (failure) {
      // A cancelled passkey check or a refusal changes nothing: show the saved values again.
      setError(errorText(failure))
    } finally {
      setDraft(null); setChecked(false); setPending(false)
      await onSaved()
    }
  }

  function save(event: FormEvent) {
    event.preventDefault()
    setChecked(true)
    if (next === null) { input.current?.focus(); return }
    const text = next.limit ? `${whole(next.usd)}` : 'no limit'
    void send({ route, limit: next.limit, usd: next.usd, scope },
      scope === 'today' ? `Saved: ${text} for today. ${row.every_day ? perDay(row.every_day) : perDay(now)} again from midnight.` : `Saved: ${next.limit ? perDay(next) : 'no daily limit'}.`)
  }

  const headId = `${id}-head`, hintId = `${id}-hint`, errorId = `${id}-error`, scopeId = `${id}-scope`
  return <section className="spend-route" aria-labelledby={headId}>
    <div className="spend-route-head">
      <h3 id={headId}>{row.name}</h3>
      {row.paused && <span className="badge danger">Paused</span>}
    </div>
    <p className="spend-route-spent">{spendText(row)}{row.requests > 0 && !row.unknown && <span> · {row.requests} {row.requests === 1 ? 'request' : 'requests'}</span>}</p>
    {percent !== null && <span className={`meter-bar ${percent >= 100 ? 'high' : percent >= 80 ? 'warn' : ''}`} aria-hidden="true"><span style={{ width: `${percent}%` }} /></span>}
    {row.paused && row.reason && <p className="provider-warning">{row.reason}</p>}
    {!row.paused && row.unknown && <p className="provider-warning">{row.unknown}</p>}
    {row.every_day && <div className="spend-route-today">
      <p className="setting-note">Today only: {row.limit ? whole(row.limit_usd) : 'no limit'}. Back to {perDay(row.every_day)} at midnight, Tether time.</p>
      <button type="button" className="secondary sm" disabled={pending}
        onClick={() => void send({ route, limit: row.every_day!.limit, usd: row.every_day!.usd, scope: 'every-day' }, `Saved: ${perDay(row.every_day!)}.`)}>
        Back to {perDay(row.every_day)} now<span className="visually-hidden"> for {row.name}</span>
      </button>
    </div>}
    <form onSubmit={save} noValidate>
      <label className="switch-row">
        <span><strong>Limit on<span className="visually-hidden"> for {row.name}</span></strong><small>{on ? 'New paid launches pause at the limit.' : 'Tether counts the spend but does not pause launches.'}</small></span>
        <input type="checkbox" role="switch" checked={on} disabled={pending} onChange={event => edit({ on: event.target.checked })} />
      </label>
      <div className="spend-route-amount">
        <label htmlFor={`${id}-usd`}>Daily limit<span className="visually-hidden"> for {row.name}</span>, in US dollars</label>
        <div className="text-field spend-route-usd">
          <span aria-hidden="true">$</span>
          <input ref={input} id={`${id}-usd`} type="text" inputMode="decimal" autoComplete="off" spellCheck={false} value={amount}
            disabled={pending || !on} aria-invalid={invalid || undefined} aria-describedby={invalid ? errorId : undefined}
            onChange={event => edit({ amount: event.target.value })} />
        </div>
        {invalid && <p id={errorId} className="error">Enter an amount from {whole(MIN_USD)} to {whole(MAX_USD)}.</p>}
      </div>
      <fieldset className="choice spend-route-scope" disabled={pending} aria-describedby={scopeId}>
        <legend>For<span className="visually-hidden"> {row.name}</span></legend>
        <div className="segmented">
          <label><input type="radio" name={`${id}-scope`} value="today" checked={scope === 'today'} onChange={() => { setScope('today'); setNotice('') }} /><span>Today only</span></label>
          <label><input type="radio" name={`${id}-scope`} value="every-day" checked={scope === 'every-day'} onChange={() => { setScope('every-day'); setNotice('') }} /><span>Every day</span></label>
        </div>
        <p id={scopeId} className="setting-note">{scope === 'today' ? `From midnight, Tether time: ${perDay(row.every_day ?? now)}.` : 'Stays until you change it. It ends a today-only limit.'}</p>
      </fieldset>
      <div className="spend-route-actions">
        <button className="primary" disabled={pending || !canSave} aria-describedby={changed ? hintId : undefined}>
          {pending ? 'Saving…' : 'Save'}<span className="visually-hidden"> {row.name} limit</span>
        </button>
        {changed && next !== null && <span id={hintId} className="setting-note">{asks ? 'Asks for your passkey.' : 'No passkey needed: this lowers the limit.'}</span>}
      </div>
    </form>
    {error && <p className="error" role="alert">{error}</p>}
    {notice && <p className="setting-note" role="status">{notice}</p>}
  </section>
}
