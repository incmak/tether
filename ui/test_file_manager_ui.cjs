// The file manager in a real browser, on fixtures: grid thumbnails, the path bar and the panel beside a chat.
const { strict: assert } = require('node:assert')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, shotsDir, emptyApiFixtures, prefsStore } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = shotsDir('file-manager')
const ORIGIN = 'http://tether.test'
const NOW = Math.floor(Date.now() / 1000)
const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==', 'base64')
const pane = { id: '%3', tmux_session: '$1', session_name: 'fixture', label: 'fixture', pane_name: 'Fixture chat', agent: 'claude', dir: '~/project', state: 'Idle', writable: true, thread: 't3', approval: null, ask: null }
const sessions = { sessions: [pane], default_thread: 't3' }
const file = (name, kind, size) => ({ name, dir: false, kind, size, modified: NOW })
const folder = name => ({ name, dir: true, kind: 'folder', size: null, modified: NOW })
const PICS = Array.from({ length: 120 }, (_, i) => file(`photo_${String(i).padStart(3, '0')}.png`, 'image', i === 1 ? 2000 : 20_000_000))
const FOLDERS = {
  '~': [folder('pics'), folder('docs'), folder('project')],
  '~/pics': PICS,
  '~/docs': [folder('old'), file('notes.txt', 'text', 40), file('plan.md', 'text', 80)],
  '~/docs/old': [],
  '~/docs/a folder with a very long name that is wider than a phone': [],
  '~/project': [folder('src'), file('NOTICE', 'other', 90), file('README.md', 'text', 90), file('a_long_file_name_that_has_to_shorten_in_a_narrow_panel.txt', 'text', 90)],
  '~/project/src': [file('main.py', 'code', 12)],
}
const mime = { '.html': 'text/html', '.js': 'text/javascript', '.mjs': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }
const fixture = {
  ...emptyApiFixtures,
  chat: { messages: [], busy: false, thread: 't3', agent: 'claude', writable: true, session: '%3', earlier: 0, limit: 100, state: 'Idle', approval: null },
  footer: { observed: true, model: 'Opus 5.5', mode: 'default', notices: [] },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, 'codex-runs': { pane: '%3', running: 0, runs: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] }, usage: { claude: null, codex: null }, 'work/board': { projects: [], items: [] },
}

