// How much of each plan is used, and when it resets.
import { useState } from 'react'
import { failure, usageTone } from './Controls'
import type { Notice } from './Controls'
import { ActButton, Freshness, useNow } from './parts'
import type { Account, Action, Window } from './types'
import { AGENT, clock } from './words'

const windowWords = ({ used, resets_at }: Window, now: number): string => {
  if (resets_at !== null && resets_at <= now) return `Reset at ${clock(resets_at)}. Waiting for a new reading.`
  if (used >= 100) return resets_at === null ? 'Limit reached.' : `Limit reached. Resets ${clock(resets_at)}.`
  return `${Math.floor(used)}%${resets_at === null ? '' : ` · resets ${clock(resets_at)}`}`
}

const Plan = ({ account }: { account: Account }) => {
  const now = useNow(10), { agent, usage } = account
  const [notice, setNotice] = useState<Notice | null>(null)
  const check: Action = { label: 'Check now', tone: 'plain', act: { kind: 'post', path: '/mobile/api/v2/check', body: { agent } } }
  return <section>
    <div className="plan">
      <h3>{AGENT[agent]}</h3>
      {usage.kind === 'unsupported' ? null
        : <ActButton action={check} onReply={reply => setNotice(failure(reply, 'Not checked', 'Not checked.'))} />}
    </div>
    {usage.kind !== 'known' ? null : <dl>{usage.value.map(window => <div key={window.name}>
      <dt>{window.name}</dt>
      <dd className={window.resets_at !== null && window.resets_at <= now ? 'muted' : usageTone(window.used)}>{windowWords(window, now)}</dd>
    </div>)}</dl>}
    <Freshness fact={usage} what="usage" />
    {notice === null ? null : <p className="small error" role="status">{notice.text}</p>}
  </section>
}

export default function Usage({ accounts }: { accounts: readonly Account[] }) {
  return <div className="usage">{accounts.map(account => <Plan key={account.id} account={account} />)}</div>
}
