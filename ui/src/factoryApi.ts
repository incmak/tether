// Typed API client for Factory server goals (`server/factory_goals.py`), deterministic command routing &
// execution (`server/command_router.py`), idempotent write receipts & history recording (`server/write_auth.py`),
// and passkey-gated approval rules (`server/approval_rules.py`).
// Every request passes a static literal route path directly to `api(...)` or `withApproval(...)`
// so `server/test_verify_server.py`'s route scanner classifies every endpoint without computed routes.

import type { Api } from './api'
import { withApproval } from './approval'

const BASE64URL = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'

function compact(obj: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  for (const [key, value] of Object.entries(obj)) {
    if (value !== undefined) out[key] = value
  }
  return out
}

// ==================== SERVER GOALS (`factory/goals`) ====================

export interface FactoryCustomBay {
  name: string
  project: string
}

export interface FactoryAiLabel {
  name: string
  summary: string
  source: string
  updated_at?: number
}

export interface BayLabelInput {
  id: string
  name: string
  project: string
  tasks: {
    id: string
    title: string
    stage: string
    blocked?: boolean
    asking?: boolean
    working?: boolean
  }[]
}

export interface FactoryGoalsState {
  version: number
  renames: Record<string, string>
  moves: Record<string, string>
  custom_bays: Record<string, FactoryCustomBay>
  ai_labels?: Record<string, FactoryAiLabel>
  updated_at?: number
}

export interface FactoryGoalUndo {
  action: 'rename' | 'reset_rename' | 'move' | 'remove_move' | 'create_bay' | 'delete_bay' | 'clear_ai_labels'
  bay_id?: string
  task_id?: string
  name?: string
  project?: string
}

export interface FactoryGoalsMutationResult {
  state: FactoryGoalsState
  bay_id?: string
  cleared_moves?: string[]
  ai_labels?: Record<string, FactoryAiLabel>
  source?: string
  undo: FactoryGoalUndo | null
}

export function fetchFactoryGoals(api: Api, signal?: AbortSignal): Promise<FactoryGoalsState> {
  return api<FactoryGoalsState>('factory/goals', undefined, signal)
}

export function renameFactoryBay(api: Api, bayId: string, name: string, version?: number): Promise<FactoryGoalsMutationResult> {
  return api<FactoryGoalsMutationResult>('factory/goals', compact({
    action: 'rename',
    bay_id: bayId,
    name,
    version,
  }))
}

export function resetFactoryBayRename(api: Api, bayId: string, version?: number): Promise<FactoryGoalsMutationResult> {
  return api<FactoryGoalsMutationResult>('factory/goals', compact({
    action: 'reset_rename',
    bay_id: bayId,
    version,
  }))
}

export function moveTaskToBay(api: Api, taskId: string, bayId: string, version?: number): Promise<FactoryGoalsMutationResult> {
  return api<FactoryGoalsMutationResult>('factory/goals', compact({
    action: 'move',
    task_id: taskId,
    bay_id: bayId,
    version,
  }))
}

export function removeTaskBayOverride(api: Api, taskId: string, version?: number): Promise<FactoryGoalsMutationResult> {
  return api<FactoryGoalsMutationResult>('factory/goals', compact({
    action: 'remove_move',
    task_id: taskId,
    version,
  }))
}

export function createFactoryBay(api: Api, name: string, project: string, version?: number): Promise<FactoryGoalsMutationResult> {
  return api<FactoryGoalsMutationResult>('factory/goals', compact({
    action: 'create_bay',
    name,
    project,
    version,
  }))
}

export function deleteFactoryBay(api: Api, bayId: string, version?: number): Promise<FactoryGoalsMutationResult> {
  return api<FactoryGoalsMutationResult>('factory/goals', compact({
    action: 'delete_bay',
    bay_id: bayId,
    version,
  }))
}

export function suggestFactoryBayLabels(
  api: Api,
  bays: BayLabelInput[],
  opts?: { agent?: string; version?: number },
): Promise<FactoryGoalsMutationResult> {
  return api<FactoryGoalsMutationResult>('factory/goals', {
    action: 'suggest_labels',
    bays,
    ...(opts?.agent ? { agent: opts.agent } : {}),
    ...(opts?.version !== undefined ? { version: opts.version } : {}),
  })
}

