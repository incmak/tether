// Shared browser discovery for fixture-only UI tests.
const { Buffer } = require('node:buffer')
const crypto = require('node:crypto')
const fs = require('node:fs')
const http = require('node:http')
const https = require('node:https')
const os = require('node:os')
const path = require('node:path')
const { URL } = require('node:url')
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

function configEndpoint(env = process.env) {
  // server/paths.py CONFIG and server/browser_cdp.py Proxy.url are authoritative.
  const home = env.MOBILE_TMUX_HOME || os.homedir()
  const configPath = path.join(env.MOBILE_TMUX_CONFIG || path.join(home, '.config/mobile-tmux'), 'agent-browser.json')
  let config
  try { config = JSON.parse(fs.readFileSync(configPath, 'utf8')) } catch (error) {
    if (error.code === 'ENOENT') return null
    throw new Error('Cannot read Tether browser config. Repair agent-browser.json or set TETHER_CDP_URL.')
  }
  const valid = port => Number.isInteger(port) && port >= 1 && port <= 65535
  if (!config || typeof config.enabled !== 'boolean' || !valid(config.port) || !/^[A-Za-z0-9_-]{43}$/.test(config.token)
      || (config.live_port !== undefined && !valid(config.live_port))) {
    throw new Error('Invalid Tether browser config. Repair agent-browser.json or set TETHER_CDP_URL.')
  }
  if (!config.enabled) throw new Error('Tether agent browser is disabled. Enable it in Tether before running UI tests.')
  // live_port is where Tether listens this run; port is the home port it binds first after each restart (B1392).
  return { url: `ws://127.0.0.1:${config.live_port ?? config.port}/cdp/${config.token}`, source: 'Tether browser config' }
}

function sharedEndpoint(env = process.env) {
  if (env.TETHER_CDP_URL) return { url: env.TETHER_CDP_URL, source: 'TETHER_CDP_URL' }
  return configEndpoint(env)
}

// A tab keeps the TETHER_CDP_URL it started with. When Tether moved its proxy to another port, use the port in its
// config, but only for the same token on 127.0.0.1 (B1392).
function movedEndpoint(url, env = process.env) {
  let current, fresh
  try { current = new URL(url) } catch { return null }
  try { fresh = configEndpoint(env) } catch { return null }
  if (!fresh || current.protocol !== 'ws:' || current.hostname !== '127.0.0.1') return null
  const next = new URL(fresh.url)
  return next.pathname === current.pathname && next.port !== current.port ? { url: fresh.url, port: next.port } : null
}

// Sort a browser URL before anything connects to it (B1392):
// - Tether's form: any ws, wss, http or https URL on 127.0.0.1 or localhost whose path starts /cdp/<token>, with a
//   trailing slash or a deeper path. It goes through the proof first, then connects as ws(s)://127.0.0.1:port/cdp/<token>.
// - A signed grant (exactly ws://127.0.0.1:<port>/cdp-signed/<token>) or a browser you started (no token-shaped
//   part) connects as given.
// - Any other URL with a token-shaped part (43 or more token characters, also percent-encoded, in the path, query,
//   fragment or user info) refuses: Tether's server reads a token in other places too, and an unproven listener
//   would get it.
const TOKEN_RUN = /[A-Za-z0-9_-]{43,}/
// The signed grant URL exactly as server/signed_access.py url() writes it. The raw string is checked, not new URL():
// the parser rewrites 127.1, an empty ? or #, and dot segments, so a parsed match would pass a URL Tether never issued.
const SIGNED_FORM = /^ws:\/\/127\.0\.0\.1:([1-9][0-9]{0,4})\/cdp-signed\/[A-Za-z0-9_-]{43}$/
function cdpToken(url) {
  let parsed, segments, decoded
  try {
    parsed = new URL(url)
    segments = parsed.pathname.split('/').map(decodeURIComponent)
    // Every part the parser holds, decoded: new URL() decodes %XX in a ws/http host, so the raw string can miss a token.
    decoded = [parsed.username, parsed.password, parsed.hostname, parsed.search, parsed.hash].map(decodeURIComponent)
      .concat(segments, url)
  } catch { return { refuse: true } }
  const secure = parsed.protocol === 'wss:' || parsed.protocol === 'https:'
  if (['ws:', 'wss:', 'http:', 'https:'].includes(parsed.protocol) && ['127.0.0.1', 'localhost'].includes(parsed.hostname)
      && segments[1] === 'cdp' && /^[A-Za-z0-9_-]{43}$/.test(segments[2] ?? '')
      && !parsed.username && !parsed.password && !parsed.search && !parsed.hash) {
    const port = Number(parsed.port || (secure ? 443 : 80))
    const canonical = `${secure ? 'wss' : 'ws'}://127.0.0.1:${port}/cdp/${segments[2]}`  // localhost can resolve to ::1, another listener
    return { parsed: new URL(canonical), token: segments[2], port, secure, canonical }
  }
  // A signed grant URL has its own token and no proof route: it connects as given only in the exact form that Tether
  // issues. Any other form with a token refuses.
  const port = SIGNED_FORM.exec(url)?.[1]
  const signed = port !== undefined && Number(port) < 65536
  return signed || !decoded.some(part => TOKEN_RUN.test(part)) ? {} : { refuse: true }
}

