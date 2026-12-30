import { Suspense, useState } from 'react'
import { ChevronDown } from 'lucide-react'
import type { Anchor } from './hooks'
import { ProjectIcon } from './projectIcon'
import { ProjectMenu } from './lazyPanels'
import type { ProjectMenuActions } from './ProjectMenu'
import type { useProjectScope } from './projectScope'
import './ProjectSwitch.css'

type Scope = ReturnType<typeof useProjectScope>
/** A chosen project always keeps its switch: without it nothing says that other tabs are hidden, and there is no way back. */
export const hasProjectSwitch = (scope: Scope) => scope.rows.length > 1 || !!scope.id || scope.all.some(row => row.off || row.parts.length > 0)

/** Chooses the project that the window shows. Other projects' waiting tabs stay counted beside the name. */
export function ProjectSwitch({ scope, ...actions }: { scope: Scope } & ProjectMenuActions) {
  const [at, setAt] = useState<Anchor | 'sheet' | null>(null)
  if (!hasProjectSwitch(scope)) return null
  const row = scope.id ? scope.rows.find(item => item.id === scope.id) : undefined
  const elsewhere = scope.id ? scope.total - (row?.waiting ?? 0) : 0
  const name = scope.name ?? 'All projects'
  return <div className="project-switch">
    <button type="button" className="project-switch-button" aria-haspopup="dialog" aria-expanded={!!at} aria-label={`Project: ${name}`} onClick={event => {
      const box = event.currentTarget.getBoundingClientRect()
      setAt(matchMedia('(min-width: 700px)').matches ? { x: box.left, y: box.bottom + 4 } : 'sheet')
    }}>
      <ProjectIcon id={scope.id} name={name} icons={actions.prefs.projectIcons} /><span>{name}</span><ChevronDown className="sm-chevron" size={14} aria-hidden="true" />
    </button>
    {elsewhere > 0 ? <button type="button" className="project-elsewhere" onClick={() => scope.pick('')} title="Show all projects" aria-label={`${elsewhere} need you in other projects. Show all projects`}>{elsewhere} elsewhere</button>
      : !scope.id && scope.total > 0 && <span className="project-total">{needText(scope.total)}</span>}
    {at && <Suspense fallback={null}><ProjectMenu scope={scope} at={at === 'sheet' ? undefined : at} {...actions} onClose={() => setAt(null)} /></Suspense>}
  </div>
}
const needText = (count: number) => `${count} ${count === 1 ? 'needs' : 'need'} you`
