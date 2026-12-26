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
// A picture with a size and visible edges, so a screenshot shows how the viewer fits it.
const PICTURE = '<svg xmlns="http://www.w3.org/2000/svg" width="1600" height="1000"><rect width="1600" height="1000" fill="#7fb3d5"/><circle cx="1200" cy="260" r="120" fill="#f7dc6f"/><path d="M0 1000 600 380l420 420 200-180 380 380z" fill="#2e6b4f"/><rect x="8" y="8" width="1584" height="984" fill="none" stroke="#fff" stroke-width="16"/></svg>'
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
  const errors = [], net = { thumbs: [], raw: [], live: new Set(), stopped: 0, hold: false, held: [], places: null, sessions: [], layouts: [], posts: [], listDelay: 0 }
  const tree = structuredClone(FOLDERS), trash = new Map()
  net.tree = tree
  const parentOf = at => at.slice(0, at.lastIndexOf('/')), nameOf = at => at.slice(at.lastIndexOf('/') + 1)
  const take = at => { const rows = tree[parentOf(at)], i = rows.findIndex(row => row.name === nameOf(at)); return rows.splice(i, 1)[0] }
  const taken = at => tree[parentOf(at)].some(row => row.name === nameOf(at))
  const put = (folder, row, name = taken(`${folder}/${row.name}`) ? row.name.replace('.', ' (2).') : row.name) => { tree[folder].push({ ...row, name }); tree[folder].sort((a, b) => b.dir - a.dir || (a.name < b.name ? -1 : 1)); return `${folder}/${name}` }
  page.on('pageerror', error => errors.push(error.stack))
  page.on('requestfailed', request => { if (net.live.delete(request.url())) net.stopped++ })
  const prefs = prefsStore({ prefs: { voiceOff: true } })
  const listed = asked => {
    const at = asked.replace(/^\/srv\/me/, '~').replace(/(.)\/$/, '$1').replace(/\/[^/]+\/\.\.$/, '')
    if (tree[at]) return { path: at, dir: true }
    const parent = at.slice(0, at.lastIndexOf('/')), entry = tree[parent]?.find(item => item.name === at.slice(parent.length + 1))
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
        const rows = tree[asked]
        if (net.listDelay) await new Promise(done => setTimeout(done, net.listDelay))
        return rows ? route.fulfill({ json: { path: asked, entries: rows, truncated: false, repo: null } }) : route.fulfill({ status: 404, json: { error: 'That folder does not exist.' } })
      }
      if (key === 'files/search') {
        const q = url.searchParams.get('q').toLowerCase()
        const hits = Object.entries(tree).filter(([at]) => at === asked || at.startsWith(`${asked}/`)).flatMap(([at, rows]) => rows.filter(row => row.name.toLowerCase().includes(q)).map(row => ({ ...row, path: `${at}/${row.name}` })))
        return route.fulfill({ json: { path: asked, q, hits, truncated: false, timed_out: q === 'slow', skipped: { secret: { main: 2, plan: 1 }[q] || 0 } } })
      }
      if (request.method() === 'POST' && key.startsWith('files/')) {
        const body = request.postDataJSON(); net.posts.push([key, body])
        if (key === 'files/delete') return route.fulfill({ json: { done: body.paths.map(from => { const trash_name = `${nameOf(from)}.t`; trash.set(trash_name, take(from)); return { from, trash_name } }), failed: [] } })
        if (key === 'files/restore') return route.fulfill({ json: { done: body.items.map(({ from, trash_name }) => ({ from, path: put(parentOf(from), trash.get(trash_name)) })), failed: [] } })
        if (key === 'files/move') return route.fulfill({ json: { done: body.paths.map(from => ({ from, path: put(body.to, take(from)) })), failed: [] } })
        if (key === 'files/copy') return route.fulfill({ json: { done: body.paths.map(from => ({ from, path: put(body.to, tree[parentOf(from)].find(row => row.name === nameOf(from))) })), failed: [] } })
        if (key === 'files/rename' && taken(`${parentOf(body.path)}/${body.name}`)) return route.fulfill({ status: 409, json: { error: 'An item with that name is already here.', code: 'exists' } })
        if (key === 'files/rename') { const path = put(parentOf(body.path), take(body.path), body.name); return route.fulfill({ json: { from: body.path, path, name: body.name } }) }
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
        net.live.add(request.url())
        const answer = () => { if (net.live.delete(request.url())) return route.fulfill({ contentType: 'image/webp', body: PNG }).catch(() => {}) }
        if (net.hold) net.held.push(answer); else setTimeout(answer, 15)
        return
      }
      if (key === 'files/raw') { net.raw.push(asked); return route.fulfill(/\.png$/.test(asked) ? { contentType: 'image/svg+xml', body: PICTURE } : { contentType: 'text/plain', body: 'One line.' }) }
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
  // The viewer itself shows photo_000 to photo_004: the picture, its neighbours and the filmstrip.
  const behind = at => !/photo_00[0-4]/.test(at)
  net.hold = false; net.held.splice(0).forEach(answer => void answer())
  await page.waitForTimeout(300)
  const asked = net.thumbs.filter(behind).length
  assert(asked <= 4, `no new grid thumbnails start while the full view is open, saw ${asked}`)
  // Count in the page: a stopped request can be reported here only after the next one starts.
  await page.evaluate(() => {
    window.mostThumbs = 0
    new MutationObserver(() => { window.mostThumbs = Math.max(window.mostThumbs, [...document.querySelectorAll('.fx-thumb img[src]')].filter(img => !img.complete).length) })
      .observe(document.body, { subtree: true, childList: true, attributes: true, attributeFilter: ['src'] })
  })
  await page.keyboard.press('Escape')
  await page.locator('dialog[open]').waitFor({ state: 'detached' })
  await settle(() => page.locator('.fx-tile').nth(5).locator('img').evaluate(img => img.complete && img.naturalWidth > 0), 'they start again after it closes')
  await settle(() => net.raw.includes('~/pics/photo_001.png'), 'a small file stands in when the server has no thumbnail')
  await page.waitForTimeout(300)
  assert(new Set(net.thumbs).size < 100, `only thumbnails near the visible part load, not ${new Set(net.thumbs).size}`)
  assert(!net.thumbs.includes('~/pics/photo_119.png'))
  await page.locator('.fx-tile').last().scrollIntoViewIfNeeded()
  await settle(() => net.thumbs.includes('~/pics/photo_119.png'), 'scrolling loads the rest')
  const most = await page.evaluate(() => window.mostThumbs)
  assert(most > 0 && most <= 4, `at most 4 at once, saw ${most}`)
  await shot('grid')
  assert.deepEqual(errors, [])
  await context.close()
}

