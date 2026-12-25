// The timeline of one chat: which rows are drawn, where they stand, and when older ones load.
import { useEffectEvent, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { ArrowDown, LoaderCircle } from 'lucide-react'
import Items from './Items'
import { Mark, useNow } from './parts'
import type { Item, Tab } from './types'
import { chatKey, older, world, newest } from './wire'
import type { ChatView } from './wire'
import { span, turnWords } from './words'
import './chat.css'

type Place = { end: boolean; top: number; row: Element | null; at: number; below: number }
const NEAR = 32          // this close to the end counts as the end
const STEP = 60          // records drawn at once: a long chat opens as fast as a short one

const topIn = (box: Element, row: Element) => row.getBoundingClientRect().top - box.getBoundingClientRect().top
/** The first row that is at least partly in view. */
const firstRow = (box: Element, rows: HTMLCollection): Element | null => {
  let low = 0, high = rows.length - 1
  while (low < high) {
    const middle = (low + high) >> 1, row = rows.item(middle)
    if (row !== null && topIn(box, row) + row.clientHeight > 0) high = middle; else low = middle + 1
  }
  return rows.item(low)
}

/** Keeps the text that Mak reads where it is: at the end it follows the end, elsewhere it holds the first visible row. */
const useSteady = (onMove: (box: HTMLElement, end: boolean) => void) => {
  const box = useRef<HTMLDivElement>(null), list = useRef<HTMLDivElement>(null)
  const place = useRef<Place>({ end: true, top: 0, row: null, at: 0, below: 0 })
  const look = () => {
    if (box.current === null || list.current === null) return
    const { scrollTop, scrollHeight, clientHeight } = box.current, { end, top } = place.current
    const row = firstRow(box.current, list.current.children), below = scrollHeight - scrollTop
    // Only a move up leaves the end: a row that arrives between two frames does not.
    const stays = below - clientHeight < NEAR || (end && scrollTop >= top)
    place.current = { end: stays, top: scrollTop, row, at: row === null ? 0 : topIn(box.current, row), below }
    onMove(box.current, stays)
  }
  const settle = useEffectEvent(() => {
    const node = box.current, { end, top, row, at, below } = place.current
    if (node === null) return
    if (end) node.scrollTop = node.scrollHeight
    else if (row?.isConnected) node.scrollTop += topIn(node, row) - at + node.scrollTop - top    // the last scroll can be unseen yet
    else node.scrollTop = node.scrollHeight - below
    look()
  })
  useLayoutEffect(() => settle())                  // before a scroll event can see the new rows
  useLayoutEffect(() => {                          // a row, a picture or the box changed its size
    const watch = new ResizeObserver(() => settle())
    for (const node of [box.current, list.current]) if (node !== null) watch.observe(node)
    return () => watch.disconnect()
  }, [])
  /** The line that Mak opens or closes stays under his finger. */
  const hold = (target: EventTarget) => {
    const line = target instanceof Element ? target.closest('[aria-expanded]') : null
    if (line !== null && box.current !== null) place.current = { ...place.current, end: false, row: line, at: topIn(box.current, line) }
  }
  const toEnd = () => {
    place.current.end = true
    box.current?.scrollTo({ top: box.current.scrollHeight })
  }
  return { box, list, look, hold, toEnd }
}

/** Since when the agent of this chat works. null = it does not. */
const working = ({ turn, runs }: Tab, run: string): number | null => {
  if (run !== '') return runs.find(({ id, state }) => id === run && state === 'running')?.since ?? null
  return turn.kind === 'working' ? turn.since : null
}
/** What the agent does now, or why it does nothing. The panel below asks the questions, and a finished reply speaks for itself. */
const State = ({ tab, run, last }: { tab: Tab; run: string; last: Item | undefined }) => {
  const now = useNow(1), since = working(tab, run), { line, tone } = turnWords(tab, now)
  if (since !== null) return <p className="now muted"><LoaderCircle className="mark spin" aria-hidden="true" />{since === 0 ? 'Working' : `Working for ${span(now - since)}`}</p>
  const said = tone === 'error' && last?.kind === 'note' && last.tone === 'error', ready = tab.turn.kind === 'idle' && tab.turn.last === 'none'
  if (run !== '' || ready || said || tone === 'attention' || tone === 'done') return null
  return <p className={`now ${tone}`}>{(tone === 'error' || tab.turn.kind === 'asleep') && <Mark tab={tab} now={now} />}{line}</p>
}

type TimelineProps = { chat: string; view: ChatView; tab: Tab; run: string; onRun: (run: string) => void }
const Timeline = ({ chat, view, tab, run, onRun }: TimelineProps) => {
  const { start } = view
  // A step that waits for Mak does not run: his question is in the panel.
  const items = run === '' && tab.turn.kind === 'waiting' ? view.items.filter(item => item.kind !== 'tool' || item.state !== 'running') : view.items
  const [from, setFrom] = useState(() => items.at(-STEP)?.n ?? 0)                // the first record that is drawn
  const [left, setLeft] = useState<number | null>(null)                          // the last record when the reader left the end
  const [why, setWhy] = useState('')
  const [busy, setBusy] = useState(false)
  const first = items.findIndex(item => item.n >= from), last = newest(items) ?? 0

  const more = async () => {
    if (first > 0) { setFrom(items[Math.max(0, first - STEP)]?.n ?? 0); return }
    if (start === 0 || busy) return
    setBusy(true)
    const answer = await older(chat)
    setBusy(false)
    setFrom(0)
    setWhy(answer)
  }
  const { box, list, look, hold, toEnd } = useSteady((node, end) => {
    setLeft(before => end ? null : before ?? last)
    if (why === '' && node.scrollTop < 2 * node.clientHeight) void more()
  })

  const state = <State tab={tab} run={run} last={items.at(-1)} />
  if (items.length === 0 && start === 0) return <div className="chat-empty muted">{tab.turn.kind !== 'unknown' && <p>No messages yet</p>}{state}</div>
  const top = why !== '' ? <><span className="error">Older messages did not load: {why}</span> <button onClick={() => { setWhy(''); void more() }}>Try again</button></>
    : start === 0 && first <= 0 ? null : <button className="bare" onClick={() => void more()}>Older messages</button>
  return <>
    <div className="scroll" ref={box} onScroll={look} onClickCapture={event => hold(event.target)} role="log" aria-live="off" aria-label="Messages" tabIndex={0}>
      <div className="rows" ref={list}>
        {top !== null && <div className="older small muted">{top}</div>}
        <Items chat={chat} items={from === 0 ? items : items.slice(Math.max(0, first))} onRun={onRun} />
        {state}
      </div>
    </div>
    {left !== null && <button className="to-end" aria-label={last > left ? 'New messages' : 'Go to the end'} onClick={toEnd}>
      <ArrowDown aria-hidden="true" />{last > left && 'New messages'}</button>}
  </>
}

export default function Chat({ tab, run, onRun }: { tab: Tab; run: string; onRun: (run: string) => void }) {
  const chat = chatKey(tab.id, tab.thread, run)
  const view = useSyncExternalStore(world.subscribe, () => world.get().chats.get(chat))
  return <section className="chat" aria-label="Chat">
    {view === undefined ? <p className="chat-empty muted late">Loading this chat…</p>
      : <Timeline key={chat} chat={chat} view={view} tab={tab} run={run} onRun={onRun} />}
  </section>
}
