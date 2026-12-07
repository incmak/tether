import { useCallback, useEffect, useId, useRef, useState } from 'react'
import type { FormEvent, ReactNode } from 'react'
import { Circle, CircleCheck, LoaderCircle, PhoneCall, TriangleAlert } from 'lucide-react'
import type { Api } from './api'
import { errorText } from './api'
import { withApproval } from './approval'
import './CallsSetup.css'

type Step = 'ok' | 'missing' | 'invalid'
type WorkerState = 'running' | 'starting' | 'stopped' | 'failed' | 'no_friday' | 'manual'
export type CallSetup = {
  /** env: the service environment names BriskBot too; it applies again after Disconnect. */
  briskbot: { source: 'tether' | 'env' | null; url: string; address: Step; token: Step; env?: boolean }
  worker: { state: WorkerState; owner: 'system' | 'user' | null; note: string }
}
type SetupView = { available: boolean; ready?: boolean; setup?: CallSetup; state: { live: boolean } | null }

const PATH = 'urgent-calls'
// The speech models load for up to 3 minutes after a start; check often until the worker answers.
// A test call is live for up to about 3 minutes too: keep checking so Test call comes back after the hangup.
const POLL = 5000
const TEST_WATCH = 4 * 60_000

/** Plan usage › Urgent calls (B1143): connect BriskBot, start the call speech worker, and place a test call. */
export function CallsSetup({ api }: { api: Api }) {
  const [view, setView] = useState<SetupView | null>(null)
  const [loadError, setLoadError] = useState('')
  const [busy, setBusy] = useState('')
  const [failure, setFailure] = useState('')
  const [notice, setNotice] = useState('')
  const load = useCallback(async (signal?: AbortSignal) => {
    try { const result = await api<SetupView>(PATH, undefined, signal); if (!signal?.aborted) { setView(result); setLoadError('') } }
    catch (caught) { if (!signal?.aborted) setLoadError(errorText(caught)) }
  }, [api])
  useEffect(() => {
    const controller = new AbortController()
    void api<SetupView>(PATH, undefined, controller.signal).then(
      result => { if (!controller.signal.aborted) setView(result) },
      caught => { if (!controller.signal.aborted) setLoadError(errorText(caught)) })
    return () => controller.abort()
  }, [api])
  const starting = view?.setup?.worker.state === 'starting'
  const live = !!view?.state?.live
  const [testAt, setTestAt] = useState(0)
  useEffect(() => {
    if (!starting && !live && !testAt) return
    const timer = setInterval(() => {
      if (testAt && Date.now() - testAt > TEST_WATCH) setTestAt(0)
      void load()
    }, POLL)
    return () => clearInterval(timer)
  }, [starting, live, testAt, load])

  async function send(key: string, body: Record<string, unknown>, done: string, approval = false) {
    setBusy(key); setFailure(''); setNotice('')
    try {
      const result = approval ? await withApproval<SetupView>(api, PATH, 'calls-setup', body) : await api<SetupView>(PATH, body, undefined, undefined, 30_000)
      setView(result); setNotice(done); return true
    } catch (caught) { setFailure(errorText(caught)); void load(); return false }
    finally { setBusy('') }
  }

  if (!view) return loadError
    ? <div className="calls-setup"><p className="error" role="alert">{loadError}</p><button type="button" className="secondary" onClick={() => void load()}>Try again</button></div>
    : <div className="calls-setup"><p className="hint" role="status">Loading call setup…</p></div>
  const setup = view.setup
  if (!setup) return <div className="calls-setup"><p className="hint">This server is too old to set up calls here. Update Tether.</p></div>
  const bot = setup.briskbot
  const botDone = bot.address === 'ok' && bot.token === 'ok'
  const workerDone = setup.worker.state === 'running'
  const left = Number(!botDone) + Number(!workerDone)
  return <div className="calls-setup">
    <p className="hint">Tether calls your phone through BriskBot when an urgent ask waits 3 minutes. Choose when in Settings › Notifications › Urgent calls.</p>
    <p className={`calls-setup-summary${left ? '' : ' ready'}`}>{left ? `Calls are off: ${left === 1 ? '1 step is' : '2 steps are'} left.` : 'Calls are ready.'}</p>
    <ol className="calls-setup-steps">
      <StepRow done={botDone} problem={bot.address === 'invalid' || bot.token === 'invalid'} title="Connect BriskBot">
        <BotStep bot={bot} busy={busy} send={send} />
      </StepRow>
      <StepRow done={workerDone} working={starting} problem={setup.worker.state === 'failed'} title="Start the speech worker">
        <WorkerStep worker={setup.worker} busy={busy} send={send} />
      </StepRow>
      <StepRow done={false} title="Test call">
        <p className="hint">{live ? 'A call is live now. Try the test when it ends.'
          : botDone && workerDone ? 'Tether calls your phone now with a short test. Nothing is sent to a tab.'
          : 'Finish the steps above first.'}</p>
        <div className="calls-setup-actions">
          <button type="button" className="secondary" disabled={!!busy || !botDone || !workerDone || live}
            onClick={async () => { if (await send('test', { action: 'test_call' }, 'Calling your phone now. Answer, then press 1.')) setTestAt(Date.now()) }}>
            <PhoneCall size={15} aria-hidden="true" />{busy === 'test' ? 'Starting…' : 'Test call'}</button>
        </div>
      </StepRow>
    </ol>
    <p className="hint calls-setup-status" role="status">{notice}</p>
    {failure && <p className="error" role="alert">{failure}</p>}
  </div>
}

