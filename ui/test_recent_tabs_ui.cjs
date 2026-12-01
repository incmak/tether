// Built UI with fixture routes, following test_undo_ui.cjs. All writes stay in Playwright.
const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')
const { getBrowser, prefsStore } = require('./browser_test_helper.cjs')

const panelEdges = {}
runInNewContext(ts.transpileModule(readFileSync(path.join(__dirname, 'src/panelEdges.ts'), 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS },
}).outputText, { exports: panelEdges })
const { CHAT_MIN, WIDTH, RAIL_WIDTH, RAIL_NARROW } = panelEdges

const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const origin = 'http://localhost:43178'
const session = '$1'
const names = ['Deploy fix', 'Docs pass', 'Check keyboard access', 'A very long tab name for checking that recent titles truncate without shifting other chips']
const panes = names.map((pane_name, index) => ({
  id: '%' + (index + 1), tmux_session: session, label: 'project:0.' + index, pane_name,
  agent: index % 2 ? 'codex' : 'claude', dir: '/fixture', state: 'Idle', writable: true,
  thread: 't' + (index + 1), approval: null, ask: null,
}))
const secrets = { on: false, expires_at: null }
const fixture = {
  footer: { observed: false, notices: [] },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  catalog: { commands: [], plugins: [], mcp: [], note: '' },
  'codex-runs': { running: 0, runs: [] },
  'side-shells': { shells: [] },
  'browser/agents': { enabled: false, available: false, agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  'projects/marks': {}, 'projects/backlog': { text: '', version: 'v1', limit: 50000 },
  'work/board': { projects: [], items: [] },
  attention: { asks: [], snoozed: [], later: [], digest: { enabled: false, hour: 9 }, rules: {}, handled_today: 0 },
  reminders: { reminders: [] },
  usage: { claude: null, codex: null },
  'files/places': { home: '~', pinned: [], sessions: [], disk: null, secrets },
  'files/list': { path: '~', name: '~', parent: null, entries: [], truncated: false, repo: null, secrets },
  'share/list': { files: [], next: null, usage: { used: 0, quota: 1000000, count: 0 } },
  'share/uploads': { uploads: [] },
}
const STEP = 'Moved tab `Docs pass` to stack `API`'
const prefKey = 'tmux-chat.prefs.v1'
const chatUrl = origin + '/chat/?session=%251'

async function setup(context, { saved = {}, live = panes, layouts = [] } = {}) {
  const page = await context.newPage()
  const writes = [], errors = []
  const prefs = prefsStore()
  let undone = false
  let currentPanes = live
  let sessionsStatus = 200
  page.setDefaultTimeout(12000)
  page.on('pageerror', error => errors.push(error.message))
  await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: 'light' })
  await page.routeWebSocket('**/*', socket => socket.close())
  await page.route('**/*', async route => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.origin !== origin) return route.abort('blockedbyclient')
    if (request.method() !== 'GET') writes.push({ path: url.pathname, body: request.postData() })
    if (url.pathname.startsWith('/mobile/api/')) {
      const endpoint = url.pathname.slice('/mobile/api/'.length)
      if (endpoint === 'stream') return route.fulfill({ status: 204 })
      if (endpoint === 'sessions') return sessionsStatus === 200 ? route.fulfill({ json: { sessions: currentPanes, default_thread: 't1' } })
        : route.fulfill({ status: sessionsStatus, json: { error: 'Fixture session error' } })
      if (endpoint.startsWith('chat')) {
        const pane = panes.find(item => item.id === url.searchParams.get('session')) ?? panes[0]
        return route.fulfill({ json: { messages: [], busy: false, session: pane.id, thread: pane.thread,
          agent: pane.agent, writable: true, earlier: 0, limit: 100, state: 'Idle', approval: null } })
      }
      if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
      if (endpoint === 'layouts') return route.fulfill({ json: { layouts, errors: [], folder: '/fixture/layouts' } })
      if (endpoint === 'undo') {
        if (request.method() !== 'GET') {
          const { action } = request.postDataJSON()
          undone = action === 'undo'
          return route.fulfill({ json: { status: 'done', id: 'u1', label: STEP, direction: action } })
        }
        return route.fulfill({ json: { entries: [], next_undo: undone ? null : 'u1', next_redo: undone ? 'u1' : null,
          next_undo_label: undone ? null : STEP, next_redo_label: undone ? STEP : null } })
      }
      return route.fulfill({ json: fixture[endpoint] ?? {} })
    }
    if (url.pathname.startsWith('/chat/') && !url.pathname.endsWith('/sw.js')) {
      const rel = url.pathname.slice('/chat/'.length) || 'index.html'
      return route.fulfill({ path: path.join(dist, rel) })
    }
    return route.fulfill({ status: 404 })
  })
  await page.addInitScript(({ prefKey, saved }) => {
    Object.defineProperty(Navigator.prototype, 'platform', { get: () => 'Linux x86_64' })
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    if (!localStorage.getItem(prefKey)) {
      localStorage.setItem(prefKey, JSON.stringify({
        selected: '%1', theme: 'system', voiceOff: true, voiceSound: false, uiUsage: false,
        sideMode: 'sessions', expanded: { '$1': true }, layout: { desktop: { sidebar: true, inbox: false } }, ...saved,
      }))
    }
  }, { prefKey, saved })
  return { page, writes, errors, setLive: live => { currentPanes = live }, setSessionsStatus: status => { sessionsStatus = status } }
}

const focused = locator => locator.evaluate(el => el === document.activeElement)
const colorRatios = chip => chip.evaluate(el => {
  function solidBackground(element) {
    for (let node = element; node; node = node.parentElement) {
      const color = getComputedStyle(node).backgroundColor
      if (color !== 'rgba(0, 0, 0, 0)' && color !== 'transparent') return color
    }
    throw new Error('No opaque workspace color')
  }
  const luminance = color => color.match(/[\d.]+/g).slice(0, 3).map(Number).reduce((sum, channel, i) => {
    const value = channel / 255
    return sum + [0.2126, 0.7152, 0.0722][i] * (value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4)
  }, 0)
  const ratio = (foreground, background) => {
    const values = [luminance(foreground), luminance(background)].sort((a, b) => b - a)
    return (values[0] + 0.05) / (values[1] + 0.05)
  }
  const history = document.querySelector('.history-step[aria-disabled="false"]')
  return {
    chip: ratio(getComputedStyle(el).color, solidBackground(el)),
    history: ratio(getComputedStyle(history).color, solidBackground(history)),
  }
})

