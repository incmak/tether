// The real app, with fixture-only sessions and writes.
const assert = require('node:assert/strict')
const { test } = require('node:test')
const { getBrowser } = require('./browser_test_helper.cjs')
const { checkStackPaint, open, pill, tab } = require('./test_stack_groups_ui.cjs')

const viewport = { width: 1366, height: 800 }
const workspaceTabs = '.workspace > .workspace-tabs'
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

test('touch tablet landscape and 320 px phone keep their compact shell', async t => {
  const browser = await getBrowser()
  t.after(() => browser.close())
  for (const [size, shell] of [[{ width: 1024, height: 768 }, '.tablet-shell'], [{ width: 320, height: 640 }, '.phone-tabs']]) {
    const { page, context } = await fixture(browser, { tablet: true, viewport: size })
    try {
      await page.locator(shell + ' .chat-panel').waitFor()
      assert.equal(await page.locator(workspaceTabs).count(), 0)
      assert.equal(await page.locator(tools).count(), 0)
      await page.getByRole('button', { name: 'Stack: Parent of all. Change stack', exact: false }).waitFor()
    } finally {
      await context.close()
    }
  }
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
  await choice('Scroll sideways').focus()
  await page.keyboard.press('Enter')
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
  await page.reload()
  assert.equal(await row.getAttribute('data-tab-fit'), 'scroll')
  assert.deepEqual(errors, [])
})
