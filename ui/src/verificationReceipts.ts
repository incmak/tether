// Verification receipts & cross-agent review summary helpers.
// Strictly separates Tether-checked facts from agent-reported claims.
// Pure helpers so merge, priority, and tone rules can be tested without a browser (ui/test_verification_receipts.cjs).

import type { Api, ReviewSummaryStatus, ReviewVerdict } from './api'

export type BadgeTone = 'ok' | 'warn' | 'danger' | 'info' | 'muted'
export type WorkingTreeState = 'clean' | 'dirty' | 'unknown'

export interface VerificationReviewer {
  reviewer_pane: string
  name: string
  agent: string
  verdict: ReviewVerdict
  label: string
  commit?: string | null
  head_commit?: string | null
  round?: number | null
  round_limit?: number | null
  at?: number | null
  preview?: string
  delivery_error?: string | null
  live?: boolean
}

export interface VerificationDeployMatch {
  deployed: boolean
  commit?: string | null
  line?: string | null
}

export interface VerificationTetherChecked {
  head_commit?: string | null
  working_tree: WorkingTreeState
  dirty_files: number
  reviews_gate: string
  reviews_label: string
  deploy_match: VerificationDeployMatch
  not_checked?: string | null
}

export interface VerificationStampItem {
  kind: string
  detail: string
}

export interface VerificationStamp {
  present: boolean
  positive: boolean
  raw?: string | null
  source?: 'commit' | 'reply' | string | null
  items: VerificationStampItem[]
}

export interface VerificationProofTool {
  name: string
  title: string
  at?: number | string | null
  error?: boolean
  done?: boolean
}

export interface VerificationAgentReported {
  verified_stamp: VerificationStamp
  proof_tools: VerificationProofTool[]
  not_checked?: string | null
}

export interface VerificationReceipt {
  reviews: VerificationReviewer[]
  tether_checked: VerificationTetherChecked
  agent_reported: VerificationAgentReported
}

const VERDICT_LABEL: Record<string, string> = {
  approved: 'Approved',
  approved_outdated: 'Outdated',
  reviewing: 'Reviewing',
  changes: 'Changes requested',
  stalled: 'Stalled',
  paused: 'Paused',
  held: 'Held',
  waiting: 'Waiting',
}

// Higher number wins when merging multiple worker panes or duplicate reviewer entries.
const GATE_PRIORITY: Record<string, number> = {
  changes: 90,
  stalled: 80,
  outdated: 70,
  approved_outdated: 70,
  reviewing: 60,
  partial: 50,
  unknown: 45,
  paused: 40,
  held: 35,
  waiting: 30,
  all_approved: 20,
  approved: 20,
  none: 0,
}

const TREE_PRIORITY: Record<WorkingTreeState, number> = {
  dirty: 3,
  unknown: 2,
  clean: 1,
}

export function reviewBadgeTone(status: ReviewSummaryStatus | ReviewVerdict | string): BadgeTone {
  switch (status) {
    case 'all_approved':
    case 'approved':
      return 'ok'
    case 'partial':
    case 'outdated':
    case 'approved_outdated':
      return 'warn'
    case 'changes':
    case 'stalled':
      return 'danger'
    case 'reviewing':
      return 'info'
    case 'unknown':
    case 'paused':
    case 'held':
    case 'waiting':
    case 'none':
      return 'muted'
    default:
      return 'muted'
  }
}

export function verdictLabel(verdict: ReviewVerdict | string): string {
  return VERDICT_LABEL[verdict] ?? (verdict ? verdict.replace(/_/g, ' ') : 'Unknown')
}

export function gatePriority(gate: string | null | undefined): number {
  if (!gate) return 0
  return GATE_PRIORITY[gate] ?? 10
}

