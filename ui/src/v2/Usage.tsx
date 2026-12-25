// How much of each plan is used, and when it resets.
import { RotateCw, TriangleAlert } from 'lucide-react'
import { press, running } from './calls'
import { CallLine, Freshness, Page, useCall, useNow } from './parts'
import type { Account, Window } from './types'
import { AGENT, clock } from './words'

const Limit = ({ window: { name, used, resets_at }, now }: { window: Window; now: number }) => {
  const old = resets_at !== null && resets_at <= now, full = !old && used >= 95
  return <li className={full ? 'limit full' : 'limit'}>
    {!old && <i style={{ width: `${Math.min(100, used)}%` }} />}
    <span><b>{name}</b>{resets_at !== null && <small className="small">{old ? 'Reset' : 'Resets'} {clock(resets_at)}</small>}</span>
    {!old && <strong className="num">{full && <TriangleAlert role="img" aria-label="Almost used up" />}{Math.floor(used)}%</strong>}
  </li>
}

const Plan = ({ account: { id, agent, usage } }: { account: Account }) => {
  const now = useNow(10), name = `check/${id}`, busy = running(useCall(name)) !== ''
  const check = () => press(name, 'Check', { kind: 'post', path: '/mobile/api/v2/check', body: { agent } }, {}, call => call.kind === 'accepted')
  return <section>
    <header>
      <div><h2>{AGENT[agent]}</h2><Freshness fact={usage} what="usage" /></div>
      {usage.kind !== 'unsupported' && <button className="bare icon muted" aria-label={`Check ${AGENT[agent]} now`} disabled={busy} onClick={() => void check()}>
        <RotateCw className={busy ? 'spin' : ''} /></button>}
    </header>
    {usage.kind === 'known' && <ul>{usage.value.map(window => <Limit key={window.name} window={window} now={now} />)}</ul>}
    <CallLine name={name} refused="Not checked" unsure="Not checked." />
  </section>
}

export default function Usage({ accounts }: { accounts: readonly Account[] }) {
  return <Page name="usage" title="Usage">{accounts.map(account => <Plan key={account.id} account={account} />)}</Page>
}
