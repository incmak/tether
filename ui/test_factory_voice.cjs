// Unit tests for ui/src/factoryVoice.ts: real IndexedDB save/load/clear via fake-indexeddb/auto,
// storage quota guard, QuotaExceededError handling, MDN voiceErrorCopy mapping, and
// raw-Blob POST /mobile/api/transcribe contract verification.
const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { afterEach, beforeEach, test } = require('node:test')
const ts = require('typescript')
require('fake-indexeddb/auto')

const load = (file, deps = {}) => {
  const mod = new module.constructor(file)
  mod.require = name => deps[name] ?? require(name)
  mod._compile(ts.transpileModule(readFileSync(file, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText, file)
  return mod.exports
}

const voice = load('src/factoryVoice.ts')
const zone = load('src/zone.ts', { react: {} })
const apiMod = load('src/api.ts', { './zone': zone })

const originalIndexedDB = Object.getOwnPropertyDescriptor(globalThis, 'indexedDB')
const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, 'navigator')
const originalFetch = Object.getOwnPropertyDescriptor(globalThis, 'fetch')

function restoreGlobals() {
  if (originalIndexedDB) Object.defineProperty(globalThis, 'indexedDB', originalIndexedDB)
  if (originalNavigator) Object.defineProperty(globalThis, 'navigator', originalNavigator)
  if (originalFetch) Object.defineProperty(globalThis, 'fetch', originalFetch)
}

function setGlobal(name, value) {
  Object.defineProperty(globalThis, name, {
    value,
    configurable: true,
    writable: true,
  })
}

async function deleteVoiceDb() {
  if (!globalThis.indexedDB) return
  await new Promise((resolve, reject) => {
    const req = globalThis.indexedDB.deleteDatabase(voice.VOICE_DB_NAME)
    req.onsuccess = () => resolve()
    req.onerror = () => reject(req.error)
    req.onblocked = () => resolve()
  })
}

beforeEach(async () => {
  restoreGlobals()
  await deleteVoiceDb()
})

afterEach(async () => {
  restoreGlobals()
  await deleteVoiceDb()
})

test('IndexedDB save, load, overwrite, and clear round-trip real Blob chunks under tether-factory-voice/drafts/pending', async () => {
  assert.equal(await voice.loadVoiceDraft(), null)

  const chunk1 = new Blob(['chunk-one-'], { type: 'audio/webm;codecs=opus' })
  const chunk2 = new Blob(['chunk-two'], { type: 'audio/webm;codecs=opus' })
  const draft = {
    id: 'voice-1',
    createdAt: 1766232000000,
    mimeType: 'audio/webm;codecs=opus',
    chunks: [chunk1, chunk2],
    transcript: 'check payments',
    status: 'kept',
  }

  const saved = await voice.saveVoiceDraft(draft)
  assert.deepEqual(saved, { saved: true })

  // Mutating the caller's array must not affect the stored draft.
  draft.chunks.push(new Blob(['mutated'], { type: 'audio/webm;codecs=opus' }))

  // Verify exact DB name, store name, and key directly against IndexedDB.
  const raw = await new Promise((resolve, reject) => {
    const req = indexedDB.open('tether-factory-voice', 1)
    req.onerror = () => reject(req.error)
    req.onsuccess = () => {
      const db = req.result
      assert.ok(db.objectStoreNames.contains('drafts'))
      const tx = db.transaction('drafts', 'readonly')
      const get = tx.objectStore('drafts').get('pending')
      tx.oncomplete = () => { db.close(); resolve(get.result) }
      tx.onabort = () => { db.close(); reject(tx.error) }
    }
  })
  assert.equal(raw.id, 'voice-1')
  assert.equal(raw.chunks.length, 2)

  const loaded = await voice.loadVoiceDraft()
  assert.ok(loaded)
  assert.equal(loaded.id, 'voice-1')
  assert.equal(loaded.createdAt, 1766232000000)
  assert.equal(loaded.mimeType, 'audio/webm;codecs=opus')
  assert.equal(loaded.transcript, 'check payments')
  assert.equal(loaded.status, 'kept')
  assert.equal(loaded.chunks.length, 2)
  assert.ok(loaded.chunks[0] instanceof Blob)
  assert.equal(await new Blob(loaded.chunks, { type: loaded.mimeType }).text(), 'chunk-one-chunk-two')

  // Overwrite pending slot atomically with offline failure state.
  const updated = await voice.saveVoiceDraft({
    id: 'voice-2',
    createdAt: 1766232005000,
    mimeType: 'audio/ogg;codecs=opus',
    chunks: [new Blob(['offline-audio'], { type: 'audio/ogg;codecs=opus' })],
    status: 'offline',
    error: 'Offline. I convert it when the network returns.',
  })
  assert.deepEqual(updated, { saved: true })

  const reloaded = await voice.loadVoiceDraft()
  assert.ok(reloaded)
  assert.equal(reloaded.id, 'voice-2')
  assert.equal(reloaded.status, 'offline')
  assert.equal(reloaded.error, 'Offline. I convert it when the network returns.')
  assert.equal(await reloaded.chunks[0].text(), 'offline-audio')

  await voice.clearVoiceDraft()
  assert.equal(await voice.loadVoiceDraft(), null)
  // Clearing an already empty store succeeds cleanly.
  await assert.doesNotReject(() => voice.clearVoiceDraft())
})

test('loadVoiceDraft returns null for corrupted records and handles missing IndexedDB safely', async () => {
  // Put a malformed record at key 'pending'.
  await new Promise((resolve, reject) => {
    const req = indexedDB.open('tether-factory-voice', 1)
    req.onupgradeneeded = () => req.result.createObjectStore('drafts')
    req.onerror = () => reject(req.error)
    req.onsuccess = () => {
      const db = req.result
      const tx = db.transaction('drafts', 'readwrite')
      tx.objectStore('drafts').put({ id: '', chunks: ['not-a-blob'], status: 'bogus' }, 'pending')
      tx.oncomplete = () => { db.close(); resolve() }
      tx.onabort = () => { db.close(); reject(tx.error) }
    }
  })
  assert.equal(await voice.loadVoiceDraft(), null)

  // Missing IndexedDB: never throws, honest error on save.
  setGlobal('indexedDB', undefined)
  const res = await voice.saveVoiceDraft({
    id: 'v-missing',
    createdAt: Date.now(),
    mimeType: 'audio/webm',
    chunks: [new Blob(['a'], { type: 'audio/webm' })],
    status: 'kept',
  })
  assert.equal(res.saved, false)
  assert.ok(res.error && res.error.length > 0)
  assert.equal(await voice.loadVoiceDraft(), null)
  await assert.doesNotReject(() => voice.clearVoiceDraft())
})

test('checkVoiceStorage enforces the 2 MB quota threshold and never throws', async () => {
  const TWO_MB = 2 * 1024 * 1024

  // Sufficient headroom (exactly 2 MB passes).
  setGlobal('navigator', {
    storage: { estimate: async () => ({ quota: 10 * 1024 * 1024, usage: 10 * 1024 * 1024 - TWO_MB }) },
  })
  assert.deepEqual(await voice.checkVoiceStorage(), { ok: true })

  // 1 byte below 2 MB triggers honest storage-full reason.
  setGlobal('navigator', {
    storage: { estimate: async () => ({ quota: 10 * 1024 * 1024, usage: 10 * 1024 * 1024 - TWO_MB + 1 }) },
  })
  assert.deepEqual(await voice.checkVoiceStorage(), {
    ok: false,
    reason: 'Not saved: storage is full',
  })

  // Zero quota or usage > quota also fails cleanly.
  setGlobal('navigator', { storage: { estimate: async () => ({ quota: 0, usage: 0 }) } })
  assert.deepEqual(await voice.checkVoiceStorage(), {
    ok: false,
    reason: 'Not saved: storage is full',
  })
  setGlobal('navigator', { storage: { estimate: async () => ({ quota: 500_000, usage: 600_000 }) } })
  assert.deepEqual(await voice.checkVoiceStorage(), {
    ok: false,
    reason: 'Not saved: storage is full',
  })

  // Missing navigator.storage or missing quota field degrades gracefully.
  setGlobal('navigator', {})
  assert.deepEqual(await voice.checkVoiceStorage(), { ok: true })
  setGlobal('navigator', { storage: { estimate: async () => ({}) } })
  assert.deepEqual(await voice.checkVoiceStorage(), { ok: true })

  // Rejected estimate never throws; QuotaExceededError maps to storage-full.
  setGlobal('navigator', { storage: { estimate: async () => { throw new Error('blocked') } } })
  assert.deepEqual(await voice.checkVoiceStorage(), { ok: true })
  setGlobal('navigator', {
    storage: { estimate: async () => { throw new DOMException('Quota exceeded', 'QuotaExceededError') } },
  })
  assert.deepEqual(await voice.checkVoiceStorage(), {
    ok: false,
    reason: 'Not saved: storage is full',
  })

  // Throwing navigator.storage getter never throws.
  setGlobal('navigator', {
    get storage() { throw new DOMException('Denied', 'SecurityError') },
  })
  assert.deepEqual(await voice.checkVoiceStorage(), { ok: true })
})

test('saveVoiceDraft maps QuotaExceededError on request error, transaction abort, sync throw, and legacy code', async () => {
  const sampleDraft = {
    id: 'v-quota',
    createdAt: Date.now(),
    mimeType: 'audio/webm',
    chunks: [new Blob(['audio-data'], { type: 'audio/webm' })],
    status: 'kept',
  }

  function makeFailingIdb(mode) {
    return {
      open() {
        const openReq = {}
        queueMicrotask(() => {
          openReq.result = {
            objectStoreNames: { contains: () => true },
            close() {},
            transaction() {
              const tx = {
                error: null,
                abort() {},
                objectStore() {
                  return {
                    put() {
                      if (mode === 'sync-throw') {
                        throw new DOMException('Disk full', 'QuotaExceededError')
                      }
                      const putReq = { error: null }
                      queueMicrotask(() => {
                        if (mode === 'req-quota-tx-abort') {
                          putReq.error = new DOMException('Disk full', 'QuotaExceededError')
                          putReq.onerror?.({ target: putReq })
                          tx.error = new DOMException('Transaction aborted', 'AbortError')
                          tx.onabort?.({ target: tx })
                        } else if (mode === 'tx-quota') {
                          tx.error = new DOMException('Quota reached', 'QuotaExceededError')
                          tx.onabort?.({ target: tx })
                        } else if (mode === 'firefox-legacy') {
                          tx.error = { name: 'NS_ERROR_DOM_QUOTA_REACHED', message: 'Quota reached' }
                          tx.onabort?.({ target: tx })
                        }
                      })
                      return putReq
                    },
                  }
                },
              }
              return tx
            },
          }
          openReq.onsuccess?.({ target: openReq })
        })
        return openReq
      },
    }
  }

  for (const mode of ['req-quota-tx-abort', 'tx-quota', 'sync-throw', 'firefox-legacy']) {
    setGlobal('indexedDB', makeFailingIdb(mode))
    const result = await voice.saveVoiceDraft(sampleDraft)
    assert.deepEqual(result, {
      saved: false,
      error: 'Not saved: storage is full',
    }, `mode=${mode}`)
  }
})

test('voiceErrorCopy maps all MDN SpeechRecognition and microphone error codes cleanly', () => {
  assert.equal(voice.voiceErrorCopy('not-allowed'), 'Microphone blocked. Allow it in the browser settings.')
  assert.equal(voice.voiceErrorCopy('service-not-allowed'), 'Microphone blocked. Allow it in the browser settings.')
  assert.equal(voice.voiceErrorCopy('  Not-Allowed  '), 'Microphone blocked. Allow it in the browser settings.')
  assert.equal(voice.voiceErrorCopy('NotAllowedError'), 'Microphone blocked. Allow it in the browser settings.')
  assert.equal(voice.voiceErrorCopy('audio-capture'), 'No microphone found on this device.')
  assert.equal(voice.voiceErrorCopy('NotFoundError'), 'No microphone found on this device.')
  assert.equal(
    voice.voiceErrorCopy('network'),
    'Offline. Saved on this device — retries automatically when online, or tap Retry.',
  )
  assert.equal(voice.voiceErrorCopy('no-speech'), 'Converting the recording…')
  assert.equal(voice.voiceErrorCopy('aborted'), 'Dictation stopped.')
  assert.equal(
    voice.voiceErrorCopy('language-not-supported'),
    'Dictation language is not supported on this device. Try typing instead.',
  )
  assert.equal(
    voice.voiceErrorCopy('bad-grammar'),
    'Could not read that dictation. Try again or type your command.',
  )
  assert.equal(
    voice.voiceErrorCopy('NotReadableError'),
    'Microphone is busy in another app. Close it and try again.',
  )
  // Fallback cases are concise and readable.
  const fallback = voice.voiceErrorCopy('something-unexpected')
  assert.equal(fallback, 'Voice input failed. Try again or type your command.')
  assert.equal(voice.voiceErrorCopy(''), fallback)
})

test('transcribeDraftBlob posts raw combined audio Blob matching /mobile/api/transcribe contract', async () => {
  const calls = []
  const mockApi = async (path, body, signal, method, timeout) => {
    calls.push({ path, body, signal, method, timeout })
    return { text: '  approve B218 and run tests  ', audio_seconds: 2.4, seconds: 0.9 }
  }

  const controller = new AbortController()
  const draft = {
    id: 'v-send',
    createdAt: Date.now(),
    mimeType: 'audio/webm;codecs=opus',
    chunks: [
      new Blob(['part-1-'], { type: 'audio/webm;codecs=opus' }),
      new Blob(['part-2'], { type: 'audio/webm;codecs=opus' }),
    ],
    status: 'offline',
  }

  const text = await voice.transcribeDraftBlob(mockApi, draft, controller.signal)
  assert.equal(text, 'approve B218 and run tests')
  assert.equal(calls.length, 1)
  assert.equal(calls[0].path, 'transcribe')
  assert.ok(calls[0].body instanceof Blob)
  assert.equal(calls[0].body.type, 'audio/webm;codecs=opus')
  assert.equal(await calls[0].body.text(), 'part-1-part-2')
  assert.equal(calls[0].signal, controller.signal)
  assert.equal(calls[0].method, undefined)
  assert.equal(calls[0].timeout, 60_000)

  // Invalid mimeType falls back to valid chunk audio/* type or audio/webm.
  const fallbackDraft = {
    id: 'v-mime',
    createdAt: Date.now(),
    mimeType: 'application/octet-stream',
    chunks: [new Blob(['ogg-bytes'], { type: 'audio/ogg' })],
    status: 'failed',
  }
  await voice.transcribeDraftBlob(mockApi, fallbackDraft)
  assert.equal(calls[1].body.type, 'audio/ogg')

  const defaultMimeDraft = {
    id: 'v-default-mime',
    createdAt: Date.now(),
    mimeType: '',
    chunks: [new Blob(['raw-bytes'])],
    status: 'failed',
  }
  await voice.transcribeDraftBlob(mockApi, defaultMimeDraft)
  assert.equal(calls[2].body.type, 'audio/webm')

  // Empty recording rejects without calling api.
  await assert.rejects(
    () => voice.transcribeDraftBlob(mockApi, { ...draft, chunks: [] }),
    /empty/i,
  )
  assert.equal(calls.length, 3)

  // Over 10 MB limit rejects without calling api.
  const huge = new Blob([new Uint8Array(10 * 1024 * 1024 + 1)], { type: 'audio/webm' })
  await assert.rejects(
    () => voice.transcribeDraftBlob(mockApi, { ...draft, chunks: [huge] }),
    /too long/i,
  )
  assert.equal(calls.length, 3)
})

test('transcribeDraftBlob integrates end-to-end with api.request() sending raw audio to POST /mobile/api/transcribe', async () => {
  const seen = []
  setGlobal('fetch', async (url, init) => {
    seen.push({ url, init })
    return new Response(JSON.stringify({ text: 'deploy tether now', audio_seconds: 1.5, seconds: 0.4 }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    })
  })

  const draft = {
    id: 'v-e2e',
    createdAt: Date.now(),
    mimeType: 'audio/webm;codecs=opus',
    chunks: [new Blob(['hello-audio'], { type: 'audio/webm;codecs=opus' })],
    status: 'offline',
  }

  const text = await voice.transcribeDraftBlob(apiMod.request, draft)
  assert.equal(text, 'deploy tether now')
  assert.equal(seen.length, 1)
  assert.equal(seen[0].url, '/mobile/api/transcribe')
  assert.equal(seen[0].init.method, 'POST')
  assert.equal(seen[0].init.credentials, 'same-origin')
  assert.equal(seen[0].init.headers['X-Codex-Mobile'], '1')
  assert.equal(seen[0].init.headers['Content-Type'], 'audio/webm;codecs=opus')
  assert.ok(seen[0].init.body instanceof Blob)
  assert.equal(await seen[0].init.body.text(), 'hello-audio')
})
