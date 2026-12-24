import { useCallback, useState } from 'react'
import { ChevronRight, X } from 'lucide-react'
import { errorText } from './api'
import type { Api } from './api'
import { withApproval } from './approval'
import { useAutonomy } from './Autonomy'
import type { AutonomyState, ProviderCatalog } from './Autonomy'
import type { AdvisorModel, ClaudeAdvisorState } from './ClaudeAdvisor'
import type { CodexLevelState } from './CodexLevel'
import { useModal, usePolling } from './hooks'
import { useLevelUndo } from './LevelUndo'
import { levelText, undoBody } from './levelChange'
import type { MainModel, Prefs } from './prefs'
import { NoteBone, RowBones, SettingSkeleton } from './SettingBones'
import { Bone, Spinner } from './Skeleton'
import {
  autoModelFor,
  checkAgentCatalog,
  checkRolesState,
  effortLabel,
  extraLabel,
  formatReset,
  LANE_LEVEL_NAMES,
  laneLevelName,
  normalizeChoiceForSave,
  raisesRolePaid,
  resolveRoute,
  reviewCostFor,
  ROLE_DEFS,
  ROLE_GROUPS,
  roleAgentDisabledReason,
  roleChip,
  roleSigninDisabledReason,
  roleSummary,
  sheetAgentIds,
  signinChip,
  signinForChoice,
  spendLimitSummary,
  usableSignin,
} from './agentsRolesModel'
import type {
  AgentCatalogState,
  CatalogAgent,
  CatalogModelRow,
  CatalogSignin,
  RoleChoice,
  RoleId,
  RoleMeta,
  RolesApiState,
} from './agentsRolesModel'
import './AgentsRoles.css'

const FALLBACK_LEVEL_SUMMARIES: readonly string[] = [
  'Off. Your agent does the whole job.',
  'Review only. Ask the implementer to check a plan or diff.',
  'Assist. Hand off small, self-contained edits.',
  'Split. Share bigger tasks between both agents.',
  'Implementer first. The implementer writes most code; your agent plans and verifies.',
  'Implementer does all. Your agent delegates every edit, including UI.',
]

const PROVIDER_NAME: Record<string, string> = {
  claude: 'Anthropic',
  codex: 'OpenAI',
  antigravity: 'Google',
}

function listNames(names: string[]) {
  return names.length < 2 ? names.join('') : `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`
}

function defaultChoiceFor(
  role: RoleMeta,
  agentId: string,
  catalog: AgentCatalogState,
  prev: RoleChoice,
  rolesState: RolesApiState | null,
  autonomy?: AutonomyState | null,
): RoleChoice {
  const isExtra = agentId === 'auto' || agentId === 'none' || agentId === 'last' || agentId === 'same'
  if (role.noSigninModel || isExtra) {
    const model = (role.id === 'advisor' || role.id === 'second') && agentId === 'none' ? 'latest' : 'auto'
    return { agent: agentId, signin: 'auto', model, effort: 'auto', paid: false, ...(role.levels ? { fast: !!prev.fast } : {}) }
  }
  const agent = catalog.agents.find(item => item.id === agentId)
  const allowedSignin = agent?.signins.find(item => item.current && usableSignin(item) && !roleSigninDisabledReason(role.id, agentId, item.id, rolesState))
    ?? agent?.signins.find(item => usableSignin(item) && !roleSigninDisabledReason(role.id, agentId, item.id, rolesState))
    ?? (agent ? signinForChoice(agent, 'auto') : undefined)
  const signin = allowedSignin
  const signinId = signin?.id ?? 'auto'
  const providerCatalog = agentId === 'claude' ? autonomy?.catalog?.claude : agentId === 'codex' ? autonomy?.catalog?.codex : null
  const wantsLatest = role.supportsLatest && (agentId === 'claude' || agentId === 'codex') && !!providerCatalog?.latest
  const model = wantsLatest ? 'latest' : 'auto'
  const chosenModel = autoModelFor(signin ?? { id: signinId, name: signinId, paid: false, current: false, status: 'ready', hint: null, account: null, used_up_until: null, loading: false, default_model: null, models: [] }, providerCatalog)
  let effort = prev.effort
  if (prev.agent === 'none' || prev.agent === 'auto' || prev.agent === 'last' || prev.agent === 'same') {
    effort = role.id === 'advisor' || role.id === 'second' || role.review ? 'high' : 'auto'
  }
  if (effort !== 'auto' && chosenModel && chosenModel.efforts.length > 0 && !chosenModel.efforts.includes(effort)) {
    effort = chosenModel.efforts.includes('high') ? 'high' : 'auto'
  }
  return {
    agent: agentId,
    signin: signinId,
    model,
    effort,
    paid: signin?.paid ? (prev.agent === agentId && prev.signin === signinId ? prev.paid : false) : false,
    ...(role.levels ? { fast: !!prev.fast } : {}),
  }
}

function modelDetail(
  agentId: string,
  signin: CatalogSignin,
  model: CatalogModelRow,
  role: RoleMeta,
): string {
  if (model.access === 'no-access') {
    if (agentId === 'claude') return 'Your account has no access. Anthropic gives it to verified organizations.'
    if (agentId === 'antigravity') return 'Needs Google AI Pro or Ultra on this sign-in.'
    return 'Your account cannot use this model.'
  }
  if (model.access === 'checking') return 'Tether is checking your access.'
  if (model.access === 'error') return 'Tether could not check your access. It tries again later.'
  if (model.used_up_until) {
    const reset = formatReset(model.used_up_until)
    return reset ? `Quota used up. Resets ${reset}.` : 'Quota used up.'
  }
  if (signin.paid) {
    const cost = reviewCostFor(agentId, model.id)
    if (role.review && cost) return `About ${cost} a review · billed to ${signin.name}.`
    return `Pay per use · billed to ${signin.name}.`
  }
  return 'Stays on this version.'
}

