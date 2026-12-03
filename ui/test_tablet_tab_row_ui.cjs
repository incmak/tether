// Exercise the shared row in the real tablet shell. All sessions and writes are fixtures.
const assert = require('node:assert/strict')
const { mkdir } = require('node:fs/promises')
const path = require('node:path')
const { test } = require('node:test')
const { getBrowser, pageCdp } = require('./browser_test_helper.cjs')
const { checkStackPaint, open, pill, tab } = require('./test_stack_groups_ui.cjs')

const rowOf = page => page.locator('.tablet-shell .workspace > .workspace-tabs')
const show = locator => locator.waitFor({ state: 'visible' })
const hide = locator => locator.waitFor({ state: 'hidden' })
const shot = async (page, name) => {
  if (!process.env.SHOTS) return
  await mkdir(process.env.SHOTS, { recursive: true })
  await page.screenshot({ path: path.join(process.env.SHOTS, name + '.png'), animations: 'disabled' })
}
const fixture = (browser, options) => open(browser, {
  tablet: true, viewport: { width: 1180, height: 820 }, readable: 'workspace',
  openStacks: ['primary', 'factory', 'checks', ''], otherSession: true,
  prefsOverrides: { recentTabs: ['%201', '%8', '%2'], sidePins: [{ pane: '%8' }] },
  ...options,
})
const panelButton = page => page.getByRole('button', { name: /^Sessions panel/ })

async function center(locator) {
  await locator.scrollIntoViewIfNeeded()
  const rect = await locator.boundingBox()
  return { x: rect.x + rect.width / 2, y: rect.y + rect.height / 2 }
}

const touchInput = page => {
  const send = (type, point) => pageCdp(page).send('Input.dispatchTouchEvent', { type, touchPoints: point ? [point] : [] })
  return { down: point => send('touchStart', point), move: point => send('touchMove', point), up: () => send('touchEnd'), cancel: () => send('touchCancel') }
}

async function checkMenu(menu, selector, minHeight = 44) {
  await show(menu)
  const ancestor = await menu.evaluate(node => {
    for (let parent = node.parentElement; parent; parent = parent.parentElement) {
      const { overflowX, overflowY } = getComputedStyle(parent)
      if ([overflowX, overflowY].some(value => ['auto', 'scroll', 'hidden'].includes(value))) {
        return `${parent.localName}.${parent.className} (${overflowX}, ${overflowY})`
      }
    }
    return null
  })
  assert.equal(ancestor, null, 'the menu sits outside the scrolling containers')
  const rows = await menu.locator(selector).all()
  assert.ok(rows.length > 0, selector)
  for (const row of rows) {
    const hit = await row.evaluate(node => {
      node.scrollIntoView({ block: 'center', inline: 'nearest' })
      const box = node.getBoundingClientRect()
      return {
        height: box.height,
        width: box.width,
        text: node.textContent.trim(),
        exposed: node.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2)),
      }
    })
    assert.ok(hit.height >= minHeight && hit.width >= 24 && hit.exposed, JSON.stringify(hit))
  }
  await menu.evaluate(node => { node.scrollTop = 0; node.querySelector('ul')?.scrollTo(0, 0) })
}

