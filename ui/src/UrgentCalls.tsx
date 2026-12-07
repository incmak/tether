import { useCallback, useEffect, useId, useState } from 'react'
import type { FormEvent } from 'react'
import { Phone, PhoneCall } from 'lucide-react'
import type { Api } from './api'
import { errorText } from './api'
import { usePolling } from './hooks'
import { Choice } from './SettingsControls'
import { NoteBone, SettingSkeleton, SwitchBone } from './SettingBones'
import { fmtTime, sameDay, useTetherZone } from './zone'
import './lessonsReview.css'
import './UrgentCalls.css'

type Mode = 'on' | 'daytime' | 'off'
type CallSettings = { mode: Mode; day_start: string; day_end: string }
type UrgentState = {
  settings: CallSettings
  pin: { set: boolean; locked: boolean; wrong_24h: number }
  available: boolean
  /** BriskBot is connected and the call speech worker answers (B1143). Missing on older servers. */
  ready?: boolean
  /** Each setup step (B1143); Settings reads only the worker state. */
  setup?: { worker: { state: string } }
  /** True only when a call can approve with the PIN. Missing means off: servers from ca85d360 on omit it and approve nothing (B554). */
  phone_approvals?: boolean
  state: { dnd_until: number; hold_until: number; calls_today: number; calls_max: number; live: boolean } | null
}

const MODE_NOTE: Record<Mode, string> = {
  on: 'Tether calls your phone for an urgent ask at any hour.',
  daytime: 'Tether calls only inside your daytime hours. At night the ask waits in Tether.',
  off: 'Tether never calls. Urgent asks still send a notification and a Teams card.',
}
const HOURS = Array.from({ length: 24 }, (_, hour) => `${String(hour).padStart(2, '0')}:00`)
const PIN = /^[0-9]{4}$/
const CLOCK: Intl.DateTimeFormatOptions = { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }

/** "18:00", or "08:00 tomorrow" when the time is on another day in the Tether time zone. */
function until(at: number) {
  const ms = at * 1000
  return sameDay(ms, Date.now()) ? fmtTime(ms, CLOCK) : `${fmtTime(ms, CLOCK)} tomorrow`
}

/** Settings › Notifications › Urgent calls (B350): when Tether may call, the call PIN, the pause state and a test. */
export function UrgentCalls({ api }: { api: Api }) {
  useTetherZone()
  const fetcher = useCallback((signal: AbortSignal) => api<UrgentState>('urgent-calls', undefined, signal), [api])
  const { data, error, refresh } = usePolling(fetcher, 30000)
  const [busy, setBusy] = useState('')
  const [failure, setFailure] = useState('')
  const [notice, setNotice] = useState('')
  useEffect(() => { if (!notice) return; const timer = setTimeout(() => setNotice(''), 8000); return () => clearTimeout(timer) }, [notice])

  async function send(key: string, body: Record<string, unknown>, done = '') {
    setBusy(key); setFailure(''); setNotice('')
    try { await api<UrgentState>('urgent-calls', body); await refresh(); if (done) setNotice(done); return true }
    catch (caught) { setFailure(errorText(caught)); void refresh(); return false }
    finally { setBusy('') }
  }

  const view = data
  return <section className="settings-group urgent-calls" aria-labelledby="settings-urgent-calls"><h3 id="settings-urgent-calls">Urgent calls</h3>
    {!view ? error ? <p className="setting-note" role="alert">{error} <button type="button" className="link-button" onClick={() => void refresh()}>Try again</button></p>
      : <SettingSkeleton label="Loading urgent call settings"><SwitchBone lines={2} phone={3} control="none" /><NoteBone lines={2} phone={3} /></SettingSkeleton> : <>
      <p className="setting-note">When an agent marks an ask urgent and you do not open the tab within 3 minutes, Tether calls your phone through BriskBot.</p>
      {!view.available ? <p className="setting-note urgent-calls-off" role="note">Calls are not set up on this server: BriskBot is not connected. Connect it in Plan usage › Urgent calls. You can still choose the settings below.</p>
        : view.ready === false && <p className="setting-note urgent-calls-off" role="note">{view.setup?.worker.state === 'starting'
          ? 'Calls cannot ring yet: the call speech worker is starting. Its speech models load in up to 3 minutes.'
          : 'Calls cannot ring: the call speech worker does not run. Start it in Plan usage › Urgent calls.'}</p>}
      <Modes view={view} busy={busy} send={send} />
      {view.state && <CallState state={view.state} busy={busy} send={send} />}
      <PinSetting pin={view.pin} approvals={view.phone_approvals === true} busy={busy} send={send} />
      <div className="review-entry"><span><strong>Test call</strong>
        <small>{view.state?.live ? 'A call is live now. Try the test when it ends.' : 'Tether calls your phone now with a short test. Nothing is sent to a tab.'}</small></span>
        <button type="button" className="secondary" disabled={!!busy || !view.available || view.ready === false || !!view.state?.live} onClick={() => void send('test', { action: 'test_call' }, 'Calling your phone now. Answer, then press 1.')}>
          <PhoneCall size={15} aria-hidden="true" />{busy === 'test' ? 'Starting…' : 'Test call'}</button></div>
      <p className="urgent-calls-status" role="status">{notice}</p>
      {failure && <p className="error" role="alert">{failure}</p>}
    </>}
  </section>
}

type Send = (key: string, body: Record<string, unknown>, done?: string) => Promise<boolean>

