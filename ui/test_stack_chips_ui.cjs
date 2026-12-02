// Exercise stacks in the real app. All sessions and writes belong to the fixture.
const assert = require('node:assert/strict')
const path = require('node:path')
const { test } = require('node:test')
const { getBrowser, prefsStore } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const BASELINE = process.env.STACK_CHIPS_BASELINE_DIST
const ORIGIN = 'http://stack-chips.test'
const WIDE = { width: 1366, height: 768 }
const NOW = 1796045400
const MESSAGE = 'The stack fixture is ready.'
const ATTENTION_STACK = 'Factory and coordinator'
const EMPTY_STACK = 'Tether UI fixes'
const GROUPS = [
  { id: 'parent', name: 'Parent of all', project: '' },
  { id: 'factory', name: ATTENTION_STACK, project: '' },
  { id: 'checks', name: EMPTY_STACK, project: '' },
]
const TITLES = [
  'Compact tablet and laptop UI versions', 'B649 offline outbox rebase', 'Audit Tether across all agents',
  'Rail and Recent fix for the compact shell', 'Review the release and deployment plan',
  'Confirm the rollout readiness checks', 'Check the revised production runbook',
]
const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.woff2': 'font/woff2', '.svg': 'image/svg+xml' }
const pane = (id, name, fields = {}) => ({
  id: `%${id}`, tmux_session: '$1', label: `Project:0.${id}`, pane_name: name,
  thread: `fixture-${id}`, state: 'Idle', agent: 'claude', dir: '/work', writable: true, ...fields,
})

async function mockStacks(page, { few, count = 1, primary = '%1', rejectReorder = false, moreNeeds = false, openName, extraStacks = 0 } = {}) {
  const session = (few ? ['Notes', 'Tests'] : TITLES).map((name, index) => pane(index + 1, name, { group: 'parent' }))
  Object.assign(session[0], { id: primary, worktree: 'release-review', reviewers: few ? [] : ['%3'] })
  if (!few) {
    session.push(
      pane(11, 'Check the build', { task: primary, task_depth: 1, task_role: 'Review', state: 'Approval' }),
      pane(12, 'Update tests', { task: primary, task_depth: 1, task_role: 'Worker' }),
    )
  }
  session.push(
    pane(8, 'Loose notes', { finished: NOW - 20 }),
    pane(9, 'Review the factory results', { group: 'factory', state: 'Approval' }),
    pane(10, 'Stack fold and context design', { group: 'factory', state: moreNeeds ? 'Input needed' : 'Working' }),
  )
  let groups = structuredClone(GROUPS)
  if (openName) groups[0].name = openName
  groups.push(...Array.from({ length: extraStacks }, (_, index) => ({ id: `extra-${index}`, name: `Extra stack ${index}`, project: '' })))
  const preferences = {
    selected: primary, voiceOff: false, voiceSound: false, sideMode: 'sessions', recentStrip: false,
    sidePins: few ? [] : [{ pane: '%3' }],
    layout: { desktop: { count, sidebar: !few, inbox: false, panes: session.slice(0, count).map(item => item.id) } },
  }
  const prefs = prefsStore({ prefs: preferences })
  const actions = []
  await page.addInitScript(({ preferences, now }) => {
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify(preferences))
    localStorage.setItem('tether.backlog.seen', '1')
    localStorage.setItem('tether.groupLastTab', JSON.stringify({ '$1/factory': '%10' }))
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
        if (rejectReorder) return route.fulfill({ status: 409, json: { error: 'The stack order changed.' } })
        groups = data.groups.map(id => groups.find(group => group.id === id))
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

const testTabRow = '.chat-header-tabs'
const area = box => box.locator('.group-closed')
const header = page => page.locator('.chat-panel > .chat-header').first()
const chip = (box, name) => area(box).getByRole('button', { name })
const moreChip = box => chip(box, /^\+\d+ more stacks?/)
const stackPicker = page => page.getByRole('dialog', { name: 'Stacks', exact: true })
const visible = locator => locator.waitFor({ state: 'visible' })
const closeDialog = async (page, dialog) => { await page.keyboard.press('Escape'); await dialog.waitFor({ state: 'hidden' }) }

async function open(t, { browser, dist = DIST, tablet = false, viewport = WIDE, ...options } = {}) {
  if (!browser) { browser = await getBrowser(); t.after(() => browser.close()) }
  const context = await browser.newContext({ viewport, hasTouch: tablet, isMobile: tablet, reducedMotion: 'reduce', serviceWorkers: 'block' })
  t.after(() => context.close())
  const page = await context.newPage()
  page.setDefaultTimeout(7000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  page.on('console', message => { if (message.text().startsWith('Tether stopped:')) errors.push(message.text()) })
  await page.route('**/*', route => {
    const url = new URL(route.request().url())
    if (url.origin !== ORIGIN || !url.pathname.startsWith('/chat/')) return route.abort('blockedbyclient')
    const file = path.resolve(dist, url.pathname.slice('/chat/'.length) || 'index.html')
    if (!file.startsWith(dist + path.sep)) return route.abort('blockedbyclient')
    return route.fulfill({ path: file, contentType: TYPES[path.extname(file)] || 'application/octet-stream' })
  })
  const actions = await mockStacks(page, options)
  await page.goto(ORIGIN + '/chat/?session=%251', { waitUntil: 'domcontentloaded' })
  try { await visible(page.locator('.chat-page .chat-scroll').first().getByText(MESSAGE)) }
  catch (error) { throw new Error(`${error.message}\n${errors.join('\n')}\n${(await page.locator('body').innerText()).slice(0, 500)}`, { cause: error }) }
  await page.evaluate(() => document.fonts.ready)
  return { page, box: header(page), actions, errors }
}

async function settle(page) {
  // The first frame delivers resize observations. The next lays out the fitted buttons.
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(resolve)))))
}

