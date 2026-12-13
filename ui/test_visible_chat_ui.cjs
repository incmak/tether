// B716. Drive the built UI with synthetic sessions, prefs and notifications.
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, prefsStore, prefsSettled, shotsDir } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = process.env.SHOTS && shotsDir('visible-chat')
const ORIGIN = 'http://visible-chat.localhost'
const MIME = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml' }
const pane = (id, project, title) => ({
  id: `%${id}`, tmux_session: project === 'Origin' ? '$1' : '$2', label: `${project}:0.${id}`,
  pane_name: title, agent: 'claude', dir: '/work', thread: `thread-${id}`, state: 'Idle', writable: true,
})
const nav = (page, name) => page.getByRole('navigation', { name: 'Tether', exact: true })
  .getByRole('button', { name, exact: true })
const chat = (page, id) => page.locator(`.chat-panel[data-pane="%${id}"]`)
const chatPage = (page, id) => chat(page, id).locator('.chat-page')
const place = (page, screen, id) => page.waitForFunction(({ screen, id }) =>
  history.state?.layer === 0 && history.state.place?.screen === screen && history.state.place?.pane === `%${id}`,
{ screen, id })
const current = (page, name) => page.waitForFunction(label =>
  [...document.querySelectorAll('nav[aria-label="Tether"] [aria-current="page"]')]
    .some(button => (button.getAttribute('aria-label') || button.textContent.trim()) === label), name)
const coverNav = cover => cover === 'Share' ? 'More' : cover

async function openCover(page, cover) {
  await nav(page, coverNav(cover)).click()
  if (cover === 'Share') {
    const desktopShare = page.getByRole('dialog', { name: 'More', exact: true })
      .getByRole('button', { name: 'Share', exact: true })
    await desktopShare.or(page.getByRole('menuitem', { name: 'Share', exact: true })).click()
  }
  await current(page, coverNav(cover))
  await page.getByRole('region', { name: cover, exact: true }).waitFor()
}

async function search(page, query, result) {
  await page.keyboard.press('Control+k')
  const dialog = page.getByRole('dialog', { name: 'Search', exact: true })
  await dialog.getByRole('combobox').fill(query)
  const option = dialog.getByRole('option').filter({ has: page.locator('.command-label').filter({ hasText: result }) })
  await option.click()
  await dialog.waitFor({ state: 'hidden' })
}

const seen = async (page, id) => (await prefsSettled(page)).prefs.seen?.[`%${id}`] ?? 0
const waitSeen = (page, id, finish) => prefsSettled(page, { seenAtLeast: { [`%${id}`]: finish } })
const visibility = (page, state) => page.evaluate(state => {
  window.fixtureVisibility = state
  document.dispatchEvent(new Event('visibilitychange'))
}, state)
const addNotice = (page, id) => page.evaluate(tag => window.fixtureNotices.add(tag), `session-%${id}`)
const hasNotice = (page, id) => page.evaluate(tag => window.fixtureNotices.has(tag), `session-%${id}`)
const waitDismissed = (page, id) => page.waitForFunction(tag => !window.fixtureNotices.has(tag), `session-%${id}`)

