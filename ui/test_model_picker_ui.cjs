// The model popover (ModelPicker.tsx): a choice applies at once, an effort pick always sends its level, the live
// footer wins over a cached list, errors show in place, and a phone gets a bottom sheet.
// Every API request stays in this page's fixtures; no terminal is touched.
const http = require('node:http')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, serveLocal, shotsDir, prefsStore } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = shotsDir('model-picker')
const owner = { id: '%1', tmux_session: '$1', label: 'project:0.1', pane_name: 'Model test', agent: 'claude', dir: '/srv/project', state: 'Idle', writable: true, thread: 't1', approval: null, ask: null }
const OPTIONS = { agent: 'claude', efforts: ['low', 'medium', 'high', 'xhigh', 'max'], current_effort: 'medium',
  models: [{ id: 'default', label: 'Default (recommended)', current: false }, { id: 'opus', label: 'Opus 5.5', current: true }, { id: 'opus1m', label: 'Opus 5.5 with 1M context (billed as extra usage)', current: false }, { id: 'sonnet', label: 'Sonnet 5.5', current: false }, { id: 'haiku', label: 'Haiku 5.5', current: false, effort: false }] }
const fixture = {
  sessions: { sessions: [owner], default_thread: 't1' },
  chat: { messages: [], busy: false, thread: 't1', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null, holdEpoch: 'boot:2' },
  footer: { observed: true, holdEpoch: 'boot:1', model: 'Opus 5.5', effort: 'medium', mode: 'default', notices: [], advisor: null },
  'model-options': OPTIONS,
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, stream: {}, 'codex-runs': { pane: '%1', running: 0, runs: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] }, usage: { claude: null, codex: null },
  'work/board': { revision: 1, projects: [], items: [], stages: [] },
}

