const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { dirname, join } = require('node:path')
const { test } = require('node:test')

const packageName = '@pipecat-ai/small-webrtc-transport'

test('Friday can read the negotiated peer ID and current data channel from transport 1.11.0', async t => {
  const manifest = join(dirname(require.resolve(packageName)), '..', 'package.json')
  assert.equal(JSON.parse(readFileSync(manifest, 'utf8')).version, '1.11.0')
  const { SmallWebRTCTransport } = require(packageName)

  const channels = []
  const remoteAnswers = []
  class PeerConnection extends EventTarget {
    addTransceiver() {}
    createDataChannel(label) {
      const channel = Object.assign(new EventTarget(), { label, readyState: 'open' })
      channels.push(channel)
      return channel
    }
    async createOffer() { return { type: 'offer', sdp: 'mock offer' } }
    async setLocalDescription(offer) { this.localDescription = offer }
    async setRemoteDescription(answer) { remoteAnswers.push(answer) }
  }

  const original = Object.getOwnPropertyDescriptor(globalThis, 'RTCPeerConnection')
  Object.defineProperty(globalThis, 'RTCPeerConnection', { configurable: true, value: PeerConnection })
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'RTCPeerConnection', original)
    else delete globalThis.RTCPeerConnection
  })
  let peer = 'first-peer'
  t.mock.method(globalThis, 'fetch', async () => Response.json({ type: 'answer', sdp: 'mock answer', pc_id: peer }))
  const transport = new SmallWebRTCTransport({
    webrtcRequestParams: { endpoint: 'https://fixture.invalid/offer' },
    mediaManager: { tracks: () => ({ local: {} }) },
  })

  // This path creates the channel and negotiates with the server on both initial connect and peer replacement.
  await transport.startNewPeerConnection()
  assert.equal(transport.pc_id, 'first-peer')
  assert.equal(transport.dc, channels[0])
  assert.equal(transport.dc.readyState, 'open')

  peer = 'replacement-peer'
  await transport.startNewPeerConnection(true)
  assert.equal(transport.pc_id, 'replacement-peer')
  assert.equal(transport.dc, channels[1])
  assert.notEqual(transport.dc, channels[0])
  assert.equal(transport.dc.readyState, 'open')
  assert.deepEqual(remoteAnswers.map(answer => answer.pc_id), ['first-peer', 'replacement-peer'])
})
