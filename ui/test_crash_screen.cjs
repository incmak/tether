// A failed lazy chunk or a render error must never leave a blank page (src/staleChunk.ts, src/CrashScreen.tsx).
// Real browser against a build: DIST (default dist). Run: node test_crash_screen.cjs
const { strict: assert } = require('node:assert')
const { spawnSync } = require('node:child_process')
const fs = require('node:fs')
const path = require('node:path')
const { getBrowser, allowCrashScreen, emptyApiFixtures, prefsStore } = require('./browser_test_helper.cjs')
const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const ORIGIN = 'http://tether.test'
const fixtures = {
  'autonomy/review': emptyApiFixtures['autonomy/review'],
  reminders: emptyApiFixtures.reminders,
  undo: emptyApiFixtures.undo,
  sessions: { sessions: [{
    id: '%1', tmux_session: '$1', label: 'Crash test', pane_icon: 'squirrel', agent: 'claude',
    dir: '/srv/project', state: 'Approval', writable: true, thread: 'fixture-thread', approval: null,
  }], default_thread: 'fixture-thread' },
  chat: { messages: Array.from({ length: 60 }, (_, i) => ({ id: `message-${i}`, role: i % 2 ? 'assistant' : 'user', text: `History item ${i + 1}. A fixture conversation with enough text to scroll.\n\nReview the interface and record the result.`, time: '2026-11-11T08:00:00Z' })), busy: false, thread: 'fixture-thread', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null },
  footer: { observed: true, model: 'Claude', mode: 'default', suggestion: 'Review the next step', heads_up: { text: 'Heads up · Overlay review', state: 'explained', detail: Array.from({ length: 18 }, (_, i) => `- Check ${i + 1}: Review the overlay text and each available option before the next step. Keep this card readable while its long details scroll beneath the pinned chip row.`), options: [{ key: '1', label: 'Understood' }, { key: '0', label: 'Dismiss' }] }, notices: [] },
  subagents: { main: { model: null, context: null, title: null }, agents: [] },
  'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, 'codex-runs': { pane: '%1', running: 0, runs: [] },
  'browser/agents': { enabled: false, available: false, reason: 'Fixture browser off', agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] }, usage: { claude: null, codex: null },
}
// Home reads the work board; an empty board, as a new install has.
fixtures['work/board'] = { revision: 1, projects: [], items: [], stages: [] }
const types = { '.js': 'text/javascript', '.css': 'text/css', '.html': 'text/html', '.svg': 'image/svg+xml', '.json': 'application/json', '.png': 'image/png', '.webmanifest': 'application/manifest+json' }

// fail(url, count): true when this request should get a 404, to stand in for a chunk a deploy removed.
async function open(browser, viewport, theme, fail) {
  const context = await browser.newContext({ viewport, colorScheme: theme, serviceWorkers: 'block' })
  const chunks = [], errors = []
  let navigations = 0
  // Needs you on desktop and the chat header on phone display the pane icon.
  await context.addInitScript(() => { if (!localStorage.getItem('tmux-chat.prefs.v1')) localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ sideMode: 'sessions' })) })
  const prefs = prefsStore()
  await context.route(`${ORIGIN}/**`, route => {
    const url = new URL(route.request().url())
    if (url.pathname.startsWith('/mobile/api/')) {
      const name = url.pathname.slice('/mobile/api/'.length)
      if (name === 'prefs') return route.fulfill({ json: route.request().method() === 'GET' ? prefs.get() : prefs.post(route.request().postDataJSON()) })
      return name === 'stream' ? route.fulfill({ status: 204 }) : route.fulfill({ json: fixtures[name] ?? {} })
    }
    if (!url.pathname.startsWith('/chat/')) return route.fulfill({ status: 404 })
    const file = path.join(DIST, url.pathname.slice('/chat/'.length))
    const isFile = fs.existsSync(file) && fs.statSync(file).isFile()
    if (url.pathname.startsWith('/chat/assets/') && url.pathname.endsWith('.js')) {
      chunks.push(url.pathname)
      if (fail(url.pathname)) return route.fulfill({ status: 404, body: '' })
    }
    if (!isFile) navigations++
    const served = isFile ? file : path.join(DIST, 'index.html')
    return route.fulfill({ status: 200, contentType: types[path.extname(served)] ?? 'application/octet-stream', body: fs.readFileSync(served) })
  })
  const page = await context.newPage()
  page.on('pageerror', error => errors.push(error.message))
  return { context, page, chunks, errors, navigations: () => navigations }
}

