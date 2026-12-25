import { useEffect, useSyncExternalStore } from 'react'
import type { ReactNode } from 'react'
import { ChevronLeft, Ellipsis } from 'lucide-react'
import Chat from './Chat'
import Composer from './Composer'
import { ControlLine, ControlMenu, listed } from './Controls'
import { mayLeave, v1, v1Pages } from './links'
import { chatCall, tabShows } from './calls'
import { ActButton, Boundary, CallLine, Panel, useNow } from './parts'
import { back, openPanel, openRun, openTab, place, wide } from './place'
import type { PanelName } from './place'
import PromptCard from './PromptCard'
import Runs from './Runs'
import { useUnseen } from './seen'
import './shell.css'
import TabList, { sections } from './TabList'
import Terminal from './Terminal'
import type { Account, Need, Tab } from './types'
import Usage from './Usage'
import { chatKey, show, tryNow, world } from './wire'
import { linkWords, needsYou, turnWords } from './words'

const toV1 = (query: URLSearchParams) => { query.set('ui', 'v1'); location.assign(`/chat/?${query}`) }

/** A notification that Mak tapped: the service worker names a tab, or a page of v1. */
const usePushes = () => useEffect(() => {
  const read = ({ data }: MessageEvent<unknown>) => {
    if (typeof data !== 'object' || data === null) return
    if ('go' in data && typeof data.go === 'string') toV1(new URLSearchParams({ go: data.go }))
    else if ('session' in data && typeof data.session === 'string') openTab(data.session)
  }
  if (!('serviceWorker' in navigator)) return
  navigator.serviceWorker.addEventListener('message', read)
  return () => navigator.serviceWorker.removeEventListener('message', read)
}, [])

const ConnectionLine = () => {
  const link = useSyncExternalStore(world.subscribe, () => world.get().link), words = linkWords(link, useNow(1))
  if (words === '') return null
  return <p className="connection small" role="status">
    <span>{words}</span>
    {link.kind === 'lost' && words.includes('does not answer') && <><button onClick={tryNow}>Try now</button><a className="button" href="/chat/?ui=v1">Open v1</a></>}
    {link.kind === 'signed_out' && <a className="button" href="/mobile/login">Sign in</a>}
    {link.kind === 'old_page' && <button onClick={() => location.reload()}>Reload</button>}
  </p>
}

const UsageChip = ({ accounts, onOpen }: { accounts: readonly Account[]; onOpen: () => void }) => {
  const now = useNow(60)
  const windows = accounts.flatMap(({ usage }) => usage.kind === 'known' ? usage.value : [])
    .filter(({ resets_at: reset }) => reset === null || reset > now)
  const tightest = windows.reduce((most, window) => window.used > most.used ? window : most, windows[0] ?? { name: '', used: 0 })
  const tone = tightest.used >= 95 ? 'error' : tightest.used >= 80 ? 'attention' : 'muted'
  return <button className={`bare small clip ${tone}`} aria-label="Usage" onClick={onOpen}>
    {tightest.name === '' ? 'Usage' : `${tightest.name} ${Math.round(tightest.used)}%`}
  </button>
}

const UseV1 = ({ tab }: { tab: Tab | undefined }) =>
  <form method="post" action="/mobile/ui" onSubmit={event => { if (!mayLeave(tab)) event.preventDefault() }}>
    <button className="bare" name="ui" value="v1">Use v1</button>
  </form>

type HeaderProps = { tab: Tab; waiting: number; onBack: () => void; onMenu: () => void }
const Header = ({ tab, waiting, onBack, onMenu }: HeaderProps) => {
  const { word, line, tone } = turnWords(tab, useNow(1))
  return <header>
    <button className="bare back" aria-label={waiting === 0 ? 'All tabs' : `All tabs, ${waiting} need you`} onClick={onBack}>
      <ChevronLeft size={20} />{waiting > 0 && <span className="attention">{waiting}</span>}
    </button>
    <h1 className="clip">{tab.name}</h1>
    <p className={`small clip ${tone === 'attention' || tone === 'error' ? tone : 'muted'}`}>{tone === 'attention' ? word : line}</p>
    <button className="bare icon" aria-label="Tab menu" onClick={onMenu}><Ellipsis size={20} /></button>
  </header>
}

/** What an agent asked with "Needs you: yes". An open question has its own card. */
const NeedLine = ({ tab, need }: { tab: Tab; need: Need }) => {
  const name = chatCall(tab, `need/${need.id}`)
  if (tab.turn.kind === 'waiting') return null
  return <section className="need" aria-label="Needs you">
    <p>{need.text}</p>
    <ActButton name={name} action={{ label: 'Done', tone: 'plain', act: need.done }} shown={tabShows(tab.id, now => now.need?.id !== need.id)} />
    <CallLine name={name} refused="Not done" unsure="Not confirmed." />
  </section>
}

