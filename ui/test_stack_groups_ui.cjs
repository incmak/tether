// Exercise stacks in the real app. All sessions and writes belong to the fixture.
const assert = require('node:assert/strict')
const path = require('node:path')
const { test } = require('node:test')
const { getBrowser, prefsStore } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const BASELINE = process.env.STACK_GROUPS_BASELINE_DIST
const ORIGIN = 'http://stack-groups.test'
const WIDE = { width: 1366, height: 768 }
const NOW = 1796045400
const MESSAGE = 'The stack fixture is ready.'
const ATTENTION_STACK = 'Factory and coordinator'
const EMPTY_STACK = 'Tether UI fixes'
const GROUPS = [
  { id: 'primary', name: 'Parent of all', project: '' },
  { id: 'factory', name: ATTENTION_STACK, project: '' },
  { id: 'checks', name: EMPTY_STACK, project: '' },
]
const TITLES = ['Compact layout', 'Outbox', 'Release check', 'Rail fixes']
const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.woff2': 'font/woff2', '.svg': 'image/svg+xml' }
const pane = (id, name, fields = {}) => ({
  id: `%${id}`, tmux_session: '$1', label: `Project:0.${id}`, pane_name: name,
  thread: `fixture-${id}`, state: 'Idle', agent: 'claude', dir: '/work', writable: true, ...fields,
})

async function mockStacks(page, { count = 1, theme, titles = TITLES, rejectColor = false } = {}) {
  const session = titles.map((name, index) => pane(index + 1, name, { group: 'primary' }))
  session.push(
    pane(8, 'Loose notes', { finished: NOW - 20 }),
    pane(9, 'Factory results', { group: 'factory', state: 'Approval' }),
    pane(10, 'Stack context', { group: 'factory', state: 'Working' }),
  )
  let groups = structuredClone(GROUPS)
  const preferences = {
    selected: '%1', theme, voiceOff: false, voiceSound: false, sideMode: 'sessions', recentStrip: false,
    layout: { desktop: { count, sidebar: false, inbox: false, panes: session.slice(0, count).map(item => item.id) } },
  }
  const prefs = prefsStore({ prefs: preferences })
  const actions = []
  await page.addInitScript(({ preferences, now }) => {
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify(preferences))
    localStorage.setItem('tether.backlog.seen', '1')
    localStorage.setItem('tether.tablet.sessions-panel', 'closed')
    Date.now = () => now * 1000
    if (navigator.connection) Object.defineProperty(navigator.connection, 'saveData', { value: true })
  }, { preferences, now: NOW })
  await page.route('**/mobile/api/**', route => {
    const request = route.request()
    const url = new URL(request.url())
    const endpoint = url.pathname.slice('/mobile/api/'.length)
    const json = body => route.fulfill({ json: body })
    switch (endpoint) {
      case 'stream': return route.fulfill({ status: 204 })
      case 'sessions': return json({ sessions: session, default_thread: 'fixture-1', groups: { $1: groups } })
      case 'prefs': return json(request.method() === 'POST' ? prefs.post(request.postDataJSON()) : prefs.get())
      case 'layouts': return json({ layouts: [], errors: [] })
      case 'host': return json({ name: 'Fixture' })
      case 'footer': return json({ observed: true, model: 'Opus', notices: [], mode: 'auto', context: { percent: 13 } })
      case 'subagents': return json({ main: null, agents: [], tasks: [] })
      case 'codex-runs': return json({ running: 0, runs: [] })
      case 'browser/agents': return json({ enabled: true, available: true, agents: [], asks: [] })
      case 'browser/tabs': return json({ tabs: [] })
      case 'browser/signed/access': return json({ browser: 'signed', requests: [], grants: [], ended: [] })
      case 'side-shells': return json({ shells: [] })
      case 'reminders': return json({ now: NOW, reminders: [] })
      case 'live': return json({ goal: null, tasks: [] })
      case 'projects/backlog': return json({ text: '', version: '1', limit: 1000 })
      case 'work/board': return json({ revision: 1, projects: [], items: [], stages: [] })
      case 'chat': {
        const chat = session.find(item => item.id === url.searchParams.get('session')) ?? session[0]
        return json({ session: chat.id, thread: chat.thread, agent: chat.agent, state: chat.state, writable: true, busy: false,
          earlier: 0, messages: [{ id: 'hello', role: 'assistant', text: MESSAGE }] })
      }
      case 'groups/reorder': {
        const data = request.postDataJSON()
        actions.push({ endpoint, ...data })
        groups = data.groups.map(id => groups.find(group => group.id === id))
        return json({ ok: true })
      }
      case 'groups/color': {
        const data = request.postDataJSON()
        actions.push({ endpoint, ...data })
        if (rejectColor) return route.fulfill({ status: 409, json: { error: 'The stack changed.' } })
        groups.find(group => group.id === data.group).color = data.color
        return json({ ok: true })
      }
      case 'groups/move': {
        const data = request.postDataJSON()
        actions.push({ endpoint, ...data })
        session.find(item => item.id === data.pane).group = data.group
        return json({ ok: true })
      }
      default: return json({})
    }
  })
  return actions
}

