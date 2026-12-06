// A tab clicked in the shared workspace tab row opens in the focused slot; a split with a guest of another session stays.
// Serve the build in ui/dist (or DIST) through request routes. Every API request uses fixtures.
const { strict: assert } = require('node:assert')
const { mkdirSync } = require('node:fs')
const path = require('node:path')
const { getBrowser, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const origin = 'http://127.0.0.1:5142'
const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
// Two sessions. The split shows Alpha (session A) and Gamma (session B, placed by the user as a guest).
const panes = [['Alpha', '$a'], ['Beta', '$a'], ['Gamma', '$b'], ['Delta', '$b']].map(([name, session], i) => ({ id: `%${i + 1}`, tmux_session: session,
  label: session === '$a' ? 'Session A' : 'Session B', pane_name: name, agent: 'claude', state: 'Idle', dir: '/srv/fixture', thread: `thread-${i}`, writable: true }))

async function main() {
  const browser = await getBrowser()
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, serviceWorkers: 'block' })
  try {
    const page = await context.newPage(), errors = [], writes = []
    page.setDefaultTimeout(15000)
    page.on('pageerror', error => errors.push(error.message))
    await page.routeWebSocket('**/*', socket => socket.close())
    const prefs = prefsStore()
    await page.route('**/*', route => {
      const request = route.request(), url = new URL(request.url())
      if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
      if (url.pathname.includes('/api/')) {
        const endpoint = url.pathname.split('/api/')[1]
        if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
        if (request.method() !== 'GET') { writes.push(endpoint); return route.fulfill({ json: { ok: true } }) }
        if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
        const pane = panes.find(item => item.id === url.searchParams.get('session')) || panes[0]
        const fixtures = {
          'autonomy/review': emptyApiFixtures['autonomy/review'],
          reminders: emptyApiFixtures.reminders,
          undo: emptyApiFixtures.undo,
          sessions: { sessions: panes, default_thread: panes[0].thread },
          chat: { messages: [], earlier: 0, limit: 40, session: pane.id, thread: pane.thread, agent: pane.agent, state: 'Idle', writable: true },
          footer: { observed: true }, host: { name: 'Fixture' },
          'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
          catalog: { commands: [], plugins: [], mcp: [] }, usage: { claude: null, codex: null },
          subagents: { main: {}, agents: [], tasks: [] }, 'codex-runs': { runs: [] },
          'browser/agents': { enabled: false, agents: [], asks: [] },
          'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
          'work/board': { revision: 1, projects: [], items: [], stages: [] },  // Home and the sidebar read the work board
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
    await page.addInitScript(() => {
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%1', voiceOff: true, voiceSound: false,
        layout: { desktop: { sidebar: false, inbox: false }, active: '$a', desks: { $a: { count: 2, panes: ['%1', '%3'], guests: ['%3'], focus: 0 } } },
      }))
      // Model a tablet with a trackpad. Keep the real width and reduced-motion queries.
      const media = window.matchMedia.bind(window)
      window.matchMedia = query => media(query === '(min-width: 900px) and (hover: hover) and (pointer: fine)' ? '(min-width: 900px)' : query)
      navigator.vibrate = ms => { window.vibrated = ms; return true }
      navigator.serviceWorker.register = () => Promise.reject(new Error('Fixture disables service workers'))
    })
    await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'domcontentloaded', timeout: 45000 })
    await page.locator('.slot').nth(1).waitFor()
    const labels = () => page.locator('.slot .chat-header h1').allInnerTexts()
    // One shared tab row above the slots (774bc045): the layout session's tabs, then the guests from other sessions.
    const row = page.locator('.desktop-top-tabs > .workspace-tabs')
    const tab = name => row.locator('[role="tab"]').filter({ hasText: name })
    const settle = want => page.waitForFunction(want => [...document.querySelectorAll('.slot .chat-header h1')].map(el => el.innerText).join('|') === want.join('|'), want)
    const focused = async slot => assert.equal(await page.locator(`.slot[data-slot="${slot}"].focused`).count(), 1, `Slot ${slot} has the focus`)
    const split = async () => assert.equal(await page.locator('.slot').count(), 2, 'The split stays')
    assert.deepEqual(await labels(), ['Alpha', 'Gamma'])
    assert.equal(await page.locator('.slots .pane-tabs').count(), 0, 'The slots have no tab strips of their own')
    assert.equal(await row.locator('.workspace-own-tabs [role="tab"]').count(), 2, 'The layout session has two tabs in the row')
    assert.equal(await row.locator('.workspace-guests [role="tab"]').filter({ hasText: 'Gamma' }).count(), 1, 'The guest has a tab in the row')
    await focused(0)

    // A tab of the layout session opens in the focused slot.
    await tab('Beta').click()
    await settle(['Beta', 'Gamma'])
    await split()
    await focused(0)
    console.log('Split: a tab of the layout session opens in the focused slot')

    // The guest tab of another session moves into the focused slot. It does not open its own session layout.
    await tab('Gamma').click()
    await settle(['Gamma', 'Beta'])
    await split()
    await focused(0)
    console.log('Split: the guest tab moves into the focused slot; the layout stays')

    // Focus the second slot: the next tab opens there, and the first slot keeps the guest.
    await page.locator('.slot[data-slot="1"] .slot-badge').click()
    await focused(1)
    await tab('Alpha').click()
    await settle(['Gamma', 'Alpha'])
    await split()
    await focused(1)
    console.log('Split: the slots stay after each tab click')
    assert.deepEqual(errors, [])
  } finally {
    await context.close()
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
