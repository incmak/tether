import { useMemo } from 'react'
import Markdown from 'react-markdown'
import type { Components } from 'react-markdown'
import rehypeRaw from 'rehype-raw'
import rehypeSanitize from 'rehype-sanitize'
import remarkGfm from 'remark-gfm'

// Preview raw HTML after sanitizing it with GitHub's schema. Web and mail links open in a new tab.
// Other links and images show as text so relative URLs cannot point at Tether and images cannot make requests.
const DOC: Components = {
  a: ({ href = '', id, node, children }) => {
    const name = node?.properties.name
    const anchor = { id, name: typeof name === 'string' ? name : undefined }
    return /^(https?|mailto):/i.test(href)
      ? <a href={href} {...anchor} target="_blank" rel="noopener noreferrer">{children}</a>
      : <span className="doc-link" title={href} {...anchor}>{children}</span>
  },
  img: ({ alt, src }) => <span className="doc-image" title={typeof src === 'string' ? src : undefined}>{alt || 'Image'}</span>,
  table: props => {
    const attributes = { ...props }
    delete attributes.node
    return <div className="doc-table"><table {...attributes} /></div>
  },
  // Markdown task checkboxes have no source position. Authored input elements do.
  input: ({ node, checked }) => node?.position ? null : <input type="checkbox" disabled checked={checked} />,
  source: () => null,
}

const PLUGINS = { remarkPlugins: [remarkGfm], rehypePlugins: [rehypeRaw, rehypeSanitize] }

// The parser can run out of stack on deeply nested HTML. Catch that here, so one file cannot take down the app, and offer Source.
export default function DocPreview({ text, onSource }: { text: string; onSource: () => void }) {
  const doc = useMemo(() => {
    try { return Markdown({ ...PLUGINS, components: DOC, children: text }) }
    catch { return null }
  }, [text])
  if (!doc) return <div className="text-viewer-note" role="alert">
    <p>Preview cannot show this file. Its HTML nests too deeply.</p>
    <button type="button" className="secondary sm" onClick={onSource}>Show Source</button>
  </div>
  return <article className="text-viewer-doc">{doc}</article>
}
