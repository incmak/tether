// @browser-test
// Real Chromium dictation test with --use-fake-device-for-media-stream and a speech WAV.
// Proves:
// 1. Android Chrome picks server voice directly (no SpeechRecognition), shows the source hint,
//    records real MediaRecorder audio from the fake mic, posts to /mobile/api/transcribe, and fills the composer.
// 2. Desktop Chrome with a failing SpeechRecognition (start audio stop nomatch end) rescues the recorded
//    backup audio via /mobile/api/transcribe and fills the composer instead of showing only "No speech heard".
const { strict: assert } = require('node:assert')
const { execFileSync } = require('node:child_process')
const fs = require('node:fs')
const fsp = require('node:fs/promises')
const http = require('node:http')
const os = require('node:os')
const path = require('node:path')
const { chromium } = require('playwright-core')
const { guardCrashScreen, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const LIVE_URL = process.env.TETHER_LIVE_TRANSCRIBE_URL || ''
const STEP_TIMEOUT = 15000
const TRANSCRIBE_TIMEOUT = LIVE_URL ? 45000 : 15000
const MIME = {
  '.html': 'text/html',
  '.js': 'text/javascript',
  '.css': 'text/css',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.json': 'application/json',
  '.webmanifest': 'application/manifest+json',
}

const pane = {
  id: '%1', tmux_session: '$1', label: 'project:0.1', pane_name: 'Voice test',
  agent: 'claude', dir: '/srv/project', state: 'Idle', writable: true, thread: 't1', approval: null, ask: null,
}
const fixture = {
  ...emptyApiFixtures,
  sessions: { sessions: [pane], default_thread: 't1' },
  chat: {
    messages: [{ id: 'a1', role: 'assistant', text: 'Ready for voice input.', time: new Date().toISOString() }],
    busy: false, thread: 't1', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null,
  },
  footer: { observed: true, model: 'Opus 5.5', mode: 'default', notices: [] },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, stream: {}, 'codex-runs': { pane: '%1', running: 0, runs: [] },
  'browser/agents': { enabled: false, available: false, reason: '', agents: [], asks: [] }, 'browser/tabs': { tabs: [] },
  'work/board': { revision: 1, projects: [], items: [], stages: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] }, usage: { claude: null, codex: null },
}

// Build a valid 16 kHz mono 16-bit PCM WAV with speech-band energy so Chromium's fake audio device
// feeds non-silent audio into MediaRecorder even when no external WAV path is supplied.
function writeSyntheticWav(filePath, seconds = 3) {
  const sampleRate = 16000
  const count = sampleRate * seconds
  const dataBytes = count * 2
  const buf = Buffer.alloc(44 + dataBytes)
  buf.write('RIFF', 0)
  buf.writeUInt32LE(36 + dataBytes, 4)
  buf.write('WAVE', 8)
  buf.write('fmt ', 12)
  buf.writeUInt32LE(16, 16)
  buf.writeUInt16LE(1, 20)  // PCM
  buf.writeUInt16LE(1, 22)  // mono
  buf.writeUInt32LE(sampleRate, 24)
  buf.writeUInt32LE(sampleRate * 2, 28)
  buf.writeUInt16LE(2, 32)
  buf.writeUInt16LE(16, 34)
  buf.write('data', 36)
  buf.writeUInt32LE(dataBytes, 40)
  for (let i = 0; i < count; i++) {
    const t = i / sampleRate
    const envelope = Math.sin(Math.PI * (t % 0.5) / 0.5)
    const sample = envelope * (0.35 * Math.sin(2 * Math.PI * 220 * t) + 0.25 * Math.sin(2 * Math.PI * 440 * t) + 0.15 * Math.sin(2 * Math.PI * 880 * t))
    buf.writeInt16LE(Math.max(-32767, Math.min(32767, Math.round(sample * 32767))), 44 + i * 2)
  }
  fs.writeFileSync(filePath, buf)
}