async function openFixture(page, width, { linkedPane, shellPane, sideChat } = {}) {
  const panes = [pane(1, 'Origin', 'Origin report'), pane(2, 'Release project', 'Review candidate'),
    pane(3, 'Release project', 'Second review')]
  if (shellPane) panes.find(pane => pane.id === `%${shellPane}`).agent = 'shell'
  const prefs = prefsStore({ prefs: { selected: '%1', lastPane: { $2: '%3' }, voiceOff: true, attention: false } })
  await page.setViewportSize({ width, height: width === 320 ? 640 : 800 })
  await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: 'light' })
  await page.addInitScript(initial => {
    // Seed the page only: the same-origin terminal frame would store these prefs again, and the page adopts that write.
    if (window === window.top) {
      indexedDB.deleteDatabase('tether-prefs')
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify(initial))
      localStorage.removeItem('tmux-chat.prefs.pending')
      for (const key of Object.keys(localStorage)) if (key.startsWith('tmux-chat.prefs.queue.')) localStorage.removeItem(key)
    }
    window.fixtureVisibility = 'visible'
    Object.defineProperties(document, {
      visibilityState: { get: () => window.fixtureVisibility },
      hidden: { get: () => window.fixtureVisibility === 'hidden' },
    })
    window.fixtureNotices = new Set()
    navigator.serviceWorker.register = () => Promise.reject(new Error('Fixture only'))
    navigator.serviceWorker.getRegistration = async () => ({
      getNotifications: async ({ tag }) => window.fixtureNotices.has(tag)
        ? [{ close: () => window.fixtureNotices.delete(tag) }] : [],
    })
  }, prefs.get().prefs)
  await page.routeWebSocket('**/*', socket => socket.close())
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url())
    if (url.origin !== ORIGIN) return route.abort('blockedbyclient')
    const response = json => route.fulfill({ json })
    if (url.pathname.startsWith('/terminal/')) return route.fulfill({ body: '<body>Fixture terminal</body>', contentType: 'text/html' })
    if (url.pathname.startsWith('/chat/') && !url.pathname.endsWith('/sw.js')) {
      const file = path.resolve(DIST, url.pathname.slice(6) || 'index.html')
      if (!file.startsWith(DIST + path.sep)) return route.abort()
      try { return await route.fulfill({ body: await fs.readFile(file), contentType: MIME[path.extname(file)] }) }
      catch (error) { if (error.code === 'ENOENT') return route.fulfill({ status: 404 }); throw error }
    }
    if (!url.pathname.startsWith('/mobile/api/')) return route.fulfill({ status: 404 })
    const endpoint = url.pathname.slice('/mobile/api/'.length)
    if (sideChat && endpoint === 'fork' && request.method() === 'POST' && request.postDataJSON()?.session === '%1') {
      return response({ pane: '%3', name: 'Second review' })
    }
    if (request.method() !== 'GET') return endpoint === 'prefs'
      ? response(prefs.post(request.postDataJSON())) : route.fulfill({ status: 405 })
    if (endpoint === 'prefs') return response(prefs.get())
    if (endpoint === 'sessions') return response({ sessions: panes, default_thread: panes[0].thread })
    if (endpoint === 'codex-runs') return response({ pane: url.searchParams.get('session'), running: 0, runs: [] })
    if (endpoint === 'chat') {
      const target = panes.find(pane => pane.id === url.searchParams.get('session')) ?? panes[0]
      return response({ ...target, session: target.id, earlier: 0, limit: 100, messages: [{
        id: target.thread, role: 'assistant', text: `Fixture reply for ${target.pane_name}.`, time: '2026-01-01T09:00:00Z',
      }] })
    }
    if (endpoint.endsWith('stream')) return route.fulfill({ status: 204 })
    return response({
      'files/list': { path: '~', entries: [], truncated: false }, 'files/places': { home: '~', sessions: [], pinned: [] },
      'repo/tree': { folder: '/work', path: '', entries: [], truncated: false },
      'share/list': { files: [], next: null, usage: { used: 0, count: 0, quota: 1e9 } },
      'share/uploads': { uploads: [] }, history: { chats: [], next: null, counts: {}, dirs: [] },
      'work/board': { revision: 1, projects: [], items: [], stages: [] }, 'side-shells': { shells: [] },
      'projects/backlog': { text: '', version: 'v1' },
      footer: { observed: true, notices: [] }, subagents: { agents: [], tasks: [] },
    }[endpoint] ?? {})
  })
  // Poll timers can advance without changing the wall time used for seen stamps.
  let time = Date.parse('2026-01-01T10:00:00Z')
  await page.clock.setFixedTime(time)
  const url = new URL('/chat/', ORIGIN)
  if (linkedPane) url.searchParams.set('session', linkedPane)
  await page.goto(url.href)
  if (shellPane === 1) await chat(page, 1).waitFor()
  else await chatPage(page, 1).getByText('Fixture reply for Origin report.').waitFor()
  async function report(id, changes) {
    const target = panes.find(pane => pane.id === `%${id}`)
    Object.assign(target, changes)
    const polled = page.waitForResponse(async response => response.url().endsWith('/api/sessions') &&
      (await response.json()).sessions.some(pane => pane.id === target.id &&
        Object.entries(changes).every(([key, value]) => pane[key] === value)))
    await page.clock.fastForward(4200)
    await polled
    // Wait for the session response and the React commit before inspecting prefs.
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
  }
  async function finish(id) {
    time += 1000
    await page.clock.setFixedTime(time)
    const finished = time / 1000
    await report(id, { finished })
    return finished
  }
  return { finish, report }
}

async function checkShellStartsAgent(page, id, agent, finish, report) {
  const panel = chat(page, id)
  const shell = panel.and(page.locator('.shell-page'))
  await shell.waitFor()
  const mounted = await shell.elementHandle()
  await report(id, { agent })
  await shell.waitFor({ state: 'detached' })
  await chatPage(page, id).waitFor()
  assert(await panel.evaluate((current, before) => current === before, mounted), 'The shell panel was remounted')

  await addNotice(page, id)
  const finished = await finish(id)
  await waitSeen(page, id, finished).catch(error => {
    throw new Error(`The visible ${agent} reply stayed unread. ${error.message}`, { cause: error })
  })
  await waitDismissed(page, id)
}

