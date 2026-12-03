// The real app, with the same isolated browser and route fixtures as the sidebar and stack tests.
const assert = require('node:assert/strict')
const http = require('node:http')
const { mkdir, readFile } = require('node:fs/promises')
const path = require('node:path')
const { test } = require('node:test')
const { getBrowser, prefsStore, serveLocal, shotsDir, emptyApiFixtures } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = shotsDir('tablet-shell')
const MIME = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.json': 'application/json' }
const NOW = Math.floor(Date.now() / 1000)
const pane = (id, name, state) => ({
  id: '%' + id, tmux_session: '$1', label: 'project:0.' + id, pane_name: name, agent: 'claude',
  dir: '/srv/project', state, writable: true, thread: 't' + id, approval: null, ask: null,
})
const PANES = [pane(1, 'Release notes', 'Idle'), pane(2, 'Deploy check', 'Working'), pane(3, 'Review result', 'Approval')]
const EMPTY_BOARD = { revision: 1, projects: [], items: [], stages: [] }
const IDLE_BROWSER = { enabled: true, available: true, reason: '', agents: [], asks: [] }
const windowReport = percent => ({ windows: [{ label: '7d', percent, resets_at: null }], reported_at: null })
const fixture = {
  'autonomy/review': emptyApiFixtures['autonomy/review'],
  'browser/bookmarks': { bookmarks: [] },
  footer: { observed: true, notices: [] },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'projects/marks': {}, 'side-shells': { shells: [] },
  'projects/backlog': { text: '- [ ] Release notes #B1\n- [ ] Deploy check (claude · pane %2) #B2\n', version: 'v1', limit: 10000 },
  reminders: { now: NOW, reminders: [{ id: 'R1', text: 'Read the review', state: 'due', due: NOW, created: NOW, by: 'you', fired_at: NOW, snoozes: 0, occ: 1, link: null }] },
  update: { current: '0.0.0', latest: '0.0.0', available: false },
  host: { name: 'Fixture', office: false },
  catalog: { commands: [], plugins: [], mcp: [] }, 'codex-runs': { running: 0, runs: [] },
  'browser/agents': { ...IDLE_BROWSER, agents: [{ pane: '%2', tabs: ['T1'], since: 1 }] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  'browser/tabs': { tabs: [] },
  factory: { now: NOW, tools: {}, deployed: [], commits: [], history: {} },
  undo: { entries: [], next_undo: null, next_redo: null, next_undo_label: null, next_redo_label: null },
  'files/list': { path: '~', parent: null, entries: [], truncated: false }, 'files/places': { home: '~', sessions: [], pinned: [] },
  'share/list': { files: [], next: null, usage: { used: 0, quota: 1e9, count: 0 } }, 'share/uploads': { uploads: [] },
}

async function fixtureServer() {
  const server = http.createServer(async (req, res) => {
    const { pathname } = new URL(req.url, 'http://localhost')
    const file = path.resolve(DIST, '.' + pathname.slice('/chat'.length))
    if (!pathname.startsWith('/chat/') || (file !== DIST && !file.startsWith(DIST + path.sep))) {
      res.writeHead(404).end(); return
    }
    const asset = file === DIST ? path.join(DIST, 'index.html') : file
    try {
      const body = await readFile(asset)
      res.writeHead(200, { 'Content-Type': MIME[path.extname(asset)] || 'application/octet-stream' }).end(body)
    } catch { res.writeHead(404).end() }
  })
  await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
  return server
}

async function openFixture(context, origin, { sessions = PANES, groups, preferences = {}, replies = {},
  usage = { claude: windowReport(63), codex: windowReport(84) }, board = EMPTY_BOARD } = {}) {
  const page = await context.newPage()
  const errors = [], requests = []
  page.on('pageerror', error => errors.push(error.message))
  page.setDefaultTimeout(10000)
  const initialPrefs = { voiceOff: true, voiceSound: false, ...preferences }
  const prefs = prefsStore({ prefs: initialPrefs })
  await page.addInitScript(initial => {
    if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('disabled for fixture'))
    // Load panels on demand in fixtures. Speculative asset fetches can outlive the comparison page.
    if (navigator.connection) Object.defineProperty(navigator.connection, 'saveData', { value: true })
    if (localStorage.getItem('tether.backlog.seen') === null) localStorage.setItem('tether.backlog.seen', '1')
    if (!sessionStorage.getItem('tablet-fixture-prefs')) {
      sessionStorage.setItem('tablet-fixture-prefs', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify(initial))
    }
  }, initialPrefs)
  await page.routeWebSocket('**/*', socket => socket.close())
  await page.route('**/*', route => {
    const url = new URL(route.request().url())
    if (url.origin !== origin) return route.abort('blockedbyclient')
    if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404 })
    if (url.pathname.startsWith('/terminal/')) return route.fulfill({ contentType: 'text/html', body: 'Fixture terminal' })
    if (!url.pathname.startsWith('/mobile/api/')) return serveLocal(route)
    const endpoint = url.pathname.slice('/mobile/api/'.length)
    requests.push(endpoint)
    if (endpoint === 'stream') return route.fulfill({ status: 204 })
    if (endpoint === 'prefs') return route.fulfill({ json: route.request().method() === 'POST' ? prefs.post(route.request().postDataJSON()) : prefs.get() })
    if (endpoint === 'sessions') return route.fulfill({ json: { sessions, groups, default_thread: sessions[0]?.thread ?? null } })
    if (endpoint === 'work/board') return route.fulfill({ json: board })
    if (endpoint === 'usage') return route.fulfill({ json: usage })
    if (endpoint === 'chat') {
      const current = sessions.find(pane => pane.id === url.searchParams.get('session')) ?? sessions[0]
      return route.fulfill({ json: { messages: [], busy: false, agent: current?.agent, thread: current?.thread, session: current?.id, earlier: 0, limit: 100, state: 'Idle', writable: true, ...replies.chat } })
    }
    return route.fulfill({ json: replies[endpoint] ?? fixture[endpoint] ?? {} })
  })
  await page.goto(origin + '/chat/' + (sessions.length ? '?session=%251' : ''))
  return { page, errors, requests }
}

const visible = locator => locator.waitFor({ state: 'visible' })
const hidden = locator => locator.waitFor({ state: 'hidden' })
async function focusName(page, expected) {
  const result = await page.waitForFunction(expected => {
    const name = document.activeElement?.textContent?.trim()
    return typeof expected === 'string' ? name === expected : expected.test(name)
  }, expected)
  await result.dispose()
}
const current = (rail, text) => visible(rail.locator('button[aria-current=page]', { hasText: text }))

async function assertMoreMenuReachable(menu) {
  const { scrollAncestors, blockedRows, height, inShell } = await menu.evaluate(node => {
    const scrollAncestors = []
    // Stop at body: html and body clip the whole page, and the app's other popups (agent pop, keys menu) work on the
    // iPad under them. A scrolling box between the menu and body (the rail) hid the menu in Safari.
    for (let parent = node.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
      const { overflowX, overflowY } = getComputedStyle(parent)
      if ([overflowX, overflowY].some(value => ['auto', 'scroll', 'hidden'].includes(value))) {
        scrollAncestors.push(`${parent.tagName}.${parent.className} (${overflowX}, ${overflowY})`)
      }
    }
    const blockedRows = [...node.querySelectorAll('[role="menuitem"]')].filter(row => {
      const { left, top, width, height } = row.getBoundingClientRect()
      return !row.contains(document.elementFromPoint(left + width / 2, top + height / 2))
    }).map(row => row.textContent.trim())
    const shell = document.querySelector('.tablet-rail [data-ui=More]').closest('.app-shell')
    const inShell = node.parentElement === shell && node.previousElementSibling?.matches('.phone-more-backdrop.rail')
    return { scrollAncestors, blockedRows, height: innerHeight, inShell }
  })
  assert.deepEqual(scrollAncestors, [], `More menu has scroll ancestors at ${height}px viewport height`)
  assert.equal(inShell, true, 'More menu and backdrop must be direct children of the app shell')
  assert.deepEqual(blockedRows, [], `More menu row centres must receive taps at ${height}px viewport height`)
}

// Return the measurement from the frame that satisfies the layout condition.
async function measureWhen(locator, read, expected) {
  await visible(locator)
  const node = await locator.elementHandle()
  try {
    const result = await locator.page().waitForFunction(read, { node, expected })
    try { return await result.jsonValue() } finally { await result.dispose() }
  } finally {
    await node.dispose()
  }
}

function boxWhen(locator, expected) {
  return measureWhen(locator, ({ node, expected }) => {
    const { x, y, width, height } = node.getBoundingClientRect()
    const box = { x, y, width, height }
    return Object.entries(expected).every(([key, value]) => box[key] === value) && box
  }, expected)
}

const focused = locator => visible(locator.and(locator.page().locator(':focus')))

async function assertFocusRings(page, controls) {
  await page.keyboard.press('Tab')
  const buttons = await controls.all()
  assert.ok(buttons.length)
  for (const control of buttons) {
    if (!await control.isVisible() || !await control.isEnabled()) continue
    await control.focus()
    const ring = await measureWhen(control, ({ node }) => {
      const outlined = node.matches('input') ? node.closest('.sidebar-search') : node
      const { outlineStyle, outlineWidth, outlineOffset } = getComputedStyle(outlined)
      const { left, right, top, bottom, x, y, width, height } = outlined.getBoundingClientRect()
      const cx = x + width / 2, cy = y + height / 2
      const edges = [[left + 1, cy], [right - 1, cy], [cx, top + 1], [cx, bottom - 1]]
      let exposed = edges.every(([a, b]) => a >= 0 && a < innerWidth && b >= 0 && b < innerHeight)
      for (let parent = outlined.parentElement; parent && exposed; parent = parent.parentElement) {
        const { overflowX, overflowY } = getComputedStyle(parent)
        const box = parent.getBoundingClientRect()
        exposed = edges.every(([a, b]) => (overflowX === 'visible' || (a >= box.left && a < box.right))
          && (overflowY === 'visible' || (b >= box.top && b < box.bottom)))
      }
      return node.matches(':focus-visible') && exposed && {
        name: node.getAttribute('aria-label') || node.textContent.trim(),
        focused: node.matches(':focus-visible'),
        inset: outlineStyle === 'solid' && outlineWidth === '2px' && outlineOffset === '-2px',
        exposed,
      }
    })
    assert.ok(ring.focused && ring.inset && ring.exposed, JSON.stringify(ring))
  }
  await page.evaluate(() => document.activeElement.blur())
}

