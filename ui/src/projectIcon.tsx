import { Folder, LayoutGrid } from 'lucide-react'
import { AgentIcon } from './Sidebar'

// A first icon from the project's name, until the person chooses one. An unknown name keeps the folder.
const GUESS: [RegExp, string][] = [[/test|lab/i, 'flask'], [/release|deploy|launch/i, 'rocket'], [/review|audit/i, 'search'], [/triage|inbox|mail/i, 'inbox'],
  [/admin|work|office/i, 'briefcase'], [/stor(y|ies)|book|docs?\b/i, 'book'], [/video|tube/i, 'video'], [/machine|server|shell/i, 'server'], [/tag/i, 'tag'], [/general|chat/i, 'chat']]

export function ProjectIcon({ id, name, icons, size = 16 }: { id?: string; name: string; icons: Record<string, string>; size?: number }) {
  if (!id) return <LayoutGrid size={size} aria-hidden="true" />
  const icon = icons[id] ?? GUESS.find(([words]) => words.test(name))?.[1] ?? 'folder'
  return icon === 'folder' ? <Folder size={size} aria-hidden="true" /> : <AgentIcon agent="shell" icon={icon} size={size} />
}
