import { Loading } from './Skeleton'
import { VoiceField } from './VoiceField'
import { PermissionsPanel } from './Permissions'
import { DialogCard } from './DialogCard'
import { CommandCenterCard } from './CommandCenterCard'
import { Fragment, useCallback, useEffect, useId, useRef, useState } from 'react'
import { Search, Clock3, Check, Terminal, X, RefreshCw, Gauge, SquareTerminal, Layers, CalendarClock } from 'lucide-react'
import { TextMessagePartProvider } from '@assistant-ui/react'
import { useTaskStop } from './taskStop'
import { ASK_NO_LONGER_WAITING, BRIDGE_UPDATE_TEXT, bridgeOf, cronTime, errorText, goalStatusLabel, screenKeysFor, ownAnswerOption } from './api'
import { beginAnswerPress, clearAnswerPress, takeAnswerPress } from './answerPress'
import type { Api, Approval, AskAnswer, AskBridge, Attention, ChatData, Choice, DialogAction, Footer, FooterCron, FooterTask, LiveState, Pane, PromptAction, ScheduledRun } from './api'
import { useModal, usePolling } from './hooks'
import { Linked, PanelText, PanelPre, CopyButton, Markdown } from './Messages'
import { Elapsed } from './Notices'
import { LoginLink } from './LoginLink'
import { AskForm, Box, ChoiceList, ChoiceMeta, OptionPreview, PickList } from './ChoiceExtras'
import { codexModelCard, pickRowKey } from './pickKeys'
import { rovingRows, useRovingStop } from './rovingRows'
import type { PickKey } from './ChoiceExtras'
import './InfoPanel.css'
import { fmtDateTime, useTetherZone } from './zone'








// A read-only panel such as Codex analytics. Its buttons are the keys its own footer offers, checked by the server before each one.
// The text stays exactly as the terminal shows it (tables and bars keep their columns); the card scrolls it, the buttons scroll the agent.
function InfoPanel({ info, disabled, onAction }: { info: Attention; disabled: boolean; onAction?: (action: PromptAction) => Promise<string | null> }) {
  const [busy, setBusy] = useState('')
  const [failed, setFailed] = useState('')
  const [revision, setRevision] = useState(info.revision)
  if (info.revision !== revision) { setRevision(info.revision); setFailed('') }
  const actions = info.actions ?? []
  const press = async (action: PromptAction) => {
    if (!onAction || busy) return
    setBusy(action.id); setFailed('')
    try { setFailed(await onAction(action) ?? '') } finally { setBusy('') }
  }
  const blocked = actions.filter(action => !action.enabled && action.disabledReason)
  const reasons = [...new Set(blocked.map(action => action.disabledReason!))]
  return <div className="info-card">
    <pre className="panel-pre info-body" tabIndex={0} aria-label="Panel text">{(info.body ?? info.text).replace(/\s+$/, '')}</pre>
    {!!actions.length && <div className="info-actions" role="group" aria-label="Panel keys">
      {actions.map(action => <button key={action.id} type="button" disabled={disabled || !action.enabled || !onAction || !!busy} aria-busy={busy === action.id || undefined}
        title={action.enabled ? undefined : action.disabledReason} onClick={() => void press(action)}>
        <span>{busy === action.id ? 'Sending…' : action.label}</span><kbd>{action.key}</kbd></button>)}
    </div>}
    {reasons.map(reason => <p key={reason} className="info-note">{reason}</p>)}
    {!actions.some(action => action.enabled) && <p className="info-note">This panel has no keys that Tether can send safely. Use the terminal to move in it.</p>}
    {failed && <p className="info-error" role="alert">{failed}</p>}
  </div>
}

type AnswerBridge = (ask: AskBridge, answer: AskAnswer) => Promise<string | null>

interface ChoiceDockProps {
  approval: Approval | null; attention: Attention | null; plan?: ChatData['plan']; agent: string; disabled: boolean
  permissionsTab?: string | null; onOpenTerminal?: () => void; onFocusReply?: () => void; onAsk?: AnswerBridge
  onChoose: (kind: 'approval' | 'menu', option: Choice, approval: Approval | null, feedback?: string) => Promise<void>
  onClearAnswer?: (option: Choice) => Promise<unknown>
  onKey: (key: string) => unknown
  screenKeys?: string[]
  onPermissionsTab?: (tab: string) => Promise<boolean>
  onAction?: (action: PromptAction) => Promise<string | null>
  onDialog?: (action: DialogAction) => Promise<string | null>
  onType?: (text: string, loginUrl?: string) => Promise<boolean>
  onPick?: (row: number | undefined, labels: string[] | undefined, then: PickKey, revision?: string, ticked?: boolean) => Promise<unknown>
}

function BridgeDock({ ask, agent, disabled, onAsk, onFocusReply }: {
  ask: AskBridge; agent: string; disabled: boolean; onAsk?: AnswerBridge; onFocusReply?: () => void
}) {
  const root = useRef<HTMLElement>(null)
  const title = ask.kind === 'plan' ? 'Review plan' : ask.kind === 'ask' ? `${agent} asks`
    : `${agent}${ask.agent?.type ? ` · ${ask.agent.type} agent` : ''} needs your permission`
  return <section ref={root} tabIndex={-1} className="choice-dock bridge-dock open" aria-label={title} data-bridge-kind={ask.kind}>
    <div className="choice-head bridge-head">
      <span className="choice-mark" aria-hidden="true" />
      <span>{title}</span>
      {(ask.waiting ?? 0) > 1 && <small>1 of {ask.waiting} requests</small>}
    </div>
    <BridgeResponse key={`${ask.id}:${ask.nonce}`} ask={ask} disabled={disabled || !onAsk} onAnswer={async answer => {
      const panel = root.current?.closest('.chat-panel')
      root.current?.focus({ preventScroll: true })
      if (!onAsk) return 'This request is read-only.'
      const failure = await onAsk(ask, answer)
      if (!failure && ask.kind === 'ask' && answer.choice === 'deny') {
        requestAnimationFrame(() => {
          if (onFocusReply) onFocusReply()
          else panel?.querySelector<HTMLTextAreaElement>('.composer textarea')?.focus()
        })
      }
      return failure
    }} />
  </section>
}

