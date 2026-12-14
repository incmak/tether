import type { ModelOptions, Pane } from './api'
import type { Anchor } from './hooks'

// The model list comes from the agent's own /model picker, which Tether opens, reads and closes in the terminal.
// Keep the last list per agent (for ACP tabs, strictly per pane + session so ACP tabs never share current-model state).
export const modelCacheKey = (pane: Pick<Pane, 'id' | 'agent' | 'agent_channel'>, thread?: string | null) =>
  pane.agent_channel === 'acp' ? `${pane.agent}:acp:${pane.id}:${thread ?? ''}` : pane.agent
const cacheKey = (agent: string) => `tether.models.${agent}`
function cached(agent: string): ModelOptions | null {
  try { return JSON.parse(localStorage.getItem(cacheKey(agent)) ?? 'null') as ModelOptions | null } catch { return null }
}
export function store(agent: string, options: ModelOptions) {
  try { localStorage.setItem(cacheKey(agent), JSON.stringify(options)) } catch { /* private mode */ }
}
// The footer names the live model. Match a row by its whole label, else by its name without the note
// ("GPT-6-Sol (current)" → "GPT-6-Sol", or ACP "Gemini 4 Neon (High)" → "Gemini 4 Neon").
// Never by a part of the name: "Opus 5.5" is not "Opus 5.5 with 1M context".
export function find(options: ModelOptions, label?: string) {
  const name = label?.trim().toLowerCase()
  if (!name) return undefined
  const direct = options.models.find(item => item.label.toLowerCase() === name)
    ?? options.models.find(item => splitLabel(item.label).name.toLowerCase() === name)
  if (direct) return direct
  const base = splitLabel(name).name
  if (base === name) return undefined
  const exactBase = options.models.find(item => item.label.toLowerCase() === base)
  if (exactBase) return exactBase
  const noteMatches = options.models.filter(item => splitLabel(item.label).name.toLowerCase() === base)
  return noteMatches.length === 1 ? noteMatches[0] : undefined
}
// The status line knows the live model and effort; a cached "current" flag can be old. When the live model is not
// in the list, no row is current: an effort pick then refuses instead of sending another model's id.
export function markCurrent(options: ModelOptions, label?: string, effort?: string): ModelOptions {
  const match = find(options, label)
  const models = label?.trim() ? options.models.map(item => ({ ...item, current: item.id === match?.id })) : options.models
  return { ...options, models, current_effort: effort || options.current_effort }
}
// Use a cached list only when it holds the live model. Else its old "current" flag would send another model's id.
export function cachedFor(agent: string, label?: string, effort?: string): ModelOptions | null {
  const list = cached(agent)
  if (!list || (label && !find(list, label))) return null
  return markCurrent(list, label, effort)
}
// "Opus 5.5 with 1M context (billed as extra usage)" → name "Opus 5.5 with 1M context", note "billed as extra usage".
export function splitLabel(label: string): { name: string; note?: string } {
  const found = /^(.+?)\s*(?:\(([^()]+)\)|·\s*(.+))$/.exec(label)
  return found ? { name: found[1], note: found[2] ?? found[3] } : { name: label }
}
// Claude: "Set model to Haiku 5.5 for this session only with high effort" → "high".
// Codex: "Model changed to gpt-6.2-sol ultra for this session only" → "ultra"; it names Extra high "xhigh".
export function effortIn(message: string, efforts: string[]): string | null {
  const found = (/\bwith ([\w ]+?) effort\b/i.exec(message) ?? /\s(\w+) for this session only\b/i.exec(message))?.[1]?.toLowerCase()
  return found && efforts.includes(found) ? found : null
}

/** Where the popover opens: above the pill on a wide screen. A phone (600 px or less) gets the bottom sheet. */
export function pillAnchor(pill: HTMLElement): Anchor | true {
  if (matchMedia('(max-width: 600px)').matches) return true
  // Above the whole message box, like the attach menu, so the popover never covers what you type.
  const box = pill.getBoundingClientRect(), top = pill.closest('.composer')?.getBoundingClientRect().top ?? box.top
  return { x: box.left, y: top - 8 }
}

