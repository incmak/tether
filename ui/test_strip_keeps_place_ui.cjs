// B1022: a tab or stack pill that changes width must not move a strip that the user scrolled.
// B1861: a tab that opens, closes or moves in the background must not move the tabs on screen either.
// B1863: a closed stack's pill that gets wider must not push the focused or selected tab out of view.
// The real app, with fixture-only sessions and writes.
const assert = require('node:assert/strict')
const { test } = require('node:test')
const { getBrowser } = require('./browser_test_helper.cjs')
const { open } = require('./test_stack_groups_ui.cjs')

const LONG = 'A much longer name than before'
const SURFACES = [
  // The phone strip sizes each tab to its name.
  { name: '320 px phone', last: '%11', strip: '.phone-tabs .pane-tabs', options: { tablet: true, viewport: { width: 320, height: 640 } }, resized: { width: 360, height: 640 } },
  // The workspace strip has fixed tabs. Its open stack pills change width.
  { name: '1280 px desktop', last: '%15', strip: '.desktop-top-tabs > .workspace-tabs > .pane-tabs', options: { viewport: { width: 1280, height: 800 }, prefsOverrides: { tabFit: 'scroll' } }, resized: { width: 1200, height: 800 } },
]

async function fixture(t, surface, selected) {
  const browser = await getBrowser()
  t.after(() => browser.close())
  const { page, context, errors } = await open(browser, { readable: 'workspace', openStacks: ['primary', 'factory', 'checks', ''], ...surface.options })
  t.after(() => context.close())
  t.after(() => assert.deepEqual(errors, []))
  const strip = page.locator(surface.strip)
  await strip.locator('[role="tab"][aria-selected="true"]').waitFor()
  const data = await page.evaluate(() => fetch('/mobile/api/sessions').then(answer => answer.json()))
  // The strip orders tabs by the pane number in the label.
  data.sessions.sort((a, b) => a.label.split('.').at(-1) - b.label.split('.').at(-1))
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
  const phone = surface.strip.includes('phone-tabs')
  // Widen something that is not the selected tab: a tab on the phone, a stack pill on the desktop.
  const named = (pane, stack, name) => ({ sessions, groups }) => {
    if (phone) sessions.find(item => item.id === pane).pane_name = name
    else groups.$1.find(item => item.id === stack).name = name
  }
  // Long names are cut at a maximum width, so start with short ones. A tab with a "from" chip always has that width.
  await rename(all => { named('%3', 'primary', 'One')(all); named('%11', 'checks', 'Two')(all) })
  // The address opens %1 first.
  if (selected) {
    await strip.locator(`[role="tab"][data-pane="${selected}"]`).click()
    await strip.locator(`[data-pane="${selected}"][aria-selected="true"]`).waitFor()
    await settled()
  }
  const widen = { first: () => rename(named('%3', 'primary', LONG)), last: () => rename(named('%11', 'checks', LONG)) }
  // Change the tab list as an agent does in the background, and wait until the strip shows the new order.
  const ids = () => strip.locator('[role="tab"]').evaluateAll(tabs => tabs.map(tab => tab.dataset.pane).join())
  const relist = async edit => {
    const before = await ids()
    edit(data.sessions)
    data.sessions.forEach((item, index) => { item.label = item.label.replace(/\d+$/, index) })
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
    await page.waitForFunction(({ selector, before }) => [...document.querySelectorAll(`${selector} [role="tab"]`)].map(tab => tab.dataset.pane).join() !== before, { selector: surface.strip, before })
    await settled()
  }
  // The tabs that are fully on screen, or with `partly` also those at an edge, with their place on screen.
  const onScreen = (partly = false) => strip.evaluate((box, partly) => {
    const view = box.getBoundingClientRect()
    return Object.fromEntries([...box.querySelectorAll('[role="tab"]')].flatMap(tab => {
      const cell = (tab.closest('.workspace-tab-cell') ?? tab).getBoundingClientRect()
      const visible = partly ? cell.right > view.left + 1 && cell.left < view.right - 1 : cell.left >= view.left - 1 && cell.right <= view.right + 1
      return visible ? [[tab.dataset.pane, cell.left - view.left]] : []
    }))
  }, partly)
  // Scroll until the tab starts `x` px from the left edge of the strip.
  const putAt = async (id, x) => scrollTo(await strip.evaluate((box, { id, x }) => {
    const tab = box.querySelector(`[role="tab"][data-pane="${id}"]`)
    return (tab.closest('.workspace-tab-cell') ?? tab).getBoundingClientRect().left - box.getBoundingClientRect().left + box.scrollLeft - x
  }, { id, x }))
  const scrollTo = async left => {
    await strip.evaluate((box, left) => { box.scrollLeft = left }, left)
    await settled()
  }
  return { page, strip, read, settled, wheelToEnd, rename, widen, relist, onScreen, putAt }
}

