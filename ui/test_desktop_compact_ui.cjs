// The desktop compact shell uses the real app with isolated fixtures.
const assert = require('node:assert/strict')
const http = require('node:http')
const { mkdir, readFile } = require('node:fs/promises')
const path = require('node:path')
const { test } = require('node:test')
const { getBrowser, prefsStore, shotsDir, emptyApiFixtures } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = shotsDir('desktop-compact')
const MIME = { '.js': 'text/javascript', '.css': 'text/css', '.woff2': 'font/woff2', '.svg': 'image/svg+xml', '.png': 'image/png' }
const now = 1796045400
const makePane = (id, name, fields = {}) => ({
  id: '%' + id, tmux_session: '$1', label: 'Project:0.' + id, pane_name: name,
  thread: 'fixture-' + id, agent: 'claude', state: 'Idle', writable: true, dir: '/work', ...fields,
})
const BASE = [
  makePane(1, 'Review the release and deployment plan', { group: 'release', needs: {kind: 'plan', text: 'Check the plan'} }),
  makePane(2, 'Check the revised production runbook', { group: 'release', state: 'Working' }),
  makePane(3, 'Confirm the rollout readiness checks', { group: 'release' }),
  makePane(4, 'Update the test plan', { group: 'build', task: '%1', task_role: 'Worker' }),
  makePane(5, 'Rollout', { tmux_session: '$2', label: 'Rollout:0.5', state: 'Approval',
    ask: { pane: '%5', thread: 'fixture-5', since: now - 20, next: 'Approve the rollout', kind: 'approval' } }),
]
const limits = percent => ({ windows: [{ label: '7d', percent, resets_at: null }], reported_at: null })
const replies = {
  'autonomy/review': emptyApiFixtures['autonomy/review'],
  'browser/bookmarks': { bookmarks: [] },
  catalog: { commands: [], plugins: [], mcp: [], note: '' },
  'work/board': { revision: 1, projects: [{ name: 'Release', prefix: 'REL', folder: '/work', triage: '', work: '', feeds: [], jira: '', qaStatus: '', jiraUser: '' }], items: [], stages: [] },
  'projects/backlog': { text: '- [ ] Release notes #B1\n- [ ] Review deployment (claude · pane %2) #B2\n', version: '1', limit: 1000 },
  'side-shells': { shells: [] },
  host: { name: 'Fixture' },
  footer: { observed: true, model: 'Opus', notices: [] },
  reminders: { now, reminders: [{ id: 'R1', text: 'Read the review', state: 'due', due: now - 5, created: now - 10, by: 'you', fired_at: now - 5 }] },
  usage: { claude: limits(63), codex: limits(84) },
  subagents: { main: null, agents: [], tasks: [] },
  'codex-runs': { running: 0, runs: [] },
  'browser/agents': { enabled: true, available: true, agents: [], asks: [] },
  'browser/tabs': { tabs: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  'repo/changes': { folder: '/work', mode: 'parent', repos: [], truncated: false },
  'repo/tree': { folder: '/work', path: '', entries: [], truncated: false },
  live: { goal: null, tasks: [] },
  'files/list': { path: '/work', parent: '/', entries: [], truncated: false },
  'files/places': { home: '/work', sessions: [], pinned: [] },
  'share/list': { files: [], usage: { used: 0, quota: 1000 } },
  'share/uploads': { uploads: [] },
}

async function serverForTest() {
  const server = http.createServer(async (request, response) => {
    const url = new URL(request.url, 'http://localhost')
    if (!url.pathname.startsWith('/chat/')) return response.writeHead(404).end()
    const file = path.resolve(DIST, url.pathname.slice('/chat/'.length) || 'index.html')
    if (!file.startsWith(DIST + path.sep)) return response.writeHead(404).end()
    try {
      const body = await readFile(file)
      response.writeHead(200, { 'Content-Type': MIME[path.extname(file)] || 'text/html' }).end(body)
    } catch { response.writeHead(404).end() }
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  return server
}

async function fixture(context, server, options = {}) {
  const origin = 'http://127.0.0.1:' + server.address().port
  const page = await context.newPage()
  const sessions = structuredClone(options.sessions ?? BASE), actions = [], errors = [], requests = []
  const groups = [
    { id: 'release', name: 'Release checks', project: '' }, { id: 'build', name: 'Build', project: '' },
  ]
  if (options.reviewers) sessions[0].reviewers = ['%3']
  let undone = false
  const history = () => ({
    entries: [], next_undo: undone ? null : 'u1', next_redo: undone ? 'u1' : null,
    next_undo_label: undone ? null : 'Rename tab', next_redo_label: undone ? 'Rename tab' : null,
  })
  const preferences = { voiceOff: true, sideMode: 'sessions', selected: '%1', ...options.preferences }
  const prefs = prefsStore({ prefs: preferences })
  page.setDefaultTimeout(10000)
  page.on('pageerror', error => errors.push(error.message))
  page.on('console', message => { if (message.text().startsWith('Tether stopped:')) errors.push(message.text()) })
  await page.clock.setFixedTime(new Date(now * 1000))
  await page.addInitScript(initial => {
    // Seed the page only: the same-origin terminal frame would store these prefs again, and the page adopts that write.
    if (window !== window.top) return
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify(initial))
    localStorage.setItem('tether.backlog.seen', '1')
    if (navigator.connection) Object.defineProperty(navigator.connection, 'saveData', { value: true })
  }, preferences)
  if (options.overlay) await page.addInitScript(({ left, right, height }) => {
    const overlay = Object.assign(new EventTarget(), { visible: true, left, right, height,
      getTitlebarAreaRect() { return new DOMRect(this.left, 0, innerWidth - this.left - this.right, this.height) },
    })
    Object.defineProperty(navigator, 'windowControlsOverlay', { value: overlay })
  }, options.overlay)
  await page.routeWebSocket('**/*', socket => socket.close())
  await page.route('**/*', async route => {
    const url = new URL(route.request().url())
    if (url.origin !== origin) return route.abort('blockedbyclient')
    if (url.pathname.startsWith('/terminal/')) return route.fulfill({ contentType: 'text/html', body: 'Fixture terminal' })
    if (url.pathname.startsWith('/chat/')) {
      const file = path.resolve(DIST, url.pathname.slice('/chat/'.length) || 'index.html')
      if (!file.startsWith(DIST + path.sep)) return route.abort('blockedbyclient')
      try { return await route.fulfill({ path: file, contentType: MIME[path.extname(file)] || 'text/html' }) }
      catch (error) { if (error.code !== 'ENOENT') throw error; return route.fulfill({ status: 404 }) }
    }
    const endpoint = url.pathname.slice('/mobile/api/'.length)
    requests.push(endpoint)
    const json = body => route.fulfill({ json: body })
    if (endpoint === 'stream') return route.fulfill({ status: 204 })
    if (endpoint === 'prefs') return json(route.request().method() === 'POST' ? prefs.post(route.request().postDataJSON()) : prefs.get())
    if (endpoint === 'layouts') return json({ layouts: options.layouts ?? [], errors: [] })
    if (endpoint === 'sessions') {
      if (options.connection) {
        await options.connection
        return route.fulfill({ status: 503, json: { error: 'Fixture connection unavailable' } })
      }
      return json({ sessions, default_thread: 'fixture-1', groups: { $1: groups } })
    }
    if (endpoint === 'chat') {
      const pane = sessions.find(tab => tab.id === url.searchParams.get('session')) ?? sessions[0]
      return json({ session: pane.id, thread: pane.thread, agent: pane.agent, state: pane.state, writable: true, busy: false,
        earlier: 0, messages: [{ id: 'hello', role: 'assistant', text: 'The build passed.' }] })
    }
    if (endpoint === 'groups/move') {
      const data = route.request().postDataJSON()
      actions.push({ endpoint, ...data })
      sessions.find(pane => pane.id === data.pane).group = data.group
      return json({ ok: true })
    }
    if (endpoint === 'pane-name') {
      const data = route.request().postDataJSON()
      actions.push({ endpoint, ...data })
      sessions.find(pane => pane.id === data.pane).pane_name = data.name
      return json({ ok: true })
    }
    if (endpoint === 'history' && options.history) {
      return json({ chats: [options.history], total: 1, next: null, counts: { all: 1, claude: 1, codex: 0 }, dirs: [] })
    }
    if (endpoint === 'resume' && options.history) {
      const data = route.request().postDataJSON()
      actions.push({ endpoint, ...data })
      const after = sessions.find(pane => pane.id === data.after)
      const pane = makePane(90, options.history.title, { tmux_session: after.tmux_session, label: after.label.split(':')[0] + ':0.90' })
      sessions.push(pane)
      return json({ pane: pane.id })
    }
    if (endpoint === 'upload') return json({ path: '/fixture/plan.txt', name: 'plan.txt' })
    if (endpoint === 'split' || endpoint === 'fork') {
      const data = route.request().postDataJSON()
      actions.push({ endpoint, ...data })
      const pane = makePane(sessions.length + 1, endpoint === 'split' ? 'New fixture tab' : 'Side fixture chat')
      sessions.push(pane)
      return json({ pane: pane.id, name: pane.pane_name })
    }
    if (endpoint === 'undo') {
      if (route.request().method() === 'POST') {
        const data = route.request().postDataJSON()
        undone = data.action === 'undo'
        actions.push({ endpoint, ...data })
        return json({ status: 'done', id: 'u1', label: 'Rename tab', direction: data.action })
      }
      return json(history())
    }
    return json(options.replies?.[endpoint] ?? replies[endpoint] ?? {})
  })
  await page.goto(origin + '/chat/?session=%251', { waitUntil: 'domcontentloaded' })
  if (options.overlay) await page.evaluate(() => {
    // Match the installed-window stylesheet with the fixture overlay geometry.
    for (const sheet of document.styleSheets) for (const rule of sheet.cssRules) {
      if (rule instanceof CSSMediaRule && rule.conditionText === '(display-mode: window-controls-overlay)') rule.media.mediaText = 'all'
    }
  })
  return { page, errors, actions, requests }
}

const visible = locator => locator.waitFor({ state: 'visible' })
const hidden = locator => locator.waitFor({ state: 'hidden' })
const close = async (page, dialog) => { await page.keyboard.press('Escape'); await hidden(dialog) }

async function capture(page, name) {
  await page.evaluate(() => document.fonts.ready)
  await page.screenshot({ path: path.join(SHOTS, name + '.png'), animations: 'disabled' })
}

async function assertRailItems(rail, usageCount) {
  await visible(rail.getByRole('button', { name: /^Work board/ }))
  const items = await rail.locator('button.app-rail-button').evaluateAll(buttons => buttons.map(button => {
    const label = button.querySelector('.desktop-rail-label')
    if (!label) return { name: button.ariaLabel }
    const box = button.getBoundingClientRect()
    const { top, right, bottom, left } = label.getBoundingClientRect()
    // Include the SVG inside Figure, which can extend beyond its wrapper in a short item.
    // Running uses a dot and count. Usage uses a percentage, bar, and sometimes a model name.
    const marks = [...button.querySelectorAll(':scope > :not(.desktop-rail-label), .desktop-rail-figure > :not(.desktop-rail-badge)')]
      .map(mark => mark.getBoundingClientRect())
    const hasVisibleMark = marks.length > 0 && marks.every(mark => mark.width > 0 && mark.height > 0)
    return { label: label.textContent, width: box.width, height: box.height,
      markGap: hasVisibleMark ? Math.min(...marks.map(mark => top - mark.bottom)) : 0,
      fits: top >= box.top && right <= box.right && bottom <= box.bottom && left >= box.left &&
        label.scrollWidth <= label.clientWidth && label.scrollHeight <= label.clientHeight }
  }))
  const labels = ['Home', 'Chats', 'Files', 'Terminals', 'More', 'Layout', 'Panels', 'Needs you',
    'Backlog', 'Reminders', 'Board', 'Factory', 'Waiting', 'Running', ...Array(usageCount).fill('Used'), 'Settings']
  assert.deepEqual(items.map(item => item.label), labels)
  assert.deepEqual(items.filter(item => !(item.markGap > 0)), [], 'Every icon or meter must end above its label with space between them')
  assert.deepEqual(items.filter(item => item.width !== 54 || item.height !== 44 || !item.fits), [],
    'Every labeled rail item must fit its 54 × 44 px box')
}

test('every desktop rail control and badge fits inside the rail', async t => {
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  const failures = []
  for (const count of [9, 99, 100]) {
    const rows = Array.from({ length: count }, (_, index) => index + 2)
    const sessions = [makePane(1, 'Current chat'), ...rows.map(id => makePane(id, `Waiting chat ${id}`, {
      ask: { pane: `%${id}`, thread: `fixture-${id}`, since: now - id, next: 'Check the plan', kind: 'question' },
    }))]
    const context = await browser.newContext({ viewport: { width: 1366, height: 768 }, serviceWorkers: 'block' })
    try {
      const { page, errors } = await fixture(context, server, { sessions, preferences: { attention: true }, replies: {
        'projects/backlog': { ...replies['projects/backlog'], text: rows.map(id => `- [ ] Fixture item (claude · pane %2) #B${id}`).join('\n') },
        reminders: { now, reminders: rows.map(id => ({ ...replies.reminders.reminders[0], id: `R${id}` })) },
        'work/board': { ...replies['work/board'], items: rows.map(id => ({ id: `REL-${id}`, project: 'Release',
          title: `Decision ${id}`, stage: 'needs', updated: now - id, tabs: [], refs: [], history: [],
          ask: { id: `ask-${id}`, at: now - id, q: 'Approve the plan?', options: ['Yes', 'No'] },
        })) },
      } })
      const rail = page.locator('.app-rail')
      const sessionsPanel = page.locator('.desktop-panel-toggle')
      await sessionsPanel.click()
      assert.match(await sessionsPanel.getAttribute('aria-label'), /^Sessions panel, \d+ in Catch up$/)
      const countText = count > 99 ? /^99\+$/ : new RegExp(`^${count}$`)
      const catchUp = sessionsPanel.locator('.desktop-rail-badge').filter({ hasText: countText })
      await visible(catchUp)
      assert.ok(await catchUp.evaluate(badge => {
        const button = badge.closest('button').getBoundingClientRect(), box = badge.getBoundingClientRect()
        return box.left >= button.left && box.right <= button.right && box.top >= button.top && box.bottom <= button.bottom
      }))
      const badges = [/^Home,/, /^Needs you,/, /^Backlog,/, /^Reminders,/, /^Work board,/, /^Waiting, open the oldest waiting tab,/]
      for (const name of badges) {
        const badge = rail.getByRole('button', { name }).locator('.desktop-rail-badge')
        await visible(badge.filter({ hasText: countText }))
      }
      for (const [width, height] of [[1366, 768], [1280, 720]]) {
        await page.setViewportSize({ width, height })
        const geometry = await rail.evaluate(nav => {
          const rail = nav.getBoundingClientRect()
          const bounds = [...nav.querySelectorAll('button, [role=status], .desktop-rail-badge')].map(element => {
            const box = element.getBoundingClientRect()
            const { left, top, right, bottom } = element.closest('button')?.getBoundingClientRect() ?? box
            return { name: element.closest('button')?.ariaLabel ?? element.ariaLabel,
              badge: element.matches('.desktop-rail-badge'),
              insets: [box.left - rail.left, rail.right - box.right, box.top - rail.top, rail.bottom - box.bottom],
              inButton: box.left >= left && box.right <= right && box.top >= top && box.bottom <= bottom,
            }
          })
          return { bounds, badgeRight: Math.min(...bounds.filter(item => item.badge).map(item => item.insets[1])) }
        })
        const label = `${width}×${height} count ${count}`
        t.diagnostic(`${label}, minimum badge right inset ${geometry.badgeRight}px`)
        for (const { name, badge, insets, inButton } of geometry.bounds) {
          const [left, right, top, bottom] = insets
          const sideInset = badge ? 4 : 2
          if (!inButton || left < sideInset || right < sideInset || top < 4 || bottom < 4) {
            failures.push(`${label}: ${name}${badge ? ' badge' : ''} ${insets.join(', ')} px`)
          }
        }
      }
      assert.deepEqual(errors, [])
    } finally {
      await context.close()
    }
  }
  assert.deepEqual(failures, [])
})

test('desktop top row puts five 28 px controls beside the tabs in both display modes', async t => {
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  if (process.env.SHOTS) await mkdir(SHOTS, { recursive: true })
  for (const [width, height, left, rowHeight, panelWidth, installedPanelWidth] of [
    [1366, 800, 80, 38, 248, 248], [1280, 720, 96, 42, 180, 228],
  ]) {
    for (const installed of [false, true]) {
      const overlay = installed ? { left, right: 118, height: rowHeight } : undefined
      const context = await browser.newContext({ viewport: { width, height }, reducedMotion: 'reduce', serviceWorkers: 'block' })
      try {
        const { page, errors } = await fixture(context, server, { overlay, replies: { usage: { codex: limits(84) } }, preferences: {
          panelSizes: { classic: { sessions: panelWidth } }, tabFit: 'squeeze',
        } })
        await visible(page.locator('.workspace-tabs .workspace-stack-pill').first())
        const lead = page.locator('.desktop-top-lead')
        assert.equal(await lead.count(), 1, 'Desktop history and the Sessions toggle belong in the top row')
        const toggle = lead.getByRole('button', { name: /^Sessions panel/ })
        const undo = lead.getByRole('button', { name: 'Undo: Rename tab', exact: true })
        await visible(undo)
        const controls = lead.getByRole('button')
        assert.deepEqual(await controls.evaluateAll(buttons => buttons.map(button => button.ariaLabel)),
          ['Sessions panel', 'Back', 'Forward', 'Undo: Rename tab', 'Redo'])
        assert.equal(await page.locator('.app-rail .history-step').count(), 0)
        await toggle.focus()
        for (const index of [1, 2, 3, 4]) {
          await page.keyboard.press('Tab')
          assert.ok(await controls.nth(index).evaluate(button => button === document.activeElement && button.matches(':focus-visible')))
        }
        await page.keyboard.press('Tab')
        assert.ok(await page.locator('.app-rail button').first().evaluate(button => button === document.activeElement))
        for (const open of [true, false]) {
          if (!open) await toggle.click()
          const sidebar = page.locator('#desktop-sessions')
          if (open) await visible(sidebar)
          else await hidden(sidebar)
          for (const theme of ['light', 'dark']) {
            await page.evaluate(value => { document.documentElement.dataset.theme = value }, theme)
            const info = await lead.evaluate(el => {
              const box = node => node.getBoundingClientRect().toJSON()
              const css = node => getComputedStyle(node)
              const region = node => css(node).appRegion || css(node).webkitAppRegion
              const hit = node => {
                const { x, y, width, height } = box(node)
                return node.contains(document.elementFromPoint(x + width / 2, y + height / 2))
              }
              const row = document.querySelector('.desktop-top-tabs')
              const tabControls = [...row.querySelectorAll('.recent-picker-toggle, .stack-pill, .tab-add')]
              const line = node => css(node).borderBottom
              return {
                lead: box(el), row: box(row), sidebar: box(document.querySelector('#desktop-sessions')),
                rail: box(document.querySelector('.app-rail')), chat: box(document.querySelector('.workspace')),
                inbox: box(document.querySelector('.inbox')),
                borders: [line(el), line(row)], region: region(el),
                buttons: [...el.querySelectorAll('button')].map(button => ({
                  ...box(button), region: region(button), hit: hit(button), icon: box(button.querySelector('svg')).width,
                })),
                tabControls: tabControls.map(node => ({ ...box(node), hit: hit(node) })),
              }
            })
            const tag = `${installed ? 'installed' : 'browser'}-${open ? 'open' : 'closed'}-${width}x${height}-${theme}`
            const { buttons, row, lead: zone, borders, region, tabControls } = info
            assert.equal(buttons[0].left, (overlay?.left ?? 0) + 8, tag)
            assert.ok(buttons.every(b => b.width === 28 && b.height === 28 && b.y === buttons[0].y &&
              b.icon >= 16 && b.icon <= 18 && b.hit), tag)
            assert.deepEqual(buttons.slice(1).map((b, i) => b.left - buttons[i].right), [10, 2, 10, 2], tag)
            assert.equal(row.top, zone.top, tag)
            assert.equal(row.height, zone.height, tag)
            assert.equal(row.height, overlay?.height ?? 36, tag)
            assert.equal(borders[0], borders[1], tag)
            assert.equal(row.left, zone.right, tag)
            assert.equal(row.left, Math.max(open ? info.sidebar.right : 0, buttons.at(-1).right + 8), tag)
            if (open) {
              assert.equal(info.rail.width, 60, tag)
              assert.equal(info.sidebar.width, installed ? installedPanelWidth : panelWidth, tag)
              assert.ok(Math.abs(info.chat.width - (width - info.rail.width - info.sidebar.width - info.inbox.width)) < 1, tag)
            }
            assert.ok(await page.locator('.app-rail').evaluate(el => el.getBoundingClientRect().top >=
              document.querySelector('.desktop-top-tabs').getBoundingClientRect().bottom), tag)
            assert.ok(tabControls.length >= 3 && tabControls.every(b => b.hit && b.left >= row.left && b.right <= width - (overlay?.right ?? 0)), tag)
            if (installed) {
              assert.equal(region, 'drag', tag)
              assert.ok(buttons.every(b => b.region === 'no-drag'), tag)
            }
            if (process.env.SHOTS) await capture(page, tag)
          }
        }
        await undo.hover()
        assert.match(await undo.getAttribute('title'), /^Undo: Rename tab\s+Ctrl Z$/)
        if (process.env.SHOTS) await capture(page, `undo-hover-${installed ? 'installed' : 'browser'}-${width}`)
        if (installed) {
          await page.evaluate(() => {
            Object.assign(navigator.windowControlsOverlay, { left: 110, height: 48 })
            navigator.windowControlsOverlay.dispatchEvent(new Event('geometrychange'))
          })
          await page.waitForFunction(() => document.querySelector('.desktop-panel-toggle').getBoundingClientRect().left === 118)
          assert.equal((await lead.boundingBox()).height, 48)
          await toggle.click()
          const sidebar = page.locator('#desktop-sessions')
          await visible(sidebar)
          assert.equal((await sidebar.boundingBox()).width, Math.max(panelWidth, 242))
          const settings = page.getByRole('button', { name: 'Settings', exact: true })
          await settings.click()
          await visible(page.getByRole('dialog', { name: 'Settings', exact: true }))
        }
        assert.deepEqual(errors, [])
      } finally {
        await context.close()
      }
    }
  }
})

test('the Classic top row keeps its fill and border on Home and Files', async t => {
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  const width = 1280
  for (const overlay of [undefined, { left: 96, right: 118, height: 42 }]) {
    const context = await browser.newContext({ viewport: { width, height: 720 }, reducedMotion: 'reduce', serviceWorkers: 'block' })
    try {
      const { page, errors } = await fixture(context, server, { overlay, preferences: { theme: overlay ? 'dark' : 'light' } })
      const rail = page.getByRole('navigation', { name: 'Tether', exact: true })
      for (const name of ['Home', 'Files']) {
        const label = `${name}, ${overlay ? 'installed window' : 'browser tab'}`
        await rail.getByRole('button', { name: new RegExp(`^${name}(?:,|$)`) }).click()
        await visible(page.getByRole('region', { name, exact: true }))
        const [lead, end] = await page.locator('.desktop-top-lead, .desktop-top-tabs').evaluateAll(parts => parts.map(part => {
          const { x, right, y, height } = part.getBoundingClientRect()
          const { backgroundColor, borderBottomWidth, borderBottomColor } = getComputedStyle(part)
          return { x, right, y, height, backgroundColor, borderBottomWidth, borderBottomColor }
        }))
        assert.deepEqual([lead.x, lead.right, lead.y, lead.height], [0, end.x, end.y, overlay?.height ?? 36], label)
        assert.equal(end.right, width, label)
        assert.equal(end.height, lead.height, label)
        assert.notEqual(lead.backgroundColor, 'rgba(0, 0, 0, 0)', label)
        assert.notEqual(lead.borderBottomColor, 'rgba(0, 0, 0, 0)', label)
        assert.equal(lead.borderBottomWidth, '1px', label)
        assert.equal(end.backgroundColor, lead.backgroundColor, label)
        assert.equal(end.borderBottomWidth, lead.borderBottomWidth, label)
        assert.equal(end.borderBottomColor, lead.borderBottomColor, label)
      }
      assert.deepEqual(errors, [])
    } finally {
      await context.close()
    }
  }
})

test('the 60 px desktop rail labels its destinations and opens More beside the rail', async t => {
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  if (process.env.SHOTS) await mkdir(SHOTS, { recursive: true })
  for (const overlay of [undefined, { left: 96, right: 118, height: 42 }]) {
    const context = await browser.newContext({ viewport: { width: 1280, height: 768 }, reducedMotion: 'reduce', serviceWorkers: 'block' })
    try {
      const { page, errors } = await fixture(context, server, { overlay, replies: { usage: { codex: limits(84) } } })
      const rail = page.locator('.app-rail')
      const more = rail.getByRole('button', { name: 'More', exact: true })
      const menu = page.getByRole('dialog', { name: 'More', exact: true })
      await visible(rail.locator('.desktop-rail-usage[data-tone]'))
      assert.equal((await rail.boundingBox()).width, 60)
      assert.equal(await rail.evaluate(el => getComputedStyle(el).getPropertyValue('--rail-width')), '60px')
      assert.equal(await rail.getByRole('button', { name: 'Chats', exact: true }).getAttribute('aria-current'), 'page')
      for (const theme of ['light', 'dark']) {
        await page.evaluate(value => { document.documentElement.dataset.theme = value }, theme)
        await assertRailItems(rail, 1)
        assert.ok(await rail.locator('.desktop-rail-scroll').evaluate(el => el.scrollHeight === el.clientHeight))
        await more.press('Enter')
        await visible(menu)
        const geometry = await menu.evaluate(dialog => ({
          modal: dialog.matches(':modal'),
          outsideRail: !dialog.closest('.app-rail'),
          gap: dialog.getBoundingClientRect().left - document.querySelector('.app-rail').getBoundingClientRect().right,
          rows: [...dialog.querySelectorAll('.action-list > button')].map(button => {
            const { left, top, width, height } = button.getBoundingClientRect()
            return button.contains(document.elementFromPoint(left + width / 2, top + height / 2))
          }),
        }))
        assert.ok(geometry.modal && geometry.outsideRail && geometry.gap >= 7)
        assert.deepEqual(geometry.rows, [true, true])
        await visible(menu.getByRole('button', { name: 'Share', exact: true }))
        await visible(menu.getByRole('button', { name: 'Friday Live mode', exact: true }))
        if (process.env.SHOTS) await capture(page, `more-${overlay ? 'installed' : 'browser'}-${theme}`)
        await close(page, menu)
        assert.ok(await more.evaluate(button => button === document.activeElement))
      }
      await more.click()
      await menu.getByRole('button', { name: 'Share', exact: true }).click()
      await visible(page.getByRole('region', { name: 'Share', exact: true }))
      assert.equal(await more.getAttribute('aria-current'), 'page')
      await page.keyboard.press('Control+1')
      await visible(page.locator('.workspace .chat-header').first())
      await page.keyboard.press(overlay ? 'Meta+4' : 'Control+4')
      await visible(page.getByRole('region', { name: 'Share', exact: true }))
      await more.click()
      await page.evaluate(() => {
        navigator.mediaDevices.getUserMedia = async () => { throw new Error('No microphone in the fixture') }
      })
      await menu.getByRole('button', { name: 'Friday Live mode', exact: true }).click()
      const liveEnd = page.getByRole('button', { name: 'End Live mode', exact: true })
      await liveEnd.click()
      await hidden(liveEnd)
      assert.deepEqual(errors, [])
    } finally {
      await context.close()
    }
  }
})

test('desktop rail owns workspace, tools, status and shortcuts', async t => {
  await mkdir(SHOTS, { recursive: true })
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: 1366, height: 768 }, reducedMotion: 'reduce', serviceWorkers: 'block' })
  t.after(() => context.close())
  const { page, errors, actions, requests } = await fixture(context, server, { replies: { usage: { codex: limits(84) } } })
  const rail = page.locator('.app-shell.compact-chrome.with-rail > .app-rail')
  const button = name => rail.getByRole('button', { name, exact: typeof name === 'string' })
  const lead = page.locator('.desktop-top-lead')
  const topButton = name => lead.getByRole('button', { name, exact: typeof name === 'string' })
  const workspace = page.locator('.workspace')
  const sidebar = page.locator('aside#desktop-sessions')
  const slots = workspace.locator('.slots > .slot')
  const showSlots = count => page.waitForFunction(count => document.querySelectorAll('.workspace .slots > .slot:not([hidden])').length === count, count)
  await visible(rail)
  await visible(slots.first().locator('.chat-pager > .chat-page').getByText('The build passed.', { exact: true }))
  await visible(sidebar.locator('.sidebar-compact .session-main').first())
  assert.ok(await page.evaluate(() => matchMedia('(hover: hover) and (pointer: fine)').matches))
  assert.equal(await page.locator('.workspace-bar, .status-bar, .tablet-rail, .phone-tabbar').count(), 0)
  assert.equal((await rail.boundingBox()).width, 60)
  const itemSizes = await rail.locator('button.app-rail-button').evaluateAll(items => items.map(item => {
    const { width, height } = item.getBoundingClientRect()
    return [width, height]
  }))
  assert.ok(itemSizes.every(([width, height]) => width === 54 && height >= 24))
  const sidebarToggle = topButton(/^Sessions panel/)
  const usage = button(/^Codex plan usage: Weekly limit 84% used, 16% left/)
  await visible(usage)
  await sidebarToggle.click()
  await hidden(sidebar)
  await visible(topButton(/^Sessions panel, \d+ in Catch up$/))
  await visible(usage)
  assert.equal(requests.filter(endpoint => endpoint === 'usage').length, 1, 'the desktop rail owns the usage poll')
  await page.keyboard.press('Control+b')
  await visible(sidebar)
  assert.equal(await sidebarToggle.getAttribute('aria-expanded'), 'true')

  const inbox = button(/^Needs you/)
  await visible(page.locator('aside.inbox'))
  await inbox.click()
  await hidden(page.locator('aside.inbox'))
  await page.keyboard.press('Control+i')
  await visible(page.locator('aside.inbox'))
  assert.equal(await inbox.getAttribute('aria-pressed'), 'true')
  await capture(page, 'rail-1366-needs-open')
  const panels = button(/^Panels/)
  const panelsMenu = page.getByRole('dialog', { name: 'Panels', exact: true })
  await panels.click()
  const plan = panelsMenu.getByRole('button', { name: 'Plan', exact: true })
  await plan.click()
  await visible(plan.and(page.locator('[aria-pressed=true]')))
  await plan.click()
  await visible(plan.and(page.locator('[aria-pressed=false]')))
  const sideChat = panelsMenu.getByRole('button', { name: /^Side chat/ })
  await sideChat.click()
  await hidden(panelsMenu)
  await visible(workspace.locator('.panel-column [data-pane="%6"] .chat-pager'))
  assert.ok(actions.some(item => item.endpoint === 'fork' && item.session === '%1'))
  await panels.click()
  await visible(sideChat.and(page.locator('[aria-pressed=true]')))
  await sideChat.click()
  await visible(sideChat.and(page.locator('[aria-pressed=false]')))
  await close(page, panelsMenu)
  const layout = button(/^Layout:/)
  const layoutMenu = page.getByRole('dialog', { name: 'Layout', exact: true })
  const layoutChoice = name => layoutMenu.getByRole('button', { name, exact: typeof name === 'string' })
  await layout.press('Enter')
  await visible(layoutMenu)
  assert.deepEqual(await layoutMenu.locator('.layout-switch button').evaluateAll(items => items.map(item => item.getAttribute('aria-pressed'))),
    ['true', 'false', 'false', 'false', 'false'])
  await visible(layoutChoice('Show all panes of Project'))
  for (const name of ['New tab', 'New tab below']) await visible(layoutChoice(name))
  await page.waitForFunction(() => document.querySelector('dialog[aria-label=Layout]').getBoundingClientRect().left >= document.querySelector('.app-rail').getBoundingClientRect().right)
  await capture(page, 'layout-menu-1366')
  await layoutChoice(/^Show 2 side by side/).press('Enter')
  await hidden(layoutMenu)
  await showSlots(2)
  await visible(layout.and(page.locator(':focus')))
  await layout.click()
  await layoutChoice('Show 2, one above the other').click()
  await visible(workspace.locator('.slot-divider.horizontal'))
  await layout.click()
  await layoutChoice('Show 3 side by side').click()
  await showSlots(3)
  await layout.click()
  await layoutChoice('Show all panes of Project').click()
  await showSlots(4)
  await capture(page, 'four-slots-1366')
  await page.keyboard.press('Alt+4')
  await visible(slots.nth(3).and(page.locator('.focused')))
  await page.keyboard.press('Alt+z')
  await showSlots(1)
  await page.keyboard.press('Alt+z')
  await showSlots(4)
  for (const index of [0,1,2,3]) {
    await page.keyboard.press('Alt+' + (index + 1))
    await visible(slots.nth(index).and(page.locator('.focused')))
  }
  await page.keyboard.press('Alt+x')
  await showSlots(3)
  await layout.click()
  await layoutChoice('Show 1 pane').click()
  await showSlots(1)
  await page.keyboard.press('Control+Backslash')
  await showSlots(2)
  await page.keyboard.press('Control+Shift+Backslash')
  await showSlots(4)
  await layout.click()
  await layoutChoice('Show 1 pane').click()
  await showSlots(1)

  await panels.click()
  await visible(panelsMenu)
  await visible(panelsMenu.getByRole('button', { name: /^Side chat/ }))
  await capture(page, 'panels-menu-1366')
  for (const name of [/^Terminal/, 'Changes', 'Browser', 'Files', 'Background tasks']) {
    const choice = panelsMenu.getByRole('button', { name, exact: typeof name === 'string' })
    await choice.click()
    await visible(choice.and(page.locator('[aria-pressed=true]')))
    await visible(choice.locator('.panel-menu-check'))
    await visible(workspace.locator('.panel-column'))
    await choice.click()
    await visible(choice.and(page.locator('[aria-pressed=false]')))
  }
  await close(page, panelsMenu)
  await visible(panels.and(page.locator(':focus')))
  await page.keyboard.press('Control+Period')
  await visible(workspace.getByRole('region', { name: 'Terminal', exact: true }))
  await visible(button('Panels, 1 open'))
  await capture(page, 'terminal-panel-1366')
  await page.keyboard.press('Control+Period')
  await hidden(workspace.locator('.panel-column'))

  await visible(button(/^Running now:/))
  await button(/^Running now:/).click()
  const running = page.getByRole('dialog', { name: 'Running now' })
  await visible(running.getByText('Check the revised production runbook'))
  await close(page, running)
  await visible(usage)
  assert.equal(await usage.getAttribute('title'), await usage.getAttribute('aria-label'))
  await usage.click()
  const usageDialog = page.getByRole('dialog', { name: 'Plan usage' })
  await visible(usageDialog)
  await close(page, usageDialog)
  const destinations = [[/^Backlog/, 'dialog.backlog-sheet'], [/^Reminders/, 'dialog.reminders-sheet'],
    [/^Work board/, 'dialog.work-sheet'], ['Settings', 'dialog.preferences']]
  for (const [item, selector] of destinations) {
    await button(item).click()
    const dialog = page.locator(selector)
    await visible(dialog)
    await close(page, dialog)
  }
  await page.keyboard.press('Control+k')
  const commands = page.locator('dialog.command-menu')
  await visible(commands)
  await close(page, commands)

  await page.keyboard.press('Alt+h')
  await visible(page.locator('.app-shell.screen-home'))
  for (const [shortcut, screen] of [[null, 'home'], ['Control+2', 'files'], ['Control+4', 'share']]) {
    if (shortcut) await page.keyboard.press(shortcut)
    await visible(page.locator('.app-shell.screen-' + screen))
    assert.equal(await inbox.getAttribute('aria-pressed'), 'true', 'Keep the saved Needs you state')
    for (const key of [layout, panels, inbox]) {
      assert.equal(await key.getAttribute('aria-disabled'), 'true')
      const style = await key.evaluate(element => {
        const { backgroundColor, boxShadow } = getComputedStyle(element)
        return [backgroundColor, boxShadow]
      })
      assert.deepEqual(style, ['rgba(0, 0, 0, 0)', 'none'], screen + ': disabled Workspace controls have no selected fill')
    }
  }
  await page.keyboard.press('Control+3')
  await visible(workspace.getByRole('button', { name: 'Back to chat' }))
  await page.keyboard.press('Control+1')
  await visible(workspace.getByRole('button', { name: 'Open terminal' }))
  await button('Files').click()
  await visible(page.locator('.app-shell.screen-files'))
  await topButton('Back').click()
  await visible(workspace)
  await topButton('Forward').click()
  await visible(page.locator('.app-shell.screen-files'))
  await page.keyboard.press('Alt+ArrowLeft')
  await visible(workspace)
  await page.keyboard.press('Alt+ArrowRight')
  await visible(page.locator('.app-shell.screen-files'))
  await page.keyboard.press('Control+1')

  await page.setViewportSize({ width: 1280, height: 768 })
  const scroll = rail.locator('.desktop-rail-scroll')
  await page.waitForFunction(() => {
    const scroller = document.querySelector('.desktop-rail-scroll')
    return innerHeight === 768 && scroller.scrollHeight === scroller.clientHeight
  })
  await capture(page, 'rail-1280x720')
  const bottom = rail.locator('.desktop-rail-bottom')
  await page.setViewportSize({ width: 1280, height: 600 })
  await page.waitForFunction(() => {
    const scroller = document.querySelector('.desktop-rail-scroll')
    return innerHeight === 600 && scroller.scrollHeight > scroller.clientHeight
  })
  const fixed = await Promise.all([lead.boundingBox(), bottom.boundingBox()])
  await button(/^Work board/).focus()
  await page.waitForFunction(() => document.querySelector('.desktop-rail-scroll').scrollTop > 0)
  assert.deepEqual(await Promise.all([lead.boundingBox(), bottom.boundingBox()]), fixed)
  assert.equal(await scroll.evaluate(el => getComputedStyle(el).scrollbarWidth), 'none')
  await capture(page, 'rail-1280x600-scrolled')
  await page.setViewportSize({ width: 1366, height: 768 })
  await page.evaluate(() => { document.documentElement.dataset.theme = 'dark' })
  await capture(page, 'rail-1366-dark')
  await page.evaluate(() => { document.documentElement.dataset.theme = 'light' })

  await visible(topButton('Undo: Rename tab'))
  await page.keyboard.press('Control+z')
  await visible(topButton('Redo: Rename tab'))
  await page.keyboard.press('Control+Shift+z')
  await visible(topButton('Undo: Rename tab'))
  assert.equal(actions.filter(item => item.endpoint === 'undo').length, 2)
  const paneBeforeOldest = await slots.first().locator('.chat-panel').getAttribute('data-pane')
  await button(/^Waiting, open the oldest waiting tab/).click()
  await visible(workspace.locator('.chat-panel[data-pane="%5"]'))
  await topButton('Back').click()
  await visible(workspace.locator(`.chat-panel[data-pane="${paneBeforeOldest}"]`))
  for (const [name, direction] of [['New tab','right'], ['New tab below','down']]) {
    await layout.click()
    await layoutChoice(name).click()
    await hidden(layoutMenu)
    await showSlots(2)
    assert.equal(actions.filter(item => item.endpoint === 'split').at(-1)?.direction, direction)
    await layout.click()
    await layoutChoice('Show 1 pane').click()
    await showSlots(1)
  }

  assert.deepEqual(errors, [])
  await page.unrouteAll({ behavior: 'wait' })
  await page.close()
})