// Next and previous in the open folder.
async function viewer(browser) {
  const { context, page, net, errors, shot, settle } = await open(browser, 1280, 800, inFolder('~/pics'))
  await toFiles(page)
  const dialog = page.locator('dialog.image-viewer'), name = dialog.locator('.viewer-name'), count = dialog.locator('.viewer-count')
  await page.locator('.fx-tile').first().dblclick()
  await count.getByText('1 / 120').waitFor()
  await page.keyboard.press('ArrowRight')
  await name.getByText('photo_001.png').waitFor()
  await dialog.locator('.viewer-side').last().click()
  await name.getByText('photo_002.png').waitFor()
  await settle(() => net.raw.includes('~/pics/photo_002.png'), 'the next picture loads in full')
  await dialog.getByRole('button', { name: 'View photo_004.png' }).click()
  await count.getByText('5 / 120').waitFor()
  await page.waitForTimeout(400)
  await shot('viewer')
  await page.keyboard.press('ArrowLeft')
  await name.getByText('photo_003.png').waitFor()
  await page.keyboard.press('End')
  await count.getByText('120 / 120').waitFor()
  await page.keyboard.press('Escape')
  await dialog.locator('.viewer-name').waitFor({ state: 'detached' })
  const last = page.locator('[data-path="~/pics/photo_119.png"]')
  await settle(() => last.evaluate(node => node === document.activeElement), 'the grid focuses the picture that was open last')
  const box = await last.boundingBox()
  assert(box.y >= 0 && box.y + box.height <= 801, 'and shows it')
  // One click adds the open picture to the message.
  await last.dblclick()
  await count.getByText('120 / 120').waitFor()
  await dialog.getByRole('button', { name: /^Add to .*message$/ }).click()
  await dialog.locator('.viewer-name').waitFor({ state: 'detached' })
  await page.locator('.composer textarea').filter({ visible: true }).first().waitFor()
  assert.match(await page.locator('.composer textarea').filter({ visible: true }).first().inputValue(), /photo_119\.png/)
  assert.deepEqual(errors, [])
  await context.close()
}

