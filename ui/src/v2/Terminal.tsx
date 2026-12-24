// v1's live terminal in a frame. The server keeps the pane at least 100 columns wide, so a phone scrolls it sideways.
import { terminal } from './links'

export default function Terminal({ tab }: { tab: string }) {
  return <div className="terminal"><iframe title="Live terminal" src={terminal(tab)} /></div>
}