test('connection alert stays on the desktop rail with Sessions closed', async t => {
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: 1280, height: 720 }, serviceWorkers: 'block' })
  t.after(() => context.close())
  let release
  const connection = new Promise(resolve => { release = resolve })
  t.after(() => release())
  const { page, errors } = await fixture(context, server, { connection, preferences: { layout: { desktop: { sidebar: false } } } })
  const alert = page.locator('.app-rail .desktop-rail-connection')
  try {
    await visible(alert.and(page.getByRole('status', { name: 'Connecting…' })))
    await hidden(page.locator('aside#desktop-sessions'))
  } finally { release() }
  await visible(alert.and(page.getByRole('status', { name: 'Reconnecting…' })))
  assert.equal(await alert.getAttribute('title'), 'Fixture connection unavailable')
  await capture(page, 'rail-reconnecting-1280')
  assert.deepEqual(errors, [])
  await page.unrouteAll({ behavior: 'wait' })
  await page.close()
})

test('each desktop slot can open the Browser from its toolbar or menu', async t => {
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  const panelNames = [/^Terminal panel \(/, /^Changes$/, /^Browser$/, /^Files$/]
  if (process.env.SHOTS) await mkdir(SHOTS, { recursive: true })
  for (const [width, count, inline, sidebars] of [
    [1024, 1, true, true], [1280, 2, false, true], [1440, 2, true, false], [1440, 4, false, true],
  ]) {
    const context = await browser.newContext({ viewport: { width, height: 720 }, reducedMotion: 'reduce', serviceWorkers: 'block' })
    try {
      const overlay = width === 1280 ? { left: 96, right: 118, height: 42 } : undefined
      const { page, errors } = await fixture(context, server, { overlay, preferences: {
        layout: { desktop: { count, sidebar: sidebars, inbox: sidebars, panes: BASE.slice(0, count).map(pane => pane.id) } },
      } })
      const slots = page.locator('.workspace .slots > .slot')
      await visible(slots.nth(count - 1).locator('.chat-header'))
      assert.equal(await slots.count(), count)
      const dock = page.locator('.panel-column').getByRole('region', { name: 'Browser', exact: true })
      for (let index = 0; index < count; index++) {
        const slot = slots.nth(index)
        const header = slot.locator('.chat-header')
        const toolbar = header.getByRole('group', { name: 'Panel shortcuts' })
        const more = header.locator('.keys-container > button')
        const menu = header.locator('.keys-menu')
        assert.equal(await toolbar.isVisible(), inline, `${width}px, slot ${index + 1}`)
        if (!inline) await more.click()
        const controls = inline ? toolbar : menu
        for (const name of panelNames) {
          const button = controls.getByRole('button', { name })
          await visible(button)
          assert.match(await button.getAttribute('title'), name)
          assert.equal(await button.getAttribute('aria-pressed'), 'false')
          if (inline) {
            const { width, height } = await button.boundingBox()
            assert.deepEqual([width, height], [28, 28])
            assert.ok(await button.evaluate(el => {
              const { x, y, width, height } = el.getBoundingClientRect()
              return el.contains(document.elementFromPoint(x + width / 2, y + height / 2))
            }))
          }
        }
        if (!index && process.env.SHOTS) await capture(page, `slot-panels-${count === 4 ? 'grid-' : ''}${width}x720`)
        await controls.getByRole('button', { name: 'Browser', exact: true }).press('Enter')
        await visible(dock)
        if (!index && width === 1280 && process.env.SHOTS) await capture(page, 'slot-browser-open-1280x720')
        if (count > 1) assert.equal(await slot.evaluate(el => el.classList.contains('focused')), true)
        if (!await toolbar.isVisible()) await more.click()
        const activeControl = (await toolbar.isVisible() ? toolbar : menu).getByRole('button', { name: 'Browser', exact: true })
        assert.equal(await activeControl.getAttribute('aria-pressed'), 'true')
        await activeControl.click()
        await hidden(dock)
        assert.ok(await page.locator('.app-rail').getByRole('button', { name: /^Panels/ }).isVisible())
      }
      assert.deepEqual(errors, [])
    } finally {
      await context.close()
    }
  }
})

test('rail usage lists only reported models and gives their lowest allowance, color and age', async t => {
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  const report = (percent, reported = now - 180) => ({ ...limits(percent), reported_at: reported })
  const claude = report(69)
  claude.windows.unshift({ label: '5h', percent: 20, resets_at: now + 1800 })
  claude.windows[1].resets_at = now + 2 * 86400
  const cases = [
    [{ claude: { windows: [], reported_at: now }, codex: null }, []],
    [{ claude, codex: null }, [['Claude', 69, '--done', /Checked 3 min ago/]]],
    [{ claude: report(75), codex: report(92) }, [['Claude', 75, '--attention'], ['Codex', 92, '--error']]],
    [{ claude: report(75, new Date((now - 7 * 3600) * 1000).toISOString()), codex: report(92, null) },
      [['Claude', 75, '--muted', /Checked 7 hr ago/], ['Codex', 92, '--muted', /Check time unknown/]]],
  ]
  for (const [usage, expected] of cases) {
    const context = await browser.newContext({ viewport: { width: 1366, height: 768 }, serviceWorkers: 'block' })
    try {
      const { page, errors } = await fixture(context, server, { replies: { usage } })
      const rail = page.locator('.app-rail')
      const meters = rail.locator('.desktop-rail-usage[data-tone]')
      const sheet = page.getByRole('dialog', { name: 'Plan usage', exact: true })
      if (!expected.length) {
        const fallback = rail.getByRole('button', { name: 'Plan usage', exact: true })
        await fallback.click()
        await visible(sheet.getByText('Claude reports no plan limits for this account.', { exact: true }))
      }
      for (const [name, used, color, updated] of expected) {
        const meter = rail.getByRole('button', { name: new RegExp(`^${name} plan usage: .* ${used}% used`) })
        await visible(meter)
        assert.equal(await meter.locator('strong').textContent(), `${used}%`)
        assert.deepEqual(await meter.locator('small').allTextContents(), expected.length > 1 ? [name] : [])
        const label = await meter.getAttribute('aria-label')
        assert.equal(await meter.getAttribute('title'), label)
        if (updated) assert.match(label, updated)
        if (usage === cases[1][0]) assert.match(label, /5h limit 20% used, 80% left, resets \d\d:\d\d\. Weekly limit 69% used, 31% left, resets /)
        const meterBar = await meter.locator('.meter-bar').evaluate((bar, color) => {
          const fill = bar.firstElementChild
          const reference = document.createElement('span')
          reference.style.backgroundColor = `var(${color})`
          bar.append(reference)
          const colorsMatch = getComputedStyle(fill).backgroundColor === getComputedStyle(reference).backgroundColor
          reference.remove()
          return [Math.round(fill.getBoundingClientRect().width / bar.getBoundingClientRect().width * 100), colorsMatch]
        }, color)
        assert.deepEqual(meterBar, [used, true])
        await meter.click()
        await visible(sheet.getByText(`${used}% used · ${100 - used}% left`, { exact: true }))
        await close(page, sheet)
      }
      assert.equal(await meters.count(), expected.length)
      assert.deepEqual(errors, [])
    } finally {
      await context.close()
    }
  }
})

test('rail usage geometry keeps Work board reachable at both laptop sizes and under window controls', async t => {
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  const overlay = { left: 96, right: 180, height: 38 }
  const counts = []
  for (const [width, height, titlebar] of [[1366, 768], [1280, 720], [1366, 768, overlay], [1280, 720, overlay]]) {
    const context = await browser.newContext({ viewport: { width, height }, reducedMotion: 'reduce', serviceWorkers: 'block' })
    try {
      const { page, errors } = await fixture(context, server, { overlay: titlebar })
      const rail = page.locator('.app-rail')
      const usage = rail.locator('.desktop-rail-usage[data-tone]')
      await visible(usage.filter({ hasText: 'Claude' }))
      await visible(usage.filter({ hasText: 'Codex' }))
      assert.deepEqual(await usage.locator('small').allTextContents(), ['Claude', 'Codex'])
      if (width === 1280) await page.evaluate(() => { document.documentElement.dataset.theme = 'dark' })
      await assertRailItems(rail, 2)
      counts.push(await usage.count())
      const geometry = await rail.evaluate(el => {
        const rect = selector => el.querySelector(selector).getBoundingClientRect()
        const rail = el.getBoundingClientRect()
        const scroll = el.querySelector('.desktop-rail-scroll')
        const area = scroll.getBoundingClientRect(), bottom = rect('.desktop-rail-bottom')
        const controls = [...el.querySelectorAll('.desktop-rail-bottom > *')].map(item => item.getBoundingClientRect())
        return {
          railHeight: rail.height, scrollHeight: area.height, scrollRoom: bottom.top - area.top,
          hiddenScroll: scroll.scrollHeight - scroll.clientHeight, bottomHeight: bottom.height,
          railOverflow: el.scrollHeight - el.clientHeight,
          overlap: area.bottom > bottom.top ||
            controls.some((box, index) => index > 0 && controls[index - 1].bottom > box.top),
          sideInset: Math.min(...controls.flatMap(box => [box.left - rail.left, rail.right - box.right])),
          verticalInset: Math.min(...controls.flatMap(box => [box.top - rail.top, rail.bottom - box.bottom])),
        }
      })
      const label = width + '×' + height + (titlebar ? ' installed overlay' : ' browser')
      t.diagnostic(label + ' ' + JSON.stringify(geometry))
      assert.equal(geometry.overlap, false, label)
      assert.equal(geometry.railOverflow, 0, label)
      assert.ok(geometry.sideInset >= 2 && geometry.verticalInset >= 4, label)
      if (width === 1280 && process.env.SHOTS) await capture(page, `usage-two-${titlebar ? 'installed' : 'browser'}-1280x720-dark`)
      const bottom = rail.locator('.desktop-rail-bottom')
      const bottomBeforeScroll = await bottom.boundingBox()
      const board = rail.getByRole('button', { name: /^Work board/ })
      await board.click()
      await visible(page.locator('dialog.work-sheet'))
      assert.deepEqual(await bottom.boundingBox(), bottomBeforeScroll, label)
      await close(page, page.locator('dialog.work-sheet'))
      assert.deepEqual(errors, [])
    } finally {
      await context.close()
    }
  }
  assert.deepEqual(counts, [2, 2, 2, 2])
})

test('compact chat keeps its controls and composer inside the slot', async t => {
  await mkdir(SHOTS, { recursive: true })
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: 1366, height: 768 }, reducedMotion: 'reduce', serviceWorkers: 'block' })
  t.after(() => context.close())
  const { page, errors } = await fixture(context, server, { reviewers: true,
    preferences: { voiceOff: false, voiceSound: false, sidePins: [{ pane: '%3' }], layout: { desktop: { count: 1, inbox: false } } } })
  const slots = page.locator('.workspace .slots > .slot')
  const first = slots.first()
  const bar = first.locator('.chat-header')
  const composer = first.locator('.chat-page > .composer-area')
  const form = composer.locator('.composer')
  const field = form.locator('textarea')
  const detail = bar.getByRole('button', { name: /^Session details:/ })
  const more = bar.locator('.keys-container > button')
  const menu = bar.locator('.keys-menu')

  await visible(field.and(page.locator(':enabled')))
  assert.equal(await page.locator('.workspace-tabs .stack-pill[data-group-drop="release"][aria-expanded="true"] .group-name').textContent(), 'Release checks')
  assert.equal(await first.locator('.group-row').count(), 0)
  await visible(bar.locator('.agent-status-chip'))
  await visible(bar.locator('.pins-status-chip'))
  assert.equal(await page.locator('.agent-bubble').count(), 0)
  await bar.locator('.agent-status-chip').click()
  await close(page, page.getByRole('dialog', { name: 'Agents', exact: true }))
  await bar.locator('.pins-status-chip').click()
  await close(page, page.getByRole('dialog', { name: 'Pinned chats', exact: true }))
  await bar.locator('.review-toggle').click()
  await close(page, page.getByRole('dialog', { name: 'Review links', exact: true }))
  await detail.press('Enter')
  await close(page, page.getByRole('dialog', { name: /^Session details:/ }))
  assert.equal((await detail.boundingBox()).height, 28)
  assert.equal(await detail.evaluate(element => getComputedStyle(element).fontSize), '12px')
  assert.deepEqual(await form.locator('.attach, .mic, .send-button').evaluateAll(items =>
    items.map(el => [el.offsetWidth, el.offsetHeight])), [[32, 32], [32, 32], [36, 36]])
  const composerSize = async (area, box) => {
    assert.deepEqual([(await composer.boundingBox()).height, (await form.boundingBox()).height], [area, box])
  }
  await composerSize(60, 50)
  await form.locator('.attach').click()
  const attachMenu = page.getByRole('menu', { name: 'Add to message' })
  await visible(attachMenu)
  assert.ok((await form.boundingBox()).height > 50)
  await attachMenu.getByRole('menuitem', { name: 'Files', exact: true }).press('Escape')
  await hidden(attachMenu)
  await composerSize(60, 50)
  // The one row shows + left of the text field, so + also comes first in Tab order (WCAG 2.4.3).
  // Opening the menu moves + into the open box and back; keyboard focus stays on it.
  const isFocused = locator => locator.evaluate(element => element === document.activeElement)
  assert.ok(await form.evaluate(element => !!(element.querySelector('.attach').compareDocumentPosition(element.querySelector('textarea')) & Node.DOCUMENT_POSITION_FOLLOWING)))
  await form.locator('.attach').focus()
  await page.keyboard.press('Enter')
  await visible(attachMenu)
  await page.keyboard.press('Escape')
  await hidden(attachMenu)
  await composerSize(60, 50)
  assert.ok(await isFocused(form.locator('.attach')))
  await page.keyboard.press('Tab')
  assert.ok(await isFocused(field))
  await field.blur()
  await composerSize(60, 50)
  await form.locator('input[type=file]').first().setInputFiles({
    name: 'plan.txt', mimeType: 'text/plain', buffer: Buffer.from('Fixture plan'),
  })
  const remove = form.getByRole('button', { name: 'Remove plan.txt' })
  await visible(remove)
  assert.ok((await form.boundingBox()).height > 50)
  await remove.click()
  await hidden(remove)
  await field.fill('First line')
  await field.press('Shift+Enter')
  await field.press('A')
  assert.equal(await field.inputValue(), 'First line\nA')
  assert.ok((await form.boundingBox()).height > 50)
  await field.fill('!pwd')
  await visible(form.getByRole('button', { name: 'Run command' }))
  await field.press('Escape')
  assert.equal(await field.inputValue(), 'pwd')
  await field.fill('')
  await field.blur()
  await composerSize(60, 50)
  await page.evaluate(() => {
    window.SpeechRecognition = class {
      start() {
        const result = [{ transcript: 'Fixture dictation' }]
        result.isFinal = true
        queueMicrotask(() => this.onresult?.({ results: [result] }))
      }
      stop() { queueMicrotask(() => this.onend?.()) }
      abort() {}
    }
    navigator.mediaDevices.getUserMedia = async () => { throw new Error('Fixture has no microphone') }
  })
  const mic = form.getByRole('button', { name: 'Start voice input', exact: true })
  await mic.click()
  const stop = form.getByRole('button', { name: 'Stop recording', exact: true })
  await visible(stop)
  assert.ok((await form.boundingBox()).height > 50)
  await stop.click()
  await visible(mic)
  assert.equal(await field.inputValue(), 'Fixture dictation')
  await field.fill('')
  await field.blur()
  await composerSize(60, 50)

  const rail = page.locator('.app-rail')
  const inbox = rail.getByRole('button', { name: /^Needs you/ })
  await inbox.click()
  await visible(page.locator('aside.inbox'))
  const assertHeader = async width => {
    await page.waitForFunction(expected => {
      const panel = document.querySelector('.slots > .slot .chat-panel')
      const tabs = document.querySelector('.workspace-tabs .pane-tabs')
      const tab = tabs?.querySelector('[aria-selected=true]')?.getBoundingClientRect()
      const strip = tabs?.getBoundingClientRect()
      return tab && strip && Math.abs(panel.clientWidth - expected) <= 1 &&
        tab.left >= strip.left - 1 && tab.right <= strip.right + 1
    }, width)
    const info = await bar.evaluate(element => {
      const { left, right, height } = element.getBoundingClientRect()
      const tools = [...element.querySelectorAll('.chat-header-tools > button, .keys-container > button, .compact-status-chip')]
        .filter(el => el.getClientRects().length).map(el => {
          const box = el.getBoundingClientRect()
          return {left: box.left, right: box.right, width: box.width, height: box.height}
        })
      const row = document.querySelector('.desktop-top-tabs > .workspace-tabs')
      const tabs = row.getBoundingClientRect()
      const add = row.querySelector('.tab-add').getBoundingClientRect()
      return { left, right, height, tools, tabs: { left: tabs.left, right: tabs.right }, add: { left: add.left, right: add.right, width: add.width } }
    })
    assert.equal(info.height, 34, JSON.stringify(info))
    assert.ok(info.tools.every(tool => tool.width >= 24 && tool.height >= 24 && tool.left >= info.left && tool.right <= info.right + 1), JSON.stringify(info))
    assert.ok(info.tools.every((tool, index) => !index || tool.left >= info.tools[index - 1].right - 0.5), JSON.stringify(info))
    assert.ok(info.add.width >= 24 && info.add.left >= info.tabs.left && info.add.right <= info.tabs.right + 1, JSON.stringify(info))
  }
  await assertHeader(758)
  await inbox.click()
  await hidden(page.locator('aside.inbox'))
  await assertHeader(1058)
  const chat = first.locator('.chat-panel')
  await page.locator('.desktop-panel-toggle').click()
  await chat.evaluate(el => { el.style.flex = '0 0 150px' })
  await assertHeader(150)
  await bar.locator('.agent-status-chip').click()
  const agents = page.getByRole('dialog', { name: 'Agents', exact: true })
  await visible(agents)
  const agentBox = await agents.boundingBox()
  assert.ok(agentBox.x >= 0 && agentBox.x + agentBox.width <= 1366, JSON.stringify(agentBox))
  await close(page, agents)
  await chat.evaluate(el => el.style.removeProperty('flex'))
  await page.locator('.desktop-panel-toggle').click()
  await assertHeader(1058)
  await page.keyboard.press('Control+Period')
  const resize = page.getByRole('separator', { name: 'Resize the panel column' })
  await visible(resize)
  const handle = await resize.boundingBox(), area = await page.locator('.workspace-body').boundingBox()
  await page.mouse.move(handle.x + handle.width / 2, handle.y + handle.height / 2)
  await page.mouse.down()
  await page.mouse.move(area.x + 650, handle.y + handle.height / 2, { steps: 6 })
  await page.mouse.up()
  await composerSize(88, 76)
  await capture(page, 'wide-panel-composer-1366')
  await page.keyboard.press('Control+Period')
  await hidden(page.locator('.panel-column'))

  await rail.getByRole('button', { name: /^Layout:/ }).click()
  await page.getByRole('button', { name: /^Show 2 side by side/ }).click()
  await visible(slots.nth(1))
  assert.equal(await page.locator('.compact-status-chip').count(), 0)
  assert.equal(await page.locator('.app-shell > .agent-bubble').count(), 2)
  const grid = page.locator('.slots.multi')
  for (const width of [523, 421, 420, 373, 321, 320, 281, 280, 150]) {
    // Set the grid track the divider normally sets, including the 1 px border on each side.
    await grid.evaluate((el, width) => { el.style.gridTemplateColumns = (width + 2) + 'px minmax(0,1fr)' }, width)
    await assertHeader(width)
    assert.equal(await bar.locator('.side-pin-toggle').isVisible(), width > 420)
    assert.equal(await bar.locator('.search-toggle').isVisible(), width > 420)
    assert.equal(await bar.locator('.terminal-toggle').isVisible(), width > 420)
    await visible(bar.locator('.slot-badge'))
    assert.equal(await bar.locator('.slot-pick').isVisible(), width > 320)
    assert.equal(await bar.locator('.slot-zoom').isVisible(), width > 320)
    await visible(bar.getByRole('button', { name: /^Close this slot/ }))
    assert.equal(await detail.locator('.chat-details-icon').isVisible(), width <= 280)
    if (width >= 280) await composerSize(88, 76)
  }
  const controlsFit = await form.evaluate(element => {
    const outer = element.getBoundingClientRect()
    return [...element.querySelectorAll('.composer-controls button')].filter(button => button.getClientRects().length)
      .every(button => {
        const rect = button.getBoundingClientRect()
        return rect.width >= 24 && rect.height >= 24 && rect.left >= outer.left && rect.right <= outer.right
      })
  })
  assert.ok(controlsFit, 'All composer controls still fit when the minimum slot needs extra rows')
  await page.locator('.workspace-tabs > .tab-add').click()
  const newTask = page.locator('dialog.task-pop')
  await visible(newTask)
  await close(page, newTask)
  await more.click()
  await visible(menu.getByText('Alt+1', { exact: true }))
  await menu.getByRole('button', { name: 'Open terminal', exact: true }).click()
  await visible(bar.getByRole('button', { name: 'Back to chat' }))
  for (const width of [200, 160, 150]) {
    await grid.evaluate((el, width) => { el.style.gridTemplateColumns = (width + 2) + 'px minmax(0,1fr)' }, width)
    await assertHeader(width)
  }
  await bar.getByRole('button', { name: 'Back to chat' }).click()
  await visible(field)
  await more.click()
  await menu.getByRole('button', { name: /^Zoom this slot/ }).click()
  await hidden(slots.nth(1))
  assert.equal(await page.locator('.compact-status-chip').count(), 0)
  assert.equal(await page.locator('.app-shell > .agent-bubble').count(), 2)
  await bar.getByRole('button', { name: /^Close this slot/ }).click()
  await visible(slots.first().locator('.agent-status-chip'))
  assert.equal(await slots.count(), 1)
  assert.deepEqual(errors, [])
  await page.unrouteAll({ behavior: 'wait' })
})

