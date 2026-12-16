// Test BrowserPanel auto-follow resilience across failed status polls (B1531 review r2 a3: failures A & B)
// and non-MCP grants (b3). Serves a fresh UI build on loopback; no real browser tabs or terminals are touched.
const assert = require('node:assert/strict')
const { execFileSync } = require('node:child_process')
const { mkdtempSync, rmSync } = require('node:fs')
const { readFile } = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const { getBrowser } = require('./browser_test_helper.cjs')

const uiDir = __dirname
const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml' }
const prefix = '/mobile/api/'
const device = { id: 'desktop', label: 'Desktop', width: 640, height: 400, touch: false }
const testTab = { id: 'test-1', preset: 'desktop', title: 'Test page', url: 'https://test.invalid/', mode: 'agent', owner: { pane: '%1' }, controller: 'agent', width: 640, height: 400, touch: false }
const signedTab = { id: 'signed-1', preset: 'desktop', title: 'Signed page', url: 'https://signed.invalid/', mode: 'agent', owner: { pane: '%1' }, controller: 'agent', width: 640, height: 400, touch: false }
const browsers = [
  { id: 'test', label: 'Test browser', running: true, available: true, reason: '' },
  { id: 'signed', label: 'Signed-in browser', running: true, available: true, reason: '' },
]

async function runScenario({ browser, buildDir, indexHtml }, { which = 'test', initialState, test }) {
  const origin = 'http://127.0.0.1:19999'
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, serviceWorkers: 'block' })
  context.setDefaultTimeout(15_000)
  const errors = []
  let state = { ...initialState }
  let polls = { agents: 0, signed: 0 }
  try {
    await context.addInitScript(which => {
      localStorage.setItem('tether-browser-which', which)
      // Speed up AgentBrowser's 4000 ms poll timer to 120 ms so multiple poll cycles finish fast without flakiness.
      const realSetTimeout = window.setTimeout.bind(window)
      window.setTimeout = (fn, delay, ...args) => realSetTimeout(fn, delay === 4000 ? 120 : delay, ...args)
      window.WebSocket = undefined
      window.EventSource = class extends EventTarget { close() {} }
    }, which)
    await context.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort()
      if (!url.pathname.startsWith(prefix)) {
        if (url.pathname === '/chat/') return route.fulfill({ status: 200, contentType: 'text/html', body: indexHtml })
        const asset = path.resolve(buildDir, '.' + url.pathname.slice('/chat'.length))
        if (url.pathname.startsWith('/chat/') && asset.startsWith(buildDir + path.sep)) {
          const content = await readFile(asset).catch(() => null)
          if (content) return route.fulfill({ status: 200, contentType: mime[path.extname(asset)] ?? 'application/octet-stream', body: content })
        }
        return route.fulfill({ status: 404, body: '' })
      }
      const endpoint = url.pathname.slice(prefix.length)
      const isSigned = url.searchParams.get('browser') === 'signed'
      if (endpoint === 'browser/agents') {
        polls.agents += 1
        if (state.failAgents) return route.fulfill({ status: 503, json: { error: 'restarting' } })
        return route.fulfill({ json: { enabled: true, available: true, reason: '', agents: state.agents, asks: [] } })
      }
      if (endpoint === 'browser/signed/access') {
        polls.signed += 1
        if (state.failSigned) return route.fulfill({ status: 503, json: { error: 'restarting' } })
        return route.fulfill({ json: { browser: 'signed', requests: [], grants: state.grants, ended: [], auto: true } })
      }
      if (endpoint === 'browser/tabs') {
        return route.fulfill({ json: { tabs: isSigned ? [signedTab] : [testTab], presets: [device], browsers, ...(isSigned ? { browser: 'signed' } : {}) } })
      }
      if (endpoint === 'browser/bookmarks') return route.fulfill({ json: { bookmarks: [] } })
      if (endpoint === 'browser/show') return route.fulfill({ json: { ok: true } })
      if (endpoint === 'host') return route.fulfill({ json: { name: 'Fixture host' } })
      if (endpoint === 'sessions') return route.fulfill({ json: { sessions: [{ id: '%1', agent: 'claude', name: 'Fixture', state: 'idle' }] } })
      return route.fulfill({ json: {} })
    })
    const page = await context.newPage()
    page.on('pageerror', error => errors.push(error.message))
    // Open BrowserPopout and announce pane %1 on BroadcastChannel('tether-browser-window') so BrowserPanel gets pane.id = '%1'.
    await page.goto(`${origin}/chat/?browser=window`)
    const panel = page.locator('.browser-panel')
    await panel.waitFor()
    await page.evaluate(() => {
      const ch = new BroadcastChannel('tether-browser-window')
      ch.postMessage({ type: 'target', id: 'fixture-main', pane: '%1', label: 'Fixture', focusedAt: Date.now() })
      ch.close()
    })
    const waitPolls = async (kind, count = 2) => {
      const target = polls[kind] + count
      const deadline = Date.now() + 5000
      while (polls[kind] < target) {
        if (Date.now() > deadline) throw new Error(`Timed out waiting for ${kind} polls`)
        await page.waitForTimeout(40)
      }
    }
    await test({ page, panel, setState: next => { state = { ...state, ...next } }, waitPolls })
    assert.deepEqual(errors, [])
  } finally {
    await context.close()
  }
}

