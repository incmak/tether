import { useEffect, useState } from 'react'
import { fitPanelWidths } from './panelEdges'
import type { Api } from './api'
import manifest from '../../server/ui_manifest.json'
import { TAG_TONES, accentFill, accentInk, contrast, groundTones, luminance, markGrounds, type MarkGround } from './tones'
import type { TitlebarSides } from './titlebar'

// Layouts are data: { id, name, grid, panels, style, theme }. The desktop shell draws the same panels in a different
// grid; the phone keeps its own UI and takes only the theme and the style. Classic is today's UI and adds nothing.
// Custom layouts are JSON files in the server's layouts folder (server/custom_layouts.py). The checks below repeat
// the server's checks, so a file that reaches the browser some other way is still refused. Keep the two in step.

export const PANEL_NAMES = Object.keys(manifest.panels) as (keyof typeof manifest.panels)[]
export type PanelName = keyof typeof manifest.panels
type Placed = Exclude<PanelName, 'agents'>
const PLACED = PANEL_NAMES.filter(name => manifest.panels[name].placement !== 'tab-strip')
const EDGE = PANEL_NAMES.filter(name => manifest.panels[name].placement === 'edge')
export interface GridColumn { top?: 'waiting'; main: Placed; bottom?: 'waiting'; width?: number }
export interface LayoutGrid { columns: GridColumn[]; chatWidth?: number; sessionsClosed?: boolean }
export type Surface = 'flat' | 'glass'
export type Backdrop = 'ember' | 'graphite' | 'dusk' | 'colour' | 'photo'
export interface LayoutStyle { radius: number; gap: number; surface: Surface }
const THEME_KEYS = Object.keys(manifest.theme.keys) as (keyof typeof manifest.theme.keys)[]
const THEME_REQUIRED = manifest.theme.required
type ThemeKey = keyof typeof manifest.theme.keys
export type LayoutTheme = Partial<Record<ThemeKey, string>> & Record<'bg' | 'surface' | 'text' | 'muted' | 'line' | 'accent' | 'attention', string>
export type LayoutVariants = { [K in keyof typeof manifest.variants]?: keyof typeof manifest.variants[K]['options'] }
export type LayoutPhone = keyof typeof manifest.devices.phone.options
export interface Layout {
  id: string; name: string; description?: string; grid: LayoutGrid; panels: PanelName[]; style: LayoutStyle; theme: LayoutTheme | null
  variants?: LayoutVariants; phone?: LayoutPhone; manifest?: number
  /** Built-in layouts name their colours for the "Save your current look first?" dialog. */ themeName?: string
  /** Custom layouts: the file it came from, and why the file is now refused (the last good layout still shows). */ file?: string; stale?: string
}
/** The look on this device: the chosen layout, the Style and the Glass backdrop. custom: the last good copy of a custom layout. */
export interface Look {
  layout: string; surface: Surface; backdrop: Backdrop; custom?: Layout
  photo?: { id: string; url: string; placeholder?: string }
  tint?: string  // hex colour
  blur?: number  // 0–40
  fill?: number  // 0.3–0.9 panel opacity
}
/** "My look": the look and colours saved before a layout replaced them. */
export interface SavedLook extends Look { scheme: string }

export const DEFAULT_LOOK: Look = { layout: 'classic', surface: 'flat', backdrop: 'ember' }
export const MANIFEST_VERSION = manifest.version
export const CUSTOM_PREFIX = 'custom:'
/** A Glass photo must be one of Tether's own backgrounds (server/backgrounds.py), so CSS never loads another URL. */
export const PHOTO_URL = /^\/mobile\/api\/backgrounds\/[a-f0-9]{32}(?:\.small)?\.(png|jpg|webp)$/
/** The tiny placeholder that server/image_shrink.py makes. Only base64 characters reach CSS. */
export const PHOTO_PLACEHOLDER = /^data:image\/webp;base64,[A-Za-z0-9+/]{1,4000}={0,2}$/
const MIN_CONTRAST = manifest.theme.minContrast
const RESERVED = manifest.limits.reserved