async function screenBounds(screen, x, height = 768) {
  await boxWhen(screen, { x, y: 0, width: 1200 - x, height })
}

test('tablet shell destinations, panel, shared usage, and scroll at keyboard height', async t => {
  const server = await fixtureServer()
  t.after(() => server.close())
  const origin = 'http://127.0.0.1:' + server.address().port
  const browser = await getBrowser()
  t.after(() => browser.close())
  const touch = await browser.newContext({ viewport: { width: 1200, height: 768 }, hasTouch: true, reducedMotion: 'reduce', serviceWorkers: 'block' })
  await mkdir(SHOTS, { recursive: true })
  const board = {
    ...EMPTY_BOARD, projects: [{ name: 'Tether', prefix: 'T', folder: '/srv/project', feeds: [], triage: '', work: '', jira: '', qaStatus: '', jiraUser: '' }],
    items: [{ id: 'T-1', project: 'Tether', title: 'Check the release', stage: 'needs', created: NOW, updated: NOW,
      ask: { id: 'A1', at: NOW, q: 'Ship it?', options: [], pane: '', chat: '' }, tabs: [], refs: [], history: [],
      qa: false, askFrom: null, source: '', doneAt: null, jira: null, version: 1 }],
  }
  const { page, errors, requests } = await openFixture(touch, origin, { board })
  const rail = page.locator('.app-shell.tablet-shell > .tablet-rail:first-child')
  const panel = page.locator('aside#tablet-sessions')
  const toggle = rail.getByRole('button', { name: 'Sessions panel' })
  const home = rail.getByRole('button', { name: /^Home/ })
  const chats = rail.getByRole('button', { name: 'Chats', exact: true })
  const files = rail.getByRole('button', { name: 'Files', exact: true })
  const terminals = rail.getByRole('button', { name: 'Terminals' })
  const more = rail.locator('[data-ui=More]')
  const menu = page.getByRole('menu', { name: 'More' })
  // Lazy placeholders share the region name but get replaced before the layout is measured.
  const mountedRegion = name => page.getByRole('region', { name, exact: true }).and(page.locator('section:not(.lazy-panel)'))
  const chat = page.locator('.app-shell.tablet-shell .chat-panel')
  const terminalToggle = chat.locator('.terminal-toggle')
  const settings = rail.getByRole('button', { name: 'Settings' })
  await visible(rail)
  assert.equal(await page.locator('.phone-tabbar').count(), 0)
  await boxWhen(rail, { x: 0, y: 0, width: 60, height: 768 })
  await boxWhen(rail.locator('.tablet-rail-panel'), { height: 40 })
  await boxWhen(panel, { width: 256 })
  assert.equal(await toggle.getAttribute('aria-expanded'), 'true')
  const usage = rail.getByRole('button', { name: 'Plan usage, highest 84% used' })
  await visible(usage)
  assert.equal(await panel.locator('.usage-button').count(), 0, 'the compact panel leaves usage on the rail')
  assert.equal(requests.filter(endpoint => endpoint === 'usage').length, 1, 'the rail owns one poll')
  await visible(rail.getByRole('button', { name: 'Backlog, 1 new, 2 open' }).locator('.tablet-rail-badge'))
  await visible(rail.getByRole('button', { name: 'Reminders, 1 due' }).locator('.tablet-rail-badge'))
  await visible(rail.getByRole('button', { name: 'Work board, 1 need you, 1 open' }).locator('.tablet-rail-badge'))
  const sizes = await rail.locator(':scope > button').evaluateAll(items => items.map(item => {
    const { width, height } = item.getBoundingClientRect()
    return [item.lastElementChild.textContent, width, height]
  }))
  assert.deepEqual(sizes, ['Home', 'Chats', 'Files', 'Terminals', 'More', 'Backlog', 'Reminders', 'Board', 'Running', 'Usage', 'Settings'].map(label => [label, 56, 46]))
  assert.equal(await usage.locator('.tablet-rail-attention').textContent(), '84%')
  await assertFocusRings(page, rail.locator('button'))

  await toggle.tap()
  await hidden(panel)
  await visible(toggle.locator('.tablet-rail-badge', { hasText: '1' }))
  await visible(rail.getByRole('button', { name: 'Sessions panel, 1 in Catch up', exact: true }))
  for (const item of [toggle, ...await rail.locator(':scope > button:has(.tablet-rail-badge)').all()]) {
    const { icon, badge } = await measureWhen(item, ({ node }) => {
      const icon = node.querySelector('svg')?.getBoundingClientRect(), badge = node.querySelector('.tablet-rail-badge')?.getBoundingClientRect()
      return icon?.width && badge?.width && { icon: icon.toJSON(), badge: badge.toJSON() }
    })
    const overlap = icon.x + icon.width - badge.x
    assert.ok(overlap >= 3 && overlap <= 6, 'the badge overlaps the right edge of the icon')
    assert.ok(badge.y < icon.y && badge.y + badge.height > icon.y, 'the badge sits on the top corner')
  }
  await screenBounds(chat, 60)
  await page.screenshot({ path: path.join(SHOTS, 'tablet-panel-closed.png') })
  await page.reload()
  await visible(rail)
  await visible(toggle.and(rail.locator('button[aria-expanded=false]')))
  await home.tap()
  await screenBounds(page.locator('.home'), 60)
  await toggle.tap()
  await screenBounds(page.locator('.home'), 316)
  await page.screenshot({ path: path.join(SHOTS, 'tablet-home.png') })

  await files.tap()
  const explorer = mountedRegion('Files')
  await screenBounds(explorer, 60)
  await hidden(panel)
  await toggle.tap()
  await boxWhen(panel, { x: 60 })
  await toggle.tap()
  await explorer.getByRole('button', { name: 'Select', exact: true }).tap()
  const actions = explorer.getByRole('toolbar', { name: 'Actions for 0 selected' })
  await boxWhen(actions, { x: 60 })
  await page.screenshot({ path: path.join(SHOTS, 'tablet-files.png') })
  await chats.tap()
  await current(rail, 'Chats')
  await visible(panel)
  await terminals.tap()
  await visible(chat.locator('.terminal-toggle[aria-pressed=true]'))
  await terminalToggle.tap()
  await current(rail, 'Chats')
  await terminalToggle.tap()
  await current(rail, 'Terminals')
  await chats.tap()

  await visible(rail.getByRole('button', { name: 'More, Browser: agents are using it' }))
  await more.press('Enter')
  await focusName(page, 'Share')
  await measureWhen(menu, ({ node }) => {
    const box = node.getBoundingClientRect()
    const anchor = document.querySelector('.tablet-rail [data-ui=More]').getBoundingClientRect()
    return box.left >= anchor.right && box.top >= 0 && box.bottom <= innerHeight
  })
  await assertMoreMenuReachable(menu)
  await page.screenshot({ path: path.join(SHOTS, 'tablet-more.png') })
  await page.keyboard.press('ArrowDown')
  await focusName(page, /^Browser/)
  await page.keyboard.press('End')
  await focusName(page, 'Friday')
  await page.keyboard.press('ArrowDown')
  await focusName(page, 'Share')
  await page.keyboard.press('Escape')
  await hidden(menu)
  await focusName(page, 'More')
  await more.press('Enter')
  await visible(menu)
  await page.keyboard.press('Tab')
  await hidden(menu)
  await focusName(page, '1Backlog')
  await more.press('Enter')
  await focusName(page, 'Share')
  await page.keyboard.press('Shift+Tab')
  await hidden(menu)
  await focusName(page, 'More')
  await more.tap()
  await page.touchscreen.tap(500, 200)
  await hidden(menu)
  await more.tap()
  await menu.getByRole('menuitem', { name: 'Share' }).tap()
  await screenBounds(mountedRegion('Share'), 60)
  await current(rail, 'More')
  await focusName(page, 'More')
  await page.screenshot({ path: path.join(SHOTS, 'tablet-share.png') })
  await more.tap()
  await menu.getByRole('menuitem', { name: /^Browser/ }).tap()
  await visible(page.locator('dialog.browser-sheet[open]'))
  await page.keyboard.press('Escape')
  await hidden(page.locator('dialog.browser-sheet[open]'))
  const browserBubble = page.getByRole('button', { name: 'Open the browser' })
  await measureWhen(browserBubble, ({ node }) => node.getBoundingClientRect().bottom === 752)
  await browserBubble.tap()
  await page.getByRole('button', { name: 'Close the browser' }).tap()
  await more.tap()
  await menu.getByRole('menuitem', { name: 'Friday' }).tap()
  await visible(page.locator('.live'))
  await page.getByRole('button', { name: 'End Live mode' }).tap()
  await hidden(page.locator('.live'))

  for (const [button, dialog] of [
    [rail.getByRole('button', { name: /^Backlog/ }), page.locator('dialog.backlog-sheet')],
    [rail.getByRole('button', { name: /^Reminders/ }), page.locator('dialog.reminders-sheet')],
    [rail.getByRole('button', { name: /^Work board/ }), page.getByRole('dialog', { name: 'Work' })],
    [usage, page.getByRole('dialog', { name: 'Plan usage' })],
    [settings, page.locator('dialog.preferences')],
  ]) {
    await button.tap()
    await visible(dialog).catch(error => { throw new Error([error.message, ...errors].join('\n')) })
    await page.keyboard.press('Escape')
    await hidden(dialog)
  }
  assert.equal(requests.filter(endpoint => endpoint === 'usage').length, 2, 'one poll per load, including while the panel is closed')
  await rail.getByRole('button', { name: 'Running now: 1 need you · 1 working' }).tap()
  const running = page.getByRole('dialog', { name: 'Running now' })
  await running.getByRole('button', { name: /Deploy check/ }).tap()
  await hidden(running)
  const composer = page.locator('.app-shell.tablet-shell .chat-panel[data-pane="%2"] .chat-page form.composer')
  await visible(composer)
  await composer.locator('textarea').focus()
  await page.setViewportSize({ width: 1200, height: 420 })
  await visible(page.locator('html[data-keyboard] .tablet-rail'))
  await measureWhen(rail, ({ node }) => node.getBoundingClientRect().height === 420 && node.scrollHeight > node.clientHeight)
  assert.equal(await rail.evaluate(el => getComputedStyle(el).scrollbarWidth), 'none')
  await more.tap()
  await measureWhen(menu, ({ node }) => {
    const box = node.getBoundingClientRect()
    return box.top >= 0 && box.bottom <= 420
  })
  await assertMoreMenuReachable(menu)
  await page.screenshot({ path: path.join(SHOTS, 'tablet-short-more.png') })
  await settings.tap()
  await visible(page.locator('dialog.preferences'))
  await hidden(menu)
  await measureWhen(rail, ({ node }) => node.scrollTop > 0)
  await page.keyboard.press('Escape')
  await hidden(page.locator('dialog.preferences'))

  await page.setViewportSize({ width: 1023, height: 768 })
  await visible(page.locator('.app-shell.phone-tabs > .phone-tabbar'))
  assert.equal(await rail.count(), 0)
  await page.setViewportSize({ width: 1024, height: 768 })
  await visible(rail)
  assert.deepEqual(errors, [])
  await page.close()

  const empty = await openFixture(touch, origin, { sessions: [], usage: { claude: { windows: {} }, codex: { windows: [null, { percent: '84' }] } } })
  const emptyRail = empty.page.locator('.tablet-rail')
  await emptyRail.getByRole('button', { name: 'Terminals' }).tap()
  const emptyScreen = empty.page.locator('.home-blank', { hasText: 'No chat is open' })
  await screenBounds(emptyScreen, 316)
  assert.equal(await empty.page.locator('.agent-bubble, .compact-status-chip').count(), 0)
  assert.equal(await emptyRail.getByRole('button', { name: /^Running|^Work board/ }).count(), 0)
  await visible(emptyRail.getByRole('button', { name: 'Plan usage', exact: true }).getByText('–', { exact: true }))
  await emptyRail.getByRole('button', { name: 'Sessions panel' }).tap()
  await screenBounds(emptyScreen, 60)
  await emptyScreen.getByRole('button', { name: 'Choose a chat' }).tap()
  await screenBounds(emptyScreen, 316)
  await visible(empty.page.locator('#tablet-sessions input:focus'))
  await empty.page.screenshot({ path: path.join(SHOTS, 'tablet-no-terminal.png') })
  await emptyRail.getByRole('button', { name: 'Plan usage', exact: true }).tap()
  const noUsage = empty.page.getByRole('dialog', { name: 'Plan usage' })
  await visible(noUsage.getByText(/^No report yet/).first())
  await hidden(noUsage.getByText('Loading usage…'))
  assert.deepEqual(empty.errors, [])
  await empty.page.close()

  // An archived pin is still live in the server response, even when no chat can open.
  const archived = pane(2, 'Archived pin', 'Idle')
  const pinned = await openFixture(touch, origin, {
    sessions: [archived],
    preferences: { sidePins: [{ pane: archived.id }], archivedTabs: { [archived.id]: { dir: archived.dir, thread: archived.thread } } },
  })
  await pinned.page.locator('.tablet-rail').getByRole('button', { name: 'Terminals' }).tap()
  await visible(pinned.page.locator('.home-blank', { hasText: 'No chat is open' }))
  await visible(pinned.page.locator('.app-shell > .side-pin-bubble'))
  assert.equal(await pinned.page.locator('.agent-bubble:not(.side-pin-bubble), .compact-status-chip').count(), 0)
  assert.deepEqual(pinned.errors, [])
  await pinned.page.close()
  await touch.close()

  const mouse = await browser.newContext({ viewport: { width: 1280, height: 800 }, serviceWorkers: 'block' })
  const desktop = await openFixture(mouse, origin)
  await visible(desktop.page.locator('.app-shell.with-rail .app-rail'))
  assert.equal(await desktop.page.locator('.tablet-rail, .phone-tabbar').count(), 0)
  assert.deepEqual(desktop.errors, [])
  await mouse.close()
})