async function desktop(browser) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, serviceWorkers: 'block' })
  try {
    const { page, writes, errors, setLive } = await setup(context)
    const bar = page.getByRole('toolbar', { name: 'Workspace' })
    const group = bar.getByRole('group', { name: 'History' })
    const rail = page.locator('.app-rail')
    const toggle = bar.getByRole('button', { name: 'Recent tabs', exact: true })
    const strip = page.getByRole('toolbar', { name: 'Recent tabs', exact: true })
    const chips = strip.locator('.recent-open')
    const chip = name => strip.getByRole('button', { name, exact: true })
    const labels = () => chips.allTextContents()
    const sidebar = page.locator('aside.sidebar')
    const row = id => sidebar.locator(`[data-select-pane="${id}"]`)
    const menu = page.getByRole('dialog', { name: 'Search', exact: true })
    async function command(query, label) {
      await page.keyboard.press('Alt+Space')
      await menu.getByRole('combobox').fill(query)
      await menu.getByRole('option').filter({ has: page.locator('.command-label').getByText(label, { exact: true }) }).click()
      await menu.waitFor({ state: 'hidden' })
    }
    const current = name => strip.locator('.recent-open[aria-current="true"]').getByText(name, { exact: true }).waitFor()

    await page.goto(chatUrl)
    await group.getByRole('button', { name: 'Undo: ' + STEP, exact: true }).waitFor()
    assert.equal(await rail.getByRole('button', { name: /^(Back|Forward|Undo|Redo)(:|$)/ }).count(), 0)
    assert.deepEqual(await group.getByRole('button').evaluateAll(buttons => buttons.map(button => [button.getAttribute('aria-label'), button.title, button.disabled])), [
      ['Back', 'Back  Alt ←', false], ['Forward', 'Forward  Alt →', false],
      ['Undo: ' + STEP, 'Undo: ' + STEP + '  Ctrl Z', false], ['Redo', 'Nothing to redo', false],
    ])
    assert.deepEqual(await bar.evaluate(el => [...el.children].map(child => child.getAttribute('aria-label') ?? child.className).slice(0, 5)),
      ['History', 'workspace-spacer', 'Recent tabs', 'Sidebar (⌘B)', 'Layout'])
    assert.equal(await bar.locator(':scope > :last-child').getAttribute('aria-label'), 'Panels')
    assert.equal(await bar.locator(':scope > .layout-switch + button').count(), 1)
    assert.equal(await toggle.getAttribute('aria-expanded'), 'false')
    assert.equal(await toggle.getAttribute('aria-controls'), 'recent-tabs')
    assert.equal(await toggle.getAttribute('aria-pressed'), null)
    assert.equal(await page.locator('#recent-tabs').count(), 0)

    await group.getByRole('button', { name: 'Undo: ' + STEP, exact: true }).click()
    await group.getByRole('button', { name: 'Redo: ' + STEP, exact: true }).click()
    await group.getByRole('button', { name: 'Undo: ' + STEP, exact: true }).waitFor()
    assert.deepEqual(writes.filter(write => write.path.endsWith('/undo')).map(write => JSON.parse(write.body).action), ['undo', 'redo'])
    const sidebarToggle = bar.getByRole('button', { name: 'Sidebar (⌘B)', exact: true })
    await sidebarToggle.click()
    await sidebar.waitFor({ state: 'hidden' })
    await sidebarToggle.click()
    await sidebar.waitFor()
    const layout = bar.getByRole('group', { name: 'Layout' })
    await layout.getByRole('button', { name: /^Show 2 side by side/ }).click()
    await page.locator('.slot[data-slot="1"]').waitFor()
    await layout.getByRole('button', { name: 'Show 1 pane', exact: true }).click()
    await page.locator('.slot[data-slot="1"]').waitFor({ state: 'detached' })
    console.log('ok history, toolbar order, Undo/Redo, Sidebar and Layout')

    await toggle.click()
    await current(names[0])
    assert.equal(await toggle.getAttribute('aria-expanded'), 'true')
    await page.reload()
    await current(names[0])
    assert.equal(await toggle.getAttribute('aria-expanded'), 'true')
    await command('Hide recent tabs', 'Hide recent tabs')
    assert.equal(await page.locator('#recent-tabs').count(), 0)
    await command('Show recent tabs', 'Show recent tabs')
    await row('%2').click()
    await current(names[1])
    await command(names[2], 'project · ' + names[2])
    await current(names[2])
    assert.deepEqual(await labels(), [names[2], names[1], names[0]])
    assert.equal(await chip(names[1]).getAttribute('title'), names[1] + ' · project')
    await row('%1').click()
    await current(names[0])
    assert.deepEqual(await labels(), [names[2], names[1], names[0]])
    const before = await chips.evaluateAll(list => list.map(el => el.getBoundingClientRect().x))
    await chip(names[1]).click()
    await current(names[1])
    assert.deepEqual(await chips.evaluateAll(list => list.map(el => el.getBoundingClientRect().x)), before)
    await group.getByRole('button', { name: 'Back', exact: true }).click()
    await current(names[0])
    await group.getByRole('button', { name: 'Forward', exact: true }).click()
    await current(names[1])
    console.log('ok persistence, sidebar and search recording, chip open, stable order, Back/Forward')

    await page.mouse.move(0, 0)
    for (const colorScheme of ['light', 'dark']) {
      await page.emulateMedia({ colorScheme })
      const ratios = await colorRatios(chip(names[0]).locator('.recent-name'))
      assert.ok(ratios.chip >= 4.5, JSON.stringify(ratios))
      assert.ok(ratios.history >= 3, JSON.stringify(ratios))
      console.log(`ok ${colorScheme} contrast: chip ${ratios.chip.toFixed(2)}:1, history ${ratios.history.toFixed(2)}:1`)
    }
    const remove = strip.getByRole('button', { name: 'Remove ' + names[1] + ' from recent tabs', exact: true })
    const hit = await remove.boundingBox()
    assert.deepEqual([hit.width, hit.height], [24, 24])
    const firstWrite = writes.length
    await remove.click()
    await chip(names[1]).waitFor({ state: 'detached' })
    assert.equal(await strip.evaluate(el => el.contains(document.activeElement)), false)
    assert.equal(await row('%2').getAttribute('aria-current'), 'page')
    assert.deepEqual(writes.slice(firstWrite).filter(write => write.path !== '/mobile/api/prefs'), [])
    assert.ok(writes.filter(write => write.path === '/mobile/api/prefs').every(write => !/recentTabs|recentStrip/.test(write.body)))
    console.log('ok remove only changes the device list and preserves sidebar selection')

    await bar.locator('button').last().focus()
    await page.keyboard.press('Tab')
    assert.equal(await focused(chip(names[2])), true)
    await page.keyboard.press('Tab')
    assert.equal(await strip.evaluate(el => el.contains(document.activeElement)), false)
    await page.keyboard.press('Shift+Tab')
    assert.equal(await focused(chip(names[2])), true)
    await page.keyboard.press('ArrowLeft')
    assert.equal(await focused(chip(names[0])), true)
    await page.keyboard.press('ArrowRight')
    assert.equal(await focused(chip(names[2])), true)
    await page.keyboard.press('End')
    assert.equal(await focused(chip(names[0])), true)
    await page.keyboard.press('Home')
    await page.keyboard.press('Enter')
    await current(names[2])
    await page.keyboard.press('Shift+Delete')
    assert.deepEqual(await labels(), [names[2], names[0]])
    await page.keyboard.press('Delete')
    assert.equal(await focused(chip(names[0])), true)
    assert.deepEqual(await labels(), [names[0]])
    await page.keyboard.press('Backspace')
    assert.equal(await focused(toggle), true)
    await strip.getByText('No recent tabs yet. A tab you open shows here.', { exact: true }).waitFor()
    console.log('ok one toolbar tab stop, arrows and endpoints, Enter, Delete, Backspace, and empty state')

    await row('%4').click()
    await current(names[3])
    assert.equal(await chip(names[3]).locator('.recent-name').evaluate(el => el.scrollWidth > el.clientWidth), true)
    await row('%1').click()
    await current(names[0])
    // The focused chip's pane closes elsewhere: focus moves to the chip that remains, not to the page.
    await chip(names[3]).focus()
    setLive(panes.slice(0, 3))
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
    await chip(names[3]).waitFor({ state: 'detached' })
    assert.deepEqual(await labels(), [names[0]])
    assert.equal(await focused(chip(names[0])), true, 'focus stays in the strip when the focused pane closes elsewhere')
    console.log('ok a closed pane disappears and a long title truncates')

    for (const [screen, header] of [['Home', '.home-head'], ['Files', '.fx-places-head'], ['Share', '.sh-head']]) {
      await rail.getByRole('button', { name: new RegExp('^' + screen) }).click()
      await page.locator(header).getByRole('group', { name: 'History' }).waitFor()
      assert.equal(await page.locator('.history-buttons:visible').count(), 1)
      assert.equal(await page.locator('#recent-tabs').count(), 0)
    }
    await rail.getByRole('button', { name: 'Chats', exact: true }).click()
    await page.setViewportSize({ width: 900, height: 700 })
    await bar.waitFor()
    const measure = () => bar.evaluate(el => [el.scrollWidth, el.clientWidth])
    const sidebarOnly = await measure()
    assert.equal(sidebarOnly[0], sidebarOnly[1], String(sidebarOnly))
    await bar.locator('.inbox-toggle').click()
    await page.locator('.inbox').waitFor()
    const both = await measure()
    assert.equal(both[0], both[1], String(both))
    // The Sessions resize handle can leave the workspace about 100 px wide: every bar button stays inside the bar and clickable.
    for (const width of [160, 96]) {
      const outside = await page.evaluate(wide => {
        const workspace = document.querySelector('.workspace')
        workspace.style.flex = 'none'; workspace.style.width = wide + 'px'
        const barEl = workspace.querySelector('.workspace-bar'), box = barEl.getBoundingClientRect()
        const bad = [...barEl.querySelectorAll('button')].filter(button => {
          const b = button.getBoundingClientRect()
          const hit = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2)
          return b.left < box.left - 0.5 || b.right > box.right + 0.5 || !hit || !button.contains(hit)
        }).map(button => button.getAttribute('aria-label') || button.title)
        workspace.style.flex = ''; workspace.style.width = ''
        return bad
      }, width)
      assert.deepEqual(outside, [], `${width}px workspace: buttons outside the bar or covered`)
    }
    const usable = label => usableBar(page, label)
    const push = (name, panel, key, times) => pushGrip(page, name, panel, key, times)
    const sessionsGrip = await push('Resize Sessions', '.sidebar', 'Shift+ArrowRight', 12)
    await usable('Sessions at its widest, 900px window, inbox open')
    const inboxGrip = await push('Resize Needs you', '.inbox', 'Shift+ArrowLeft', 12)
    await usable('Needs you at its widest too')
    // Widths saved on a wide window, then a smaller window: the panels give way.
    await page.setViewportSize({ width: 1700, height: 700 })
    await push('Resize Sessions', '.sidebar', 'Shift+ArrowRight', 12)
    await push('Resize Needs you', '.inbox', 'Shift+ArrowLeft', 12)
    assert.ok(await page.locator('.sidebar').evaluate(el => el.getBoundingClientRect().width) > 500, 'the wide window allows a wide sidebar')
    await page.setViewportSize({ width: 900, height: 700 })
    await usable('wide saved panels in a 900px window')
    for (const grip of [sessionsGrip, inboxGrip]) { await grip.focus(); await page.keyboard.press('Enter') }
    await page.waitForFunction(() => Math.round(document.querySelector('.sidebar').getBoundingClientRect().width) === 248, null, { polling: 50 })
    await row('%2').click()
    await current(names[1])
    await row('%3').click()
    await current(names[2])
    assert.equal(await strip.evaluate(el => el.scrollWidth > el.clientWidth), true)
    const inView = locator => locator.evaluate(button => {
      const bounds = button.getBoundingClientRect()
      const viewport = button.closest('.recent-tabs').getBoundingClientRect()
      return bounds.left >= viewport.left - 1 && bounds.right <= viewport.right + 1
    })
    await row('%1').click()
    await current(names[0])
    assert.equal(await inView(chip(names[0])), true, 'selection comes into view')
    await chip(names[0]).focus()
    await page.keyboard.press('Home')
    assert.equal(await inView(chip(names[2])), true, 'keyboard focus comes into view')
    await page.keyboard.press('End')
    await page.keyboard.press('Delete')
    assert.equal(await focused(chip(names[1])), true, 'deleting the last chip focuses the preceding chip')
    await rail.getByRole('button', { name: 'Files', exact: true }).click()
    const filesHead = page.locator('.fx-places-head')
    await filesHead.waitFor()
    assert.equal(await filesHead.evaluate(el => el.scrollWidth <= el.clientWidth), true)
    assert.equal(await page.getByRole('button', { name: 'Previous folder', exact: true }).getAttribute('title'), 'Previous folder (Alt+←)')
    assert.equal(await page.getByRole('button', { name: 'Next folder', exact: true }).getAttribute('title'), 'Next folder (Alt+→)')
    console.log(`ok wide Home, Files and Share. 900px bar scroll/client: ${sidebarOnly.join('/')} sidebar, ${both.join('/')} with inbox`)
    assert.deepEqual(errors, [])
  } finally {
    await context.close()
  }
}