function Modes({ view, busy, send }: { view: UrgentState; busy: string; send: Send }) {
  const { mode, day_start: start, day_end: end } = view.settings
  const save = (next: Partial<CallSettings>) => void send('settings', { action: 'settings', ...view.settings, ...next })
  const id = useId()
  // A saved time that is not on the hour (set before, or by hand) stays in the list.
  const options = (value: string) => HOURS.includes(value) ? HOURS : [...HOURS, value].sort()
  return <div className="urgent-calls-mode">
    <Choice legend="Calls" name={`${id}-mode`} value={mode} options={[['on', 'On'], ['daytime', 'Daytime only'], ['off', 'Off']]} onChange={value => save({ mode: value })} />
    <p className="setting-note">{MODE_NOTE[mode]}</p>
    <fieldset className="urgent-calls-hours" disabled={!!busy}>
      <legend>Daytime hours</legend>
      <label>From <select value={start} onChange={event => save({ day_start: event.target.value })}>
        {options(start).map(hour => <option key={hour} value={hour} disabled={hour >= end}>{hour}</option>)}</select></label>
      <label>To <select value={end} onChange={event => save({ day_end: event.target.value })}>
        {options(end).map(hour => <option key={hour} value={hour} disabled={hour <= start}>{hour}</option>)}</select></label>
      <small>“Stop calling today” pauses calls until {start}.</small>
    </fieldset>
  </div>
}

function CallState({ state, busy, send }: { state: NonNullable<UrgentState['state']>; busy: string; send: Send }) {
  const paused = state.dnd_until > 0 || state.hold_until > 0
  return <div className="urgent-calls-state">
    <h4 className="helper-group-title">Now</h4>
    <ul>
      <li>{state.live ? <><Phone size={14} aria-hidden="true" /> A call is live now.</> : `${state.calls_today} of ${state.calls_max} calls today.`}</li>
      {state.dnd_until > 0 && <li>Do not disturb until {until(state.dnd_until)}.</li>}
      {state.hold_until > 0 && <li>You declined a call. Calls wait until {until(state.hold_until)}.</li>}
      {!paused && <li>Calls are not paused.</li>}
    </ul>
    {paused && <div className="review-entry"><span><strong>Turn calls back on</strong><small>Ends do not disturb and the wait after a declined call.</small></span>
      <button type="button" className="secondary" disabled={!!busy} onClick={() => void send('on', { action: 'end_dnd' }, 'Calls are back on.')}>{busy === 'on' ? 'Ending…' : 'End'}</button></div>}
  </div>
}

function PinSetting({ pin, approvals, busy, send }: { pin: UrgentState['pin']; approvals: boolean; busy: string; send: Send }) {
  const [editing, setEditing] = useState(false)
  const [value, setValue] = useState('')
  const [confirmRemove, setConfirmRemove] = useState(false)
  const [invalid, setInvalid] = useState(false)
  const id = useId()
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!PIN.test(value)) { setInvalid(true); return }
    if (await send('pin', { action: 'pin', pin: value }, pin.set ? 'PIN changed.' : 'PIN set.')) { setEditing(false); setValue(''); setInvalid(false) }
  }
  // While a call cannot approve, the PIN does nothing: say so, and offer only removal of a saved PIN.
  const state = !approvals ? `Approving in a call is off for now. To approve, use Tether. In a call, press 9 to deny.${pin.set ? ' Your saved PIN is kept.' : ''}`
    : pin.locked ? 'Locked after 5 wrong tries in 24 hours. Set a new PIN to approve in calls again.'
    : pin.set ? 'Set. To approve in a call, press 5, then enter the PIN.' : 'Not set. Calls cannot approve anything; you can still deny with 9.'
  return <div className="urgent-calls-pin">
    <div className="review-entry"><span><strong>Call PIN</strong><small className={pin.locked && approvals ? 'urgent-calls-locked' : ''}>{state}</small></span>
      {!editing && !confirmRemove && (approvals || pin.set) && <span className="urgent-calls-actions">
        {approvals && <button type="button" className="secondary" disabled={!!busy} onClick={() => setEditing(true)}>{pin.set ? 'Change' : 'Set PIN'}</button>}
        {pin.set && <button type="button" className="secondary" disabled={!!busy} onClick={() => setConfirmRemove(true)}>Remove</button>}
      </span>}</div>
    {confirmRemove && <div className="urgent-calls-confirm" role="group" aria-label="Remove the call PIN">
      <p>Remove the PIN? Calls then cannot approve anything.</p>
      <button type="button" className="secondary urgent-calls-remove" disabled={!!busy} onClick={async () => { if (await send('remove', { action: 'remove_pin' }, 'PIN removed.')) setConfirmRemove(false) }}>Remove PIN</button>
      <button type="button" className="secondary" disabled={!!busy} onClick={() => setConfirmRemove(false)}>Cancel</button>
    </div>}
    {editing && approvals && <form className="urgent-calls-pin-form" onSubmit={event => void submit(event)} noValidate>
      <label htmlFor={`${id}-pin`}>{pin.set ? 'New 4-digit PIN' : '4-digit PIN'}</label>
      <input id={`${id}-pin`} type="password" inputMode="numeric" autoComplete="off" maxLength={4} value={value} autoFocus
        aria-invalid={invalid} aria-describedby={invalid ? `${id}-pin-error` : undefined}
        onChange={event => { setValue(event.target.value.replace(/[^0-9]/g, '').slice(0, 4)); setInvalid(false) }} />
      <button type="submit" className="primary" disabled={!!busy}>{busy === 'pin' ? 'Saving…' : 'Save PIN'}</button>
      <button type="button" className="secondary" disabled={!!busy} onClick={() => { setEditing(false); setValue(''); setInvalid(false) }}>Cancel</button>
      {invalid && <p id={`${id}-pin-error`} className="error">Enter 4 digits.</p>}
    </form>}
  </div>
}
