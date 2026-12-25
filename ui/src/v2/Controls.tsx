// The line that says what a chat runs on, and the menu that changes it.
import { useState } from 'react'
import type { ReactNode } from 'react'
import { ChevronDown } from 'lucide-react'
import { chatCall, press, running, tabShows } from './calls'
import { v1 } from './links'
import { ActButton, CallLine, Freshness, useCall, useNow } from './parts'
import type { Account, Change, Fact, Model, SetUltracode, Tab, Window } from './types'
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
  : account.usage.value.filter(window => (window.resets_at === null || window.resets_at > now) && (window.model === '' || model.toLowerCase().includes(window.model.toLowerCase())))
    .toSorted((a, b) => b.used - a.used)[0]
const modelName = (model: Tab['controls']['model'], account: Account | undefined): string => {
  const id = word(model, 'model')
  return listed(account).find(item => item.id === id)?.name ?? id
}
const usageTone = (used: number): string => used >= 95 ? 'error' : used >= 80 ? 'attention' : 'muted'

const Setup = ({ tab: { controls: { model, effort, ultracode, mode, modes } }, account }: { tab: Tab; account: Account | undefined }) => {
  const level = effort.kind === 'known' ? effortWord(effort.value) : model.kind === 'unknown' ? '' : word(effort, 'effort')
  return <>
    <b className="clip">{modelName(model, account)}</b>
    {level !== '' && <span>{level}</span>}
    {ultracode.kind === 'known' && ultracode.value && <span className="more">Ultracode</span>}
    {mode.kind === 'known' && mode.value !== modes[0]?.label && <span className="more clip">{mode.value}</span>}
  </>
}
/** In the message box: what the chat runs on, and how full it is. The plan takes the place of the context when it is nearly used. */
export const ControlLine = ({ tab, account, onOpen }: { tab: Tab; account: Account | undefined; onOpen: (panel: 'model' | 'usage') => void }) => {
  const { context } = tab, window = tightest(account, useNow(60), modelName(tab.controls.model, account)), full = window !== undefined && window.used >= 80
  return <>
    <button className="bare model" aria-label="Change model and effort" aria-keyshortcuts="Alt+M" onClick={() => onOpen('model')}><Setup tab={tab} account={account} /><ChevronDown aria-hidden="true" /></button>
    {full ? <button className="bare used" onClick={() => onOpen('usage')}><span className={usageTone(window.used)}>{window.name} {Math.floor(window.used)}%</span></button>
      : context.kind === 'known' && <button className="bare used" onClick={() => onOpen('usage')}><span><i>Context </i>{Math.round(context.value.used / context.value.window * 100)}%</span></button>}
  </>
}

/** One choice of the menu. `note` stands beside the title, so the menu keeps its size. */
const Part = ({ title, note, children }: { title: string; note: string; children: ReactNode }) => <>
  <h3>{title}<span className="small muted" role="status">{note}</span></h3>
  <div className="cells">{children}</div>
</>

type SwitchProps = { fact: Fact<boolean>; off: boolean; busy: boolean; onChange: (change: SetUltracode) => void }
const Ultracode = ({ fact, off, busy, onChange }: SwitchProps) => {
  const turn = (on: boolean) => () => onChange({ kind: 'ultracode', on })
  if (fact.kind === 'unknown') return <Part title="Ultracode" note={busy ? 'Changing…' : fact.why || 'Not known yet'}>
    <button disabled={off || busy} onClick={turn(true)}>Turn on</button><button disabled={off || busy} onClick={turn(false)}>Turn off</button>
  </Part>
  const on = fact.kind === 'known' && fact.value
  return <button className="bare switch" role="switch" aria-checked={on} disabled={off || busy || fact.kind === 'unsupported'} onClick={turn(!on)}>
    <span>Ultracode<small className="small muted">{busy ? 'Changing…' : fact.kind === 'known' ? '' : fact.why}</small></span><i />
  </button>
}

const Modes = ({ tab }: { tab: Tab }) => {
  const name = chatCall(tab, 'mode'), { mode, modes } = tab.controls, current = mode.kind === 'known' ? mode.value : ''
  const busy = running(useCall(name)) !== '', other = current !== '' && !modes.some(row => row.label === current)
  if (modes.length === 0 && mode.kind === 'unsupported') return null
  return <>
    <Part title="Mode" note={busy ? 'Changing…' : other ? `${current}. Change it in the terminal.` : mode.kind === 'known' ? '' : mode.why}>
      {modes.map(action => action.label === current
        ? <button key={action.label} className="chosen" aria-pressed="true">{current}</button>
        : <ActButton key={action.label} name={name} action={action} busy={action.label}
          shown={tabShows(tab.id, ({ controls }) => controls.mode.kind === 'known' && controls.mode.value === action.label)} />)}
    </Part>
    <CallLine name={name} tab={tab.id} refused="Not changed" unsure="Not confirmed. Look at the terminal." />
  </>
}

