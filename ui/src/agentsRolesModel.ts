import type { AutonomyState, ProviderCatalog } from './Autonomy'
import type { RouteLimit, RouteSpend } from './spendLimits'
import { perDay, spendText } from './spendLimits'

export type RoleId = 'new-tabs' | 'lane' | 'test' | 'background' | 'advisor' | 'second' | 'critical' | 'normal' | 'light'
export type RoleGroup = 'Doing the work' | 'Before they ask you' | 'After they finish'
export type ExtraOption = 'auto' | 'none' | 'last' | 'same'

export interface CatalogModelRow {
  id: string
  name: string
  efforts: string[]
  launch: Record<string, string>
  access: 'ok' | 'no-access' | 'checking' | 'error'
  used_up_until: number | null
}

export interface CatalogSignin {
  id: string
  name: string
  paid: boolean
  current: boolean
  status: 'ready' | 'signed-out' | 'not-set-up' | 'used-up'
  hint: string | null
  account: { email?: string | null; plan?: string | null } | null
  used_up_until: number | null
  loading: boolean
  error?: string | null
  default_model: string | null
  models: CatalogModelRow[]
}

export interface CatalogAgent {
  id: string
  name: string
  installed: boolean
  signins: CatalogSignin[]
}

export interface AgentCatalogState {
  agents: CatalogAgent[]
  at: number
}

export interface RoleChoice {
  agent: string
  signin: string
  model: string
  effort: string
  paid: boolean
  fast?: boolean
  level?: number
}

export interface RolesApiState {
  roles: Record<RoleId, RoleChoice>
  routes: Record<string, RouteLimit & { every_day?: RouteLimit }>
  agents?: Record<string, string[]>
  disabled_agents?: Record<string, Record<string, string>>
  disabled_signins?: Record<string, Record<string, string>>
  paid_signins: string[]
  limit_enforced: boolean
  carried_over: { role: string; agent: string; signin: string }[]
  spend: Record<string, RouteSpend>
}

// A partial answer (an older server during a deploy, or a broken reply) must show the load error with Try again.
// Rendering it would crash Settings on the first role it reads.
export function checkAgentCatalog(data: AgentCatalogState): AgentCatalogState {
  if (!Array.isArray((data as Partial<AgentCatalogState> | null)?.agents)) throw new Error('Tether sent an incomplete agent list. Try again.')
  return data
}

export function checkRolesState(data: RolesApiState): RolesApiState {
  const roles = (data as Partial<RolesApiState> | null)?.roles
  if (!roles || ROLE_DEFS.some(role => !roles[role.id])) throw new Error('Tether sent an incomplete roles list. Try again.')
  return data
}

export interface RoleMeta {
  id: RoleId
  group: RoleGroup
  title: string
  purpose: string
  extra: ExtraOption[]
  levels?: boolean
  review?: boolean
  autoNote?: string
  autoSummary?: string
  autoModelNote?: string
  supportsLatest?: boolean
  noSigninModel?: boolean
}

export const ROLE_GROUPS: RoleGroup[] = ['Doing the work', 'Before they ask you', 'After they finish']

export const LANE_LEVEL_NAMES: readonly string[] = [
  'Off',
  'Review only',
  'Assist',
  'Split',
  'Implementer first',
  'Implementer does all',
]