test('a leading + in each of two slots opens only its own menu', async t => {
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: 1600, height: 768 }, reducedMotion: 'reduce', serviceWorkers: 'block' })
  t.after(() => context.close())
  const { page, errors } = await fixture(context, server, { preferences: {
    agentBubble: false, layout: { desktop: { count: 2, panes: ['%1', '%2'], sidebar: false, inbox: false } },
  } })
  const slots = page.locator('.slots.multi > .slot')
  const forms = [slots.nth(0).locator('form.composer'), slots.nth(1).locator('form.composer')]
  for (const form of forms) await visible(form.locator('textarea'))
  // Both one-row boxes put + first. A click on + moves it into the open box; the menu stays open and belongs to that slot.
  for (const form of forms) assert.ok(await form.evaluate(element => element.firstElementChild && !!(element.querySelector('.attach')
    .compareDocumentPosition(element.querySelector('textarea')) & Node.DOCUMENT_POSITION_FOLLOWING)))
  const menus = page.locator('.attach-menu')
  await forms[0].locator('.attach').click()
  await visible(menus.first())
  assert.equal(await slots.nth(0).locator('.attach-menu').count(), 1)
  await page.keyboard.press('Escape')
  await hidden(menus.first())
  await forms[1].locator('.attach').click()
  await visible(menus.first())
  assert.equal(await menus.count(), 1)
  assert.equal(await slots.nth(1).locator('.attach-menu').count(), 1)
  assert.deepEqual(errors, [])
})