const SHOTS = process.env.SHOTS
const stopped = page => page.getByRole('alert').filter({ hasText: 'Tether stopped' })
const missingChunk = chunk => /\/dynamic-[^/]+\.js$/.test(chunk)
const crashWaitTimeout = 60000

async function holdRequest(context, url, skipFirst = false) {
  let release, intercepted
  const gate = new Promise(resolve => { release = resolve })
  const held = new Promise(resolve => { intercepted = resolve })
  await context.route(url, async route => {
    if (skipFirst) {
      skipFirst = false
    } else {
      intercepted()
      await gate
    }
    await route.fallback()
  }, { times: skipFirst ? 2 : 1 })
  return { held, release }
}

const oldDocumentPrefix = 'Old document before reload: '

async function observeBeforeReload(context, selector) {
  await context.addInitScript(({ selector, prefix }) => {
    const NativeMessageChannel = MessageChannel
    let queued = 0
    let onDrain
    // React's scheduler posts a continuation when work spills into another task.
    window.MessageChannel = class extends NativeMessageChannel {
      constructor() {
        super()
        const post = this.port2.postMessage.bind(this.port2)
        this.port2.postMessage = (...args) => {
          post(...args)
          queued++
        }
        this.port1.addEventListener('message', () => {
          if (--queued === 0) onDrain?.()
        })
      }
    }
    // React 19 can also hold a commit: a Suspense retry commits up to 300 ms after the last fallback (a timer in
    // timeoutHandle), and a suspended commit waits in cancelPendingCommit. Read the root fiber, as React DevTools does.
    const fields = ['callbackNode', 'timeoutHandle', 'cancelPendingCommit']
    const reactRoot = () => {
      const container = document.getElementById('root')
      const key = container && Object.keys(container).find(name => name.startsWith('__reactContainer$'))
      const root = key && container[key]?.stateNode
      return root && fields.every(name => name in root) ? root : null
    }
    window.addEventListener('vite:preloadError', () => {
      const root = reactRoot()
      // Let React's retry run in the old document before the reload response replaces it.
      requestAnimationFrame(() => {
        const task = new NativeMessageChannel()
        const next = () => task.port2.postMessage(null)
        task.port1.onmessage = () => {
          if (queued) {
            onDrain = next
            return
          }
          onDrain = undefined
          if (root && (root.callbackNode !== null || root.timeoutHandle !== -1 || root.cancelPendingCommit !== null)) {
            requestAnimationFrame(next)
            return
          }
          task.port1.close()
          task.port2.close()
          const visible = [...document.querySelectorAll(selector)].find(node => {
            const rect = node.getBoundingClientRect()
            return rect.width && rect.height && getComputedStyle(node).visibility === 'visible'
          })
          console.info(prefix + (root ? visible?.textContent?.trim() ?? '' : 'React root fields not found: ' + fields.join(', ')))
        }
        next()
      })
    }, { once: true })
  }, { selector, prefix: oldDocumentPrefix })
}

async function checkBeforeReload(page, miss, reload, expected) {
  const oldDocument = page.waitForEvent('console', {
    predicate: message => message.text().startsWith(oldDocumentPrefix), timeout: 20000,
  })
  miss.release()
  const [message] = await Promise.all([oldDocument, reload.held])
  const text = message.text().slice(oldDocumentPrefix.length)
  assert.equal(text, expected,
    `visible text in the held old document: ${JSON.stringify(text)} (react-dom ${require('react-dom/package.json').version})`)
}

async function unexpectedCrash() {
  const browser = await getBrowser()
  try {
    const { context, page } = await open(browser, { width: 1280, height: 900 }, 'light', missingChunk)
    // Start after the automatic retry, so Vite passes the failed import through to CrashScreen.
    await context.addInitScript(() => sessionStorage.setItem('tether.stale-chunk-reload', String(Date.now())))
    const start = performance.now()
    const wait = page.getByText('This text never appears').waitFor({ timeout: crashWaitTimeout }).then(
      () => ({ rejected: false, elapsed: performance.now() - start }),
      error => ({ rejected: true, elapsed: performance.now() - start, name: error.name, message: error.message }),
    )
    await page.goto(`${ORIGIN}/chat/`, { waitUntil: 'commit' })
    console.log('Crash wait:', JSON.stringify(await wait))
  } finally { await browser.close() }
}