type Send = (key: string, body: Record<string, unknown>, done: string, approval?: boolean) => Promise<boolean>

function StepRow({ done, working, problem, title, children }: { done: boolean; working?: boolean; problem?: boolean; title: string; children: ReactNode }) {
  const icon = done ? <CircleCheck className="done" /> : working ? <LoaderCircle className="spin" /> : problem ? <TriangleAlert className="problem" /> : <Circle />
  const label = done ? 'Done' : working ? 'In progress' : problem ? 'Needs a fix' : 'Not done'
  return <li className="calls-setup-step">
    <span className="calls-setup-icon" aria-hidden="true">{icon}</span>
    <div><h4>{title}<span className="visually-hidden">: {label}</span></h4>{children}</div>
  </li>
}

function BotStep({ bot, busy, send }: { bot: CallSetup['briskbot']; busy: string; send: Send }) {
  const [editing, setEditing] = useState(false)
  const [confirm, setConfirm] = useState(false)
  const done = bot.address === 'ok' && bot.token === 'ok'
  // Settings saved here win over the service settings, so a broken or old service setting can be replaced in the app.
  if (bot.source === 'env') return <>
    <p className="hint">{done
      ? <>Connected to <span className="calls-setup-url">{bot.url}</span> by the server's service settings.</>
      : 'The server\'s service settings (BRISKBOT_URL and BRISKBOT_POST_TOKEN_FILE) do not work. Connect BriskBot here instead.'}</p>
    {!done || editing ? <BotForm saved={false} url={bot.url} busy={busy} send={send} onCancel={done ? () => setEditing(false) : undefined} onDone={() => setEditing(false)} />
      : <div className="calls-setup-actions"><button type="button" className="secondary" disabled={!!busy} onClick={() => setEditing(true)}>Replace</button></div>}
  </>
  if (!bot.source || editing) return <BotForm saved={bot.source === 'tether' && bot.token === 'ok'} url={bot.url} busy={busy} send={send}
    onCancel={bot.source ? () => setEditing(false) : undefined} onDone={() => setEditing(false)} />
  return <>
    <p className="hint">{done ? <>Connected to <span className="calls-setup-url">{bot.url}</span>.</>
      : bot.address !== 'ok' ? 'The saved BriskBot address does not work. Replace it.' : 'The saved posting token does not work. Replace it.'}</p>
    {confirm ? <div className="calls-setup-confirm" role="group" aria-label="Disconnect BriskBot">
      <p className="hint">{bot.env ? 'Disconnect? Tether deletes the saved token and uses the server\'s service settings for BriskBot again.'
        : 'Disconnect BriskBot? Tether stops calling and deletes the saved token.'}</p>
      <div className="calls-setup-actions">
        <button type="button" className="danger" disabled={!!busy} onClick={async () => { if (await send('disconnect', { action: 'disconnect' }, 'BriskBot disconnected.', true)) setConfirm(false) }}>
          {busy === 'disconnect' ? 'Disconnecting…' : 'Disconnect'}</button>
        <button type="button" className="secondary" disabled={!!busy} onClick={() => setConfirm(false)}>Cancel</button>
      </div>
    </div> : <div className="calls-setup-actions">
      <button type="button" className="secondary" disabled={!!busy} onClick={() => setEditing(true)}>Replace</button>
      <button type="button" className="secondary" disabled={!!busy} onClick={() => setConfirm(true)}>Disconnect</button>
    </div>}
  </>
}

