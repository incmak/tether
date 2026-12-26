// Reviews & Verification card for TaskView.
// Three-part hierarchy: Reviews -> Tether checked (server facts) -> Agent reported (never green verified badges).

import { useId } from 'react'
import { AlertTriangle, Check, CircleAlert, GitCommitHorizontal } from 'lucide-react'
import { clock, deployLabel, toMs } from './factoryModel'
import type { Deploy, FactoryTool } from './factoryModel'
import { reviewBadgeTone, shortCommit, verdictLabel } from './verificationReceipts'
import type { VerificationReceipt } from './verificationReceipts'
import './VerificationCard.css'

export interface FallbackProofTool {
  agent: string
  tool: FactoryTool
}

export interface BacklogProofNote {
  key: string
  text: string
}

export interface VerificationCardProps {
  receipt: VerificationReceipt | null
  loading: boolean
  stale?: boolean
  deploys: Deploy[]
  fallbackProofTools: FallbackProofTool[]
  backlogDone?: string | null
  backlogNotes?: BacklogProofNote[]
  onOpenPane?: (paneId: string) => void
  canOpenPane?: (paneId: string) => boolean
}

const AGENT_LABEL: Record<string, string> = {
  claude: 'Claude',
  codex: 'Codex',
  antigravity: 'Antigravity',
  shell: 'Shell',
}

function agentName(agent: string): string {
  const key = (agent || '').toLowerCase()
  return AGENT_LABEL[key] ?? (agent || 'Agent')
}

function workingTreeText(receipt: VerificationReceipt): string {
  const tc = receipt.tether_checked
  if (tc.working_tree === 'clean') return 'No changes to tracked files'
  if (tc.working_tree === 'dirty') {
    const count = typeof tc.dirty_files === 'number' && Number.isFinite(tc.dirty_files)
      ? tc.dirty_files
      : 0
    if (count > 0) return `${count} uncommitted tracked file${count === 1 ? '' : 's'}`
    return 'Uncommitted tracked changes'
  }
  return 'Unknown'
}

function stampSourceLabel(source: string | null | undefined): string {
  if (source === 'commit' || source === 'commit_message') return 'from commit message'
  if (source === 'reply' || source === 'last_reply') return 'from last reply'
  return ''
}

