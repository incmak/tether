// What a tool call got and gave. It loads when Mak opens the row, and again when the result arrives.
import { useEffect, useState } from 'react'
import { CopyButton } from './Markdown'
import type { Detail, Tool } from './types'
import { detail } from './wire'

type PicturesProps = { route: 'message-image' | 'tool-image'; chat: string; id: string; count: number }
export const Pictures = ({ route, chat, id, count }: PicturesProps) => {
  const [pane = '', , ...run] = chat.split('/')
  if (count === 0) return null
  if (run.join('/') !== '') return <p className="small muted">{count === 1 ? '1 image' : `${count} images`}. Tether shows images only in the main chat.</p>
  const address = (n: number) => `/mobile/api/${route}?${new URLSearchParams({ session: pane, [route === 'tool-image' ? 'id' : 'key']: id, n: String(n) })}`
  return <div className="pictures">{Array.from({ length: count }, (_, n) =>
    <a key={n} href={address(n)} target="_blank" rel="noopener noreferrer"><img src={`${address(n)}&size=small`} alt={`Image ${n + 1}`} loading="lazy" /></a>)}</div>
}

const shade = (line: string): string => {
  if (/^(\+\+\+|---|diff |index )/.test(line)) return 'muted'
  if (line.startsWith('@@')) return 'hunk'
  return line.startsWith('+') ? 'added' : line.startsWith('-') ? 'gone' : ''
}
const Diff = ({ text }: { text: string }) =>
  <pre className="diff">{text.split('\n').map((line, n) => <span key={n} className={shade(line)}>{line}{'\n'}</span>)}</pre>

const Part = ({ name, text, diff }: { name: string; text: string; diff: boolean }) => <div className="part">
  <header className="small muted">{name}<CopyButton what={name.toLowerCase()} read={() => text} /></header>
  {diff ? <Diff text={text} /> : <pre>{text}</pre>}
</div>

const Loaded = ({ chat, tool, got }: { chat: string; tool: Tool; got: Detail }) => <>
  {got.input !== '' && <Part name="Input" text={got.input} diff={false} />}
  {got.cut && <p className="small muted">Showing the last 64 KB</p>}
  {got.output !== '' && <Part name={got.format === 'diff' ? 'Changes' : 'Output'} text={got.output} diff={got.format === 'diff'} />}
  {got.output === '' && got.images === 0 && tool.state !== 'running' && <p className="small muted">No output</p>}
  <Pictures route="tool-image" chat={chat} id={tool.id} count={got.images} />
</>

export default function ToolDetail({ chat, tool }: { chat: string; tool: Tool }) {
  const [got, setGot] = useState<Detail | string | null>(null)
  const [tries, setTries] = useState(0)
  useEffect(() => {
    let wanted = true
    void detail(chat, tool).then(answer => { if (wanted) setGot(answer) })
    return () => { wanted = false }
  }, [chat, tool, tries])
  return <div className="detail">
    {got === null && <p className="small muted late">Loading…</p>}
    {typeof got === 'string' && <p className="small error" role="alert">
      The output did not load: {got} <button onClick={() => { setGot(null); setTries(tries + 1) }}>Try again</button></p>}
    {got !== null && typeof got === 'object' && <Loaded chat={chat} tool={tool} got={got} />}
  </div>
}
