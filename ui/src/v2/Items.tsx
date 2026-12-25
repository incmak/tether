// The rows of a chat: messages, thoughts, notes and tool calls.
import { memo, useCallback, useState } from 'react'
import type { ReactNode } from 'react'
import { ChevronDown } from 'lucide-react'
import Markdown, { CopyButton } from './Markdown'
import { useNow } from './parts'
import ToolDetail, { Pictures } from './ToolDetail'
import type { Item, Note, Say, Tool } from './types'
import { clock, span } from './words'

type Flip = (ids: readonly string[], on: boolean) => void
type Tools = { kind: 'tools'; tools: Tool[] }
type Line = { open: boolean; onFlip: () => void; title: ReactNode; end?: ReactNode; tone: string }

/** One line that opens. */
const Fold = ({ open, onFlip, title, end = '', tone }: Line) =>
  <button className={`bare fold ${tone}`} aria-expanded={open} onClick={onFlip}>
    <span className="fold-text"><span className="clip">{title}</span>{end !== '' && <span className="small num">{end}</span>}</span>
    <ChevronDown aria-hidden="true" />
  </button>

/** The composer puts the path of an attached file into the message (server/uploads.py). The name after the 8 random characters is enough here. */
const UPLOAD = /(?<=^|\s)\S*\/uploads\/[0-9a-f]{8}-(\S+)\s?/g

