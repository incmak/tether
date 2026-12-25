// The mark of a tab: the icon that Mak or the agent picked, else the agent's own.
import { lazy, Suspense } from 'react'
import { Asterisk, Code2, Orbit, Terminal } from 'lucide-react'
import type { IconName } from 'lucide-react/dynamic'
import type { Tab } from './types'

const Named = lazy(() => import('lucide-react/dynamic').then(({ DynamicIcon }) => ({ default: DynamicIcon })))
const OWN = { claude: Asterisk, codex: Code2, antigravity: Orbit, shell: Terminal }
/** The server checks the characters only. A name that lucide does not have draws the agent's own mark. */
const isName = (icon: string): icon is IconName => /^[a-z0-9-]+$/.test(icon)

export default function Icon({ tab: { agent, icon }, size = 16 }: { tab: Pick<Tab, 'agent' | 'icon'>; size?: number }) {
  const Mark = OWN[agent], own = <Mark size={size} aria-hidden="true" />
  if (icon.startsWith('svg-')) {
    const drawn = `url("/mobile/api/icon/${encodeURIComponent(icon.slice(4))}.svg") center / contain no-repeat`
    return <span className="drawn" aria-hidden="true" style={{ width: size, height: size, mask: drawn }} />
  }
  return isName(icon) ? <Suspense fallback={own}><Named name={icon} size={size} aria-hidden="true" fallback={() => own} /></Suspense> : own
}