const LONG_SESSION = 'Review the release notes and trace every remaining integration failure before the rollout'
function panelFixture() {
  const tab = (id, tmux_session, name, pane_name, state, extra) => ({
    ...pane(id, pane_name, state), tmux_session, label: `${name}:0.${id}`, ...extra,
  })
  return {
    sessions: [
      tab(1, '$1', 'Release', 'Review the deployment', 'Working', { group: 'release' }),
      tab(2, '$1', 'Release', 'Check the build', 'Approval', { group: 'release', task: '%1', task_depth: 1, task_role: 'Review' }),
      tab(3, '$1', 'Release', 'Update tests', 'Idle', { group: 'release', task: '%1', task_depth: 1, task_role: 'Worker' }),
      tab(4, '$1', 'Release', 'Look into the logs', 'Idle', { group: 'follow-up' }),
      tab(5, '$1', 'Release', 'Draft notes', 'Idle'),
      tab(6, '$2', LONG_SESSION, 'Approve the release', 'Approval'),
      tab(7, '$2', LONG_SESSION, 'Draft a second plan', 'Idle'),
      tab(8, '$3', 'Tether', 'Check the Android layout', 'Working'),
      tab(9, '$3', 'Tether', 'Check the iPad layout', 'Idle'),
      tab(13, '$3', 'Tether', 'Verify the layout', 'Approval', { task: '%8', task_depth: 1, task_role: 'Review' }),
      tab(10, '$4', 'Archive prep', 'Archive prep', 'Idle'),
      tab(11, '$5', 'Smoke check', 'Smoke check', 'Idle'),
      tab(12, '$5', 'Smoke check', 'Update the checklist', 'Idle'),
    ],
    groups: { $1: [{ id: 'release', name: 'Release checks', project: '' }, { id: 'follow-up', name: 'Follow-up', project: '' }] },
    preferences: {
      pinned: ['$4'], expanded: { $1: true, '$1:follow-up': false, $2: false, $3: true, $5: false },
      groupBy: 'custom', groups: [{ id: 'release', name: 'Release work' }, { id: 'tether', name: 'Tether work' }],
      groupOf: { $1: 'release', $2: 'release', $3: 'tether', $5: 'tether' },
    },
    replies: { update: { available: true, current: '1.0.0', latest: '1.0.1', url: 'https://example.com/update', mode: 'notify' } },
  }
}

// The approved board checks the same content boxes and text overflow at 1x.
async function panelGeometry(panel) {
  return panel.evaluate(root => {
    const box = el => el.getBoundingClientRect()
    const panel = box(root.closest('aside'))
    const rowSelectors = ['.sidebar-search-row', '.side-modes', '.footer-row']
    const rows = rowSelectors.map(selector => {
      const row = root.querySelector(selector)
      const [field, ...tools] = row.children
      const sizes = tools.map(button => {
        const b = box(button), icon = box(button.querySelector('svg'))
        return { x: b.left, width: b.width, height: b.height, iconWidth: icon.width, iconHeight: icon.height, iconRight: icon.right }
      })
      return { left: box(field).left - panel.left, right: panel.right - 1 - box(row.lastElementChild).right,
        height: box(row).height, fieldWidth: box(field).width, fieldHeight: box(field.firstElementChild?.matches('.host-switch') ? field.firstElementChild : field).height,
        fieldGap: sizes[0].x - box(field).right, tools: sizes }
    })
    const names = '.side-group-name, .session-title-name, .pane-child-name, .host-switch-name'
    const rowElements = root.querySelectorAll([
      ...rowSelectors, '.group-head', '.session-row', '.pane-stack-row', '.task-row',
    ].join(','))
    const out = [], clipped = [], ellipses = []
    for (const row of rowElements) for (const el of row.querySelectorAll('*')) {
      if (el.closest('svg') && !el.matches('svg') || el.closest('.task-fold:not(.open)')) continue
      const b = box(el), parent = el.parentElement, pb = box(parent)
      const style = getComputedStyle(el), ps = getComputedStyle(parent)
      if (!b.width || !b.height || style.visibility === 'hidden' || ['absolute', 'fixed'].includes(style.position)) continue
      const left = pb.left + parseFloat(ps.borderLeftWidth) + parseFloat(ps.paddingLeft)
      const right = pb.right - parseFloat(ps.borderRightWidth) - parseFloat(ps.paddingRight)
      const top = pb.top + parseFloat(ps.borderTopWidth) + parseFloat(ps.paddingTop)
      const bottom = pb.bottom - parseFloat(ps.borderBottomWidth) - parseFloat(ps.paddingBottom)
      if (b.left < left - .6 || b.right > right + .6 || b.top < top - .6 || b.bottom > bottom + .6) {
        out.push([el.getAttribute('class'), parent.className, [b.left, b.right, b.top, b.bottom], [left, right, top, bottom]])
      }
      if (el.clientWidth && el.scrollWidth > el.clientWidth + 1) {
        if (style.textOverflow === 'ellipsis' && el.matches(names)) ellipses.push(el.textContent)
        else clipped.push([el.className, el.scrollWidth, el.clientWidth])
      }
    }
    const switchButtons = [...root.querySelectorAll('.side-mode-switch button')].map(button => [box(button).width, box(button).height, getComputedStyle(button).fontSize])
    const rollups = [...root.querySelectorAll('.group-head > :is(.rollup, .group-count), .session-row > :is(.rollup, .group-count), .pane-stack-row > .group-count')]
    return { rows, switchButtons, out, clipped, ellipses, counts: rollups.map(count => Math.abs(box(count).right - rows[0].tools.at(-1).iconRight)) }
  })
}

function thePanelGrid(measured) {
  assert.deepEqual(measured.rows.map(row => [row.left, row.right, row.height, row.fieldHeight, row.fieldGap]),
    [[8, 8, 40, 28, 8], [8, 8, 28, 28, 8], [8, 8, 40, 28, 8]])
  assert.equal(measured.rows[0].fieldWidth, measured.rows[1].fieldWidth)
  const columns = measured.rows[0].tools.map(tool => tool.x)
  assert.equal(measured.rows[2].tools.length, 4)
  for (const row of measured.rows) {
    assert.deepEqual(row.tools.slice(-2).map(tool => tool.x), columns)
    assert.ok(row.tools.every((tool, index) => tool.width === 28 && tool.height === 28 && tool.iconWidth === 16 && tool.iconHeight === 16
      && (!index || tool.x - row.tools[index - 1].x === 30)), JSON.stringify(row.tools))
  }
  assert.equal(measured.switchButtons[0][0], measured.switchButtons[1][0])
  assert.ok(measured.switchButtons.every(([, height, font]) => height === 24 && font === '12px'))
  assert.deepEqual(measured.out, [], 'every row keeps its children inside its content box')
  assert.deepEqual(measured.clipped, [], 'only names with ellipses can clip')
}

