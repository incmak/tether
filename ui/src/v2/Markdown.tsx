// Agent text as Markdown. Raw HTML stays text, and nothing loads from another server by itself.
import { memo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { Check, Copy } from 'lucide-react'
import ReactMarkdown from 'react-markdown'
import type { Components, Options } from 'react-markdown'
import rehypeSanitize, { defaultSchema } from 'rehype-sanitize'
import remarkGfm from 'remark-gfm'
import { remarkNotChecked, separateNotChecked } from '../notChecked'

export const CopyButton = ({ what, read }: { what: string; read: () => string }) => {
  const [said, setSaid] = useState('')
  const copy = async () => {
    try { await navigator.clipboard.writeText(read()); setSaid('Copied') } catch { setSaid('Not copied') }
    setTimeout(() => setSaid(''), 1500)
  }
  return <button className="bare copy" aria-label={said || `Copy ${what}`} title={`Copy ${what}`} onClick={() => void copy()}>
    {said === 'Copied' ? <Check size={16} /> : <Copy size={16} />}{said === 'Not copied' && <span className="small">{said}</span>}
  </button>
}

const Code = ({ children }: { children?: ReactNode }) => {
  const box = useRef<HTMLPreElement>(null)
  return <div className="code"><pre ref={box}>{children}</pre><CopyButton what="code" read={() => box.current?.textContent ?? ''} /></div>
}
// A path on the server is not an address that this page can open.
const Link = ({ href = '', children }: { href?: string | undefined; children?: ReactNode }) => /^(https?|mailto):/i.test(href)
  ? <a href={href} target="_blank" rel="noopener noreferrer">{children}</a> : <span className="path" title={href}>{children}</span>

type PluggableList = NonNullable<Options['rehypePlugins']>
const PARTS: Components = {
  pre: ({ children }) => <Code>{children}</Code>,
  aside: ({ children }) => <aside className="not-checked"><h4>Not checked</h4>{children}</aside>,
  a: ({ href, children }) => <Link href={href}>{children}</Link>,
  img: ({ src, alt }) => <Link href={typeof src === 'string' ? src : ''}>{alt || 'Image'}</Link>,
}
const REMARK = [remarkGfm, remarkNotChecked]
const REHYPE: PluggableList = [[rehypeSanitize, { ...defaultSchema, tagNames: [...defaultSchema.tagNames ?? [], 'aside'] }]]

export default memo(function Markdown({ text }: { text: string }) {
  return <div className="markdown"><ReactMarkdown remarkPlugins={REMARK} rehypePlugins={REHYPE} components={PARTS}>{separateNotChecked(text)}</ReactMarkdown></div>
})
