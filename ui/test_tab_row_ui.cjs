// The real app, with fixture-only sessions and writes.
const assert = require('node:assert/strict')
const { test } = require('node:test')
const { getBrowser } = require('./browser_test_helper.cjs')
const { open, pill, tab } = require('./test_stack_groups_ui.cjs')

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
