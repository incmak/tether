import { Fragment, useState } from 'react'
import { Check } from 'lucide-react'
import { ASK_NO_LONGER_WAITING, bridgePromptText } from './api'
import type { AskAnswer, AskBridge, ChoiceState, StructuredAnswer } from './api'
import { MAX_ANSWER, pythonJsonLength } from './askAnswerSize'
import { rovingRows, useRovingStop } from './rovingRows'
import { pickRowKey } from './pickKeys'
import './ChoiceExtras.css'

// The tabs and the filter text the agent shows above a list. Read only: the keys below change them.
export function ChoiceMeta({ choice }: { choice: ChoiceState }) {
  if (!choice.tabs?.length && choice.filter === null) return null
  return <div className="choice-meta">
    {!!choice.tabs?.length && <ul className="choice-tabs" aria-label="Tabs">{choice.tabs.map(tab => <li key={tab.label} className={tab.active ? 'active' : ''} aria-current={tab.active || undefined}>{tab.label}</li>)}</ul>}
    {choice.filter !== null && <p className="choice-filter"><span>Filter</span>{choice.filter ? <code>{choice.filter}</code> : <em>empty</em>}</p>}
  </div>
}

const more = (count: number, arrow: string) => count === -1 ? `${arrow} more` : `${arrow} ${count} more`

export type PickKey = 'Enter' | 'Up' | 'Down' | 'Space'
export interface PickRow { text: string; detail?: string; selected?: boolean; checked?: boolean; disabled?: boolean }

// A list the agent draws with a cursor (a picker, or a numbered menu). With `onPick`, every row is a button: a click
// or Enter chooses it (multi: ticks it), and "more" rows show the rows past the screen. The server moves the
// cursor and checks the row before it presses a key. Without `onPick` the list is read only.
// `labels`: the key of each row (pickRowKey) as the server's own parser reads it. The server refuses when the list on screen
// differs, so a row index never lands on a look-alike row.
export function PickList({ rows, labels, label, more_above, more_below, multi, disabled, allows, onPick }: { rows: PickRow[]; labels?: string[]; label: string; more_above: number; more_below: number; multi?: boolean; disabled?: boolean; allows?: (key: string) => boolean; onPick?: (row: number, labels: string[], then: PickKey) => Promise<unknown> }) {
  const [busy, setBusy] = useState<string>('')
  const names = labels ?? rows.map(pickRowKey)
  const roving = useRovingStop()
  const live = !!onPick && names.length === rows.length && rows.length > 0
  const off = disabled || !!busy
  const marked = rows.findIndex(row => row.selected)
  const canPick = (row: number, key: PickKey) =>
    !allows || allows(key) && (row === marked || allows(row > marked ? 'Down' : 'Up'))
  const pick = async (id: string, row: number, then: PickKey) => {
    if (!live || off || !canPick(row, then)) return
    setBusy(id)
    try { await onPick!(row, names, then) } finally { setBusy('') }
  }
  const keys = [...more_above !== 0 ? ['more-↑'] : [], ...rows.map((_, at) => `row-${at}`), ...more_below !== 0 ? ['more-↓'] : []]
  const tab = (key: string) => roving.tabFor(key, keys, `row-${Math.max(0, marked)}`)
  const moreRow = (count: number, arrow: '↑' | '↓') => {
    const text = count === -1 ? `Show more ${arrow === '↑' ? 'above' : 'below'}` : `Show ${count} more ${arrow === '↑' ? 'above' : 'below'}`
    const id = `more-${arrow}`
    const row = arrow === '↑' ? 0 : rows.length - 1
    const key = arrow === '↑' ? 'Up' : 'Down'
    return <li className="picker-more">{live
      ? <button type="button" data-row={id} tabIndex={tab(id)} aria-disabled={off || !canPick(row, key) || undefined} aria-busy={busy === id || undefined}
          onClick={() => void pick(id, row, key)}>{busy === id ? 'Loading…' : `${arrow} ${text}`}</button>
      : more(count, arrow)}</li>
  }
  return <ul className={live ? 'picker-list pick-list' : 'picker-list'} aria-label={label} data-ui-label="List" onKeyDown={live ? rovingRows : undefined} onFocus={live ? roving.onFocus : undefined}>
    {more_above !== 0 && moreRow(more_above, '↑')}
    {rows.map((row, at) => {
      const body = <>{row.checked !== undefined && <Box checked={row.checked} multi={!!multi} />}
        <span className="choice-item-text">{row.text}{row.detail && <small>{row.detail}</small>}</span>
        {busy === `row-${at}` && <span className="pick-busy" aria-hidden="true">…</span>}</>
      const key = multi ? 'Space' : 'Enter'
      const cls = [row.selected ? 'current' : '', row.disabled ? 'disabled' : ''].filter(Boolean).join(' ')
      return <li key={at} className={live ? undefined : cls} aria-current={!live && row.selected || undefined}>{live
        ? <button type="button" data-row={`row-${at}`} tabIndex={tab(`row-${at}`)} className={cls || undefined} aria-current={row.selected || undefined}
            aria-disabled={off || row.disabled || !canPick(at, key) || undefined} aria-busy={busy === `row-${at}` || undefined}
            onClick={() => { if (!row.disabled) void pick(`row-${at}`, at, key) }}>{body}</button>
        : body}</li>
    })}
    {more_below !== 0 && moreRow(more_below, '↓')}
  </ul>
}