// The real resize controls, pushed to their limit: the workspace keeps 320 px and every bar button stays clickable.
const barState = page => page.evaluate(() => {
  const workspace = document.querySelector('.workspace'), barEl = workspace.querySelector('.workspace-bar'), box = barEl.getBoundingClientRect()
  const bad = [...barEl.querySelectorAll('button')].filter(button => {
    const b = button.getBoundingClientRect()
    const hit = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2)
    return b.left < box.left - 0.5 || b.right > box.right + 0.5 || !hit || !button.contains(hit)
  }).map(button => button.getAttribute('aria-label') || button.title)
  return { width: Math.round(workspace.getBoundingClientRect().width), bad }
})
async function usableBar(page, label, minWidth = 320) {
  await panelGripsReady(page)
  const state = await barState(page)
  assert.ok(state.width >= minWidth, `${label}: workspace is ${state.width}px`)
  assert.deepEqual(state.bad, [], `${label}: buttons outside the bar or covered`)
}
async function pushGrip(page, name, panel, key, times) {
  const grip = page.getByRole('separator', { name, exact: true })
  await grip.focus()
  for (let i = 0; i < times; i++) {
    await page.keyboard.press(key)
    // The next step reads the measured panel: wait until the handle has caught up with the layout.
    await page.waitForFunction(([label, selector]) => {
      const handle = document.querySelector(`[role="separator"][aria-label="${label}"]`), target = document.querySelector(selector)
      return handle && target && Number(handle.getAttribute('aria-valuenow')) === Math.round(target.getBoundingClientRect().width)
    }, [name, panel], { polling: 50 })
  }
  return grip
}
const SIDE_PANELS = { 'Resize Sessions': '.sidebar', 'Resize Needs you': '.inbox', 'Resize Status': '.l-status', 'Resize Waiting on you': '.l-waiting' }