export const BUILT_INS: Layout[] = [
  { id: 'classic', name: 'Classic', description: 'Today’s Tether: the sessions list, the chat and the tabs.', panels: ['activity', 'sessions', 'chat', 'agents'],
    grid: { columns: [{ main: 'activity' }, { main: 'sessions', width: 248 }, { main: 'chat' }] }, style: { radius: 0, gap: 0, surface: 'flat' }, theme: null },
  { id: 'status', name: 'Status column', description: 'A right column shows every agent, grouped by what it needs.', panels: ['sessions', 'chat', 'agents', 'status'],
    grid: { columns: [{ main: 'sessions', width: 220 }, { main: 'chat' }, { main: 'status', width: 230 }] }, style: { radius: 0, gap: 0, surface: 'flat' }, theme: null },
  { id: 'islands', name: 'Islands', description: 'Floating cards on a night stage. What waits on you sits over the sessions.', panels: ['waiting', 'sessions', 'chat', 'agents'],
    grid: { columns: [{ top: 'waiting', main: 'sessions', width: 250 }, { main: 'chat' }] }, style: { radius: 16, gap: 10, surface: 'flat' }, themeName: 'Night islands',
    theme: { bg: '#0b0a1a', sidebar: '#16132e', surface: '#181434', bubble: '#221d47', text: '#ecebff', muted: '#a19bd0', line: '#2e2862', hover: '#2a2458', accent: '#a78bfa', accentText: '#120d2b', attention: '#fbbf24', done: '#4ade80', pin: '#7dd3fc', error: '#fb7185' } },
  { id: 'vscode', name: 'VS Code', description: 'An icon bar, the sessions list, tabs over the chat, and the waiting queue as a bottom panel.', panels: ['activity', 'sessions', 'chat', 'agents', 'waiting'],
    grid: { columns: [{ main: 'activity' }, { main: 'sessions', width: 230 }, { main: 'chat', bottom: 'waiting' }] }, style: { radius: 0, gap: 0, surface: 'flat' }, themeName: 'Dark modern',
    theme: { bg: '#1f1f1f', sidebar: '#181818', surface: '#1f1f1f', bubble: '#2b2b2b', text: '#cccccc', muted: '#9d9d9d', line: '#2b2b2b', hover: '#2a2d2e', accent: '#0078d4', accentText: '#ffffff', attention: '#cca700', done: '#2ea043', pin: '#4daafc', error: '#f48771' } },
  { id: 'zed', name: 'Zed', description: 'The chat sits in the middle with space around it. The sidebar stays hidden until you show it (⌘B).', panels: ['sessions', 'chat', 'agents'],
    grid: { columns: [{ main: 'sessions', width: 220 }, { main: 'chat' }], chatWidth: 720, sessionsClosed: true }, style: { radius: 8, gap: 0, surface: 'flat' }, themeName: 'Paper',
    theme: { bg: '#fafaf8', sidebar: '#f1f0ec', surface: '#fafaf8', bubble: '#ecebe6', text: '#1f1f1c', muted: '#6b6a64', line: '#e2e0da', hover: '#eceae4', accent: '#3a6ee8', accentText: '#ffffff', attention: '#b26b00', done: '#2f8a4c', pin: '#3a6ee8', error: '#b3261e' } },
]
export const CLASSIC = BUILT_INS[0]

class Bad extends Error {}
const isObject = (value: unknown): value is Record<string, unknown> => typeof value === 'object' && value !== null && !Array.isArray(value)
function keys(value: unknown, allowed: readonly string[], where: string): asserts value is Record<string, unknown> {
  if (!isObject(value)) throw new Bad(`${where} must be an object.`)
  const extra = Object.keys(value).filter(key => !allowed.includes(key)).sort()
  if (extra.length) throw new Bad(`${where} has an unknown key: ${extra[0]}.`)
}
function whole(value: unknown, low: number, high: number, where: string) {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < low || value > high) throw new Bad(`${where} must be a whole number from ${low} to ${high}.`)
  return value
}
// Python's str.strip() and its control-character check, so both sides accept the same names.
function plain(value: unknown, high: number, where: string) {
  if (typeof value !== 'string' || !value.trim() || value.length > high || [...value].some(c => c.charCodeAt(0) < 32 || c.charCodeAt(0) === 127)) throw new Bad(`${where} must be plain text of 1 to ${high} characters.`)
  return value.trim()
}

