import { Spinner } from './Skeleton'
import { useCallback, useEffect, useEffectEvent, useState } from 'react'
import { SelectMenu } from './SelectMenu'
import { errorText } from './api'
import type { Api, SavedAccount, SavedAccounts, UsageAccount } from './api'
import { usePolling } from './hooks'
import { useHost } from './host'
import { LoginLink } from './LoginLink'
import { CopyButton } from './Messages'

type LoginState = { phase: 'idle' | 'waiting_code' | 'waiting_browser' | 'saving' | 'done' | 'failed'; url: string | null; user_code: string | null; message: string; account: UsageAccount | null; cleanup?: boolean }

// With ccswap on the server, "Add account" signs in inside a private folder and saves the new account for switching.
// The account in use stays in use. Without ccswap, a sign-in replaces the login of every session (the old flow).
export function AccountLogin({ agent, api, account, onDone }: { agent: 'claude' | 'codex'; api: Api; account?: UsageAccount | null; onDone: () => void }) {
  const host = useHost()
  const fetcher = useCallback((signal: AbortSignal) => api<LoginState>(`login/state?agent=${agent}`, undefined, signal), [api, agent])
  const { data, error: pollError, refresh } = usePolling(fetcher, 1500)
  const [state, setState] = useState<LoginState>()
  const [choosing, setChoosing] = useState(false)
  const [method, setMethod] = useState('claudeai')
  const [email, setEmail] = useState('')
  const [code, setCode] = useState('')
  const [token, setToken] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [note, setNote] = useState('')
  const [listKey, setListKey] = useState(0)
  const [previousData, setPreviousData] = useState(data)
  if (data !== previousData) { setPreviousData(data); if (data) setState(data) }
  const [saved, setSaved] = useState<SavedAccount[]>([])
  const [canSave, setCanSave] = useState(false)
  const onList = useCallback((list: SavedAccount[], available: boolean) => { setSaved(list); setCanSave(available) }, [])
  // A finished sign-in changes the saved list and maybe whose limits the sheet shows.
  // Only a sign-in that ends while this view is open counts: the server keeps the last result after it ends.
  const [previousPhase, setPreviousPhase] = useState(state?.phase)
  const [finished, setFinished] = useState(0)
  if (state?.phase !== previousPhase) { setPreviousPhase(state?.phase); if (previousPhase && state?.phase === 'done') { setListKey(key => key + 1); setFinished(count => count + 1) } }
  const finish = useEffectEvent(onDone)
  useEffect(() => { if (finished) finish() }, [finished])
  const active = state?.phase === 'waiting_code' || state?.phase === 'waiting_browser' || state?.phase === 'saving'
  const current = state?.phase === 'done' && !canSave ? state.account : account
  const name = agent === 'claude' ? 'Claude' : 'Codex'
  const usesToken = canSave && agent === 'claude' && method === 'token'
  async function run(action: 'start' | 'code' | 'cancel') {
    setPending(true); setError(''); setNote('')
    try {
      const body = action === 'start' ? { agent, ...(agent === 'claude' ? { method, email } : {}), ...(canSave ? { mode: 'add' } : {}) } : action === 'code' ? { agent, code } : { agent }
      setState(await api<LoginState>(`login/${action}`, body)); setChoosing(false)
      if (action === 'code') setCode('')
      await refresh()
    } catch (failure) { setError(errorText(failure)) } finally { setPending(false) }
  }
  async function addToken() {
    setPending(true); setError(''); setNote('')
    try {
      const before = new Set(saved.map(item => item.number))
      const list = await api<SavedAccounts>('accounts/add-token', { agent, token, email })
      const added = list[agent].find(item => !before.has(item.number))
      setToken(''); setEmail(''); setChoosing(false); setListKey(key => key + 1)
      setNote(added ? `Added ${added.email ?? `account ${added.number}`}. Press Use to switch to it.` : 'Saved. The token of that account is updated.')
    } catch (failure) { setError(errorText(failure)) } finally { setPending(false) }
  }
  const methods = [{ value: 'claudeai', label: 'Claude subscription' }, ...(canSave ? [] : [{ value: 'console', label: 'Anthropic Console' }]), { value: 'sso', label: 'SSO' }, ...(canSave ? [{ value: 'token', label: 'Setup token or API key' }] : [])]
  const close = () => { setChoosing(false); setToken(''); setError('') }
  return <div className="account-login">
    {!active && !choosing && <SavedList key={listKey} agent={agent} api={api} loadedAtStart={listKey > 0} onList={onList} onDone={onDone} />}
    {current && (!listed(saved) || !saved.some(item => item.active)) && <p className="usage-account">{[current.email, current.plan && `${current.plan} plan`].filter(Boolean).join(' · ')}</p>}
    {!active && !choosing && <button type="button" className="secondary" disabled={pending || !state} onClick={() => { setChoosing(true); setNote(''); if (canSave && method === 'console') setMethod('claudeai') }}>{canSave ? 'Add account' : listed(saved) ? 'Sign in to another account' : 'Switch account'}</button>}
    {choosing && <form aria-label={canSave ? `Add a ${name} account` : `Sign in to ${name}`} onSubmit={event => { event.preventDefault(); if (usesToken) void addToken(); else void run('start') }}>
      {canSave
        ? <p className="login-warning">Sign in to another {name} account. Tether saves it, so you can switch to it later.{account?.email ? ` ${account.email} stays in use.` : ''}</p>
        : <p className="login-warning">Switching signs in every {name} session on {host} to the new account.{agent === 'codex' ? ' Codex signs out the current account when the sign-in starts, also if you cancel.' : ''} Running jobs, such as codex exec lanes, can fail when they next refresh their sign-in. Switch when no long job runs.</p>}
      {agent === 'claude' && <>
        <label htmlFor={`${agent}-login-method`}>Sign-in method</label>
        <SelectMenu id={`${agent}-login-method`} value={method} disabled={pending} onChange={setMethod} options={methods} />
        {usesToken && <>
          <label htmlFor="claude-login-token">Setup token or API key</label>
          <input id="claude-login-token" type="password" autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={4096} value={token} disabled={pending} aria-describedby="claude-login-token-hint" onChange={event => setToken(event.target.value)} />
          <p id="claude-login-token-hint" className="hint">Run <code>claude setup-token</code> on any computer, or copy a key from the Anthropic Console. Tether gives it to ccswap and does not keep it.</p>
        </>}
        <label htmlFor={`${agent}-login-email`}>{usesToken ? 'Account email (optional)' : 'Email (optional)'}</label>
        <input id={`${agent}-login-email`} type="email" autoComplete="email" maxLength={320} value={email} disabled={pending} onChange={event => setEmail(event.target.value)} />
      </>}
      <div className="sheet-buttons"><button type="button" className="secondary" disabled={pending} onClick={close}>Cancel</button>
        <button className="primary" disabled={pending || (usesToken && !token.trim())}>{pending ? (usesToken ? 'Saving…' : 'Starting…') : usesToken ? 'Save account' : 'Start sign-in'}</button></div>
    </form>}
    {active && <>
      {state.phase === 'saving'
        ? <p className="hint login-saving" role="status"><Spinner /> {state.message || 'Saving the account…'}</p>
        : state.message && <p className="hint" role="status">{state.message}</p>}
      {state.phase !== 'saving' && state.url && <LoginLink url={state.url} label={`Open ${name} sign-in`} />}
      {agent === 'claude' && state.phase === 'waiting_code' && <form onSubmit={event => { event.preventDefault(); void run('code') }}>
        <label htmlFor="claude-login-code">Sign-in code</label>
        <input id="claude-login-code" type="password" autoComplete="off" autoCapitalize="none" spellCheck={false} value={code} maxLength={2000} disabled={pending} onChange={event => setCode(event.target.value)} />
        <button className="primary" disabled={pending || !code.trim()}>Submit code</button>
      </form>}
      {agent === 'codex' && state.phase !== 'saving' && state.user_code && <div className="login-device"><code>{state.user_code}</code><CopyButton text={state.user_code} label="Copy code" className="copy-chip" wide /></div>}
      {state.phase !== 'saving' && <button type="button" className="secondary" disabled={pending} onClick={() => void run('cancel')}>Cancel</button>}
    </>}
    {state?.message && !active && !choosing && <p className={state.phase === 'failed' ? 'error' : 'hint'} role={state.phase === 'failed' ? 'alert' : 'status'}>{state.message}</p>}
    {/* A private sign-in folder that the server could not delete yet: retrying is the same request as Cancel. */}
    {state?.cleanup && !active && !choosing && <button type="button" className="secondary" disabled={pending} onClick={() => void run('cancel')}>{pending ? 'Cleaning up…' : 'Clean up'}</button>}
    {note && <p className="hint" role="status">{note}</p>}
    {(error || pollError) && <p className="error" role="alert">{error || pollError}</p>}
  </div>
}

