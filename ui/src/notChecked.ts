// B1546: a reply that covers only part of a check says so on a line that starts with "Not checked:" (server/autonomy.py
// NOT_CHECKED). The chat shows that line, and the list right below it, as a red callout. server/attention.py
// not_checked_text reads the same line for the notification; test_not_checked.cjs keeps the two in step.

const LEAD = String.raw`(?:(?:[-•>]|\d{1,2}[.)])\s*)?`
const LABEL = String.raw`(?:\*\*|__)?Not checked(?:\*\*|__)?\s*:(?:\*\*|__)?`
const LINE = new RegExp(`^${LEAD}${LABEL}\\s*(.*)$`, 'i')
const LIST_ITEM = /^(?:[-*+•]|\d{1,2}[.)])\s+(.+)$/
const FENCE = /^ {0,3}(`{3,}|~{3,})(.*)$/
// A label at the start of a line of its own paragraph text: no bullet, quote or code indent.
const OWN_LINE = new RegExp(`^ {0,3}${LABEL}`, 'i')
const LIMIT = 160

/** The lines outside fenced code; a fence line reads as blank. */
function prose(text: string): string[] {
  let fence = ''
  return text.split('\n').map(line => {
    const match = FENCE.exec(line)
    if (match) {
      const [, mark = '', rest = ''] = match
      if (!fence) fence = mark
      else if (mark.startsWith(fence) && !rest.trim()) fence = ''
      return ''
    }
    return fence ? '' : line.trim()
  })
}

/** What the first "Not checked:" line says was skipped, or null. A bare label takes the list or line below it. */
export function notCheckedText(reply: string | null | undefined): string | null {
  const lines = prose(String(reply ?? ''))
  for (const [at, own] of lines.entries()) {
    const match = LINE.exec(own)
    if (!match) continue
    let text = match[1] ?? ''
    if (!text.trim()) {
      const rest = lines.slice(at + 1)
      while (rest.length && !rest[0]) rest.shift()
      const items: string[] = []
      for (const line of rest) {
        const item = LIST_ITEM.exec(line)
        if (!item) break
        items.push(item[1] ?? '')
      }
      text = items.length ? items.join('; ') : rest[0] ?? ''
    }
    text = text.replace(/[*`]/g, '').split(/\s+/).filter(Boolean).join(' ')
    return text ? text.length <= LIMIT ? text : text.slice(0, LIMIT - 1).trimEnd() + '…' : null
  }
  return null
}

/** Markdown preprocess: a label line inside a paragraph starts a paragraph of its own, so the callout holds only it. */
export function separateNotChecked(text: string): string {
  if (!/not checked/i.test(text)) return text
  const lines = text.split('\n')
  let fence = ''
  const out: string[] = []
  lines.forEach((line, at) => {
    const match = FENCE.exec(line)
    if (match) {
      const [, mark = '', rest = ''] = match
      if (!fence) fence = mark
      else if (mark.startsWith(fence) && !rest.trim()) fence = ''
    } else if (!fence && at > 0 && lines[at - 1]?.trim() && OWN_LINE.test(line)) {
      out.push('')
    }
    out.push(line)
  })
  return out.join('\n')
}

/** The message the callout's button writes: each skipped item on its own line. */
export function checkRequest(parts: { text: string; item: boolean }[]): string {
  const lines = parts.map(part => ({ ...part, text: part.text.replace(/\s+/g, ' ').trim() })).filter(part => part.text)
  return lines.length ? `Please check what you did not check:\n${lines.map(part => part.item ? `- ${part.text}` : part.text).join('\n')}` : ''
}

/** Put the request below what is already in the message box. A second press adds nothing. */
export function addCheckRequest(draft: string, request: string): string {
  if (!request || draft.includes(request)) return draft
  return draft.trim() ? `${draft.trimEnd()}\n${request}` : request
}

type Node = { type: string; value?: string; children?: Node[]; data?: { hName?: string; hProperties?: Record<string, unknown> } }
const START = /^\s*Not checked\s*:\s*/i

/** Remove the "Not checked:" label from the start of a paragraph. False when the paragraph does not start with it. */
function takeLabel(paragraph: Node): boolean {
  const kids = paragraph.children ?? []
  const first = kids[0]
  if (!first) return false
  if (first.type === 'text') {
    const match = START.exec(first.value ?? '')
    if (!match) return false
    first.value = first.value!.slice(match[0].length)
    if (!first.value) kids.shift()
    return true
  }
  if ((first.type !== 'strong' && first.type !== 'emphasis') || first.children?.length !== 1) return false
  const inner = first.children[0]
  if (inner?.type !== 'text') return false
  const value = inner.value ?? ''
  const next = kids[1]
  if (START.test(value)) {
    inner.value = value.replace(START, '')
    if (inner.value) return true  // **Not checked: the logs**
  } else if (/^\s*Not checked\s*$/i.test(value) && next?.type === 'text' && /^\s*:/.test(next.value ?? '')) {
    next.value = next.value!.replace(/^\s*:/, '')  // **Not checked**: the logs
  } else return false
  kids.shift()
  if (kids[0]?.type === 'text') {
    kids[0].value = kids[0].value!.trimStart()
    if (!kids[0].value) kids.shift()
  }
  if (kids[0]?.type === 'break') kids.shift()
  return true
}

/** Remark plugin: wrap a paragraph that starts with "Not checked:", and the list below it, in an aside the chat shows in red. */
export function remarkNotChecked() {
  const walk = (node: Node) => {
    const kids = node.children
    if (!kids || node.type === 'code' || node.type === 'paragraph') return
    for (let at = 0; at < kids.length; at++) {
      const child = kids[at]!
      if (child.type !== 'paragraph' || !takeLabel(child)) { walk(child); continue }
      const bare = !child.children?.length
      const inside = bare ? [] : [child]
      let end = at + 1
      if (bare && kids[end]?.type === 'paragraph') inside.push(kids[end++]!)
      if (kids[end]?.type === 'list') inside.push(kids[end++]!)
      kids.splice(at, end - at, { type: 'notChecked', data: { hName: 'aside', hProperties: { className: ['not-checked'] } }, children: inside })
    }
  }
  return (tree: Node) => walk(tree)
}
