// The "Held for …" chip in Live: topic notes Friday keeps until they are sent or cleared. Tap to read or clear.
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { StickyNote, X } from 'lucide-react'
import { errorText, type Api } from './api'
import { chipLabel, NOTES_PATH as PATH, type HeldTopic } from './fridayNotes'
import { HeldDraft } from './HeldDraft'
import { otherTopics, placeAfterDrop, withAppended } from './heldNoteFocus'
type HeldNote = HeldTopic['notes'][number]
// `moved`: focus moved on purpose between the tap and the render that applies the plan.
type FocusPlan = {
  from: string
  topic?: { id: string; before: HeldNote[]; tapped: number; dropped: boolean }
  keys: string[]
  otherIds: string[]
  moved?: boolean
  // The last read sent before the drop's own refresh. Lists from later reads do not count.
  until?: number
}

// A note is armed by what it says, not by its place: a refresh can shift places under the finger.
// Twins (one batch can save the same text twice, with the same time) differ by their copy number.
const noteKey = (topicId: string, notes: HeldNote[], index: number) => {
  const note = notes[index]
  const copy = notes.slice(0, index).filter(other => other.at === note.at && other.text === note.text).length
  return `${topicId}\n${note.at}\n${copy}\n${note.text}`
}
const clearKey = (topic: HeldTopic) => `${topic.id}\nclear`
const FOCUSABLE = 'button:not(:disabled), [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'

// `show` asks to put one draft on screen: Friday sends it with a send read-back and when a draft is ready.
export type HeldDraftRequest = { id: string; rev: number; onShown?: () => void }
type Props = { api: Api; topics: HeldTopic[]; read: number; refresh: () => Promise<boolean>; sent: () => number; onEmpty?: () => void; show?: HeldDraftRequest | null }

function matchesDraft(topic: HeldTopic, request: HeldDraftRequest | null) {
  const draft = topic.draft
  return request?.id === topic.id && draft?.state === 'ready' && draft.revisions[draft.revisions.length - 1]?.rev === request.rev
}

