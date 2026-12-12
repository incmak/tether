// Shared browser discovery for fixture-only UI tests.
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { execFileSync } = require('node:child_process')
const { chromium } = require('playwright-core')

const guardedContexts = new WeakSet()
const allowedContexts = new WeakSet()
const crashes = []
let crashExitListener = false

function cpuThrottleRate(env = process.env) {
  const rate = Number(env.UI_TEST_CPU_THROTTLE)
  return Number.isFinite(rate) && rate > 1 ? rate : 0
}

async function applyCpuThrottle(page, rate) {
  if (!rate) return
  try { await pageCdp(page).send('Emulation.setCPUThrottlingRate', { rate }) } catch { /* Page closed or unsupported target. */ }
}

function guardCrashScreen(context) {
  if (guardedContexts.has(context)) return
  guardedContexts.add(context)
  const rate = cpuThrottleRate()
  if (rate) {
    const newPage = context.newPage.bind(context)
    context.newPage = async (...args) => {
      const page = await newPage(...args)
      await applyCpuThrottle(page, rate)
      return page
    }
    context.on('page', page => { void applyCpuThrottle(page, rate) })
    for (const page of context.pages()) void applyCpuThrottle(page, rate)
  }
  context.on('console', message => {
    if (allowedContexts.has(context) || message.type() !== 'error') return
    const text = message.text()
    const prefix = 'Tether stopped:'
    if (!text.startsWith(prefix)) return

    const [error, ...stack] = text.slice(prefix.length).trimStart().split(/\r?\n/, 21)
    const page = message.page()
    const firstLine = `CrashScreen: ${error}`
    const reason = [firstLine, `Page: ${page?.url() ?? '(unavailable)'}`, ...stack].join('\n')
    fs.writeSync(2, `UI test failure: ${reason}\n`)
    crashes.push(reason)
    // A waiting Playwright call gets this reason. Leave other pages and contexts open.
    page?.close({ reason }).catch(() => {})
  })
  if (!crashExitListener) {
    crashExitListener = true
    process.once('exit', () => {
      if (!crashes.length) return
      for (const reason of crashes) console.error(`UI test exit: ${reason.split('\n', 1)[0]}`)
      process.exitCode = 1
    })
  }
}

function allowCrashScreen(target) {
  allowedContexts.add(typeof target.context === 'function' ? target.context() : target)
}

function guardBrowser(browser) {
  for (const context of browser.contexts()) guardCrashScreen(context)
  const newContext = browser.newContext.bind(browser)
  // Playwright's browser.newPage() also calls this.newContext().
  browser.newContext = async (...args) => {
    const context = await newContext(...args)
    guardCrashScreen(context)
    return context
  }
  return browser
}

function sharedEndpoint(env = process.env) {
  if (env.TETHER_CDP_URL) return { url: env.TETHER_CDP_URL, source: 'TETHER_CDP_URL' }
  // server/paths.py CONFIG and server/browser_cdp.py Proxy.url are authoritative.
  const home = env.MOBILE_TMUX_HOME || os.homedir()
  const configPath = path.join(env.MOBILE_TMUX_CONFIG || path.join(home, '.config/mobile-tmux'), 'agent-browser.json')
  let config
  try { config = JSON.parse(fs.readFileSync(configPath, 'utf8')) } catch (error) {
    if (error.code === 'ENOENT') return null
    throw new Error('Cannot read Tether browser config. Repair agent-browser.json or set TETHER_CDP_URL.')
  }
  if (!config || typeof config.enabled !== 'boolean' || !Number.isInteger(config.port) || config.port < 1 || config.port > 65535 || !/^[A-Za-z0-9_-]{43}$/.test(config.token)) {
    throw new Error('Invalid Tether browser config. Repair agent-browser.json or set TETHER_CDP_URL.')
  }
  if (!config.enabled) throw new Error('Tether agent browser is disabled. Enable it in Tether before running UI tests.')
  return { url: `ws://127.0.0.1:${config.port}/cdp/${config.token}`, source: 'Tether browser config' }
}