// The grid layouts: widen every side column on a wide window, then make the window small. The History and layout
// buttons live in the workspace bar, so the workspace must keep its room in every layout.
async function gridLayouts(browser) {
  for (const layout of ['vscode', 'status', 'islands', 'zed']) {
    const context = await browser.newContext({ viewport: { width: 1700, height: 700 }, serviceWorkers: 'block' })
    try {
      const { page, errors } = await setup(context, { saved: { look: { layout, surface: 'flat', backdrop: 'ember' }, layout: { desktop: { sidebar: true, inbox: true } } } })
      await page.goto(chatUrl)
      await page.locator('.app-shell[data-grid] .workspace-bar .history-buttons').waitFor()
      await page.locator('.inbox').waitFor()
      await panelGripsReady(page)
      const grips = await page.locator('.panel-edge.vertical').evaluateAll(edges => edges.map(edge => ({
        name: edge.querySelector('[role="separator"]').getAttribute('aria-label'), key: edge.classList.contains('edge-right') ? 'Shift+ArrowRight' : 'Shift+ArrowLeft',
      })))
      assert.ok(grips.some(grip => grip.name === 'Resize Sessions') && grips.some(grip => grip.name === 'Resize Needs you'), `${layout}: ${JSON.stringify(grips)}`)
      for (const grip of grips) await pushGrip(page, grip.name, SIDE_PANELS[grip.name], grip.key, 12)
      assert.ok(await page.locator('.sidebar').evaluate(el => el.getBoundingClientRect().width) > 500, `${layout}: the wide window allows a wide sidebar`)
      await usableBar(page, `${layout}: side columns at their widest, 1700px window`)
      await page.setViewportSize({ width: 900, height: 700 })
      // With three 180px floors and the rail, Status must also scale the chat. Rounded columns leave it 315px.
      const narrowMin = layout === 'status' ? 315 : 320
      await usableBar(page, `${layout}: wide saved columns in a 900px window`, narrowMin)
      for (const grip of grips) await pushGrip(page, grip.name, SIDE_PANELS[grip.name], grip.key, 3)
      await usableBar(page, `${layout}: resize keys at the limit in a 900px window`, narrowMin)
      assert.deepEqual(errors, [])
    } finally {
      await context.close()
    }
  }
  console.log('ok VS Code, Status, Islands and Zed layouts keep a usable workspace bar after wide side columns')
}

const customA = {
  id: 'fit-left', name: 'Three panels left',
  panels: ['sessions', 'status', 'waiting', 'chat', 'agents'],
  grid: { columns: ['sessions', 'status', 'waiting', 'chat'].map(main => ({ main })) },
}
const customB = {
  id: 'fit-right', name: 'Panels on both sides',
  panels: [...customA.panels, 'activity'],
  grid: { columns: ['activity', 'sessions', 'chat', 'status', 'waiting'].map(main => ({ main })) },
  style: { gap: 12, radius: 8 },
}
const selectors = { Sessions: '.sidebar', Status: '.l-status', 'Waiting on you': '.l-waiting', 'Needs you': '.inbox' }

// PanelHandles measures after a resize or a panel toggle. Wait for the overlay to match the new panel edges.
const panelGripsReady = page => page.waitForFunction(selectors => {
  const shell = document.querySelector('.app-shell')
  const style = getComputedStyle(shell)
  const gapX = parseFloat(style.columnGap) || 0, gapY = parseFloat(style.rowGap) || 0
  return Object.entries(selectors).every(([name, selector]) => {
    const panel = shell.querySelector(`:scope > ${selector}`)
    const grip = shell.querySelector(`.panel-grip[aria-label="Resize ${name}"]`)
    if (!panel || getComputedStyle(panel).display === 'none') return !grip
    if (!grip) return false
    const { left, right, top, bottom } = panel.getBoundingClientRect()
    const box = grip.getBoundingClientRect()
    const edge = grip.parentElement.classList
    const near = (actual, expected) => Math.abs(actual - expected) < 0.5
    if (edge.contains('vertical')) {
      const x = edge.contains('edge-right') ? right + gapX / 2 : left - gapX / 2
      return near((box.left + box.right) / 2, x) && near(box.top, top) && near(box.bottom, bottom)
    }
    const y = edge.contains('edge-bottom') ? bottom + gapY / 2 : top - gapY / 2
    return near((box.top + box.bottom) / 2, y) && near(box.left, left) && near(box.right, right)
  })
}, selectors)

const outsideShell = page => page.locator('.app-shell > *').evaluateAll(children => children.flatMap(child => {
  if (getComputedStyle(child).display === 'none') return []
  const { left, right } = child.getBoundingClientRect()
  return left < -0.5 || right > document.documentElement.clientWidth + 0.5 ? [{ element: child.className, left, right }] : []
}))

