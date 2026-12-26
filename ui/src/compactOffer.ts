import type { ChatMessage, Footer } from './api'

// After an hour away the agent's prompt cache is gone, so the next message re-reads the whole chat. Idea from T3 Code
// ("When you return"); below 100K tokens a re-read is cheap and compacting mostly loses context.
const IDLE_MS = 60 * 60_000
const MIN_TOKENS = 100_000

/** The offer for a long chat that sat idle, or null. key names this stretch of idle time, so a hidden offer stays hidden. */
export function compactOffer(messages: Pick<ChatMessage, 'time'>[], context: Footer['context'], now = Date.now()) {
  if (!context) return null
  // Claude's status line has only a percentage. Half of its smallest window (200K) is the same 100K.
  if (context.tokens != null ? context.tokens < MIN_TOKENS : context.percent < 50) return null
  const last = [...messages].reverse().find(message => message.time)?.time
  const idle = last ? now - Date.parse(last) : NaN
  if (!(idle >= IDLE_MS)) return null
  const hours = Math.floor(idle / 3_600_000)
  return { key: last as string, idle: hours < 48 ? `Idle for ${hours} h` : `Idle for ${Math.floor(hours / 24)} days`,
    size: context.tokens != null ? `${Math.round(context.tokens / 1000)}K tokens` : `${Math.round(context.percent)}% full` }
}
