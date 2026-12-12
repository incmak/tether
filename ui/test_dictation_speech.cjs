// Real dictation hook with fake audio and API calls. No terminal writes.
const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')
function load(file, imports, globals = {}) {
  const exports = {}
  runInNewContext(ts.transpileModule(readFileSync(`src/${file}`, 'utf8'), { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
  } }).outputText, {
    exports, Error, Blob, AbortController, DOMException, ...globals,
    require(name) {
      if (name in imports) return imports[name]
      if (['react/jsx-runtime', 'lucide-react'].includes(name)) return require(name)
      throw new Error(`Unexpected import: ${name}`)
    },
  })
  return exports
}
function harness() {
  let cursor = 0, effects = []
  const slots = [], cleanups = []
  const hooks = {
    useState(initial) {
      const id = cursor++
      if (!(id in slots)) slots[id] = typeof initial === 'function' ? initial() : initial
      return [slots[id], value => { slots[id] = typeof value === 'function' ? value(slots[id]) : value }]
    },
    useRef(initial) { const id = cursor++; return slots[id] ??= { current: initial } },
    useMemo(fn, deps) {
      const id = cursor++, old = slots[id]
      if (!old || deps.some((dep, at) => dep !== old.deps[at])) slots[id] = { deps, value: fn() }
      return slots[id].value
    },
    useEffect(fn, deps) {
      const id = cursor++, old = slots[id]
      if (!old || deps.some((dep, at) => dep !== old[at])) {
        slots[id] = deps; effects.push(() => { cleanups[id]?.(); cleanups[id] = fn() })
      }
    },
  }
  hooks.useLayoutEffect = hooks.useEffect
  return {
    hooks,
    render(fn) { cursor = 0; const result = fn(); const pending = effects; effects = []; pending.forEach(fn => fn()); return result },
    unmount() { cleanups.forEach(fn => fn?.()) },
  }
}
const flush = async () => { for (let i = 0; i < 12; i++) await Promise.resolve() }
const deferred = () => { let resolve; const promise = new Promise(ok => { resolve = ok }); return { promise, resolve } }
function environment(label = '') {
  let now = 0, nextTimer = 1
  const timers = new Map(), records = [], calls = [], streams = [], storage = new Map()
  const response = text => ({ ok: true, headers: { get: () => 'application/json' }, json: async () => ({ text }) })
  const env = { calls, records, streams, timers, result: '', focus: 0, chimes: [], spoken: 0, fine: true, logs: [], voiceReports: [] }
  const stream = () => {
    const track = { label, stops: 0, stop() { this.stops++ } }
    const value = { track, getAudioTracks: () => [track], getTracks: () => [track] }
    streams.push(value); return value
  }
  class Recorder {
    static isTypeSupported() { return true }
    constructor(stream, options) { this.stream = stream; this.mimeType = options.mimeType; this.state = 'inactive'; records.push(this) }
    start() { this.state = 'recording' }
    data() { this.ondataavailable?.({ data: new Blob(['audio']) }) }
    stop() { assert.notEqual(this.state, 'inactive'); this.state = 'inactive'; queueMicrotask(() => this.onstop?.()) }
  }
  const setTimer = (fn, ms) => { const id = nextTimer++; timers.set(id, { fn, ms }); return id }
  env.globals = {
    console: { info: (...args) => env.logs.push(args) },
    Date: { now: () => now }, crypto: { randomUUID: () => 'fake-recording' }, MediaRecorder: Recorder,
    navigator: { mediaDevices: { getUserMedia: async () => env.acquire ? env.acquire.promise : stream() } },
    window: { setInterval: setTimer, setTimeout: setTimer, clearInterval: id => timers.delete(id), clearTimeout: id => timers.delete(id) },
    matchMedia: () => ({ matches: env.fine }), localStorage: { getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, String(value)), removeItem: key => storage.delete(key) },
    fetch: async (path, options) => {
      if (path === '/mobile/api/voice-log') { env.voiceReports.push({ ...JSON.parse(options.body), options }); return { ok: true } }
      calls.push({ path, options })
      if (options.headers['X-Live']) return response('rough preview')
      if (env.failure) throw env.failure
      if (env.delayed) return new Promise((resolve, reject) => {
        env.delayed.promise.then(text => resolve(response(text)))
        options.signal.addEventListener('abort', () => reject(new DOMException('Cancelled', 'AbortError')))
      })
      return response(env.result)
    },
  }
  env.advance = ms => { now += ms }
  env.stream = stream
  return env
}
function setup(env, options = {}) {
  const h = harness()
  let text = options.text || '', done = 0
  // Each setup loads a fresh module, so the speech cooldown is independent per case.
  const { useDictation } = load('useDictation.ts', {
    react: h.hooks, './androidBrowser': load('androidBrowser.ts', {}), './api': { errorText: error => error.message },
    './sound': { prepareChime: () => env.chimes.push('prepare'), playChime: async () => env.chimes.push('play') },
    './speech': { stopSpeaking: () => env.spoken++ },
    './voiceLog': load('voiceLog.ts', {}, env.globals),
  }, env.globals)
  const props = { text, setText: next => { text = next }, chime: false, onHandsFreeDone: () => done++, onFinished: () => env.focus++, ...options }
  return { h, useDictation, render: () => h.render(() => useDictation({ ...props, text })), text: () => text, done: () => done }
}
// Default: a phone, where speech runs alone. Desktop cases pass DESKTOP_UA and also get the backup recording.
const PHONE_UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)', DESKTOP_UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/157.0.0.0'
function speechEnvironment({ webkit = false, language = 'en-GB', userAgent = PHONE_UA } = {}) {
  const env = environment()
  env.recognitions = []
  class Recognition {
    constructor() { env.recognitions.push(this); this.starts = 0; this.stops = 0; this.aborts = 0 }
    start() { this.starts++; if (this.failStart || env.failStart) throw new Error('Cannot restart') }
    stop() { this.stops++; queueMicrotask(() => this.onend?.()) }
    abort() { this.aborts++; queueMicrotask(() => this.onerror?.({ error: 'aborted' })) }
    result(...parts) { this.onresult?.({ results: parts.map(([transcript, isFinal]) => ({ 0: { transcript }, isFinal })) }) }
    error(error) { this.onerror?.({ error }) }
    end() { this.onend?.() }
  }
  env.globals.window[webkit ? 'webkitSpeechRecognition' : 'SpeechRecognition'] = Recognition
  env.globals.navigator.language = language
  env.globals.navigator.userAgent = userAgent
  env.fire = ms => {
    const found = [...env.timers.entries()].filter(([, timer]) => timer.ms === ms)
    assert(found.length, `No ${ms} ms timer`)
    for (const [id, timer] of found) {
      if (ms !== 250) env.timers.delete(id)
      timer.fn()
    }
  }
  return env
}
async function main() {
  for (const fetch of [() => { throw new Error('Offline') }, async () => { throw new Error('Offline') }, async () => ({ ok: false, status: 429 })]) {
    const { reportVoice } = load('voiceLog.ts', {}, { navigator: { userAgent: 'test' }, fetch })
    assert.doesNotThrow(() => reportVoice({ kind: 'dictation', event: 'empty' }))
    await flush()
  }
  console.log('Voice log: synchronous errors, rejected requests and HTTP failures stay silent pass')
  for (const webkit of [false, true]) {
    const env = speechEnvironment({ webkit, language: webkit ? '' : 'en-GB' })
    const s = setup(env, { text: 'Existing draft ', chime: true })
    assert.equal(s.render().canRecord, true)
    await s.render().toggle()
    const speech = env.recognitions[0], final = s.render().finalText()
    assert(speech, 'Use browser speech before MediaRecorder')
    assert.equal(speech.continuous, true); assert.equal(speech.interimResults, true)
    assert.equal(speech.lang, webkit ? 'en-US' : 'en-GB'); assert.equal(speech.maxAlternatives, 1)
    assert.deepEqual(env.chimes, ['prepare', 'play']); assert.equal(env.spoken, 1)
    assert(s.render().listening && s.render().active()); assert.equal(s.render().transcribing, false); assert.equal(s.render().source, 'browser')
    speech.result([' src ', true], ['slash App.tsx', false])
    assert.equal(s.text(), 'Existing draft src/App.tsx')
    speech.result([' src SLASH App.tsx ', true], [' and tests ', false])
    assert.equal(s.text(), 'Existing draft src/App.tsx and tests')
    env.advance(2250); env.fire(250); assert.equal(s.render().seconds, 2)
    if (webkit) await s.render().toggle()
    else s.render().stop()
    assert.equal(s.render().transcribing, false)
    assert.equal(await final, 'Existing draft src/App.tsx and tests')
    assert.equal(s.render().transcribing, false); assert.equal(s.render().listening, false)
    assert.equal(s.render().active(), false); assert.equal(s.render().finalText(), null)
    assert.equal(env.voiceReports.length, 1)
    const report = env.voiceReports[0]
    assert.equal(report.kind, 'dictation'); assert.equal(report.event, 'ok'); assert.equal(report.ms, 2250)
    assert.equal(report.trail, 'start r2 r2 stop end'); assert.equal(report.ua, `${env.globals.navigator.userAgent} [unknown]`)
    assert.equal(report.options.keepalive, true); assert.equal(report.options.credentials, 'same-origin')
    assert.equal(report.options.headers['X-Codex-Mobile'], '1'); assert.equal(report.options.headers['Content-Type'], 'application/json')
    assert(!('text' in report)); assert(!('audio' in report))
    assert.equal(env.calls.length, 0); assert.equal(env.records.length, 0)
    assert.equal(env.timers.size, 0); assert.equal(env.focus, 1); assert.equal(s.done(), 0)
    speech.end(); assert.equal(env.focus, 1)
  }
  console.log('Speech: standard/WebKit setup, interim streaming, append, slash tidy, stop/toggle and instant final text without fetch pass')

  // Android Chrome (phone and tablet desktop-site mode): mic cannot be shared and browser speech goes deaf,
  // so Android picks one source per attempt — server voice (MediaRecorder -> /mobile/api/transcribe) — without opening SpeechRecognition.
  const androidUA = 'Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Mobile Safari/537.36'
  for (const [name, nav] of [
    ['Android phone', { userAgent: androidUA, language: 'en-IN' }],
    ['Android tablet desktop-site', { userAgent: 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/158.0.0.0 Safari/537.36', platform: 'Linux armv81', language: 'en-IN' }],
    ['Android client hint', { userAgent: 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/158.0.0.0 Safari/537.36', userAgentData: { platform: 'Android' }, language: 'en-IN' }],
  ]) {
    const env = speechEnvironment({ userAgent: nav.userAgent, language: nav.language })
    if (nav.platform) env.globals.navigator.platform = nav.platform
    if (nav.userAgentData) env.globals.navigator.userAgentData = nav.userAgentData
    env.result = 'Check the Tether server logs and push to main.'
    const s = setup(env, { text: 'Base' })
    await s.render().toggle(); await flush()
    assert.equal(env.recognitions.length, 0, `${name}: must not open SpeechRecognition alongside MediaRecorder`)
    assert.equal(env.records.length, 1, `${name}: must open MediaRecorder`)
    assert.equal(s.render().listening, true); assert.equal(s.render().source, 'server')
    const final = s.render().finalText()
    env.advance(2500); env.records[0].data(); await flush()
    assert.equal(s.text(), 'Base rough preview')
    s.render().stop()
    assert.equal(await final, 'Base Check the Tether server logs and push to main.')
    assert.equal(s.render().error, ''); assert.equal(s.render().source, null)
    const liveCalls = env.calls.filter(c => c.path === '/mobile/api/transcribe' && c.options.headers['X-Live'] === '1')
    const finalCalls = env.calls.filter(c => c.path === '/mobile/api/transcribe' && !c.options.headers['X-Live'])
    assert.equal(liveCalls.length, 1, `${name}: expected one live preview upload`)
    assert.equal(liveCalls[0].options.headers['X-Hinglish'], undefined, `${name}: live preview stays on fast path without X-Hinglish`)
    assert.equal(finalCalls.length, 1, `${name}: expected one final upload`)
    assert.equal(finalCalls[0].options.headers['X-Hinglish'], '1', `${name}: final phone upload must send X-Hinglish: 1`)
    assert.equal(env.voiceReports.at(-1).event, 'recorder'); assert.equal(env.voiceReports.at(-1).detail, 'android')
    assert.equal(env.streams[0].track.stops, 1); assert.equal(env.timers.size, 0)
    s.h.unmount()
  }
  console.log('Speech: Android Chrome picks server voice directly (one source, no SpeechRecognition conflict, UI source hint) pass')

  // Speech-only Android (no MediaRecorder): falls back to per-phrase browser speech (continuous = false, cap at 60).
  const androidSpeechEnv = speechEnvironment({ userAgent: androidUA, language: 'en-IN' })
  delete androidSpeechEnv.globals.MediaRecorder
  const android = setup(androidSpeechEnv, { text: 'Base' })
  await android.render().toggle()
  const androidSpeech = androidSpeechEnv.recognitions[0], androidFinal = android.render().finalText()
  assert.equal(androidSpeech.continuous, false); assert.equal(androidSpeech.interimResults, true); assert.equal(androidSpeech.lang, 'en-IN')
  assert.equal(android.render().source, 'browser')
  for (let n = 0; n < 5; n++) {
    androidSpeech.result([`phrase${n}`, true]); androidSpeech.end(); await flush()
    assert(android.render().listening && android.render().active())
    assert.equal(androidSpeechEnv.records.length, 0); assert.equal(androidSpeechEnv.calls.length, 0)
  }
  assert.equal(androidSpeech.starts, 6)
  android.render().stop()
  assert.equal(await androidFinal, 'Base phrase0 phrase1 phrase2 phrase3 phrase4')
  assert.equal(androidSpeechEnv.focus, 1); assert.equal(androidSpeechEnv.timers.size, 0)
  console.log('Speech: speech-only Android disables continuous mode, keeps five phrases in order and en-IN pass')

  const audioEnv = speechEnvironment(), audio = setup(audioEnv)
  await audio.render().toggle()
  const audioSpeech = audioEnv.recognitions[0], audioFinal = audio.render().finalText()
  audioSpeech.onaudiostart(); audioSpeech.onsoundstart(); audioSpeech.onspeechstart(); audioSpeech.onnomatch()
  audio.render().stop()
  assert.equal(await audioFinal, '')
  const audioTrail = 'start audio sound speech nomatch stop end'
  assert.equal(audio.render().error, `No speech heard. Tap the mic and speak. (speech: ${audioTrail})`)
  assert.deepEqual(audioEnv.logs, [['[dictation]', audioTrail]])
  assert.equal(audioEnv.voiceReports.length, 1)
  assert.equal(audioEnv.voiceReports[0].event, 'empty'); assert.equal(audioEnv.voiceReports[0].trail, audioTrail)
  for (const event of ['onaudiostart', 'onsoundstart', 'onspeechstart', 'onnomatch']) assert.equal(audioSpeech[event], null)
  assert.equal(audioEnv.timers.size, 0)
  console.log('Speech: audio, sound, speech and nomatch events appear in the error trail and detach on completion pass')

  for (const throws of [false, true]) {
    const env = speechEnvironment(), s = setup(env)
    await s.render().toggle()
    const first = env.recognitions[0], final = s.render().finalText()
    first.result([' first ', true], ['segment', false]); first.failStart = throws; first.end()
    const next = env.recognitions.at(-1)
    assert.equal(env.recognitions.length, throws ? 2 : 1)
    assert.equal(next.starts, throws ? 1 : 2)
    assert(s.render().listening && s.render().active())
    next.result(['second', true], ['segment', false])
    assert.equal(s.text(), 'first segment second segment')
    s.render().stop(); assert.equal(await final, 'first segment second segment')
    assert.equal(env.timers.size, 0); assert.equal(env.focus, 1)
  }
  const cappedEnv = speechEnvironment(), capped = setup(cappedEnv)
  await capped.render().toggle()
  const cappedFinal = capped.render().finalText(), cappedSpeech = cappedEnv.recognitions[0]
  for (let n = 0; n <= 20; n++) { cappedSpeech.result([`word${n}`, false]); cappedSpeech.end() }
  assert.equal(cappedSpeech.starts, 21)
  assert.equal(await cappedFinal, Array.from({ length: 21 }, (_, n) => `word${n}`).join(' '))
  assert.equal(cappedEnv.timers.size, 0); assert.equal(cappedEnv.focus, 1)
  console.log('Speech: unexpected end keeps earlier words, restarts with replacement on throw, and caps restarts at 20 pass')

  const androidCapEnv = speechEnvironment({ userAgent: androidUA }); delete androidCapEnv.globals.MediaRecorder
  const androidCap = setup(androidCapEnv)
  await androidCap.render().toggle()
  const androidCapFinal = androidCap.render().finalText(), androidCapSpeech = androidCapEnv.recognitions[0]
  for (let n = 0; n <= 60; n++) { androidCapSpeech.result([`word${n}`, true]); androidCapSpeech.end() }
  assert.equal(androidCapSpeech.starts, 61)
  assert.equal(await androidCapFinal, Array.from({ length: 61 }, (_, n) => `word${n}`).join(' '))
  assert.equal(androidCapEnv.records.length, 0); assert.equal(androidCapEnv.timers.size, 0); assert.equal(androidCapEnv.focus, 1)
  console.log('Speech: speech-only Android caps restarts at 60 pass')

  const handsEnv = speechEnvironment(), hands = setup(handsEnv, { handsFree: true, text: 'Base' })
  await hands.render().toggle()
  const handsFinal = hands.render().finalText(), handsSpeech = handsEnv.recognitions[0]
  assert.equal(handsEnv.streams.length, 0)
  handsSpeech.result(['first', false]); handsEnv.advance(1000)
  const oldTimer = [...handsEnv.timers.keys()].find(id => handsEnv.timers.get(id).ms === 1800)
  handsSpeech.result(['final speech', false]); assert.equal(handsEnv.timers.has(oldTimer), false)
  assert.equal([...handsEnv.timers.values()].some(timer => timer.ms === 8000), false)
  handsEnv.advance(1800); handsEnv.fire(1800); await flush()
  assert.equal(await handsFinal, 'Base final speech'); assert.equal(hands.done(), 1)
  handsSpeech.end(); assert.equal(hands.done(), 1); assert.equal(handsEnv.timers.size, 0)
  const silenceEnv = speechEnvironment(), silence = setup(silenceEnv, { handsFree: true, text: 'Base ' })
  await silence.render().toggle(); const silenceFinal = silence.render().finalText()
  silenceEnv.advance(8000); silenceEnv.fire(8000); await flush()
  assert.equal(await silenceFinal, 'Base'); assert.equal(silence.text(), 'Base')
  assert.equal(silence.done(), 0); assert.equal(silence.render().error, ''); assert.equal(silenceEnv.timers.size, 0)
  const noSpeechEnv = speechEnvironment(), noSpeech = setup(noSpeechEnv)
  await noSpeech.render().toggle(); const noSpeechFinal = noSpeech.render().finalText()
  // A quick tap on and off does not turn speech off.
  const quickEnv = speechEnvironment(), quick = setup(quickEnv)
  await quick.render().toggle(); quick.render().stop(); quickEnv.recognitions[0].end(); await flush()
  await quick.render().toggle()
  assert.equal(quickEnv.recognitions.length, 2); assert.equal(quickEnv.records.length, 0)
  quick.render().stop(); quickEnv.recognitions[1].end(); await flush(); quick.h.unmount()
  noSpeechEnv.recognitions[0].error('no-speech'); noSpeechEnv.advance(3000); noSpeech.render().stop()
  assert.equal(await noSpeechFinal, '')
  assert.equal(noSpeech.render().error, 'No speech heard. Tap the mic and speak. (speech: start e:no-speech stop end)')
  assert.deepEqual(noSpeechEnv.logs, [['[dictation]', 'start e:no-speech stop end']])
  // One silent tap keeps browser speech for the next tap.
  await noSpeech.render().toggle()
  assert.equal(noSpeechEnv.recognitions.length, 2); assert.equal(noSpeechEnv.records.length, 0)
  noSpeech.render().stop(); noSpeechEnv.recognitions[1].end(); await flush()
  noSpeech.h.unmount(); assert.equal(noSpeechEnv.timers.size, 0)
  console.log('Speech: hands-free pause resets and sends once, hands-free silence stays quiet, manual silence shows an error pass')

  for (const error of ['service-not-allowed', 'network', 'language-not-supported', 'not-allowed', 'audio-capture', 'unknown']) {
    const env = speechEnvironment(), s = setup(env, { text: 'Base' })
    env.result = 'fallback words'
    await s.render().toggle(); const final = s.render().finalText()
    env.recognitions[0].error(error); await flush()
    assert.equal(env.voiceReports.length, 1)
    assert.equal(env.voiceReports[0].event, 'fallback'); assert.equal(env.voiceReports[0].trail, `start e:${error}`)
    assert.equal(env.voiceReports[0].ms, 0)
    assert.equal(env.recognitions[0].aborts, 1); assert.equal(env.records.length, 1)
    assert.equal(s.render().listening, true); assert.equal(s.render().error, `Browser speech failed, so the server converts this (slower). (speech: start e:${error})`)
    env.advance(1000); env.records[0].data(); s.render().stop()
    assert.equal(await final, 'Base fallback words')
    assert.equal(env.voiceReports.length, 2); assert.equal(env.voiceReports[1].event, 'recorder')
    assert.equal(env.voiceReports[1].ms, 0)
    assert.equal(env.calls.length, 1); assert.equal(env.timers.size, 0)
    const off = ['service-not-allowed', 'language-not-supported', 'audio-capture'].includes(error)
    await s.render().toggle()
    assert.equal(env.recognitions.length, off ? 1 : 2); assert.equal(env.records.length, off ? 2 : 1)
    s.h.unmount(); await flush(); assert.equal(env.timers.size, 0)
  }
  for (const error of ['network', 'not-allowed', 'service-not-allowed', 'audio-capture']) {
    const env = speechEnvironment(), s = setup(env)
    await s.render().toggle(); const final = s.render().finalText()
    env.recognitions[0].result(['keep these words', false]); env.recognitions[0].error(error)
    assert.equal(await final, 'keep these words'); assert.equal(env.records.length, 0)
    assert.equal(env.timers.size, 0); assert.equal(env.focus, 1)
  }
  console.log('Speech: same-toggle fallback, only service/language/audio errors disable the next speech attempt, and partial text preservation pass')

  const throwEnv = speechEnvironment(), thrown = setup(throwEnv, { text: 'Base' })
  throwEnv.failStart = true; throwEnv.result = 'fallback words'
  await thrown.render().toggle(); await flush()
  const throwFinal = thrown.render().finalText()
  assert.equal(throwEnv.recognitions.length, 1); assert.equal(throwEnv.records.length, 1)
  assert.equal(thrown.render().error, 'Browser speech failed, so the server converts this (slower). (speech: )')
  throwEnv.advance(1000); throwEnv.records[0].data(); thrown.render().stop()
  assert.equal(await throwFinal, 'Base fallback words')
  throwEnv.failStart = false
  await thrown.render().toggle()
  assert.equal(throwEnv.recognitions.length, 2); assert.equal(throwEnv.records.length, 1)
  thrown.h.unmount(); await flush(); assert.equal(throwEnv.timers.size, 0)
  console.log('Speech: start throw falls back in the same tap and retries browser speech on the next tap pass')

  for (const error of [null, 'no-speech', 'aborted']) {
    const env = speechEnvironment(), s = setup(env, { text: 'Base' })
    env.result = 'recorder words'
    await s.render().toggle(); const final = s.render().finalText(), speech = env.recognitions[0]
    if (error) speech.error(error)
    speech.end(); await flush()
    {
      assert.equal(env.records.length, 0); assert.equal(speech.starts, 2)
      speech.end(); assert.equal(env.records.length, 0); assert.equal(speech.starts, 3)
      speech.end(); await flush(); assert.equal(env.records.length, 1)
    }
    assert.equal(speech.aborts, 1); assert.equal(env.logs.length, 1); assert.equal(env.logs[0][0], '[dictation] fallback')
    assert(s.render().error.startsWith('Browser speech failed')); assert(s.render().listening)
    env.advance(1000); env.records[0].data(); s.render().stop()
    assert.equal(await final, 'Base recorder words'); assert.equal(env.timers.size, 0)
    await s.render().toggle()
    assert.equal(env.recognitions.length, 1); assert.equal(env.records.length, 2)
    s.render().stop(); await flush()
    env.advance(5 * 60 * 1000)
    await s.render().toggle()
    assert.equal(env.recognitions.length, 2); assert.equal(env.records.length, 2)
    s.h.unmount(); await flush(); assert.equal(env.timers.size, 0)
  }
  console.log('Speech: three unasked empty ends disable speech for five minutes; no-speech or aborted alone allows restart pass')

  // One empty tap (sound heard, no words) changes nothing; a second one within 10 minutes turns speech off for 5 minutes.
  for (const safety of [false, true]) {
    const env = speechEnvironment(), s = setup(env)
    const emptyTap = async (index) => {
      await s.render().toggle(); const final = s.render().finalText(), speech = env.recognitions[index]
      if (safety) speech.stop = () => { speech.stops++ }
      speech.onaudiostart(); speech.onsoundstart()
      env.advance(3000); s.render().stop()
      if (safety) env.fire(1500)
      assert.equal(await final, '')
      return `start audio sound stop ${safety ? 'timeout' : 'end'}`
    }
    const trail = await emptyTap(0)
    assert.equal(s.render().error, `No speech heard. Tap the mic and speak. (speech: ${trail})`)
    assert.deepEqual(env.logs, [['[dictation]', trail]])
    assert.equal(env.voiceReports[0].event, 'empty')
    assert.equal(env.records.length, 0); assert.equal(env.timers.size, 0)
    await emptyTap(1)
    assert.equal(s.render().error, `No speech heard twice, so Tether uses the server voice for 5 minutes. Tap the mic and speak again. (speech: ${trail})`)
    assert.equal(env.globals.localStorage.getItem('tether.speech-deaf-until'), null)
    await s.render().toggle(); assert.equal(env.recognitions.length, 2); assert.equal(env.records.length, 1)
    s.render().stop(); await flush()
    env.advance(5 * 60 * 1000 - 1)
    await s.render().toggle(); assert.equal(env.recognitions.length, 2); assert.equal(env.records.length, 2)
    s.render().stop(); await flush()
    env.advance(1)
    await s.render().toggle(); assert.equal(env.recognitions.length, 3); assert.equal(env.records.length, 2)
    s.h.unmount(); assert.equal(env.timers.size, 0)
  }
  // Strikes reset after words come back, and after 10 minutes.
  {
    const env = speechEnvironment(), s = setup(env)
    const tap = async (index, words) => {
      await s.render().toggle(); const final = s.render().finalText(), speech = env.recognitions[index]
      speech.onaudiostart()
      if (words) speech.result([words, true])
      env.advance(3000); s.render().stop(); await final
    }
    await tap(0); await tap(1, 'hello'); await tap(2)
    assert.equal(s.render().error, 'No speech heard. Tap the mic and speak. (speech: start audio stop end)')
    env.advance(10 * 60 * 1000 + 1); await tap(3)
    assert.equal(s.render().error, 'No speech heard. Tap the mic and speak. (speech: start audio stop end)')
    assert.equal(env.globals.localStorage.getItem('tether.speech-deaf-until'), null)
    await s.render().toggle(); assert.equal(env.recognitions.length, 5); assert.equal(env.records.length, 0)
    s.render().stop(); env.recognitions[4].end(); await flush()
    s.h.unmount(); assert.equal(env.timers.size, 0)
  }
  // Review findings: quiet empty ends, late ends after a short tap, and recorder words.
  {
    const env = speechEnvironment(), s = setup(env, { text: 'Base' })
    env.result = 'recorder words'
    await s.render().toggle(); const final = s.render().finalText(), speech = env.recognitions[0]
    speech.onaudiostart(); speech.onsoundstart()
    speech.end(); speech.end(); speech.end(); await flush()
    assert.equal(env.records.length, 1)
    env.advance(1000); env.records[0].data(); s.render().stop(); await final
    await s.render().toggle(); assert.equal(env.recognitions.length, 2)
    s.render().stop(); env.recognitions[1].end(); await flush(); s.h.unmount()
  }
  {
    const env = speechEnvironment(), s = setup(env)
    for (const index of [0, 1]) {
      await s.render().toggle(); const final = s.render().finalText(), speech = env.recognitions[index]
      speech.stop = () => { speech.stops++ }
      speech.onaudiostart()
      env.advance(1600); s.render().stop(); env.advance(1500); env.fire(1500); await final
    }
    assert.equal(env.globals.localStorage.getItem('tether.speech-deaf-until'), null)
    await s.render().toggle(); assert.equal(env.recognitions.length, 3); assert.equal(env.records.length, 0)
    s.render().stop(); env.recognitions[2].end(); await flush(); s.h.unmount()
  }
  {
    const env = speechEnvironment(), s = setup(env, { text: 'Base' })
    env.result = 'recorder words'
    const silent = async (index) => {
      await s.render().toggle(); const final = s.render().finalText()
      env.recognitions[index].onaudiostart(); env.advance(3000); s.render().stop(); await final
    }
    await silent(0)
    await s.render().toggle(); const final = s.render().finalText()
    env.recognitions[1].error('network'); await flush()
    env.advance(1000); env.records[0].data(); s.render().stop(); await final
    await silent(2)
    assert.equal(s.render().error, 'No speech heard. Tap the mic and speak. (speech: start audio stop end)')
    assert.equal(env.globals.localStorage.getItem('tether.speech-deaf-until'), null)
    s.h.unmount(); await flush()
  }
  console.log('Speech: one empty tap keeps speech; two within 10 minutes use the recorder for five minutes; words or time reset the count pass')

  // A deaf device (no sound or speech event) needs two silent taps, then uses the recorder for 24 hours, across reloads.
  const day = 24 * 60 * 60 * 1000, deafKey = 'tether.speech-deaf-until'
  for (const audio of [false, true]) {
    const env = speechEnvironment(), s = setup(env)
    env.globals.localStorage.setItem('tether.speechDeafUntil', String(9e15))
    const deafTap = async (index) => {
      await s.render().toggle(); const final = s.render().finalText(), speech = env.recognitions[index]
      if (audio) speech.onaudiostart()
      env.advance(3000); s.render().stop()
      assert.equal(await final, '')
    }
    const trail = audio ? 'start audio stop end' : 'start stop end'
    await deafTap(0)
    assert.equal(env.globals.localStorage.getItem('tether.speechDeafUntil'), null)
    assert.equal(s.render().error, `No speech heard. Tap the mic and speak. (speech: ${trail})`)
    assert.equal(env.voiceReports[0].event, 'deaf'); assert.equal(env.voiceReports[0].trail, trail); assert.equal(env.voiceReports[0].ms, 3000)
    assert.equal(env.globals.localStorage.getItem(deafKey), null)
    await deafTap(1)
    assert.equal(s.render().error, `This device's speech service heard nothing twice, so Tether uses the server voice here for 24 hours. Tap the mic and speak again. (speech: ${trail})`)
    assert.equal(env.globals.localStorage.getItem(deafKey), String(6000 + day))
    await s.render().toggle()
    assert.equal(env.recognitions.length, 2); assert.equal(env.records.length, 1)
    s.render().stop(); await flush(); s.h.unmount()
    // A fresh module loses the in-memory state, but keeps this device's storage.
    const reloaded = setup(env)
    env.advance(day - 1)
    await reloaded.render().toggle()
    assert.equal(env.recognitions.length, 2); assert.equal(env.records.length, 2)
    reloaded.render().stop(); await flush()
    env.advance(2)
    await reloaded.render().toggle()
    assert.equal(env.recognitions.length, 3); assert.equal(env.records.length, 2)
    reloaded.h.unmount(); await flush(); assert.equal(env.timers.size, 0)
  }
  console.log('Speech: two deaf taps use the recorder for 24 hours across reloads, then expire; the old 7-day mark is removed pass')

  for (const failure of ['getItem', 'setItem', 'removeItem', 'access']) {
    const env = speechEnvironment()
    const storage = env.globals.localStorage
    if (failure === 'access') delete env.globals.localStorage
    else storage[failure] = () => { throw new Error('Storage blocked') }
    const s = setup(env)
    for (const index of [0, 1]) {
      await s.render().toggle(); const final = s.render().finalText()
      env.recognitions[index].onaudiostart()
      env.advance(3000); s.render().stop(); await final
    }
    assert(s.render().error.startsWith("This device's speech service heard nothing twice"))
    await s.render().toggle()
    assert.equal(env.recognitions.length, 2); assert.equal(env.records.length, 1)
    s.render().stop(); await flush()
    s.h.unmount(); await flush(); assert.equal(env.timers.size, 0)
  }
  console.log('Speech: blocked storage falls back to the five-minute rule without crashing pass')

  const trailEnv = speechEnvironment(), traced = setup(trailEnv)
  await traced.render().toggle(); const trailFinal = traced.render().finalText(), trailSpeech = trailEnv.recognitions[0]
  for (let n = 0; n < 30; n++) trailSpeech.error('aborted')
  trailSpeech.end(); trailSpeech.result(['words', true]); traced.render().stop()
  assert.equal(await trailFinal, 'words'); assert.equal(trailEnv.logs.length, 1)
  const tokens = trailEnv.logs[0][1].split(' ')
  assert.equal(tokens.length, 24)
  assert.equal(tokens.slice(-6).join(' '), 'end restart start r1 stop end')
  assert(tokens.slice(0, -6).every(token => token === 'e:aborted'))
  assert.equal(trailEnv.timers.size, 0)
  console.log('Speech: timeout, result, restart and aborted trails log once and cap at 24 pass')

  for (const close of [false, true]) {
    const env = speechEnvironment(), s = setup(env, { text: 'Base' })
    env.acquire = deferred()
    await s.render().toggle(); const final = s.render().finalText()
    env.recognitions[0].error('service-not-allowed'); await flush()
    if (close) {
      s.h.unmount(); env.acquire.resolve(env.stream())
    } else {
      // A rejected getUserMedia request must also settle an existing submit promise.
      env.acquire.resolve(Promise.reject(new DOMException('Denied', 'NotAllowedError')))
    }
    assert.equal(await final, 'Base'); assert.equal(env.timers.size, 0)
    assert.equal(env.records.length, 0)
    if (close) assert.equal(env.streams[0].track.stops, 1)
    else {
      assert.equal(s.render().error, 'Allow microphone access for this site, then try again.')
      assert.equal(env.voiceReports.at(-1).event, 'mic-error')
      assert.equal(env.voiceReports.at(-1).detail, 'NotAllowedError')
    }
  }
  console.log('Speech: fallback permission denial and unmount during microphone acquisition settle final text and release resources pass')
  // Desktop: a backup recording runs beside browser speech, so a deaf speech service loses no words.
  {
    const env = speechEnvironment({ userAgent: DESKTOP_UA }), s = setup(env, { text: 'Base' })
    env.result = 'rescued words'
    await s.render().toggle(); await flush(); const final = s.render().finalText()
    assert.equal(env.records.length, 1); assert.equal(env.records[0].state, 'recording')
    env.recognitions[0].onaudiostart(); env.records[0].data()
    env.advance(6000); s.render().stop()
    assert.equal(await final, 'Base rescued words'); assert.equal(s.text(), 'Base rescued words')
    assert.equal(s.render().error, '')
    const sent = env.calls.filter(call => call.path === '/mobile/api/transcribe')
    assert.equal(sent.length, 1); assert.equal(sent[0].options.headers['X-Live'], undefined)
    assert.equal(env.records[0].state, 'inactive'); assert.equal(env.streams[0].track.stops, 1)
    assert.deepEqual(env.voiceReports.map(report => report.event), ['deaf', 'rescue'])
    s.h.unmount(); assert.equal(env.timers.size, 0)
  }
  {
    // Words from speech: the backup closes and nothing goes to the server.
    const env = speechEnvironment({ userAgent: DESKTOP_UA }), s = setup(env)
    await s.render().toggle(); await flush(); const final = s.render().finalText()
    env.recognitions[0].result(['hello there', true]); env.advance(3000); s.render().stop()
    assert.equal(await final, 'hello there'); await flush()
    assert.equal(env.calls.length, 0); assert.equal(env.records[0].state, 'inactive'); assert.equal(env.streams[0].track.stops, 1)
    // A quick tap with nothing said: no server call, the backup closes.
    await s.render().toggle(); await flush(); const quick = s.render().finalText()
    env.advance(500); s.render().stop(); assert.equal(await quick, 'hello there'); await flush()
    assert.equal(env.calls.length, 0); assert.equal(env.streams[1].track.stops, 1)
    s.h.unmount()
  }
  {
    // A dead speech service: the recorder takes over the backup, so words said before the failure stay.
    const env = speechEnvironment({ userAgent: DESKTOP_UA }), s = setup(env, { text: 'Base' })
    env.result = 'all the words'
    await s.render().toggle(); await flush(); const final = s.render().finalText(), speech = env.recognitions[0]
    env.records[0].data()
    speech.end(); speech.end(); speech.end(); await flush()
    assert.equal(env.records.length, 1); assert.equal(env.streams.length, 1); assert.equal(env.records[0].state, 'recording')
    env.advance(3000); env.records[0].data(); s.render().stop()
    assert.equal(await final, 'Base all the words')
    const sent = env.calls.filter(call => call.path === '/mobile/api/transcribe' && !call.options.headers['X-Live'])
    assert.equal(sent.length, 1); assert.equal(sent[0].options.body.size, 10)
    assert.equal(env.streams[0].track.stops, 1)
    s.h.unmount()
  }
  {
    // The backup mic fails: speech still runs and the old message shows.
    const env = speechEnvironment({ userAgent: DESKTOP_UA }), s = setup(env)
    env.globals.navigator.mediaDevices.getUserMedia = async () => { throw new DOMException('Busy', 'NotReadableError') }
    await s.render().toggle(); await flush(); const final = s.render().finalText()
    env.recognitions[0].onaudiostart(); env.advance(3000); s.render().stop()
    assert.equal(await final, ''); await flush()
    assert.equal(s.render().error, 'No speech heard. Tap the mic and speak. (speech: start audio stop end)')
    assert.equal(env.calls.length, 0)
    s.h.unmount()
  }
  {
    // Unmount while speech runs closes the backup too.
    const env = speechEnvironment({ userAgent: DESKTOP_UA }), s = setup(env)
    await s.render().toggle(); await flush()
    s.h.unmount(); await flush()
    assert.equal(env.records[0].state, 'inactive'); assert.equal(env.streams[0].track.stops, 1)
  }
  {
    // Review: a recorder that cannot start releases the backup mic.
    const env = speechEnvironment({ userAgent: DESKTOP_UA }), s = setup(env)
    const proto = env.globals.MediaRecorder.prototype, start = proto.start
    proto.start = () => { throw new Error('No codec') }
    await s.render().toggle(); await flush()
    assert.equal(env.streams[0].track.stops, 1)
    proto.start = start
    s.render().stop(); env.recognitions[0].end(); await flush(); s.h.unmount()
  }
  {
    // Review: a backup still waiting for the mic is not used, and closes when it arrives.
    const env = speechEnvironment({ userAgent: DESKTOP_UA }), s = setup(env)
    env.acquire = deferred()
    await s.render().toggle(); const final = s.render().finalText()
    env.recognitions[0].onaudiostart(); env.advance(3000); s.render().stop()
    assert.equal(await final, ''); assert.equal(s.render().error, 'No speech heard. Tap the mic and speak. (speech: start audio stop end)')
    env.acquire.resolve(env.stream()); await flush()
    assert.equal(env.records[0].state, 'inactive'); assert.equal(env.streams[0].track.stops, 1)
    assert.equal(env.calls.length, 0)
    s.h.unmount()
  }
  {
    // Review: unmount and taps while the backup closes for a rescue.
    const env = speechEnvironment({ userAgent: DESKTOP_UA }), s = setup(env, { text: 'Base' })
    await s.render().toggle(); await flush(); const final = s.render().finalText()
    const backup = env.records[0]
    backup.stop = function () { this.state = 'inactive' }  // the stop event comes late
    env.recognitions[0].onaudiostart(); env.advance(3000); s.render().stop(); await flush()
    await s.render().toggle(); assert.equal(env.recognitions.length, 1)
    s.h.unmount()
    assert.equal(await final, 'Base'); assert.equal(env.streams[0].track.stops, 1); assert.equal(env.calls.length, 0)
  }
  {
    // Words from speech on desktop: the box shows them at once, then the server text of the same audio replaces them.
    const env = speechEnvironment({ userAgent: DESKTOP_UA }), s = setup(env, { text: 'Base' })
    env.delayed = deferred()
    await s.render().toggle(); await flush(); const final = s.render().finalText()
    env.records[0].data(); env.recognitions[0].result(['ask thar to split t-marks', true]); env.advance(3000); s.render().stop()
    await flush()
    assert.equal(s.text(), 'Base ask thar to split t-marks'); assert.equal(s.render().transcribing, true)
    const sent = env.calls.filter(call => call.path === '/mobile/api/transcribe')
    assert.equal(sent.length, 1); assert.equal(sent[0].options.body.size, 5); assert.equal(sent[0].options.headers['X-Live'], undefined)
    env.delayed.resolve('Ask Tether to split tmux slash pane')
    assert.equal(await final, 'Base Ask Tether to split tmux/pane'); assert.equal(s.text(), 'Base Ask Tether to split tmux/pane')
    assert.equal(s.render().transcribing, false); assert.equal(s.render().error, '')
    assert.deepEqual(env.voiceReports.map(report => report.event), ['ok', 'refine'])
    assert.equal(env.voiceReports[1].detail, 'used=server browser=5 server=7 audio=3.0s')
    assert.equal(env.streams[0].track.stops, 1); assert.equal(env.focus, 1)
    s.h.unmount(); assert.equal(env.timers.size, 0)
  }
  {
    // A slow server: after the limit the browser text stays. Hands-free sends once, after the choice.
    const env = speechEnvironment({ userAgent: DESKTOP_UA }), s = setup(env, { handsFree: true })
    env.delayed = deferred()
    await s.render().toggle(); await flush(); const final = s.render().finalText()
    env.records[0].data(); env.recognitions[0].result(['hello there', true]); env.advance(4000); s.render().stop(); await flush()
    assert.equal(s.done(), 0)
    env.fire(3600)
    assert.equal(await final, 'hello there'); await flush()
    assert.equal(s.done(), 1); assert.equal(s.render().error, '')
    assert.equal(env.voiceReports.at(-1).detail, 'used=late browser=2 server=0 audio=4.0s')
    s.h.unmount()
  }
  {
    // The mic button during the server step keeps the browser text; an empty server answer keeps it too.
    const env = speechEnvironment({ userAgent: DESKTOP_UA }), s = setup(env)
    env.delayed = deferred()
    await s.render().toggle(); await flush(); let final = s.render().finalText()
    env.records[0].data(); env.recognitions[0].result(['keep this', true]); env.advance(2000); s.render().stop(); await flush()
    s.render().cancelConverting()
    assert.equal(await final, 'keep this'); assert.equal(env.voiceReports.at(-1).detail, 'used=browser browser=2 server=0 audio=2.0s')
    env.delayed = null; env.result = ''
    await s.render().toggle(); await flush(); final = s.render().finalText()
    env.records[1].data(); env.recognitions[1].result(['and this', true]); env.advance(2000); s.render().stop()
    assert.equal(await final, 'keep this and this'); assert.equal(s.render().error, '')
    s.h.unmount()
  }
  {
    // Review: unmount during the server step aborts it, settles the send and changes nothing later.
    const env = speechEnvironment({ userAgent: DESKTOP_UA }), s = setup(env, { handsFree: true })
    env.delayed = deferred()
    await s.render().toggle(); await flush(); const final = s.render().finalText()
    env.records[0].data(); env.recognitions[0].result(['hello there', true]); env.advance(2000); s.render().stop(); await flush()
    const sent = env.calls.find(call => call.path === '/mobile/api/transcribe')
    s.h.unmount()
    assert.equal(sent.options.signal.aborted, true); assert.equal(await final, 'hello there')
    env.delayed.resolve('late words'); await flush()
    assert.equal(s.text(), 'hello there'); assert.equal(s.done(), 0); assert.equal(env.timers.size, 0)
  }
  {
    // Review: a tap during the server step does not start a second dictation that the old text would overwrite.
    const env = speechEnvironment({ userAgent: DESKTOP_UA }), s = setup(env)
    env.delayed = deferred()
    await s.render().toggle(); await flush(); const final = s.render().finalText()
    env.records[0].data(); env.recognitions[0].result(['first words', true]); env.advance(2000); s.render().stop(); await flush()
    await s.render().toggle(); await flush()
    assert.equal(env.recognitions.length, 1); assert.equal(s.render().listening, false)
    env.delayed.resolve('First words.')
    assert.equal(await final, 'First words.')
    s.h.unmount()
  }
  {
    // Review: a quiet mic meter does not skip the server step when speech heard words.
    const env = speechEnvironment({ userAgent: DESKTOP_UA }), s = setup(env)
    class Quiet {
      createAnalyser() { return { fftSize: 0, getFloatTimeDomainData() {} } }
      createMediaStreamSource() { return { connect() {} } }
      close() { return Promise.resolve() }
    }
    env.globals.window.AudioContext = Quiet; env.result = 'Soft words.'
    await s.render().toggle(); await flush(); const final = s.render().finalText()
    env.records[0].data(); env.recognitions[0].result(['soft words', true]); env.advance(2000); s.render().stop()
    assert.equal(await final, 'Soft words.')
    s.h.unmount()
  }
  {
    // Hinglish or Urdu in Latin letters: Parakeet would turn it into nonsense, so the browser text stays.
    const env = speechEnvironment({ userAgent: DESKTOP_UA, language: 'en-IN' }), s = setup(env)
    await s.render().toggle(); await flush(); const final = s.render().finalText()
    env.records[0].data(); env.recognitions[0].result(['mujhe lagta hai server slow hai', true]); env.advance(3000); s.render().stop()
    assert.equal(await final, 'mujhe lagta hai server slow hai'); await flush()
    assert.equal(env.calls.length, 0); assert.equal(env.streams[0].track.stops, 1)
    assert.equal(env.voiceReports.at(-1).detail, 'hinglish')
    s.h.unmount()
    const { hinglish } = load('useDictation.ts', { react: harness().hooks, './androidBrowser': {}, './api': {}, './sound': {}, './speech': {}, './voiceLog': {} }, {})
    for (const text of ['Bhai yeh bug abhi tak fix nahi hua please dobara check karo', 'mujhe lagta hai Sarvar slow hai thoda vate Karte Hain',
      'Codex ko bolo ki diff review kare aur phir main pe push kar de', 'Mehrbani karke yeh file khol dein aur mujhe batayein ke masla kya hai',
      'Tether mein voice log check karo', 'यह ठीक है', 'یہ ٹھیک ہے']) assert.equal(hinglish(text), true, text)
    for (const text of ['Ask Codex to review the diff and push it to main.', 'Open Tether on the server and split the tmux pane.',
      'Claude, please check the voice log in Tether. If the release failed, run the tests again, fix the bug, and then commit and push the change.',
      'Today I want to finish the voice work before lunch. First, make the mic fast on the Mac.', 'Open a new tab, run the tests and tell me only the one that fails.',
      'Ho ho ho, the PE ratio is fine.']) assert.equal(hinglish(text), false, text)
  }
  {
    // One Hindi word: the server still converts. Its text wins only when it keeps the Hindi word.
    for (const [said, server, expected, used] of [['push kar do', 'Push cardoo.', 'push kar do', 'hinglish'],
      ['deploy kar do please', 'Deploy Cardo please.', 'deploy kar do please', 'hinglish'],
      ['merge the branch toh', 'Merge the branch to.', 'merge the branch toh', 'hinglish'],
      ['ask rahul to check it bhi', 'Ask Rahul to check it, bhi.', 'Ask Rahul to check it, bhi.', 'server']]) {
      const env = speechEnvironment({ userAgent: DESKTOP_UA, language: 'en-IN' }), s = setup(env)
      env.result = server
      await s.render().toggle(); await flush(); const final = s.render().finalText()
      env.records[0].data(); env.recognitions[0].result([said, true]); env.advance(2000); s.render().stop()
      assert.equal(await final, expected); assert.match(env.voiceReports.at(-1).detail, new RegExp(`^used=${used} `))
      for (const call of env.calls) assert.equal(call.options.headers['X-Hinglish'], undefined, 'Desktop refine must not send X-Hinglish')
      s.h.unmount()
    }
    const { hindiWords, dropsHindi, fixHinglish } = load('useDictation.ts', { react: harness().hooks, './androidBrowser': {}, './api': {}, './sound': {}, './speech': {}, './voiceLog': {} }, {})
    assert.equal(hindiWords('Codex ko review karne do'), 2); assert.equal(hindiWords('push kar do'), 1); assert.equal(hindiWords('Ask Rahul to review the PR'), 0)
    assert.equal(dropsHindi('push kar do', 'Push cardoo.'), true); assert.equal(dropsHindi('push kar do', 'Push kar do.'), false); assert.equal(dropsHindi('ship it', 'Ship it.'), false)
    for (const [heard, fixed] of [['teetar ka belt check karo', 'Tether ka build check karo'], ['yah Bagh fix karna hai jaldi', 'yah bug fix karna hai jaldi'],
      ['Mujhe Ek Pyar banana hai for the voice fix', 'Mujhe Ek PR banana hai for the voice fix'], ['jungle mein bagh hai', 'jungle mein bagh hai'],
      ['the teetar seat belt check', 'the teetar seat belt check'], ['mujhe tumse pyar hai', 'mujhe tumse pyar hai']]) assert.equal(fixHinglish(heard), fixed)
  }
  {
    // Parakeet is English only: other languages keep the browser text and send nothing.
    const env = speechEnvironment({ userAgent: DESKTOP_UA, language: 'hi-IN' }), s = setup(env)
    await s.render().toggle(); await flush(); const final = s.render().finalText()
    env.records[0].data(); env.recognitions[0].result(['namaste', true]); env.advance(2000); s.render().stop()
    assert.equal(await final, 'namaste'); await flush()
    assert.equal(env.calls.length, 0); assert.equal(env.streams[0].track.stops, 1)
    s.h.unmount()
  }
  {
    const { refineLimit } = load('useDictation.ts', { react: harness().hooks, './androidBrowser': {}, './api': {}, './sound': {}, './speech': {}, './voiceLog': {} }, {})
    assert.equal(refineLimit(0), 3000); assert.equal(refineLimit(10), 4500); assert.equal(refineLimit(120), 8000)
  }
  // Failure paths: nomatch with audio, error with audio, and no audio at all.
  {
    // nomatch after stop (even short < 1 s utterance) with backup audio: rescues via server, never shows only "No speech heard".
    for (const duration of [600, 3494]) {
      const env = speechEnvironment({ userAgent: DESKTOP_UA, language: 'en-IN' }), s = setup(env, { text: 'Base' })
      env.result = 'rescued after nomatch'
      await s.render().toggle(); await flush(); const final = s.render().finalText(), speech = env.recognitions[0]
      assert.equal(s.render().source, 'browser')
      speech.onaudiostart(); env.records[0].data()
      env.advance(duration)
      speech.stop = () => { speech.stops++; queueMicrotask(() => { speech.onnomatch?.(); speech.onend?.() }) }
      s.render().stop()
      assert.equal(await final, 'Base rescued after nomatch')
      assert.equal(s.text(), 'Base rescued after nomatch')
      assert.equal(s.render().error, ''); assert.equal(s.render().source, null)
      assert.equal(env.calls.filter(c => c.path === '/mobile/api/transcribe').length, 1)
      assert.equal(env.calls.find(c => c.path === '/mobile/api/transcribe').options.headers['X-Hinglish'], undefined, 'Desktop rescue must not send X-Hinglish')
      assert.equal(env.streams[0].track.stops, 1); assert.equal(env.timers.size, 0)
      s.h.unmount()
    }
    // nomatch before stop with backup audio: adopts live backup immediately into server recorder without losing words.
    const liveNomatchEnv = speechEnvironment({ userAgent: DESKTOP_UA, language: 'en-IN' }), liveNomatch = setup(liveNomatchEnv, { text: 'Base' })
    liveNomatchEnv.result = 'kept across nomatch'
    await liveNomatch.render().toggle(); await flush(); const liveNomatchFinal = liveNomatch.render().finalText()
    liveNomatchEnv.recognitions[0].onaudiostart(); liveNomatchEnv.records[0].data()
    liveNomatchEnv.recognitions[0].onnomatch(); liveNomatchEnv.recognitions[0].end(); await flush()
    assert.equal(liveNomatchEnv.records.length, 1); assert.equal(liveNomatch.render().listening, true); assert.equal(liveNomatch.render().source, 'server')
    liveNomatchEnv.advance(2000); liveNomatchEnv.records[0].data(); liveNomatch.render().stop()
    assert.equal(await liveNomatchFinal, 'Base kept across nomatch')
    assert.equal(liveNomatchEnv.calls.filter(c => c.path === '/mobile/api/transcribe' && !c.options.headers['X-Live']).length, 1)
    assert.equal(liveNomatchEnv.calls.find(c => c.path === '/mobile/api/transcribe' && !c.options.headers['X-Live']).options.headers['X-Hinglish'], undefined, 'Desktop recorder fallback must not send X-Hinglish')
    assert.equal(liveNomatchEnv.streams[0].track.stops, 1)
    liveNomatch.h.unmount()
  }
  {
    // Speech error after stop (even short < 1 s) with backup audio: rescues via server and puts text in composer.
    for (const err of ['network', 'audio-capture', 'service-not-allowed']) {
      const env = speechEnvironment({ userAgent: DESKTOP_UA, language: 'en-IN' }), s = setup(env, { text: 'Base' })
      env.result = `rescued after ${err}`
      await s.render().toggle(); await flush(); const final = s.render().finalText(), speech = env.recognitions[0]
      speech.onaudiostart(); env.records[0].data()
      env.advance(600)
      speech.stop = () => { speech.stops++; queueMicrotask(() => { speech.error(err); speech.end() }) }
      s.render().stop()
      assert.equal(await final, `Base rescued after ${err}`)
      assert.equal(s.render().error, ''); assert.equal(s.render().source, null)
      assert.equal(env.calls.filter(c => c.path === '/mobile/api/transcribe').length, 1)
      assert.equal(env.calls.find(c => c.path === '/mobile/api/transcribe').options.headers['X-Hinglish'], undefined, 'Desktop rescue must not send X-Hinglish')
      assert.equal(env.streams[0].track.stops, 1); assert.equal(env.timers.size, 0)
      s.h.unmount()
    }
  }
  {
    // No audio at all (backup recorded 0 bytes): nomatch shows "No speech heard" without calling server.
    const env = speechEnvironment({ userAgent: DESKTOP_UA, language: 'en-IN' }), s = setup(env, { text: 'Base' })
    await s.render().toggle(); await flush(); const final = s.render().finalText(), speech = env.recognitions[0]
    speech.onaudiostart()
    env.advance(3500)
    speech.stop = () => { speech.stops++; queueMicrotask(() => { speech.onnomatch?.(); speech.onend?.() }) }
    s.render().stop()
    assert.equal(await final, 'Base')
    assert.equal(s.render().error, 'No speech heard. Tap the mic and speak. (speech: start audio stop nomatch end)')
    assert.equal(s.render().source, null)
    assert.equal(env.calls.length, 0); assert.equal(env.streams[0].track.stops, 1); assert.equal(env.timers.size, 0)
    s.h.unmount()
  }
  console.log('Speech: failure paths (nomatch with audio, error with audio, no audio at all) pass')
  console.log('Speech: desktop backup converts a deaf tap, closes on words or a quick tap, carries into the fallback, and survives a mic failure pass')
  console.log('Speech: desktop server text replaces browser words, falls back after the limit, on cancel, on empty text, for Hinglish and for other languages pass')

  const closedEnv = speechEnvironment(), closed = setup(closedEnv, { text: 'Base' })
  await closed.render().toggle(); const closedFinal = closed.render().finalText(), speech = closedEnv.recognitions[0]
  speech.result(['discard me', false]); closed.h.unmount(); await flush()
  assert.equal(await closedFinal, 'Base'); assert.equal(speech.aborts, 1)
  assert.equal(speech.onresult, null); assert.equal(speech.onend, null); assert.equal(speech.onerror, null)
  for (const event of ['onaudiostart', 'onsoundstart', 'onspeechstart', 'onnomatch']) assert.equal(speech[event], null)
  assert.equal(closedEnv.timers.size, 0); assert.equal(closedEnv.focus, 0); assert.equal(closedEnv.records.length, 0)
  const chimeEnv = speechEnvironment(), chime = setup(chimeEnv, { chime: true })
  const starting = chime.render().toggle(); chime.h.unmount(); await starting
  assert.equal(chimeEnv.recognitions.length, 0); assert.equal(chimeEnv.records.length, 0)
  const limitEnv = speechEnvironment(), limit = setup(limitEnv)
  await limit.render().toggle(); const limitFinal = limit.render().finalText()
  limitEnv.recognitions[0].result(['three minutes', false]); limitEnv.advance(180000); limitEnv.fire(250)
  assert.equal(await limitFinal, 'three minutes'); assert.equal(limitEnv.recognitions[0].stops, 1)
  assert.equal(limitEnv.timers.size, 0)
  const onlySpeechEnv = speechEnvironment(); delete onlySpeechEnv.globals.MediaRecorder; delete onlySpeechEnv.globals.navigator.mediaDevices
  assert.equal(setup(onlySpeechEnv).render().canRecord, true)
  console.log('Speech: unmount aborts and detaches, timers clear, chime disposal guard, 180 s limit and speech-only capability pass')
}
let finished = false
main().then(() => { finished = true }, error => { finished = true; console.error(error); process.exitCode = 1 })
process.on('beforeExit', () => {
  if (!finished) { console.error('Speech tests stopped with an unresolved promise'); process.exitCode = 1 }
})
