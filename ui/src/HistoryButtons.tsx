import { ArrowLeft, ArrowRight, Redo2, Undo2 } from 'lucide-react'
import { goBack, goForward, useNavAvailability } from './backNav'
import { keyLabel } from './keys'
import { BACK_KEY, FORWARD_KEY } from './navKeys'
import { requestUndo, useUndoNext } from './undoState'

export function HistoryButtons({ className }: { className?: string }) {
  const nav = useNavAvailability()
  const next = useUndoNext()
  return <div className={className ? `history-buttons ${className}` : 'history-buttons'} role="group" aria-label="History">
    {/* Keep the buttons focusable so their tooltip is available at the end of history. */}
    <button type="button" className="history-step" aria-label="Back" aria-disabled={!nav.back} title={`Back  ${keyLabel(BACK_KEY)}`} onClick={() => { if (nav.back) goBack() }}><ArrowLeft size={16} aria-hidden="true" /></button>
    <button type="button" className="history-step" aria-label="Forward" aria-disabled={!nav.forward} title={`Forward  ${keyLabel(FORWARD_KEY)}`} onClick={() => { if (nav.forward) goForward() }}><ArrowRight size={16} aria-hidden="true" /></button>
    <button type="button" className="history-step" aria-label={next.undo ? `Undo: ${next.undo}` : 'Undo'} aria-disabled={!next.undo} title={next.undo ? `Undo: ${next.undo}  ${keyLabel('⌘Z')}` : 'Nothing to undo'} onClick={() => { if (next.undo) requestUndo('undo') }}><Undo2 size={16} aria-hidden="true" /></button>
    <button type="button" className="history-step" aria-label={next.redo ? `Redo: ${next.redo}` : 'Redo'} aria-disabled={!next.redo} title={next.redo ? `Redo: ${next.redo}  ${keyLabel('⌘⇧Z')}` : 'Nothing to redo'} onClick={() => { if (next.redo) requestUndo('redo') }}><Redo2 size={16} aria-hidden="true" /></button>
  </div>
}
