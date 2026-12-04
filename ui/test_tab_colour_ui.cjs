// Fixture-only regression: a tab's colour (tab menu › colour swatches, prefs.colors) shows on the tab itself, not only
// in the sidebar. Phone tab row (Chat.tsx) and desktop workspace tab row (App.tsx) both draw a dot after the name.
// The stacked case copies the reported phone screen: a stack row, a coordinator tab and a long name. At 320 px the open tab
// must still fit beside the stack switch, with its dot, coordinator mark and close button on screen (review of db6f78f0).
// The custom layouts use mid-grey backgrounds, where both fixed color sets fail: the dots must move to reach 3:1. Split
// layouts (a white page with a #555555 sidebar, a dark page with a light sidebar) have no one tone for all grounds: each
// ground gets its own (review of f6f80886). Each dot is measured on screen, against the pixels painted around it, in the
// tab row and the Sessions list, also on a hovered or picked row and on picked tabs. The chosen swatch of the session and tab menus keeps its fill, and
// a tick that reads, on hover and on keyboard focus.
const assert = require('node:assert/strict')
const http = require('node:http')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, serveLocal, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const COLOURS = { '%1': 'red', '%2': 'blue' }
// --tag-red and --tag-blue in App.css: a darker set for light themes, a lighter one for dark themes.
const RGB = { light: { red: 'rgb(206, 44, 49)', blue: 'rgb(13, 116, 206)' }, dark: { red: 'rgb(255, 149, 146)', blue: 'rgb(112, 184, 255)' } }

const panes = ['A long first tab name that has to shrink', 'Second', 'Third'].map((label, i) => ({
  id: '%' + (i + 1), tmux_session: '$1', label, pane_name: label, agent: 'claude', dir: '/srv/project',
  state: 'Idle', writable: true, thread: 't' + (i + 1), approval: null,
}))
const messages = Array.from({ length: 40 }, (_, i) => ({
  id: 'm' + i, role: i % 2 ? 'assistant' : 'user', text: `Message ${i}. Long enough to wrap and to make the chat scroll past the window.`, time: '2026-12-03T08:00:00Z',
}))
// The same three tabs in the stack "Parent of all", and a second stack; tab %1 is a coordinator, as on the reported screen.
const stacked = {
  sessions: [...panes.map(item => ({ ...item, group: 'parent', ...item.id === '%1' ? { coordinator: true } : {} })),
    { ...panes[2], id: '%4', label: 'Fix stuff', pane_name: 'Fix stuff', thread: 't4', group: 'fix' }],
  default_thread: 't1', groups: { $1: [{ id: 'parent', name: 'Parent of all', project: '' }, { id: 'fix', name: 'Fix stuff', project: '' }] },
}
const fixture = {
  'autonomy/review': emptyApiFixtures['autonomy/review'],
  sessions: { sessions: panes, default_thread: 't1' },
  chat: { messages, busy: false, thread: 't1', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null },
  footer: { observed: true, model: 'Claude', mode: 'default', notices: [] },
  'projects/marks': {}, 'projects/backlog': { text: '' },
  'work/board': { revision: 1, projects: [], items: [], stages: [] }, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, 'codex-runs': { pane: '%1', running: 0, runs: [] },
  undo: emptyApiFixtures.undo, 'browser/agents': { enabled: false, available: false, agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  usage: { claude: null, codex: null }, reminders: emptyApiFixtures.reminders,
  feedback: { ratings: {} }, subagents: { main: {}, agents: [], tasks: [] },
}

// A custom layout as the layout importer accepts it: text reaches 4.5:1 on bg and surface, nothing else is checked.
const greyLayout = (bg, text) => ({
  id: 'grey', name: 'Grey', panels: ['sessions', 'chat'], grid: { columns: [{ main: 'sessions', width: 240 }, { main: 'chat' }] },
  style: { gap: 8, radius: 10, surface: 'flat' },
  theme: { bg, surface: bg, text, muted: text, line: bg, accent: text, attention: text },
})
const custom = layout => ({ layout: 'custom:' + layout.id, surface: 'flat', backdrop: 'ember', custom: layout })
// The same, with a sidebar of its own. Hover defaults to line, so a selected row is a light (or dark) island in the sidebar.
const splitLayout = (bg, sidebar, text, line) => ({ ...greyLayout(bg, text), id: 'split', name: 'Split', theme: { ...greyLayout(bg, text).theme, sidebar, line } })
const SPLITS = [splitLayout('#ffffff', '#555555', '#000000', '#e0e0e0'), splitLayout('#ffffff', '#585858', '#000000', '#ffffff'), splitLayout('#111111', '#d0d0d0', '#ffffff', '#333333')]

const luminance = rgb => rgb.map(c => c / 255).map(c => c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4).reduce((sum, c, i) => sum + c * [0.2126, 0.7152, 0.0722][i], 0)
const ratio = (a, b) => { const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x); return (hi + 0.05) / (lo + 0.05) }
const rgbOf = value => value.replace(/^rgba?\(|\)$/g, '').split(/[\s,/]+/).slice(0, 3).map(Number)
// Colours as painted: a screenshot of the window, read back through a canvas. Points are [x, y] in CSS pixels.
async function pixels(page, points) {
  const png = (await page.screenshot({ scale: 'css', caret: 'hide' })).toString('base64')
  return page.evaluate(async ({ png, points }) => {
    const bitmap = await createImageBitmap(new Blob([Uint8Array.from(atob(png), c => c.charCodeAt(0))], { type: 'image/png' }))
    const canvas = new OffscreenCanvas(bitmap.width, bitmap.height), context = canvas.getContext('2d')
    context.drawImage(bitmap, 0, 0)
    return points.map(([x, y]) => [...context.getImageData(Math.floor(x), Math.floor(y), 1, 1).data].slice(0, 3))
  }, { png, points })
}
// Each visible dot that `selector` finds: its painted centre against the ground painted 3 px above and below it.
async function dotsOnScreen(page, selector) {
  const out = []
  const dots = page.locator(selector)
  for (let i = 0; i < await dots.count(); i++) {
    const dot = dots.nth(i)
    if (!await dot.isVisible()) continue
    await dot.evaluate(node => node.scrollIntoView({ block: 'nearest', inline: 'nearest' }))
    const box = await dot.boundingBox(), x = box.x + box.width / 2
    const [centre, above, below] = await pixels(page, [[x, box.y + box.height / 2], [x, box.y - 3], [x, box.y + box.height + 3]])
    const where = await dot.evaluate(node => node.closest('[data-pane]')?.dataset.pane ?? node.closest('.session-row, li')?.textContent.trim().slice(0, 24))
    out.push({ where, centre, above, below, contrast: Math.min(ratio(centre, above), ratio(centre, below)) })
  }
  return out
}
const assertDots = (label, dots) => {
  for (const dot of dots) assert.ok(dot.contrast >= 3, `${label}: the dot of ${dot.where} is ${dot.contrast.toFixed(2)}:1 (rgb ${dot.centre} on rgb ${dot.above} and rgb ${dot.below}), needs 3:1`)
}