function BotForm({ saved, url: savedUrl, busy, send, onCancel, onDone }: { saved: boolean; url: string; busy: string; send: Send; onCancel?: () => void; onDone: () => void }) {
  const [url, setUrl] = useState(savedUrl)
  const [token, setToken] = useState('')
  const [invalid, setInvalid] = useState<'' | 'url' | 'token'>('')
  const id = useId()
  const first = useRef<HTMLInputElement>(null)
  useEffect(() => { if (onCancel) first.current?.focus() }, [onCancel])
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!/^https:\/\/[^\s/]+\/?$/.test(url.trim())) { setInvalid('url'); return }
    if (!saved && !token.trim()) { setInvalid('token'); return }
    if (await send('connect', { action: 'connect', url: url.trim(), token: token.trim() }, 'BriskBot connected.', true)) { setToken(''); onDone() }
  }
  return <form className="calls-setup-form" onSubmit={event => void submit(event)} noValidate aria-busy={busy === 'connect'}>
    <label htmlFor={`${id}-url`}>BriskBot address</label>
    <div className="text-field"><input ref={first} id={`${id}-url`} type="url" inputMode="url" autoComplete="off" spellCheck={false} placeholder="https://bot.example.com"
      value={url} aria-invalid={invalid === 'url' || undefined} aria-describedby={invalid === 'url' ? `${id}-url-error` : undefined}
      onChange={event => { setUrl(event.target.value); setInvalid('') }} /></div>
    {invalid === 'url' && <p id={`${id}-url-error`} className="error">Enter an https address with no path, such as https://bot.example.com.</p>}
    <label htmlFor={`${id}-token`}>Posting token</label>
    <div className="text-field"><input id={`${id}-token`} type="password" autoComplete="off" spellCheck={false} value={token}
      placeholder={saved ? 'Leave empty to keep the saved token' : undefined}
      aria-invalid={invalid === 'token' || undefined} aria-describedby={`${id}-token-note${invalid === 'token' ? ` ${id}-token-error` : ''}`}
      onChange={event => { setToken(event.target.value); setInvalid('') }} /></div>
    <small id={`${id}-token-note`}>Use a BriskBot posting token with the call permission. Tether saves it on this server and never shows it again.</small>
    {invalid === 'token' && <p id={`${id}-token-error`} className="error">Paste the posting token.</p>}
    <div className="calls-setup-actions">
      <button type="submit" className="primary" disabled={!!busy}>{busy === 'connect' ? 'Connecting…' : 'Connect'}</button>
      {onCancel && <button type="button" className="secondary" disabled={!!busy} onClick={onCancel}>Cancel</button>}
    </div>
  </form>
}

const WORKER_TEXT: Record<WorkerState, string> = {
  running: 'Runs.',
  starting: 'Starting. The speech models load in up to 3 minutes.',
  stopped: 'Not running. Tether starts it as your user service. It does not get the voice CPU priority of a system service; see the README to run it as one.',
  failed: 'Stopped with an error. Check: journalctl --user -u tether-call -n 30. Then start it again.',
  no_friday: 'Needs Friday voice on this server. Install Friday first: see Live mode workers in the README.',
  manual: 'Tether cannot start services on this server. Start server/call_worker.py in the Friday venv yourself: see Urgent calls in the README.',
}

function WorkerStep({ worker, busy, send }: { worker: CallSetup['worker']; busy: string; send: Send }) {
  const text = worker.state !== 'running' ? WORKER_TEXT[worker.state]
    : worker.owner === 'system' ? 'Runs as a system service.' : worker.owner === 'user' ? 'Runs as your user service.' : WORKER_TEXT.running
  const canStart = worker.state === 'stopped' || worker.state === 'failed'
  return <>
    <p className="hint">{text}</p>
    {canStart && <div className="calls-setup-actions">
      <button type="button" className="secondary" disabled={!!busy}
        onClick={() => void send('worker', { action: 'start_worker' }, 'Starting the speech worker.')}>{busy === 'worker' ? 'Starting…' : worker.state === 'failed' ? 'Start again' : 'Start'}</button>
    </div>}
  </>
}
