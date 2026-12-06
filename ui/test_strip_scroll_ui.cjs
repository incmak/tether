// Strip scroll (stripScroll.ts): real wheel events over the workspace strip scroll it and never switch tabs.
// The tool row cancels horizontal swipes. Chat content keeps browser Back/Forward (B81).
// With the setting off and on the phone, nothing changes. Every API request stays in this page's fixtures; no terminal
// is touched.
const http = require('node:http')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, shotsDir, emptyApiFixtures, prefsStore, prefsSettled } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = shotsDir('header-scroll')
const pane = (id, name, extra) => ({ id, tmux_session: '$1', label: `project:0.${id.slice(1)}`, pane_name: name, agent: 'claude', dir: '/srv/project', state: 'Idle', writable: true, thread: `t${id.slice(1)}`, approval: null, ask: null, ...extra })
// Many tabs with long names in ten stacks. The tabs of "Ship" overflow at 1280 px.
const names = ['Deploy fix', 'Docs pass for the release notes', 'Review the parser change', 'Automation tether', 'BriskBot daily', 'Voice worker on CPU', 'Backlog detail pane', 'Header strips scroll', 'Sidebar fuzzy search', 'Release notes draft', 'Usage limits page', 'Agent map layout']
const panes = names.map((name, i) => pane(`%${i + 1}`, name, { group: 'g0' }))
const stacks = ['Ship', 'Automation tether', 'BriskBot website', 'Voice and dictation', 'Backlog and planning', 'Release work', 'Design system', 'Research notes', 'Ops and deploys', 'Customer follow-ups']
const many = {
  sessions: [...panes, ...stacks.slice(1).map((name, i) => pane(`%${i + 20}`, `${name} tab`, { group: `g${i + 1}` })), pane('%40', 'Loose end')],
  default_thread: 't1', groups: { $1: stacks.map((name, i) => ({ id: `g${i}`, name, project: '' })) },
}
const few = { sessions: [pane('%1', 'Deploy fix'), pane('%2', 'Docs pass'), pane('%3', 'Review', { agent: 'codex' })], default_thread: 't1' }
let sessions = many
const fixture = {
  'autonomy/review': emptyApiFixtures['autonomy/review'],
  reminders: emptyApiFixtures.reminders,
  undo: emptyApiFixtures.undo,
  chat: { messages: [], busy: false, thread: 't1', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null },
  footer: { observed: true, model: 'Opus 5.5', mode: 'default', notices: [] },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, stream: {}, 'codex-runs': { pane: '%1', running: 0, runs: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] }, usage: { claude: null, codex: null }, 'work/board': { projects: [], items: [] },
}