test('tablet sessions panel meets the board grid and tree geometry with touch', async t => {
  const server = await fixtureServer()
  t.after(() => server.close())
  const origin = 'http://127.0.0.1:' + server.address().port
  const browser = await getBrowser()
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: 1200, height: 768 }, hasTouch: true, deviceScaleFactor: 2,
    reducedMotion: 'reduce', serviceWorkers: 'block' })
  const fixture = panelFixture()
  const { page, errors } = await openFixture(context, origin, fixture)
  const panel = page.locator('#tablet-sessions .sidebar-compact')
  await visible(panel)
  await page.evaluate(() => document.fonts.ready)
  assert.ok(await page.evaluate(() => matchMedia('(pointer: coarse)').matches && innerWidth === 1200 && innerHeight === 768))
  const footer = panel.locator('.footer-row')
  const catchUp = panel.locator('.catchup')
  const sessions = panel.getByRole('button', { name: 'Sessions', exact: true })
  const search = panel.getByRole('searchbox', { name: 'Search sessions' })
  assert.equal(await search.evaluate(input => getComputedStyle(input).fontSize), '13px')
  const slots = panel.locator('.side-modes > [data-slot-hidden]')
  await visible(catchUp.getByText('Approve the release'))
  assert.equal(await slots.count(), 2)
  assert.equal(await panel.getByRole('button', { name: 'Active only' }).count(), 0, 'reserved controls are hidden from keyboard and assistive tech')
  assert.equal(await panel.locator('.sidebar-brand, .sidebar-backlog, .running-now, .usage-button').count(), 0)
  assert.equal((await catchUp.boundingBox()).x - (await panel.boundingBox()).x, 8)
  const banner = panel.locator('.release-update-banner')
  await visible(banner)
  assert.ok((await banner.boundingBox()).y + (await banner.boundingBox()).height <= (await footer.boundingBox()).y)
  await banner.getByRole('button', { name: 'Dismiss update v1.0.1' }).tap()
  await hidden(banner)
  const catchUpGrid = await panelGeometry(panel)
  thePanelGrid(catchUpGrid)

  await sessions.tap()
  await visible(sessions.and(panel.locator('button[aria-pressed=true]')))
  await visible(panel.locator('.task-kids [data-select-pane="%2"]'))
  assert.equal(await slots.count(), 0)
  await assertFocusRings(page, panel.locator(':is(.sidebar-search-row, .side-modes) :is(button, input)'))
  const geometry = await panelGeometry(panel)
  thePanelGrid(geometry)
  assert.equal(catchUpGrid.rows[1].fieldWidth, geometry.rows[1].fieldWidth)
  assert.ok(geometry.ellipses.includes(LONG_SESSION))
  assert.ok(geometry.counts.length >= 4 && geometry.counts.every(distance => distance <= 2), JSON.stringify(geometry.counts))
  const tree = await panel.evaluate(root => {
    const box = selector => root.querySelector(selector).getBoundingClientRect()
    const x = selector => Math.round(box(selector).left - root.closest('aside').getBoundingClientRect().left)
    const size = selector => {
      const row = root.querySelector(selector)
      return [box(selector).height, getComputedStyle(row.querySelector('.session-title') ?? row).fontSize]
    }
    const groups = [...root.querySelectorAll('.session-groups > .group')]
    return {
      indents: [
        ['.group:has([data-id="$1"]) .group-toggle > .chevron', '.group:has([data-id="$1"]) .side-group-name'],
        ['[data-id="$1"] .session-main > .chevron', '[data-id="$1"] .session-main .state-slot', '[data-id="$1"] .session-title-name'],
        ['[data-id="$4"] .session-main .state-slot', '[data-id="$4"] .session-title-name'],
        ['[data-id="$1"] .pane-stack-fold > .chevron', '[data-id="$1"] .pane-stack-head .pane-child-name'],
        ['[data-select-pane="%1"] .task-dot', '[data-select-pane="%1"] .pane-child-name'],
        ['[data-select-pane="%8"] .task-dot', '[data-select-pane="%8"] .pane-child-name'],
        ['[data-select-pane="%3"] .task-dot', '[data-select-pane="%3"] .pane-child-name'],
        ['[data-select-pane="%13"] .task-dot', '[data-select-pane="%13"] .pane-child-name'],
      ].map(marks => marks.map(x)),
      groupCounts: [...root.querySelectorAll('.group-toggle .side-group-name')].map(name => {
        const count = name.nextElementSibling
        return [count.textContent, getComputedStyle(count).fontWeight, count.getBoundingClientRect().left - name.getBoundingClientRect().right]
      }),
      rightEnds: ['$1', '$2', '$3', '$5'].map(id => root.querySelector(`[data-id="${id}"] .session-row`)
        .querySelector(':scope > :is(.rollup, .group-count)')?.textContent ?? ''),
      sizes: ['.group-toggle', '[data-id="$1"] .session-main', '.pane-stack-head', '[data-select-pane="%1"]', '[data-select-pane="%3"]'].map(size),
      guide: getComputedStyle(root.querySelector('.pane-children'), '::before').content,
      border: getComputedStyle(root.querySelector('.task-kids')).borderLeftWidth,
      selectedWeight: getComputedStyle(root.querySelector('[data-select-pane="%1"]')).fontWeight,
      selectedFill: getComputedStyle(root.querySelector('[data-select-pane="%1"]').closest('.task-row')).backgroundColor,
      hoverFill: getComputedStyle(root.querySelector('.side-mode-switch')).backgroundColor,
      groupGaps: groups.slice(1).map((group, index) => group.getBoundingClientRect().top - groups[index].getBoundingClientRect().bottom),
      controls: [...root.querySelectorAll('.session-add, .pane-stack-actions, .task-row-actions, .task-fold-toggle')].filter(el => el.getBoundingClientRect().width)
        .map(el => [el.getBoundingClientRect().width, el.getBoundingClientRect().height]),
    }
  })
  assert.deepEqual(tree.indents, [[14, 32], [14, 32, 46], [32, 46], [32, 50], [50, 64], [46, 60], [64, 78], [60, 74]])
  assert.deepEqual(tree.rightEnds, ['', '1 need you', '', '2 tabs'])
  assert.ok(tree.groupCounts.length && tree.groupCounts.every(([count, weight, gap]) => /^\d+$/.test(count) && weight === '400' && gap === 6))
  const directTask = panel.locator('.task-row:has(> [data-select-pane="%8"])')
  const inactiveStack = panel.locator('.pane-stack-row:has(> [aria-label^="Stack Follow-up"])')
  const singleSession = panel.locator('[data-id="$4"] .session-main')
  const directActions = directTask.locator(':scope > :is(.task-row-actions, .row-close)')
  await hidden(directActions.first())
  await hidden(directActions.last())
  await hidden(inactiveStack.locator('.pane-stack-actions'))
  await hidden(panel.locator('[data-id="$2"] .session-add'))
  await visible(directTask.locator('.task-fold-toggle'))
  await visible(panel.locator('[data-id="$1"] .session-add'))
  await visible(panel.locator('.pane-stack-fold + .pane-stack-head.current + .pane-stack-actions'))
  await visible(panel.locator('.task-row:has(> [data-select-pane="%1"]) > .task-row-actions'))
  assert.deepEqual(tree.sizes, [[26, '12px'], [30, '13px'], [26, '12px'], [30, '13px'], [26, '12px']])
  assert.equal(tree.guide, 'none')
  assert.equal(tree.border, '0px')
  assert.equal(tree.selectedWeight, '500')
  assert.equal(tree.selectedFill, tree.hoverFill)
  assert.ok(tree.groupGaps.length && tree.groupGaps.every(gap => gap === 6), JSON.stringify(tree.groupGaps))
  assert.ok(tree.controls.length && tree.controls.every(([width, height]) => width === 24 && height === 24), JSON.stringify(tree.controls))

  await mkdir(SHOTS, { recursive: true })
  for (const scheme of ['light', 'dark']) {
    await page.emulateMedia({ colorScheme: scheme })
    await page.screenshot({ path: path.join(SHOTS, `panel-${scheme}-2x.png`), animations: 'disabled',
      clip: { x: 0, y: 0, width: 316, height: 768 } })
  }

  await inactiveStack.locator('.pane-stack-fold').press('Tab')
  await focused(inactiveStack.locator('.pane-stack-head'))
  await panel.getByRole('button', { name: 'Show tabs of stack Follow-up' }).tap()
  await visible(panel.locator('[data-select-pane="%4"]'))
  await panel.getByRole('button', { name: 'Fold tabs of stack Follow-up' }).tap()
  await hidden(panel.locator('[data-select-pane="%4"]'))
  await panel.getByRole('button', { name: 'Fold helpers of Review the deployment' }).tap()
  await hidden(panel.locator('.task-fold.open [data-select-pane="%3"]'))
  await panel.getByRole('button', { name: 'Show helpers of Review the deployment' }).tap()
  await visible(panel.locator('.task-fold.open [data-select-pane="%3"]'))
  await panel.getByRole('button', { name: 'Collapse all sessions' }).tap()
  await hidden(panel.locator('[data-select-pane="%8"]'))
  await panel.getByRole('button', { name: 'Expand all sessions' }).tap()
  await visible(panel.locator('[data-select-pane="%8"]'))
  const active = panel.getByRole('button', { name: 'Active only' })
  await active.tap()
  await visible(active.and(panel.locator('button[aria-pressed=true]')))
  await active.tap()
  await visible(active.and(panel.locator('button[aria-pressed=false]')))

  await search.fill('Draft a second plan')
  await hidden(panel.locator('.side-modes'))
  await visible(panel.locator('[data-select-pane="%7"]'))
  await search.press('Escape')
  await visible(panel.locator('.side-modes'))

  for (const [button, dialog, closeName = 'Close'] of [
    [panel.getByRole('button', { name: 'Organize sessions' }), page.getByRole('dialog', { name: 'Organize sessions' })],
    [panel.getByRole('button', { name: 'New session' }), page.locator('dialog.task-pop'), 'Close new session'],
    [footer.getByRole('button', { name: 'Factory view' }), page.getByRole('dialog', { name: 'Factory view' }), 'Close the Factory view'],
    [footer.getByRole('button', { name: 'Message all sessions' }), page.getByRole('dialog', { name: 'Message sessions' })],
    [footer.getByRole('button', { name: 'Undo history' }), page.getByRole('dialog', { name: 'Undo history' })],
  ]) {
    await button.tap()
    await visible(dialog)
    await dialog.getByRole('button', { name: closeName, exact: true }).first().tap()
    await hidden(dialog)
  }
  const host = footer.locator('.host-switch')
  await host.tap()
  await visible(page.getByRole('group', { name: 'Tether hosts' }))
  await host.tap()
  await hidden(page.getByRole('group', { name: 'Tether hosts' }))
  await directTask.locator('.task-row-main').focus()
  await visible(directActions.first())
  await search.focus()
  await hidden(directActions.first())

  await Promise.all([
    page.waitForEvent('framenavigated', frame => frame === page.mainFrame()),
    footer.getByRole('button', { name: 'Reload Tether', exact: true }).tap(),
  ])
  await visible(panel)
  if (await sessions.getAttribute('aria-pressed') === 'false') await sessions.tap()
  await visible(directTask)
  const touch = await context.newCDPSession(page)
  const sendTouch = (type, touchPoints = []) => touch.send('Input.dispatchTouchEvent', { type, touchPoints })
  const pressRow = async row => {
    await row.scrollIntoViewIfNeeded()
    const box = await boxWhen(row, {})
    await sendTouch('touchStart', [{ x: box.x + box.width / 2, y: box.y + box.height / 2 }])
    await page.clock.runFor(450)
    await sendTouch('touchEnd')
  }
  const closeMenu = async dialog => {
    await dialog.getByRole('button', { name: 'Close', exact: true }).tap()
    await hidden(dialog)
  }
  await page.clock.install()
  await pressRow(directTask.locator('.task-row-main'))
  const tabMenu = page.locator('dialog[aria-labelledby="pane-title"]')
  await visible(tabMenu.getByRole('button', { name: /^Close (tab|pane)$/ }))
  await closeMenu(tabMenu)
  await directTask.locator('.task-row-main').click({ button: 'right' })
  await visible(tabMenu.getByRole('button', { name: 'Rename' }))
  await closeMenu(tabMenu)

  await pressRow(inactiveStack.locator('.pane-stack-head'))
  const stackMenu = page.getByRole('dialog', { name: 'Follow-up' })
  await visible(stackMenu.getByRole('button', { name: 'New tab here' }))
  await closeMenu(stackMenu)
  await inactiveStack.locator('.pane-stack-head').click({ button: 'right' })
  await visible(stackMenu.getByRole('button', { name: 'Rename stack' }))
  await closeMenu(stackMenu)

  const sessionMenu = page.getByRole('dialog', { name: 'Archive prep' })
  await pressRow(singleSession)
  await sessionMenu.getByRole('button', { name: /^(New tab|New pane right)…$/ }).tap()
  const newTab = page.locator('dialog.task-pop')
  await visible(newTab)
  await page.keyboard.press('Escape')
  await hidden(newTab)
  await singleSession.click({ button: 'right' })
  await sessionMenu.getByRole('button', { name: /^(Tab|Pane) actions…$/ }).tap()
  await visible(tabMenu.getByRole('button', { name: /^Close (tab|pane)$/ }))
  await closeMenu(tabMenu)

  await singleSession.scrollIntoViewIfNeeded()
  const swipeBox = await boxWhen(singleSession, {})
  const swipeStart = { x: swipeBox.x + 205, y: swipeBox.y + swipeBox.height / 2 }
  await sendTouch('touchStart', [swipeStart])
  await sendTouch('touchMove', [{ x: swipeStart.x - 168, y: swipeStart.y }])
  await sendTouch('touchEnd')
  const swipeActions = panel.locator('[data-id="$4"] .swipe-actions[aria-hidden=false]')
  for (const name of ['Unpin', 'Archive', 'Delete']) await visible(swipeActions.getByRole('button', { name }))

  assert.deepEqual(errors, [])
  await page.close()

  // The same row can grow for a folder path without clipping its second line.
  fixture.preferences.showPaths = true
  fixture.preferences.sideMode = 'sessions'
  fixture.sessions[5].dir = '/srv/fixtures/' + 'release-with-a-long-folder-name/'.repeat(3)
  fixture.sessions.push(
    { ...pane(14, 'Review the final build', 'Idle'), group: 'release', done: true, done_mark: true, done_by: 'agent' },
    { ...pane(15, 'Check the tablet UI', 'Idle'), tmux_session: '$3', label: 'Tether:0.15', done: true, done_mark: true, done_by: 'user' },
  )
  const paths = await openFixture(context, origin, fixture)
  const withPaths = paths.page.locator('#tablet-sessions .sidebar-compact')
  const row = withPaths.locator('[data-id="$2"] .session-main')
  await visible(row.locator('.session-folder'))
  await paths.page.evaluate(() => document.fonts.ready)
  await measureWhen(row, ({ node }) => node.getBoundingClientRect().height > 30)
  for (const [session, name, attribution, indent] of [
    ['$1', 'Review the final build', 'Done by agent', 50],
    ['$3', 'Check the tablet UI', 'Done by you', 46],
  ]) {
    await withPaths.locator(`[data-id="${session}"]`).getByRole('button', { name: 'Done 1', exact: true }).tap()
    const done = withPaths.getByRole('button', { name: `${name}, Task, ${attribution}`, exact: true })
    await visible(done)
    assert.equal(await done.locator('.task-check title').textContent(), attribution)
    assert.deepEqual(await measureWhen(done, ({ node: button }) => {
      const panelLeft = button.closest('aside').getBoundingClientRect().left
      const check = button.querySelector('.task-check').getBoundingClientRect()
      const name = button.querySelector('.pane-child-name')
      const text = name.getBoundingClientRect()
      const row = button.getBoundingClientRect()
      return row.bottom <= button.closest('.task-fold.open')?.getBoundingClientRect().bottom && [row.height, check.left - panelLeft, text.left - panelLeft,
        check.right <= text.left && name.scrollWidth <= name.clientWidth]
    }), [30, indent, indent + 14, true])
    await done.click({ button: 'right' })
    const menu = paths.page.locator('dialog[aria-labelledby="pane-title"]')
    await visible(menu.getByRole('button', { name: /^Reopen/ }).getByText(attribution, { exact: true }))
    await menu.getByRole('button', { name: 'Close', exact: true }).tap()
    await hidden(menu)
    await measureWhen(done.locator('.pane-child-name'), ({ node }) => node.scrollWidth <= node.clientWidth)
  }
  thePanelGrid(await panelGeometry(withPaths))
  await withPaths.screenshot({ path: path.join(SHOTS, 'panel-done-2x.png'), animations: 'disabled' })
  assert.deepEqual(paths.errors, [])
  await paths.page.close()
  await context.close()
})

