// Run from ui/: DIST=<fresh build> node test_terminal_keys_ui.cjs.
// The key row under the live terminal, in the built chat page with the real ttyd 1.7.4 page and no server.
// A press sends the key's bytes, keeps the focus in the terminal, and does not open the keyboard of a terminal without focus.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { getBrowser } = require('./browser_test_helper.cjs')

const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const ttyd = fs.readFileSync(path.join(__dirname, 'fixtures/ttyd-1.7.4/index.html'), 'utf8')
const origin = 'http://127.0.0.1:9876'
const pane = { id: '%12', tmux_session: '$1', label: 'Terminal test', dir: '/fixture', agent: 'claude',
  state: 'Idle', writable: true, thread: 'term-thread', approval: null }
const mime = { '.html': 'text/html', '.js': 'application/javascript', '.css': 'text/css', '.woff2': 'font/woff2' }
const replies = {
  footer: { observed: true, model: 'Opus', mode: 'default', notices: [] },
  host: { name: 'Test server', office: false },
  update: { current: '0.0.0', latest: '0.0.0', available: false },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'side-shells': { shells: [] }, 'codex-runs': { pane: pane.id, running: 0, runs: [] },
  'projects/backlog': { text: '' }, 'work/board': { projects: [], items: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] }, usage: { claude: null, codex: null },
}
const KEYS = [['Ctrl+C', '\x03'], ['Escape', '\x1b'], ['Tab', '\t'], ['Shift+Tab', '\x1b[Z'],
  ['Left', '\x1b[D'], ['Up', '\x1b[A'], ['Down', '\x1b[B'], ['Right', '\x1b[C'], ['Enter', '\r']]
const LIVE = '\x1b[<99;1;1M'

// ttyd's socket, inside the terminal frame only. window.say(text) prints; window.drop(code) loses the connection.
function fakeSocket() {
  if (location.pathname !== '/terminal/live/') return
  window.sent = ''
  window.WebSocket = class extends EventTarget {
    static OPEN = 1
    readyState = 0
    constructor() {
      super()
      window.say = text => this.dispatchEvent(new MessageEvent('message', { data: new TextEncoder().encode('0' + text).buffer }))
      window.drop = code => this.dispatchEvent(new CloseEvent('close', { code }))
      window.connect = () => { this.readyState = 1; this.dispatchEvent(new Event('open')) }
      if (!parent.slow) queueMicrotask(window.connect)
    }
    send(data) {
      const text = new TextDecoder().decode(data)
      if (text[0] === '0') window.sent += text.slice(1)
    }
    close() {}
  }
}

async function open(browser, width, touch) {
  const context = await browser.newContext({ viewport: { width, height: 740 }, hasTouch: touch, isMobile: touch, reducedMotion: 'reduce', serviceWorkers: 'block' })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  page.errors = []
  page.on('pageerror', error => page.errors.push(error.message))
  await page.addInitScript(fakeSocket)
  await page.addInitScript(() => {
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%12', voiceOff: true, uiUsage: false }))
  })
  await page.route('**/*', route => {
    const request = route.request(), url = new URL(request.url())
    if (url.origin !== origin) return route.abort('blockedbyclient')
    if (url.pathname === '/terminal/live/') return route.fulfill({ contentType: 'text/html', body: ttyd })
    if (url.pathname === '/terminal/live/token') return route.fulfill({ json: { token: '' } })
    if (url.pathname.startsWith('/mobile/api/')) {
      const endpoint = url.pathname.slice('/mobile/api/'.length)
      if (request.method() !== 'GET') return route.fulfill({ json: { accepted: true } })
      if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
      if (endpoint === 'sessions') return route.fulfill({ json: { sessions: [pane], default_thread: pane.thread } })
      if (endpoint === 'chat') return route.fulfill({ json: { ...pane, session: pane.id, messages: [], busy: false, earlier: 0, attention: null } })
      if (endpoint === 'prefs') return route.fulfill({ json: { prefs: { uiUsage: false }, version: 1 } })
      return route.fulfill({ json: replies[endpoint] ?? {} })
    }
    const file = path.join(dist, url.pathname === '/chat/' ? 'index.html' : url.pathname.slice('/chat/'.length))
    if (!url.pathname.startsWith('/chat/') || !file.startsWith(dist + path.sep) || !fs.existsSync(file)) return route.fulfill({ status: 404, body: '' })
    return route.fulfill({ body: fs.readFileSync(file), contentType: mime[path.extname(file)] })
  })
  await page.goto(`${origin}/chat/?session=%2512`)
  await page.locator('button.terminal-toggle').first().click()
  await ready(page)
  return page
}

