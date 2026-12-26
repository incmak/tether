// One press on a control near the message box works while a text box has the focus (B963, B1826).
// At phone width the tab bar hides while a text box has the focus (ExplorerPhone.css). A press that moves the focus
// brings the bar back and moves the control before the pointer goes up, so no click fires.
// Each case types in a box, presses a control once, and checks that the control got the click and any answer went out once.
// Every API request stays in this page's fixtures; no terminal is touched.
const http = require('node:http')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, shotsDir, emptyApiFixtures, prefsStore } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const MIME = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }
const SHOTS = shotsDir('typing-press')
const now = Math.floor(Date.now() / 1000)
const pane = (id, name, extra) => ({ id, tmux_session: '$1', label: `project:0.${id.slice(1)}`, pane_name: name, agent: 'claude', dir: '/srv/project', state: 'Idle', writable: true, thread: `t${id.slice(1)}`, approval: null, ask: null, ...extra })
const question = { header: 'Layout', question: 'Which layout?', options: [{ label: 'Grid', description: 'Cards in rows' }, { label: 'List', description: 'One per line' }] }
const askBridge = id => ({ id, nonce: 'fixture', kind: 'ask', waiting: 1, agent: null, tool: 'AskUserQuestion', choices: [], questions: [question] })
const attention = id => ({ id, reason: 'prompt', text: 'Waiting', askBridge: askBridge(id) })
const askChat = { state: 'Input needed', attention: attention('live-ask') }
const menuChat = { state: 'Input needed', attention: { id: 'live-menu', reason: 'menu', title: 'Pick one', text: 'Pick one', question: 'Pick one', menu_verified: 'a'.repeat(64),
  options: [{ id: 1, text: 'Keep it', selected: true }, { id: 2, text: 'Drop it' }] } }
const longChat = { messages: Array.from({ length: 40 }, (_, i) => ({ id: `m${i}`, role: i % 2 ? 'assistant' : 'user', text: `Message ${i}. ${'Some words. '.repeat(20)}` })) }
const helper = pane('%2', 'Helper', { task: '%1', task_depth: 1, state: 'Input needed', attention: attention('helper-ask') })
const urgent = pane('%3', 'Deploy fix', { ask: { pane: '%3', thread: null, since: now - 120, kind: 'reply', opened: false, snoozed_until: null, urgent: true, next: 'Which key should I use?' } })

const box = page => page.locator('.composer textarea').first()
const own = page => page.getByRole('textbox', { name: 'Or write your own answer' })
const helperBox = page => page.getByRole('textbox', { name: 'Answer Helper' })
const deckBox = page => page.locator('dialog.action-deck textarea')
const named = (name, exact = true) => page => page.getByRole('button', { name, exact }).first()
const scrollUp = page => page.locator('.jump-button').waitFor({ state: 'attached', timeout: 1 }).catch(async () => {
  await page.locator('.messages').hover(); await page.mouse.wheel(0, -1500); await page.locator('.jump-button').waitFor()
})
// [name, chat fields, extra panes, text box, control, endpoint that must get exactly one request, step before the press]
const CASES = [
  ['question card: Send', askChat, [], own, named('Send answer'), 'ask-answer'],
  ['question card: option', askChat, [], own, page => page.locator('label.ask-form-option').nth(1)],
  ['question card: status chip', askChat, [], own, page => page.locator('.status-chip').first()],
  ['question card: Chat about this, message box', askChat, [], box, named('Chat about this'), 'ask-answer'],
  ['question card: own answer box takes the focus, message box', askChat, [], box, own],
  ['menu card: option, message box', menuChat, [], box, page => page.locator('.choice-options button').nth(1)],
  ['helper question: Send', {}, [helper], helperBox, named('Send to Helper'), 'ask-answer'],
  ['helper question: Open', {}, [helper], helperBox, named('Open Helper')],
  ['helper question: option, message box', {}, [helper], box, page => page.locator('.task-answer-actions button').first(), 'ask-answer'],
  ['notice: Show all, own answer box', { ...askChat, notices: true }, [], own, named('Show all')],
  ['jump button, message box', longChat, [], box, named('Jump to latest message'), undefined, scrollUp],
  ['composer: attach, own answer box', askChat, [], own, page => page.locator('.composer button.attach')],
  ['composer: attach, helper answer box', {}, [helper], helperBox, page => page.locator('.composer button.attach')],
  ['composer: Recover drafts, message box', { oldDraft: true }, [], box, page => page.locator('.draft-recovery summary')],
  ['question card: Chat about this, read-only message box', { ...askChat, readOnly: true }, [], box, named('Chat about this'), 'ask-answer'],
  ['action deck: Send', {}, [urgent], deckBox, page => page.locator('.deck-reply button[type=submit]'), 'message'],
  ['working line: Review, message box', { state: 'Working', busy: true, denied: true }, [], box, page => page.locator('.denied-tool')],
]