// A valid custom column under 180 px (the manifest allows it): it must still resize when the window has room.
const customNarrow = { ...customA, id: 'fit-narrow', name: 'Fit narrow', grid: { columns: [{ main: 'sessions', width: 220 }, { main: 'chat' }, { main: 'status', width: 160 }, { main: 'waiting', width: 170 }] } }
const wideSizes = { sessions: 640, status: 640, waiting: 640, inbox: 640 }
const savedPanelSizes = page => page.evaluate(key => JSON.parse(localStorage.getItem(key)).panelSizes, prefKey)
const widthOf = panel => panel.evaluate(el => el.getBoundingClientRect().width)
const gripFor = (page, name) => page.getByRole('separator', { name: `Resize ${name}`, exact: true })
async function gripPoint(grip) {
  const { x, y, width, height } = await grip.boundingBox()
  const vertical = await grip.getAttribute('aria-orientation') === 'vertical'
  return [x + width * (vertical ? 0.5 : 0.6), y + height * (vertical ? 0.6 : 0.5)]
}

async function fitCase(browser, { layout, custom, width, sizes, overlay }, run) {
  const context = await browser.newContext({ viewport: { width, height: 700 }, serviceWorkers: 'block' })
  try {
    const { page, errors } = await setup(context, { saved: {
      look: { layout, surface: 'flat', backdrop: 'ember', custom },
      layout: { desktop: { sidebar: true, inbox: true } },
      panelSizes: sizes ? { [layout]: sizes } : {},
    }, layouts: [customA, customB, customNarrow] })
    if (overlay) await page.addInitScript(({ left, right }) => {
      const mock = Object.assign(new EventTarget(), { visible: true, left, right })
      mock.getTitlebarAreaRect = () => new DOMRect(mock.left, 0, document.documentElement.clientWidth - mock.left - mock.right, 38)
      Object.defineProperty(navigator, 'windowControlsOverlay', { value: mock })
    }, overlay)
    await page.goto(chatUrl)
    await page.locator('.workspace-bar').waitFor()
    await panelGripsReady(page)
    await run(page)
    assert.deepEqual(errors, [])
  } finally {
    await context.close()
  }
}

async function fitTitlebar(browser, check) {
  for (const [layout, right, sizes, viewport = 900] of [
    ['classic', 180, { sessions: 640 }], ['classic', 140, wideSizes], ['status', 140, wideSizes],
    // Default widths: the 240 px inbox is narrower than the clearance, so the column must grow.
    ['status', 180, undefined], ['islands', 180, undefined, 1024], ['vscode', 180, undefined], ['classic', 180, undefined],
    ['custom:fit-left', 180, undefined], ['status', 180, { inbox: 200 }],
  ]) {
    await fitCase(browser, { layout, custom: layout === 'custom:fit-left' ? customA : undefined, width: viewport, sizes, overlay: { left: 0, right } }, async page => {
      // Headless Chromium cannot set the titlebar env values. Apply the real stylesheet's overlay rules,
      // then supply the root value that env(titlebar-area-*) would have given them.
      await page.evaluate(right => {
        for (const sheet of document.styleSheets) {
          for (const rule of sheet.cssRules) {
            if (rule instanceof CSSMediaRule && rule.conditionText === '(display-mode: window-controls-overlay)') rule.media.mediaText = 'all'
          }
        }
        document.documentElement.style.setProperty('--titlebar-right', right + 'px')
      }, right)
      const inbox = page.locator('.inbox')
      const close = inbox.getByRole('button', { name: /^Hide Needs you/ })
      await inbox.and(page.locator('[data-wco="r"]')).waitFor()
      const label = `${layout} ${viewport}px, ${right}px right overlay${sizes ? ', saved ' + JSON.stringify(sizes) : ', default widths'}`
      await check(`${label}: inbox width keeps the header clear`, async () => {
        // 180 px of the inbox stay left of the controls, whatever its saved or default width is.
        const left = await inbox.evaluate(el => el.getBoundingClientRect().left)
        assert.ok(left <= viewport - right - 180 + 0.5, `inbox starts at x=${left}, needs x<=${viewport - right - 180}`)
        assert.deepEqual(await outsideShell(page), [])
      })
      await check(`${label}: native overlay starts after the inbox close button`, async () => {
        const edge = await close.evaluate(el => el.getBoundingClientRect().right)
        assert.ok(edge <= viewport - right, `close button right edge x=${edge}, overlay starts at x=${viewport - right}`)
      })
      await check(`${label}: resize inputs keep the close button clear`, async () => {
        const grip = gripFor(page, 'Needs you')
        for (const key of ['ArrowRight', 'Shift+ArrowRight', 'ArrowLeft', 'ArrowRight', 'ArrowRight']) {
          await grip.press(key)
          await panelGripsReady(page)
          const edge = await close.evaluate(el => el.getBoundingClientRect().right)
          assert.ok(edge <= viewport - right, `after ${key}: close button right edge x=${edge}, overlay starts at x=${viewport - right}`)
          assert.deepEqual(await outsideShell(page), [])
        }
        const [x, y] = await gripPoint(grip)
        await page.mouse.move(x, y)
        await page.mouse.down()
        try {
          await page.mouse.move(x + 120, y)
          const edge = await close.evaluate(el => el.getBoundingClientRect().right)
          assert.ok(edge <= viewport - right, `during a drag: close button right edge x=${edge}`)
        } finally { await page.mouse.up() }
        await panelGripsReady(page)
        const edge = await close.evaluate(el => el.getBoundingClientRect().right)
        assert.ok(edge <= viewport - right, `after a drag: close button right edge x=${edge}`)
      })
      if (process.env.SHOTS && layout === 'classic' && right === 180) {
        await page.screenshot({ path: path.join(process.env.SHOTS, 'round6-classic-overlay-900.png') })
      }
      await check(`${label}: inbox close takes a real click`, async () => {
        await close.click({ timeout: 1500 })
        await inbox.waitFor({ state: 'hidden' })
      })
      if (layout === 'status') await check(`${label}: with the inbox closed, the Status column takes the clearance`, async () => {
        const status = page.locator('.l-status')
        await status.and(page.locator('[data-wco="r"]')).waitFor()
        const left = await status.evaluate(el => el.getBoundingClientRect().left)
        assert.ok(left <= viewport - right - 180 + 0.5, `Status starts at x=${left}, needs x<=${viewport - right - 180}`)
        assert.deepEqual(await outsideShell(page), [])
      })
    })
  }
  await fitCase(browser, { layout: 'custom:fit-right', custom: customB, width: 900, sizes: wideSizes, overlay: { left: 220, right: 0 } }, async page => {
    const sidebar = page.locator('.sidebar')
    const left = await sidebar.evaluate(el => el.getBoundingClientRect().left)
    assert.equal(left, 72, 'shell padding, rail and gap precede Sessions')
    await check('custom:fit-right: left controls keep the first side column wide enough', async () => {
      const width = await widthOf(sidebar)
      const hard = 220 - left + 180
      assert.ok(width >= hard, `rendered Sessions is ${width}px, needs ${hard}px`)
    })
    await page.evaluate(() => {
      const overlay = navigator.windowControlsOverlay
      overlay.left = 260
      overlay.dispatchEvent(new Event('geometrychange'))
    })
    await check('custom:fit-right: geometrychange updates the left clearance', async () => {
      const hard = 260 - left + 180
      const width = await widthOf(sidebar)
      assert.ok(width >= hard, `rendered Sessions is ${width}px, needs ${hard}px`)
    })
  })
}