async function sizeSlot(page, width) {
  await page.locator('.slots > .slot').first().evaluate((slot, width) => {
    const grid = slot.parentElement
    if (grid.classList.contains('multi')) {
      const columns = getComputedStyle(grid).gridTemplateColumns.split(' ').length
      grid.style.gridTemplateColumns = `repeat(${columns}, ${width}px)`
    }
    slot.style.inlineSize = `${width}px`
    slot.style.flex = 'none'
  }, width)
  await settle(page)
}

async function measure(box) {
  return box.evaluate(header => {
    const viewport = header.querySelector('.pane-tabs').getBoundingClientRect()
    const row = header.querySelector('.chat-header-tabs').getBoundingClientRect()
    const add = header.querySelector('.tab-add').getBoundingClientRect()
    const area = header.querySelector('.group-closed')
    const chips = [...(area?.querySelectorAll('button') ?? [])].map(button => ({
      height: button.getBoundingClientRect().height, x: button.getBoundingClientRect().x, label: button.getAttribute('aria-label'),
    }))
    return {
      header: header.getBoundingClientRect().height, row: row.width, rowHeight: row.height, addRight: add.right,
      firstX: header.querySelector('[role=tab]').getBoundingClientRect().x, scroller: viewport.width,
      messages: header.parentElement.querySelector('.chat-page .chat-scroll').getBoundingClientRect().height,
      area: area?.getBoundingClientRect().width ?? 0, chips,
    }
  })
}

async function compare(t, browser, after, options = {}) {
  if (BASELINE) {
    const before = await open(t, { browser, dist: path.resolve(BASELINE), ...options })
    return { before, restore: async () => before.page.close() }
  }
  const style = await after.page.addStyleTag({ content: '.group-closed-slot { display: none !important; }' })
  return { before: after, restore: async () => style.evaluate(element => element.remove()) }
}

