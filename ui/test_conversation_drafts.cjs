// Run against ui/dist or DIST=<build>. Every terminal write and attachment stays in the browser fixture.
const assert = require('node:assert/strict')
const path = require('node:path')
const { getBrowser, prefsStore } = require('./browser_test_helper.cjs')

const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const pane = { id: '%45', tmux_session: '$1', label: 'Draft fixture', pane_name: 'Draft fixture',
  agent: 'claude', dir: '/fixture', state: 'Idle', writable: true, thread: 'first-thread', approval: null }
const second = 'second-thread'
const api = '/mobile/api/'
const time = '2026-07-01T12:00:00Z'
const fixture = {
  sessions: { sessions: [pane], default_thread: pane.thread },
  host: { name: 'Fixture', office: false }, 'projects/marks': {}, 'projects/backlog': { text: '' },
  'side-shells': { shells: [] }, 'work/board': { revision: 1, projects: [], items: [], stages: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  catalog: { commands: [], plugins: [], mcp: [], note: '' },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'codex-runs': { pane: pane.id, running: 0, runs: [] },
}
const snapshot = (thread, extra = {}) => ({
  thread, agent: pane.agent, session: pane.id, writable: true, approval: null, earlier: 0, limit: 40,
  busy: false, state: 'Idle', messages: [{ id: thread ?? 'fresh', text: thread ?? 'Fresh thread', role: 'assistant', time }], ...extra,
})
const working = { busy: true, state: 'Working' }
const queued = { ...working, queued: [{ text: 'Text waiting in the terminal', time }] }
const requestFor = (page, endpoint) => page.waitForRequest(request =>
  request.method() === 'POST' && new URL(request.url()).pathname === api + endpoint)
async function draftIs(page, box, expected) {
  await page.waitForFunction(value => document.querySelector('.composer textarea')?.value === value, expected).catch(async error => {
    assert.equal(await box.inputValue(), expected, 'The composer must keep the expected draft')
    throw error
  })
}
const file = name => ({ name, mimeType: 'text/plain', buffer: Buffer.from('fixture file') })
let caseNumber = 0

async function withChat(context, width, { initial, prefs }, test) {
  const page = await context.newPage()
  const origin = `http://drafts-${process.pid}-${++caseNumber}.test`
  const held = new Map()
  const uploads = []
  const errors = []
  const stored = prefsStore({ prefs })
  let chat = snapshot(pane.thread, initial)
  try {
    page.setDefaultTimeout(6000)
    await page.setViewportSize({ width, height: width === 320 ? 640 : 800 })
    page.on('pageerror', error => errors.push(error.stack?.split('\n').slice(0, 3).join('\n') ?? error.message))
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (url.pathname.startsWith(api)) {
        const endpoint = url.pathname.slice(api.length)
        if (endpoint === 'stream') return route.fulfill({ status: 204 })
        if (endpoint === 'chat') return route.fulfill({ json: chat })
        if (endpoint === 'prefs') {
          return route.fulfill({ json: request.method() === 'POST' ? stored.post(request.postDataJSON()) : stored.get() })
        }
        let json = fixture[endpoint] ?? {}
        if (endpoint === 'upload') {
          const headers = request.headers()
          const name = decodeURIComponent(headers['x-filename'])
          uploads.push({ name, session: headers['x-session'], thread: headers['x-thread'] })
          json = { path: `/fixture/uploads/${name}`, name }
        }
        const pending = held.get(endpoint)
        if (pending) {
          held.delete(endpoint)
          json = await pending.promise ?? json
        }
        return route.fulfill({ json })
      }
      if (!url.pathname.startsWith('/chat/') || url.pathname === '/chat/sw.js') return route.fulfill({ status: 404 })
      const asset = url.pathname === '/chat/' ? path.join(dist, 'index.html') : path.resolve(dist, '.' + url.pathname.slice('/chat'.length))
      assert(asset.startsWith(dist + path.sep))
      return route.fulfill({ path: asset })
    })
    await page.addInitScript(paneId => {
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('Fixture disables service workers'))
      if (!sessionStorage.getItem('draft-fixture')) {
        sessionStorage.setItem('draft-fixture', '1')
        localStorage.setItem('tmux-chat.prefs.synced', '1')
        localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: paneId, voiceOff: true, voiceSound: false }))
      }
      window.revokedDraftFixtureUrls = []
      const revoke = URL.revokeObjectURL
      URL.revokeObjectURL = url => {
        window.revokedDraftFixtureUrls.push(url)
        revoke.call(URL, url)
      }
    }, pane.id)
    await page.goto(`${origin}/chat/?session=${encodeURIComponent(pane.id)}`, { waitUntil: 'domcontentloaded' })
    const box = page.locator('.composer textarea')
    await page.locator('.composer textarea:enabled').waitFor()
    const advance = async thread => {
      // Keep the /sessions pane list on the first thread. /chat learns about the native reset first.
      chat = snapshot(thread)
      await page.getByText(thread ?? 'Fresh thread', { exact: true }).waitFor()
      assert.equal(await page.locator('.chat-panel').getAttribute('data-pane'), pane.id)
    }
    const active = []
    const hold = endpoint => {
      const gate = Promise.withResolvers()
      held.set(endpoint, gate)
      active.push(gate)
      return gate.resolve
    }
    try {
      await test({ page, box, advance, hold, uploads })
      assert.deepEqual(errors, [], 'The fixture must have no uncaught browser errors')
    } finally {
      for (const gate of active) gate.resolve()
    }
  } finally {
    await page.close()
  }
}

