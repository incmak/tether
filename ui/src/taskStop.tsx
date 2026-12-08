import { useState } from 'react'
import { Square } from 'lucide-react'
import { errorText } from './api'
import type { Api, LiveState, Pane } from './api'

type StopResult = { accepted: boolean; notice?: 'sent' | 'queued' | 'not-sent'; reason?: string }

/** Stop for a background shell or monitor, shared by the Background tasks sheet and the Tasks panel.
 * The server tells the agent first that you stopped the task, so it does not start it again. When it cannot, the
 * note asks you to tell the agent. `stopped` hides Stop at once: the hook task list changes only at Claude's next Stop hook. */
export function useTaskStop(api: Api, pane: Pane, state: LiveState | null | undefined, refresh: () => Promise<unknown> | void) {
  const [stopping, setStopping] = useState<string | null>(null)
  const [stopped, setStopped] = useState<ReadonlySet<string>>(() => new Set())
  const [error, setError] = useState('')
  const [note, setNote] = useState('')
  const stop = async (task: string, name: string) => {
    if (!window.confirm(`Stop “${name}”? Tether tells the agent that you stopped it.`)) return
    setStopping(task); setError(''); setNote('')
    try {
      const result = await api<StopResult>('stop-task', { session: pane.id, thread: state?.thread, holdEpoch: state?.holdEpoch, task })
      setStopped(current => new Set(current).add(task))
      setNote(result.notice === 'not-sent'
        ? `Stopped “${name}”, but Tether could not tell the agent${result.reason ? `: ${result.reason}` : '.'} Tell it yourself so it does not start the task again.`
        : `Stopped “${name}”. Tether told the agent.`)
      await refresh()
    } catch (failure) { setError(errorText(failure)) }
    finally { setStopping(null) }
  }
  const button = (id: string, name: string) => stopped.has(id) ? null
    : <div className="live-actions"><button type="button" className="danger" disabled={stopping !== null || !state?.thread} aria-label={`Stop ${name}`} onClick={() => void stop(id, name)}><Square size={14} aria-hidden="true" />{stopping === id ? 'Stopping…' : 'Stop'}</button></div>
  const messages = <>
    {error && <p className="live-empty" role="alert">{error}</p>}
    {note && <p className="live-empty" role="status">{note}</p>}
  </>
  return { stopped, button, messages }
}