function BridgeResponse({ ask, disabled, onAnswer }: {
  ask: AskBridge; disabled: boolean; onAnswer: (answer: AskAnswer) => Promise<string | null>
}) {
  const [busy, setBusy] = useState('')
  const [failed, setFailed] = useState('')
  const [resolved, setResolved] = useState(false)
  const [message, setMessage] = useState('')
  const writing = useRef(false)
  const fieldId = useId()
  const off = disabled || !!busy || resolved || failed === ASK_NO_LONGER_WAITING
  const subagent = ask.kind === 'permission' && !!ask.agent
  const feedback = subagent ? message.trim() : ''

  async function send(answer: AskAnswer) {
    if (off || writing.current) return
    writing.current = true
    setBusy(answer.choice)
    setFailed('')
    try {
      const failure = await onAnswer(answer)
      if (failure) setFailed(failure)
      else setResolved(true)
    } finally {
      writing.current = false
      setBusy('')
    }
  }

  function button(choice: AskBridge['choices'][number]) {
    const sendsMessage = choice.id === 'deny' && !!feedback
    const bridgePressId = `bridge:${ask.id}:${ask.nonce}`
    return <button key={choice.id} type="button" className={choice.tone} disabled={off}
      onPointerDown={event => beginAnswerPress(event.currentTarget, bridgePressId)}
      onPointerCancel={event => clearAnswerPress(event.currentTarget)}
      onBlur={event => clearAnswerPress(event.currentTarget)}
      onKeyDown={event => { if ((event.key === ' ' || event.key === 'Enter') && !event.repeat) beginAnswerPress(event.currentTarget, bridgePressId) }}
      onClick={() => {
        if (!takeAnswerPress(bridgePressId).ok) return
        void send({ choice: choice.id, ...(sendsMessage ? { message: feedback } : {}) })
      }}>
      {busy === choice.id ? 'Sending…' : choice.id === 'deny' && feedback ? 'Deny and send' : choice.label}
    </button>
  }

  return <>
    {ask.kind === 'ask' ? <AskForm ask={ask} disabled={off} busy={busy} onAnswer={answer => void send(answer)} />
      : ask.kind === 'plan' ? <div className="plan-text assistant-message" tabIndex={0} aria-label="Plan">
          <TextMessagePartProvider text={ask.plan}><Markdown /></TextMessagePartProvider>
        </div>
      : <>
          <p className="bridge-tool">{ask.detail.title}</p>
          {ask.detail.description && <p className="bridge-description">{ask.detail.description}</p>}
          {ask.detail.path && <p className="bridge-path"><code>{ask.detail.path}</code></p>}
          {ask.detail.flags?.length ? <ul className="bridge-flags">
            {ask.detail.flags.map((flag, index) => <li key={index} className={flag.tone === 'danger' ? 'danger-text' : undefined}>{flag.text}</li>)}
          </ul> : null}
          {(ask.detail.command ?? ask.detail.preview) && <pre className="panel-pre bridge-preview" tabIndex={0}
            aria-label={ask.detail.command !== undefined ? 'Command' : 'Preview'}>{ask.detail.command ?? ask.detail.preview}</pre>}
          {ask.detail.truncated && <p className="bridge-note">Shortened</p>}
        </>}
    {ask.kind !== 'ask' && <div className="ask-form-actions bridge-actions">
      {ask.choices.map(button)}
    </div>}
    {subagent && <div className="bridge-feedback">
      <label htmlFor={fieldId}>Tell the agent why (optional)</label>
      <input id={fieldId} type="text" maxLength={2000} value={message} disabled={off} onChange={event => setMessage(event.target.value)} />
    </div>}
    {failed && <p className="info-error bridge-note" role="alert">{failed}</p>}
    {ask.choices.some(choice => choice.id === 'handoff') && <p className="bridge-note">Also open in the terminal. The first answer wins.</p>}
  </>
}