// The server's choice record for a picker: the mark, the ticked boxes and the hidden rows.
export function ChoiceList({ choice, label, labels, disabled, allows, onPick }: { choice: ChoiceState; label: string; labels?: string[]; disabled?: boolean; allows?: (key: string) => boolean; onPick?: (row: number, labels: string[], then: PickKey) => Promise<unknown> }) {
  return <PickList rows={choice.items} labels={labels} label={label} more_above={choice.more_above} more_below={choice.more_below} multi={choice.selection === 'multi'} disabled={disabled} allows={allows} onPick={onPick} />
}

// decorative: the form's real input already tells assistive tech its state.
// The mockup Claude attached to an option (AskUserQuestion "preview"). Wide text scrolls sideways; it never wraps, so columns stay aligned.
export function OptionPreview({ text, label }: { text?: string; label: string }) {
  if (!text?.trim()) return null
  return <pre className="option-preview" tabIndex={0} role="region" aria-label={`Preview: ${label}`}>{text}</pre>
}

export function Box({ checked, multi, decorative }: { checked: boolean; multi: boolean; decorative?: boolean }) {
  return <span className={`choice-box ${multi ? 'multi' : 'single'} ${checked ? 'on' : ''}`} {...decorative ? { 'aria-hidden': true } : { role: 'img', 'aria-label': checked ? 'Selected' : 'Not selected' }}>{checked && <Check size={12} strokeWidth={3} />}</span>
}