async function openPage(page, origin, sessions, theme, colors = COLOURS, look, ready = '[role="tab"][data-pane="%1"]:visible') {
  page.setDefaultTimeout(10000)
  await page.routeWebSocket('**/*', socket => socket.close())
  const prefs = prefsStore({ prefs: { colors, theme, ...look && { look } } })
  await page.route('**/*', route => {
    const request = route.request(), url = new URL(request.url())
    if (url.origin !== origin) return route.abort()
    if (url.pathname.startsWith('/mobile/api/')) {
      const endpoint = url.pathname.slice('/mobile/api/'.length)
      if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
      if (endpoint === 'stream') return route.fulfill({ status: 204 })
      if (request.method() !== 'GET') return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: endpoint === 'sessions' ? sessions : fixture[endpoint] || {} })
    }
    return serveLocal(route)
  })
  await page.addInitScript(({ theme, look }) => {
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%1', theme, voiceOff: true, agentBubble: false, ...look && { look } }))
  }, { theme, look })
  await page.goto(`${origin}/chat/?session=%251`)
  await page.locator(ready).first().waitFor()
}

// What each tab shows: its dot, the dot's colour and box, the tab's box and its accessible name. dotsOnScreen measures the
// dot's contrast.
const readTabs = page => page.evaluate(() => [...document.querySelectorAll('[role="tab"][data-pane]')].filter(tab => tab.checkVisibility()).map(tab => {
  const dot = tab.querySelector('.tag-dot'), box = tab.getBoundingClientRect(), row = tab.closest('.workspace') ? 'workspace' : 'chat'
  const dotBox = dot?.getBoundingClientRect()
  // On screen: inside the visible part of the tab strip and of the window, so no scroll is needed to see it.
  const strip = tab.closest('.pane-tabs').getBoundingClientRect()
  const onScreen = node => { if (!node || !node.checkVisibility({ opacityProperty: true })) return null; const r = node.getBoundingClientRect(); return r.left >= Math.max(strip.left, 0) - 0.5 && r.right <= Math.min(strip.right, innerWidth) + 0.5 }
  const close = tab.nextElementSibling?.classList.contains('tab-close') ? tab.nextElementSibling : null
  // Every part of the tab ends inside its content box, so nothing runs under the close button (it covers the right padding).
  const contentRight = box.right - parseFloat(getComputedStyle(tab).paddingRight) + 0.5
  const overflow = [...tab.children].filter(node => node.getBoundingClientRect().width > 0 && node.getBoundingClientRect().right > contentRight).map(node => node.className.baseVal ?? node.className)
  // A "from" chip on the phone row shows at 50 px or more, or wraps out of sight in .tab-from (App.css). The name's text is
  // measured whole: a box even a fraction narrower shows an ellipsis. A name at its max-width is cut by design.
  const name = tab.querySelector('.pane-tab-name'), text = document.createRange(), wrap = tab.querySelector(':scope > .tab-from'), chip = tab.querySelector('.task-from')
  text.selectNodeContents(name)
  const contents = !wrap || getComputedStyle(wrap).display === 'contents'
  const from = chip && { room: (contents ? chip : wrap).getBoundingClientRect().width, width: chip.getBoundingClientRect().width,
    shown: contents || chip.getBoundingClientRect().top < wrap.getBoundingClientRect().bottom - 1 }
  return { id: tab.dataset.pane, row, label: tab.getAttribute('aria-label'), dot: dot ? getComputedStyle(dot).backgroundColor : null,
    overflow, nameWidth: name.getBoundingClientRect().width, from,
    nameCut: text.getBoundingClientRect().width > name.getBoundingClientRect().width + 0.01,
    nameLimited: name.getBoundingClientRect().width >= parseFloat(getComputedStyle(name).maxWidth) - 0.5,
    dotShown: onScreen(dot), markShown: onScreen(tab.querySelector('.tab-coordinator')), closeShown: onScreen(close),
    inside: dotBox ? dotBox.width >= 6 && dotBox.left >= box.left && dotBox.right <= box.right + 0.5 && dotBox.top >= box.top && dotBox.bottom <= box.bottom : null,
    exposed: dotBox ? tab.contains(document.elementFromPoint(dotBox.left + dotBox.width / 2, dotBox.top + dotBox.height / 2)) : null }
}))

