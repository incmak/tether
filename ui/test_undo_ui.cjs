// Undo and redo (Undo.tsx): the toast after a step, ⌘Z / ⌘⇧Z (Ctrl off a Mac) with real key presses, the keys staying
// with text fields, the confirm dialog for critical steps, refusals, the rail history buttons, the command menu and phone ⋯ menu entries, and History.
// The phone bottom bar holds destinations only: it has no Undo.
// Every API request stays in this page's fixtures; no terminal is touched.
const http = require('node:http')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, shotsDir, emptyApiFixtures, prefsStore } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const MIME = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }
const SHOTS = shotsDir('phone-bar')
const pane = (id, name, extra) => ({ id, tmux_session: '$1', label: `project:0.${id.slice(1)}`, pane_name: name, agent: 'claude', dir: '/srv/project', state: 'Idle', writable: true, thread: `t${id.slice(1)}`, approval: null, ask: null, ...extra })
const fixture = {
  'autonomy/review': emptyApiFixtures['autonomy/review'],
  reminders: emptyApiFixtures.reminders,
  sessions: { sessions: [pane('%1', 'Deploy fix'), pane('%2', 'Docs pass')], default_thread: 't1' },
  chat: { messages: [], busy: false, thread: 't1', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null },
  footer: { observed: true, model: 'Opus 5.5', mode: 'default', notices: [] },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, stream: {}, 'codex-runs': { pane: '%1', running: 0, runs: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'work/board': { revision: 1, projects: [], items: [], stages: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] }, usage: { claude: null, codex: null },
}

// A small model of server/undo.py: entries newest last.
const now = () => Date.now() / 1000
let entries, posts, restarted, restartAnswers = [], armed = false, delegated = { pane: '%2', name: 'Docs pass' }
function reset() {
  posts = []
  restarted = []
  entries = [
    { id: 'u000000000001', at: now() - 600, who: { by: 'agent', tab: 'Helper' }, label: 'Started tab `Helper`', state: 'done', redo: false, undone_at: null, critical: true, why: null },
    { id: 'u000000000002', at: now() - 60, who: { by: 'user' }, label: 'Moved tab `Docs pass` to stack `API`', state: 'done', redo: false, undone_at: null, why: null },
  ]
}
const nextOf = direction => direction === 'undo'
  ? [...entries].reverse().find(entry => entry.state === 'done')
  : [...entries].filter(entry => entry.state === 'undone' && entry.redo).sort((a, b) => b.undone_at - a.undone_at)[0]
