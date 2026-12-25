// Agent text as Markdown. Raw HTML stays text, and nothing loads from another server by itself.
import { memo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { Check, Copy, TriangleAlert } from 'lucide-react'
import ReactMarkdown from 'react-markdown'
import type { Components, ExtraProps, Options } from 'react-markdown'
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
    {said === 'Copied' ? <Check /> : <Copy />}{said === 'Not copied' && <span className="small">{said}</span>}
  </button>
}

const Code = ({ children }: { children?: ReactNode }) => {
  const box = useRef<HTMLPreElement>(null)
  return <div className="code"><pre ref={box}>{children}</pre><CopyButton what="code" read={() => box.current?.textContent ?? ''} /></div>
}
// A path on the server is not an address that this page can open.
const Link = ({ href = '', children }: { href?: string | undefined; children?: ReactNode }) => /^(https?|mailto):/i.test(href)
  ? <a href={href} target="_blank" rel="noopener noreferrer">{children}</a> : <span className="path" title={href}>{children}</span>

/** '**One rounding step.** It adds …': the bold sentence is the title of its list item. */
const titled = (node: ExtraProps['node']): boolean => {
  const real = node?.children.find(child => child.type === 'element' || (child.type === 'text' && child.value.trim() !== ''))
  const [first] = real?.type === 'element' && real.tagName === 'p' ? real.children : [real]
  const words = first?.type === 'element' && first.tagName === 'strong' ? first.children.at(-1) : undefined
  return words?.type === 'text' && words.value.endsWith('.')
}

type PluggableList = NonNullable<Options['rehypePlugins']>
const PARTS: Components = {
  pre: ({ children }) => <Code>{children}</Code>,
  aside: ({ children }) => <aside className="not-checked"><TriangleAlert aria-hidden="true" /><div><b>Not checked:</b> {children}</div></aside>,
  li: ({ node, className, children }) => <li className={titled(node) ? 'titled' : className}>{children}</li>,
  table: ({ children }) => <div className="table"><table>{children}</table></div>,
  a: ({ href, children }) => <Link href={href}>{children}</Link>,
  img: ({ src, alt }) => <Link href={typeof src === 'string' ? src : ''}>{alt || 'Image'}</Link>,
}
const REMARK = [remarkGfm, remarkNotChecked]
const REHYPE: PluggableList = [[rehypeSanitize, { ...defaultSchema, tagNames: [...defaultSchema.tagNames ?? [], 'aside'] }]]

export default memo(function Markdown({ text }: { text: string }) {
  return <div className="markdown"><ReactMarkdown remarkPlugins={REMARK} rehypePlugins={REHYPE} components={PARTS}>{separateNotChecked(text)}</ReactMarkdown></div>
})