async function open(browser, width, height, stored = {}) {
  const context = await browser.newContext({ serviceWorkers: 'block', hasTouch: width < 900, viewport: { width, height } })
  const page = await context.newPage()
  page.setDefaultTimeout(10000)
  const errors = [], net = { thumbs: [], raw: [], live: new Set(), most: 0, stopped: 0, hold: false, held: [], places: null, sessions: [], layouts: [] }
  page.on('pageerror', error => errors.push(error.stack))
  page.on('requestfailed', request => { if (net.live.delete(request.url())) net.stopped++ })
  const prefs = prefsStore({ prefs: { voiceOff: true } })
  const listed = asked => {
    const at = asked.replace(/^\/srv\/me/, '~').replace(/(.)\/$/, '$1').replace(/\/[^/]+\/\.\.$/, '')
    if (FOLDERS[at]) return { path: at, dir: true }
    const parent = at.slice(0, at.lastIndexOf('/')), entry = FOLDERS[parent]?.find(item => item.name === at.slice(parent.length + 1))
    return entry && { path: at, parent, ...entry }
  }
  await page.routeWebSocket('**/*', socket => socket.close())
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url())
    if (url.origin !== ORIGIN) return route.abort('blockedbyclient')
    if (url.pathname.startsWith('/mobile/api/')) {
      const key = url.pathname.slice('/mobile/api/'.length), asked = url.searchParams.get('path') || ''
      if (key === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
      if (key === 'sessions') return route.fulfill({ json: sessions })
      if (key === 'stream') return route.fulfill({ status: 204, body: '' })
      if (key === 'saved-layouts/save') { const { name, snap, tabs } = request.postDataJSON(); net.layouts = [{ id: 'a00000000001', name, snap, tabs, created: 1, updated: 1, used: 1 }]; return route.fulfill({ json: { layouts: net.layouts, layout: net.layouts[0] } }) }
      if (key.startsWith('saved-layouts')) return route.fulfill({ json: { layouts: net.layouts, layout: net.layouts[0] } })
      if (key === 'files/places') await net.places
      if (key === 'files/places') return route.fulfill({ json: { pinned: ['~/pics'], sessions: net.sessions, disk: { used: 1234, total: 12345678 }, home: '~' } })
      if (key === 'files/list') {
        const rows = FOLDERS[asked]
        return rows ? route.fulfill({ json: { path: asked, entries: rows, truncated: false, repo: null } }) : route.fulfill({ status: 404, json: { error: 'That folder does not exist.' } })
      }
      if (key === 'files/stat') {
        const found = listed(asked)
        return found ? route.fulfill({ json: { size: null, modified: NOW, kind: 'folder', git: null, dir: false, name: found.path.split('/').pop(), ...found } }) : route.fulfill({ status: 404, json: { error: 'That path does not exist.' } })
      }
      if (key === 'files/preview') return route.fulfill({ json: /\.png$/.test(asked) ? { kind: 'image' } : { kind: 'text', lines: ['One line.'], truncated: false } })
      if (key === 'files/thumb') {
        net.thumbs.push(asked)
        // photo_001 stands for a kind the server cannot resize.
        if (asked.endsWith('photo_001.png')) return route.fulfill({ status: 415, json: { error: 'No thumbnail.' } })
        net.live.add(request.url()); net.most = Math.max(net.most, net.live.size)
        const answer = () => { if (net.live.delete(request.url())) return route.fulfill({ contentType: 'image/webp', body: PNG }).catch(() => {}) }
        if (net.hold) net.held.push(answer); else setTimeout(answer, 15)
        return
      }
      if (key === 'files/raw') { net.raw.push(asked); return route.fulfill(/\.png$/.test(asked) ? { contentType: 'image/png', body: PNG } : { contentType: 'text/plain', body: 'One line.' }) }
      return route.fulfill({ json: key.startsWith('chat') ? fixture.chat : fixture[key] || {} })
    }
    const at = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.resolve(DIST, '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
    if (!at.startsWith(DIST + path.sep)) return route.fulfill({ status: 404, body: '' })
    try { return await route.fulfill({ contentType: mime[path.extname(at)] || 'application/octet-stream', body: await fs.readFile(at) }) } catch { return route.fulfill({ status: 404, body: '' }).catch(() => {}) }
  })
  await page.addInitScript(items => { if (!sessionStorage.getItem('kept')) { sessionStorage.setItem('kept', '1'); for (const [key, value] of Object.entries(items)) localStorage.setItem(key, JSON.stringify(value)) } }, stored)
  await page.goto(`${ORIGIN}/chat/?session=%253`)
  await page.locator('.chat-panel').first().waitFor()
  const shot = name => page.screenshot({ path: path.join(SHOTS, `${width}-${name}.png`) })
  const settle = async (ok, what) => { for (let i = 0; i < 100; i++) { if (await ok()) return; await page.waitForTimeout(50) } assert.fail(what) }
  return { context, page, net, errors, shot, settle }
}
const inFolder = at => ({ 'tether-files': { tabs: [{ id: 1, path: at, back: [], fwd: [] }], active: 0, view: 'grid', session: '%3' } })
const toFiles = page => page.locator('.app-rail').getByRole('button', { name: 'Files', exact: true }).click()

