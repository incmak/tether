// The one place where Mak answers a tab: the tile on Home and the panel in the chat both draw this.
import { chatCall, tabShows } from './calls'
import { ActButton, CallLine, useEarly } from './parts'
import PromptCard from './PromptCard'
import type { Where } from './PromptCard'
import type { Need, Tab } from './types'

/** "Needs you: yes" at the end of a reply: what Mak can do with it. */
const NeedCard = ({ tab, need, where }: { tab: Tab; need: Need; where: Where }) => {
  const name = chatCall(tab, `need/${need.id}`), early = useEarly(String(need.later))
  return <section className="need" aria-label="Needs you" onClickCapture={early}>
    {where === 'panel' && <p>{need.text}</p>}
    <div className="answers trio">{need.acts.map(action =>
      <ActButton key={action.label} name={name} action={action} shown={tabShows(tab.id, next => next.need?.id !== need.id || next.need.later !== need.later)} />)}</div>
    <CallLine name={name} refused="Not done" unsure="Not confirmed." />
  </section>
}

export default function Answer({ tab, where }: { tab: Tab; where: Where }) {
  const { need, turn } = tab
  if (turn.kind === 'waiting') return <PromptCard tab={tab} waiting={turn} where={where} />
  return need === null ? null : <NeedCard key={need.id} tab={tab} need={need} where={where} />
}