async function launchWithFakeMic(wavPath) {
  const args = [
    '--use-fake-ui-for-media-stream',
    '--use-fake-device-for-media-stream',
    `--use-file-for-fake-audio-capture=${wavPath}`,
  ]
  const choices = [{ label: 'Playwright Chromium', options: {} }, { label: 'system Chrome', options: { channel: 'chrome' } }]
  if (process.env.MOBILE_TMUX_CHROME) choices.unshift({ label: 'MOBILE_TMUX_CHROME', options: { executablePath: process.env.MOBILE_TMUX_CHROME } })
  for (const name of ['chromium', 'chromium-browser', 'google-chrome', 'google-chrome-stable', 'chrome']) {
    try {
      const executablePath = execFileSync(process.platform === 'win32' ? 'where' : 'which', [name], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], timeout: 2000 }).trim().split(/\r?\n/)[0]
      choices.push({ label: name, options: { executablePath } })
    } catch { /* try next */ }
  }
  const failures = []
  for (const choice of choices) {
    let browser
    try {
      browser = await chromium.launch({ headless: true, timeout: STEP_TIMEOUT, args, ...choice.options })
      console.log(`Browser: local headless ${choice.label} (fake media stream)`)
      return browser
    } catch (error) {
      failures.push(`${choice.label}: ${error?.message?.split('\n', 1)[0] || error}`)
      if (browser) await browser.close().catch(() => {})
    }
  }
  throw new Error(`No usable local Chromium for fake media stream test (${failures.join('; ')})`)
}

async function forwardLiveTranscribe(body, headers) {
  const response = await fetch(LIVE_URL, {
    method: 'POST',
    body,
    signal: AbortSignal.timeout(TRANSCRIBE_TIMEOUT),
    headers: {
      'Content-Type': headers['content-type'] || 'audio/webm',
      ...(headers['x-recording'] ? { 'X-Recording': headers['x-recording'] } : {}),
      ...(headers['x-hinglish'] ? { 'X-Hinglish': headers['x-hinglish'] } : {}),
    },
  })
  const data = await response.json()
  return { status: response.status, json: data }
}

async function mountFixture(page, { onTranscribe }) {
  page.setDefaultTimeout(STEP_TIMEOUT)
  page.setDefaultNavigationTimeout(STEP_TIMEOUT)
  await page.routeWebSocket('**/*', ws => ws.close())
  const prefs = prefsStore({ prefs: { theme: 'dark', voiceOff: false, voiceSound: false } })
  await page.route('**/*', async route => {
    const req = route.request()
    const url = new URL(req.url())
    if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
    if (url.pathname === '/mobile/api/transcribe') {
      const result = await onTranscribe(req)
      return route.fulfill(result)
    }
    if (url.pathname.startsWith('/mobile/api/')) {
      const ep = url.pathname.slice(12)
      if (ep === 'prefs') return route.fulfill({ json: req.method() === 'GET' ? prefs.get() : prefs.post(req.postDataJSON()) })
      if (ep === 'voice-log') return route.fulfill({ status: 204, body: '' })
      if (req.method() === 'POST') return route.fulfill({ json: {} })
      if (ep === 'stream') return route.fulfill({ status: 204, body: '' })
      if (ep.startsWith('chat')) return route.fulfill({ json: fixture.chat })
      return route.fulfill({ json: fixture[ep] || {} })
    }
    if (url.pathname.startsWith('/chat/')) {
      const file = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.join(DIST, decodeURIComponent(url.pathname.slice(5)))
      try {
        return await route.fulfill({ body: await fsp.readFile(file), contentType: MIME[path.extname(file)] || 'application/octet-stream' })
      } catch {
        return route.fulfill({ status: 404, body: '' })
      }
    }
    return route.abort()
  })
  await page.addInitScript(() => {
    localStorage.clear()
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ theme: 'dark', voiceOff: false, voiceSound: false }))
  })
}