// The form sends complete answers for the hook invocation shown by the card.
export function AskForm({ ask, disabled, busy, onAnswer }: {
  ask: Extract<AskBridge, { kind: 'ask' }>; disabled: boolean; busy: string; onAnswer: (answer: AskAnswer) => void
}) {
  const [picked, setPicked] = useState<Record<number, string[]>>({})
  const [other, setOther] = useState<Record<number, string>>({})
  const answerOf = (at: number): string | string[] | StructuredAnswer => {
    const typed = other[at]?.trim() ?? ''
    const labels = picked[at] ?? []
    if (ask.questions[at].multiSelect) return typed ? { selected: labels, other: typed } : labels
    // Single-select custom text travels in its own `other` field so it is never matched against option labels.
    return typed ? { other: typed } : labels[0] || ''
  }
  const values = ask.questions.map((_, at) => answerOf(at))
  const missing = values.findIndex(value => {
    if (typeof value === 'object' && !Array.isArray(value)) {
      const typed = value.other ?? ''
      // eslint-disable-next-line no-control-regex -- Python str.strip also strips U+001C through U+001F.
      const hasOther = typed !== '(notes only)' && /[^\p{White_Space}\x1c-\x1f]/u.test(typed)
      return (value.selected?.length ?? 0) === 0 && !hasOther
    }
    const text = Array.isArray(value) ? value.join(', ') : value
    // eslint-disable-next-line no-control-regex -- Python str.strip also strips U+001C through U+001F.
    return text === '(notes only)' || !/[^\p{White_Space}\x1c-\x1f]/u.test(text)
  })
  const allowHandoff = ask.choices.some(choice => choice.id === 'handoff')
  const answers = Object.fromEntries(ask.questions.map((item, at) => [item.question, values[at]]))
  const tooLong = missing === -1 && pythonJsonLength(answers) > MAX_ANSWER
  const ready = missing === -1 && !tooLong
  const hint = tooLong ? 'Your answers are too long to send. Shorten your own answer.'
    : missing !== -1 && ask.questions.length > 1 ? `Answer question ${missing + 1} to send.` : ''
  const toggle = (at: number, label: string, multi: boolean) => {
    setPicked(old => { const now = old[at] ?? []; return { ...old, [at]: multi ? now.includes(label) ? now.filter(item => item !== label) : [...now, label] : [label] } })
    if (!multi) setOther(old => ({ ...old, [at]: '' }))
  }
  const off = disabled || !!busy
  return <form className="ask-form" onSubmit={event => {
    event.preventDefault()
    if (!off && ready) onAnswer({ choice: 'answer', answers })
  }}>
    {ask.questions.map((item, at) => {
      const multi = !!item.multiSelect
      const name = `ask-${ask.id}-${at}`
      return <fieldset key={at} className="ask-form-question">
        <legend>{ask.questions.length > 1 && <span className="ask-header">Question {at + 1} of {ask.questions.length}{item.header ? ` · ${item.header}` : ''}</span>}
          {ask.questions.length === 1 && item.header && <span className="ask-header">{item.header}</span>}
          <span className="ask-question">{item.question}</span>
          {multi && <span className="ask-form-hint">Choose one or more.</span>}</legend>
        {item.options.map(option => {
          const on = (picked[at] ?? []).includes(option.label)
          return <Fragment key={option.label}><label className={`ask-form-option ${on ? 'on' : ''}`}>
            <input type={multi ? 'checkbox' : 'radio'} name={name} checked={on} disabled={off}
              // keepTypingFocus holds the focus in the text box during the press; the pick takes it, so a phone keyboard closes.
              onChange={event => { event.currentTarget.focus({ preventScroll: true }); toggle(at, option.label, multi) }} />
            <Box checked={on} multi={multi} decorative />
            <span><strong>{option.label}</strong>{option.description && <small>{option.description}</small>}</span></label>
            <OptionPreview text={option.preview} label={option.label} /></Fragment>
        })}
        <label className="ask-form-other"><span>{multi ? 'Add your own answer' : 'Or write your own answer'}</span>
          <input type="text" value={other[at] ?? ''} disabled={off} maxLength={2000} onChange={event => { const value = event.target.value; setOther(old => ({ ...old, [at]: value })); if (!multi && value.trim()) setPicked(old => ({ ...old, [at]: [] })) }} /></label>
      </fieldset>
    })}
    <div className="ask-form-actions">
      <button type="submit" className="primary" disabled={off || !ready}>{busy === 'answer' ? 'Sending…' : ask.questions.length > 1 ? 'Send answers' : 'Send answer'}</button>
      <button type="button" disabled={off} onClick={() => onAnswer({ choice: 'deny' })}>{busy === 'deny' ? 'Sending…' : 'Chat about this'}</button>
      {allowHandoff && <button type="button" disabled={off} onClick={() => onAnswer({ choice: 'handoff' })}>{busy === 'handoff' ? 'Sending…' : 'Answer in the terminal'}</button>}
    </div>
    {hint && <p className="ask-form-hint">{hint}</p>}
  </form>
}

// The native prompt stays open in the terminal while Tether offers the same request in chat.
export function AskBar({ ask, agent, disabled, onOpen, onTerminal }: {
  ask: AskBridge; agent?: string; disabled: boolean; onOpen: () => void; onTerminal: () => Promise<string | null>
}) {
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState('')
  const allowHandoff = ask.choices.some(choice => choice.id === 'handoff')
  return <div className="ask-bar">
    <p role="status">{bridgePromptText(ask, agent)}</p>
    <div className="ask-form-actions">
      <button type="button" className="primary" disabled={busy} onClick={onOpen}>{ask.kind === 'ask' ? 'Answer in chat' : 'Review in chat'}</button>
      {allowHandoff && <button type="button" disabled={disabled || busy || failed === ASK_NO_LONGER_WAITING} onClick={() => {
        setBusy(true); setFailed('')
        void onTerminal().then(error => setFailed(error ?? '')).finally(() => setBusy(false))
      }}>{busy ? 'Sending…' : 'Answer in the terminal'}</button>}
    </div>
    {failed && <p className="info-error" role="alert">{failed}</p>}
  </div>
}
