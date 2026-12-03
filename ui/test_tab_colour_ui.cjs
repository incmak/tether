// Fixture-only regression: a tab's colour (tab menu › colour swatches, prefs.colors) shows on the tab itself, not only
// in the sidebar. Phone tab row (Chat.tsx) and desktop workspace tab row (App.tsx) both draw a dot after the name.
// The stacked case copies the reported phone screen: a stack row, a coordinator tab and a long name.
const assert = require('node:assert/strict')
const http = require('node:http')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, serveLocal, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const COLOURS = { '%1': 'red', '%2': 'blue' }
const RGB = { red: 'rgb(229, 72, 77)', blue: 'rgb(0, 144, 255)' }  // --tag-red and --tag-blue in App.css

const panes = ['A long first tab name that has to shrink', 'Second', 'Third'].map((label, i) => ({
  id: '%' + (i + 1), tmux_session: '$1', label, pane_name: label, agent: 'claude', dir: '/srv/project',
  state: 'Idle', writable: true, thread: 't' + (i + 1), approval: null,
}))
const messages = Array.from({ length: 40 }, (_, i) => ({
  id: 'm' + i, role: i % 2 ? 'assistant' : 'user', text: `Message ${i}. Long enough to wrap and to make the chat scroll past the window.`, time: '2026-12-03T08:00:00Z',
}))
// The same three tabs in the stack "Parent of all", and a second stack; tab %1 is a coordinator, as on the reported screen.
const stacked = {
  sessions: [...panes.map(item => ({ ...item, group: 'parent', ...item.id === '%1' ? { coordinator: true } : {} })),
    { ...panes[2], id: '%4', label: 'Fix stuff', pane_name: 'Fix stuff', thread: 't4', group: 'fix' }],
  default_thread: 't1', groups: { $1: [{ id: 'parent', name: 'Parent of all', project: '' }, { id: 'fix', name: 'Fix stuff', project: '' }] },
}
const fixture = {
  'autonomy/review': emptyApiFixtures['autonomy/review'],
  sessions: { sessions: panes, default_thread: 't1' },
  chat: { messages, busy: false, thread: 't1', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null },
  footer: { observed: true, model: 'Claude', mode: 'default', notices: [] },
  'projects/marks': {}, 'projects/backlog': { text: '' },
  'work/board': { revision: 1, projects: [], items: [], stages: [] }, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, 'codex-runs': { pane: '%1', running: 0, runs: [] },
  undo: emptyApiFixtures.undo, 'browser/agents': { enabled: false, available: false, agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  usage: { claude: null, codex: null }, reminders: emptyApiFixtures.reminders,
  feedback: { ratings: {} }, subagents: { main: {}, agents: [], tasks: [] },
}

async function openPage(page, origin, sessions) {
  page.setDefaultTimeout(10000)
  await page.routeWebSocket('**/*', socket => socket.close())
  const prefs = prefsStore({ prefs: { colors: COLOURS, theme: 'light' } })
  await page.route('**/*', route => {
    const request = route.request(), url = new URL(request.url())
    if (url.origin !== origin) return route.abort()
    if (url.pathname.startsWith('/mobile/api/')) {
      const endpoint = url.pathname.slice('/mobile/api/'.length)
      if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
      if (endpoint === 'stream') return route.fulfill({ status: 204 })
      if (request.method() !== 'GET') return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: endpoint === 'sessions' ? sessions : fixture[endpoint] || {} })
    }
    return serveLocal(route)
  })
  await page.addInitScript(() => {
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%1', theme: 'light', voiceOff: true, agentBubble: false }))
  })
  await page.goto(`${origin}/chat/?session=%251`)
  await page.locator('[role="tab"][data-pane="%1"]:visible').first().waitFor()
}