export const ROLE_DEFS: RoleMeta[] = [
  {
    id: 'new-tabs', group: 'Doing the work', title: 'New tabs',
    purpose: 'The agent that a new task starts with. You can still change it in New task.',
    extra: ['last'], autoModelNote: 'The agent’s default model.',
  },
  {
    id: 'lane', group: 'Doing the work', title: 'Implementer lane',
    purpose: 'A second agent that your agent can hand work to. The level sets how much.',
    extra: [], levels: true, autoModelNote: 'Your agent chooses for each job.',
  },
  {
    id: 'test', group: 'Doing the work', title: 'Test tabs',
    purpose: 'The agent for live checks that agents start with --test.',
    extra: ['same'], autoModelNote: 'The agent’s default model.',
  },
  {
    id: 'background', group: 'Doing the work', title: 'Background jobs',
    purpose: 'Tab names, groups, briefs and Friday. Short jobs that run without a tab.',
    extra: ['auto', 'none'], noSigninModel: true,
    autoNote: 'The first ready agent in the Agents list below.',
    autoSummary: 'Auto: the first ready agent in the Agents list below',
  },
  {
    id: 'advisor', group: 'Before they ask you', title: 'Advisor',
    purpose: 'Answers a decision that the evidence does not settle.',
    extra: ['none'], supportsLatest: true,
  },
  {
    id: 'second', group: 'Before they ask you', title: 'Second advisor',
    purpose: 'Also answers critical decisions. Both advisors must agree.',
    extra: ['none'], supportsLatest: true,
  },
  {
    id: 'critical', group: 'After they finish', title: 'Reviewer: critical work',
    purpose: 'Security, data, deploys, releases and changes over about 300 lines.',
    extra: ['auto', 'none'], review: true, supportsLatest: true,
    autoNote: 'A different agent from the worker. Strongest model, high effort.',
    autoSummary: 'Auto: a different agent from the worker, strongest model, high effort',
    autoModelNote: 'Strongest model of the agent you pick.',
  },
  {
    id: 'normal', group: 'After they finish', title: 'Reviewer: normal work',
    purpose: 'Features and bug fixes.',
    extra: ['auto', 'none'], review: true, supportsLatest: true,
    autoNote: 'A different agent from the worker. Default model, high effort.',
    autoSummary: 'Auto: a different agent from the worker, default model, high effort',
    autoModelNote: 'Default model of the agent you pick.',
  },
  {
    id: 'light', group: 'After they finish', title: 'Reviewer: light work',
    purpose: 'Docs, copy, styles and small fixes.',
    extra: ['auto', 'none'], review: true, supportsLatest: true,
    autoNote: 'No reviewer tab. The agent checks its own change.',
    autoSummary: 'Auto: no reviewer tab. The agent checks its own change',
    autoModelNote: 'Default model of the agent you pick.',
  },
]

export const EXTRA_META: Record<ExtraOption, { name: string; note: string }> = {
  auto: { name: 'Auto', note: '' },
  none: { name: 'Off', note: 'Nobody takes this role.' },
  last: { name: 'Last used', note: 'New task opens with the agent you used last.' },
  same: { name: 'Same as the tab that asks', note: 'A Codex tab gets a Codex test tab.' },
}

export function extraLabel(role: RoleMeta, key: ExtraOption): { name: string; note: string } {
  if (key === 'none' && role.id === 'background') {
    return { name: 'Local only', note: 'No agent. Tether uses simple local rules.' }
  }
  if (key === 'none' && role.id === 'advisor') {
    return { name: 'Off', note: 'Agents ask you when the evidence does not settle a decision.' }
  }
  if (key === 'none' && role.id === 'second') {
    return { name: 'Off', note: 'Agents act on one advisor answer.' }
  }
  if (key === 'none' && role.review) {
    return { name: 'Off', note: 'No reviewer tab. The agent checks its own change.' }
  }
  if (key === 'auto') {
    return { name: 'Auto', note: role.autoNote ?? '' }
  }
  return EXTRA_META[key]
}

export function effortLabel(effort: string): string {
  if (effort === 'xhigh') return 'Extra high'
  if (effort === 'auto') return 'Auto'
  return effort ? effort[0].toUpperCase() + effort.slice(1) : effort
}

// Median review cost range estimates from B1203 phase 1 (Vertex AI / Gemini API Standard tier).
const PAID_REVIEW_COST: [RegExp, string][] = [
  [/neon/i, '$1.00–$2.70'],
  [/hydrogen/i, '$0.50–$1.40'],
  [/carbon|argon/i, '$1.30–$3.60'],
  [/flash/i, '$0.30–$0.70'],
]

