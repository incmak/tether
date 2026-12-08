// The "Talking to Claude" banner in Live (B347): shown while Friday relays Mak's words to the thinking chat.
import { ChevronRight } from 'lucide-react'
import { ASSISTANT } from './assistant'
import type { AgentThinking } from './fridayAgent'

export function LiveRelay({ thinking, onPage }: { thinking: AgentThinking; onPage?: () => void }) {
  return <button type="button" className="live-relay" data-no-drag aria-label={`Talking to Claude about ${thinking.title}. Open the ${ASSISTANT} page for the full replies.`} onClick={onPage} disabled={!onPage}>
    <span className="live-relay-dot" aria-hidden="true" /><span className="live-relay-text"><b>Talking to Claude</b><span>{thinking.title}</span></span>{onPage && <ChevronRight size={16} aria-hidden="true" />}
  </button>
}