// Before the token goes anywhere, the listener must answer a fresh nonce with HMAC-SHA256(token, "<nonce>:<port>")
// (server/browser_cdp.py proof, B1392). Another program on a freed port cannot; a relay on another port gets the
// wrong port. The proof request itself carries no token.
function proves(url) {
  const { parsed, token, port, secure } = cdpToken(url)
  const nonce = crypto.randomBytes(32).toString('hex')
  return new Promise(resolve => {
    const request = (secure ? https : http).get({ hostname: parsed.hostname, port, path: `/proof?nonce=${nonce}`, timeout: 3000, agent: false }, response => {
      let body = ''
      response.setEncoding('utf8')
      response.on('data', chunk => { body += chunk; if (body.length > 4096) request.destroy() })
      response.on('end', () => {
        try {
          const proof = Buffer.from(String(JSON.parse(body).proof))
          const expected = Buffer.from(crypto.createHmac('sha256', token).update(`${nonce}:${port}`).digest('hex'))
          resolve(response.statusCode === 200 && proof.length === expected.length && crypto.timingSafeEqual(proof, expected))
        } catch { resolve(false) }
      })
      response.on('close', () => resolve(false))
    })
    request.on('timeout', () => request.destroy())
    request.on('error', () => resolve(false))
  })
}

// The URL to connect to: the tab's URL when its listener proves itself, else the config port's URL when that one
// does (Tether moved its proxy). Neither: fail without sending the token.
// Known gap (B1420): Playwright opens its own WebSocket after the proof. A program that takes the port in that moment
// can still get the token. This is narrower than a client that sends the token with no proof.
async function trustedEndpoint(shared, env = process.env) {
  const tether = cdpToken(shared.url)
  if (tether.refuse) {
    throw new Error(`${shared.source} has a token in a form that Tether does not use, so the token was not sent. Use the URL from Tether: ws://127.0.0.1:<port>/cdp/<token>.`)
  }
  if (!tether.token) return shared.url
  if (await proves(tether.canonical)) return tether.canonical
  const moved = shared.source === 'TETHER_CDP_URL' && movedEndpoint(tether.canonical, env)
  if (moved && await proves(moved.url)) {
    // Do not log the endpoint: its path contains a bearer token.
    console.log(`Browser: TETHER_CDP_URL is stale; Tether moved the shared browser to port ${moved.port}`)
    return moved.url
  }
  throw new Error(`The shared browser at port ${tether.port} did not prove that it is Tether's, so the token was not sent. Start Tether with its agent browser enabled, or fix TETHER_CDP_URL.`)
}

// local: true is for tests that measure this host's real network (timing, bytes, compression). The shared browser
// runs in a container without access to this host's loopback, so those tests use local headless Chromium.
async function getBrowser({ local = false } = {}) {
  const shared = local ? null : sharedEndpoint()
  if (shared) {
    console.log(`Browser: shared Chromium via ${shared.source}`)
    const url = await trustedEndpoint(shared)
    let browser
    try { browser = await chromium.connectOverCDP(url, { timeout: 15000 }) } catch {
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

module.exports = { getBrowser, guardCrashScreen, allowCrashScreen, sharedEndpoint, movedEndpoint, trustedEndpoint, warmViteFixture, serveLocal, shotsDir, prefsStore, prefsSettled, emptyApiFixtures, pageCdp, clickClosingPage, overlaysClosed }
