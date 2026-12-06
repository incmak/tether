// Attachment menu keys and focus return in a single empty chat. All requests stay in the fixture.
const http = require('node:http')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, prefsStore } = require('./browser_test_helper.cjs')
const { desktopLinux, tabletDesktopSite, assertBrowserIdentity } = require('./android_browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const ENTRY = path.join(DIST, 'index.html')
const MIME = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }
const pane = {
  id: '%1', tmux_session: '$1', label: 'fixture:0.0', pane_name: 'Attachment fixture', agent: 'claude',
  dir: '/fixture', state: 'Idle', writable: true, thread: null, approval: null, ask: null,
}
const fixture = {
  sessions: { sessions: [pane], default_thread: null },
  chat: { messages: [], busy: false, thread: null, agent: pane.agent, writable: true, session: pane.id, earlier: 0, limit: 100, state: 'Idle', approval: null },
  footer: { observed: true, model: 'Opus', mode: 'default', notices: [] },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, 'codex-runs': { pane: pane.id, running: 0, runs: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] }, 'browser/tabs': { tabs: [] },
  'work/board': { revision: 1, projects: [], items: [], stages: [] },
  undo: { entries: [], next_undo: null, next_redo: null, next_undo_label: null, next_redo_label: null },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] }, usage: { claude: null, codex: null },
}

