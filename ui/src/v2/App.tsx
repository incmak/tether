import { useEffect, useSyncExternalStore } from 'react'
import type { ReactNode } from 'react'
import { useKeyboardState } from '../keyboardState'
import AllTabs from './AllTabs'
import Chat from './Chat'
import { ControlMenu, tightest } from './Controls'
import Dock from './Dock'
import Head from './Head'
import Home from './Home'
import { HomeMenu, TabMenu } from './Menus'
import './pages.css'
import { Boundary, Panel, useFocus, useNow } from './parts'
import { back, openPanel, openRun, openTab, place, wide } from './place'
import type { PanelName } from './place'
import Rail from './Rail'
import Runs from './Runs'
import { useUnseen } from './seen'
import Terminal from './Terminal'
import type { Tab } from './types'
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
  return <p className="connection" role="status">
    <span>{words}</span>
    {link.kind === 'lost' && words.startsWith('No answer') && <div><button onClick={tryNow}>Try now</button><a className="button bare" href="/chat/?ui=v1">Open v1</a></div>}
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
  const covered = here.panel === 'tabs' || here.panel === 'usage', unseen = useUnseen(tabs, covered ? '' : id)

  usePushes()
  useKeyboardState()
  useEffect(() => show(chat), [chat])
  useFocus(covered ? here.panel : id, () => document.querySelector<HTMLElement>('.screen'))
  useEffect(() => {
    const press = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && covered && !event.defaultPrevented && !(event.target instanceof HTMLInputElement && event.target.value !== '')) back()
      const step = { ArrowUp: -1, ArrowDown: 1, KeyM: 0 }[event.code]
      if (!event.altKey || event.ctrlKey || event.metaKey || step === undefined || tab === undefined) return
      event.preventDefault()
      if (step === 0) openPanel(tab.id, 'model')
      else openTab(order[(order.indexOf(tab) + step + order.length) % order.length]?.id ?? tab.id)
    }
    addEventListener('keydown', press)
    return () => removeEventListener('keydown', press)
  })

  const account = tab && accounts.get(tab.account), now = useNow(60)
  const plans = [...accounts.values()].toSorted((a, b) => AGENTS.indexOf(a.agent) - AGENTS.indexOf(b.agent))
  const onRun = (next: string) => { openRun(id, next) }
  const sheet = (name: PanelName, title: string, children: ReactNode) => <Panel title={title} open={here.panel === name} onClose={back}>{children}</Panel>
  const chatScreen = (open: Tab) => <main key={open.id} className="screen chat-screen" tabIndex={-1}>
    <Head tab={open} run={run} wide={both} waiting={waiting} account={account} />
    {open.agent === 'shell' ? <Terminal tab={open.id} /> : <div className="body">
      <Boundary key={chat} region="Chat" tab={open.id}><Chat tab={open} run={run} onRun={onRun} /></Boundary>
      <Dock tab={open} run={run} waiting={waiting} account={account} />
    </div>}
    {sheet('model', 'Model', <ControlMenu tab={open} account={account} />)}
    {sheet('runs', 'Agents and tasks', <Runs tab={open} onRun={onRun} />)}
    {sheet('terminal', 'Terminal', <Terminal tab={open.id} />)}
    {sheet('menu', 'Menu', <TabMenu tab={open} />)}
  </main>
  const screen = () => {
    if (here.panel === 'tabs') return <AllTabs tabs={order} unseen={unseen} current={id} />
    if (here.panel === 'usage') return <Usage accounts={plans} />
    if (tab !== undefined) return chatScreen(tab)
    return loaded && <Home tabs={order} waiting={waiting} unseen={unseen} wide={both} full={plans.some(plan => (tightest(plan, now, '')?.used ?? 0) >= 95)} />
  }
  const split = both && tab !== undefined && !covered
  return <div className="app">
    <ConnectionLine />
    <div className={split ? 'stage split' : 'stage'}>
      {split && <Rail tabs={order} waiting={waiting} unseen={unseen} current={id} />}
      {screen()}
    </div>
    {here.tab === '' && sheet('menu', 'Menu', <HomeMenu />)}
  </div>
}
