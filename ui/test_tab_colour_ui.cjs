// Fixture-only regression: a tab's colour (tab menu › colour swatches, prefs.colors) shows on the tab itself, not only
// in the sidebar. Phone tab row (Chat.tsx) and desktop workspace tab row (App.tsx) both draw a dot after the name.
// The stacked case copies the reported phone screen: a stack row, a coordinator tab and a long name. At 320 px the open tab
// must still fit beside the stack switch, with its dot, coordinator mark and close button on screen (review of db6f78f0).
// At device scale 2, sample the painted dot centre and four sides of its 1.5 px ring. Every side must match --bg and
// reach 3:1 against the fill, even on hover, picked rows and tabs, and grounds that match the fill. Swatches keep a
// legible tick on hover and on focus, and their fills reach 3:1 against the glass dialog ground. A carried row or slot
// dims each part, not the group, and forced colors keep a dot's and a swatch's color (review of 4491cff5).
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
const glass = layout => ({ ...layout ? custom(layout) : { layout: 'classic', backdrop: 'ember' }, surface: 'glass' })
const lookName = look => look?.custom ? `custom ${look.custom.theme.bg} page, ${look.custom.theme.sidebar ?? look.custom.theme.bg} sidebar` : 'classic'
// The same, with a sidebar of its own. Hover defaults to line, so a selected row is a light (or dark) island in the sidebar.
const splitLayout = (bg, sidebar, text, line) => ({ ...greyLayout(bg, text), id: 'split', name: 'Split', theme: { ...greyLayout(bg, text).theme, sidebar, line } })
const SPLITS = [splitLayout('#ffffff', '#555555', '#000000', '#e0e0e0'), splitLayout('#ffffff', '#585858', '#000000', '#ffffff'), splitLayout('#111111', '#d0d0d0', '#ffffff', '#333333')]

const luminance = rgb => rgb.map(c => c / 255).map(c => c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4).reduce((sum, c, i) => sum + c * [0.2126, 0.7152, 0.0722][i], 0)
const ratio = (a, b) => { const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x); return (hi + 0.05) / (lo + 0.05) }
const rgbOf = value => value.replace(/^rgba?\(|\)$/g, '').split(/[\s,/]+/).slice(0, 3).map(Number)
const sides = ['up', 'down', 'left', 'right']
const around = (x, y, dx, dy = dx) => [[x, y - dy], [x, y + dy], [x - dx, y], [x + dx, y]]
const matchesRgb = (a, b, tolerance) => a.every((channel, i) => Math.abs(channel - b[i]) <= tolerance)

