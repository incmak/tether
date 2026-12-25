// The question that an agent waits on, and the buttons that answer it.
import { useEffect, useId, useRef, useState } from 'react'
import type { KeyboardEvent } from 'react'
import { Check } from 'lucide-react'
import { calls, chatCall, endCall, press, running, tabShows } from './calls'
import { terminal, v1 } from './links'
import Markdown from './Markdown'
import { CallLine, useCall, useEarly, useFocus } from './parts'
import type { Action, Form, Look, Pick, Post, Prompt, Question, Tab, Waiting } from './types'
import type { Body } from './wire'
import { AGENT } from './words'

type Answer = { selected: readonly string[]; other: string }
type Press = (label: string, post: Post, add: Body) => void
const EMPTY: Answer = { selected: [], other: '' }
/** 'panel' = in the chat, in full. 'tile' = on Home under its own title, with only what most answers need. */
export type Where = 'panel' | 'tile'

/** v1 answers a request id once. Other answers need another id. */
const hash = (text: string): string =>
  Array.from(text).reduce((sum, letter) => Math.imul(sum ^ (letter.codePointAt(0) ?? 0), 16_777_619) >>> 0, 2_166_136_261).toString(36)

type ButtonsProps = { tab: string; actions: readonly Action[]; busy: string; onPress: Press }
/** What Tether cannot press for Mak is a way to the terminal. */
const Buttons = ({ tab, actions, busy, onPress }: ButtonsProps) =>
  actions.map(({ label, tone, act }) => act.kind === 'unsupported'
    ? <a key={label} className="button" href={terminal(tab)} target="_blank" rel="noopener" title={act.why}>{label} in the terminal</a>
    : <button key={label} className={tone} disabled={busy !== ''} onClick={() => onPress(label, act, {})}>{busy === label ? 'Sending…' : label}</button>)

/** The answers between allow and deny only allow more. In a menu each one is a choice of its own. */
const inMenu = ({ act }: Action): boolean => act.kind === 'post' && act.path === '/mobile/api/menu'
const short = ({ label, act }: Action): boolean => label.length <= 12 && act.kind === 'post'
/** Short ones stand side by side with the main one at the right, below the longer ones. Else each has its own line. */
const Choices = ({ actions: all, where, ...rest }: ButtonsProps & { where: Where }) => {
  const actions = where === 'panel' ? all : all.filter(({ act }) => act.kind === 'post')
  const [main, ...others] = actions, last = others.at(-1)
  if (main === undefined || last === undefined || inMenu(main) || !short(main) || !short(last)) return <div className="answers"><Buttons actions={actions} {...rest} /></div>
  const between = others.slice(0, -1)
  return <>
    {where === 'panel' && between.length > 0 && <div className="answers between"><Buttons actions={between} {...rest} /></div>}
    <div className="answers pair"><Buttons actions={[last, main]} {...rest} /></div>
  </>
}

type AskProps = { question: Question; answer: Answer; off: boolean; titled: boolean; where: Where; onAnswer: (answer: Answer) => void; onEnter: () => void }
/** `titled` = the question stands above already. A tile has the line for Mak's own words only when nothing else answers. */
const Ask = ({ question, answer, off, titled, where, onAnswer, onEnter }: AskProps) => {
  const { multi, options } = question, group = useId(), own = where === 'panel' || options.length === 0 || answer.other !== ''
  const toggle = (label: string) => {
    const others = answer.selected.filter(row => row !== label)
    if (multi) onAnswer({ ...answer, selected: others.length < answer.selected.length ? others : [...others, label] })
    else onAnswer({ selected: [label], other: '' })
  }
  return <fieldset disabled={off}>
    <legend className={titled ? 'sr' : ''}>{question.text}</legend>
    <div className="answers options">{options.map(option => <label key={option.label} className="opt">
      <input type={multi ? 'checkbox' : 'radio'} name={group} checked={answer.selected.includes(option.label)} onChange={() => toggle(option.label)} />
      <i className="tick" aria-hidden="true"><Check /></i><b>{option.label}</b>{option.text !== '' && <span>{option.text.replace(/ %/g, '\u00a0%')}</span>}
    </label>)}</div>
    {own && <div className="box own"><input type="text" aria-label="Your own answer" placeholder={options.length === 0 ? 'Your answer' : 'Or write your own answer'} value={answer.other}
      onKeyDown={(event: KeyboardEvent) => { if (event.key === 'Enter' && !event.repeat && !event.nativeEvent.isComposing) onEnter() }}
      onChange={event => onAnswer({ selected: multi || event.target.value === '' ? answer.selected : [], other: event.target.value })} /></div>}
  </fieldset>
}

type Answers = { readonly [question: string]: Answer }
type Draft = { step: number; answers: Answers }
/** Choices not sent yet, by tab and question id: the tile on Home and the panel in the chat show the same ones. */
const kept = new Map<string, Draft>()

const sendWord = (steps: number, picked: number) => steps === 1 && picked > 1 ? `Send ${picked}` : 'Send'