// What each tab shows: its dot, the dot's colour and box, the tab's box and its accessible name.
const readTabs = page => page.evaluate(() => [...document.querySelectorAll('[role="tab"][data-pane]')].filter(tab => tab.checkVisibility()).map(tab => {
  const dot = tab.querySelector('.tag-dot'), box = tab.getBoundingClientRect(), row = tab.closest('.workspace') ? 'workspace' : 'chat'
  const dotBox = dot?.getBoundingClientRect()
  return { id: tab.dataset.pane, row, label: tab.getAttribute('aria-label'), dot: dot ? getComputedStyle(dot).backgroundColor : null,
    inside: dotBox ? dotBox.width >= 6 && dotBox.left >= box.left && dotBox.right <= box.right + 0.5 && dotBox.top >= box.top && dotBox.bottom <= box.bottom : null,
    exposed: dotBox ? tab.contains(document.elementFromPoint(dotBox.left + dotBox.width / 2, dotBox.top + dotBox.height / 2)) : null }
}))

async function main() {
  await fs.access(path.join(DIST, 'index.html'))
  const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml' }
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, 'http://127.0.0.1')
    try {
      if (req.method !== 'GET' || !url.pathname.startsWith('/chat/') || url.pathname === '/chat/sw.js') throw new Error()
      const file = path.resolve(DIST, url.pathname === '/chat/' ? 'index.html' : '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
      if (!file.startsWith(DIST + path.sep)) throw new Error()
      const body = await fs.readFile(file)
      res.writeHead(200, { 'Content-Type': mime[path.extname(file)] || 'application/octet-stream' })
      res.end(body)
    } catch { res.writeHead(404); res.end() }
  })
  let browser
  try {
    await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
    const origin = `http://127.0.0.1:${server.address().port}`
    browser = await getBrowser({ local: true })
    for (const [width, height, touch, row, stack] of [[320, 640, true, 'chat'], [390, 844, true, 'chat'], [390, 844, true, 'chat', true], [1280, 800, false, 'workspace']]) {
      const context = await browser.newContext({ viewport: { width, height }, hasTouch: touch, isMobile: touch, serviceWorkers: 'block' })
      const page = await context.newPage()
      try {
        await openPage(page, origin, stack ? stacked : fixture.sessions)
        if (stack) await page.getByRole('button', { name: /Parent of all/ }).first().waitFor()
        await page.locator('[role="tab"][data-pane="%1"]:visible .tag-dot').first().waitFor()
        if (process.env.SHOTS) await page.screenshot({ path: path.join(process.env.SHOTS, `tab-colour-${width}${stack ? '-stack' : ''}.png`) })
        const tabs = await readTabs(page)
        const label = `${width} px${stack ? ' in a stack' : ''}`
        for (const id of ['%1', '%2', '%3']) {
          const tab = tabs.find(item => item.id === id)
          assert.ok(tab, `${label}: tab ${id} shows`)
          assert.equal(tab.row, row, `${label}: tab ${id} is in the ${row} tab row`)
          const colour = COLOURS[id]
          if (!colour) {
            assert.equal(tab.dot, null, `${label}: tab ${id} has no colour and no dot`)
            assert.ok(!/ color/.test(tab.label), `${label}: tab ${id} names no colour: ${tab.label}`)
            continue
          }
          assert.equal(tab.dot, RGB[colour], `${label}: tab ${id} dot is ${colour}`)
          assert.ok(tab.label.includes(`, ${colour} color`), `${label}: tab ${id} names its colour: ${tab.label}`)
          if (id === '%1') {  // the open tab with a long name: the name shrinks, the dot stays whole and on top
            assert.ok(tab.inside, `${label}: tab ${id} dot sits inside the tab`)
            assert.ok(tab.exposed, `${label}: tab ${id} dot is not covered`)
          }
        }
        console.log(`PASS ${label} (${row} row)`)
      } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' })
        await context.close()
      }
    }
  } finally {
    await browser?.close()
    if (server.listening) await new Promise(resolve => server.close(resolve))
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
