import { useId, useRef, useState } from 'react'
import { TextMessagePartProvider } from '@assistant-ui/react'
import { Markdown } from './Messages'
import { formatNeedsYouReply, mergeNeedsYouDraft, parseShortcutPicks, type NeedsYouBlock } from './needsYouBlock'

export type PrefillDraft = (edit: (current: string) => string, focus?: boolean) => void

/** Inline markdown inside a single span so code chips, bold and file links stay native without extra <p> margins. */
function InlineMarkdown({ text }: { text: string }) {
  return <span className="ny-inline-md"><TextMessagePartProvider text={text}><Markdown /></TextMessagePartProvider></span>
}

export function NeedsYouCard({ block, onPrefill }: { block: NeedsYouBlock; onPrefill?: PrefillDraft }) {
  const baseId = useId()
  const headingId = `${baseId}-heading`
  const [picks, setPicks] = useState<Record<string, string | null>>({})
  const lastWritten = useRef('')

  const applyPicks = (next: Record<string, string | null>, reply: string, focus: boolean) => {
    const previous = lastWritten.current
    lastWritten.current = reply
    setPicks(next)
    onPrefill?.(current => mergeNeedsYouDraft(current, previous, reply), focus)
  }

  const select = (num: string, code: string) => {
    const next = { ...picks, [num]: code }
    applyPicks(next, formatNeedsYouReply(block.items, next), false)
  }

  const unselect = (num: string) => {
    const next = { ...picks, [num]: null }
    applyPicks(next, formatNeedsYouReply(block.items, next), false)
  }

  const fillShortcut = () => {
    if (!block.shortcut) return
    const next = parseShortcutPicks(block.shortcut, block.items)
    applyPicks(Object.keys(next).length ? next : picks, block.shortcut, true)
  }

  return <>
    {block.before && <TextMessagePartProvider text={block.before}><Markdown /></TextMessagePartProvider>}
    <section className="needs-you-block" aria-labelledby={headingId}>
      <h3 className="needs-you-heading" id={headingId}>{block.heading}</h3>
      {block.intro && <div className="needs-you-intro"><TextMessagePartProvider text={block.intro}><Markdown /></TextMessagePartProvider></div>}
      {block.items.length > 0 ? <ol>
        {block.items.map(item => {
          const leadId = `${baseId}-item-${item.num}`
          const groupName = `${baseId}-q-${item.num}`
          return <li key={item.num}>
            <span className="needs-you-item-lead" id={leadId}><InlineMarkdown text={item.lead} /></span>
            {item.options.length > 0 && (onPrefill
              ? <div className="ny-choices" role="radiogroup" aria-labelledby={leadId}>
                {item.options.map(option => {
                  const checked = picks[item.num] === option.code
                  return <label key={option.code} className="ny-choice">
                    <input
                      type="radio"
                      className="ny-radio"
                      name={groupName}
                      value={option.code}
                      checked={checked}
                      onChange={() => select(item.num, option.code)}
                      onClick={() => { if (checked) unselect(item.num) }}
                    />
                    <span className="ny-choice-text">
                      <span className="needs-you-opt">{option.letter}</span>
                      {option.recommended && <> <span className="needs-you-rec">(recommended)</span></>}
                      {': '}
                      <InlineMarkdown text={option.text} />
                    </span>
                  </label>
                })}
              </div>
              : <ul className="ny-static-options">
                {item.options.map(option => <li key={option.code}>
                  <span className="needs-you-opt">{option.letter}</span>
                  {option.recommended && <> <span className="needs-you-rec">(recommended)</span></>}
                  {': '}
                  <InlineMarkdown text={option.text} />
                </li>)}
              </ul>)}
            {item.extra && <div className="needs-you-extra"><TextMessagePartProvider text={item.extra}><Markdown /></TextMessagePartProvider></div>}
          </li>
        })}
      </ol> : block.body ? <div className="needs-you-body"><TextMessagePartProvider text={block.body}><Markdown /></TextMessagePartProvider></div> : null}
      {block.urgent && <p className="needs-you-urgent"><strong>Urgent:</strong> <InlineMarkdown text={block.urgent} /></p>}
      {(block.next || (block.shortcut && onPrefill)) && <div className="needs-you-next">
        {block.next && <div className="needs-you-next-copy"><strong>Next:</strong> <InlineMarkdown text={block.next} /></div>}
        {block.shortcut && onPrefill && <button type="button" className="ny-fill-btn" onClick={fillShortcut}>Reply {block.shortcut}</button>}
      </div>}
    </section>
  </>
}