const at = (sessions, id) => sessions.findIndex(item => item.id === id)
const openTab = (id, before) => sessions => {
  const next = sessions[at(sessions, before)]
  sessions.splice(at(sessions, before), 0, { ...next, id, thread: `fixture-${id.slice(1)}`, pane_name: 'Opened by an agent', from: undefined, coordinator: undefined })
}
const closeTab = id => sessions => { sessions.splice(at(sessions, id), 1) }
const moveTab = (id, before) => sessions => {
  const [moved] = sessions.splice(at(sessions, id), 1)
  const next = sessions[at(sessions, before)]
  sessions.splice(sessions.indexOf(next), 0, { ...moved, group: next.group })
}
// Every tab that was on screen has the same place on screen.
const assertStill = (before, after) => {
  for (const id of Object.keys(before)) assert.ok(Math.abs(after[id] - before[id]) <= 1, `${id} moved on screen: ${JSON.stringify({ before, after })}`)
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

  // The strip is scrolled past %1 (selected), %2 and %3 to %4, with room on both sides.
  const LIST_CHANGES = {
    'opens before the visible tabs': openTab('%400', '%3'),
    'opens after the visible tabs': openTab('%400', surface.last),
    'closes before the visible tabs': closeTab('%3'),
    'closes after the visible tabs': closeTab(surface.last),
    'moves from before to after the visible tabs': moveTab('%2', surface.last),
    'moves from after to before the visible tabs': moveTab(surface.last, '%3'),
  }
  for (const [what, edit] of Object.entries(LIST_CHANGES)) {
    test(`${surface.name}: the tabs on screen stay when another tab ${what}`, async t => {
      const { read, relist, onScreen, putAt } = await fixture(t, surface)
      await putAt('%4', 4)
      const before = await onScreen()
      assert.equal((await read()).selected, false, 'the selected tab is scrolled out of view')
      assert.ok('%4' in before)
      assert.ok(!('%3' in before) && !(surface.last in before), 'the changed tab is out of view')
      await relist(edit)
      assertStill(before, await onScreen())
    })
  }

  test(`${surface.name}: the tabs on screen stay when a visible tab moves away`, async t => {
    const { relist, onScreen, putAt } = await fixture(t, surface)
    await putAt('%4', 8)
    const before = await onScreen(true)
    assert.ok('%3' in before && '%4' in before && '%5' in before)
    await relist(moveTab('%4', surface.last))
    const after = await onScreen(true)
    // The gap closes, so one side has to shift. The other side stays.
    const still = Object.keys(before).filter(id => id !== '%4' && Math.abs(after[id] - before[id]) <= 1)
    assert.ok(still.length, `every tab moved on screen: ${JSON.stringify({ before, after })}`)
  })

  test(`${surface.name}: a tab that opens before a selected tab at the right edge keeps it in view`, async t => {
    const { strip, read, relist, putAt } = await fixture(t, surface, '%5')
    const room = await strip.evaluate(box => {
      const tab = box.querySelector('[role="tab"][data-pane="%5"]')
      return box.clientWidth - (tab.closest('.workspace-tab-cell') ?? tab).getBoundingClientRect().width - 1
    })
    await putAt('%5', Math.min(room, 450))
    assert.equal((await read()).selected, true)
    await relist(openTab('%400', '%5'))
    assert.equal((await read()).selected, true)
  })

  test(`${surface.name}: a tab that opens keeps the selected and the focused tab in view`, async t => {
    const { page, strip, read, relist, settled } = await fixture(t, surface, '%11')
    assert.equal((await read()).selected, true)
    await relist(openTab('%400', '%3'))
    assert.equal((await read()).selected, true)
    await strip.locator('[role="tab"][aria-selected="true"]').focus()
    await page.keyboard.press('Home')
    await settled()
    const before = await read()
    assert.equal(before.focused, true)
    await relist(openTab('%401', before.focusedPane))
    const after = await read()
    assert.equal(after.focusedPane, before.focusedPane)
    assert.equal(after.focused, true)
  })

  test(`${surface.name}: a selected tab that closes reveals the next selected tab`, async t => {
    const { strip, read, relist, wheelToEnd } = await fixture(t, surface)
    await wheelToEnd()
    assert.equal((await read()).selected, false)
    await relist(closeTab('%1'))
    assert.notEqual(await strip.locator('[aria-selected="true"]').getAttribute('data-pane'), '%1')
    assert.equal((await read()).selected, true)
  })
}

