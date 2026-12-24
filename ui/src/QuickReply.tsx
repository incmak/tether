import { Loading } from './Skeleton'
import { showTerminal } from './terminalView'
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { ArrowUp } from 'lucide-react'
import { ApiError, askAnswerError, bridgeNoticeMatches, bridgeOf, bridgeReplyNotice, chatMessages, errorText, postAskAnswer, screenKeysFor } from './api'
import type { Api, Approval, AskAnswer, AskBridge, Attention, BridgeNotice, ChatData, Choice, DialogAction, Pane, PromptAction } from './api'
import { ChoiceDock } from './Dock'
import { useLife, usePolling } from './hooks'
import { agentNames, agoSeconds, paneTitle } from './Sidebar'
import { shownWorking } from './paneState'
import { CHECKING, sendMessage } from './delivery'

interface Props {
  api: Api
  pane: Pane
  id: string
  focus: boolean
  onOpen: () => void
  onSuccess: (answered: boolean) => void
}

export function QuickReply({ api, pane, id, focus, onOpen, onSuccess }: Props) {
  const fetcher = useCallback((signal: AbortSignal) => api<ChatData>(`chat?session=${encodeURIComponent(pane.id)}&limit=1`, undefined, signal), [api, pane.id])
  const { data, error, refresh } = usePolling(fetcher, 1500)
  const [text, setText] = useState('')
  const [busy, setBusy] = useState(false)
  const [sendError, setSendError] = useState('')
  const [checking, setChecking] = useState(false)
  const [replyNotice, setReplyNotice] = useState<BridgeNotice | null>(null)
  const writing = useRef(false)
  const life = useLife()
  const input = useRef<HTMLTextAreaElement>(null)
  const focusedNotice = useRef<typeof replyNotice>(null)
  const focusOnOpen = useRef(focus)
  const title = paneTitle(pane)
  const agent = agentNames[pane.agent]
  const approval = (data?.approval as Approval | null) ?? null
  const attention = data?.attention ?? null
  const bridge = bridgeOf(attention)
  const screenCard = bridge ? null : approval ?? attention
  const screenKeys = screenKeysFor(data?.agent ?? pane.agent, screenCard)
  const notice = replyNotice && data && bridgeNoticeMatches(replyNotice, data) ? replyNotice : null
  if (replyNotice && data && !notice) setReplyNotice(null)
  const plan = bridge ? undefined : data?.plan
  const menuRevision = attention?.menu_verified || undefined
  const ownAnswer = !bridge && !approval && attention?.reason === 'menu' && attention.menu_verified !== false && !attention.ask_current?.multi ? attention.options?.find(option => option.free) : undefined
  const reply = !!data && !plan && ((!approval && !attention) || !!ownAnswer || !!(bridge && notice))
  const disabled = busy || pane.writable === false || data?.writable === false
  useLayoutEffect(() => {
    if (!disabled && notice && focusedNotice.current !== replyNotice && input.current) {
      focusedNotice.current = replyNotice
      input.current.focus({ preventScroll: true })
    }
  }, [disabled, notice, replyNotice])

  useEffect(() => {
    if (!data || error || !focusOnOpen.current) return
    focusOnOpen.current = false
    if (matchMedia('(pointer: fine)').matches) input.current?.focus()
  }, [data, error])
  useLayoutEffect(() => {
    const box = input.current
    if (!box) return
    box.style.height = 'auto'
    const style = getComputedStyle(box)
    const max = parseFloat(style.lineHeight) * 4 + parseFloat(style.paddingTop) + parseFloat(style.paddingBottom)
    box.style.height = `${Math.min(box.scrollHeight, max)}px`
  }, [text, reply, error])

  async function write(path: string, body: object, answered: boolean) {
    if (!data || plan || error || disabled || writing.current) return false
    writing.current = true
    setBusy(true); setSendError('')
    const signal = life()
    try {
      const thread = data.thread ?? null
      if (path === 'message') await sendMessage(api, { session: pane.id, thread, message: text }, { onChecking: () => setChecking(true), signal })
      else await api(path, { session: pane.id, thread, holdEpoch: data.holdEpoch, ...body })
      if (signal.aborted) return true  // closed: this pane's reply can be open again with new text
      onSuccess(answered)
      return true
    } catch (failure) {
      if (signal.aborted) return false
      if (failure instanceof ApiError && failure.status === 409) {
        setSendError(failure.hold || (screenKeys !== undefined && path === 'key') ? errorText(failure) : 'The chat changed. Check it, then try again.')
        await refresh()
      } else setSendError(errorText(failure))
      return false
    } finally { writing.current = false; setBusy(false); setChecking(false) }
  }
  // A key from a read-only panel's footer, by action id. It does not answer anything, so the pin stays open.
  async function dialogAction(attention: Attention, action: DialogAction) {
    if (!data || disabled || writing.current) return null
    writing.current = true
    setBusy(true)
    try { await api('dialog', { session: pane.id, thread: data.thread ?? null, title: attention.dialog?.title, mode: attention.dialog?.mode, holdEpoch: data.holdEpoch, screenPrompt: attention.screenPrompt, ...action }); return null }
    catch (failure) { return errorText(failure) }
    finally { writing.current = false; setBusy(false); await refresh() }
  }
  async function promptAction(attention: Attention, action: PromptAction) {
    if (!data || disabled || writing.current) return null
    writing.current = true
    setBusy(true)
    try {
      await api('prompt-action', { session: pane.id, thread: data.thread ?? null, holdEpoch: data.holdEpoch, promptId: attention.promptId, expectedRevision: attention.revision, actionId: action.id, requestId: crypto.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}` })
      return null
    } catch (failure) { return errorText(failure) }
    finally { writing.current = false; setBusy(false); await refresh() }
  }
  async function askAnswer(ask: AskBridge, answer: AskAnswer) {
    if (!data || disabled || writing.current) return 'This request is busy or read-only.'
    const thread = data.thread ?? null
    writing.current = true
    setBusy(true)
    try {
      await postAskAnswer(api, pane.id, thread, ask, answer)
      const text = bridgeReplyNotice(ask, answer, agent)
      await refresh()
      setReplyNotice(text ? { thread, id: ask.id, nonce: ask.nonce, text } : null)
      return null
    } catch (failure) {
      return askAnswerError(failure)
    } finally { writing.current = false; setBusy(false) }
  }
  async function choose(kind: 'approval' | 'menu', option: Choice, approval: Approval | null, feedback?: string) {
    if (kind === 'approval' && approval?.id) await write('approval', { approval: approval.id, choice: option.id, feedback }, true)
    else await write('menu', { choice: option.id, label: option.text, revision: menuRevision }, true)
  }
  const send = () => {
    if (!text.trim()) return
    setReplyNotice(null)
    if (ownAnswer) void write('menu', { choice: ownAnswer.id, answer: text, revision: menuRevision }, true)
    else void write('message', {}, false)
  }
  const transcript = chatMessages(data)
  const lastTurn = pane.finished ?? (transcript.length ? Date.parse(transcript[transcript.length - 1].time) / 1000 : 0)
  const ago = lastTurn ? agoSeconds(lastTurn) : 'now'
  const context = approval ? `${agent} needs your permission` : data && (shownWorking(data) || (data.busy && data.backgroundWait !== true)) ? 'Working'
    : ago === 'now' ? 'Last turn just now' : `Last turn ${ago} ago`

  return <div id={id} className="side-pin-quick" aria-busy={busy}>
    <fieldset className="side-pin-quick-controls" disabled={disabled}>
      {error ? <p role="alert">{error}</p> : !data ? <Loading />
        : plan ? <div className="side-pin-plan"><p>{agent} wants you to review a plan.</p><button type="button" className="primary" disabled={disabled} onClick={onOpen}>Open chat</button></div>
        : (approval || attention) && <ChoiceDock key={bridge ? `bridge:${bridge.id}:${bridge.nonce}` : approval?.id ?? approval?.text_id ?? (typeof attention?.menu_verified === 'string' ? attention.menu_verified : undefined) ?? attention?.id ?? 'choice'} approval={approval} attention={attention} plan={plan} agent={agent} disabled={disabled}
            onChoose={choose} screenKeys={screenKeys} onKey={key => write('key', { key, screenPrompt: screenCard?.screenPrompt, ...(key === 'Escape' ? { escape: 'key' } : {}) }, true)}
            onPermissionsTab={tab => write('key', { key: 'Right', permissionsTab: tab, screenPrompt: attention?.screenPrompt }, false)}
            onAction={action => promptAction(attention!, action)} onDialog={action => dialogAction(attention!, action)} onOpenTerminal={() => { showTerminal(pane.id); onOpen() }} onAsk={askAnswer} onType={(text, loginUrl) => write('type', { text, enter: true, ...loginUrl ? { login_url: loginUrl } : {} }, true)} onFocusReply={() => input.current?.focus()} />}
      {notice && <p role="status">{notice.text}</p>}
      {!error && reply && <form className="side-pin-reply-field" onSubmit={event => { event.preventDefault(); send() }}>
            <textarea ref={input} rows={1} maxLength={4000} placeholder={`Message ${title}`} aria-label={`Message ${title}`} value={text} disabled={disabled}
              onChange={event => setText(event.target.value)} onKeyDown={event => {
                if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); event.stopPropagation(); send() }
              }} />
            <button type="submit" className="side-pin-send" aria-label="Send" disabled={disabled || !!plan || !text.trim()}><ArrowUp size={16} /></button>
          </form>}
      <footer className="side-pin-quick-foot"><span>{data && !approval && !attention ? context : ''}</span><button type="button" disabled={disabled} onClick={onOpen}>Open chat</button></footer>
    </fieldset>
    {data?.login_result && <p role={data.login_result.phase === 'failed' ? 'alert' : 'status'}>{data.login_result.message}</p>}
    {checking && <p role="status">{CHECKING}</p>}
    {sendError && <p className="side-pin-reply-error" role="alert">{sendError}</p>}
  </div>
}
