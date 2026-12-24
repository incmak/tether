// The real app, with fixture-only sessions and writes.
const assert = require('node:assert/strict')
const { test } = require('node:test')
const { getBrowser, overlaysClosed, prefsSettled } = require('./browser_test_helper.cjs')
const { checkStackPaint, open, pill, tab } = require('./test_stack_groups_ui.cjs')

const viewport = { width: 1366, height: 800 }
const workspaceTabs = '.desktop-top-tabs > .workspace-tabs'
const tools = '.slots > .slot .workspace-slot-tools'

async function fixture(browser, options) {
  return open(browser, { viewport, readable: 'workspace', openStacks: ['primary', 'factory', 'checks', ''], ...options })
}

test('one workspace tab row serves one to four slots', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  for (const count of [1, 2, 3, 4]) {
    await t.test(`${count} slots`, async () => {
      const { context, page, errors } = await fixture(browser, { count })
      try {
        const row = page.locator(workspaceTabs)
        await row.waitFor()
        assert.equal(await row.count(), 1)
        assert.equal(await row.getByRole('tab').count(), 16)
        assert.equal(await row.locator('.stack-pill').count(), 4)
        assert.equal(await page.locator('.slots .pane-tabs').count(), 0)
        assert.equal(await page.locator(tools).count(), count)
        const body = await row.boundingBox()
        assert.equal(body.height, 36)
        const add = await row.locator('.tab-add').boundingBox()
        assert.equal(add.width, 28)
        assert.equal(add.height, 28)
        const toolRows = await page.locator(tools).evaluateAll(items => items.map(item => ({
          top: item.getBoundingClientRect().top, height: item.getBoundingClientRect().height,
        })))
        assert.equal(toolRows[0].top, body.y + body.height)
        assert.ok(toolRows.every(item => item.height === 34))
        assert.equal(await page.locator(tools + ' .slot-badge').count(), count === 1 ? 0 : count)
        assert.equal(await row.locator('.tab-slot-number').count(), count === 1 ? 0 : count)
        if (count > 1) {
          const first = tab(row, '%1').locator('.tab-slot-number')
          assert.equal(await first.innerText(), '1')
          assert.equal(await first.getAttribute('data-focused'), 'true')
          const second = tab(row, '%2').locator('.tab-slot-number')
          assert.equal(await second.innerText(), '2')
          assert.equal(await second.getAttribute('data-focused'), null)
          await tab(row, '%2').click()
          await page.locator('.slot.focused .chat-panel[data-pane="%2"]').waitFor()
          assert.equal(await second.innerText(), '1')
          assert.equal(await first.innerText(), '2')
          assert.equal(await second.getAttribute('data-focused'), 'true')
        }
        await tab(row, '%6').click()
        await page.locator('.slot.focused .chat-panel[data-pane="%6"]').waitFor()
        assert.equal(await tab(row, '%6').getAttribute('aria-selected'), 'true')
        assert.deepEqual(errors, [])
      } finally {
        await context.close()
      }
    })
  }
})

test('the current tab and its collapsed stack join the toolbar with a 3:1 edge', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  for (const theme of ['light', 'dark']) {
    await t.test(theme, async () => {
      const { context, page, errors } = await fixture(browser, { theme, openStacks: ['primary'] })
      try {
        const row = page.locator(workspaceTabs)
        const active = row.locator('.workspace-tab-cell[data-current]')
        const measure = locator => locator.evaluate(cell => {
          const toRgb = color => {
            const ctx = document.createElement('canvas').getContext('2d')
            ctx.fillStyle = color
            ctx.fillRect(0, 0, 1, 1)
            return [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3)
          }
          const luminance = color => toRgb(color).map(v => v / 255).map(v => v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4)
            .reduce((sum, v, n) => sum + v * [.2126, .7152, .0722][n], 0)
          const style = getComputedStyle(cell)
          const strip = getComputedStyle(cell.closest('.workspace-tabs'))
          const tool = document.querySelector('.workspace-slot-tools')
          const [high, low] = [luminance(style.borderTopColor), luminance(strip.backgroundColor)].sort((a, b) => b - a)
          return {
            fill: style.backgroundColor, tool: getComputedStyle(tool).backgroundColor,
            contrast: (high + .05) / (low + .05), radius: style.borderTopLeftRadius, edge: style.borderTopWidth,
            curve: getComputedStyle(cell, '::before').backgroundImage,
            join: tool.getBoundingClientRect().top - cell.getBoundingClientRect().bottom,
          }
        })
        const checkShape = async locator => {
          const shape = await measure(locator)
          assert.equal(shape.fill, shape.tool)
          assert.equal(shape.radius, '8px')
          assert.equal(shape.edge, '1px')
          assert.ok(shape.curve.startsWith('radial-gradient('))
          assert.equal(shape.join, 0)
          assert.ok(shape.contrast >= 3, `${theme}: ${shape.contrast.toFixed(2)}:1`)
          return shape.contrast
        }
        const contrast = await checkShape(active)
        t.diagnostic(`${theme} active edge ${contrast.toFixed(2)}:1`)
        assert.equal(await tab(row, '%1').evaluate(el => getComputedStyle(el).fontWeight), '600')
        await page.emulateMedia({ forcedColors: 'active' })
        assert.equal(await active.evaluate(el => getComputedStyle(el).borderTopWidth), '2px')
        await page.emulateMedia({ forcedColors: 'none' })
        const stack = pill(row, 'primary')
        await stack.click()
        assert.equal(await stack.getAttribute('aria-expanded'), 'false')
        assert.match(await stack.getAttribute('aria-label'), /shows the open chat$/)
        assert.equal(await stack.getAttribute('title'), 'Shows the open chat. Click to show its tabs.')
        assert.equal(await stack.evaluate(el => getComputedStyle(el, '::after').content), 'none')
        await checkShape(stack.locator('..'))
        assert.equal(await active.count(), 0)
        await page.locator('.chat-panel[data-pane="%1"] .chat-page .chat-scroll').getByText('The stack fixture is ready.').waitFor()
        await page.reload()
        assert.equal(await stack.getAttribute('aria-expanded'), 'false')
        assert.deepEqual(errors, [])
      } finally {
        await context.close()
      }
    })
  }
})