async function thumbnails(browser) {
  const { context, page, net, errors, shot, settle } = await open(browser, 1280, 800, inFolder('~/pics'))
  net.hold = true
  await toFiles(page)
  await page.locator('.fx-tile').nth(119).waitFor({ state: 'attached' })
  await settle(() => net.live.size === 4, 'four thumbnails load at once')
  await page.waitForTimeout(300)
  assert.equal(net.live.size, 4, 'and no more while they run')
  assert.deepEqual(net.raw.filter(at => !at.endsWith('photo_001.png')), [], 'the grid never asks for a big original')
  // A full view does not wait behind the grid.
  await page.locator('.fx-tile').first().dblclick()
  await page.locator('dialog[open]').waitFor()
  await settle(() => net.raw.includes('~/pics/photo_000.png'), 'the full picture is asked for while thumbnails hang')
  await settle(() => ![...net.live].some(url => !url.includes('photo_000')) && net.stopped >= 3, 'the running thumbnails stop')  // photo_000 is the stand-in of the full view
  const asked = net.thumbs.filter(at => at !== '~/pics/photo_000.png').length
  await page.waitForTimeout(300)
  assert.equal(net.thumbs.filter(at => at !== '~/pics/photo_000.png').length, asked, 'none start while the full view is open')
  net.hold = false; net.held.splice(0).forEach(answer => void answer()); net.most = 0
  await page.keyboard.press('Escape')
  await page.locator('dialog[open]').waitFor({ state: 'detached' })
  await settle(() => page.locator('.fx-tile').nth(5).locator('img').evaluate(img => img.complete && img.naturalWidth > 0), 'they start again after it closes')
  await settle(() => net.raw.includes('~/pics/photo_001.png'), 'a small file stands in when the server has no thumbnail')
  await page.waitForTimeout(300)
  assert(new Set(net.thumbs).size < 100, `only thumbnails near the visible part load, not ${new Set(net.thumbs).size}`)
  assert(!net.thumbs.includes('~/pics/photo_119.png'))
  await page.locator('.fx-tile').last().scrollIntoViewIfNeeded()
  await settle(() => net.thumbs.includes('~/pics/photo_119.png'), 'scrolling loads the rest')
  assert(net.most > 0 && net.most <= 4, `at most 4 at once, saw ${net.most}`)
  await shot('grid')
  assert.deepEqual(errors, [])
  await context.close()
}

async function pathBar(browser) {
  const { context, page, errors, shot } = await open(browser, 1280, 800, { 'tether-files': { ...inFolder('~')['tether-files'], view: 'list' } })
  await toFiles(page)
  const input = page.getByRole('textbox', { name: 'File or folder path' }), here = name => page.locator('.fx-path [aria-current="page"]').getByText(name, { exact: true }).waitFor()
  await page.getByRole('row', { name: /pics/ }).waitFor()
  await page.keyboard.press('Alt+d')
  assert.equal(await input.inputValue(), '~')
  await input.fill('~/docs/nope')
  await page.keyboard.press('Enter')
  await page.getByRole('alert').getByText('That path does not exist.').waitFor()
  assert.equal(await input.getAttribute('aria-invalid'), 'true')
  await shot('path-error')
  await page.keyboard.press('Escape')
  await input.waitFor({ state: 'detached' })
  await here('Home')
  // Click on the free part of the bar.
  const bar = await page.locator('.fx-path ol').boundingBox()
  await page.mouse.click(bar.x + bar.width - 10, bar.y + bar.height / 2)
  await input.fill('"/srv/me/docs/"')
  await page.keyboard.press('Enter')
  await here('docs')
  await page.waitForFunction(() => document.activeElement?.getAttribute('data-path') === '~/docs/old')
  // / starts a path from the list; a file opens over its folder.
  await page.keyboard.press('~')
  assert.equal(await input.inputValue(), '~')
  await page.keyboard.type('/project/README.md')
  await page.keyboard.press('Enter')
  await page.locator('dialog[open]').getByText('README.md').first().waitFor()
  await shot('path-file')
  await page.keyboard.press('Escape')
  await page.locator('dialog[open]').waitFor({ state: 'detached' })
  await here('project')
  await page.waitForFunction(() => document.activeElement?.getAttribute('data-path') === '~/project/README.md')
  // A text file whose name does not say so opens too.
  await page.keyboard.press('Alt+d')
  await input.fill('~/project/NOTICE')
  await page.keyboard.press('Enter')
  await page.locator('dialog[open]').getByText('NOTICE').first().waitFor()
  await page.keyboard.press('Escape')
  await page.locator('dialog[open]').waitFor({ state: 'detached' })
  await page.waitForFunction(() => document.activeElement?.getAttribute('data-path') === '~/project/NOTICE')
  // From the search box too.
  await page.locator('.fx-search input').focus()
  await page.keyboard.press('Alt+d')
  await input.fill('..')
  await page.keyboard.press('Enter')
  await here('Home')
  assert.deepEqual(errors, [])
  await context.close()
}