export function ChoiceDock({ approval, attention, plan, agent, disabled, onChoose, onKey, onAsk, screenKeys, onPermissionsTab,
  onAction, onDialog, onType, onFocusReply, onPick, onOpenTerminal, permissionsTab, onClearAnswer }: ChoiceDockProps) {
  const [feedback, setFeedback] = useState('')
  const [feedbackVoiceBusy, setFeedbackVoiceBusy] = useState(false)
  const feedbackId = useId()
  const [code, setCode] = useState('')
  const [sending, setSending] = useState(false)
  const [codeSent, setCodeSent] = useState(false)
  const [picked, setPicked] = useState<number | null>(null)
  const choiceKey = approval?.id ?? (typeof attention?.menu_verified === 'string' ? attention.menu_verified : undefined) ?? attention?.id ?? 'choice'
  const dockPressId = `dock:${choiceKey}`
  const allows = (key: string) => screenKeys === undefined || screenKeys.includes(key)
  const kind = approval ? 'approval' : 'menu'
  // What the server proved about the list on screen: ticked boxes, tabs, filter, hidden rows, footer hints.
  const choice = !approval ? attention?.choice : undefined
  // Claude's native question, read from the screen: which question is active and which boxes are ticked.
  const current = !approval ? attention?.ask_current : undefined
  const checkedById = new Map([...(choice?.items ?? []).filter(item => item.checked !== undefined).map(item => [item.id, item.checked!] as const),
    ...(current?.options ?? []).filter(item => item.checked !== undefined).map(item => [item.id, item.checked!] as const)])
  const multiBox = current ? current.multi : choice?.selection === 'multi'
  const spaceKey = choice?.selection === 'multi' && choice.hints.some(hint => /\bspace\b/i.test(hint))
  const multiPick = choice?.selection === 'multi'
  // A numbered list binds both ticking and submitting to the question shown.
  const numberedMulti = !approval && attention?.reason === 'menu' && multiBox
  const pickRevision = numberedMulti ? attention.menu_verified || undefined : undefined
  const tickPick = !!pickRevision && !!onPick
  // Codex's model list scrolls in a window of 8 rows. Show more moves past its edge, bound to the card shown. The
  // server also sends the generic `choice` for this card; its Show more has no card revision, so the window wins.
  const modelRevision = attention && codexModelCard(attention) ? attention.menu_verified || undefined : undefined
  const modelWindow = modelRevision ? attention?.window : undefined
  const tick = async (at: number) => { if (onPick && picked === null) await onPick(at, options.map(pickRowKey), 'Space', pickRevision, pickRevision ? !!checkedById.get(options[at]?.id) : undefined) }
  const roving = useRovingStop()
  const options = (approval ? (approval.actionable ? approval.options : undefined) : attention?.options) ?? []
  const done = async () => {
    if (numberedMulti) {
      if (pickRevision) await onPick?.(undefined, options.filter(option => checkedById.get(option.id)).map(pickRowKey), 'Enter', pickRevision)
      return
    }
    const rows = picker?.items ?? []
    const at = rows.findIndex(row => row.selected)
    if (at >= 0) await onPick?.(at, rows.map(pickRowKey), 'Enter')
  }
  const keepPlanning = plan && approval?.actionable ? options.find(option => /^No,?\s+keep planning\b/i.test(option.text)) : undefined
  const panel = !approval && attention?.reason === 'panel'
  // Claude's /btw: a question and its answer that stay out of the main conversation.
  const side = !approval && !plan && attention?.reason === 'side' ? attention : undefined
  // Claude's /permissions dialog: tabs, the list, and the keys that act on it.
  const perms = !approval && attention?.reason === 'permissions' ? attention.permissions : undefined
  const info = !approval && attention?.reason === 'info' ? attention : undefined
  // An unnumbered list such as Rewind: the arrow keys move the mark, Enter picks, Esc closes it.
  const picker = !approval && attention?.reason === 'picker' && attention.items?.length ? attention : undefined
  // A question taller than the pane: the screen shows only its last rows, so read it from the transcript. The keys answer it.
  const ask = !approval && !options.length && !panel && !perms && !info && !picker ? attention?.ask?.questions : undefined
  // A sign-in screen: its URL wraps over several lines, so the terminal can't open or copy it in one piece.
  const login = !approval && !options.length && !panel && !perms && !info && !picker ? attention?.login : undefined
  const keys = ask ? [...Array.from({ length: Math.min(9, Math.max(...ask.map(item => item.options.length)) + 2) }, (_, at) => String(at + 1)), ...(ask.length > 1 ? ['Left', 'Tab'] : [])] : ['1', '2', '3']
  const title = plan ? 'Review plan' : info ? `${agent} · ${info.title || 'panel'}` : login ? `${agent} sign-in` : approval ? `${agent} needs your permission` : perms ? `${agent} · Permissions` : panel ? (attention?.title ? `${agent} · ${attention.title}` : `${agent} panel`) : picker ? `${agent} · ${picker.title || 'Choose an item'}` : options.length || ask ? `${agent} asks` : `${agent} is waiting for you`
  const text = approval ? approval.text : attention?.question || attention?.text || ''
  const root = useRef<HTMLElement>(null)
  // The message box of this pane: the desktop workspace can show several.
  const focusBox = () => { if (onFocusReply) onFocusReply(); else root.current?.closest('.chat-panel')?.querySelector<HTMLTextAreaElement>('.composer textarea')?.focus() }
  // "Chat about this" closes the question so the user can talk it through: put them in the message box after it.
  const chat = (option: Choice) => !approval && (option.kind ? option.kind === 'chat' : option.text === 'Chat about this')
  const optionRows = options.map((option, at) => ({ option, at, key: `row-${at}` }))
    .filter(({ option }) => !numberedMulti || !chat(option) && (!option.free || option.id === ownAnswerOption(attention)?.id))
  const pick = async (option: Choice) => {
    if (feedbackVoiceBusy) return
    if (option.free) {
      if (!numberedMulti || !checkedById.get(option.id)) { focusBox(); return }
      setPicked(option.id); try { await onClearAnswer?.(option) } finally { setPicked(null) }
      return
    }
    setPicked(option.id); try { await onChoose(kind, option, approval, option.id === keepPlanning?.id ? feedback.trim() || undefined : undefined) } finally { setPicked(null) }
    if (chat(option)) focusBox() }
  // A Claude slash-command dialog (/mcp, /config, /resume ...): its rows, tabs and keys as controls.
  const dialog = !approval && !plan && attention?.reason === 'dialog' ? attention.dialog : undefined
  if (attention?.bridgeMismatch) {
    const title = `${agent} is waiting`
    return <section className="choice-dock open" aria-label={title}>
      <div className="choice-head"><span className="choice-mark" aria-hidden="true" />{title}</div>
      <p className="choice-text" role="status">{BRIDGE_UPDATE_TEXT}</p>
    </section>
  }
  const bridge = bridgeOf(attention)
  if (bridge) return <BridgeDock ask={bridge} agent={agent} disabled={disabled} onAsk={onAsk} onFocusReply={onFocusReply} />
  if (!approval && !plan && attention && (attention.menu_verified === false || numberedMulti && !tickPick)) {
    const questions = attention.question ? [attention.question] : attention.ask?.questions.map(item => item.question) ?? [attention.text]
    return <section className="choice-dock open" aria-label={`${agent} asks`}>
      <div className="choice-head"><span className="choice-mark" />{agent} asks</div>
      <div className="choice-text">{questions.map((question, index) => <p key={index}><Linked text={question} /></p>)}</div>
      <p className="choice-text">Answer this in the terminal.</p>
      {onOpenTerminal && <div className="choice-keys"><button type="button" onClick={onOpenTerminal}>Open terminal</button></div>}
    </section>
  }
  // Codex's full-screen task list (/agents or ←): its filters, tasks and details, each a button to the terminal view. It does not ask for an answer.
  const center = !approval && !plan && attention?.reason === 'command-center' ? attention.center : undefined
  const blocked = attention?.unread?.kind === 'blocked'  // a 🔒 card: a lock or a provider error, cause not read
  if (!approval && !plan && attention?.reason === 'command-center' && !(center && onOpenTerminal)) return <section ref={root} className="choice-dock dialog-dock open" aria-label={`${agent} · ${blocked ? 'Codex is blocked here' : 'Agent command center'}`}>
    <div className="choice-head"><span className="choice-mark" />{agent} · {blocked ? 'Codex is blocked here' : 'Agent command center'}</div>
    {/* The server could not read this layout (a new Codex version, a narrow pane, a remapped key). It offers no keys: none would be checked. */}
    <p className="choice-text">{attention.unread?.message ?? 'Tether cannot read this command center.'} {blocked ? 'Use the terminal to continue.' : 'Use the terminal to pick a task.'}</p>
    <pre className="panel-pre info-body" tabIndex={0} aria-label="Command center text">{attention.text.replace(/\s+$/, '')}</pre>
    {onOpenTerminal && <div className="choice-keys"><button type="button" onClick={onOpenTerminal}>Open terminal</button></div>}
  </section>
  if (center && onOpenTerminal) return <section ref={root} className="choice-dock dialog-dock open" aria-label={`${agent} · ${center.state === 'locked' ? 'Conversation open elsewhere' : 'Agent command center'}`}>
    <div className="choice-head"><span className="choice-mark" />{agent} · {center.state === 'locked' ? 'Conversation open elsewhere' : 'Agent command center'}</div>
    <CommandCenterCard center={center} onTerminal={onOpenTerminal} />
  </section>
  if (dialog) return <section ref={root} className="choice-dock dialog-dock open" aria-label={`${agent} · ${dialog.title}`}>
    <div className="choice-head"><span className="choice-mark" />{agent} · {dialog.title}</div>
    <DialogCard dialog={dialog} screenKeys={screenKeys} disabled={disabled || (screenKeys !== undefined && !attention?.screenPrompt)} onAction={onDialog ?? (async action => { await onKey(action.action === 'key' ? action.key : 'Escape'); return null })} />
  </section>
  // The Codex folder trust card (B1170): Tether shows the folder and offers Back (Esc). Trust stays in the terminal:
  // the server offers no Trust row and refuses keys on this card.
  const trust = !approval && !plan ? attention?.trust : undefined
  if (trust) {
    const back = options.find(option => option.id === 2)
    return <section ref={root} className="choice-dock trust-dock open" aria-label={`${agent} · Trust this folder?`}>
      <div className="choice-head"><span className="choice-mark" />{agent} · Trust this folder?</div>
      <p className="choice-text">Codex asks to trust this folder. Trust lets Codex read, edit and run files here. Choose it in the terminal: Tether does not answer it.</p>
      <dl className="trust-paths">
        <dt>Folder</dt><dd><code>{trust.folder}</code></dd>
        {trust.target !== trust.folder && <><dt>Trust applies to the Git root</dt><dd><code>{trust.target}</code></dd></>}
      </dl>
      <div className="choice-keys">
        {onOpenTerminal && <button type="button" className="primary" onClick={onOpenTerminal}>Open the terminal to trust</button>}
        {back && <button type="button" disabled={disabled || picked !== null} onClick={() => void pick(back)}>{picked === back.id ? 'Going back…' : `${back.text} (Esc)`}</button>}
      </div>
    </section>
  }
  if (side) return <section ref={root} className="choice-dock side-dock open" aria-label={`${agent} side question`}>
    <div className="choice-head"><span className="choice-mark" />{agent} · Side question</div>
    <p className="side-question">{side.question}</p>
    {side.pending ? <Loading label="Answering…" className="side-wait" />
      : side.markdown ? <div className="side-answer assistant-message" tabIndex={0} aria-label="Answer"><TextMessagePartProvider text={side.text}><Markdown /></TextMessagePartProvider></div>
      : <PanelPre text={side.text} />}
    {side.markdown && <p className="info-note side-note">Claude keeps this out of the main conversation. Tether keeps a copy in this chat.</p>}
    <div className="choice-keys">
      <button type="button" disabled={disabled || !allows('Escape')} onClick={() => onKey('Escape')}>Close</button>
      {side.fork && !side.pending && <button type="button" disabled={disabled || !allows('f')} onClick={() => onKey('f')} title="Claude starts a subagent that continues from this answer">Continue in a subagent</button>}
      {!side.pending && side.text && <CopyButton text={side.text} label="Copy answer" className="copy-chip" />}
    </div>
  </section>
  return <section ref={root} className={`choice-dock ${plan ? 'plan-review' : ''} open`} aria-label={title}>
    <div className="choice-head"><span className="choice-mark" />{title}</div>
    <>
      {plan ? <div className="plan-text assistant-message" tabIndex={0} aria-label="Plan"><TextMessagePartProvider text={plan.text}><Markdown /></TextMessagePartProvider></div> : info ? <InfoPanel info={info} disabled={disabled} onAction={onAction} /> : perms ? <PermissionsPanel dialog={perms} disabled={disabled} want={permissionsTab} onKey={onKey} onTab={onPermissionsTab} allows={allows} /> : panel ? <PanelPre text={text} /> : picker ? <div className="picker-card">
        {picker.subtitle && <p className="picker-subtitle">{picker.subtitle}</p>}
        {choice && <ChoiceMeta choice={choice} />}
        {choice ? <ChoiceList choice={choice} label={picker.title || 'Items'} labels={picker.items!.map(pickRowKey)} disabled={disabled} allows={allows} onPick={onPick} />
          : <PickList rows={picker.items!} label={picker.title || 'Items'} more_above={picker.more_above ?? 0} more_below={picker.more_below ?? 0} disabled={disabled} allows={allows} onPick={onPick} />}
        <p className="ask-hint">{onPick ? multiPick ? 'Click a row to tick or clear it, then choose Done. The arrow keys move between rows.' : 'Click a row to choose it. The arrow keys move between rows; Enter chooses.' : `Use ↑ and ↓ to move the mark.${spaceKey ? ' Space ticks or clears the marked item.' : ''} Enter chooses the marked item. Esc closes the list.`}</p></div> : login ? <div className="login-card">
        <p>{login.code ? 'Open the sign-in page and sign in. Then paste the code it shows here.' : 'Open the sign-in page and enter the device code there.'}</p>
        <LoginLink url={login.url} />
        {login.user_code && <div className="login-device"><code>{login.user_code}</code><CopyButton text={login.user_code} label="Copy code" className="copy-chip" wide /></div>}
        {login.message && <p role="alert">{login.message}</p>}
        {codeSent && <p role="status">Code sent. Waiting for the agent to finish sign-in.</p>}
        {login.code && onType && <form className="login-card-code" onSubmit={event => { event.preventDefault(); const value = code.trim(); if (!value || sending || disabled) return; setSending(true); setCodeSent(false); void onType(value, login.url).then(ok => { if (ok) { setCode(''); setCodeSent(true) } }).finally(() => setSending(false)) }}>
          <label htmlFor={`login-code-${attention?.id}`}>Sign-in code</label>
          <div><input id={`login-code-${attention?.id}`} type="password" autoComplete="off" autoCapitalize="none" spellCheck={false} maxLength={500} value={code} disabled={disabled || sending} onChange={event => setCode(event.target.value)} />
          <button type="submit" className="primary" disabled={disabled || sending || !code.trim()}>{sending ? 'Sending…' : 'Send code'}</button></div></form>}
      </div> : ask ? <div className="ask-card">{ask.map((item, at) => <div key={at}>
        {(item.header || ask.length > 1) && <p className="ask-header">{ask.length > 1 ? `Question ${at + 1} of ${ask.length}` : ''}{ask.length > 1 && item.header ? ' · ' : ''}{item.header}</p>}
        <p className="ask-question"><Linked text={item.question} /></p>
        <ol className="ask-options">{item.options.map(option => <li key={option.label}><strong>{option.label}</strong>{option.description && <small>{option.description}</small>}</li>)}
          <li><strong>Type something</strong><small>Write your own answer in the terminal.</small></li><li><strong>Chat about this</strong></li></ol></div>)}
        {ask.length === 1 ? <p className="ask-hint">Press a number to choose. The pane is too short to show the whole question.</p> : <p className="ask-hint">The pane is too short to show the question, so this card cannot follow your answers. The terminal shows one question at a time: press a number to answer it, then the next one opens.{ask.some(item => item.multi) ? ' In a “choose one or more” question, a number ticks a box; press Question → when done.' : ''} Open the terminal view to see where you are.</p>}</div> : text && <div className={`choice-text ${approval || !options.length ? 'mono' : ''}`}>{approval || !options.length ? <PanelText text={text} /> : <Linked text={text} />}</div>}
      {keepPlanning && <div className="plan-feedback"><label htmlFor={feedbackId}>Keep planning (optional feedback)</label>
        <VoiceField multiline label="plan feedback" value={feedback} setValue={setFeedback} onBusyChange={setFeedbackVoiceBusy}
          field={{ id: feedbackId, maxLength: 10000, rows: 2, disabled: disabled || picked !== null, placeholder: 'Tell Claude what to change' }} />
      </div>}
      {current && current.total > 1 && options.length > 0 && <p className="ask-progress">Question {current.index + 1} of {current.total} · {current.header}{current.multi ? ' · choose one or more' : ''}</p>}
      {!picker && choice && options.length > 0 && <ChoiceMeta choice={choice} />}
      {optionRows.length > 0 && <div key={choiceKey} className="choice-options" role="group" aria-label={attention?.question || 'Options'} onKeyDown={rovingRows} onFocus={roving.onFocus}>{optionRows.map(({ option, at, key }) => <Fragment key={`${choiceKey}:${option.id}`}><button type="button" data-row={key} tabIndex={roving.tabFor(key, optionRows.map(row => row.key), optionRows.find(row => row.option.selected)?.key ?? optionRows[0].key)} className={[option.selected ? 'current' : '', approval ? /^yes\b/i.test(option.text) ? 'accept' : /^no\b/i.test(option.text) ? 'decline' : '' : ''].filter(Boolean).join(' ')} disabled={disabled || picked !== null || feedbackVoiceBusy}
        onPointerDown={event => beginAnswerPress(event.currentTarget, dockPressId)}
        onPointerCancel={event => clearAnswerPress(event.currentTarget)}
        onBlur={event => clearAnswerPress(event.currentTarget)}
        onKeyDown={event => { if ((event.key === ' ' || event.key === 'Enter') && !event.repeat) beginAnswerPress(event.currentTarget, dockPressId) }}
        onClick={() => {
          if (!takeAnswerPress(dockPressId).ok) return
          void (tickPick && !option.free ? tick(at) : pick(option))
        }}>
        <span className="choice-number">{picked === option.id ? '…' : option.id}</span>{checkedById.has(option.id) && <Box checked={checkedById.get(option.id)!} multi={multiBox} />}{option.free
          ? numberedMulti && checkedById.get(option.id)
            ? <span><strong>{option.text}</strong><small>Your own answer. Choose it to remove it, or send another from the message box.</small></span>
            : <span><strong>Type your own answer</strong><small>{option.text === (option.placeholder ?? 'Type something.') ? numberedMulti ? 'Write it in the message box below and send, then choose Done.' : 'Write it in the message box below, then send.' : `In the terminal now: “${option.text}”. Your answer from the message box replaces it.`}</small></span>
          : <span><strong>{checkedById.has(option.id) ? option.text.replace(/^\[[ ✔xX]\]\s+/, '') : option.text}</strong>{chat(option) ? <small>Close the question and talk it through in the message box.</small> : option.detail && <small>{option.detail}</small>}</span>}</button>
        {!option.free && !chat(option) && <OptionPreview text={option.preview} label={option.text} />}</Fragment>)}</div>}
      {!picker && choice && !modelWindow && options.length > 0 && (choice.more_above !== 0 || choice.more_below !== 0) && (onPick && !approval
        ? <div className="choice-more">{([['Up', choice.more_above, 0], ['Down', choice.more_below, options.length - 1]] as const).filter(([, count]) => count !== 0).map(([key, count, row]) =>
          <button key={key} type="button" disabled={disabled || picked !== null || (!pickRevision && !allows(key))} onClick={() => void onPick(row, options.map(pickRowKey), key, pickRevision)}>
            {key === 'Up' ? '↑' : '↓'} {count === -1 ? 'Show more' : `Show ${count} more`} {key === 'Up' ? 'above' : 'below'}</button>)}</div>
        : <p className="choice-hints">{[choice.more_above !== 0 && (choice.more_above === -1 ? 'More options above.' : `${choice.more_above} more above.`), choice.more_below !== 0 && (choice.more_below === -1 ? 'More options below.' : `${choice.more_below} more below.`)].filter(Boolean).join(' ')} Use ↑ and ↓ to reach them.</p>)}
      {!picker && !approval && onPick && modelWindow && options.length > 0 && (modelWindow.above || modelWindow.below) && <div className="choice-more">
        {([['Up', modelWindow.above, 0], ['Down', modelWindow.below, options.length - 1]] as const).filter(([, shown]) => shown).map(([key, , row]) =>
          <button key={key} type="button" disabled={disabled || picked !== null} onClick={() => void onPick(row, options.map(pickRowKey), key, modelRevision)}>
            {key === 'Up' ? '↑ Show more above' : '↓ Show more below'}</button>)}</div>}
      {perms ? null : info ? <div className="choice-keys">{(info.body ?? text) && <CopyButton text={info.body ?? text} label="Copy panel text" className="copy-chip" />}</div> : <div className="choice-keys">
        {panel && screenKeys && ['Up', 'Down', 'Left', 'Right', 'Tab', 'Space', 'Enter'].filter(key => screenKeys.includes(key)).map(key => <button key={key} type="button" disabled={disabled} onClick={() => void onKey(key)}>{key === 'Up' ? '↑' : key === 'Down' ? '↓' : key === 'Left' ? '←' : key === 'Right' ? '→' : key}</button>)}
        {!options.length && !panel && !login && (picker && onPick ? multiPick ? ['Enter'] : [] : [...(picker ? [] : keys), ...(ask ? [] : ['Up', 'Down']), ...(spaceKey ? ['Space'] : []), ...(ask ? [] : ['Enter'])]).map(key => <button key={key} type="button" disabled={disabled || !allows(key)} onClick={() => void (key === 'Enter' && picker && onPick ? done() : onKey(key))} aria-label={ask?.length === 1 && /^\d$/.test(key) ? `Choose ${key}: ${ask[0].options[Number(key) - 1]?.label ?? (Number(key) === ask[0].options.length + 1 ? 'Type something' : 'Chat about this')}` : undefined}>{key === 'Up' ? '↑' : key === 'Down' ? '↓' : key === 'Left' ? '← Question' : key === 'Tab' ? 'Question →' : key === 'Enter' && picker && onPick ? 'Done (Enter)' : key}</button>)}
        {!!options.length && current && current.total > 1 && ['Left', 'Tab'].map(key => <button key={key} type="button" disabled={disabled || !allows(key)} onClick={() => onKey(key)}>{key === 'Left' ? '← Previous question' : 'Next question →'}</button>)}
        {!!options.length && tickPick && <button type="button" disabled={disabled} onClick={() => void done()}>Done (Enter)</button>}
        <button type="button" disabled={disabled || !allows('Escape')} onClick={() => onKey('Escape')}>{options.length || picker ? 'Cancel (Esc)' : 'Close (Esc)'}</button>
        {!allows('Escape') && !login && onOpenTerminal && <button type="button" onClick={onOpenTerminal}>Open terminal</button>}
        {!options.length && !login && !picker && text && <CopyButton text={text} label="Copy panel text" className="copy-chip" />}
      </div>}
    </>
  </section>
}