test('look tab variants stay on the chat-local strip', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  for (const [variant, stripe] of [['underline', '-2px'], ['square', '2px']]) {
    await t.test(variant, async () => {
      const { page, context } = await fixture(browser)
      try {
        const shell = page.locator('.app-shell')
        const setVariant = () => shell.evaluate((element, value) => { element.dataset.vTabs = value }, variant)
        const active = page.locator(workspaceTabs).getByRole('tab', { selected: true })
        await active.waitFor()
        await setVariant()
        assert.deepEqual(await active.evaluate(el => {
          const button = getComputedStyle(el)
          const cell = getComputedStyle(el.parentElement)
          return { shadow: button.boxShadow, fill: button.backgroundColor, corners: [button.borderTopLeftRadius, cell.borderTopLeftRadius] }
        }), { shadow: 'none', fill: 'rgba(0, 0, 0, 0)', corners: ['8px', '8px'] })

        await page.setViewportSize({ width: 800, height: viewport.height })
        const legacy = page.locator('.chat-panel .pane-tab-pill')
        await legacy.waitFor()
        await setVariant()
        const style = await legacy.evaluate(el => ({ shadow: getComputedStyle(el).boxShadow, radius: getComputedStyle(el).borderRadius }))
        assert.ok(style.shadow.includes(`0px ${stripe} 0px 0px inset`), style.shadow)
        assert.equal(style.radius, '0px')
      } finally {
        await context.close()
      }
    })
  }
})

test('a 320 px phone keeps its local tabs and stack picker', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context } = await fixture(browser, { tablet: true, viewport: { width: 320, height: 640 } })
  t.after(() => context.close())
  await page.locator('.phone-tabs .chat-panel').waitFor()
  assert.equal(await page.locator(workspaceTabs).count(), 0)
  assert.equal(await page.locator(tools).count(), 0)
  await page.getByRole('button', { name: 'Stack: Parent of all. Change stack', exact: false }).waitFor()
})

test('Squeeze fits the whole workspace before scrolling and preserves the active label and icon', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  for (const [width, sidebar] of [[1366, false], [1200, true], [1024, false], [800, false]]) {
    await t.test(`${width}px${sidebar ? ' with sidebar' : ''}`, async () => {
      const { page, context, errors } = await fixture(browser, { viewport: { width: Math.max(width, 1024), height: 768 }, sidebar, count: 2 })
      try {
        const row = page.locator(workspaceTabs)
        const strip = row.locator('.pane-tabs')
        const current = row.locator('.workspace-tab-cell[data-current]')
        await current.waitFor()
        if (sidebar) await page.locator('.with-rail .sidebar').waitFor()
        assert.equal(await row.getAttribute('data-tab-fit'), 'squeeze')
        assert.equal((await current.boundingBox()).width, 176)
        assert.ok(await current.getByRole('button', { name: /Close Lead integration/ }).isVisible())
        const icon = tab(row, '%1').locator('.workspace-tab-icon')
        await icon.locator('.lucide-bot').waitFor()
        assert.equal(await icon.locator('.lucide-bot').count(), 1)
        assert.equal(await icon.locator('.task-dot').count(), 1)
        const actualWidth = width === 800 ? width : (await row.boundingBox()).width
        const paint = await checkStackPaint(page, [actualWidth])
        assert.equal(paint.checked, 16)
        assert.deepEqual(paint.failures, [])
        assert.deepEqual(paint.shortNames, [])
        const sizes = await row.locator('.workspace-tab-cell:not([data-current])').evaluateAll(cells => cells.map(cell => {
          const name = cell.querySelector('.pane-tab-name'), close = cell.querySelector('.tab-close')
          return { width: cell.getBoundingClientRect().width, name: getComputedStyle(name).display, close: getComputedStyle(close).display }
        }))
        assert.ok(sizes.every(cell => cell.width >= 38 && cell.width <= 200))
        assert.ok(Math.max(...sizes.map(c => c.width)) - Math.min(...sizes.map(c => c.width)) < 1, 'all inactive tabs share space equally')
        assert.ok(sizes.every(cell => (cell.width >= 66) === (cell.name !== 'none')))
        assert.ok(sizes.every(cell => (cell.width >= 110) === (cell.close !== 'none')))
        assert.ok(await row.locator('.workspace-stack-pill').evaluateAll(pills => pills.every(el => el.getBoundingClientRect().width >= 40)))
        const view = await strip.evaluate(el => ({ view: el.clientWidth, full: el.scrollWidth }))
        if (width === 1366) assert.equal(view.full, view.view, 'the 16 tabs fit in the wide workspace')
        if (width === 800) {
          assert.ok(view.full > view.view, 'floors require scrolling at 800px')
          await tab(row, '%17').click()
          await page.waitForFunction(selector => {
            const box = document.querySelector(selector + ' .pane-tabs')
            const active = box?.querySelector('.workspace-tab-cell[data-current]:has([data-pane="%17"])')
            if (!active) return false
            const a = active.getBoundingClientRect(), b = box.getBoundingClientRect()
            return a.left >= b.left - 1 && a.right <= b.right + 1 && box.scrollLeft > 0
          }, workspaceTabs)
        }
        assert.deepEqual(errors, [])
      } finally {
        await context.close()
      }
    })
  }
})