async function fitResizes(browser, check) {
  const snapshot = (page, panel, key) => page.locator('.app-shell').evaluate((shell, { panel, key, prefKey }) => {
    const size = shell.querySelector(panel).getBoundingClientRect()
    return {
      rendered: key === 'top' || key === 'bottom' ? size.height : size.width,
      inline: shell.style.getPropertyValue(`--l${key === 'top' || key === 'bottom' ? 'h' : 'w'}-${key}`),
      saved: JSON.parse(localStorage.getItem(prefKey)).panelSizes,
    }
  }, { panel, key, prefKey })

  for (const [layout, width, sizes, custom, name, key] of [
    ['custom:fit-left', 900, wideSizes, customA, 'Waiting on you', 'waiting'],
    ['classic', 1700, { sessions: 432 }, undefined, 'Sessions', 'sessions'],
    ['classic', 1700, undefined, undefined, 'Sessions', 'sessions'],
    ['islands', 1280, { top: 140 }, undefined, 'Waiting on you', 'top'],
    ['vscode', 1280, { bottom: 170 }, undefined, 'Waiting on you', 'bottom'],
  ]) {
    await fitCase(browser, { layout, width, sizes, custom }, async page => {
      const grip = gripFor(page, name), panel = selectors[name]
      const before = await snapshot(page, panel, key)
      const label = `${layout} ${width}px, ${key} ${sizes ? 'saved' : 'default'}`
      await check(`${label}: grip click without movement keeps size and prefs`, async () => {
        await page.mouse.click(...await gripPoint(grip))
        assert.deepEqual(await snapshot(page, panel, key), before)
      })
      if (key === 'top' || key === 'bottom') {
        await check(`${label}: edge row resizes in the requested direction`, async () => {
          if (key === 'bottom') {
            const atLimit = await snapshot(page, panel, key)
            await grip.press('ArrowUp')
            assert.deepEqual(await snapshot(page, panel, key), atLimit, 'height cap preserves the saved value')
          }
          await grip.press(key === 'top' ? 'ArrowUp' : 'ArrowDown')
          const after = await snapshot(page, panel, key)
          assert.ok(after.rendered < before.rendered, `${before.rendered}px -> ${after.rendered}px`)
          assert.equal(after.saved[layout][key], after.rendered)
        })
      }
    })
  }
  await fitCase(browser, { layout: 'status', width: 900, sizes: wideSizes }, async page => {
    const before = await snapshot(page, '.l-status', 'status')
    assert.ok(before.rendered < WIDTH.min)
    await check('status 900px: shrink key below the floor keeps size and prefs', async () => {
      await gripFor(page, 'Status').press('ArrowRight')
      assert.deepEqual(await snapshot(page, '.l-status', 'status'), before)
    })
  })
  for (const [name, panel, key, width] of [['Status', '.l-status', 'status', 160], ['Waiting on you', '.l-waiting', 'waiting', 170]]) {
    await fitCase(browser, { layout: 'custom:fit-narrow', custom: customNarrow, width: 1500 }, async page => {
      const grip = gripFor(page, name)
      const before = await snapshot(page, panel, key)
      assert.equal(before.rendered, width)
      await check(`custom:fit-narrow 1500px: a shrink key does not change the ${width}px ${name} column`, async () => {
        await grip.press('ArrowRight')
        assert.deepEqual(await snapshot(page, panel, key), before)
      })
      await check(`custom:fit-narrow 1500px: a grow key widens the ${width}px ${name} column`, async () => {
        await grip.press('ArrowLeft')
        const after = await snapshot(page, panel, key)
        assert.equal(after.rendered, width + 16)
        assert.equal(after.saved['custom:fit-narrow'][key], width + 16)
      })
      await panelGripsReady(page)
      await check(`custom:fit-narrow 1500px: a drag widens the ${name} column past 180px`, async () => {
        const [x, y] = await gripPoint(grip)
        await page.mouse.move(x, y)
        await page.mouse.down()
        try { await page.mouse.move(x - 60, y) } finally { await page.mouse.up() }
        const after = await snapshot(page, panel, key)
        assert.equal(after.rendered, width + 76)
        assert.equal(after.saved['custom:fit-narrow'][key], width + 76)
      })
    })
  }
  for (const input of ['keyboard', 'pointer']) {
    await fitCase(browser, { layout: 'classic', width: 1100, sizes: { sessions: 640 } }, async page => {
      const grip = gripFor(page, 'Sessions')
      const before = await snapshot(page, '.sidebar', 'sessions')
      assert.ok(before.rendered > WIDTH.min && before.rendered < 640)
      if (input === 'keyboard') {
        await check('classic 1100px: capped grow key keeps saved 640px', async () => {
          await grip.press('ArrowRight')
          assert.deepEqual(await snapshot(page, '.sidebar', 'sessions'), before)
        })
      } else {
        await check('classic 1100px: a drag back to the start restores the inline width', async () => {
          const [x, y] = await gripPoint(grip)
          await page.mouse.move(x, y)
          await page.mouse.down()
          try {
            await page.mouse.move(x - 32, y)
            assert.ok(await widthOf(page.locator('.sidebar')) < before.rendered)
            await page.mouse.move(x, y)
          } finally {
            await page.mouse.up()
          }
          assert.deepEqual(await snapshot(page, '.sidebar', 'sessions'), before)
        })
      }
      await panelGripsReady(page)
      await check(`classic 1100px: capped panel shrinks after ${input} input`, async () => {
        const start = await snapshot(page, '.sidebar', 'sessions')
        if (input === 'keyboard') {
          await grip.press('Shift+ArrowLeft')
        } else {
          const [x, y] = await gripPoint(grip)
          await page.mouse.move(x, y)
          await page.mouse.down()
          try { await page.mouse.move(x - 32, y) } finally { await page.mouse.up() }
        }
        const after = await snapshot(page, '.sidebar', 'sessions')
        assert.ok(after.rendered < start.rendered, `${start.rendered}px -> ${after.rendered}px`)
        assert.equal(after.saved.classic.sessions, after.rendered)
      })
    })
  }
}

