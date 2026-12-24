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
  assert.ok(await menu.evaluate(node => node.matches(':modal, :popover-open') || node.parentElement?.matches('.app-shell')))
  const hits = await menu.locator(selector).evaluateAll(nodes => nodes.map(node => {
    node.scrollIntoView({ block: 'center', inline: 'nearest' })
    const box = node.getBoundingClientRect()
    return {
      height: box.height,
      width: box.width,
      text: node.textContent.trim(),
      exposed: node.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2)),
    }
  }))
  assert.ok(hits.length > 0, selector)
  for (const hit of hits) {
    assert.ok(hit.height >= minHeight && hit.width >= 24 && hit.exposed, JSON.stringify(hit))
  }
  await menu.evaluate(node => { node.scrollTop = 0; node.querySelector('ul')?.scrollTo(0, 0) })
}

test('Strip only fills the tablet row even with one recent tab', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context } = await fixture(browser, {
    readable: false, onlyPrimary: true, titles: ['Recent tabs'],
    prefsOverrides: { recentMode: 'only' },
  })
  try {
    for (const open of [false, true]) {
      if (open) await panelButton(page).tap()
      const row = await page.locator('.recent-tabs-row').boundingBox()
      const strip = await page.locator('.recent-tabs').boundingBox()
      const add = await page.locator('.recent-tabs-row > .tab-add').boundingBox()
      assert.ok(strip.width >= row.width - 80 && add.x + add.width >= row.x + row.width - 10)
    }
  } finally {
    await context.close()
  }
})

test('Strip only keeps the tablet chat below a swipeable recent row', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context, errors } = await fixture(browser, {
    prefsOverrides: { recentMode: 'only', recentTabs: ['%2', '%1'] },
  })
  try {
    const strip = page.locator('.tablet-shell .recent-tabs')
    const chat = page.locator('.chat-panel')
    const row = await strip.boundingBox()
    assert.ok(row.x + row.width <= page.viewportSize().width)
    assert.ok(row.width >= (await chat.boundingBox()).width - 80)
    await strip.locator('[data-recent-pane="%2"]').tap()
    await show(strip.locator('[data-recent-pane="%2"][aria-current="true"]'))
    const panel = await chat.boundingBox()
    assert.ok(panel.y >= row.y + row.height && panel.width >= row.width)
    await show(page.getByRole('textbox', { name: 'Message Fix redundant status badges' }))

    const touch = touchInput(page)
    const start = await strip.evaluate(el => el.scrollLeft)
    const y = row.y + row.height / 2
    await touch.down({ x: row.x + 100, y })
    for (let step = 1; step <= 8; step++) await touch.move({ x: row.x + 100 + step * 20, y })
    await touch.up()
    await page.waitForFunction(left => document.querySelector('.recent-tabs').scrollLeft < left - 40, start)
    await shot(page, 'tablet-strip-only')
    assert.deepEqual(errors, [])
  } finally {
    await context.close()
  }
})

