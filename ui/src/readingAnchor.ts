export type ReadingAnchor = {
  id: string
  rowOffset: number
  rowRatio: number | null
  text: Text | null
  index: number
  offset: number
}

function characterRect(range: Range, text: Text, index: number): DOMRect | null {
  // A collapsed character uses the next character that takes up space.
  for (; index < text.length; index++) {
    range.setStart(text, index)
    range.setEnd(text, index + 1)
    const rect = range.getClientRects()[0]
    if (rect) return rect
  }
  return null
}

// This runs once per scrolled frame, so it measures as little as it can. Lines run top to bottom, so the last character
// that takes up space is on the text's lowest line. Measuring the whole node instead returns one rect per line
// (8,000 for a 4,000-line code block, 3 ms).
function textEndsAbove(range: Range, text: Text, viewTop: number) {
  for (let index = text.length - 1; index >= Math.max(0, text.length - 64); index--) {
    range.setStart(text, index)
    range.setEnd(text, index + 1)
    const rect = range.getClientRects()[0]
    if (rect) return rect.bottom <= viewTop
  }
  // No measurable character near the end (hidden text, or a long collapsed tail): measure the whole node.
  range.selectNodeContents(text)
  return !Array.from(range.getClientRects()).some(rect => rect.bottom > viewTop)
}

function readingLine(row: HTMLElement, viewTop: number) {
  const walker = row.ownerDocument.createTreeWalker(row, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, node => {
    if (node.nodeType === Node.TEXT_NODE) {
      return (node as Text).data.trim() ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT
    }
    const element = node as Element
    // Most elements the walk meets end above the view; rule those out before the style lookup. An element without a box
    // (display: contents or none) has an empty rect at 0,0 and is not ruled out: its children decide.
    const rect = element.getBoundingClientRect()
    if ((rect.width || rect.height) && rect.bottom <= viewTop) return NodeFilter.FILTER_REJECT
    const { position } = getComputedStyle(element)
    return position === 'absolute' || position === 'fixed' ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_SKIP
  })
  const range = row.ownerDocument.createRange()
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const text = node as Text
    if (textEndsAbove(range, text, viewTop)) continue

    let low = 0, high = text.length
    let line: { text: Text; index: number; offset: number } | null = null
    while (low < high) {
      const index = Math.floor((low + high) / 2)
      const rect = characterRect(range, text, index)
      if (rect && rect.bottom > viewTop) {
        line = { text, index, offset: rect.top - viewTop }
        high = index
      } else {
        low = index + 1
      }
    }
    return line
  }
  return null
}

export function takeReadingAnchor(view: HTMLElement): ReadingAnchor | null {
  const viewTop = view.getBoundingClientRect().top
  for (const row of view.querySelectorAll<HTMLElement>('[data-msg-id]')) {
    const rect = row.getBoundingClientRect()
    if (rect.height <= 0 || rect.bottom <= viewTop) continue
    const rowOffset = rect.top - viewTop
    const rowRatio = rowOffset < 0 ? -rowOffset / rect.height : null
    const line = readingLine(row, viewTop)
    return { id: row.getAttribute('data-msg-id')!, rowOffset, rowRatio, ...(line ?? { text: null, index: 0, offset: 0 }) }
  }
  return null
}

export function restoreReadingAnchor(view: HTMLElement, anchor: ReadingAnchor): boolean {
  const viewTop = view.getBoundingClientRect().top
  const { text, index } = anchor
  if (text?.isConnected && view.contains(text) && index < text.length) {
    const rect = characterRect(view.ownerDocument.createRange(), text, index)
    if (rect) {
      view.scrollTop += rect.top - viewTop - anchor.offset
      return true
    }
  }
  const row = view.querySelector<HTMLElement>(`[data-msg-id="${CSS.escape(anchor.id)}"]`)
  if (!row?.getClientRects().length) return false
  const rect = row.getBoundingClientRect()
  view.scrollTop += rect.top - viewTop + (anchor.rowRatio === null ? -anchor.rowOffset : anchor.rowRatio * rect.height)
  return true
}