// The list shows when there is an account to switch to, also a single saved account that is not in use.
const listed = (list: SavedAccount[]) => list.length > 1 || list.some(account => !account.active)
const pct = (account: SavedAccount, label: string) => account.windows.find(window => window.label === label)?.percent

// Accounts saved with ccswap on the server. "Use" makes one the active account for every session of that agent.
function SavedList({ agent, api, loadedAtStart, onList, onDone }: { agent: 'claude' | 'codex'; api: Api; loadedAtStart: boolean; onList: (list: SavedAccount[], available: boolean) => void; onDone: () => void }) {
  const host = useHost()
  const [list, setList] = useState<SavedAccount[]>([])
  const [confirm, setConfirm] = useState<SavedAccount | null>(null)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [note, setNote] = useState('')
  const [available, setAvailable] = useState(false)
  // After an add, the server's snapshot is fresh: show it without another "Load".
  const [loaded, setLoaded] = useState(loadedAtStart)
  const name = agent === 'claude' ? 'Claude' : 'Codex'
  const show = useCallback((data: SavedAccounts) => { const next = data.available ? data[agent] : []; setAvailable(data.available); setList(next); onList(next, data.available) }, [agent, onList])
  useEffect(() => { void api<SavedAccounts>('accounts').then(show, () => {}) }, [api, show])
  async function use(account: SavedAccount) {
    setPending(true); setError(''); setNote('')
    try {
      show(await api<SavedAccounts>('accounts/switch', { agent, number: account.number }))
      setConfirm(null); setNote(agent === 'codex' ? `Now using ${account.email}. Restart Codex panes to use it.` : `Now using ${account.email}. Running Claude sessions switch on their next request.`)
      onDone()
    } catch (failure) { setError(errorText(failure)) } finally { setPending(false) }
  }
  async function refresh() {
    setPending(true); setError('')
    try { show(await api<SavedAccounts>('accounts/refresh', { agent })); setLoaded(true) }
    catch (failure) { setError(errorText(failure)) } finally { setPending(false) }
  }
  if (!available) return null
  return <div className="saved-accounts">
    {!loaded && <><button type="button" className="secondary" disabled={pending} onClick={() => void refresh()}>{pending ? <><Spinner /> Loading…</> : 'Load saved accounts'}</button>
      <p className="hint">Loading can refresh the sign-in that running jobs use.</p></>}
    {loaded && !listed(list) && <p className="hint">No other saved {name} accounts.</p>}
    {listed(list) && <ul aria-label={`Saved ${name} accounts`}>{list.map(account => {
      const week = pct(account, '7d'), five = pct(account, '5h')
      return <li key={account.number} className={account.active ? 'active' : undefined}>
        <span className="saved-who"><strong>{account.email ?? `Account ${account.number}`}</strong>
          <small>{[account.org && account.org !== `${account.email}'s Organization` ? account.org : account.plan, week != null && `week ${Math.round(week)}%`, five != null && `5-hour ${Math.round(five)}%`].filter(Boolean).join(' · ')}</small></span>
        {account.active ? <span className="saved-badge">In use</span>
          : <button type="button" className="secondary" disabled={pending || account.disabled} aria-label={`Use ${account.email ?? `account ${account.number}`}`} onClick={() => { setConfirm(account); setError(''); setNote('') }}>Use</button>}
      </li>})}</ul>}
    {confirm && <div className="saved-confirm" role="group" aria-label="Confirm switch">
      <p className="login-warning">Switch every {name} session on {host} to {confirm.email}?{agent === 'codex' ? ' Codex panes need a restart to use it.' : ' Running sessions switch on their next request.'}{(pct(confirm, '7d') ?? 0) >= 90 ? ` This account has used ${Math.round(pct(confirm, '7d')!)}% of its weekly limit.` : ''}</p>
      <div className="sheet-buttons"><button type="button" className="secondary" disabled={pending} onClick={() => setConfirm(null)}>Cancel</button><button type="button" className="primary" disabled={pending} onClick={() => void use(confirm)}>{pending ? 'Switching…' : 'Switch'}</button></div>
    </div>}
    {note && <p className="hint" role="status">{note}</p>}
    {error && <p className="error" role="alert">{error}</p>}
  </div>
}
