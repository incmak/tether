// How much of each plan is used, and when it resets.
import { usageTone } from './Controls'
import { ActButton, CallLine, Freshness, useNow } from './parts'
import type { Account, Action, Window } from './types'
import { AGENT, clock } from './words'

const Limit = ({ window: { name, used, resets_at }, now }: { window: Window; now: number }) => {
  const old = resets_at !== null && resets_at <= now
  return <>
    <dt>{name}</dt>
    <dd className={old ? 'muted' : usageTone(used)}>{old ? '' : `${Math.floor(used)}% used`}</dd>
    <dd className="small muted">{resets_at === null ? '' : `${old ? 'reset' : 'resets'} ${clock(resets_at)}`}</dd>
  </>
}

const Plan = ({ account }: { account: Account }) => {
  const now = useNow(10), { agent, usage } = account, name = `check/${account.id}`
  const check: Action = { label: 'Check now', tone: 'plain', act: { kind: 'post', path: '/mobile/api/v2/check', body: { agent } } }
  return <section>
    <div className="plan">
      <h3>{AGENT[agent]}</h3>
      {usage.kind === 'unsupported' ? null
        : <ActButton name={name} action={check} busy="Checking…" shown={call => call.kind === 'accepted'} />}
    </div>
    {usage.kind !== 'known' ? null : <dl>{usage.value.map(window => <div key={window.name}><Limit window={window} now={now} /></div>)}</dl>}
    <Freshness fact={usage} what="usage" />
    <CallLine name={name} refused="Not checked" unsure="Not checked." />
  </section>
}

export default function Usage({ accounts }: { accounts: readonly Account[] }) {
  return <div className="usage">{accounts.map(account => <Plan key={account.id} account={account} />)}</div>
}