function theme(value: unknown): LayoutTheme | null {
  if (value === null || value === undefined) return null
  keys(value, THEME_KEYS, 'theme')
  for (const key of THEME_REQUIRED) if (!(key in value)) throw new Bad(`theme needs ${key}.`)
  for (const [key, colour] of Object.entries(value)) if (typeof colour !== 'string' || !/^#[0-9a-fA-F]{6}$/.test(colour)) throw new Bad(`theme.${key} must be a hex colour such as #1a2b3c.`)
  const clean = Object.fromEntries(Object.entries(value).map(([key, colour]) => [key, (colour as string).toLowerCase()])) as LayoutTheme
  for (const key of ['bg', 'surface'] as const) if (contrast(clean.text, clean[key]) < MIN_CONTRAST) throw new Bad(`theme.text needs a contrast of 4.5:1 or more against theme.${key}.`)
  return clean
}

function grid(value: unknown, panels: string[]): LayoutGrid {
  keys(value, ['columns', 'chatWidth', 'sessionsClosed'], 'grid')
  const columns = value.columns
  if (!Array.isArray(columns) || columns.length < 1 || columns.length > manifest.grid.maxColumns) throw new Bad('grid.columns must be a list of 1 to 5 columns.')
  const placed: string[] = []
  const out = columns.map((column: unknown, at) => {
    const where = `grid.columns[${at}]`
    keys(column, [...manifest.grid.slots, 'width'], where)
    if (!('main' in column)) throw new Bad(`${where} needs main.`)
    const item: Record<string, unknown> = {}
    for (const slot of manifest.grid.slots) {
      if (!(slot in column)) continue
      const name = column[slot]
      if (typeof name !== 'string' || !(PLACED as readonly string[]).includes(name)) throw new Bad(`${where}.${slot} must be one of: ${PLACED.join(', ')}.`)
      if (slot !== 'main' && !(EDGE as readonly string[]).includes(name)) throw new Bad(`${where}.${slot} can only be waiting.`)
      if (manifest.panels[name as PanelName].placement === 'first-column-only' && (at !== 0 || slot !== 'main')) throw new Bad('activity can only be the main panel of the first column.')
      if (placed.includes(name)) throw new Bad(`${name} is placed twice.`)
      if (!panels.includes(name)) throw new Bad(`${name} is in grid but not in panels.`)
      placed.push(name)
      item[slot] = name
    }
    if ('width' in column) item.width = whole(column.width, manifest.grid.columnWidth[0], manifest.grid.columnWidth[1], `${where}.width`)
    return item as unknown as GridColumn
  })
  if (out.filter(column => column.main === 'chat').length !== 1) throw new Bad('chat must be the main panel of one column.')
  for (const name of panels) if ((PLACED as readonly string[]).includes(name) && !placed.includes(name)) throw new Bad(`${name} is in panels but has no place in grid.`)
  const result: LayoutGrid = { columns: out }
  if ('chatWidth' in value) {
    if (value.chatWidth !== 0) whole(value.chatWidth, manifest.grid.chatWidth[0], manifest.grid.chatWidth[1], 'grid.chatWidth')
    result.chatWidth = whole(value.chatWidth, 0, manifest.grid.chatWidth[1], 'grid.chatWidth')
  }
  if ('sessionsClosed' in value) {
    if (typeof value.sessionsClosed !== 'boolean') throw new Bad('grid.sessionsClosed must be true or false.')
    result.sessionsClosed = value.sessionsClosed
  }
  return result
}

/** Check a custom layout. Returns a clean copy, or throws an Error whose message says what to fix. */
export function validateLayout(data: unknown, fallbackId: string): Layout {
  keys(data, ['id', 'name', 'description', 'grid', 'panels', 'style', 'theme', 'variants', 'phone', 'manifest'], 'The layout')
  const id = 'id' in data ? data.id : fallbackId
  if (typeof id !== 'string' || !new RegExp(`^[a-z0-9][a-z0-9-]{0,${manifest.limits.idLength - 1}}$`).test(id)) throw new Bad('id must be 1 to 40 lowercase letters, digits or hyphens.')
  if (RESERVED.includes(id)) throw new Bad(`id "${id}" belongs to a built-in layout.`)
  const panels = data.panels
  if (!Array.isArray(panels) || !panels.length || panels.some(name => !(PANEL_NAMES as readonly unknown[]).includes(name))) throw new Bad(`panels must be a list of: ${PANEL_NAMES.join(', ')}.`)
  if (new Set(panels).size !== panels.length) throw new Bad('panels has a name twice.')
  if (!panels.includes('chat')) throw new Bad('panels must include chat.')
  if (!('grid' in data)) throw new Bad('The layout needs grid.')
  const style = 'style' in data ? data.style : {}
  keys(style, ['radius', 'gap', 'surface'], 'style')
  const surface = 'surface' in style ? style.surface : 'flat'
  if (typeof surface !== 'string' || !manifest.style.surface.includes(surface)) throw new Bad('style.surface must be flat or glass.')
  const layout: Layout = {
    id, name: plain(data.name, manifest.limits.nameLength, 'name'), grid: grid(data.grid, panels as string[]), panels: [...panels] as PanelName[],
    style: { radius: whole('radius' in style ? style.radius : 0, manifest.style.radius[0], manifest.style.radius[1], 'style.radius'), gap: whole('gap' in style ? style.gap : 0, manifest.style.gap[0], manifest.style.gap[1], 'style.gap'), surface: surface as Surface },
    theme: theme(data.theme),
  }
  if ('description' in data) layout.description = plain(data.description, manifest.limits.descriptionLength, 'description')
  const variants = 'variants' in data ? data.variants : {}
  keys(variants, Object.keys(manifest.variants), 'variants')
  for (const [key, value] of Object.entries(variants)) {
    const options = manifest.variants[key as keyof LayoutVariants].options
    if (typeof value !== 'string' || !Object.keys(options).includes(value)) throw new Bad(`variants.${key} must be one of: ${Object.keys(options).join(', ')}.`)
  }
  const phone = 'phone' in data ? data.phone : manifest.devices.phone.default
  if (typeof phone !== 'string' || !Object.keys(manifest.devices.phone.options).includes(phone)) throw new Bad(`phone must be one of: ${Object.keys(manifest.devices.phone.options).join(', ')}.`)
  layout.variants = { ...variants } as LayoutVariants
  layout.phone = phone as LayoutPhone
  layout.manifest = whole('manifest' in data ? data.manifest : 1, 1, Number.MAX_SAFE_INTEGER, 'manifest')
  return layout
}

export interface CustomLayouts { folder: string; layouts: Layout[]; errors: { file: string; reason: string }[] }

/** Read the custom layouts from the server, and check each one again here. A refused one moves to errors. */
export function useCustomLayouts(api: Api, active = true, version = 0) {
  const [state, setState] = useState<CustomLayouts | null>(null)
  const [error, setError] = useState('')
  useEffect(() => {
    if (!active) return
    const controller = new AbortController()
    api<{ folder?: unknown; layouts?: unknown; errors?: unknown }>('layouts', undefined, controller.signal).then(data => {
      const errors = Array.isArray(data.errors) ? data.errors.filter(isObject).map(item => ({ file: String(item.file ?? ''), reason: String(item.reason ?? '') })) : []
      const layouts: Layout[] = []
      for (const raw of Array.isArray(data.layouts) ? data.layouts : []) {
        if (!isObject(raw)) continue
        const { file, stale, ...rest } = raw
        try {
          const layout = validateLayout(rest, String(rest.id ?? ''))
          layouts.push({ ...layout, file: String(file ?? ''), ...typeof stale === 'string' ? { stale } : {} })
        } catch (error) { errors.push({ file: String(file ?? ''), reason: error instanceof Error ? error.message : String(error) }) }
      }
      setState({ folder: typeof data.folder === 'string' ? data.folder : '', layouts, errors })
      setError('')
    }).catch(failure => { if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : String(failure)) })
    return () => controller.abort()
  }, [api, active, version])
  return { custom: state, error }
}