test('Squeeze shares the available row before hiding tab controls', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const cases = [
    { count: 4, minimum: 198, options: {} },
    { count: 7, minimum: 110, options: { readable: 'workspace', openStacks: ['primary'] } },
    { count: 10, minimum: 66, options: { readable: 'workspace', openStacks: ['primary', 'checks'] } },
  ]
  for (const { count, minimum, options } of cases) {
    await t.test(`${count} tabs`, async t => {
      const wider = { ...viewport, width: count === 4 ? 1920 : 2800 }
      const { page, context, errors } = await open(browser, { viewport: wider, ...options })
      try {
        const row = page.locator(workspaceTabs)
        const measure = () => row.evaluate(el => {
          const width = element => element.getBoundingClientRect().width
          const strip = el.querySelector('.pane-tabs')
          return {
            current: width(strip.querySelector('.workspace-tab-cell[data-current]')),
            inactive: [...strip.querySelectorAll('.workspace-tab-cell:not([data-current])')].map(width),
            pills: [...strip.querySelectorAll('.workspace-stack-pill')].map(width),
            afterAdd: el.getBoundingClientRect().right - el.querySelector('.tab-add').getBoundingClientRect().right,
            fits: strip.clientWidth === strip.scrollWidth,
          }
        })
        await row.locator('.workspace-tab-cell[data-current]').waitFor()
        const wide = await measure()
        assert.deepEqual(wide.inactive, Array(count - 1).fill(200))
        assert.equal(wide.pills.length, 4)
        assert.ok(wide.afterAdd > 8, 'the add button follows the tabs when all items fit')

        // Use the natural fit boundary for four tabs. In the crowded cases,
        // add the 132 px that the lead takes beyond the old 48 px rail.
        const fittedWidth = count === 4 ? Math.ceil(wider.width - wide.afterAdd + 6) : viewport.width + 132
        const fittedViewport = { ...viewport, width: fittedWidth }
        await page.setViewportSize(fittedViewport)
        const fitted = await measure()
        assert.equal(fitted.current, 176)
        assert.ok(fitted.inactive.every(width => width >= minimum && width <= 200), JSON.stringify(fitted))
        assert.ok(Math.max(...fitted.inactive) - Math.min(...fitted.inactive) < 1, 'the inactive tabs share the space equally')
        assert.ok(fitted.fits && fitted.afterAdd <= 8, JSON.stringify(fitted))
        if (count === 4) assert.ok(fitted.pills.every((width, i) => wide.pills[i] - width < 1), 'pills keep their natural width when they fit')
        else assert.ok(fitted.pills.every((width, i) => width / wide.pills[i] > fitted.inactive[0] / 200), 'pills shrink less than the tabs')
        t.diagnostic(`inactive tab ${fitted.inactive[0].toFixed(2)}px at ${fittedViewport.width}px`)

        const inactive = tab(row, '%3')
        const close = row.locator('.tab-close[data-close-for="%3"]')
        await inactive.hover()
        if (count === 10) {
          assert.equal(await close.isVisible(), false)
          await page.setViewportSize(wider)
          await inactive.hover()
        }
        await close.click()
        await page.getByText('Close this tab?', { exact: true }).waitFor()
        await page.getByRole('button', { name: 'Cancel', exact: true }).click()
        assert.deepEqual(errors, [])
      } finally {
        await context.close()
      }
    })
  }
})

