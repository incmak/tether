// B1207: Back and Forward keep the desktop layout. A 3-window split survives a trip to another session's layout,
// each window steps back on its own, and one click focuses a window and its composer.
// Serve the build in ui/dist (or DIST) through request routes. Every API request uses fixtures.
const { strict: assert } = require('node:assert')
const path = require('node:path')
const { getBrowser, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const origin = 'http://127.0.0.1:5142'
const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const names = { $a: 'Session A', $b: 'Session B', $c: 'Session C', $d: 'Session D' }
const panes = [['Alpha', '$a'], ['Beta', '$a'], ['Gamma', '$a'], ['Epsilon', '$a'], ['Delta', '$b'], ['Zeta', '$c'], ['Eta', '$a'], ['Pi', '$d'], ['Rho', '$d'], ['Sigma', '$d']].map(([name, session], i) => ({ id: `%${i + 1}`, tmux_session: session,
  label: names[session], pane_name: name, agent: 'claude', state: 'Idle', dir: '/srv/fixture', thread: `thread-${i}`, writable: true }))

async function main() {
  const browser = await getBrowser()
  const width = Number(process.env.WIDTH || 1280)
  const context = await browser.newContext({ viewport: { width, height: 900 }, serviceWorkers: 'block' })
  try {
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
          chat: { messages: [], earlier: 0, limit: 40, session: pane.id, thread: pane.thread, agent: pane.agent, state: 'Idle', writable: true },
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
        localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%5', voiceOff: true, voiceSound: false, sideMode: 'sessions',
          layout: { desktop: { sidebar: true, inbox: false }, active: '$a', desks: { $a: { count: 3, panes: ['%1', '%5', '%3'], guests: ['%5'], focus: 1 } } } }))
      }
      navigator.serviceWorker.register = () => Promise.reject(new Error('Fixture disables service workers'))
    })
    await page.goto(`${origin}/chat/?session=%255`, { waitUntil: 'domcontentloaded', timeout: 45000 })
    await page.locator('.slot').nth(2).waitFor()
    const labels = () => page.evaluate(() => [...document.querySelectorAll('.slot:not([hidden]) .chat-header h1')].map(el => el.innerText).join('|'))
    const settle = async want => { await page.waitForFunction(want => [...document.querySelectorAll('.slot:not([hidden]) .chat-header h1')].map(el => el.innerText).join('|') === want, want, { timeout: 5000 }).catch(() => {}); assert.equal(await labels(), want) }
    const back = page.getByRole('button', { name: 'Back', exact: true })
    const forward = page.getByRole('button', { name: 'Forward', exact: true })
    await settle('Alpha|Delta|Gamma')
    const sidebar = name => page.locator('.sidebar-inner').getByText(name, { exact: true }).first()
    // Session A starts folded: open it so its tabs show.
    const folded = page.locator('.sidebar-inner .session-main[aria-expanded="false"]').filter({ hasText: 'Session A' })
    if (await folded.count()) await folded.click()
    await sidebar('Epsilon').waitFor()
    const focused = async slot => assert.equal(await page.locator(`.slot[data-slot="${slot}"].focused`).count(), 1, `window ${slot + 1} has the focus`)

    // 1. Mak's case: window 2 shows a guest from Session B, then another tab. Back brings the guest back into
    // window 2. Before B1207 it opened Session B's own layout: one window.
    await sidebar('Epsilon').click()
    await settle('Alpha|Epsilon|Gamma')
    await back.click()
    await settle('Alpha|Delta|Gamma')
    await focused(1)
    await forward.click()
    await settle('Alpha|Epsilon|Gamma')
    console.log('ok Back returns the guest to window 2 and keeps the 3 windows')

    // 2. Another session's layout, then Back: the 3 windows come back.
    await sidebar('Session C').click()
    await settle('Zeta')
    await back.click()
    await settle('Alpha|Epsilon|Gamma')
    await forward.click()
    await settle('Zeta')
    await back.click()
    await settle('Alpha|Epsilon|Gamma')
    console.log('ok Back after another session keeps the 3 windows')

    // 3. One click on window 3's composer focuses window 3 and puts the caret in its composer.
    const composer = page.locator('.slot[data-slot="2"]').getByPlaceholder('Message Gamma')
    await composer.click()
    await focused(2)
    assert.equal(await composer.evaluate(el => el === document.activeElement), true, 'one click puts the caret in the composer')
    console.log('ok one click focuses window 3 and its composer')

    // 3b. One click on the title of a window without the focus focuses it and its composer. It does not open the
    // Session details dialog: before B1207 that dialog took the click, so the user had to click twice.
    const caret = name => page.evaluate(name => document.activeElement?.getAttribute('placeholder') === `Message ${name}`, name)
    await page.locator('.slot[data-slot="0"] .chat-title').click()
    await focused(0)
    assert.equal(await page.locator('dialog[open]').count(), 0, 'the first click on a title does not open Session details')
    assert.equal(await caret('Alpha'), true, 'the first click on a title puts the caret in the composer')
    // A click on the empty chat area of another window does the same.
    await page.locator('.slot[data-slot="2"]').getByText('No messages yet').click()
    await focused(2)
    assert.equal(await caret('Gamma'), true, 'a click on the chat area puts the caret in the composer')
    // In the focused window, the title still opens Session details, by mouse and by keyboard.
    await page.locator('.slot[data-slot="2"] .chat-title').click()
    await page.locator('dialog[open].session-details').waitFor()
    await page.keyboard.press('Escape')
    await page.locator('dialog[open]').waitFor({ state: 'detached' })
    await page.locator('.slot[data-slot="0"] .chat-title').focus()
    await focused(0)
    await page.keyboard.press('Enter')
    await page.locator('dialog[open].session-details').waitFor()
    await page.keyboard.press('Escape')
    await page.locator('dialog[open]').waitFor({ state: 'detached' })
    console.log('ok one click on a window title or chat area focuses the window and its composer')

    // 4. Back in window 1 does not undo window 2's step; Back in window 2 does.
    await page.locator('.slot[data-slot="0"] .slot-badge').click()
    await focused(0)
    await back.click()
    await settle('Alpha|Epsilon|Gamma')
    await page.locator('.slot[data-slot="1"] .slot-badge').click()
    await back.click()
    await settle('Alpha|Delta|Gamma')
    await forward.click()
    await settle('Alpha|Epsilon|Gamma')
    console.log('ok Back and Forward move only the focused window')

    // 5. A switch to a grid of 4 windows (Ctrl+Shift+\\) is a step: Back restores the 3.
    const count = () => page.locator('.slot:not([hidden])').count()
    await page.evaluate(() => document.activeElement?.blur())
    await page.keyboard.press('Control+Shift+Backslash')
    await page.waitForFunction(() => document.querySelectorAll('.slot:not([hidden])').length === 4)
    await back.click()
    await settle('Alpha|Epsilon|Gamma')
    console.log('ok a switch to 4 windows is undone by Back')

    // 6. A reload keeps the steps for this browser tab.
    await page.reload({ waitUntil: 'domcontentloaded' })
    await page.locator('.slot').nth(2).waitFor()
    await settle('Alpha|Epsilon|Gamma')
    await forward.click()
    await page.waitForFunction(() => document.querySelectorAll('.slot:not([hidden])').length === 4)
    assert.equal(await count(), 4)
    console.log('ok the steps survive a reload')

    // 7. B1233: Back never shows one tab in two windows. Window 2 now shows Beta, so window 1's Back passes its step
    // to Beta and goes to Alpha. Window 2 keeps its own history.
    await back.click()
    await settle('Alpha|Epsilon|Gamma')
    await page.locator('.slot[data-slot="0"] .slot-badge').click()
    await sidebar('Beta').click()
    await settle('Beta|Epsilon|Gamma')
    await sidebar('Eta').click()
    await settle('Eta|Epsilon|Gamma')
    await page.locator('.slot[data-slot="1"] .slot-badge').click()
    await sidebar('Beta').click()
    await settle('Eta|Beta|Gamma')
    await page.locator('.slot[data-slot="0"] .slot-badge').click()
    await back.click()
    await settle('Alpha|Beta|Gamma')
    await page.locator('.slot[data-slot="1"] .slot-badge').click()
    await back.click()
    await settle('Alpha|Epsilon|Gamma')
    console.log('ok Back skips a tab that another window shows')

    // 8. B1233: a layout change drops the windows' undone steps. Window 2 could redo Beta; after the switch to 4
    // windows Forward is off, and Forward after Back redoes the switch.
    assert.equal(await forward.isDisabled(), false)
    await page.evaluate(() => document.activeElement?.blur())
    await page.keyboard.press('Control+Shift+Backslash')
    await page.waitForFunction(() => document.querySelectorAll('.slot:not([hidden])').length === 4)
    assert.equal(await forward.isDisabled(), true, 'the old window step is not Forward after a layout change')
    await back.click()
    await settle('Alpha|Epsilon|Gamma')
    await forward.click()
    await page.waitForFunction(() => document.querySelectorAll('.slot:not([hidden])').length === 4)
    assert.equal(await count(), 4, 'Forward redoes the layout change')
    console.log('ok a layout change drops the windows\' Forward')

    // 9. B1233: a layout step whose tabs all closed is not a step. Forward and Back step over it to the next browser
    // entry. Before, the dead step stayed on top, and each press did nothing.
    const slotCount = want => page.waitForFunction(want => document.querySelectorAll('.slot:not([hidden])').length === want, want)
    await sidebar('Session C').click()
    await settle('Zeta')
    const foldedD = page.locator('.sidebar-inner .session-main[aria-expanded="false"]').filter({ hasText: 'Session D' })
    if (await foldedD.count()) await foldedD.click()
    await sidebar('Pi').click()
    await settle('Pi')
    await page.evaluate(() => document.activeElement?.blur())
    await page.keyboard.press('Control+Backslash')
    await slotCount(2)
    await page.keyboard.press('Control+Backslash')
    await settle('Pi|Rho|Sigma')
    await page.locator('.slot[data-slot="2"] .slot-badge').click()
    await page.evaluate(() => document.activeElement?.blur())
    await page.keyboard.press('Alt+KeyX')
    await settle('Pi|Rho')
    await sidebar('Session C').click()
    await settle('Zeta')
    await back.click()
    await settle('Pi|Rho')
    await back.click()
    await settle('Pi|Rho|Sigma')
    // Pi and Rho close. Forward's next layout step, Pi|Rho, has no open tab now.
    for (const name of ['Pi', 'Rho']) panes.splice(panes.findIndex(item => item.pane_name === name), 1)
    await page.reload({ waitUntil: 'domcontentloaded' })
    await settle('Sigma')
    await forward.click()
    await settle('Zeta')
    console.log('ok Forward steps over a layout whose tabs all closed')
    // Session D's Back steps are Pi|Rho and Pi: both closed. Back goes on to the Session C entry before them.
    await back.click()
    await settle('Sigma')
    await back.click()
    await settle('Zeta')
    console.log('ok Back steps over a layout whose tabs all closed')
    assert.deepEqual(errors, [])
  } catch (error) {
    if (process.env.SHOT) await context.pages()[0]?.screenshot({ path: process.env.SHOT }).catch(() => {})
    throw error
  } finally {
    await context.close()
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