function unwrapReceipts(
  data:
    | { items?: Record<string, VerificationReceipt>; receipts?: Record<string, VerificationReceipt> }
    | Record<string, VerificationReceipt>,
): Record<string, VerificationReceipt> {
  if (!data || typeof data !== 'object' || Array.isArray(data)) return {}
  if ('receipts' in data && data.receipts && typeof data.receipts === 'object' && !Array.isArray(data.receipts)) {
    return data.receipts as Record<string, VerificationReceipt>
  }
  if ('items' in data && data.items && typeof data.items === 'object' && !Array.isArray(data.items)) {
    return data.items as Record<string, VerificationReceipt>
  }
  return data as Record<string, VerificationReceipt>
}

/** Fetch verification receipts for one or more worker panes, throwing on transport errors. */
export async function fetchVerificationStrict(
  api: Api,
  paneIds: string[],
  signal?: AbortSignal,
): Promise<Record<string, VerificationReceipt>> {
  const unique = [...new Set(paneIds.filter(Boolean))]
  if (!unique.length) return {}
  const query = encodeURIComponent(unique.join(','))
  const data = await api<
    | { items?: Record<string, VerificationReceipt>; receipts?: Record<string, VerificationReceipt> }
    | Record<string, VerificationReceipt>
  >(`verification?panes=${query}`, undefined, signal, undefined, 8000, 'low')
  return unwrapReceipts(data)
}

/** Fetch verification receipts for one or more worker panes. Fails open returning {}. */
export async function fetchVerification(
  api: Api,
  paneIds: string[],
  signal?: AbortSignal,
): Promise<Record<string, VerificationReceipt>> {
  try {
    return await fetchVerificationStrict(api, paneIds, signal)
  } catch {
    return {}
  }
}

/**
 * Merge verification receipts across multiple worker panes belonging to one task.
 * - Deduplicates reviewers by reviewer_pane (keeping highest-priority verdict, then latest timestamp).
 * - Picks highest-priority reviews_gate (changes > stalled > outdated > reviewing > partial > paused > waiting > approved).
 * - Propagates all unique not_checked strings so warnings are never dropped.
 * - Preserves tether_checked and agent_reported strictly separate.
 */