async function waitForRecording(page, prefix, minSec, label) {
  let outcome
  try {
    outcome = await page.waitForFunction(({ prefix, sec }) => {
      const status = (document.querySelector('.composer .composer-status')?.textContent || '').trim()
      const error = (document.querySelector('.composer-error')?.textContent || '').trim()
      const re = new RegExp(`${prefix} · (\\d+):(\\d{2})`)
      const match = re.exec(status)
      if (match && Number(match[1]) * 60 + Number(match[2]) >= sec) return { kind: 'ok', status }
      if (error) return { kind: 'error', status, error }
      return null
    }, { prefix, sec: minSec }, { timeout: STEP_TIMEOUT })
  } catch (err) {
    const snap = await page.evaluate(() => ({
      ua: navigator.userAgent,
      hasMediaDevices: !!navigator.mediaDevices,
      hasGetUserMedia: !!navigator.mediaDevices?.getUserMedia,
      hasMediaRecorder: typeof MediaRecorder !== 'undefined',
      status: document.querySelector('.composer .composer-status')?.textContent,
      error: document.querySelector('.composer-error')?.textContent,
      micLabels: Array.from(document.querySelectorAll('button.mic')).map(b => b.getAttribute('aria-label')),
      speechStarts: window.__speechStarts,
    })).catch(() => null)
    throw new Error(`${label}: ${err.message} snap=${JSON.stringify(snap)}`)
  }
  const value = await outcome.jsonValue()
  assert.equal(value.kind, 'ok', `${label}: expected "${prefix}", got error=${JSON.stringify(value.error)} status=${JSON.stringify(value.status)}`)
  return value.status
}

async function waitForComposerResult(page, label) {
  const outcome = await page.waitForFunction(() => {
    const busy = !!document.querySelector('button.mic.active')
    const text = (document.querySelector('.composer textarea')?.value || '').trim()
    const error = (document.querySelector('.composer-error')?.textContent || '').trim()
    if (busy) return null
    if (text) return { kind: 'text', text, error }
    if (error) return { kind: 'error', text, error }
    return null
  }, null, { timeout: TRANSCRIBE_TIMEOUT })
  const value = await outcome.jsonValue()
  assert.equal(value.kind, 'text', `${label}: expected transcribed text, got composer error: ${JSON.stringify(value.error)}`)
  return value.text
}