async function restore(page, text) {
  await page.getByText(/^Recover drafts\b/).press('Enter')
  await page.getByText(text, { exact: true }).waitFor()
  await page.getByRole('button', { name: 'Restore draft' }).press('Enter')
}

async function beginRecovery({ page, hold }, action) {
  const endpoint = action === 'Stop' ? 'key' : 'unqueue'
  const release = hold(endpoint)
  if (action === 'Unqueue') await page.getByRole('button', { name: '1 queued', exact: true }).press('Enter')
  const label = action === 'Stop' ? 'Stop response (Esc)' : 'Cancel this queued message'
  const trigger = page.getByRole('button', { name: label, exact: true })
  const [request] = await Promise.all([requestFor(page, endpoint), action === 'Stop' ? trigger.click() : trigger.press('Enter')])
  const scope = { session: pane.id, thread: pane.thread }
  assert.deepEqual(request.postDataJSON(), action === 'Stop' ? { ...scope, key: 'Escape', stop: true } : scope)
  return text => release(action === 'Stop' ? { restored: text } : { text })
}

async function main() {
  const browser = await getBrowser()
  const context = browser.contexts()[0]
  const failures = []
  const run = async (name, width, options, test) => {
    try {
      await withChat(context, width, options, test)
      console.log(`ok ${width}px ${name}`)
    } catch (error) {
      failures.push(`${width}px ${name}`)
      console.error(`FAIL ${width}px ${name}`, error.message)
    }
  }
  try {
    if (!context || context.pages().length >= 3) throw new Error('The browser has no context or already has three tabs')
    for (const width of [320, 1280]) {
      await run('same pane reset isolates drafts and offers explicit recovery', width, {}, async ({ page, box, advance }) => {
        await box.fill('Old conversation draft')
        await advance(second)
        assert.equal(await box.inputValue(), '', 'The new thread must start with an empty composer')
        await box.fill('New conversation draft')
        await advance(pane.thread)
        assert.equal(await box.inputValue(), 'Old conversation draft', 'Returning to the first thread loads its own draft')
        await advance(second)
        assert.equal(await box.inputValue(), 'New conversation draft')
        await page.reload({ waitUntil: 'domcontentloaded' })
        await page.getByText(second, { exact: true }).waitFor()
        assert.equal(await box.inputValue(), 'New conversation draft', 'Reload follows the chat thread even while the pane list is stale')
        await restore(page, 'Old conversation draft')
        assert.match(await box.inputValue(), /^New conversation draft\n+Old conversation draft$/)
      })

      for (const [action, initial] of [['Stop', working], ['Unqueue', queued]]) {
        await run(`${action} merges with typing during the write`, width, { initial }, async fixture => {
          const { page, box } = fixture
          if (action === 'Unqueue') await box.fill('Earlier typing')
          const release = await beginRecovery(fixture, action)
          await box.fill('Latest typing')
          release('Recovered terminal text')
          await draftIs(page, box, action === 'Stop' ? 'Recovered terminal text\n\nLatest typing' : 'Latest typing\nRecovered terminal text')
        })

        await run(`late ${action} keeps recovered text in its first thread`, width, { initial }, async fixture => {
          const { page, box, advance } = fixture
          const release = await beginRecovery(fixture, action)
          await advance(second)
          await box.fill('Keep this other draft')
          release('Recovered after reset')
          await page.getByText(/^Recover drafts\b/).waitFor().catch(async error => {
            assert.equal(await box.inputValue(), 'Keep this other draft', 'The old response must leave the new draft alone')
            throw error
          })
          assert.equal(await box.inputValue(), 'Keep this other draft')
          await advance(pane.thread)
          assert.equal(await box.inputValue(), 'Recovered after reset')
        })
      }

      await run('reset closes the old preview and leaves uploads independent', width, {}, async ({ page, advance, hold, uploads }) => {
        const picker = page.locator('.composer input[type=file]').first()
        await picker.setInputFiles({ name: 'first.gif', mimeType: 'image/gif', buffer: Buffer.from(
          'R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7', 'base64') })
        const preview = page.getByRole('button', { name: 'View first.gif', exact: true })
        const oldUrl = await preview.locator('img').getAttribute('src')
        assert.match(oldUrl, /^blob:/)
        const release = hold('upload')
        const [request] = await Promise.all([requestFor(page, 'upload'), picker.setInputFiles([file('held.txt'), file('queued.txt')])])
        assert.equal(decodeURIComponent(request.headers()['x-filename']), 'held.txt')
        await preview.click()
        const viewer = page.getByRole('dialog', { name: 'first.gif', exact: true })
        await viewer.waitFor()
        await advance(second)
        assert.equal(await viewer.isVisible(), false, 'An open preview belongs to the old composer')
        await page.waitForFunction(url => window.revokedDraftFixtureUrls.includes(url), oldUrl)
        await picker.setInputFiles(file('fresh.txt'))
        await page.getByRole('button', { name: 'Remove fresh.txt', exact: true }).waitFor()
        release()
        const response = await request.response()
        await response?.finished()
        assert.deepEqual(uploads, [
          { name: 'first.gif', session: pane.id, thread: pane.thread },
          { name: 'held.txt', session: pane.id, thread: pane.thread },
          { name: 'fresh.txt', session: pane.id, thread: second },
        ])
        const [send] = await Promise.all([requestFor(page, 'message'), page.getByRole('button', { name: 'Send message', exact: true }).click()])
        assert.deepEqual(send.postDataJSON(), { session: pane.id, thread: second, message: '/fixture/uploads/fresh.txt' })
        await page.getByRole('button', { name: 'Remove fresh.txt', exact: true }).waitFor({ state: 'hidden' })
      })
    }
    await run('first send can create a thread after the composer has already changed', 320, {}, async ({ page, box, advance, hold }) => {
      await box.fill('Draft from before the native reset')
      await advance(null)
      assert.equal(await box.inputValue(), '', 'The fresh thread has its own draft even before it gets an ID')
      await box.fill('First prompt')
      const release = hold('message')
      const [request] = await Promise.all([requestFor(page, 'message'), page.getByRole('button', { name: 'Send message', exact: true }).click()])
      assert.deepEqual(request.postDataJSON(), { session: pane.id, thread: null, message: 'First prompt' })
      await advance(second)
      await box.fill('Next prompt')
      await page.getByText(/^Recover drafts\b/).press('Enter')
      const earlier = page.locator('.draft-recovery').getByText('First prompt', { exact: true })
      await earlier.waitFor()
      release()
      await earlier.waitFor({ state: 'hidden' })
      assert.equal(await box.inputValue(), 'Next prompt', 'The old send leaves the new draft intact')
      await page.getByText('Draft from before the native reset', { exact: true }).waitFor()
    })
    await run('send clears only the attachments it submitted', 1280, {}, async ({ page, box, hold }) => {
      const picker = page.locator('.composer input[type=file]').first()
      await picker.setInputFiles(file('submitted.txt'))
      const sent = page.getByRole('button', { name: 'Remove submitted.txt', exact: true })
      await sent.waitFor()
      await box.fill('Send with the first file')
      const release = hold('message')
      const [request] = await Promise.all([requestFor(page, 'message'), page.getByRole('button', { name: 'Send message', exact: true }).click()])
      assert.equal(request.postDataJSON().message, '/fixture/uploads/submitted.txt Send with the first file')
      await picker.setInputFiles(file('next.txt'))
      const next = page.getByRole('button', { name: 'Remove next.txt', exact: true })
      await next.waitFor()
      release()
      await sent.waitFor({ state: 'hidden' })
      await next.waitFor()
      await draftIs(page, box, '')
    })
    await run('legacy pane draft needs explicit recovery', 320, {
      prefs: { drafts: { [pane.id]: { text: 'Legacy pane draft', at: Date.now() / 1000 } } },
    }, async ({ page, box }) => {
      await page.getByText(/^Recover drafts\b/).waitFor()
      assert.equal(await box.inputValue(), '')
      await restore(page, 'Legacy pane draft')
      await draftIs(page, box, 'Legacy pane draft')
    })
  } finally {
    await browser.close()
  }
  assert.deepEqual(failures, [])
}

main().catch(error => { console.error(error); process.exitCode = 1 })