const Message = memo(({ chat, say }: { chat: string; say: Say }) => {
  const files = say.who === 'you' ? Array.from(say.text.matchAll(UPLOAD), match => match[1] ?? '') : []
  const words = files.length === 0 ? say.text : say.text.replace(UPLOAD, '').trim()
  const text = say.images === 0 ? words : words.replace(/\[Image #\d+\]\s?/g, '').trim()
  return <article className={`say ${say.who}`} tabIndex={-1}>
    {say.who === 'other' && <p className="small muted">From “{say.name}”</p>}
    <Pictures route="message-image" chat={chat} id={say.id} count={say.images} />
    {files.map((file, index) => <p key={index} className="small">Attached: {file}</p>)}
    {text !== '' && (say.who === 'agent' ? <Markdown text={text} /> : <p className="plain">{text}</p>)}
    <footer className="small muted">{say.at > 0 && clock(say.at)}<CopyButton what="message" read={() => say.text} /></footer>
  </article>
})

const Notice = memo(({ note, open, flip }: { note: Note; open: boolean; flip: Flip }) => {
  const tone = { plain: 'muted', unread: 'muted', warn: 'attention', error: 'error' }[note.tone]
  if (note.text === '') return <p className={`note small ${tone}`}>{note.title}</p>
  return <>
    <Fold open={open} onFlip={() => flip([note.id], !open)} title={note.title} tone={tone} />
    {open && <p className="plain detail small">{note.text}</p>}
  </>
})

const Thought = memo(({ id, text, open, flip }: { id: string; text: string; open: boolean; flip: Flip }) => <>
  <Fold open={open} onFlip={() => flip([id], !open)} title="Thought" tone="muted" />
  {open && <p className="plain detail">{text}</p>}
</>)

const Running = ({ since }: { since: number }) => {
  const now = useNow(1)
  return <>{since === 0 ? 'Running' : `Running ${span(now - since)}`}</>
}
const took = (from: number, to: number | null) => to !== null && from > 0 && to - from >= 1 ? span(to - from) : ''
const joined = (...parts: readonly string[]) => parts.filter(part => part !== '').join(', ')

const outcome = (tool: Tool): { end: ReactNode; tone: string } => {
  switch (tool.state) {
    case 'running': return { end: <Running since={tool.at} />, tone: '' }
    case 'done': return { end: joined(tool.note, took(tool.at, tool.ended)), tone: '' }
    case 'failed': return { end: joined('Failed', tool.note), tone: 'error' }
    case 'denied': return { end: tool.note || 'Not allowed', tone: 'attention' }
    case 'stopped': return { end: tool.note || 'Stopped', tone: '' }
    case 'unknown': return { end: tool.note || 'No result recorded', tone: '' }
  }
}
/** A long path keeps its end, because the file name is there. */
const short = (title: string) => title.replace(/^\/\S+(?=\/[^/\s]+\/[^/\s]+$)/, '…')

/** The code font already says that a line is a command. */
const title = ({ name, title }: Tool) => {
  const at = sort(name)
  return <>{at > 0 && name !== title && `${name} `}{at < CODE ? <code>{short(title)}</code> : title}</>
}

type CallProps = { chat: string; tool: Tool; open: boolean; flip: Flip; onRun: (run: string) => void }
const Call = memo(({ chat, tool, open, flip, onRun }: CallProps) => <div className="call">
  <Fold open={open} onFlip={() => flip([tool.id], !open)} title={title(tool)} {...outcome(tool)} />
  {open && <ToolDetail chat={chat} tool={tool} />}
  {tool.run !== '' && <button className="bare to-run small" onClick={() => onRun(tool.run)}>Open its chat</button>}
</div>)

const DID: readonly { names: RegExp; words: (count: number) => string }[] = [
  { names: /^(Bash|Shell|exec|exec_command|run_command)$/, words: n => n === 1 ? 'ran a command' : `ran ${n} commands` },
  { names: /^(Edit|MultiEdit|Write|NotebookEdit|apply_patch|edit_file|write_file)$/, words: n => n === 1 ? 'edited a file' : `edited ${n} files` },
  { names: /^(Read|View image|read_file)$/, words: n => n === 1 ? 'read a file' : `read ${n} files` },
  { names: /^(Grep|Glob|ToolSearch|WebSearch|Web search|search_web)$/, words: n => n === 1 ? 'searched' : `searched ${n} times` },
  { names: /^(Agent|Task|Workflow|invoke_subagent)$/, words: n => n === 1 ? 'started an agent' : `started ${n} agents` },
  { names: /(?:)/, words: n => n === 1 ? 'used a tool' : `used ${n} tools` },
]
const CODE = 3           // the first sorts work on commands and paths
const sort = (name: string) => DID.findIndex(({ names }) => names.test(name))
const BAD = [['failed', 'failed'], ['denied', 'not allowed'], ['stopped', 'stopped'], ['unknown', 'without a result']] as const
/** 'Ran 6 commands, edited 2 files, 1 failed': the two kinds of work that say most, and what went wrong. The rows below tell the rest. */
const summary = (tools: readonly Tool[]): string => {
  const text = DID.flatMap(({ words }, at) => {
    const count = tools.filter(({ name }) => sort(name) === at).length
    return count === 0 ? [] : [words(count)]
  })
  const bad = BAD.map(([state, word]) => [tools.filter(tool => tool.state === state).length, word] as const).filter(([count]) => count > 0)
  const all = joined(...text.slice(0, 2), ...bad.map(([count, word]) => `${count} ${word}`))
  return all.charAt(0).toUpperCase() + all.slice(1)
}

/** Finished neighbours are one line. A call that runs always shows. */
const rows = (items: readonly Item[]): (Exclude<Item, Tool> | Tools)[] => {
  const all: (Exclude<Item, Tool> | Tools)[] = []
  for (const item of items) {
    const last = all.at(-1)
    if (item.kind !== 'tool') all.push(item)
    else if (item.state !== 'running' && last?.kind === 'tools' && last.tools.at(-1)?.state !== 'running') last.tools.push(item)
    else all.push({ kind: 'tools', tools: [item] })
  }
  return all
}

type ItemsProps = { chat: string; items: readonly Item[]; onRun: (run: string) => void }
export default memo(function Items({ chat, items, onRun }: ItemsProps) {
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set())
  const flip = useCallback<Flip>((ids, on) => setOpen(before => {
    const next = new Set(before)
    for (const id of ids) if (on) next.add(id); else next.delete(id)
    return next
  }), [])
  // A group is open when the reader opened it, or one of its rows: that row can join a group while it is open.
  const group = (tools: readonly Tool[]) => {
    const marks = tools.flatMap(tool => [tool.id, `group ${tool.id}`]), many = tools.length > 1
    const shown = marks.some(mark => open.has(mark))
    return <div key={tools[0]?.id}>
      {many && <Fold open={shown} onFlip={() => flip(shown ? marks : marks.slice(1, 2), !shown)} title={summary(tools)} tone="muted wraps" />}
      {(shown || !many) && tools.map(tool => <Call key={tool.id} chat={chat} tool={tool} open={open.has(tool.id)} flip={flip} onRun={onRun} />)}
    </div>
  }
  return rows(items).map(row => {
    switch (row.kind) {
      case 'say': return <Message key={row.id} chat={chat} say={row} />
      case 'think': return <div key={row.id}><Thought id={row.id} text={row.text} open={open.has(row.id)} flip={flip} /></div>
      case 'tools': return group(row.tools)
      case 'note': return <div key={row.id}><Notice note={row} open={open.has(row.id)} flip={flip} /></div>
    }
  })
})
