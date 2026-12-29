import { Folder } from 'lucide-react'
import type { useProjectScope } from './projectScope'
import { SelectMenu } from './SelectMenu'
import './ProjectSwitch.css'

/** A chosen project always keeps its switch: without it nothing says that other tabs are hidden, and there is no way back. */
export const hasProjectSwitch = (scope: ReturnType<typeof useProjectScope>) => scope.rows.length > 1 || !!scope.id

/** Chooses the project that the window shows. Other projects' waiting tabs stay counted beside the name. */
export function ProjectSwitch({ scope }: { scope: ReturnType<typeof useProjectScope> }) {
  if (!hasProjectSwitch(scope)) return null
  const elsewhere = scope.id ? scope.total - (scope.rows.find(row => row.id === scope.id)?.waiting ?? 0) : 0
  return <div className="project-switch">
    <SelectMenu label="Project" className="project-switch-button" icon={<Folder size={16} aria-hidden="true" />} value={scope.id ?? ''} onChange={scope.pick}
      options={[{ value: '', label: 'All projects', count: scope.total || undefined }, ...scope.rows.map(row => ({ value: row.id, label: row.name, count: row.waiting || undefined }))]} />
    {elsewhere > 0 && <button type="button" className="project-elsewhere" onClick={() => scope.pick('')} title="Show all projects" aria-label={`${elsewhere} need you in other projects. Show all projects`}>{elsewhere} elsewhere</button>}
  </div>
}
