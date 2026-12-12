// B1212: tabs drag into window slots from the top tab strip, the Agents popover and the Pinned popover.
// Shift+F10 on a popover row opens the tab menu ("Show in this window"), the keyboard path for the same move.
// Serve the build in ui/dist (or DIST) through request routes. Every API request uses fixtures.
const { strict: assert } = require('node:assert')
const path = require('node:path')
const { getBrowser, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const origin = 'http://127.0.0.1:5142'
const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
// SHOTS=DIR saves screenshots of the drag states for review.
const shot = (page, name) => process.env.SHOTS ? page.screenshot({ path: path.join(process.env.SHOTS, name + '.png') }) : null
const states = { Alpha: 'Idle', Beta: 'Working', Gamma: 'Approval', Delta: 'Idle' }
const panes = Object.entries(states).map(([name, state], i) => ({ id: `%${i + 1}`, tmux_session: '$a', label: 'Session A', pane_name: name,
  agent: 'claude', state, since: state === 'Working' ? Date.now() / 1000 - 60 : undefined, dir: '/srv/fixture', thread: `thread-${i}`, writable: true }))
panes.push({ id: '%5', tmux_session: '$b', label: 'Session B', pane_name: 'Epsilon', agent: 'claude', state: 'Idle', dir: '/srv/fixture', thread: 'thread-4', writable: true })

async function open(browser, width) {
  const context = await browser.newContext({ viewport: { width, height: 900 }, serviceWorkers: 'block' })
  const page = await context.newPage(), errors = []
  page.setDefaultTimeout(15000)
  page.on('pageerror', error => errors.push(error.message))
  await page.routeWebSocket('**/*', socket => socket.close())
  const prefs = prefsStore()
  await page.route('**/*', route => {
    const request = route.request(), url = new URL(request.url())
    if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
    if (url.pathname.includes('/api/')) {
      const endpoint = url.pathname.split('/api/')[1]
      if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
      if (request.method() !== 'GET') return route.fulfill({ json: { ok: true } })
      if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
      const pane = panes.find(item => item.id === url.searchParams.get('session')) || panes[0]
      const fixtures = {
        'autonomy/review': emptyApiFixtures['autonomy/review'], reminders: emptyApiFixtures.reminders, undo: emptyApiFixtures.undo,
        sessions: { sessions: panes, default_thread: panes[0].thread },
        chat: { messages: [], earlier: 0, limit: 40, session: pane.id, thread: pane.thread, agent: pane.agent, state: pane.state, writable: true },
        footer: { observed: true }, host: { name: 'Fixture' },
        'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
        catalog: { commands: [], plugins: [], mcp: [] }, usage: { claude: null, codex: null },
        subagents: { main: {}, agents: [], tasks: [] }, 'codex-runs': { runs: [] },
        'browser/agents': { enabled: false, agents: [], asks: [] },
        'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
        'work/board': { revision: 1, projects: [], items: [], stages: [] },
      }
      return route.fulfill({ json: fixtures[endpoint] || {} })
    }
    if (url.origin === origin && url.pathname.startsWith('/chat/') && request.method() === 'GET') {
      const file = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.resolve(DIST, '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
      if (file !== path.join(DIST, 'index.html') && !file.startsWith(DIST + path.sep)) return route.fulfill({ status: 404, body: '' })
      return route.fulfill({ path: file, headers: { 'Cache-Control': 'no-store' } }).catch(() => route.fulfill({ status: 404, body: '' }))
    }
    return route.abort('blockedbyclient')
  })
  await page.addInitScript(() => {
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    if (!sessionStorage.getItem('seeded')) {
      sessionStorage.setItem('seeded', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%1', voiceOff: true, voiceSound: false, sidePins: [{ pane: '%4' }, { pane: '%2' }], recentTabs: ['%5', '%3', '%4'],
        layout: { desktop: { sidebar: false, inbox: false }, active: '$a', desks: { $a: { count: 1, panes: ['%1'], focus: 0 } } } }))
    }
    navigator.serviceWorker.register = () => Promise.reject(new Error('Fixture disables service workers'))
  })
  await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'domcontentloaded', timeout: 45000 })
  return { context, page, errors }
}

const center = box => ({ x: box.x + box.width / 2, y: box.y + box.height / 2 })

