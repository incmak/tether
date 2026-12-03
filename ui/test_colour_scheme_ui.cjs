// Fixture-only regression: Settings › Colors must paint the built app. The build moves the app stylesheet to the end
// of <body> (vite.config.ts, body-stylesheet), so a scheme that only relied on coming later in <head> lost to it.
// Order to keep: app CSS < scheme < layout theme, in light, forced dark and system dark, Flat and Glass.
const assert = require('node:assert/strict')
const http = require('node:http')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, serveLocal, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
// The tokens each case expects, copied from src/schemes.ts and src/layouts.ts.
const EXPECT = {
  claude: { light: { accent: '#c96442', surface: '#fcfbf8' }, dark: { accent: '#c96442', surface: '#30302c' } },
  fjord: { light: { accent: '#4c6f9c', surface: '#fafbfd' }, dark: { accent: '#88c0d0', surface: '#2c323e' } },
  sage: { light: { accent: '#4a7550', surface: '#fbfcf9' }, dark: { accent: '#8fbf8c', surface: '#272c27' } },
}
const ISLANDS = { accent: '#a78bfa', surface: '#181434' }

const panes = ['One', 'Two'].map((label, i) => ({
  id: '%' + (i + 1), tmux_session: '$1', label, pane_name: label, agent: 'claude', dir: '/srv/project',
  state: 'Idle', writable: true, thread: 't' + (i + 1), approval: null,
}))
const fixture = {
  'autonomy/review': emptyApiFixtures['autonomy/review'],
  sessions: { sessions: panes, default_thread: 't1' },
  chat: { messages: [{ id: 'm1', role: 'assistant', text: 'Fixture reply.', time: '2026-12-03T08:00:00Z' }], busy: false, thread: 't1', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null },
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

async function openPage(page, origin, { scheme, theme, look }) {
  page.setDefaultTimeout(10000)
  await page.routeWebSocket('**/*', socket => socket.close())
  const prefs = prefsStore({ prefs: { scheme, theme } })
  await page.route('**/*', route => {
    const request = route.request(), url = new URL(request.url())
    if (url.origin !== origin) return route.abort()
    if (url.pathname.startsWith('/mobile/api/')) {
      const endpoint = url.pathname.slice('/mobile/api/'.length)
      if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
      if (endpoint === 'stream') return route.fulfill({ status: 204 })
      if (request.method() !== 'GET') return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: fixture[endpoint] || {} })
    }
    return serveLocal(route)
  })
  await page.addInitScript(({ scheme, theme, look }) => {
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%1', scheme, theme, look, voiceOff: true, agentBubble: false }))
  }, { scheme, theme, look })
  await page.goto(`${origin}/chat/?session=%251`)
  await page.locator('.app-shell').first().waitFor()
  // The scheme and layout theme apply in a layout effect once the prefs load; wait for the tags, then read the tokens.
  if (scheme !== 'claude') await page.waitForFunction(() => !!document.getElementById('tether-scheme'))
  if (look?.layout === 'islands') await page.waitForFunction(() => !!document.getElementById('tether-layout-theme'))
  // The app stylesheet must have loaded, or the check would pass on an unstyled page.
  await page.waitForFunction(() => getComputedStyle(document.body).margin === '0px')
  return prefs
}

const tokens = page => page.evaluate(() => {
  const read = element => { const style = getComputedStyle(element); return { accent: style.getPropertyValue('--accent').trim().toLowerCase(), surface: style.getPropertyValue('--surface').trim().toLowerCase() } }
  return { root: read(document.documentElement), shell: read(document.querySelector('.app-shell')), stylesheetInBody: !!document.querySelector('body > link[rel="stylesheet"]') }
})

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
  const flat = { layout: 'classic', surface: 'flat', backdrop: 'ember' }
  const glass = { layout: 'classic', surface: 'glass', backdrop: 'colour', fill: 0.8, blur: 24 }
  const cases = []
  for (const scheme of ['fjord', 'sage', 'claude']) {
    for (const [mode, theme, system] of [['light', 'light', 'light'], ['dark', 'dark', 'light'], ['dark', 'system', 'dark']]) {
      cases.push({ label: `${scheme} ${theme}${theme === 'system' ? ' (system dark)' : ''} flat`, scheme, theme, system, look: flat, want: EXPECT[scheme][mode] })
    }
  }
  for (const [theme, system, mode] of [['light', 'light', 'light'], ['system', 'dark', 'dark']]) {
    cases.push({ label: `fjord ${theme} glass colour`, scheme: 'fjord', theme, system, look: glass, want: EXPECT.fjord[mode] })
  }
  // A layout with its own colours wins over the scheme, in the mode it sets, whatever the system asks for.
  for (const system of ['light', 'dark']) {
    cases.push({ label: `fjord under Islands (system ${system})`, scheme: 'fjord', theme: 'system', system, look: { layout: 'islands', surface: 'flat', backdrop: 'ember' }, want: ISLANDS, desktop: true })
  }
  // A scheme chosen while a themed layout is on (here on another device, then synced) adds the scheme tag after the
  // layout's. The layout must still win.
  cases.push({ label: 'claude to fjord under Islands, scheme tag last', scheme: 'claude', pick: 'fjord', theme: 'system', system: 'light', look: { layout: 'islands', surface: 'flat', backdrop: 'ember' }, want: ISLANDS, desktop: true })
  let browser
  try {
    await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
    const origin = `http://127.0.0.1:${server.address().port}`
    browser = await getBrowser({ local: true })
    for (const item of cases) {
      const [width, height, touch] = item.desktop ? [1280, 900, false] : [390, 844, true]
      const context = await browser.newContext({ viewport: { width, height }, hasTouch: touch, isMobile: touch, serviceWorkers: 'block', colorScheme: item.system })
      const page = await context.newPage()
      try {
        const store = await openPage(page, origin, item)
        if (item.pick) {
          store.post({ changes: { scheme: item.pick } })
          await page.evaluate(() => window.dispatchEvent(new Event('tether-prefs-pull')))  // PREFS_PULL_EVENT in prefs.ts
          await page.waitForFunction(() => !!document.getElementById('tether-scheme'))
          const order = await page.evaluate(() => [...document.querySelectorAll('#tether-scheme, #tether-layout-theme')].map(tag => tag.id))
          assert.deepEqual(order, ['tether-layout-theme', 'tether-scheme'], `${item.label}: the scheme tag comes last, so only specificity keeps the layout on top`)
        }
        const seen = await tokens(page)
        assert.ok(seen.stylesheetInBody, `${item.label}: the build no longer puts the app stylesheet in <body>; keep this test meaningful`)
        assert.deepEqual(seen.root, item.want, `${item.label}: root tokens`)
        assert.deepEqual(seen.shell, item.want, `${item.label}: app shell tokens`)
        console.log(`PASS ${item.label}`)
      } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' })  // a prefetch still in flight must not fail after the case
        await context.close()
      }
    }
  } finally {
    await browser?.close()
    if (server.listening) await new Promise(resolve => server.close(resolve))
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
