// The line that says what a chat runs on, and the menu that changes it.
import { useState } from 'react'
import { chatCall, press, running, tabShows } from './calls'
import { v1 } from './links'
import { ActButton, CallLine, Freshness, useCall, useNow } from './parts'
import type { Account, Change, Fact, Model, Run, SetUltracode, Tab, Window } from './types'
import { AGENT } from './words'

const EFFORTS = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra']
const word = (fact: Fact<string>, what: string): string => {
  switch (fact.kind) {
    case 'known': return fact.value
    case 'unknown': return `${what} unknown`
    case 'unsupported': return ''
  }
}
export const listed = (account: Account | undefined): readonly Model[] => account?.models.kind === 'known' ? account.models.value : []
const tightest = (account: Account | undefined, now: number): Window | undefined => account?.usage.kind !== 'known' ? undefined
  : account.usage.value.filter(window => window.resets_at === null || window.resets_at > now).toSorted((a, b) => b.used - a.used)[0]
export const usageTone = (used: number): string => used >= 95 ? 'error' : used >= 80 ? 'attention' : 'muted'

const active = (runs: readonly Run[]) => runs.filter(run => run.state === 'running')
const runWords = (runs: readonly Run[]): string => {
  const running = active(runs)
  const kinds = [...new Set(running.map(run => run.what))]
  const count = (what: Run['what']) => running.filter(run => run.what === what).length
  return kinds.map(what => `${count(what)} ${what}${count(what) === 1 ? '' : 's'}`).join(', ') || `${runs.length} ended`
}

const Unknown = () => <><span className="wide">unknown</span><span className="narrow">?</span></>

type LineProps = { tab: Tab; accounts: ReadonlyMap<string, Account>; onOpen: (panel: 'model' | 'usage' | 'runs') => void }
export const ControlLine = ({ tab, accounts, onOpen }: LineProps) => {
  const { controls, context, runs } = tab, account = accounts.get(tab.account), window = tightest(account, useNow(60))
  const model = word(controls.model, 'model')
  const row = listed(account).find(item => item.id === model), name = row?.name ?? model
  const { ultracode } = controls
  const ultra = ultracode.kind === 'known' && ultracode.value ? 'Ultracode' : ultracode.kind === 'unknown' && row?.ultracode === true ? 'Ultracode ?' : ''
  const parts = [
    controls.model.kind === 'unknown' && controls.effort.kind === 'unknown' ? '' : word(controls.effort, 'effort'),
    ultra, word(controls.mode, 'mode'),
  ]
  return <nav className="controls small" aria-label="Chat settings">
    <button className="bare controls-model" aria-keyshortcuts="Alt+M" onClick={() => onOpen('model')}>
      <span className="clip">{name}</span>
      {parts.map((part, index) => part === '' ? null
        : <span key={index} className={index === 0 ? '' : `part ${part === 'Ultracode' ? 'ultracode' : part === 'Ultracode ?' ? 'unsure' : part === controls.modes[0]?.label ? 'wide' : ''}`}>{part === 'mode unknown' ? <>mode <Unknown /></> : part}</span>)}
    </button>
    <button className="bare" onClick={() => onOpen('usage')}>
      {context.kind === 'unsupported' ? null : <span className="muted context">
        {context.kind === 'known' ? `${Math.round(context.value.used / context.value.window * 100)}%` : <Unknown />}{' '}
        <span className="wide">context</span><span className="narrow">ctx</span></span>}
      {window === undefined ? <span className="muted part wide">usage unknown</span>
        : <span className={`part ${usageTone(window.used)}`}><span className="wide">{window.name} </span>{Math.floor(window.used)}%</span>}
    </button>
    {runs.length === 0 ? null : <button className="bare controls-runs clip" onClick={() => onOpen('runs')}>
      <span className="wide">{runWords(runs)}</span><span className="narrow">{active(runs).length > 0 ? `${active(runs).length} run${active(runs).length === 1 ? '' : 's'}` : `${runs.length} ended`}</span></button>}
  </nav>
}

type SwitchProps = { fact: Fact<boolean>; off: boolean; busy: boolean; onChange: (change: SetUltracode) => void }
const Ultracode = ({ fact, off, busy, onChange }: SwitchProps) => {
  const turn = (on: boolean) => () => onChange({ kind: 'ultracode', on })
  const line = busy ? 'Changing…' : fact.kind === 'known' ? (fact.value ? 'On' : 'Off') : fact.kind === 'unknown' ? `Unknown. ${fact.why}` : fact.why
  return <section className="ultra">
    <div><h3 id="ultracode">Ultracode</h3><p className="small muted" role="status">{line}</p></div>
    {fact.kind === 'known' ? <button className="switch" role="switch" aria-checked={fact.value} aria-labelledby="ultracode"
      disabled={off || busy} onClick={turn(!fact.value)}><span /></button> : null}
    {fact.kind === 'unknown' ? <div className="buttons">
      <button disabled={off || busy} onClick={turn(true)}>Turn on</button><button disabled={off || busy} onClick={turn(false)}>Turn off</button>
    </div> : null}
  </section>
}

const Modes = ({ tab }: { tab: Tab }) => {
  const name = chatCall(tab, 'mode'), { mode, modes } = tab.controls, current = mode.kind === 'known' ? mode.value : ''
  const line = mode.kind === 'known' ? (modes.some(row => row.label === current) ? '' : `${current}. You can change this only in the terminal.`) : mode.why
  return <section>
    <h3>Mode</h3>
    {line === '' ? null : <p className="small muted">{line}</p>}
    <div className="buttons">{modes.map(action => action.label === current
      ? <button key={action.label} className="chosen" aria-pressed="true">{current}</button>
      : <ActButton key={action.label} name={name} action={action} busy="Changing…"
        shown={tabShows(tab.id, ({ controls }) => controls.mode.kind === 'known' && controls.mode.value === action.label)} />)}</div>
    <CallLine name={name} tab={tab.id} refused="Not changed" unsure="Not confirmed. Look at the terminal." />
  </section>
}

