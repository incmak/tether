// Permission prompt approval rules panel (Grill Q6). Hidden (B1709, Mak 2026-12-25): no screen mounts it,
// because no rule can match a live prompt and Tether must not start to answer prompts by itself.
// Contract (server/approval_rules.py):
//   GET  approval-rules -> { enabled: boolean, rules: ApprovalRule[], reserved_note?: string }
//   POST approval-rules ->
//     { action: 'toggle_global', enabled: boolean }       (enabling uses passkey via withApproval)
//     { action: 'add', project, tool, pattern, choice }   (uses passkey via withApproval; project '*' = all)
//     { action: 'toggle', id, enabled: boolean }          (enabling uses passkey via withApproval)
//     { action: 'delete', id }

import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import type { CSSProperties } from 'react'
import { KeyRound, Plus, RotateCw, Trash2, X } from 'lucide-react'
import { ApiError, errorText, noResponse } from './api'
import type { Api } from './api'
import { withApproval } from './approval'
import type { ApprovalAction } from './approval'

const RULE_TOOLS = ['Bash', 'exec_command', 'shell', 'run_command', 'Edit', 'Write', 'Read', 'WebFetch', 'MCP'] as const
export type RuleTool = (typeof RULE_TOOLS)[number]

const PATTERN_PLACEHOLDERS: Record<RuleTool, string> = {
  Bash: 'e.g. pnpm exec tsc --noEmit',
  exec_command: 'e.g. python3 -m unittest -q',
  shell: 'e.g. git status',
  run_command: 'e.g. pytest tests/',
  Edit: 'e.g. ui/src/*.tsx',
  Write: 'e.g. docs/*.md',
  Read: 'e.g. server/*.py',
  WebFetch: 'e.g. https://docs.python.org/*',
  MCP: 'e.g. browser_snapshot',
}

const APPROVAL_RULE_ACTION: ApprovalAction = 'approval-rule'

export interface ApprovalRule {
  id: string
  project: string
  tool: string
  pattern: string
  choice: string
  enabled: boolean
  hits: number
  created_at?: number
  last_hit_at?: number | null
}

export interface ApprovalRulesState {
  enabled: boolean
  rules: ApprovalRule[]
}

export interface FactoryRulesPanelProps {
  api: Api
  projects: { id: string; name: string }[]
  onToast: (msg: string) => void
}

const SECTION_STYLE: CSSProperties = {
  minWidth: 0,
}

const HEADER_ROW_STYLE: CSSProperties = {
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem',
  flexWrap: 'wrap',
  minWidth: 0,
}

const SWITCH_ROW_STYLE: CSSProperties = {
  flexWrap: 'wrap',
  minWidth: 0,
}

const STATUS_ROW_STYLE: CSSProperties = {
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem',
  flexWrap: 'wrap',
  minWidth: 0,
}

const FORM_STYLE: CSSProperties = {
  minWidth: 0,
}

const FIELD_GRID_STYLE: CSSProperties = {
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 10rem), 1fr))',
  gap: '0.6rem',
  minWidth: 0,
}

const LABEL_STYLE: CSSProperties = {
  display: 'grid',
  gap: '0.28rem',
  minWidth: 0,
  fontSize: '0.78rem',
  fontWeight: 600,
  color: 'var(--ff-ink2)',
}

const FIELD_STYLE: CSSProperties = {
  width: '100%',
  minWidth: 0,
  maxWidth: '100%',
  minHeight: '2.2rem',
  padding: '0.35rem 0.6rem',
  borderRadius: '8px',
  border: '1px solid var(--ff-ctrl)',
  backgroundColor: 'var(--ff-surface)',
  color: 'var(--ff-ink)',
  fontFamily: 'var(--ff-body)',
  fontSize: '0.9rem',
  lineHeight: 1.35,
}

const MONO_FIELD_STYLE: CSSProperties = {
  ...FIELD_STYLE,
  fontFamily: 'var(--ff-mono)',
  fontSize: '0.84rem',
}