async function main() {
  let browser, server, failed = 0
  const check = (name, ok, why = '') => { if (!ok) failed++; console.log(`${ok ? 'ok' : 'FAIL'} ${name}${ok ? '' : ` ${why}`}`) }
  try {
    await fs.mkdir(SHOTS, { recursive: true })
    server = http.createServer((req, res) => { res.writeHead(404); res.end() })
    await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
    const origin = `http://localhost:${server.address().port}`
    browser = await getBrowser({ local: true })
    const runCase = async ([name, chat, panes, input, target, endpoint, before], width, kind) => {
      const at = `${width}px ${kind}: ${name}`
      // A context of its own: pages of one context share saved drafts, and a draft from another case resizes the message box.
      const context = await browser.newContext({ hasTouch: kind === 'touch', reducedMotion: 'reduce', serviceWorkers: 'block' })
      await context.addInitScript(() => {
        localStorage.setItem('tmux-chat.prefs.synced', '1')
        localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ theme: 'light', voiceOff: true, voiceSound: false }))
      })
      const page = await context.newPage()
      page.setDefaultTimeout(7000)
      const { notices, denied, readOnly, oldDraft, ...chatFields } = chat
      const posts = [], prefs = prefsStore({ prefs: oldDraft ? { drafts: { '%1': { text: 'Old draft', at: now } } } : {} })
      const fixture = {
        ...emptyApiFixtures,
        sessions: { sessions: [pane('%1', 'Main', { state: chat.state ?? 'Idle', attention: chat.attention ?? null }), ...panes], default_thread: 't1' },
        chat: { messages: [], busy: false, thread: 't1', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null, ...chatFields },
        footer: { observed: true, model: 'Opus 5.5', mode: 'default', notices: notices ? [`Weekly limit reached. ${'The next message waits until the limit resets. '.repeat(4)}`] : [], ...(denied && { denied: { text: 'Denied: git push', reason: 'Rule' } }) },
        subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
        'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
        'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] }, usage: { claude: null, codex: null },
        'work/board': { revision: 1, projects: [], items: [], stages: [] }, 'side-shells': { shells: [] }, 'codex-runs': { pane: '%1', running: 0, runs: [] },
        catalog: { commands: [], plugins: [], mcp: [], note: '' }, host: { name: 'Test server', office: false },
        update: { current: '0.0.0', latest: '0.0.0', available: false },
      }
      await page.routeWebSocket('**/*', socket => socket.close())
      await page.route('**/*', async route => {
        const request = route.request(), url = new URL(request.url())
        if (url.pathname.startsWith('/mobile/api/')) {
          const api = url.pathname.slice('/mobile/api/'.length)
          if (api === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
          if (api === 'stream') return route.fulfill({ status: 204, body: '' })
          if (request.method() === 'POST') { posts.push(api); return route.fulfill({ json: { ok: true } }) }
          return route.fulfill({ json: fixture[api] || {} })
        }
        if (url.origin === origin && url.pathname.startsWith('/chat/')) {
          const file = path.resolve(DIST, url.pathname === '/chat/' ? 'index.html' : '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
          if (!file.startsWith(DIST + path.sep)) return route.fulfill({ status: 404, body: '' })
          try { return await route.fulfill({ body: await fs.readFile(file), contentType: MIME[path.extname(file)] || 'application/octet-stream' }) } catch { return route.fulfill({ status: 404, body: '' }) }
        }
        return route.abort('blockedbyclient')
      })
      try {
        await page.setViewportSize({ width, height: width === 320 ? 640 : 800 })
        await page.goto(`${origin}/chat/?session=%251`, { timeout: 30000 })
        await input(page).waitFor()
        if (before) await before(page)
        await input(page).click()
        await input(page).fill('my text')
        if (readOnly) await input(page).evaluate(el => { el.readOnly = true })  // as while a message is sent
        if (width === 320 && kind === 'mouse') await page.locator('.phone-tabbar').waitFor({ state: 'hidden' })
        const control = target(page)
        await control.scrollIntoViewIfNeeded()
        await control.evaluate(async el => {
          await Promise.all(document.getAnimations().filter(item => item.effect?.getComputedTiming().endTime !== Infinity).map(item => item.finished.catch(() => {})))
          window.pressed = { clicks: 0 }
          document.addEventListener('click', event => { if (event.isTrusted && el.contains(event.target)) window.pressed.clicks++ }, true)
        })
        const rect = await control.boundingBox(), x = rect.x + rect.width / 2, y = rect.y + rect.height / 2
        if (process.env.PRESS_SHOTS) await page.screenshot({ path: path.join(SHOTS, `${at.replace(/[^a-z0-9]+/gi, '-')}.png`) })
        if (kind === 'touch') await page.touchscreen.tap(x, y)
        else if (kind === 'keyboard') { await control.focus(); await page.keyboard.press('Enter') }
        else { await page.mouse.move(x, y); await page.mouse.down(); await page.waitForTimeout(80); await page.mouse.up() }
        if (endpoint) await page.waitForTimeout(250)
        if (process.env.PRESS_SHOTS) await page.screenshot({ path: path.join(SHOTS, `${at.replace(/[^a-z0-9]+/gi, '-')}-pressed.png`) })
        const { clicks } = await page.evaluate(() => window.pressed)
        // The answer box takes the focus; so does a picked option, or the phone keyboard would stay open.
        const focused = !(target === own || name === 'question card: option') || await control.evaluate(el => (el.control || el) === document.activeElement)
        const sent = posts.filter(api => api === endpoint).length
        check(at, clicks === 1 && focused && (!endpoint || sent === 1), JSON.stringify({ clicks, focused, sent: endpoint && sent, posts }))
      } catch (error) {
        check(at, false, error.message.split('\n').slice(0, 4).join(' | '))
        await page.screenshot({ path: path.join(SHOTS, `FAIL-${at.replace(/[^a-z0-9]+/gi, '-')}.png`) }).catch(() => {})
      } finally { await context.close() }
    }
    const jobs = ['mouse', 'touch', 'keyboard'].flatMap(kind => CASES.filter(item => kind !== 'keyboard' || item[0].endsWith(': Send'))
      .flatMap(item => [320, 1280].map(width => [item, width, kind])))
    await Promise.all(Array.from({ length: 4 }, async () => { while (jobs.length) await runCase(...jobs.shift()) }))
  } finally {
    await browser?.close()
    server?.close()
  }
  console.log(failed ? `${failed} typing press failures` : 'typing press: all passed')
  process.exitCode = failed ? 1 : 0
}
main().catch(error => { console.error(error); process.exitCode = 1 })