test('the tablet uses the shared row and touch targets across the approved sizes', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  for (const theme of ['light', 'dark']) for (const [width, height, panel] of [
    [1180, 820, false], [1024, 768, false], [1024, 768, true], [1366, 1024, false], [1024, 1366, false],
    [744, 1133, false], [768, 1024, false], [820, 1180, false],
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
  for (const theme of ['light', 'dark']) for (const viewport of [{ width: 1180, height: 820 }, { width: 768, height: 1024 }]) {
    const { context, page, errors } = await fixture(browser, { theme, viewport, openStacks: ['primary', 'factory'] })
    const label = `${viewport.width}x${viewport.height}-${theme}`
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
      await shot(page, `row-menu-${label}`)
      await rowMenu.getByRole('menuitemradio', { name: 'Scroll sideways' }).tap()
      await hide(rowMenu)
      assert.equal(await row.getAttribute('data-tab-fit'), 'scroll')
      assert.equal((await row.locator('.workspace-tab-cell[data-current]').boundingBox()).width, 184)
      assert.equal((await row.locator('.workspace-tab-cell:not([data-current])').first().boundingBox()).width, 150)
      await tab(row, '%2').click({ button: 'right' })
      await checkMenu(tabMenu, '.action-list > button, [role="menuitemradio"]')
      await show(tabMenu.getByRole('heading', { name: /^Fix redundant status badges/ }))
      await shot(page, `tab-menu-${label}`)
      await tabMenu.getByRole('menuitemradio', { name: 'Squeeze to fit' }).tap()
      await hide(tabMenu)

      await pill(row, 'primary').press('Shift+F10')
      await checkMenu(groupMenu, '.action-list > button')
      await show(groupMenu.getByRole('heading', { name: 'Parent of all' }))
      await shot(page, `stack-menu-${label}`)
      await dismiss(groupMenu)
      assert.ok(await pill(row, 'primary').evaluate(node => node === document.activeElement))
      await recent.tap()
      await checkMenu(picker, '.recent-pick')
      await shot(page, `recent-dropdown-${label}`)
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
      // B1099: picking Strip shows the strip at once.
      const strip = page.locator('.recent-tabs-row')
      await show(strip)
      assert.equal(await recent.getAttribute('aria-expanded'), 'true')
      // The strip uses the tab size of the shared row: 34 px high in a 40 px row.
      assert.equal((await strip.boundingBox()).height, 40)
      const recentTab = await strip.locator('.workspace-tab-cell').first().boundingBox()
      assert.ok(recentTab.width >= 44 && recentTab.height === 34, JSON.stringify(recentTab))
      await strip.getByRole('button', { name: /^Lead integration reviews/ }).tap()
      await show(page.locator('.chat-panel[data-pane="%1"]'))
      await shot(page, `recent-strip-${label}`)
      await page.reload()
      await show(strip)
      assert.equal(await row.getAttribute('data-tab-fit'), 'squeeze')
      await strip.getByRole('button', { name: 'Hide tabs and layout strip' }).tap()
      await hide(strip)
      await pill(row, 'primary').tap()
      const raised = row.locator('.workspace-stack-pill:has([data-shows-chat])')
      await show(raised)
      await shot(page, `collapsed-active-stack-${label}`)
      await show(page.locator('.chat-panel[data-pane="%1"]'))
      const header = page.locator('.workspace-slot-tools')
      const extra = [
        [header.locator('.keys-container > button'), header.locator('.keys-menu'), ':scope > button:visible', 'tools'],
        [header.locator('.agent-status-chip'), page.getByRole('dialog', { name: 'Agents', exact: true }), '.running-list button', 'agents'],
        [header.locator('.pins-status-chip'), page.getByRole('dialog', { name: 'Pinned chats', exact: true }), '.side-pin-open', 'pins'],
        [page.locator('.tablet-rail [data-ui=More]'), page.getByRole('menu', { name: 'More', exact: true }), '[role=menuitem]', 'rail-more'],
      ]
      for (const [button, popup, rows, kind] of extra) {
        await button.tap()
        await checkMenu(popup, rows)
        await shot(page, `${kind}-${label}`)
        await dismiss(popup)
      }
      assert.deepEqual(errors, [])
    } finally { await context.close() }
  }
})

