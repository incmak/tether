import { SquareKanban } from 'lucide-react'
import { STAGE_LABEL } from './work'
import type { Stage } from './work'

export type WorkView = 'needs' | 'board'
export type WorkLinks = { open: number; asking: number; marks: Record<string, { id: string; stage: Stage }>; onOpen: () => void }

/** The sidebar's way in: under Backlog, with the count of open items (not Done, not on hold). */
export function WorkButton({ links }: { links: WorkLinks }) {
  const label = ['Work board', links.open && `${links.open} open`, links.asking && `${links.asking} need you`].filter(Boolean).join(', ')
  return <button type="button" className="sidebar-backlog" aria-label={label} aria-haspopup="dialog" onClick={links.onOpen}>
    <SquareKanban size={16} aria-hidden="true" /><span>Work board</span>
    {links.asking > 0 && <span className="sidebar-backlog-new">{links.asking} need you</span>}
    {links.open > 0 && <span className="sidebar-backlog-count">{links.open}</span>}
  </button>
}

/** A tab's item in the sidebar: "T-21 · Building". */
export function WorkMark({ mark }: { mark?: { id: string; stage: Stage } }) {
  if (!mark) return null
  return <span className={`work-mark ${mark.stage}`} title={`Works on ${mark.id}: ${STAGE_LABEL[mark.stage]}`}>
    <span className="visually-hidden">, item </span>{mark.id} · {STAGE_LABEL[mark.stage]}
  </span>
}