function chatBarFixture() {
  return {
    sessions: [
      { ...pane(1, 'Review the release', 'Idle'), group: 'review', worktree: 'release-review', reviewers: ['%3'] },
      { ...pane(2, 'Fix release notes', 'Working'), group: 'build' },
      { ...pane(3, 'Verify the build', 'Idle'), group: 'build', finished: NOW - 60 },
      { ...pane(4, 'Check the rollout', 'Approval'), tmux_session: '$2', label: 'Rollout:0.4',
        ask: { pane: '%4', thread: 't4', since: NOW - 120, next: 'Approve the rollout', kind: 'approval', opened: false, snoozed_until: null } },
    ],
    groups: { $1: [{ id: 'review', name: 'Release checks', project: '' }, { id: 'build', name: 'Build', project: '' }] },
    preferences: { voiceOff: false, sideMode: 'sessions', sidePins: [{ pane: '%3' }] },
    replies: {
      chat: { messages: [
        { id: 'ask', role: 'user', text: 'Can you check the release notes and validate the build?' },
        { id: 'reply', role: 'assistant', text: 'The build passed. The release notes include the updated test results.' },
      ] },
      footer: { observed: true, notices: [], model: 'Opus 5.5', effort: 'high', mode: 'auto', context: { percent: 13 } },
      subagents: { main: {}, agents: [{ id: 'one', name: 'Check build', state: 'finished' }, { id: 'two', name: 'Check notes', state: 'finished' }], tasks: [] },
    },
  }
}

function chatGeometry(chat, expected = {}) {
  return measureWhen(chat, ({ node: root, expected }) => {
    if (expected.viewport && (innerWidth !== expected.viewport[0] || innerHeight !== expected.viewport[1])) return false
    const rect = selector => root.querySelector(selector).getBoundingClientRect()
    const size = box => [box.width, box.height]
    const header = rect('.chat-header'), tabs = rect('.pane-tabs'), form = rect('.chat-page .composer')
    const area = rect('.chat-page .composer-area'), send = rect('.chat-page .send-button')
    const tools = ['.search-toggle', '.terminal-toggle', '.keys-container > button']
    const style = selector => getComputedStyle(root.querySelector(selector))
    const details = root.querySelector('.chat-title > span')
    const sizes = {
      header: header.height,
      tabs: [tabs.height, tabs.bottom - header.bottom],
      activeFill: style('.pane-tab-pill').backgroundColor,
      chatFill: getComputedStyle(document.documentElement).backgroundColor,
      tools: tools.map(selector => [size(rect(selector)), size(rect(selector + ' > svg'))]),
      toolGaps: [rect(tools[1]).left - rect(tools[0]).right, rect(tools[2]).left - rect(tools[1]).right, header.right - rect(tools[2]).right],
      details: [getComputedStyle(details).fontSize, getComputedStyle(details).textOverflow, details.scrollWidth > details.clientWidth],
      overflow: root.querySelector('.chat-header').scrollWidth > header.width,
      area: area.height,
      form: size(form),
      scroller: rect('.chat-page .chat-scroll').height,
      textWidth: rect('.chat-page .messages').width,
      spacing: [form.top - area.top, area.bottom - form.bottom, send.top - form.top, form.right - send.right, form.bottom - send.bottom],
      composerControls: ['.attach', 'textarea', '.composer-pills', '.mic', '.send-button'].map(selector => [rect('.chat-page ' + selector).left, size(rect('.chat-page ' + selector))]),
      inputFont: style('.chat-page textarea').fontSize,
    }
    if (expected.textWidth && sizes.textWidth !== expected.textWidth) return false
    if (expected.detailOverflow !== undefined && sizes.details[2] !== expected.detailOverflow) return false
    if (expected.header && sizes.header !== expected.header) return false
    if (sizes.tabs[0] !== 34 || sizes.tabs[1] !== 0) return false
    return sizes
  }, expected)
}