async function search(browser) {
  const { context, page, net, errors, shot } = await open(browser, 1280, 800, inFolder('~/project'))
  await toFiles(page)
  await page.locator('[data-path="~/project/README.md"]').waitFor()
  await page.keyboard.press('Control+f')
  await page.keyboard.type('main')
  const hit = page.locator('[data-path="~/project/src/main.py"]')
  await hit.waitFor()
  assert.equal(await hit.locator('mark').innerText(), 'main')
  assert(await hit.getByText('src', { exact: true }).isVisible(), 'a hit says where it is')
  await page.locator('.fx-status').getByText('2 secret folders were not searched.').waitFor()
  await page.keyboard.press('ArrowDown')
  assert(await hit.evaluate(node => node === document.activeElement), 'Down goes from the field to the first hit')
  await shot('search')
  await page.keyboard.press('Control+f')
  await page.keyboard.press('Control+a'); await page.keyboard.type('plan')
  await page.getByText('0 matches').waitFor()
  await page.getByRole('group', { name: 'Search in' }).getByRole('button', { name: 'Home' }).click()
  await page.locator('[data-path="~/docs/plan.md"]').waitFor()
  await page.keyboard.press('Control+f')
  await page.keyboard.press('Control+a'); await page.keyboard.type('slow')
  await page.getByText(/in the first 5 seconds/).first().waitFor()
  assert.equal(await page.locator('.fx-status').getByText(/secret folders? w/).count(), 0)
  await page.keyboard.press('Escape')
  await page.locator('[data-path="~/project/README.md"]').waitFor()
  assert.deepEqual(net.posts, [])
  assert.deepEqual(errors, [])
  await context.close()
}

