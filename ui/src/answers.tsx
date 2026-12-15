import type { KeyboardEvent as ReactKeyboardEvent, PointerEvent as ReactPointerEvent } from 'react'
import type { Api, Choice } from './api'
import { beginAnswerPress, clearAnswerPress, takeAnswerPress } from './answerPress'
import { changeAgentBrowser, watchTab } from './AgentBrowser'
import type { InboxItem } from './needs'
import { captureAnswer } from './useAnswers'
import type { CapturedAnswer } from './useAnswers'

interface AnswerActionsProps {
  api: Api
  item: InboxItem
  label: string
  waiting: boolean
  onAnswer: (item: InboxItem, option: Choice, captured?: CapturedAnswer) => void
  onFail: (paneId: string, error: unknown) => void
}

function pressHandlers(rendered: CapturedAnswer, run: (target: CapturedAnswer) => void) {
  const identity = `answer:${rendered.paneId}:${rendered.requestKey}`
  return {
    onPointerDown: (event?: ReactPointerEvent<HTMLButtonElement>) => beginAnswerPress(event?.currentTarget, identity, rendered),
    onPointerCancel: (event?: ReactPointerEvent<HTMLButtonElement>) => clearAnswerPress(event?.currentTarget),
    onBlur: (event?: { currentTarget?: EventTarget | null }) => clearAnswerPress(event?.currentTarget),
    onKeyDown: (event?: ReactKeyboardEvent<HTMLButtonElement>) => {
      if (event && (event.key === ' ' || event.key === 'Enter') && !event.repeat) beginAnswerPress(event.currentTarget, identity, rendered)
    },
    onClick: () => {
      const taken = takeAnswerPress<CapturedAnswer>(identity)
      if (!taken.ok) return
      run(taken.payload ?? rendered)
    },
  }
}

export function AnswerActions({ api, item, label, waiting, onAnswer, onFail }: AnswerActionsProps) {
  const { pane } = item
  const rendered = captureAnswer(item)
  const { requestKey } = rendered
  return <>
    {item.kind === 'browser' && <div key={requestKey} className="inbox-actions" role="group" aria-label={`Answer ${label}`}>
      {item.tab && <button key={`${requestKey}:open`} type="button" className="inbox-yes" onClick={() => watchTab(item.tab!, pane.id)}>Open the page</button>}
      <button key={`${requestKey}:done`} type="button" {...pressHandlers(rendered, target => {
        void changeAgentBrowser(api, 'browser/ask/dismiss', { id: target.askId })
          .catch(error => onFail(target.paneId, error))
      })}>Done</button>
    </div>}
    {(item.yes || item.no || item.menu) && <div key={requestKey} className="inbox-actions" role="group" aria-label={`Answer ${label}`}>
      {item.yes && <button key={`${requestKey}:yes:${item.yes.id}`} type="button" className="inbox-yes" disabled={waiting} title={item.yes.text}
        {...pressHandlers(rendered, target => void onAnswer(item, item.yes!, target))}>Yes <kbd>Y</kbd></button>}
      {item.no && <button key={`${requestKey}:no:${item.no.id}`} type="button" disabled={waiting} title={item.no.text}
        {...pressHandlers(rendered, target => void onAnswer(item, item.no!, target))}>No <kbd>N</kbd></button>}
      {item.menu?.map(option => <button key={`${requestKey}:menu:${option.id}`} type="button" disabled={waiting} title={option.text}
        {...pressHandlers(rendered, target => void onAnswer(item, option, target))}><kbd>{option.id}</kbd><span>{option.text}</span></button>)}
    </div>}
  </>
}
