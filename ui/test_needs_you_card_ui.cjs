// Active "What I need from you:" callout in the latest unanswered assistant turn (NeedsYouCard.tsx).
// Earlier turns stay plain unboxed prose. Exercises option selection and Reply shortcut into the composer
// against an existing UI build at 320 px and 1280 px. Run: cd ui && node test_needs_you_card_ui.cjs
const http = require('node:http')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, serveLocal, shotsDir, emptyApiFixtures, prefsStore } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = process.env.SHOTS && shotsDir('needs-you-card')
const sizes = [[320, 720], [1280, 900]]
const now = new Date().toISOString()

const olderAsk = `Earlier status update.

What I need from you:

1. TASK-1412 (Auto Tag makes invalid axis/member pairs):
   - A (recommended): continue. I fix the 2 docs findings and merge \`dev\`.
   - B: pause. Changes stay uncommitted.

Next: continue TASK-1412? Reply 1A.

Needs you: yes`

const latestAsk = `The only news is an automatic notice: the status page is gone, which we already knew. It needs no action.

TASK-1412 has not moved since my last reply. The 15 Dec release date has now passed while the track is on hold, so reminder R26 is out of date unless you set a new date.

What I need from you:

1. TASK-1412 (Auto Tag makes invalid axis/member pairs):
   - A (recommended): continue. I fix the 2 docs findings, merge in the latest \`dev\`, build the "Added in this group" view, run the browser check, then get a review.
   - B: pause. The backend changes stay uncommitted in \`/srv/project/.worktrees/task-1412-be\`, and they fall further behind \`dev\`.

2. The release date (R26):
   - A (recommended): drop the date until the track resumes. I close R26.
   - B: set a new date. Tell me the date.

Next: continue TASK-1412 and drop the old release date? Reply 1A 2A.

Needs you: yes`

const messages = [
  { id: 'a1', role: 'assistant', text: olderAsk, time: now },
  { id: 'n1', role: 'assistant', kind: 'notice', title: 'Background task', text: 'Stopped watching Artifact: "Sample Mailbox"', time: now },
  { id: 'a2', role: 'assistant', text: latestAsk, time: now },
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

    for (const [width, height] of sizes) {
      prefs = prefsStore()
      await page.setViewportSize({ width, height })
      await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
      await live('[data-msg-id="a2"]').waitFor({ timeout: 10000 })

      if (process.env.BEFORE && SHOTS) {
        await live('[data-msg-id="a2"]').scrollIntoViewIfNeeded()
        await page.screenshot({ path: path.join(SHOTS, `needs-you-${width}.png`) })
        continue
      }

      const card = live('.needs-you-block')
      await card.waitFor({ timeout: 10000 })

      const count = await card.count()
      check(`${width}px: only latest turn highlighted`, count === 1, `got ${count}`)

      const olderCards = await live('[data-msg-id="a1"] .needs-you-block').count()
      check(`${width}px: earlier turn unboxed`, olderCards === 0, `got ${olderCards}`)

      const groups = card.locator('[role="radiogroup"]')
      check(`${width}px: 2 radiogroups`, (await groups.count()) === 2, `got ${await groups.count()}`)

      const radios = card.locator('input.ny-radio[type="radio"]')
      check(`${width}px: 4 radio inputs`, (await radios.count()) === 4, `got ${await radios.count()}`)

      const choices = card.locator('label.ny-choice')

      // Preserves existing user draft when picking and unpicking a choice
      const textarea = live('.composer textarea')
      await textarea.fill('my own note for the agent')
      await choices.nth(0).click()
      const withDraft = await textarea.inputValue()
      check(`${width}px: pick keeps existing draft`, withDraft === '1A\nmy own note for the agent', `got ${JSON.stringify(withDraft)}`)
      await choices.nth(0).click()
      const restoredDraft = await textarea.inputValue()
      check(`${width}px: unpick restores existing draft`, restoredDraft === 'my own note for the agent', `got ${JSON.stringify(restoredDraft)}`)
      await textarea.fill('')

      // Pick 1A and 2B on empty draft
      await choices.nth(0).click()
      await choices.nth(3).click()
      const val1 = await textarea.inputValue()
      check(`${width}px: picks prefill 1A 2B`, val1 === '1A 2B', `got ${JSON.stringify(val1)}`)

      // Click Reply 1A 2A shortcut
      const fillBtn = card.locator('.ny-fill-btn')
      await fillBtn.click()
      const val2 = await textarea.inputValue()
      check(`${width}px: shortcut prefills 1A 2A`, val2 === '1A 2A', `got ${JSON.stringify(val2)}`)
      check(`${width}px: 1A checked`, await radios.nth(0).isChecked())
      check(`${width}px: 2A checked`, await radios.nth(2).isChecked())

      const overflow = await card.evaluate(el => el.scrollWidth > el.clientWidth + 1)
      check(`${width}px: no card horizontal overflow`, !overflow)

      if (SHOTS) {
        await card.scrollIntoViewIfNeeded()
        await page.screenshot({ path: path.join(SHOTS, `needs-you-${width}.png`) })
      }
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
