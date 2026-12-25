// The top of a chat: the way back, which tab this is, and its menu. A swipe on it goes through the tabs that need Mak.
import { useRef } from 'react'
import type { PointerEvent } from 'react'
import { ArrowLeft, Ellipsis } from 'lucide-react'
import { useStep } from './parts'
import { back, openPanel, openTab } from './place'
import type { Account, Tab } from './types'
import { runFacts } from './Runs'

type Swipe = { id: number; x: number; y: number; at: number; axis: '' | 'x' }
const EDGE = 28          // the phone's own back swipe starts here
const FAR = 72

/** The chat follows the finger. Only on the head: below it a sideways move scrolls code or selects text. */
const useSwipe = (go: (way: 'next' | 'prev') => boolean) => {
  const swipe = useRef<Swipe | null>(null), swiped = useRef(false)
  const body = (event: PointerEvent) => event.currentTarget.parentElement?.querySelector<HTMLElement>('.body')
  const onPointerDown = ({ pointerType, isPrimary, pointerId, clientX, clientY, timeStamp }: PointerEvent) => {
    swiped.current = false
    if (pointerType === 'touch' && isPrimary && clientX > EDGE && clientX < innerWidth - EDGE) swipe.current = { id: pointerId, x: clientX, y: clientY, at: timeStamp, axis: '' }
  }
  const onPointerMove = (event: PointerEvent) => {
    const now = swipe.current, node = body(event)
    if (now?.id !== event.pointerId || !node) return
    const dx = event.clientX - now.x, dy = event.clientY - now.y
    if (now.axis === '') {
      if (Math.hypot(dx, dy) < 10) return
      if (Math.abs(dx) < Math.abs(dy)) { swipe.current = null; return }
      now.axis = 'x'
      swiped.current = true
      event.currentTarget.setPointerCapture(now.id)
    }
    node.style.transform = `translateX(${dx}px)`
  }
  const onPointerEnd = (event: PointerEvent) => {
    const now = swipe.current, node = body(event)
    if (now?.id !== event.pointerId) return
    swipe.current = null
    if (now.axis === '' || !node) return
    const dx = event.clientX - now.x, far = Math.abs(dx) > FAR || Math.abs(dx) / (event.timeStamp - now.at) > .5
    if (event.type === 'pointerup' && far && go(dx < 0 ? 'next' : 'prev')) return
    const from = node.style.transform
    node.style.transform = ''
    if (!matchMedia('(prefers-reduced-motion: reduce)').matches) node.animate([{ transform: from }, { transform: 'none' }], { duration: 200, easing: 'cubic-bezier(.2, .85, .25, 1)' })
  }
  /** The end of a swipe is not a tap. */
  const onClickCapture = (event: { stopPropagation: () => void }) => { if (swiped.current) event.stopPropagation(); swiped.current = false }
  return { onPointerDown, onPointerMove, onPointerUp: onPointerEnd, onPointerCancel: onPointerEnd, onClickCapture }
}

/** `run` = the sub-agent whose chat is open, '' = the main chat. */
type Props = { tab: Tab; run: string; wide: boolean; waiting: readonly Tab[]; account: Account | undefined }
export default function Head({ tab, run, wide, waiting, account }: Props) {
  const near = useStep(waiting, tab), row = tab.runs.find(({ id }) => id === run), title = run === '' ? tab.name : row?.title ?? run
  const swipe = useSwipe(way => {
    const to = near[way]
    if (to === undefined) return false
    openTab(to.id, way)
    return true
  })
  return <header className="head" {...swipe}>
    {(!wide || run !== '') && <button className="bare icon" aria-label={run === '' ? 'Back' : 'Back to the main chat'} onClick={back}><ArrowLeft /></button>}
    <button className="bare title" aria-label={`${title}. Show all tabs`} onClick={() => openPanel(tab.id, 'tabs')}>
      <h1>{title}</h1>
      <span className="small muted clip">{run === '' ? tab.project : (row && runFacts(row, account)) || tab.name}</span>
    </button>
    <button className="bare icon" aria-label="Tab menu" onClick={() => openPanel(tab.id, 'menu')}><Ellipsis /></button>
  </header>
}