test('tab fit changes from the row, keyboard and touch tab menus, and Sidebar & chat settings', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context, errors } = await fixture(browser)
  t.after(() => context.close())
  const row = page.locator(workspaceTabs)
  const choice = text => page.getByRole('menuitemradio', { name: text })
  await row.waitFor()
  const { width } = await row.boundingBox()
  await row.click({ button: 'right', position: { x: width - 2, y: 16 } })
  const rowMenu = page.getByRole('dialog', { name: 'Tab row' })
  await rowMenu.getByRole('menuitem', { name: 'New tab', exact: true }).waitFor()
  await rowMenu.getByRole('menuitem', { name: 'New stack', exact: true }).waitFor()
  assert.equal(await choice('Squeeze to fit').getAttribute('aria-checked'), 'true')
  await choice('Scroll sideways').click()
  assert.equal(await row.getAttribute('data-tab-fit'), 'scroll')
  assert.ok(await row.locator('.workspace-tab-cell').evaluateAll(cells => cells.every(cell => cell.getBoundingClientRect().width === 150)))
  await overlaysClosed(page)
  await page.reload()
  assert.equal(await row.getAttribute('data-tab-fit'), 'scroll')
  const add = row.locator('.tab-add')
  await add.click({ button: 'right' })
  await choice('Scroll sideways').waitFor()
  assert.equal(await choice('Scroll sideways').getAttribute('aria-checked'), 'true')
  await page.keyboard.press('Escape')
  await rowMenu.waitFor({ state: 'hidden' })

  const selected = tab(row, '%1')
  await selected.focus()
  await selected.press('Shift+F10')
  await choice('Squeeze to fit').click()
  assert.equal(await row.getAttribute('data-tab-fit'), 'squeeze')
  await selected.press('ContextMenu')
  await page.locator('dialog[aria-labelledby="pane-title"]:focus').waitFor()
  await choice('Scroll sideways').press('Enter')
  assert.equal(await row.getAttribute('data-tab-fit'), 'scroll')

  const touch = (type, locator) => locator.evaluate((button, type) => {
    const rect = button.getBoundingClientRect()
    const finger = new Touch({ identifier: 0, target: button, clientX: rect.left + 10, clientY: rect.top + 10 })
    button.dispatchEvent(new TouchEvent(type, { bubbles: true, cancelable: true, touches: type === 'touchend' ? [] : [finger], changedTouches: [finger] }))
  }, type)
  await touch('touchstart', selected)
  await row.locator('[data-tab-dragging]').waitFor()
  await touch('touchend', selected)
  await choice('Squeeze to fit').click()
  assert.equal(await row.getAttribute('data-tab-fit'), 'squeeze')

  await page.locator('.desktop-rail-settings').click()
  const settings = page.getByRole('dialog', { name: 'Settings' })
  await settings.getByRole('button', { name: 'Sidebar & chat' }).first().click()
  const fit = settings.getByRole('group', { name: 'When tabs do not fit' })
  const squeeze = fit.getByRole('radio', { name: 'Squeeze' })
  assert.ok(await squeeze.isChecked())
  await fit.getByRole('radio', { name: 'Scroll' }).check()
  await settings.getByRole('button', { name: 'Close settings' }).click()
  await overlaysClosed(page)
  await page.reload()
  assert.equal(await row.getAttribute('data-tab-fit'), 'scroll')
  assert.deepEqual(errors, [])
})

// Delete, Backspace and the X ask first: the prompt offers Remove from recent beside Close.
async function removeFromRecent(page) {
  const button = page.getByRole('dialog').getByRole('button', { name: 'Remove from recent', exact: true })
  await button.click()
  await button.waitFor({ state: 'hidden' })
}

test('Recent dropdown stays pinned, searches across sessions, and returns focus on Escape', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context, errors } = await fixture(browser, {
    otherSession: true, sidebar: true, prefsOverrides: { tabFit: 'scroll', recentTabs: ['%201', '%3', '%1', '%2'] },
  })
  t.after(() => context.close())
  const row = page.locator(workspaceTabs)
  const toggle = row.getByRole('button', { name: 'Recent tabs', exact: true })
  await toggle.waitFor()
  const before = await toggle.boundingBox()
  await row.locator('.pane-tabs').evaluate(el => { el.scrollLeft = 400 })
  assert.deepEqual(await toggle.boundingBox(), before)
  assert.ok(await row.locator('.pane-tabs').evaluate(el => el.scrollLeft > 0))
  await toggle.press('Enter')
  const recent = page.getByRole('dialog', { name: 'Recent tabs', exact: true })
  const query = recent.getByRole('searchbox', { name: 'Search tabs' })
  await query.waitFor()
  const titles = () => recent.locator('.recent-pick').evaluateAll(rows => rows.map(row => row.title))
  // Every open tab is listed: the saved recent order, after the tabs that are not in it yet, newest first.
  const all = await titles()
  assert.equal(all.length, 17)
  assert.deepEqual(all.slice(-4), [
    'Draft the weekly plan · Planning', 'Fix chat history paging · Readable stacks 1',
    'Lead integration reviews · Readable stacks 1', 'Fix redundant status badges · Readable stacks 1',
  ])
  assert.equal(await toggle.getAttribute('aria-expanded'), 'true')
  await query.fill('no such tab')
  await recent.getByText('No matching tabs', { exact: true }).waitFor()
  await query.press('Escape')
  await recent.waitFor({ state: 'hidden' })
  assert.ok(await toggle.evaluate(el => document.activeElement === el))
  assert.equal(await toggle.getAttribute('aria-expanded'), 'false')
  await toggle.click()
  await query.fill('fix')
  await query.press('ArrowDown')
  assert.match(await page.locator(':focus').getAttribute('title'), /^Fix chat history paging/)
  await page.keyboard.press('ArrowDown')
  assert.match(await page.locator(':focus').getAttribute('title'), /^Fix redundant status badges/)
  await page.keyboard.press('Delete')
  // The prompt replaces the list, so the button takes the focus back. Open the list again to see the result.
  await recent.waitFor({ state: 'hidden' })
  await removeFromRecent(page)
  await toggle.click()
  await query.fill('fix')
  assert.deepEqual(await titles(), ['Fix chat history paging · Readable stacks 1'])
  await query.fill('planning weekly')
  assert.deepEqual(await titles(), ['Draft the weekly plan · Planning'])
  await query.press('Enter')
  await recent.waitFor({ state: 'hidden' })
  await page.locator('.slot .chat-panel[data-pane="%201"]').waitFor()
  assert.deepEqual(errors, [])
})