// local: true is for tests that measure this host's real network (timing, bytes, compression). The shared browser
// runs in a container without access to this host's loopback, so those tests use local headless Chromium.
async function getBrowser({ local = false } = {}) {
  const shared = local ? null : sharedEndpoint()
  if (shared) {
    console.log(`Browser: shared Chromium via ${shared.source}`)
    let browser
    try { browser = await chromium.connectOverCDP(shared.url, { timeout: 15000 }) } catch {
      // Do not log the endpoint: its path contains a bearer token.
      throw new Error('Cannot connect to the shared Tether browser. Start Tether with its agent browser enabled, or fix TETHER_CDP_URL.')
    }
    return guardBrowser(browser)
  }
  const choices = [{ label: 'Playwright Chromium', options: {} }, { label: 'system Chrome', options: { channel: 'chrome' } }]
  if (process.env.MOBILE_TMUX_CHROME) choices.unshift({ label: 'MOBILE_TMUX_CHROME', options: { executablePath: process.env.MOBILE_TMUX_CHROME } })
  for (const name of ['chromium', 'chromium-browser', 'google-chrome', 'google-chrome-stable', 'chrome']) {
    try {
      const executablePath = execFileSync(process.platform === 'win32' ? 'where' : 'which', [name], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], timeout: 2000 }).trim().split(/\r?\n/)[0]
      choices.push({ label: name, options: { executablePath } })
    } catch { /* Try the next installed browser. */ }
  }
  for (const choice of choices) {
    let browser
    try {
      browser = guardBrowser(await chromium.launch({ headless: true, timeout: 15000, ...choice.options }))
      await browser.newContext({ serviceWorkers: 'block' })
      console.log(`Browser: local headless ${choice.label}`)
      return browser
    } catch {
      if (browser) await browser.close().catch(() => {})
    }
  }
  throw new Error('No usable Chromium. In ui/, run pnpm install --frozen-lockfile, then pnpm exec playwright-core install --with-deps chromium. Or start Tether with its agent browser enabled.')
}

// Finish cold Vite transforms before a fixture starts timing browser actions.
async function warmViteFixture(origin, files) {
  await Promise.all(files.map(async file => {
    const response = await fetch(new URL(file, origin))
    if (!response.ok) throw new Error(`Could not warm ${file}: ${response.status}`)
    await response.arrayBuffer()
  }))
}

// The shared browser runs in a container and cannot reach this host's loopback (by design, B89).
// Fetch a request to the test's local server from this process instead, so tests work in every browser.
// Redirects cannot work: the browser does not route the request that follows a fulfilled 3xx, and a followed one
// would serve the final body at the first URL, so relative links break. Fail clearly instead.
function pageClosed(route) {
  try { return route.request().frame().page().isClosed() } catch { return false }  // a service worker request has no page
}

// Each fetch closes its socket. Playwright shares one keep-alive agent across all contexts, and Node's http server
// closes idle sockets after keepAliveTimeout (5 s). A fetch sent on a socket as the server closes it got ECONNRESET
// with the page still open (B285). The headers are route.fetch's default, plus Connection: close.
async function serveLocal(route) {
  let response
  try {
    response = await route.fetch({ headers: { ...route.request().headers(), connection: 'close' } })
  } catch (error) {
    // Teardown closes the page, then the test's server resets open sockets. A fetch still in flight (often a
    // prefetch) then fails after the test is over: that is teardown, not a failure. An open page still fails.
    // context.close() disposes the request context before it closes the pages, so a fetch cancelled in that gap
    // fails with one of these messages while page.isClosed() is still false (B705).
    const fetchClosed = /^route\.fetch: (?:Request context disposed\.|Target page, context or browser has been closed)(?:\n|$)/.test(error?.message)
    if (fetchClosed || pageClosed(route)) return route.abort().catch(() => {})
    throw error
  }
  if (response.url() !== route.request().url()) throw new Error(`serveLocal: ${route.request().url()} redirects to ${response.url()}; serve the final URL directly`)
  return route.fulfill({ response })
}

// Screenshot folder. SHOTS wins exactly as given. Otherwise a scratch folder, never a dated .release-work folder.
function shotsDir(name, ...sub) {
  if (process.env.SHOTS) return path.resolve(process.env.SHOTS)
  return path.join(os.tmpdir(), 'tether-ui-shots', name, ...sub)
}

// Playwright 1.56 opens a browser-wide CDP session before it attaches to a page.
// Tether permits commands on the already attached page and denies browser-wide sessions.
function pageCdp(page) {
  return page._connection.toImpl(page).delegate._mainFrameSession._client
}