export function VerificationCard({
  receipt,
  loading,
  stale = false,
  deploys,
  fallbackProofTools,
  backlogDone,
  backlogNotes = [],
  onOpenPane,
  canOpenPane,
}: VerificationCardProps) {
  const headingId = useId()
  const reviews = receipt?.reviews ?? []
  const tc = receipt?.tether_checked
  const ar = receipt?.agent_reported
  const stamp = ar?.verified_stamp
  const stampSource = stampSourceLabel(stamp?.source)
  const notChecked = ar?.not_checked?.trim() || tc?.not_checked?.trim() || ''
  const receiptTools = ar?.proof_tools ?? []
  const hasAnyAgentReported = Boolean(
    (stamp?.present)
    || receiptTools.length
    || fallbackProofTools.length
    || deploys.length
    || backlogDone
    || backlogNotes.length,
  )

  return (
    <section className="ff-panel vc-panel" aria-labelledby={headingId}>
      <div className="ff-panel-head">
        <h3 id={headingId}>Reviews &amp; verification</h3>
        {notChecked ? (
          <span className="vc-pill is-danger">Not checked</span>
        ) : tc?.reviews_gate && tc.reviews_gate !== 'none' ? (
          <span className={`vc-pill is-${reviewBadgeTone(tc.reviews_gate)}`}>
            {tc.reviews_label || verdictLabel(tc.reviews_gate)}
          </span>
        ) : null}
      </div>
      {stale && receipt && (
        <p className="vc-muted">Could not refresh; showing last check.</p>
      )}

      {/* 1. Reviews across Claude / Codex / Antigravity */}
      <div className="vc-section">
        <div className="vc-subhead">Reviews</div>
        {loading && !receipt ? (
          <p className="vc-muted">Loading reviewer status…</p>
        ) : stale && !receipt ? (
          <p className="vc-muted">Verification data is currently unavailable.</p>
        ) : reviews.length === 0 ? (
          <p className="vc-muted">No linked reviewers for this task.</p>
        ) : (
          <ul className="vc-review-list">
            {reviews.map(rev => {
              const tone = reviewBadgeTone(rev.verdict)
              const canOpen = Boolean(
                rev.live
                && rev.reviewer_pane
                && onOpenPane
                && (!canOpenPane || canOpenPane(rev.reviewer_pane)),
              )
              const deliveryError = rev.delivery_error?.trim() || ''
              const previewText = rev.preview?.trim() || ''
              const showPreview = Boolean(previewText && previewText !== deliveryError)
              const commit = shortCommit(rev.commit)
              const roundText = rev.round != null
                ? (rev.round_limit != null ? `Round ${rev.round}/${rev.round_limit}` : `Round ${rev.round}`)
                : ''
              return (
                <li key={rev.reviewer_pane || `${rev.agent}:${rev.name}`} className="vc-review-row">
                  <div className="vc-review-main">
                    <span className={`vc-agent is-${(rev.agent || 'other').toLowerCase()}`}>
                      {agentName(rev.agent)}
                    </span>
                    {canOpen ? (
                      <button
                        type="button"
                        className="vc-reviewer-btn"
                        onClick={() => onOpenPane?.(rev.reviewer_pane)}
                      >
                        {rev.name || rev.reviewer_pane}
                      </button>
                    ) : (
                      <span className="vc-reviewer-name">{rev.name || rev.reviewer_pane}</span>
                    )}
                    <span className={`vc-pill is-${tone}`}>
                      {rev.label || verdictLabel(rev.verdict)}
                    </span>
                  </div>
                  {(commit || roundText) && (
                    <div className="vc-review-meta">
                      {commit && (
                        <code className="vc-commit">
                          <GitCommitHorizontal size={11} aria-hidden="true" />
                          {commit}
                        </code>
                      )}
                      {roundText && <span>{roundText}</span>}
                    </div>
                  )}
                  {showPreview && <p className="vc-review-preview">{previewText}</p>}
                  {deliveryError && (
                    <p className="vc-review-error">
                      <b>Delivery error:</b> {deliveryError}
                    </p>
                  )}
                </li>
              )
            })}
          </ul>
        )}
      </div>

      {/* 2. Tether checked (factual server checks only) */}
      <div className="vc-section">
        <div className="vc-subhead">Tether checked</div>
        {loading && !receipt ? (
          <p className="vc-muted">Checking repository and deploy state…</p>
        ) : tc ? (
          <dl className="vc-facts">
            <div className="vc-fact">
              <dt>Working tree</dt>
              <dd className={tc.working_tree === 'dirty' ? 'is-warn' : tc.working_tree === 'clean' ? 'is-ok' : 'is-muted'}>
                {workingTreeText(receipt)}
              </dd>
            </div>
            <div className="vc-fact">
              <dt>Review gate</dt>
              <dd className={`is-${reviewBadgeTone(tc.reviews_gate)}`}>
                {tc.reviews_label || 'No review gate'}
              </dd>
            </div>
            <div className="vc-fact">
              <dt>Deploy log</dt>
              <dd className={tc.deploy_match?.deployed ? 'is-ok' : 'is-muted'}>
                {tc.deploy_match?.deployed ? (
                  <>
                    <Check size={12} aria-hidden="true" />
                    <span>
                      Listed in DEPLOYED.md{tc.deploy_match.commit ? ` ${shortCommit(tc.deploy_match.commit)}` : ''}
                    </span>
                  </>
                ) : (
                  'Not listed in DEPLOYED.md'
                )}
              </dd>
            </div>
          </dl>
        ) : (
          <p className="vc-muted">Server verification checks unavailable. Showing recorded task notes below.</p>
        )}
      </div>

      {/* 3. Agent reported (never green verified badges) */}
      <div className="vc-section">
        <div className="vc-subhead-wrap">
          <div className="vc-subhead">Agent reported</div>
          <span className="vc-subnote">From commit trailer &amp; tool log, not re-run by Tether</span>
        </div>

        {notChecked && (
          <div className="vc-not-checked" role="alert">
            <AlertTriangle size={14} className="vc-nc-icon" aria-hidden="true" />
            <div className="vc-nc-body">
              <b>Not checked</b>
              <span>{notChecked}</span>
            </div>
          </div>
        )}

        <div className="vc-stamp">
          {stamp?.present ? (
            <>
              <div className={`vc-stamp-head${stamp.positive ? '' : ' is-err'}`}>
                <CircleAlert size={13} aria-hidden="true" />
                <span>
                  {stamp.raw || 'Verified: stamp present'}
                  {stampSource ? <span className="vc-stamp-source"> · {stampSource}</span> : null}
                </span>
              </div>
              {stamp.items?.length > 0 && (
                <ul className="vc-stamp-items">
                  {stamp.items.map((item, i) => (
                    <li key={`${item.kind}:${i}`}>
                      <b>{item.kind}</b> {item.detail}
                    </li>
                  ))}
                </ul>
              )}
            </>
          ) : (
            <p className="vc-muted">No Verified: stamp on HEAD</p>
          )}
        </div>

        {hasAnyAgentReported && (
          <ul className="ff-proof-list vc-reported-list">
            {receiptTools.slice(0, 6).map((tool, i) => (
              <li key={`rt-${i}`} className={tool.error ? 'is-err' : undefined}>
                <span>
                  <b>{tool.name}</b>{tool.error ? ' failed' : ''}: {tool.title}
                  {tool.at ? (
                    <span className="ff-mono vc-time">
                      {' '}{clock(typeof tool.at === 'number' ? tool.at * 1000 : toMs(tool.at))}
                    </span>
                  ) : null}
                </span>
              </li>
            ))}
            {receiptTools.length === 0 && fallbackProofTools.slice(0, 6).map(({ agent, tool }, i) => (
              <li key={`ft-${i}`} className={tool.error ? 'is-err' : undefined}>
                <span>
                  <b>{agent}</b> {tool.error ? 'failed: ' : ''}{tool.name}: {tool.title}
                  {tool.at ? <span className="ff-mono vc-time"> {clock(toMs(tool.at))}</span> : null}
                </span>
              </li>
            ))}
            {deploys.map(line => (
              <li key={`dep-${line.at}-${line.text}`}>
                <span><b>DEPLOYED.md</b> {deployLabel(line)}: {line.text}</span>
              </li>
            ))}
            {backlogDone && (
              <li><span><b>Backlog</b> Done: {backlogDone}</span></li>
            )}
            {backlogNotes.map(note => (
              <li key={note.key}><span><b>Note</b> {note.text}</span></li>
            ))}
          </ul>
        )}
      </div>
    </section>
  )
}