/** The chat's folder arrives late. It does not close the path bar or replace a typed folder. */
async function latePlaces(browser) {
  const { context, page, net, errors } = await open(browser, 1280, 800, { 'tether-files': { ...inFolder('~')['tether-files'], session: '%9' } })
  const input = page.getByLabel('File or folder path'), here = page.locator('.fx-path [aria-current]')
  net.sessions = [{ session: '%3', cwd: '~/pics' }]
  let answer
  net.places = new Promise(done => { answer = done })
  await toFiles(page)
  await page.locator('.fx-tile').first().waitFor()
  await page.keyboard.press('Alt+d')
  await input.fill('~/docs')
  const arrived = page.waitForResponse(/files\/places/)
  answer()
  await arrived
  await page.waitForTimeout(200)
  assert.equal(await input.inputValue(), '~/docs', 'the path bar stays open')
  await input.press('Enter')
  await input.waitFor({ state: 'detached' })
  await page.waitForTimeout(200)
  assert.equal(await here.innerText(), 'docs')
  assert.deepEqual(errors, [])
  await context.close()
  // The answer comes after the move.
  const late = await open(browser, 1280, 800, { 'tether-files': { ...inFolder('~')['tether-files'], session: '%9' } })
  late.net.sessions = net.sessions
  late.net.places = new Promise(done => { answer = done })
  await toFiles(late.page)
  await late.page.locator('.fx-tile').first().waitFor()
  await late.page.keyboard.press('Alt+d')
  await late.page.getByLabel('File or folder path').fill('~/docs')
  await late.page.keyboard.press('Enter')
  await late.page.locator('.fx-path [aria-current]').getByText('docs').waitFor()
  const then = late.page.waitForResponse(/files\/places/)
  answer()
  await then
  await late.page.waitForTimeout(200)
  assert.equal(await late.page.locator('.fx-path [aria-current]').innerText(), 'docs')
  await late.context.close()
  // A cancelled edit and a closed or new tab are visits too: the answer moves nothing.
  const stays = async (what, tabs, act, want) => {
    const run = await open(browser, 1280, 800, { 'tether-files': { tabs: tabs.map((at, id) => ({ id, path: at, back: [], fwd: [] })), active: 0, view: 'grid', session: '%9' } })
    run.net.sessions = net.sessions
    let send
    run.net.places = new Promise(done => { send = done })
    await toFiles(run.page)
    await run.page.locator('.fx-tile').first().waitFor()
    const arrive = async () => { const got = run.page.waitForResponse(/files\/places/); send(); await got; await run.page.waitForTimeout(200) }
    await act(run.page, arrive)
    await run.page.waitForTimeout(200)
    assert.equal(await run.page.locator('.fx-path [aria-current]').innerText(), want, what)
    assert.deepEqual(run.errors, [])
    await run.context.close()
  }
  await stays('Escape after the answer', ['~/docs'], async (at, arrive) => { await at.keyboard.press('Alt+d'); await at.getByLabel('File or folder path').waitFor(); await arrive(); await at.keyboard.press('Escape') }, 'docs')
  await stays('Escape before the answer', ['~/docs'], async (at, arrive) => { await at.keyboard.press('Alt+d'); await at.getByLabel('File or folder path').press('Escape'); await arrive() }, 'docs')
  await stays('a closed tab', ['~/docs', '~/project'], async (at, arrive) => { await at.getByRole('button', { name: 'Close tab docs' }).click(); await arrive() }, 'project')
  await stays('a new tab', ['~/docs'], async (at, arrive) => { await at.getByRole('button', { name: 'New tab' }).click(); await arrive() }, 'Home')
  await stays('no visit: the chat folder opens', ['~/docs'], async (at, arrive) => arrive(), 'pics')
}

