import { useEffect, useId, useRef, useState } from 'react'
import { ChevronRight } from 'lucide-react'
import { errorText } from './api'
import { withApproval } from './approval'
import type { AntigravityProvider, Api } from './api'
import { FoundryTag } from './CodexProvider'
import { useHost } from './host'
import './AntigravityProvider.css'

const CHANGED = 'tether:antigravity-provider'
const PROVIDERS = { google: 'Google sign-in', gemini: 'Gemini API key' } as const

function useAntigravityProvider(api: Api, refresh = 0) {
  const [data, setData] = useState<AntigravityProvider | null>(null)
  const [loadError, setLoadError] = useState('')
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    const changed = (event: Event) => {
      controller.abort()
      setData((event as CustomEvent<AntigravityProvider>).detail)
      setLoadError('')
    }
    window.addEventListener(CHANGED, changed)
    void api<AntigravityProvider>('antigravity-provider', undefined, controller.signal).then(
      result => { if (!controller.signal.aborted) setData(result) },
      failure => { if (!controller.signal.aborted) setLoadError(errorText(failure)) },
    )
    return () => { controller.abort(); window.removeEventListener(CHANGED, changed) }
  }, [api, attempt, refresh])
  return { data, loadError, retry: () => { setLoadError(''); setAttempt(value => value + 1) } }
}

type LaunchAgent = 'claude' | 'codex' | 'antigravity'

export function ShellStartOptions({ api, ready, disabled, onStart }: {
  api: Api; ready: boolean; disabled: boolean; onStart: (agent: LaunchAgent) => void
}) {
  const { data } = useAntigravityProvider(api)
  if (!ready) return null
  return <div className="start-options">
    <button disabled={disabled} onClick={() => onStart('claude')}>Start Claude<ChevronRight size={16} /></button>
    <button disabled={disabled} onClick={() => onStart('codex')}><span>Start Codex<FoundryTag api={api} /></span><ChevronRight size={16} /></button>
    {data?.agy_installed && <button className="antigravity-start" disabled={disabled} onClick={() => onStart('antigravity')}>
      <span>Start Antigravity{data.provider === 'gemini' && <span className="provider-tag"> · API key</span>}</span><ChevronRight size={16} />
    </button>}
  </div>
}

type Change = { provider: AntigravityProvider['provider'] } | { key: string } | { clear: true }

