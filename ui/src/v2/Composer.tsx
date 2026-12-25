// The box that Mak types in, and what became of the messages that left it.
import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import type { KeyboardEvent } from 'react'
import { ArrowUp, Paperclip, Square, X } from 'lucide-react'
import { chatCall, press, running, tabShows } from './calls'
import './input.css'
import { checkable, checkOp, dismissOp, draft, NO_RECORD, ops, sendAgain, sendMessage } from './ops'
import type { Op } from './ops'
import { ActButton, CallLine, useCall, useNow } from './parts'
import { send } from './post'
import type { Act, Held, Json, Tab } from './types'
import { request } from './wire'
import type { Reply } from './wire'
import { AGENT } from './words'

type Attached = { id: string; name: string; path: string }      // path '' = on its way
const attached = new Map<string, readonly Attached[]>()         // per tab, so a look at another tab loses nothing
const words = (value: Json | undefined): string => typeof value === 'string' ? value : ''

const useFiles = (tab: Tab, onProblem: (text: string) => void) => {
  const [files, setFiles] = useState(() => (attached.get(tab.id) ?? []).filter(file => file.path !== ''))
  const keep = (next: readonly Attached[]) => { attached.set(tab.id, next); setFiles([...next]) }
  const attach = async (chosen: readonly File[]) => {
    for (const file of chosen) {
      const row = { id: crypto.randomUUID(), name: file.name, path: '' }
      keep([...(attached.get(tab.id) ?? []), row])
      const reply = await request('/mobile/api/upload', { method: 'POST', body: file, headers: {
        'X-Codex-Mobile': '1', 'X-Session': tab.id, 'X-Thread': tab.thread, 'X-Filename': encodeURIComponent(file.name),
        'Content-Type': file.type || 'application/octet-stream',
      } })
      const path = words(reply.body['path'])
      if (path === '') onProblem(`Not attached: ${reply.why || 'Tether gave no path.'}`)
      keep((attached.get(tab.id) ?? []).flatMap(old => old.id !== row.id ? [old] : path === '' ? [] : [{ ...row, path }]))
    }
  }
  return { files, keep, attach }
}

const Delivery = ({ tab, op, onEdit }: { tab: Tab; op: Op; onEdit: (text: string) => void }) => {
  const [busy, setBusy] = useState(false)
  const row = useRef<HTMLLIElement>(null), old = !checkable(op, useNow(10))
  useEffect(() => { row.current?.scrollIntoView({ block: 'nearest' }) }, [op.state.kind])      // Chrome returns a promise, which is no cleanup
  const run = async (work: Promise<unknown>) => { setBusy(true); await work; setBusy(false) }
  const again = <button disabled={busy} onClick={() => void run(sendAgain(tab, op))}>Send again</button>
  const edit = <button onClick={() => { onEdit(op.text); dismissOp(op) }}>Edit</button>
  const state = () => {
    switch (op.state.kind) {
      case 'sending': return <p className="small muted late">Sending…</p>
      case 'accepted': return <p className="small muted">Sent</p>
      case 'refused': return <><p className="small error">Not sent: {op.state.why}</p>{edit}</>
      case 'unconfirmed': return old ? <><p className="small attention">Too old to check. Look at the chat before you send it again.</p>{edit}</>
        : op.state.why === NO_RECORD ? <><p className="small attention">{NO_RECORD}</p>{again}</>
          : <><p className="small attention">Not confirmed. It may have arrived. {op.state.why}</p>
            <button disabled={busy} onClick={() => void run(checkOp(op))}>{busy ? 'Checking…' : 'Check'}</button>{again}</>
    }
  }
  return <li ref={row}>
    <p className="message">{op.text}</p>
    {state()}
    {op.state.kind === 'sending' ? null
      : <button className="bare icon" aria-label="Hide this message" onClick={() => dismissOp(op)}><X size={16} /></button>}
  </li>
}