export function reviewCostFor(agentId: string, modelId: string): string | null {
  if (agentId !== 'antigravity') return null
  for (const [pattern, range] of PAID_REVIEW_COST) {
    if (pattern.test(modelId)) return range
  }
  return null
}

export function formatReset(epoch: number | null): string {
  if (!epoch || !Number.isFinite(epoch)) return ''
  try {
    return new Intl.DateTimeFormat(undefined, { weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }).format(new Date(epoch * 1000))
  } catch {
    return ''
  }
}

export const BACKGROUND_AGY_DISABLED = 'Gemini for background jobs needs a safe headless mode; not yet available'

export function roleAgentDisabledReason(
  roleId: RoleId,
  agentId: string,
  rolesState: RolesApiState | null,
): string | null {
  if (!agentId) return null
  if (rolesState?.disabled_agents) {
    return rolesState.disabled_agents[roleId]?.[agentId] ?? null
  }
  if (roleId === 'background' && agentId === 'antigravity') {
    return BACKGROUND_AGY_DISABLED
  }
  return null
}

export function supportedAgentIds(role: RoleId, rolesState: RolesApiState | null, catalog: AgentCatalogState | null): string[] {
  const catalogIds = catalog ? catalog.agents.map(item => item.id) : ['claude', 'codex', 'antigravity']
  const allowed = rolesState?.agents?.[role]
  if (allowed) {
    const set = new Set(allowed)
    return catalogIds.filter(id => set.has(id))
  }
  if (role === 'lane') return catalogIds.filter(id => id !== 'claude')
  if (role === 'background') return catalogIds.filter(id => id !== 'antigravity')
  return catalogIds
}

export function sheetAgentIds(role: RoleId, rolesState: RolesApiState | null, catalog: AgentCatalogState | null): string[] {
  const catalogIds = catalog ? catalog.agents.map(item => item.id) : ['claude', 'codex', 'antigravity']
  const allowed = new Set(supportedAgentIds(role, rolesState, catalog))
  return catalogIds.filter(id => allowed.has(id) || !!roleAgentDisabledReason(role, id, rolesState))
}

export function usableSignin(signin: CatalogSignin): boolean {
  return signin.status === 'ready' || signin.status === 'used-up'
}

export function roleSigninDisabledReason(
  roleId: RoleId,
  agentId: string,
  signinId: string,
  rolesState: RolesApiState | null,
): string | null {
  if (!signinId || signinId === 'auto') return null
  const key = `${agentId}:${signinId}`
  if (rolesState?.disabled_signins) {
    return rolesState.disabled_signins[roleId]?.[key] ?? null
  }
  if (agentId === 'antigravity' && signinId === 'vertex' && roleId !== 'test') {
    return 'Vertex AI is only for test tabs.'
  }
  const isReviewTier = roleId === 'critical' || roleId === 'normal' || roleId === 'light'
  const isPaidKey = key === 'antigravity:vertex' || key === 'antigravity:gemini-key' || key === 'codex:foundry'
  if (isReviewTier && isPaidKey) {
    return 'A reviewer tab uses a free sign-in until the next update.'
  }
  return null
}

export function signinForChoice(agent: CatalogAgent, signinId: string): CatalogSignin | undefined {
  if (signinId && signinId !== 'auto') {
    const exact = agent.signins.find(item => item.id === signinId)
    if (exact) return exact
  }
  return agent.signins.find(item => item.current) ?? agent.signins.find(usableSignin) ?? agent.signins[0]
}

export function autoModelFor(signin: CatalogSignin, providerCatalog?: ProviderCatalog | null): CatalogModelRow | undefined {
  const open = signin.models.filter(item => item.access === 'ok')
  if (signin.default_model) {
    const matched = open.find(item => item.id === signin.default_model)
    if (matched) return matched
  }
  if (providerCatalog?.latest) {
    const matched = open.find(item => item.id === providerCatalog.latest!.slug)
    if (matched) return matched
  }
  return open[0] ?? signin.models[0]
}

export interface ResolvedRoute {
  agent: CatalogAgent
  signin: CatalogSignin
  model: CatalogModelRow | undefined
  routeKey: string
  explicitSignin: boolean
}