/** The folder is part of the layout: a saved layout and Back bring it back to the open panel. */
async function layouts(browser) {
  const { context, page, net, errors, settle } = await open(browser, 1280, 800, inFolder('~/docs'))
  await toFiles(page)
  await page.locator('.explorer:not(.in-panel)').getByRole('button', { name: 'Beside chat' }).click()
  const side = page.locator('.panel-column .explorer'), here = name => side.locator('.fx-path [aria-current="page"]').getByText(name, { exact: true }).waitFor()
  await here('docs')
  await page.locator('.app-rail, .titlebar, header').getByRole('button', { name: /^Layout/ }).first().click()
  await page.getByRole('button', { name: 'Save this layout…' }).click()
  const sheet = page.locator('dialog.saved-layouts-sheet')
  await sheet.getByLabel('Save this layout as').fill('Docs beside')
  await sheet.getByRole('button', { name: 'Save', exact: true }).click()
  await sheet.getByText('Saved “Docs beside”.').waitFor()
  assert.deepEqual(net.layouts[0].snap.panels.cols.flatMap(col => col.items).map(item => item.folder), ['~/docs'])
  await page.keyboard.press('Escape')
  await sheet.waitFor({ state: 'detached' })
  const reopen = async () => {
    await page.keyboard.press('Control+k')
    await page.keyboard.type('Docs beside')
    await page.getByText('Docs beside').first().waitFor()
    await page.keyboard.press('Enter')
    await here('docs')
  }
  // Two fast moves first: the panel ends in the last folder, not in the one between.
  await side.locator('[data-path="~/docs/old"]').dblclick()
  await side.getByRole('button', { name: 'Parent folder' }).click()
  await side.getByRole('button', { name: 'Parent folder' }).click()
  await here('Home')
  await page.waitForTimeout(500)
  await here('Home')
  await reopen()
  // And again, with a move between: the same folder comes back a second time.
  await side.locator('[data-path="~/docs/old"]').dblclick()
  await here('old')
  await reopen()
  await page.waitForTimeout(1500)
  await page.reload()
  await settle(() => side.locator('[data-path="~/docs/notes.txt"]').isVisible(), 'the reopened folder is kept')
  assert.deepEqual(errors, [])
  await context.close()
}