async function main() {
  await fs.access(path.join(DIST, 'index.html'))
  const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml' }
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, 'http://127.0.0.1')
    try {
      if (req.method !== 'GET' || !url.pathname.startsWith('/chat/') || url.pathname === '/chat/sw.js') throw new Error()
      const file = path.resolve(DIST, url.pathname === '/chat/' ? 'index.html' : '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
      if (!file.startsWith(DIST + path.sep)) throw new Error()
      const body = await fs.readFile(file)
      res.writeHead(200, { 'Content-Type': mime[path.extname(file)] || 'application/octet-stream' })
      res.end(body)
    } catch { res.writeHead(404); res.end() }
  })
  let browser
  try {
    await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
    const origin = `http://127.0.0.1:${server.address().port}`
    browser = await getBrowser({ local: true })
    const plain = [[320, 640, true, 'chat'], [390, 844, true, 'chat'], [390, 844, true, 'chat', true], [1280, 800, false, 'workspace'], [1280, 800, false, 'workspace', true]]
      .map(([width, height, touch, row, stack]) => ({ width, height, touch, row, stack: !!stack }))
    const LONG = 'Parent of all the work in here'
    const cases = [
      ...plain.map(item => ({ ...item, theme: 'light' })),
      ...plain.slice(2).map(item => ({ ...item, theme: 'dark' })),
      // The reported phone width, with the reported stack name and a longer one.
      { width: 320, height: 640, touch: true, row: 'chat', stack: true, theme: 'light' },
      { width: 320, height: 640, touch: true, row: 'chat', stack: LONG, theme: 'light' },
      { width: 320, height: 640, touch: true, row: 'chat', stack: LONG, theme: 'dark' },
      // The fullest open tab: no name of its own (so it shows its pane index), a "from" chip, a coordinator mark and a dot.
      // marks names the state of the chip: no room beside the long stack name, none beside the short one at 320 px (the
      // name stays whole), and room for a cut chip at 390 px.
      { width: 320, height: 640, touch: true, row: 'chat', stack: LONG, theme: 'light', marks: 'hidden' },
      { width: 320, height: 640, touch: true, row: 'chat', stack: true, theme: 'light', marks: 'hidden' },
      { width: 390, height: 844, touch: true, row: 'chat', stack: true, theme: 'light', marks: 'shown' },
      // Custom mid-grey layouts: every tab has a color, and the colors move away from the fixed sets.
      { width: 390, height: 844, touch: true, row: 'chat', stack: true, theme: 'light', look: custom(greyLayout('#888888', '#000000')), colors: { '%1': 'orange', '%2': 'red', '%3': 'yellow' } },
      { width: 390, height: 844, touch: true, row: 'chat', stack: true, theme: 'light', look: custom(greyLayout('#717171', '#ffffff')), colors: { '%1': 'red', '%2': 'purple', '%3': 'green' } },
      // Split layouts: the open tab sits on the page (the pill paints --bg), the others on the sidebar.
      ...SPLITS.map(layout => ({ width: 390, height: 844, touch: true, row: 'chat', stack: true, theme: 'light', look: custom(layout), colors: { '%1': 'blue', '%2': 'blue', '%3': 'red' } })),
      { width: 320, height: 640, touch: true, row: 'chat', stack: true, theme: 'light', look: custom(SPLITS[0]), colors: { '%1': 'blue', '%2': 'yellow', '%3': 'green' } },
    ]
    for (const { width, height, touch, row, stack, theme, look, marks, colors = COLOURS } of cases) {
      const context = await browser.newContext({ viewport: { width, height }, hasTouch: touch, isMobile: touch, serviceWorkers: 'block' })
      const page = await context.newPage()
      try {
        const sessions = stack ? JSON.parse(JSON.stringify(stacked)) : fixture.sessions
        if (typeof stack === 'string') sessions.groups.$1[0].name = stack
        if (marks) Object.assign(sessions.sessions[0], { pane_name: undefined, label: `${panes[0].label}:1.2`, from: { name: 'Release coordinator', id: '%9' } })
        await openPage(page, origin, sessions, theme, colors, look)
        if (stack) await page.getByRole('button', { name: new RegExp(typeof stack === 'string' ? stack : 'Parent of all') }).first().waitFor()
        await page.locator('[role="tab"][data-pane="%1"]:visible .tag-dot').first().waitFor()
        const tabs = await readTabs(page)
        const measured = await dotsOnScreen(page, '[role="tab"][data-pane] .tag-dot')
        const label = `${width} px ${look ? `custom ${look.custom.theme.bg}` : theme}${stack ? ` in the stack "${typeof stack === 'string' ? stack : 'Parent of all'}"` : ''}${marks ? ` with index and "from" (${marks})` : ''}`
        if (process.env.SHOTS) await page.screenshot({ path: path.join(process.env.SHOTS, label.replace(/\W+/g, '-') + '.png') })
        for (const id of ['%1', '%2', '%3']) {
          const tab = tabs.find(item => item.id === id)
          assert.ok(tab, `${label}: tab ${id} shows`)
          assert.equal(tab.row, row, `${label}: tab ${id} is in the ${row} tab row`)
          const colour = colors[id]
          if (!colour) {
            assert.equal(tab.dot, null, `${label}: tab ${id} has no colour and no dot`)
            assert.ok(!/ color/.test(tab.label), `${label}: tab ${id} names no colour: ${tab.label}`)
            continue
          }
          if (!look) assert.equal(tab.dot, RGB[theme][colour], `${label}: tab ${id} dot is ${colour}`)
          const dot = measured.find(item => item.where === id)
          assert.ok(dot, `${label}: tab ${id} dot measured on screen`)
          assert.ok(dot.contrast >= 3, `${label}: tab ${id} ${colour} dot is ${dot.contrast.toFixed(2)}:1 (rgb ${dot.centre} on rgb ${dot.above} and rgb ${dot.below}), needs 3:1`)
          assert.ok(tab.label.includes(`, ${colour} color`), `${label}: tab ${id} names its colour: ${tab.label}`)
          if (id === '%1') {  // the open tab with a long name: the name shrinks, the dot and marks stay whole, on top and on screen
            assert.ok(tab.inside, `${label}: tab ${id} dot sits inside the tab`)
            assert.ok(tab.exposed, `${label}: tab ${id} dot is not covered`)
            assert.ok(tab.dotShown, `${label}: tab ${id} dot is on screen`)
            // The phone row always draws the coordinator mark; squeeze-to-fit hides it on the open desktop tab (WorkspaceTabs.css).
            if ((stack && row === 'chat') || tab.markShown !== null) assert.ok(tab.markShown, `${label}: tab ${id} coordinator mark is on screen`)
            if (tab.closeShown !== null) assert.ok(tab.closeShown, `${label}: tab ${id} close button is on screen`)
            if (row === 'chat') {  // the phone row: the name keeps a few letters, and the "from" chip gives way first
              assert.deepEqual(tab.overflow, [], `${label}: tab ${id} parts end inside the tab, before its close button`)
              assert.ok(tab.nameWidth >= 24, `${label}: tab ${id} name keeps ${tab.nameWidth.toFixed(0)} px, needs 24`)
              if (tab.from) {
                if (tab.from.shown) assert.ok(tab.from.width >= 49.5, `${label}: tab ${id} "from" chip shows ${tab.from.width.toFixed(1)} px: hide it below 50`)
                // While the chip still holds room, the name gives up nothing.
                if (tab.from.room > 0.5 && !tab.nameLimited) assert.ok(!tab.nameCut, `${label}: tab ${id} name is cut while the "from" chip holds ${tab.from.room.toFixed(1)} px`)
                if (id === '%1' && marks) assert.equal(tab.from.shown, marks === 'shown', `${label}: tab ${id} "from" chip is ${marks}`)
              }
            }
          }
        }
        console.log(`PASS ${label} (${row} row)`)
      } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' })
        await context.close()
      }
    }

    const withPage = async ({ width, height, touch }, run) => {
      const context = await browser.newContext({ viewport: { width, height }, hasTouch: touch, isMobile: touch, serviceWorkers: 'block' })
      const page = await context.newPage()
      try { await run(page) } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' })
        await context.close()
      }
    }
    const showSessions = async (page, phone) => {
      if (phone) await page.getByRole('button', { name: 'Open sessions' }).click()
      await page.locator('.side-mode-switch:visible').getByRole('button', { name: 'Sessions', exact: true }).click()
    }
    const lookName = look => look ? `custom ${look.custom.theme.bg} page, ${look.custom.theme.sidebar ?? look.custom.theme.bg} sidebar` : 'classic'

    // The Sessions list: the session, its open tab (a selected row, on --hover) and its other tabs (on the sidebar), at
    // 1280 px and in the 390 px drawer. At 1280 px the pointer then rests on another tab's row (on --hover).
    const listColours = { $1: 'blue', '%1': 'blue', '%2': 'red', '%3': 'purple', '%4': 'green' }
    for (const look of [undefined, ...SPLITS.map(custom)]) for (const theme of look ? ['light'] : ['light', 'dark'])
      for (const size of [{ width: 1280, height: 800, touch: false }, { width: 390, height: 844, touch: true }]) {
        const label = `Sessions list ${size.width} px ${lookName(look)} ${theme}`
        await withPage(size, async page => {
          await openPage(page, origin, JSON.parse(JSON.stringify(stacked)), theme, listColours, look, size.touch ? '[role="tab"][data-pane="%1"]:visible' : '.side-mode-switch')
          await showSessions(page, size.touch)
          const where = size.touch ? '.drawer' : '.sidebar'
          await page.locator(`${where} .session-row .tag-dot:visible`).first().waitFor()
          const rest = await dotsOnScreen(page, `${where} .tag-dot`)
          assert.ok(rest.length >= 4, `${label}: ${rest.length} dots, needs the session and its tabs`)
          assertDots(label, rest)
          if (!size.touch) {
            const second = page.locator(`${where} li.pane-row:visible`, { hasText: 'Second' }).locator('button').first()
            await second.hover()
            assertDots(`${label}, pointer on "Second"`, await dotsOnScreen(page, `${where} .tag-dot`))
            await page.locator(`${where} .session-main:visible`).first().hover()
            assertDots(`${label}, pointer on the session`, await dotsOnScreen(page, `${where} .tag-dot`))
            // Ctrl+click picks "Second" and the open tab's row: both tinted.
            await second.click({ modifiers: ['ControlOrMeta'] })
            await page.mouse.move(640, 400)
            assert.ok(await page.locator(`${where} .picked`).count() >= 2, `${label}: Ctrl+click picks two rows`)
            assertDots(`${label}, two rows picked`, await dotsOnScreen(page, `${where} .tag-dot`))
          }
          if (process.env.SHOTS) await page.screenshot({ path: path.join(process.env.SHOTS, label.replace(/\W+/g, '-') + '.png') })
          console.log(`PASS ${label} (${rest.length} dots)`)
        })
      }

    // Picked tabs in the phone tab row (Ctrl+click, at 390 px with a mouse): the open tab is tinted over its pill (the
    // page), the other over the sidebar.
    for (const look of SPLITS.map(custom)) for (const stack of [false, true]) {
      const label = `picked tabs 390 px ${lookName(look)}${stack ? ' in a stack' : ''}`
      await withPage({ width: 390, height: 844, touch: false }, async page => {
        await openPage(page, origin, stack ? JSON.parse(JSON.stringify(stacked)) : fixture.sessions, 'light', { '%1': 'blue', '%2': 'blue', '%3': 'red' }, look)
        await page.locator('[role="tab"][data-pane="%2"]:visible').first().click({ modifiers: ['ControlOrMeta'] })
        await page.mouse.move(1, 1)
        assert.equal(await page.locator('[role="tab"][data-pane].picked:visible').count(), 2, `${label}: Ctrl+click picks the open tab and %2`)
        const dots = await dotsOnScreen(page, '[role="tab"][data-pane] .tag-dot')
        assert.equal(dots.length, 3, `${label}: 3 dots measured`)
        assertDots(label, dots)
        console.log(`PASS ${label}`)
      })
    }

    // The chosen swatch of the session menu and the tab menu, at 320 px (a sheet) and 1280 px (a popover): on hover and on
    // keyboard focus it keeps its fill, and its tick reads on it (3:1). The same for "No color", whose tick is --muted.
    for (const look of [undefined, custom(SPLITS[0])]) for (const theme of look ? ['light'] : ['light', 'dark'])
      for (const size of [{ width: 320, height: 640, touch: false }, { width: 1280, height: 800, touch: false }]) for (const menu of ['session', 'tab']) {
        if (look && menu === 'tab' && size.width > 600) continue  // the custom layout has no tab row on a wide screen
        const label = `${menu} menu swatches ${size.width} px ${lookName(look)} ${theme}`
        await withPage(size, async page => {
          await openPage(page, origin, JSON.parse(JSON.stringify(stacked)), theme, {}, look, look && size.width > 600 ? '.side-mode-switch' : '[role="tab"][data-pane="%1"]:visible')
          if (menu === 'session') {
            await showSessions(page, size.width <= 600)
            await page.locator('.session-main:visible').first().click({ button: 'right' })
          } else await page.locator('[role="tab"][data-pane="%1"]:visible').first().click({ button: 'right' })
          const group = page.locator('[role="radiogroup"][aria-label="Color"]:visible')
          for (const name of ['red', 'No color']) {
            const swatch = group.getByRole('radio', { name, exact: true })
            await swatch.click()
            await page.waitForFunction(name => document.querySelector(`[role="radiogroup"][aria-label="Color"] [aria-label="${name}"][aria-checked="true"] svg`), name)
            for (const state of ['hover', 'focus']) {
              if (state === 'hover') await swatch.hover()
              else {  // keyboard focus: away and back, with the pointer off the menu
                await page.mouse.move(1, 1)
                await page.keyboard.press(name === 'red' ? 'Shift+Tab' : 'Tab')
                await page.keyboard.press(name === 'red' ? 'Tab' : 'Shift+Tab')
              }
              assert.ok(await swatch.evaluate((node, state) => node.matches(state === 'hover' ? ':hover' : ':focus-visible'), state), `${label}: ${name} swatch is in ${state}`)
              const box = await swatch.boundingBox()
              const [fill] = await pixels(page, [[box.x + 5, box.y + box.height / 2]])
              const tick = rgbOf(await swatch.evaluate(node => getComputedStyle(node.querySelector('svg')).color))
              assert.ok(ratio(tick, fill) >= 3, `${label}: the tick on the chosen ${name} swatch in ${state} is ${ratio(tick, fill).toFixed(2)}:1 (rgb ${tick} on rgb ${fill}), needs 3:1`)
            }
          }
          if (process.env.SHOTS) await page.screenshot({ path: path.join(process.env.SHOTS, label.replace(/\W+/g, '-') + '.png') })
          console.log(`PASS ${label}`)
        })
      }
  } finally {
    await browser?.close()
    if (server.listening) await new Promise(resolve => server.close(resolve))
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