export function resolveRoute(
  choice: RoleChoice,
  catalog: AgentCatalogState | null,
  autonomy?: AutonomyState | null,
): ResolvedRoute | null {
  if (!catalog) return null
  const agent = catalog.agents.find(item => item.id === choice.agent)
  if (!agent) return null
  const signin = signinForChoice(agent, choice.signin)
  if (!signin) return null
  const providerCatalog = choice.agent === 'claude' ? autonomy?.catalog?.claude : choice.agent === 'codex' ? autonomy?.catalog?.codex : null
  const model = choice.model === 'auto' || choice.model === 'latest'
    ? autoModelFor(signin, providerCatalog)
    : signin.models.find(item => item.id === choice.model)
  return {
    agent,
    signin,
    model,
    routeKey: `${agent.id}:${signin.id}`,
    explicitSignin: choice.signin !== 'auto',
  }
}

export function signinChip(signin: CatalogSignin): { tone: 'ok' | 'warn' | 'paid' | 'off' | 'error'; text: string; short: string } {
  if (signin.status === 'used-up') {
    const reset = formatReset(signin.used_up_until)
    return {
      tone: 'warn',
      text: reset ? `Quota used up. Resets ${reset}.` : 'Quota used up.',
      short: 'quota used up',
    }
  }
  if (signin.status === 'signed-out') {
    return { tone: 'off', text: 'Signed out', short: 'signed out' }
  }
  if (signin.status === 'not-set-up') {
    return { tone: 'off', text: 'Not set up', short: 'not set up' }
  }
  if (signin.paid) {
    const billing = signin.id === 'vertex' ? 'billed to your Google Cloud project'
      : signin.id === 'gemini-key' ? 'billed to your API key'
        : signin.id === 'foundry' ? 'billed to Azure Foundry' : 'pay per use'
    return { tone: 'paid', text: `Pay per use · ${billing}`, short: 'pay per use' }
  }
  const detail = signin.account?.plan ? `Signed in · ${signin.account.plan}` : signin.account?.email ? `Signed in · ${signin.account.email}` : 'Signed in'
  return { tone: 'ok', text: detail, short: 'signed in' }
}

export interface RowChip {
  tone: 'warn' | 'paid' | 'error'
  text: string
}

export function roleChip(
  role: RoleMeta,
  choice: RoleChoice,
  catalog: AgentCatalogState | null,
  rolesState: RolesApiState | null,
  autonomy?: AutonomyState | null,
): RowChip | null {
  if (role.noSigninModel) return null
  const route = resolveRoute(choice, catalog, autonomy)
  if (!route) return null
  if (route.signin.status === 'used-up') {
    const reset = formatReset(route.signin.used_up_until)
    return { tone: 'warn', text: `${reset ? `Quota used up. Resets ${reset}.` : 'Quota used up.'} Until then: Auto.` }
  }
  if (route.signin.status === 'signed-out' || route.signin.status === 'not-set-up') {
    return { tone: 'error', text: `${route.signin.status === 'signed-out' ? 'Signed out' : 'Not set up'}. Pick another sign-in.` }
  }
  const roleBlock = roleSigninDisabledReason(role.id, route.agent.id, route.signin.id, rolesState)
  if (roleBlock) {
    return { tone: 'error', text: `${roleBlock} Pick another sign-in.` }
  }
  if (route.signin.paid) {
    const spend = rolesState?.spend?.[route.routeKey]
    if (spend?.paused) {
      return { tone: 'error', text: `Paid · paused (${spendText(spend)})` }
    }
    const cost = route.model ? reviewCostFor(route.agent.id, route.model.id) : null
    if (!choice.paid && !route.signin.current) {
      return { tone: 'warn', text: 'Paid switch is off for this role' }
    }
    const limitNote = spend && !spend.limit ? ' · no daily cap' : ''
    if (role.review && cost) {
      return { tone: 'paid', text: `Paid · about ${cost} a review${limitNote}` }
    }
    return { tone: 'paid', text: `Paid · pay per use${limitNote}` }
  }
  if (route.model?.used_up_until) {
    const reset = formatReset(route.model.used_up_until)
    return { tone: 'warn', text: `${route.model.name} quota used up${reset ? ` until ${reset}` : ''}. Until then: Auto.` }
  }
  return null
}