/** The effort that a model gets when it does not have the wanted one: the next lower. */
const fit = (efforts: readonly string[], want: string): string => {
  if (want === '' || efforts.includes(want)) return want
  return efforts.filter(effort => EFFORTS.indexOf(effort) < EFFORTS.indexOf(want)).at(-1) ?? efforts[0] ?? ''
}
/** What the button would do with the picked model `row`. `want` = the picked effort, '' = nobody knows it. */
const plan = ({ id, name, efforts }: Model, want: string, running: string, now: string) => {
  const effort = fit(efforts, want), open = efforts.length > 0 && effort === '', same = id === running && effort === now
  return {
    effort, ready: !open && !same,
    label: open ? 'Pick an effort' : same ? 'Apply' : `Change to ${name} ${effortWord(effort)}`,
    note: efforts.length === 0 || effort === want ? '' : `${name} has no ${effortWord(want)}`,
  }
}

type PickerProps = { tab: Tab; models: readonly Model[]; off: boolean; busy: boolean; onChange: (change: Change) => void }
/** Mak picks a model and an effort. Nothing changes until he presses the button. */
const Picker = ({ tab, models, off, busy, onChange }: PickerProps) => {
  const { model, effort } = tab.controls
  const running = model.kind === 'known' ? model.value : '', now = effort.kind === 'known' ? effort.value : ''
  const [picked, setPicked] = useState<{ model?: string; effort?: string }>({})
  const id = picked.model ?? running, row = models.find(item => item.id === id)
  const next = row && plan(row, picked.effort ?? now, running, now)
  const rows = running === '' || models.some(item => item.id === running) ? models
    : [{ id: running, name: running, efforts: [], ultracode: false, blocked: '' }, ...models]
  const choice = (item: Model) => <label key={item.id}>
    <input type="radio" name="model" checked={item.id === id} disabled={busy || item.blocked !== ''} onChange={() => setPicked({ ...picked, model: item.id })} />
    <span>{item.name}<small className="small">{item.blocked || (item.id === running && id !== running && 'Runs now')}</small></span>
  </label>
  return <>
    <div className="cells models" role="radiogroup" aria-label="Model">{rows.filter(item => item.blocked === '' || item.id === running).map(choice)}</div>
    {row && next && <>
      <Part title="Effort" note={next.note}>{row.efforts.length === 0 ? <p className="muted">{row.name} has no effort setting.</p> : row.efforts.map(item => <label key={item}>
        <input type="radio" name="effort" checked={item === next.effort} disabled={busy} onChange={() => setPicked({ ...picked, effort: item })} />{effortWord(item)}
      </label>)}</Part>
      <button className="main" disabled={off || busy || !next.ready} onClick={() => onChange({ kind: 'model', model: id, effort: next.effort })}>{busy ? 'Changing…' : next.label.trim()}</button>
    </>}
  </>
}

const Blocked = ({ models }: { models: readonly Model[] }) => models.length === 0 ? null : <details>
  <summary className="muted">{models.length} not available<ChevronDown aria-hidden="true" /></summary>
  {models.map(({ id, name, blocked }) => <p key={id}><b>{name}</b> <span className="muted">{blocked}</span></p>)}
</details>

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
  return <div className="controls">
    {off && <p className="attention">{change.why}</p>}
    {controls.scope === 'saved' ? <a className="button" href={v1('chat', tab.id)}>Change the model in v1</a>
      : <Picker tab={tab} models={listed(account)} off={off || busy !== ''} busy={busy === 'model'} onChange={start} />}
    {line('model')}
    {account && (account.models.kind !== 'known' || account.models.problem !== '') && <Freshness fact={account.models} what="the models" />}
    <Modes tab={tab} />
    {tab.agent === 'claude' && <Ultracode fact={controls.ultracode} off={off || busy !== ''} busy={busy === 'ultracode'} onChange={start} />}
    {line('ultracode')}
    <Blocked models={listed(account).filter(({ blocked }) => blocked !== '')} />
  </div>
}
