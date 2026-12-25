// Where Mak is: Home, a chat, one of its runs, and what is open over it. It lives in the browser history, so Back works everywhere.
import { cell } from './calls'

/** 'tabs' and 'usage' are whole pages, the others are sheets. */
export type PanelName = 'model' | 'runs' | 'terminal' | 'menu' | 'tabs' | 'usage'
export type Place = { tab: string; run: string; panel: PanelName | '' }
type Step = { place: Place; depth: number }      // depth = how many of our own entries lie below this one

const HOME: Place = { tab: '', run: '', panel: '' }
const media = matchMedia('(min-width: 900px)')
export const wide = {
  get: () => media.matches,
  subscribe: (listener: () => void) => { media.addEventListener('change', listener); return () => { media.removeEventListener('change', listener) } },
}
const isStep = (value: unknown): value is Step => typeof value === 'object' && value !== null && 'place' in value && 'depth' in value

const step = cell<Step>({ place: HOME, depth: 0 })
export const place = { get: () => step.get().place, subscribe: step.subscribe }

type Way = 'in' | 'out' | 'next' | 'prev'
/** The side from which the new screen comes (base.css). A sheet moves by itself. */
const move = (to: Step, way: Way) => {
  const screen = ({ tab, panel }: Place) => panel === 'tabs' || panel === 'usage' ? panel : tab
  if (screen(to.place) !== screen(step.get().place)) document.documentElement.dataset['way'] = way
  step.set(to)
}
const enter = (next: Place, how: 'push' | 'replace', way: Way = 'in') => {
  const depth = step.get().depth + (how === 'push' ? 1 : 0), entry: Step = { place: next, depth }
  const url = next.tab === '' ? location.pathname : `?session=${encodeURIComponent(next.tab)}`
  if (how === 'push') history.pushState(entry, '', url)
  else history.replaceState(entry, '', url)
  move(entry, way)
}
let leaving = false      // history.back() works later: a second tap before that must not go back twice
let after: (() => void) | null = null
/** Leaves `count` entries first, so `then` replaces the one below them. */
const under = (count: number, then: () => void) => {
  after = then
  if (!leaving) history.go(-count)
  leaving = true
}
/** From Home, Back returns to Home. From another tab the new one takes its place, so Back never walks through the queue. */
export const openTab = (tab: string, way: Way = 'in') => {
  const { place: here, depth } = step.get(), open = (how: 'push' | 'replace') => enter({ ...HOME, tab }, how, way)
  const over = Number(here.run !== '') + Number(here.panel !== '')      // entries that lie on the one of the old tab
  if (here.tab !== '' && over > 0 && depth >= over) under(over, () => open('replace'))
  else open(here.tab === '' && here.panel === '' ? 'push' : 'replace')
}
export const openHome = () => {
  const here = place.get()
  if (here.tab !== '' || here.panel !== '') enter(HOME, here.panel === '' ? 'push' : 'replace', 'out')
}
/** A run opened from a panel or from another run takes its place, so Back leads to the main chat. */
export const openRun = (tab: string, run: string) => {
  const { place: here, depth } = step.get(), next = { tab, run, panel: '' } as const
  if (here.panel !== '' && here.run !== '' && depth > 0) under(1, () => enter(next, 'replace'))
  else enter(next, here.panel === '' && here.run === '' ? 'push' : 'replace')
}
export const openPanel = (tab: string, panel: PanelName) => {
  const here = place.get()
  enter({ tab, run: here.run, panel }, here.panel === '' ? 'push' : 'replace')
}

/** Closes what is on top: the panel, else the run, else the chat. */
export const back = () => {
  const { place: here, depth } = step.get()
  if (leaving) return
  if (depth > 0) { leaving = true; history.back() }
  else enter(here.panel !== '' ? { ...here, panel: '' } : here.run !== '' ? { ...here, run: '' } : HOME, 'replace', 'out')
}
addEventListener('popstate', event => {
  const go = after
  leaving = false
  after = null
  move(isStep(event.state) ? event.state : { place: HOME, depth: 0 }, 'out')
  go?.()
})

const start = () => {
  const old: unknown = history.state, asked = new URLSearchParams(location.search).get('session') ?? ''
  if (isStep(old)) { step.set(old); return }                      // a reload stays where it was
  enter(HOME, 'replace')
  if (asked !== '') enter({ ...HOME, tab: asked }, 'push')
}
start()