test('slot, tab and stack drags keep their own actions', async t => {
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: 1600, height: 768 }, reducedMotion: 'reduce', serviceWorkers: 'block' })
  t.after(() => context.close())
  const { page, actions, errors } = await fixture(context, server, { preferences: {
    agentBubble: false, layout: { desktop: { count: 2, panes: ['%1', '%2'], sidebar: false, inbox: false } },
  } })
  const slots = page.locator('.slots.multi > .slot')
  const first = slots.first()
  const other = slots.nth(1).locator('.chat-pager > .chat-page .chat-scroll')
  const row = page.locator('.desktop-top-tabs > .workspace-tabs')
  const tabs = row.getByRole('tablist', { name: 'Tasks in Project' })
  const tab = id => tabs.locator('[role=tab][data-pane="' + id + '"]')
  const ids = () => slots.locator('.chat-panel').evaluateAll(els => els.map(el => el.dataset.pane))
  const centre = async locator => {
    const box = await locator.boundingBox()
    return { x: box.x + box.width / 2, y: box.y + box.height / 2 }
  }
  const move = async (locator, steps = 10) => {
    const { x, y } = await centre(locator)
    await page.mouse.move(x, y, { steps })
  }
  const drag = async (from, to, fraction = 0.5) => {
    await to.scrollIntoViewIfNeeded()
    await from.scrollIntoViewIfNeeded()
    await move(from, 1)
    await page.mouse.down()
    const target = await to.boundingBox()
    await page.mouse.move(target.x + target.width * fraction, target.y + target.height / 2, { steps: 10 })
    await page.mouse.up()
  }
  await visible(tab('%1'))
  await visible(other)
  // B1212: dragging a tab from the top strip into another window slot swaps them.
  await drag(tab('%1'), other)
  assert.deepEqual(await ids(), ['%2', '%1'])
  await drag(tab('%1'), first)
  assert.deepEqual(await ids(), ['%1', '%2'])
  await drag(first.locator('.chat-title'), other)
  assert.deepEqual(await ids(), ['%1', '%2'])
  await drag(row.locator('.stack-pill[data-group-drop="release"]'), other)
  assert.deepEqual(await ids(), ['%1', '%2'])

  const saveOrder = page.waitForRequest(request => request.method() === 'POST' &&
    request.url().endsWith('/prefs') && !!request.postDataJSON().changes?.paneOrder)
  // Pass the tab midpoint so this is a reorder even when pointer coordinates round up.
  await drag(tab('%2'), tab('%1'), 0.25)
  const order = (await saveOrder).postDataJSON().changes.paneOrder.$1
  assert.ok(order.indexOf('%2') < order.indexOf('%1'), JSON.stringify(order))

  const group = row.locator('.stack-pill[data-group-drop="build"]')
  await visible(group)
  const savedMove = page.waitForResponse('**/mobile/api/groups/move')
  await drag(tab('%3'), group)
  assert.equal((await savedMove).status(), 200)
  assert.deepEqual(actions.find(action => action.endpoint === 'groups/move'), { endpoint: 'groups/move', session: '$1', pane: '%3', group: 'build' })
  assert.deepEqual(await ids(), ['%1', '%2'])

  await first.locator('.slot-badge').dragTo(other)
  await visible(first.locator('.chat-panel[data-pane="%2"]'))
  assert.deepEqual(await ids(), ['%2', '%1'])
  await first.locator('.chat-header').dragTo(other, { sourcePosition: { x: 2, y: 2 } })
  await visible(first.locator('.chat-panel[data-pane="%1"]'))
  assert.deepEqual(await ids(), ['%1', '%2'])
  assert.deepEqual(errors, [])
  await page.unrouteAll({ behavior: 'wait' })
})