/** The layout a look shows. A custom layout uses its saved copy, checked again; a broken copy falls back to Classic. */
export function lookLayout(look: Look | undefined): Layout {
  if (!look) return CLASSIC
  if (look.layout.startsWith(CUSTOM_PREFIX) && look.custom) {
    const data = layoutData(look.custom)
    try { return { ...validateLayout(data, data.id), file: look.custom.file } } catch { return CLASSIC }
  }
  return BUILT_INS.find(layout => layout.id === look.layout) ?? CLASSIC
}
export const lookKey = (layout: Layout) => BUILT_INS.includes(layout) ? layout.id : CUSTOM_PREFIX + layout.id
export const themeLabel = (layout: Layout) => layout.themeName ?? `${layout.name} colours`

/** Dark or light, from the theme's background. A layout theme sets the page's theme to match. */
export const themeMode = (value: LayoutTheme) => luminance(value.bg) < 0.2 ? 'dark' : 'light'

/** The CSS rules that paint the ground under a tag dot or color swatch, and that ground. Each one copies its rule's
 *  selector, in the order of the CSS, so the rule that paints a row or tab also sets the tone of its dots (inheritance
 *  carries it to them). 'inherit' marks a rule that clears a ground. The open phone tab has no fill of its own: the
 *  shared .pane-tab-pill paints --bg under it. test_contrast.cjs checks that each rule is in the CSS;
 *  test_tab_colour_ui.cjs measures the dots on screen. */