test('Recent strip shows at once when Strip is picked, shares the tab sizing and remembers its mode, with keyboard, touch and rail controls', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context, errors } = await fixture(browser, {
    otherSession: true, prefsOverrides: { recentTabs: ['%201', '%2', '%1', '%3'] },
  })
  t.after(() => context.close())
  const row = page.locator(workspaceTabs)
  const toggle = row.getByRole('button', { name: 'Recent tabs', exact: true })
  const modeMenu = page.getByRole('dialog', { name: 'Recent tabs mode' })
  const mode = label => modeMenu.getByRole('menuitemradio', { name: label, exact: true })
  await toggle.click({ button: 'right' })
  assert.equal(await mode('Dropdown').getAttribute('aria-checked'), 'true')
  // B1099: picking Strip shows the strip at once, with no second click on the toggle.
  await mode('Strip').click()
  const shell = page.locator('.desktop-top-tabs > .recent-tabs-row')
  const strip = shell.getByRole('toolbar', { name: 'Recent tabs', exact: true })
  const active = strip.locator('.workspace-tab-cell[data-current]')
  await active.waitFor()
  // B517 saves both keys of the choice, so another tab and the next load show the strip too.
  await prefsSettled(page, { prefs: { recentMode: 'strip', recentStrip: true } })
  assert.equal(await toggle.getAttribute('aria-expanded'), 'true')
  assert.equal((await shell.boundingBox()).height, 36)
  const top = await row.boundingBox()
  assert.ok((await shell.boundingBox()).y >= top.y + top.height)
  assert.equal(await shell.getByRole('group', { name: 'Layout choices' }).getByRole('button').count(), 6)
  // The strip lists every open tab, so it always scrolls sideways at the full tab width.
  assert.equal(await strip.getAttribute('data-tab-fit'), 'scroll')
  assert.equal((await active.boundingBox()).width, 160)
  assert.equal(await active.locator('.workspace-tab-icon .lucide-bot').count(), 1)
  assert.equal(await active.locator('.workspace-tab-icon .task-dot').count(), 1)
  assert.equal(await active.locator('small').innerText(), 'Readable stacks 1')
  assert.equal(await active.locator('.recent-open').evaluate(el => getComputedStyle(el).fontWeight), '600')
  assert.equal(await active.evaluate(el => getComputedStyle(el, '::after').content), '""', 'the current tab has the curved foot of the top row')
  await row.locator('.tab-add').click({ button: 'right' })
  await page.getByRole('menuitemradio', { name: 'Scroll sideways' }).click()
  assert.ok(await strip.locator('.workspace-tab-cell').evaluateAll(cells => cells.every(cell => cell.getBoundingClientRect().width === 160)))
  await overlaysClosed(page)
  await page.reload()
  await strip.waitFor()
  assert.equal(await strip.getAttribute('data-tab-fit'), 'scroll')
  assert.equal(await toggle.getAttribute('aria-expanded'), 'true')

  await shell.getByRole('button', { name: 'Hide tabs and layout strip' }).click()
  await shell.waitFor({ state: 'hidden' })
  assert.equal(await toggle.getAttribute('aria-expanded'), 'false')
  assert.ok(await toggle.evaluate(el => document.activeElement === el))
  // The strip's own hide leaves Strip checked. Picking Strip again shows the strip (the state Mak reported in B1099).
  await toggle.press('Shift+F10')
  assert.equal(await mode('Strip').getAttribute('aria-checked'), 'true')
  await mode('Strip').click()
  await active.waitFor()
  assert.equal(await toggle.getAttribute('aria-expanded'), 'true')
  // Picking Dropdown hides the strip at once.
  await toggle.press('Shift+F10')
  await mode('Dropdown').click()
  await shell.waitFor({ state: 'hidden' })
  await prefsSettled(page, { prefs: { recentMode: 'dropdown', recentStrip: false } })
  assert.equal(await toggle.getAttribute('aria-expanded'), 'false')
  await toggle.click()
  await page.getByRole('dialog', { name: 'Recent tabs', exact: true }).waitFor()
  await page.keyboard.press('Escape')

  const rail = page.locator('.app-rail')
  await rail.getByRole('button', { name: /^Layout:/ }).click()
  await page.getByRole('button', { name: 'Tabs and layout strip', exact: true }).click()
  await strip.waitFor()
  assert.equal(await toggle.getAttribute('aria-expanded'), 'true')

  await page.clock.install()
  await toggle.dispatchEvent('pointerdown', { pointerType: 'touch', pointerId: 1, isPrimary: true })
  await page.clock.runFor(401)
  await toggle.dispatchEvent('pointerup', { pointerType: 'touch', pointerId: 1, isPrimary: true })
  await mode('Strip').waitFor()
  assert.equal(await mode('Strip').getAttribute('aria-checked'), 'true')
  await page.keyboard.press('Escape')
  await modeMenu.waitFor({ state: 'hidden' })

  await page.locator('.desktop-rail-settings').click()
  const settings = page.getByRole('dialog', { name: 'Settings' })
  await settings.getByRole('button', { name: 'Sidebar & chat' }).first().click()
  const setting = settings.getByRole('group', { name: 'Recent tabs', exact: true })
  assert.ok(await setting.getByRole('radio', { name: 'Strip', exact: true }).isChecked())
  // The Settings choice acts the same way as the menu.
  await setting.getByRole('radio', { name: 'Dropdown' }).check()
  await shell.waitFor({ state: 'hidden' })
  await setting.getByRole('radio', { name: 'Strip', exact: true }).check()
  await shell.waitFor()
  await setting.getByRole('radio', { name: 'Dropdown' }).check()
  await shell.waitFor({ state: 'hidden' })
  await settings.getByRole('button', { name: 'Close settings' }).click()
  await overlaysClosed(page)
  await page.reload()
  await toggle.click()
  await page.getByRole('dialog', { name: 'Recent tabs', exact: true }).waitFor()
  assert.deepEqual(errors, [])
})

