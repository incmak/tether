// Two Tether windows in one browser: each keeps its own layout and chat, also after a reload; a new
// window starts from the last layout, and Back does not undo that start (B1216). The strip's Saved layouts button opens the sheet. All API requests use fixtures.
const { strict: assert } = require('node:assert')
const path = require('node:path')
const { getBrowser, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const origin = 'http://127.0.0.1:5144'
const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const panes = ['Alpha', 'Beta', 'Gamma', 'Delta'].map((name, i) => ({ id: `%${i + 1}`, tmux_session: '$a', label: 'Session A', pane_name: name,
  agent: 'claude', state: 'Idle', dir: '/srv/fixture', thread: `thread-${i}`, writable: true }))
panes.push({ ...panes[0], id: '%5', tmux_session: '$b', label: 'Session B', pane_name: 'Epsilon', thread: 'thread-4' })
const layout = { id: 'c0c0c0c0c0c0', name: 'Old pair', created: 1, updated: 1, used: 1,
  snap: { desk: '$a', selected: '%2', count: 2, stack: false, panes: ['%2', '%9'], focus: 0 },
  tabs: [{ pane: '%2', name: 'Beta', dir: '/srv/fixture', thread: 'thread-1', session: '$a', agent: 'claude' },
    { pane: '%9', name: 'Omega', dir: '/srv/gone', thread: 'thread-gone', session: '$a', agent: 'claude' }] }

async function main() {
  const browser = await getBrowser()
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, serviceWorkers: 'block' })
  const prefs = prefsStore(), errors = []
  // hold: a promise that the first prefs replies wait for.
  const openWindow = async (from = context, store = prefs, hold = null, cached = {}) => {
    const page = await from.newPage()
    page.setDefaultTimeout(15000)
    page.on('pageerror', error => errors.push(error.message))
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
      if (url.pathname.includes('/api/')) {
        const endpoint = url.pathname.split('/api/')[1]
        if (endpoint === 'prefs') {
          await hold
          return route.fulfill({ json: request.method() === 'GET' ? store.get() : store.post(request.postDataJSON()) })
        }
        if (endpoint === 'saved-layouts') { return route.fulfill({ json: { layouts: [layout] } }) }
        if (request.method() !== 'GET') return route.fulfill({ json: { ok: true } })
        if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
        const pane = panes.find(item => item.id === url.searchParams.get('session')) || panes[0]
        const fixtures = {
          'autonomy/review': emptyApiFixtures['autonomy/review'], reminders: emptyApiFixtures.reminders, undo: emptyApiFixtures.undo,
          sessions: { sessions: panes, default_thread: panes[0].thread },
          chat: { messages: [], earlier: 0, limit: 40, session: pane.id, thread: pane.thread, agent: pane.agent, state: 'Idle', writable: true },
          footer: { observed: true }, host: { name: 'Fixture' },
          'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
          catalog: { commands: [], plugins: [], mcp: [] }, usage: { claude: null, codex: null },
          subagents: { main: {}, agents: [], tasks: [] }, 'codex-runs': { runs: [] },
          'browser/agents': { enabled: false, agents: [], asks: [] },
          'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
          'work/board': { revision: 1, projects: [], items: [], stages: [] },
        }
        return route.fulfill({ json: fixtures[endpoint] || {} })
      }
      if (url.origin === origin && url.pathname.startsWith('/chat/') && request.method() === 'GET') {
        const file = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.resolve(DIST, '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
        if (file !== path.join(DIST, 'index.html') && !file.startsWith(DIST + path.sep)) return route.fulfill({ status: 404, body: '' })
        return route.fulfill({ path: file, headers: { 'Cache-Control': 'no-store' } }).catch(() => route.fulfill({ status: 404, body: '' }))
      }
      return route.abort('blockedbyclient')
    })
    await page.addInitScript(cached => {
      if (!localStorage.getItem('tmux-chat.prefs.synced')) {
        localStorage.setItem('tmux-chat.prefs.synced', '1')
        localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%1', voiceOff: true, voiceSound: false, sideMode: 'sessions', recentMode: 'strip', recentStrip: true, theme: 'light',
          layout: { desktop: { sidebar: true, inbox: false }, active: '$a', desks: { $a: { count: 2, panes: ['%1', '%2'], focus: 0 } } }, ...cached }))
      }
      navigator.serviceWorker.register = () => Promise.reject(new Error('Fixture disables service workers'))
    }, cached)
    await page.goto(origin + '/chat/', { waitUntil: 'domcontentloaded', timeout: 45000 })
    await page.locator('.slot').first().waitFor()
    return page
  }
  const read = () => [...document.querySelectorAll('.slot:not([hidden]) .chat-header h1')].map(el => el.innerText).join('|')
  const settle = async (page, want, why) => {
    await page.waitForFunction(`(${read})() === ${JSON.stringify(want)}`, undefined, { timeout: 6000 }).catch(() => {})
    assert.equal(await page.evaluate(read), want, why)
  }
  const choose = (page, name) => page.locator('.recent-tabs-row').getByRole('group', { name: 'Layout choices' }).getByRole('button', { name, exact: true }).click()
  // The shared copy on the server holds the last layout of any window.
  const stored = async want => {
    const shown = () => { const desk = prefs.get().prefs.layout?.desks?.$a; return desk?.panes?.slice(0, desk.count) }
    for (let i = 0; i < 80 && String(shown()) !== String(want); i++) await new Promise(done => setTimeout(done, 100))
    assert.deepEqual(shown(), want)
  }
  const layoutNames = page => page.locator('.recent-tabs-row .layout-switch button').evaluateAll(all => all.map(el => el.getAttribute('aria-label')))
  try {
    const a = await openWindow(), b = await openWindow()
    await settle(a, 'Alpha|Beta'); await settle(b, 'Alpha|Beta')
    const names = await layoutNames(a)

    // A goes to one pane. B gets the write (the server has it, and B pulls on focus) and must not move.
    await a.bringToFront()
    await choose(a, names[0])
    await settle(a, 'Alpha')
    await stored(['%1'])
    await b.bringToFront()
    await b.evaluate(() => { window.dispatchEvent(new Event('focus')); document.dispatchEvent(new Event('visibilitychange')) })
    await b.waitForTimeout(1500)
    await settle(b, 'Alpha|Beta', 'the other window keeps its layout')

    assert.equal(names.length, 6)
    assert.equal(names.at(-1), 'Saved layouts')
    // B opens a saved layout from the strip button; its closed tab drops out. A stays.
    await choose(b, 'Saved layouts')
    const sheet = b.locator('dialog.saved-layouts-sheet')
    await sheet.getByText('Omega (closed)').waitFor()
    if (process.env.SHOTS) await b.screenshot({ path: path.join(process.env.SHOTS, 'saved-sheet-1280.png') })
    await sheet.getByRole('button', { name: 'Open Old pair: 1 of 2 tabs open' }).click()
    await settle(b, 'Beta')
    await stored(['%2'])
    await a.bringToFront()
    await a.waitForTimeout(1500)
    await settle(a, 'Alpha')

    // Each window comes back as it was, though the shared copy holds the other one's layout.
    await a.reload({ waitUntil: 'domcontentloaded' })
    await a.locator('.slot').first().waitFor()
    await settle(a, 'Alpha', 'reload keeps the own layout')
    await a.waitForTimeout(1000)
    await settle(a, 'Alpha')
    if (process.env.SHOTS) await a.screenshot({ path: path.join(process.env.SHOTS, 'window-a-1280.png') })

    const c = await openWindow()
    await settle(c, 'Beta', 'a new window starts from the last layout')

    await context.close()  // The shared browser allows 3 tabs.

    // B1216: the cache of a new window is behind the server, and its sessions load before the first prefs reply.
    const desk = shown => ({ desktop: { sidebar: true, inbox: false }, active: '$a', desks: { $a: { count: shown.length, panes: shown, focus: 0 } } })
    for (const [name, shown, want] of [['fewer windows', ['%1'], 'Alpha'], ['another tab in window 2', ['%1', '%3'], 'Alpha|Gamma']]) {
      const other = await browser.newContext({ viewport: { width: 1280, height: 800 }, serviceWorkers: 'block' })
      try {
        let reply
        const late = await openWindow(other, prefsStore({ prefs: { layout: desk(shown) }, version: 5 }), new Promise(done => { reply = done }))
        await settle(late, 'Alpha|Beta', 'the cached layout shows first')
        reply()
        await settle(late, want, 'the server layout replaces it')
        const back = late.getByRole('button', { name: 'Back', exact: true })
        assert.equal(await back.isEnabled(), false, `${name}: Back has nothing to undo`)
        // A real change after it is a step, and Back returns to the server's layout, not to the cached one.
        await choose(late, names[shown.length === 1 ? 1 : 0])
        await late.waitForFunction(`(${read})() !== ${JSON.stringify(want)}`)
        await back.click()
        await settle(late, want, `${name}: Back undoes the real change only`)
        assert.equal(await back.isEnabled(), false, `${name}: no step is left`)
      } finally { await other.close() }
    }
    // The selected tab is a guest in session A's layout, and the server's layout no longer has it: session B's layout shows.
    const guest = await browser.newContext({ viewport: { width: 1280, height: 800 }, serviceWorkers: 'block' })
    try {
      let reply
      const cached = desk(['%1', '%5'])
      Object.assign(cached.desks.$a, { guests: ['%5'], focus: 1 })
      const page = await openWindow(guest, prefsStore({ prefs: { layout: desk(['%1']) }, version: 5 }), new Promise(done => { reply = done }), { selected: '%5', layout: cached })
      await settle(page, 'Alpha|Epsilon')
      await page.locator('.slot').nth(1).locator('.composer textarea').click()  // Browser entries need a user action on the page.
      await settle(page, 'Alpha|Epsilon')
      assert.equal(await page.evaluate(() => navigator.userActivation.hasBeenActive), true)
      reply()
      await settle(page, 'Epsilon', 'the server layout replaces it')
      assert.equal(await page.getByRole('button', { name: 'Back', exact: true }).isEnabled(), false, 'guest removed: Back has nothing to undo')
    } finally { await guest.close() }
    // A change made before the first reply is the person's own: it stays, and Back undoes it.
    const early = await browser.newContext({ viewport: { width: 1280, height: 800 }, serviceWorkers: 'block' })
    try {
      let reply
      const page = await openWindow(early, prefsStore({ prefs: { layout: desk(['%1', '%3']) }, version: 5 }), new Promise(done => { reply = done }))
      await settle(page, 'Alpha|Beta')
      await choose(page, names[0])
      await settle(page, 'Alpha')
      reply()
      await page.waitForTimeout(1500)
      await settle(page, 'Alpha', 'the early change stays')
      await page.getByRole('button', { name: 'Back', exact: true }).click()
      await settle(page, 'Alpha|Beta', 'Back undoes the early change')
    } finally { await early.close() }
    assert.deepEqual(errors, [])
    console.log('ok window layouts')
  } finally { await context.close(); await browser.close() }
}
main().catch(error => { console.error(error); process.exit(1) })
