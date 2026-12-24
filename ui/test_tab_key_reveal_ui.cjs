// Real key presses against the built UI. All API requests stay in this page's fixtures.
const assert = require('node:assert/strict')
const http = require('node:http')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, emptyApiFixtures, prefsStore } = require('./browser_test_helper.cjs')

const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const tabs = '.workspace-tabs > .pane-tabs', phoneTabs = '.app-shell.phone-tabs .pane-tabs'
const toolbar = '.recent-tabs[role="toolbar"]'
const names = ['Deploy fix', 'Docs pass for the release notes', 'Review the parser change', 'Automation tether', 'BriskBot daily', 'Voice worker on CPU', 'Backlog detail pane', 'Header strips scroll', 'Sidebar fuzzy search', 'Release notes draft', 'Usage limits page', 'Agent map layout']
const stacks = ['Ship', 'Automation tether', 'BriskBot website', 'Voice and dictation', 'Backlog and planning', 'Release work', 'Design system', 'Research notes', 'Ops and deploys', 'Customer follow-ups']
const pane = (id, name, group) => ({
  id: `%${id}`, tmux_session: '$1', label: `project:0.${id}`, pane_name: name, group,
  agent: 'claude', dir: '/srv/project', state: 'Idle', writable: true, thread: `t${id}`, approval: null, ask: null,
})
const panes = names.map((name, i) => pane(i + 1, name, 'g0'))
const many = {
  sessions: [...panes, ...stacks.slice(1).map((name, i) => pane(i + 20, `${name} tab`, `g${i + 1}`)), pane(40, 'Loose end')],
  default_thread: 't1', groups: { $1: stacks.map((name, i) => ({ id: `g${i}`, name, project: '' })) },
}
// No stacks: the strip itself is the tablist.
const flat = { sessions: names.map((name, i) => pane(i + 1, name)), default_thread: 't1' }
let sessions = many
const fixture = {
  ...emptyApiFixtures,
  footer: { observed: true, model: 'Opus 5.5', mode: 'default', notices: [] },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, 'codex-runs': { pane: '%2', running: 0, runs: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  usage: { claude: null, codex: null }, 'work/board': { projects: [], items: [] },
}

const geometry = (selector, target) => target.evaluate((tab, selector) => {
  const strip = tab.closest(selector)
  const stripBox = strip.getBoundingClientRect()
  const box = (tab.closest('.workspace-tab-cell') ?? tab).getBoundingClientRect()
  return {
    focused: document.activeElement === tab,
    strip: [stripBox.left, stripBox.right], cell: [box.left, box.right],
    scrollLeft: strip.scrollLeft, windowY: window.scrollY, columnY: strip.parentElement.scrollTop,
  }
}, selector)

async function clip(strip, source, target, edge) {
  const focused = await source.evaluate(tab => {
    tab.focus({ preventScroll: true })
    return document.activeElement === tab
  })
  assert.ok(focused, 'source tab must have focus before the key press')
  await target.evaluate((tab, { selector, edge }) => {
    const strip = tab.closest(selector)
    const cell = tab.closest('.workspace-tab-cell') ?? tab
    const box = cell.getBoundingClientRect()
    const bounds = strip.getBoundingClientRect()
    strip.scrollLeft += edge === 'right' ? box.right - bounds.right - box.width / 3 : box.left - bounds.left + box.width / 3
  }, { selector: strip, edge })
  return geometry(strip, target)
}

async function halfClip(strip, source, target) {
  return clip(strip, source, target, 'right')
}

async function halfClipLeft(strip, source, target) {
  return clip(strip, source, target, 'left')
}

async function fullyShown(strip, target, before) {
  const after = await geometry(strip, target)
  assert.ok(after.focused && after.cell[0] >= after.strip[0] - 0.5 && after.cell[1] <= after.strip[1] + 0.5 &&
    after.windowY === before.windowY && after.columnY === before.columnY,
  `before ${JSON.stringify(before)} after ${JSON.stringify(after)}`)
}

async function asset(pathname) {
  const file = path.resolve(dist, pathname.slice('/chat/'.length) || 'index.html')
  if (pathname.startsWith('/chat/') && !pathname.endsWith('/sw.js') && file.startsWith(dist + path.sep)) {
    try {
      const body = await fs.readFile(file)
      const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml' }
      return { status: 200, contentType: mime[path.extname(file)] || 'application/octet-stream', body }
    } catch { /* An asset is missing from this build. */ }
  }
  return { status: 404, body: '' }
}

async function main() {
  const server = http.createServer(async (req, res) => {
    const { status, contentType, body } = await asset(new URL(req.url, 'http://localhost').pathname)
    res.writeHead(status, contentType ? { 'Content-Type': contentType } : {})
    res.end(body)
  })
  let browser, context, page, failed = 0
  async function check(name, run) {
    try {
      await run()
      console.log(`ok ${name}`)
    } catch (error) {
      failed++
      console.log(`FAIL ${name} ${error.message.split('\n')[0]}`)
    }
  }
  try {
    await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
    const origin = `http://localhost:${server.address().port}`
    browser = await getBrowser()
    context = await browser.newContext()
    page = await context.newPage()
    page.setDefaultTimeout(10000)
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await page.routeWebSocket('**/*', socket => socket.close())
    const prefs = prefsStore()
    await page.route('**/*', async route => {
      const url = new URL(route.request().url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        if (endpoint === 'prefs') return route.fulfill({ json: route.request().method() === 'GET' ? prefs.get() : prefs.post(route.request().postDataJSON()) })
        if (endpoint === 'stream') return route.fulfill({ status: 204 })
        if (endpoint === 'sessions') return route.fulfill({ json: sessions })
        if (endpoint.startsWith('chat')) return route.fulfill({ json: {
          messages: [], busy: false, thread: 't2', agent: 'claude', writable: true, session: '%2', earlier: 0, limit: 100, state: 'Idle', approval: null,
        } })
        return route.fulfill({ json: fixture[endpoint] ?? {} })
      }
      return route.fulfill(await asset(url.pathname))
    })
    await page.addInitScript(ids => {
      // Each load seeds its own tabFit and recent strip; IndexedDB would keep the first load's values.
      indexedDB.deleteDatabase('tether-prefs')
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tether.openStacks.$1', JSON.stringify(['g0']))
      const query = new URL(location.href).searchParams, recent = query.has('recent')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({
        theme: 'system', voiceOff: true, voiceSound: false, tabFit: query.has('squeeze') ? 'squeeze' : 'scroll',
        recentTabs: ids, recentStrip: recent, recentMode: recent ? 'strip' : 'picker',
      }))
    }, panes.map(tab => tab.id))

    const workspaceTab = (id, strip = tabs) => page.locator(`${strip} [role="tab"][data-pane="%${id}"]`).first()
    const open = async (width, query = '') => {
      await page.setViewportSize({ width, height: 800 })
      await page.goto(`${origin}/chat/?session=%252${query}`, { waitUntil: 'load' })
      const shell = width >= 900 ? '.app-shell.with-rail' : '.app-shell.phone-tabs'
      await page.locator(`${shell} [role="tab"][data-pane="%2"][aria-selected="true"]`).first().waitFor()
    }

    async function press(strip, source, target, key, edge) {
      const before = await (edge === 'right' ? halfClip : halfClipLeft)(strip, source, target)
      const center = (before.cell[0] + before.cell[1]) / 2
      assert.ok(!before.focused && center > before.strip[0] && center < before.strip[1] &&
        (edge === 'right' ? before.cell[1] > before.strip[1] + 0.5 : before.cell[0] < before.strip[0] - 0.5),
      `target must start partly clipped on the ${edge} ${JSON.stringify(before)}`)
      await page.keyboard.press(key)
      await fullyShown(strip, target, before)
    }

    for (const width of [1280, 1000]) {
      await open(width)
      for (const [key, from, to, edge] of [
        ['End', 11, 12, 'right'],
        ['Home', 2, 1, 'left'],
        ['ArrowRight', 5, 6, 'right'],
        ['ArrowLeft', 7, 6, 'left'],
      ]) {
        await check(`workspace ${width}px ${key} %${from} to %${to}`, () =>
          press(tabs, workspaceTab(from), workspaceTab(to), key, edge))
      }
    }

    await check('recent toolbar End', async () => {
      await open(1280, '&recent')
      const chips = page.locator(`${toolbar} .recent-open`)
      // The strip lists every open tab, so its last chip comes after those of this stack.
      await chips.nth(panes.length).waitFor()
      const last = await chips.count() - 1
      assert.ok(await page.locator(toolbar).evaluate(strip => strip.scrollWidth > strip.clientWidth), 'recent toolbar must overflow')
      await press(toolbar, chips.nth(last - 1), chips.nth(last), 'End', 'right')
    })

    // The same keys on the phone header strip (a hardware keyboard on a phone or small tablet). No cell wraps a tab there.
    await open(320)
    await check('phone strip overflows at 320px', async () =>
      assert.ok(await page.locator(phoneTabs).evaluate(el => el.scrollWidth > el.clientWidth), 'phone strip must overflow'))
    for (const [key, from, to, edge] of [['End', 11, 12, 'right'], ['ArrowLeft', 7, 6, 'left']]) {
      await check(`phone 320px ${key} %${from} to %${to}`, () =>
        press(phoneTabs, workspaceTab(from, phoneTabs), workspaceTab(to, phoneTabs), key, edge))
    }

    // Squeeze to fit: the cells shrink, and at 1000 px the row still overflows.
    await open(1000, '&squeeze')
    await check('squeeze strip overflows at 1000px', async () =>
      assert.ok(await page.locator(tabs).evaluate(el => el.closest('[data-tab-fit="squeeze"]') && el.scrollWidth > el.clientWidth), 'squeeze strip must overflow'))
    await check('squeeze 1000px End %11 to %12', () => press(tabs, workspaceTab(11), workspaceTab(12), 'End', 'right'))

    // No stacks: the strip itself is the tablist.
    sessions = flat
    await open(1000)
    await check('no stacks: the strip is the tablist', async () =>
      assert.equal(await page.locator(tabs).getAttribute('role'), 'tablist'))
    await check('no stacks 1000px End %11 to %12', () => press(tabs, workspaceTab(11), workspaceTab(12), 'End', 'right'))
    await check('no stacks 1000px Home %2 to %1', () => press(tabs, workspaceTab(2), workspaceTab(1), 'Home', 'left'))
  } finally {
    try {
      try { await page?.unrouteAll({ behavior: 'ignoreErrors' }) } finally { await context?.close() }
    } finally {
      try { await browser?.close() } finally { server.close() }
    }
  }
  if (failed) process.exitCode = 1
}

main().catch(error => {
  console.log(`FAIL setup ${error.message.split('\n')[0]}`)
  process.exitCode = 1
})
