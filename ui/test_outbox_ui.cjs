// Playwright against the real Tether HTTP handler with fixture state and a free loopback port.
// The proxy drops or holds responses. It never forwards a request to a live Tether.
const assert = require('node:assert/strict')
const { once } = require('node:events')
const http = require('node:http')
const path = require('node:path')
const { test } = require('node:test')
const { getBrowser } = require('./browser_test_helper.cjs')
const { startServer } = require('./tools/verify.cjs')

const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/
const apiPrefix = '/mobile/api/'
const reminderNotice = 'Saved on this device. Tether sends it when the server answers. It cannot remind you until then.'
const selectionText = 'The mock conversation stays with this test.'

async function proxy(t, info) {
  const fault = new Map(), attempts = []
  let offline = false
  const server = http.createServer((request, response) => {
    const url = new URL(request.url, info.url)
    const route = url.pathname.slice(apiPrefix.length)
    const post = request.method === 'POST' && url.pathname.startsWith(apiPrefix)
    const mode = post && (offline ? 'offline' : fault.get(route))
    const op = request.headers['x-tether-op']
    if (post && op) attempts.push({ route, op, mode })
    if (offline || mode === 'reject') { response.destroy(); return }
    if (typeof mode === 'number') {
      response.writeHead(mode, { 'Content-Type': 'application/json' }).end(JSON.stringify({ error: 'Fixture response ' + mode }))
      return
    }
    if (mode === 'hang') { request.resume(); return }
    if (/^\/mobile\/api\/(?:[a-z-]+\/)?stream$/.test(url.pathname)) { response.writeHead(204).end(); return }
    const upstream = http.request(url, { method: request.method, headers: request.headers }, reply => {
      if (mode === 'lose') {
        reply.resume()
        reply.once('end', () => { assert.equal(reply.statusCode, 200); response.destroy() })
      } else {
        response.writeHead(reply.statusCode, reply.headers)
        reply.pipe(response)
      }
    })
    upstream.on('error', () => response.destroy())
    response.once('close', () => { if (!response.writableFinished) upstream.destroy() })
    request.pipe(upstream)
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  t.after(() => new Promise(resolve => { server.close(resolve); server.closeAllConnections() }))
  return { origin: 'http://127.0.0.1:' + server.address().port, fault, attempts, offline: value => { offline = value } }
}

async function open(t, browser, origin, info, options = {}) {
  const context = await browser.newContext({
    viewport: { width: 1280, height: 800 }, serviceWorkers: options.worker ? 'allow' : 'block', reducedMotion: 'reduce',
  })
  t.after(() => context.close())
  await context.addCookies([{ ...info.cookie, url: origin }])
  await context.addInitScript(({ pane, fallback }) => {
    if (fallback) Object.defineProperty(navigator, 'locks', { value: undefined })
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    if (!localStorage.getItem('tmux-chat.prefs.v1')) localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: pane, theme: 'light', voiceOff: true }))
  }, { pane: info.pane, fallback: !!options.fallback })
  const page = await context.newPage()
  page.setDefaultTimeout(15000)
  const query = new URLSearchParams({ session: info.pane })
  if (!options.chat) query.set('go', 'reminders')
  await page.goto(origin + '/chat/?' + query)
  await page.locator('.app-shell').waitFor()
  if (!options.chat) await page.waitForFunction(() => !!localStorage.getItem('tether.reminders.list.v1'))
  return { context, page, sheet: page.getByRole('dialog', { name: 'Reminders', exact: true }) }
}

async function add(sheet, text) {
  await sheet.getByRole('textbox', { name: 'Remind me to' }).fill(text)
  await sheet.getByRole('textbox', { name: /^When/ }).fill('in 2 h')
  await sheet.getByRole('button', { name: 'Add reminder' }).click()
}

const wake = page => page.evaluate(() => window.dispatchEvent(new Event('online')))
const queued = (sheet, text) => sheet.getByRole('listitem').filter({ hasText: text }).filter({ hasText: 'Not sent yet' })

