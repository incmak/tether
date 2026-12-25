// The line that says what a chat runs on, and the menu that changes it.
import { useState } from 'react'
import { ChevronDown } from 'lucide-react'
import { chatCall, press, running, tabShows } from './calls'
import { v1 } from './links'
import { ActButton, CallLine, Freshness, useCall, useNow } from './parts'
import type { Account, Change, Fact, Model, Run, SetUltracode, Tab, Window } from './types'
import { effortWord } from './words'

const EFFORTS = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra']
const word = (fact: Fact<string>, what: string): string => {
  switch (fact.kind) {
    case 'known': return fact.value
    case 'unknown': return `${what} unknown`
    case 'unsupported': return ''
  }
}
export const listed = (account: Account | undefined): readonly Model[] => account?.models.kind === 'known' ? account.models.value : []
/** The limit that is reached first. A limit of one model family counts only for a tab with such a model. */
export const tightest = (account: Account | undefined, now: number, model: string): Window | undefined => account?.usage.kind !== 'known' ? undefined
  : account.usage.value.filter(window => (window.resets_at === null || window.resets_at > now) && (window.model === '' || model.startsWith(window.model)))
    .toSorted((a, b) => b.used - a.used)[0]
const modelName = (model: Tab['controls']['model'], account: Account | undefined): string => {
  const id = word(model, 'model')
  return listed(account).find(item => item.id === id)?.name ?? id
}
export const usageTone = (used: number): string => used >= 95 ? 'error' : used >= 80 ? 'attention' : 'muted'

const active = (runs: readonly Run[]) => runs.filter(run => run.state === 'running')
const runWords = (runs: readonly Run[]): string => {
  const now = active(runs), [first, ...others] = new Set(now.map(run => run.what))
  if (first === undefined) return `${runs.length} ended`
  return `${now.length} ${others.length > 0 ? 'task' : first}${now.length === 1 ? '' : 's'}`
}

type LineProps = { tab: Tab; accounts: ReadonlyMap<string, Account>; onOpen: (panel: 'model' | 'usage' | 'runs') => void }
const Setup = ({ tab: { controls: { model, effort, ultracode, mode, modes } }, account }: { tab: Tab; account: Account | undefined }) => {
  const level = effort.kind === 'known' ? effortWord(effort.value) : model.kind === 'unknown' ? '' : word(effort, 'effort')
  return <>
    <b>{modelName(model, account)}</b>
    {level !== '' && <span className={ultracode.kind === 'known' && ultracode.value ? 'clip wide' : 'clip'}>{level}</span>}
    {ultracode.kind === 'known' && ultracode.value && <span className="ultracode">Ultracode</span>}
    {mode.kind === 'known' && mode.value !== modes[0]?.label && <span className="clip">{mode.value}</span>}
  </>
}
/** The context, and the plan only when it is nearly used. A phone has room for one of them. */
const Used = ({ context, full }: { context: Tab['context']; full: Window | undefined }) => <>
  {context.kind === 'known' && <span className={full === undefined ? '' : 'wide'}>Context {Math.round(context.value.used / context.value.window * 100)}%</span>}
  {full !== undefined && <span className={usageTone(full.used)}>{full.name} {Math.floor(full.used)}%</span>}
</>
export const ControlLine = ({ tab, accounts, onOpen }: LineProps) => {
  const { context, runs } = tab, account = accounts.get(tab.account), window = tightest(account, useNow(60), modelName(tab.controls.model, account))
  const full = window !== undefined && window.used >= 80 ? window : undefined
  return <nav className="controls small" aria-label="Chat settings">
    <button className="bare controls-model" aria-keyshortcuts="Alt+M" onClick={() => onOpen('model')}><Setup tab={tab} account={account} /><ChevronDown size={14} aria-hidden="true" /></button>
    {runs.length > 0 && <button className="bare" onClick={() => onOpen('runs')}>{runWords(runs)}</button>}
    {(context.kind === 'known' || full !== undefined) && <button className="bare controls-use" onClick={() => onOpen('usage')}><Used context={context} full={full} /></button>}
  </nav>
}

type SwitchProps = { fact: Fact<boolean>; off: boolean; busy: boolean; onChange: (change: SetUltracode) => void }
const Ultracode = ({ fact, off, busy, onChange }: SwitchProps) => {
  const turn = (on: boolean) => () => onChange({ kind: 'ultracode', on })
  const line = busy ? 'Changing…' : fact.kind === 'known' ? '' : fact.kind === 'unknown' ? `Unknown. ${fact.why}` : fact.why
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
    <div className="levels">{modes.map(action => action.label === current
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
    label: open ? 'Pick an effort' : `Change to ${row.name} ${effortWord(effort)}`,
    missing: effort === want ? '' : effort === '' ? `${row.name} has no effort setting.` : `${row.name} has no ${effortWord(want)}. Uses ${effortWord(effort)}.`,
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
    {item.id === running && id !== running ? <small className="small muted">running now</small> : null}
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
      <div className="levels">{row.efforts.map(item => <label key={item} className="segment">
        <input type="radio" name="effort" checked={item === next?.effort} onChange={() => setPicked({ ...picked, effort: item })} /><span>{effortWord(item)}</span>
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
    {account === undefined || (account.models.kind === 'known' && account.models.problem === '') ? null : <Freshness fact={account.models} what="the models" />}
  </div>
}
