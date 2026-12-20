// Factory Floor acoustic & visual cue engine (WebAudio synthesizer, zero external audio assets).
// Plays distinct tones for blocked prompts, asks, completed tasks, shipped deploy crates, and stalled/sweep problems.
// Coalesces bursts within 600 ms so simultaneous updates never spam audio.

export type CueKind = 'blocked' | 'asks' | 'done' | 'deploy' | 'problem'

export interface SoundSpecItem {
  id: CueKind
  name: string
  sig: string
}

export const SOUND_SPEC: readonly SoundSpecItem[] = [
  { id: 'blocked', name: 'Blocked permission prompt', sig: 'Crisp double pulse (440 → 440 Hz)' },
  { id: 'asks', name: 'Asks you (Needs you: yes)', sig: 'Warm rising sonar (523 → 659 Hz)' },
  { id: 'done', name: 'Completed / Done', sig: 'Resolving major triad (523 → 659 → 784 Hz)' },
  { id: 'deploy', name: 'Shipped crate (DEPLOYED.md)', sig: 'Dock thud + warm confirming chord' },
  { id: 'problem', name: 'Stuck / Worktree finding', sig: 'Muted descending pair (494 → 370 Hz)' },
] as const

export interface SoundPrefs {
  master: boolean
  volume: number           // 10..100
  quietDuringLive: boolean
  events: Record<CueKind, boolean>
}

export interface AlertLogEntry {
  id: string
  at: number               // Unix ms
  kind: CueKind
  text: string
  taskId?: string
}

export const DEFAULT_SOUND_PREFS: SoundPrefs = {
  master: false,
  volume: 70,
  quietDuringLive: true,
  events: { blocked: true, asks: true, done: true, deploy: true, problem: true },
}

const STORAGE_KEY = 'tether-factory-sound.v1'
const COALESCE_MS = 600

export function loadSoundPrefs(): SoundPrefs {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (!raw) return { ...DEFAULT_SOUND_PREFS, events: { ...DEFAULT_SOUND_PREFS.events } }
    const parsed = JSON.parse(raw) as Partial<SoundPrefs>
    const volume = typeof parsed.volume === 'number' && Number.isFinite(parsed.volume)
      ? Math.max(10, Math.min(100, Math.round(parsed.volume))) : DEFAULT_SOUND_PREFS.volume
    return {
      master: Boolean(parsed.master),
      volume,
      quietDuringLive: parsed.quietDuringLive !== false,
      events: {
        blocked: parsed.events?.blocked !== false,
        asks: parsed.events?.asks !== false,
        done: parsed.events?.done !== false,
        deploy: parsed.events?.deploy !== false,
        problem: parsed.events?.problem !== false,
      },
    }
  } catch {
    return { ...DEFAULT_SOUND_PREFS, events: { ...DEFAULT_SOUND_PREFS.events } }
  }
}

export function saveSoundPrefs(prefs: SoundPrefs): void {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(prefs))
  } catch {
    /* private mode or disabled storage */
  }
}

let audioCtx: AudioContext | null = null
const lastCueAt = new Map<CueKind, number>()

function ensureAudio(): AudioContext | null {
  try {
    if (!audioCtx) {
      const Ctor = window.AudioContext || (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext
      if (!Ctor) return null
      audioCtx = new Ctor()
    }
    if (audioCtx.state === 'suspended') void audioCtx.resume().catch(() => undefined)
    return audioCtx
  } catch {
    return null
  }
}

/** Call inside a user click/tap handler to unlock WebAudio for subsequent live alerts. */
export function unlockFactoryAudio(): void {
  ensureAudio()
}

export interface PlayCueOptions {
  force?: boolean
  liveActive?: boolean
}

/** Synthesizes the acoustic cue when enabled. Returns true if audio played (or was attempted on force). */
export function playFactoryCue(kind: CueKind, prefs: SoundPrefs, opts: PlayCueOptions = {}): boolean {
  const now = Date.now()
  if (!opts.force) {
    if (!prefs.master || !prefs.events[kind]) return false
    if (prefs.quietDuringLive && opts.liveActive) return false
    if (now - (lastCueAt.get(kind) ?? 0) < COALESCE_MS) return false
  }
  lastCueAt.set(kind, now)

  const ctx = ensureAudio()
  if (!ctx) return false
  const t0 = ctx.currentTime + 0.015
  const vol = Math.max(0.05, Math.min(1, prefs.volume / 100)) * 0.24

  const tone = (freq: number, start: number, dur: number, type: OscillatorType = 'sine', peak = vol) => {
    const osc = ctx.createOscillator()
    const gain = ctx.createGain()
    osc.type = type
    osc.frequency.setValueAtTime(freq, t0 + start)
    gain.gain.setValueAtTime(0.0001, t0 + start)
    gain.gain.exponentialRampToValueAtTime(peak, t0 + start + 0.014)
    gain.gain.exponentialRampToValueAtTime(0.0001, t0 + start + dur)
    osc.connect(gain).connect(ctx.destination)
    osc.start(t0 + start)
    osc.stop(t0 + start + dur + 0.02)
  }

  if (kind === 'blocked') {
    tone(440, 0, 0.12, 'triangle', vol * 0.95)
    tone(440, 0.16, 0.14, 'triangle', vol * 0.95)
  } else if (kind === 'asks') {
    tone(523.25, 0, 0.14, 'sine', vol * 0.85)
    tone(659.25, 0.11, 0.18, 'sine', vol * 0.85)
  } else if (kind === 'done') {
    tone(523.25, 0, 0.12, 'sine', vol * 0.75)
    tone(659.25, 0.09, 0.14, 'sine', vol * 0.75)
    tone(783.99, 0.18, 0.22, 'sine', vol * 0.75)
  } else if (kind === 'deploy') {
    tone(145, 0, 0.15, 'triangle', vol * 1.1)
    tone(392, 0.07, 0.24, 'sine', vol * 0.65)
    tone(587.33, 0.09, 0.26, 'sine', vol * 0.65)
  } else if (kind === 'problem') {
    tone(493.88, 0, 0.15, 'triangle', vol * 0.75)
    tone(369.99, 0.13, 0.2, 'triangle', vol * 0.75)
  }
  return true
}