export const MARK_GROUNDS: [MarkGround | 'inherit', string][] = [
  // App.css
  ['sidebar', '.sidebar'],
  ['hover', '.session-row.selected'],
  ['hover', '.pane-children button:hover'],
  ['drop', '.session-list > li.drop-over > .swipe-row > .session-row'],
  ['hover', '.pane-children button.selected'],
  ['sidebar', '.pane-tabs'],
  ['page', '.pane-tabs button.active'],
  ['page', 'dialog'],
  ['sidebar', '.drawer'],
  ['sidebar', '.swipe-row > .session-row'],
  ['hover', '.swipe-row > .session-row.selected'],
  ['page', '.pane-tabs button.dragging'],
  ['sidebar', '.group-row'],
  ['picked', '.pane-tabs button.picked, .pane-tabs.has-pill button.picked'],
  ['picked', '.pane-children button.picked, .session-main.picked'],
  // CompactChat.css, HelperTabs.css, layouts.css, SidebarCompact.css, TabletRail.css, WorkspaceTabs.css, RecentTabs.css
  ['sidebar', '.compact-chat > .chat-header'],
  ['needs', '.task-row.needs.child'],
  ['inherit', '.pane-children .task-row.child .task-row-main.selected:not(.picked, :hover)'],
  ['sidebar', '.l-panel'],
  ['hover', '.sidebar-inner.sidebar-compact .pane-children .task-row .task-row-main.selected:not(.picked)'],
  ['hover', '.sidebar-compact .pane-children .task-row:has(> .task-row-main.selected:not(.picked))'],
  ['sidebar', '.app-shell.tablet-shell > .tablet-rail'],
  ['sidebar', ':is(.with-rail, .tablet-shell) .workspace > .workspace-tabs'],
  ['hover', '.workspace-tabs .workspace-tab-cell > [role="tab"]:hover'],
  ['picked', '.workspace-tabs .workspace-tab-cell > [role="tab"].picked'],
  ['page', '.workspace-tabs .workspace-tab-cell > [role="tab"].dragging'],
  ['page', '.recent-tabs[data-tab-fit] .workspace-tab-cell[data-current]'],
  ['hover', '.recent-tabs[data-tab-fit] .workspace-tab-cell:hover'],
]

/** Apply a layout's colours: one style tag that wins over the user's colours in light and dark. Its four :root outrank
 *  the scheme's dark rules (three, schemes.ts) by specificity, so the order of the tags in the page does not matter. */