for (const [what, edit] of Object.entries({ opens: openTab('%400', '%3'), closes: closeTab('%3') })) {
  test(`320 px phone: the tabs on screen stay when no tab is fully in view and another tab ${what}`, async t => {
    const { relist, onScreen, putAt } = await fixture(t, SURFACES[0])
    await putAt('%4', -80)
    assert.deepEqual(await onScreen(), {})
    const before = await onScreen(true)
    assert.deepEqual(Object.keys(before), ['%4', '%5'])
    await relist(edit)
    assertStill(before, await onScreen(true))
  })
}

// Only the workspace strip has stack pills; a phone shows one stack at a time. The stack "checks" is closed, and the
// loose tabs after it are open. The tab at the right edge is the one that a wider pill pushes out.
const CLOSED = { openStacks: ['primary', 'factory', ''] }
const CLOSED_PILLS = [
  { ...SURFACES[1], options: { ...SURFACES[1].options, ...CLOSED } },
  { name: '768 px tablet', strip: '.tablet-shell .workspace-tabs > .pane-tabs', options: { tablet: true, viewport: { width: 768, height: 1024 }, prefsOverrides: { tabFit: 'scroll' }, ...CLOSED } },
]
const WIDER = {
  'gets a longer name': ({ groups }) => { groups.$1.find(item => item.id === 'checks').name = LONG },
  'gets a badge': ({ sessions }) => { sessions.find(item => item.id === '%9').state = 'Approval' },
}
for (const surface of CLOSED_PILLS) {
  for (const [what, edit] of Object.entries(WIDER)) {
    test(`${surface.name}: the selected tab stays in view when a closed stack ${what}`, async t => {
      const { strip, read, rename } = await fixture(t, surface, '%17')
      assert.equal(await strip.locator('.stack-pill[data-group-drop="checks"]').getAttribute('aria-expanded'), 'false')
      assert.equal((await read()).selected, true)
      await rename(edit)
      const after = await read()
      assert.equal(after.selected, true, `the selected tab is clipped: ${JSON.stringify(after)}`)
    })

    test(`${surface.name}: the focused tab stays in view when a closed stack ${what}`, async t => {
      const { strip, read, rename, wheelToEnd } = await fixture(t, surface)
      await wheelToEnd()
      await strip.locator('[role="tab"][data-pane="%17"]').evaluate(tab => tab.focus({ preventScroll: true }))
      const before = await read()
      assert.equal(before.selected, false, 'the selected tab is scrolled out of view')
      assert.equal(before.focused, true)
      await rename(edit)
      const after = await read()
      assert.equal(after.focusedPane, '%17')
      assert.equal(after.focused, true, `the focused tab is clipped: ${JSON.stringify({ before, after })}`)
    })

    test(`${surface.name}: a strip that the user scrolled stays when a closed stack ${what}`, async t => {
      const { read, rename, wheelToEnd } = await fixture(t, surface)
      await wheelToEnd()
      const before = await read()
      assert.equal(before.selected, false, 'the selected tab is scrolled out of view')
      await rename(edit)
      const after = await read()
      assert.ok(Math.abs(after.left - before.left) <= 1, `the strip moved from ${before.left} to ${after.left}`)
    })
  }
}
