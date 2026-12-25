// The panel at the bottom of a chat: how many tabs wait, what this one asks, and the box to write in.
import { useRef, useState } from 'react'
import { ChevronRight } from 'lucide-react'
import Answer from './Answer'
import './ask.css'
import { chatCall, running } from './calls'
import Composer from './Composer'
import { ControlLine } from './Controls'
import { Boundary, useCall, useFocus, useStep } from './parts'
import { openPanel, openTab } from './place'
import { RunsLine } from './Runs'
import type { Account, Tab } from './types'
import { headline } from './words'

/** What Mak just did with this tab, in a word. A press ends when the page shows its result, so this keeps it. A refused one did nothing. */
const useJust = (tab: Tab): string => {
  const [just, setJust] = useState('')
  const answer = useCall(chatCall(tab, 'answer')), need = useCall(chatCall(tab, `need/${tab.need?.id}`)), pressed = answer ?? need
  const now = pressed === undefined ? just : running(pressed) === '' ? '' : pressed === answer ? 'Answered' : pressed.what
  if (now !== just) setJust(now)
  return now || (tab.need?.later === true ? 'Later' : '')
}
const Lip = ({ tab, waiting }: { tab: Tab; waiting: readonly Tab[] }) => {
  const { at, next } = useStep(waiting, tab), count = waiting.length, just = useJust(tab)
  if (just === '' && (count === 0 || (count === 1 && at === 1))) return null
  const words = at === 0 ? just === '' ? headline(waiting) : count === 0 ? `${just}, nothing left` : `${just}, ${count} left`
    : count === 1 ? 'The last one' : `${at} of ${count}`
  return <div className="lip">
    <span className="num" role="status">{words}</span>
    {next !== undefined && <button className="bare" onClick={() => openTab(next.id, 'next')}>{at === count ? 'Back to first' : 'Next'}<ChevronRight aria-hidden="true" /></button>}
  </div>
}

type Props = { tab: Tab; run: string; waiting: readonly Tab[]; account: Account | undefined }
export default function Dock({ tab, run, waiting, account }: Props) {
  const box = useRef<HTMLDivElement>(null), { turn, need } = tab
  useFocus(turn.kind === 'waiting' ? turn.prompt.id : need?.id ?? '', () => box.current)
  if (run !== '' && tab.turn.kind !== 'waiting') return null          // nobody can write to a sub-agent
  return <div className="low plane" ref={box} tabIndex={-1}>
    <Lip tab={tab} waiting={waiting} />
    <Boundary region="Question" tab={tab.id}><Answer tab={tab} where="panel" /></Boundary>
    {run === '' && <Boundary region="Message" tab={tab.id}>
      <RunsLine runs={tab.runs} onOpen={() => openPanel(tab.id, 'runs')} />
      <Composer tab={tab}><ControlLine tab={tab} account={account} onOpen={panel => openPanel(tab.id, panel)} /></Composer>
    </Boundary>}
  </div>
}