async function main() {
  assert(fs.existsSync(path.join(DIST, 'index.html')), `Missing built UI at ${DIST}; run pnpm run build first.`)
  const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tether-mic-test-'))
  const wavPath = process.env.TETHER_FAKE_WAV || path.join(tempDir, 'speech.wav')
  let server = null
  let browser = null

  try {
    if (!process.env.TETHER_FAKE_WAV) writeSyntheticWav(wavPath, 3)

    server = http.createServer((req, res) => { res.writeHead(404); res.end() })
    await new Promise((resolve, reject) => {
      server.once('error', reject)
      server.listen(0, '127.0.0.1', resolve)
    })
    const origin = `http://localhost:${server.address().port}`
    browser = await launchWithFakeMic(wavPath)

    // 1. Android Chrome: picks server voice directly (no SpeechRecognition), streams fake-mic audio to /mobile/api/transcribe.
    {
      const context = await browser.newContext({
        viewport: { width: 390, height: 844 },
        hasTouch: true,
        userAgent: 'Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Mobile Safari/537.36',
        locale: 'en-IN',
        permissions: ['microphone'],
      })
      guardCrashScreen(context)
      try {
        const page = await context.newPage()
        await page.addInitScript(() => {
          window.__speechStarts = 0
          class BrokenAndroidSpeech {
            start() { window.__speechStarts++ }
            stop() {}
            abort() {}
          }
          window.SpeechRecognition = BrokenAndroidSpeech
          window.webkitSpeechRecognition = BrokenAndroidSpeech
        })
        const uploads = []
        await mountFixture(page, {
          onTranscribe: async req => {
            const body = req.postDataBuffer() || Buffer.alloc(0)
            const headers = req.headers()
            uploads.push({ size: body.length, type: headers['content-type'] || '', live: headers['x-live'] === '1', mobile: headers['x-codex-mobile'], recording: headers['x-recording'] || '', hinglish: headers['x-hinglish'] || '' })
            if (LIVE_URL && !headers['x-live']) return await forwardLiveTranscribe(body, headers)
            return { status: 200, json: { text: headers['x-live'] ? 'Check the Tether' : 'Check the Tether server logs and push to main.' } }
          },
        })
        await page.goto(`${origin}/chat/?session=%251`)
        const startBtn = page.getByRole('button', { name: 'Start voice input' })
        await startBtn.waitFor({ timeout: STEP_TIMEOUT })
        await startBtn.tap()

        const minSec = LIVE_URL ? 4 : 1
        const hintText = await waitForRecording(page, 'Server voice', minSec, 'Android server voice')
        assert(hintText.includes('Server voice'), `Expected Server voice hint on Android, got: ${hintText}`)

        await page.getByRole('button', { name: 'Stop recording' }).click()
        const finalText = await waitForComposerResult(page, 'Android server voice')
        const speechStarts = await page.evaluate(() => window.__speechStarts)
        const errorCount = await page.locator('.composer-error').count()

        assert.equal(speechStarts, 0, 'Android must not start SpeechRecognition when MediaRecorder is available')
        const finals = uploads.filter(u => !u.live)
        assert.equal(finals.length, 1, `Expected 1 final /mobile/api/transcribe upload, got ${finals.length}`)
        assert(finals[0].size > 0, `Expected non-empty audio blob from MediaRecorder, got ${finals[0].size} bytes`)
        assert(finals[0].type.startsWith('audio/'), `Expected audio/* Content-Type, got ${finals[0].type}`)
        assert.equal(finals[0].mobile, '1')
        assert.equal(finals[0].hinglish, '1', 'Android final server-voice upload must send X-Hinglish: 1')
        for (const live of uploads.filter(u => u.live)) assert.equal(live.hinglish, '', 'Live preview must not send X-Hinglish')
        assert(finals[0].recording.length >= 8, 'Expected X-Recording header')
        assert.equal(errorCount, 0, 'Expected no error notice after successful server transcription')
        if (!LIVE_URL) assert.equal(finalText, 'Check the Tether server logs and push to main.')
        console.log(`ok Android fake-mic server path: uploaded ${finals[0].size} bytes (${finals[0].type}), text=${JSON.stringify(finalText)}`)
      } finally {
        await context.close()
      }
    }

    // 2. Desktop Chrome: SpeechRecognition fails with "start audio stop nomatch end", backup MediaRecorder rescues the words.
    {
      const context = await browser.newContext({
        viewport: { width: 1280, height: 800 },
        userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36',
        locale: 'en-IN',
        permissions: ['microphone'],
      })
      guardCrashScreen(context)
      try {
        const page = await context.newPage()
        await page.addInitScript(() => {
          class NomatchSpeech {
            start() { setTimeout(() => this.onaudiostart?.(), 20) }
            stop() { setTimeout(() => { this.onnomatch?.(); this.onend?.() }, 20) }
            abort() {}
          }
          window.SpeechRecognition = NomatchSpeech
          window.webkitSpeechRecognition = NomatchSpeech
        })
        const uploads = []
        await mountFixture(page, {
          onTranscribe: async req => {
            const body = req.postDataBuffer() || Buffer.alloc(0)
            const headers = req.headers()
            uploads.push({ size: body.length, type: headers['content-type'] || '', live: headers['x-live'] === '1', hinglish: headers['x-hinglish'] || '' })
            if (LIVE_URL && !headers['x-live']) return await forwardLiveTranscribe(body, headers)
            return { status: 200, json: { text: 'Rescued Indian English dictation.' } }
          },
        })
        await page.goto(`${origin}/chat/?session=%251`)
        await page.getByRole('button', { name: 'Start voice input' }).click()

        const minSec = LIVE_URL ? 4 : 1
        await waitForRecording(page, 'Browser voice', minSec, 'Desktop nomatch rescue')

        await page.getByRole('button', { name: 'Stop recording' }).click()
        const finalText = await waitForComposerResult(page, 'Desktop nomatch rescue')
        const errorCount = await page.locator('.composer-error').count()
        const finals = uploads.filter(u => !u.live)

        assert.equal(finals.length, 1, `Expected 1 rescue upload after nomatch, got ${finals.length}`)
        assert(finals[0].size > 0, `Expected non-empty rescue audio blob, got ${finals[0].size}`)
        assert.equal(finals[0].hinglish, '', 'Desktop rescue upload must not send X-Hinglish')
        assert.equal(errorCount, 0, 'Must not show only "No speech heard" when backup audio was rescued')
        if (!LIVE_URL) assert.equal(finalText, 'Rescued Indian English dictation.')
        console.log(`ok Desktop nomatch rescue: uploaded ${finals[0].size} bytes (${finals[0].type}), text=${JSON.stringify(finalText)}`)
      } finally {
        await context.close()
      }
    }
  } finally {
    if (browser) await browser.close().catch(() => {})
    if (server) server.close()
    fs.rmSync(tempDir, { recursive: true, force: true })
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