// Claude Code's ✦ card in each state: an offer, "Making your page…", a ready page link, a written explanation, or a failure.
// "Chat in main session" puts the note in this composer (Claude would put it in the terminal's input box), then closes the card.
const plainMarkdown = (line: string) => line.replace(/\*\*(.+?)\*\*/g, '$1').replace(/`([^`]+)`/g, '$1')
export function HeadsUp({ card, disabled, onKey, onChat }: { card: NonNullable<Footer['heads_up']>; disabled: boolean; onKey: (key: string) => Promise<void>; onChat: (note: string) => void }) {
  const [sent, setSent] = useState('')
  // The card always shows in full. The status panel scrolls, and its grip sets the height.
  const [previousCard, setPreviousCard] = useState({ text: card.text, state: card.state, prompt: card.screenPrompt })
  if (card.text !== previousCard.text || card.state !== previousCard.state || card.screenPrompt !== previousCard.prompt) {
    setPreviousCard({ text: card.text, state: card.state, prompt: card.screenPrompt }); setSent('')
  }
  useEffect(() => { if (!sent) return; const timer = setTimeout(() => setSent(''), 4000); return () => clearTimeout(timer) }, [sent])  // the card did not change: let the person try again
  const linked = (text: string) => card.url && text.includes(card.url)
    ? <>{text.slice(0, text.indexOf(card.url))}<a href={card.url} target="_blank" rel="noreferrer">{card.url}</a>{text.slice(text.indexOf(card.url) + card.url.length)}</>
    : text
  const text = card.text.replace(/^Heads up · /, '')
  const lines = card.full ? card.full.split('\n').map(line => line.trim()) : card.detail ?? []
  const chat = (label: string) => label === 'Chat in main session' ? card.note : undefined
  // "Understood" closes the card without filling the terminal's input.
  const keyFor = (key: string, label: string) => chat(label) ? '1' : key
  const screenKeys = screenKeysFor('claude', card)
  const press = (key: string, label: string) => {
    setSent(label)
    const note = chat(label)
    if (note) onChat(note)
    void onKey(keyFor(key, label)).catch(() => setSent(''))
  }
  return <div className={`heads-up ${card.state ?? 'offer'}`} role="status">
    <p className="heads-up-text">{card.state === 'making' && <RefreshCw size={14} className="spin" />}{linked(text)}</p>
    {!!lines.length && <div className="heads-up-detail">{lines.map((line, index) => line ? <p key={index} className={/^[-*] /.test(line) ? 'bullet' : /^\*\*.+\*\*$/.test(line) ? 'title' : ''}>{linked(plainMarkdown(line.replace(/^[-*] /, '')))}</p> : null)}{!card.full && !!card.more && <p className="heads-up-more">{card.more} more lines in the terminal</p>}</div>}
    {card.state === 'ready' && card.url && !text.includes(card.url) && <p><a href={card.url} target="_blank" rel="noreferrer">Open the page</a></p>}
    {card.state === 'making' && <p className="heads-up-note">Claude keeps working. The page link shows here when it is ready.</p>}
    {!!card.options.length && <div className="heads-up-keys">{card.options.map(option => <button key={option.key} type="button" className={option.key === '0' ? 'secondary' : ''} disabled={disabled || !!sent || !screenKeys?.includes(keyFor(option.key, option.label))} aria-busy={sent === option.label} onClick={() => press(option.key, option.label)}>{sent === option.label ? 'Sent…' : option.label}</button>)}</div>}
  </div>
}

// Claude's mode line says "2 shells" or "1 monitor". With hook details the chip names the work instead.
export const taskLabel = (task: string, details?: FooterTask[]) => {
  const kind = /^\d+ (\w+?)s?$/.exec(task)?.[1]
  const named = (details ?? []).filter(item => item.type === kind && item.description)
  if (!named.length) return task
  return named.length > 1 ? `${named[0].description} +${named.length - 1}` : String(named[0].description)
}

const since = (time?: number | null) => {
  if (!time) return ''
  const minutes = Math.max(0, Math.round((Date.now() / 1000 - time) / 60))
  return minutes < 1 ? 'just now' : minutes < 60 ? `${minutes} min ago` : minutes < 1440 ? `${Math.floor(minutes / 60)} h ${minutes % 60} min ago` : `${Math.floor(minutes / 1440)} d ago`
}

const runTime = (iso: string) => {
  const at = Date.parse(iso)
  return Number.isNaN(at) ? '' : `${cronTime(at / 1000)} (${since(at / 1000)})`
}
// Session cron jobs: what each one is, when it runs, and what its last run said.
function CronList({ crons, scheduled }: { crons: FooterCron[]; scheduled?: Record<string, ScheduledRun> }) {
  if (!crons.length) return <p className="live-empty">No scheduled jobs in this conversation. A job ends when its conversation ends.</p>
  return <ul className="live-tasks hook-tasks">{crons.map(job => {
    const last = scheduled?.[job.id]
    return <li key={job.id}>
      <p className="live-task-title"><CalendarClock size={15} /><strong>{job.label}</strong></p>
      <p className="live-meta">{job.every}{!job.every.startsWith(job.schedule) && <> · <code>{job.schedule}</code></>}{job.recurring ? '' : ' · runs once'}</p>
      <p className="live-meta">{job.next != null ? `Next run about ${cronTime(job.next)}` : 'Next run: unknown for this schedule'}</p>
      <p className="live-label">Last run</p>
      {last ? <><p className="live-meta">{runTime(last.at)}</p>{last.result ? <p className="live-reason">{last.result}</p> : <p className="live-meta">No reply in that run yet.</p>}</> : <p className="live-meta">Not run yet in the loaded conversation.</p>}
    </li>
  })}</ul>
}

// The goal's last check, the conversation's background tasks and their latest output, or its scheduled jobs.
export function LiveSheet({ api, pane, show, taskDetails, crons, scheduled, onClose, onTerminal }: { api: Api; pane: Pane; show: 'goal' | 'tasks' | 'crons'; taskDetails?: FooterTask[]; crons?: FooterCron[]; scheduled?: Record<string, ScheduledRun>; onClose: () => void; onTerminal: () => void }) {
  useTetherZone()
  const modal = useModal(true, onClose)
  const fetcher = useCallback((signal: AbortSignal) => api<LiveState>(`live?session=${encodeURIComponent(pane.id)}`, undefined, signal), [api, pane.id])
  const { data: state, error, refresh } = usePolling(fetcher, 5000)
  const { stopped, button: stopButton, messages: stopMessages } = useTaskStop(api, pane, state, refresh)
  const goal = state?.goal
  // These come from Claude's hooks with the footer, not from the live endpoint.
  const hookTasks = (show === 'tasks' && taskDetails !== undefined) || show === 'crons'
  return <dialog {...modal} className="sheet live-sheet" aria-labelledby="live-title">
    <div className="sheet-heading"><h2 id="live-title">{show === 'goal' ? 'Goal' : show === 'crons' ? 'Scheduled jobs' : 'Background tasks'}</h2><button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button></div>
    {!hookTasks && error && <p className="live-empty" role="alert">Could not load: {error}</p>}
    {stopMessages}
    {!hookTasks && !state && !error && <Loading className="live-empty" />}
    {state && show === 'goal' && (goal ? <div className="live-goal">
      <p className="live-label">Condition</p>
      <p className="live-condition">{goal.condition}</p>
      <p className={goal.met ? 'live-status met' : 'live-status'}>{goal.met ? <Check size={15} /> : <Clock3 size={15} />}{goal.status ? goalStatusLabel(goal.status) : goal.met ? 'Met' : 'Not met yet'}{goal.checked_at ? ` · checked ${since(goal.checked_at)}` : ''}</p>
      {goal.reason && <><p className="live-label">Last check</p><p className="live-reason">{goal.reason}</p></>}
      {goal.tokens_used != null && <p className="live-meta">Tokens: {goal.tokens_used.toLocaleString()}{goal.token_budget != null ? ` / ${goal.token_budget.toLocaleString()}` : ' · no token budget'}</p>}
      {goal.time_used_seconds != null && <p className="live-meta">Time used: {Math.floor(goal.time_used_seconds / 60)} min {goal.time_used_seconds % 60} sec</p>}
      {goal.set_at && <p className="live-meta">Set {since(goal.set_at)}</p>}
    </div> : <p className="live-empty">No goal found in this conversation.</p>)}
    {show === 'crons' && <CronList crons={crons ?? []} scheduled={scheduled} />}
    {hookTasks && show === 'tasks' && (taskDetails?.length ? <ul className="live-tasks hook-tasks">{taskDetails.map(task => <li key={task.id}>
      <p className="live-task-title">{task.type === 'monitor' ? <Gauge size={15} /> : task.type === 'shell' ? <Terminal size={15} /> : <Layers size={15} />}<strong>{task.description || task.type || 'Task'}</strong></p>
      <p className="live-meta">{task.type || 'Task'}{stopped.has(task.id) ? ' · stopped' : task.status ? ` · ${task.status}` : ''}{task.started != null && <> · <Elapsed since={task.started * 1000} /></>}</p>
      {task.command && <code className="live-command">{task.command}</code>}
      {(task.type === 'shell' || task.type === 'monitor') && task.status === 'running' && !task.id.startsWith('pending:') && stopButton(task.id, task.description || task.command || task.type)}
    </li>)}</ul> : <p className="live-empty">No background tasks in this conversation.</p>)}
    {!hookTasks && state && show === 'tasks' && (state.tasks.length ? <ul className="live-tasks">{[...state.tasks.filter(task => task.state === 'running').reverse(), ...state.tasks.filter(task => task.state !== 'running').reverse().slice(0, 5)].map(task => <li key={task.id}>
      <p className="live-task-title">{task.kind === 'monitor' ? <Gauge size={15} /> : <Terminal size={15} />}<strong>{task.title || task.command}</strong></p>
      <p className="live-meta">{task.kind === 'monitor' ? 'Monitor' : 'Shell'} · {stopped.has(task.id) ? 'Stopped' : task.state === 'running' ? 'Running' : 'Ended'} · {task.id}{task.started ? ` · started ${fmtDateTime(task.started * 1000)}` : ''}</p>
      {task.title && <code className="live-command">{task.command}</code>}
      {task.output ? <pre className="live-output">{task.output}</pre> : <p className="live-meta">No output yet.</p>}
      {(task.kind === 'shell' || task.kind === 'monitor') && task.state === 'running' && stopButton(task.id, task.title || task.command)}
    </li>)}</ul> : <p className="live-empty">No background tasks in this conversation.</p>)}
    <div className="live-actions"><button type="button" className="secondary" onClick={() => { onClose(); onTerminal() }}><SquareTerminal size={16} />Open terminal</button></div>
  </dialog>
}
interface SearchMatch { id: string; role: string; source?: 'tether'; kind?: string; time?: string; from_end: number; snippet: string }
// Finds words in the whole conversation (not only the loaded part). Tapping a result loads enough of the chat and scrolls to it.
export function SearchSheet({ api, pane, shell, onClose, onPick }: { api: Api; pane: Pane; shell: boolean; onClose: () => void; onPick: (match: SearchMatch, maxLimit: number) => void }) {
  const modal = useModal(true, onClose)
  const [query, setQuery] = useState(() => lastSearch.get(pane.id) ?? '')
  const [result, setResult] = useState<{ matches: SearchMatch[]; total: number; max_limit: number; query: string } | null>(null)
  const [error, setError] = useState('')
  const [previousQuery, setPreviousQuery] = useState(query)
  if (query !== previousQuery) {
    setPreviousQuery(query)
    if (!query.trim()) { setResult(null); setError('') }
  }
  useEffect(() => {
    lastSearch.set(pane.id, query)
    if (!query.trim()) return
    const abort = new AbortController()
    const timer = setTimeout(() => {
      api<{ matches: SearchMatch[]; total: number; max_limit: number }>(`search?session=${encodeURIComponent(pane.id)}&q=${encodeURIComponent(query.trim())}${shell ? '&mode=shell' : ''}`, undefined, abort.signal)
        .then(data => { setResult({ ...data, query: query.trim() }); setError('') }, failure => { if (!abort.signal.aborted) setError(errorText(failure)) })
    }, 250)
    return () => { clearTimeout(timer); abort.abort() }
  }, [api, pane.id, shell, query])
  const words = (result?.query ?? '').toLowerCase().split(/\s+/).filter(Boolean)
  const marked = (text: string) => {
    if (!words.length) return text
    const parts = text.split(new RegExp(`(${words.map(word => word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})`, 'ig'))
    return parts.map((part, index) => index % 2 ? <mark key={index}>{part}</mark> : part)
  }
  return <dialog {...modal} className="sheet search-sheet" aria-labelledby="search-title">
    <div className="sheet-heading"><h2 id="search-title">Search this chat</h2><button type="button" className="icon-button" aria-label="Close" onClick={onClose}><X /></button></div>
    <label className="search-field"><Search size={17} /><input type="search" autoFocus enterKeyHint="search" placeholder="Words to find" aria-label="Words to find" value={query} onChange={event => setQuery(event.target.value)} /></label>
    {error && <p className="live-empty" role="alert">Could not search: {error}</p>}
    {result && <p className="search-count" role="status">{result.total === 0 ? 'No messages found.' : `${result.total} ${result.total === 1 ? 'message' : 'messages'}${result.total > result.matches.length ? `, newest ${result.matches.length} shown` : ''}`}</p>}
    {result && !!result.matches.length && <ul className="search-results">{result.matches.map(match => <li key={match.id}>
      <button type="button" disabled={match.from_end > result.max_limit} onClick={() => onPick(match, result.max_limit)}>
        <small>{match.source === 'tether' ? 'Tether' : match.kind === 'advisor' ? 'Advisor' : match.kind === 'actions' ? 'Tools' : match.role === 'user' ? 'You' : 'Agent'}{match.time ? ` · ${since(Date.parse(match.time) / 1000)}` : ''}{match.from_end > result.max_limit ? ' · too far back to open' : ''}</small>
        <span>{marked(match.snippet)}</span>
      </button></li>)}</ul>}
  </dialog>
}
const lastSearch = new Map<string, string>()
