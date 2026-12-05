// @browser-test
// Codex's agent command center card (B832). The card reads the screen and sends no keys: every control opens the
// terminal view. It shows only keys that do not depend on Codex's cursor (N, Esc, G, R, F), and the task list keeps
// one Tab stop in every state, the loading one too (WCAG 2.2 SC 2.1.1). Fixtures come from server/codex_command_center.py
// reading the server's own captures. Run against an existing build. Every API request stays in this page's fixtures.
const http = require('node:http')
const fs = require('node:fs/promises')
const path = require('node:path')
const { execFileSync } = require('node:child_process')
const { getBrowser, serveLocal, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = process.env.SHOTS || ''
const SERVER = path.join(__dirname, '..', 'server')
const CAPTURES = ['all_120', 'all_80', 'loading_more_120', 'scrolled_headless_120', 'more_below_120', 'thread_locked_120', 'help_120']
const CENTERS = JSON.parse(execFileSync('python3', ['-c', `
import json, sys
sys.path.insert(0, sys.argv[1])
import codex_command_center
print(json.dumps({name: codex_command_center.parse(open(sys.argv[1] + '/fixtures/codex_0.172.0_command_center/' + name + '.ansi').read()) for name in sys.argv[2:]}))
`, SERVER, ...CAPTURES], { encoding: 'utf8', maxBuffer: 1 << 24 }))
for (const name of CAPTURES) if (!CENTERS[name]) throw new Error(`The parser refused the ${name} capture`)
// The reviewer's case: the capture with the cursor marker and highlight removed. No row and no Show more is marked.
const unmarked = structuredClone(CENTERS.all_80)
for (const section of unmarked.sections) for (const row of section.rows) row.selected = false
if (unmarked.show_more) unmarked.show_more.selected = false
CENTERS.all_80_unmarked = unmarked
// Layouts the reader refuses (reviews 18-19): the live 44-column lock card in Codex 0.173.0, and a 60-column list.
// The server sends attention.unread, whose message names the Codex version; the card offers only the terminal view.
const UNREAD = JSON.parse(execFileSync('python3', ['-c', `
import json, sys
sys.path.insert(0, sys.argv[1])
import codex_command_center, prompt_actions
folder = sys.argv[1] + '/fixtures/codex_0.172.0_command_center/'
lock = open(folder + 'thread_locked_44.ansi').read()
narrow = open(folder + 'narrow_60.ansi').read()
entry = {'agent': 'codex', 'agent_version': '0.173.0'}
print(json.dumps({name: {'unread': codex_command_center.unread(dict(entry, agent_version=version), screen), 'text': prompt_actions.plain(screen).strip()}
                  for name, version, screen in (('unread_locked', '0.173.0', lock), ('unread_list', '0.172.0', narrow))}))
`, SERVER], { encoding: 'utf8', maxBuffer: 1 << 24 }))
for (const [name, { unread }] of Object.entries(UNREAD)) if (!unread) throw new Error(`The server does not mark ${name} as unread`)
const NAMES = (process.env.ONLY || [...Object.keys(CENTERS), ...Object.keys(UNREAD)].join(',')).split(',')
const ALLOWED_KEYS = new Set(['N', 'Esc', 'G', 'R', 'F'])

function fixtures(name) {
  const center = CENTERS[name]
  const attention = UNREAD[name] ? { id: 'center-' + name, reason: 'command-center', requiresResponse: false, ...UNREAD[name] }
    : { id: 'center-' + name, reason: 'command-center', requiresResponse: false, text: 'Agent command center', center }
  const pane = { id: '%1', tmux_session: '$1', label: 'Center test', agent: 'codex', dir: '/srv/project', state: 'Idle',
    writable: true, thread: 'center-thread', approval: null }
  const messages = [{ id: 'm1', role: 'user', text: 'Start the work.', time: '2026-11-15T08:00:00Z' },
    { id: 'm2', role: 'assistant', text: 'Work started.', time: '2026-11-15T08:00:05Z' }]
  return {
    reminders: emptyApiFixtures.reminders,
    undo: emptyApiFixtures.undo,
    sessions: { sessions: [pane], default_thread: pane.thread },
    chat: { messages, busy: false, thread: pane.thread, agent: pane.agent, writable: true, session: pane.id, earlier: 0, limit: 100,
      state: 'Idle', approval: null, attention },
    footer: { observed: true, model: 'Codex', mode: 'default', notices: [] },
    'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
    update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
    catalog: { commands: [], plugins: [], mcp: [], note: '' }, stream: {},
    'codex-runs': { pane: '%1', running: 0, runs: [] }, 'autonomy/review': { due: false, reason: null, new: 0, disputed: 0, total: 0, last_review: 0, snoozed_until: 0, groups: [] },
    'browser/agents': { enabled: false, available: false, reason: 'Fixture browser off', agents: [], asks: [] },
    'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
    'work/board': { revision: 1, projects: [], items: [], stages: [] },
    usage: { claude: null, codex: null }, subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  }
}

async function main() {
  let browser, page, server, passed = 0, failed = 0
  const check = (name, errors) => {
    if (errors.length) { failed++; console.log(`FAIL ${name}: ${errors.join('; ')}`) } else { passed++; console.log(`ok ${name}`) }
  }
  try {
    await fs.access(path.join(DIST, 'index.html'))
    if (SHOTS) await fs.mkdir(SHOTS, { recursive: true })
    server = http.createServer(async (req, res) => {
      const url = new URL(req.url, 'http://127.0.0.1')
      const file = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.resolve(DIST, '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
      if (req.method !== 'GET' || url.pathname.endsWith('/sw.js') || !url.pathname.startsWith('/chat/') || !file.startsWith(DIST)) { res.writeHead(404); res.end(); return }
      try {
        const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }
        const bytes = await fs.readFile(file)
        res.writeHead(200, { 'Content-Type': mime[path.extname(file)] || 'application/octet-stream', 'Cache-Control': 'no-store' })
        res.end(bytes)
      } catch { res.writeHead(404); res.end() }
    })
    await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
    const origin = `http://127.0.0.1:${server.address().port}`
    browser = await getBrowser()
    const context = browser.contexts()[0]
    if (!context || context.pages().length >= 3) throw new Error('Shared browser has no context or already has three tabs')
    for (const state of NAMES) for (const width of [320, 1280]) {
      const name = `${state}-${width}`, errors = [], sent = [], pageErrors = []
      const fixture = fixtures(state)
      const prefs = prefsStore()
      if (page) await page.close().catch(() => {})
      page = await context.newPage()
      page.setDefaultTimeout(10000)
      page.on('pageerror', error => pageErrors.push(error.message))
      await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: 'light' })
      await page.routeWebSocket('**/*', socket => socket.close())
      await page.route('**/*', async route => {
        const request = route.request(), url = new URL(request.url())
        if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
        if (url.pathname.includes('/api/')) {
          const endpoint = url.pathname.split('/api/')[1]
          if (request.method() !== 'GET') {
            const body = request.postDataJSON()
            sent.push({ endpoint, ...body })
            if (endpoint === 'prefs') return route.fulfill({ json: prefs.post(body) })
            return route.fulfill({ json: { ok: true, accepted: true } })
          }
          if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
          return route.fulfill({ json: endpoint === 'prefs' ? prefs.get() : fixture[endpoint] || {} })
        }
        if (url.origin === origin && url.pathname.startsWith('/chat/')) return serveLocal(route)
        return route.abort('blockedbyclient')
      })
      await page.addInitScript(() => {
        if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('Fixture disables service workers'))
        localStorage.clear()
        localStorage.setItem('tmux-chat.prefs.synced', '1')
        localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%1', theme: 'light', voiceOff: true, voiceSound: false, sidePins: [], look: { layout: 'classic', surface: 'flat', backdrop: 'ember' } }))
      })
      try {
        await page.setViewportSize({ width, height: 800 })
        await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
        await page.waitForSelector('.composer textarea')
        if (UNREAD[state]) {
          // 5. A refused layout names the Codex version and offers only the terminal view: no key reaches the pane.
          const dock = page.locator('.dialog-dock')
          await dock.waitFor()
          const { unread } = UNREAD[state]
          const said = await dock.locator('.choice-text').innerText()
          if (!said.includes(unread.message) || !/Codex \d+\.\d+\.\d+/.test(said)) errors.push(`the card says ${JSON.stringify(said)}`)
          // The tab's dock chip and the card heading both name the screen.
          // A 🔒 card Tether cannot read may be a lock or a provider error (review 19): the heading stays neutral.
          const want = unread.kind === 'blocked' ? 'Codex is blocked here' : 'Agent command center'
          const head = (await page.locator('.choice-head').allInnerTexts()).join(' ') + ' ' + (await page.getByText(want).allInnerTexts()).join(' ')
          for (const other of ['Agent command center', 'Conversation open elsewhere', 'Codex is blocked here'].filter(text => text !== want))
            if (await page.getByText(other, { exact: true }).count()) errors.push(`a chip says ${other}`)
          if (!head.includes(want)) errors.push(`the heading says ${JSON.stringify(head)}`)
          const buttons = (await dock.locator('button').allInnerTexts()).map(text => text.trim())
          if (JSON.stringify(buttons) !== JSON.stringify(['Open terminal'])) errors.push(`the card offers ${JSON.stringify(buttons)}`)
          await page.route('**/terminal/live/**', route => route.fulfill({ contentType: 'text/html', body: '<!doctype html><title>terminal stub</title>' }))
          if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}.png`) })
          await dock.locator('button', { hasText: 'Open terminal' }).click()
          await page.locator('.terminal-toggle.active').waitFor({ timeout: 5000 }).catch(() => errors.push('the click did not open the terminal view'))
          const writes = sent.filter(item => !['prefs', 'ui-usage'].includes(item.endpoint) && !(item.endpoint === 'codex-trust' && item.op === 'status'))
          if (writes.length) errors.push(`the click sent ${JSON.stringify(writes.map(item => item.endpoint))}`)
          check(name, [...errors, ...pageErrors.map(text => `page error: ${text}`)])
          continue
        }
        const card = page.locator('.dialog-dock .cc-card')
        await card.waitFor()
        const center = CENTERS[state]
        // 1. Only keys that do not depend on the cursor show, anywhere on the card.
        const shown = await card.locator('kbd').allInnerTexts()
        const extra = shown.filter(key => !ALLOWED_KEYS.has(key.trim()))
        if (extra.length) errors.push(`keys that depend on the cursor show: ${JSON.stringify(extra)}`)
        // 2. The Open button names a task only when the capture marks one.
        const marked = center.sections?.flatMap(section => section.rows).find(row => row.selected)
        const open = card.locator('.cc-actions button').first()
        if (center.state === 'list' && await open.count()) {
          const label = (await open.innerText()).trim()
          if (marked ? !label.includes(marked.name.slice(0, 12)) : label !== 'Open task') errors.push(`Open says ${JSON.stringify(label)}`)
        }
        // 3. The task list has exactly one Tab stop, a button, and Tab from the last action reaches it.
        const list = card.locator('.cc-list')
        if (await list.count()) {
          const stops = await list.locator('[tabindex="0"]').evaluateAll(nodes => nodes.map(node => node.tagName))
          if (stops.length !== 1 || stops[0] !== 'BUTTON') errors.push(`want one button Tab stop in the list, got ${JSON.stringify(stops)}`)
          await card.locator('.cc-actions button').last().focus()
          await page.keyboard.press('Tab')
          const inList = await page.evaluate(() => !!document.activeElement?.closest('.cc-list'))
          if (!inList) errors.push('Tab from the last action does not reach the task list')
        }
        // 4. A click sends nothing to the server and opens the terminal view.
        await page.route('**/terminal/live/**', route => route.fulfill({ contentType: 'text/html', body: '<!doctype html><title>terminal stub</title>' }))
        const target = (await list.count()) ? list.locator('[tabindex="0"]') : card.locator('.dlg-actions button').first()
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}.png`) })
        await target.click()
        await page.locator('.terminal-toggle.active').waitFor({ timeout: 5000 }).catch(() => errors.push('the click did not open the terminal view'))
        // prefs, ui-usage (click counts) and codex-trust {op: 'status'} (a read) are not pane writes; anything else is.
        const writes = sent.filter(item => !['prefs', 'ui-usage'].includes(item.endpoint) && !(item.endpoint === 'codex-trust' && item.op === 'status'))
        if (writes.length) errors.push(`the click sent ${JSON.stringify(writes.map(item => item.endpoint))}`)
      } catch (error) { errors.push(error.message.split('\n')[0]) }
      check(name, [...errors, ...pageErrors.map(text => `page error: ${text}`)])
    }
  } catch (error) { failed++; console.log(`FAIL setup: ${error.message}`) } finally {
    if (page) await page.close().catch(() => {})
    if (browser) await browser.close().catch(() => {})
    if (server) await new Promise(resolve => server.close(resolve))
  }
  console.log(`${passed} passed, ${failed} failed`)
  process.exit(failed ? 1 : 0)
}

main()
