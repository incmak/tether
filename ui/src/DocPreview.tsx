import ReactMarkdown from 'react-markdown'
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

export default function DocPreview({ text }: { text: string }) {
  return <article className="text-viewer-doc">
    <ReactMarkdown remarkPlugins={[remarkGfm]} rehypePlugins={[rehypeRaw, rehypeSanitize]} components={DOC}>{text}</ReactMarkdown>
  </article>
}