test('the tablet shows recent chips at once in Tab row mode and opens them by touch', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { context, page, errors } = await fixture(browser, {
    extraPlanningTabs: ['Review the draft'],
    prefsOverrides: { recentTabs: ['%201', '%202', '%1'] },
  })
  t.after(() => context.close())
  const row = rowOf(page)
  const recent = row.getByRole('button', { name: 'Recent tabs', exact: true })
  const modeMenu = page.getByRole('dialog', { name: 'Recent tabs mode' })
  await recent.click({ button: 'right' })
  await modeMenu.getByRole('menuitemradio', { name: 'Tab row', exact: true }).tap()
  const toolbar = row.locator('.recent-inline').getByRole('toolbar', { name: 'Recent tabs', exact: true })
  await show(toolbar)
  assert.equal(await page.locator('.recent-tabs-row').count(), 0)
  const chip = toolbar.locator('.recent-chip').filter({ hasText: 'Draft the weekly plan' })
  const remove = chip.getByRole('button', { name: 'Close or remove Draft the weekly plan' })
  assert.equal((await chip.boundingBox()).height, 34)
  assert.deepEqual(await remove.evaluate(node => {
    const { opacity, pointerEvents } = getComputedStyle(node)
    return { hoverNone: matchMedia('(hover: none)').matches, focused: node.parentElement.matches(':focus-within'), opacity, pointerEvents }
  }), { hoverNone: true, focused: false, opacity: '1', pointerEvents: 'auto' })
  const { width, height } = await remove.boundingBox()
  assert.deepEqual([width, height], [28, 28])
  await shot(page, 'recent-tab-row-tablet')
  const chat = page.locator('.tablet-shell .chat-panel[data-pane="%1"]')
  await show(chat)
  await remove.tap()
  await page.getByRole('dialog').getByRole('button', { name: 'Remove from recent' }).tap()
  await chip.waitFor({ state: 'detached' })
  assert.equal(await chat.isVisible(), true)
  assert.equal(await tab(row, '%1').getAttribute('aria-selected'), 'true')
  await toolbar.getByRole('button', { name: 'Review the draft, Planning', exact: true }).tap()
  await show(page.locator('.chat-panel[data-pane="%202"]'))
  assert.deepEqual(errors, [])
})

test('portrait sessions cover the chat and keep the wide tablet preference', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context, errors } = await fixture(browser, { viewport: { width: 1024, height: 768 } })
  t.after(() => context.close())
  const toggle = panelButton(page), panel = page.locator('#tablet-sessions')
  const row = rowOf(page), chat = page.locator('.tablet-shell .chat-panel')
  await show(row)
  await toggle.tap()
  await show(panel)
  assert.equal((await row.boundingBox()).x, 316)

  await page.setViewportSize({ width: 768, height: 1024 })
  await hide(panel)
  await show(row)
  assert.equal(await toggle.getAttribute('aria-expanded'), 'false')
  const before = await chat.boundingBox()
  assert.equal(before.x, 60)
  const input = chat.locator('textarea')
  const draft = 'Keep the portrait draft'
  await input.fill(draft)
  await page.setViewportSize({ width: 768, height: 500 })
  await show(page.locator('html[data-keyboard] .tablet-shell .workspace-tabs'))
  assert.equal(await input.inputValue(), draft)
  await page.setViewportSize({ width: 768, height: 1024 })
  await input.blur()
  await toggle.press('Enter')
  await show(panel)
  assert.equal(await toggle.getAttribute('aria-expanded'), 'true')
  assert.ok(await panel.evaluate(node => node.contains(document.activeElement)))
  assert.deepEqual(await chat.boundingBox(), before)
  assert.equal(await chat.evaluate(node => node.closest('.workspace').inert), true)
  assert.equal(await panel.evaluate(node => {
    const box = node.getBoundingClientRect()
    return node.contains(document.elementFromPoint(box.x + 12, box.y + 20))
  }), true)
  await shot(page, '768x1024-overlay-open')
  await page.keyboard.press('Escape')
  await hide(panel)
  assert.ok(await toggle.evaluate(node => node === document.activeElement))
  assert.equal(await chat.evaluate(node => node.closest('.workspace').inert), false)
  assert.equal(await input.inputValue(), draft)
  await toggle.tap()
  await show(panel)
  await page.mouse.click(700, 200)
  await hide(panel)
  await page.reload()
  await show(row)
  await hide(panel)
  await page.setViewportSize({ width: 1024, height: 768 })
  await show(panel)
  assert.equal((await row.boundingBox()).x, 316)
  await page.setViewportSize({ width: 820, height: 1180 })
  await hide(panel)
  await toggle.tap()
  await show(panel)
  assert.equal((await row.boundingBox()).x, 60)
  assert.equal((await row.boundingBox()).width, 760)
  await page.evaluate(() => document.documentElement.dataset.theme = 'dark')
  await shot(page, '820x1180-overlay-open-dark')
  assert.deepEqual(errors, [])
})

