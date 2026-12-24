import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { isAndroidBrowser } from './androidBrowser'
import { errorText } from './api'
import { playChime, prepareChime } from './sound'
import { stopSpeaking } from './speech'
import { reportVoice } from './voiceLog'

export type VoiceSource = 'browser' | 'server'

interface SpeechRecognizer {
  continuous: boolean
  interimResults: boolean
  lang: string
  maxAlternatives: number
  onresult: ((event: { results: ArrayLike<{ isFinal: boolean; [index: number]: { transcript: string } }> }) => void) | null
  onend: (() => void) | null
  onerror: ((event: { error: string }) => void) | null
  onaudiostart: (() => void) | null
  onsoundstart: (() => void) | null
  onspeechstart: (() => void) | null
  onnomatch: (() => void) | null
  start: () => void
  stop: () => void
  abort: () => void
}
type SpeechConstructor = new () => SpeechRecognizer
let speechOffUntil = 0
const SPEECH_OFF_MS = 5 * 60 * 1000
// A device whose speech service hears nothing twice uses the server voice for a day.
// One silent tap is not enough: a person may tap the mic and say nothing.
const SPEECH_DEAF_KEY = 'tether.speech-deaf-until'
const OLD_DEAF_KEY = 'tether.speechDeafUntil'
const SPEECH_DEAF_MS = 24 * 60 * 60 * 1000
const STRIKE_WINDOW_MS = 10 * 60 * 1000
let emptyStrikes = 0, lastStrikeAt = 0
const speechOff = () => { speechOffUntil = Date.now() + SPEECH_OFF_MS }
const AUDIO = { audio: { echoCancellation: true, noiseSuppression: true } }

// A recording that runs beside browser speech, so words that speech misses still reach the server voice.
interface Backup { stream: MediaStream; active: MediaRecorder; chunks: Blob[]; type?: string; label?: string; started: number; level: ReturnType<typeof watchForPause> }

interface DictationOptions {
  text: string
  setText: (text: string) => void
  chime: boolean
  handsFree?: boolean
  onHandsFreeDone?: () => void
  onFinished?: () => void
}