export function roleSummary(
  role: RoleMeta,
  choice: RoleChoice,
  catalog: AgentCatalogState | null,
  autonomy?: AutonomyState | null,
  disabled = false,
): string {
  if (disabled) return 'Off while the advisor is off'
  if (choice.agent === 'none') {
    if (role.id === 'background') return 'Local only: simple local rules; AI tab briefs are off'
    if (role.id === 'advisor') return 'Off. Agents ask you'
    if (role.id === 'second') return 'Off'
    return 'Off. No reviewer tab'
  }
  if (choice.agent === 'auto') {
    return role.autoSummary ?? 'Auto'
  }
  if (choice.agent === 'last') return 'Last used'
  if (choice.agent === 'same') return 'Same as the tab that asks'
  const route = resolveRoute(choice, catalog, autonomy)
  if (!route) return choice.agent
  if (role.id === 'background') {
    if (route.agent.id === 'claude') return 'Claude Code · Claude Haiku'
    if (route.agent.id === 'codex') return 'Codex · ChatGPT plan · low effort'
    return route.agent.name
  }
  const parts: string[] = [route.agent.name]
  if (route.agent.signins.length > 1) parts.push(route.signin.name)
  if (choice.model === 'auto') {
    parts.push(role.levels || !route.model ? 'Auto model' : `Auto model (now ${route.model.name})`)
  } else if (choice.model === 'latest') {
    parts.push(route.model ? `Latest (${route.model.name})` : 'Latest')
  } else if (route.model) {
    parts.push(route.model.name)
  } else if (choice.model) {
    parts.push(choice.model)
  }
  if (choice.effort && choice.effort !== 'auto') {
    parts.push(`${effortLabel(choice.effort).toLowerCase()} effort`)
  }
  return parts.join(' · ')
}

export function raisesRolePaid(next: RoleChoice, current: RoleChoice): boolean {
  if (!next.paid) return false
  return !(current.paid && current.agent === next.agent && current.signin === next.signin)
}

export function laneLevelName(level: number, serverName?: string): string {
  return LANE_LEVEL_NAMES[level] ?? serverName ?? `Level ${level}`
}

export function spendLimitSummary(spend?: RouteSpend | null): string {
  if (!spend) return 'Daily limit: $10 a day'
  if (!spend.limit) return `No cap: the daily limit is off (${spendText(spend)}).`
  return `${spendText(spend)} · limit ${perDay({ limit: spend.limit, usd: spend.limit_usd })}`
}

/** Exact payload shape expected by POST /mobile/api/roles for { role, choice }. */
export function normalizeChoiceForSave(role: RoleId, draft: RoleChoice): RoleChoice {
  if (role === 'background') {
    return { agent: draft.agent, signin: 'auto', model: 'auto', effort: 'auto', paid: false }
  }
  const extra = draft.agent === 'auto' || draft.agent === 'none' || draft.agent === 'last' || draft.agent === 'same'
  if (extra) {
    // advisor.py requires OFF = { agent: 'none', model: 'latest', effort: 'auto' }.
    const model = (role === 'advisor' || role === 'second') && draft.agent === 'none' ? 'latest' : 'auto'
    return { agent: draft.agent, signin: 'auto', model, effort: 'auto', paid: false }
  }
  const model = (role === 'advisor' || role === 'second') && (draft.agent === 'claude' || draft.agent === 'codex') && draft.model === 'auto'
    ? 'latest' : draft.model
  const base: RoleChoice = {
    agent: draft.agent,
    signin: draft.signin || 'auto',
    model: model || 'auto',
    effort: draft.effort || 'auto',
    paid: !!draft.paid,
  }
  if (role === 'lane') return { ...base, fast: !!draft.fast }
  return base
}