async function backFromHeaderTerminal(page) {
  await chat(page, 1).getByRole('button', { name: 'Open terminal', exact: true }).click()
  await current(page, 'Terminals')
  await place(page, 'terminals', 1)
  await page.evaluate(() => history.back())
  await place(page, 'chats', 1)
  await chatPage(page, 1).waitFor()
}

async function openLateSideChat(page, finish) {
  const side = page.locator('.panel-column').locator('.chat-panel[data-pane="%3"]')
  await side.waitFor({ state: 'detached' })
  await page.keyboard.press('Control+Semicolon')
  await side.locator('.chat-page').getByText('Fixture reply for Second review.').waitFor()
  await addNotice(page, 3)
  const finished = await finish(3)
  await waitSeen(page, 3, finished).catch(error => {
    throw new Error(`The visible side chat reply stayed unread. ${error.message}`, { cause: error })
  })
  await waitDismissed(page, 3)
  return side
}

async function screenshot(page, name) {
  if (SHOTS) await page.screenshot({ path: path.join(SHOTS, name + '.png'), animations: 'disabled' })
}

async function main() {
  const browser = await getBrowser()
  let failed = 0
  try {
    if (SHOTS) await fs.mkdir(SHOTS, { recursive: true })
    const context = browser.contexts()[0]
    assert(context && context.pages().length < 3, 'Browser has no free fixture tab')
    const run = async (name, width, check, options) => {
      const label = `${name}-${width}`
      if (process.env.CASE && !label.includes(process.env.CASE)) return
      const page = await context.newPage()
      page.setDefaultTimeout(4500)
      page.setDefaultNavigationTimeout(9000)
      const errors = []
      page.on('pageerror', error => errors.push(error.stack?.split('\n').slice(0, 3).join(' ') ?? error.message))
      try {
        if (options?.touchPoints !== undefined) await page.addInitScript(points => {
          Object.defineProperty(navigator, 'maxTouchPoints', { value: points })
        }, options.touchPoints)
        const { finish, report } = await openFixture(page, width, options)
        await check(page, finish, report)
        assert.deepEqual(errors, [])
        await screenshot(page, label)
        console.log('PASS', label)
      } catch (error) {
        failed++
        await screenshot(page, label).catch(() => {})
        console.error('FAIL', label, error.message.split('\n')[0])
        if (errors.length) console.error('Page errors:', errors.join(' | '))
      } finally {
        await page.close()
      }
    }
    for (const width of [320, 1280]) {
      for (const cover of ['Files', 'Share']) {
        await run(`search-from-${cover.toLowerCase()}`, width, async page => {
          await openCover(page, cover)
          await place(page, cover.toLowerCase(), 1)
          await search(page, 'Review candidate', /^Release project · Review candidate/)
          await chatPage(page, 2).getByText('Fixture reply for Review candidate.').waitFor()
          await current(page, 'Chats')
          assert.equal(await page.evaluate(() => document.activeElement?.closest('.chat-panel')?.dataset.pane), '%2')
          await place(page, 'chats', 2)
          await page.evaluate(() => history.back())
          await place(page, cover.toLowerCase(), 1)
          await current(page, coverNav(cover))
          await page.evaluate(() => history.forward())
          await place(page, 'chats', 2)
          await chatPage(page, 2).waitFor()
        })
        await run(`seen-behind-${cover.toLowerCase()}`, width, async (page, finish) => {
          await openCover(page, cover)
          await addNotice(page, 1)
          const finished = await finish(1)
          await visibility(page, 'hidden')
          await visibility(page, 'visible')
          assert(await seen(page, 1) < finished, 'A covered reply was marked seen')
          assert(await hasNotice(page, 1), 'A covered reply notification was dismissed')
          await nav(page, 'Chats').click()
          await waitSeen(page, 1, finished)
          await waitDismissed(page, 1)
        })
      }
    }
    for (const touchPoints of [0, 5]) {
      await run(`swipe-preview-${touchPoints}`, 1280, async page => {
        await search(page, 'Release project', /^Release project$/)
        await chatPage(page, 3).getByText('Fixture reply for Second review.').waitFor()
        const preview = chat(page, 3).locator('.chat-peek')
        if (touchPoints) await preview.getByText('Fixture reply for Review candidate.').waitFor({ state: 'attached' })
        assert.equal(await preview.count(), touchPoints ? 1 : 0)
      }, { touchPoints })
    }
    await run('compact-multi-tab', 320, async page => {
      await openCover(page, 'Share')
      await search(page, 'Release project', /^Release project$/)
      await chatPage(page, 3).getByText('Fixture reply for Second review.').waitFor()
      await current(page, 'Chats')
    })
    for (const width of [320, 1280]) {
      await run('stale-session-link', width, backFromHeaderTerminal, { linkedPane: '%999' })
      await run('stale-session-notification', width, async page => {
        await place(page, 'chats', 1)
        await Promise.all([
          page.waitForResponse(response => response.url().endsWith('/api/sessions') && response.ok()),
          page.evaluate(() => navigator.serviceWorker.dispatchEvent(
            new MessageEvent('message', { data: { session: '%999' } }),
          )),
        ])
        await backFromHeaderTerminal(page)
      })
      await run('terminal-back-to-chat', width, async page => {
        await nav(page, 'Terminals').click()
        const back = chat(page, 1).getByRole('button', { name: 'Back to chat', exact: true })
        await back.click()
        await chatPage(page, 1).waitFor()
        await current(page, 'Chats')
        await place(page, 'chats', 1)
        await page.evaluate(() => history.back())
        await back.waitFor()
        await current(page, 'Terminals')
        await page.evaluate(() => history.forward())
        await chatPage(page, 1).waitFor()
        await current(page, 'Chats')
      })
      await run('shell-starts-claude', width, async (page, finish, report) => {
        await checkShellStartsAgent(page, 1, 'claude', finish, report)
      }, { shellPane: 1 })
    }
    await run('shell-starts-codex-in-unfocused-slot', 1280, async (page, finish, report) => {
      await search(page, 'Release project', /^Release project$/)
      const focused = page.locator('.slots > .slot.focused > .chat-panel[data-pane="%2"]')
      await focused.waitFor()
      await chat(page, 1).waitFor({ state: 'hidden' })
      await addNotice(page, 1)
      const hidden = await finish(1)

      await checkShellStartsAgent(page, 3, 'codex', finish, report)
      assert(await focused.isVisible(), 'Starting Codex moved focus away from the other slot')
      assert(await seen(page, 1) < hidden, 'A hidden reply was marked seen')
      assert(await hasNotice(page, 1), 'A hidden reply notification was dismissed')
    }, { shellPane: 3 })
    await run('split-chat-and-terminal', 1280, async (page, finish) => {
      await search(page, 'Release project', /^Release project$/)
      await chatPage(page, 2).waitFor()
      await chatPage(page, 3).waitFor()
      await nav(page, 'Terminals').click()
      const back = chat(page, 2).getByRole('button', { name: 'Back to chat', exact: true })
      await back.waitFor()
      await addNotice(page, 2)
      await addNotice(page, 3)
      const hidden = await finish(2)
      const visible = await finish(3)
      await waitSeen(page, 3, visible)
      await waitDismissed(page, 3)
      assert(await seen(page, 2) < hidden, 'A reply behind its terminal was marked seen')
      assert(await hasNotice(page, 2), 'A terminal dismissed a chat notification')
      await back.click()
      await current(page, 'Chats')
      await waitSeen(page, 2, hidden)
      await waitDismissed(page, 2)
    })
    await run('late-side-chat', 1440, openLateSideChat, { sideChat: true })
    await run('late-side-chat-in-existing-column', 1280, async (page, finish) => {
      await nav(page, 'Panels').click()
      const panels = page.getByRole('dialog', { name: 'Panels', exact: true })
      await panels.getByRole('button', { name: 'Files', exact: true }).click()
      await page.keyboard.press('Escape')
      await panels.waitFor({ state: 'hidden' })
      const stack = page.locator('.panel-stack').filter({ has: page.getByRole('heading', { name: 'Files', exact: true }) })
      await stack.getByText('This folder is empty').waitFor()
      const side = await openLateSideChat(page, finish)
      await stack.locator('.chat-panel[data-pane="%3"]').waitFor()
      await screenshot(page, 'late-side-chat-in-existing-column-open-1280')

      await page.keyboard.press('Control+Semicolon')
      await side.waitFor({ state: 'detached' })
      await addNotice(page, 3)
      const finished = await finish(3)
      assert(await seen(page, 3) < finished, 'A closed side chat reply was marked seen')
      assert(await hasNotice(page, 3), 'Closing the side chat dismissed a later notification')
    }, { sideChat: true })
    await run('background-document', 1280, async (page, finish) => {
      await nav(page, 'Home').click()
      const finished = await finish(1)
      await page.locator('.home .home-open').filter({ hasText: 'Origin report' }).waitFor()
      await addNotice(page, 1)
      await visibility(page, 'hidden')
      await page.evaluate(() => history.back())
      await chatPage(page, 1).waitFor()
      assert(await seen(page, 1) < finished, 'A background reply was marked seen')
      assert(await hasNotice(page, 1), 'A background reply notification was dismissed')
      await visibility(page, 'visible')
      await waitSeen(page, 1, finished)
      await waitDismissed(page, 1)
    })
  } finally {
    await browser.close().catch(() => {})
  }
  if (failed) process.exitCode = 1
}

main().catch(error => { console.error(error.message); process.exitCode = 1 })