// Share browser speech and the recorder fallback between task and chat input.
export function useDictation({ text, setText, chime, handsFree, onHandsFreeDone, onFinished }: DictationOptions) {
  const [listening, setListening] = useState(false)
  const [preparing, setPreparing] = useState(false)
  const [transcribing, setTranscribing] = useState(false)
  const [source, setSource] = useState<VoiceSource | null>(null)
  const [seconds, setSeconds] = useState(0)
  const [error, setError] = useState('')
  // Set while a start waits for the chime or the microphone. A stop then cancels the start.
  const starting = useRef<{ cancelled: boolean } | null>(null)
  const recorder = useRef<MediaRecorder | null>(null)
  const stopSpeech = useRef<(() => void) | null>(null)
  const finalDraft = useRef<Promise<string> | null>(null)
  const converting = useRef<AbortController | null>(null)
  const cleanupRecording = useRef<(() => void) | null>(null)
  const rescuing = useRef(false)
  const disposed = useRef(false)
  const textNow = useRef(text)
  useLayoutEffect(() => { textNow.current = text }, [text])
  useEffect(() => {
    disposed.current = false
    return () => { disposed.current = true; cleanupRecording.current?.() }
  }, [])
  // Waits for one step of a start. The step may still end after a stop, so the caller checks cancelled then.
  async function prepare<T>(step: () => Promise<T>) {
    const start = { cancelled: false }
    let value: T | undefined, failure: unknown
    starting.current = start
    setSeconds(0); setPreparing(true)
    try { value = await step() } catch (error) { failure = error }
    if (starting.current === start) { starting.current = null; setPreparing(false) }
    return { value, failure, cancelled: start.cancelled || disposed.current }
  }
  const active = () => !!starting.current || !!stopSpeech.current || !!recorder.current
  function stop() {
    if (starting.current) {
      starting.current.cancelled = true; starting.current = null
      setPreparing(false); setSource(null); setError('')
    }
    stopSpeech.current?.()
    if (recorder.current && recorder.current.state !== 'inactive') recorder.current.stop()
  }
  async function toggle() {
    // The backup is closing, or the server converts the last dictation: a new one would race its text.
    if (rescuing.current || converting.current) return
    if (active()) { stop(); return }
    stopSpeaking()
    setError('')
    if (chime) { prepareChime(); if ((await prepare(playChime)).cancelled) return }
    const Recognition = speechConstructor()
    const android = isAndroidBrowser(navigator)
    let speechDeafUntil = 0
    try { localStorage.removeItem(OLD_DEAF_KEY) } catch { /* the first version marked a device for 7 days after one silent tap */ }
    try { speechDeafUntil = Number(localStorage.getItem(SPEECH_DEAF_KEY) || 0) } catch { /* use the in-memory cooldown */ }
    // Android cannot share the mic between SpeechRecognition and a backup MediaRecorder, and Android Chrome
    // SpeechRecognition frequently goes deaf (start audio stop nomatch end) in PWA/browser mode.
    // Pick one reliable source per attempt: record and convert on the server when MediaRecorder is available.
    if (Recognition && !(android && canServerRecord()) && Date.now() >= speechOffUntil && Date.now() >= speechDeafUntil) startSpeech(Recognition)
    else await startRecorder()
  }
  function startSpeech(Recognition: SpeechConstructor) {
    const android = isAndroidBrowser(navigator)
    const lang = navigator.language || 'en-US'
    const base = textNow.current.trimEnd()
    let finish: (text: string) => void = () => undefined
    const final = new Promise<string>(resolve => { finish = resolve })
    finalDraft.current = final
    void final.then(() => { if (finalDraft.current === final) finalDraft.current = null })
    let recognition: SpeechRecognizer
    let earlier = '', committed = '', interim = '', received = false, stopped = false, done = false, restarts = 0
    let failed = false, nomatch = false, emptyEnds = 0, offForError = false, stoppedAt = 0
    const trail: string[] = []
    const trace = (token: string) => { trail.push(token); if (trail.length > 24) trail.shift() }
    let pause: number | undefined
    const started = Date.now()
    // Desktop only: on phones a second mic user can make the system speech service deaf.
    // Only a backup that is already recording is used; one still waiting for the mic is closed when it arrives.
    let ready: Backup | null = null, keepBackup = false
    const backup = backupAllowed() ? openBackup() : null
    void backup?.then(found => { if (found && !done) ready = found })
    const join = (...parts: string[]) => parts.filter(Boolean).join(' ')
    const words = () => fixHinglish(join(earlier, committed, interim).replace(/(?<=\S) slash (?=\S)/gi, '/'))
    const detach = () => {
      recognition.onresult = null; recognition.onend = null; recognition.onerror = null
      recognition.onaudiostart = null; recognition.onsoundstart = null; recognition.onspeechstart = null; recognition.onnomatch = null
    }
    const cleanup = () => {
      done = true
      window.clearInterval(timer); window.clearTimeout(pause)
      stopSpeech.current = null; cleanupRecording.current = null
      if (recognition) { detach(); recognition.abort() }
      if (!keepBackup) void backup?.then(found => { if (found) closeBackup(found) })
    }
    const complete = (message?: string) => {
      if (done) return
      if (!received && !stopped && (failed || nomatch || emptyEnds >= 3)) { fallback(); return }
      // Only a real attempt turns speech off. A quick tap on and off is not one.
      if (!received && stopped) message = undefined
      // A real attempt: the person stopped after 3 s or more and no words came back.
      const empty = !received && stopped && stoppedAt - started >= 3000  // time to the tap, not to a late end
      const deaf = empty && !trail.includes('sound') && !trail.includes('speech')
      if (received) emptyStrikes = 0
      if (empty) {
        emptyStrikes = Date.now() - lastStrikeAt <= STRIKE_WINDOW_MS ? emptyStrikes + 1 : 1
        lastStrikeAt = Date.now()
      }
      const second = empty && emptyStrikes >= 2
      if (second) {
        emptyStrikes = 0
        // The in-memory rule also covers storage that cannot be read or written.
        speechOff()
        if (deaf) { try { localStorage.setItem(SPEECH_DEAF_KEY, String(Date.now() + SPEECH_DEAF_MS)) } catch { /* the in-memory rule holds */ } }
      }
      console.info('[dictation]', trail.join(' '))
      const spoken = words(), next = join(base, spoken)
      const mixed = !!spoken && hinglish(spoken)
      reportVoice({ kind: 'dictation', event: deaf ? 'deaf' : spoken ? 'ok' : 'empty', trail: trail.join(' '), ms: Date.now() - started, ...(mixed ? { detail: 'hinglish' } : {}) })
      let notice = message
      if (notice === undefined && !handsFree) {
        if (second && deaf) notice = `This device's speech service heard nothing twice, so Tether uses the server voice here for 24 hours. Tap the mic and speak again. (speech: ${trail.join(' ')})`
        else if (second) notice = `No speech heard twice, so Tether uses the server voice for 5 minutes. Tap the mic and speak again. (speech: ${trail.join(' ')})`
        else if (!spoken) notice = `No speech heard. Tap the mic and speak. (speech: ${trail.join(' ')})`
      }
      // Speech gave nothing after a real attempt or explicit failure (nomatch/error): convert the backup recording,
      // so words are never lost when audio was recorded.
      const kept = ready
      if (!received && kept && (failed || nomatch || !stopped || stoppedAt - started >= 1000)) {
        keepBackup = true
        cleanup(); setListening(false); setSource('server')
        void rescue(kept, notice)
        return
      }
      // Words came: show them now, then let the server convert the same audio. Parakeet takes the project word hints
      // (tmux, Tether, Codex); browser speech cannot, so it writes "t-marks" for tmux. English only: Parakeet is English,
      // and it turned Hinglish that Chrome wrote well into nonsense ("mujhe lagta hai" -> "Mujilakta has", 2026-11-15).
      if (spoken && kept && /^en\b/i.test(lang) && !mixed) {
        keepBackup = true
        cleanup(); setText(next); setListening(false); setSource('server')
        if (notice !== undefined) setError(notice)
        void refine(kept, spoken)
        return
      }
      cleanup(); setText(next); finish(next); setListening(false); setSource(null)
      if (notice !== undefined) setError(notice)
      onFinished?.()
      if (handsFree && spoken && next !== base) onHandsFreeDone?.()
    }
    const refine = async (found: Backup, spoken: string) => {
      const browser = join(base, spoken)
      // cancel runs on unmount: before the audio is ready it closes the backup, after it stops the server request.
      let cancelled = false, recorded: { audio: Blob; heard: boolean } | null = null
      const cancel = () => {
        cancelled = true; rescuing.current = false; cleanupRecording.current = null
        if (recorded) converting.current?.abort(); else { closeBackup(found); setSource(null) }
        finish(browser)
      }
      rescuing.current = true; cleanupRecording.current = cancel
      const seconds = (Date.now() - found.started) / 1000
      recorded = await finishBackup(found)
      if (cancelled) return
      rescuing.current = false  // toggle() waits while converting.current is set
      const begun = Date.now()
      // No level gate: browser speech heard words, so the audio has them even when the meter stayed under its threshold.
      const server = recorded.audio.size ? await serverText(recorded.audio, refineLimit(seconds)) : null
      if (cancelled) return
      if (!recorded.audio.size) setSource(null)
      if (cleanupRecording.current === cancel) cleanupRecording.current = null
      // Parakeet is English only. When it drops a Hindi word that the browser heard ("deploy kar do please" became
      // "Deploy Cardo please."), the browser text is closer to what was said.
      const foreign = !!server?.text && dropsHindi(spoken, server.text)
      const used = foreign ? 'hinglish' : server?.text ? 'server' : server?.late ? 'late' : 'browser'
      const next = server?.text && !foreign ? join(base, server.text.replace(/(?<=\S) slash (?=\S)/gi, '/')) : browser
      setText(next); finish(next)
      reportVoice({ kind: 'dictation', event: 'refine', trail: trail.join(' '), ms: Date.now() - begun,
        detail: `used=${used} browser=${spoken.split(/\s+/).length} server=${server?.text ? server.text.split(/\s+/).length : 0} audio=${seconds.toFixed(1)}s` })
      onFinished?.()
      if (handsFree && next !== base) onHandsFreeDone?.()
    }
    const rescue = async (found: Backup, notice: string | undefined) => {
      let cancelled = false
      const cancel = () => { cancelled = true; rescuing.current = false; cleanupRecording.current = null; closeBackup(found); setSource(null); finish(base) }
      rescuing.current = true; cleanupRecording.current = cancel
      const recorded = await finishBackup(found)
      if (cancelled) return
      rescuing.current = false
      if (cleanupRecording.current === cancel) cleanupRecording.current = null
      // The server drops silence itself; hands-free also needs the level, because its 8 s timer stops a silent tap.
      if (!recorded.audio.size || (handsFree && !recorded.heard)) {
        setSource(null); setText(base); finish(base)
        if (notice !== undefined) setError(notice)
        onFinished?.()
        return
      }
      const { text, ok } = await transcribeAudio(recorded.audio, base, recordingId(), found.label)
      reportVoice({ kind: 'dictation', event: 'rescue', trail: trail.join(' '), ms: Date.now() - (stoppedAt || started) })
      finish(text)
      if (handsFree && ok && text.trim() && text !== base) onHandsFreeDone?.()
    }
    const stop = () => {
      if (done || stopped) return
      trace('stop')
      stopped = true; stoppedAt = Date.now()
      recognition.stop()
      // Some browsers never fire onend after stop; finish with the words so far.
      window.clearTimeout(pause); pause = window.setTimeout(() => { trace('timeout'); complete() }, 1500)
    }
    const fallback = () => {
      // Empty ends with sound heard mean a quiet person, not a dead service.
      if ((emptyEnds >= 3 && !trail.includes('sound') && !trail.includes('speech')) || offForError) speechOff()
      console.info('[dictation] fallback', trail.join(' '))
      reportVoice({ kind: 'dictation', event: 'fallback', trail: trail.join(' '), ms: Date.now() - started })
      // Say why the slow server voice runs, so the next report shows the cause.
      setError(`Browser speech failed, so the server converts this (slower). (speech: ${trail.join(' ')})`)
      const kept = ready
      keepBackup = !!kept
      cleanup(); setListening(false)
      // A submit may already hold the speech promise. Resolve it with the recorder's final text.
      // The backup recording keeps running, so the words said before the failure are kept.
      void startRecorder(kept ?? undefined).then(() => {
        const next = finalDraft.current
        if (next && next !== final) void next.then(finish)
        else finish(base)
      })
    }
    const attach = () => {
      recognition.continuous = !android; recognition.interimResults = true
      recognition.lang = lang; recognition.maxAlternatives = 1
      recognition.onaudiostart = () => trace('audio')
      recognition.onsoundstart = () => trace('sound')
      recognition.onspeechstart = () => trace('speech')
      recognition.onnomatch = () => { trace('nomatch'); nomatch = true }
      recognition.onresult = event => {
        trace('r' + event.results.length)
        const finals: string[] = [], partials: string[] = []
        for (const result of Array.from(event.results)) (result.isFinal ? finals : partials).push(result[0].transcript.trim())
        committed = join(...finals); interim = join(...partials); received = true
        setText(join(base, words()))
        if (handsFree) { window.clearTimeout(pause); pause = window.setTimeout(stop, 1800) }
      }
      recognition.onend = () => {
        trace('end')
        if (done) return
        if (!received && !stopped) emptyEnds++
        if (!received && !stopped && (failed || nomatch || emptyEnds >= 3)) { fallback(); return }
        if (stopped || restarts >= (android ? 60 : 20)) { complete(); return }
        earlier = join(earlier, committed, interim); committed = ''; interim = ''; restarts++
        trace('restart')
        try { recognition.start(); trace('start') } catch {
          detach()
          trace('restart')
          try { recognition = new Recognition(); attach(); recognition.start(); trace('start') } catch { complete() }
        }
      }
      recognition.onerror = ({ error }) => {
        trace('e:' + error)
        if (error !== 'aborted' && error !== 'no-speech') failed = true  // a late start gives no-speech; 3 empty ends catch a dead service
        if (done || error === 'aborted' || error === 'no-speech') return
        if (received) { complete(); return }
        offForError = ['service-not-allowed', 'language-not-supported', 'audio-capture'].includes(error)
        if (error === 'not-allowed') { complete('Allow microphone access for this site, then try again.'); return }
        if (error === 'audio-capture') {
          complete('Could not start the microphone. Close other apps that use it, then try again.'); return
        }
        complete()
      }
    }
    const timer = window.setInterval(() => {
      const elapsed = Math.floor((Date.now() - started) / 1000)
      setSeconds(elapsed); if (elapsed >= 180) stop()
    }, 250)
    if (handsFree) pause = window.setTimeout(stop, 8000)
    stopSpeech.current = stop
    cleanupRecording.current = () => { cleanup(); setSource(null); finish(base) }
    setSeconds(0); setListening(true); setSource('browser')
    try { recognition = new Recognition(); attach(); recognition.start(); trace('start') } catch { fallback() }
  }
  async function startRecorder(adopt?: Backup) {
    const android = isAndroidBrowser(navigator)
    let stream: MediaStream
    let heardBefore = false
    if (adopt) { stream = adopt.stream; heardBefore = adopt.level?.stop() ?? false } else {
      const { value: opened, failure, cancelled } = await prepare(() => navigator.mediaDevices.getUserMedia(AUDIO))
      if (cancelled) { opened?.getTracks().forEach(track => track.stop()); return }
      if (!opened) {
        reportVoice({ kind: 'dictation', event: 'mic-error', detail: failure instanceof DOMException ? failure.name : '' })
        setSource(null)
        setError(failure instanceof DOMException && failure.name === 'NotAllowedError' ? 'Allow microphone access for this site, then try again.' : 'Could not start the microphone. Close other apps that use it, then try again.')
        return
      }
      stream = opened
    }
    if (disposed.current) { if (adopt) closeBackup(adopt); return }
    const label = stream.getAudioTracks()[0]?.label
    const type = adopt ? adopt.type : recorderType()
    let active: MediaRecorder
    try {
      active = adopt?.active ?? new MediaRecorder(stream, type ? { mimeType: type } : undefined)
    } catch {
      if (adopt) closeBackup(adopt); else stream.getTracks().forEach(track => track.stop())
      setSource(null)
      setError('Could not start the microphone. Close other apps that use it, then try again.')
      return
    }
    const chunks: Blob[] = adopt?.chunks ?? []
    const started = adopt?.started ?? Date.now()
    // Live text: about every 1.5 s, send the audio so far to the fast model and show its rough text in the box.
    // The accurate model replaces it after stop.
    const base = textNow.current.trimEnd()
    // One id per recording: the server converts finished sentences while the user speaks, so stop only waits for the rest.
    const recording = recordingId()
    let finish: (text: string) => void = () => undefined
    const final = new Promise<string>(resolve => { finish = resolve })
    finalDraft.current = final
    void final.then(() => { if (finalDraft.current === final) finalDraft.current = null })
    const show = (text: string) => setText(`${base}${base && text ? ' ' : ''}${text}`)
    let asking = false, askedAt = 0, done = false
    const askLive = async () => {
      // Wait for 2 s of audio, then ask at most every 1.5 s. Cancel a slow request so the next one can go.
      if (asking || done || Date.now() - started < 2000 || Date.now() - askedAt < 1500) return
      asking = true; askedAt = Date.now()
      const slow = new AbortController(), cancel = window.setTimeout(() => slow.abort(), 8000)
      try {
        const audio = new Blob(chunks, { type: active.mimeType || type || 'audio/webm' })
        const response = await fetch('/mobile/api/transcribe', { method: 'POST', body: audio, credentials: 'same-origin', signal: slow.signal, headers: { 'X-Codex-Mobile': '1', 'X-Live': '1', 'X-Recording': recording, 'Content-Type': audio.type } })
        const data = response.ok ? await response.json() as { text?: string } : {}
        if (!done && data.text) show(data.text.trim())
      } catch { /* live text is a preview; the final pass still runs */ } finally { window.clearTimeout(cancel); asking = false }
    }
    const timer = window.setInterval(() => { const elapsed = Math.floor((Date.now() - started) / 1000); setSeconds(elapsed); if (elapsed >= 180 && active.state !== 'inactive') active.stop() }, 250)
    active.ondataavailable = event => { if (event.data.size) { chunks.push(event.data); if (active.state === 'recording') void askLive() } }
    active.onstop = () => {
      const stopped = Date.now()
      done = true
      cleanupRecording.current = null
      window.clearInterval(timer); stream.getTracks().forEach(track => track.stop()); recorder.current = null; setListening(false)
      const heard = pause?.stop() ?? true
      const audio = new Blob(chunks, { type: active.mimeType || type || 'audio/webm' })
      if (!heard) { setSource(null); setText(base); finish(base); return }
      if (Date.now() - started < 600 || !audio.size) { setSource(null); setText(base); setError('Tap the mic, speak, then tap stop.'); finish(base); return }
      void transcribeAudio(audio, base, recording, label, android).then(({ text, ok }) => {
        reportVoice({ kind: 'dictation', event: 'recorder', ms: Date.now() - stopped, ...(android ? { detail: 'android' } : {}) })
        if (ok && text.trim() && text !== base) emptyStrikes = 0  // words came back, so the next silent tap is a first one
        finish(text)
        // Send at once; submit still waits for this final text. Rough text after a failure waits for the person to check it.
        if (pause && ok && text.trim() && text !== base) onHandsFreeDone?.()
      })
    }
    const pause = handsFree ? watchForPause(stream, () => { if (active.state !== 'inactive') active.stop() }, heardBefore) : null
    cleanupRecording.current = () => {
      done = true
      active.onstop = null
      active.ondataavailable = null
      window.clearInterval(timer); pause?.stop()
      if (active.state !== 'inactive') active.stop()
      stream.getTracks().forEach(track => track.stop()); recorder.current = null
      setSource(null)
      finish(base)
    }
    recorder.current = active
    if (active.state === 'inactive') active.start(1000)
    setSeconds(Math.floor((Date.now() - started) / 1000)); setListening(true); setSource('server')
  }
  // Returns the new draft; ok is false when the accurate text did not come and the box keeps the rough live text.
  // The server answers within about 25 s (transcribe_worker.py FINAL_BUDGET); 60 s means something is wrong.
  async function transcribeAudio(audio: Blob, base: string, recording: string, label: string | undefined, hinglish = false): Promise<{ text: string; ok: boolean }> {
    setTranscribing(true); setSource('server')
    const cancel = new AbortController()
    converting.current = cancel
    let late = false
    const limit = window.setTimeout(() => { late = true; cancel.abort() }, 60000)
    try {
      const headers: Record<string, string> = { 'X-Codex-Mobile': '1', 'X-Recording': recording, 'Content-Type': audio.type }
      if (hinglish) headers['X-Hinglish'] = '1'
      const response = await fetch('/mobile/api/transcribe', { method: 'POST', body: audio, credentials: 'same-origin', signal: cancel.signal, headers })
      if (!response.headers.get('content-type')?.includes('application/json')) throw new Error('Sign in again, then try the mic.')
      const data = await response.json() as { text?: string; error?: string }
      if (!response.ok) throw new Error(data.error || 'Voice-to-text failed.')
      const text = (data.text ?? '').trim()
      if (!text) { setText(base); setError(label ? `No speech heard on ${label}. Check the mic or choose another input, then try again.` : 'No speech heard. Tap the mic and speak.'); return { text: base, ok: true } }
      const next = `${base}${base ? ' ' : ''}${text}`
      setText(next)
      return { text: next, ok: true }
    } catch (failure) {
      if (late) setError('Voice-to-text took too long. The box has the rough text: check it, then send.')
      else if (!cancel.signal.aborted) setError(`${errorText(failure)} The box has the rough text: check it, then send.`)
      return { text: textNow.current, ok: false }
    } finally { window.clearTimeout(limit); converting.current = null; setTranscribing(false); setSource(null); onFinished?.() }
  }
  // The server text of audio, or '' when it is empty, fails or takes longer than ms (late: true). The box keeps the
  // browser text then. The mic button cancels it, like any conversion.
  async function serverText(audio: Blob, ms: number): Promise<{ text: string; late: boolean }> {
    setTranscribing(true); setSource('server')
    const cancel = new AbortController()
    converting.current = cancel
    let late = false
    const limit = window.setTimeout(() => { late = true; cancel.abort() }, ms)
    try {
      const response = await fetch('/mobile/api/transcribe', { method: 'POST', body: audio, credentials: 'same-origin', signal: cancel.signal, headers: { 'X-Codex-Mobile': '1', 'X-Recording': recordingId(), 'Content-Type': audio.type } })
      if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) return { text: '', late }
      const data = await response.json() as { text?: string }
      return { text: (data.text ?? '').trim(), late }
    } catch { return { text: '', late } } finally { window.clearTimeout(limit); converting.current = null; setTranscribing(false); setSource(null) }
  }
  const canRecord = !!speechConstructor() || canServerRecord()
  return {
    // A start counts as listening, so each mic button shows Stop from the first tap.
    listening: listening || preparing, preparing, transcribing, source, seconds, error, setError, canRecord,
    active,
    toggle,
    cancelConverting: () => converting.current?.abort(),
    stop,
    finalText: () => finalDraft.current,
  }
}