test('the tablet uses the shared row and touch targets across the approved sizes', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  for (const theme of ['light', 'dark']) for (const [width, height, panel] of [
    [1180, 820, false], [1024, 768, false], [1024, 768, true], [1366, 1024, false], [1024, 1366, false],
  ]) {
    await t.test(`${width}×${height} ${theme}, panel ${panel ? 'open' : 'closed'}`, async () => {
      const { page, context, errors } = await fixture(browser, { theme, viewport: { width, height } })
      try {
        const row = rowOf(page)
        await show(row)
        if (panel) await panelButton(page).tap()
        assert.equal(await row.getByRole('tab').count(), 16)
        assert.equal(await row.locator('.stack-pill').count(), 4)
        assert.equal(await page.locator('.chat-header-tabs, .group-switch, .phone-tabbar, .with-rail, .slots').count(), 0)
        assert.equal(await row.getAttribute('data-tab-fit'), 'squeeze')
        await show(page.locator('.tablet-rail .tablet-rail-panel'))
        await show(page.locator('.composer textarea'))
        const geometry = await row.evaluate(node => {
          const rect = el => el.getBoundingClientRect()
          const size = el => [rect(el).width, rect(el).height]
          const all = selector => [...node.querySelectorAll(selector)]
          const tools = node.nextElementSibling?.querySelector('.workspace-slot-tools') ?? document.querySelector('.workspace-slot-tools')
          const strip = node.querySelector('.pane-tabs')
          return {
            row: rect(node).toJSON(), tools: rect(tools).toJSON(),
            tabs: all('.workspace-tab-cell').map(size), close: all('.tab-close').filter(el => rect(el).width > 0).map(size),
            active: size(node.querySelector('.workspace-tab-cell[data-current]')),
            pills: all('.stack-pill').map(size), add: size(node.querySelector('.tab-add')),
            recent: size(node.querySelector('.recent-picker-toggle')),
            toolButtons: [...tools.querySelectorAll('.chat-header-tools > .icon-button, .keys-container > .icon-button')].map(size),
            badge: node.querySelector('.stack-badge').textContent,
            stackLine: getComputedStyle(node.querySelector('.tab-stack[data-open] .workspace-stack-pill')).boxShadow,
            fill: getComputedStyle(node.querySelector('.workspace-tab-cell[data-current]')).backgroundColor,
            toolFill: getComputedStyle(tools).backgroundColor,
            pan: getComputedStyle(strip).touchAction,
          }
        })
        assert.equal(geometry.row.x, panel ? 316 : 60)
        assert.equal(geometry.row.height, 40)
        assert.equal(geometry.tools.height, 36)
        assert.equal(geometry.tools.bottom - geometry.row.top, 76)
        assert.deepEqual(geometry.active, [184, 34])
        assert.deepEqual(geometry.close, [[28, 28]])
        assert.ok(geometry.tabs.every(([w, h]) => w >= 44 && h === 34), JSON.stringify(geometry.tabs))
        assert.ok(geometry.pills.every(([w, h]) => w >= 44 && h === 34), JSON.stringify(geometry.pills))
        assert.deepEqual(geometry.add, [34, 34])
        assert.deepEqual(geometry.recent, [34, 34])
        assert.ok(geometry.toolButtons.length >= 4 && geometry.toolButtons.every(([w, h]) => w === 32 && h === 32))
        assert.equal(geometry.badge, '1')
        assert.match(geometry.stackLine, /0px -2px 0px 0px inset/)
        assert.equal(geometry.fill, geometry.toolFill)
        assert.equal(geometry.pan, 'pan-x')
        const paint = await checkStackPaint(page, [geometry.row.width])
        assert.deepEqual(paint.failures, [])
        assert.deepEqual(paint.shortNames, [])
        await row.evaluate(node => node.style.removeProperty('inline-size'))
        await shot(page, `${width}x${height}-${panel ? 'open' : 'closed'}-${theme}`)
        const pinned = await row.evaluate(node => {
          const strip = node.querySelector('.pane-tabs')
          const add = node.querySelector('.tab-add'), recent = node.querySelector('.recent-picker-toggle')
          const x = el => el.getBoundingClientRect().x
          const before = [x(recent), x(add)]
          strip.scrollLeft = strip.scrollWidth
          return { before, after: [x(recent), x(add)], left: strip.scrollLeft, right: innerWidth - add.getBoundingClientRect().right }
        })
        if (width <= 1024) assert.ok(pinned.left > 0)
        assert.deepEqual(pinned.before, pinned.after)
        assert.ok(pinned.right >= 0 && pinned.right <= 6)
        assert.deepEqual(errors, [])
      } finally { await context.close() }
    })
  }
})