export function clearFactoryAiLabels(api: Api, version?: number): Promise<FactoryGoalsMutationResult> {
  return api<FactoryGoalsMutationResult>('factory/goals', {
    action: 'clear_ai_labels',
    ...(version !== undefined ? { version } : {}),
  })
}

// ==================== OPERATION IDS & COMMAND ROUTER (`command/*`) ====================

/** Generates a URL-safe unique operation ID (`[A-Za-z0-9_-]{24}`, 144 bits) for idempotent write receipts. */
export function makeOpId(): string {
  const bytes = new Uint8Array(18)
  if (typeof globalThis.crypto?.getRandomValues === 'function') {
    globalThis.crypto.getRandomValues(bytes)
  } else {
    const stamp = Date.now()
    for (let i = 0; i < bytes.length; i++) {
      bytes[i] = ((Math.floor(Math.random() * 256) ^ ((stamp >>> ((i % 4) * 8)) & 0xff)) + i * 31) & 0xff
    }
  }
  let out = ''
  for (let i = 0; i < bytes.length; i += 3) {
    const n = (bytes[i] << 16) | (bytes[i + 1] << 8) | bytes[i + 2]
    out += BASE64URL[(n >>> 18) & 63]
      + BASE64URL[(n >>> 12) & 63]
      + BASE64URL[(n >>> 6) & 63]
      + BASE64URL[n & 63]
  }
  return out
}

export type CommandChannel = 'typed' | 'dictation' | 'conversation'
export type CommandSource = 'browser speech' | 'backup recording' | 'friday'
export type RecordChannel = 'typed' | 'dictation'
export type RecordSource = 'browser speech' | 'backup recording'

export type RouteKind =
  | 'status'
  | 'navigate'
  | 'send'
  | 'queue_action'
  | 'start_preview'
  | 'bad_target'
  | 'ambiguous'

export interface RouteTarget {
  pane: string
  name: string
  thread: string | null
  ask_id: string | null
}

export interface RouteCommandOptions {
  focused_pane?: string | null
  project?: string | null
  signal?: AbortSignal
}

export interface RouteResult {
  kind: RouteKind | (string & {})
  write: boolean
  needs_confirm?: boolean
  guessed?: boolean
  arg?: string
  answer?: string
  refs?: string[]
  ref?: string | null
  action?: 'handled' | 'later'
  project?: string
  body?: string
  target?: RouteTarget
  candidates?: RouteTarget[]
  error?: string
  confirm_token?: string
  confirm_expires?: number
  confirm_binding?: Record<string, unknown>
  readback?: string
}

export interface ExpectedTargetIdentity {
  pane?: string | null
  thread?: string | null
  hold_epoch?: string | number | null
  ask_id?: string | null
  approval_id?: string | null
}

export interface ExecuteCommandBody {
  text: string
  focused_pane?: string | null
  project?: string | null
  op_id?: string
  confirm_token?: string
  expected?: ExpectedTargetIdentity
  target?: ExpectedTargetIdentity
  pane?: string | null
  thread?: string | null
  hold_epoch?: string | number | null
  ask_id?: string | null
  approval_id?: string | null
  channel?: CommandChannel
  source?: CommandSource
  device?: string
}

export interface ExecuteResult {
  ok: boolean
  kind?: RouteKind | (string & {})
  write?: boolean
  status?: 'sent' | 'queued' | 'answered' | 'refused' | 'cancelled' | (string & {})
  delivery?: 'unknown' | (string & {})
  evidence?: unknown
  op_id?: string
  history_id?: string
  replayed?: boolean
  stale?: boolean
  needs_confirm?: boolean
  error?: string
  answer?: string
  arg?: string
  refs?: string[]
  ref?: string | null
  action?: 'handled' | 'later'
  project?: string
  body?: string
  target?: RouteTarget
  candidates?: RouteTarget[]
  result?: unknown
  started?: {
    pane?: string
    name?: string
    agent?: string
    place?: {
      sessionName?: string
      groupName?: string
    }
  }
}

export interface CommandHistoryRoute {
  kind?: string
  task?: string
  target?: string
  pane?: string
  conversation?: string
  ask?: string
}

export interface CommandHistoryOutcome {
  status: 'sent' | 'queued' | 'answered' | 'refused' | 'cancelled'
  reason?: string
}