if (require.main === module) {
  test('seven tabs keep the header and message height while the closed stacks use their row budget', async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    const after = await open(t, { browser })
    await visible(area(after.box))
    assert.equal(await after.box.getByRole('tab').count(), 7)
    assert.equal(await after.page.locator('.recent-tabs-row').count(), 0)
    const widths = [1366, 1200, 1024, 800, 500]
    const sample = async ({ page, box }) => {
      const measures = []
      for (const width of widths) {
        await page.setViewportSize(width >= 900 ? { width, height: WIDE.height } : WIDE)
        if (width < 900) await sizeSlot(page, width)
        else await settle(page)
        measures.push(await measure(box))
      }
      return measures
    }
    const measured = await sample(after)
    await after.page.setViewportSize(WIDE)
    await after.page.locator('.slots > .slot').first().evaluate(slot => { slot.style.inlineSize = ''; slot.style.flex = '' })
    const { before, restore } = await compare(t, browser, after)
    const original = await sample(before)
    await restore()
    assert.equal(original[0].messages, 509.5)
    assert.equal(measured[0].messages, 509.5)
    for (let index = 0; index < widths.length; index++) {
      const actual = measured[index], baseline = original[index]
      t.diagnostic(JSON.stringify({ width: widths[index], row: actual.row, area: actual.area, chips: actual.chips.length,
        gapAfterAdd: actual.chips[0]?.x - actual.addRight,
        firstX: [baseline.firstX, actual.firstX], scroller: [baseline.scroller, actual.scroller], header: [baseline.header, actual.header] }))
      assert.equal(actual.header, baseline.header)
      assert.equal(actual.firstX, baseline.firstX)
      assert.equal(actual.rowHeight, 40)
      assert.ok(actual.area > 0 && actual.area <= actual.row / 4)
      assert.ok(actual.scroller >= 160)
      assert.ok(actual.chips.every(item => item.height === 28 && item.x >= actual.addRight))
    }
    assert.deepEqual(measured.map(actual => actual.chips[0].x - actual.addRight), widths.map(() => 4),
      'the first chip starts 4px after + even after some chips fold')
    for (let index = 0; index < widths.length; index++) {
      const actual = measured[index]
      assert.ok(Math.abs(actual.scroller + actual.area - original[index].scroller) < 0.05,
        `${widths[index]}px: only the space the chips use comes out of the scroller`)
    }
    assert.deepEqual(after.errors, [])
  })

  test('a short strip fits all chips in its free space without wrapping the header', async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    const after = await open(t, { browser, few: true })
    await visible(chip(after.box, /^Tether UI fixes/))
    const actual = await measure(after.box)
    const { before, restore } = await compare(t, browser, after, { few: true })
    const baseline = await measure(before.box)
    await restore()
    assert.equal(baseline.header, 40)
    assert.equal(actual.header, baseline.header)
    assert.equal(actual.scroller, baseline.scroller)
    assert.equal(actual.firstX, baseline.firstX)
    assert.ok(actual.area > actual.row / 4)
    assert.equal(actual.chips.length, 3)
    t.diagnostic(JSON.stringify({ few: true, row: actual.row, area: actual.area, chips: actual.chips.length,
      firstX: [baseline.firstX, actual.firstX], scroller: [baseline.scroller, actual.scroller], header: [baseline.header, actual.header] }))
    assert.deepEqual(after.errors, [])
  })

  test('headers match the baseline across a shrink and grow sweep in layouts of one to four slots', { timeout: 150000 }, async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    const descending = [1366, ...Array.from({ length: 68 }, (_, index) => 280 + index * 16).reverse()]
    const widths = [...descending, ...descending.slice(0, -1).reverse()]
    const sweep = (page, widths) => page.evaluate(async widths => {
      const slots = [...document.querySelectorAll('.slots > .slot')]
      const grid = slots[0].parentElement
      const columns = getComputedStyle(grid).gridTemplateColumns.split(' ').length
      const headers = slots.map(slot => slot.querySelector('.chat-panel > .chat-header'))
      const result = []
      for (const width of widths) {
        if (slots.length > 1) grid.style.gridTemplateColumns = `repeat(${columns}, ${width}px)`
        for (const slot of slots) { slot.style.inlineSize = `${width}px`; slot.style.flex = 'none' }
        // Complete the ResizeObserver and React update before sampling the next width.
        for (let frame = 0; frame < 3; frame++) await new Promise(requestAnimationFrame)
        result.push(headers.map((header, index) => [slots[index].getBoundingClientRect().width, header.getBoundingClientRect().height]))
      }
      return result
    }, widths)
    for (const count of [1, 2, 3, 4]) {
      // Short tabs cross a real one-to-two-row boundary. Long strips stay at two rows over much of this range.
      const options = { count, few: true }
      const after = await open(t, { browser, ...options })
      await sizeSlot(after.page, 1366)
      await visible(area(after.box))
      await after.page.locator('.slots > .slot').nth(count - 1).locator(testTabRow).waitFor()
      const actual = await sweep(after.page, widths)
      const { before, restore } = await compare(t, browser, after, options)
      const baseline = await sweep(before.page, widths)
      await restore()
      assert.deepEqual(actual, baseline, `${count} slots`)
      for (let index = 0; index < widths.length; index++) assert.deepEqual(actual[index].map(pair => pair[0]), Array(count).fill(widths[index]))
      const heights = new Set(actual.flat().map(pair => pair[1]))
      assert.ok(heights.has(40) && heights.has(80), `${count} slots cross a wrap threshold`)
      t.diagnostic(`${count} slots: ${widths.length} widths × ${count} headers agree (${[...heights].sort().join('/')}px)`)
      assert.deepEqual(after.errors, [])
      await after.page.close()
    }
  })

  test('fold attention last, expose the summed badge at 500px, and make the 330px row match the original', async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    const after = await open(t, { browser, moreNeeds: true })
    const { page, box } = after
    await visible(chip(box, /^Factory and coordinator, 2 tabs, 2 tabs need you$/))
    assert.equal(await chip(box, /^Tether UI fixes/).count(), 0)
    await visible(moreChip(box))
    await sizeSlot(page, 500)
    const overflow = chip(box, /^\+3 more stacks, 2 tabs need you$/)
    await visible(overflow)
    assert.equal(await area(box).getByRole('button').count(), 1)
    assert.equal(await overflow.locator('.group-badge').innerText(), '2')
    await overflow.click()
    const dialog = stackPicker(page)
    assert.equal(await dialog.locator('.group-list-row').count(), 4)
    await visible(dialog.getByRole('button', { name: 'New stack' }))
    await visible(dialog.getByRole('button', { name: 'Suggest stacks…' }))
    await closeDialog(page, dialog)
    await sizeSlot(page, 330)
    assert.equal(await area(box).count(), 0)
    const actual = await measure(box)
    const { before, restore } = await compare(t, browser, after, { moreNeeds: true })
    await sizeSlot(before.page, 330)
    assert.deepEqual(actual, await measure(before.box))
    await restore()
    assert.deepEqual(after.errors, [])
  })

  test('overflow keeps stack search for a longer list', async t => {
    const { page, box, errors } = await open(t, { extraStacks: 9 })
    await sizeSlot(page, 500)
    const overflow = chip(box, /^\+12 more stacks, 1 tab needs you$/)
    await visible(overflow)
    await overflow.click()
    const dialog = stackPicker(page)
    await dialog.getByRole('searchbox', { name: 'Find a stack' }).fill('factory')
    assert.equal(await dialog.locator('.group-list-row').count(), 1)
    await visible(dialog.getByRole('button', { name: /^Factory and coordinator/ }))
    assert.deepEqual(errors, [])
  })

  test('long stack names still leave 160px for the tabs, then release the entire row when overflow cannot fit', async t => {
    const { page, box, errors } = await open(t, { openName: 'Parent of all across the release project' })
    await visible(area(box))
    await sizeSlot(page, 520)
    const actual = await measure(box)
    assert.ok(actual.area > 0 && actual.area < actual.row / 4)
    assert.ok(actual.scroller >= 160)
    await sizeSlot(page, 400)
    assert.equal(await area(box).count(), 0)
    assert.deepEqual(errors, [])
  })

  test('stack buttons and overflow are keyboard stops with full names and counts', async t => {
    const { page, box, errors } = await open(t)
    const needs = chip(box, /^Factory and coordinator, 2 tabs, 1 tab needs you$/)
    await visible(needs)
    assert.equal(await needs.getAttribute('title'), `${ATTENTION_STACK}, 2 tabs, 1 tab needs you`)
    assert.equal(await needs.locator('.group-name').evaluate(name => name.getBoundingClientRect().width), 72)
    const buttons = area(box).getByRole('button')
    assert.ok(await buttons.count() >= 2)
    await box.locator('.tab-add').focus()
    for (const button of await buttons.all()) {
      await page.keyboard.press('Tab')
      assert.equal(await button.evaluate(element => element === document.activeElement), true)
    }
    await page.keyboard.press('Enter')
    await visible(stackPicker(page))
    await closeDialog(page, stackPicker(page))
    await needs.focus()
    await page.keyboard.press('Enter')
    await visible(page.locator('.slot .chat-panel[data-pane="%10"]'))
    assert.deepEqual(errors, [])
  })

  test('named chips use the stack menu and reorder API, while Unstacked never starts a slot drag', async t => {
    const { page, box, actions, errors } = await open(t, { few: true, count: 2, viewport: { width: 1600, height: 768 } })
    await sizeSlot(page, 1440)
    const empty = chip(box, /^Tether UI fixes, 0 tabs, idle$/)
    const factory = chip(box, /^Factory and coordinator/)
    const unstacked = chip(box, /^Unstacked, 1 tab, done$/)
    await visible(empty)
    assert.equal(await unstacked.getAttribute('draggable'), 'false')
    await unstacked.click({ button: 'right' })
    assert.equal(await page.locator('dialog[open]').count(), 0)
    await empty.click()
    const emptyMenu = page.getByRole('dialog', { name: EMPTY_STACK, exact: true })
    await visible(emptyMenu.getByRole('button', { name: 'New tab here' }))
    await closeDialog(page, emptyMenu)
    await factory.click({ button: 'right' })
    const menu = page.getByRole('dialog', { name: ATTENTION_STACK, exact: true })
    await visible(menu.getByRole('button', { name: 'Rename stack' }))
    await closeDialog(page, menu)
    await factory.focus()
    await page.keyboard.press('Shift+F10')
    await visible(menu)
    await closeDialog(page, menu)

    const drags = await unstacked.evaluate(button => {
      const header = button.closest('header')
      const attempt = target => {
        target.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, pointerType: 'mouse' }))
        const dataTransfer = new DataTransfer()
        const accepted = header.dispatchEvent(new DragEvent('dragstart', { bubbles: true, cancelable: true, dataTransfer }))
        return [accepted, dataTransfer.types.includes('application/x-tether-slot')]
      }
      return [attempt(button.querySelector('.group-name')), attempt(header)]
    })
    assert.deepEqual(drags, [[false, false], [true, true]])

    const saved = page.waitForResponse('**/mobile/api/groups/reorder')
    await empty.dragTo(factory, { targetPosition: { x: 4, y: 14 } })
    assert.equal((await saved).status(), 200)
    assert.deepEqual(actions, [{ endpoint: 'groups/reorder', session: '$1', groups: ['parent', 'checks', 'factory'] }])
    assert.equal(await area(box).getByRole('button').nth(1).getAttribute('data-group-drop'), 'checks')
    assert.deepEqual(errors, [])
  })

  test('a rejected reorder restores the saved chips and reports the API error', async t => {
    const { page, box, actions, errors } = await open(t, { few: true, rejectReorder: true })
    const empty = chip(box, /^Tether UI fixes/)
    const factory = chip(box, /^Factory and coordinator/)
    await visible(empty)
    const response = page.waitForResponse('**/mobile/api/groups/reorder')
    await empty.dragTo(factory, { targetPosition: { x: 4, y: 14 } })
    assert.equal((await response).status(), 409)
    await visible(page.getByText('The stack order changed.', { exact: true }))
    assert.equal(await area(box).getByRole('button').nth(1).getAttribute('data-group-drop'), 'factory')
    assert.equal(actions.length, 1)
    assert.deepEqual(errors, [])
  })

  test('a tab dropped on a chip moves, and dragging across overflow opens the stack picker', async t => {
    const { page, box, actions, errors } = await open(t)
    const source = box.getByRole('tab').first()
    const startDrag = async target => {
      await visible(target)
      await source.hover()
      const point = await target.boundingBox()
      await page.mouse.down()
      await page.mouse.move(point.x + point.width / 2, point.y + point.height / 2, { steps: 5 })
    }
    await sizeSlot(page, 500)
    await startDrag(moreChip(box))
    await visible(stackPicker(page))
    await page.mouse.up()
    await stackPicker(page).waitFor({ state: 'hidden' })
    assert.deepEqual(actions, [])
    await sizeSlot(page, 1068)
    const target = chip(box, /^Factory and coordinator/)
    await startDrag(target)
    assert.ok(await target.evaluate(button => button.classList.contains('drop-over')))
    const moved = page.waitForResponse('**/mobile/api/groups/move')
    await page.mouse.up()
    assert.equal((await moved).status(), 200)
    assert.deepEqual(actions, [{ endpoint: 'groups/move', session: '$1', pane: '%1', group: 'factory' }])
    assert.deepEqual(errors, [])
  })

  test('only the desktop compact shell shows chips', async t => {
    const browser = await getBrowser()
    t.after(() => browser.close())
    const desktop = await open(t, { browser })
    await visible(area(desktop.box))
    await desktop.page.close()
    const tablet = await open(t, { browser, tablet: true, viewport: { width: 1180, height: 820 } })
    await visible(tablet.page.locator('.tablet-shell .group-switch'))
    assert.equal(await area(tablet.box).count(), 0)
    await tablet.box.locator('.group-switch').click()
    await visible(stackPicker(tablet.page))
    await closeDialog(tablet.page, stackPicker(tablet.page))
    assert.deepEqual(tablet.errors, [])
    await tablet.page.close()
    const classic = await open(t, { browser, viewport: { width: 800, height: 768 } })
    await visible(classic.page.locator('.group-row').getByRole('button', { name: /^Parent of all, / }))
    assert.equal(await area(classic.page).count(), 0)
    assert.deepEqual(classic.errors, [])
  })

  test('hover preview waits 400ms, stays open under the pointer, and jumps straight to a tab', async t => {
    const { page, box, errors } = await open(t)
    const trigger = chip(box, /^Factory and coordinator/)
    await visible(trigger)
    await trigger.focus()
    const anchor = await trigger.boundingBox()
    const preview = page.getByRole('group', { name: `Tabs in ${ATTENTION_STACK}` })
    await page.clock.install({ time: new Date(NOW * 1000) })
    await page.clock.pauseAt(new Date((NOW + 30) * 1000))
    const hover = () => page.mouse.move(anchor.x + anchor.width / 2, anchor.y + anchor.height / 2)
    await hover()
    await page.clock.runFor(399)
    assert.equal(await preview.count(), 0)
    await page.clock.runFor(1)
    await visible(preview)
    assert.equal(await trigger.evaluate(element => element === document.activeElement), true)
    const approval = preview.getByRole('button', { name: 'Review the factory results, needs you' })
    const working = preview.getByRole('button', { name: 'Stack fold and context design, working' })
    assert.equal(await approval.locator('.state-dot.approval').count(), 1)
    assert.equal(await working.locator('.state-dot.working').evaluate(dot => getComputedStyle(dot).animationName), 'none')
    assert.equal(await approval.getAttribute('tabindex'), '-1')
    const panel = await preview.boundingBox()
    await page.mouse.move(anchor.x + anchor.width / 2, panel.y + 9, { steps: 5 })
    await visible(preview)
    await page.keyboard.press('Escape')
    await preview.waitFor({ state: 'hidden' })
    assert.equal(await trigger.evaluate(element => element === document.activeElement), true)
    await page.mouse.move(anchor.x - 30, anchor.y + 80)
    await hover()
    await page.clock.runFor(400)
    await visible(approval)
    const tab = await approval.boundingBox()
    await page.mouse.move(anchor.x + anchor.width / 2, tab.y + tab.height / 2, { steps: 5 })
    await page.mouse.click(tab.x + tab.width / 2, tab.y + tab.height / 2)
    await visible(page.locator('.slot .chat-panel[data-pane="%9"]'))
    assert.equal(await preview.count(), 0)
    assert.deepEqual(errors, [])
  })

  test('hover preview ignores keyboard focus and touch, and closes when the pointer leaves', async t => {
    const { page, box, errors } = await open(t, { few: true })
    const trigger = chip(box, /^Unstacked/)
    await visible(trigger)
    const anchor = await trigger.boundingBox()
    const preview = page.getByRole('group', { name: 'Tabs in Unstacked' })
    await page.clock.install({ time: new Date(NOW * 1000) })
    await page.clock.pauseAt(new Date((NOW + 30) * 1000))
    await trigger.focus()
    await trigger.dispatchEvent('pointerover', { pointerType: 'touch', bubbles: true })
    await page.clock.runFor(401)
    assert.equal(await preview.count(), 0)
    const hover = () => page.mouse.move(anchor.x + anchor.width / 2, anchor.y + anchor.height / 2)
    const away = () => page.mouse.move(10, WIDE.height / 2)
    await hover()
    await page.clock.runFor(399)
    await away()
    await page.clock.runFor(1)
    assert.equal(await preview.count(), 0)
    await hover()
    await page.clock.runFor(400)
    await visible(preview.getByRole('button', { name: 'Loose notes, done' }))
    await away()
    await preview.waitFor({ state: 'hidden' })
    assert.deepEqual(errors, [])
  })
}

module.exports = { mockStacks, MESSAGE, ATTENTION_STACK }
