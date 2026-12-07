// Run against ui/dist or DIST=<build>. Both tabs share the same fixture origin and prefs API.
const assert = require('node:assert/strict')
const { mkdir } = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, prefsStore, prefsSettled, shotsDir } = require('./browser_test_helper.cjs')

const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const shots = shotsDir('prefs-tabs')
const api = '/mobile/api/'
const pane = { id: '%45', tmux_session: '$1', label: 'Draft fixture', pane_name: 'Draft fixture',
  agent: 'claude', dir: '/fixture', state: 'Idle', writable: true, thread: 'first-thread', approval: null }
const fixture = {
  sessions: { sessions: [pane], default_thread: pane.thread },
  chat: { thread: pane.thread, agent: pane.agent, session: pane.id, writable: true, approval: null, earlier: 0, limit: 40,
    busy: false, state: 'Idle', messages: [{ id: '1', text: 'Draft fixture chat', role: 'assistant', time: '2026-07-01T12:00:00Z' }] },
  host: { name: 'Fixture', office: false }, 'projects/marks': {}, 'projects/backlog': { text: '' },
  'side-shells': { shells: [] }, 'work/board': { revision: 1, projects: [], items: [], stages: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  catalog: { commands: [], plugins: [], mcp: [], note: '' },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'codex-runs': { pane: pane.id, running: 0, runs: [] },
  'files/places': { pinned: [], sessions: [], disk: null },
  'share/uploads': { uploads: [] },
}
const prefsPost = (request, key) => request.method() === 'POST' &&
  new URL(request.url()).pathname === api + 'prefs' && key in request.postDataJSON().changes

async function openChat(context, origin, width, stored, errors, beforeThemePost, expectedTheme = 'light') {
  const page = await context.newPage()
  try {
    page.setDefaultTimeout(6000)
    await page.setViewportSize({ width, height: width === 320 ? 640 : 800 })
    page.on('pageerror', error => errors.push(error.stack?.split('\n').slice(0, 3).join('\n') || error.message || String(error)))
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (url.pathname.startsWith(api)) {
        const endpoint = url.pathname.slice(api.length)
        if (endpoint === 'stream') return route.fulfill({ status: 204 })
        if (endpoint !== 'prefs') return route.fulfill({ json: fixture[endpoint] ?? {} })
        if (request.method() !== 'POST') return route.fulfill({ json: stored.get() })
        const body = request.postDataJSON()
        if (Object.values(body.changes.drafts ?? {}).some(draft => draft.text.length > 20_000)) {
          return route.fulfill({ status: 400, json: { error: 'Invalid preference: drafts.' } })
        }
        if ('theme' in body.changes && beforeThemePost) await beforeThemePost
        return route.fulfill({ json: stored.post(body) })
      }
      if (url.pathname === '/sealed-probe') return route.fulfill({ contentType: 'text/html', body: '<title>Record probe</title>' })
      if (!url.pathname.startsWith('/chat/') || url.pathname === '/chat/sw.js') return route.fulfill({ status: 404 })
      const asset = url.pathname === '/chat/' ? path.join(dist, 'index.html') : path.resolve(dist, '.' + url.pathname.slice('/chat'.length))
      assert(asset.startsWith(dist + path.sep))
      return route.fulfill({ path: asset })
    })
    await page.addInitScript(paneId => {
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('Fixture disables service workers'))
      if (!localStorage.getItem('tmux-chat.prefs.synced')) {
        localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: paneId, theme: 'light', voiceOff: true, voiceSound: false }))
        localStorage.setItem('tmux-chat.prefs.synced', '1')
      }
    }, pane.id)
    await page.goto(`${origin}/chat/?session=${encodeURIComponent(pane.id)}`, { waitUntil: 'domcontentloaded' })
    await page.locator('.composer textarea:enabled').waitFor()
    await page.locator(`html[data-theme=${expectedTheme}]`).waitFor({ state: 'attached' })
    return page
  } catch (error) {
    await page.close()
    throw error
  }
}