export interface CommandRecordEntry {
  id?: string
  channel: RecordChannel
  source?: RecordSource
  text?: string
  answer?: string
  project?: string
  route?: CommandHistoryRoute
  result?: CommandHistoryOutcome
}

export interface RecordResult {
  ok: boolean
  id: string
}

export interface CommandReceipt {
  op_id: string
  result: Record<string, unknown>
  recorded_at: number
  expires: number
}

export interface ReceiptResult {
  found: boolean
  receipt: CommandReceipt | null
}

export interface CommandAutoEntry {
  id: string
  at: number
  task: string
  summary: string
  rule: string
  status: string
  undo?: unknown
}

export interface CommandAutoResponse {
  entries: CommandAutoEntry[]
  today_count: number
  today_start?: number
  zone?: string
}

export function routeServerCommand(
  api: Api,
  text: string,
  opts?: RouteCommandOptions,
  signal?: AbortSignal,
): Promise<RouteResult> {
  const { signal: optSignal, focused_pane, project } = opts ?? {}
  const effectiveSignal = signal && optSignal && signal !== optSignal
    ? AbortSignal.any([optSignal, signal])
    : (signal ?? optSignal)
  return api<RouteResult>('command/route', compact({
    text,
    focused_pane: focused_pane ?? undefined,
    project: project ?? undefined,
  }), effectiveSignal)
}

export function executeServerCommand(api: Api, body: ExecuteCommandBody, signal?: AbortSignal): Promise<ExecuteResult> {
  return api<ExecuteResult>('command/execute', compact({
    ...body,
    op_id: body.op_id || makeOpId(),
  }), signal)
}

export function recordCommandHistory(api: Api, entry: CommandRecordEntry, signal?: AbortSignal): Promise<RecordResult> {
  return api<RecordResult>('command/record', compact({
    ...entry,
    id: entry.id || makeOpId(),
  }), signal)
}

export function fetchCommandReceipt(api: Api, opId: string, signal?: AbortSignal): Promise<ReceiptResult> {
  return api<ReceiptResult>(`command/receipt?op=${encodeURIComponent(opId)}`, undefined, signal)
}

export function fetchCommandAuto(api: Api, signal?: AbortSignal): Promise<CommandAutoResponse> {
  return api<CommandAutoResponse>('command/auto', undefined, signal)
}

// ==================== APPROVAL RULES (`approval-rules`) ====================

export interface ApprovalRule {
  id: string
  project: string
  tool: string
  pattern: string
  choice: string
  enabled: boolean
  created_at: number
  hits: number
}

export interface ApprovalRuleInput {
  project: string
  tool: string
  pattern: string
  choice: string
  enabled?: boolean
}

export interface ApprovalRulesState {
  enabled: boolean
  rules: ApprovalRule[]
  reserved_note?: string
  rule?: ApprovalRule
  deleted?: string
}

export function fetchApprovalRules(api: Api, signal?: AbortSignal): Promise<ApprovalRulesState> {
  return api<ApprovalRulesState>('approval-rules', undefined, signal)
}

export function toggleApprovalRulesGlobal(api: Api, enabled: boolean): Promise<ApprovalRulesState> {
  return withApproval<ApprovalRulesState>(api, 'approval-rules', 'approval-rule', {
    action: 'toggle_global',
    enabled,
  })
}

export function addApprovalRule(api: Api, rule: ApprovalRuleInput): Promise<ApprovalRulesState> {
  return withApproval<ApprovalRulesState>(api, 'approval-rules', 'approval-rule', compact({
    action: 'add',
    project: rule.project,
    tool: rule.tool,
    pattern: rule.pattern,
    choice: rule.choice,
    enabled: rule.enabled,
  }))
}

export function toggleApprovalRule(api: Api, id: string, enabled: boolean): Promise<ApprovalRulesState> {
  return withApproval<ApprovalRulesState>(api, 'approval-rules', 'approval-rule', {
    action: 'toggle',
    id,
    enabled,
  })
}

export function deleteApprovalRule(api: Api, id: string): Promise<ApprovalRulesState> {
  return withApproval<ApprovalRulesState>(api, 'approval-rules', 'approval-rule', {
    action: 'delete',
    id,
  })
}