function speechConstructor() {
  const speech = window as unknown as { SpeechRecognition?: SpeechConstructor; webkitSpeechRecognition?: SpeechConstructor }
  return speech.SpeechRecognition ?? speech.webkitSpeechRecognition
}

function recorderType() {
  return ['audio/webm;codecs=opus', 'audio/ogg;codecs=opus', 'audio/mp4'].find(kind => MediaRecorder.isTypeSupported(kind))
}

// Common Hindi and Urdu words as browser speech writes them in Latin letters. None is a common English word,
// so two different ones mark Hinglish or Urdu speech; one alone ("ke", "bhai") can be a name.
const HINDI_WORDS = new Set(('hai hain nahi nahin kar karo kare karna karne karke karte karta kariye kijiye mujhe mera meri mere '
  + 'tum tumhe aap yeh woh kya kyun kyunki kaise kaun kahan yahan wahan aur ko ki ke ka mein bhai abhi phir tak thoda bahut '
  + 'bohat lekin magar agar hua hui ho hoga tha thi gaya gayi raha rahi rahe jana dena lena liye chahiye dobara bolo wala '
  + 'wali accha acha theek thik haan sab kuch kal aaj bhi toh ek dein matlab pehle sirf jaldi wapas usko isko unko apna apni').split(' '))