async function panel(browser, width) {
  const { context, page, errors, shot } = await open(browser, width, 800, inFolder('~/docs'))
  await toFiles(page)
  const full = page.locator('.explorer:not(.in-panel)'), side = page.locator('.panel-column .explorer')
  await full.getByRole('button', { name: 'Beside chat' }).click()
  await side.locator('[data-path="~/docs/notes.txt"]').waitFor()
  assert(await page.locator('.chat-panel').first().isVisible(), 'the chat stays next to it')
  assert.equal(await full.count(), 0)
  const fits = () => page.locator('.panel-column .panel').evaluate(root => {
    const box = root.getBoundingClientRect()
    return [...root.querySelectorAll('button, input, a')].filter(node => { const r = node.getBoundingClientRect(); return r.width && r.height && (r.left < box.left - 1 || r.right > box.right + 1) }).map(node => node.getAttribute('aria-label') || node.textContent)
  })
  assert.deepEqual(await fits(), [], 'every control is inside the panel')
  await shot('panel')
  assert(await side.locator('.fx-name').first().evaluate(node => node.getBoundingClientRect().width > 15), 'names stay visible')
  await side.locator('[data-path="~/docs/notes.txt"]').click()
  await side.getByRole('complementary', { name: 'Details' }).getByText('One line.').waitFor()
  assert.deepEqual(await fits(), [])
  await shot('panel-details')
  await side.locator('[data-path="~/docs/notes.txt"]').focus()
  await page.keyboard.press('Alt+d')
  await side.getByRole('textbox', { name: 'File or folder path' }).fill('~/project')
  await page.keyboard.press('Enter')
  await side.locator('[data-path="~/project/src"]').waitFor()
  await page.keyboard.press('Enter')
  await side.locator('[data-path="~/project/src/main.py"]').waitFor()
  await page.keyboard.press('Alt+ArrowLeft')
  await side.locator('[data-path="~/project/README.md"]').waitFor()
  // The folder is part of the saved layout.
  await page.waitForTimeout(1500)
  await page.reload()
  await side.locator('[data-path="~/project/README.md"]').waitFor()
  await side.getByRole('button', { name: 'Open full screen' }).click()
  await full.locator('[data-path="~/project/README.md"]').waitFor()
  // "Beside chat" again moves the open panel; it does not add a second one.
  await full.locator('[data-path="~/project/src"]').dblclick()
  await full.locator('[data-path="~/project/src/main.py"]').waitFor()
  await full.getByRole('button', { name: 'Beside chat' }).click()
  await side.locator('[data-path="~/project/src/main.py"]').waitFor()
  assert.equal(await side.count(), 1)
  assert.deepEqual(errors, [])
  await context.close()
}

async function phone(browser) {
  const { context, page, errors, shot } = await open(browser, 320, 640)
  await page.locator('.phone-tabbar').getByRole('button', { name: 'Files', exact: true }).click()
  await page.getByRole('button', { name: 'Type a path' }).click()
  const input = page.getByRole('textbox', { name: 'File or folder path' })
  await input.fill('~/nope')
  await page.keyboard.press('Enter')
  await page.getByRole('alert').getByText('That path does not exist.').waitFor()
  await shot('phone-path')
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'no sideways scroll')
  await input.fill('~/docs')
  await page.keyboard.press('Enter')
  await page.locator('.xp-title').getByText('docs', { exact: true }).waitFor()
  await page.getByRole('button', { name: 'Type a path' }).click()
  await input.fill('~/docs/a folder with a very long name that is wider than a phone')
  await page.keyboard.press('Enter')
  await page.getByText('This folder is empty').waitFor()
  const pencil = await page.getByRole('button', { name: 'Type a path' }).boundingBox()
  assert(pencil.x > 0 && pencil.x + pencil.width <= 320, 'the pencil stays in view beside a long path')
  await shot('phone-long-path')
  await page.getByRole('button', { name: 'Type a path' }).click()
  await input.fill('/srv/me/project/README.md')
  await page.keyboard.press('Enter')
  await page.getByText('One line.').first().waitFor()
  await shot('phone-file')
  assert.deepEqual(errors, [])
  await context.close()
}

void (async () => {
  await fs.mkdir(SHOTS, { recursive: true })
  const browser = await getBrowser({ local: true })
  let failed = 0
  const parts = { thumbnails, 'path bar': pathBar, 'late places': latePlaces, layouts, 'panel 1280': b => panel(b, 1280), 'panel 1000': b => panel(b, 1000), phone }
  await Promise.all(Object.entries(parts).map(async ([name, run]) => {
    try { await run(browser); console.log(`ok ${name}`) } catch (error) { failed++; console.log(`FAIL ${name}\n${error.stack}`) }
  }))
  await browser.close()
  console.log(failed ? `FAIL: ${failed} parts` : `PASS: file manager UI (screenshots: ${SHOTS})`)
  process.exit(failed ? 1 : 0)
})()