// Click a control whose click handler closes its own page, such as the pop-out's window.close().
// Chromium can close the page before it acknowledges the mouse event: then the click rejects although it ran (B725).
// Accept only that rejection, after the click action ran. The caller still waits for the page's close event and checks the effect.
async function clickClosingPage(locator, options) {
  try {
    await locator.click(options)
  } catch (error) {
    const message = String(error?.message)
    if (!message.startsWith('locator.click: Target page, context or browser has been closed') ||
        !message.includes('performing click action')) throw error
  }
}

// Closing an overlay (Escape, Close, a tap outside) steps back off its history entry (ui/src/backNav.ts). The step is
// async, and a same-document step that lands while page.goto waits for its response aborts that navigation with
// net::ERR_ABORTED (B730). Before a goto or reload, wait until the current entry is not an overlay's entry.
async function overlaysClosed(page) {
  await page.waitForFunction(() => !(history.state?.layer > 0))
}

// Mirror the stored copy returned by the prefs API. Create one store for each page or case.
function prefsStore({ prefs = {}, version = 1, zone = 'UTC' } = {}) {
  const get = () => ({ prefs, version, zone: prefs.timeZone ?? zone })
  const post = ({ changes }) => {
    prefs = { ...prefs, ...changes }
    version += 1
    return get()
  }
  return { get, post }
}

// Read the database until the expected commit is visible in a consistent snapshot.
const prefsSettled = (page, expected = {}) => page.evaluate(async expected => {
  const read = () => new Promise((resolve, reject) => {
    const open = indexedDB.open('tether-prefs')
    open.onupgradeneeded = () => open.transaction.abort()
    open.onerror = () => open.error?.name === 'AbortError' ? resolve(null) : reject(open.error)
    open.onsuccess = () => {
      const db = open.result
      const names = ['prefs', 'pending', 'meta']
      const tx = db.transaction(names)
      const result = names.map(name => {
        const store = tx.objectStore(name)
        return [name, store.getAllKeys(), store.getAll()]
      })
      tx.oncomplete = () => {
        db.close()
        resolve(Object.fromEntries(result.map(([name, keys, rows]) =>
          [name, Object.fromEntries(keys.result.map((key, i) => [key, name === 'prefs' ? rows.result[i].value : rows.result[i]]))])))
      }
      tx.onabort = () => { db.close(); reject(tx.error) }
    }
  })
  let last
  for (let i = 0; i < 500; i++) {
    last = await read()
    const records = Object.keys(localStorage).filter(key => key.startsWith('tmux-chat.prefs.queue.'))
    if (last?.meta.migrated && Object.entries(expected.prefs ?? {}).every(([key, value]) =>
      JSON.stringify(last.prefs[key]) === JSON.stringify(value)) &&
      Object.entries(expected.pending ?? {}).every(([key, state]) => (last.pending[key]?.state ?? null) === state) &&
      Object.entries(expected.seenAtLeast ?? {}).every(([pane, minimum]) => (last.prefs.seen?.[pane] ?? 0) >= minimum) &&
      (!expected.emptyRecords || !records.length) &&
      (Object.keys(expected).length || records.every(key => JSON.parse(localStorage.getItem(key))?.closed))) return last
  }
  throw Error(`Preferences did not settle after 500 IndexedDB reads. Expected ${JSON.stringify(expected)}. Last keys: ${Object.keys(last?.prefs ?? {})}.`)
}, expected)

// Empty server responses for tests that load these surfaces or run their background polls.
const emptyApiFixtures = {
  'autonomy/review': { due: false, reason: null, total: 0, new: 0, disputed: 0, last_review: 0, snoozed_until: 0, groups: [], skipped: [], check: { state: 'idle' } },
  'friday-notes': { topics: [] },
  'friday-think': { open: null, chats: [] },
  optimizations: { master: true, groups: [], measured_connectors: null, launches_7d: { claude: 0, codex: 0 }, scanned_at: null, scan_error: null },
  reminders: { reminders: [], deleted: [], now: 0, now_local: { zone: 'UTC', offset: 0 } },
  'saved-layouts': { layouts: [] },
  undo: { entries: [], next_undo: null, next_redo: null, next_undo_label: null, next_redo_label: null },
  'urgent-calls': { available: false, ready: false, settings: { mode: 'off', day_start: '09:00', day_end: '21:00' }, pin: { set: false } },
  watches: { watches: [] },
}

module.exports = { getBrowser, guardCrashScreen, allowCrashScreen, sharedEndpoint, warmViteFixture, serveLocal, shotsDir, prefsStore, prefsSettled, emptyApiFixtures, pageCdp, clickClosingPage, overlaysClosed }
