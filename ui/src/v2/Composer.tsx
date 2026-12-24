// The box that Mak types in, and what became of the messages that left it.
import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import type { KeyboardEvent } from 'react'
import { ArrowUp, Paperclip, Square, X } from 'lucide-react'
import { failure, NoticeLine } from './Controls'
import type { Notice } from './Controls'
import './input.css'
import { checkOp, dismissOp, draft, ops, sendAgain, sendMessage } from './ops'
import type { Op } from './ops'
import { ActButton } from './parts'
import { send } from './post'
import type { Act, Held, Json, Tab } from './types'
import { request } from './wire'
import type { Reply } from './wire'
import { AGENT } from './words'

type Attached = { id: string; name: string; path: string }      // path '' = on its way
const attached = new Map<string, readonly Attached[]>()         // per tab, so a look at another tab loses nothing
const said = (text: string): Notice => ({ text, tone: 'muted', unsure: false })
const words = (value: Json | undefined): string => typeof value === 'string' ? value : ''

const useFiles = (tab: Tab, onNotice: (notice: Notice) => void) => {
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
      if (path === '') onNotice({ text: `Not attached: ${reply.why || 'Tether gave no path.'}`, tone: 'error', unsure: false })
      keep((attached.get(tab.id) ?? []).flatMap(old => old.id !== row.id ? [old] : path === '' ? [] : [{ ...row, path }]))
    }
  }
  return { files, keep, attach }
}

const Delivery = ({ tab, op, onEdit }: { tab: Tab; op: Op; onEdit: (text: string) => void }) => {
  const [busy, setBusy] = useState(false)
  const row = useRef<HTMLLIElement>(null)
  useEffect(() => { row.current?.scrollIntoView({ block: 'nearest' }) }, [op.state.kind])      // Chrome returns a promise, which is no cleanup
  const run = async (work: Promise<unknown>) => { setBusy(true); await work; setBusy(false) }
  const again = <button disabled={busy} onClick={() => void run(sendAgain(tab, op))}>Send again</button>
  const state = () => {
    switch (op.state.kind) {
      case 'sending': return <p className="small muted late">Sending…</p>
      case 'accepted': return <p className="small muted">Sent</p>
      case 'refused': return <><p className="small error">Not sent: {op.state.why}</p><button onClick={() => { onEdit(op.text); dismissOp(op) }}>Edit</button></>
      case 'unconfirmed': return op.state.why === 'Tether has no record of it.' ? <><p className="small attention">{op.state.why}</p>{again}</>
        : <><p className="small attention">Not confirmed. It may have arrived. {op.state.why}</p>
          <button disabled={busy} onClick={() => void run(checkOp(op))}>{busy ? 'Checking…' : 'Check'}</button>{again}</>
    }
  }
  return <li ref={row}>
    <p className="message">{op.text}</p>
    {state()}
    {op.state.kind === 'accepted' || op.state.kind === 'unconfirmed'
      ? <button className="bare icon" aria-label="Hide this message" onClick={() => dismissOp(op)}><X size={16} /></button> : null}
  </li>
}

const Waits = ({ tab, held, onReply }: { tab: Tab; held: Held; onReply: (reply: Reply) => void }) => <li>
  <p className="message">{held.where === 'queue' ? held.text : `In the terminal box: "${held.text}"`}</p>
  {held.where === 'queue' ? <p className="small muted">{tab.agent === 'codex' ? 'Sends after this turn' : 'Sends after this step'}</p> : null}
  {held.actions.map(action => <ActButton key={action.label} action={action} onReply={onReply} />)}
</li>

const Wake = ({ agent, wake, onNotice }: { agent: string; wake: Act; onNotice: (notice: Notice | null) => void }) => {
  const [waking, setWaking] = useState(false)
  if (wake.kind === 'unsupported') return <span className="small muted">{wake.why}</span>
  const press = async () => {
    setWaking(true)
    onNotice(null)
    const reply = await send(wake, {}), state = words(reply.body['state'])
    onNotice(failure(reply, 'Not awake', `Not confirmed. ${agent} may still be asleep.`)
      ?? (state === 'needs_input' ? said(`${agent} is awake and asks something first. Answer it, then send your message.`)
        : state === 'starting' ? said(`${agent} is still starting. Wait a moment, then send again.`) : null))
    setTimeout(() => setWaking(false), reply.why === '' ? 1500 : 0)
  }
  return <button className="main" disabled={waking} onClick={() => void press()}>{waking ? 'Waking…' : 'Wake'}</button>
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

const Box = ({ tab }: { tab: Tab }) => {
  const agent = AGENT[tab.agent], { turn, stop } = tab, asleep = turn.kind === 'asleep', working = turn.kind === 'working'
  const [text, setText] = useState(() => draft.get(tab.id, tab.thread) || draft.get(tab.id, ''))
  const [stopping, setStopping] = useState(false)
  const [notice, setNotice] = useState<Notice | null>(null)
  const { files, keep, attach } = useFiles(tab, setNotice)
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
    setNotice(null)
    void sendMessage(tab, message)
  }
  const onReply = (reply: Reply, refused = 'Not done', unsure = 'Not confirmed. Look at the terminal.') => {
    const back = words(reply.body['text']) || words(reply.body['restored']), kept = words(reply.body['kept'])
    if (back !== '') giveBack(back)
    setNotice(failure(reply, refused, unsure) ?? (kept !== '' ? said(kept)
      : words(reply.body['restored']) !== '' ? said('Stopped. Your message is back in the box.') : null))
  }
  const stopNow = async () => {
    if (stop.kind !== 'post' || stopping) return
    setStopping(true)
    setNotice(null)
    const reply = await send(stop, {})
    onReply(reply, 'Could not stop', `Not confirmed. ${agent} may still be working.`)
    setTimeout(() => setStopping(false), reply.why === '' ? 1500 : 0)      // the stream brings the new state just after the answer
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
  return <section className="composer" aria-label="Message">
    {mine.length + held.length === 0 ? null : <ul className="waits">
      {held.map((row, index) => <Waits key={index} tab={tab} held={row} onReply={onReply} />)}
      {mine.map(op => <Delivery key={op.id} tab={tab} op={op} onEdit={giveBack} />)}
    </ul>}
    <NoticeLine notice={notice} tab={tab.id} />
    {tab.send.kind === 'unsupported' && !asleep ? <p className="small attention">{tab.send.why}</p> : null}
    {stop.kind === 'unsupported' && working ? <p className="small muted">{stop.why}</p> : null}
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
        {turn.kind === 'asleep' ? <Wake agent={agent} wake={turn.wake} onNotice={setNotice} />
          : <button className="main" disabled={!canSend} onClick={submit}><ArrowUp size={16} aria-hidden="true" />{working ? 'Queue' : 'Send'}</button>}
      </div>
    </div>
  </section>
}

export default function Composer({ tab }: { tab: Tab }) {
  return <Box key={tab.id} tab={tab} />
}