const header = page => page.locator('.slots > .slot .chat-panel > .chat-header').first()
const pill = (box, id) => box.locator(`.stack-pill[data-group-drop="${id}"]`)
const tab = (box, id) => box.locator(`[role="tab"][data-pane="${id}"]`)
const visible = locator => locator.waitFor({ state: 'visible' })

async function open(browser, { dist = DIST, tablet = false, viewport = WIDE, theme = 'light', ...options } = {}) {
  const context = await browser.newContext({
    viewport, colorScheme: theme, hasTouch: tablet, isMobile: tablet, reducedMotion: 'reduce', serviceWorkers: 'block',
  })
  const page = await context.newPage()
  page.setDefaultTimeout(7000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  page.on('console', message => { if (message.text().startsWith('Tether stopped:')) errors.push(message.text()) })
  try {
    await page.route('**/*', route => {
      const url = new URL(route.request().url())
      if (url.origin !== ORIGIN || !url.pathname.startsWith('/chat/')) return route.abort('blockedbyclient')
      const file = path.resolve(dist, url.pathname.slice('/chat/'.length) || 'index.html')
      if (!file.startsWith(dist + path.sep)) return route.abort('blockedbyclient')
      return route.fulfill({ path: file, contentType: TYPES[path.extname(file)] || 'application/octet-stream' })
    })
    const actions = await mockStacks(page, { ...options, theme })
    await page.goto(ORIGIN + '/chat/?session=%251', { waitUntil: 'domcontentloaded' })
    await visible(page.locator('.chat-page .chat-scroll').first().getByText(MESSAGE))
    await page.evaluate(() => document.fonts.ready)
    return { context, page, box: header(page), actions, errors }
  } catch (error) {
    const pageText = await page.locator('body').innerText().catch(() => '')
    await context.close()
    throw new Error(`${error.message}\n${errors.join('\n')}\n${pageText.slice(0, 500)}`, { cause: error })
  }
}

const descendingWidths = [1366, ...Array.from({ length: 68 }, (_, index) => 280 + index * 16).reverse()]
const sweepWidths = [...descendingWidths, ...descendingWidths.slice(0, -1).reverse()]

function sweep(page, checkHits = false) {
  return page.evaluate(async ({ widths, checkHits }) => {
    const slots = [...document.querySelectorAll('.slots > .slot')]
    const grid = slots[0].parentElement
    const columns = getComputedStyle(grid).gridTemplateColumns.split(' ').length
    const headers = slots.map(slot => slot.querySelector('.chat-panel > .chat-header'))
    const columnDividers = [...grid.querySelectorAll(':scope > .slot-divider.vertical')]
    const result = []
    let points = 0
    const check = (control, width, index, strip) => {
      if (strip.contains(control)) {
        const view = strip.getBoundingClientRect()
        const box = control.getBoundingClientRect()
        if (box.left < view.left) strip.scrollLeft += Math.floor(box.left - view.left)
        if (box.right > view.right) strip.scrollLeft += Math.ceil(box.right - view.right)
      }
      const { left, right, top, bottom } = control.getBoundingClientRect()
      const x = (left + right) / 2, y = (top + bottom) / 2
      for (const [atX, atY] of [[x, y], [left + 4, y], [right - 4, y], [x, top + 4], [x, bottom - 4]]) {
        const hit = document.elementFromPoint(atX, atY)?.closest('button')
        if (hit !== control) {
          const name = control.getAttribute('aria-label')
          throw new Error(`${width}px, slot ${index + 1}: ${name} at ${atX},${atY} hit ${hit?.getAttribute('aria-label') || hit?.className || 'no button'}`)
        }
        points++
      }
    }
    for (const width of widths) {
      if (slots.length > 1) grid.style.gridTemplateColumns = `repeat(${columns}, ${width}px)`
      for (const slot of slots) { slot.style.inlineSize = `${width}px`; slot.style.flex = 'none' }
      // The app sizes these from the real column widths. Follow the synthetic widths here too.
      const gridLeft = grid.getBoundingClientRect().left
      const gap = parseFloat(getComputedStyle(grid).columnGap)
      columnDividers.forEach((divider, index) => {
        divider.style.left = `${slots[index].getBoundingClientRect().right - gridLeft + (gap - divider.offsetWidth) / 2}px`
      })
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
      result.push(headers.map((header, index) => [slots[index].getBoundingClientRect().width, header.getBoundingClientRect().height]))
      if (checkHits) {
        headers.forEach((header, index) => {
          const strip = header.querySelector('.stack-tabs')
          const scroll = strip.scrollLeft
          const visibleClose = control => {
            const style = getComputedStyle(control)
            return style.visibility === 'visible' && style.pointerEvents !== 'none'
          }
          for (const control of header.querySelectorAll('.stack-pill, [role="tab"], .tab-add, .tab-close')) {
            if (control.classList.contains('tab-close') && !visibleClose(control)) continue
            check(control, width, index, strip)
          }
          strip.scrollLeft = scroll
        })
      }
    }
    return { rows: result, points }
  }, { widths: sweepWidths, checkHits })
}

async function wrapWidths(browser, compareWith) {
  const results = []
  for (const count of [1, 2, 3, 4]) {
    // Tabs for every slot start in the same open stack.
    const after = await open(browser, { count })
    const before = await open(browser, { count, dist: compareWith })
    try {
      await visible(pill(after.box, 'primary'))
      for (const view of [before, after]) await visible(view.page.locator('.slots > .slot').nth(count - 1).locator('.chat-header-tabs'))
      assert.deepEqual(await after.page.locator('.tab-stack[data-open] > .stack-pill').evaluateAll(items => items.map(item => item.dataset.groupDrop)), Array(count).fill('primary'))
      const [{ rows: baseline }, { rows: actual }] = await Promise.all([sweep(before.page), sweep(after.page)])
      const max = Math.max(...baseline.flat().map(([, height]) => height))
      assert.equal(max, 80, `main has a two-row header in the ${count}-slot layout`)
      const early = { shrinking: new Set(), growing: new Set() }
      for (let step = 0; step < sweepWidths.length; step++) {
        for (let i = 0; i < count; i++) {
          const [width, height] = actual[step][i]
          const [baseWidth, baseHeight] = baseline[step][i]
          assert.equal(width, sweepWidths[step], 'measured slot width')
          assert.equal(width, baseWidth, 'same width on main')
          assert.ok(height <= max, `${count} slots, slot ${i + 1} at ${width}px has ${height}px (maximum ${max}px)`)
          if (height > baseHeight) early[step < descendingWidths.length ? 'shrinking' : 'growing'].add(width)
        }
      }
      assert.deepEqual(before.errors, [])
      assert.deepEqual(after.errors, [])
      const shrinking = [...early.shrinking].sort((a, b) => a - b)
      const growing = [...early.growing].sort((a, b) => a - b)
      const wraps = [...new Set([...shrinking, ...growing])].sort((a, b) => a - b)
      const firstRow = rows => Math.min(...rows.filter(row => row.every(([, height]) => height === 40)).map(row => row[0][0]))
      results.push({ count, max: Math.max(...actual.flat().map(([, height]) => height)), wraps, shrinking, growing,
        mainFirstRow: firstRow(baseline), candidateFirstRow: firstRow(actual) })
    } finally {
      await Promise.all([before.context.close(), after.context.close()])
    }
  }
  return results
}

async function fixture(t, options) {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const view = await open(browser, options)
  t.after(() => assert.deepEqual(view.errors, []))
  await visible(pill(view.box, 'primary'))
  return view
}

const pillIds = box => box.locator('.stack-pill').evaluateAll(buttons => buttons.map(button => button.dataset.groupDrop))
const background = button => button.evaluate(node => getComputedStyle(node).backgroundColor)
const stackMenu = (page, name = ATTENTION_STACK) => page.getByRole('dialog', { name, exact: true })

async function sizeSlot(page, width) {
  await page.locator('.slots > .slot').first().evaluate(async (slot, size) => {
    slot.style.inlineSize = `${size}px`
    slot.style.flex = 'none'
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
  }, width)
}

if (require.main === module) {
  test('laptop pills follow saved order and underline each open stack from pill through last tab', async t => {
    const { box } = await fixture(t)
    const ids = ['primary', 'factory', 'checks', '']
    assert.deepEqual(await pillIds(box), ids)
    assert.deepEqual(await Promise.all(ids.map(id => background(pill(box, id)))),
      ['rgb(219, 27, 42)', 'rgb(161, 66, 244)', 'rgb(200, 11, 168)', 'rgb(95, 99, 105)'])
    assert.equal(await pill(box, 'factory').locator('.stack-badge').innerText(), '1')
    await pill(box, 'factory').click()
    const lines = await box.locator('.tab-stack[data-open]').evaluateAll(stacks => stacks.map(stack => {
      const pill = stack.querySelector('.stack-pill')
      const tabs = [...stack.querySelectorAll('[role="tab"]')].map(tab => tab.getBoundingClientRect())
      const box = stack.getBoundingClientRect()
      const css = getComputedStyle(stack), line = parseFloat(css.borderBottomWidth)
      return {
        color: css.borderBottomColor, fill: getComputedStyle(pill).backgroundColor, line,
        from: box.left - pill.getBoundingClientRect().left, to: box.right - tabs.at(-1).right,
        clearance: Math.min(...tabs.map(tab => box.bottom - line - tab.bottom)),
      }
    }))
    assert.equal(lines.length, 2)
    for (const { color, fill, line, from, to, clearance } of lines) {
      assert.equal(color, fill)
      assert.equal(line, 2)
      assert.ok(Math.abs(from) < 0.5 && Math.abs(to) < 0.5 && clearance >= -0.5)
    }
  })

  test('opening another stack preserves the shown stack and survives reload', async t => {
    const { page, box } = await fixture(t)
    const primary = pill(box, 'primary'), factory = pill(box, 'factory')
    assert.equal(await factory.getAttribute('aria-expanded'), 'false')
    assert.equal(await primary.getAttribute('title'), 'Holds the open chat')
    await primary.click()
    assert.equal(await primary.getAttribute('aria-expanded'), 'true')
    await factory.click()
    await visible(tab(box, '%9'))
    assert.equal(await tab(box, '%1').count(), 1)
    await page.reload()
    await visible(tab(box, '%9'))
    assert.equal(await factory.getAttribute('aria-expanded'), 'true')
    await page.evaluate(() => localStorage.setItem('tether.openStacks.$1', JSON.stringify(['factory'])))
    await page.reload()
    await visible(tab(box, '%1'))
    assert.equal(await primary.getAttribute('aria-expanded'), 'true')
  })

  test('a chat opened from the rail reveals its closed stack and selected tab', async t => {
    const { page, box } = await fixture(t)
    await sizeSlot(page, 500)
    assert.equal(await pill(box, 'factory').getAttribute('aria-expanded'), 'false')
    await page.locator('.app-rail').getByRole('button', { name: /^Running now:/ }).click()
    await page.getByRole('dialog').getByRole('button', { name: /Factory results/ }).click()
    const selected = tab(box, '%9')
    await visible(selected)
    assert.equal(await selected.getAttribute('aria-selected'), 'true')
    assert.equal(await pill(box, 'factory').getAttribute('aria-expanded'), 'true')
    assert.ok(await selected.evaluate(button => {
      const tab = button.getBoundingClientRect()
      const strip = button.closest('.stack-tabs').getBoundingClientRect()
      return tab.left >= strip.left - 1 && tab.right <= strip.right + 1
    }))
  })

  test('keyboard reaches the pills, opens them, and offers actions on empty and unstacked pills', async t => {
    const { page, box } = await fixture(t)
    const factory = box.getByRole('button', { name: 'Factory and coordinator, 2 tabs, 1 tab needs you, closed', exact: true })
    await pill(box, 'primary').focus()
    await page.keyboard.press('Tab')
    assert.equal(await page.locator(':focus').getAttribute('role'), 'tab')
    await page.keyboard.press('Tab')
    assert.ok(await factory.evaluate(button => button === document.activeElement))
    await page.keyboard.press('Enter')
    await visible(box.getByRole('button', { name: 'Factory and coordinator, 2 tabs, 1 tab needs you, open', exact: true }))
    await page.keyboard.press('Space')
    await visible(factory)
    await page.keyboard.press('Tab')
    assert.equal(await page.locator(':focus').getAttribute('data-group-drop'), 'checks')
    await page.keyboard.press('Enter')
    const emptyMenu = stackMenu(page, EMPTY_STACK)
    await visible(emptyMenu.getByRole('button', { name: 'Start a tab here' }))
    await page.keyboard.press('Escape')
    await pill(box, '').focus()
    await page.keyboard.press('Shift+F10')
    const mainMenu = stackMenu(page, 'Unstacked')
    await visible(mainMenu.getByRole('button', { name: 'New stack…' }))
    await visible(mainMenu.getByRole('button', { name: 'Suggest stacks…' }))
    assert.equal(await mainMenu.getByRole('button', { name: 'Rename stack' }).count(), 0)
    assert.equal(await mainMenu.getByRole('group', { name: 'Stack color' }).count(), 0)
    assert.equal(await pill(box, '').getAttribute('draggable'), null)
  })

  test('color choice posts the stack color and the pill updates', async t => {
    const { page, box, actions } = await fixture(t)
    const factory = pill(box, 'factory')
    await factory.click({ button: 'right' })
    const menu = stackMenu(page)
    const swatches = menu.getByRole('group', { name: 'Stack color' }).getByRole('button')
    assert.equal(await swatches.count(), 9)
    const green = menu.getByRole('button', { name: 'Green' })
    await green.click()
    await menu.waitFor({ state: 'hidden' })
    await visible(box.locator('.tab-stack[data-stack-color="green"] > .stack-pill'))
    assert.equal(await background(factory), 'rgb(24, 128, 56)')
    assert.deepEqual(actions, [{ endpoint: 'groups/color', session: '$1', group: 'factory', color: 'green' }])
  })

  test('a rejected color keeps the saved fill and shows the error in the menu', async t => {
    const { page, box } = await fixture(t, { rejectColor: true })
    const factory = pill(box, 'factory')
    const saved = await background(factory)
    await factory.click({ button: 'right' })
    const menu = stackMenu(page)
    await menu.getByRole('button', { name: 'Blue' }).click()
    await visible(menu.getByText('The stack changed.'))
    assert.equal(await background(factory), saved)
    assert.equal(await menu.getByRole('button', { name: 'Purple' }).getAttribute('aria-pressed'), 'true')
  })

  test('pill dragging reorders stacks without changing their colors', async t => {
    const { page, box, actions } = await fixture(t)
    const checks = pill(box, 'checks'), factory = pill(box, 'factory')
    const before = await background(checks)
    const saved = page.waitForResponse('**/mobile/api/groups/reorder')
    await checks.dragTo(factory, { targetPosition: { x: 4, y: 12 } })
    assert.equal((await saved).status(), 200)
    assert.deepEqual(await pillIds(box), ['primary', 'checks', 'factory', ''])
    assert.deepEqual(actions, [{ endpoint: 'groups/reorder', session: '$1', groups: ['primary', 'checks', 'factory'] }])
    assert.equal(await background(checks), before)
  })

  test('tab drops on a pill and between tabs move the tab into the target stack', async t => {
    const { page, box, actions } = await fixture(t, { viewport: { width: 1740, height: 768 } })
    const move = async (id, x, y) => {
      const button = tab(box, id)
      await button.hover()
      await page.mouse.down()
      await page.mouse.move(x, y, { steps: 5 })
      const saved = page.waitForResponse('**/mobile/api/groups/move')
      await page.mouse.up()
      assert.equal((await saved).status(), 200)
    }
    const factory = pill(box, 'factory')
    const target = await factory.boundingBox()
    await move('%2', target.x + target.width / 2, target.y + target.height / 2)
    await factory.click()
    const destination = box.getByRole('tablist', { name: ATTENTION_STACK })
    await visible(tab(destination, '%2'))
    const [left, right] = await Promise.all(['%9', '%10'].map(id => tab(destination, id).boundingBox()))
    await move('%3', (left.x + left.width + right.x) / 2, left.y + left.height / 2)
    await visible(tab(destination, '%3'))
    assert.deepEqual(actions, [
      { endpoint: 'groups/move', session: '$1', pane: '%2', group: 'factory' },
      { endpoint: 'groups/move', session: '$1', pane: '%3', group: 'factory' },
    ])
  })

  test('at and below minimum widths the active stack name stays full and close buttons follow tab width', async t => {
    const { page, box } = await fixture(t, {
      viewport: { width: 1740, height: 768 },
      titles: ['Compact layout', 'Update the production readiness report', 'Release check', 'Rail fixes'],
    })
    const primary = pill(box, 'primary'), second = tab(box, '%2')
    const close = box.locator('[data-close-for="%2"]')
    const reachable = control => control.evaluate(node => getComputedStyle(node).pointerEvents !== 'none')
    assert.ok((await second.boundingBox()).width >= 160)
    assert.ok(await reachable(close))
    const fourth = tab(box, '%4')
    const naturalWidth = (await fourth.boundingBox()).width
    assert.ok(naturalWidth > 96 && naturalWidth < 160)
    await fourth.hover()
    assert.equal((await fourth.boundingBox()).width, naturalWidth)
    await page.mouse.move(5, 500)
    const activePill = (await primary.boundingBox()).width
    await sizeSlot(page, 600)
    assert.equal((await primary.boundingBox()).width, activePill)
    assert.equal((await second.boundingBox()).width, 96)
    assert.equal((await pill(box, 'factory').boundingBox()).width, 56)
    assert.equal(await pill(box, 'factory').getAttribute('title'), ATTENTION_STACK)
    assert.ok(await reachable(box.locator('[data-close-for="%1"]')))
    assert.ok(!await reachable(close))
    const geometry = button => button.evaluate(tab => {
      const { right, width } = tab.getBoundingClientRect()
      const title = tab.querySelector('.pane-tab-name').getBoundingClientRect()
      const css = getComputedStyle(tab)
      const rightPadding = parseFloat(css.paddingInlineStart) + parseFloat(css.borderInlineEndWidth)
      return { width, titleWidth: title.width, gap: right - rightPadding - title.right }
    })
    // Both a long title and the layout's other narrow tab can use the space beside a hidden close button.
    for (const button of [second, tab(box, '%3')]) {
      const idle = await geometry(button)
      assert.equal(idle.width, 96)
      assert.ok(idle.gap >= 0 && idle.gap <= 8, `title ends ${idle.gap}px before the normal right padding`)
      await button.hover()
      const hovered = await geometry(button)
      assert.equal(hovered.width, idle.width)
      assert.ok(hovered.titleWidth < idle.titleWidth, 'hover reserves room for the close button')
      await page.mouse.move(5, 500)
    }
    const idle = await geometry(second)
    await page.mouse.move(5, 500)
    await second.focus()
    await page.keyboard.press('Shift')
    assert.ok(await reachable(close))
    const focused = await geometry(second)
    assert.equal(focused.width, idle.width)
    assert.ok(focused.titleWidth < idle.titleWidth)
    const center = await close.boundingBox()
    await page.mouse.click(center.x + center.width / 2, center.y + center.height / 2)
    const dialog = page.getByRole('dialog', { name: 'Update the production readiness report', exact: true })
    await visible(dialog.getByRole('alertdialog', { name: /^Close this tab\?/ }))
  })

  test('the pills stay out of the tablet switcher and the noncompact stack row', async t => {
    const { context } = await fixture(t)
    await context.close()
    const browser = await getBrowser()
    t.after(() => browser.close())
    for (const [options, selector] of [
      [{ tablet: true, viewport: { width: 1180, height: 820 } }, '.tablet-shell .group-switch'],
      [{ viewport: { width: 800, height: 768 } }, '.group-row .group-tab'],
    ]) {
      const view = await open(browser, options)
      try {
        await visible(view.page.locator(selector).first())
        assert.equal(await view.page.locator('.stack-pill').count(), 0)
        assert.deepEqual(view.errors, [])
      } finally { await view.context.close() }
    }
  })

  test('shrinking and growing keeps the header within main’s height and each visible control clickable', { timeout: 240000 }, async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    if (BASELINE) {
      const results = await wrapWidths(browser, path.resolve(BASELINE))
      for (const result of results) t.diagnostic(JSON.stringify(result))
      assert.ok(results.every(result => !result.wraps.length))
    }
    for (const count of [1, 2, 3, 4]) {
      // Each synthetic slot needs to remain inside the viewport for elementFromPoint.
      const view = await open(browser, { count, viewport: { width: Math.min(count, 3) * 1400 + 100, height: 768 } })
      try {
        await visible(view.page.locator('.slots > .slot').nth(count - 1).locator('.stack-tabs'))
        const { rows, points } = await sweep(view.page, true)
        for (const row of rows) for (const [width, height] of row) {
          assert.ok(height <= 80, `${width}px: ${height}px`)
          if (width >= (count === 1 ? 1064 : 1112)) assert.equal(height, 40)
        }
        t.diagnostic(`${count} slots: ${points} center and edge hit checks`)
        assert.deepEqual(view.errors, [])
      } finally { await view.context.close() }
    }
  })
}

module.exports = { mockStacks, open, wrapWidths, pill, tab, WIDE }