// Points are in CSS pixels. Read the original device pixels from the screenshot.
async function pixels(page, points) {
  const png = (await page.screenshot({ scale: 'device', caret: 'hide' })).toString('base64')
  return page.evaluate(async ({ png, points }) => {
    const bitmap = await createImageBitmap(new Blob([Uint8Array.from(atob(png), c => c.charCodeAt(0))], { type: 'image/png' }))
    const canvas = new OffscreenCanvas(bitmap.width, bitmap.height), context = canvas.getContext('2d')
    context.drawImage(bitmap, 0, 0)
    return points.map(([x, y]) => [...context.getImageData(Math.floor(x * devicePixelRatio), Math.floor(y * devicePixelRatio), 1, 1).data].slice(0, 3))
  }, { png, points })
}
// Sample the middle of the ring, 4.25 CSS px from the centre of the 7 px dot.
async function dotsOnScreen(page, selector, sampleGround = false) {
  const out = []
  const dots = page.locator(selector)
  for (let i = 0; i < await dots.count(); i++) {
    const dot = dots.nth(i)
    if (!await dot.isVisible()) continue
    const { id, row, x, y, expected, shadow } = await dot.evaluate(node => {
      // Scroll the control into view so the viewport contains its dot and shadow.
      node.closest('button').scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'instant' })
      const box = node.getBoundingClientRect(), style = getComputedStyle(node)
      const tab = node.closest('[role="tab"][data-pane]')
      const name = tab?.querySelector('.pane-tab-name') ?? node.closest('.session-main, [data-select-pane]')
      const canvas = new OffscreenCanvas(1, 1), context = canvas.getContext('2d')
      context.fillStyle = style.getPropertyValue('--bg').trim()
      context.fillRect(0, 0, 1, 1)
      // Chromium snaps the shadow's box to CSS pixel boundaries before painting it at device scale.
      return { id: tab?.dataset.pane, row: name?.textContent.trim(), x: Math.round(box.x) + box.width / 2, y: Math.round(box.y) + box.height / 2,
        expected: [...context.getImageData(0, 0, 1, 1).data].slice(0, 3), shadow: style.boxShadow }
    })
    const points = [[x, y], ...around(x, y, 4.25)]
    if (sampleGround) points.push([x, y - 6])
    const [fill, up, down, left, right, ground] = await pixels(page, points)
    out.push({ id, row, fill, rings: [up, down, left, right], expected, shadow, ground })
  }
  return out
}
const assertDots = (label, dots) => {
  const sample = (dot, ring, i) => `${label}: "${dot.row}" ${sides[i]} ring rgb(${ring}) on fill rgb(${dot.fill}), ${ratio(dot.fill, ring).toFixed(2)}:1, expected ring rgb(${dot.expected})`
  for (const dot of dots) dot.rings.forEach((ring, i) => {
    assert.ok(matchesRgb(ring, dot.expected, 6), `${sample(dot, ring, i)} within 6 per channel`)
    assert.ok(ratio(dot.fill, ring) >= 3, `${sample(dot, ring, i)}, needs at least 3:1`)
  })
  // Where the ground itself is --bg, the screenshot alone cannot distinguish it from the shadow.
  for (const dot of dots) assert.ok(dot.shadow.startsWith(`rgb(${dot.expected.join(', ')}) `), `${sample(dot, dot.rings[0], 0)}, needs an opaque box-shadow (got ${dot.shadow})`)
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
  // A synced device: its cache holds the server copy, colours included, so the first paint has them. The server copy
  // can arrive after the first tab shows (prefs.ts pull opens the local store first).
  await page.addInitScript(({ theme, look, colors }) => {
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%1', theme, voiceOff: true, agentBubble: false, colors, ...look && { look } }))
  }, { theme, look, colors })
  await page.goto(`${origin}/chat/?session=%251`)
  await page.locator(ready).first().waitFor()
  if (look?.custom?.theme) await page.waitForFunction(({ bg, sidebar = bg }) => {
    const style = getComputedStyle(document.documentElement)
    return style.getPropertyValue('--bg').trim() === bg && style.getPropertyValue('--sidebar').trim() === sidebar
  }, look.custom.theme)
}