async function actions(browser) {
  const { context, page, net, errors, shot, settle } = await open(browser, 1280, 800, { 'tether-files': { ...inFolder('~/docs')['tether-files'], view: 'list' } })
  await toFiles(page)
  const notes = page.locator('[data-path="~/docs/notes.txt"]'), plan = page.locator('[data-path="~/docs/plan.md"]'), old = page.locator('[data-path="~/docs/old"]')
  const undo = page.locator('.file-toast').getByRole('button', { name: 'Undo' })
  // Trash and back.
  await notes.click()
  await page.keyboard.press('Delete')
  await page.getByRole('dialog').getByRole('button', { name: 'Move to trash' }).click()
  await notes.waitFor({ state: 'detached' })
  await shot('undo')
  await undo.click()
  await notes.waitFor()
  // Rename and back.
  await notes.click()
  await page.keyboard.press('F2')
  await page.keyboard.press('Control+a'); await page.keyboard.type('todo.txt'); await page.keyboard.press('Enter')
  await page.locator('[data-path="~/docs/todo.txt"]').waitFor()
  await undo.click()
  await notes.waitFor()
  assert(!net.posts.some(([key]) => key === 'files/move'), 'a rename undo does not move the file')
  // The checkbox adds to the selection, and the arrows still work after it.
  await notes.click()
  await plan.locator('input[type=checkbox]').click()
  await page.getByText('2 selected', { exact: true }).waitFor()
  await page.keyboard.press('ArrowUp')
  await settle(() => notes.evaluate(node => node === document.activeElement), 'arrows work after a click on a checkbox')
  // Cut here, paste in the folder below, and undo.
  await plan.click()
  await page.keyboard.press('Control+x')
  await old.dblclick()
  await page.getByText('This folder is empty').first().waitFor()
  await page.getByRole('button', { name: /^Paste/ }).click()
  await page.locator('[data-path="~/docs/old/plan.md"]').waitFor()
  await undo.click()
  await page.locator('[data-path="~/docs/old/plan.md"]').waitFor({ state: 'detached' })
  await page.keyboard.press('Alt+ArrowLeft')
  await plan.waitFor()
  // Undo of a move when one old name is taken by now: that item says so, and the other one still goes back.
  await notes.click()
  await plan.click({ modifiers: ['Control'] })
  await page.keyboard.press('Control+x')
  await old.dblclick()
  await page.getByText('This folder is empty').first().waitFor()
  await page.keyboard.press('Control+v')
  await page.locator('[data-path="~/docs/old/notes.txt"]').waitFor()
  net.tree['~/docs'].push(file('notes.txt', 'text', 7))
  await undo.click()
  await page.locator('.file-toast').getByText('Put back 1 item. Could not do notes.txt: An item with that name is already here. It is now notes (2).txt.').waitFor()
  await page.getByText('This folder is empty').first().waitFor()
  await page.keyboard.press('Alt+ArrowLeft')
  await plan.waitFor()
  await page.locator('[data-path="~/docs/notes (2).txt"]').waitFor()
  // Keyboard copy and paste.
  await plan.click()
  await page.keyboard.press('Control+c')
  await old.dblclick()
  await page.getByText('This folder is empty').first().waitFor()
  await settle(() => page.locator('.fx-content').evaluate(node => node === document.activeElement), 'an empty folder takes the focus of the row that opened it')
  await page.keyboard.press('Control+v')
  await page.locator('[data-path="~/docs/old/plan.md"]').waitFor()
  // The same keys after a click on a place, and with no focus at all.
  await page.locator('.fx-places').getByRole('button', { name: /^pics/ }).click()
  await page.locator('[data-path="~/pics/photo_000.png"]').waitFor()
  await page.keyboard.press('Control+v')
  await page.locator('[data-path="~/pics/plan.md"]').waitFor()
  await page.keyboard.press('Alt+ArrowLeft')
  await page.locator('[data-path="~/docs/old/plan.md"]').waitFor()
  await page.evaluate(() => document.activeElement.blur())
  await page.keyboard.press('Control+v')
  await page.locator('[data-path="~/docs/old/plan (2).md"]').waitFor()
  // A text field keeps its own paste.
  const pasted = net.posts.length
  await page.keyboard.press('Control+f')
  await page.keyboard.press('Control+v')
  assert.match(await page.locator('.fx-search input').inputValue(), /plan\.md/)
  assert.equal(net.posts.length, pasted)
  await page.keyboard.press('Escape')
  await page.locator('[data-path="~/docs/old/plan.md"]').click()
  // Going back shows the folder at once, from memory.
  net.listDelay = 1500
  const start = Date.now()
  await page.keyboard.press('Alt+ArrowLeft')
  await notes.waitFor()
  assert(Date.now() - start < 1000, 'a folder that was open shows without a wait')
  net.listDelay = 0
  // With no folder left, the key is Tether's own Back again.
  await page.keyboard.press('Alt+ArrowLeft'); await page.keyboard.press('Alt+ArrowLeft'); await page.keyboard.press('Alt+ArrowLeft')
  await page.locator('.explorer').waitFor({ state: 'detached' })
  await toFiles(page)
  await notes.waitFor()
  await page.locator('.fx-sort').click()
  await page.getByRole('menu').waitFor()
  await shot('sort')
  await page.keyboard.press('Escape')
  await notes.click({ button: 'right' })
  await page.getByRole('menu').waitFor()
  await shot('menu')
  await page.keyboard.press('Escape')
  // In the panel beside a chat, copy and paste work while the focus is in the panel. The chat keeps its own paste.
  // Only this part uses the clipboard: the parts run at the same time and share it.
  const side = page.locator('.panel-column .explorer'), before = net.posts.length
  await page.getByRole('button', { name: 'Beside chat' }).click()
  await side.locator('[data-path="~/docs/plan.md"]').click()
  await page.keyboard.press('Alt+d')
  await side.getByRole('textbox', { name: 'File or folder path' }).fill('~/project')
  await page.keyboard.press('Enter')
  await side.locator('[data-path="~/project/README.md"]').click()
  await page.keyboard.press('Control+c')
  await side.locator('[data-path="~/project/src"]').focus()
  await page.keyboard.press('Enter')
  await side.locator('[data-path="~/project/src/main.py"]').waitFor()
  await page.keyboard.press('Control+v')
  await side.locator('[data-path="~/project/src/README.md"]').waitFor()
  assert.deepEqual(net.posts.slice(before), [['files/copy', { paths: ['~/project/README.md'], to: '~/project/src' }]])
  const composer = page.locator('.composer textarea').filter({ visible: true }).first()
  await composer.click()
  await page.keyboard.press('Control+v')
  assert.equal(await composer.inputValue(), '~/project/README.md')
  await page.keyboard.press('Control+a'); await page.keyboard.press('Delete')
  assert.equal(net.posts.length, before + 1)
  assert.deepEqual(errors, [])
  await context.close()
}