function backgroundNote(agentId: string): string {
  if (agentId === 'auto') {
    return 'Suggest groups, Quick Create and tab briefs use the first ready agent in the Agents list below. With no agent ready, Tether falls back to local rules.'
  }
  if (agentId === 'claude') {
    return 'Suggest groups, Quick Create and tab briefs use Claude Haiku on your Claude sign-in.'
  }
  if (agentId === 'codex') {
    return 'Suggest groups, Quick Create and tab briefs use Codex at low effort on your Codex sign-in.'
  }
  return 'No agent runs background jobs. Suggest groups uses local rules and folders, and AI tab names and briefs are off.'
}

/** Settings › Agents & roles: one page for every role and every agent sign-in (B1203 phase 4). */
export function AgentsRoles({
  api,
  update,
  onOpenSpend,
  onOpenUsage,
}: {
  api: Api
  update: (change: (current: Prefs) => Partial<Prefs>) => void
  onOpenSpend: () => void
  onOpenUsage?: () => void
}) {
  const fetchCatalog = useCallback((signal: AbortSignal) => api<AgentCatalogState>('agent-catalog', undefined, signal).then(checkAgentCatalog), [api])
  const fetchRoles = useCallback((signal: AbortSignal) => api<RolesApiState>('roles', undefined, signal).then(checkRolesState), [api])
  const fetchCodexLevel = useCallback((signal: AbortSignal) => api<CodexLevelState>('codex-level', undefined, signal), [api])
  const fetchClaudeAdvisor = useCallback((signal: AbortSignal) => api<ClaudeAdvisorState>('claude-advisor', undefined, signal), [api])

  const { data: catalog, error: catalogError, refresh: refreshCatalog } = usePolling(fetchCatalog, 15000)
  const { data: rolesState, error: rolesError, refresh: refreshRoles } = usePolling(fetchRoles, 10000)
  const { data: codexLevel, refresh: refreshCodexLevel } = usePolling(fetchCodexLevel, 10000)
  const { data: claudeAdvisor, refresh: refreshClaudeAdvisor } = usePolling(fetchClaudeAdvisor, 10000)
  const { data: autonomy, save: saveAutonomy, refresh: refreshAutonomy } = useAutonomy(api)

  const [openRole, setOpenRole] = useState<RoleId | null>(null)
  const [openAgent, setOpenAgent] = useState<string | null>(null)
  const [rechecking, setRechecking] = useState(false)
  const [pageError, setPageError] = useState('')
  // undoBusy: a level Undo is on its way. The lane row waits, like the other level controls, so no new level crosses it.
  const { offer, busy: undoBusy, toast } = useLevelUndo()

  async function recheckAccess() {
    setRechecking(true)
    setPageError('')
    try {
      await Promise.all([
        api<AgentCatalogState>('agent-catalog', { action: 'recheck' }),
        saveAutonomy({ catalog: 'recheck' }),
      ])
      await Promise.all([refreshCatalog(), refreshRoles(), refreshAutonomy()])
    } catch (failure) {
      setPageError(errorText(failure))
    } finally {
      setRechecking(false)
    }
  }

  async function saveRoleChoice(role: RoleMeta, draft: RoleChoice, laneLevel?: number) {
    if (!rolesState) return
    const current = rolesState.roles[role.id]
    const normalized = normalizeChoiceForSave(role.id, draft)

    // Save the role choice before changing the lane level so a refused choice never leaves the level mutated.
    const choiceChanged = JSON.stringify(normalized) !== JSON.stringify(normalizeChoiceForSave(role.id, current))
    if (choiceChanged) {
      const body = { role: role.id, choice: normalized }
      if (raisesRolePaid(normalized, current)) {
        await withApproval<RolesApiState>(api, 'roles', 'spend-raise', body)
      } else {
        await api<RolesApiState>('roles', body)
      }
      if (role.id === 'background') {
        update(() => ({ mainModel: normalized.agent as MainModel }))
      }
      // Turning advisor off turns second advisor off atomically on the server; turning it back on restores second.
      if (role.id === 'advisor' && current.agent === 'none' && normalized.agent !== 'none' && rolesState.roles.second.agent === 'none') {
        const other = normalized.agent === 'claude' ? 'codex' : 'claude'
        try {
          await api<RolesApiState>('roles', {
            role: 'second',
            choice: { agent: other, signin: 'auto', model: 'latest', effort: 'high', paid: false },
          })
        } catch (failure) {
          await Promise.all([refreshRoles(), refreshAutonomy(), refreshCodexLevel()])
          throw new Error(`Advisor saved, but restoring Second advisor failed: ${errorText(failure)}`, { cause: failure })
        }
      }
    }

    if (role.levels && typeof laneLevel === 'number' && codexLevel && laneLevel !== codexLevel.global) {
      const savedLevel = await api<CodexLevelState>('codex-level', { level: laneLevel })
      const change = savedLevel.change
      const undo = undoBody(change)
      if (change && undo) {
        offer(
          `Implementer lane ${levelText(change.old)} → ${laneLevel}`,
          `Undid: Implementer lane ${laneLevel} → ${levelText(change.old)}`,
          async () => {
            try {
              await api<CodexLevelState>('codex-level', undo)
              await Promise.all([refreshCodexLevel(), refreshRoles()])
              return null
            } catch (failure) {
              return errorText(failure)
            }
          },
        )
      }
    }

    if (choiceChanged || (role.levels && typeof laneLevel === 'number' && codexLevel && laneLevel !== codexLevel.global)) {
      await Promise.all([refreshRoles(), refreshAutonomy(), refreshCodexLevel()])
    }
  }

  async function saveClaudeAdvisor(model: AdvisorModel) {
    await api<ClaudeAdvisorState>('claude-advisor', { model })
    await refreshClaudeAdvisor()
  }

  const loadError = catalogError || rolesError
  if (!catalog || !rolesState) {
    return (
      <section className="settings-group helper-settings" aria-labelledby="settings-roles-heading">
        <h3 id="settings-roles-heading">Roles</h3>
        {loadError ? (
          <div role="alert">
            <p className="setting-note">{loadError}</p>
            <button type="button" className="secondary" onClick={() => { void refreshCatalog(); void refreshRoles() }}>Try again</button>
          </div>
        ) : (
          <SettingSkeleton label="Loading agents and roles">
            <NoteBone lines={1} />
            <h4 className="helper-group-title"><Bone w="9em" /></h4>
            <RowBones count={4} className="helper-rows" />
            <h4 className="helper-group-title"><Bone w="10em" /></h4>
            <RowBones count={2} className="helper-rows" />
            <h4 className="helper-group-title"><Bone w="9em" /></h4>
            <RowBones count={3} className="helper-rows" />
          </SettingSkeleton>
        )}
      </section>
    )
  }

  const advisorOff = rolesState.roles.advisor.agent === 'none'
  const laneLevel = codexLevel?.global ?? rolesState.roles.lane.level ?? 0
  const laneLevelTitle = laneLevelName(laneLevel, codexLevel?.levels[laneLevel]?.name)

  const roleChoice = (id: RoleId): RoleChoice => rolesState.roles[id]

  const providerCatalogs: { agent: 'claude' | 'codex'; name: string; catalog: ProviderCatalog }[] = autonomy?.catalog
    ? [
      { agent: 'claude', name: 'Claude Code', catalog: autonomy.catalog.claude },
      { agent: 'codex', name: 'Codex', catalog: autonomy.catalog.codex },
    ]
    : []
  const blockedClaude = autonomy?.catalog?.claude.models.filter(item => item.available === false) ?? []

  const activeRole = openRole ? ROLE_DEFS.find(item => item.id === openRole) ?? null : null
  const activeAgent = openAgent ? catalog.agents.find(item => item.id === openAgent) ?? null : null

  return (
    <section className="settings-group helper-settings" aria-labelledby="settings-roles-heading">
      <h3 id="settings-roles-heading">Roles</h3>
      <p className="setting-note">Pick which agent, sign-in and model do each job. Click any row to change it.</p>
      {pageError && <p className="error" role="alert">{pageError}</p>}

      {ROLE_GROUPS.map(groupName => {
        const groupId = `roles-group-${groupName.toLowerCase().replace(/[^a-z0-9]+/g, '-')}`
        const groupRoles = ROLE_DEFS.filter(item => item.group === groupName)
        return (
          <div key={groupName}>
            <h4 className="helper-group-title" id={groupId}>{groupName}</h4>
            <ul className="helper-rows" aria-labelledby={groupId}>
              {groupRoles.map(role => {
                const choice = roleChoice(role.id)
                const disabled = role.id === 'second' && advisorOff
                const baseSummary = roleSummary(role, choice, catalog, autonomy, disabled)
                const summaryText = role.levels && choice.fast ? `${baseSummary} · fast mode` : baseSummary
                const chip = disabled ? null : roleChip(role, choice, catalog, rolesState, autonomy)
                return (
                  <li key={role.id}>
                    <button
                      type="button"
                      id={`role-row-${role.id}`}
                      className="helper-row"
                      disabled={disabled || (!!role.levels && undoBusy)}
                      aria-haspopup="dialog"
                      onClick={() => setOpenRole(role.id)}
                    >
                      <span>
                        <strong className="ar-row-title">
                          {role.title}
                          {role.levels && <span className="ar-badge">{`Level ${laneLevel}: ${laneLevelTitle}`}</span>}
                        </strong>
                        <small className="ar-row-summary">{summaryText}</small>
                        {chip && (
                          <span className="agents-roles-chips">
                            <span className={`ar-chip ${chip.tone}`}>{chip.text}</span>
                          </span>
                        )}
                      </span>
                      <ChevronRight size={18} aria-hidden="true" />
                    </button>
                  </li>
                )
              })}
            </ul>
          </div>
        )
      })}

      {providerCatalogs.filter(({ catalog: item }) => item.changed).map(({ agent, name, catalog: item }) => (
        <p key={agent} className="setting-note helper-news">
          <strong>New model.</strong> {item.changed!.to} replaced {item.changed!.from} for {name}. Latest uses it now.
        </p>
      ))}
      {providerCatalogs.filter(({ catalog: item }) => item.new_families?.length).map(({ agent, name, catalog: item }) => (
        <p key={`${agent}-family`} className="setting-note helper-news">
          {name} lists a new model family: {item.new_families!.map(word => word[0].toUpperCase() + word.slice(1)).join(', ')}. Tether checks your access. Latest moves to it when your account can use it and it ranks higher.
        </p>
      ))}
      {blockedClaude.length > 0 && (
        <div className="helper-access">
          <p className="setting-note">
            {listNames(blockedClaude.map(item => item.name))}: your account has no access. Anthropic gives {blockedClaude.length > 1 ? 'these models' : 'this model'} to verified organizations only. Latest switches when access starts.
          </p>
          <button type="button" className="secondary" disabled={rechecking} onClick={() => void recheckAccess()}>
            {rechecking ? 'Checking…' : 'Check access again'}
          </button>
        </div>
      )}

      <h3 id="settings-agents-list" className="agents-roles-section-title">Agents and sign-ins</h3>
      <p className="agents-roles-section-note">
        Sign-ins and usage live in{' '}
        {onOpenUsage ? (
          <button type="button" className="ar-link" onClick={onOpenUsage}>Plan usage</button>
        ) : (
          'Plan usage'
        )}
        . Open an agent to see its models and settings.
      </p>
      <ul className="helper-rows" aria-labelledby="settings-agents-list">
        {catalog.agents.map(agent => {
          const builtIn = agent.id === 'claude' && claudeAdvisor
            ? claudeAdvisor.models.find(item => item.model === claudeAdvisor.global)?.name ?? 'Off'
            : null
          const builtInBroken = agent.id === 'claude' && claudeAdvisor && (claudeAdvisor.problems[claudeAdvisor.global]?.length ?? 0) > 0
          return (
            <li key={agent.id}>
              <button
                type="button"
                id={`agent-row-${agent.id}`}
                className="helper-row"
                aria-haspopup="dialog"
                onClick={() => setOpenAgent(agent.id)}
              >
                <span>
                  <strong className="ar-row-title">
                    {agent.name}
                    {!agent.installed && <span className="ar-badge">Not installed</span>}
                  </strong>
                  <span className="agents-roles-chips">
                    {agent.signins.map(signin => {
                      const chip = signinChip(signin)
                      const label = agent.signins.length > 1 ? `${signin.name}: ${chip.short}` : chip.text
                      return <span key={signin.id} className={`ar-chip ${chip.tone}`}>{label}</span>
                    })}
                  </span>
                  {builtIn && (
                    <small className="ar-row-summary">
                      Built-in advisor: {builtIn}{builtInBroken ? ' · not attached' : ''}
                    </small>
                  )}
                </span>
                <ChevronRight size={18} aria-hidden="true" />
              </button>
            </li>
          )
        })}
      </ul>

      {activeRole && (
        <RoleSheet
          key={activeRole.id}
          role={activeRole}
          current={roleChoice(activeRole.id)}
          catalog={catalog}
          rolesState={rolesState}
          autonomy={autonomy}
          codexLevel={codexLevel}
          rechecking={rechecking}
          onRecheck={recheckAccess}
          onOpenSpend={onOpenSpend}
          onOpenUsage={onOpenUsage}
          onSave={async (draft, nextLevel) => {
            await saveRoleChoice(activeRole, draft, nextLevel)
            const id = activeRole.id
            setOpenRole(null)
            requestAnimationFrame(() => document.getElementById(`role-row-${id}`)?.focus())
          }}
          onClose={() => {
            const id = activeRole.id
            setOpenRole(null)
            requestAnimationFrame(() => document.getElementById(`role-row-${id}`)?.focus())
          }}
        />
      )}

      {activeAgent && (
        <AgentSheet
          key={activeAgent.id}
          agent={activeAgent}
          claudeAdvisor={activeAgent.id === 'claude' ? claudeAdvisor : undefined}
          rechecking={rechecking}
          onRecheck={recheckAccess}
          onOpenUsage={onOpenUsage}
          onSaveClaudeAdvisor={saveClaudeAdvisor}
          onClose={() => {
            const id = activeAgent.id
            setOpenAgent(null)
            requestAnimationFrame(() => document.getElementById(`agent-row-${id}`)?.focus())
          }}
        />
      )}

      {toast}
    </section>
  )
}