test('Recent tabs show after Add in Tab row mode and remember the mode', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context, errors } = await fixture(browser, {
    viewport: { width: 1280, height: 800 },
    otherSession: true, prefsOverrides: { recentTabs: ['%201', '%2', '%1', '%3'] },
  })
  t.after(() => context.close())
  const row = page.locator(workspaceTabs)
  const toggle = row.locator('.recent-picker-toggle')
  const group = row.locator('.recent-inline')
  const divider = group.locator('.recent-inline-divider')
  const toolbar = group.getByRole('toolbar', { name: 'Recent tabs', exact: true })
  const modeMenu = page.getByRole('dialog', { name: 'Recent tabs mode' })
  const mode = label => modeMenu.getByRole('menuitemradio', { name: label, exact: true })

  await toggle.click({ button: 'right' })
  await mode('Tab row').click()
  await toolbar.waitFor()
  assert.equal(await toolbar.getAttribute('data-inline'), '')
  assert.equal(await page.locator('.recent-tabs-row').count(), 0)
  assert.equal(await divider.getAttribute('aria-hidden'), 'true')
  const add = row.locator('.tab-add')
  assert.equal(await add.evaluate(node => node.nextElementSibling?.matches('.recent-inline')), true)
  const addBox = await add.boundingBox()
  assert.ok((await group.boundingBox()).x >= addBox.x + addBox.width, 'the group starts after Add')

  const chip = toolbar.locator('.recent-chip')
  assert.equal(await chip.count(), 1, 'the row skips recent tabs from the current session')
  const openChip = chip.getByRole('button', { name: 'Draft the weekly plan, Planning', exact: true })
  assert.equal(await openChip.getAttribute('title'), 'Draft the weekly plan · Planning')
  assert.equal(await chip.locator('small').count(), 0)
  assert.equal(await chip.locator('.workspace-tab-icon').count(), 1)
  assert.equal(await chip.getByRole('button', { name: 'Close or remove Draft the weekly plan' }).getAttribute('tabindex'), '-1')
  const { width, height } = await chip.boundingBox()
  assert.equal(height, 28)
  assert.ok(width >= 96 && width <= 180, `chip width ${width} is within 96–180 px`)
  // B1212: a right-click on a chip opens its tab menu ("Show in this window"), not the row's Tab row menu.
  await openChip.click({ button: 'right' })
  const tabMenu = page.locator('dialog[open]').filter({ hasText: 'Show in this window' })
  await tabMenu.waitFor()
  assert.equal(await page.getByRole('dialog', { name: 'Tab row', exact: true }).count(), 0)
  await page.keyboard.press('Escape')
  await tabMenu.waitFor({ state: 'detached' })

  const picker = page.getByRole('dialog', { name: 'Recent tabs', exact: true })
  await toggle.click()
  await picker.getByRole('searchbox', { name: 'Search tabs' }).waitFor()
  assert.equal(await toggle.getAttribute('aria-expanded'), 'true')
  await page.keyboard.press('Escape')
  await picker.waitFor({ state: 'hidden' })
  assert.equal(await toggle.getAttribute('aria-expanded'), 'false')

  const toggleFromLayout = async () => {
    await page.locator('.app-rail').getByRole('button', { name: /^Layout:/ }).click()
    await page.getByRole('button', { name: 'Tabs and layout strip', exact: true }).click()
  }
  await toggleFromLayout()
  assert.equal(await group.count(), 0)
  await toggle.click({ button: 'right' })
  assert.equal(await mode('Tab row').getAttribute('aria-checked'), 'true')
  await page.keyboard.press('Escape')
  await modeMenu.waitFor({ state: 'hidden' })
  await toggleFromLayout()
  await toolbar.waitFor()

  await page.reload()
  await openChip.waitFor()
  await toggle.click({ button: 'right' })
  assert.equal(await mode('Tab row').getAttribute('aria-checked'), 'true')
  await page.keyboard.press('Escape')
  await modeMenu.waitFor({ state: 'hidden' })
  await openChip.click()
  await page.locator('.slot .chat-panel[data-pane="%201"]').waitFor()
  await toolbar.waitFor()
  await toggle.click({ button: 'right' })
  await mode('Dropdown').click()
  assert.equal(await group.count(), 0)
  assert.equal(await page.locator('.recent-tabs-row').count(), 0)
  assert.deepEqual(errors, [])
})