async function main() {
  let browser, page, server, failed = 0
  const pageErrors = [], applied = [], optionBodies = []
  let optionReads = 0, nextApply = null, nextOptions = null, holdOptions = null, holdApply = null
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
        if (endpoint === 'model-options') { optionReads++; optionBodies.push(route.request().postDataJSON()); if (holdOptions) await holdOptions; if (nextOptions) { const answer = nextOptions; nextOptions = null; return route.fulfill(answer) } }
        if (endpoint === 'model') {
          applied.push(route.request().postDataJSON())
          const answer = nextApply ?? { json: { message: 'Model changed.' } }
          nextApply = null
          if (holdApply) await holdApply
          return route.fulfill(answer)
        }
        return fixture[endpoint] ? route.fulfill({ json: fixture[endpoint] }) : route.fulfill({ status: 404, json: { error: 'Not in this test.' } })
      }
      if (url.origin === origin && url.pathname.startsWith('/chat/')) return serveLocal(route)
      return route.abort('blockedbyclient')
    })
    await page.addInitScript(() => {
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('off'))
      if (!sessionStorage.getItem('model-test-ready')) { localStorage.clear(); sessionStorage.setItem('model-test-ready', '1') }
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ theme: 'system', voiceOff: true, voiceSound: false }))
    })
    const picker = page.locator('dialog.model-pop[open], .model-pop[popover]:popover-open')
    const pill = page.locator('button.pill[aria-label^="Model and effort"]').first()
    const effort = name => picker.locator('.model-effort-track').getByRole('button', { name, exact: true })
    const row = name => picker.locator('.model-rows').getByRole('button', { name, exact: true })
    const openPicker = async () => {
      if (!(await pill.isVisible())) await page.locator('.composer textarea').first().click()
      // The composer grows when it takes focus; anchor only after its top stops moving (two equal frames).
      await page.waitForFunction(() => new Promise(done => { const top = () => document.querySelector('form.composer').getBoundingClientRect().top; const a = top(); requestAnimationFrame(() => requestAnimationFrame(() => done(top() === a && !document.getAnimations().some(item => item.playState === 'running')))) }))
      await pill.filter({ hasText: 'Opus 5.5' }).click()
      await picker.locator('.model-rows').waitFor()
    }
    const close = async () => { await page.keyboard.press('Escape'); await picker.waitFor({ state: 'detached' }) }
    // A pick applies at once, so the whole label, billing note included, must show: nothing clipped, nothing outside.
    const noteShows = width => picker.locator('.model-row-note', { hasText: 'billed' }).evaluate((node, width) => {
      const box = node.getBoundingClientRect(), pop = node.closest('.model-pop').getBoundingClientRect()
      return node.textContent === 'billed as extra usage' && node.scrollWidth <= node.clientWidth + 1 && box.width > 0 && box.right <= Math.min(pop.right, width) + 1
    }, width)

    await page.setViewportSize({ width: 1280, height: 900 })
    await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
    await openPicker()
    check('model-options uses the newer chat epoch', optionBodies.at(-1)?.holdEpoch === 'boot:2', JSON.stringify(optionBodies.at(-1)))
    const box = await picker.boundingBox(), composer = await page.locator('form.composer').boundingBox()
    check('1280: a popover, not a sheet', await picker.evaluate(node => node.classList.contains('popover')))
    check('1280: opens above the message box', box && composer && box.y + box.height <= composer.y + 1, JSON.stringify({ box, composer }))
    check('1280: current model checked', await row('Opus 5.5').getAttribute('aria-current') === 'true')
    check('1280: current effort pressed', await effort('Medium').getAttribute('aria-pressed') === 'true')
    check('no Apply button', await picker.getByRole('button', { name: /^Apply/ }).count() === 0)
    check('1280: billing note shows in full', await noteShows(1280))
    await page.screenshot({ path: path.join(SHOTS, 'model-1280.png') })
    // A popover, not a modal: the chat behind it stays usable and nothing else is inert.
    check('1280: not modal', await picker.evaluate(node => !node.matches(':modal') && !document.querySelector('.composer textarea').closest('[inert]')))
    // One Down press moves one row (a single key handler).
    await picker.locator('.model-rows button').first().focus()
    await page.keyboard.press('ArrowDown')
    check('1280: one Down press moves one row', await page.evaluate(() => document.activeElement?.textContent?.trim() === 'Opus 5.5'), await page.evaluate(() => document.activeElement?.textContent))
    await page.keyboard.press('ArrowUp')
    check('1280: one Up press moves one row back', await page.evaluate(() => document.activeElement?.textContent?.startsWith('Default')))
    // A click outside closes it; the pill toggles it.
    await page.locator('form.composer textarea').first().click()
    await picker.waitFor({ state: 'detached' })
    check('1280: a click outside closes it', true)
    await openPicker()
    await pill.click()
    await picker.waitFor({ state: 'detached' })
    check('1280: the pill closes it again', await pill.getAttribute('aria-expanded') === 'false')
    // Short window: the popover stays above the message box and scrolls.
    await page.setViewportSize({ width: 1280, height: 500 })
    await openPicker()
    {
      const pop = await picker.boundingBox(), form = await page.locator('form.composer').boundingBox()
      check('1280x500: stays above the message box', pop && form && pop.y >= 7 && pop.y + pop.height <= form.y + 1, JSON.stringify({ pop, form }))
    }
    await close()
    await page.setViewportSize({ width: 1280, height: 900 })
    await openPicker()

    // An effort pick sends the level, even when it equals what the list said (the list can be stale).
    nextApply = { json: { message: 'Set model to Opus 5.5 for this session only with xhigh effort' } }
    await effort('Xhigh').click()
    await picker.getByText('with xhigh effort').waitFor()
    check('effort pick sends model and effort', JSON.stringify(applied.at(-1)) === JSON.stringify({ session: '%1', thread: 't1', holdEpoch: 'boot:2', model: 'opus', label: 'Opus 5.5', active: true, effort: 'xhigh' }), JSON.stringify(applied.at(-1)))
    check('effort pick: Xhigh pressed, popover stays open', await effort('Xhigh').getAttribute('aria-pressed') === 'true' && await picker.count() === 1)
    check('effort pick: no duplicate toast while open', await page.locator('.toast').filter({ hasText: 'with xhigh effort' }).count() === 0)

    // A model pick sends no effort; the agent keeps its own level for that model.
    const switchResult = { message: 'Set model to Sonnet 5.5 for this session only',
      note: 'Claude re-reads the whole conversation on the next reply.' }
    const switchFeedback = `${switchResult.message} · ${switchResult.note}`
    nextApply = { json: switchResult }
    await row('Sonnet 5.5').click()
    await picker.getByText(switchFeedback, { exact: true }).waitFor()
    await page.screenshot({ path: path.join(SHOTS, 'switch-note-1280.png') })
    check('model pick sends no effort', applied.at(-1).model === 'sonnet' && applied.at(-1).label === 'Sonnet 5.5' && applied.at(-1).effort === null, JSON.stringify(applied.at(-1)))
    check('model pick moves the check', await row('Sonnet 5.5').getAttribute('aria-current') === 'true' && await row('Opus 5.5').getAttribute('aria-current') !== 'true')

    // An error shows in place and changes nothing.
    nextApply = { status: 409, json: { error: 'The terminal is busy. Try again when Claude is idle.' } }
    await row('Haiku 5.5').click()
    await picker.getByRole('alert').filter({ hasText: 'The terminal is busy' }).waitFor()
    check('error keeps the current model', await row('Sonnet 5.5').getAttribute('aria-current') === 'true' && await row('Haiku 5.5').getAttribute('aria-current') !== 'true')
    await close()

    // Reopen: the saved list shows at once while a new one is read, and the live footer marks the model and effort.
    const reads = optionReads
    let release
    holdOptions = new Promise(done => { release = done })
    fixture['model-options'] = { ...OPTIONS, current_effort: 'max' }
    fixture.footer = { ...fixture.footer, model: 'Opus 5.5', effort: 'max' }
    await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
    await pill.filter({ hasText: 'max' }).waitFor({ state: 'attached' })
    await openPicker()
    check('reopen: the saved list shows during one new read', optionReads === reads + 1 && optionBodies.at(-1).refresh === false, `${optionReads} vs ${reads}`)
    check('footer wins over the cache: Opus 5.5 checked', await row('Opus 5.5').getAttribute('aria-current') === 'true')
    check('footer wins over the cache: Max pressed', await effort('Max').getAttribute('aria-pressed') === 'true')
    holdOptions = null; release()
    await picker.locator('.model-pop-refresh:not(:disabled)').waitFor()
    // A model with no effort hides the effort control.
    nextApply = { json: { message: 'Set model to Haiku 5.5 for this session only' } }
    await row('Haiku 5.5').click()
    await picker.getByText('Set model to Haiku 5.5').waitFor()
    check('no-effort model hides the effort control', await picker.locator('.model-effort').count() === 0)
    await close()

    // A live model that the cached list does not hold: read the list again; never send the cache's old "current" id.
    fixture['model-options'] = { ...OPTIONS, models: [...OPTIONS.models.map(item => ({ ...item, current: false })), { id: 'fable', label: 'Fable 5.2', current: true }] }
    fixture.footer = { ...fixture.footer, model: 'Fable 5.2', effort: 'high' }
    await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
    await pill.filter({ hasText: 'Fable 5.2' }).waitFor({ state: 'attached' })
    const before = optionReads
    await pill.filter({ hasText: 'Fable 5.2' }).click()
    await row('Fable 5.2').waitFor()
    check('stale cache: the list is read again', optionReads === before + 1, `${optionReads} vs ${before}`)
    nextApply = { json: { message: 'Set model to Fable 5.2 for this session only with low effort' } }
    await effort('Low').click()
    await picker.getByText('with low effort').waitFor()
    check('stale cache: effort pick sends the live model', applied.at(-1).model === 'fable' && applied.at(-1).label === 'Fable 5.2', JSON.stringify(applied.at(-1)))

    // A refresh that finishes after the footer moved on: the newer footer marks the model.
    holdOptions = new Promise(done => { release = done })
    await picker.getByRole('button', { name: 'Refresh model list' }).click()
    check('refresh asks for a new read', optionBodies.at(-1).refresh === true, JSON.stringify(optionBodies.at(-1)))
    fixture.footer = { ...fixture.footer, model: 'Sonnet 5.5', effort: 'medium' }
    await page.locator('button.pill', { hasText: 'Sonnet 5.5' }).first().waitFor({ state: 'attached', timeout: 15000 })
    holdOptions = null; release()
    await picker.locator('.model-rows button[aria-current="true"]').filter({ hasText: 'Sonnet 5.5' }).waitFor()
    check('late refresh: newer footer wins', await row('Fable 5.2').getAttribute('aria-current') !== 'true')

    // Back from the Codex helper puts focus on the control that opened it, not on the page.
    await picker.getByRole('button', { name: 'Codex helper' }).click()
    await picker.getByRole('button', { name: 'Back to model' }).click()
    await row('Sonnet 5.5').waitFor()
    check('back from Codex helper: focus on its button', await page.evaluate(() => document.activeElement?.textContent === 'Codex helper'))
    await close()
    fixture['model-options'] = OPTIONS

    // Plain "Opus 5.5" is not "Opus 5.5 with 1M context": a live model outside the list marks no row, and an effort
    // pick refuses instead of sending another model's id.
    fixture['model-options'] = { ...OPTIONS, models: OPTIONS.models.filter(item => item.id !== 'opus').map(item => ({ ...item, current: false })) }
    fixture.footer = { ...fixture.footer, model: 'Opus 5.5', effort: 'medium' }
    await page.evaluate(() => localStorage.removeItem('tether.models.claude'))
    await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
    await openPicker()
    check('live model outside the list: no row checked', await picker.locator('.model-rows button[aria-current="true"]').count() === 0)
    const posts = applied.length
    await effort('High').click()
    await picker.getByRole('alert').filter({ hasText: 'Could not tell which model is current' }).waitFor()
    check('live model outside the list: effort pick sends nothing', applied.length === posts, JSON.stringify(applied.at(-1)))
    await close()
    fixture['model-options'] = OPTIONS
    await page.evaluate(() => localStorage.removeItem('tether.models.claude'))

    // Each row has its own levels. Ultracode: on, unknown with the reason, and none for a model without Xhigh.
    const note = picker.locator('#model-ultracode-note')
    const claudeRows = OPTIONS.models.map(item => ({ ...item, efforts: item.id === 'haiku' ? [] : item.id === 'sonnet' ? ['low', 'high'] : OPTIONS.efforts }))
    fixture['model-options'] = { ...OPTIONS, models: claudeRows, ultracode: { supported: true, state: null, reason: 'Not known: test reason.' } }
    for (const width of [320, 1280]) {
      await page.setViewportSize({ width, height: 800 })
      await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
      await openPicker()
      await note.filter({ hasText: 'Not known: test reason.' }).waitFor()
      check(`ultracode ${width}: unknown presses nothing`, await effort('On').getAttribute('aria-pressed') === null && await effort('Off').getAttribute('aria-pressed') === null)
      check(`ultracode ${width}: no sideways scroll`, await picker.evaluate(node => node.scrollWidth <= node.clientWidth + 1))
      await page.screenshot({ path: path.join(SHOTS, `ultracode-${width}.png`) })
      if (width === 320) await picker.getByRole('button', { name: 'Close' }).click()
    }
    nextApply = { json: { message: 'Ultracode on (this session only).', ultracode: true } }
    await effort('On').click()
    await picker.getByText('Ultracode on (this session only).').waitFor()
    check('ultracode: On sends only the switch', JSON.stringify(applied.at(-1)) === JSON.stringify({ session: '%1', thread: 't1', holdEpoch: 'boot:2', ultracode: true }), JSON.stringify(applied.at(-1)))
    check('ultracode: On pressed, no reason left', await effort('On').getAttribute('aria-pressed') === 'true' && !(await note.textContent()).includes('Not known'))
    const readsBefore = optionReads
    nextApply = { json: { message: 'Set model to Sonnet 5.5 for this session only with high effort' } }
    await row('Sonnet 5.5').click()
    await picker.getByText('with high effort').waitFor()
    check('model switch: the levels of the new model, no Ultracode, no new read', await effort('Xhigh').count() === 0 && await effort('High').getAttribute('aria-pressed') === 'true' && await note.count() === 0 && optionReads === readsBefore)
    await close()
    // A switch before the first read ends drops that read: the block must stay.
    fixture.footer = { ...fixture.footer, model: 'Haiku 5.5' }
    await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
    await pill.filter({ hasText: 'Haiku 5.5' }).waitFor({ state: 'attached' })
    holdOptions = new Promise(done => { release = done })
    await pill.filter({ hasText: 'Haiku 5.5' }).click()
    nextApply = { json: { message: 'Set model to Opus 5.5 for this session only with high effort' } }
    await row('Opus 5.5').click()
    await picker.getByText('Set model to Opus 5.5').waitFor()
    holdOptions = null; release()
    await picker.locator('.model-pop-refresh:not(:disabled)').waitFor()
    check('model switch during the first read keeps the Ultracode block', (await note.allTextContents()).join().includes('Not known after this change'))
    fixture.footer = { ...fixture.footer, model: 'Opus 5.5' }
    await close()
    check('ultracode is not saved', !(await page.evaluate(() => localStorage.getItem('tether.models.claude'))).includes('ultracode'))

    // During a turn the menu opens and says why nothing can change.
    fixture.chat = { ...fixture.chat, state: 'Working', busy: true }
    await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
    await openPicker()
    await picker.getByRole('status').filter({ hasText: 'You can change this when the turn ends.' }).waitFor()
    const sent = applied.length
    for (const button of [row('Haiku 5.5'), effort('Low'), effort('On')]) await button.click({ force: true }) // aria-disabled: Playwright would wait
    nextOptions = { status: 502, json: { error: 'Claude did not answer.' } }
    await picker.getByRole('button', { name: 'Refresh model list' }).click()
    await picker.getByRole('status').filter({ hasText: /Claude did not answer\..*You can change this when the turn ends\./ }).waitFor()
    check('working: no change is sent', applied.length === sent && await row('Haiku 5.5').getAttribute('aria-disabled') === 'true')
    await page.screenshot({ path: path.join(SHOTS, 'working-1280.png') })
    await close()
    fixture.chat = { ...fixture.chat, state: 'Idle', busy: false }
    fixture['model-options'] = OPTIONS

    await page.setViewportSize({ width: 320, height: 700 })
    fixture.footer = { ...fixture.footer, model: 'Opus 5.5', effort: 'medium' }
    await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
    await openPicker()
    check('320: a bottom sheet', !(await picker.evaluate(node => node.classList.contains('popover'))))
    check('320: billing note shows in full', await noteShows(320))
    check('320: no sideways scroll', await picker.evaluate(node => node.scrollWidth <= node.clientWidth + 1) && await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    for (const name of ['Low', 'Medium', 'High', 'Xhigh', 'Max']) {
      const size = await effort(name).boundingBox()
      check(`320: ${name} is at least 24 px tall and inside the screen`, size && size.height >= 24 && size.x >= 0 && size.x + size.width <= 320, JSON.stringify(size))
    }
    await page.screenshot({ path: path.join(SHOTS, 'model-320.png') })
    // If the sheet closes during the switch, the same receipt and note appear in the chat toast.
    let finishApply
    holdApply = new Promise(resolve => { finishApply = resolve })
    nextApply = { json: switchResult }
    try {
      await row('Sonnet 5.5').click()
      await picker.getByRole('status').filter({ hasText: 'Switching model' }).waitFor()
      await picker.getByRole('button', { name: 'Close' }).click()
      await picker.waitFor({ state: 'detached' })
    } finally {
      finishApply()
      holdApply = null
    }
    const toast = page.locator('.notice-card[role="status"]').filter({ hasText: switchFeedback })
    await toast.waitFor()
    check('320: switch toast shows the whole note', await toast.evaluate(node => {
      const box = node.getBoundingClientRect(), text = node.querySelector('.notice-text')
      return box.left >= 0 && box.right <= innerWidth && text.scrollWidth <= text.clientWidth + 1
    }))
    await page.screenshot({ path: path.join(SHOTS, 'switch-toast-320.png') })

    // Codex: the server never offers Max or Ultra, but a tab that runs at Max shows it. The live model is a slug
    // ("gpt-6.2-sol") and the row has the drawn name. A pick reads its level from the Codex receipt.
    owner.agent = 'codex'
    // Codex reads its footer from the chat reply, not from the footer route.
    fixture.chat = { ...fixture.chat, agent: 'codex', footer: { model: 'gpt-6.2-sol', effort: 'max' } }
    fixture['model-options'] = { agent: 'codex', efforts: [], current_effort: 'max',
      models: ['GPT-6.2 Sol', 'GPT-6.2 Mini'].map((label, at) => ({ id: String(at + 1), label, current: false, efforts: ['low', 'medium', 'high', 'xhigh'] })) }
    for (const width of [320, 1280]) {
      await page.setViewportSize({ width, height: 800 })
      await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
      if (!(await pill.isVisible())) await page.locator('.composer textarea').first().click()
      await page.waitForFunction(() => new Promise(done => { const top = () => document.querySelector('form.composer').getBoundingClientRect().top; const a = top(); requestAnimationFrame(() => requestAnimationFrame(() => done(top() === a && !document.getAnimations().some(item => item.playState === 'running')))) }))
      await pill.filter({ hasText: 'gpt-6.2-sol' }).click()
      await picker.locator('.model-rows').waitFor()
      check(`codex ${width}: Max pressed from the footer`, await effort('Max').getAttribute('aria-pressed') === 'true')
      const pop = await picker.boundingBox()
      check(`codex ${width}: Ultra is not offered`, await effort('Ultra').count() === 0)
      for (const name of ['Low', 'Medium', 'High', 'Xhigh', 'Max']) {
        const chip = effort(name), size = await chip.boundingBox()
        const whole = await chip.evaluate(node => node.scrollWidth <= node.clientWidth + 1)
        check(`codex ${width}: ${name} whole, at least 24 px tall, inside the picker`, whole && size && pop && size.height >= 24 && size.x >= pop.x && size.x + size.width <= pop.x + pop.width + 1, JSON.stringify({ size, pop, whole }))
      }
      check(`codex ${width}: Max says it uses limits faster`, await effort('Max').getAttribute('title') === 'Uses usage limits faster')
      await page.screenshot({ path: path.join(SHOTS, `model-codex-${width}.png`) })
      if (width === 1280) {
        nextApply = { json: { message: 'Model changed to gpt-6.2-sol high for this session only' } }
        await effort('High').click()
        await picker.getByText('high for this session only').waitFor()
        check('codex: an effort pick sends the active model', JSON.stringify(applied.at(-1)) === JSON.stringify({ session: '%1', thread: 't1', model: '1', label: 'GPT-6.2 Sol', active: true, effort: 'high' }), JSON.stringify(applied.at(-1)))
        check('codex: the receipt presses High', await effort('High').getAttribute('aria-pressed') === 'true' && await effort('Max').count() === 0)
        nextApply = { json: { message: 'Model changed to gpt-6.2-mini for this session only' } }
        await row('GPT-6.2 Mini').click()
        await picker.getByText('gpt-6.2-mini for this session only').waitFor()
        check('codex: a model pick is not marked active', applied.at(-1).active === false && applied.at(-1).effort === null, JSON.stringify(applied.at(-1)))
        await close()
      } else {
        await picker.getByRole('button', { name: 'Close' }).click()
        await picker.waitFor({ state: 'detached' })
      }
    }

    // Antigravity (TUI and ACP): freshly fetched live options win over stale chat usage, so clicking the stale
    // usage model still sends a model change instead of being ignored as already current (#24).
    const agyOptions = {
      agent: 'antigravity',
      efforts: ['low', 'high'],
      current_effort: 'low',
      models: [
        { id: 'gemini-4-neon', label: 'Gemini 4 Neon', current: false, effort: true },
        { id: 'gemini-4-carbon', label: 'Gemini 4 Carbon', current: true, effort: true },
      ],
    }
    for (const channel of ['tui', 'acp']) {
      owner.agent = 'antigravity'
      owner.agent_channel = channel === 'acp' ? 'acp' : undefined
      fixture.chat = {
        ...fixture.chat,
        agent: 'antigravity',
        agent_channel: channel === 'acp' ? 'acp' : undefined,
        footer: undefined,
        usage: { model: channel === 'acp' ? 'Gemini 4 Neon (High)' : 'Gemini 4 Neon' },
      }
      fixture.footer = channel === 'acp'
        ? { mode: 'default', model: 'Gemini 4 Neon (High)' }
        : { mode: 'default' }
      fixture['model-options'] = channel === 'acp' ? { ...agyOptions, channel: 'acp' } : agyOptions
      for (const width of [320, 1280]) {
        await page.setViewportSize({ width, height: 800 })
        await page.evaluate(() => {
          for (const key of Object.keys(localStorage)) {
            if (key.startsWith('tether.models.')) localStorage.removeItem(key)
          }
        })
        await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
        if (!(await pill.isVisible())) await page.locator('.composer textarea').first().click()
        await page.waitForFunction(() => new Promise(done => { const top = () => document.querySelector('form.composer').getBoundingClientRect().top; const a = top(); requestAnimationFrame(() => requestAnimationFrame(() => done(top() === a && !document.getAnimations().some(item => item.playState === 'running')))) }))
        await pill.click()
        await picker.locator('.model-rows').waitFor()
        check(`antigravity ${channel} ${width}: fetched Carbon wins over stale usage Neon`,
          await row('Gemini 4 Carbon').getAttribute('aria-current') === 'true'
          && await row('Gemini 4 Neon').getAttribute('aria-current') !== 'true')
        const beforeApply = applied.length, readsNow = optionReads
        nextApply = { json: { message: 'Model changed to Gemini 4 Neon.' } }
        await row('Gemini 4 Neon').click()
        await picker.getByText('Model changed to Gemini 4 Neon.').waitFor()
        check(`antigravity ${channel} ${width}: clicking Neon sends model change`,
          applied.length === beforeApply + 1
          && applied.at(-1).model === 'gemini-4-neon'
          && applied.at(-1).label === 'Gemini 4 Neon'
          && applied.at(-1).active === false,
          JSON.stringify(applied.at(-1)))
        if (width === 1280) {
          await close()
          await pill.click()
          await picker.locator('.model-pop-refresh:not(:disabled)').waitFor()
          check(`antigravity ${channel}: a second open reads the terminal list no more`, optionReads === readsNow + (channel === 'acp' ? 1 : 0))
          await close()
        } else {
          await picker.getByRole('button', { name: 'Close' }).click()
          await picker.waitFor({ state: 'detached' })
        }
      }
    }
    check('no page errors', pageErrors.length === 0, pageErrors.join('\n'))
  } catch (error) {
    failed++; console.log(`FAIL ${error.stack}`)
  } finally {
    await page?.close().catch(() => {})
    // A shared (CDP) browser disconnects; a local one exits. Either way, no open socket keeps node alive.
    await browser?.close().catch(() => {})
    server?.close()
  }
  if (failed) { console.log(`${failed} failed`); process.exit(1) }
  console.log('all passed')
}
main()