function expandedComposer(form, width) {
  return measureWhen(form, ({ node, expected: width }) => {
    const box = node.getBoundingClientRect()
    return box.height > 54 && (width === undefined || box.width === width)
  }, width)
}

test('tablet chat shares one bar, expands the composer, and widens the closed-panel column', async t => {
  const server = await fixtureServer()
  t.after(() => server.close())
  const origin = 'http://127.0.0.1:' + server.address().port
  const browser = await getBrowser()
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: 1200, height: 768 }, hasTouch: true, deviceScaleFactor: 2,
    reducedMotion: 'reduce', serviceWorkers: 'block' })
  const single = chatBarFixture()
  delete single.groups
  for (const tab of single.sessions.slice(1, 3)) tab.tmux_session = '$others'
  const { page, errors } = await openFixture(context, origin, single)
  const chat = page.locator('.compact-chat')
  const bar = chat.locator('.chat-header')
  const details = bar.getByRole('button', { name: 'Session details: Claude · Idle · 13% · release-review', exact: true })
  const panelToggle = page.locator('.tablet-rail-panel button')
  const form = chat.locator('.chat-page .composer')
  const input = form.locator('textarea')
  const keyboard = chat.locator('.keys-container > button')
  await visible(form.getByRole('button', { name: /^Mode: Auto/ }))
  await visible(form.getByRole('button', { name: /2 agents/ }))
  await visible(bar.getByRole('button', { name: /^Waiting on you/ }))
  await visible(bar.getByRole('button', { name: 'Pin to side tab' }))
  await visible(bar.getByRole('tablist'))
  await visible(bar.locator('.agent-status-chip'))
  await visible(bar.locator('.pins-status-chip'))
  await hidden(chat.locator('.group-row'))
  const statusSizes = await bar.evaluate(node => {
    const search = node.querySelector('.search-toggle').getBoundingClientRect()
    return [...node.querySelectorAll('.oldest-button, .compact-status-chip')].map(chip => {
      const box = chip.getBoundingClientRect()
      return [box.height, getComputedStyle(chip).fontSize, box.right <= search.left]
    })
  })
  assert.deepEqual(statusSizes, Array(3).fill([28, '12px', true]))
  await hidden(bar.locator('.group-switch'))
  assert.equal(await page.locator('.agent-bubble, [data-gutter]').count(), 0)
  const agents = bar.locator('.agent-status-chip')
  const pins = bar.locator('.pins-status-chip')
  assert.equal((await agents.textContent()).trim(), '1 · 1')
  assert.equal((await pins.textContent()).trim(), '1')
  await visible(bar.getByRole('heading', { level: 1, name: 'Review the release', exact: true }))
  assert.equal((await details.textContent()).trim(), 'Claude · Idle · 13% · release-review')
  assert.ok(await form.getByRole('button', { name: 'Send message' }).isDisabled())
  await boxWhen(form, { height: 54 })
  const open = await chatGeometry(chat, { header: 40, detailOverflow: false })
  assert.equal(open.header, 40)
  assert.deepEqual(open.tabs, [34, 0])
  assert.equal(open.activeFill, open.chatFill)
  assert.deepEqual(open.tools, Array(3).fill([[40, 40], [20, 20]]))
  assert.deepEqual(open.toolGaps, [0, 0, 10])
  assert.deepEqual(open.details, ['12px', 'ellipsis', false])
  assert.equal(open.overflow, false)
  assert.equal(open.area, 64)
  assert.equal(open.form[1], 54)
  assert.deepEqual(open.spacing, [2, 8, 7, 7, 7])
  assert.equal(open.inputFont, '15px')
  assert.ok(open.scroller >= 660, `open message scroller: ${open.scroller}px`)
  assert.deepEqual([0, 3, 4].map(index => open.composerControls[index][1]), Array(3).fill([40, 40]))
  assert.ok(open.composerControls.every(([x], i, items) => !i || x > items[i - 1][0]))
  await assertFocusRings(page, bar.locator('button'))
  await bar.locator('.tab-add').press('Tab')
  await focused(details)
  await details.blur()

  await mkdir(SHOTS, { recursive: true })
  await page.evaluate(() => document.fonts.ready)
  for (const scheme of ['light', 'dark']) {
    await page.emulateMedia({ colorScheme: scheme })
    await page.screenshot({ path: path.join(SHOTS, `chat-open-${scheme}-2x.png`), animations: 'disabled' })
  }
  await panelToggle.tap()
  await hidden(page.locator('#tablet-sessions'))
  const closed = await chatGeometry(chat, { textWidth: 860, detailOverflow: false })
  assert.deepEqual(closed.details, ['12px', 'ellipsis', false])
  assert.equal(closed.textWidth, 860)
  assert.equal(closed.form[0], 860)
  assert.equal(closed.area, 64)
  assert.ok(closed.scroller >= 660, `closed message scroller: ${closed.scroller}px`)
  t.diagnostic(`1200×768 touch message scroller: ${open.scroller}px open, ${closed.scroller}px closed`)
  await panelToggle.evaluate(button => button.blur())
  for (const scheme of ['light', 'dark']) {
    await page.emulateMedia({ colorScheme: scheme })
    await page.screenshot({ path: path.join(SHOTS, `chat-closed-${scheme}-2x.png`), animations: 'disabled' })
  }
  await panelToggle.tap()
  await visible(page.locator('#tablet-sessions'))

  const agentPop = page.getByRole('dialog', { name: 'Agents' })
  const pinPop = page.getByRole('dialog', { name: 'Pinned chats' })
  const anchoredUnder = pop => {
    return measureWhen(pop, ({ node }) => {
      if (node.getAnimations().some(animation => animation.playState === 'running' || animation.pending)) return false
      const button = node.parentElement.querySelector('.compact-status-chip').getBoundingClientRect()
      const dialog = node.getBoundingClientRect()
      return dialog.top >= button.bottom && dialog.top <= button.bottom + 8 && dialog.right === button.right
    })
  }
  await agents.press('Enter')
  await anchoredUnder(agentPop)
  await visible(agentPop.getByRole('button', { name: /Fix release notes/ }))
  const activeAgents = agentPop.getByRole('tab', { name: /^Active/ })
  await activeAgents.press('ArrowRight')
  await visible(agentPop.getByRole('button', { name: /Verify the build/ }))
  await page.keyboard.press('Escape')
  await hidden(agentPop)
  await focused(agents)

  await agents.tap()
  await visible(agentPop)
  await pins.tap()
  await hidden(agentPop)
  await anchoredUnder(pinPop)
  await visible(pinPop.getByRole('button', { name: /Verify the build/ }).first())
  await pinPop.getByRole('button', { name: 'Pin a chat', exact: true }).tap()
  await visible(pinPop.getByRole('searchbox', { name: 'Search chats to pin' }).or(pinPop.getByRole('textbox', { name: 'Search chats to pin' })))
  await page.keyboard.press('Escape')
  await visible(pinPop.getByRole('button', { name: 'Edit', exact: true }))
  await pinPop.getByRole('button', { name: 'Close pinned chats' }).tap()
  await hidden(pinPop)
  await focused(pins)

  await details.tap()
  const info = page.getByRole('dialog', { name: /^Session details:/ })
  await visible(info)
  await info.getByRole('button', { name: 'Close' }).tap()
  await hidden(info)
  const otherHeaderActions = [
    [bar.getByRole('button', { name: /^Waiting on you/ }), 'Waiting on you'],
    [bar.locator('.review-toggle'), 'Review links'],
    [bar.locator('.search-toggle'), 'Search this chat'],
  ]
  for (const [button, name] of otherHeaderActions) {
    await button.tap()
    const dialog = page.getByRole('dialog', { name, exact: true })
    await visible(dialog)
    await page.keyboard.press('Escape')
    await hidden(dialog)
  }
  const pin = bar.locator('.side-pin-toggle')
  await pin.tap()
  await visible(pin.and(bar.locator('button[aria-pressed=true]')))
  await pin.tap()
  await visible(pin.and(bar.locator('button[aria-pressed=false]')))
  await keyboard.press('Enter')
  await visible(bar.getByRole('button', { name: 'Session options' }))
  await keyboard.press('Escape')
  await hidden(bar.locator('.keys-menu'))
  const terminal = bar.locator('.terminal-toggle')
  await terminal.tap()
  await visible(terminal.and(bar.locator('button[aria-pressed=true]')))
  await terminal.tap()
  await visible(terminal.and(bar.locator('button[aria-pressed=false]')))
  await visible(input)

  await page.emulateMedia({ reducedMotion: 'no-preference' })
  await input.evaluate(el => {
    // Hold the real outline animation at creation so observation does not depend on host load.
    const form = el.form
    const animate = form.animate
    form.animate = function (frames, options) {
      const animation = animate.call(this, frames, options)
      if (options?.pseudoElement === '::before') {
        animation.pause()
        delete form.animate
      }
      return animation
    }
    el.focus()
  })
  await visible(chat.locator('.composer[data-morph]'))
  const animatedOutline = await form.evaluate(el => {
    const outline = el.getAnimations({ subtree: true }).find(animation => animation.effect.pseudoElement === '::before')
    outline?.play()
    return !!outline
  })
  assert.ok(animatedOutline, 'focus uses the existing composer morph')
  await hidden(chat.locator('.composer[data-morph]'))
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await expandedComposer(form)
  await input.fill('A draft in the normal composer')
  await input.blur()
  await hidden(input.and(page.locator(':focus')))
  await expandedComposer(form)
  await input.fill('')
  await input.blur()
  await boxWhen(form, { height: 54 })

  await input.evaluate(el => {
    const clipboardData = new DataTransfer()
    clipboardData.setData('text/plain', 'release details\n'.repeat(8))
    el.dispatchEvent(new ClipboardEvent('paste', { clipboardData, bubbles: true, cancelable: true }))
  })
  await visible(form.getByRole('list', { name: 'Attached files and pasted text' }))
  await expandedComposer(form)
  await form.locator('.attachments').getByRole('button', { name: /^Remove/ }).tap()
  await hidden(form.getByRole('list', { name: 'Attached files and pasted text' }))
  await input.evaluate(el => el.form.contains(document.activeElement) && document.activeElement.blur())
  await boxWhen(form, { height: 54 })

  const area = chat.locator('.chat-page .composer-area')
  // The container content box is the composer width after the 14px gutters.
  await area.evaluate(el => { el.style.maxWidth = '667px' })
  await expandedComposer(form, 639)
  await area.evaluate(el => { el.style.maxWidth = '668px' })
  await boxWhen(form, { width: 640, height: 54 })
  await area.evaluate(el => { el.style.removeProperty('max-width') })

  await page.setViewportSize({ width: 1200, height: 491 })
  await expandedComposer(form)
  assert.ok((await chatGeometry(chat, { viewport: [1200, 491] })).scroller > 0)
  await page.setViewportSize({ width: 1024, height: 768 })
  const resized = await chatGeometry(chat, { viewport: [1024, 768] })
  assert.ok([40, 80].includes(resized.header))
  assert.deepEqual(resized.tabs, [34, 0])
  assert.equal(resized.overflow, false)
  assert.deepEqual(errors, [])
  await page.close()

  const longStack = chatBarFixture()
  longStack.groups.$1[0].name = 'Release candidate review and deployment validation'
  longStack.preferences.agentBubble = false
  longStack.preferences.sidePins = []
  const capped = await openFixture(context, origin, longStack)
  await capped.page.setViewportSize({ width: 1024, height: 768 })
  const cappedSwitch = capped.page.locator('.compact-chat .group-switch')
  await measureWhen(cappedSwitch, ({ node }) => {
    const name = node.querySelector('.group-name')
    return innerWidth === 1024 && node.getBoundingClientRect().width <= 220 && name.scrollWidth > name.clientWidth
  })
  assert.equal(await capped.page.locator('.compact-status-chip').count(), 0)
  assert.deepEqual(capped.errors, [])
  await capped.page.close()

  const crowded = chatBarFixture()
  delete crowded.groups
  crowded.sessions[0].worktree = 'prepare-the-release-on-a-branch-with-a-name-that-needs-an-ellipsis-when-the-window-is-narrow'
  crowded.sessions[0].opened_by = { name: 'Release lead', live: true, pane: '%2' }
  crowded.sessions.push({ ...pane(5, 'Verify notes', 'Idle'), task: '%1', task_depth: 1, task_role: 'Review' },
    ...Array.from({ length: 7 }, (_, i) => pane(10 + i, `Prepare release candidate ${i + 1}`, 'Idle')))
  const narrow = await openFixture(context, origin, crowded)
  await narrow.page.setViewportSize({ width: 1024, height: 768 })
  const narrowChat = narrow.page.locator('.compact-chat')
  await visible(narrowChat.getByRole('button', { name: /^Mode: Auto/ }))
  await hidden(narrowChat.locator('.group-switch'))
  const geometry = await chatGeometry(narrowChat, { viewport: [1024, 768], header: 80, detailOverflow: true })
  assert.equal(geometry.header, 80)
  assert.deepEqual(geometry.tabs, [34, 0])
  assert.equal(geometry.details[2], true, 'the details text ellipsizes at 1024 px')
  assert.equal(geometry.overflow, false)
  const strip = narrowChat.locator('.pane-tabs')
  await measureWhen(strip, ({ node }) => node.scrollWidth > node.clientWidth)
  const tabletTouch = await context.newCDPSession(narrow.page)
  const box = await boxWhen(strip, {})
  const start = { x: box.x + box.width - 12, y: box.y + box.height / 2 }
  await tabletTouch.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [start] })
  for (const offset of [16, 65, 110]) {
    await tabletTouch.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ ...start, x: start.x - offset }] })
  }
  await measureWhen(strip, ({ node }) => node.scrollLeft > 0)
  await strip.evaluate(node => {
    node.addEventListener('scrollend', () => { node.dataset.touchScrollEnded = '' }, { once: true })
  })
  await tabletTouch.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
  await measureWhen(strip, ({ node }) => node.hasAttribute('data-touch-scroll-ended'))
  await strip.evaluate(el => el.scrollTo({ left: 0, behavior: 'instant' }))
  await measureWhen(strip, ({ node }) => node.scrollLeft === 0)
  const moreTab = strip.getByRole('button', { name: /with a task$/ })
  await moreTab.focus()
  await measureWhen(strip, ({ node }) => node.contains(document.activeElement) && node.scrollLeft > 0)
  await visible(narrowChat.locator(':scope > .chat-header + .task-chips + .opened-by'))
  assert.deepEqual(narrow.errors, [])
  await context.close()
})