test('Tab row recent tabs move keyboard focus as chips are navigated and removed', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context, errors } = await fixture(browser, {
    otherSession: true, extraPlanningTabs: ['Review the draft', 'Publish the weekly plan'],
    prefsOverrides: { recentMode: 'inline', recentStrip: true, recentTabs: ['%201', '%202', '%203'] },
  })
  t.after(() => context.close())
  const row = page.locator(workspaceTabs)
  const group = row.locator('.recent-inline')
  const toolbar = group.getByRole('toolbar', { name: 'Recent tabs', exact: true })
  const first = toolbar.getByRole('button', { name: 'Draft the weekly plan, Planning', exact: true })
  const second = toolbar.getByRole('button', { name: 'Review the draft, Planning', exact: true })
  const last = toolbar.getByRole('button', { name: 'Publish the weekly plan, Planning', exact: true })
  const focused = locator => locator.evaluate(node => node === document.activeElement)
  await first.focus()
  await page.keyboard.press('ArrowRight')
  assert.ok(await focused(second), 'ArrowRight focuses the next chip')
  await page.keyboard.press('End')
  assert.ok(await focused(last), 'End focuses the last chip')
  await page.keyboard.press('ArrowRight')
  assert.ok(await focused(first), 'ArrowRight wraps from last to first')
  await page.keyboard.press('ArrowLeft')
  assert.ok(await focused(last), 'ArrowLeft wraps from first to last')
  await page.keyboard.press('Home')
  assert.ok(await focused(first), 'Home focuses the first chip')
  await page.keyboard.press('ArrowRight')
  await page.keyboard.press('Delete')
  await removeFromRecent(page)
  assert.equal(await second.count(), 0)
  assert.ok(await focused(last), 'Delete gives focus to the next chip')
  await page.keyboard.press('Backspace')
  await removeFromRecent(page)
  assert.equal(await last.count(), 0)
  assert.ok(await focused(first), 'Backspace on the last chip gives focus to the previous chip')
  await page.keyboard.press('Delete')
  await removeFromRecent(page)
  assert.equal(await group.count(), 0, 'the empty group and its divider leave the row')
  assert.ok(await focused(row.locator('.recent-picker-toggle')), 'the chevron gets focus when no chips remain')
  assert.deepEqual(errors, [])
})

test('Tab row recent tabs scroll within their share of the row', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const titles = Array.from({ length: 12 }, (_, index) => `Planning task ${index + 1} for the upcoming release review`)
  const { page, context, errors } = await fixture(browser, {
    extraPlanningTabs: titles,
    prefsOverrides: { recentTabs: titles.map((_, index) => `%${202 + index}`) },
  })
  t.after(() => context.close())
  const row = page.locator(workspaceTabs)
  const sessionTabs = row.getByRole('tab')
  const visibleIds = () => sessionTabs.evaluateAll(tabs => tabs.map(tab => tab.dataset.pane))
  await tab(row, '%1').waitFor()
  const before = await visibleIds()
  await row.locator('.recent-picker-toggle').click({ button: 'right' })
  await page.getByRole('menuitemradio', { name: 'Tab row' }).click()
  const group = row.locator('.recent-inline')
  const toolbar = group.getByRole('toolbar', { name: 'Recent tabs', exact: true })
  await toolbar.waitFor()
  assert.equal(await toolbar.locator('.recent-chip').count(), titles.length)
  const widths = await group.evaluate(node => ({
    group: node.getBoundingClientRect().width,
    row: node.parentElement.getBoundingClientRect().width,
    tabs: node.parentElement.querySelector('.pane-tabs').getBoundingClientRect().width,
    chevron: node.parentElement.querySelector('.recent-picker-toggle').getBoundingClientRect().width,
    add: node.parentElement.querySelector('.tab-add').getBoundingClientRect().width,
    padding: parseFloat(getComputedStyle(node.parentElement).paddingInlineStart) + parseFloat(getComputedStyle(node.parentElement).paddingInlineEnd),
  }))
  assert.ok(widths.group <= widths.row * 0.4, `group ${widths.group}px exceeds 40% of row ${widths.row}px`)
  assert.ok(widths.group >= Math.min(118, widths.row * 0.25), `group ${widths.group}px falls below its floor`)
  assert.ok(await toolbar.evaluate(node => node.scrollWidth > node.clientWidth), 'the toolbar scrolls sideways')
  assert.deepEqual(await visibleIds(), before, 'the session tabs stay visible')
  // The session's tabs get all of the row's content box that the group, the chevron and + do not take.
  assert.ok(widths.tabs >= widths.row - widths.padding - widths.group - widths.chevron - widths.add - 1, JSON.stringify(widths))
  assert.deepEqual(errors, [])
})