async function main() {
  let browser, page, server, failed = 0
  const pageErrors = []
  const check = (name, ok, why = '') => { if (ok) console.log(`ok ${name}`); else { failed++; console.log(`FAIL ${name} ${why}`) } }
  try {
    await fs.mkdir(SHOTS, { recursive: true })
    server = http.createServer(async (req, res) => {
      const url = new URL(req.url, 'http://127.0.0.1')
      const file = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.resolve(DIST, '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
      if (!url.pathname.startsWith('/chat/') || url.pathname.endsWith('/sw.js') || !(file === path.join(DIST, 'index.html') || file.startsWith(DIST + path.sep))) { res.writeHead(404); res.end(); return }
      try {
        const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }
        const bytes = await fs.readFile(file)
        res.writeHead(200, { 'Content-Type': mime[path.extname(file)] || 'application/octet-stream', 'Cache-Control': 'no-store' }); res.end(bytes)
      } catch { res.writeHead(404); res.end() }
    })
    await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
    const origin = `http://localhost:${server.address().port}`
    browser = await getBrowser()
    const context = browser.contexts()[0]
    if (!context || context.pages().length >= 3) throw new Error('Shared browser has no context or already has three tabs')
    page = await context.newPage()
    page.setDefaultTimeout(10000)
    page.on('pageerror', error => pageErrors.push(error.stack))
    if (process.env.DEBUG) page.on('console', message => { if (message.type() === 'error') console.log('console:', message.text().slice(0, 600)) })
    await page.routeWebSocket('**/*', socket => socket.close())
    const prefs = prefsStore()
    await page.route('**/*', async route => {
      const url = new URL(route.request().url())
      if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        if (endpoint === 'prefs') return route.fulfill({ json: route.request().method() === 'GET' ? prefs.get() : prefs.post(route.request().postDataJSON()) })
        if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
        if (endpoint.startsWith('chat')) return route.fulfill({ json: fixture.chat })
        if (endpoint === 'sessions') return route.fulfill({ json: sessions })
        return route.fulfill({ json: fixture[endpoint] || {} })
      }
      // The shared browser may run on another host: serve dist from here, not through the local server.
      if (url.origin === origin && url.pathname.startsWith('/chat/')) {
        const file = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.resolve(DIST, '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
        if (!(file === path.join(DIST, 'index.html') || file.startsWith(DIST + path.sep))) return route.fulfill({ status: 404, body: '' })
        const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }
        try { return route.fulfill({ status: 200, contentType: mime[path.extname(file)] || 'application/octet-stream', body: await fs.readFile(file) }) } catch { return route.fulfill({ status: 404, body: '' }) }
      }
      return route.abort('blockedbyclient')
    })
    await page.addInitScript(() => {
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('off'))
      localStorage.clear()
      indexedDB.deleteDatabase('tether-prefs')
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tether.openStacks.$1', JSON.stringify(['g0']))
      const off = new URL(location.href).searchParams.has('off')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ theme: 'system', voiceOff: true, voiceSound: false, tabFit: 'scroll', ...off ? { headerSwipe: false } : {} }))
      // Keep real browser wheel input. Only the gesture time read by the app is controlled.
      window.__wheelTime = 0
      addEventListener('wheel', event => {
        window.__wheelTime += 16
        Object.defineProperty(event, 'timeStamp', { value: window.__wheelTime })
      }, { capture: true, passive: true })
      // Bubble phase on window: runs after the panel's listener, so defaultPrevented shows its decision.
      window.__wheels = []
      addEventListener('wheel', event => window.__wheels.push(event.defaultPrevented), { passive: true })
    })
    const DESKTOP = '.app-shell.with-rail', PHONE = '.app-shell.phone-tabs'
    const DESKTOP_TITLE = `${DESKTOP} .workspace-slot-tools .chat-title`
    const PHONE_TITLE = `${PHONE} .chat-header .chat-title`
    const TABS = '.workspace-tabs > .pane-tabs', PILL = '.workspace-tabs .stack-pill[data-group-drop=g0]'
    const selected = () => page.locator('[role="tab"][aria-selected="true"]').first().getAttribute('data-pane')
    const current = () => page.locator('.workspace-tabs .tab-stack:has([role=tab][aria-selected=true]) .group-name').textContent()
    const finger = [2, 6, 14, 26, 38, 44, 40, 30, 26, 22, 18, 15, 12, 10, 8, 6, 5, 4, 3, 2, 1]
    const total = finger.reduce((sum, dx) => sum + dx, 0)
    const sendWheels = async (at, deltasX, dy = 0) => {
      await page.mouse.move(at.x, at.y)
      await page.evaluate(() => {
        window.__wheels = []
        // Start beyond the previous gesture and its saved glide target.
        window.__wheelTime += 500
      })
      for (const dx of deltasX) await page.mouse.wheel(dx, dy)
      await page.waitForFunction(count => window.__wheels.length === count, deltasX.length)
      return page.evaluate(() => window.__wheels)
    }
    const swipe = (sign, at) => sendWheels(at, finger.map(dx => sign * dx))
    const box = selector => page.locator(selector).first().boundingBox()
    const scrolled = selector => page.locator(selector).first().evaluate(element => element.scrollLeft)
    const setScroll = (selector, left) => page.locator(selector).first().evaluate((element, value) => { element.scrollLeft = value === 'end' ? element.scrollWidth : value }, left)
    const waitForScroll = expected => page.waitForFunction(({ selector, expected }) =>
      Math.abs(document.querySelector(selector).scrollLeft - expected) <= 1, { selector: TABS, expected })
    const open = async (width, query = '') => {
      await page.setViewportSize({ width, height: 800 })
      await page.goto(`${origin}/chat/?session=%252${query}`, { waitUntil: 'load' })
      const shell = width >= 900 ? DESKTOP : PHONE
      await page.locator(`${shell} [role="tab"][data-pane="%2"][aria-selected="true"]`).waitFor()
    }
    const all = list => list.length === finger.length && list.every(Boolean)
    const none = list => list.length > 0 && list.every(value => !value)

    await open(1280)
    await page.locator(PILL).waitFor()
    check('desktop layout', await page.evaluate(() => matchMedia('(min-width: 900px) and (hover: hover) and (pointer: fine)').matches))
    check('the strip overflows at 1280 px', await page.locator(TABS).evaluate(el => el.scrollWidth > el.clientWidth + 100))
    check('the strip stops at its ends (overscroll-behavior-x: contain)', await page.locator(TABS).evaluate(el => getComputedStyle(el).overscrollBehaviorX === 'contain'))
    let tabs = await box(TABS)
    const pill = await box(PILL)
    const x = 640
    // 1. Over the tab strip: it scrolls natively; no tab switch.
    await setScroll(TABS, 0)
    let wheels = await swipe(1, { x, y: tabs.y + tabs.height / 2 })
    await waitForScroll(total)
    const left = await scrolled(TABS)
    check('tab strip: a swipe left scrolls it', left > 100, String(left))
    check('tab strip: no tab switch, events go to the native scroll', await selected() === '%2' && none(wheels), `${await selected()} ${JSON.stringify(wheels)}`)
    await page.screenshot({ path: path.join(SHOTS, 'strip-scroll-tabs-1280.png') })
    wheels = await swipe(-1, { x, y: tabs.y + tabs.height / 2 })
    await waitForScroll(0)
    check('tab strip: a swipe right scrolls it back', await scrolled(TABS) < left && await selected() === '%2', String(await scrolled(TABS)))
    // 2. A stack pill sits in the scrollable tab strip.
    const stack = await current()
    await setScroll(TABS, 0)
    const overPill = { x: pill.x + pill.width / 2, y: pill.y + pill.height / 2 }
    wheels = await swipe(1, overPill)
    await waitForScroll(total)
    check('stack pill: the native swipe scrolls without opening or switching', await scrolled(TABS) > 100 && none(wheels) && await current() === stack && await selected() === '%2')
    await page.screenshot({ path: path.join(SHOTS, 'strip-scroll-stacks-1280.png') })
    // 3. The band just left of the strip uses the same wheel handler.
    await setScroll(TABS, 0)
    wheels = await swipe(1, { x: tabs.x - 6, y: tabs.y + tabs.height / 2 })
    check('band beside tabs: scrolls the strip 1:1 and cancels navigation', Math.abs(await scrolled(TABS) - total) <= 1 && all(wheels))
    await setScroll(TABS, 0)
    wheels = await swipe(1, { x, y: tabs.y + tabs.height + 4 })
    check('tools below the strip: cancels navigation without scrolling the strip', all(wheels) && await scrolled(TABS) === 0)
    check('the chat has no wheel listener of the header swipe', await page.evaluate(() => {
      const scroll = document.querySelector('.chat-scroll'), event = new WheelEvent('wheel', { deltaX: 40, bubbles: true, cancelable: true })
      scroll.dispatchEvent(event)
      return !event.defaultPrevented
    }))
    // 4. At the strip's end: the swipe stops there, cancelled.
    await setScroll(TABS, 'end')
    const end = await scrolled(TABS)
    wheels = await swipe(1, { x, y: tabs.y + tabs.height / 2 })
    check('at the end of the tab strip: no Back (cancelled), no tab switch', all(wheels) && await scrolled(TABS) === end && await selected() === '%2', JSON.stringify(wheels))
    await setScroll(TABS, 0)
    wheels = await swipe(-1, overPill)
    check('over the stack pill at the start: no Forward (cancelled)', all(wheels) && await scrolled(TABS) === 0, JSON.stringify(wheels))
    // 5. The title row outside the zone: cancelled, nothing moves. The chat: B81.
    const title = await box(DESKTOP_TITLE)
    wheels = await swipe(1, { x: title.x + title.width / 2, y: title.y + title.height / 2 })
    check('title row: no Back/Forward (cancelled), no tab switch', all(wheels) && await selected() === '%2', JSON.stringify(wheels))
    await page.screenshot({ path: path.join(SHOTS, 'strip-scroll-title-1280.png') })
    wheels = await swipe(1, await box('.chat-scroll').then(b => ({ x: b.x + b.width / 2, y: b.y + b.height / 2 })))
    check('chat: the swipe passes to the browser (B81 Back/Forward)', none(wheels), JSON.stringify(wheels))
    // 6. A mouse wheel (vertical) over a strip scrolls it sideways and glides; no tab switch. Up scrolls back.
    const notches = async (dy, count, at, expected) => {
      const decisions = await sendWheels(at, Array(count).fill(0), dy)
      if (expected !== undefined) await waitForScroll(expected)
      return decisions
    }
    await setScroll(TABS, 0)
    wheels = await notches(100, 3, { x, y: tabs.y + tabs.height / 2 }, 300)
    check('mouse wheel down over the tab strip: scrolls it right, cancelled, no tab switch', await scrolled(TABS) >= 250 && wheels.every(Boolean) && await selected() === '%2', `${await scrolled(TABS)} ${JSON.stringify(wheels)}`)
    const right = await scrolled(TABS)
    await notches(-100, 1, { x, y: tabs.y + tabs.height / 2 }, right - 100)
    check('mouse wheel up over the tab strip: scrolls it back left', Math.abs(await scrolled(TABS) - (right - 100)) <= 2, `${right} -> ${await scrolled(TABS)}`)
    await setScroll(TABS, 0)
    await notches(100, 2, overPill, 200)
    check('mouse wheel over the stack pill: scrolls tabs right', await scrolled(TABS) >= 150, String(await scrolled(TABS)))
    await setScroll(TABS, 0)
    wheels = await notches(100, 1, { x: title.x + title.width / 2, y: title.y + title.height / 2 })
    check('mouse wheel over the title row: passes, no strip scroll', wheels.length > 0 && wheels.every(v => !v) && await scrolled(TABS) === 0, JSON.stringify(wheels))
    // 7. A strip that does not overflow (three tabs, no stacks): a swipe does nothing, cancelled.
    sessions = few
    await open(1280)
    tabs = await box(TABS)
    const extra = await page.locator(TABS).evaluate(el => el.scrollWidth - el.clientWidth)
    check('few tabs: the strip does not overflow', extra === 0, `${extra}px outside the strip`)
    wheels = await swipe(1, { x, y: tabs.y + tabs.height / 2 })
    check('strip without overflow: no Back (cancelled), no tab switch', all(wheels) && await selected() === '%2', JSON.stringify(wheels))
    sessions = many
    // 8. The setting off: the header behaves like the rest of the page.
    await open(1280, '&off')
    tabs = await box(TABS)
    check('setting off: no overscroll contain on the strips', await page.evaluate(s => getComputedStyle(document.querySelector(s)).overscrollBehaviorX, TABS) === 'auto')
    await setScroll(TABS, 'end')
    wheels = await swipe(1, { x, y: tabs.y + tabs.height / 2 })
    check('setting off: at the strip end the swipe passes (Back/Forward)', none(wheels) && await selected() === '%2', JSON.stringify(wheels))
    wheels = await swipe(1, { x, y: tabs.y + tabs.height + 8 })
    check('setting off: the band passes too', none(wheels), JSON.stringify(wheels))
    // 9. The setting: on by default, a labelled switch in Settings › Sidebar & chat that works with the keyboard at 320 px.
    await open(1280)
    await page.locator('button[aria-label="Settings"]').first().click()
    await page.getByLabel('Search settings').fill('swipe')
    const toggle = page.getByRole('switch', { name: /Swipe on the tab bar scrolls it/ })
    check('settings: the switch is on by default', await toggle.isChecked())
    await page.setViewportSize({ width: 320, height: 700 })
    await page.locator(PHONE).waitFor()
    await toggle.waitFor()
    const size = await toggle.boundingBox()
    check('settings 320 px: the switch is visible, at least 24 px, no horizontal scroll', size && size.width >= 24 && size.height >= 24 && size.x + size.width <= 320 && !(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)), JSON.stringify(size))
    await page.screenshot({ path: path.join(SHOTS, 'settings-320.png') })
    await toggle.focus()
    await page.keyboard.press('Space')
    const { prefs: saved } = await prefsSettled(page, { prefs: { headerSwipe: false } })
    check('settings: Space turns it off and saves it on this device (same key: headerSwipe)', !(await toggle.isChecked()) && saved.headerSwipe === false)
    await page.getByRole('button', { name: 'Close settings', exact: true }).click()
    await page.setViewportSize({ width: 1280, height: 800 })
    // B700: wait on the desktop shell's title, never on any '.chat-header .chat-title'. Right after the resize the
    // phone title is still mounted; React swaps it for the desktop one about 250 ms later, and a box read on the
    // phone node then returns null.
    await page.locator(DESKTOP_TITLE).waitFor()
    const t2 = await box(DESKTOP_TITLE)
    wheels = await swipe(1, { x: t2.x + t2.width / 2, y: t2.y + t2.height / 2 })
    check('settings: after the switch is off, the title-row swipe passes through', none(wheels), JSON.stringify(wheels))
    // 10. Phone width: no change.
    await open(390)
    const t3 = await box(PHONE_TITLE)
    wheels = await swipe(1, { x: t3.x + t3.width / 2, y: t3.y + t3.height / 2 })
    check('phone width: no change', await selected() === '%2' && none(wheels), JSON.stringify(wheels))
    // 11. B147: a press on the add button, or a gap of the strip, is not a tab drag. The chat panel
    // around the strip also has data-pane; a move after the press must not drag the whole panel.
    sessions = few
    await open(1280)
    const add = await box('.workspace-tabs > .tab-add')
    const panelMoved = () => page.evaluate(() => { const p = document.querySelector('.chat-panel'); return p.style.transform || getComputedStyle(p).transform !== 'none' ? p.style.transform || getComputedStyle(p).transform : '' })
    await page.mouse.move(add.x + add.width / 2, add.y + add.height / 2)
    await page.mouse.down()
    await page.mouse.move(add.x + add.width / 2 - 40, add.y + add.height / 2, { steps: 4 })
    const pressMove = await panelMoved()
    await page.mouse.up()
    check('press on + and move 40 px: the chat panel does not move', !pressMove && !(await page.locator('.pane-tabs .dragging').count()), pressMove)
    const gap = { x: add.x + add.width + 12, y: add.y + add.height / 2 }
    const gapOk = await page.evaluate(({ x, y }) => document.elementFromPoint(x, y)?.matches('.workspace-tabs'), gap)
    await page.mouse.move(gap.x, gap.y)
    await page.mouse.down()
    await page.mouse.move(gap.x - 60, gap.y, { steps: 4 })
    const gapMove = await panelMoved()
    await page.mouse.up()
    check('press on an empty part of the strip and move 60 px: the chat panel does not move', gapOk && !gapMove, `${gapOk} ${gapMove}`)
    await page.mouse.move(add.x + add.width / 2, add.y + add.height / 2)
    await page.mouse.down()
    await page.mouse.move(add.x + add.width / 2 - 10, add.y + add.height / 2, { steps: 2 })
    await page.mouse.move(add.x + add.width / 2, add.y + add.height / 2, { steps: 2 })
    await page.mouse.up()
    check('press on +, small move, release on +: the new-task popover opens', await page.locator('.workspace-tabs > .tab-add').getAttribute('aria-expanded') === 'true')
    await page.keyboard.press('Escape')
    sessions = many
    check('no page errors', !pageErrors.length, pageErrors.join('; '))
  } catch (error) {
    if (page) await page.screenshot({ path: path.join(SHOTS, 'error.png') }).catch(() => {})
    check('runner', false, error.stack + ' | ' + pageErrors.join('; '))
  } finally {
    if (page) await page.close().catch(() => {})
    if (browser) await browser.close().catch(() => {})
    if (server) { server.closeAllConnections(); await new Promise(resolve => server.close(resolve)) }
    console.log(`strip scroll: ${failed ? 'FAIL' : 'PASS'}`)
    if (failed) process.exitCode = 1
  }
}

main()