test('tablet rotation keeps the draft, the panel preference, and the saved bubble docks', async t => {
  const server = await fixtureServer()
  t.after(() => server.close())
  const origin = 'http://127.0.0.1:' + server.address().port
  const browser = await getBrowser()
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: 1200, height: 768 }, hasTouch: true, reducedMotion: 'reduce', serviceWorkers: 'block' })
  await context.addInitScript(() => {
    localStorage.setItem('tether.agent-bubble.v1', JSON.stringify({ side: 'left', y: .25 }))
    localStorage.setItem('tether.pin-bubble.v1', JSON.stringify({ side: 'left', y: .65 }))
  })
  const { page, errors } = await openFixture(context, origin, chatBarFixture())
  const rail = page.locator('.tablet-rail')
  const toggle = rail.getByRole('button', { name: 'Sessions panel' })
  const input = page.locator('.chat-page .composer textarea:enabled')
  const bubbles = page.locator('.app-shell > .agent-bubble')
  const phoneBar = page.locator('.phone-tabbar')
  const places = ['tether.agent-bubble.v1', 'tether.pin-bubble.v1']
  const assertDocks = async ({ width, height, left }) => {
    // Dock geometry is relative to the free height, excluding the visible phone bar.
    await measureWhen(page.locator('.app-shell'), ({ node, expected: { width, height, left } }) => {
      if (innerWidth !== width || innerHeight !== height) return false
      const phoneHeight = node.querySelector('.phone-tabbar')?.getBoundingClientRect().height ?? 0
      const docks = [...node.querySelectorAll(':scope > .agent-bubble')]
      return docks.length === 2 && docks.every((dock, index) => {
        const box = dock.getBoundingClientRect()
        const fraction = index ? .65 : .25
        const top = 60 + fraction * (height - phoneHeight - 52 - 12 - 60) + 2
        return dock.matches('.left.docked') && box.x === left && Math.abs(box.y - top) <= 1 && box.right < width
      })
    }, { width, height, left })
  }
  await visible(rail)
  await toggle.tap()
  await visible(page.locator('.app-shell.tablet-shell[data-tablet-panel=closed]'))
  const draft = 'Keep this unsent through rotation'
  await input.fill(draft)
  await input.blur()
  assert.equal(await bubbles.count(), 0)

  await page.setViewportSize({ width: 768, height: 1024 })
  await visible(phoneBar)
  assert.equal(await page.locator('.app-shell:is(.tablet-shell, [data-tablet-panel])').count(), 0)
  assert.equal(await input.inputValue(), draft)
  await assertDocks({ width: 768, height: 1024, left: 0 })
  await page.getByRole('button', { name: /^Open sessions/ }).tap()
  const drawer = page.getByRole('dialog', { name: 'Sessions', exact: true })
  await visible(drawer)
  await drawer.dispatchEvent('click', { clientX: 10, clientY: 10 })
  await visible(drawer)
  await drawer.dispatchEvent('click', { clientX: 10, clientY: -1 })
  await hidden(drawer)

  await page.setViewportSize({ width: 1200, height: 768 })
  await visible(rail)
  await visible(toggle.and(rail.locator('button[aria-expanded=false]')))
  assert.equal(await input.inputValue(), draft)
  assert.equal(await bubbles.count(), 0)

  await rail.getByRole('button', { name: 'Files', exact: true }).tap()
  await visible(page.getByRole('region', { name: 'Files', exact: true }))
  await assertDocks({ width: 1200, height: 768, left: 60 })
  await toggle.tap()
  await visible(page.locator('#tablet-sessions'))
  await assertDocks({ width: 1200, height: 768, left: 60 })
  await toggle.tap()
  await hidden(page.locator('#tablet-sessions'))
  await bubbles.first().tap()
  const agents = page.getByRole('dialog', { name: 'Agents', exact: true })
  await measureWhen(agents, ({ node }) => node.getBoundingClientRect().left >= 60)
  await page.keyboard.press('Escape')
  await hidden(agents)

  await rail.locator('[data-ui=More]').tap()
  await page.getByRole('menuitem', { name: 'Share' }).tap()
  await visible(page.getByRole('region', { name: 'Share', exact: true }))
  await assertDocks({ width: 1200, height: 768, left: 60 })
  await bubbles.last().tap()
  const pins = page.getByRole('dialog', { name: 'Pinned chats' })
  await measureWhen(pins, ({ node }) => node.getBoundingClientRect().left >= 60)
  await page.keyboard.press('Escape')
  await hidden(pins)
  await rail.getByRole('button', { name: 'Home' }).tap()
  await visible(page.locator('.home'))
  await boxWhen(page.locator('.app-shell > .side-pin-bubble'), { x: 60 })
  assert.equal(await bubbles.count(), 1)
  assert.equal(await page.locator('.compact-status-chip').count(), 0)
  await toggle.tap()
  const openPanel = page.locator('#tablet-sessions')
  const [railBox, panelBox, pinBox] = await Promise.all([
    boxWhen(rail, { width: 60 }), boxWhen(openPanel, { x: 60, width: 256 }), boxWhen(bubbles, { x: 316 }),
  ])
  assert.equal(pinBox.x, panelBox.x + panelBox.width)
  assert.ok(pinBox.x >= railBox.x + railBox.width)
  assert.equal(await bubbles.evaluate(el => getComputedStyle(el, '::before').left), '0px', 'the hit area stays beside the panel too')
  await page.screenshot({ path: path.join(SHOTS, 'home-pin-open.png'), animations: 'disabled' })
  await bubbles.tap()
  await measureWhen(pins, ({ node, expected }) => node.getBoundingClientRect().left >= expected, pinBox.x)
  await page.keyboard.press('Escape')
  await hidden(pins)
  await toggle.tap()
  await hidden(openPanel)
  await rail.getByRole('button', { name: 'Chats', exact: true }).tap()
  await visible(page.locator('.agent-status-chip'))
  assert.equal(await bubbles.count(), 0)
  assert.equal(await toggle.getAttribute('aria-expanded'), 'false')
  assert.equal(await input.inputValue(), draft)
  assert.deepEqual(await page.evaluate(keys => keys.map(key => JSON.parse(localStorage.getItem(key))), places),
    [{ side: 'left', y: .25 }, { side: 'left', y: .65 }])
  assert.deepEqual(errors, [])
  await page.close()
  await context.close()

  // The desktop media query also updates live when a fine-pointer context acquires touch.
  const mouse = await browser.newContext({ viewport: { width: 1200, height: 768 }, serviceWorkers: 'block' })
  const changed = await openFixture(mouse, origin, chatBarFixture())
  await visible(changed.page.locator('.app-shell.with-rail .workspace'))
  const cdp = await mouse.newCDPSession(changed.page)
  await cdp.send('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 1 })
  await visible(changed.page.locator('.app-shell.tablet-shell > .tablet-rail'))
  assert.deepEqual(changed.errors, [])
  await changed.page.close()
  await mouse.close()
})