async function main() {
  const server = http.createServer((req, res) => { res.writeHead(404); res.end() })
  let browser, page, failed = 0
  const unexpected = [], pageErrors = []
  const check = (name, ok, detail = '') => {
    console.log(`${ok ? 'ok' : 'FAIL'} ${name}${ok || !detail ? '' : ` ${detail}`}`)
    if (!ok) failed++
  }
  try {
    await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
    const origin = `http://localhost:${server.address().port}`
    // The tablet case overrides navigator.platform. The shared browser keeps the reduced value and denies context CDP sessions.
    browser = await getBrowser({ local: true })
    const context = browser.contexts()[0]
    if (!context || context.pages().length >= 3) throw new Error('Shared browser has no context or already has three tabs')
    page = await context.newPage()
    page.setDefaultTimeout(10000)
    page.on('pageerror', error => pageErrors.push(error.message))
    await page.routeWebSocket('**/*', socket => socket.close())
    const prefs = prefsStore()
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        const method = request.method()
        if (endpoint === 'prefs') return route.fulfill({ json: method === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
        if (endpoint === 'ui-usage' && method === 'POST') return route.fulfill({ json: {} })
        if (endpoint === 'feedback' || method !== 'GET') {
          unexpected.push(`${method} ${endpoint}`)
          return route.fulfill({ status: 403, json: { error: 'Outside attachment fixture' } })
        }
        if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
        return route.fulfill({ json: fixture[endpoint] || {} })
      }
      if (!url.pathname.startsWith('/chat/')) return route.abort('blockedbyclient')
      const file = url.pathname === '/chat/' ? ENTRY : path.resolve(DIST, '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
      if (!file.startsWith(DIST + path.sep)) return route.fulfill({ status: 404, body: '' })
      try { return await route.fulfill({ body: await fs.readFile(file), contentType: MIME[path.extname(file)] || 'application/octet-stream' }) }
      catch { return route.fulfill({ status: 404, body: '' }) }
    })
    await page.addInitScript(() => {
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('off'))
      localStorage.clear()
      // Each load starts empty; IndexedDB would keep the draft that an earlier case typed.
      indexedDB.deleteDatabase('tether-prefs')
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ theme: 'system', voiceOff: true, voiceSound: false }))
      window.filesPickerCalls = []
      window.showOpenFilePicker = async options => {
        window.filesPickerCalls.push(options)
        return []
      }
    })

    const form = page.locator('form.composer')
    const add = form.getByRole('button', { name: 'Add photos and files', exact: true })
    const menu = page.getByRole('menu', { name: 'Add to message' })
    const items = menu.getByRole('menuitem')
    const hasFocus = locator => locator.evaluate(node => node === document.activeElement)
    const key = name => page.keyboard.press(name)
    const openAttachments = async () => {
      await page.goto(`${origin}/chat/?session=${encodeURIComponent(pane.id)}`)
      await form.locator('button.attach:enabled').waitFor()
      for (let step = 0; step < 85 && !(await hasFocus(add)); step++) await key('Tab')
      if (!(await hasFocus(add))) throw new Error('Tab did not reach the attachment button')
      await key('Enter')
      await menu.waitFor()
    }

    for (const [width, height] of [[320, 640], [1280, 860]]) {
      await page.setViewportSize({ width, height })
      await openAttachments()
      const firstFocused = await hasFocus(items.first())
      check(`${width}px Enter focuses the first visible attachment action`, firstFocused)
      await key('ArrowDown')
      const nextFocused = await hasFocus(items.nth(1))
      check(`${width}px Down Arrow focuses the next attachment action`, nextFocused)
      if (!firstFocused || !nextFocused) continue
      await key('Home')
      check(`${width}px Home focuses the first attachment action`, await hasFocus(items.first()))
      await key('ArrowUp')
      check(`${width}px Up Arrow wraps to the last attachment action`, await hasFocus(items.last()))
      await key('ArrowDown')
      check(`${width}px Down Arrow wraps to the first attachment action`, await hasFocus(items.first()))
      await key('End')
      check(`${width}px End focuses the last attachment action`, await hasFocus(items.last()))
      await key('Escape')
      await menu.waitFor({ state: 'detached' })
      check(`${width}px Escape returns focus to the attachment button`, await hasFocus(add))
      await key('ArrowUp')
      await menu.waitFor()
      check(`${width}px Up Arrow from the trigger opens at the last action`, await hasFocus(items.last()))
      await key('Shift+Tab')
      await menu.waitFor({ state: 'detached' })
      // The desktop one-row box shows + before the message box, so Shift+Tab goes on to what comes before the composer.
      if (width === 1280) check(`${width}px Shift+Tab closes the menu and continues before the leading +`,
        await page.evaluate(() => !document.querySelector('form.composer').contains(document.activeElement) && document.activeElement !== document.body))
      else check(`${width}px Shift+Tab closes the menu and continues to the message box`, await hasFocus(form.locator('textarea')))
      await key('Tab')
      await key('Space')
      await menu.waitFor()
      check(`${width}px Space opens at the first attachment action`, await hasFocus(items.first()))
      await key('Tab')
      await menu.waitFor({ state: 'detached' })
      check(`${width}px Tab closes the menu and continues past the trigger`, !(await hasFocus(add)) &&
        await page.evaluate(() => document.activeElement !== document.body))
      // B745: focus that leaves the open menu closes it. Each case starts on a fresh page, so one failure cannot hide the next.
      const box = form.locator('textarea')
      const focusCase = async (name, keys, want) => {
        try {
          await openAttachments()
          const before = await box.inputValue()
          for (const name of keys) await key(name)
          await menu.waitFor({ state: 'detached', timeout: 2000 }).catch(() => {})
          const state = await page.evaluate(() => ({ tag: document.activeElement?.tagName, label: document.activeElement?.getAttribute('aria-label') || document.activeElement?.getAttribute('placeholder') }))
          const ok = await menu.count() === 0 && await want(state, before)
          check(`${width}px ${name}`, ok, JSON.stringify({ open: await menu.count(), before, draft: await box.inputValue(), ...state }))
        } catch (error) { check(`${width}px ${name}`, false, error.message.split('\n')[0]) }
      }
      const typedX = async (state, before) => state.tag === 'TEXTAREA' && await box.inputValue() === before + 'x'
      // A printable key goes to the message box (App type-to-focus); the menu must not stay behind it.
      await focusCase('a printable key closes the menu and types into the message box', ['x'], typedX)
      // Alt+1 blurs the menu item and leaves focus on the page; the next letter still moves focus to the message box.
      await focusCase('Alt+1 then a printable key closes the menu', ['Alt+1', 'x'], typedX)
      if (width === 1280) {
        // A shortcut that moves focus elsewhere: Ctrl+K opens Search.
        await focusCase('Ctrl+K closes the menu when it moves focus to Search', ['Control+k'], async state => state.tag === 'INPUT')
        // A mouse press where + shows closes the menu (the backdrop takes it) and the next press opens it again.
        try {
          await openAttachments()
          const spot = await add.boundingBox()
          await page.mouse.click(spot.x + spot.width / 2, spot.y + spot.height / 2)
          await menu.waitFor({ state: 'detached', timeout: 2000 }).catch(() => {})
          await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))
          const closed = await menu.count() === 0
          await add.click()
          const reopened = await menu.waitFor({ timeout: 2000 }).then(() => true, () => false)
          check(`${width}px a press on + closes the open menu and the next press opens it`, closed && reopened, JSON.stringify({ closed, reopened }))
        } catch (error) { check(`${width}px a press on + closes the open menu and the next press opens it`, false, error.message.split('\n')[0]) }
      }
    }

    // Check the activation separately so it also runs on builds with broken arrow navigation.
    const cdp = await context.newCDPSession(page)
    for (const [name, width, identity, android] of [
      ['desktop', 1280, desktopLinux, false],
      ['desktop-site tablet', 320, tabletDesktopSite, true],
    ]) {
      await page.setViewportSize({ width, height: 860 })
      await cdp.send('Emulation.setUserAgentOverride', identity)
      await openAttachments()
      await assertBrowserIdentity(page, identity)
      await form.locator('input[type=file]').first().evaluate(input => {
        input.addEventListener('click', event => {
          event.preventDefault()
          input.dataset.activated = 'true'
        }, { once: true })
      })
      await menu.getByRole('menuitem', { name: 'Files', exact: true }).press('Enter')
      await menu.waitFor({ state: 'detached' })
      const calls = await page.evaluate(() => window.filesPickerCalls)
      const inputActivated = await form.locator('input[data-activated=true]').count() === 1
      check(`${name} Files uses ${android ? 'showOpenFilePicker' : 'the file input'}`,
        calls.length === (android ? 1 : 0) && (!android || calls[0].multiple === true) && inputActivated === !android,
        JSON.stringify({ calls, inputActivated }))
      check(`${name} keyboard activation of Files returns focus to the attachment button`, await hasFocus(add))
    }
    check('the fixture made no rating requests or terminal writes', unexpected.length === 0, unexpected.join(', '))
    check('no page errors', pageErrors.length === 0, pageErrors.join(', '))
  } catch (error) {
    check('runner', false, error.message)
  } finally {
    if (page) await page.close().catch(() => {})
    if (browser) await browser.close().catch(() => {})
    if (server.listening) await new Promise(resolve => server.close(resolve))
  }
  console.log(`attachment keyboard: ${failed ? 'FAIL' : 'PASS'}`)
  process.exitCode = failed ? 1 : 0
}

main()
