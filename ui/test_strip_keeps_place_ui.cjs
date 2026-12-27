// B1022: a tab or stack pill that changes width must not move a strip that the user scrolled.
// The real app, with fixture-only sessions and writes.
const assert = require('node:assert/strict')
const { test } = require('node:test')
const { getBrowser } = require('./browser_test_helper.cjs')
const { open } = require('./test_stack_groups_ui.cjs')

const LONG = 'A much longer name than before'
const SURFACES = [
  // The phone strip sizes each tab to its name.
  { name: '320 px phone', strip: '.phone-tabs .pane-tabs', options: { tablet: true, viewport: { width: 320, height: 640 } }, resized: { width: 360, height: 640 } },
  // The workspace strip has fixed tabs. Its open stack pills change width.
  { name: '1280 px desktop', strip: '.desktop-top-tabs > .workspace-tabs > .pane-tabs', options: { viewport: { width: 1280, height: 800 }, prefsOverrides: { tabFit: 'scroll' } }, resized: { width: 1200, height: 800 } },
]

async function fixture(t, surface, selected = '%1') {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context, errors } = await open(browser, { readable: 'workspace', openStacks: ['primary', 'factory', 'checks', ''], ...surface.options, prefsOverrides: { ...surface.options.prefsOverrides, selected } })
  t.after(() => context.close())
  t.after(() => assert.deepEqual(errors, []))
  const strip = page.locator(surface.strip)
  await strip.locator('[role="tab"][aria-selected="true"]').waitFor()
  const data = await page.evaluate(() => fetch('/mobile/api/sessions').then(answer => answer.json()))
  await page.route('**/mobile/api/sessions', route => route.fulfill({ json: data }))
  const settled = () => page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done()))))
  const read = () => strip.evaluate(box => {
    const view = box.getBoundingClientRect()
    const inside = tab => {
      const cell = (tab.closest('.workspace-tab-cell') ?? tab).getBoundingClientRect()
      return cell.left >= view.left - 1 && cell.right <= view.right + 1
    }
    const focused = box.contains(document.activeElement) ? document.activeElement : null
    return { left: box.scrollLeft, full: box.scrollWidth, selected: inside(box.querySelector('[aria-selected="true"]')), focused: focused && inside(focused), focusedPane: focused?.dataset.pane }
  })
  // Send new names to the page, as a refresh of the session list does, and wait until the strip has the new width.
  const rename = async edit => {
    const { full } = await read()
    edit(data)
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
    await page.waitForFunction(({ selector, full }) => document.querySelector(selector).scrollWidth !== full, { selector: surface.strip, full })
    await settled()
  }
  // Real wheel input to the right end of the strip.
  const wheelToEnd = async () => {
    const box = await strip.boundingBox()
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
    await page.mouse.wheel(5000, 0)
    await page.waitForFunction(selector => { const box = document.querySelector(selector); return box.scrollLeft >= box.scrollWidth - box.clientWidth - 1 }, surface.strip)
    await settled()
  }
  const phone = !!surface.options.tablet
  // Widen something that is not the selected tab: a tab on the phone, a stack pill on the desktop.
  const named = (pane, stack, name) => ({ sessions, groups }) => {
    if (phone) sessions.find(item => item.id === pane).pane_name = name
    else groups.$1.find(item => item.id === stack).name = name
  }
  // Long names are cut at a maximum width, so start with short ones. A tab with a "from" chip always has that width.
  await rename(all => { named('%3', 'primary', 'One')(all); named('%11', 'checks', 'Two')(all) })
  const widen = { first: () => rename(named('%3', 'primary', LONG)), last: () => rename(named('%11', 'checks', LONG)) }
  return { page, strip, read, settled, wheelToEnd, widen }
}

for (const surface of SURFACES) {
  test(`${surface.name}: a width change keeps the place of a strip that the user scrolled`, async t => {
    const { page, strip, read, settled, wheelToEnd, widen } = await fixture(t, surface)
    await wheelToEnd()
    const before = await read()
    assert.equal(before.selected, false, 'the selected tab is scrolled out of view')
    await widen.last()
    const after = await read()
    assert.ok(Math.abs(after.left - before.left) <= 1, `the strip moved from ${before.left} to ${after.left}`)

    // The focus is still on a tab that the wheel moved out of view: the width change leaves the strip alone too.
    await strip.locator('[role="tab"][aria-selected="true"]').focus()
    await wheelToEnd()
    const wheeled = await read()
    assert.equal(wheeled.focused, false, 'the focused tab is scrolled out of view')
    await widen.first()
    const kept = await read()
    assert.ok(Math.abs(kept.left - wheeled.left) <= 1, `the strip moved from ${wheeled.left} to ${kept.left}`)

    // A real resize still reveals the selected tab.
    await page.evaluate(() => document.activeElement.blur())
    await page.setViewportSize(surface.resized)
    await page.waitForFunction(width => innerWidth === width, surface.resized.width)
    await settled()
    assert.equal((await read()).selected, true, 'a resize reveals the selected tab')
  })

  test(`${surface.name}: a width change keeps the focused tab fully in view`, async t => {
    const { page, strip, read, settled, widen } = await fixture(t, surface)
    await strip.locator('[role="tab"][aria-selected="true"]').focus()
    await page.keyboard.press('End')
    await settled()
    const before = await read()
    assert.equal(before.focused, true)
    assert.equal(before.selected, false, 'End scrolls the selected tab out of view')
    await widen.last()
    const after = await read()
    assert.equal(after.focusedPane, before.focusedPane)
    assert.equal(after.focused, true, `the focused tab is clipped: ${JSON.stringify({ before, after })}`)
  })

  test(`${surface.name}: a width change keeps a selected tab in view that was in view`, async t => {
    // The last tab is at the edge: a wider item before it would push it out.
    const { read, widen } = await fixture(t, surface, '%11')
    assert.equal((await read()).selected, true)
    await widen.first()
    assert.equal((await read()).selected, true)
  })
}