test('Offline outbox through Tether', { timeout: 180_000 }, async t => {
  const server = startServer(dist, { outbox: true })
  t.after(() => server.stop())
  const info = await server.ready
  const browser = await getBrowser({ local: true })
  t.after(() => browser.close())

  const api = async (route, { body, ...overrides } = {}) => {
    const url = new URL(apiPrefix + route, info.url)
    const headers = { Cookie: info.cookie.name + '=' + info.cookie.value, Origin: url.origin, 'X-Codex-Mobile': '1', ...overrides }
    return fetch(url, {
      headers, ...(body && { method: 'POST', body: JSON.stringify(body) }), signal: AbortSignal.timeout(5000),
    })
  }
  const reminders = async text => {
    const response = await api('reminders')
    assert.equal(response.status, 200)
    return (await response.json()).reminders.filter(item => item.text === text)
  }

  const route = 'reminders/add'
  for (const [mode, text] of [['reject', 'Fetch rejected'], ['hang', 'Fetch timed out'], ['lose', 'Server wrote before response was lost']]) {
    await t.test(text, async t => {
      const { origin, fault, attempts } = await proxy(t, info)
      const { page, sheet } = await open(t, browser, origin, info)
      fault.set(route, mode)
      await add(sheet, text)
      await sheet.getByRole('status').filter({ hasText: reminderNotice }).waitFor()
      await queued(sheet, text).waitFor()
      assert.equal(await sheet.getByRole('textbox', { name: 'Remind me to' }).inputValue(), '')
      assert.equal(await queued(sheet, text).getByRole('button').count(), 0)
      assert.equal((await reminders(text)).length, mode === 'lose' ? 1 : 0)
      fault.delete(route)
      await wake(page)
      await sheet.getByRole('button', { name: 'Done: ' + text }).waitFor()
      assert.equal((await reminders(text)).length, 1)
      assert.equal(attempts.filter(attempt => !attempt.mode).length, 1)
      assert.match(attempts[0].op, uuid)
      assert.equal(new Set(attempts.map(attempt => attempt.op)).size, 1)
    })
  }

  await t.test('A stale reminder change fails, retries, and can be discarded', async t => {
    const { origin, fault, attempts } = await proxy(t, info)
    const text = 'Do not act on a changed occurrence'
    const response = await api(route, { body: { text, due: Date.now() / 1000 + 3600 } })
    const { reminder } = await response.json()
    const { page, sheet } = await open(t, browser, origin, info)
    fault.set('reminders/done', 'reject')
    await sheet.getByRole('button', { name: 'Done: ' + text }).click()
    await sheet.getByText('Change not sent yet', { exact: true }).waitFor()
    const snoozed = await api('reminders/snooze', { body: { id: reminder.id, occ: reminder.occ, for: 600 } })
    assert.equal(snoozed.status, 200)
    fault.clear()
    await wake(page)
    const retry = sheet.getByRole('button', { name: 'Try again: ' + text })
    const discard = sheet.getByRole('button', { name: 'Discard: ' + text })
    await retry.waitFor()
    await sheet.getByText(/^Not sent: This reminder changed/).waitFor()
    const tried = page.waitForResponse(response => response.url().endsWith('/reminders/done') && response.status() === 409)
    await retry.focus()
    await retry.press('Enter')
    await tried
    await retry.waitFor()
    page.once('dialog', dialog => dialog.dismiss())
    await discard.click()
    assert.ok(await discard.isVisible())
    page.once('dialog', dialog => dialog.accept())
    await discard.click()
    await discard.waitFor({ state: 'detached' })
    await sheet.getByRole('button', { name: 'Done: ' + text }).waitFor()
    assert.equal(attempts.filter(attempt => !attempt.mode).length, 2)
    assert.equal(new Set(attempts.map(attempt => attempt.op)).size, 1)
  })

  await t.test('Backlog add saves with the server down and replays once', async t => {
    const { origin, attempts, offline } = await proxy(t, info)
    const { page } = await open(t, browser, origin, info, { chat: true })
    const text = 'Save the backlog item locally'
    await page.getByText(selectionText, { exact: true }).evaluate(node => {
      const range = document.createRange()
      range.selectNodeContents(node)
      window.getSelection().removeAllRanges()
      window.getSelection().addRange(range)
    })
    await page.getByRole('button', { name: 'Add to backlog' }).click()
    const addSheet = page.getByRole('dialog', { name: 'Add to backlog' })
    await addSheet.getByRole('textbox', { name: 'Item' }).fill(text)
    await addSheet.getByRole('textbox', { name: /Details/ }).fill('Keep this detail')
    offline(true)
    await addSheet.getByRole('button', { name: 'Add', exact: true }).click()
    await addSheet.waitFor({ state: 'detached' })
    await page.getByRole('status').filter({ hasText: 'Saved on this device. Tether adds it to the backlog when the server answers.' }).waitFor()
    await page.getByRole('button', { name: /^Backlog.*1 waiting/ }).first().click()
    const backlog = page.getByRole('dialog', { name: 'Backlog', exact: true })
    await queued(backlog, text).waitFor()
    offline(false)
    await wake(page)
    await queued(backlog, text).waitFor({ state: 'detached' })
    await backlog.getByText(text, { exact: true }).waitFor()
    const saved = await (await api('projects/backlog')).json()
    assert.equal(saved.text.split('\n').filter(line => line.includes(text)).length, 1)
    assert.match(saved.text, /  - Keep this detail/)
    assert.equal(attempts.filter(attempt => !attempt.mode).length, 1)
    assert.equal(new Set(attempts.map(attempt => attempt.op)).size, 1)
  })

  await t.test('A cold page loads the shell and last good list after one online visit', async t => {
    const { origin, offline } = await proxy(t, info)
    const text = 'Read the last good list after relaunch'
    const seeded = await api(route, { body: { text, due: Date.now() / 1000 + 3600 } })
    assert.equal(seeded.status, 200)
    const { context, page } = await open(t, browser, origin, info, { worker: true })
    await page.waitForFunction(async () => {
      if (!navigator.serviceWorker.controller) return false
      const key = (await caches.keys()).find(name => name.startsWith('tether-shell-'))
      return key && !!await (await caches.open(key)).match('/chat/')
    })
    await page.close()
    offline(true)
    const cold = await context.newPage()
    cold.setDefaultTimeout(15000)
    await cold.goto(origin + '/chat/?go=reminders')
    const sheet = cold.getByRole('dialog', { name: 'Reminders', exact: true })
    await sheet.getByRole('status').filter({ hasText: 'Not up to date: Tether cannot reach the server.' }).waitFor()
    await sheet.getByText(text, { exact: true }).waitFor()
    assert.equal(await sheet.getByText(/^No reminders yet/).count(), 0)
    assert.equal(await sheet.evaluate(el => getComputedStyle(el).position), 'fixed')
  })

  await t.test('Two pages without Web Locks use one replayer', async t => {
    const { origin, fault, attempts } = await proxy(t, info)
    const { context, page, sheet } = await open(t, browser, origin, info, { fallback: true })
    const other = await context.newPage()
    await other.goto(origin + '/chat/?go=reminders')
    const otherSheet = other.getByRole('dialog', { name: 'Reminders', exact: true })
    const text = 'Cross-tab fallback lock'
    fault.set(route, 'reject')
    await add(sheet, text)
    await queued(sheet, text).waitFor()
    await queued(otherSheet, text).waitFor()
    fault.clear()
    await Promise.all([wake(page), wake(other)])
    await Promise.all([sheet, otherSheet].map(view => view.getByRole('button', { name: 'Done: ' + text }).waitFor()))
    assert.equal(attempts.filter(attempt => !attempt.mode).length, 1)
    assert.equal((await reminders(text)).length, 1)
  })

  await t.test('Replay keeps sign-in failures pending and backs off five times on 5xx', async t => {
    const { origin, fault, attempts } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    const text = 'Keep each attempt in the outbox'
    const start = Date.now()
    await page.clock.setFixedTime(new Date(start))
    fault.set(route, 'reject')
    await add(sheet, text)
    await queued(sheet, text).waitFor()
    const saved = (predicate, value) => page.waitForFunction(async ({ op, predicate, value }) => {
      const entry = await new Promise((resolve, reject) => {
        const open = indexedDB.open('tether-outbox', 1)
        open.onerror = () => reject(open.error)
        open.onsuccess = () => {
          const db = open.result
          const read = db.transaction('entries').objectStore('entries').get(op)
          read.onerror = () => reject(read.error)
          read.onsuccess = () => { db.close(); resolve(read.result) }
        }
      })
      return entry?.[predicate] === value
    }, { op: attempts[0].op, predicate, value })
    for (const status of [401, 403]) {
      fault.set(route, status)
      const refused = page.waitForResponse(response => response.url().endsWith('/' + route) && response.status() === status)
      await wake(page)
      await refused
      await sheet.getByText(/Sign in to send/).waitFor()
    }
    await saved('attempts', 0)
    fault.set(route, 503)
    let now = start
    for (let count = 1; count <= 5; count++) {
      await wake(page)
      await saved('attempts', count)
      if (count < 5) {
        now += 30_000 * 2 ** (count - 1)
        await saved('retryAt', now)
        await page.clock.setFixedTime(new Date(now))
      }
    }
    await sheet.getByRole('button', { name: 'Try again: ' + text }).waitFor()
    assert.equal((await reminders(text)).length, 0)
    assert.equal(attempts.filter(attempt => attempt.mode === 503).length, 5)
    assert.equal(new Set(attempts.map(attempt => attempt.op)).size, 1)
  })

  await t.test('Operation IDs never bypass the cookie, Origin or write header', async () => {
    const { randomUUID } = require('node:crypto')
    const body = { text: 'Check replay auth', due: Date.now() / 1000 + 3600 }
    const headers = { body, 'X-Tether-Op': randomUUID() }
    assert.equal((await api(route, headers)).status, 200)
    assert.equal((await api(route, { ...headers, Cookie: '' })).status, 401)
    assert.equal((await api(route, { ...headers, Origin: 'https://example.test' })).status, 403)
    assert.equal((await api(route, { ...headers, 'X-Codex-Mobile': '' })).status, 403)
    assert.equal((await reminders(body.text)).length, 1)
  })
})