test('the tablet menus stay exposed, and Recent and tab fit use the saved device prefs', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  for (const theme of ['light', 'dark']) {
    const { context, page, errors } = await fixture(browser, { theme, openStacks: ['primary', 'factory'] })
    try {
      const row = rowOf(page)
      const add = row.locator('.tab-add')
      const recent = row.getByRole('button', { name: 'Recent tabs', exact: true })
      const rowMenu = page.getByRole('dialog', { name: 'Tab row', exact: true })
      const tabMenu = page.getByRole('dialog', { name: /^Fix redundant status badges/ })
      const groupMenu = page.getByRole('dialog', { name: 'Parent of all', exact: true })
      const picker = page.getByRole('dialog', { name: 'Recent tabs', exact: true })
      const modeMenu = page.getByRole('dialog', { name: 'Recent tabs mode' })
      const dismiss = async menu => { await page.keyboard.press('Escape'); await hide(menu) }
      await add.click({ button: 'right' })
      await checkMenu(rowMenu, '[role^="menuitem"]')
      await shot(page, `row-menu-${theme}`)
      await rowMenu.getByRole('menuitemradio', { name: 'Scroll sideways' }).tap()
      await hide(rowMenu)
      assert.equal(await row.getAttribute('data-tab-fit'), 'scroll')
      assert.equal((await row.locator('.workspace-tab-cell[data-current]').boundingBox()).width, 184)
      await tab(row, '%2').click({ button: 'right' })
      await checkMenu(tabMenu, '.action-list > button, [role="menuitemradio"]')
      await show(tabMenu.getByRole('heading', { name: /^Fix redundant status badges/ }))
      await shot(page, `tab-menu-${theme}`)
      await tabMenu.getByRole('menuitemradio', { name: 'Squeeze to fit' }).tap()
      await hide(tabMenu)

      await pill(row, 'primary').press('Shift+F10')
      await checkMenu(groupMenu, '.action-list > button')
      await show(groupMenu.getByRole('heading', { name: 'Parent of all' }))
      await dismiss(groupMenu)
      assert.ok(await pill(row, 'primary').evaluate(node => node === document.activeElement))
      await recent.tap()
      await checkMenu(picker, '.recent-pick')
      await shot(page, `recent-dropdown-${theme}`)
      await picker.getByRole('searchbox').fill('no such chat')
      await show(picker.getByText('No matching tabs'))
      await picker.getByRole('searchbox').fill('weekly plan')
      await picker.getByRole('searchbox').press('Enter')
      await show(page.locator('.chat-panel[data-pane="%201"]'))
      assert.equal(await row.getByRole('tab').count(), 1, 'the row follows the open chat session')

      await recent.click({ button: 'right' })
      await checkMenu(modeMenu, '[role="menuitemradio"]')
      await modeMenu.getByRole('menuitemradio', { name: 'Strip', exact: true }).tap()
      await hide(modeMenu)
      await recent.tap()
      const strip = page.locator('.recent-tabs-row')
      await show(strip)
      assert.ok((await strip.locator('.recent-open').first().boundingBox()).height >= 44)
      await strip.getByRole('button', { name: /^Lead integration reviews/ }).tap()
      await show(page.locator('.chat-panel[data-pane="%1"]'))
      await shot(page, `recent-strip-${theme}`)
      await page.reload()
      await show(strip)
      assert.equal(await row.getAttribute('data-tab-fit'), 'squeeze')
      await strip.getByRole('button', { name: 'Hide tabs and layout strip' }).tap()
      await hide(strip)
      await pill(row, 'primary').tap()
      const raised = row.locator('.workspace-stack-pill:has([data-shows-chat])')
      await show(raised)
      await shot(page, `collapsed-active-stack-${theme}`)
      await show(page.locator('.chat-panel[data-pane="%1"]'))
      assert.deepEqual(errors, [])
    } finally { await context.close() }
  }
})

test('touch opens each menu at 500 ms and the next tap acts once', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context, errors } = await fixture(browser, { openStacks: ['primary'] })
  t.after(() => context.close())
  const row = rowOf(page), add = row.locator('.tab-add')
  const recent = row.getByRole('button', { name: 'Recent tabs', exact: true })
  const stack = pill(row, 'primary')
  const next = tab(row, '%2')
  const tabMenu = page.getByRole('dialog', { name: /^Fix redundant status badges/ })
  const stackMenu = page.getByRole('dialog', { name: 'Parent of all', exact: true })
  const recentMenu = page.getByRole('dialog', { name: 'Recent tabs mode' })
  const rowMenu = page.getByRole('dialog', { name: 'Tab row', exact: true })
  const recentList = page.getByRole('dialog', { name: 'Recent tabs', exact: true })
  const newTab = page.locator('dialog.task-pop')
  await show(row)
  const dismiss = async menu => { await page.keyboard.press('Escape'); await hide(menu) }
  const time = new Date('2026-12-03T05:00:00Z')
  await page.clock.install({ time })
  await page.clock.pauseAt(new Date(time.getTime() + 1000))
  const touch = touchInput(page)
  await touch.down(await center(next))
  await touch.cancel()
  await page.clock.runFor(500)
  assert.equal(await tabMenu.isVisible(), false)
  const hold = async (point, menu) => {
    await touch.down(point)
    await page.clock.runFor(499)
    assert.equal(await menu.isVisible(), false)
    await page.clock.runFor(1)
    await show(menu)
    await touch.up()
    await show(menu)
    await dismiss(menu)
  }
  await hold(await center(next), tabMenu)
  assert.equal(await next.getAttribute('aria-selected'), 'false')
  await next.tap()
  await show(page.locator('.chat-panel[data-pane="%2"]'))
  assert.equal(await next.getAttribute('aria-selected'), 'true')

  await hold(await center(stack), stackMenu)
  assert.equal(await stack.getAttribute('aria-expanded'), 'true')
  await stack.tap()
  assert.equal(await stack.getAttribute('aria-expanded'), 'false')
  await stack.tap()
  assert.equal(await stack.getAttribute('aria-expanded'), 'true')

  await hold(await center(recent), recentMenu)
  await recent.tap()
  await show(recentList)
  await dismiss(recentList)
  const box = await row.locator('.pane-tabs').boundingBox()
  const gap = { x: box.x + box.width / 2, y: box.y + 1 }
  await hold(gap, rowMenu)
  await touch.down(gap)
  await touch.up()
  assert.equal(await next.getAttribute('aria-selected'), 'true')
  await hold(await center(add), rowMenu)
  await add.tap()
  await show(newTab)
  await dismiss(newTab)
  assert.deepEqual(errors, [])
})