function latinWords(text: string) {
  return text.toLowerCase().split(/[^a-z]+/).filter(Boolean)
}

// The number of different Hindi or Urdu words in text.
export function hindiWords(text: string) {
  return new Set(latinWords(text).filter(word => HINDI_WORDS.has(word))).size
}

// Browser speech writes some project words as Hindi words when the sentence is Hinglish (2026-11-15 voice test):
// "teetar" for Tether, "belt check" for build check, "Bagh fix" for bug fix, "Pyar banana" for PR banana.
// Each fix needs a Hindi word in the text and, where the Hindi word is real ("bagh" is tiger), a work word next to it.
const HINGLISH_FIXES: [RegExp, string][] = [
  [/\b(?:teetar|teeter|titar)\b/gi, 'Tether'],
  [/\bbelt(?= (?:check|kar|karo|chala|chalao|banao|fail|pass)\b)/gi, 'build'],
  [/\bbagh(?= (?:fix|report|kar|karo|karna)\b)/gi, 'bug'],
  [/\bpyar(?= (?:banana|bana|banao|raise|review|merge|open|kholo|bhejo|bhej)\b)/gi, 'PR'],
]

export function fixHinglish(text: string) {
  return hindiWords(text) ? HINGLISH_FIXES.reduce((fixed, [find, word]) => fixed.replace(find, word), text) : text
}