test('desktop Sessions grid, tree and row actions fit every panel width', async t => {
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: 1366, height: 768 }, deviceScaleFactor: 2,
    reducedMotion: 'reduce', serviceWorkers: 'block' })
  await mkdir(SHOTS, { recursive: true })
  const { page, errors } = await fixture(context, server, { preferences: { layout: { desktop: { inbox: false } } } })
  const panel = page.locator('#desktop-sessions .sidebar-compact')
  const grip = page.getByRole('separator', { name: 'Resize Sessions' })
  const selected = panel.locator('.task-row:has(> [data-select-pane="%1"])')
  const idle = panel.locator('.task-row:has(> [data-select-pane="%2"])')
  const actions = idle.locator('.task-row-actions')
  await visible(selected)
  await visible(grip)
  assert.equal(await panel.locator('.sidebar-top, .sidebar-backlog, .running-now, .usage-button, button[aria-label="Settings"]').count(), 0)
  for (const name of ['Factory view', 'Message all sessions', 'Undo history']) {
    await visible(panel.locator('.footer-row').getByRole('button', { name }))
  }
  await visible(panel.locator('.footer-row .reload-button'))
  await visible(panel.locator('.footer-row .host-switch'))

  const resize = async (width, movedTo = width) => {
    const before = await panel.evaluate(root => root.closest('aside').getBoundingClientRect().width)
    await visible(grip.and(page.locator(`[aria-valuenow="${before}"]`)))
    const handle = await grip.boundingBox()
    const x = handle.x + handle.width / 2, y = handle.y + handle.height / 2
    await page.mouse.move(x, y)
    await page.mouse.down()
    await page.mouse.move(x + movedTo - before, y, { steps: 4 })
    await page.mouse.up()
    await page.waitForFunction(width => document.querySelector('#desktop-sessions').getBoundingClientRect().width === width, width)
    await page.mouse.move(700, 430)
  }
  const read = () => panel.evaluate(root => {
    const rect = el => el.getBoundingClientRect()
    const bounds = rect(root.closest('aside'))
    const box = selector => rect(root.querySelector(selector))
    const x = selector => box(selector).left - bounds.left
    const toolRows = [['.sidebar-search', '.organize-button', '.sidebar-search-row > button:last-child'],
      ['.side-mode-switch', '.side-fold', '.side-active']]
    const controls = toolRows.flat().concat(['.sidebar-search button.search-key', '.footer-row > button'])
    return {
      width: bounds.width,
      bands: ['.sidebar-search-row', '.side-modes', '.footer-row'].map(selector => box(selector).height),
      grid: toolRows.map(row => row.map(x)),
      dotPositions: ['.session-main .state-slot', '.pane-stack-head .pane-child-name', '[data-select-pane="%1"] .task-dot'].map(x),
      targetWidths: controls.map(selector => box(selector).width),
      searchInput: box('.sidebar-search input').width,
      overflow: [...root.querySelectorAll('.sidebar-search-row, .side-modes, .side-mode-switch > button, .footer-row, .session-groups')]
        .filter(el => el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1 && !el.classList.contains('session-groups'))
        .map(el => el.className || el.textContent),
    }
  })

  const defaultSize = await read()
  assert.equal(defaultSize.width, 248)
  for (const [width, dragWidth] of [[248, 248], [220, 220], [180, 140], [360, 360]]) {
    if (width !== 248) await resize(width, dragWidth)
    const geometry = await read()
    t.diagnostic(JSON.stringify(geometry))
    assert.equal(geometry.width, width)
    assert.deepEqual(geometry.bands, [40, 28, 40])
    assert.deepEqual(geometry.grid[0], geometry.grid[1])
    assert.deepEqual(geometry.dotPositions, defaultSize.dotPositions)
    assert.ok(geometry.targetWidths.every(size => size >= 24), JSON.stringify(geometry))
    assert.ok(geometry.searchInput >= 52, JSON.stringify(geometry))
    assert.deepEqual(geometry.overflow, [])
    if (process.env.PANEL_SHOTS) for (const colorScheme of ['light', 'dark']) {
      await page.emulateMedia({ colorScheme })
      await capture(page, `sessions-${width}-${colorScheme}`)
    }
  }
  await grip.dblclick()
  await page.waitForFunction(() => document.querySelector('#desktop-sessions').getBoundingClientRect().width === 248)
  await page.mouse.move(700, 430)
  await hidden(actions)
  await visible(selected.locator('.task-row-actions'))
  assert.equal(await selected.locator('.row-close').evaluate(el => getComputedStyle(el).opacity), '1')
  await idle.locator('.task-row-main').hover()
  await visible(actions)
  await page.mouse.move(700, 430)
  await hidden(actions)
  await idle.locator('.task-row-main').press('Tab')
  await visible(actions.and(panel.locator(':focus-visible')))
  await panel.getByRole('searchbox', { name: 'Search sessions' }).press('Tab')
  await visible(panel.getByRole('button', { name: 'Command menu' }).and(panel.locator(':focus-visible')))
  assert.deepEqual(errors, [])
})