test('a tab or stack drags only after a hold and a movement over 8 px', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { context, page, actions, errors } = await fixture(browser, {
    readable: false, openStacks: ['primary', 'factory'],
    prefsOverrides: { tabFit: 'scroll' },
  })
  t.after(() => context.close())
  const row = rowOf(page)
  await show(row)
  const strip = row.locator('.pane-tabs')
  const touch = touchInput(page)
  const time = new Date('2026-12-03T05:00:00Z')
  await page.clock.install({ time })
  await page.clock.pauseAt(new Date(time.getTime() + 1000))
  const second = tab(row, '%2'), third = tab(row, '%3')
  const from = await center(second), to = await center(third)
  const tabMenu = page.locator('dialog[aria-labelledby="pane-title"]')
  await touch.down(from)
  await page.clock.runFor(500)
  await show(tabMenu)
  await touch.move({ ...from, x: from.x + 8 })
  await show(tabMenu)
  await touch.move({ ...to, x: to.x + 20 })
  await hide(tabMenu)
  await show(strip.locator('[role=tab].dragging'))
  await touch.up()
  const ids = () => row.locator('.stack-tablist[data-group-drop=primary] [role=tab]').evaluateAll(tabs => tabs.map(item => item.dataset.pane))
  assert.deepEqual(await ids(), ['%1', '%3', '%2', '%4'])

  const stack = pill(row, 'primary'), factory = pill(row, 'factory')
  const target = await center(factory)
  await touch.down(await center(stack))
  await page.clock.runFor(500)
  const stackMenu = page.getByRole('dialog', { name: 'Parent of all', exact: true })
  await show(stackMenu)
  await touch.move({ ...target, x: target.x + 12 })
  await hide(stackMenu)
  await show(row.locator('.stack-pill.dragging'))
  const posted = page.waitForResponse(response => response.ok() && response.url().endsWith('/groups/reorder'))
  await touch.up()
  await posted
  assert.deepEqual(actions, [{ endpoint: 'groups/reorder', session: '$1', groups: ['factory', 'primary', 'checks', 'unstacked'] }])
  assert.deepEqual(await ids(), ['%1', '%3', '%2', '%4'])
  await second.click({ button: 'right' })
  await tabMenu.getByRole('button', { name: 'Move tab left', exact: true }).tap()
  await hide(tabMenu)
  assert.deepEqual(await ids(), ['%1', '%2', '%3', '%4'])
  assert.equal(await tab(row, '%1').getAttribute('aria-selected'), 'true')
  assert.deepEqual(errors, [])
})

test('a swipe before the hold scrolls natively and keeps the open chat', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context, errors } = await fixture(browser, { viewport: { width: 1024, height: 768 } })
  t.after(() => context.close())
  const row = rowOf(page)
  const strip = row.locator('.pane-tabs')
  await show(strip)
  const box = await strip.boundingBox()
  const point = { x: box.x + box.width - 28, y: box.y + 22 }
  const touch = touchInput(page)
  await touch.down(point)
  for (const dx of [20, 60, 140]) await touch.move({ ...point, x: point.x - dx })
  await touch.up()
  await page.waitForFunction(() => document.querySelector('.workspace-tabs .pane-tabs').scrollLeft > 0)
  assert.equal(await tab(row, '%1').getAttribute('aria-selected'), 'true')
  assert.equal(await page.locator('dialog[open]').count(), 0)
  assert.equal(await strip.locator('.dragging').count(), 0)
  assert.deepEqual(errors, [])
})
