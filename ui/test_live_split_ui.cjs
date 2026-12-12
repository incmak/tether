// The real Live component and Friday readiness check, with fixture audio and API responses.
const assert = require('node:assert/strict')
const { existsSync, readFileSync } = require('node:fs')
const path = require('node:path')
const esbuild = require('esbuild')
const { getBrowser } = require('./browser_test_helper.cjs')

const src = path.join(__dirname, 'src')
const theme = readFileSync(path.join(src, 'index.css'), 'utf8').replace(/^@import .*;$/gm, '')
const origin = 'http://fixture.invalid'
const splitError = 'Friday is off: Friday and Tether use different folders for notes. ' +
  'Set the same path settings for both services, then restart them.'
const entry = `
import { createRoot } from 'react-dom/client'
import { request } from './api'
import { Live } from './Live'

createRoot(document.getElementById('root')).render(
  <Live api={request} panes={[]} sessions={[]} visibleSidebarTab={() => true}
    home={{ needs: [], working: [], done: [] }} selected={null} attention={{ asks: [], count: 0, done: [] }}
    commands={[]} acts onShowPane={() => null} onShowSession={() => ({ error: 'No chats' })} onClose={() => {}} />
)
`
const basicVoice = `
export const sentences = text => [text]
export class LiveVoice {
  constructor(events) { this.events = events }
  open() { return new Promise(resolve => { window.startBasicVoice = resolve }) }
  close() {}
  async speak() { return true }
  level() { return 0 }
  cue() {}
  listen() { this.listening = true; return true }
  finishListening() {
    this.listening = false
    this.events.onPhrase(new Blob(['phrase'], { type: 'audio/wav' }))
  }
}
`

async function exercise(browser, code, width, answer) {
  const context = await browser.newContext({
    viewport: { width, height: 844 }, serviceWorkers: 'block', colorScheme: 'dark', reducedMotion: 'reduce',
  })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  const offers = []
  const reports = []
  try {
    await page.route('**/*', route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      switch (url.pathname) {
        case '/': return route.fulfill({ contentType: 'text/html', body: '<!doctype html><div id="root"></div>' })
        case '/mobile/api/live/agent':
          return route.fulfill({ status: answer.status, json: answer.json })
        case '/mobile/api/live/offer':
          offers.push(request.method())
          return route.fulfill({ status: 500 })
        case '/mobile/api/live/brief': return route.fulfill({ json: { speech: 'No chats are open.' } })
        case '/mobile/api/friday-notes': return route.fulfill({ json: { topics: [] } })
        case '/mobile/api/transcribe': return route.fulfill({ json: { text: 'quiet' } })
        case '/mobile/api/voice-log':
          reports.push(request.postDataJSON())
          return route.fulfill({ json: { ok: true } })
        default: return route.fulfill({ status: 404 })
      }
    })
    await page.goto(origin)
    await page.addStyleTag({ content: theme })
    await page.addStyleTag({ path: path.join(src, 'Live.css') })
    await page.addScriptTag({ content: code })

    const alert = page.getByRole('alert')
    const expected = `${splitError} Using the basic voice instead.`
    await page.waitForFunction(() => typeof window.startBasicVoice === 'function')
    if (answer.notice) assert.equal(await alert.innerText(), expected)
    else assert.equal(await alert.count(), 0)

    await page.evaluate(() => window.startBasicVoice())
    const send = page.getByRole('button', { name: 'Send now' })
    await send.waitFor()
    if (answer.notice) {
      assert.equal(await alert.innerText(), expected)
      const box = await alert.boundingBox()
      assert.ok(box && box.x >= 0 && box.x + box.width <= width, 'The alert fits the viewport')
      assert.deepEqual(reports.map(({ kind, event, detail }) => ({ kind, event, detail })),
        [{ kind: 'friday', event: 'start-failed', detail: splitError }])
      await send.press('Enter')
      await alert.waitFor({ state: 'detached' })
      await send.waitFor()
    } else {
      assert.equal(await alert.count(), 0)
      assert.deepEqual(reports, [])
    }
    assert.deepEqual(offers, [], 'Fallback sends no Friday offer')
    console.log(`Live ${answer.name} passed at ${width}px`)
  } finally {
    await context.close()
  }
}

// Only a 200 answer from the Friday check may show its reason. Error answers keep the silent fallback, as before B509.
const answers = [
  { name: 'split warning and basic voice', status: 200, json: { ok: false, stores: 'split', error: splitError }, notice: true },
  { name: 'silent fallback', status: 200, json: { ok: false }, notice: false },
  { name: 'signed-out 401 stays silent', status: 401, json: { error: 'Sign in required.' }, notice: false },
  { name: 'server error 502 stays silent', status: 502, json: { error: 'Friday worker failed.' }, notice: false },
]

async function main() {
  const { outputFiles: [code] } = await esbuild.build({
    stdin: { contents: entry, sourcefile: 'live-split-harness.tsx', loader: 'tsx', resolveDir: src },
    bundle: true, write: false, format: 'iife', jsx: 'automatic',
    define: { 'process.env.NODE_ENV': '"production"' },
    loader: { '.css': 'empty', '.svg': 'empty', '.png': 'empty' },
    plugins: [{
      name: 'mock-basic-voice',
      setup(build) {
        build.onResolve({ filter: /^\.\/liveVoice$/ }, () => ({ path: 'liveVoice', namespace: 'voice-fixture' }))
        // Resolve the exact case for pairs such as reminders.ts and Reminders.tsx.
        build.onResolve({ filter: /^\.\.?\// }, ({ resolveDir, path: name }) => {
          const source = ['.ts', '.tsx'].map(ext => path.resolve(resolveDir, name + ext)).find(existsSync)
          if (source) return { path: source }
        })
        build.onLoad({ filter: /.*/, namespace: 'voice-fixture' }, () => ({ contents: basicVoice }))
      },
    }],
  })
  const browser = await getBrowser({ local: true })
  try {
    for (const width of [320, 1280]) {
      for (const answer of answers) await exercise(browser, code.text, width, answer)
    }
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
