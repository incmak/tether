// The question that an agent waits on, and the buttons that answer it.
import { useState } from 'react'
import type { MouseEvent } from 'react'
import { failure, NoticeLine } from './Controls'
import type { Notice } from './Controls'
import { terminal, v1 } from './links'
import { send } from './post'
import type { Action, Form, Post, Prompt, Question, Tab, Waiting } from './types'
import type { Body } from './wire'
import { AGENT } from './words'

type Answer = { selected: readonly string[]; other: string }
type Press = (label: string, post: Post, add: Body) => void
const EMPTY: Answer = { selected: [], other: '' }
const SETTLE = 400      // a tap that was meant for what stood here before the card

/** v1 answers a request id once. Other answers need another id. */
const hash = (text: string): string =>
  Array.from(text).reduce((sum, letter) => Math.imul(sum ^ (letter.codePointAt(0) ?? 0), 16_777_619) >>> 0, 2_166_136_261).toString(36)

const Buttons = ({ actions, busy, onPress }: { actions: readonly Action[]; busy: string; onPress: Press }) =>
  actions.map(({ label, tone, act }) => act.kind === 'unsupported'
    ? <span key={label} className="act"><button disabled>{label}</button><small className="small muted">{act.why}</small></span>
    : <button key={label} className={tone} disabled={busy !== ''} onClick={() => onPress(label, act, {})}>{busy === label ? 'Sending…' : label}</button>)

const Ask = ({ question, answer, off, onAnswer }: { question: Question; answer: Answer; off: boolean; onAnswer: (answer: Answer) => void }) => {
  const { multi, options } = question
  const toggle = (label: string) => {
    const others = answer.selected.filter(row => row !== label)
    if (multi) onAnswer({ ...answer, selected: others.length < answer.selected.length ? others : [...others, label] })
    else onAnswer({ selected: [label], other: '' })
  }
  return <fieldset disabled={off}>
    <legend>{question.text}</legend>
    {options.map(option => <label key={option.label} className="choice">
      <input type={multi ? 'checkbox' : 'radio'} name={question.text} checked={answer.selected.includes(option.label)} onChange={() => toggle(option.label)} />
      <span>{option.label}{option.text === '' ? null : <small className="small muted">{option.text}</small>}</span>
    </label>)}
    <input type="text" aria-label="Your own answer" placeholder="Your own answer" value={answer.other}
      onChange={event => onAnswer({ selected: multi || event.target.value === '' ? answer.selected : [], other: event.target.value })} />
  </fieldset>
}

const FormBody = ({ form, busy, onPress }: { form: Form; busy: string; onPress: Press }) => {
  const [step, setStep] = useState(0)
  const [answers, setAnswers] = useState<{ readonly [question: string]: Answer }>({})
  const { questions, submit } = form, question = questions[step]
  if (question === undefined) return null
  const last = step === questions.length - 1, answer = answers[question.text] ?? EMPTY
  const empty = answer.selected.length === 0 && answer.other.trim() === ''
  const finish = () => {
    const fixed = submit.body['requestId']
    onPress('Send answers', submit, {
      answers, requestId: `${(typeof fixed === 'string' ? fixed : form.id).slice(0, 100)}-${hash(JSON.stringify(answers))}`,
    })
  }
  return <>
    <div className="prompt-text" key={step}>
      {questions.length > 1 ? <p className="small muted">{step + 1} of {questions.length}</p> : null}
      <Ask question={question} answer={answer} off={busy !== ''} onAnswer={next => setAnswers({ ...answers, [question.text]: next })} />
    </div>
    <div className="prompt-actions side">
      {last ? <button className="main" disabled={empty || busy !== ''} onClick={finish}>{busy === 'Send answers' ? 'Sending…' : 'Send answers'}</button>
        : <button className="main" disabled={empty} onClick={() => setStep(step + 1)}>Next</button>}
      {step > 0 ? <button disabled={busy !== ''} onClick={() => setStep(step - 1)}>Back</button> : null}
      <Buttons actions={form.actions} busy={busy} onPress={onPress} />
    </div>
  </>
}

const Content = ({ tab, prompt, busy, onPress }: { tab: Tab; prompt: Prompt; busy: string; onPress: Press }) => {
  switch (prompt.kind) {
    case 'pick': return <>
      {prompt.text === '' ? null : <pre className="prompt-text" tabIndex={0}>{prompt.text}</pre>}
      <div className="prompt-actions"><Buttons actions={prompt.actions} busy={busy} onPress={onPress} /></div>
    </>
    case 'form': return <FormBody form={prompt} busy={busy} onPress={onPress} />
    case 'look': return <>
      {prompt.text === '' ? null : <pre className="prompt-text" tabIndex={0}>{prompt.text}</pre>}
      <p className="small muted">Tether cannot answer this screen.</p>
      <div className="prompt-actions"><a className="button main" href={terminal(tab.id)} target="_blank" rel="noopener">Open terminal</a><a className="button" href={v1('chat', tab.id)}>Open in v1</a></div>
    </>
  }
}

type Failed = { id: string; notice: Notice }
const Card = ({ tab, prompt, failed, onFailed }: { tab: Tab; prompt: Prompt; failed: Failed | null; onFailed: (failed: Failed | null) => void }) => {
  const [born] = useState(() => Date.now())
  const [busy, setBusy] = useState('')
  const press = async (label: string, post: Post, add: Body) => {
    setBusy(label)
    onFailed(null)
    const notice = failure(await send(post, add), 'Not sent', `Not sure that ${AGENT[tab.agent]} got your answer.`)
    if (notice !== null) onFailed({ id: prompt.id, notice })
    setTimeout(() => setBusy(''), notice === null ? 3000 : 0)      // an accepted answer removes the card first
  }
  const early = (event: MouseEvent) => {
    if (Date.now() - born > SETTLE) return
    event.preventDefault()
    event.stopPropagation()
  }
  const changed = failed !== null && failed.id !== prompt.id && !failed.notice.unsure
  return <section className="prompt" aria-label={prompt.title} onClickCapture={early}>
    {prompt.kind === 'form' && prompt.questions.some(question => question.text === prompt.title) ? null : <h2>{prompt.title}</h2>}
    {changed ? <p className="small attention" role="status">The question changed. Read it again.</p> : null}
    <Content tab={tab} prompt={prompt} busy={busy} onPress={(label, post, add) => void press(label, post, add)} />
    <NoticeLine notice={failed?.id === prompt.id ? failed.notice : null} tab={tab.id} />
  </section>
}

export default function PromptCard({ tab, waiting }: { tab: Tab; waiting: Waiting }) {
  const [failed, setFailed] = useState<Failed | null>(null)
  return <Card key={waiting.prompt.id} tab={tab} prompt={waiting.prompt} failed={failed} onFailed={setFailed} />
}