async function testTabs(context, width) {
  const origin = `http://prefs-tabs-${process.pid}-${width}.test`
  const stored = prefsStore({ prefs: { theme: 'light' } })
  const errors = []
  const themePost = Promise.withResolvers()
  const a = await openChat(context, origin, width, stored, errors, themePost.promise)
  let b
  try {
    b = await openChat(context, origin, width, stored, errors, themePost.promise)
    await a.bringToFront()
    const box = a.locator('.composer textarea')
    const text = 'x'.repeat(20_001)
    // The browser applies the server's draft rule itself, so an oversized draft never leaves the page.
    const attempts = []
    for (const page of [a, b]) page.on('request', request => {
      if (prefsPost(request, 'drafts')) attempts.push(request.postDataJSON().changes.drafts)
    })
    await box.fill(text)
    const refused = await prefsSettled(a, { pending: { drafts: 'rejected' } })
    assert(refused.meta.rejected.keys.includes('drafts'))

    await b.bringToFront()
    if (width === 320) await b.getByRole('button', { name: 'Open sessions', exact: true }).click()
    const launcher = b.locator(width === 320 ? 'dialog.drawer[open]' : '.app-rail')
    await launcher.getByRole('button', { name: 'Settings', exact: true }).click()
    const settings = b.getByRole('dialog', { name: 'Settings', exact: true })
    await settings.getByRole('searchbox', { name: 'Search settings' }).fill('theme')
    const choice = settings.getByRole('group', { name: 'Theme', exact: true })
    const light = choice.getByRole('radio', { name: 'Light', exact: true })
    const dark = choice.getByRole('radio', { name: 'Dark', exact: true })
    assert(await light.isChecked())
    const themeReply = Promise.race([a, b].map(page => page.waitForResponse(response => prefsPost(response.request(), 'theme'))))
    const [saved] = await Promise.all([
      themeReply,
      (async () => {
        try {
          await light.press('ArrowRight')
          assert(await dark.isChecked())
          assert(await dark.evaluate(radio => radio === document.activeElement))
          await a.locator('html[data-theme=dark]').waitFor({ state: 'attached' })
          assert.equal(stored.get().prefs.theme, 'light', 'A follows the local write before the server changes')
        } finally {
          themePost.resolve()
        }
      })(),
    ])
    assert.equal(saved.status(), 200)
    assert.equal(saved.request().postDataJSON().changes.theme, 'dark')
    assert(!prefsPost(saved.request(), 'drafts'), 'B only adopts the rejected draft locally')
    await b.screenshot({ path: path.join(shots, `settings-${width}.png`) })

    await a.bringToFront()  // a page in the background may not paint, so its screenshot can wait forever
    await a.reload({ waitUntil: 'domcontentloaded' })
    await a.waitForFunction(expected => document.querySelector('.composer textarea')?.value === expected, text)
    assert.equal((await box.inputValue()).length, 20_001)
    await a.screenshot({ path: path.join(shots, `reloaded-draft-${width}.png`) })
    assert.deepEqual(attempts, [], 'The oversized draft is refused locally')
    assert.deepEqual(errors, [], 'The fixture must have no uncaught browser errors')
    console.log(`ok ${width}px live theme follows B and A keeps 20,001 draft characters after reload`)
  } finally {
    themePost.resolve()
    await Promise.all([a.close(), b?.close()])
  }
}

