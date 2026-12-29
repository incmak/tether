// B1546: the red "Not checked" callout has an "Ask to check" button that writes its items in the message box.
// Every callout has it where a message can be sent; a read-only chat has none. 320 px and 1280 px, light and dark.
// Run: cd ui && node test_not_checked_ui.cjs
const http = require('node:http')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, serveLocal, shotsDir, emptyApiFixtures, prefsStore } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = process.env.SHOTS && shotsDir('not-checked')
const sizes = [[320, 720], [1280, 900]]
const now = new Date().toISOString()

const older = `Compared the rules.

Not checked: rules 6 to 70, only **5** of them are done`
const latest = `The fix is live.

**Not checked:**
- whether an agent follows the \`new rule\` in a real chat
- a real grant on your signed-in browser after the update

What I need from you:

1. The next step:
   - A (recommended): continue.
   - B: pause.

Next: continue? Reply 1A.

Needs you: yes`
const wantLatest = 'Please check what you did not check:\n- whether an agent follows the new rule in a real chat\n- a real grant on your signed-in browser after the update'
const wantOlder = 'Please check what you did not check:\nrules 6 to 70, only 5 of them are done'

const messages = [
  { id: 'a1', role: 'assistant', text: older, time: now },
  { id: 'u1', role: 'user', text: 'ok, go on', time: now },
  { id: 'a2', role: 'assistant', text: latest, time: now },
]

const pane = { id: '%1', tmux_session: '$1', label: 'sample-app:0.1', pane_name: 'sample-app', agent: 'claude', dir: '/srv/project', state: 'Idle', writable: true, thread: 't%1', approval: null }
const fixture = {
  reminders: emptyApiFixtures.reminders,
  undo: { entries: [], next_undo: null, next_redo: null, next_undo_label: null, next_redo_label: null },
  sessions: { sessions: [pane], default_thread: 't%1' },
  chat: { messages, busy: false, thread: 't%1', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null },
  footer: { observed: true, model: 'Opus 5.5', mode: 'default', notices: [] }, subagents: { main: null, agents: [], tasks: [] },
  'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, stream: {}, 'codex-runs': { pane: '%1', running: 0, runs: [] },
  'autonomy/review': { due: false, reason: null, new: 0, disputed: 0, total: 0, last_review: 0, snoozed_until: 0, groups: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] }, usage: { claude: null, codex: null },
  'work/board': { revision: 1, projects: [], items: [], stages: [] }, 'push/config': { enabled: false },
}

async function main() {
  let browser, page, server, failed = 0
  const pageErrors = []
  const check = (name, ok, why = '') => { if (ok) console.log(`ok ${name}`); else { failed++; console.log(`FAIL ${name} ${why}`) } }
  try {
    if (SHOTS) await fs.mkdir(SHOTS, { recursive: true })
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
    const origin = `http://127.0.0.1:${server.address().port}`
    browser = await getBrowser()
    const context = browser.contexts()[0]
    page = await context.newPage()
    page.setDefaultTimeout(10000)
    page.on('pageerror', error => pageErrors.push(error.message))
    await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: 'dark' })
    await page.routeWebSocket('**/*', socket => socket.close())
    let prefs
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
      if (url.pathname.includes('/api/')) {
        const endpoint = url.pathname.split('/api/')[1]
        if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
        if (request.method() === 'POST' && endpoint === 'ui-usage') return route.fulfill({ json: { gen: '' } })
        if (request.method() !== 'GET') return route.fulfill({ json: {} })
        if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
        if (endpoint === 'files/check') return route.fulfill({ json: { open: [] } })
        return route.fulfill({ json: fixture[endpoint] || {} })
      }
      if (url.origin === origin && url.pathname.startsWith('/chat/')) return serveLocal(route)
      return route.abort('blockedbyclient')
    })
    await page.addInitScript(() => {
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('off'))
      localStorage.clear()
      indexedDB.deleteDatabase('tether-prefs')
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%1', theme: 'dark', voiceOff: true, voiceSound: false }))
    })
    const live = selector => page.locator(`${selector}:not([inert] *)`)

    for (const [width, height] of sizes) for (const theme of ['dark', 'light']) {
      const at = `${width}px ${theme}`
      prefs = prefsStore()
      pane.writable = fixture.chat.writable = true
      await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: theme })
      await page.setViewportSize({ width, height })
      await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
      await page.evaluate(theme => {
        const saved = JSON.parse(localStorage.getItem('tmux-chat.prefs.v1')); saved.theme = theme
        localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify(saved)); document.documentElement.dataset.theme = theme
      }, theme)
      const ask = id => live(`[data-msg-id="${id}"] .not-checked`).getByRole('button', { name: 'Ask to check', exact: true })
      await ask('a2').waitFor()
      check(`${at}: every callout has the button`, await ask('a1').count() === 1 && await ask('a2').count() === 1)
      const box = await ask('a2').boundingBox()
      check(`${at}: button height`, box.height >= (width <= 480 ? 44 : 32), `got ${box.height}`)
      const textarea = live('.composer textarea')
      await ask('a2').focus()
      await page.keyboard.press('Enter')
      check(`${at}: the keyboard writes the list`, await textarea.inputValue() === wantLatest, JSON.stringify(await textarea.inputValue()))
      await page.waitForFunction(() => document.activeElement?.matches('.composer textarea'))
      await ask('a2').click()
      check(`${at}: a second press adds nothing`, await textarea.inputValue() === wantLatest)
      // The button puts the caret at the end one frame later; a fill in that frame would add to the text.
      await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))
      await textarea.fill('1A')
      await ask('a1').click()
      check(`${at}: an existing draft stays`, await textarea.inputValue() === `1A\n${wantOlder}`, JSON.stringify(await textarea.inputValue()))
      const overflow = await live('[data-msg-id="a2"] .not-checked').evaluate(el => el.scrollWidth > el.clientWidth + 1)
      check(`${at}: no overflow`, !overflow)
      if (SHOTS) {
        await live('[data-msg-id="a2"] .not-checked').evaluate(el => el.scrollIntoView({ block: 'center' }))
        await page.screenshot({ path: path.join(SHOTS, `not-checked-${width}-${theme}.png`) })
      }
      pane.writable = fixture.chat.writable = false
      await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
      await live('[data-msg-id="a2"] .not-checked').waitFor()
      check(`${at}: read-only chat has no button`, await live('.not-checked-ask').count() === 0)
    }

    check('no page errors', pageErrors.length === 0, pageErrors.join('; '))
  } finally {
    if (page) await page.close().catch(() => {})
    // The browser goes first: server.close() waits for each socket that it still holds open.
    if (browser) await browser.close().catch(() => {})
    if (server) await new Promise(resolve => server.close(resolve))
  }
  if (failed) process.exit(1)
}

main().catch(error => { console.error(error); process.exit(1) })
