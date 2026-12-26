// Situational Context Packs and exact-match human-confirmed batching for triage (B1709).
// Pure helpers so the batch safety rules can be verified without a browser (ui/test_triage_context.cjs).

import type { Api, Approval, Choice, Pane, PaneCollision } from './api'
import type { Waiting } from './attention'
import { inboxItems } from './needs'
import type { Session } from './Sidebar'

export interface TriageContextItem {
  pane?: string
  thread?: string | null
  hold_epoch?: string | null
  approval_id?: string | null
  mission: string
  slice: string
  role?: string
  worktree?: string
  repo?: string | null
  blast_radius: 'external' | 'worktree' | 'shared_checkout' | 'unknown'
  blast_label: string
  diff_stat: string
  batch_key: string | null
  batch_label: string
  batch_full_text?: string
  collision?: PaneCollision | null
}

export interface ContextPack {
  mission: string
  slice: string
  branch: string
  blastRadius: TriageContextItem['blast_radius']
  blastLabel: string
  diffStat: string
  collision: PaneCollision | null
}

export interface FrozenBatchTarget {
  paneId: string
  name: string
  worktree: string
  thread: string | null
  holdEpoch?: string
  approvalId: string
  yesChoice: Choice
  noChoice?: Choice
}

export interface BatchGroup {
  key: string
  label: string
  fullText: string
  repo: string
  targets: FrozenBatchTarget[]
}

const paneLabel = (pane: Pane) => pane.pane_name || pane.brief?.name || pane.agent_name || pane.label || pane.id

const BLAST_DEFAULT: Record<TriageContextItem['blast_radius'], string> = {
  external: 'External',
  worktree: 'Worktree',
  shared_checkout: 'Main checkout',
  unknown: 'Unknown scope',
}

/** Fetch situational context packs for visible waiting panes. Fails open returning {}. */
export async function fetchTriageContext(
  api: Api,
  paneIds: string[],
  signal?: AbortSignal,
): Promise<Record<string, TriageContextItem>> {
  const unique = [...new Set(paneIds.filter(Boolean))]
  if (!unique.length) return {}
  try {
    const query = encodeURIComponent(unique.join(','))
    const data = await api<{ items?: Record<string, TriageContextItem> } | Record<string, TriageContextItem>>(
      `triage-context?panes=${query}`,
      undefined,
      signal,
    )
    if (!data || typeof data !== 'object' || Array.isArray(data)) return {}
    if ('items' in data && data.items && typeof data.items === 'object' && !Array.isArray(data.items)) {
      return data.items as Record<string, TriageContextItem>
    }
    return data as Record<string, TriageContextItem>
  } catch {
    return {}
  }
}

/** Resolve the compact situational context pack for a pane, preferring server context and falling back cleanly. */
export function contextPackOf(
  pane: Pane,
  sessions: Session[],
  ctx?: TriageContextItem | null,
): ContextPack {
  const session = sessions.find(item => item.id === pane.tmux_session)
  const parentPane = pane.parent
    ? sessions.flatMap(s => s.panes).find(p => p.id === pane.parent)
    : undefined
  const groupObj = pane.group && session?.groups
    ? session.groups.find(g => g.id === pane.group)
    : undefined

  const fallbackMission = session?.name || pane.tmux_session || 'Session'
  const fallbackSlice = groupObj?.name || (parentPane ? paneLabel(parentPane) : '') || paneLabel(pane)
  const branch = ctx?.worktree || pane.worktree || ''
  const blastRadius: TriageContextItem['blast_radius'] = ctx?.blast_radius
    ?? (branch ? 'worktree' : pane.dir ? 'shared_checkout' : 'unknown')
  const blastLabel = ctx?.blast_label || BLAST_DEFAULT[blastRadius]
  const collision = ctx?.collision ?? pane.collision ?? null

  return {
    mission: ctx?.mission || fallbackMission,
    slice: ctx?.slice || fallbackSlice,
    branch,
    blastRadius,
    blastLabel,
    diffStat: ctx?.diff_stat || '',
    collision,
  }
}

/**
 * Group identical actionable approvals in the same repo for human-confirmed batching (B1709).
 * Strict safety rules:
 * - Only pane.state === 'Approval'
 * - approval.actionable === true, non-empty approval.id, and !approval.showWhole
 * - Non-empty ctx.batch_key
 * - Actionable `yes` option from inboxItems
 * - Only groups with >= 2 matching items
 * - Freezes exact per-pane target identities at group creation time
 */
export function batchGroups(
  items: Waiting[],
  contextMap: Record<string, TriageContextItem>,
): BatchGroup[] {
  const buckets = new Map<string, { label: string; fullText: string; repo: string; targets: FrozenBatchTarget[] }>()

  for (const item of items) {
    const pane = item.pane
    if (pane.state !== 'Approval') continue

    const approval = pane.approval as Approval | null
    if (!approval || approval.actionable !== true || !approval.id || approval.showWhole) continue

    const ctx = contextMap[pane.id]
    if (!ctx) continue
    if (typeof ctx.approval_id !== 'string' || !ctx.approval_id || ctx.approval_id !== approval.id) continue
    if (typeof ctx.thread !== 'string' || !ctx.thread || ctx.thread !== item.pane.thread) continue
    if (typeof ctx.hold_epoch !== 'string' || !ctx.hold_epoch || ctx.hold_epoch !== item.pane.holdEpoch) continue
    if (typeof ctx.batch_full_text !== 'string' || !ctx.batch_full_text.trim()) continue

    const key = ctx.batch_key?.trim()
    if (!key) continue

    const inbox = inboxItems([pane], {}, undefined)[0]
    if (!inbox?.yes) continue

    const target: FrozenBatchTarget = Object.freeze({
      paneId: pane.id,
      name: paneLabel(pane),
      worktree: ctx.worktree || pane.worktree || '',
      thread: pane.thread ?? null,
      holdEpoch: pane.holdEpoch,
      approvalId: approval.id,
      yesChoice: Object.freeze({ ...inbox.yes }),
      ...(inbox.no ? { noChoice: Object.freeze({ ...inbox.no }) } : {}),
    })

    const existing = buckets.get(key)
    if (existing) {
      existing.targets.push(target)
    } else {
      buckets.set(key, {
        label: ctx.batch_label || 'Identical approvals',
        fullText: ctx.batch_full_text,
        repo: ctx.repo || 'this repo',
        targets: [target],
      })
    }
  }

  const out: BatchGroup[] = []
  for (const [key, group] of buckets.entries()) {
    if (group.targets.length >= 2) {
      out.push({
        key,
        label: group.label,
        fullText: group.fullText,
        repo: group.repo,
        targets: group.targets,
      })
    }
  }
  return out
}