export function applyLayoutTheme(value: LayoutTheme | null) {
  let style = document.getElementById('tether-layout-theme')
  if (!value) { style?.remove(); return }
  if (!style) { style = document.createElement('style'); style.id = 'tether-layout-theme'; document.head.appendChild(style) }
  const mode = themeMode(value)
  const accentText = value.accentText ?? (contrast('#ffffff', value.accent) >= contrast('#111111', value.accent) ? '#ffffff' : '#111111')
  const tokens: Record<string, string | undefined> = {
    '--bg': value.bg, '--sidebar': value.sidebar ?? value.bg, '--surface': value.surface, '--bubble': value.bubble ?? value.line, '--text': value.text, '--muted': value.muted,
    '--line': value.line, '--hover': value.hover ?? value.line, '--accent': value.accent, '--accent-text': accentText, '--attention': value.attention,
    '--error': value.error ?? (mode === 'dark' ? '#f09888' : '#a43b31'), '--done': value.done, '--pin': value.pin,
  }
  tokens['--accent-fill'] = accentFill(value.accent, accentText)
  const surfaces = ['--bg', '--sidebar', '--surface', '--bubble', '--hover'].map(name => tokens[name]!)
  tokens['--accent-ink'] = accentInk(value.accent, surfaces)
  // Tab and session color dots: this theme's set (App.tsx gives the page the theme's mode), each moved only as far as
  // the layout's grounds need. A mid-grey background can fail both sets. When no one tone reads on every ground (a white
  // page with a #555555 sidebar), each ground gets its own tone, set by the rules that paint it (MARK_GROUNDS).
  const grounds = markGrounds({ bg: value.bg, surface: value.surface, sidebar: tokens['--sidebar']!, hover: tokens['--hover']!, accent: value.accent, attention: value.attention })
  const tags = Object.entries(TAG_TONES[mode]).map(([tag, colour]) => [tag, groundTones(colour, grounds)] as const)
  for (const [tag, tones] of tags) tokens[`--tag-${tag}`] = tones.page
  const split = tags.filter(([, tones]) => new Set(Object.values(tones)).size > 1)
  const scoped = split.length ? MARK_GROUNDS.map(([ground, selector]) =>
    `${selector}{${split.map(([tag, tones]) => `--tag-${tag}:${ground === 'inherit' ? 'inherit' : tones[ground]};`).join('')}}`).join('') : ''
  // Every value passed the hex check, so the text holds no CSS other than these tokens and the fixed selectors above.
  style.textContent = `:root:root:root:root{color-scheme:${mode};color:${value.text};background:${value.bg};${Object.entries(tokens).filter(([, colour]) => colour).map(([name, colour]) => `${name}:${colour};`).join('')}}${scoped}`
  document.querySelectorAll<HTMLMetaElement>('meta[name="theme-color"]').forEach(meta => { meta.content = value.bg })
}

/** What the shell shows now. The rail always shows on a wide screen: it is Tether's way to the other screens. */
export interface GridShown { rail: boolean; sessions: boolean; inbox: boolean; closed?: string[] }
type Area = Placed | 'inbox'
interface Column { top?: Area; main: Area; bottom?: Area; width?: number }

const columnWidth = (column: Column) => column.width ?? (column.main === 'sessions' ? 248 : 240)

/** The columns present in the shell, left to right. */
export function gridColumns(layout: Layout, shown: GridShown): Column[] {
  let columns: Column[] = layout.grid.columns.map(column => ({ ...column }))
  if (shown.rail && columns[0].main !== 'activity') columns.unshift({ main: 'activity' })
  if (!shown.rail) columns = columns.filter(column => column.main !== 'activity')
  // A closed panel gives its room away: a closed edge goes, and a closed column's edge panel takes the whole column.
  const closed = new Set<string>(shown.closed ?? [])
  if (!shown.sessions) closed.add('sessions')
  columns = columns.flatMap((column): Column[] => {
    const top = column.top && !closed.has(column.top) ? column.top : undefined
    const bottom = column.bottom && !closed.has(column.bottom) ? column.bottom : undefined
    if (column.main === 'chat' || !closed.has(column.main)) return [{ ...column, top, bottom }]
    const edge = top ?? bottom
    return edge ? [{ main: edge, width: column.width }] : []
  })
  if (shown.inbox) columns.push({ main: 'inbox' })
  return columns
}

interface FitRoom {
  available: number
  inbox: number
  inboxMin?: number
  controlReach?: TitlebarSides
}
export const HEADER_CLEARANCE = 180

/** caps: the side columns that give up width. needs: the least width of a column that the window controls reach into,
 *  so its header keeps HEADER_CLEARANCE beside them. A need can be more than the saved or default width: CSS takes
 *  max(width, need) first and min(that, cap) second. */
export function fitColumns(layout: Layout, shown: GridShown, room: FitRoom, saved: Record<string, number> | undefined) {
  const columns = gridColumns(layout, shown)
  const sides = columns.filter(column => column.main !== 'chat' && column.main !== 'activity')
  const first = columns.find(column => column.main !== 'activity')
  const last = columns[columns.length - 1]
  const hard = sides.map(column => {
    const reach = (column === first ? room.controlReach?.left : column === last ? room.controlReach?.right : 0) ?? 0
    return reach > 0 ? Math.ceil(reach + HEADER_CLEARANCE) : 0
  })
  const wanted = sides.map((column, index) => {
    const size = saved?.[column.main]
    const fallback = column.main === 'inbox' ? room.inbox : columnWidth(column)
    const width = size !== undefined && Number.isFinite(size) && size > 0 ? Math.round(size) : fallback
    return Math.max(width, hard[index], column.main === 'inbox' ? room.inboxMin ?? 0 : 0)
  })
  const fitted = fitPanelWidths(room.available, wanted, { hard })
  const caps: Record<string, number> = {}, needs: Record<string, number> = {}
  sides.forEach((column, index) => {
    if (fitted[index] < wanted[index]) caps[column.main] = fitted[index]
    if (hard[index] > 0) needs[column.main] = hard[index]
  })
  return { caps, needs }
}

