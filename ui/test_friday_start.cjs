const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

const audioLevel = {}
runInNewContext(ts.transpileModule(readFileSync('src/audioLevel.ts', 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS },
}).outputText, { exports: audioLevel })

const never = new Promise(() => {})
const microphoneMessage = 'The microphone did not open. Close other apps that use it, then try again.'

function setup({ init = Promise.resolve(), connect = Promise.resolve(), importWork, transportImportWork,
  disconnect = Promise.resolve(), onShowDraft, onThinkWatch, onTurn = () => {}, onWarning } = {}) {
  const exports = {}
  const timeouts = new Map()
  const intervals = new Map()
  const stopped = []
  const sent = []
  const closed = []
  const listeners = new Map()
  let now = 0
  let nextId = 0
  let disconnects = 0
  let clientOptions
  class PeerConnection {}
  const window = {
    RTCPeerConnection: PeerConnection,
    addEventListener: (name, listener) => listeners.set(name, listener),
    removeEventListener: (name, listener) => { if (listeners.get(name) === listener) listeners.delete(name) },
  }
  class PipecatClient {
    constructor(options) { clientOptions = options }
    async initDevices() { return init }
    async connect() {
      assert.notEqual(window.RTCPeerConnection, PeerConnection)
      return typeof connect === 'function' ? connect(clientOptions.callbacks) : connect
    }
    disconnect() { disconnects++; return disconnect }
    tracks() {
      return { local: Object.fromEntries(['audio', 'video', 'screenAudio', 'screenVideo'].map(kind => [kind, {
        stop: () => stopped.push(kind),
      }])) }
    }
    sendClientMessage(t, d) { sent.push({ t, d: JSON.parse(JSON.stringify(d)) }) }
  }
  class DeviceVoice {
    async open() {}
    close() {}
    stop() {}
  }
  runInNewContext(ts.transpileModule(readFileSync('src/fridayAgent.ts', 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText, {
    exports, window, Headers, Response, TypeError, Audio: class {},
    require: name => {
      if (name === './audioLevel') return audioLevel
      if (name === './deviceVoice') return { DeviceVoice }
      if (name === '@pipecat-ai/client-js') return importWork ?? { PipecatClient }
      if (name === '@pipecat-ai/small-webrtc-transport') return transportImportWork ?? { SmallWebRTCTransport: class {} }
      throw Error(`Unexpected import: ${name}`)
    },
    setTimeout: (fn, delay) => { const id = ++nextId; timeouts.set(id, { fn, at: now + delay }); return id },
    clearTimeout: id => timeouts.delete(id),
    setInterval: fn => { const id = ++nextId; intervals.set(id, fn); return id },
    clearInterval: id => intervals.delete(id),
    console,
  })
  const agent = new exports.FridayAgent({
    tools: {}, onTurn, onWarning, onShowDraft, onThinkWatch,
    onClosed: reason => {
      closed.push(reason)
      agent.close('transport')
    },
  })
  return {
    agent, window, PeerConnection, timeouts, intervals, stopped, sent, closed, listeners,
    FridayRefused: exports.FridayRefused,
    drop: () => clientOptions.callbacks.onDisconnected(),
    error: data => clientOptions.callbacks.onError({ data }),
    stopSpeaking: () => clientOptions.callbacks.onUserStoppedSpeaking(),
    disconnects: () => disconnects,
    channel: dc => { clientOptions.transport.dc = dc },
    showDraft: d => clientOptions.callbacks.onServerMessage({ t: 'show_draft', d }),
    serverMessage: message => clientOptions.callbacks.onServerMessage(message),
    advance: async ms => {
      await settle()
      const end = now + ms
      while (true) {
        const next = [...timeouts].filter(([, timer]) => timer.at <= end).sort((a, b) => a[1].at - b[1].at)[0]
        if (!next) break
        now = next[1].at
        timeouts.delete(next[0])
        next[1].fn()
        await settle()
      }
      now = end
      await settle()
    },
  }
}

async function settle() { for (let i = 0; i < 40; i++) await Promise.resolve() }

function observe(agent) {
  const state = { settled: false }
  agent.open().then(
    () => { state.settled = true },
    error => { state.settled = true; state.error = error },
  )
  return state
}

async function main() {
  const mic = setup({ init: never, disconnect: never })
  const micOpen = observe(mic.agent)
  await mic.advance(9999)
  assert.equal(micOpen.settled, false)
  await mic.advance(1)
  assert.equal(micOpen.settled, true, 'Microphone startup must stop after ten seconds')
  assert.equal(micOpen.error.message, microphoneMessage)
  assert.equal(mic.disconnects(), 1)
  assert.deepEqual(mic.stopped, ['audio', 'video', 'screenAudio', 'screenVideo'])
  assert.equal(mic.timeouts.size, 0)

  const connection = setup({ connect: never, disconnect: Promise.reject(Error('disconnect failed')) })
  const connectionOpen = observe(connection.agent)
  await connection.advance(19999)
  assert.equal(connectionOpen.settled, false)
  await connection.advance(1)
  assert.equal(connectionOpen.settled, true)
  assert.equal(connectionOpen.error.message, 'Friday did not answer.')
  assert.equal(connection.disconnects(), 1)
  assert.equal(connection.window.RTCPeerConnection, connection.PeerConnection)
  assert.deepEqual(connection.stopped, ['audio', 'video', 'screenAudio', 'screenVideo'])
  assert.equal(connection.timeouts.size, 0)

  for (const [status, body, message] of [
    [409, '{"error":"Friday is off: X."}', 'Friday is off: X.'],
    [403, '{"error":"  Reload the page and try again.  "}', 'Reload the page and try again.'],
    [401, 'Not JSON', 'Friday refused the call (status 401).'],
    [400, '{"error":"  "}', 'Friday refused the call (status 400).'],
    [422, new ReadableStream(), 'Friday refused the call (status 422).'],
  ]) {
    const warnings = []
    const refusal = setup({
      connect: callbacks => {
        callbacks.onError({ data: { message: 'Transport warning.', fatal: false } })
        callbacks.onError({ data: { message: 'Transport failed.', fatal: true } })
        callbacks.onDisconnected()
        throw Object.assign(new Error(`WebRTC offer rejected with status ${status}`, {
          cause: new Response(body, { status }),
        }), { status })
      },
      onWarning: reason => warnings.push(reason),
    })
    const opening = observe(refusal.agent)
    await refusal.advance(0)
    assert.deepEqual(refusal.closed, [], 'Startup failures reach the open caller')
    assert.deepEqual(warnings, [])
    if (status === 422) {
      assert.equal(opening.settled, false)
      await refusal.advance(2000)
    }
    assert.equal(opening.settled, true)
    assert.ok(opening.error instanceof refusal.FridayRefused)
    assert.equal(opening.error.message, message)
    assert.equal(refusal.disconnects(), 1)
    assert.equal(refusal.timeouts.size, 0)
  }

  const serverFailure = new Error('Server error', { cause: new Response(null, { status: 500 }) })
  const failed = setup({ connect: () => { throw serverFailure } })
  await assert.rejects(failed.agent.open(), error => error === serverFailure)
  assert.equal(failed.timeouts.size, 0)

  const dropped = setup({ connect: never })
  const droppedOpen = observe(dropped.agent)
  await dropped.advance(0)
  dropped.drop()
  await dropped.advance(0)
  assert.equal(droppedOpen.settled, true)
  assert.equal(droppedOpen.error.message, 'Friday hung up.')
  assert.deepEqual(dropped.closed, [])
  assert.equal(dropped.timeouts.size, 0)

  const opened = setup()
  await opened.agent.open()
  opened.drop()
  assert.deepEqual(opened.closed, ['Friday hung up.'])

  const warnings = []
  const turns = []
  const call = setup({ onTurn: turn => turns.push(turn), onWarning: reason => warnings.push(reason) })
  await call.agent.open()
  call.stopSpeaking()
  assert.deepEqual(turns, ['thinking'])

  call.error({ error: 'TTS context x completed with no audio', fatal: false })
  assert.deepEqual(call.closed, [])
  assert.deepEqual(warnings, ['TTS context x completed with no audio'])
  assert.equal(call.disconnects(), 0)
  assert.deepEqual(turns, ['thinking'], 'A warning does not end the pending reply')

  call.error({ message: 'Message data too large.', fatal: false })
  assert.deepEqual(call.closed, [])
  assert.deepEqual(warnings, ['TTS context x completed with no audio', 'Message data too large.'])
  assert.equal(call.disconnects(), 0)

  call.error({ error: 'Pipeline failed.', fatal: true })
  assert.deepEqual(call.closed, ['Friday stopped.'])
  call.drop()
  assert.deepEqual(call.closed, ['Friday stopped.'])

  const fatalMessage = setup()
  await fatalMessage.agent.open()
  fatalMessage.error({ message: 'Transport failed.', fatal: true })
  assert.deepEqual(fatalMessage.closed, ['Transport failed.'])

  const normal = setup()
  await normal.agent.open()
  assert.equal(normal.timeouts.size, 0, 'Successful startup clears every timeout')
  assert.equal(normal.window.RTCPeerConnection, normal.PeerConnection)
  assert.equal(normal.disconnects(), 0)
  normal.agent.interrupt('tap', 'thinking')
  normal.agent.interrupt()
  assert.deepEqual(normal.sent, [
    { t: 'interrupt', d: { source: 'tap', phase: 'thinking' } },
    { t: 'interrupt', d: { source: 'tap' } },
  ])
  normal.agent.close('pagehide')
  normal.agent.close()
  assert.deepEqual(normal.sent.slice(2), [{ t: 'bye', d: { reason: 'pagehide' } }])
  assert.equal(normal.listeners.size, 0)
  await settle()
  assert.equal(normal.intervals.size, 0)

  const hidden = setup()
  await hidden.agent.open()
  hidden.listeners.get('pagehide')()
  hidden.agent.close()
  assert.deepEqual(hidden.sent, [{ t: 'bye', d: { reason: 'pagehide' } }])
  assert.equal(hidden.listeners.size, 0)
  await settle()
  assert.equal(hidden.disconnects(), 1)

  const unopened = setup()
  unopened.agent.close()
  assert.deepEqual(unopened.sent, [])
  await settle()

  let shown
  const draft = setup({ onShowDraft: (data, onShown) => { shown = onShown } })
  await draft.agent.open()
  const request = { id: 'T1', rev: 2, request: 'offer-1' }
  draft.channel({ readyState: 'open' })
  draft.showDraft(request)
  assert.deepEqual(draft.sent, [], 'Receiving a request cannot acknowledge it')
  shown()
  assert.deepEqual(draft.sent, [{ t: 'draft_shown', d: request }])
  draft.showDraft({ ...request, request: 'offer-2' })
  draft.channel({ readyState: 'open' })
  shown()
  assert.equal(draft.sent.length, 1, 'A replacement channel cannot acknowledge the old request')
  draft.showDraft({ id: 'T1', rev: 2 })
  assert.equal(shown, undefined, 'An older worker can ask to show a draft without a receipt')
  draft.showDraft({ ...request, request: 'offer-3' })
  draft.agent.close()
  shown()
  assert.equal(draft.sent.filter(({ t }) => t === 'draft_shown').length, 1)
  await settle()

  const denied = new DOMException('Permission denied', 'NotAllowedError')
  const denial = setup({ init: Promise.reject(denied) })
  await assert.rejects(denial.agent.open(), error => error === denied)
  assert.equal(denial.timeouts.size, 0)

  const imports = setup({ importWork: never })
  const importsOpen = observe(imports.agent)
  await imports.advance(14999)
  assert.equal(importsOpen.settled, false)
  await imports.advance(1)
  assert.equal(importsOpen.settled, true)
  assert.equal(importsOpen.error.message, 'The voice files did not load.')
  assert.equal(imports.disconnects(), 0, 'No client exists before imports finish')
  assert.equal(imports.timeouts.size, 0)

  for (const key of ['importWork', 'transportImportWork']) {
    for (const message of [
      'Failed to fetch dynamically imported module: https://x/assets/a.js',
      'error loading dynamically imported module: https://x/assets/a.js',
      'Importing a module script failed.',
    ]) {
      const missing = setup({ [key]: Promise.reject(new TypeError(message)) })
      await assert.rejects(missing.agent.open(), { message: 'Tether was updated. Reload the page to use Friday.' })
      assert.equal(missing.timeouts.size, 0)
      assert.equal(missing.disconnects(), 0)
    }
    for (const failure of [new TypeError('Other import error'), new Error('Failed to fetch dynamically imported module')]) {
      const failed = setup({ [key]: Promise.reject(failure) })
      await assert.rejects(failed.agent.open(), error => error === failure)
      assert.equal(failed.timeouts.size, 0)
    }
  }
  console.log('Friday startup: refusals, disconnects, timeouts, cleanup, mic denial identity and import reload errors pass')
  console.log('Friday calls: warnings keep the call and the turn, fatal errors close once')
}

module.exports = { setup }
if (require.main === module) main().catch(error => { console.error(error); process.exitCode = 1 })