test('a cramped desktop row gives the space back to session tabs and shows recent tabs again when widened', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const wide = { width: 1280, height: 800 }
  const { page, context, errors } = await fixture(browser, {
    viewport: wide, otherSession: true,
    prefsOverrides: {
      layout: { desktop: { count: 1, panes: ['%1'], sidebar: true, inbox: true } },
      panelSizes: { classic: { sessions: 320, inbox: 320 } },
      tabFit: 'scroll', recentMode: 'inline', recentStrip: true, recentTabs: ['%201', '%1'],
    },
  })
  t.after(() => context.close())
  const row = page.locator(workspaceTabs)
  const group = row.locator('.recent-inline')
  const chip = group.locator('.recent-chip')
  await chip.waitFor()
  for (const width of [900, 1100]) {
    await t.test(`${width}px viewport`, async t => {
      await page.setViewportSize({ ...wide, width })
      await row.locator('.recent-inline[data-cramped="true"]').waitFor({ state: 'attached' })
      assert.equal(await group.boundingBox(), null)
      assert.equal(await group.evaluate(node => getComputedStyle(node).display), 'none')
      t.diagnostic(`cramped row width ${(await row.boundingBox()).width}px`)
      const gaps = await row.evaluate(node => {
        const tabs = node.querySelector('.pane-tabs').getBoundingClientRect()
        const add = node.querySelector('.tab-add').getBoundingClientRect()
        const right = node.getBoundingClientRect().right - parseFloat(getComputedStyle(node).paddingInlineEnd)
        return { beforeAdd: add.left - tabs.right, afterAdd: right - add.right }
      })
      assert.ok(Math.abs(gaps.beforeAdd) <= 1 && Math.abs(gaps.afterAdd) <= 1, JSON.stringify(gaps))
      await page.setViewportSize(wide)
      await chip.waitFor()
      assert.notEqual(await group.getAttribute('data-cramped'), 'true')
    })
  }
  assert.deepEqual(errors, [])
})

test('Show recent tabs switches Tab row mode to Strip in a desktop layout without agents', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const custom = { id: 'chat-only', name: 'Chat only', panels: ['chat'], grid: { columns: [{ main: 'chat' }] } }
  const { page, context, errors } = await fixture(browser, {
    viewport: { width: 1280, height: 800 }, otherSession: true,
    prefsOverrides: {
      look: { layout: 'custom:chat-only', surface: 'flat', backdrop: 'ember', custom },
      recentMode: 'inline', recentStrip: true, recentTabs: ['%201', '%1'],
    },
  })
  t.after(() => context.close())
  await page.locator('.app-shell.with-rail[data-layout="custom"] .slot .chat-panel[data-pane="%1"]').waitFor()
  assert.equal(await page.locator('.workspace-tabs').count(), 0)
  const strip = page.locator('.recent-tabs-row')
  assert.equal(await strip.count(), 0)

  await page.keyboard.press('Alt+Space')
  const menu = page.getByRole('dialog', { name: 'Search', exact: true })
  await menu.getByRole('combobox').fill('Show recent tabs')
  await menu.getByRole('option').filter({ has: page.getByText('Show recent tabs', { exact: true }) }).click()
  await strip.getByRole('button', { name: 'Draft the weekly plan, Planning', exact: true }).waitFor()
  assert.equal(await page.evaluate(() => JSON.parse(localStorage.getItem('tmux-chat.prefs.v1')).recentMode), 'strip')
  assert.deepEqual(errors, [])
})

test('Recent strip session names are readable on both current and inactive tabs', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  for (const theme of ['light', 'dark']) {
    await t.test(theme, async t => {
      const { page, context } = await fixture(browser, {
        theme, prefsOverrides: { recentTabs: ['%1', '%2', '%3'], recentMode: 'strip', recentStrip: true },
      })
      try {
        const row = page.locator('.desktop-top-tabs > .recent-tabs-row')
        const captions = row.locator('.recent-tab-label small')
        await captions.first().waitFor()
        assert.equal((await row.boundingBox()).height, 36)
        const samples = await captions.evaluateAll(labels => {
          const context = document.createElement('canvas').getContext('2d')
          const luminance = color => {
            context.fillStyle = color
            context.fillRect(0, 0, 1, 1)
            return [...context.getImageData(0, 0, 1, 1).data].slice(0, 3).map(channel => channel / 255)
              .map(channel => channel <= .04045 ? channel / 12.92 : ((channel + .055) / 1.055) ** 2.4)
              .reduce((sum, channel, index) => sum + channel * [.2126, .7152, .0722][index], 0)
          }
          return labels.map(label => {
            const cell = label.closest('.workspace-tab-cell')
            const caption = label.parentElement.getBoundingClientRect()
            const tab = cell.getBoundingClientRect()
            const current = cell.hasAttribute('data-current')
            const background = current ? cell : cell.closest('.recent-tabs-row')
            const [high, low] = [luminance(getComputedStyle(label).color), luminance(getComputedStyle(background).backgroundColor)].sort((a, b) => b - a)
            return { current, size: parseFloat(getComputedStyle(label).fontSize), contrast: (high + .05) / (low + .05),
              fits: caption.top >= tab.top && caption.bottom <= tab.bottom && caption.height >= 22 }
          })
        })
        assert.equal(samples.length, await row.locator('.recent-open').count(), 'every open tab names its session')
        assert.equal(samples.filter(sample => sample.current).length, 1)
        assert.ok(samples.every(sample => sample.size >= 11 && sample.contrast >= 4.5 && sample.fits), JSON.stringify(samples))
        t.diagnostic(samples.map(sample => `${sample.current ? 'current' : 'inactive'} ${sample.size}px, ${sample.contrast.toFixed(2)}:1`).join(' / '))
      } finally {
        await context.close()
      }
    })
  }
})
