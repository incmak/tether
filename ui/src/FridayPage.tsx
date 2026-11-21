// The Friday page (More › Friday): the thinking chat in full, the notes Friday holds, and earlier thinking chats.
// Friday speaks a short form of each Claude reply; this page shows all of it (Mak, design Q8 and Q11).
import { useEffect, useRef, useState, type ComponentProps } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { Phone, X } from 'lucide-react'
import { errorText, type Api } from './api'
import { ASSISTANT } from './assistant'
import { useHeldNotes } from './fridayNotes'
import { busy, useThinkChats, withoutSpeak, type ThinkChat, type ThinkTurn } from './fridayThink'
import { useModal } from './hooks'
import { RetryButton } from './Retry'
import { agoLabel } from './tasks'
import './FridayPage.css'

const STATE_LABEL: Record<ThinkChat['state'], string> = {
  starting: 'Starting Claude…', thinking: 'Claude is thinking…', ready: 'Your turn', failed: 'Stopped', closed: 'Closed',
}
const now = () => Date.now() / 1000
const Link = ({ href, children }: ComponentProps<'a'>) => <a href={href} target="_blank" rel="noreferrer noopener">{children}</a>

export function FridayPage({ api, calling, onCall, onClose }: { api: Api; calling: boolean; onCall: () => void; onClose: () => void }) {
  const modal = useModal(true, onClose, undefined, { view: 'friday' })
  const { list, error, reload } = useThinkChats(api)
  const notes = useHeldNotes(api)
  const open = list?.chats.find(chat => chat.id === list.open)
  const earlier = list?.chats.filter(chat => chat.id !== list.open) ?? []
  return <dialog {...modal} className="friday-page" aria-labelledby="friday-page-title">
    <div className="friday-glow" aria-hidden="true" />
    <header className="friday-head">
      <button type="button" className="icon-button" aria-label="Close Friday page" onClick={onClose}><X size={20} aria-hidden="true" /></button>
      <h2 id="friday-page-title">{ASSISTANT}</h2>
      <button type="button" className="friday-call" onClick={onCall}><Phone size={16} aria-hidden="true" />{calling ? 'Back to the call' : `Call ${ASSISTANT}`}</button>
    </header>
    <div className="friday-body">
      <section className="friday-section" aria-labelledby="friday-think-title">
        <h3 id="friday-think-title">Thinking with Claude</h3>
        {!list ? (error
          ? <p className="friday-problem" role="alert">{error} <RetryButton onRetry={() => reload()} note={false} /></p>
          : <p className="friday-quiet" role="status">Loading…</p>)
          : open ? <OpenChat api={api} chat={open} onChanged={() => void reload()} />
          : <p className="friday-quiet">No thinking chat is open. On a call, ask {ASSISTANT} to think something through with Claude. {ASSISTANT} asks first, then passes on what you say.</p>}
        {list && error && <p className="friday-problem" role="alert">Could not refresh: {error}</p>}
      </section>

      {notes.topics.length > 0 && <section className="friday-section" aria-labelledby="friday-held-title">
        <h3 id="friday-held-title">Held notes</h3>
        <ul className="friday-held">
          {notes.topics.map(topic => {
            const draft = topic.draft
            const latest = draft?.revisions[draft.revisions.length - 1]
            return <li key={topic.id}>
              <h4>{topic.title}{topic.chat && <span> for {topic.chat}</span>}</h4>
              <ol>{topic.notes.map(note => <li key={`${note.at}-${note.text}`}>{note.text}</li>)}</ol>
              {draft?.state === 'ready' && latest && <p className="friday-quiet">Prompt ready, version {latest.rev}.</p>}
              {draft?.state === 'drafting' && <p className="friday-quiet">Writing the prompt…</p>}
            </li>
          })}
        </ul>
      </section>}

      {earlier.length > 0 && <section className="friday-section" aria-labelledby="friday-earlier-title">
        <h3 id="friday-earlier-title">Earlier</h3>
        <ul className="friday-earlier">
          {earlier.map(chat => <li key={chat.id}>
            <details>
              <summary><b>{chat.title}</b><small>{chat.state === 'failed' ? 'Stopped' : 'Closed'} {agoLabel(chat.closed_at ?? chat.updated, now())} · {chat.turns.length} {chat.turns.length === 1 ? 'turn' : 'turns'}</small></summary>
              {chat.error && <p className="friday-problem">{chat.error}</p>}
              <Turns turns={chat.turns} working={false} />
            </details>
          </li>)}
        </ul>
      </section>}
    </div>
  </dialog>
}

function OpenChat({ api, chat, onChanged }: { api: Api; chat: ThinkChat; onChanged: () => void }) {
  const [arming, setArming] = useState(false)
  const [closing, setClosing] = useState(false)
  const [problem, setProblem] = useState('')
  const disarm = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  useEffect(() => () => clearTimeout(disarm.current), [])
  const close = async () => {
    if (!chat.chat) return
    // Closing ends the Claude chat, so the first tap only arms it. The text stays readable under Earlier.
    if (!arming) { setArming(true); clearTimeout(disarm.current); disarm.current = setTimeout(() => setArming(false), 5000); return }
    clearTimeout(disarm.current); setArming(false); setClosing(true); setProblem('')
    try { await api('friday-think/close', { id: chat.id, pane: chat.chat.pane, thread: chat.chat.thread }); onChanged() }
    catch (failure) { setProblem(errorText(failure)) }
    finally { setClosing(false) }
  }
  return <article className="friday-chat" aria-labelledby={`friday-chat-${chat.id}`}>
    <div className="friday-chat-head">
      <div>
        <h4 id={`friday-chat-${chat.id}`}>{chat.title}</h4>
        <p className="friday-meta">
          <span className="friday-state" data-state={chat.state} role="status">{STATE_LABEL[chat.state]}</span>
          <span>Started {agoLabel(chat.started, now())}</span>
          {chat.context && <span>About {chat.context}</span>}
        </p>
      </div>
      {chat.chat && <button type="button" className={arming ? 'friday-close armed' : 'friday-close'} disabled={closing} onClick={() => void close()}>
        {closing ? 'Closing…' : arming ? 'Tap again to close' : 'Close chat'}
      </button>}
    </div>
    {chat.error && <p className="friday-problem" role="alert">{chat.error}</p>}
    {problem && <p className="friday-problem" role="alert">{problem}</p>}
    {chat.turns.length ? <Turns turns={chat.turns} working={busy(chat)} />
      : <p className="friday-quiet">{busy(chat) ? 'Claude starts in about a minute. Your first words go to it then.' : 'No turns yet.'}</p>}
    <p className="friday-folder">Claude’s files: <code>{chat.folder}</code></p>
  </article>
}

function Turns({ turns, working }: { turns: ThinkTurn[]; working: boolean }) {
  return <ol className="friday-turns">
    {turns.map((turn, index) => <li key={turn.n}>
      <p className="friday-you"><span className="friday-who">You</span>{turn.skill && <code>{turn.skill}</code>} {turn.said}</p>
      {turn.reply ? <div className="friday-claude">
        <span className="friday-who">Claude</span>
        <ReactMarkdown remarkPlugins={[remarkGfm]} skipHtml components={{ a: Link }}>{withoutSpeak(turn.reply)}</ReactMarkdown>
      </div>
        : <p className="friday-claude friday-quiet">{working && index === turns.length - 1 ? <span className="friday-dots">Claude is thinking</span> : 'No reply.'}</p>}
    </li>)}
  </ol>
}