async function main() {
  const browser = await getBrowser()
  // Desktop: every source drops into a slot.
  {
    const { context, page, errors } = await open(browser, 1280)
    try {
      await page.locator('.slot').first().waitFor()
      const labels = () => page.evaluate(() => [...document.querySelectorAll('.slot:not([hidden]) .chat-header h1')].map(el => el.innerText).join('|'))
      const settle = async want => { await page.waitForFunction(want => [...document.querySelectorAll('.slot:not([hidden]) .chat-header h1')].map(el => el.innerText).join('|') === want, want, { timeout: 5000 }).catch(() => {}); assert.equal(await labels(), want) }
      await settle('Alpha')
      const slot = index => page.locator(`.slot[data-slot="${index}"]`)

      // A frame fills window 1, like a terminal. It must not take the pointer during the drag.
      await slot(0).evaluate(el => { const frame = document.createElement('iframe'); frame.id = 'probe-frame'; frame.srcdoc = '<body style="margin:0;height:100vh"></body>'; frame.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;border:0;z-index:5'; el.style.position = 'relative'; el.append(frame) })
      // 1. Top strip: drag the Beta tab down to the right edge of window 1. The drop hint and a label follow the pointer.
      const tab = page.locator('.desktop-top-tabs > .workspace-tabs [role="tab"][data-pane="%2"]')
      const from = center(await tab.boundingBox())
      const box = await slot(0).boundingBox()
      await page.mouse.move(from.x, from.y)
      await page.mouse.down()
      await page.mouse.move(from.x, from.y + 4, { steps: 2 })
      await page.mouse.move(box.x + box.width - 24, box.y + box.height / 2, { steps: 12 })
      await page.locator('.slot[data-slot="0"] .drop-hint.right').waitFor()
      assert.equal(await page.locator('.slot[data-slot="0"] .drop-hint.right').innerText(), 'Open on the right')
      assert.equal(await page.locator('.touch-ghost').innerText(), 'Beta')
      await shot(page, 'strip-drag-1280')
      assert.equal(await page.evaluate(() => 'paneDrag' in document.documentElement.dataset), true, 'frames do not take the pointer during the drag')
      await page.mouse.up()
      await settle('Alpha|Beta')
      assert.equal(await page.locator('.touch-ghost').count(), 0)
      assert.equal(await page.locator('.drop-hint:not(.touch-drop-hint)').count(), 0)
      assert.equal(await page.evaluate(() => 'paneDrag' in document.documentElement.dataset), false)
      await page.evaluate(() => document.getElementById('probe-frame')?.remove())
      console.log('ok a strip tab drops beside a window, also over a frame')

      // Back undoes the drop; Forward does it again.
      const back = page.getByRole('button', { name: 'Back', exact: true })
      await back.click()
      await settle('Alpha')
      await page.getByRole('button', { name: 'Forward', exact: true }).click()
      await settle('Alpha|Beta')
      console.log('ok Back undoes a drop from the strip')

      // A tab that a window already shows moves: Alpha from window 1 to the right of Beta.
      const alpha = center(await page.locator('.desktop-top-tabs > .workspace-tabs [role="tab"][data-pane="%1"]').boundingBox())
      const right = await slot(1).boundingBox()
      await page.mouse.move(alpha.x, alpha.y)
      await page.mouse.down()
      await page.mouse.move(alpha.x, alpha.y + 40, { steps: 4 })
      await page.mouse.move(right.x + right.width - 16, right.y + right.height / 2, { steps: 10 })
      await page.locator('.slot[data-slot="1"] .drop-hint.right').waitFor()
      await page.mouse.up()
      await settle('Beta|Alpha')
      await back.click()
      await settle('Alpha|Beta')
      console.log('ok a strip tab already in a window moves to the drop')

      // 2. Back over the strip, the same drag reorders again; nothing lands in a window.
      const delta = page.locator('.desktop-top-tabs > .workspace-tabs [role="tab"][data-pane="%4"]')
      const start = center(await delta.boundingBox())
      await page.mouse.move(start.x, start.y)
      await page.mouse.down()
      await page.mouse.move(start.x, start.y + 200, { steps: 8 })
      await page.locator('.touch-ghost').waitFor()
      await page.mouse.move(start.x - 40, start.y, { steps: 8 })
      assert.equal(await page.locator('.touch-ghost').count(), 0, 'the label goes when the tab is back over the strip')
      await page.mouse.up()
      await settle('Alpha|Beta')
      console.log('ok a strip tab back over the strip does not drop')
      // A press whose mouse-up the window misses (released outside the browser) ends at the next move without a button.
      // Wait until the strip has settled after the last drag: no tab is still sliding back.
      await page.waitForFunction(() => [...document.querySelectorAll('.desktop-top-tabs [role="tab"]')].every(tab => !tab.style.transform && !tab.getAnimations().length))
      await delta.hover()
      await page.mouse.down()
      assert.equal(await page.evaluate(() => 'paneDrag' in document.documentElement.dataset), true)
      await page.evaluate(() => window.dispatchEvent(new MouseEvent('mousemove', { clientX: 5, clientY: 400, buttons: 0 })))
      assert.equal(await page.evaluate(() => 'paneDrag' in document.documentElement.dataset), false, 'frames take clicks again')
      // Release away from the tab, as the user did: no click opens it.
      await page.mouse.move(start.x, start.y + 300)
      await page.mouse.up()
      await settle('Alpha|Beta')
      console.log('ok a strip press with a lost mouse-up lets go of the frames')

      // 3. Agents popover: drag the Gamma row onto window 2. It replaces Beta there; the popover closes.
      await page.locator('.agent-bubble').first().click()
      const gamma = page.locator('.agent-pop .running-list button').filter({ hasText: 'Gamma' })
      assert.equal(await gamma.getAttribute('draggable'), 'true')
      await shot(page, 'agents-pop-1280')
      await gamma.dragTo(slot(1), { targetPosition: { x: (await slot(1).boundingBox()).width / 2, y: 300 } })
      await settle('Alpha|Gamma')
      await page.locator('.agent-pop').waitFor({ state: 'detached' })
      console.log('ok an Agents row drops into a window')

      // 4. Pinned popover: drag Delta to the left edge of window 1.
      await page.locator('.side-pin-bubble').first().click()
      const pinned = page.locator('.side-pin-pop .side-pin-open').filter({ hasText: 'Delta' })
      await pinned.dragTo(slot(0), { targetPosition: { x: 16, y: 300 } })
      await settle('Delta|Alpha|Gamma')
      await page.locator('.side-pin-pop').waitFor({ state: 'detached' })
      console.log('ok a Pinned row drops beside a window')

      // 5. A drag that ends outside the slots (here on the bubble) keeps the popover open. The hidden popover is not a
      // target: a drop over it lands in the slot behind it.
      await page.locator('.agent-bubble').first().click()
      const beta = page.locator('.agent-pop .running-list button').filter({ hasText: 'Beta' })
      await beta.dragTo(page.locator('.agent-bubble').first())
      await settle('Delta|Alpha|Gamma')
      assert.equal(await page.locator('.agent-pop.drag-away').count(), 0, 'the popover shows again')
      await page.locator('.agent-pop').waitFor()

      // 6. Keyboard path: Shift+F10 on the row opens the tab menu with "Show in this window". Escape returns to the bubble.
      await beta.focus()
      await page.keyboard.press('Shift+F10')
      const menu = page.locator('dialog[open]').filter({ hasText: 'Show in this window' })
      await menu.waitFor()
      await menu.getByRole('button', { name: 'Show in the focused slot' }).waitFor()
      await page.locator('.agent-pop').waitFor({ state: 'detached' })
      await page.keyboard.press('Escape')
      await menu.waitFor({ state: 'detached' })
      await page.waitForFunction(() => document.activeElement?.classList.contains('agent-bubble'))
      console.log('ok Shift+F10 on an Agents row opens the tab menu; Escape returns to the bubble')

      // 7. The menu item does the move: Beta into the focused window.
      await page.locator('.side-pin-bubble').first().click()
      await page.locator('.side-pin-pop .side-pin-open').filter({ hasText: 'Beta' }).click({ button: 'right' })
      await menu.waitFor()
      const focusedName = await page.locator('.slot.focused .chat-header h1').innerText()
      await menu.getByRole('button', { name: 'Show in the focused slot' }).click()
      await page.waitForFunction(() => document.querySelector('.slot.focused .chat-header h1')?.textContent === 'Beta')
      assert.notEqual(focusedName, 'Beta')
      console.log('ok right-click on a Pinned row opens the tab menu; its item shows the tab in the window')

      // 8. Recent dropdown: a modal list, so no drag. Shift+F10 on a row opens the tab menu; Escape returns to the toggle.
      const toggle = page.locator('.desktop-top-tabs .recent-picker-toggle')
      await toggle.click()
      const pick = page.locator('dialog[open] .recent-pick:not([aria-current])').first()
      await pick.waitFor()
      assert.equal(await pick.getAttribute('draggable'), null)
      assert.equal(await pick.getAttribute('aria-keyshortcuts'), 'Delete Shift+F10')
      await pick.focus()
      await page.keyboard.press('Shift+F10')
      await menu.waitFor()
      assert.equal(await page.locator('dialog[open] .recent-pick').count(), 0, 'the dropdown closes')
      await shot(page, 'recent-menu-1280')
      await page.keyboard.press('Escape')
      await menu.waitFor({ state: 'detached' })
      await page.waitForFunction(() => document.activeElement?.classList.contains('recent-picker-toggle'))
      console.log('ok Shift+F10 in the Recent dropdown opens the tab menu; Escape returns to the toggle')

      // 9. A dragged row leaves the list during the drag: Beta ends its turn, so the Agents list drops it.
      // The removed row gets no dragend. The drag must still clean up: frames take clicks again, the popover goes.
      const dragFlag = () => page.evaluate(() => 'paneDrag' in document.documentElement.dataset)
      const dragRow = async (row, to) => {
        const from = center(await row.boundingBox())
        await page.mouse.move(from.x, from.y)
        await page.mouse.down()
        await page.mouse.move(from.x - 10, from.y, { steps: 3 })
        assert.equal(await dragFlag(), true, 'the drag started')
        panes[1].state = 'Idle'
        await row.waitFor({ state: 'detached', timeout: 10000 })
        await page.mouse.move(to.x, to.y, { steps: 6 })
        await page.mouse.up()
      }
      await page.locator('.agent-bubble').first().click()
      const slotBox = await slot(0).boundingBox()
      await dragRow(page.locator('.agent-pop .running-list button').filter({ hasText: 'Beta' }), { x: slotBox.x + slotBox.width / 2, y: slotBox.y + 300 })
      await page.waitForFunction(() => !('paneDrag' in document.documentElement.dataset))
      await page.locator('.agent-pop').waitFor({ state: 'detached' })
      await settle('Beta|Alpha|Gamma')
      console.log('ok a row that leaves the list mid-drag still drops and cleans up')
      // The same, cancelled: the drop lands on no target. The next pointer move cleans up; the popover shows again.
      panes[1].state = 'Working'
      await page.locator('.agent-bubble').first().click()
      const bubbleBox = center(await page.locator('.agent-bubble').first().boundingBox())
      await page.locator('.agent-pop .running-list button').filter({ hasText: 'Beta' }).waitFor({ timeout: 10000 })
      await dragRow(page.locator('.agent-pop .running-list button').filter({ hasText: 'Beta' }), bubbleBox)
      await page.mouse.move(bubbleBox.x - 40, bubbleBox.y)
      await page.waitForFunction(() => !('paneDrag' in document.documentElement.dataset))
      assert.equal(await page.locator('.agent-pop.drag-away').count(), 0, 'the popover shows again')
      await page.keyboard.press('Escape')
      await page.locator('.agent-pop').waitFor({ state: 'detached' })
      console.log('ok a cancelled drag of a row that left the list cleans up on the next move')

      // 10. Recent tabs in the tab row: a chip drags into a window like a popover row.
      await page.locator('.desktop-top-tabs .recent-picker-toggle').click({ button: 'right' })
      await page.getByRole('dialog', { name: 'Recent tabs mode' }).getByRole('menuitemradio', { name: 'Tab row', exact: true }).click()
      const chip = page.locator('.desktop-top-tabs .recent-inline .recent-open').filter({ hasText: 'Epsilon' })
      assert.equal(await chip.getAttribute('draggable'), 'true')
      await chip.dragTo(slot(2), { targetPosition: { x: (await slot(2).boundingBox()).width - 12, y: 300 } })
      await settle('Beta|Alpha|Gamma|Epsilon')
      assert.equal(await dragFlag(), false)
      console.log('ok a Recent chip in the tab row drops beside a window')
      assert.deepEqual(errors, [])
    } finally { await context.close() }
  }
  // Phone width: no slots, so the rows do not drag; they still open their tab.
  {
    const { context, page, errors } = await open(browser, 320)
    try {
      await page.getByPlaceholder('Message Alpha').waitFor()
      const bubble = page.locator('.agent-bubble, .agent-status-chip').first()
      await bubble.click()
      const row = page.locator('.agent-pop .running-list button').filter({ hasText: 'Gamma' })
      await row.waitFor()
      await shot(page, 'agents-pop-320')
      assert.equal(await row.getAttribute('draggable'), null, 'no drag without window slots')
      await row.click()
      await page.getByPlaceholder('Message Gamma').waitFor()
      assert.deepEqual(errors, [])
      console.log('ok at 320 px the rows open their tab and do not drag')
    } finally { await context.close() }
  }
  await browser.close()
}

if (require.main === module) main().catch(error => { console.error(error); process.exit(1) })
module.exports = { open, panes }