test('tablet top bar gives long and numerous tabs a full row', async t => {
  const server = await fixtureServer()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: 1200, height: 768 }, hasTouch: true, deviceScaleFactor: 2,
    reducedMotion: 'reduce', serviceWorkers: 'block' })
  const origin = 'http://127.0.0.1:' + server.address().port
  const crowded = chatBarFixture()
  const names = ['Review the release and deployment plan', 'Check the revised production runbook', 'Confirm the rollout readiness checks']
  crowded.sessions.slice(0, 3).forEach((tab, i) => { tab.pane_name = names[i]; tab.group = 'review' })
  crowded.groups.$1[0].name = 'Release checks'
  crowded.preferences.paneOrder = { $1: ['%2', '%3', '%1'] }
  // Use the phone layout of this build. The separate pixel proof checks that layout against origin/main.
  const legacyContext = await browser.newContext({ viewport: { width: 1000, height: 768 }, hasTouch: true,
    reducedMotion: 'reduce', serviceWorkers: 'block' })
  const legacy = await openFixture(legacyContext, origin, crowded)
  await visible(legacy.page.locator('.app-shell.phone-tabs'))
  const legacyTabs = legacy.page.locator('.pane-tabs [role=tab]')
  await legacyTabs.nth(2).waitFor()
  await legacy.page.evaluate(() => document.fonts.ready)
  const widths = await legacyTabs.evaluateAll(tabs => Object.fromEntries(tabs.map(tab => [tab.dataset.pane, tab.getBoundingClientRect().width])))
  assert.equal(Object.keys(widths).length, 3)
  assert.deepEqual(legacy.errors, [])
  await legacy.page.close()
  await legacyContext.close()

  const { page, errors } = await openFixture(context, origin, crowded)
  const bar = page.locator('.compact-chat > .chat-header')
  const toggle = page.getByRole('button', { name: 'Sessions panel' })
  await visible(bar.locator('.chat-title[title*="13%"]'))
  await visible(bar.locator('.pins-status-chip'))
  const strip = bar.locator('.pane-tabs')
  const ready = async (expected = {}) => {
    const sizes = await measureWhen(bar, ({ node: header, expected }) => {
      if (expected.width && innerWidth !== expected.width) return false
      const rect = element => element.getBoundingClientRect()
      const outer = rect(header)
      const tabs = header.querySelector('.chat-header-tabs')
      const tools = header.querySelector('.chat-header-tools')
      const strip = tabs.querySelector('.pane-tabs')
      const details = tools.querySelector('.chat-title > span')
      const active = strip.querySelector('[aria-selected=true]')
      if (!active) return false
      const outside = (inner, outer) => inner.left < outer.left - .5 || inner.right > outer.right + .5
        || inner.top < outer.top - .5 || inner.bottom > outer.bottom + .5
      const sizes = {
        height: outer.height, width: outer.width, tabGroup: rect(tabs).width,
        tabTop: rect(tabs).top - outer.top, toolTop: rect(tools).top - outer.top,
        toolRight: outer.right - rect(tools).right, stripHeight: rect(strip).height,
        scroll: strip.scrollWidth > strip.clientWidth + 1,
        activeVisible: !outside(rect(active), rect(strip)),
        scrollLeft: strip.scrollLeft,
        detailsWidth: details.clientWidth, detailOverflow: details.scrollWidth > details.clientWidth + 1,
        outside: [...header.children, ...tools.children].filter(el => !el.matches('.visually-hidden')).some(el => rect(el).width && outside(rect(el), outer)),
        scroller: rect(header.closest('.chat-panel').querySelector('.chat-page .chat-scroll')).height,
        tabs: [...strip.querySelectorAll('[role=tab]')].map(tab => [tab.dataset.pane, rect(tab).width]),
      }
      if (expected.height && sizes.height !== expected.height) return false
      if (expected.scroll !== undefined && sizes.scroll !== expected.scroll) return false
      if (expected.detailOverflow !== undefined && sizes.detailOverflow !== expected.detailOverflow) return false
      return sizes.activeVisible && (!expected.scrolled || sizes.scrollLeft > 0) && sizes
    }, expected)
    assert.ok([40, 80].includes(sizes.height) && sizes.stripHeight === 34, JSON.stringify(sizes))
    assert.ok(!sizes.outside && sizes.activeVisible && sizes.toolTop === 0 && sizes.toolRight === 0, JSON.stringify(sizes))
    assert.equal(sizes.tabTop, sizes.height - 40)
    return sizes
  }
  const shot = async label => {
    await mkdir(SHOTS, { recursive: true })
    await page.evaluate(() => document.fonts.ready)
    for (const scheme of ['light', 'dark']) {
      await page.emulateMedia({ colorScheme: scheme })
      await page.screenshot({ path: path.join(SHOTS, `${label}-${scheme}-2x.png`), animations: 'disabled' })
    }
  }
  const longOpen = await ready({ height: 80, scroll: false, detailOverflow: false })
  assert.equal(longOpen.height, 80)
  assert.equal(longOpen.tabGroup, longOpen.width)
  assert.ok(!longOpen.scroll && !longOpen.detailOverflow && longOpen.scroller >= 620, JSON.stringify(longOpen))
  for (const [id, width] of longOpen.tabs) assert.ok(width >= widths[id] - .5, JSON.stringify({ id, width, baseline: widths[id] }))
  await assertFocusRings(page, bar.locator('button'))
  await mkdir(SHOTS, { recursive: true })
  await bar.locator('.tab-add').focus()
  await bar.screenshot({ path: path.join(SHOTS, 'focus-new-tab-2x.png') })
  await strip.locator('.tab-add').press('Tab')
  const detailButton = bar.locator('.chat-title')
  await focused(detailButton)
  await bar.screenshot({ path: path.join(SHOTS, 'focus-top-row-2x.png') })
  await detailButton.blur()
  await shot('long-tabs-open')
  await bar.locator('.group-switch').tap()
  const stackPicker = page.getByRole('dialog', { name: 'Stacks' })
  await visible(stackPicker)
  await stackPicker.getByRole('button', { name: 'Close', exact: true }).tap()
  await hidden(stackPicker)

  await toggle.tap()
  await hidden(page.locator('#tablet-sessions'))
  const longClosed = await ready({ scroll: false, detailOverflow: false })
  assert.ok(!longClosed.scroll && !longClosed.detailOverflow)
  await shot('long-tabs-closed')

  const refresh = () => page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
  crowded.sessions.slice(0, 3).forEach((tab, i) => { tab.pane_name = ['Release', 'Build', 'Notes'][i] })
  await refresh()
  await visible(strip.getByRole('tab', { name: /^Notes/ }))
  const shortClosed = await ready({ height: 40, scroll: false, detailOverflow: false })
  assert.equal(shortClosed.height, 40)
  assert.ok(!shortClosed.scroll && !shortClosed.detailOverflow)
  await toggle.tap()
  await visible(page.locator('#tablet-sessions'))
  await page.setViewportSize({ width: 1024, height: 768 })
  const narrow = await ready({ width: 1024, height: 80, detailOverflow: false })
  assert.equal(narrow.height, 80)
  assert.ok(!narrow.detailOverflow && narrow.detailsWidth >= 96)

  // Reflect tabs added outside this browser, and their subsequent closure, in the real session refresh path.
  const extra = Array.from({ length: 14 }, (_, i) => ({ ...pane(10 + i, `Follow up on deployment decision ${i + 1}`, 'Idle'), group: 'review' }))
  crowded.sessions.push(...extra)
  crowded.preferences.paneOrder.$1.push(...extra.map(tab => tab.id))
  await page.setViewportSize({ width: 1200, height: 768 })
  await refresh()
  await page.waitForFunction(() => document.querySelectorAll('.compact-chat .pane-tabs [role=tab]').length === 17)
  await page.locator('#tablet-sessions [data-select-pane="%23"]').tap()
  await visible(strip.locator('[data-pane="%23"][aria-selected=true]'))
  const many = await ready({ width: 1200, height: 80, scroll: true, scrolled: true, detailOverflow: false })
  assert.ok(many.scrollLeft > 0)
  assert.equal(many.height, 80)
  assert.equal(many.tabGroup, many.width)
  assert.ok(many.scroll && !many.detailOverflow)
  await shot('seventeen-tabs')
  await toggle.tap()
  await hidden(page.locator('#tablet-sessions'))
  crowded.sessions.splice(-extra.length)
  await refresh()
  await page.waitForFunction(() => document.querySelectorAll('.compact-chat .pane-tabs [role=tab]').length === 3)
  const fewer = await ready({ height: 40, scroll: false })
  assert.equal(fewer.height, 40)
  assert.ok(!fewer.scroll)
  t.diagnostic(`1200×768 touch, 3 long tabs: ${longOpen.height}px bar, ${longOpen.scroller}px scroller, ${longClosed.height}px bar with panel closed`)
  assert.deepEqual(errors, [])
  await context.close()
})