export function mergeTaskReceipts(
  receipts: Record<string, VerificationReceipt>,
  paneIds: string[],
): VerificationReceipt | null {
  const list: VerificationReceipt[] = []
  const seenPanes = new Set<string>()
  for (const id of paneIds) {
    if (!id || seenPanes.has(id)) continue
    seenPanes.add(id)
    const r = receipts[id]
    if (r) list.push(r)
  }
  if (!list.length) return null

  // 1. Reviews: dedupe by reviewer_pane.
  const reviewMap = new Map<string, VerificationReviewer>()
  for (const r of list) {
    for (const rev of r.reviews ?? []) {
      const key = rev.reviewer_pane || `${rev.agent}:${rev.name}`
      const prev = reviewMap.get(key)
      if (!prev) {
        reviewMap.set(key, rev)
        continue
      }
      const nextPri = gatePriority(rev.verdict)
      const prevPri = gatePriority(prev.verdict)
      const nextAt = rev.at ?? 0
      const prevAt = prev.at ?? 0
      if (nextPri > prevPri || (nextPri === prevPri && nextAt >= prevAt)) {
        reviewMap.set(key, rev)
      }
    }
  }
  const reviews = [...reviewMap.values()].sort((a, b) => {
    const diff = gatePriority(b.verdict) - gatePriority(a.verdict)
    if (diff !== 0) return diff
    return (b.at ?? 0) - (a.at ?? 0)
  })

  // 2. Tether-checked facts: strictest working_tree, highest-priority reviews_gate.
  // If any requested pane is missing a receipt, never collapse to 'clean' or 'all_approved'.
  const missingCount = seenPanes.size - list.length
  let headCommit: string | null = null
  let workingTree: WorkingTreeState = 'clean'
  let dirtyFiles = 0
  let reviewsGate = list[0].tether_checked?.reviews_gate ?? 'none'
  let reviewsLabel = list[0].tether_checked?.reviews_label ?? ''
  let deployMatch: VerificationDeployMatch = list[0].tether_checked?.deploy_match ?? { deployed: false, commit: null, line: null }
  const notCheckedList: string[] = []
  const notCheckedSeen = new Set<string>()
  const pushNotChecked = (raw: string | null | undefined) => {
    const nc = raw?.trim()
    if (nc && !notCheckedSeen.has(nc)) {
      notCheckedSeen.add(nc)
      notCheckedList.push(nc)
    }
  }

  for (const r of list) {
    const tc = r.tether_checked
    if (!tc) {
      workingTree = 'unknown'
      continue
    }
    if (!headCommit && tc.head_commit) headCommit = tc.head_commit
    const wt: WorkingTreeState = tc.working_tree === 'dirty' || tc.working_tree === 'unknown' || tc.working_tree === 'clean'
      ? tc.working_tree
      : 'unknown'
    if (TREE_PRIORITY[wt] > TREE_PRIORITY[workingTree]) {
      workingTree = wt
    }
    const count = typeof tc.dirty_files === 'number' && Number.isFinite(tc.dirty_files) && tc.dirty_files > 0
      ? Math.trunc(tc.dirty_files)
      : 0
    if (count > dirtyFiles) dirtyFiles = count
    if (gatePriority(tc.reviews_gate) > gatePriority(reviewsGate) || (!reviewsLabel && tc.reviews_label)) {
      reviewsGate = tc.reviews_gate
      reviewsLabel = tc.reviews_label
    }
    if (!deployMatch.deployed && tc.deploy_match?.deployed) {
      deployMatch = tc.deploy_match
    }
    pushNotChecked(tc.not_checked)
  }

  if (missingCount > 0) {
    if (workingTree === 'clean') workingTree = 'unknown'
    if (reviewsGate === 'all_approved' || reviewsGate === 'approved') {
      reviewsGate = 'partial'
      reviewsLabel = reviewsLabel ? `${reviewsLabel} (${missingCount} missing)` : `Partial (${missingCount} missing)`
    } else if (reviewsGate === 'none') {
      reviewsGate = 'unknown'
      reviewsLabel = `Missing ${missingCount} ${missingCount === 1 ? 'receipt' : 'receipts'}`
    }
  }

  // 3. Agent-reported claims (never promoted into tether_checked).
  let stampPresent = false
  let stampPositive = true
  let stampRaw: string | null = null
  let stampSource: string | null = null
  const stampItems: VerificationStampItem[] = []
  const stampItemSeen = new Set<string>()
  const proofTools: VerificationProofTool[] = []
  const toolSeen = new Set<string>()

  for (const r of list) {
    const ar = r.agent_reported
    if (!ar) continue
    pushNotChecked(ar.not_checked)
    const st = ar.verified_stamp
    if (st?.present) {
      stampPresent = true
      if (!st.positive) stampPositive = false
      if (!stampRaw && st.raw) stampRaw = st.raw
      if (st.source && (!stampSource || st.source === 'commit')) stampSource = st.source
      for (const item of st.items ?? []) {
        const key = `${item.kind}:${item.detail}`
        if (!stampItemSeen.has(key)) {
          stampItemSeen.add(key)
          stampItems.push(item)
        }
      }
    }
    for (const tool of ar.proof_tools ?? []) {
      const key = `${tool.name}:${tool.title}:${tool.at ?? ''}`
      if (!toolSeen.has(key)) {
        toolSeen.add(key)
        proofTools.push(tool)
      }
    }
  }

  return {
    reviews,
    tether_checked: {
      head_commit: headCommit,
      working_tree: workingTree,
      dirty_files: dirtyFiles,
      reviews_gate: reviewsGate,
      reviews_label: reviewsLabel,
      deploy_match: deployMatch,
      not_checked: null,
    },
    agent_reported: {
      verified_stamp: {
        present: stampPresent,
        positive: stampPresent ? stampPositive : false,
        raw: stampRaw,
        source: stampSource,
        items: stampItems,
      },
      proof_tools: proofTools,
      not_checked: notCheckedList.length ? notCheckedList.join('; ') : null,
    },
  }
}

export function shortCommit(commit: string | null | undefined): string {
  return commit ? commit.slice(0, 7) : ''
}