export function hinglish(text: string) {
  return /[\u0900-\u097F\u0600-\u06FF]/.test(text) || hindiWords(text) >= 2  // Devanagari or Urdu script, or two different words
}

// True when the server text lost a Hindi word that the browser text has.
export function dropsHindi(browser: string, server: string) {
  const heard = new Set(latinWords(server))
  return latinWords(browser).some(word => HINDI_WORDS.has(word) && !heard.has(word))
}

// How long the box waits for the server text before it keeps the browser text. Parakeet converts 3 s of speech in
// about 1.5 s on a busy server (2026-11-15); longer speech takes longer. A send waits for this too, so it stays short.
export function refineLimit(seconds: number) {
  return Math.min(8000, 3000 + seconds * 150)
}

function recordingId() {
  return crypto.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`
}

function canServerRecord() {
  return typeof MediaRecorder !== 'undefined' && !!navigator.mediaDevices?.getUserMedia
}

function backupAllowed() {
  const agent = navigator.userAgent
  // iPadOS reports a Mac user agent; touch points tell it apart.
  const touchMac = /Macintosh/.test(agent) && (navigator.maxTouchPoints ?? 0) > 1
  return !isAndroidBrowser(navigator) && !/iPhone|iPad|iPod/i.test(agent) && !touchMac && canServerRecord()
}

async function openBackup(): Promise<Backup | null> {
  let stream: MediaStream | undefined, active: MediaRecorder | undefined, level: ReturnType<typeof watchForPause> = null
  try {
    stream = await navigator.mediaDevices.getUserMedia(AUDIO)
    const type = recorderType()
    active = new MediaRecorder(stream, type ? { mimeType: type } : undefined)
    const chunks: Blob[] = []
    active.ondataavailable = event => { if (event.data.size) chunks.push(event.data) }
    active.start(1000)
    level = watchForPause(stream)
    return { stream, active, chunks, type, label: stream.getAudioTracks()[0]?.label, started: Date.now(), level }
  } catch {
    // Browser speech still runs; only the backup is missing. Release what was opened.
    try { if (active && active.state !== 'inactive') active.stop() } catch { /* already stopped */ }
    level?.stop()
    stream?.getTracks().forEach(track => track.stop())
    return null
  }
}

function closeBackup(backup: Backup) {
  backup.active.ondataavailable = null; backup.active.onstop = null
  if (backup.active.state !== 'inactive') backup.active.stop()
  backup.level?.stop()
  backup.stream.getTracks().forEach(track => track.stop())
}

// Stop the backup, wait for its last chunk, and return the audio and whether the mic level showed speech.
function finishBackup(backup: Backup): Promise<{ audio: Blob; heard: boolean }> {
  return new Promise(resolve => {
    const done = () => {
      backup.active.onstop = null
      const heard = backup.level?.stop() ?? true
      backup.stream.getTracks().forEach(track => track.stop())
      resolve({ audio: new Blob(backup.chunks, { type: backup.active.mimeType || backup.type || 'audio/webm' }), heard })
    }
    if (backup.active.state === 'inactive') { done(); return }
    backup.active.onstop = done
    backup.active.stop()
  })
}

// Listen to the mic level. After speech, 1.8 s of quiet calls done. No speech in the first 8 s also calls done.
// Without done, it only tracks the level. stop() returns whether any speech was heard.
function watchForPause(stream: MediaStream, done?: () => void, heardBefore = false) {
  const Context = window.AudioContext ?? (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext
  if (!Context) return null
  const context = new Context()
  let analyser: AnalyserNode
  try {
    analyser = context.createAnalyser()
    analyser.fftSize = 1024
    context.createMediaStreamSource(stream).connect(analyser)
  } catch (failure) { void context.close(); throw failure }
  const samples = new Float32Array(analyser.fftSize)
  const started = Date.now()
  let heard = heardBefore, quietSince = Date.now(), floor = 0.01
  const timer = window.setInterval(() => {
    analyser.getFloatTimeDomainData(samples)
    const level = Math.sqrt(samples.reduce((sum, value) => sum + value * value, 0) / samples.length)
    // The room noise level, learned in the first half second.
    if (Date.now() - started < 500) { floor = Math.max(floor, level); return }
    const speech = level > Math.max(0.02, floor * 2.5)
    if (speech) { heard = true; quietSince = Date.now() }
    if (done && (heard ? Date.now() - quietSince > 1800 : Date.now() - started > 8000)) done()
  }, 100)
  let closed = false
  return { stop: () => { window.clearInterval(timer); if (!closed) { closed = true; void context.close() } return heard } }
}