test('desktop Sessions mouse actions drag tabs, sessions and past chats, reorder, rename and multi-select', async t => {
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: 1366, height: 768 }, reducedMotion: 'reduce', serviceWorkers: 'block' })
  const history = { id: 'fixture-past', title: 'Previous release', agent: 'claude', dir: '/work', time: new Date(now * 1000).toISOString(), live: false, pane: null }
  const sessions = [...BASE, makePane(6, 'Write build notes', { group: 'build' }),
    makePane(7, 'Prepare the next rollout', { tmux_session: '$2', label: 'Rollout:0.7' })]
  const { page, errors, actions } = await fixture(context, server, { sessions, history, preferences: {
    groupBy: 'none', sort: 'manual', order: ['$1', '$2'],
    layout: { desktop: { count: 2, panes: ['%1', '%2'], inbox: false } },
  } })
  const panel = page.locator('#desktop-sessions .sidebar-compact')
  const row = id => panel.locator(`button[data-select-pane="${id}"]`)
  const session = id => panel.locator(`li[data-id="${id}"]`)
  const slot = index => page.locator(`.slot[data-slot="${index}"]`)
  const chat = (index, id) => slot(index).locator(`.chat-panel[data-pane="${id}"]`)
  const stack = name => panel.locator('.pane-stack', { has: page.getByRole('button', { name: new RegExp(`^Stack ${name},`) }) })

  await row('%3').dragTo(slot(1))
  await visible(chat(1, '%3'))
  await visible(chat(0, '%1'))
  await row('%3').dragTo(stack('Build').locator('.pane-stack-head'))
  await visible(stack('Build').locator('[data-select-pane="%3"]'))
  assert.deepEqual(actions.at(-1), { endpoint: 'groups/move', session: '$1', pane: '%3', group: 'build' })
  await row('%2').dragTo(stack('Build').locator('.pane-stack-head'))
  await visible(stack('Build').locator('[data-select-pane="%2"]'))
  assert.deepEqual(actions.at(-1), { endpoint: 'groups/move', session: '$1', pane: '%2', group: 'build' })

  await row('%3').click({ button: 'right' })
  const options = page.getByRole('dialog', { name: 'Confirm the rollout readiness checks' })
  await options.getByRole('button', { name: 'Rename tab', exact: true }).click()
  await options.getByRole('textbox', { name: 'Tab name' }).fill('Confirm the release')
  await options.getByRole('button', { name: 'Save', exact: true }).click()
  await hidden(options)
  await visible(stack('Build').getByRole('button', { name: /^Confirm the release,/ }))
  assert.deepEqual(actions.at(-1), { endpoint: 'pane-name', pane: '%3', name: 'Confirm the release', thread: 'fixture-3' })  // the rename binds to the tab's chat (52415f30)

  const bar = page.getByRole('toolbar', { name: 'Selected tabs' })
  await row('%1').click({ modifiers: ['ControlOrMeta'] })
  await visible(bar.getByText('2 tabs selected', { exact: true }))
  await row('%2').click({ modifiers: ['ControlOrMeta'] })
  await visible(bar.getByText('3 tabs selected', { exact: true }))
  await visible(chat(1, '%3'))
  await bar.getByRole('button', { name: 'Clear selection' }).click()
  await hidden(bar)

  await panel.getByRole('button', { name: 'Reorder', exact: true }).click()
  const handle = session('$2').locator('.grip')
  const source = await handle.boundingBox()
  const target = await session('$1').boundingBox()
  await page.mouse.move(source.x + source.width / 2, source.y + source.height / 2)
  await page.mouse.down()
  await page.mouse.move(source.x + source.width / 2, target.y + 2, { steps: 4 })
  await page.mouse.up()
  await panel.getByRole('button', { name: 'Done', exact: true }).click()
  assert.deepEqual(await panel.locator('.session-list > li[data-id]').evaluateAll(rows => rows.map(item => item.dataset.id)), ['$2', '$1'])

  await panel.getByRole('button', { name: 'Past chats', exact: true }).click()
  const past = panel.locator('.past-list .session-main').filter({ hasText: 'Previous release' })
  await visible(past)
  // Starting a history drag adds a drop row above Past chats. Drive the HTML drag events
  // with one transfer so Chromium's drag interception does not depend on the row staying put.
  const transfer = await page.evaluateHandle(() => new DataTransfer())
  try {
    const { x, y, width, height } = await slot(1).boundingBox()
    const drag = { dataTransfer: transfer, clientX: x + width / 2, clientY: y + height / 2 }
    await past.dispatchEvent('dragstart', drag)
    await slot(1).dispatchEvent('dragover', drag)
    await visible(slot(1).getByText('Show here', { exact: true }))
    await slot(1).dispatchEvent('drop', drag)
    await past.dispatchEvent('dragend', drag)
  } finally {
    await transfer.dispose()
  }
  await visible(chat(1, '%90'))
  assert.deepEqual(actions.at(-1), { endpoint: 'resume', id: 'fixture-past', agent: 'claude', after: '%3' })

  await session('$2').locator('.session-main').dragTo(slot(0))
  await visible(chat(0, '%5'))
  await visible(chat(1, '%7'))
  assert.deepEqual(errors, [])
})