/** The shell's CSS grid for a layout: three rows (top, main, bottom) and one track per column, left to right. */
export function gridStyle(layout: Layout, shown: GridShown, margins?: Record<string, number>) {
  const columns = gridColumns(layout, shown)
  const track = (column: Column) => {
    const { main } = column
    if (main === 'chat') return 'minmax(0, 1fr)'
    if (main === 'activity') return 'auto'
    const fallback = main === 'inbox' ? 'clamp(240px, 22vw, 320px)' : `${columnWidth(column)}px`
    const width = `min(max(var(--lw-${main}, ${fallback}), var(--need-${main}, 0px)), var(--fit-${main}, 9999px))`
    // A grid track includes the item's margins. Saved widths and fit caps size the panel itself.
    const margin = margins?.[main]
    return margin ? `calc(${width} + (${margin}px))` : width
  }
  const row = (pick: (column: Column) => Area) => `"${columns.map(pick).join(' ')}"`
  return {
    gridTemplateColumns: columns.map(track).join(' '),
    gridTemplateRows: 'var(--lh-top, auto) minmax(0, 1fr) var(--lh-bottom, auto)',
    gridTemplateAreas: [row(column => column.top ?? column.main), row(column => column.main), row(column => column.bottom ?? column.main)].join(' '),
  }
}

export const hasPanel = (layout: Layout, name: PanelName) => layout.panels.includes(name)

/** Only data fields go back to the server; file and stale describe the local scan. */
export function layoutData(layout: Layout) {
  return Object.fromEntries(Object.entries(layout).filter(([key, value]) =>
    !['file', 'stale', 'themeName'].includes(key) && value !== undefined)) as unknown as Layout
}

export function saveLayout(api: Api, layout: Layout, overwrite = false) {
  return api<{ layout: Layout; file: string }>('layouts/save', { layout: layoutData(layout), overwrite })
}

export function deleteLayout(api: Api, id: string) {
  return api<{ ok: boolean }>('layouts/delete', { id })
}

/** Abort stops polling; a running server job still completes and stays a draft. */
export async function generateLayout(api: Api, prompt: string, base?: Layout, signal?: AbortSignal): Promise<{ layout: Layout; notes: string }> {
  const { job } = await api<{ job: string }>('layouts/generate', { prompt, ...base ? { base: layoutData(base) } : {} }, signal)
  const deadline = Date.now() + 420000
  while (Date.now() < deadline) {
    await new Promise<void>((resolve, reject) => {
      if (signal?.aborted) { reject(new DOMException('Aborted', 'AbortError')); return }
      const aborted = () => { clearTimeout(timer); reject(new DOMException('Aborted', 'AbortError')) }
      const timer = setTimeout(() => { signal?.removeEventListener('abort', aborted); resolve() }, 1500)
      signal?.addEventListener('abort', aborted, { once: true })
    })
    const result = await api<{ state: 'running' | 'done' | 'failed'; layout?: unknown; notes?: string; error?: string }>(`layouts/generate?job=${encodeURIComponent(job)}`, undefined, signal)
    if (result.state === 'failed') throw new Error(result.error ?? 'Tether could not make the layout.')
    if (result.state === 'done') return { layout: validateLayout(result.layout, ''), notes: result.notes ?? '' }
  }
  throw new Error('The layout job took too long.')
}

/** Defaults add no variant attribute, so built-in layouts keep their current appearance. */
export function variantAttrs(layout: Layout) {
  return Object.fromEntries(Object.entries(manifest.variants).map(([key, spec]) => {
    const value = layout.variants?.[key as keyof LayoutVariants]
    return [`data-v-${key}`, value && value !== spec.default ? value : undefined]
  }))
}