async function fitLayouts(browser) {
  const failures = []
  let cases = 0
  const check = async (label, run) => {
    try { await run() } catch (error) {
      failures.push(label)
      console.error(`FAIL ${label}\n${error.message.trim()}`)
    }
  }
  for (const [layout, labels, custom, surface = 'flat'] of [
    ['classic', ['Sessions']], ['status', ['Sessions', 'Status']], ['islands', ['Sessions', 'Waiting on you']],
    ['vscode', ['Sessions', 'Waiting on you']], ['zed', ['Sessions']],
    ['custom:fit-left', ['Sessions', 'Status', 'Waiting on you'], customA],
    ['custom:fit-right', ['Sessions', 'Status', 'Waiting on you'], customB],
    ['classic', ['Sessions'], undefined, 'glass'],
    ['status', ['Sessions', 'Status'], undefined, 'glass'],
    ['custom:fit-left', ['Sessions', 'Status', 'Waiting on you'], customA, 'glass'],
  ]) {
    for (const oversized of [false, true]) {
      const context = await browser.newContext({ viewport: { width: 900, height: 700 }, serviceWorkers: 'block' })
      try {
        const saved = {
          look: { layout, surface, backdrop: 'ember', custom },
          layout: { desktop: { sidebar: true, inbox: true } },
          panelSizes: oversized ? { [layout]: wideSizes } : {},
        }
        const { page, errors } = await setup(context, { saved, layouts: [customA, customB] })
        const checkFirstFrame = layout === 'classic' && surface === 'glass' && oversized
        if (checkFirstFrame) await page.addInitScript(() => {
          const record = () => {
            const workspace = document.querySelector('.app-shell > .workspace')
            if (!workspace) requestAnimationFrame(record)
            else window.firstWorkspaceWidth = workspace.getBoundingClientRect().width
          }
          requestAnimationFrame(record)
        })
        await page.goto(chatUrl)
        await page.locator(custom ? '.app-shell[data-layout="custom"] .workspace-bar' : '.workspace-bar').waitFor()
        const sidebar = page.locator('.workspace-bar button[aria-label^="Sidebar"]')
        const inbox = page.locator('.inbox'), inboxToggle = page.locator('.workspace-bar .inbox-toggle')
        await inbox.waitFor()
        if (checkFirstFrame) await check('classic glass 900px, saved 640px: first workspace frame gets its minimum', async () => {
          await page.waitForFunction(() => window.firstWorkspaceWidth !== undefined)
          const width = await page.evaluate(() => window.firstWorkspaceWidth)
          assert.ok(width >= CHAT_MIN - 0.5, `first frame workspace is ${width}px`)
          if (process.env.SHOTS) await page.screenshot({ path: path.join(process.env.SHOTS, 'round6-classic-glass-900.png') })
        })
        for (const width of oversized ? [900] : [900, 1024, 1280]) {
          if (page.viewportSize().width !== width) {
            await page.setViewportSize({ width, height: 700 })
            await page.waitForFunction(width => document.documentElement.clientWidth === width, width)
          }
          for (const open of [true, false]) {
            if (open !== await inbox.isVisible()) await inboxToggle.click({ timeout: 1500 })
            await inbox.waitFor({ state: open ? 'visible' : 'hidden' })
            await panelGripsReady(page)
            const label = `${layout} ${surface} ${width}px, inbox ${open ? 'open' : 'closed'}${oversized ? ', saved 640px' : ''}`
            cases += 1
            await check(`${label}: shell bounds`, async () => assert.deepEqual(await outsideShell(page), []))
            await check(`${label}: workspace gets its minimum or every side is at its floor`, async () => {
              const workspace = await widthOf(page.locator('.workspace'))
              const sides = await page.locator('.panel-edge.vertical .panel-grip').evaluateAll((grips, selectors) =>
                Object.fromEntries(grips.map(grip => {
                  const name = grip.getAttribute('aria-label').slice('Resize '.length)
                  return [name, document.querySelector(selectors[name]).getBoundingClientRect().width]
                })), selectors)
              assert.ok(workspace >= CHAT_MIN - 0.5 || Object.values(sides).every(width => width <= WIDTH.min + 0.5),
                `workspace is ${workspace}px, side widths ${JSON.stringify(sides)}`)
            })
            if (process.env.SHOTS && !oversized && open && ((custom === customA && width === 900) || (custom === customB && width === 1280))) {
              await page.screenshot({ path: path.join(process.env.SHOTS, `round6-${custom.id}-${surface}-${width}.png`) })
            }
            await check(`${label}: rail width`, async () => {
              // An icon-bar layout (data-activity) has the narrow rail.
              const narrow = await page.locator('.app-shell').evaluate(el => el.hasAttribute('data-activity'))
              assert.equal(await page.locator('.app-rail').evaluate(el => el.getBoundingClientRect().width), narrow ? RAIL_NARROW : RAIL_WIDTH)
            })
            await check(`${label}: toolbar hit targets`, async () => {
              assert.ok(await sidebar.isVisible())
              assert.ok(await page.locator('.workspace-bar .layout-switch button').count())
              assert.ok(await page.locator('.workspace-bar .panel-tools button').count())
              const off = await page.locator('.workspace-bar button').evaluateAll(buttons => buttons.filter(button => {
                const { left, right, top, bottom } = button.getBoundingClientRect()
                const hit = document.elementFromPoint((left + right) / 2, (top + bottom) / 2)
                return left < -0.5 || right > document.documentElement.clientWidth + 0.5 || !button.contains(hit)
              }).map(button => button.getAttribute('aria-label') || button.title))
              assert.deepEqual(off, [])
            })
            for (const name of open ? [...labels, 'Needs you'] : labels) {
              const panel = page.locator(selectors[name])
              const close = page.locator(`.panel-close[aria-label="Close ${name}"]`)
              const reopen = name === 'Sessions' ? sidebar : name === 'Needs you' ? inboxToggle : page.locator(`.panel-reopen[title="Open ${name}"]`)
              await panel.waitFor()
              await check(`${label}: Close ${name}`, async () => {
                await close.click({ timeout: 1500 })
                await panel.waitFor({ state: 'hidden', timeout: 1500 })
                await reopen.click({ timeout: 1500 })
                await panel.waitFor({ timeout: 1500 })
              })
            }
            if (open) {
              await check(`${label}: inbox header close`, async () => {
                await inbox.getByRole('button', { name: /^Hide Needs you/ }).click({ timeout: 1500 })
                await inbox.waitFor({ state: 'hidden', timeout: 1500 })
                await inboxToggle.click({ timeout: 1500 })
                await inbox.waitFor({ timeout: 1500 })
              })
            }
          }
        }
        if (oversized) {
          await check(`${layout} ${surface}: fit preserves saved sizes`, async () => assert.deepEqual(
            await savedPanelSizes(page), saved.panelSizes))
          await page.setViewportSize({ width: 3300, height: 700 })
          if (!await inbox.isVisible()) await inboxToggle.click({ timeout: 1500 })
          const columns = custom || layout === 'status' ? [...labels, 'Needs you'] : ['Sessions', 'Needs you']
          await check(`${layout} ${surface}: saved widths return at 3300px`, () => page.waitForFunction(selectors =>
            selectors.every(selector => document.querySelector(selector)?.getBoundingClientRect().width === 640),
          columns.map(name => selectors[name]), { timeout: 1500 }))
        }
        if (!oversized && custom === customA) {
          await page.setViewportSize({ width: 900, height: 700 })
          if (!await inbox.isVisible()) await inboxToggle.click({ timeout: 1500 })
          await panelGripsReady(page)
          const grip = page.getByRole('separator', { name: 'Resize Waiting on you', exact: true })
          await check('custom:fit-left 900px: live pointer drag and release keep the shell inside', async () => {
            await grip.waitFor()
            const { x, y, width, height } = await grip.boundingBox()
            await page.mouse.move(x + width / 2, y + height * 0.6)
            await page.mouse.down()
            try {
              await page.mouse.move(x + width / 2 + 32, y + height * 0.6)
              assert.deepEqual(await outsideShell(page), [])
            } finally {
              await page.mouse.up()
            }
            assert.deepEqual(await outsideShell(page), [])
          })
          await check('custom:fit-left 900px: arrow key keeps the shell inside', async () => {
            await grip.press('Enter')
            await grip.press('ArrowRight')
            assert.deepEqual(await outsideShell(page), [])
          })
        }
        assert.deepEqual(errors, [])
      } finally {
        await context.close()
      }
    }
  }
  await fitTitlebar(browser, check)
  await fitResizes(browser, check)
  console.log(`Panel fit: ${cases} layout cases, ${failures.length} failed checks`)
  assert.deepEqual(failures, [])
}