test('desktop and tablet Sessions panels keep their rows for every Sessions variant', async t => {
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  for (const hasTouch of [false, true]) {
    const context = await browser.newContext({ viewport: { width: 1200, height: 768 }, hasTouch, reducedMotion: 'reduce', serviceWorkers: 'block' })
    const { page, errors } = await fixture(context, server)
    const panel = page.locator(hasTouch ? '#tablet-sessions .sidebar-compact' : '#desktop-sessions .sidebar-compact')
    await visible(panel.getByRole('button', { name: /^Stack Release checks,/ }))
    await panel.getByRole('button', { name: /^Show helpers of Review the release/ }).click()
    const styles = variant => panel.evaluate((root, variant) => {
      const shell = root.closest('.app-shell')
      if (variant) shell.dataset.vSessions = variant
      else delete shell.dataset.vSessions
      return ['.session-main', '.pane-stack-head', '.pane-stack-fold', '[data-select-pane="%1"]', '[data-select-pane="%4"]'].map(selector => {
        const el = root.querySelector(selector)
        const { minHeight, fontSize, gap } = getComputedStyle(el)
        return { height: el.getBoundingClientRect().height, minHeight, fontSize, gap, avatars: el.querySelectorAll('.session-avatar').length }
      })
    }, variant)
    const base = await styles('')
    assert.deepEqual(base.map(row => row.height), [30, 26, 24, 30, 26])
    for (const variant of ['list', 'compact', 'avatars']) assert.deepEqual(await styles(variant), base, variant)
    assert.deepEqual(errors, [])
    await context.close()
  }
})

