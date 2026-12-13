type TextTarget = { kind: 'text'; text: Text; index: number; offset: number }
type BoxTarget = { kind: 'box'; element: Element; offset: number; ratio: number | null }

export type ReadingAnchor = {
  id: string
  rowOffset: number
  rowRatio: number | null
  target: TextTarget | BoxTarget | null
}

const replacedElements = new Set(['img', 'svg', 'video', 'canvas', 'iframe', 'object', 'embed'])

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

// Anchor to the first visible line or replaced element. With no visible leaf, use the row.
function readingTarget(row: HTMLElement, viewTop: number, viewBottom: number): ReadingAnchor['target'] {
  let boxRect!: DOMRect
  const walker = row.ownerDocument.createTreeWalker(row, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, node => {
    if (node.nodeType === Node.TEXT_NODE) {
      return (node as Text).data.trim() ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT
    }
    const element = node as Element
    // Skip subtrees above the view before looking up styles. For boxless wrappers, check the children.
    const rect = element.getBoundingClientRect()
    if ((rect.width || rect.height) && rect.bottom <= viewTop) return NodeFilter.FILTER_REJECT
    if (replacedElements.has(element.localName)) {
      if (rect.width <= 0 || rect.height <= 0) return NodeFilter.FILTER_REJECT
      boxRect = rect
      return NodeFilter.FILTER_ACCEPT
    }
    const { position } = getComputedStyle(element)
    return position === 'absolute' || position === 'fixed' ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_SKIP
  })
  const range = row.ownerDocument.createRange()
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (node.nodeType === Node.ELEMENT_NODE) {
      if (boxRect.top >= viewBottom) return null
      const offset = boxRect.top - viewTop
      return { kind: 'box', element: node as Element, offset, ratio: offset < 0 ? -offset / boxRect.height : null }
    }
    const text = node as Text
    if (textEndsAbove(range, text, viewTop)) continue

    let low = 0, high = text.length
    let line: TextTarget | null = null
    while (low < high) {
      const index = Math.floor((low + high) / 2)
      const rect = characterRect(range, text, index)
      if (rect && rect.bottom > viewTop) {
        line = rect.top < viewBottom ? { kind: 'text', text, index, offset: rect.top - viewTop } : null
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
  const viewBottom = viewTop + view.clientHeight
  const rows = view.querySelectorAll<HTMLElement>('[data-msg-id]')
  // Skip whole blocks above the reader. Nested watch replies can end before
  // their parent, and hidden rows have no position. Scan from the proven
  // lower bound if a midpoint is not an ordinary transcript row.
  let low = 0, high = rows.length
  while (high - low > 4) {
    const mid = (low + high) >>> 1
    const row = rows[mid]
    const rect = row.getBoundingClientRect()
    if (!rect.height || row.parentElement?.closest('[data-msg-id]')) break
    if (rect.bottom <= viewTop) low = mid + 1
    else high = mid
  }
  for (let index = low; index < rows.length; index++) {
    const row = rows[index]
    const rect = row.getBoundingClientRect()
    if (rect.height <= 0 || rect.bottom <= viewTop) continue
    const rowOffset = rect.top - viewTop
    const rowRatio = rowOffset < 0 ? -rowOffset / rect.height : null
    return { id: row.getAttribute('data-msg-id')!, rowOffset, rowRatio, target: readingTarget(row, viewTop, viewBottom) }
  }
  return null
}

export function restoreReadingAnchor(view: HTMLElement, anchor: ReadingAnchor): boolean {
  const viewTop = view.getBoundingClientRect().top
  const { target } = anchor
  if (target?.kind === 'text') {
    const { text, index, offset } = target
    if (text.isConnected && view.contains(text) && index < text.length) {
      const rect = characterRect(view.ownerDocument.createRange(), text, index)
      if (rect) {
        view.scrollTop += rect.top - viewTop - offset
        return true
      }
    }
  } else if (target?.kind === 'box' && target.element.isConnected && view.contains(target.element)) {
    const { element, offset, ratio } = target
    const rect = element.getBoundingClientRect()
    if (rect.height > 0) {
      view.scrollTop += rect.top - viewTop + (ratio === null ? -offset : ratio * rect.height)
      return true
    }
  }
  const row = view.querySelector<HTMLElement>(`[data-msg-id="${CSS.escape(anchor.id)}"]`)
  if (!row?.getClientRects().length) return false
  const rect = row.getBoundingClientRect()
  view.scrollTop += rect.top - viewTop + (anchor.rowRatio === null ? -anchor.rowOffset : anchor.rowRatio * rect.height)
  return true
}