test('a short phone viewport and a width below 744 px keep the phone shell', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  for (const viewport of [{ width: 932, height: 430 }, { width: 743, height: 1133 }]) {
    for (const theme of ['light', 'dark']) {
      const { page, context, errors } = await fixture(browser, { theme, viewport })
      try {
        await show(page.locator('.phone-tabs .phone-tabbar'))
        assert.equal(await page.locator('.tablet-rail, .workspace-tabs').count(), 0)
        await show(page.locator('.chat-panel .pane-tabs'))
        await shot(page, `${viewport.width}x${viewport.height}-phone-${theme}`)
        assert.deepEqual(errors, [])
      } finally { await context.close() }
    }
  }
})

test('portrait sessions stay above Home, Files, and Share', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context, errors } = await fixture(browser, { viewport: { width: 768, height: 1024 } })
  t.after(() => context.close())
  const rail = page.locator('.tablet-rail')
  const toggle = panelButton(page)
  const panel = page.locator('#tablet-sessions')
  const backdrop = page.locator('.tablet-panel-backdrop')
  for (const [name, selector] of [['Home', '.home'], ['Files', '.xp'], ['Share', '.share.narrow']]) {
    if (name === 'Share') {
      await rail.locator('[data-ui="More"]').tap()
      await page.getByRole('menuitem', { name: 'Share', exact: true }).tap()
    } else {
      await rail.getByRole('button', { name: new RegExp(`^${name}`) }).tap()
    }
    const screen = page.locator(`.tablet-shell > ${selector}`)
    await show(screen)
    await hide(panel)
    await toggle.tap()
    await show(panel)
    assert.equal(await backdrop.evaluate(node => document.elementFromPoint(700, 200) === node), true, name)
    assert.equal(await screen.evaluate(node => node.inert), true, name)
    await page.mouse.click(700, 200)
    await hide(panel)
    assert.equal(await screen.evaluate(node => node.inert), false, name)
  }
  assert.deepEqual(errors, [])
})

test('portrait Home uses the tablet sessions rail', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  for (const [width, height] of [[768, 1024], [820, 1180]]) {
    await t.test(`${width}×${height}`, async () => {
      const { page, context, errors } = await fixture(browser, { viewport: { width, height } })
      try {
        const rail = page.locator('.tablet-rail')
        const home = page.locator('.tablet-shell > .home')
        const drawer = page.locator('dialog.drawer[open]')
        const panel = page.locator('#tablet-sessions')
        await rail.getByRole('button', { name: /^Home/ }).tap()
        await show(home)
        assert.equal(await home.locator('.mobile-menu').isVisible(), false)
        await panelButton(page).tap()
        await show(panel)
        assert.equal(await drawer.count(), 0)
        await shot(page, `home-panel-${width}x${height}`)

        await rail.getByRole('button', { name: 'Chats', exact: true }).tap()
        await page.setViewportSize({ width: 390, height: 844 })
        await page.locator('.chat-header .mobile-menu').tap()
        await show(drawer)
        await page.setViewportSize({ width, height })
        await show(rail)
        await hide(drawer)
        await hide(panel)
        assert.deepEqual(errors, [])
      } finally { await context.close() }
    })
  }
})

