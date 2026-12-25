// "Needs you: yes" under the reply that asked: what Mak can do with it.
import { chatCall, tabShows } from './calls'
import { ActButton, CallLine } from './parts'
import type { Tab } from './types'

export default function Asks({ tab }: { tab: Tab }) {
  const { need, turn } = tab
  if (need === null || turn.kind === 'waiting' || turn.kind === 'working') return null
  const name = chatCall(tab, `need/${need.id}`)
  return <section className="asks" aria-label="Needs you">
    <div className="ask-chips">{need.acts.map(action =>
      <ActButton key={action.label} name={name} action={action} shown={tabShows(tab.id, next => next.need?.id !== need.id || next.need.later !== need.later)} />)}</div>
    {need.later && <p className="small muted">In Later</p>}
    <CallLine name={name} refused="Not done" unsure="Not confirmed." />
  </section>
}