export default function App() {
  const tabs = useSyncExternalStore(world.subscribe, () => world.get().tabs)
  const accounts = useSyncExternalStore(world.subscribe, () => world.get().accounts)
  const loaded = useSyncExternalStore(world.subscribe, () => world.get().epoch !== '')
  const both = useSyncExternalStore(wide.subscribe, wide.get), here = useSyncExternalStore(place.subscribe, place.get)
  const groups = sections(tabs.values()), order = groups.flatMap(group => group.tabs)
  const tab = tabs.get(here.tab) ?? (both ? order.toSorted((a, b) => a.order - b.order)[0] : undefined)
  const id = tab?.id ?? '', run = id === here.tab ? here.run : ''
  const chat = tab === undefined ? '' : chatKey(id, tab.thread, run)
  const unseen = useUnseen(tabs, id)

  usePushes()
  useEffect(() => show(chat), [chat])
  useEffect(() => {
    const press = (event: KeyboardEvent) => {
      const step = { ArrowUp: -1, ArrowDown: 1, KeyM: 0 }[event.code]
      if (!event.altKey || event.ctrlKey || event.metaKey || step === undefined || tab === undefined) return
      event.preventDefault()
      if (step === 0) openPanel(tab.id, 'model')
      else openTab(order[(order.indexOf(tab) + step + order.length) % order.length]?.id ?? tab.id)
    }
    addEventListener('keydown', press)
    return () => removeEventListener('keydown', press)
  })

  const open = (panel: PanelName) => { openPanel(id, panel) }
  const onRun = (next: string) => { if (next === '') back(); else openRun(id, next) }
  const sheet = (name: PanelName, title: string, children: ReactNode) =>
    <Panel title={title} open={here.panel === name} onClose={back}>{children}</Panel>
  return <div className="app" data-screen={tab === undefined ? 'list' : 'chat'}>
    <ConnectionLine />
    <aside>
      <header>
        <h1>Tether</h1>
        <UsageChip accounts={[...accounts.values()]} onOpen={() => open('usage')} />
        <button className="bare icon" aria-label="Pages in v1" onClick={() => open('pages')}><Ellipsis size={20} /></button>
      </header>
      {loaded && tabs.size === 0 && <p className="empty">No tabs yet. <a className="button" href={v1('new', '')}>New tab in v1</a></p>}
      <TabList sections={groups} current={id} unseen={unseen} onPick={openTab} />
    </aside>
    {tab !== undefined && <main key={tab.id}>
      <Header tab={tab} waiting={order.filter(row => needsYou(row) && row !== tab).length}
        onBack={back} onMenu={() => open('tab')} />
      {tab.need !== null && <NeedLine tab={tab} need={tab.need} />}
      {tab.agent === 'shell' ? <Terminal tab={tab.id} /> : <>
        <Boundary key={chat} region="Chat" tab={tab.id}><Chat tab={tab} run={run} onRun={onRun} /></Boundary>
        {tab.turn.kind === 'waiting' && <Boundary region="Question" tab={tab.id}><PromptCard tab={tab} waiting={tab.turn} /></Boundary>}
        {run === '' && <>
          <Boundary region="Controls" tab={tab.id}><ControlLine tab={tab} accounts={accounts} onOpen={open} /></Boundary>
          <Boundary region="Message" tab={tab.id}><Composer key={tab.thread} tab={tab} /></Boundary>
        </>}
      </>}
      {sheet('model', tab.controls.scope === 'chat' ? 'Applies to this chat' : 'Model and effort', <ControlMenu tab={tab} account={accounts.get(tab.account)} />)}
      {sheet('runs', 'Agents and tasks', <Runs tab={tab} runs={tab.runs} models={listed(accounts.get(tab.account))} onRun={onRun} />)}
      {sheet('terminal', `Terminal: ${tab.name}`, <Terminal tab={tab.id} />)}
      {sheet('tab', tab.name, <div className="menu">
        <button className="bare" onClick={() => open('terminal')}>Terminal</button>
        <a className="button" href={v1('chat', tab.id)} onClick={event => { if (!mayLeave(tab)) event.preventDefault() }}>Open in v1</a>
        <UseV1 tab={tab} />
      </div>)}
    </main>}
    {sheet('usage', 'Usage', <Usage accounts={[...accounts.values()]} />)}
    {sheet('pages', 'Open in v1', <div className="menu">
      {v1Pages.map(page => <a key={page.href} className="button" href={page.href}>{page.label}</a>)}
      <UseV1 tab={tab} />
    </div>)}
  </div>
}