async function main() {
  const buildDir = mkdtempSync(path.join(os.tmpdir(), 'tether-ui-follow-'))
  let browser
  try {
    execFileSync('pnpm', ['exec', 'vite', 'build', '--outDir', buildDir], { cwd: uiDir, stdio: 'pipe' })
    const indexHtml = await readFile(path.join(buildDir, 'index.html'))
    browser = await getBrowser({ local: process.env.TETHER_CDP_URL === '' })
    const env = { browser, buildDir, indexHtml }

    // Failure A: agent uses Test; user switches manually to Signed in; browser/agents poll fails once then recovers.
    // Panel MUST keep the user's manual Signed-in choice and NEVER jump back to Test.
    await runScenario(env, {
      which: 'signed',
      initialState: { agents: [{ pane: '%1', tabs: ['test-1'], since: 1 }], grants: [], failAgents: false, failSigned: false },
      async test({ panel, setState, waitPolls }) {
        // Initial follow moves panel to Test.
        await panel.getByRole('button', { name: 'Browser: Test', exact: true }).waitFor()
        // User manually switches to Signed in.
        await panel.getByRole('button', { name: 'Browser: Test', exact: true }).click()
        await panel.getByRole('menuitemradio', { name: /^Signed in browser/ }).click()
        await panel.getByRole('button', { name: 'Browser: Signed in', exact: true }).waitFor()
        await panel.locator('.browser-agent-other').getByText('This agent uses the Test browser.').waitFor()
        // One browser/agents poll fails -> then recovers.
        setState({ failAgents: true })
        await waitPolls('agents', 2)
        setState({ failAgents: false })
        await waitPolls('agents', 3)
        // Must STILL be on Signed in with the mismatch banner intact!
        await panel.getByRole('button', { name: 'Browser: Signed in', exact: true }).waitFor()
        await panel.locator('.browser-agent-other').getByText('This agent uses the Test browser.').waitFor()
      },
    })
    console.log('Failure A (failed browser/agents poll keeps manual switch): OK')

    // Failure B: pane holds a live grant AND Test tabs; browser/signed/access poll fails once then recovers.
    // Panel MUST stay on Signed in and NEVER flip to Test and back.
    await runScenario(env, {
      which: 'test',
      initialState: {
        agents: [{ pane: '%1', tabs: ['test-1'], since: 1 }],
        grants: [{ id: 'g1', pane: '%1', agent: 'agy', reason: 'Scrut', tab: 'signed-1', expires: Date.now() / 1000 + 600, browser: 'server', mcp: true }],
        failAgents: false,
        failSigned: false,
      },
      async test({ page, panel, setState, waitPolls }) {
        await panel.getByRole('button', { name: 'Browser: Signed in', exact: true }).waitFor()
        // Track any unexpected switch to Test via localStorage writes.
        await page.evaluate(() => {
          window.__whichChanges = []
          const orig = Storage.prototype.setItem
          Storage.prototype.setItem = function (k, v) {
            if (k === 'tether-browser-which') window.__whichChanges.push(v)
            return orig.call(this, k, v)
          }
        })
        setState({ failSigned: true })
        await waitPolls('signed', 2)
        setState({ failSigned: false })
        await waitPolls('signed', 3)
        await panel.getByRole('button', { name: 'Browser: Signed in', exact: true }).waitFor()
        const changes = await page.evaluate(() => window.__whichChanges)
        assert.deepEqual(changes, [], `Panel must not bounce on failed signed poll (saw ${JSON.stringify(changes)})`)
      },
    })
    console.log('Failure B (failed browser/signed/access poll never bounces panel): OK')

    // Review b3: grant with mcp: false must NOT make panel claim "This agent uses the Signed-in browser".
    await runScenario(env, {
      which: 'test',
      initialState: {
        agents: [],
        grants: [{ id: 'g-nomcp', pane: '%1', agent: 'agy', reason: 'Script', tab: 'signed-1', expires: Date.now() / 1000 + 600, browser: 'server', mcp: false }],
        failAgents: false,
        failSigned: false,
      },
      async test({ panel, waitPolls }) {
        await waitPolls('signed', 2)
        await panel.getByRole('button', { name: 'Browser: Test', exact: true }).waitFor()
        assert.equal(await panel.locator('.browser-agent-other').count(), 0)
      },
    })
    console.log('b3 (grant with mcp:false does not misreport MCP on Signed in): OK')

    // End return: panel starts on Test -> follows live grant to Signed in -> grant ends (no Test tab open yet) -> returns to Test.
    await runScenario(env, {
      which: 'test',
      initialState: {
        agents: [],
        grants: [{ id: 'g-end', pane: '%1', agent: 'claude', reason: 'Scrut', tab: 'signed-1', expires: Date.now() / 1000 + 600, browser: 'server', mcp: true }],
        failAgents: false,
        failSigned: false,
      },
      async test({ panel, setState, waitPolls }) {
        await panel.getByRole('button', { name: 'Browser: Signed in', exact: true }).waitFor()
        setState({ grants: [] })
        await waitPolls('signed', 2)
        await panel.getByRole('button', { name: 'Browser: Test', exact: true }).waitFor()
      },
    })
    console.log('End return (panel returns from Signed in to Test immediately when grant ends): OK')

    // User already on Signed in before grant: ending the grant must NOT kick them out of Signed in.
    await runScenario(env, {
      which: 'signed',
      initialState: {
        agents: [],
        grants: [{ id: 'g-stay', pane: '%1', agent: 'claude', reason: 'Scrut', tab: 'signed-1', expires: Date.now() / 1000 + 600, browser: 'server', mcp: true }],
        failAgents: false,
        failSigned: false,
      },
      async test({ panel, setState, waitPolls }) {
        await panel.getByRole('button', { name: 'Browser: Signed in', exact: true }).waitFor()
        setState({ grants: [] })
        await waitPolls('signed', 3)
        await panel.getByRole('button', { name: 'Browser: Signed in', exact: true }).waitFor()
      },
    })
    console.log('User already on Signed in stays on Signed in after grant ends: OK')
  } finally {
    if (browser) await browser.close().catch(() => {})
    rmSync(buildDir, { recursive: true, force: true })
  }
}

main().catch(error => { console.error(error); process.exit(1) })