// 5000 files: the first rows show fast and a scroll brings the rest.
async function large(browser) {
  FOLDERS['~/large'] = Array.from({ length: 5000 }, (_, i) => file(`row_${String(i).padStart(4, '0')}.txt`, 'text', 10))
  const { context, page, errors } = await open(browser, 1280, 800, { 'tether-files': { ...inFolder('~/large')['tether-files'], view: 'list' } })
  const start = Date.now()
  await toFiles(page)
  await page.locator('[data-path="~/large/row_0000.txt"]').waitFor()
  const first = Date.now() - start
  assert(await page.locator('.fx-row').count() < 700, 'only the first rows are in the page')
  await page.locator('[data-path="~/large/row_0000.txt"]').click()
  const jump = Date.now()
  await page.keyboard.press('End')
  await page.waitForFunction(() => document.activeElement?.dataset.path === '~/large/row_4999.txt')
  const end = Date.now() - jump, step = Date.now()
  for (let i = 0; i < 10; i++) await page.keyboard.press('ArrowUp')
  await page.waitForFunction(() => document.activeElement?.dataset.path === '~/large/row_4989.txt')
  console.log(`   5000 rows: first ${first} ms, End ${end} ms, each arrow key ${(Date.now() - step) / 10} ms`)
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
  const { context, page, errors, shot, settle } = await open(browser, width, 800, inFolder('~/docs'))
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
  // Back keeps the focus in the panel, on the row that was left.
  await settle(() => side.locator('[data-path="~/project/src"]').evaluate(node => node === document.activeElement), 'Back gives the focus to the row that was open')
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

async function phoneFiles(browser, width) {
  const { context, page, net, errors, shot, settle } = await open(browser, width, 640, { 'tether-files-phone': { path: '~/pics', hidden: false, sort: 0 } })
  const wide = () => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)
  await page.locator('.phone-tabbar').getByRole('button', { name: 'Files', exact: true }).click()
  const row = name => page.locator(`.xp [data-path="${name}"]`), main = name => row(name).locator('.xp-row-main')
  await row('~/pics/photo_000.png').waitFor()
  await settle(() => row('~/pics/photo_003.png').locator('img').evaluate(img => img.complete && img.naturalWidth > 0), 'rows show small pictures')
  await shot('phone-list')
  await page.getByRole('button', { name: 'Show as a grid' }).click()
  await page.waitForTimeout(200)
  assert(await wide(), 'the grid fits')
  await shot('phone-grid')
  // The viewer: next, delete, undo inside the viewer.
  await main('~/pics/photo_002.png').click()
  const dialog = page.locator('dialog.image-viewer'), name = dialog.locator('.viewer-name')
  await dialog.locator('.viewer-count').getByText('3 / 120').waitFor()
  await dialog.getByRole('button', { name: 'Next image' }).click()
  await name.getByText('photo_003.png').waitFor()
  await page.waitForTimeout(300)
  await shot('phone-viewer')
  await dialog.getByRole('button', { name: 'File details and actions' }).click()
  await page.locator('.xp-sheet').getByRole('button', { name: 'Delete' }).click()
  await shot('phone-delete')
  await page.getByRole('dialog').getByRole('button', { name: /trash|Delete/ }).last().click()
  await name.getByText('photo_004.png').waitFor()
  await shot('phone-viewer-undo')
  await dialog.getByRole('button', { name: 'Undo' }).click()
  await dialog.locator('.viewer-count').getByText('/ 120').waitFor()
  // Rename the open picture and undo it: the viewer stays on that picture.
  await dialog.getByRole('button', { name: 'File details and actions' }).click()
  await page.locator('.xp-sheet').getByRole('button', { name: 'Rename' }).click()
  await page.getByRole('dialog').getByRole('textbox').last().fill('zebra.png')
  await page.getByRole('dialog').getByRole('button', { name: 'Save' }).click()
  await name.getByText('zebra.png').waitFor()
  await dialog.getByRole('button', { name: 'Undo' }).click()
  await name.getByText('photo_004.png').waitFor()
  await dialog.locator('.viewer-count').getByText('5 / 120').waitFor()
  await dialog.getByRole('button', { name: 'Close viewer' }).click()
  await page.getByRole('button', { name: 'Show as a list' }).click()
  // Scroll stays when a folder opens and closes again.
  await page.getByRole('button', { name: /^Sort:/ }).click()
  await page.waitForTimeout(250)
  await shot('phone-sort')
  await page.locator('.xp-sheet').getByRole('button', { name: 'Name, Z to A' }).click()
  await page.getByRole('button', { name: 'Sort: Name, Z to A' }).waitFor()
  await page.locator('.xp-list').evaluate(node => { node.scrollTop = 900 })
  await page.waitForTimeout(100)
  await page.locator('.xp-title-button').click()
  await page.waitForTimeout(250)
  await shot('phone-places')
  await page.locator('.xp-sheet').getByRole('button', { name: /^Home/ }).click()
  await main('~/pics').click()
  await settle(async () => Math.abs(await page.locator('.xp-list').evaluate(node => node.scrollTop) - 900) < 60, 'the folder opens where it was')
  // Search.
  await page.getByRole('button', { name: 'Search', exact: true }).click()
  await page.keyboard.type('plan')
  await page.getByText(/^Nothing in pics matches/).waitFor()
  await page.getByRole('group', { name: 'Search in' }).getByRole('button', { name: 'All of Home' }).click()
  await row('~/docs/plan.md').locator('mark').waitFor()
  await page.getByText('1 secret folder was not searched.').waitFor()
  assert(await wide())
  await shot('phone-search')
  await row('~/docs/plan.md').locator('.xp-more').click()
  await page.locator('.xp-sheet').getByRole('button', { name: 'Show in its folder' }).click()
  await row('~/docs/notes.txt').waitFor()
  // Hold to select.
  const cdp = await context.newCDPSession(page), box = await row('~/docs/notes.txt').boundingBox()
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x: box.x + 90, y: box.y + 20 }] })
  await page.waitForTimeout(650)
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
  await settle(() => row('~/docs/notes.txt').getByRole('checkbox').isChecked(), 'a long press selects the row')
  await shot('phone-select')
  assert.equal(net.posts.filter(([key]) => key === 'files/restore').length, 1)
  assert.deepEqual(errors, [])
  await context.close()
}

void (async () => {
  await fs.mkdir(SHOTS, { recursive: true })
  const browser = await getBrowser({ local: true })
  let failed = 0
  const only = process.argv.slice(2)
  const all = { thumbnails, viewer, search, actions, large, 'phone files 320': b => phoneFiles(b, 320), 'phone files 390': b => phoneFiles(b, 390), 'path bar': pathBar, 'late places': latePlaces, layouts, 'panel 1280': b => panel(b, 1280), 'panel 1000': b => panel(b, 1000), phone }
  const parts = only.length ? Object.fromEntries(Object.entries(all).filter(([name]) => only.includes(name))) : all
  await Promise.all(Object.entries(parts).map(async ([name, run]) => {
    try { await run(browser); console.log(`ok ${name}`) } catch (error) { failed++; console.log(`FAIL ${name}\n${error.stack}`) }
  }))
  await browser.close()
  console.log(failed ? `FAIL: ${failed} parts` : `PASS: file manager UI (screenshots: ${SHOTS})`)
  process.exit(failed ? 1 : 0)
})()