const OPTION_STYLE: CSSProperties = {
  backgroundColor: 'var(--ff-surface)',
  color: 'var(--ff-ink)',
}

const FORM_HINT_STYLE: CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: '0.35rem',
  fontSize: '0.8rem',
}

const FORM_ACTS_STYLE: CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: '0.4rem',
  flexWrap: 'wrap',
}

const RULE_MAIN_STYLE: CSSProperties = {
  display: 'grid',
  gap: '0.35rem',
}

const RULE_META_STYLE: CSSProperties = {
  display: 'flex',
  alignItems: 'center',
  gap: '0.35rem',
  flexWrap: 'wrap',
  minWidth: 0,
}

const CHIP_CLIP_STYLE: CSSProperties = {
  maxWidth: '100%',
  minWidth: 0,
}

const CHIP_TEXT_STYLE: CSSProperties = {
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  minWidth: 0,
}

const LIST_STYLE: CSSProperties = {
  minWidth: 0,
}

const ROW_STYLE: CSSProperties = {
  minWidth: 0,
}

const PATTERN_CODE_STYLE: CSSProperties = {
  display: 'inline-block',
  maxWidth: '100%',
  padding: '0.16rem 0.45rem',
  borderRadius: '6px',
  border: '1px solid var(--ff-border)',
  background: 'var(--ff-raised)',
  color: 'var(--ff-ink)',
  fontSize: '0.8rem',
  lineHeight: 1.4,
  overflowWrap: 'anywhere',
  wordBreak: 'break-word',
}

const RULE_CONTROLS_STYLE: CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: '0.45rem',
  flexWrap: 'wrap',
  marginLeft: 'auto',
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function isRulesStatePayload(raw: unknown): raw is Record<string, unknown> {
  return isRecord(raw) && Array.isArray(raw.rules)
}

function normalizeRule(raw: unknown, index: number): ApprovalRule | null {
  if (!isRecord(raw)) return null
  const pattern = typeof raw.pattern === 'string' ? raw.pattern : ''
  const id = typeof raw.id === 'string' && raw.id ? raw.id : `rule-${index}`
  const hitsRaw = typeof raw.hits === 'number'
    ? raw.hits
    : (typeof raw.hit_count === 'number' ? raw.hit_count : 0)
  return {
    id,
    project: typeof raw.project === 'string' && raw.project ? raw.project : '*',
    tool: typeof raw.tool === 'string' && raw.tool ? raw.tool : 'Bash',
    pattern,
    choice: typeof raw.choice === 'string' && raw.choice ? raw.choice : 'Yes',
    enabled: Boolean(raw.enabled),
    hits: Number.isFinite(hitsRaw) && hitsRaw >= 0 ? Math.floor(hitsRaw) : 0,
    created_at: typeof raw.created_at === 'number' ? raw.created_at : undefined,
    last_hit_at: typeof raw.last_hit_at === 'number' || raw.last_hit_at === null ? raw.last_hit_at : undefined,
  }
}

function normalizeRulesState(raw: unknown): ApprovalRulesState {
  if (!isRecord(raw)) return { enabled: false, rules: [] }
  const rules = Array.isArray(raw.rules)
    ? raw.rules.map((item, i) => normalizeRule(item, i)).filter((item): item is ApprovalRule => item !== null)
    : []
  return {
    enabled: Boolean(raw.enabled),
    rules,
  }
}

function unavailableMessage(err: ApiError): string {
  if (err.status === 404) {
    return 'Permission prompt rules are not enabled on this server yet.'
  }
  const msg = err.message.trim()
  if (msg && !/^Request failed \(\d+\)/.test(msg)) return msg
  return 'Permission prompt rules are not available in this session.'
}