const Waits = ({ tab, held, onReply }: { tab: Tab; held: Held; onReply: (reply: Reply) => void }) => {
  const name = chatCall(tab, `held/${held.where}/${held.text}`)
  const gone = tabShows(tab.id, now => now.held.kind === 'known' && !now.held.value.some(row => row.where === held.where && row.text === held.text))
  return <li>
    <p className="message">{held.where === 'queue' ? held.text : `In the terminal box: "${held.text}"`}</p>
    {held.where === 'queue' ? <p className="small muted">{tab.agent === 'codex' ? 'Sends after this turn' : 'Sends after this step'}</p> : null}
    {held.actions.map(action => <ActButton key={action.label} name={name} action={action} shown={gone} onReply={onReply} />)}
    <CallLine name={name} tab={tab.id} refused="Not done" unsure="Not confirmed. Look at the terminal." />
  </li>
}

const WOKE: { readonly [state: string]: string } = {
  needs_input: 'is awake and asks something first. Answer it, then send your message.', starting: 'is still starting. Wait a moment, then send again.',
}
const Wake = ({ tab, wake, onSaid }: { tab: Tab; wake: Act; onSaid: (text: string) => void }) => {
  const name = chatCall(tab, 'wake'), waking = running(useCall(name)) !== ''
  if (wake.kind === 'unsupported') return <span className="small muted">{wake.why}</span>
  const go = async () => {
    const reply = await press(name, 'Wake', wake, {}, tabShows(tab.id, ({ turn }) => turn.kind !== 'asleep'))
    const woke = WOKE[words(reply?.body['state'])]
    onSaid(woke === undefined ? '' : `${AGENT[tab.agent]} ${woke}`)
  }
  return <button className="main" disabled={waking} onClick={() => void go()}>{waking ? 'Waking…' : 'Wake'}</button>
}

/** Tells v1 that Mak looks at this chat, so an urgent question does not page him. */
const useOpened = (tab: string, thread: string) => {
  useEffect(() => {
    const opened = () => {
      if (document.visibilityState === 'visible') void send({ kind: 'post', path: '/mobile/api/attention/opened', body: { session: tab, thread: thread || null } }, {})
    }
    opened()
    document.addEventListener('visibilitychange', opened)
    return () => document.removeEventListener('visibilitychange', opened)
  }, [tab, thread])
}

const Lines = ({ tab }: { tab: Tab }) => {
  const agent = AGENT[tab.agent], { turn, stop, send } = tab
  return <>
    <CallLine name={chatCall(tab, 'stop')} tab={tab.id} refused="Could not stop" unsure={`Not confirmed. ${agent} may still be working.`} />
    <CallLine name={chatCall(tab, 'wake')} tab={tab.id} refused="Not awake" unsure={`Not confirmed. ${agent} may still be asleep.`} />
    {send.kind === 'unsupported' && turn.kind !== 'asleep' ? <p className="small attention">{send.why}</p> : null}
    {stop.kind === 'unsupported' && turn.kind === 'working' ? <p className="small muted">{stop.why}</p> : null}
  </>
}