function checkUnexpectedCrash() {
  const child = spawnSync(process.execPath, [__filename, '--unexpected-crash'], { encoding: 'utf8', timeout: 90000 })
  process.stdout.write(child.stdout || '')
  process.stderr.write(child.stderr || '')
  if (child.error) throw child.error
  const record = child.stdout.split('\n').find(line => line.startsWith('Crash wait: '))
  assert.ok(record, 'child must record the locator wait result')
  const wait = JSON.parse(record.slice('Crash wait: '.length))
  assert.equal(child.status, 1, 'a swallowed crash must still fail the child process')
  assert.equal(wait.rejected, true, 'the pending locator wait must reject')
  assert.notEqual(wait.name, 'TimeoutError')
  assert.match(wait.message.split('\n')[0], /CrashScreen: TypeError: Failed to fetch dynamically imported module: .*\/dynamic-[^/]+\.js/)
  assert.match(child.stderr, /^UI test failure: CrashScreen: TypeError:/m)
}

async function main() {
  const browser = await getBrowser()
  const results = []
  const check = async (name, fn) => {
    try { await fn(); results.push(`ok ${name}`) } catch (error) { results.push(`FAIL ${name}: ${error.message.split('\n')[0]}`); process.exitCode = 1 }
  }
  try {
    // The pane icon loads lucide's dynamic chunk, as in a real tab with @chat_icon.
    await check('a chunk missing once: one reload, then the app opens', async () => {
      let misses = 0
      const run = await open(browser, { width: 1280, height: 900 }, 'light', chunk => missingChunk(chunk) && misses++ === 0)
      try {
        const miss = await holdRequest(run.context, `${ORIGIN}/chat/assets/dynamic-*.js`)
        // The icon loads during the first document. Let that document through and hold the reload.
        const reload = await holdRequest(run.context, `${ORIGIN}/chat/`, true)
        const row = '.session-row .session-title-name'
        await observeBeforeReload(run.context, row)
        await run.page.goto(`${ORIGIN}/chat/`)
        await run.page.locator(row).filter({ hasText: 'Crash test' }).waitFor()
        // The first page shows the session name before its icon chunk fails, so the name alone cannot prove the reload
        // (B449). Wait for the chunk to load: only the reloaded page gets it, because the first request got a 404.
        try {
          await Promise.all([
            run.page.waitForResponse(response => missingChunk(new URL(response.url()).pathname) && response.ok(), { timeout: 20000 }),
            checkBeforeReload(run.page, miss, reload, 'Crash test').finally(() => reload.release()),
          ])
        } finally { miss.release(); reload.release() }
        await run.page.getByText('Crash test').first().waitFor({ timeout: 20000 })
        assert.equal(misses, 2, 'chunk asked for again after the reload')
        assert.equal(run.navigations(), 2, 'exactly one reload')
        assert.equal(await stopped(run.page).count(), 0)
      } finally { await run.context.close() }
    })
    await check('SourceEditor chunk missing once: one reload, then the editor opens', async () => {
      let requests = 0
      const run = await open(browser, { width: 1280, height: 900 }, 'light',
        chunk => /\/SourceEditor-[^/]+\.js$/.test(chunk) && requests++ === 0)
      try {
        const name = 'fixture.txt'
        const body = 'Text from the file fixture.'
        const file = { name, dir: false, kind: 'text', size: body.length, modified: 1 }
        await run.context.route(`${ORIGIN}/mobile/api/files/**`, route => {
          const url = new URL(route.request().url())
          const filePath = url.searchParams.get('path')
          switch (url.pathname.split('/').pop()) {
            case 'places': return route.fulfill({ json: { home: '~', pinned: [], sessions: [] } })
            case 'list': return route.fulfill({ json: { path: filePath, entries: [file], truncated: false, repo: null } })
            case 'stat': return route.fulfill({ json: { ...file, path: filePath } })
            case 'preview': return route.fulfill({ json: { path: filePath, kind: 'text', lines: [body], truncated: false } })
            case 'raw': return route.fulfill({ contentType: 'text/plain', body })
            default: return route.fulfill({ status: 404 })
          }
        })
        const editFile = async () => {
          await run.page.locator('.app-rail').getByRole('button', { name: 'Files', exact: true }).click()
          await run.page.locator('.fx-row').getByText(name, { exact: true }).dblclick()
          await run.page.locator('.text-viewer[open]').getByRole('button', { name: 'Edit', exact: true }).click({ noWaitAfter: true })
        }
        await observeBeforeReload(run.context, '.text-viewer[open] .loading-note')
        await run.page.goto(`${ORIGIN}/chat/`)
        const miss = await holdRequest(run.context, `${ORIGIN}/chat/assets/SourceEditor-*.js`)
        const reload = await holdRequest(run.context, `${ORIGIN}/chat/`)
        await Promise.all([
          // Not framenavigated: opening Files and the viewer calls history.pushState, which fires it too (backNav.ts).
          run.page.waitForEvent('load', { timeout: 20000 }),
          (async () => {
            try {
              await editFile()
              await run.page.getByText('Loading editor…', { exact: true }).waitFor()
              await checkBeforeReload(run.page, miss, reload, 'Loading editor…')
            } finally { miss.release(); reload.release() }
          })(),
        ])
        await editFile()
        const editor = run.page.getByRole('textbox', { name: `Edit ${name}` })
        await editor.waitFor()
        assert.equal(await editor.textContent(), body)
        assert.equal(requests, 2, 'source editor chunk asked for again after the reload')
        assert.equal(run.navigations(), 2, 'exactly one reload')
        assert.equal(await stopped(run.page).count(), 0)
      } finally { await run.context.close() }
    })
    for (const [label, viewport, theme] of [['desktop light', { width: 1280, height: 900 }, 'light'], ['phone 320 dark', { width: 320, height: 640 }, 'dark']]) {
      await check(`a chunk missing for good (${label}): Tether stopped with Reload and details, no reload loop`, async () => {
        const run = await open(browser, viewport, theme, missingChunk)
        allowCrashScreen(run.context)
        const logged = []
        run.page.on('console', message => { if (message.type() === 'error' && message.text().startsWith('Tether stopped:')) logged.push(message.text()) })
        try {
          await run.page.goto(`${ORIGIN}/chat/`)
          const alert = stopped(run.page)
          await alert.waitFor({ timeout: 20000 })
          assert.equal(run.navigations(), 2, 'one automatic reload only')
          assert.ok(await alert.getByRole('button', { name: 'Reload' }).isVisible())
          assert.ok(await alert.getByRole('button', { name: 'Copy details' }).isVisible())
          assert.match(await alert.locator('pre').textContent(), /dynamic-[^/]+\.js[\s\S]*Page: http:\/\/tether\.test\/chat\//)
          assert.equal(logged.length > 0, true, 'error logged to the console')
          const overflow = await run.page.evaluate(() => document.documentElement.scrollWidth - innerWidth)
          assert.ok(overflow <= 0, `no sideways scroll (${overflow}px)`)
          if (SHOTS) {
            await alert.locator('summary').click()
            await run.page.screenshot({ path: path.join(SHOTS, `crash-${label.replaceAll(' ', '-')}.png`), fullPage: true })
          }
          // Wait for the new document, so the old page's alert cannot pass for the reloaded one (B449).
          const reloaded = run.page.waitForEvent('framenavigated', { predicate: frame => frame === run.page.mainFrame(), timeout: 20000 })
          await alert.getByRole('button', { name: 'Reload' }).click()
          await reloaded
          await stopped(run.page).waitFor({ timeout: 20000 })
          assert.equal(run.navigations(), 3, 'Reload loads the page again')
        } finally { await run.context.close() }
      })
    }
  } finally { await browser.close() }
  await check('an unexpected crash fails the test at once with its error', checkUnexpectedCrash)
  console.log(results.join('\n'))
  console.log(`crash screen: ${process.exitCode ? 'FAIL' : 'PASS'}`)
}
const run = process.argv[2] === '--unexpected-crash' ? unexpectedCrash : main
run().catch(error => { console.error(error); process.exitCode = 1 })
