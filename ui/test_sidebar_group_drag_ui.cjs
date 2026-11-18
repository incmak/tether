// Fixture-only checks for group membership search and dragging a whole session with a mouse or touch.
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const ORIGIN = 'https://sidebar-group.test'
const MIME = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png' }
const groupName = 'Research with a name that has 40 letters'
const prefs = {
  voiceOff: true, agentBubble: false, sideMode: 'sessions', groupBy: 'custom', sort: 'manual',
  groups: [{ id: 'research', name: groupName }, { id: 'lab', name: 'Lab' }, { id: 'empty', name: 'Empty' }],
  groupOf: { $1: 'lab', $2: 'lab', $3: 'lab' },
}
const pane = (id, name, area) => ({ id: '%' + id, tmux_session: '$' + id, label: name, agent: 'claude', area, dir: '/srv/tasks', state: 'Idle', writable: true, thread: 't' + id, approval: null, ask: null })
const makeSessions = () => ({ sessions: [pane(1, 'Roadmap', 'research'), pane(2, 'Sketch', ''), pane(3, 'Spare', '-')], default_thread: 't1' })
const fixture = {
  'prefs': { prefs, version: 1 }, 'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
  'footer': { observed: false, notices: [] }, 'usage': { claude: null, codex: null },
  'subagents': { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'catalog': { commands: [], plugins: [], mcp: [], note: '' }, 'codex-runs': { pane: '%1', running: 0, runs: [] },
  'update': { current: '0.0.0', latest: '0.0.0', available: false }, 'host': { name: 'Fixture', office: false },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  'work/board': { revision: 1, projects: [], items: [], stages: [] }, 'past-chats': { chats: [] },
}

async function centre(locator) {
  const box = await locator.boundingBox()
  assert.ok(box, 'Drag target is on screen')
  return { x: Math.round(box.x + box.width / 2), y: Math.round(box.y + box.height / 2) }
}

async function main() {
  // Tether's shared browser blocks CDP touch input.
  const browser = await getBrowser({ local: true })
  let page
  try {
    const context = browser.contexts()[0]
    page = await context.newPage()
    page.setDefaultTimeout(7000)
    const errors = [], assignments = [], merges = []
    let sessions = makeSessions()
    page.on('pageerror', error => errors.push(error.stack))
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (url.origin !== ORIGIN) return route.abort('blockedbyclient')
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        if (endpoint === 'stream') return route.fulfill({ status: 204 })
        if (endpoint === 'sessions') return route.fulfill({ json: sessions })
        if (endpoint === 'areas/assign') {
          const body = request.postDataJSON()
          assignments.push(body)
          const item = sessions.sessions.find(pane => pane.tmux_session === body.session && pane.label === body.name)
          if (!item) return route.fulfill({ status: 409, json: { error: 'Session changed' } })
          item.area = body.group || '-'
          return route.fulfill({ json: { ok: true } })
        }
        if (endpoint === 'merge') { merges.push(request.postDataJSON()); return route.fulfill({ status: 500, json: { error: 'Fixture merge' } }) }
        if (endpoint.startsWith('chat')) return route.fulfill({ json: { messages: [], busy: false, session: '%1', agent: 'claude', writable: true, thread: 't1', state: 'Idle' } })
        return route.fulfill({ json: fixture[endpoint] ?? {} })
      }
      if (!url.pathname.startsWith('/chat/') || url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404 })
      const file = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.resolve(DIST, '.' + url.pathname.slice('/chat'.length))
      if (!file.startsWith(DIST + path.sep)) return route.abort('blockedbyclient')
      try { return await route.fulfill({ body: await fs.readFile(file), contentType: MIME[path.extname(file)] ?? 'application/octet-stream' }) }
      catch { return route.fulfill({ status: 404 }) }
    })
    await page.addInitScript(prefs => {
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('off'))
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify(prefs))
    }, prefs)

    const open = async width => {
      await page.setViewportSize({ width, height: width === 320 ? 640 : 800 })
      await page.goto(ORIGIN + '/chat/?session=%251')
      if (width === 320) await page.getByRole('button', { name: /^Open sessions/ }).first().click()
      const sidebar = page.locator(width === 320 ? 'dialog.drawer[open]' : 'aside.sidebar')
      const heading = id => sidebar.locator(`[data-session-group="${id}"]`)
      const row = id => sidebar.locator(`li[data-id="$${id}"] > .swipe-row .session-main`)
      const inGroup = (group, id) => heading(group).locator('..').locator(`li[data-id="$${id}"]`)
      await inGroup('research', 1).waitFor()
      await inGroup('lab', 2).waitFor()
      await inGroup('', 3).waitFor()
      assert.ok(await heading('empty').isVisible(), 'Empty groups remain reachable')
      const actions = heading('research').getByRole('button', { name: 'Group actions: ' + groupName })
      await actions.scrollIntoViewIfNeeded()
      const box = await actions.boundingBox()
      assert.ok(box.width >= 24 && box.height >= 24 && box.x >= 0 && box.x + box.width <= width, 'The group menu target fits and is at least 24 × 24')
      return { sidebar, heading, row, inGroup }
    }
    const desktop = await open(1280)
    const search = desktop.sidebar.getByRole('searchbox', { name: 'Search sessions' })
    await search.fill('research')
    await desktop.row(1).waitFor()
    assert.equal(await desktop.row(2).count(), 0)
    await search.fill('lab')
    await desktop.row(2).waitFor()
    assert.equal(await desktop.row(1).count(), 0, 'A confirmed group wins over legacy search metadata')
    assert.equal(await desktop.row(3).count(), 0, 'Explicit No group bypasses legacy search metadata')
    await search.fill('')
    await desktop.row(1).waitFor()

    const from = await centre(desktop.row(1)), to = await centre(desktop.heading('lab'))
    await page.mouse.move(from.x, from.y)
    await page.mouse.down()
    try {
      await page.mouse.move(to.x, to.y, { steps: 6 })
      await page.mouse.move(to.x + 1, to.y)
      await desktop.heading('lab').and(page.locator('.drop-over')).waitFor()
    } finally { await page.mouse.up() }
    await desktop.inGroup('lab', 1).waitFor()
    assert.deepEqual(assignments, [{ session: '$1', name: 'Roadmap', group: 'lab' }])
    await page.getByRole('status').filter({ hasText: 'Roadmap moved to group Lab' }).waitFor()

    await desktop.row(1).dragTo(desktop.heading('lab'))
    assert.equal(await desktop.heading('lab').and(page.locator('.drop-over')).count(), 0)
    assert.equal(assignments.length, 1, 'Dropping onto the confirmed group does nothing')
    await desktop.row(1).dragTo(desktop.row(2))
    await page.locator('dialog.merge-confirm[open]').waitFor()
    assert.equal(assignments.length, 1, 'Dropping on a session opens the merge confirmation')
    assert.equal(merges.length, 0, 'The confirmation preserves existing merge safety')
    await page.keyboard.press('Escape')

    // Sketch shows under Lab only through legacy groupOf; a drop on Lab confirms it, and the notice says so.
    await desktop.row(2).dragTo(desktop.heading('lab'))
    assert.deepEqual(assignments.at(-1), { session: '$2', name: 'Sketch', group: 'lab' })
    await page.getByRole('status').filter({ hasText: 'Sketch confirmed in group Lab' }).waitFor()

    await desktop.row(1).dragTo(desktop.heading(''))
    await desktop.inGroup('', 1).waitFor()
    assert.deepEqual(assignments.at(-1), { session: '$1', name: 'Roadmap', group: '' })
    console.log('Desktop: membership/search precedence, mouse drop, drop highlight, same-group no-op, merge confirmation and ungroup pass')

    sessions = makeSessions()
    const cdp = await context.newCDPSession(page)
    try {
      await cdp.send('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 1 })
      const phone = await open(320)
      const touch = (type, spot) => cdp.send('Input.dispatchTouchEvent', { type, touchPoints: spot ? [{ ...spot, id: 1 }] : [] })
      // The existing hold lifts the session before it can be dragged. Wait for its ghost rather than a fixed delay.
      await phone.row(1).scrollIntoViewIfNeeded()
      await phone.heading('lab').scrollIntoViewIfNeeded()
      const start = await centre(phone.row(1)), group = await centre(phone.heading('lab'))
      await touch('touchStart', start)
      try {
        await phone.sidebar.locator('.touch-ghost').waitFor()
        await touch('touchMove', group)
        await phone.heading('lab').and(page.locator('.drop-over')).waitFor()
      } finally { await touch('touchEnd') }
      await phone.inGroup('lab', 1).waitFor()
      assert.deepEqual(assignments.at(-1), { session: '$1', name: 'Roadmap', group: 'lab' })
      await phone.sidebar.getByRole('status').filter({ hasText: 'Roadmap moved to group Lab' }).waitFor()
      await phone.heading('lab').and(page.locator('.drop-over')).waitFor({ state: 'detached' })
      assert.equal(assignments.length, 4)
      console.log('Phone: 24 px target, touch hold, drop highlight, assignment and live status pass')
    } finally { await cdp.detach() }
    assert.deepEqual(errors, [])
  } finally {
    await page?.close()
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
