// The list of all tabs: at the left from 600 px, in a drawer on a phone.
import { useState } from 'react'
import { Plus, X } from 'lucide-react'
import { tightest, usageTone } from './Controls'
import { v1 } from './links'
import { useNow } from './parts'
import TabList from './TabList'
import type { Account, Tab } from './types'
import { AGENT } from './words'

type Props = {
  tabs: readonly Tab[]; current: string; unseen: ReadonlySet<string>; accounts: readonly Account[]
  onUsage: () => void; onPick: (tab: string) => void
  onClose: (() => void) | null                 // null = always there
}
export default function Sidebar({ tabs, current, unseen, accounts, onUsage, onPick, onClose }: Props) {
  const [find, setFind] = useState(''), now = useNow(60), words = find.toLowerCase().split(/\s+/)
  const found = tabs.filter(tab => words.every(word => `${tab.name} ${tab.group} ${tab.project}`.toLowerCase().includes(word)))
  const used = accounts.flatMap(account => { const window = tightest(account, now, ''); return window === undefined ? [] : [{ account, window }] })
  return <>
    <header><img src="/chat/icon.svg" alt="" width={22} height={22} /><h1>Tether</h1>
      <a className="icon" aria-label="New tab in v1" href={v1('new', '')}><Plus size={20} /></a>
      {onClose !== null && <button className="bare icon" aria-label="Close" onClick={onClose}><X size={20} /></button>}
    </header>
    <input className="find" type="search" aria-label="Find a tab" placeholder="Find a tab" value={find} onChange={event => setFind(event.target.value)} />
    {found.length === 0 && tabs.length > 0 && <p className="empty muted">No tab has this name.</p>}
    <TabList tabs={found} finding={find.trim() !== ''} current={current} unseen={unseen} onPick={onPick} />
    {used.length > 0 && <button className="bare plans small" aria-label="Usage" onClick={onUsage}>{used.map(({ account, window }) =>
      <span key={account.id}>{AGENT[account.agent]} <b className={usageTone(window.used)}>{Math.floor(window.used)}%</b> used</span>)}</button>}
  </>
}