const terminal = page => page.frames().find(frame => frame.url().includes('/terminal/live/'))
async function ready(page) {
  await page.waitForFunction(() => {
    const win = document.querySelector('iframe.live-terminal')?.contentWindow
    return win?.say && win.__tetherTouchScroll
  })
  await say(page, '\x1b[?1000h\x1b[?1006h\x1b]2;tether-pane 80x24\x07$ ')
}
const say = (page, text) => terminal(page).evaluate(text => window.say(text), text)
const sent = page => terminal(page).evaluate(() => { const text = window.sent; window.sent = ''; return text })
const focused = page => page.evaluate(() => {
  const frame = document.activeElement
  return frame?.matches('iframe.live-terminal') ? frame.contentDocument.activeElement?.className ?? '' : frame?.tagName
})
const key = (page, name) => page.getByRole('group', { name: 'Terminal keys' }).getByRole('button', { name, exact: true })
const live = page => page.getByRole('button', { name: 'Back to live' })

async function touchCases(page, width) {
  // The page is as wide as the screen, and each key is a 44 px target inside it.
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width)
  const tops = new Set()
  for (const [name] of KEYS) {
    const box = await key(page, name).boundingBox()
    assert.ok(box.width >= 44 && box.height >= 44 && box.x >= 0 && box.x + box.width <= width && box.y + box.height <= 740, `${width} ${name} ${JSON.stringify(box)}`)
    tops.add(Math.round(box.y))
  }
  assert.equal(tops.size, width === 320 ? 2 : 1, `${width}: rows of keys`)

  // With the focus in the terminal, each press sends its bytes and the focus stays.
  await terminal(page).locator('.xterm-screen').tap()
  assert.match(await focused(page), /xterm-helper-textarea/)
  await sent(page)
  for (const [name, bytes] of KEYS) {
    await key(page, name).tap()
    assert.match(await focused(page), /xterm-helper-textarea/, `${name} keeps the focus`)
    assert.equal(await sent(page), bytes, name)
  }

  // A press from a keyboard on the row leaves the focus on the row.
  await key(page, 'Down').focus()
  await page.keyboard.press('Enter')
  assert.equal(await sent(page), '\x1b[B')
  assert.equal(await focused(page), 'BUTTON')
  await terminal(page).locator('.xterm-screen').tap()
  await sent(page)

  // Without it, a press still sends, and it does not take the focus (that would open the phone keyboard).
  await terminal(page).evaluate(() => document.activeElement.blur())
  await page.evaluate(() => document.activeElement.blur())
  await key(page, 'Down').tap()
  assert.equal(await sent(page), '\x1b[B')
  assert.equal(await focused(page), 'BODY')

  // Scrolled back: the button shows without moving the terminal, a tap asks for the live screen, and it goes away there.
  const before = await page.locator('iframe.live-terminal').boundingBox()
  await say(page, '\x1b]2;tether-pane 80x24 back=12\x07')
  await live(page).waitFor()
  assert.deepEqual(await page.locator('iframe.live-terminal').boundingBox(), before)
  await live(page).tap()
  assert.equal(await sent(page), LIVE)
  assert.equal(await focused(page), 'BODY')
  await terminal(page).locator('.xterm-screen').tap()
  await sent(page)
  await live(page).tap()
  assert.match(await focused(page), /xterm-helper-textarea/, 'Back to live keeps the focus')
  await terminal(page).evaluate(() => document.activeElement.blur())
  await live(page).press('Enter')
  assert.match(await focused(page), /xterm-helper-textarea/, 'Back to live from a keyboard moves the focus to the terminal')
  await sent(page)
  await say(page, '\x1b]2;tether-pane 80x24\x07')
  await live(page).waitFor({ state: 'detached' })
  await sent(page)

  // A finger drag scrolls.
  const cdp = await page.context().newCDPSession(page)
  const point = y => [{ x: Math.round(width / 2), y: before.y + y }]
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: point(60) })
  for (const y of [75, 95, 120, 140]) await cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: point(y) })
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
  assert.match(await sent(page), /^(\x1b\[<96;\d+;\d+M){3,}$/)

  // Select text: the row stays in place, so the terminal keeps its size, but it cannot type.
  await page.getByRole('button', { name: 'Select text' }).tap()
  assert.equal(await page.locator('.terminal-keys').evaluate(row => row.inert), true)
  await page.getByRole('button', { name: 'Back to terminal' }).tap()

  // A lost connection: ttyd drops input, so the row says so and loads the terminal again.
  await terminal(page).evaluate(() => window.drop(1000))
  await key(page, 'Up').tap()
  await page.getByText('Not sent. The terminal was disconnected.').waitFor()
  await ready(page)
  await key(page, 'Up').tap()
  assert.equal(await sent(page), '\x1b[A')
  assert.equal(await page.locator('.terminal-key-error').textContent(), '')

  // On a slow network the terminal is on the page before its token and its socket. A press in that time is not lost in silence.
  await page.evaluate(() => { window.slow = true })
  await page.route('**/terminal/live/token', async route => { await new Promise(done => setTimeout(done, 5500)); await route.fulfill({ json: { token: '' } }) })
  await terminal(page).evaluate(() => window.drop(1000))
  await key(page, 'Up').tap()
  await page.getByText('Not sent. The terminal was disconnected.').waitFor()
  await page.waitForFunction(() => document.querySelector('iframe.live-terminal')?.contentWindow?.connect, null, { timeout: 15000 })
  await key(page, 'Up').tap()
  await page.getByText('Not sent. The terminal is still connecting.').waitFor()
  await terminal(page).evaluate(() => window.connect())
  await ready(page)
  assert.equal(await sent(page), '')
  await key(page, 'Up').tap()
  assert.equal(await sent(page), '\x1b[A')
  assert.equal(await page.locator('.terminal-key-error').textContent(), '')
}

async function desktopCases(page) {
  assert.equal(await page.locator('.terminal-keys').isVisible(), false)
  for (const press of [() => live(page).click(), async () => { await live(page).focus(); await page.keyboard.press('Enter') }]) {
    await say(page, '\x1b]2;tether-pane 80x24 back=3\x07')
    await live(page).waitFor()
    await sent(page)
    await press()
    assert.equal(await sent(page), LIVE)
    assert.match(await focused(page), /xterm-helper-textarea/)
    await say(page, '\x1b]2;tether-pane 80x24\x07')
    await live(page).waitFor({ state: 'detached' })
  }
}

async function main() {
  const browser = await getBrowser({ local: true })
  try {
    for (const [width, touch] of [[320, true], [1280, true], [1280, false]]) {
      const page = await open(browser, width, touch)
      await (touch ? touchCases(page, width) : desktopCases(page))
      assert.deepEqual(page.errors, [])
      await page.context().close()
      console.log(`ok terminal keys ${width} px ${touch ? 'touch' : 'mouse'}`)
    }
  } finally { await browser.close() }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