test('tablet edge swipes use chat navigation without opening sessions', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  for (const [width, height] of [[768, 1024], [820, 1180]]) {
    await t.test(`${width}×${height}`, async () => {
      const { page, context, errors } = await fixture(browser, { viewport: { width, height } })
      try {
        const first = page.locator('.chat-panel[data-pane="%1"]')
        const chat = first.locator('.chat-page')
        const scroll = await chat.locator('.chat-scroll').boundingBox()
        const chatNode = await chat.elementHandle()
        const touch = touchInput(page)
        const swipe = async direction => {
          const x = direction > 0 ? scroll.x + 80 : scroll.x + scroll.width - 80
          const y = scroll.y + scroll.height / 2
          await touch.down({ x, y })
          await touch.move({ x: x + direction * 30, y })
          await page.waitForFunction(node => node.style.transform !== '', chatNode)
          for (const dx of [100, 230, 340]) await touch.move({ x: x + direction * dx, y })
          await touch.up()
        }
        await swipe(1)
        await page.waitForFunction(node => node.style.transform === '', chatNode)
        assert.equal(await page.locator('dialog.drawer[open]').count(), 0)
        assert.equal(await panelButton(page).getAttribute('aria-expanded'), 'false')
        await show(first)
        await swipe(-1)
        await show(page.locator('.chat-panel[data-pane="%2"]'))
        assert.equal(await panelButton(page).getAttribute('aria-expanded'), 'false')
        assert.deepEqual(errors, [])
      } finally { await context.close() }
    })
  }
})

test('a long chat stays inside the tablet window and scrolls by touch', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  for (const [width, height] of [[1180, 820], [1024, 768], [820, 1180], [744, 1133]]) {
    await t.test(`${width}×${height}`, async () => {
      const { page, context, errors } = await fixture(browser, { viewport: { width, height }, chatLines: 80 })
      try {
        const panel = page.locator('.chat-panel[data-pane="%1"]')
        const scroller = panel.locator('.chat-page .chat-scroll')
        const sizes = await page.evaluate(() => {
          const box = node => node.getBoundingClientRect()
          const workspace = box(document.querySelector('.tablet-shell .workspace'))
          const scroll = [...document.querySelectorAll('.chat-panel[data-pane="%1"] .chat-page .chat-scroll')].find(node => !node.closest('.chat-peek'))
          return { workspace: workspace.bottom, panel: box(document.querySelector('.chat-panel[data-pane="%1"]')).bottom, overflow: scroll.scrollHeight - scroll.clientHeight }
        })
        assert.ok(sizes.panel <= sizes.workspace + 0.5, `the chat ends inside the window: ${JSON.stringify(sizes)}`)
        assert.ok(sizes.overflow > 200, `the chat scroller has content to scroll: ${JSON.stringify(sizes)}`)
        await page.waitForFunction(node => node.scrollTop > 0 && node.scrollTop >= node.scrollHeight - node.clientHeight - 2, await scroller.elementHandle())
        const start = await scroller.evaluate(node => node.scrollTop)
        const box = await scroller.boundingBox()
        const x = box.x + box.width / 2, y = box.y + box.height / 3
        const touch = touchInput(page)
        await touch.down({ x, y })
        for (let step = 1; step <= 12; step++) await touch.move({ x, y: y + step * 20 })
        await touch.up()
        await page.waitForFunction(([node, from]) => node.scrollTop < from - 100, [await scroller.elementHandle(), start])
        assert.deepEqual(errors, [])
      } finally { await context.close() }
    })
  }
})