export function FactoryRulesPanel({ api, projects, onToast }: FactoryRulesPanelProps) {
  const idBase = useId()
  const headingId = `${idBase}-heading`
  const formId = `${idBase}-add-form`
  const projectFieldId = `${idBase}-project`
  const toolFieldId = `${idBase}-tool`
  const patternFieldId = `${idBase}-pattern`
  const choiceFieldId = `${idBase}-choice`

  const [state, setState] = useState<ApprovalRulesState | null>(null)
  const [unavailableNote, setUnavailableNote] = useState('')
  const [loadError, setLoadError] = useState('')
  const [actionError, setActionError] = useState('')
  const [formError, setFormError] = useState('')
  const [busyKey, setBusyKey] = useState('')
  const [addOpen, setAddOpen] = useState(false)
  const mountedRef = useRef(true)
  const ctrlRef = useRef<AbortController | null>(null)
  const busyRef = useRef('')

  // Add-rule form state
  const [selectedProject, setSelectedProject] = useState('')
  const [tool, setTool] = useState<RuleTool>('Bash')
  const [pattern, setPattern] = useState('')
  const [choice, setChoice] = useState('Yes')

  const projectOptions = useMemo(() => {
    const seen = new Set<string>()
    const specific: { id: string; name: string }[] = []
    let allName = 'All projects'
    for (const p of projects) {
      if (!p.id) continue
      if (p.id === 'all' || p.id === '*') {
        if (p.name) allName = p.name
        continue
      }
      if (seen.has(p.id)) continue
      seen.add(p.id)
      specific.push({ id: p.id, name: p.name || p.id })
    }
    return [...specific, { id: '*', name: allName }]
  }, [projects])

  const effectiveProject = projectOptions.some(p => p.id === selectedProject)
    ? selectedProject
    : (projectOptions[0]?.id ?? '*')

  const projectLabel = useCallback((projectId: string) => {
    if (!projectId || projectId === '*' || projectId === 'all') return 'All projects'
    const exact = projectOptions.find(p => p.id === projectId)
    if (exact) return exact.name
    const lowered = projectId.toLowerCase()
    const match = projectOptions.find(p => p.id.toLowerCase() === lowered || p.name.toLowerCase() === lowered)
    return match ? match.name : projectId
  }, [projectOptions])

  const load = useCallback((signal?: AbortSignal) => {
    return api<unknown>('approval-rules', undefined, signal).then(
      raw => {
        if (signal?.aborted || !mountedRef.current) return
        setState(normalizeRulesState(raw))
        setUnavailableNote('')
        setLoadError('')
      },
      err => {
        if (signal?.aborted || !mountedRef.current || (err instanceof Error && err.name === 'AbortError')) return
        if (err instanceof ApiError && (err.status === 403 || err.status === 404)) {
          setUnavailableNote(unavailableMessage(err))
          setLoadError('')
        } else if (noResponse(err)) {
          setUnavailableNote(`${errorText(err)} Permission prompt rules are not available now.`)
          setLoadError('')
        } else {
          setLoadError(errorText(err))
          setUnavailableNote('')
        }
      },
    )
  }, [api])

  const startLoad = useCallback(() => {
    ctrlRef.current?.abort()
    const ctrl = new AbortController()
    ctrlRef.current = ctrl
    return load(ctrl.signal)
  }, [load])

  useEffect(() => {
    mountedRef.current = true
    void startLoad()
    return () => {
      mountedRef.current = false
      ctrlRef.current?.abort()
      ctrlRef.current = null
    }
  }, [startLoad])

  const beginBusy = (key: string) => {
    if (busyRef.current) return false
    busyRef.current = key
    setBusyKey(key)
    return true
  }

  const endBusy = () => {
    busyRef.current = ''
    if (mountedRef.current) setBusyKey('')
  }

  const applyResponseOrReload = async (raw: unknown) => {
    if (!mountedRef.current) return
    if (isRulesStatePayload(raw)) {
      setState(normalizeRulesState(raw))
      setUnavailableNote('')
      setLoadError('')
    } else {
      await startLoad()
    }
  }

  const handleRetry = async () => {
    if (!beginBusy('load')) return
    try {
      await startLoad()
    } finally {
      endBusy()
    }
  }

  const handleToggleMaster = async () => {
    if (!state || !beginBusy('master')) return
    const nextEnabled = !state.enabled
    setActionError('')
    try {
      const raw = nextEnabled
        ? await withApproval<unknown>(api, 'approval-rules', APPROVAL_RULE_ACTION, { action: 'toggle_global', enabled: true })
        : await api<unknown>('approval-rules', { action: 'toggle_global', enabled: false })
      if (!mountedRef.current) return
      await applyResponseOrReload(raw)
      if (!mountedRef.current) return
      onToast(nextEnabled ? 'Permission prompt rules turned on.' : 'Permission prompt rules turned off.')
    } catch (err) {
      if (mountedRef.current) setActionError(errorText(err))
    } finally {
      endBusy()
    }
  }

  const handleToggleRule = async (rule: ApprovalRule) => {
    if (!state || !beginBusy(`toggle:${rule.id}`)) return
    const nextEnabled = !rule.enabled
    setActionError('')
    try {
      const raw = nextEnabled
        ? await withApproval<unknown>(api, 'approval-rules', APPROVAL_RULE_ACTION, { action: 'toggle', id: rule.id, enabled: true })
        : await api<unknown>('approval-rules', { action: 'toggle', id: rule.id, enabled: false })
      if (!mountedRef.current) return
      await applyResponseOrReload(raw)
      if (!mountedRef.current) return
      onToast(nextEnabled ? `Enabled ${rule.tool} rule.` : `Disabled ${rule.tool} rule.`)
    } catch (err) {
      if (mountedRef.current) setActionError(errorText(err))
    } finally {
      endBusy()
    }
  }

  const handleDeleteRule = async (rule: ApprovalRule) => {
    if (!state || !beginBusy(`delete:${rule.id}`)) return
    setActionError('')
    try {
      const raw = await api<unknown>('approval-rules', { action: 'delete', id: rule.id })
      if (!mountedRef.current) return
      await applyResponseOrReload(raw)
      if (!mountedRef.current) return
      onToast(`Deleted ${rule.tool} rule.`)
    } catch (err) {
      if (mountedRef.current) setActionError(errorText(err))
    } finally {
      endBusy()
    }
  }

  const handleAddRule = async () => {
    if (!state || busyRef.current) return
    const cleanPattern = pattern.trim()
    const cleanChoice = choice.trim()
    if (!cleanPattern) {
      setFormError('Enter an exact command or target pattern.')
      return
    }
    if (!cleanChoice) {
      setFormError('Enter the choice Tether should send.')
      return
    }
    if (!beginBusy('add')) return
    setFormError('')
    setActionError('')
    try {
      const raw = await withApproval<unknown>(api, 'approval-rules', APPROVAL_RULE_ACTION, {
        action: 'add',
        project: effectiveProject,
        tool,
        pattern: cleanPattern,
        choice: cleanChoice,
      })
      if (!mountedRef.current) return
      await applyResponseOrReload(raw)
      if (!mountedRef.current) return
      setPattern('')
      setChoice('Yes')
      setAddOpen(false)
      onToast(`Added ${tool} rule for ${projectLabel(effectiveProject)}.`)
    } catch (err) {
      if (mountedRef.current) setFormError(errorText(err))
    } finally {
      endBusy()
    }
  }

  const masterEnabled = state?.enabled ?? false
  const rules = state?.rules ?? []
  const statusUnavailable = state === null && Boolean(unavailableNote || loadError)
  const loading = !state && !unavailableNote && !loadError

  return <section className="ff-handled-sec" style={SECTION_STYLE} aria-labelledby={headingId}>
    <div style={HEADER_ROW_STYLE}>
      <h4 id={headingId}>
        {state ? `Permission prompt rules (${rules.length})` : statusUnavailable ? 'Permission prompt rules' : 'Permission prompt rules (…)'}
      </h4>
      {state && <button
        type="button"
        className={addOpen ? 'ff-btn quiet sm' : 'ff-btn sm'}
        aria-expanded={addOpen}
        aria-controls={formId}
        disabled={Boolean(busyKey)}
        onClick={() => { setAddOpen(open => !open); setFormError('') }}
      >
        {addOpen
          ? <><X size={13} aria-hidden="true" /><span>Cancel</span></>
          : <><Plus size={13} aria-hidden="true" /><span>Add rule</span></>}
      </button>}
    </div>

    <div className="ff-sw-row" style={SWITCH_ROW_STYLE}>
      <button
        type="button"
        role="switch"
        className="ff-switch"
        aria-checked={masterEnabled}
        aria-busy={busyKey === 'master' || undefined}
        aria-label="Permission prompt rules"
        disabled={!state || Boolean(busyKey)}
        onClick={() => void handleToggleMaster()}
      />
      <span>
        {statusUnavailable ? (
          'Status unavailable (server could not be reached)'
        ) : (
          <>
            Permission prompt rules are <b>{masterEnabled ? 'on' : 'off'}</b>
            {busyKey === 'master' ? (masterEnabled ? ' · turning off…' : ' · waiting for approval…') : ''}
          </>
        )}
      </span>
    </div>

    <p className="ff-muted">
      Off by default. Adding or enabling a rule requires a passkey and never covers destructive, force-push, billing, release, or external-message actions reserved by AGENTS.md.
    </p>

    {loading && <p className="ff-muted" role="status">Loading permission prompt rules…</p>}

    {unavailableNote && <div style={STATUS_ROW_STYLE}>
      <p className="ff-muted" role="status" style={{ flex: '1 1 12rem', minWidth: 0 }}>{unavailableNote}</p>
      <button type="button" className="ff-btn quiet sm" disabled={Boolean(busyKey)} onClick={() => void handleRetry()}>
        <RotateCw size={13} aria-hidden="true" />{busyKey === 'load' ? 'Retrying…' : 'Retry'}
      </button>
    </div>}

    {loadError && <div className="ff-err-row" style={ROW_STYLE} role="alert">
      <span style={{ minWidth: 0, overflowWrap: 'anywhere' }}>{loadError}</span>
      <button type="button" className="ff-btn quiet sm" disabled={Boolean(busyKey)} onClick={() => void handleRetry()}>
        <RotateCw size={13} aria-hidden="true" />{busyKey === 'load' ? 'Retrying…' : 'Retry'}
      </button>
    </div>}

    {actionError && <p className="ff-err" role="alert">{actionError}</p>}

    {state && addOpen && <form
      id={formId}
      className="ff-panel ff-ans-form"
      style={FORM_STYLE}
      onSubmit={e => { e.preventDefault(); void handleAddRule() }}
    >
      <div style={FIELD_GRID_STYLE}>
        <label htmlFor={projectFieldId} style={LABEL_STYLE}>
          <span>Project</span>
          <select
            id={projectFieldId}
            style={FIELD_STYLE}
            value={effectiveProject}
            disabled={Boolean(busyKey)}
            onChange={e => { setSelectedProject(e.target.value); setFormError('') }}
          >
            {projectOptions.map(p => <option key={p.id} value={p.id} style={OPTION_STYLE}>{p.name}</option>)}
          </select>
        </label>

        <label htmlFor={toolFieldId} style={LABEL_STYLE}>
          <span>Tool</span>
          <select
            id={toolFieldId}
            style={FIELD_STYLE}
            value={tool}
            disabled={Boolean(busyKey)}
            onChange={e => { setTool(e.target.value as RuleTool); setFormError('') }}
          >
            {RULE_TOOLS.map(item => <option key={item} value={item} style={OPTION_STYLE}>{item}</option>)}
          </select>
        </label>
      </div>

      <label htmlFor={patternFieldId} style={LABEL_STYLE}>
        <span>Exact pattern</span>
        <input
          id={patternFieldId}
          type="text"
          style={MONO_FIELD_STYLE}
          value={pattern}
          maxLength={200}
          placeholder={PATTERN_PLACEHOLDERS[tool]}
          autoComplete="off"
          spellCheck={false}
          disabled={Boolean(busyKey)}
          onChange={e => { setPattern(e.target.value); setFormError('') }}
        />
      </label>

      <label htmlFor={choiceFieldId} style={LABEL_STYLE}>
        <span>Choice</span>
        <input
          id={choiceFieldId}
          type="text"
          style={FIELD_STYLE}
          value={choice}
          maxLength={40}
          placeholder="Yes"
          autoComplete="off"
          disabled={Boolean(busyKey)}
          onChange={e => { setChoice(e.target.value); setFormError('') }}
        />
      </label>

      {formError && <p className="ff-err" role="alert">{formError}</p>}

      <div className="ff-ans-form-row">
        <span className="ff-muted" style={FORM_HINT_STYLE}>
          <KeyRound size={13} aria-hidden="true" />
          <span>Requires passkey approval</span>
        </span>
        <div style={FORM_ACTS_STYLE}>
          <button
            type="button"
            className="ff-btn quiet sm"
            disabled={Boolean(busyKey)}
            onClick={() => { setAddOpen(false); setFormError('') }}
          >
            Cancel
          </button>
          <button
            type="submit"
            className="ff-btn primary sm"
            disabled={Boolean(busyKey) || !pattern.trim() || !choice.trim()}
          >
            {busyKey === 'add' ? 'Approving…' : 'Add rule'}
          </button>
        </div>
      </div>
    </form>}

    {state && (rules.length ? <ul className="ff-log-list" style={LIST_STYLE}>
      {rules.map(rule => {
        const deleting = busyKey === `delete:${rule.id}`
        const toggling = busyKey === `toggle:${rule.id}`
        return <li key={rule.id} className="ff-log-row" style={ROW_STYLE}>
          <div className="ff-log-msg" style={RULE_MAIN_STYLE}>
            <div style={RULE_META_STYLE}>
              <span className="ff-chip proj" style={CHIP_CLIP_STYLE}><span style={CHIP_TEXT_STYLE}>{projectLabel(rule.project)}</span></span>
              <span className="ff-chip stage">{rule.tool}</span>
              <span className="ff-chip" style={CHIP_CLIP_STYLE}><span style={CHIP_TEXT_STYLE}>Choice: {rule.choice}</span></span>
              <span className="ff-mono ff-log-t">{rule.hits} {rule.hits === 1 ? 'hit' : 'hits'}</span>
            </div>
            <div style={{ minWidth: 0 }}>
              <code className="ff-mono" style={PATTERN_CODE_STYLE}>{rule.pattern}</code>
            </div>
          </div>
          <div style={RULE_CONTROLS_STYLE}>
            <button
              type="button"
              role="switch"
              className="ff-switch"
              aria-checked={rule.enabled}
              aria-busy={toggling || undefined}
              aria-label={`${rule.tool} rule ${rule.pattern}`}
              disabled={Boolean(busyKey)}
              onClick={() => void handleToggleRule(rule)}
            />
            <button
              type="button"
              className="ff-btn quiet sm"
              disabled={Boolean(busyKey)}
              aria-label={`Delete ${rule.tool} rule ${rule.pattern}`}
              onClick={() => void handleDeleteRule(rule)}
            >
              <Trash2 size={13} aria-hidden="true" />
              <span>{deleting ? 'Deleting…' : 'Delete'}</span>
            </button>
          </div>
        </li>
      })}
    </ul> : <p className="ff-muted">No permission prompt rules yet.</p>)}
  </section>
}
