// Real Web Locks, BroadcastChannel and named pop-ups in local Chromium. All Tether APIs use fixtures.
const assert = require('node:assert/strict')
const { readFile } = require('node:fs/promises')
const http = require('node:http')
const path = require('node:path')
const { getBrowser, prefsStore, emptyApiFixtures, clickClosingPage } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.json': 'application/json' }
const LOCK = 'tether-browser-window'
const COOKIE = 'tether_fixture=browser-popout'
const AWAY = 'The browser is open in its own window.'
const BLOCKED = 'Your browser blocked the new window. Allow pop-ups for this site to open the browser in its own window.'
const CANNOT_RAISE = 'This tab cannot bring the browser window forward. Switch to the “Browser · Tether” window, or put the browser back here.'
const DID_NOT_OPEN = 'The browser window did not open.'
const NO_CHAT = 'Open Tether to send this to a chat.'
const REFUSED = 'This pane does not take files. Choose a Claude or Codex pane, then send again.'
const FIXTURE_PATH = '/browser-fixture'
const SHOW_URL = '/mobile/api/browser/show'
const PANE = '%1'
const OTHER_PANE = '%2'
const pane = (id, name) => ({
  id, pane_name: name, label: 'fixture:0.' + id.slice(1), tmux_session: '$1', agent: 'claude', dir: '/fixture',
  state: 'Idle', writable: true, thread: id.slice(1), approval: null, ask: null,
})
const sessions = { sessions: [pane(PANE, 'Fixture chat'), pane(OTHER_PANE, 'Second chat')], default_thread: '1' }
const device = { id: 'desktop', label: 'Desktop', width: 640, height: 400, touch: false }
const tab = { id: 'tab-1', preset: 'desktop', title: 'Fixture tab', url: 'https://example.invalid/', mode: 'private', width: 640, height: 400, touch: false }
const fixtures = {
  'autonomy/review': emptyApiFixtures['autonomy/review'],
  'browser/bookmarks': { bookmarks: [] },
  catalog: { commands: [], plugins: [], mcp: [], note: '' },
  reminders: emptyApiFixtures.reminders,
  undo: emptyApiFixtures.undo,
  sessions, host: { name: 'Fixture host' },
  'browser/tabs': { live: null, tabs: [tab, { ...tab, id: 'tab-2', title: 'Watched tab' }], presets: [device] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  'projects/backlog': { text: '' },
  'work/board': { projects: [], items: [] },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'codex-runs': { runs: [] },
  chat: { messages: [], busy: false, thread: '1', agent: 'claude', writable: true, session: PANE, earlier: 0, state: 'Idle' },
}
const openButton = page => page.getByRole('button', { name: 'Open the browser in its own window', exact: true })
const dockPanel = page => page.locator('section.panel[aria-label="Browser"]')
const away = page => page.getByText(AWAY, { exact: true })
const returned = page => dockPanel(page).locator('.browser-panel').waitFor()
const status = (page, text) => page.getByRole('status').filter({ hasText: text }).waitFor()
const putBack = page => dockPanel(page).getByRole('button', { name: 'Put it back here', exact: true })
const showWindow = page => dockPanel(page).getByRole('button', { name: 'Show window', exact: true })

function countFocusCalls() {
  const focus = window.focus.bind(window)
  window.focusCalls = 0
  window.focus = () => { window.focusCalls++; focus() }
}

async function pauseClock(page) {
  const time = Date.now()
  await page.clock.install({ time })
  await page.clock.pauseAt(time + 60_000)
}

// This request runs after the main window's queued lock request.
const afterLockRelease = page => page.evaluate(lock => navigator.locks.request(lock, () => {}), LOCK)

async function reloadWithoutHello(popup, main, peer) {
  // Let the peer receive the opener’s message and release its lock before its clock advances.
  await peer?.evaluate(lock => {
    const channel = new BroadcastChannel(lock)
    window.browserReturning = new Promise(resolve => {
      channel.onmessage = ({ data }) => {
        if (data.type !== 'returning') return
        channel.close()
        resolve()
      }
    })
  }, LOCK)
  await popup.route('**/chat/?browser=window', route => route.fulfill({ contentType: 'text/html', body: '<title>Reload fixture</title>' }))
  await popup.reload()
  await afterLockRelease(main)
  if (peer) {
    await afterLockRelease(peer)
    await peer.evaluate(() => window.browserReturning)
  }
}

function recordBrowserInsertions() {
  const selector = '.browser-panel, iframe.browser-live'
  const insertions = []
  const observer = new MutationObserver(records => {
    for (const { addedNodes } of records) {
      for (const node of addedNodes) {
        if (!(node instanceof Element)) continue
        const elements = node.matches(selector) ? [node, ...node.querySelectorAll(selector)] : node.querySelectorAll(selector)
        for (const element of elements) insertions.push(element.className)
      }
    }
  })
  observer.observe(document.body, { childList: true, subtree: true })
  window.browserInsertions = insertions
}

async function refuseRaise(page, popup) {
  await popup.waitForFunction(() => !window.opener || window.opener.closed)
  const panel = dockPanel(page)
  // Activate the button without Playwright scrolling it into view.
  const point = await showWindow(page).evaluate(button => {
    const box = button.getBoundingClientRect()
    const x = box.left + box.width / 2, y = box.top + box.height / 2
    if (document.elementFromPoint(x, y)?.closest('button') !== button) return null
    button.click()
    return { x, y }
  })
  assert(point, 'Show window can be hit before the click')
  const refusal = panel.locator('.browser-away').getByRole('status').filter({ hasText: CANNOT_RAISE })
  await refusal.waitFor()
  // A second click where Show window was must not land on Put it back here.
  const hit = await page.evaluate(({ x, y }) => document.elementFromPoint(x, y)?.closest('button')?.textContent, point)
  assert.notEqual(hit, 'Put it back here')
  return refusal
}

function fullyInPanel(control) {
  return control.evaluate(element => {
    const box = element.getBoundingClientRect()
    const panel = element.closest('section.panel').getBoundingClientRect()
    const scrollport = element.closest('.browser-away').getBoundingClientRect()
    return box.width > 0 && box.height > 0 &&
      box.left >= Math.max(panel.left, scrollport.left, 0) &&
      box.right <= Math.min(panel.right, scrollport.right, innerWidth) &&
      box.top >= Math.max(panel.top, scrollport.top, 0) &&
      box.bottom <= Math.min(panel.bottom, scrollport.bottom, innerHeight)
  })
}

async function withDockToggle(page, action) {
  await page.locator('.app-rail').getByRole('button', { name: /^Panels(?:,|$)/ }).click()
  const menu = page.getByRole('dialog', { name: 'Panels', exact: true })
  const toggle = menu.getByRole('button', { name: 'Browser', exact: true })
  await toggle.waitFor()
  try {
    return await action(toggle)
  } finally {
    await page.keyboard.press('Escape')
    await menu.waitFor({ state: 'hidden' })
  }
}

// Install before the app script in the first popup document, even if it loads before Playwright attaches.
function pictureStream() {
  if (new URLSearchParams(location.search).get('browser') !== 'window') return
  window.WebSocket = undefined
  const canvas = document.createElement('canvas')
  canvas.width = 640; canvas.height = 400
  const draw = canvas.getContext('2d')
  draw.fillStyle = '#dde5f4'
  draw.fillRect(0, 0, 640, 400)
  const jpeg = canvas.toDataURL('image/jpeg').split(',')[1]
  window.EventSource = class extends EventTarget {
    readyState = 1
    constructor(url) {
      super()
      if (url.includes('/browser/stream?')) queueMicrotask(() => {
        if (this.readyState === 2) return
        this.dispatchEvent(new MessageEvent('frame', { data: JSON.stringify({ seq: 1, width: 640, height: 400, jpeg }) }))
      })
    }
    close() { this.readyState = 2 }
  }
}

async function run() {
  let server, browser
  const requests = []
  let prefs
  try {
    const html = await readFile(path.join(DIST, 'index.html'), 'utf8').catch(() => { throw new Error('Run pnpm run build in ui/ first.') })
    const index = html.replace('<head>', `<head><script>(${pictureStream.toString()})()</script>`)
    server = http.createServer(async (req, res) => {
      const url = new URL(req.url, 'http://127.0.0.1')
      if (url.pathname === '/chat/' || url.pathname.startsWith('/mobile/api/browser/')) {
        requests.push({ url: req.url, cookie: req.headers.cookie })
      }
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        const denied = req.headers.cookie !== COOKIE && endpoint.startsWith('browser/')
        if (endpoint === 'stream' || endpoint.endsWith('/stream')) { res.writeHead(204).end(); return }
        res.writeHead(denied ? 401 : 200, { 'Content-Type': 'application/json' })
        if (endpoint === 'prefs' || endpoint === 'browser/device') {
          const chunks = []
          for await (const chunk of req) chunks.push(chunk)
          const body = req.method === 'POST' ? JSON.parse(Buffer.concat(chunks)) : null
          const data = endpoint === 'prefs' ? body ? prefs.post(body) : prefs.get()
            : fixtures['browser/tabs'].tabs.find(item => item.id === body?.tab)
          res.end(JSON.stringify(data ?? {}))
        } else res.end(JSON.stringify(denied ? { error: 'Sign in' } : fixtures[endpoint] ?? {}))
        return
      }
      if (url.pathname === '/chat/') { res.writeHead(200, { 'Content-Type': 'text/html' }).end(index); return }
      if (url.pathname === FIXTURE_PATH) {
        res.writeHead(200, { 'Content-Type': 'text/html' }).end('<title>Same-origin fixture</title>')
        return
      }
      const file = path.resolve(DIST, '.' + url.pathname.slice('/chat'.length))
      if (url.pathname.startsWith('/chat/') && file.startsWith(DIST + path.sep)) {
        const content = await readFile(file).catch(() => null)
        if (content) { res.writeHead(200, { 'Content-Type': mime[path.extname(file)] ?? 'application/octet-stream' }).end(content); return }
      }
      res.writeHead(404).end()
    })
    await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
    const origin = 'http://127.0.0.1:' + server.address().port
    browser = await getBrowser({ local: true })
    async function scenario(name, test, { signedIn = true, width = 1280, height = 800 } = {}) {
      prefs = prefsStore()
      const context = await browser.newContext({ viewport: { width, height }, serviceWorkers: 'block' })
      context.setDefaultTimeout(15_000)
      const errors = []
      context.on('page', page => page.on('pageerror', error => errors.push(error.stack ?? error.message)))
      try {
        if (signedIn) await context.addCookies([{ name: 'tether_fixture', value: 'browser-popout', url: origin, httpOnly: true, sameSite: 'Strict' }])
        await context.route('**/*', route => new URL(route.request().url()).origin === origin ? route.continue() : route.abort())
        await context.addInitScript(() => {
          if (!location.protocol.startsWith('http')) return
          localStorage.setItem('tmux-chat.prefs.synced', '1')
          if (!localStorage.getItem('tmux-chat.prefs.v1')) {
            localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ theme: 'dark', voiceOff: true, voiceSound: false }))
          }
          window.receivedFiles = []
          window.takeFiles = true
          window.addEventListener('tether-attach', event => {
            event.stopImmediatePropagation() // Record the dispatch. Never upload.
            const { pane, files } = event.detail
            window.receivedFiles.push({ pane, files: files.map(file => ({ name: file.name, type: file.type, size: file.size })) })
            if (window.takeFiles) event.preventDefault()
          })
        })
        const main = async (id = PANE, page) => {
          page ??= await context.newPage()
          await page.goto(origin + '/chat/?session=' + encodeURIComponent(id))
          try { await page.locator('.chat-panel').first().waitFor() } catch (error) {
            console.error(await page.locator('body').innerText(), await page.locator('.crash-details pre').allTextContents(), errors)
            throw error
          }
          return page
        }
        const openDock = page => withDockToggle(page, async toggle => {
          if (await toggle.getAttribute('aria-pressed') === 'false') await toggle.click()
        })
        const pop = async page => {
          const [popup] = await Promise.all([page.waitForEvent('popup'), openButton(page).click()])
          await popup.waitForURL(origin + '/chat/?browser=window')
          await popup.locator('.browser-popout-page .browser-panel').waitFor()
          await away(page).waitFor()
          return popup
        }
        const send = async popup => {
          await popup.bringToFront()
          await popup.getByRole('button', { name: 'Add notes to this frame' }).click()
          await popup.getByRole('button', { name: 'Send to chat' }).click()
        }
        await test({ context, main, openDock, pop, send })
        assert.deepEqual(errors, [])
        console.log('Browser pop-out OK: ' + name)
      } catch (error) {
        console.error('Browser pop-out FAILED: ' + name)
        // Keep this error when the close also fails: a close error in finally would replace it (B725).
        await context.close().catch(closeError => console.error('Close after the failure also failed: ' + closeError.message.split('\n', 1)[0]))
        throw error
      }
      await context.close()
    }

    await scenario('reload does not mount a browser in either main window', async ({ main, openDock, pop }) => {
      const first = await main()
      await openDock(first)
      const popup = await pop(first)
      const second = await main(OTHER_PANE)
      await openDock(second)
      await away(second).waitFor()
      await Promise.all([first.evaluate(recordBrowserInsertions), second.evaluate(recordBrowserInsertions)])
      await popup.addInitScript(() => {
        const post = BroadcastChannel.prototype.postMessage
        BroadcastChannel.prototype.postMessage = function (message) {
          if (this.name === 'tether-browser-window' && message.type === 'hello') window.reloadToHelloMs = performance.now()
          post.call(this, message)
        }
      })
      await popup.reload()
      await popup.locator('.browser-popout-page .browser-panel').waitFor()
      await popup.waitForFunction(() => typeof window.reloadToHelloMs === 'number')
      await Promise.all([away(first).waitFor(), away(second).waitFor()])
      const elapsed = await popup.evaluate(() => window.reloadToHelloMs)
      console.log('Browser pop-out reload to hello: ' + elapsed.toFixed(1) + ' ms')
      const insertions = await Promise.all([first, second].map(page => page.evaluate(() => window.browserInsertions)))
      assert.deepEqual(insertions, [[], []], 'browser insertions in the opener and second main window')
    })

    await scenario('a–d: named window, shared cookie, reload, second main, lock release', async ({ context, main, openDock, pop }) => {
      const first = await main()
      await openDock(first)
      const popup = await pop(first)
      assert.equal(await popup.title(), 'Browser · Tether')
      assert.equal(await popup.evaluate(() => name), 'tether-browser')
      assert(!await popup.locator('.app-shell').count())
      assert(!await popup.getByRole('button', { name: 'Open the browser in its own window' }).count())
      assert.equal(await first.locator('.browser-panel, iframe.browser-live').count(), 0)
      await popup.getByText('Fixture chat', { exact: true }).waitFor()
      await popup.waitForFunction(() => document.documentElement.dataset.theme === 'dark')
      assert(requests.some(req => req.url === '/chat/?browser=window' && req.cookie === COOKIE))
      assert(requests.some(req => req.url === '/mobile/api/browser/tabs' && req.cookie === COOKIE))
      await first.addInitScript(() => {
        const post = BroadcastChannel.prototype.postMessage
        window.broadcastFocuses = 0
        BroadcastChannel.prototype.postMessage = function (message) {
          if (this.name === 'tether-browser-window' && message.type === 'focus') window.broadcastFocuses++
          post.call(this, message)
        }
        window.addEventListener('message', event => {
          if (event.origin === location.origin && event.data?.type === 'tether-browser-popout' && event.data.raise === false)
            window.popupIntroduced = true
        })
      })
      await first.reload()
      await away(first).waitFor()
      await first.waitForFunction(() => window.popupIntroduced)
      await popup.evaluate(countFocusCalls)
      await first.getByRole('button', { name: 'Show window' }).click()
      await popup.waitForFunction(() => window.focusCalls > 0)
      assert.equal(await first.evaluate(() => window.broadcastFocuses), 0)
      assert.equal(await dockPanel(first).getByRole('status').count(), 0)

      const second = await main(OTHER_PANE)
      await openDock(second)
      await away(second).waitFor()
      assert.equal(await second.locator('.browser-panel, iframe.browser-live').count(), 0)
      const show = second.getByRole('button', { name: 'Show window' })
      await second.bringToFront()
      await show.press('Tab')
      await second.keyboard.press('Shift+Tab')
      assert(await show.evaluate(button => button.matches(':focus-visible') && getComputedStyle(button).outlineStyle === 'solid'))
      await popup.evaluate(countFocusCalls)
      await show.press('Enter')
      await popup.waitForFunction(() => window.focusCalls > 0, undefined, { polling: 50 })
      assert.equal(context.pages().length, 3)
      assert.equal(popup.url(), origin + '/chat/?browser=window')

      await pauseClock(second)
      await popup.close()
      await Promise.all([returned(first), returned(second)])
    })

    await scenario('no opener: refusal appears in the away panel and Watch shows an App notice', async ({ main, openDock, pop }) => {
      const first = await main()
      await openDock(first)
      const popup = await pop(first)
      const second = await main(OTHER_PANE)
      await openDock(second)
      await away(second).waitFor()
      await first.close()

      await refuseRaise(second, popup)
      await dockPanel(second).getByRole('button', { name: 'Close browser', exact: true }).click()
      await dockPanel(second).waitFor({ state: 'detached' })
      await watch(second)
      await second.locator('.app-toast[role="status"]').filter({ hasText: CANNOT_RAISE }).waitFor()
      await popup.getByRole('tab', { name: 'Watched tab', selected: true }).waitFor()
    })

    for (const height of [400, 260]) {
      await scenario(`short Browser panel at 1280 × ${height}: refusal and both buttons are reachable`, async ({ main, openDock, pop }) => {
        const first = await main()
        await openDock(first)
        const popup = await pop(first)
        const second = await main(OTHER_PANE)
        await openDock(second)
        await away(second).waitFor()
        await first.close()

        const refusal = await refuseRaise(second, popup)
        const controls = [
          ['refusal status', refusal],
          ['Show window', showWindow(second)],
          ['Put it back here', putBack(second)],
        ]
        if (height === 400) {
          for (const [name, control] of controls) {
            assert(await fullyInPanel(control), `the full ${name} box fits inside the Browser panel without scrolling`)
          }
          return
        }

        await second.setViewportSize({ width: 1280, height })
        const scrollport = dockPanel(second).locator('.browser-away')
        const { maxScroll, x, y } = await scrollport.evaluate(element => {
          const { left, top, width, height } = element.getBoundingClientRect()
          return { maxScroll: element.scrollHeight - element.clientHeight, x: left + width / 2, y: top + height / 2 }
        })
        assert(maxScroll > 0, 'the away content overflows at 260 px')
        await second.mouse.move(x, y)
        const seen = new Set()
        let scroll = await scrollport.evaluate(element => element.scrollTop)
        assert.equal(scroll, 0, 'the geometry check starts at the top')
        while (true) {
          for (const [name, control] of controls) {
            if (await fullyInPanel(control)) seen.add(name)
          }
          if ((scroll > 0 && seen.size === controls.length) || scroll >= maxScroll) break
          await second.mouse.wheel(0, 24)
          await second.waitForFunction(previous => document.querySelector('.browser-away').scrollTop > previous, scroll)
          scroll = await scrollport.evaluate(element => element.scrollTop)
        }
        assert.deepEqual(controls.map(([name]) => name).filter(name => !seen.has(name)), [],
          'wheel scrolling reveals the full box of each control inside the Browser panel')
      }, { width: 1280, height: 400 })
    }

    await scenario('a message from a differently named window cannot replace the pop-out proxy', async ({ main, openDock, pop }) => {
      const first = await main()
      await openDock(first)
      await first.evaluate(() => {
        window.addEventListener('message', ({ origin, source, data }) => {
          if (origin !== location.origin || data?.type !== 'tether-browser-popout' || data.raise !== false) return
          if (source?.name === 'tether-browser') window.popupIntroduced = true
          if (source?.name === 'unrelated-window') window.otherIntroduced = true
        })
      })
      const popup = await pop(first)
      await first.waitForFunction(() => window.popupIntroduced)
      const [other] = await Promise.all([
        first.waitForEvent('popup'),
        first.evaluate(path => { window.open(path, 'unrelated-window', 'popup') }, FIXTURE_PATH),
      ])
      await other.waitForURL(origin + FIXTURE_PATH)
      await pauseClock(first)
      await first.evaluate(lock => {
        const channel = new BroadcastChannel(lock)
        channel.onmessage = ({ data }) => {
          if (data.type !== 'gone' && data.type !== 'returning') return
          channel.close()
          window.popupVerdict = data.type
        }
      }, LOCK)
      await other.evaluate(() => window.opener.postMessage({ type: 'tether-browser-popout', raise: false }, location.origin))
      await first.waitForFunction(() => window.otherIntroduced, undefined, { polling: 50 })
      await popup.close()
      await afterLockRelease(first)
      const verdict = await first.waitForFunction(() => window.popupVerdict, undefined, { polling: 50 })
      assert.equal(await verdict.jsonValue(), 'gone', 'the real closed proxy gives an immediate gone verdict')
      await returned(first)
      assert.equal(other.isClosed(), false, 'the unrelated window stays open')
    })

    await scenario('Show window refuses when its opener is on another same-origin path', async ({ main, openDock, pop }) => {
      const first = await main()
      await openDock(first)
      const popup = await pop(first)
      const second = await main(OTHER_PANE)
      await openDock(second)
      await away(second).waitFor()
      await first.goto(origin + FIXTURE_PATH)
      assert.equal(await popup.evaluate(() => window.opener.location.pathname), FIXTURE_PATH)

      await second.evaluate(lock => {
        const channel = new BroadcastChannel(lock)
        let request, reply
        channel.onmessage = ({ data }) => {
          if (data.type === 'focus') request = data
          if (data.type === 'focused') reply = data
          if (!request || !reply || reply.req !== request.req || reply.to !== request.from) return
          channel.close()
          window.focusReply = reply
        }
      }, LOCK)
      await showWindow(second).click()
      const reply = await second.waitForFunction(() => window.focusReply)
      assert.equal((await reply.jsonValue()).ok, false, 'the pop-out returns ok: false')
      await status(dockPanel(second), CANNOT_RAISE)
    })

    await scenario('no opener: keep the dock away for 1500 ms after lock release', async ({ main, openDock, pop }) => {
      const first = await main()
      await openDock(first)
      const popup = await pop(first)
      const second = await main(OTHER_PANE)
      await openDock(second)
      await away(second).waitFor()
      await first.close()
      await pauseClock(second)
      await second.evaluate(recordBrowserInsertions)
      await popup.close()
      await afterLockRelease(second)
      await second.clock.runFor(1499)
      await away(second).waitFor()
      assert.deepEqual(await second.evaluate(() => window.browserInsertions), [])
      await second.clock.runFor(1)
      await returned(second)
    })

    await scenario('a rejected lock query at the end of the grace returns the dock', async ({ main, openDock, pop }) => {
      const first = await main()
      await openDock(first)
      const popup = await pop(first)
      const second = await main(OTHER_PANE)
      await openDock(second)
      await away(second).waitFor()
      await first.close()
      await pauseClock(second)
      await popup.close()
      await afterLockRelease(second)
      await second.evaluate(() => {
        navigator.locks.query = () => Promise.reject(new Error('Fixture lock query failed'))
      })
      await second.clock.runFor(1499)
      assert(await away(second).isVisible(), 'the dock stays away before the grace ends')
      await Promise.all([
        second.waitForEvent('console', { predicate: message => message.type() === 'error' &&
          message.text().includes('Cannot check the browser window:') && message.text().includes('Fixture lock query failed') }),
        second.clock.runFor(1),
      ])
      await returned(second)
    })

    await scenario('no hello after reload: close the stalled window after 10 s', async ({ main, openDock, pop }) => {
      const first = await main()
      await openDock(first)
      const popup = await pop(first)
      await pauseClock(first)
      await reloadWithoutHello(popup, first)
      await first.clock.runFor(9999)
      await away(first).waitFor()
      assert.equal(popup.isClosed(), false)
      await Promise.all([popup.waitForEvent('close'), first.clock.runFor(1)])
      await returned(first)
      await status(first, DID_NOT_OPEN)
    })

    await scenario('returning keeps the second window away past 1500 ms and expires at 10 s', async ({ main, openDock, pop }) => {
      const first = await main()
      await openDock(first)
      const popup = await pop(first)
      const second = await main(OTHER_PANE)
      await openDock(second)
      await away(second).waitFor()
      await pauseClock(first)
      await pauseClock(second)
      await second.evaluate(recordBrowserInsertions)

      await reloadWithoutHello(popup, first, second)
      await second.clock.runFor(1501)
      await afterLockRelease(second)
      assert(await away(second).isVisible(), 'the second window still shows the away text after 1500 ms')
      assert.deepEqual(await second.evaluate(() => window.browserInsertions), [], 'the second window did not mount a browser')

      await second.clock.runFor(8499)
      await returned(second)
      await status(dockPanel(second), DID_NOT_OPEN)
    })

    for (const fromOpener of [false, true]) {
      const source = fromOpener ? 'the opener' : 'the second window'
      await scenario(`Put it back here from ${source} closes a stalled reload and docks in both windows`, async ({ main, openDock, pop }) => {
        const first = await main()
        await openDock(first)
        const popup = await pop(first)
        const second = await main(OTHER_PANE)
        await openDock(second)
        await away(second).waitFor()
        await pauseClock(first)
        await pauseClock(second)
        await reloadWithoutHello(popup, first, second)

        await Promise.all([popup.waitForEvent('close'), putBack(fromOpener ? first : second).click()])
        await Promise.all([returned(first), returned(second)])
      })
    }

    for (const [initialDock, returning] of [
      ['closed', 'grace expiry'],
      ['closed', 'reload expiry'],
      ['open', 'grace expiry'],
      ['open', 'reload expiry'],
      ['open', 'Put it back here'],
    ]) {
      const stalled = returning !== 'grace expiry'
      await scenario(`Watch with the second dock ${initialDock} replays on ${returning}`, async ({ context, main, openDock, pop }) => {
        const first = await main()
        await openDock(first)
        const popup = await pop(first)
        const second = await main(OTHER_PANE)
        await openDock(second)
        await away(second).waitFor()
        if (initialDock === 'closed') {
          await dockPanel(second).getByRole('button', { name: 'Close browser', exact: true }).click()
          await dockPanel(second).waitFor({ state: 'detached' })
        }
        await pauseClock(second)
        if (stalled) {
          await pauseClock(first)
          await reloadWithoutHello(popup, first, second)
        } else {
          await first.close()
          await popup.close()
          await afterLockRelease(second)
        }

        const showRequests = []
        context.on('request', request => {
          if (new URL(request.url()).pathname === SHOW_URL) showRequests.push(request.postDataJSON())
        })
        await watch(second)
        await second.clock.runFor(stalled ? 9999 : 1499)
        if (initialDock === 'closed') assert.equal(await dockPanel(second).count(), 0, 'Watch leaves the dock closed before the return')
        else assert(await away(second).isVisible(), 'Watch leaves the open dock away before the return')
        assert.deepEqual(showRequests, [], 'Watch does not show the tab before the return')

        if (returning === 'Put it back here') {
          await Promise.all([popup.waitForEvent('close'), putBack(second).click()])
        } else await second.clock.runFor(1)

        await dockPanel(second).getByRole('tab', { name: 'Watched tab', selected: true }).waitFor()
        assert.deepEqual(showRequests, [{ tab: 'tab-2', browser: 'test' }], 'Watch sends exactly one browser/show request for tab-2')
        if (returning === 'reload expiry') await status(dockPanel(second), DID_NOT_OPEN)
      })
    }

    await scenario('unnamed panes have distinct indexes in the pop-out header at 320 px', async ({ context, main, openDock, pop }) => {
      await context.route('**/mobile/api/sessions', route => route.fulfill({
        json: { ...sessions, sessions: [pane(PANE), pane(OTHER_PANE)] },
      }))
      const first = await main()
      await openDock(first)
      const popup = await pop(first)
      const label = popup.locator('.browser-popout-head > span')
      await label.getByText('Claude 0.1', { exact: true }).waitFor()
      const second = await main(OTHER_PANE)
      await second.evaluate(() => window.dispatchEvent(new Event('focus')))
      await label.getByText('Claude 0.2', { exact: true }).waitFor()

      await popup.setViewportSize({ width: 320, height: 800 })
      for (const [page, index] of [[first, '0.1'], [second, '0.2']]) {
        await page.evaluate(() => window.dispatchEvent(new Event('focus')))
        const text = label.getByText('Claude ' + index, { exact: true })
        await text.waitFor()
        assert(await text.evaluate(el => {
          const span = el.parentElement.getBoundingClientRect()
          const fragments = [...el.getClientRects()]
          return fragments.length > 0 && fragments.every(rect =>
            rect.width > 0 && rect.left >= span.left && rect.right <= Math.min(span.right, innerWidth) &&
            rect.top >= span.top && rect.bottom <= span.bottom)
        }))
      }
      assert.equal(await popup.evaluate(() => document.documentElement.scrollWidth), 320)
    })

    await scenario('phone Browser navigation focuses the window without queuing a sheet', async ({ context, main, openDock, pop }) => {
      const first = await main()
      await openDock(first)
      const popup = await pop(first)
      const phone = await context.newPage()
      await phone.setViewportSize({ width: 390, height: 800 })
      await main(OTHER_PANE, phone)
      await popup.evaluate(countFocusCalls)
      await phone.getByRole('button', { name: 'More', exact: true }).click()
      await phone.getByRole('menuitem', { name: 'Browser', exact: true }).click()
      await popup.waitForFunction(() => window.focusCalls > 0)
      assert.equal(await phone.locator('.browser-sheet').count(), 0)

      await phone.evaluate(lock => {
        const channel = new BroadcastChannel(lock)
        channel.onmessage = ({ data }) => {
          if (data.type !== 'gone') return
          channel.close()
          // Wait for the placement change to render before checking for a sheet.
          requestAnimationFrame(() => requestAnimationFrame(() => { window.browserGone = true }))
        }
      }, LOCK)
      await popup.close()
      await afterLockRelease(phone)
      await phone.waitForFunction(() => window.browserGone)
      assert.equal(await phone.locator('.browser-sheet').count(), 0)
      await phone.getByRole('button', { name: 'More', exact: true }).click()
      await phone.getByRole('menuitem', { name: 'Browser', exact: true }).click()
      await phone.locator('.browser-sheet[open]').waitFor()
    })

    await scenario('e: Put back reopens the dock. Put it back here closes the live pop-out', async ({ main, openDock, pop }) => {
      const page = await main()
      await openDock(page)
      let popup = await pop(page)
      await popup.getByText('Fixture chat', { exact: true }).waitFor()
      await dockPanel(page).getByRole('button', { name: 'Close browser', exact: true }).click()
      await dockPanel(page).waitFor({ state: 'detached' })
      await Promise.all([popup.waitForEvent('close'), clickClosingPage(popup.getByRole('button', { name: 'Put back in Tether' }))])
      await returned(page)

      popup = await pop(page)
      await Promise.all([popup.waitForEvent('close'), putBack(page).click()])
      await returned(page)
    })

    await scenario('f: blocked window falls back to float; detached float can open a real window', async ({ context, main, openDock }) => {
      const page = await main()
      await openDock(page)
      await page.evaluate(() => {
        window.nativeOpen = window.open
        window.open = (...args) => { window.openArgs = args; return null }
      })
      const panel = await dockPanel(page).locator('.browser-panel').boundingBox()
      await openButton(page).click()
      await page.locator('.browser-window .browser-panel').waitFor()
      await status(page, BLOCKED)
      assert.equal(context.pages().length, 1)
      assert.deepEqual(await page.evaluate(() => window.openArgs), [
        '/chat/?browser=window', 'tether-browser',
        `popup,width=${Math.max(480, Math.round(panel.width))},height=${Math.max(600, Math.round(panel.height))}`,
      ])
      await page.evaluate(() => { window.open = window.nativeOpen })
      const [popup] = await Promise.all([
        page.waitForEvent('popup'), page.getByRole('button', { name: 'Open in its own window', exact: true }).click(),
      ])
      await popup.locator('.browser-panel').waitFor()
      await away(page).waitFor()
      await page.locator('.browser-window').waitFor({ state: 'detached' })
      await popup.close()
      await page.locator('.browser-window .browser-panel').waitFor()
      assert.equal(await page.evaluate(() => localStorage.getItem('tether-browser-floating')), 'true')
    })

    await scenario('g: touch keeps the in-page float', async ({ context, main, openDock }) => {
      await context.addInitScript(() => {
        Object.defineProperty(navigator, 'maxTouchPoints', { value: 5 })
        window.open = () => { throw new Error('Touch pop-out tried to open a new window') }
      })
      const page = await main()
      await openDock(page)
      await openButton(page).click()
      await page.locator('.browser-window .browser-panel').waitFor()
      assert.equal(context.pages().length, 1)
      assert.equal(await page.getByRole('button', { name: 'Open in its own window', exact: true }).count(), 0)
    })

    await scenario('g: phone keeps the browser sheet without a pop-out button', async ({ main }) => {
      const page = await main()
      await watch(page)
      await page.locator('.browser-sheet[open] .browser-panel').waitFor()
      assert.equal(await openButton(page).count(), 0)
    }, { width: 320 })

    await scenario('h–i: attach to the focused main pane, refusal, and Watch with the dock closed', async ({ main, openDock, pop, send }) => {
      const first = await main()
      await openDock(first)
      const popup = await pop(first)
      const second = await main(OTHER_PANE)
      // Drive the window event explicitly. Headless Chromium marks both OS windows as focused.
      await second.evaluate(() => window.dispatchEvent(new Event('focus')))
      await popup.getByText('Second chat', { exact: true }).waitFor()
      await send(popup)
      await status(popup, 'Image added to the message box.')
      const [attachment] = await second.evaluate(() => window.receivedFiles)
      assert.equal(attachment.pane, OTHER_PANE)
      assert.match(attachment.files[0].name, /^browser-.*\.png$/)
      assert.equal(attachment.files[0].type, 'image/png')
      assert(attachment.files[0].size > 0)
      assert.deepEqual(await first.evaluate(() => window.receivedFiles), [])
      await second.evaluate(() => { window.takeFiles = false })
      await send(popup)
      await status(popup, REFUSED)
      await popup.getByRole('button', { name: 'Close notes' }).click()

      if (await withDockToggle(second, toggle => toggle.getAttribute('aria-pressed')) === 'true') {
        await dockPanel(second).getByRole('button', { name: 'Close browser', exact: true }).click()
        await dockPanel(second).waitFor({ state: 'detached' })
      }
      await popup.evaluate(() => {
        window.forwardedWatches = []
        window.addEventListener('tether-browser-watch', event => window.forwardedWatches.push(event.detail))
      })
      await watch(second)
      await popup.waitForFunction(() => window.forwardedWatches.some(item => item.tab === 'tab-2'), undefined, { polling: 50 })
      await popup.getByRole('tab', { name: 'Watched tab', selected: true }).waitFor()
      assert.equal(await withDockToggle(second, toggle => toggle.getAttribute('aria-pressed')), 'false')
      assert.equal(await second.locator('.browser-sheet, .browser-panel').count(), 0)
    })

    await scenario('h: no target and no answer errors at 320 px', async ({ context, send }) => {
      const popup = await context.newPage()
      await popup.goto(origin + '/chat/?browser=window')
      await popup.getByText('No Tether window', { exact: true }).waitFor()
      await send(popup)
      await status(popup, NO_CHAT)
      assert.equal(await popup.evaluate(() => document.documentElement.scrollWidth), 320)

      await popup.evaluate(lock => {
        window.unresponsiveMain = new BroadcastChannel(lock)
        window.unresponsiveMain.onmessage = event => { if (event.data.type === 'attach') window.attachSent = true }
        window.unresponsiveMain.postMessage({ type: 'target', id: 'gone', pane: '%1', label: 'Unresponsive chat', focusedAt: 1, theme: 'light' })
      }, LOCK)
      await popup.getByText('Unresponsive chat', { exact: true }).waitFor()
      await popup.getByRole('button', { name: 'Close notes' }).click()
      await popup.clock.install()
      await send(popup)
      await popup.waitForFunction(() => window.attachSent)
      await popup.clock.fastForward(5000)
      await status(popup, NO_CHAT)
    }, { width: 320 })

    await scenario('no hello: fake clock returns to the dock after 10 s', async ({ main, openDock }) => {
      const page = await main()
      await openDock(page)
      await page.clock.install()
      await page.evaluate(() => { window.open = () => ({ close() { window.stubClosed = true } }) })
      await openButton(page).click()
      await away(page).waitFor()
      await page.clock.fastForward(10_000)
      await returned(page)
      await status(page, DID_NOT_OPEN)
      assert.equal(await page.evaluate(() => window.stubClosed), true)
    })

    await scenario('API 401: the pop-out shows the sign-in instruction', async ({ context }) => {
      const popup = await context.newPage()
      await popup.goto(origin + '/chat/?browser=window')
      await popup.getByRole('alert').filter({ hasText: 'Sign in to Tether in the main window, then reload this window.' }).waitFor()
    }, { signedIn: false })
  } finally {
    await browser?.close()
    if (server) await new Promise(resolve => server.close(resolve))
  }
}

function watch(page) {
  return page.evaluate(() => {
    localStorage.setItem('tether-browser-tab', 'tab-2')
    window.dispatchEvent(new CustomEvent('tether-browser-watch', {
      detail: { tab: 'tab-2', pane: '%2', browser: 'test' },
    }))
  })
}

run().catch(error => { console.error(error); process.exitCode = 1 })