function history() {
  const undo = nextOf('undo'), redo = nextOf('redo')
  return { entries: [...entries].reverse().map(({ critical, refuse, restart, warnings, ...entry }) => ({ ...entry, why: refuse || null })), next_undo: undo?.id ?? null, next_redo: redo?.id ?? null, next_undo_label: undo?.label ?? null, next_redo_label: redo?.label ?? null }
}
let effectsVersion = 1  // the server's confirm token changes when the effects change
const tokenOf = entry => `${entry.id}-v${effectsVersion}`
function runUndo(body) {
  posts.push(body)
  const entry = body.id ? entries.find(item => item.id === body.id) : nextOf(body.action)
  if (!entry) return { status: 409, json: { error: body.action === 'undo' ? 'Nothing to undo.' : 'Nothing to redo.' } }
  if (entry.refuse) return { status: 409, json: { error: entry.refuse } }
  if (entry.critical && body.confirmed !== tokenOf(entry)) return { status: 200, json: { status: 'confirm', id: entry.id, label: entry.label, direction: body.action, token: tokenOf(entry), effects: ['Closes tab `Helper`. Claude in it stops.', 'It is working now. The running turn stops and its unfinished work is lost.'] } }
  if (body.action === 'undo') Object.assign(entry, { state: 'undone', redo: true, undone_at: now() })
  else Object.assign(entry, { state: 'done', redo: false, undone_at: null })
  const restart = entry.restart?.[body.action], warning = entry.warnings?.[body.action]
  return { status: 200, json: { status: 'done', id: entry.id, label: entry.label, direction: body.action,
    ...(restart && { restart }), ...(warning && { warnings: [warning] }) } }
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
        const bytes = await fs.readFile(file)
        res.writeHead(200, { 'Content-Type': MIME[path.extname(file)] || 'application/octet-stream', 'Cache-Control': 'no-store' }); res.end(bytes)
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
    page.on('console', message => { if (message.type() === 'error' && !/Failed to load resource/.test(message.text())) pageErrors.push(message.text().slice(0, 600)) })
    await page.routeWebSocket('**/*', socket => socket.close())
    const prefs = prefsStore()
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
        if (endpoint.startsWith('chat')) return route.fulfill({ json: fixture.chat })
        // The phone Files screen: an empty folder.
        if (endpoint.startsWith('files')) return route.fulfill({ json: { path: '/srv/project', parent: null, entries: [], hits: [], truncated: false, places: [] } })
        if (endpoint === 'undo' && request.method() === 'GET') return route.fulfill({ json: history() })
        // New task: the server starts the tab and names the step (undo_api.headers); the page stays where it was.
        if (endpoint === 'delegate') return route.fulfill({ json: delegated,
          headers: { 'X-Tether-Undo': 'u000000000009', 'X-Tether-Undo-Label': encodeURIComponent(`Started tab \`${delegated.name}\``) } })
        if (endpoint === 'undo') { const answer = runUndo(request.postDataJSON()); return route.fulfill({ status: answer.status, json: answer.json }) }
        if (endpoint === 'restart-tab') {
          restarted.push(request.postDataJSON())
          // A queued answer first (a "cannot verify" confirm ask); then the tab restarts.
          return route.fulfill(restartAnswers.shift() ?? { json: { started: true } })
        }
        if (endpoint === 'prefs') {
          if (request.method() === 'GET') return route.fulfill({ json: prefs.get() })
          const body = request.postDataJSON()
          const saved = prefs.post(body)
          if (!armed || !Object.values(body.changes?.drafts ?? {}).some(draft => typeof draft?.text === 'string' && draft.text.length > 0)) {
            return route.fulfill({ json: saved })
          }
          armed = false
          // A reorder the server recorded: it names the step in the answer, as undo_api.headers does.
          const step = { id: 'u000000000003', at: now(), who: { by: 'user' }, label: 'Reordered tabs `a` & “b”', state: 'done', redo: false, undone_at: null, why: null }
          if (!entries.some(entry => entry.id === step.id)) entries.push(step)
          return route.fulfill({ json: saved, headers: { 'X-Tether-Undo': step.id, 'X-Tether-Undo-Label': encodeURIComponent(step.label) } })
        }
        return route.fulfill({ json: fixture[endpoint] || {} })
      }
      // The shared browser may not reach this machine's ports: serve the build from here.
      if (url.origin === origin && url.pathname.startsWith('/chat/')) {
        const file = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.resolve(DIST, '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
        if (!(file === path.join(DIST, 'index.html') || file.startsWith(DIST + path.sep))) return route.fulfill({ status: 404, body: '' })
        try { return await route.fulfill({ body: await fs.readFile(file), contentType: MIME[path.extname(file)] || 'application/octet-stream' }) } catch { return route.fulfill({ status: 404, body: '' }) }
      }
      return route.abort('blockedbyclient')
    })
    await page.addInitScript(() => {
      if (window !== window.top) return // a sandboxed frame has no localStorage
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('off'))
      localStorage.clear()
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ theme: 'system', voiceOff: true, voiceSound: false }))
    })
    const mac = await page.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform)).catch(() => false)
    const mod = mac ? 'Meta' : 'Control'
    const toast = page.locator('.undo-toast')
    const region = page.locator('.undo-toast-region')
    const open = async (width, height) => {
      reset()
      await page.setViewportSize({ width, height })
      await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
      await page.locator('form.composer textarea').first().waitFor({ state: 'visible' })
    }
    const away = async () => { await page.evaluate(() => (document.activeElement instanceof HTMLElement) && document.activeElement.blur()) }

    // Desktop.
    await page.emulateMedia({ colorScheme: 'light', reducedMotion: 'no-preference' })
    await open(1280, 900)
    check('toast region is a polite live region', await region.getAttribute('aria-live') === 'polite' && await region.getAttribute('role') === 'status')
    const historyUndo = page.locator('.desktop-top-lead .history-buttons [aria-label^="Undo: "]')
    await historyUndo.waitFor()
    check('rail shows Undo with the next step', (await historyUndo.getAttribute('aria-label')) === 'Undo: Moved tab `Docs pass` to stack `API`', await historyUndo.getAttribute('aria-label'))

    // A step from a request: typing saves a draft (prefs), whose answer names a step. The toast offers Undo.
    const box = page.locator('form.composer textarea').first()
    armed = true
    await box.click()
    await page.keyboard.type('half a prompt')
    await toast.waitFor({ state: 'visible' })
    check('a recorded step shows its toast with Undo', (await toast.textContent()).includes('Reordered tabs `a` & “b”') && await toast.getByRole('button', { name: 'Undo', exact: true }).count() === 1, await toast.textContent())
    check('a step that started no tab offers no Open', await toast.locator('.undo-toast-open').count() === 0)

    // In the composer, the key undoes text, not a Tether step.
    await page.keyboard.press(`${mod}+z`)
    await page.waitForFunction(() => document.querySelector('form.composer textarea')?.value !== 'half a prompt')
    check('⌘Z in the composer leaves Tether steps alone', posts.length === 0, JSON.stringify(posts))

    // Out of the text field, ⌘Z undoes the newest step at once (not critical) and offers Redo.
    await away()
    await page.keyboard.press(`${mod}+z`)
    await page.waitForFunction(() => document.querySelector('.undo-toast')?.textContent?.includes('Undid'))
    check('⌘Z undoes the newest step', posts.at(-1)?.action === 'undo' && !posts.at(-1)?.id && entries.find(entry => entry.id === 'u000000000003').state === 'undone', JSON.stringify(posts))
    check('Undo without a restart offer keeps the plain toast with Redo', await toast.locator('.undo-toast-text').textContent() === 'Undid: Reordered tabs `a` & “b”'
      && (await toast.locator('.undo-toast-action').allTextContents()).join() === 'Redo' && await toast.getByRole('button', { name: 'Undo history' }).count() === 1
      && !await toast.evaluate(element => element.classList.contains('undo-toast-restart')))
    await page.keyboard.press(`${mod}+Shift+z`)
    await page.waitForFunction(() => document.querySelector('.undo-toast')?.textContent?.includes('Redid'))
    check('⌘⇧Z redoes it', posts.at(-1)?.action === 'redo' && entries.find(entry => entry.id === 'u000000000003').state === 'done')

    // The toast's own Undo button runs that exact step.
    await toast.getByRole('button', { name: 'Undo', exact: true }).click()
    await page.waitForFunction(() => document.querySelector('.undo-toast')?.textContent?.includes('Undid'))
    check('the toast Undo targets its step', posts.at(-1)?.id === 'u000000000003', JSON.stringify(posts.at(-1)))

    // A critical step asks first, names the effect, and keeps focus inside until closed.
    entries = entries.filter(entry => entry.id !== 'u000000000003')
    entries.find(entry => entry.id === 'u000000000002').state = 'undone'
    const before = posts.length
    await away()
    await page.keyboard.press(`${mod}+z`)
    const dialog = page.locator('dialog.undo-confirm')
    await dialog.waitFor({ state: 'visible' })
    check('critical step opens an alert dialog', await dialog.getAttribute('role') === 'alertdialog' && (await dialog.locator('h2').textContent()).includes('Undo “Started tab `Helper`”?'))
    check('the dialog names the effects', (await dialog.textContent()).includes('Claude in it stops') && (await dialog.textContent()).includes('unfinished work is lost'))
    check('focus starts on Cancel', await page.evaluate(() => document.activeElement?.textContent) === 'Cancel')
    for (let i = 0; i < 4; i++) await page.keyboard.press('Tab')
    check('focus stays in the dialog', await page.evaluate(() => !!document.activeElement?.closest('dialog.undo-confirm')))
    await page.keyboard.press(`${mod}+z`)
    check('⌘Z inside the dialog does nothing more', posts.length === before + 1)
    await page.keyboard.press('Escape')
    await dialog.waitFor({ state: 'detached' })
    check('Escape cancels without running', entries[0].state === 'done' && posts.length === before + 1)
    await page.screenshot({ path: path.join(SHOTS, 'undo-desktop-toast.png') })
    await page.keyboard.press(`${mod}+z`)
    await dialog.waitFor({ state: 'visible' })
    await page.screenshot({ path: path.join(SHOTS, 'undo-desktop-confirm.png') })
    effectsVersion++  // the effects changed while the dialog was open: the yes no longer matches
    await dialog.getByRole('button', { name: 'Undo', exact: true }).click()
    await page.waitForFunction(() => document.querySelector('dialog.undo-confirm .undo-changed'))
    check('a yes to old effects asks again and says so', entries[0].state === 'done' && typeof posts.at(-1)?.confirmed === 'string')
    await dialog.getByRole('button', { name: 'Undo', exact: true }).click()
    await dialog.waitFor({ state: 'detached' })
    check('Undo in the dialog sends the token of the effects shown', posts.at(-1)?.confirmed === tokenOf(entries[0]) && entries[0].state === 'undone', JSON.stringify(posts.at(-1)))

    // Nothing left: a refusal, said in the toast.
    await away()
    await page.keyboard.press(`${mod}+z`)
    await page.waitForFunction(() => document.querySelector('.undo-toast')?.textContent?.includes('Nothing to undo'))
    check('a refusal shows its reason', true)
    const sent = posts.length
    await page.evaluate(() => { const box = document.createElement('div'); box.id = 'fake-confirm'; box.setAttribute('role', 'alertdialog'); document.body.append(box) })
    await page.keyboard.press(`${mod}+z`)
    await page.evaluate(() => document.getElementById('fake-confirm')?.remove())
    check('⌘Z does nothing while a confirm box (alertdialog) is open', posts.length === sent)

    // The rail Redo button, then History with a refused older step.
    await page.locator('.desktop-top-lead .history-buttons [aria-label^="Redo"]').click()
    await dialog.waitFor({ state: 'visible' })
    await dialog.getByRole('button', { name: 'Cancel' }).click()
    Object.assign(entries[1], { state: 'done', refuse: 'Tab `Docs pass` moved to another stack since.' })
    await page.locator('.sidebar [aria-label="Undo history"]').first().click()
    const sheet = page.locator('dialog.undo-history')
    await sheet.waitFor({ state: 'visible' })
    await sheet.locator('.undo-list li').first().waitFor()
    const rows = await sheet.locator('.undo-list li').allTextContents()
    check('History lists steps newest first with who', rows.length === 2 && rows[0].includes('Docs pass') && rows[1].includes('Agent Helper'), rows.join(' | '))
    check('a refused step says why and its button is off', rows[0].includes('moved to another stack since') && await sheet.locator('.undo-list li').first().getByRole('button').isDisabled())
    await page.screenshot({ path: path.join(SHOTS, 'undo-desktop-history.png') })
    await page.keyboard.press('Escape')
    await sheet.waitFor({ state: 'detached' })

    // The shortcuts sheet lists the keys.
    await away()
    await page.keyboard.press(`${mod}+/`)
    const shortcuts = await page.locator('dialog.shortcuts-sheet').textContent()
    check('shortcuts sheet lists undo and redo', shortcuts.includes('Undo the last tab, session or stack step') && shortcuts.includes('Redo it'))
    await page.keyboard.press('Escape')

    // New task starts a tab in the background: the toast names it in bold and offers Open, which opens that tab.
    const startTask = async text => {
      await page.locator('.tab-add:visible').first().click()
      await page.locator('dialog.task-pop[open] textarea').fill(text)
      await page.locator('dialog.task-pop[open] .task-create').click()
      await page.locator('dialog.task-pop').waitFor({ state: 'detached' })
    }
    await startTask('Write the docs')
    const started = toast.filter({ hasText: 'Started tab Docs pass' })
    await started.waitFor({ state: 'visible' })
    check('the started-tab toast shows the name in bold, without backticks', await started.locator('.undo-name').textContent() === 'Docs pass' && !(await started.textContent()).includes('`'), await started.textContent())
    const openButton = started.getByRole('button', { name: 'Open Docs pass' })
    check('the started-tab toast offers Open and Undo', await openButton.count() === 1 && await started.getByRole('button', { name: 'Undo', exact: true }).count() === 1)
    await openButton.click()
    await page.locator('.chat-panel[data-pane="%2"]').waitFor()
    check('Open opens the started tab and closes the toast', await toast.count() === 0)
    // From the tab it started, there is nothing to open.
    await startTask('Check the docs')
    await started.waitFor({ state: 'visible' })
    check('the toast offers no Open for the tab already open', await started.locator('.undo-toast-open').count() === 0 && await started.getByRole('button', { name: 'Undo', exact: true }).count() === 1)
    await started.getByRole('button', { name: 'Dismiss' }).click()

    // The command menu names the newest step and runs it; then it offers Redo for that step.
    await open(1280, 900)
    const STEP = 'Moved tab `Docs pass` to stack `API`'
    const menuRow = name => page.locator('dialog.command-menu [role="option"]').filter({ hasText: name })
    const openMenu = async words => { await away(); await page.keyboard.press(`${mod}+k`); await page.locator('dialog.command-menu input').fill(words) }
    await page.waitForFunction(() => document.querySelector('.desktop-top-lead .history-buttons [aria-label^="Undo: "]'))
    await openMenu('undo')
    check('command menu offers Undo with the step', await menuRow(`Undo: ${STEP}`).count() === 1 && await menuRow('Undo history').count() === 1, (await page.locator('dialog.command-menu [role="option"]').allTextContents()).join(' | '))
    check('command menu offers no Redo when nothing is undone', await menuRow('Redo: ').count() === 0)
    const sentBefore = posts.length
    await menuRow(`Undo: ${STEP}`).click()
    await page.waitForFunction(() => document.querySelector('.undo-toast')?.textContent?.includes('Undid'))
    check('the command menu Undo entry undoes the newest step', posts.length === sentBefore + 1 && posts.at(-1).action === 'undo' && entries[1].state === 'undone', JSON.stringify(posts.at(-1)))
    check('the command menu closes after Undo', await page.locator('dialog.command-menu').count() === 0)
    await page.waitForFunction(() => document.querySelector('.desktop-top-lead .history-buttons [aria-label^="Redo: "]'))
    await openMenu('redo')
    await menuRow(`Redo: ${STEP}`).click()
    await page.waitForFunction(() => document.querySelector('.undo-toast')?.textContent?.includes('Redid'))
    check('the command menu Redo entry redoes it', posts.at(-1).action === 'redo' && entries[1].state === 'done')

    // Phone, 390 and 320 wide: the bottom bar holds destinations only. Undo and Redo are in the chat header's ⋯ menu.
    for (const [width, scheme] of [[390, 'dark'], [320, 'light']]) {
      await page.emulateMedia({ colorScheme: scheme, reducedMotion: 'reduce' })
      await open(width, 740)
      const bar = await page.evaluate(() => [...document.querySelectorAll('.phone-tabbar button')].map(button => {
        const label = button.querySelector(':scope > span:last-child'), box = button.getBoundingClientRect()
        return { text: button.textContent.trim(), name: button.getAttribute('aria-label') || '', left: box.left, right: box.right, clipped: !label || label.scrollWidth > label.clientWidth + 1 || label.getBoundingClientRect().left < box.left - 1 || label.getBoundingClientRect().right > box.right + 1 }
      }))
      check(`${width}px: the bottom bar has five items and no Undo`, bar.length === 5 && !bar.some(item => /undo|redo/i.test(item.text + item.name)) && await page.locator('.phone-tabbar .phone-tab-undo').count() === 0, JSON.stringify(bar))
      check(`${width}px: the bar fits and no label is clipped`, bar.every(item => !item.clipped && item.left >= 0 && item.right <= width + 0.5), JSON.stringify(bar))
      check(`${width}px: no horizontal page scroll`, !(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)))
      await page.screenshot({ path: path.join(SHOTS, `phone-bar-${width}-${scheme}.png`) })
      const more = page.locator('.chat-header .keys-container > button')
      const step = name => page.locator('.keys-menu .keys-step').filter({ hasText: name })
      await more.click()
      await step('Undo: ').waitFor({ state: 'visible' })
      check(`${width}px: the ⋯ menu offers Undo with the step and no Redo`, (await step('Undo: ').textContent()) === `Undo: ${STEP}` && await step('Redo: ').count() === 0, await page.locator('.keys-menu').textContent())
      const size = await step('Undo: ').boundingBox(), menuBox = await page.locator('.keys-menu').boundingBox()
      check(`${width}px: the Undo entry is at least 24 by 24 and on screen`, size && size.width >= 24 && size.height >= 24 && size.x >= 0 && size.x + size.width <= width && size.y >= 0 && size.y + size.height <= 740, JSON.stringify(size))
      check(`${width}px: the ⋯ menu fits the width`, menuBox && menuBox.x >= 0 && menuBox.x + menuBox.width <= width, JSON.stringify(menuBox))
      const barTop = (await page.locator('.phone-tabbar').boundingBox()).y
      check(`${width}px: the ⋯ menu ends above the bottom bar`, menuBox && menuBox.y + menuBox.height <= barTop, `${JSON.stringify(menuBox)} bar ${barTop}`)
      const lastKey = page.locator('.keys-menu button').last()
      await lastKey.scrollIntoViewIfNeeded()
      const keyBox = await lastKey.boundingBox()
      check(`${width}px: the last ⋯ menu row can be reached above the bar`, keyBox && keyBox.y + keyBox.height <= barTop, JSON.stringify(keyBox))
      await page.locator('.keys-menu').evaluate(menu => { menu.scrollTop = 0 })
      await page.screenshot({ path: path.join(SHOTS, `phone-menu-${width}-${scheme}.png`) })
      const count = posts.length
      await step('Undo: ').tap().catch(() => step('Undo: ').click())
      await page.waitForFunction(() => document.querySelector('.undo-toast')?.textContent?.includes('Undid'))
      check(`${width}px: the ⋯ menu Undo undoes the newest step and closes the menu`, posts.length === count + 1 && posts.at(-1).action === 'undo' && entries[1].state === 'undone' && await page.locator('.keys-menu').count() === 0)
      const box2 = await toast.boundingBox()
      check(`${width}px: the toast fits the screen`, box2 && box2.x >= 0 && box2.x + box2.width <= width, JSON.stringify(box2))
      check(`${width}px: the toast offers Redo and History`, await toast.getByRole('button', { name: 'Redo', exact: true }).count() === 1 && await toast.getByRole('button', { name: 'Undo history' }).count() === 1)
      await page.screenshot({ path: path.join(SHOTS, `phone-toast-${width}-${scheme}.png`) })
      await toast.getByRole('button', { name: 'Undo history' }).click()
      await page.locator('dialog.undo-history .undo-list li').first().waitFor()
      check(`${width}px: History opens from the toast`, await page.locator('dialog.undo-history .undo-list li').count() === 2)
      await page.screenshot({ path: path.join(SHOTS, `phone-history-${width}-${scheme}.png`) })
      await page.locator('dialog.undo-history').getByRole('button', { name: 'Close' }).click()
      await page.locator('dialog.undo-history').waitFor({ state: 'detached' })
      await more.click()
      await step('Redo: ').waitFor({ state: 'visible' })
      await step('Redo: ').tap().catch(() => step('Redo: ').click())
      await page.waitForFunction(() => document.querySelector('.undo-toast')?.textContent?.includes('Redid'))
      check(`${width}px: the ⋯ menu Redo redoes it`, posts.at(-1).action === 'redo' && entries[1].state === 'done')

      // History and Dismiss wrap as one group and keep to the right edge of the toast.
      for (const [index, label] of ['Moved tab `Docs pass` to stack `API`', 'Moved tab `Review of the deploy fix` to stack `API docs`'].entries()) {
        await page.evaluate(([id, label]) => window.dispatchEvent(new CustomEvent('tether-undo-step', { detail: { id, label } })), [`u00000000001${index}`, label])
        const plain = toast.filter({ hasText: label })
        await plain.waitFor({ state: 'visible' })
        const [box, history, dismiss] = await Promise.all([plain, plain.locator('.undo-toast-more'), plain.locator('.undo-toast-close')].map(item => item.boundingBox()))
        check(`${width}px: History and Dismiss share a row at the right (${index + 1})`, Math.abs(history.y - dismiss.y) < 1 && box.x + box.width - (dismiss.x + dismiss.width) < 12
          && box.x >= 0 && box.x + box.width <= width, JSON.stringify({ box, history, dismiss }))
        await plain.locator('.undo-toast-close').click()
        await toast.waitFor({ state: 'detached' })
      }

      // The settings toast (LevelUndo.tsx) uses the same classes: text, an optional Undo, then Dismiss at the right edge.
      for (const withUndo of [false, true]) {
        const edge = await page.evaluate(withUndo => {
          const region = document.createElement('div'); region.className = 'undo-toast-region'
          region.innerHTML = `<div class="toast undo-toast"><span class="undo-toast-text">Codex level is now 3</span>${withUndo ? '<button type="button" class="undo-toast-action">Undo</button>' : ''}<button type="button" class="icon-button undo-toast-close" aria-label="Dismiss">×</button></div>`
          document.body.append(region)
          const box = region.firstElementChild.getBoundingClientRect(), close = region.querySelector('.undo-toast-close').getBoundingClientRect()
          region.remove()
          return box.right - close.right
        }, withUndo)
        check(`${width}px: a settings toast keeps Dismiss at the right edge${withUndo ? ' after Undo' : ''}`, edge < 12, String(edge))
      }

      // Open from the toast shows the started tab's chat, also from another screen. A name with backticks shows whole.
      await page.locator('.phone-tabbar button', { hasText: 'Files' }).click()
      await page.locator('.phone-tabbar button[aria-current="page"]', { hasText: 'Files' }).waitFor()
      await page.evaluate(() => window.dispatchEvent(new CustomEvent('tether-undo-step', { detail: { id: 'u000000000009',
        label: 'Started tab `Fix `PATH` lookup`', started: { pane: '%2', name: 'Fix `PATH` lookup' } } })))
      const phoneStarted = toast.filter({ hasText: 'Started tab' })
      await phoneStarted.waitFor({ state: 'visible' })
      check(`${width}px: a name with backticks shows whole, in bold`, await phoneStarted.locator('.undo-name').textContent() === 'Fix `PATH` lookup', await phoneStarted.textContent())
      const phoneBox = await phoneStarted.boundingBox()
      check(`${width}px: the started-tab toast fits the screen`, phoneBox && phoneBox.x >= 0 && phoneBox.x + phoneBox.width <= width, JSON.stringify(phoneBox))
      await phoneStarted.getByRole('button', { name: 'Open Fix `PATH` lookup' }).click()
      await page.locator('.chat-panel[data-pane="%2"]').waitFor({ state: 'visible' })
      check(`${width}px: Open from Files shows the started tab's chat`, await toast.count() === 0
        && await page.locator('.phone-tabbar button[aria-current="page"]', { hasText: 'Chats' }).count() === 1)

      // From a terminal view, Open shows the new tab's chat, not its terminal: the chat or terminal view is kept per tab.
      await page.locator('.phone-tabbar button', { hasText: 'Terminals' }).click()
      await page.locator('.phone-tabbar button[aria-current="page"]', { hasText: 'Terminals' }).waitFor()
      check(`${width}px: Terminals shows the terminal view of the open tab`, await page.locator('.chat-panel[data-pane="%2"] .terminal-toggle[aria-pressed="true"]').count() === 1)
      await page.evaluate(() => window.dispatchEvent(new CustomEvent('tether-undo-step', { detail: { id: 'u00000000000a',
        label: 'Started tab `Deploy fix`', started: { pane: '%1', name: 'Deploy fix' } } })))
      const fromTerminal = toast.filter({ hasText: 'Started tab Deploy fix' })
      await fromTerminal.waitFor({ state: 'visible' })
      await fromTerminal.getByRole('button', { name: 'Open Deploy fix' }).click()
      await page.locator('.chat-panel[data-pane="%1"]').waitFor({ state: 'visible' })
      await page.locator('.phone-tabbar button[aria-current="page"]', { hasText: 'Chats' }).waitFor()
      check(`${width}px: Open from Terminals shows the started tab's chat`, await toast.count() === 0
        && await page.locator('.chat-panel[data-pane="%1"] .terminal-toggle[aria-pressed="false"]').count() === 1, await page.locator('.chat-panel[data-pane="%1"] .terminal-toggle').getAttribute('aria-pressed').catch(() => 'none'))
      // A started tab last seen in its terminal (%2, above) still opens in its chat.
      await page.evaluate(() => window.dispatchEvent(new CustomEvent('tether-undo-step', { detail: { id: 'u00000000000b',
        label: 'Started tab `Docs pass`', started: { pane: '%2', name: 'Docs pass' } } })))
      const savedTerminal = toast.filter({ hasText: 'Started tab Docs pass' })
      await savedTerminal.waitFor({ state: 'visible' })
      await savedTerminal.getByRole('button', { name: 'Open Docs pass' }).click()
      await page.locator('.chat-panel[data-pane="%2"]').waitFor({ state: 'visible' })
      await page.locator('.chat-panel[data-pane="%2"] .terminal-toggle[aria-pressed="false"]').waitFor({ timeout: 3000 }).catch(() => {})
      check(`${width}px: Open shows the chat of a tab last seen in its terminal`, await page.locator('.chat-panel[data-pane="%2"] .terminal-toggle[aria-pressed="false"]').count() === 1
        && await page.locator('.phone-tabbar button[aria-current="page"]', { hasText: 'Chats' }).count() === 1)
    }
    await page.clock.install()
    for (const width of [1280, 320]) {
      await open(width, 900)
      const entry = entries[1]
      const thread = '12345678-1234-1234-1234-123456789abc'
      const undoOffer = { pane: '%2', thread, project: 'a1a1a1a1a1a1', name: 'Alpha work', session: 'alpha' }
      const redoOffer = { pane: '%2', thread, project: 'b2b2b2b2b2b2', name: 'Beta work', session: 'beta' }
      Object.assign(entry, { label: 'Moved `Docs pass` to session `beta`', restart: { undo: undoOffer, redo: redoOffer },
        // One warning without a final period and one with: the toast adds exactly one period before the offer.
        warnings: { undo: 'Tether kept an extra shell tab', redo: 'Close it from the sidebar.' } })
      await page.evaluate(() => {
        window.undoAnnouncements = 0
        window.addEventListener('tether-undo-step', () => window.undoAnnouncements++)
      })
      await away()
      await page.keyboard.press(`${mod}+z`)
      const undone = toast.filter({ hasText: 'Undid:' })
      await undone.waitFor({ state: 'visible' })
      const actions = () => toast.locator('.undo-toast-action').allTextContents()
      check(`${width}px: Undo shows one toast with Restart and Redo`, await toast.count() === 1
        && await toast.locator('.undo-toast-text').textContent() === `Undid: ${entry.label}. Tether kept an extra shell tab. Restart this tab to load project Alpha work.`
        && (await actions()).join() === 'Restart,Redo', await toast.textContent())
      const bounds = await toast.boundingBox()
      check(`${width}px: the Restart toast fits the screen`, bounds && bounds.x >= 0 && bounds.x + bounds.width <= width)
      await page.screenshot({ path: path.join(SHOTS, `undo-restart-${width}.png`) })
      await page.mouse.move(0, 0)
      await page.clock.fastForward(8001)
      check(`${width}px: the Restart offer stays past eight seconds`, await undone.getByRole('button', { name: 'Restart', exact: true }).isVisible())

      await undone.getByRole('button', { name: 'Redo', exact: true }).click()
      const redone = toast.filter({ hasText: 'Redid:' })
      await redone.waitFor({ state: 'visible' })
      check(`${width}px: Redo shows the destination offer with Undo second`, await toast.count() === 1
        && await toast.locator('.undo-toast-text').textContent() === `Redid: ${entry.label}. Close it from the sidebar. Restart this tab to load project Beta work.`
        && (await actions()).join() === 'Restart,Undo', await toast.textContent())
      check(`${width}px: the Undo and Redo responses emit no step announcement`, await page.evaluate(() => window.undoAnnouncements) === 0)

      await redone.getByRole('button', { name: 'Undo', exact: true }).click()
      const restart = undone.getByRole('button', { name: 'Restart', exact: true })
      // Cannot verify (server/restart_tab.py): the server asks first and restarts only with the token of a yes.
      // Only doubts that cannot hide recorded work get a confirm (codex_tasks.py allowlist); exact server texts.
      const reasons = ['Codex can run temporary side chats and reviewer threads that leave no history.',
        'Codex history shows an open turn. Tether cannot verify that it ended.']
      const moved = { pane: '%2', thread, project: undoOffer.project, session: 'alpha' }
      restartAnswers = [{ json: { status: 'confirm', reasons, token: 'tok-1' } }]
      await restart.press('Enter')
      const unverified = toast.filter({ hasText: 'Tether could not fully check this tab.' })
      await unverified.waitFor({ state: 'visible' })
      const anyway = unverified.getByRole('button', { name: 'Restart anyway…', exact: true })
      check(`${width}px: cannot verify shows the first reason and Restart anyway, and nothing restarts`,
        await unverified.locator('.undo-toast-text').textContent() === `Tether could not fully check this tab. ${reasons[0]} (1 more)`
        && await anyway.isVisible() && restarted.length === 1 && JSON.stringify(restarted[0]) === JSON.stringify(moved), JSON.stringify(restarted))
      await anyway.press('Enter')
      const dialog = page.getByRole('alertdialog', { name: 'Restart without a full check?' })
      await dialog.waitFor({ state: 'visible' })
      const cancel = dialog.getByRole('button', { name: 'Cancel', exact: true })
      const yes = dialog.getByRole('button', { name: 'Restart anyway', exact: true })
      check(`${width}px: the confirm lists every reason and the warning, with Cancel focused`,
        (await dialog.locator('#restart-confirm-reasons li').allTextContents()).join('|') === reasons.join('|')
        && (await dialog.locator('#restart-confirm-warning').textContent()).includes('the restart ends it')
        && await cancel.evaluate(element => element === document.activeElement))
      const box = await dialog.boundingBox()
      check(`${width}px: the confirm fits the screen`, box && box.x >= 0 && box.x + box.width <= width)
      await page.keyboard.press('Escape')
      await dialog.waitFor({ state: 'hidden' })
      check(`${width}px: Escape closes the confirm without a restart and keeps the offer`, restarted.length === 1 && await anyway.isVisible())
      await anyway.press('Enter')
      await dialog.waitFor({ state: 'visible' })
      await page.keyboard.press('Tab')
      const ring = await yes.evaluate(element => element === document.activeElement && element.matches(':focus-visible')
        && getComputedStyle(element).outlineStyle !== 'none' && parseFloat(getComputedStyle(element).outlineWidth) >= 2)
      check(`${width}px: Tab reaches Restart anyway with a visible focus ring`, ring)
      await page.screenshot({ path: path.join(SHOTS, `undo-restart-anyway-${width}.png`) })
      // The tab changed after the yes: the server asks again with new reasons, and the dialog says so.
      const later = ['Codex history shows an open turn. Tether cannot verify that it ended.']
      restartAnswers = [{ json: { status: 'confirm', reasons: later, token: 'tok-2', changed: true } }]
      await page.keyboard.press('Enter')
      await dialog.locator('#restart-confirm-changed').waitFor({ state: 'visible' })
      check(`${width}px: a changed answer keeps the dialog with the new reasons`, restarted.length === 2
        && JSON.stringify(restarted[1]) === JSON.stringify({ ...moved, confirmed: 'tok-1' })
        && (await dialog.locator('#restart-confirm-reasons li').allTextContents()).join('|') === later.join('|'), JSON.stringify(restarted))
      await yes.press('Enter')
      await toast.filter({ hasText: 'Restarted. The tab now loads project Alpha work.' }).waitFor({ state: 'visible' })
      check(`${width}px: Restart anyway restarts with the newest token and closes the dialog`, restarted.length === 3
        && JSON.stringify(restarted[2]) === JSON.stringify({ ...moved, confirmed: 'tok-2' }) && !await dialog.isVisible(), JSON.stringify(restarted))
      restarted = []
    }
    check('no page errors', !pageErrors.length, pageErrors.join('; '))
  } catch (error) {
    if (page) await page.screenshot({ path: path.join(SHOTS, 'error.png') }).catch(() => {})
    check('runner', false, error.message.split('\n')[0] + ' | ' + pageErrors.join('; '))
  } finally {
    if (page) await page.close().catch(() => {})
    if (browser) await browser.close().catch(() => {})
    if (server) { server.closeAllConnections(); await new Promise(resolve => server.close(resolve)) }
    console.log(`undo: ${failed ? 'FAIL' : 'PASS'}`)
    if (failed) process.exitCode = 1
  }
}

main()