const FormBody = ({ tab, form, where, busy, onPress }: { tab: string; form: Form; where: Where; busy: string; onPress: Press }) => {
  const draft = `${tab} ${form.id}`
  const [{ step, answers }, setDraft] = useState<Draft>(() => kept.get(draft) ?? { step: 0, answers: {} })
  const main = useRef<HTMLButtonElement>(null), early = useEarly(String(step))
  const { questions, submit } = form, question = questions[step]
  useFocus(String(step), () => main.current?.closest('.prompt')?.querySelector('input'))
  if (question === undefined) return null
  const last = step === questions.length - 1, answer = answers[question.text] ?? EMPTY
  const empty = answer.selected.length === 0 && answer.other.trim() === ''
  const change = (next: Draft) => { kept.set(draft, next); setDraft(next) }
  const finish = () => {
    const fixed = submit.body['requestId']
    onPress('Send', submit, {
      answers, requestId: `${(typeof fixed === 'string' ? fixed : form.id).slice(0, 100)}-${hash(JSON.stringify(answers))}`,
    })
  }
  const others = step === 0 && where === 'panel' ? form.actions : []
  const label = last ? sendWord(questions.length, answer.selected.length) : 'Next question'
  return <>
    {questions.length > 1 && <p className="prompt-step muted">Question {step + 1} of {questions.length}</p>}
    <Ask key={step} question={question} answer={answer} off={busy !== ''} titled={where === 'tile' && question.text === form.title} where={where}
      onAnswer={next => change({ step, answers: { ...answers, [question.text]: next } })} onEnter={() => { main.current?.focus(); main.current?.click() }} />
    {others.length > 1 && <div className="answers others"><Buttons tab={tab} actions={others} busy={busy} onPress={onPress} /></div>}
    <div className="answers pair ends" onClickCapture={early}>
      {step > 0 && <button disabled={busy !== ''} onClick={() => change({ step: step - 1, answers })}>Back</button>}
      {others.length === 1 && <Buttons tab={tab} actions={others} busy={busy} onPress={onPress} />}
      <button ref={main} className="main" disabled={empty || busy !== ''} onClick={last ? finish : () => change({ step: step + 1, answers })}>{busy === 'Send' ? 'Sending…' : label}</button>
    </div>
  </>
}

/** A flag, a path or a branch name moves to the next line in one piece when it fits there. */
const inWords = (text: string) => text.split(/(\s+)/).map((part, index) => index % 2 === 0 ? <span key={index}>{part}</span> : part)
/** A plan that begins with the heading "Plan" says it twice. */
const Text = ({ prompt: { text, format } }: { prompt: Pick | Look }) => text === '' ? null
  : format === 'markdown' ? <div className="prompt-text" tabIndex={0}><Markdown text={text.replace(/^#+ Plan\s*\n/, '')} /></div> : <pre className="prompt-text" tabIndex={0}>{inWords(text)}</pre>

type ContentProps = { tab: Tab; prompt: Prompt; where: Where; busy: string; onPress: Press }
const Content = ({ tab, prompt, where, busy, onPress }: ContentProps) => {
  switch (prompt.kind) {
    case 'pick': return <>
      {(where === 'panel' || prompt.format === 'code') && <Text prompt={prompt} />}
      <Choices tab={tab.id} actions={prompt.actions} where={where} busy={busy} onPress={onPress} />
    </>
    case 'form': return <FormBody tab={tab.id} form={prompt} where={where} busy={busy} onPress={onPress} />
    case 'look': return <>
      <Text prompt={prompt} />
      {/* A permission shows on Claude's screen up to a second before its hook brings the answers. */}
      <p className="muted later">Tether cannot answer this screen.</p>
      <div className="answers pair later"><a className="button" href={v1('chat', tab.id)}>Open in v1</a><a className="button main" href={terminal(tab.id)} target="_blank" rel="noopener">Open terminal</a></div>
    </>
  }
}

const Card = ({ tab, prompt, where }: { tab: Tab; prompt: Prompt; where: Where }) => {
  const early = useEarly()
  // One name for all questions of a chat: a new card can then tell that the last answer met an old question.
  const name = chatCall(tab, 'answer'), pressed = useCall(name), mine = pressed?.what.startsWith(`${prompt.id} `) === true
  const answer = (label: string, post: Post, add: Body) => {
    const shown = tabShows(tab.id, ({ turn }) => turn.kind !== 'waiting' || turn.prompt.id !== prompt.id)
    const over = tabShows(tab.id, ({ turn }) => turn.kind !== 'waiting')      // no card is left to say that it was refused
    void press(name, `${prompt.id} ${label}`, post, add, call => call.kind === 'refused' ? over() : shown())
  }
  return <section className="prompt" aria-label={prompt.title} onClickCapture={early}>
    {where === 'tile' || prompt.kind === 'form' || prompt.title === '' ? null : <h2>{prompt.title}</h2>}
    {!mine && pressed?.call.kind === 'refused' ? <p className="attention" role="status">The question changed. Read it again.</p> : null}
    <Content tab={tab} prompt={prompt} where={where} busy={mine ? running(pressed).slice(prompt.id.length + 1) : ''} onPress={answer} />
    {mine ? <CallLine name={name} tab={tab.id} refused="Not sent" unsure={`Not sure that ${AGENT[tab.agent]} got your answer.`} /> : null}
  </section>
}

export default function PromptCard({ tab, waiting, where }: { tab: Tab; waiting: Waiting; where: Where }) {
  const name = chatCall(tab, 'answer')
  // The last question is gone, or Mak looks elsewhere: nothing is left to say, except about an answer on its way.
  useEffect(() => () => { if (running(calls.get().get(name)) === '') endCall(name) }, [name])
  return <Card key={waiting.prompt.id} tab={tab} prompt={waiting.prompt} where={where} />
}