export function HeldNotes({ api, topics, read, refresh, sent, onEmpty, show }: Props) {
  const [open, setOpen] = useState(false)
  const [arming, setArming] = useState({ key: '', shape: '' })
  const [problem, setProblem] = useState('')
  const [busy, setBusy] = useState(false)
  const chip = useRef<HTMLButtonElement>(null)
  const root = useRef<HTMLDivElement>(null)
  const sheet = useRef<HTMLDivElement>(null)
  // After a remove, follow a note through the refresh before trying the fallback keys.
  const focusNext = useRef<FocusPlan | null>(null)
  const inFlight = useRef<FocusPlan | null>(null)
  // Stops the focusin listener of the drop in flight. It runs when the plan applies, or at unmount if that comes first.
  const stopWatch = useRef<(() => void) | null>(null)
  useEffect(() => () => stopWatch.current?.(), [])
  // True while focus is on the chip or in the sheet; both unmount with the last note (no blur event then).
  const focusInside = useRef(false)
  // The note button that had focus last, with the list it was in. Anything else in the widget that takes focus clears it.
  const lastNote = useRef<{ id: string; notes: HeldNote[]; index: number } | null>(null)
  const sheetId = useId()
  const shape = JSON.stringify(topics.map(topic => [topic.id, topic.notes.map(note => [note.at, note.text])]))
  // The draft Friday last put on screen. It opens the sheet once per request, when the list holds that revision.
  const [checked, setChecked] = useState<HeldDraftRequest | null>(null)
  const [shown, setShown] = useState<HeldDraftRequest | null>(null)
  const pending = useRef<HeldDraftRequest | null>(null)

  const close = useCallback((focus = true) => {
    pending.current = null
    setChecked(null)
    setOpen(false); setArming({ key: '', shape: '' }); setProblem(''); lastNote.current = null
    if (focus) chip.current?.focus()
  }, [])

  // Any change to the list disarms: a second tap must confirm what the user saw armed.
  const armed = arming.shape === shape ? arming.key : ''
  // An empty list closes the sheet, so a later note shows the chip, not an open sheet.
  if (open && !topics.length) { setOpen(false); setProblem('') }
  if (checked && checked === show && checked !== shown && topics.some(topic => matchesDraft(topic, checked))) {
    setShown(checked)
    setOpen(true)
  }

  useLayoutEffect(() => {
    const dropPlan = inFlight.current
    // Follow the topic order and notes from lists made by reads sent before the drop's own refresh.
    if (dropPlan && (dropPlan.until === undefined || read <= dropPlan.until)) {
      dropPlan.otherIds = otherTopics(topics.map(topic => topic.id), dropPlan.from, dropPlan.otherIds)
      const dropping = dropPlan.topic
      if (dropping) {
        const topic = topics.find(item => item.id === dropping.id)
        if (topic) dropping.before = withAppended(dropping.before, topic.notes)
      }
    }
    if (busy) return
    let plan = focusNext.current
    focusNext.current = null
    if (plan) { inFlight.current = null; stopWatch.current?.() }
    // Focus that moved during the drop stays where it went. When the drop removed that element (the draft of a
    // cleared topic, Close with the last note), focus fell to the page with no blur, so the plan applies after all.
    if (plan?.moved) {
      const at = document.activeElement
      if ((at && at !== document.body) || !focusInside.current) plan = null
    }
    if (!topics.length) {
      if (plan || focusInside.current) onEmpty?.()
      focusInside.current = false
      return
    }
    if (!plan) {
      const at = document.activeElement
      if (at && at !== document.body) {
        // Keep the latest list when the same note button keeps focus.
        if (at instanceof HTMLElement && at.matches('.live-held-remove') && sheet.current?.contains(at)) {
          for (const topic of topics) {
            const index = topic.notes.findIndex((_, i) => noteKey(topic.id, topic.notes, i) === at.dataset.key)
            if (index < 0) continue
            lastNote.current = { id: topic.id, notes: topic.notes, index }
            break
          }
        }
        return
      }
      // A refresh removed the focused row (a twin behind a removed copy changes key): follow its note.
      // Focus that left the widget clears focusInside, and a refresh must not pull it back.
      const last = lastNote.current
      if (!last || !focusInside.current || !sheet.current) return
      plan = {
        from: last.id,
        topic: { id: last.id, before: last.notes, tapped: last.index, dropped: false },
        keys: [],
        otherIds: [],
      }
    }
    let keys = plan.keys
    const wanted = plan.topic
    if (wanted) {
      const topic = topics.find(item => item.id === wanted.id)
      if (topic) {
        const index = placeAfterDrop(wanted.before, topic.notes, wanted.tapped, wanted.dropped)
        if (index >= 0) keys = [noteKey(topic.id, topic.notes, index), ...keys]
      }
    }
    // Use each other topic's first note from the list on screen now.
    for (const id of plan.otherIds) {
      const topic = topics.find(item => item.id === id)
      if (!topic) continue
      if (topic.notes[0]) keys.push(noteKey(id, topic.notes, 0))
      keys.push(clearKey(topic))
    }
    const buttons = [...(sheet.current?.querySelectorAll<HTMLElement>('[data-key]') ?? [])]
    const target = keys.map(key => buttons.find(button => button.dataset.key === key)).find(Boolean)
    ;(target ?? sheet.current)?.focus()
  }, [busy, topics, read, onEmpty])

  // A failed refresh can leave an old draft in the sheet. Wait for a successful read for this request.
  useEffect(() => {
    if (!show) return
    let active = true
    pending.current = show
    void refresh().then(ok => {
      if (!active || pending.current !== show) return
      if (ok) setChecked(show)
      else pending.current = null
    })
    return () => {
      active = false
      if (pending.current === show) pending.current = null
    }
  }, [show, refresh])
  useLayoutEffect(() => {
    if (!open || !shown || shown !== show || pending.current !== shown) return
    const block = sheet.current?.querySelector<HTMLElement>('[data-shown="true"]')
    const text = block?.querySelector<HTMLElement>('.live-held-draft-text')
    if (!block || !text) return
    block.scrollIntoView({ block: 'nearest' })
    if (!shown.onShown) { pending.current = null; return }
    // Check the committed text after layout. A collapsed Live window has no visible draft.
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.intersectionRatio <= 0 || document.visibilityState !== 'visible' ||
          pending.current !== shown || block.dataset.shown !== 'true' || !text.getClientRects().length) return
      pending.current = null
      observer.disconnect()
      shown.onShown?.()
    }, { threshold: [0, 0.01] })
    observer.observe(text)
    return () => observer.disconnect()
  }, [open, show, shown, topics])

  useEffect(() => {
    if (!open) return
    sheet.current?.focus()
    const key = (event: KeyboardEvent) => {
      if (event.key === 'Escape') { event.stopPropagation(); close(); return }
      // The sheet covers the call controls, so Tab stays inside it until it closes.
      if (event.key !== 'Tab' || !sheet.current) return
      const items = [...sheet.current.querySelectorAll<HTMLElement>(FOCUSABLE)]
      if (!items.length) return
      const first = items[0], last = items[items.length - 1], at = document.activeElement
      const inside = at instanceof Node && sheet.current.contains(at)
      if (event.shiftKey && (!inside || at === first || at === sheet.current)) { event.preventDefault(); last.focus() }
      else if (!event.shiftKey && (!inside || at === last)) { event.preventDefault(); first.focus() }
    }
    const away = (event: PointerEvent) => {
      const target = event.target as Node
      if (!sheet.current?.contains(target) && !chip.current?.contains(target)) close(false)
    }
    window.addEventListener('keydown', key, true)
    document.addEventListener('pointerdown', away)
    return () => { window.removeEventListener('keydown', key, true); document.removeEventListener('pointerdown', away) }
  }, [open, close])

  if (!topics.length) return null
  const { lead, count } = chipLabel(topics)

  // Try the tapped note, later notes, earlier notes, this topic's clear button, then the other topics.
  function afterRemove(topicIndex: number, noteIndex?: number): FocusPlan {
    const topic = topics[topicIndex]
    const plan: FocusPlan = {
      from: topic.id,
      keys: [],
      otherIds: otherTopics(topics.map(item => item.id), topic.id),
    }
    if (noteIndex !== undefined) {
      plan.topic = { id: topic.id, before: topic.notes, tapped: noteIndex, dropped: true }
      plan.keys.push(clearKey(topic))
    }
    return plan
  }

  async function remove(topicIndex: number, noteIndex?: number) {
    const topic = topics[topicIndex]
    const key = noteIndex === undefined ? clearKey(topic) : noteKey(topic.id, topic.notes, noteIndex)
    if (armed !== key) { setArming({ key, shape }); setProblem(''); return }
    setBusy(true)
    const next = afterRemove(topicIndex, noteIndex)
    inFlight.current = next
    // Disabling the tapped button drops focus to the page with no focusin. Focus that moves anywhere while
    // the drop is in flight (a Tab, an outside control) was moved on purpose: the drop must not move it again,
    // unless the drop removes the element it moved to (see the layout effect). React renders the end of the drop
    // in a later task, so the listener stays until the layout effect applies the plan.
    stopWatch.current?.()
    const onMove = (event: FocusEvent) => { next.moved = true; focusInside.current = !!root.current?.contains(event.target as Node) }
    document.addEventListener('focusin', onMove)
    stopWatch.current = () => { document.removeEventListener('focusin', onMove); stopWatch.current = null }
    try {
      await api(`${PATH}/drop`, noteIndex === undefined
        ? { id: topic.id, count: topic.notes.length, texts: topic.notes.map(item => item.text) }
        : { id: topic.id, note: noteIndex + 1, text: topic.notes[noteIndex].text })
      setArming({ key: '', shape: '' }); setProblem('')
    } catch (failure) {
      // A failed delete disarms too: the next delete starts again from one tap that only arms.
      setArming({ key: '', shape: '' }); setProblem(errorText(failure))
      // The tapped button was disabled while busy. Try it first if it survived.
      if (next.topic) next.topic.dropped = false
      else next.keys.unshift(key)
    } finally {
      // Lists from reads sent by now count, even if React commits them later.
      // The drop's own refresh and later reads do not count.
      next.until = sent()
      focusNext.current = next
      await refresh()
      setBusy(false)
    }
  }

  return <div ref={root} className="live-held" data-no-drag onFocus={event => {
    focusInside.current = true
    if (!(event.target instanceof Element && event.target.matches('.live-held-remove'))) lastNote.current = null
  }}
    onBlur={event => { focusInside.current = !!root.current?.contains(event.relatedTarget as Node | null) }}>
    <button ref={chip} type="button" className="live-held-chip" aria-expanded={open} aria-controls={open ? sheetId : undefined}
      aria-label={`${lead}: ${count} ${count === '1' ? 'note' : 'notes'}. Show held notes.`} onClick={() => open ? close() : setOpen(true)}>
      <StickyNote size={14} aria-hidden="true" /><span className="live-held-lead">{lead}</span><b>{count}</b>
    </button>
    {open && <div ref={sheet} id={sheetId} className="live-held-sheet" role="dialog" aria-modal="true" aria-label="Held notes" tabIndex={-1}>
      {/* The title, close button and any error stay above the scrolling notes, never over them. */}
      <div className="live-held-top">
        <header><h3>Held notes</h3><button type="button" className="live-held-x" aria-label="Close held notes" onClick={() => close()}><X size={16} aria-hidden="true" /></button></header>
        {problem && <p className="live-held-problem" role="alert">{problem}</p>}
      </div>
      <div className="live-held-body">
      <p className="live-held-hint">Friday keeps these across calls until you send or clear them.</p>
      {topics.map((topic, topicIndex) => <section key={topic.id} aria-label={topic.title}>
        <h4><span>{topic.title}</span>{topic.chat && <small>for {topic.chat}</small>}</h4>
        <ol>
          {topic.notes.map((note, index) => {
            const key = noteKey(topic.id, topic.notes, index), on = armed === key
            // Key by the note, not its place: when another note goes, this row and its focus stay.
            return <li key={key}>
              <span>{note.text}</span>
              <button type="button" className="live-held-remove" data-key={key} data-armed={on} disabled={busy}
                aria-label={on ? `Confirm: remove note ${index + 1}` : `Remove note ${index + 1}`}
                onFocus={() => { lastNote.current = { id: topic.id, notes: topic.notes, index } }}
                onClick={() => void remove(topicIndex, index)}>{on ? 'Remove' : <X size={14} aria-hidden="true" />}</button>
            </li>
          })}
        </ol>
        {topic.draft && topic.draft.state !== 'closed' && <HeldDraft topicId={topic.id} title={topic.title} draft={topic.draft}
          shown={matchesDraft(topic, shown)} />}
        <button type="button" className="live-held-clear" data-key={clearKey(topic)} data-armed={armed === clearKey(topic)} disabled={busy}
          onClick={() => void remove(topicIndex)}>
          {armed === clearKey(topic) ? `Tap again to clear ${topic.notes.length} ${topic.notes.length === 1 ? 'note' : 'notes'}` : 'Clear topic'}
        </button>
      </section>)}
      </div>
    </div>}
  </div>
}