function RoleSheet({
  role,
  current,
  catalog,
  rolesState,
  autonomy,
  codexLevel,
  rechecking,
  onRecheck,
  onOpenSpend,
  onOpenUsage,
  onSave,
  onClose,
}: {
  role: RoleMeta
  current: RoleChoice
  catalog: AgentCatalogState
  rolesState: RolesApiState
  autonomy: AutonomyState | undefined
  codexLevel: CodexLevelState | undefined
  rechecking: boolean
  onRecheck: () => Promise<void>
  onOpenSpend: () => void
  onOpenUsage?: () => void
  onSave: (draft: RoleChoice, laneLevel?: number) => Promise<void>
  onClose: () => void
}) {
  const modal = useModal(true, onClose)
  const [draft, setDraft] = useState<RoleChoice>(() => ({ ...current }))
  const [laneLevel, setLaneLevel] = useState<number>(() => codexLevel?.global ?? current.level ?? 0)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  const visibleAgents = sheetAgentIds(role.id, rolesState, catalog)
  const agentObjects = visibleAgents
    .map(id => catalog.agents.find(item => item.id === id))
    .filter((item): item is CatalogAgent => !!item)

  const route = resolveRoute(draft, catalog, autonomy)
  const providerCatalog = draft.agent === 'claude' ? autonomy?.catalog?.claude : draft.agent === 'codex' ? autonomy?.catalog?.codex : null
  const isConcreteAgent = !!route && !role.noSigninModel
  const activeSignin = route?.signin
  const activeModels = activeSignin?.models ?? []
  const autoModel = activeSignin ? autoModelFor(activeSignin, providerCatalog) : undefined
  const activeModel = route?.model
  const efforts = activeModel?.efforts ?? (draft.agent === 'claude' ? ['low', 'medium', 'high', 'max'] : [])
  const showAutoModel = role.id !== 'advisor' && role.id !== 'second' || draft.agent === 'antigravity'
  const showLatestModel = !!role.supportsLatest && (draft.agent === 'claude' || draft.agent === 'codex') && !!providerCatalog?.latest
  const unknownModel = isConcreteAgent && draft.model !== 'auto' && draft.model !== 'latest' && !activeModels.some(item => item.id === draft.model)

  const codexFastSupported = role.levels && draft.agent === 'codex'
    ? (draft.model === 'auto' || draft.model === 'latest'
      ? true
      : (codexLevel?.models.find(item => item.slug === draft.model)?.fast ?? true))
    : false

  function pickAgent(agentId: string) {
    setError('')
    setDraft(prev => defaultChoiceFor(role, agentId, catalog, prev, rolesState, autonomy))
  }

  function pickSignin(signinId: string) {
    setError('')
    setDraft(prev => {
      const agent = catalog.agents.find(item => item.id === prev.agent)
      const nextSignin = agent?.signins.find(item => item.id === signinId)
      const keepModel = prev.model === 'auto' || prev.model === 'latest' || !!nextSignin?.models.some(item => item.id === prev.model)
      const nextModel = keepModel ? prev.model : 'auto'
      const resolved = nextSignin ? (nextModel === 'auto' || nextModel === 'latest' ? autoModelFor(nextSignin, providerCatalog) : nextSignin.models.find(item => item.id === nextModel)) : undefined
      const nextEffort = prev.effort !== 'auto' && resolved && resolved.efforts.length > 0 && !resolved.efforts.includes(prev.effort) ? 'auto' : prev.effort
      return {
        ...prev,
        signin: signinId,
        model: nextModel,
        effort: nextEffort,
        paid: nextSignin?.paid ? (prev.signin === signinId ? prev.paid : false) : false,
      }
    })
  }

  function pickModel(modelId: string) {
    setError('')
    setDraft(prev => {
      const resolved = activeSignin
        ? (modelId === 'auto' || modelId === 'latest' ? autoModelFor(activeSignin, providerCatalog) : activeSignin.models.find(item => item.id === modelId))
        : undefined
      const nextEffort = prev.effort !== 'auto' && resolved && resolved.efforts.length > 0 && !resolved.efforts.includes(prev.effort) ? 'auto' : prev.effort
      const nextFast = role.levels
        ? (codexLevel?.models.find(item => item.slug === modelId)?.fast === false ? false : prev.fast)
        : prev.fast
      return { ...prev, model: modelId, effort: nextEffort, ...(role.levels ? { fast: nextFast } : {}) }
    })
  }

  const paidSpend = route && route.signin.paid ? rolesState.spend[route.routeKey] : null
  const reviewCost = route && route.model ? reviewCostFor(route.agent.id, route.model.id) : null
  const activeAgentRoleBlock = roleAgentDisabledReason(role.id, draft.agent, rolesState)
  const activeSigninRoleBlock = isConcreteAgent && activeSignin
    ? roleSigninDisabledReason(role.id, route.agent.id, activeSignin.id, rolesState)
    : null
  const signinUnavailable = isConcreteAgent && activeSignin && !usableSignin(activeSignin)
  const canSave = !saving && !signinUnavailable && !activeSigninRoleBlock && !activeAgentRoleBlock

  async function submit() {
    setSaving(true)
    setError('')
    try {
      await onSave(draft, role.levels ? laneLevel : undefined)
    } catch (failure) {
      setError(errorText(failure))
      setSaving(false)
    }
  }

  const sheetId = `role-sheet-${role.id}`
  // The server's level texts name Codex. Another lane agent gets the neutral ones.
  const laneLevels = draft.agent === 'codex' && codexLevel?.levels?.length
    ? codexLevel.levels
    : LANE_LEVEL_NAMES.map((name, level) => ({ level, name, summary: FALLBACK_LEVEL_SUMMARIES[level] ?? '' }))

  return (
    <dialog {...modal} className="sheet helper-sheet role-sheet" aria-labelledby={`${sheetId}-title`}>
      <div className="ar-sheet-head">
        <div>
          <h2 id={`${sheetId}-title`}>{role.title}</h2>
          <p>{role.purpose}</p>
        </div>
        <button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button>
      </div>

      <div className="ar-sheet-body">
        {error && <p className="ar-sheet-error" role="alert">{error}</p>}

        {role.levels && (
          <fieldset className="ar-field" disabled={saving}>
            <legend>Level</legend>
            <div className="helper-options">
              {laneLevels.map(item => (
                <label key={item.level} className="ar-option">
                  <input
                    type="radio"
                    name={`${sheetId}-level`}
                    value={item.level}
                    checked={laneLevel === item.level}
                    onChange={() => { setError(''); setLaneLevel(item.level) }}
                  />
                  <span className="ar-mark" aria-hidden="true" />
                  <span className="ar-option-text">
                    <strong>
                      <span className="ar-level-num" aria-hidden="true">{item.level}</span>
                      {laneLevelName(item.level, item.name)}
                    </strong>
                    <small>{item.summary}</small>
                  </span>
                </label>
              ))}
            </div>
            <p className="setting-note">
              For every Claude session. A project can set its own level in Project settings. Below level 5, UI design and prototyping stay with Claude.
            </p>
          </fieldset>
        )}

        <fieldset className="ar-field" disabled={saving}>
          <legend>{role.review ? 'Reviewer' : role.levels ? 'Lane agent' : 'Agent'}</legend>
          <div className="helper-options">
            {role.extra.map(key => {
              const info = extraLabel(role, key)
              return (
                <label key={key} className="ar-option">
                  <input
                    type="radio"
                    name={`${sheetId}-agent`}
                    value={key}
                    checked={draft.agent === key}
                    onChange={() => pickAgent(key)}
                  />
                  <span className="ar-mark" aria-hidden="true" />
                  <span className="ar-option-text">
                    <strong>{info.name}</strong>
                    {info.note && <small>{info.note}</small>}
                  </span>
                </label>
              )
            })}
            {agentObjects.map(agent => {
              const agentBlock = roleAgentDisabledReason(role.id, agent.id, rolesState)
              const checked = draft.agent === agent.id
              const statusLine = !agent.installed
                ? 'Not installed on this server.'
                : agent.signins.map(signin => `${signin.name}: ${signinChip(signin).short}`).join(' · ')
              return (
                <label key={agent.id} className="ar-option">
                  <input
                    type="radio"
                    name={`${sheetId}-agent`}
                    value={agent.id}
                    checked={checked}
                    disabled={!!agentBlock && !checked}
                    onChange={() => pickAgent(agent.id)}
                  />
                  <span className="ar-mark" aria-hidden="true" />
                  <span className="ar-option-text">
                    <strong>
                      {agent.name}
                      {agentBlock
                        ? <span className="ar-chip off">unavailable</span>
                        : !agent.installed && <span className="ar-badge">Not installed</span>}
                    </strong>
                    <small>{agentBlock ?? statusLine}</small>
                  </span>
                </label>
              )
            })}
          </div>
          {role.id === 'background' && (
            <p className="setting-note">{backgroundNote(draft.agent)}</p>
          )}
        </fieldset>

        {isConcreteAgent && route.agent.signins.length > 1 && (
          <fieldset className="ar-field" disabled={saving}>
            <legend>Sign-in</legend>
            <div className="helper-options">
              {route.agent.signins.map(signin => {
                const chip = signinChip(signin)
                const unavailable = !usableSignin(signin)
                const roleBlock = roleSigninDisabledReason(role.id, route.agent.id, signin.id, rolesState)
                const checked = route.signin.id === signin.id
                return (
                  <label key={signin.id} className="ar-option">
                    <input
                      type="radio"
                      name={`${sheetId}-signin`}
                      value={signin.id}
                      checked={checked}
                      disabled={(unavailable || !!roleBlock) && !checked}
                      onChange={() => pickSignin(signin.id)}
                    />
                    <span className="ar-mark" aria-hidden="true" />
                    <span className="ar-option-text">
                      <strong>
                        {signin.name}
                        <span className={`ar-chip ${roleBlock ? 'off' : chip.tone}`}>{roleBlock ? 'unavailable for this role' : chip.short}</span>
                      </strong>
                      <small>
                        {roleBlock ?? `${chip.text}${signin.hint ? ` · ${signin.hint}` : ''}`}
                      </small>
                    </span>
                  </label>
                )
              })}
            </div>
            {onOpenUsage && route.agent.signins.some(signin => !usableSignin(signin)) && (
              <p className="setting-note">
                Need another sign-in?{' '}
                <button
                  type="button"
                  className="ar-link"
                  onClick={() => {
                    onClose()
                    onOpenUsage()
                  }}
                >
                  Set up in Plan usage
                </button>.
              </p>
            )}
          </fieldset>
        )}

        {isConcreteAgent && activeSignin && (
          <fieldset className="ar-field" disabled={saving}>
            <legend>Model</legend>
            {activeSignin.loading && activeModels.length === 0 ? (
              <div className="ar-state-row" role="status">
                <Spinner size={16} />
                <span>Loading models from {route.agent.name}…</span>
              </div>
            ) : activeSignin.error && activeModels.length === 0 ? (
              <div className="ar-state-row error" role="alert">
                <span>Could not load models: {activeSignin.error}</span>
                <button type="button" className="secondary" disabled={rechecking} onClick={() => void onRecheck()}>
                  {rechecking ? 'Trying…' : 'Try again'}
                </button>
              </div>
            ) : !usableSignin(activeSignin) ? (
              <div className="ar-state-row">
                <span>Sign in first in Plan usage to see available models.</span>
              </div>
            ) : (
              <>
                {(showAutoModel || showLatestModel) && (
                  <div className="helper-options">
                    {showAutoModel && (
                      <label className="ar-option">
                        <input
                          type="radio"
                          name={`${sheetId}-model`}
                          value="auto"
                          checked={draft.model === 'auto'}
                          onChange={() => pickModel('auto')}
                        />
                        <span className="ar-mark" aria-hidden="true" />
                        <span className="ar-option-text">
                          <strong>
                            {role.levels && draft.agent === 'codex' ? 'Auto: your agent chooses' : autoModel ? `Auto: ${autoModel.name}` : 'Auto'}
                            {!showLatestModel && <span className="ar-badge strong">Recommended</span>}
                          </strong>
                          <small>
                            {role.levels && draft.agent === 'antigravity' ? 'Antigravity’s default model.' : role.autoModelNote ?? 'Uses the default model for this sign-in.'}
                            {activeSignin.paid && role.review && autoModel && reviewCostFor(route.agent.id, autoModel.id)
                              ? ` About ${reviewCostFor(route.agent.id, autoModel.id)} a review.`
                              : ''}
                          </small>
                        </span>
                      </label>
                    )}
                    {showLatestModel && providerCatalog?.latest && (
                      <label className="ar-option">
                        <input
                          type="radio"
                          name={`${sheetId}-model`}
                          value="latest"
                          checked={draft.model === 'latest'}
                          onChange={() => pickModel('latest')}
                        />
                        <span className="ar-mark" aria-hidden="true" />
                        <span className="ar-option-text">
                          <strong>
                            Latest: {providerCatalog.latest.name}
                            <span className="ar-badge strong">Recommended</span>
                            <span className="ar-badge">Strongest</span>
                          </strong>
                          <small>Moves to each new {PROVIDER_NAME[route.agent.id] ?? route.agent.name} model.</small>
                        </span>
                      </label>
                    )}
                  </div>
                )}

                {activeModels.length > 0 && (
                  <>
                    {(showAutoModel || showLatestModel) && <p className="helper-subhead">Or keep one version</p>}
                    <div className="helper-options">
                      {activeModels.map(item => {
                        const checked = draft.model === item.id
                        const disabled = (item.access === 'no-access' || item.access === 'checking') && !checked
                        const cost = activeSignin.paid && role.review ? reviewCostFor(route.agent.id, item.id) : null
                        return (
                          <label key={item.id} className="ar-option">
                            <input
                              type="radio"
                              name={`${sheetId}-model`}
                              value={item.id}
                              checked={checked}
                              disabled={disabled}
                              onChange={() => pickModel(item.id)}
                            />
                            <span className="ar-mark" aria-hidden="true" />
                            <span className="ar-option-text">
                              <strong>
                                {item.name}
                                {cost && <span className="ar-badge">{cost}</span>}
                              </strong>
                              <small>{modelDetail(route.agent.id, activeSignin, item, role)}</small>
                            </span>
                          </label>
                        )
                      })}
                      {unknownModel && (
                        <label className="ar-option">
                          <input type="radio" name={`${sheetId}-model`} value={draft.model} checked onChange={() => {}} />
                          <span className="ar-mark" aria-hidden="true" />
                          <span className="ar-option-text">
                            <strong>{draft.model}</strong>
                            <small>Saved earlier. Not in the current list.</small>
                          </span>
                        </label>
                      )}
                    </div>
                  </>
                )}
              </>
            )}
          </fieldset>
        )}

        {isConcreteAgent && efforts.length > 0 && (
          <fieldset className="ar-field" disabled={saving}>
            <legend>Effort</legend>
            <div className="segmented effort-levels">
              {['auto', ...efforts].map(effort => (
                <label key={effort}>
                  <input
                    type="radio"
                    name={`${sheetId}-effort`}
                    value={effort}
                    checked={draft.effort === effort}
                    onChange={() => { setError(''); setDraft(prev => ({ ...prev, effort })) }}
                  />
                  <span>{effortLabel(effort)}</span>
                </label>
              ))}
            </div>
            <p className="setting-note">
              Higher effort answers better and takes longer. Auto uses Tether’s default for this role.
            </p>
          </fieldset>
        )}

        {role.levels && draft.agent === 'antigravity' && (
          <p className="setting-note">Antigravity works in its own helper tab, so you can watch it.</p>
        )}

        {role.levels && draft.agent === 'codex' && (
          <fieldset className="ar-field" disabled={saving}>
            <legend>Speed and runs</legend>
            <label className="switch-row">
              <span>
                <strong>Fast mode</strong>
                <small>{draft.fast ? 'Faster Codex runs. They use more of your Codex limit.' : 'Codex runs at normal speed.'}</small>
              </span>
              <input
                type="checkbox"
                role="switch"
                checked={!!draft.fast}
                disabled={!codexFastSupported}
                onChange={event => { setError(''); setDraft(prev => ({ ...prev, fast: event.target.checked })) }}
              />
            </label>
            {codexLevel?.runs && (
              <p className="ar-runs-note" role="status">
                <strong>Runs:</strong> {codexLevel.runs.running} running now · {codexLevel.runs.today} today
                {codexLevel.runs.panes.length > 0 && ` · ${codexLevel.runs.panes.map(item => `${item.label}: ${item.running}`).join(', ')}`}
              </p>
            )}
          </fieldset>
        )}

        {isConcreteAgent && activeSignin?.paid && !activeSigninRoleBlock && (
          <div className="ar-paid-box">
            <strong>Paid sign-in: {activeSignin.name}</strong>
            <p>
              {role.review && reviewCost
                ? `Each review costs about ${reviewCost} on ${activeModel?.name ?? 'this model'}. `
                : 'This sign-in bills per token. '}
              Paid launches stay off until you turn them on for this role (passkey check required).
            </p>
            <label className="switch-row">
              <span>
                <strong>Allow paid launches for this role</strong>
                <small>{draft.paid ? 'Paid launches are allowed within the daily limit.' : 'Off. Tether will refuse paid launches for this role.'}</small>
              </span>
              <input
                type="checkbox"
                role="switch"
                checked={draft.paid}
                disabled={saving}
                onChange={event => { setError(''); setDraft(prev => ({ ...prev, paid: event.target.checked })) }}
              />
            </label>
            <div className="ar-paid-meta">
              <span>{spendLimitSummary(paidSpend)}</span>
              <button
                type="button"
                className="ar-link"
                onClick={() => {
                  onClose()
                  onOpenSpend()
                }}
              >
                Change daily limit in Spend limits
              </button>
            </div>
          </div>
        )}
      </div>

      <div className="ar-sheet-foot">
        <button type="button" className="secondary" disabled={saving} onClick={onClose}>Cancel</button>
        <button type="button" className="primary" disabled={!canSave} onClick={() => void submit()}>
          {saving ? 'Saving…' : 'Save'}
        </button>
      </div>
    </dialog>
  )
}