// What each tab shows: its dot, the dot's colour and box, the tab's box and its accessible name. dotsOnScreen measures the
// dot's contrast.
const readTabs = page => page.evaluate(() => [...document.querySelectorAll('[role="tab"][data-pane]')].filter(tab => tab.checkVisibility()).map(tab => {
  const dot = tab.querySelector('.tag-dot'), box = tab.getBoundingClientRect(), row = tab.closest('.workspace-tabs') ? 'workspace' : 'chat'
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
    const withPage = async ({ width, height, touch, forced }, run) => {
      const context = await browser.newContext({ viewport: { width, height }, hasTouch: touch, isMobile: touch, deviceScaleFactor: 2, reducedMotion: 'reduce', serviceWorkers: 'block', forcedColors: forced ? 'active' : 'none' })
      const page = await context.newPage()
      try { await run(page) } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' })
        await context.close()
      }
    }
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
    for (const { width, height, touch, row, stack, theme, look, marks, colors = COLOURS } of cases)
      await withPage({ width, height, touch }, async page => {
        const sessions = stack ? JSON.parse(JSON.stringify(stacked)) : fixture.sessions
        if (typeof stack === 'string') sessions.groups.$1[0].name = stack
        if (marks) Object.assign(sessions.sessions[0], { pane_name: undefined, label: `${panes[0].label}:1.2`, from: { name: 'Release coordinator', id: '%9' } })
        await openPage(page, origin, sessions, theme, colors, look)
        if (stack) await page.getByRole('button', { name: new RegExp(typeof stack === 'string' ? stack : 'Parent of all') }).first().waitFor()
        await page.locator('[role="tab"][data-pane="%1"]:visible .tag-dot').first().waitFor()
        const tabs = await readTabs(page)
        const measured = await dotsOnScreen(page, '[role="tab"][data-pane] .tag-dot')
        const label = `${width} px ${look ? lookName(look) : theme}${stack ? ` in the stack "${typeof stack === 'string' ? stack : 'Parent of all'}"` : ''}${marks ? ` with index and "from" (${marks})` : ''} (${row} row)`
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
          assert.ok(measured.some(dot => dot.id === id), `${label}: tab ${id} dot measured on screen`)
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
        assertDots(label, measured)
        console.log(`PASS ${label}`)
      })
    const showSessions = async (page, phone) => {
      if (phone) await page.getByRole('button', { name: 'Open sessions' }).click()
      await page.locator('.side-mode-switch:visible').getByRole('button', { name: 'Sessions', exact: true }).click()
    }
    const phone = { width: 390, height: 844, touch: true }
    const mousePhone = { ...phone, touch: false }
    const desktop = { width: 1280, height: 800, touch: false }
    const phoneTabs = '.chat-panel .pane-tabs [role="tab"][data-pane]'
    const workspaceTabs = '.workspace-tabs [role="tab"][data-pane]'
    const splitColours = { '%1': 'blue', '%2': 'blue', '%3': 'red' }
    const checkDots = async (page, label, selector, count) => {
      const dots = await dotsOnScreen(page, selector)
      assert.equal(dots.length, count, `${label}: expected ${count} dots`)
      assertDots(label, dots)
      console.log(`PASS ${label}`)
    }

    // The Sessions list: the session, its open tab (a selected row, on --hover) and its other tabs (on the sidebar), at
    // 1280 px and in the 390 px drawer. At 1280 px the pointer then rests on another tab's row (on --hover).
    const listColours = { $1: 'blue', '%1': 'blue', '%2': 'red', '%3': 'purple', '%4': 'green' }
    for (const look of [undefined, ...SPLITS.map(custom)]) for (const theme of look ? ['light'] : ['light', 'dark'])
      for (const size of [desktop, phone]) {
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
            const checkList = async state => {
              const dots = await dotsOnScreen(page, `${where} .tag-dot`)
              assert.equal(dots.length, rest.length, `${label}, ${state}: all ${rest.length} dots remain visible`)
              assertDots(`${label}, ${state}`, dots)
            }
            const second = page.locator(`${where} li.pane-row:visible`, { hasText: 'Second' }).locator('button').first()
            await second.hover()
            await checkList('pointer on "Second"')
            await page.locator(`${where} .session-main:visible`).first().hover()
            await checkList('pointer on the session')
            // Ctrl+click picks "Second" and the open tab's row: both tinted.
            await second.click({ modifiers: ['ControlOrMeta'] })
            await page.mouse.move(640, 400)
            assert.ok(await page.locator(`${where} .picked`).count() >= 2, `${label}: Ctrl+click picks two rows`)
            await checkList('two rows picked')
          }
          if (process.env.SHOTS) await page.screenshot({ path: path.join(process.env.SHOTS, label.replace(/\W+/g, '-') + '.png') })
          console.log(`PASS ${label} (${rest.length} dots)`)
        })
      }

    // Picked tabs in the phone tab row (Ctrl+click, at 390 px with a mouse): the open tab is tinted over its pill (the
    // page), the other over the sidebar.
    for (const look of SPLITS.map(custom)) for (const stack of [false, true]) {
      const label = `picked tabs 390 px ${lookName(look)}${stack ? ' in a stack' : ''}`
      await withPage(mousePhone, async page => {
        await openPage(page, origin, stack ? JSON.parse(JSON.stringify(stacked)) : fixture.sessions, 'light', splitColours, look)
        await page.locator('[role="tab"][data-pane="%2"]:visible').first().click({ modifiers: ['ControlOrMeta'] })
        await page.mouse.move(1, 1)
        assert.equal(await page.locator('[role="tab"][data-pane].picked:visible').count(), 2, `${label}: Ctrl+click picks the open tab and %2`)
        await checkDots(page, label, `${phoneTabs} .tag-dot`, 3)
      })
    }

    for (const layout of [undefined, ...SPLITS]) {
      const look = layout && custom(layout), name = lookName(look)
      await withPage(mousePhone, async page => {
        await openPage(page, origin, fixture.sessions, 'light', splitColours, look)
        const inactive = page.locator(`${phoneTabs}[data-pane="%2"][aria-selected="false"]`)
        await inactive.hover()
        assert.ok(await inactive.evaluate(node => node.matches(':hover')), `${name}: the inactive phone tab is hovered`)
        await checkDots(page, `inactive phone tab hovered 390 px ${name}`, `${phoneTabs}[aria-selected="false"] .tag-dot`, 2)
      })

      await withPage(desktop, async page => {
        // The stacked fixture has a heading. A single pane without a stack renders a selectable session row.
        const single = { ...fixture.sessions, sessions: [panes[0]] }
        await openPage(page, origin, single, 'light', { $1: 'blue' }, look, '.side-mode-switch:visible')
        await showSessions(page, false)
        const row = '.sidebar .session-row.selected:not(.session-head) > .session-main[data-select-pane="%1"][aria-current="page"]'
        await page.locator(row).hover()
        await checkDots(page, `one-pane session hovered 1280 px ${name}`, `${row}:hover .tag-dot`, 1)
        await page.locator(row).click({ modifiers: ['ControlOrMeta'] })
        await page.mouse.move(640, 400)
        await checkDots(page, `open one-pane session picked 1280 px ${name}`, `${row}.picked .tag-dot`, 1)
      })

      await withPage(mousePhone, async page => {
        const underline = layout && custom({ ...layout, variants: { tabs: 'underline' } })
        await openPage(page, origin, fixture.sessions, 'light', splitColours, underline)
        // Classic has no layout variant. Apply the same shell attribute over the unmodified Classic colours.
        if (!layout) await page.locator('.app-shell').evaluate(node => node.setAttribute('data-v-tabs', 'underline'))
        await page.locator('.app-shell[data-v-tabs="underline"]').waitFor()
        const tabs = `.app-shell[data-v-tabs="underline"] ${phoneTabs}`
        const open = `${tabs}[data-pane="%1"][aria-selected="true"]`
        const inactive = `${tabs}[data-pane="%2"][aria-selected="false"]`
        await checkDots(page, `underline tabs 390 px ${name}`, `:is(${open}, ${inactive}) .tag-dot`, 2)
        await page.locator(inactive).click({ modifiers: ['ControlOrMeta'] })
        await page.mouse.move(1, 1)
        await checkDots(page, `underline tabs picked 390 px ${name}`, `:is(${open}, ${inactive}).picked .tag-dot`, 2)
      })

      await withPage(desktop, async page => {
        const agents = layout && custom({ ...layout, panels: [...layout.panels, 'agents'] })
        await openPage(page, origin, fixture.sessions, 'light', splitColours, agents, `${workspaceTabs}[data-pane="%1"]:visible`)
        if (layout) await page.locator('.app-shell[data-layout="custom"][data-grid]').waitFor()
        const inactive = page.locator(`${workspaceTabs}[data-pane="%2"][aria-selected="false"]`)
        await inactive.hover()
        await checkDots(page, `inactive workspace tab hovered 1280 px ${name}`, `${workspaceTabs}[aria-selected="false"]:hover .tag-dot`, 1)
        await inactive.click({ modifiers: ['ControlOrMeta'] })
        await page.mouse.move(640, 400)
        await checkDots(page, `open workspace tab picked 1280 px ${name}`, `${workspaceTabs}[aria-selected="true"].picked .tag-dot`, 1)
      })
    }

    for (const layout of [undefined, ...SPLITS]) for (const theme of layout ? ['light'] : ['light', 'dark']) {
      const look = glass(layout)
      await withPage(phone, async page => {
        await openPage(page, origin, fixture.sessions, theme, splitColours, look)
        await page.locator('.app-shell[data-surface="glass"][data-backdrop="ember"]').waitFor()
        await checkDots(page, `inactive glass ember phone tabs 390 px ${layout ? lookName(look) : `classic ${theme}`}`, `${phoneTabs}[aria-selected="false"] .tag-dot`, 2)
      })
    }

    // Paint the real controls through a style tag. Each row gets its own fill or opposite-theme tone.
    for (const size of [phone, desktop]) {
      await withPage(size, async page => {
        const colors = size.touch ? COLOURS : { ...COLOURS, $1: 'blue' }
        const selector = size.touch ? `${phoneTabs} .tag-dot` : '.sidebar .session-list .tag-dot'
        await openPage(page, origin, fixture.sessions, 'light', colors)
        if (!size.touch) await showSessions(page, false)
        await page.locator(selector).first().waitFor()
        const rows = await page.locator(selector).evaluateAll(dots => dots.filter(dot => dot.checkVisibility()).map((dot, i) => {
          dot.closest('[data-select-pane], .session-main').dataset.dotGround = i
          return { colour: dot.getAttribute('aria-label').split(' ')[0], fill: getComputedStyle(dot).backgroundColor }
        }))
        assert.equal(rows.length, size.touch ? 2 : 3, `${size.width} px ground test: all dots have a row`)
        const grounds = {
          'own fill': row => row.fill,
          '--bg': () => 'var(--bg)',
          '#000000': () => '#000000',
          '#ffffff': () => '#ffffff',
          '#808080': () => '#808080',
          'opposite theme tag tone': row => RGB.dark[row.colour],
        }
        for (const [ground, colour] of Object.entries(grounds)) {
          const label = `${size.touch ? 'phone tabs' : 'Sessions list'} ${size.width} px, ground ${ground}`
          const style = await page.addStyleTag({ content: rows.map((row, i) => `[data-dot-ground="${i}"] { background: ${colour(row)} !important; }`).join('\n') })
          const dots = await dotsOnScreen(page, selector, ground === 'own fill')
          assert.equal(dots.length, rows.length, `${label}: all dots remain visible`)
          if (ground === 'own fill') for (const dot of dots) {
            assert.deepEqual(dot.ground, dot.fill, `${label}: "${dot.row}" ground pixel matches the painted fill`)
          }
          assertDots(label, dots)
          await style.evaluate(node => node.remove())
          console.log(`PASS ${label}`)
        }
      })
    }

    // A carried session row (a mouse drag in the Sessions list) dims each part, not the group: group opacity blended a
    // dot's fill and ring with the ground (review of 4491cff5: 2.49:1). The dots keep full strength; the name still dims.
    for (const look of [undefined, ...SPLITS.map(custom)]) for (const theme of look ? ['light'] : ['light', 'dark']) {
      const label = `carried session row 1280 px ${lookName(look)} ${theme}`
      await withPage(desktop, async page => {
        await openPage(page, origin, JSON.parse(JSON.stringify(stacked)), theme, listColours, look, '.side-mode-switch')
        await showSessions(page, false)
        const box = await page.locator('.sidebar .session-main:visible').first().boundingBox()
        await page.mouse.move(box.x + 20, box.y + box.height / 2)
        await page.mouse.down()
        await page.mouse.move(box.x + 30, box.y + box.height / 2 + 5, { steps: 3 })
        await page.mouse.move(box.x + 40, box.y + 200, { steps: 5 })
        await page.locator('.sidebar li.carried').waitFor()
        const dots = await dotsOnScreen(page, '.sidebar li.carried .tag-dot')
        assert.ok(dots.length >= 4, `${label}: ${dots.length} dots, needs the session and its tabs`)
        assertDots(label, dots)
        assert.equal(await page.locator('.sidebar li.carried .session-title-name').first().evaluate(node => getComputedStyle(node).opacity), '0.45', `${label}: the carried row's name dims`)
        await page.mouse.up()
        console.log(`PASS ${label}`)
      })
    }
    // A carried chat slot (a touch hold on its header; Chat.tsx sets data-carried) has the same rule. No built-in layout
    // puts a dot in a slot, so the test adds a tab button with a dot to the slot's header.
    for (const theme of ['light', 'dark']) {
      const label = `carried chat slot 1280 px ${theme}`
      await withPage(desktop, async page => {
        await openPage(page, origin, fixture.sessions, theme, COLOURS)
        await page.locator('.slot[data-slot]').first().evaluate(slot => {
          const button = document.createElement('button')
          button.type = 'button'
          button.innerHTML = '<span class="carried-name">Added tab</span><span class="tag-dot" style="--tag: var(--tag-blue)" role="img" aria-label="blue color"></span>'
          ;(slot.querySelector('.chat-header') ?? slot).prepend(button)
          slot.setAttribute('data-carried', '')
        })
        assertDots(label, await dotsOnScreen(page, '.slot[data-carried] .tag-dot'))
        assert.equal(await page.locator('.slot[data-carried] .carried-name').evaluate(node => getComputedStyle(node).opacity), '0.6', `${label}: the slot's text dims`)
        console.log(`PASS ${label}`)
      })
    }

    // Forced colors (Windows High Contrast; review of 4491cff5: the dot painted white with no ring, 1.00:1). A dot's and
    // a swatch's color is their content: they keep it, and the dot keeps its ring.
    for (const look of [undefined, custom(SPLITS[0])]) for (const theme of look ? ['light'] : ['light', 'dark'])
      for (const size of [phone, desktop]) {
        const label = `forced colors ${size.touch ? 'phone tabs' : 'Sessions list'} ${size.width} px ${lookName(look)} ${theme}`
        await withPage({ ...size, forced: true }, async page => {
          await openPage(page, origin, JSON.parse(JSON.stringify(stacked)), theme, listColours, look, size.touch ? '[role="tab"][data-pane="%1"]:visible' : '.side-mode-switch')
          assert.ok(await page.evaluate(() => matchMedia('(forced-colors: active)').matches), `${label}: forced colors are on`)
          if (!size.touch) await showSessions(page, false)
          const selector = size.touch ? `${phoneTabs} .tag-dot` : '.sidebar .tag-dot'
          await page.locator(`${selector}:visible`).first().waitFor()
          const dots = await dotsOnScreen(page, selector)
          assert.ok(dots.length >= 2, `${label}: ${dots.length} dots`)
          assertDots(label, dots)
          console.log(`PASS ${label}`)
        })
      }
    for (const theme of ['light', 'dark']) {
      const label = `forced colors session menu swatches 1280 px ${theme}`
      await withPage({ ...desktop, forced: true }, async page => {
        await openPage(page, origin, JSON.parse(JSON.stringify(stacked)), theme, {}, undefined, '.side-mode-switch')
        await showSessions(page, false)
        await page.locator('.session-main:visible').first().click({ button: 'right' })
        const group = page.locator('[role="radiogroup"][aria-label="Color"]:visible')
        const red = group.getByRole('radio', { name: 'red', exact: true })
        await red.click()
        await page.waitForFunction(() => document.querySelector('[role="radiogroup"][aria-label="Color"] [aria-label="red"][aria-checked="true"] svg'))
        await page.mouse.move(1, 1)
        const fills = []
        for (const name of ['red', 'orange', 'yellow', 'green', 'blue', 'purple']) {
          const swatch = group.getByRole('radio', { name, exact: true })
          const box = await swatch.boundingBox()
          const [fill] = await pixels(page, [[box.x + 6, box.y + box.height / 2]])
          // The color from the token itself, through a canvas: an element would be repainted by forced colors too.
          const tone = await page.evaluate(name => {
            const context = new OffscreenCanvas(1, 1).getContext('2d')
            context.fillStyle = getComputedStyle(document.documentElement).getPropertyValue(`--tag-${name}`).trim()
            context.fillRect(0, 0, 1, 1)
            return [...context.getImageData(0, 0, 1, 1).data].slice(0, 3)
          }, name)
          if (!matchesRgb(fill, tone, 6)) {
            console.log(`${label}: over the ${name} swatch: ${JSON.stringify(await page.evaluate(([x, y]) => document.elementsFromPoint(x, y).map(node => `${node.tagName}.${node.className} ${getComputedStyle(node).backgroundColor}${node.matches(':hover') ? ' hover' : ''}`), [box.x + 6, box.y + box.height / 2]))}`)
            if (process.env.SHOTS) await page.screenshot({ path: path.join(process.env.SHOTS, `swatch-${name}-${theme}.png`) })
          }
          assert.ok(matchesRgb(fill, tone, 6), `${label}: the ${name} swatch paints rgb(${fill}), not its color rgb(${tone})`)
          fills.push(fill.join(','))
        }
        assert.equal(new Set(fills).size, 6, `${label}: six different swatch colors`)
        const box = await red.boundingBox()
        const [fill] = await pixels(page, [[box.x + 6, box.y + box.height / 2]])
        const tick = rgbOf(await red.evaluate(node => getComputedStyle(node.querySelector('svg')).color))
        assert.ok(ratio(tick, fill) >= 3, `${label}: the tick on the chosen red swatch is ${ratio(tick, fill).toFixed(2)}:1 (rgb ${tick} on rgb ${fill}), needs 3:1`)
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

    for (const layout of SPLITS) for (const size of [phone, desktop]) {
      const look = glass(layout), label = `glass ember swatches ${size.width} px ${lookName(look)}`
      await withPage(size, async page => {
        await openPage(page, origin, stacked, 'light', {}, look, size.touch ? '[role="tab"][data-pane="%1"]:visible' : '.side-mode-switch:visible')
        await page.locator('.app-shell[data-surface="glass"][data-backdrop="ember"]').waitFor()
        await showSessions(page, size.touch)
        await page.locator(`${size.touch ? '.drawer' : '.sidebar'} .session-main:visible`).first().click({ button: 'right' })
        const colours = page.locator('dialog:visible .color-row .color-swatch:not(.none)')
        await colours.first().waitFor()
        assert.equal(await colours.count(), 6, `${label}: all six colour swatches are visible`)
        for (const swatch of await colours.all()) {
          const name = await swatch.getAttribute('aria-label')
          await swatch.click()
          await page.locator(`dialog:visible .color-swatch[aria-label="${name}"][aria-checked="true"]`).waitFor()
          await page.mouse.move(1, 1)
          const { x, y, width, height } = await swatch.boundingBox()
          const cx = x + width / 2, cy = y + height / 2
          // Avoid the tick in the centre and the outline, which ends 4 px past the edge.
          const points = around(cx, cy, width / 2 + 6, height / 2 + 6)
          const inDialog = await swatch.evaluate((node, points) => points.every(([x, y]) => {
            const hit = document.elementFromPoint(x, y)
            return hit && node.closest('dialog').contains(hit) && !hit.closest('.color-swatch')
          }), points)
          assert.ok(inDialog, `${label}, ${name}: the four ground samples are in the dialog, outside the swatches`)
          const [fill, ...grounds] = await pixels(page, [[x + 5, cy], ...points])
          const ratios = grounds.map(ground => ratio(fill, ground))
          console.log(`${label}, ${name}: ${ratios.map((value, i) => `${sides[i]} ${value.toFixed(2)}:1`).join(', ')}`)
          grounds.forEach((ground, i) => {
            assert.ok(ratios[i] >= 3, `${label}, ${name}: ${sides[i]} ${ratios[i].toFixed(2)}:1 (fill rgb(${fill}), ground rgb(${ground})), needs 3:1`)
          })
        }
        console.log(`PASS ${label}`)
      })
    }
  } finally {
    await browser?.close()
    if (server.listening) await new Promise(resolve => server.close(resolve))
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