async function settings(page, query) {
  await page.locator('.app-rail').getByRole('button', { name: 'Settings', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Settings', exact: true })
  await dialog.getByRole('searchbox', { name: 'Search settings' }).fill(query)
  return dialog
}

async function testConcurrentEdits(context) {
  const origin = 'http://localhost:39521'
  const stored = prefsStore({ prefs: { theme: 'light', showPaths: false } })
  const errors = []
  const a = await openChat(context, origin, 1280, stored, errors)
  let b
  try {
    b = await openChat(context, origin, 1280, stored, errors)
    for (const page of [a, b]) await prefsSettled(page, { prefs: { theme: 'light', showPaths: false } })
    const aSettings = await settings(a, 'theme')
    const bSettings = await settings(b, 'folder paths')
    const dark = await aSettings.getByRole('radio', { name: 'Dark', exact: true }).elementHandle()
    const paths = await bSettings.getByRole('switch', { name: /^Folder paths/ }).elementHandle()
    const received = ['theme', 'showPaths'].map(key => Promise.race([a, b].map(page =>
      page.waitForResponse(response => prefsPost(response.request(), key)))))
    await Promise.all([a.evaluate(el => el.click(), dark), b.evaluate(el => el.click(), paths)])
    await Promise.all(received)
    assert.equal(stored.get().prefs.theme, 'dark')
    assert.equal(stored.get().prefs.showPaths, true)
    for (const page of [a, b]) {
      await prefsSettled(page, { prefs: { theme: 'dark', showPaths: true } })
      await page.locator('html[data-theme=dark]').waitFor({ state: 'attached' })
      await page.getByRole('searchbox', { name: 'Search settings' }).fill('folder paths')
      assert(await page.getByRole('switch', { name: /^Folder paths/ }).isChecked())
    }
    assert.deepEqual(errors, [])
    console.log('ok concurrent edits reached the server, IndexedDB and both screens through IndexedDB')
  } finally {
    await Promise.all([a.close(), b?.close()])
  }
}

async function testCloseBeforeFlush(context) {
  const origin = 'http://localhost:39522'
  const stored = prefsStore({ prefs: { theme: 'light' } })
  const errors = []
  const a = await openChat(context, origin, 1280, stored, errors)
  let b
  try {
    const dialog = await settings(a, 'theme')
    const dark = await dialog.getByRole('radio', { name: 'Dark', exact: true }).elementHandle()
    await prefsSettled(a, { prefs: { theme: 'light' } })
    let originalPosts = 0
    a.on('request', r => { if (prefsPost(r, 'theme')) originalPosts++ })
    const source = await a.evaluate(async el => {
      const db = await new Promise((resolve, reject) => {
        const request = indexedDB.open('tether-prefs')
        request.onsuccess = () => resolve(request.result)
        request.onerror = () => reject(request.error)
      })
      // Keep a real overlapping transaction open until the page leaves.
      const blocker = db.transaction('prefs', 'readwrite')
      const store = blocker.objectStore('prefs')
      const hold = () => { store.get('theme').onsuccess = hold }
      hold()
      el.click()
      return Object.keys(localStorage).find(key => key.startsWith('tmux-chat.prefs.queue.') &&
        JSON.parse(localStorage.getItem(key)).entries.theme?.value === 'dark')
    }, dark)
    assert(source, 'the edit has an owner record before any transaction')
    await a.goto(origin + '/sealed-probe')
    const sealed = await a.evaluate(key => JSON.parse(localStorage.getItem(key)), source)
    assert.equal(sealed.closed, true, 'pagehide seals before the replacement page opens')
    assert.equal(sealed.entries.theme.value, 'dark')
    assert.equal(originalPosts, 0)
    let replayed = 0
    const onRequest = r => { if (prefsPost(r, 'theme')) replayed++ }
    context.on('request', onRequest)
    try {
      b = await openChat(context, origin, 1280, stored, errors, undefined, 'dark')
      await prefsSettled(b, { prefs: { theme: 'dark' }, pending: { theme: null }, emptyRecords: true })
      assert.equal(stored.get().prefs.theme, 'dark')
      assert.equal(replayed, 1)
    } finally {
      context.off('request', onRequest)
    }
    assert.deepEqual(errors, [])
    console.log('ok closed tab replayed one unsent edit and deleted the sealed record')
  } finally {
    await Promise.all([a.close(), b?.close()])
  }
}

async function testStaleCache(context) {
  const origin = 'http://localhost:39523'
  const stored = prefsStore({ prefs: { theme: 'light' } })
  const errors = []
  const page = await openChat(context, origin, 1280, stored, errors)
  try {
    const dialog = await settings(page, 'theme')
    const dark = dialog.getByRole('radio', { name: 'Dark', exact: true })
    await prefsSettled(page, { prefs: { theme: 'light' } })
    const old = await page.evaluate(() => localStorage.getItem('tmux-chat.prefs.v1'))
    await dark.click()
    await prefsSettled(page, { prefs: { theme: 'dark' } })
    await page.addInitScript(old => localStorage.setItem('tmux-chat.prefs.v1', old), old)
    await page.reload({ waitUntil: 'domcontentloaded' })
    await page.locator('html[data-theme=dark]').waitFor({ state: 'attached' })
    assert.equal((await prefsSettled(page)).prefs.theme, 'dark')
    assert.deepEqual(errors, [])
    console.log('ok reload renders IndexedDB after an older cache write')
  } finally { await page.close() }
}

async function main() {
  const browser = await getBrowser()
  try {
    const context = browser.contexts()[0]
    if (!context || context.pages().length > 1) throw new Error('The browser needs one context with room for two tabs')
    await mkdir(shots, { recursive: true })
    const only = process.env.PREFS_BROWSER_CASE
    if (!only) for (const width of [320, 1280]) await testTabs(context, width)
    if (!only || only === 'concurrent') await testConcurrentEdits(context)
    if (!only || only === 'close') await testCloseBeforeFlush(context)
    if (!only || only === 'stale-cache') await testStaleCache(context)
    console.log(`Screenshots: ${shots}`)
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