test('portrait sessions close on a chat pick, Back, and a new tab', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context, actions, errors } = await fixture(browser, { viewport: { width: 768, height: 1024 } })
  t.after(() => context.close())
  const panel = page.locator('#tablet-sessions')
  const backdrop = page.locator('.tablet-panel-backdrop')
  const toggle = panelButton(page)
  const openPanel = async () => { await toggle.tap(); await show(panel); await show(backdrop) }
  const checkChat = async id => {
    await hide(panel)
    await hide(backdrop)
    await show(page.locator(`.workspace:not([inert]) .chat-panel[data-pane="${id}"]`))
  }

  const pickChat = async id => {
    await openPanel()
    await panel.locator(`[data-select-pane="${id}"]`).first().tap()
    await checkChat(id)
  }
  await pickChat('%2')
  await pickChat('%2') // Picking the active chat dismisses the panel too.

  await openPanel()
  await page.waitForFunction(() => history.state?.layer === 1)
  await page.evaluate(() => history.back())
  await checkChat('%2')
  assert.equal(await toggle.evaluate(node => node === document.activeElement), true)

  await openPanel()
  await panel.getByRole('button', { name: 'New tab in Readable stacks 1', exact: true }).tap()
  await page.locator('dialog.task-pop[open]').getByRole('button', { name: 'Empty tab', exact: true }).tap()
  await show(page.locator('.chat-panel[data-pane="%301"]'))
  assert.deepEqual(actions, [{ endpoint: 'split', session: '%2', direction: 'right' }])
  await checkChat('%301')
  assert.deepEqual(errors, [])
})

test('short tablet taps with finger drift still activate the control', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context, errors } = await fixture(browser, { viewport: { width: 1366, height: 1024 } })
  t.after(() => context.close())
  const row = rowOf(page)
  await show(row)
  const time = new Date('2026-12-03T05:00:00Z')
  await page.clock.install({ time })
  await page.clock.pauseAt(new Date(time.getTime() + 1000))
  const touch = touchInput(page)
  const driftTap = async control => {
    const from = await center(control)
    await touch.down(from)
    await page.clock.runFor(40)
    await touch.move({ ...from, y: from.y + 11 })
    await page.clock.runFor(40)
    await touch.up()
  }

  await t.test('an inactive tab opens', async () => {
    await driftTap(tab(row, '%3'))
    await show(page.locator('.chat-panel[data-pane="%3"]'))
    assert.equal(await page.locator('dialog[open]').count(), 0)
  })
  await t.test('the Recent button opens its list', async () => {
    await driftTap(row.getByRole('button', { name: 'Recent tabs', exact: true }))
    await show(page.getByRole('dialog', { name: 'Recent tabs', exact: true }))
  })
  assert.deepEqual(errors, [])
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
  // Track pointer events on window after useWorkspaceHold's capture listeners: Input.dispatchTouchEvent can ACK
  // passive touch events (especially touchCancel) before main-thread dispatch, racing page.clock.runFor().
  await page.evaluate(() => {
    const waiters = new Map()
    window.__pe = { pointerdown: 0, pointercancel: 0, pointerup: 0 }
    for (const name of Object.keys(window.__pe)) {
      window.addEventListener(name, () => {
        window.__pe[name]++
        const list = waiters.get(name)
        if (list) { waiters.delete(name); for (const resolve of list) resolve() }
      }, true)
    }
    window.__waitPe = (name, after) => window.__pe[name] > after ? Promise.resolve()
      : new Promise(resolve => { const list = waiters.get(name) ?? []; list.push(resolve); waiters.set(name, list) })
  })
  const waitPointer = (name, after) => page.evaluate(([n, min]) => window.__waitPe(n, min), [name, after])
  const count = name => page.evaluate(n => window.__pe[n], name)
  const downs = await count('pointerdown')
  const cancels = await count('pointercancel')
  await touch.down(await center(next))
  await waitPointer('pointerdown', downs)
  await touch.cancel()
  await waitPointer('pointercancel', cancels)
  await page.clock.runFor(500)
  assert.equal(await tabMenu.isVisible(), false)
  const hold = async (point, menu) => {
    const beforeDown = await count('pointerdown')
    await touch.down(point)
    await waitPointer('pointerdown', beforeDown)
    await page.clock.runFor(499)
    assert.equal(await menu.isVisible(), false)
    await page.clock.runFor(1)
    await show(menu)
    const beforeUp = await count('pointerup')
    await touch.up()
    await waitPointer('pointerup', beforeUp)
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