async function compactShells(browser) {
  for (const width of [320, 1024]) {
    const context = await browser.newContext({ viewport: { width, height: 700 }, hasTouch: true, isMobile: true, serviceWorkers: 'block' })
    try {
      const saved = { panelSizes: { classic: { sessions: 640, inbox: 640 } }, layout: { desktop: { sidebar: true, inbox: true } } }
      const { page, errors } = await setup(context, { saved })
      await page.goto(chatUrl)
      const shell = page.locator(`.app-shell.${width === 320 ? 'phone-tabs' : 'tablet-shell'}`)
      await shell.locator('.chat-panel').waitFor()
      assert.deepEqual(await shell.evaluate(el => Array.from(el.style).filter(name => name.startsWith('--fit-'))), [])
      assert.equal(await page.locator('.panel-handles').count(), 0)
      assert.deepEqual(errors, [])
      if (process.env.SHOTS) await page.screenshot({ path: path.join(process.env.SHOTS, `round5-touch-${width}.png`) })
    } finally {
      await context.close()
    }
  }
  console.log('ok 320px phone and 1024px touch tablet have no side panel caps')
}

async function otherStates(browser) {
  const phone = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, serviceWorkers: 'block' })
  try {
    const { page, errors } = await setup(phone, { saved: { recentStrip: true, recentTabs: ['%2'] } })
    await page.goto(chatUrl)
    await page.locator('.chat-panel').waitFor()
    assert.equal(await page.locator('.history-buttons:visible, #recent-tabs, .recent-toggle').count(), 0)
    const tabs = page.locator('.phone-tabbar')
    for (const name of ['Home', 'Files', 'Share']) {
      if (name === 'Share') {
        await tabs.getByRole('button', { name: /^More/ }).click()
        await page.getByRole('menuitem', { name: 'Share', exact: true }).click()
      } else await tabs.getByRole('button', { name: new RegExp('^' + name) }).click()
      await page.locator({ Home: 'section.home', Files: '.xp', Share: 'section.share' }[name]).waitFor()
      assert.equal(await page.locator('.history-buttons:visible, #recent-tabs, .recent-toggle').count(), 0)
    }
    assert.deepEqual(errors, [])
    console.log('ok 390px phone has no desktop controls')
  } finally {
    await phone.close()
  }

  const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, serviceWorkers: 'block' })
  try {
    const { page, errors, setSessionsStatus } = await setup(context, { live: [], saved: { selected: null, recentTabs: 'old invalid value' } })
    await page.goto(origin + '/chat/')
    await page.locator('.home-blank').getByRole('heading', { name: 'Space for your next task.' }).waitFor()
    await page.locator('.home-blank').getByRole('group', { name: 'History' }).waitFor()
    setSessionsStatus(500)
    await page.reload()
    await page.locator('.home-blank').getByRole('heading', { name: 'Could not load sessions' }).waitFor()
    await page.locator('.home-blank').getByRole('group', { name: 'History' }).waitFor()
    assert.deepEqual(errors, [])
    console.log('ok wide Home empty and session error')
  } finally {
    await context.close()
  }
  const migrated = await browser.newContext({ viewport: { width: 1280, height: 800 }, serviceWorkers: 'block' })
  try {
    const { page, errors } = await setup(migrated, { saved: { recentStrip: true, recentTabs: 'bad stored value' } })
    await page.goto(chatUrl)
    await page.locator('.recent-open[aria-current="true"]').getByText(names[0], { exact: true }).waitFor()
    assert.deepEqual(await page.evaluate(key => JSON.parse(localStorage.getItem(key)).recentTabs, prefKey), ['%1'])
    assert.deepEqual(errors, [])
    console.log('ok non-array recent preference recovers on first record')
  } finally {
    await migrated.close()
  }
}

async function main() {
  const browser = await getBrowser({ local: true })
  try {
    await fitLayouts(browser)
    await compactShells(browser)
    await desktop(browser)
    await otherStates(browser)
    await gridLayouts(browser)
  } finally {
    await browser.close()
  }
}
main().catch(error => { console.error(error); process.exitCode = 1 })