function AgentSheet({
  agent,
  claudeAdvisor,
  rechecking,
  onRecheck,
  onOpenUsage,
  onSaveClaudeAdvisor,
  onClose,
}: {
  agent: CatalogAgent
  claudeAdvisor?: ClaudeAdvisorState
  rechecking: boolean
  onRecheck: () => Promise<void>
  onOpenUsage?: () => void
  onSaveClaudeAdvisor: (model: AdvisorModel) => Promise<void>
  onClose: () => void
}) {
  const modal = useModal(true, onClose)
  const [pendingAdvisor, setPendingAdvisor] = useState<AdvisorModel | null>(null)
  const [advisorError, setAdvisorError] = useState('')

  const advisorValue = pendingAdvisor ?? claudeAdvisor?.global ?? 'off'
  const currentAdvisorInfo = claudeAdvisor?.models.find(item => item.model === advisorValue)
  const advisorProblems = claudeAdvisor?.problems[advisorValue] ?? []

  async function pickClaudeAdvisor(model: AdvisorModel) {
    setPendingAdvisor(model)
    setAdvisorError('')
    try {
      await onSaveClaudeAdvisor(model)
    } catch (failure) {
      setAdvisorError(errorText(failure))
    } finally {
      setPendingAdvisor(null)
    }
  }

  return (
    <dialog {...modal} className="sheet helper-sheet agent-sheet" aria-labelledby={`agent-sheet-${agent.id}-title`}>
      <div className="ar-sheet-head">
        <div>
          <h2 id={`agent-sheet-${agent.id}-title`}>{agent.name}</h2>
          <p>{agent.installed ? 'Sign-ins and models found on this server.' : 'Not installed on this server.'}</p>
        </div>
        <button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button>
      </div>

      <div className="ar-sheet-body">
        <ul className="ar-agent-signins" aria-label={`${agent.name} sign-ins`}>
          {agent.signins.map(signin => {
            const chip = signinChip(signin)
            return (
              <li key={signin.id}>
                <div className="ar-row-title">
                  <strong>{signin.name}</strong>
                  <span className={`ar-chip ${chip.tone}`}>{chip.text}</span>
                </div>
                {signin.hint && <p className="setting-note">{signin.hint}</p>}
                {!usableSignin(signin) && onOpenUsage && (
                  <p className="setting-note">
                    <button
                      type="button"
                      className="ar-link"
                      onClick={() => {
                        onClose()
                        onOpenUsage()
                      }}
                    >
                      Set up in Plan usage
                    </button>
                  </p>
                )}
                {signin.loading && signin.models.length === 0 ? (
                  <div className="ar-state-row" role="status">
                    <Spinner size={16} />
                    <span>Loading models…</span>
                  </div>
                ) : signin.error && signin.models.length === 0 ? (
                  <div className="ar-state-row error" role="alert">
                    <span>Could not load models: {signin.error}</span>
                    <button type="button" className="secondary" disabled={rechecking} onClick={() => void onRecheck()}>
                      {rechecking ? 'Trying…' : 'Try again'}
                    </button>
                  </div>
                ) : signin.models.length > 0 ? (
                  <p className="ar-agent-models">
                    Models: {signin.models.map(item => item.access === 'no-access' ? `${item.name} (no access)` : item.name).join(', ')}
                  </p>
                ) : null}
              </li>
            )
          })}
        </ul>

        {agent.id === 'claude' && claudeAdvisor && (
          <section className="settings-group" aria-labelledby="settings-claude-advisor">
            <h3 id="settings-claude-advisor">Claude’s built-in advisor</h3>
            {advisorError && <p className="error" role="alert">{advisorError}</p>}
            <fieldset className="choice" disabled={pendingAdvisor !== null}>
              <legend>Advisor</legend>
              <div className="segmented">
                {claudeAdvisor.models.map(item => (
                  <label key={item.model}>
                    <input
                      type="radio"
                      name="claude-advisor-global"
                      value={item.model}
                      checked={advisorValue === item.model}
                      aria-describedby="claude-advisor-global-note"
                      onChange={() => void pickClaudeAdvisor(item.model)}
                    />
                    <span>{item.name}</span>
                  </label>
                ))}
              </div>
              {currentAdvisorInfo && (
                <p id="claude-advisor-global-note" className="setting-note">{currentAdvisorInfo.summary}</p>
              )}
              {advisorProblems.length > 0 && (
                <div className="provider-warning" role="status">
                  <strong>The advisor will not attach in new tabs:</strong>
                  <ul className="advisor-problems">
                    {advisorProblems.map(item => <li key={item.code}>{item.text}</li>)}
                  </ul>
                </div>
              )}
            </fieldset>
            <p className="setting-note">
              A stronger model that Claude consults before big steps. Applies to new Claude tabs; open tabs keep their advisor. A project can use its own choice.
              {claudeAdvisor.user_setting ? ` Your Claude Code settings already set advisorModel to “${claudeAdvisor.user_setting}”. With Off, Tether adds nothing, so tabs keep that advisor.` : ''}
            </p>
          </section>
        )}
      </div>

      <div className="ar-sheet-foot">
        <button type="button" className="secondary" disabled={rechecking} onClick={() => void onRecheck()}>
          {rechecking ? 'Checking…' : 'Check access again'}
        </button>
        <button type="button" className="primary" onClick={onClose}>Done</button>
      </div>
    </dialog>
  )
}