/** The effort that a model gets when it does not have the wanted one: the next lower. */
const fit = (efforts: readonly string[], want: string): string => {
  if (want === '' || efforts.includes(want)) return want
  return efforts.filter(effort => EFFORTS.indexOf(effort) < EFFORTS.indexOf(want)).at(-1) ?? efforts[0] ?? ''
}
/** What the button would do with the picked model `row`. `want` = the picked effort, '' = nobody knows it. */
const plan = (row: Model, want: string, running: string, now: string) => {
  const effort = fit(row.efforts, want), open = row.efforts.length > 0 && effort === ''
  const same = row.id === running && effort === now
  return {
    effort, open, same,
    label: open ? 'Pick an effort' : `Change to ${row.name} ${effort}`,
    missing: effort === want ? '' : effort === '' ? `${row.name} has no effort setting.` : `${row.name} has no ${want}. Uses ${effort}.`,
  }
}

const Apply = ({ next, off, busy, onPress }: { next: ReturnType<typeof plan>; off: boolean; busy: boolean; onPress: () => void }) => <>
  {next.missing === '' ? null : <p className="small muted">{next.missing}</p>}
  {next.same && !busy ? null : <button className="main" disabled={off || busy || next.open} onClick={onPress}>{busy ? 'Changing…' : next.label.trim()}</button>}
</>

type PickerProps = { tab: Tab; models: readonly Model[]; off: boolean; busy: boolean; onChange: (change: Change) => void }
const Picker = ({ tab, models, off, busy, onChange }: PickerProps) => {
  const { model, effort } = tab.controls
  const running = model.kind === 'known' ? model.value : '', now = effort.kind === 'known' ? effort.value : ''
  const [picked, setPicked] = useState<{ model?: string; effort?: string }>({})
  const id = picked.model ?? running, row = models.find(item => item.id === id)
  const next = row === undefined ? undefined : plan(row, picked.effort ?? now, running, now)
  const rows = running === '' || models.some(item => item.id === running) ? models
    : [{ id: running, name: running, efforts: [], ultracode: false, blocked: '' }, ...models]
  const blocked = rows.filter(item => item.blocked !== '')
  const choice = (item: Model) => <label key={item.id} className="choice">
    <input type="radio" name="model" checked={item.id === id} disabled={item.blocked !== ''} onChange={() => setPicked({ ...picked, model: item.id })} />
    <span>{item.name}{item.blocked === '' ? null : <small className="small muted">{item.blocked}</small>}</span>
    {item.id === running ? <small className="small muted">running now</small> : null}
  </label>
  return <>
    <fieldset disabled={busy}>
      <legend>Model</legend>
      {rows.filter(item => item.blocked === '').map(choice)}
      {blocked.length === 0 ? null : <details>
        <summary className="muted">{blocked.length} not available here</summary>
        {blocked.map(choice)}
      </details>}
    </fieldset>
    {row === undefined || row.efforts.length === 0 ? null : <fieldset disabled={busy}>
      <legend>Effort</legend>
      <div className="buttons">{row.efforts.map(item => <label key={item} className="segment">
        <input type="radio" name="effort" checked={item === next?.effort} onChange={() => setPicked({ ...picked, effort: item })} /><span>{item}</span>
      </label>)}</div>
    </fieldset>}
    {next === undefined ? null : <Apply next={next} off={off} busy={busy} onPress={() => onChange({ kind: 'model', model: id, effort: next.effort })} />}
  </>
}

const shows = (change: Change) => ({ controls: { model, effort, ultracode } }: Tab): boolean => {
  switch (change.kind) {
    case 'ultracode': return ultracode.kind === 'known' && ultracode.value === change.on
    case 'model': return model.kind === 'known' && model.value === change.model
      && (change.effort === '' || (effort.kind === 'known' && effort.value === change.effort))
  }
}
export const ControlMenu = ({ tab, account }: { tab: Tab; account: Account | undefined }) => {
  const { controls } = tab, { change } = controls, off = change.kind === 'unsupported'
  const name = chatCall(tab, 'change'), pressed = useCall(name), busy = running(pressed)
  const start = (wanted: Change) => { void press(name, wanted.kind, change, { change: wanted }, tabShows(tab.id, shows(wanted))) }
  const line = (kind: Change['kind']) => pressed?.what === kind
    ? <CallLine name={name} tab={tab.id} refused="Not changed" unsure="Not confirmed. Look at the terminal." /> : null
  return <div className="control-menu">
    {off ? <p className="small attention">{change.why}</p> : null}
    <Ultracode fact={controls.ultracode} off={off || busy !== ''} busy={busy === 'ultracode'} onChange={start} />
    {line('ultracode')}
    {controls.scope === 'saved' ? <a className="button" href={v1('chat', tab.id)}>Open in v1</a>
      : <Picker tab={tab} models={listed(account)} off={off || busy !== ''} busy={busy === 'model'} onChange={start} />}
    {line('model')}
    <Modes tab={tab} />
    <footer>
      {account?.models.kind === 'known' ? <p className="small muted">List from {AGENT[tab.agent]} {tab.version}.</p> : null}
      {account === undefined ? null : <Freshness fact={account.models} what="the models" />}
    </footer>
  </div>
}
