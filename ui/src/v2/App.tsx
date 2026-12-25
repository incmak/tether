import { useEffect, useSyncExternalStore } from 'react'
import type { ReactNode } from 'react'
import { useKeyboardState } from '../keyboardState'
import Chat from './Chat'
import Composer from './Composer'
import { ControlLine, ControlMenu, listed } from './Controls'
import Head from './Head'
import Home from './Home'
import { mayLeave, v1 } from './links'
import Nav, { More } from './Nav'
import { Boundary, Panel, useNow } from './parts'
import { back, openPanel, openRun, openTab, place, wide } from './place'
import type { PanelName } from './place'
import PromptCard from './PromptCard'
import Runs from './Runs'
import { useUnseen } from './seen'
import './shell.css'
import Sidebar from './Sidebar'
import Terminal from './Terminal'
import Usage from './Usage'
import { chatKey, show, tryNow, world } from './wire'
import { AGENTS, linkWords, queue } from './words'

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

export default function App() {
  const tabs = useSyncExternalStore(world.subscribe, () => world.get().tabs)
  const accounts = useSyncExternalStore(world.subscribe, () => world.get().accounts)
  const loaded = useSyncExternalStore(world.subscribe, () => world.get().epoch !== '')
  const both = useSyncExternalStore(wide.subscribe, wide.get), here = useSyncExternalStore(place.subscribe, place.get)
  const order = [...tabs.values()].sort((a, b) => a.order - b.order), waiting = queue(order)
  const tab = tabs.get(here.tab), id = tab?.id ?? '', run = here.run
  const chat = tab === undefined ? '' : chatKey(id, tab.thread, run)
  const unseen = useUnseen(tabs, id)

  usePushes()
  useKeyboardState()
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
  const plans = [...accounts.values()].toSorted((a, b) => AGENTS.indexOf(a.agent) - AGENTS.indexOf(b.agent))
  const list = <Sidebar tabs={order} current={id} unseen={unseen} accounts={plans} onUsage={() => open('usage')} onPick={openTab} onClose={both ? null : back} />
  return <div className="app">
    <ConnectionLine />
    {both && <aside>{list}</aside>}
    {!both && <Panel title="All tabs" drawer open={here.panel === 'tabs'} onClose={back}>{list}</Panel>}
    <Nav here={here} tabs={tabs} waiting={waiting.length} wide={both} />
    {tab === undefined && <main className="home">{loaded && <Home tabs={order} unseen={unseen} wide={both} onPick={openTab} />}</main>}
    {tab !== undefined && <main key={tab.id}>
      <Head tab={tab} waiting={waiting} wide={both} />
      {tab.agent === 'shell' ? <Terminal tab={tab.id} /> : <>
        <Boundary key={chat} region="Chat" tab={tab.id}><Chat tab={tab} run={run} onRun={onRun} /></Boundary>
        {tab.turn.kind === 'waiting' && <Boundary region="Question" tab={tab.id}><PromptCard tab={tab} waiting={tab.turn} /></Boundary>}
        {run === '' && <>
          {tab.turn.kind !== 'waiting' && <Boundary region="Controls" tab={tab.id}><ControlLine tab={tab} accounts={accounts} onOpen={open} /></Boundary>}
          <Boundary region="Message" tab={tab.id}><Composer tab={tab} /></Boundary>
        </>}
      </>}
      {sheet('model', tab.controls.scope === 'chat' ? 'Model for this chat' : 'Model and effort', <ControlMenu tab={tab} account={accounts.get(tab.account)} />)}
      {sheet('runs', 'Agents and tasks', <Runs tab={tab} runs={tab.runs} models={listed(accounts.get(tab.account))} onRun={onRun} />)}
      {sheet('terminal', `Terminal: ${tab.name}`, <Terminal tab={tab.id} />)}
      {sheet('tab', tab.name, <div className="menu">
        {tab.runs.length > 0 && <button className="bare" onClick={() => open('runs')}>Agents and tasks</button>}
        <button className="bare" onClick={() => open('model')}>Model, effort and mode</button>
        <a className="button" href={v1('chat', tab.id)} onClick={event => { if (!mayLeave(tab)) event.preventDefault() }}>Open in v1 to rename, sleep or close</a>
      </div>)}
    </main>}
    {sheet('usage', 'Usage', <Usage accounts={plans} />)}
    {sheet('pages', 'Open in v1', <More tab={tab} />)}
  </div>
}
