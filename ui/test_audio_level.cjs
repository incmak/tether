const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { test } = require('node:test')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

function load(file, globals = {}) {
  const exports = {}
  const source = readFileSync(join(__dirname, 'src', file), 'utf8')
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  })
  runInNewContext(outputText, { exports, ...globals }, { filename: file })
  return exports
}

test('audioLevel accepts finite numbers and numeric strings and clamps to 0..1', () => {
  const { audioLevel } = load('audioLevel.ts')
  for (const value of [undefined, null, NaN, 'NaN', '', '  ', Infinity, -Infinity, true, {}, -0.5]) {
    assert.equal(audioLevel(value), 0, `audioLevel(${JSON.stringify(String(value))})`)
  }
  for (const [value, expected] of [[1.5, 1], ['0.250000', 0.25], [0.4, 0.4], ['1.5', 1]]) {
    assert.equal(audioLevel(value), expected, `audioLevel(${JSON.stringify(value)})`)
  }
})

test('FridayAgent exposes finite levels from Pipecat callbacks', async t => {
  let callbacks
  class PipecatClient {
    constructor(options) { callbacks = options.callbacks }
    async initDevices() {}
    async connect() {}
    async disconnect() {}
  }
  class DeviceVoice {
    async open() {}
    close() {}
  }
  const window = { RTCPeerConnection: class {}, addEventListener() {}, removeEventListener() {} }
  const { FridayAgent } = load('fridayAgent.ts', {
    window, Headers, Audio: class {}, setTimeout, clearTimeout,
    setInterval: () => 1, clearInterval() {},
    require: name => {
      if (name === './audioLevel') return load('audioLevel.ts')
      if (name === './deviceVoice') return { DeviceVoice }
      if (name === '@pipecat-ai/client-js') return { PipecatClient }
      if (name === '@pipecat-ai/small-webrtc-transport') return { SmallWebRTCTransport: class {} }
      throw Error(`Unexpected import: ${name}`)
    },
  })
  const agent = new FridayAgent({ tools: {}, onTurn() {}, onClosed() {} })
  await agent.open()
  try {
    await t.test('undefined microphone level reads as zero', () => {
      callbacks.onLocalAudioLevel(undefined)
      assert.equal(agent.level(), 0)
    })
    await t.test('numeric microphone strings retain the gain', () => {
      callbacks.onLocalAudioLevel('0.250000')
      assert.equal(agent.level(), 0.75)
    })
    await t.test('NaN microphone level stays finite', () => {
      callbacks.onLocalAudioLevel(NaN)
      assert.ok(Number.isFinite(agent.level()))
    })
    await t.test('undefined remote level stays finite while speaking', () => {
      callbacks.onRemoteAudioLevel(undefined)
      callbacks.onBotStartedSpeaking()
      assert.equal(agent.turn, 'speaking')
      assert.ok(Number.isFinite(agent.level()))
    })
  } finally {
    agent.close()
  }
})