test('floating chat cards and layouts with a panel above chat keep the tabs attached to the chat', async t => {
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  const custom = {
    id: 'waiting-above', name: 'Waiting above chat', panels: ['sessions', 'waiting', 'chat', 'agents'],
    grid: { columns: [{ main: 'sessions', width: 220 }, { top: 'waiting', main: 'chat' }] },
    style: { gap: 0, radius: 0, surface: 'flat' },
  }
  const looks = [
    ['glass', { layout: 'classic', surface: 'glass' }],
    ['islands', { layout: 'islands', surface: 'flat' }],
    ['custom', { layout: 'custom:waiting-above', surface: 'flat', custom }],
  ]
  if (process.env.SHOTS) await mkdir(SHOTS, { recursive: true })
  for (const [name, look] of looks) {
    const overlays = name === 'custom' ? [undefined] : [undefined, { left: 96, right: 118, height: 42 }]
    for (const overlay of overlays) {
      const context = await browser.newContext({ viewport: { width: 1280, height: 720 }, reducedMotion: 'reduce', serviceWorkers: 'block' })
      try {
        const { page, errors } = await fixture(context, server, { layouts: [custom], overlay, preferences: {
          look: { ...look, backdrop: 'ember' }, layout: { desktop: { sidebar: true, inbox: true } },
        } })
        const tabs = page.locator('.workspace-tabs')
        const header = page.locator('.workspace .chat-header.workspace-slot-tools').first()
        await visible(tabs)
        await visible(header)
        assert.ok(await tabs.evaluate(row => row.parentElement.matches('.workspace')), name)
        const row = await tabs.boundingBox(), tools = await header.boundingBox()
        assert.ok(Math.abs(row.y + row.height - tools.y) <= 1, `${name}: tab row ${JSON.stringify(row)}, header ${JSON.stringify(tools)}`)
        if (name === 'custom') {
          const waiting = page.locator('.l-waiting')
          await visible(waiting)
          const box = await waiting.boundingBox()
          assert.ok(box.y + box.height <= row.y + 1, 'Waiting stays above the workspace tabs')
        }
        if (process.env.SHOTS) await capture(page, name === 'custom' ? 'custom-top-chat' : `${name}-${overlay ? 'installed' : 'browser'}`)
        assert.deepEqual(errors, [])
      } finally {
        await context.close()
      }
    }
  }
})

test('desktop looks keep the compact chrome and reachable rail menus', async t => {
  await mkdir(SHOTS, { recursive: true })
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  const custom = {
    id: 'quiet-desk', name: 'Quiet desk', panels: ['sessions', 'chat'],
    grid: { columns: [{ main: 'sessions', width: 240 }, { main: 'chat' }] },
    style: { gap: 8, radius: 10, surface: 'flat' },
  }
  for (const [layout, surface] of [
    ['classic', 'glass'], ['status', 'flat'], ['islands', 'flat'],
    ['vscode', 'glass'], ['zed', 'flat'], ['custom:quiet-desk', 'flat'],
  ]) {
    const context = await browser.newContext({ viewport: { width: 1366, height: 768 }, reducedMotion: 'reduce', serviceWorkers: 'block' })
    try {
      const { page, errors } = await fixture(context, server, { layouts: [custom], preferences: {
        look: { layout, surface, backdrop: 'ember', ...(layout === 'custom:quiet-desk' && { custom }) },
        layout: { desktop: { sidebar: true, inbox: false } },
      } })
      const shell = page.locator('.app-shell.with-rail')
      const rail = shell.locator('.app-rail')
      const chat = shell.locator('.workspace .slot .chat-panel')
      const header = chat.locator('.chat-header')
      await visible(header)
      await visible(chat.locator('form.composer'))
      assert.equal((await rail.boundingBox()).width, 60, layout)
      assert.equal(await shell.locator('.workspace-bar, .status-bar, .sidebar-top:visible').count(), 0, layout)
      if (layout === 'custom:quiet-desk') {
        assert.equal(await shell.getAttribute('data-tabs'), 'off')
        assert.equal(await header.getByRole('tablist').count(), 0)
        await visible(header.getByRole('button', { name: /^Session details: Review the release and deployment plan ·/ }))
        await visible(header.getByRole('button', { name: /^Stack: Release checks/ }))
      } else {
        const tabs = shell.locator(surface === 'glass' || layout === 'islands' ? '.workspace > .workspace-tabs' : '.desktop-top-tabs > .workspace-tabs')
        await visible(tabs.getByRole('tablist').first())
        assert.equal(await header.getByRole('tablist').count(), 0)
        assert.equal(await tabs.locator('.workspace-tab-cell[data-current]').evaluate(cell => getComputedStyle(cell).borderTopLeftRadius), '8px')
        assert.equal(await tabs.getByRole('tab', { selected: true }).evaluate(tab => getComputedStyle(tab).boxShadow), 'none', layout)
      }
      if (layout === 'vscode') {
        assert.equal(await shell.getAttribute('data-activity'), '')
        const active = rail.locator('[aria-current="page"]')
        assert.match(await active.evaluate(el => getComputedStyle(el).boxShadow), /2px 0px 0px 0px inset/)
      }
      if (layout === 'zed') {
        assert.equal(await shell.getAttribute('data-centre'), '')
        const { x, width } = await header.boundingBox()
        assert.equal(width, 720)
        const workspace = await shell.locator('.workspace').boundingBox()
        const composer = await chat.locator('form.composer').boundingBox()
        assert.ok(Math.abs(x + width / 2 - (workspace.x + workspace.width / 2)) <= 0.5)
        assert.ok(composer.x >= x && composer.x + composer.width <= x + width)
      }
      if (layout === 'islands') {
        assert.equal(await rail.evaluate(el => getComputedStyle(el).borderRadius), '16px')
        for (const name of ['Layout', 'Panels']) {
          await rail.getByRole('button', { name: new RegExp('^' + name) }).click()
          const menu = page.getByRole('dialog', { name, exact: true })
          await visible(menu)
          await page.waitForFunction(name => {
            const menu = document.querySelector(`dialog[aria-label="${name}"]`)
            const button = menu?.querySelector('.action-list button')
            if (!button) return false
            const { left, right, top, bottom } = button.getBoundingClientRect()
            return button.contains(document.elementFromPoint((left + right) / 2, (top + bottom) / 2))
          }, name)
          await capture(page, `islands-${name.toLowerCase()}`)
          await close(page, menu)
        }
      }
      await capture(page, `look-${layout.replace(':', '-')}-${surface}`)
      assert.deepEqual(errors, [], layout)
    } finally {
      await context.close()
    }
  }
})

test('Zed uses one workspace tab strip and reaches both ends when it overflows', async t => {
  const server = await serverForTest()
  t.after(() => server.close())
  const browser = await getBrowser()
  t.after(() => browser.close())
  for (const count of [1, 2]) {
    await t.test(`${count} slot(s)`, async test => {
      const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, reducedMotion: 'reduce', serviceWorkers: 'block' })
      test.after(() => context.close())
      const sessions = [...BASE, ...Array.from({ length: 5 }, (_, index) =>
        makePane(index + 6, `Deployment checklist ${index + 1}`, { group: 'release' }))]
      const { page, errors } = await fixture(context, server, { sessions, preferences: {
        look: { layout: 'zed', surface: 'flat', backdrop: 'ember' }, tabFit: 'scroll',
        layout: { desktop: { count, panes: ['%1', '%2'].slice(0, count), sidebar: true, inbox: false } },
      } })
      const workspace = page.locator('.app-shell[data-layout="zed"][data-grid] .workspace')
      const strip = page.locator('.desktop-top-tabs .workspace-tabs > .pane-tabs')
      await visible(strip)
      assert.equal(await strip.count(), 1)
      assert.equal(await workspace.locator('.slots > .slot').count(), count)
      assert.equal(await workspace.locator('.slots .pane-tabs').count(), 0)
      const range = () => strip.evaluate(el => el.scrollWidth - el.clientWidth)
      const overflow = await range()
      assert.ok(overflow > 0, `overflow at 1280px: ${overflow}`)
      await strip.evaluate(el => { el.scrollLeft = 0 })
      const { x, y, width, height } = await strip.boundingBox()
      await page.mouse.move(x + width / 2, y + height / 2)
      await page.mouse.wheel(0, overflow + 1)
      await page.waitForFunction(() => {
        const el = document.querySelector('.workspace-tabs > .pane-tabs')
        return el.scrollLeft >= el.scrollWidth - el.clientWidth - 1
      })
      await page.clock.install()
      await page.clock.runFor(200)
      await page.mouse.wheel(0, -overflow - 1)
      await page.waitForFunction(() => document.querySelector('.workspace-tabs > .pane-tabs').scrollLeft === 0)
      const tabs = strip.getByRole('tablist', { name: 'Tasks in Project' }).getByRole('tab')
      await tabs.first().press('End')
      assert.ok(await tabs.last().evaluate(tab => document.activeElement === tab))
      await tabs.last().press('Home')
      assert.ok(await tabs.first().evaluate(tab => document.activeElement === tab))
      assert.deepEqual(errors, [])
    })
  }
})