// The switch in Plan usage, beside the Claude and Codex accounts.
export function AntigravityProviderSwitch({ api, refresh = 0 }: { api: Api; refresh?: number }) {
  const host = useHost()
  const { data, loadError, retry } = useAntigravityProvider(api, refresh)
  const [key, setKey] = useState('')
  const [editing, setEditing] = useState(false)
  const [removing, setRemoving] = useState(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const radioName = useId()
  const keyId = useId()
  const errorId = useId()
  const input = useRef<HTMLInputElement>(null)
  const replace = useRef<HTMLButtonElement>(null)
  const remove = useRef<HTMLButtonElement>(null)
  const restoreFocus = useRef<'input' | 'replace' | null>(null)
  const errorLine = useRef<HTMLParagraphElement>(null)
  const confirm = useRef<HTMLDivElement>(null)
  // Plan usage scrolls: show an error or the removal question that opens below the fold. Focus stays where it is.
  useEffect(() => { if (error) errorLine.current?.scrollIntoView({ block: 'nearest' }) }, [error])
  useEffect(() => { if (removing) confirm.current?.scrollIntoView({ block: 'nearest' }) }, [removing])

  useEffect(() => {
    const target = restoreFocus.current === 'input' ? input.current : restoreFocus.current === 'replace' ? replace.current : null
    if (target) { target.focus(); restoreFocus.current = null }
  }, [data?.key_set, editing])

  async function change(body: Change) {
    if (pending) return
    setPending(true)
    setError('')
    try {
      // The Gemini API key makes every new Antigravity tab paid, so the server asks for your passkey (B1223).
      const result = 'provider' in body && body.provider === 'gemini'
        ? await withApproval<AntigravityProvider>(api, 'antigravity-provider', 'spend-raise', body)
        : await api<AntigravityProvider>('antigravity-provider', body, undefined, undefined, 20_000)
      if ('key' in body || 'clear' in body) {
        restoreFocus.current = result.key_set ? 'replace' : 'input'
        setKey('')
        setEditing(false)
        setRemoving(false)
      }
      window.dispatchEvent(new CustomEvent(CHANGED, { detail: result }))
    } catch (failure) { setError(errorText(failure)) }
    finally { setPending(false) }
  }

  function edit(open: boolean) {
    restoreFocus.current = open ? 'input' : 'replace'
    setEditing(open)
    setRemoving(false)
    setKey('')
    setError('')
  }

  return <div className="antigravity-provider">
    {data ? <>
      {data.account_warning && <p className="provider-warning" role="alert">{data.account_warning}</p>}
      <fieldset className="choice" aria-busy={pending}>
        <legend>Sign-in for new Antigravity tabs</legend>
        <div className="segmented">{(['google', 'gemini'] as const).map(provider =>
          <label key={provider}>
            <input type="radio" name={radioName} value={provider} checked={data.provider === provider}
              disabled={provider === 'gemini' && !data.key_set && data.provider !== 'gemini'} aria-disabled={pending || undefined}
              onChange={() => void change({ provider })} />
            <span>{PROVIDERS[provider]}</span>
          </label>
        )}</div>
        <p className="hint">{data.provider === 'gemini'
          ? `New Antigravity tabs on ${host} use the Gemini API key. Google bills the key's project. Running tabs keep their sign-in.`
          : 'New Antigravity tabs use your Google sign-in. Running tabs keep their credential.'}</p>
        {data.launch_mode && <p className="hint agy-launch-mode">{data.launch_mode === 'auto'
          ? 'New Antigravity tabs start in Auto mode.'
          : `New Antigravity tabs start in Default mode (${data.sandbox_reason || 'terminal sandbox unavailable'}).`}</p>}
      </fieldset>
      {data.key_set && <div className="agy-key-saved">
        <p className="hint" role="status">A key is saved on this server.</p>
        <div className="agy-key-actions">
          <button type="button" className="secondary" ref={replace} disabled={pending || editing || removing} onClick={() => edit(true)}>Replace</button>
          <button type="button" className="secondary" ref={remove} disabled={pending || editing} aria-expanded={removing}
            onClick={() => { setRemoving(!removing); setError('') }}>Remove key</button>
        </div>
        {removing && <div ref={confirm} className="agy-key-confirm" role="group" aria-label="Confirm key removal">
          <p className="hint">Remove the saved key and use Google sign-in for new tabs?</p>
          <div className="agy-key-actions">
            <button type="button" className="danger" aria-disabled={pending || undefined} onClick={() => void change({ clear: true })}>Confirm removal</button>
            <button type="button" className="secondary" disabled={pending} onClick={() => {
              remove.current?.focus()
              setRemoving(false)
              setError('')
            }}>Cancel</button>
          </div>
        </div>}
      </div>}
      {(!data.key_set || editing) && !removing && <form className="agy-key-form" aria-busy={pending} onSubmit={event => {
        event.preventDefault()
        if (key.trim()) void change({ key })
      }}>
        <label htmlFor={keyId}>Gemini API key</label>
        <div className="text-field"><input ref={input} id={keyId} type="password" autoComplete="off" spellCheck={false}
          readOnly={pending} required aria-invalid={error ? true : undefined} aria-describedby={error ? errorId : undefined} value={key} onChange={event => setKey(event.target.value)} /></div>
        <div className="agy-key-actions">
          {/* aria-disabled keeps focus on Save while it is pending; change() ignores a second press. */}
          <button type="submit" className="primary" disabled={!pending && !key.trim()} aria-disabled={pending || undefined}>Save</button>
          {editing && <button type="button" className="secondary" disabled={pending} onClick={() => edit(false)}>Cancel</button>}
        </div>
      </form>}
      <a className="link-button agy-key-link" href="https://aistudio.google.com/apikey" target="_blank" rel="noopener">Get a key in Google AI Studio<span className="visually-hidden"> (opens in a new tab)</span></a>
      <p className="hint agy-key-status" role="status">{pending ? 'Saving…' : data.hint}</p>
    </> : loadError
      ? <><p className="error" role="alert">{loadError}</p><button type="button" className="secondary" onClick={retry}>Try again</button></>
      : <p className="hint" role="status">Loading setting…</p>}
    {error && <p ref={errorLine} className="error" id={errorId} role="alert">{error}</p>}
  </div>
}