const Box = ({ tab }: { tab: Tab }) => {
  const agent = AGENT[tab.agent], { turn, stop } = tab, asleep = turn.kind === 'asleep', working = turn.kind === 'working'
  const [text, setText] = useState(() => draft.get(tab.id, tab.thread) || draft.get(tab.id, ''))
  const [said, setSaid] = useState('')
  const { files, keep, attach } = useFiles(tab, setSaid)
  const stopName = chatCall(tab, 'stop'), stopping = running(useCall(stopName)) !== ''
  const picker = useRef<HTMLInputElement>(null)
  const mine = useSyncExternalStore(ops.subscribe, ops.get).filter(op => op.tab === tab.id)

  const write = (next: string) => {
    setText(next)
    draft.set(tab.id, '', '')                          // typed before the chat had its first record
    draft.set(tab.id, tab.thread, next)
  }
  const giveBack = (back: string) => {
    const typed = draft.get(tab.id, tab.thread)
    write(typed === '' ? back : `${back}\n\n${typed}`)
  }

  const canSend = tab.send.kind === 'post' && !asleep && (text.trim() !== '' || files.length > 0) && files.every(file => file.path !== '')
  const submit = () => {
    if (!canSend) return
    const message = [...files.map(file => file.path), text.trim()].filter(part => part !== '').join(' ')
    write('')
    keep([])
    setSaid('')
    void sendMessage(tab, message)
  }
  const onReply = ({ body }: Reply) => {
    const restored = words(body['restored']), taken = words(body['text']), back = taken || restored
    if (back !== '') giveBack(back)
    if (taken !== '') mine.filter(op => op.text.trim() === taken.trim()).forEach(dismissOp)
    setSaid(words(body['kept']) || (restored === '' ? '' : 'Stopped. Your message is back in the box.'))
  }
  const stopNow = async () => {
    const { since } = turn
    const reply = await press(stopName, 'Stop', stop, {}, tabShows(tab.id, now => now.turn.kind !== 'working' || now.turn.since !== since))
    if (reply !== null) onReply(reply)
  }

  useOpened(tab.id, tab.thread)
  useEffect(() => {
    const key = (event: globalThis.KeyboardEvent) => {
      if (event.code !== 'Period' || !event.shiftKey || !(event.ctrlKey || event.metaKey)) return
      event.preventDefault()
      void stopNow()
    }
    addEventListener('keydown', key)
    return () => removeEventListener('keydown', key)
  })
  const onKey = (event: KeyboardEvent) => {
    if (event.key !== 'Enter' || event.shiftKey || event.nativeEvent.isComposing || !matchMedia('(pointer: fine)').matches) return
    event.preventDefault()
    submit()
  }

  const held = tab.held.kind === 'known' ? tab.held.value : []
  const queued = (op: Op) => op.state.kind === 'accepted' && held.some(row => row.where === 'queue' && row.text.trim() === op.text.trim())
  const open = mine.filter(op => !queued(op))
  return <section className="composer" aria-label="Message">
    {open.length + held.length === 0 ? null : <ul className="waits">
      {held.map((row, index) => <Waits key={index} tab={tab} held={row} onReply={onReply} />)}
      {open.map(op => <Delivery key={op.id} tab={tab} op={op} onEdit={giveBack} />)}
    </ul>}
    {said === '' ? null : <p className="small muted" role="status">{said}</p>}
    <Lines tab={tab} />
    <div className="box" onDragOver={event => event.preventDefault()} onDrop={event => {
      if (event.dataTransfer.files.length > 0) { event.preventDefault(); void attach(Array.from(event.dataTransfer.files)) }
    }}>
      {files.length === 0 ? null : <ul className="files small">{files.map(file => <li key={file.id}>
        <span className="clip">{file.path === '' ? `Attaching ${file.name}…` : file.name}</span>
        <button className="bare icon" aria-label={`Remove ${file.name}`} onClick={() => keep(files.filter(row => row.id !== file.id))}><X size={16} /></button>
      </li>)}</ul>}
      <textarea rows={1} aria-label={`Message ${agent}`} placeholder={`Message ${agent}`} value={text} onKeyDown={onKey}
        onChange={event => write(event.target.value)}
        onPaste={event => { if (event.clipboardData.files.length > 0) { event.preventDefault(); void attach(Array.from(event.clipboardData.files)) } }} />
      <div className="box-actions">
        <input ref={picker} type="file" multiple hidden onChange={event => { void attach(Array.from(event.target.files ?? [])); event.target.value = '' }} />
        <button className="bare icon" aria-label="Attach files" disabled={asleep} onClick={() => picker.current?.click()}><Paperclip size={18} /></button>
        {stop.kind === 'post' ? <button aria-keyshortcuts="Control+Shift+." disabled={stopping} onClick={() => void stopNow()}>
          <Square size={14} aria-hidden="true" />{stopping ? 'Stopping…' : 'Stop'}</button> : null}
        {turn.kind === 'asleep' ? <Wake tab={tab} wake={turn.wake} onSaid={setSaid} />
          : <button className="main" disabled={!canSend} onClick={submit}><ArrowUp size={16} aria-hidden="true" />{working ? 'Queue' : 'Send'}</button>}
      </div>
    </div>
  </section>
}

export default function Composer({ tab }: { tab: Tab }) {
  return <Box key={tab.id} tab={tab} />
}
