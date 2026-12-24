// The line that says what a chat runs on, and the menu that changes it.
import { useState } from 'react'
import { terminal, v1 } from './links'
import { ActButton, Freshness, useNow } from './parts'
import { send } from './post'
import type { Account, Change, Fact, Model, Run, SetUltracode, Tab, Window } from './types'
import type { Reply } from './wire'
import { AGENT } from './words'

/** What Mak must know after a write. `unsure` = the agent may have done it, so the terminal is the place to look. */
export type Notice = { text: string; tone: 'muted' | 'error' | 'attention'; unsure: boolean }
export const failure = (reply: Reply, refused: string, unsure: string): Notice | null => {
  if (reply.status >= 200 && reply.status < 300) return null
  if (reply.status >= 400 && reply.status < 500) return { text: `${refused}: ${reply.why}`, tone: 'error', unsure: false }
  return { text: `${unsure} ${reply.why}`, tone: 'attention', unsure: true }
}
export const NoticeLine = ({ notice, tab }: { notice: Notice | null; tab: string }) =>
  <div className="notice" role="status">
    {notice === null ? null : <p className={`small ${notice.tone}`}>{notice.text}</p>}
    {notice?.unsure === true ? <a className="button" href={terminal(tab)} target="_blank" rel="noopener">Open terminal</a> : null}
  </div>

const EFFORTS = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra']
const word = (fact: Fact<string>, what: string): string => {
  switch (fact.kind) {
    case 'known': return fact.value
    case 'unknown': return `${what} unknown`
    case 'unsupported': return ''
  }
}
const listed = (account: Account | undefined): readonly Model[] => account?.models.kind === 'known' ? account.models.value : []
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

type LineProps = { tab: Tab; accounts: ReadonlyMap<string, Account>; onOpen: (panel: 'model' | 'usage' | 'runs' | 'terminal') => void }
export const ControlLine = ({ tab, accounts, onOpen }: LineProps) => {
  const { controls, context, runs } = tab, account = accounts.get(tab.account), window = tightest(account, useNow(60))
  const model = word(controls.model, 'model')
  const name = listed(account).find(row => row.id === model)?.name ?? model
  const parts = [
    controls.model.kind === 'unknown' && controls.effort.kind === 'unknown' ? '' : word(controls.effort, 'effort'),
    controls.ultracode.kind === 'known' && controls.ultracode.value ? 'Ultracode' : '', word(controls.mode, 'mode'),
  ]
  return <nav className="controls small" aria-label="Chat settings">
    <button className="bare controls-model" aria-keyshortcuts="Alt+M" onClick={() => onOpen('model')}>
      <span className="clip">{name}</span>
      {parts.map((part, index) => part === '' ? null
        : <span key={index} className={index === 0 ? '' : `part ${part === 'Ultracode' ? 'ultracode' : part === controls.modes[0]?.label ? 'wide' : ''}`}>{part === 'mode unknown' ? <>mode <Unknown /></> : part}</span>)}
    </button>
    <button className="bare" onClick={() => onOpen('usage')}>
      {context.kind === 'unsupported' ? null : <span className="muted">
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
  const [notice, setNotice] = useState<Notice | null>(null)
  const { mode, modes } = tab.controls, current = mode.kind === 'known' ? mode.value : ''
  const line = mode.kind === 'known' ? (modes.some(row => row.label === current) ? '' : `${current}. You can change this only in the terminal.`) : mode.why
  return <section>
    <h3>Mode</h3>
    {line === '' ? null : <p className="small muted">{line}</p>}
    <div className="buttons">{modes.map(action => action.label === current
      ? <button key={action.label} className="chosen" aria-pressed="true">{current}</button>
      : <ActButton key={action.label} action={action} onReply={reply => setNotice(failure(reply, 'Not changed', 'Not confirmed.'))} />)}</div>
    <NoticeLine notice={notice} tab={tab.id} />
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

export const ControlMenu = ({ tab, account }: { tab: Tab; account: Account | undefined }) => {
  const { controls } = tab, { change } = controls, off = change.kind === 'unsupported'
  const [busy, setBusy] = useState<Change['kind'] | ''>('')
  const [failed, setFailed] = useState<{ kind: Change['kind']; notice: Notice } | null>(null)
  const apply = async (wanted: Change) => {
    if (change.kind === 'unsupported') return
    setBusy(wanted.kind)
    setFailed(null)
    const notice = failure(await send(change, { change: wanted }), 'Not changed', 'Not confirmed.')
    if (notice !== null) setFailed({ kind: wanted.kind, notice })
    setTimeout(() => setBusy(''), notice === null ? 1500 : 0)      // the stream brings the new value just after the answer
  }
  const start = (wanted: Change) => void apply(wanted)
  return <div className="control-menu">
    {off ? <p className="small attention">{change.why}</p> : null}
    <Ultracode fact={controls.ultracode} off={off || busy !== ''} busy={busy === 'ultracode'} onChange={start} />
    {failed?.kind === 'ultracode' ? <NoticeLine notice={failed.notice} tab={tab.id} /> : null}
    {controls.scope === 'saved' ? <a className="button" href={v1('chat', tab.id)}>Open in v1</a>
      : <Picker tab={tab} models={listed(account)} off={off || busy !== ''} busy={busy === 'model'} onChange={start} />}
    {failed?.kind === 'model' ? <NoticeLine notice={failed.notice} tab={tab.id} /> : null}
    <Modes tab={tab} />
    <footer>
      {account?.models.kind === 'known' ? <p className="small muted">List from {AGENT[tab.agent]} {tab.version}.</p> : null}
      {account === undefined ? null : <Freshness fact={account.models} what="the models" />}
    </footer>
  </div>
}
