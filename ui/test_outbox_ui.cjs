// Playwright against the real Tether HTTP handler with fixture state and a free loopback port.
// The proxy drops or holds responses. It never forwards a request to a live Tether.
const assert = require('node:assert/strict')
const { randomUUID } = require('node:crypto')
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
    const attempt = { route, op, mode }
    if (post && op) attempts.push(attempt)
    if (offline || mode === 'reject') { response.destroy(); return }
    if (typeof mode === 'number') {
      response.writeHead(mode, { 'Content-Type': 'application/json' }).end(JSON.stringify({ error: 'Fixture response ' + mode }))
      return
    }
    if (mode === 'html') {
      response.writeHead(200, { 'Content-Type': 'text/html' }).end('<html>Sign in</html>')
      return
    }
    if (mode?.cutStatus) {
      attempt.cut = () => response.destroy()
      response.writeHead(mode.cutStatus, { 'Content-Type': 'application/json', 'Content-Length': 30 })
      response.write('{"error":')
      return
    }
    if (mode && typeof mode === 'object' && 'reply' in mode) {
      response.writeHead(mode.status ?? 200, { 'Content-Type': 'application/json' }).end(JSON.stringify(mode.reply))
      return
    }
    if (mode === 'hang') { request.resume(); return }
    if (/^\/mobile\/api\/(?:[a-z-]+\/)?stream$/.test(url.pathname)) { response.writeHead(204).end(); return }
    const upstream = http.request(url, { method: request.method, headers: request.headers }, reply => {
      if (mode === 'lose') {
        reply.resume()
        reply.once('end', () => { assert.equal(reply.statusCode, 200); response.destroy() })
      } else if (mode === 'cut') {
        const chunks = []
        reply.on('data', chunk => chunks.push(chunk))
        reply.once('end', () => {
          assert.equal(reply.statusCode, 200)
          const body = Buffer.concat(chunks)
          attempt.cut = () => response.destroy()
          response.writeHead(200, { 'Content-Type': 'application/json', 'Content-Length': body.length })
          response.write(body.subarray(0, Math.floor(body.length / 2)))
        })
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

// Playwright 1.56 stops polling on a Promise, even if it resolves to false.
// Observe writes on commit so waitForFunction can test real state synchronously.
async function observeEntryCommits(page) {
  await page.evaluate(() => {
    window.outboxCommits = []
    const put = IDBObjectStore.prototype.put
    IDBObjectStore.prototype.put = function (value, ...args) {
      if (this.transaction.db.name === 'tether-outbox' && this.name === 'entries') {
        this.transaction.addEventListener('complete', () => window.outboxCommits.push(value), { once: true })
      }
      return put.call(this, value, ...args)
    }
  })
}

const savedEntry = (page, op, fields) => page.waitForFunction(({ op, fields }) => {
  const last = window.outboxCommits.findLast(entry => entry.op === op)
  return last && Object.entries(fields).every(([key, value]) => last[key] === value)
}, { op, fields })

async function seedEntries(page, entries) {
  // A replay pass can still hold a row that the fixture replaces.
  await page.evaluate(entries => navigator.locks.request('tether-outbox', () => new Promise((resolve, reject) => {
    const opening = indexedDB.open('tether-outbox', 1)
    opening.onerror = () => reject(opening.error)
    opening.onsuccess = () => {
      const db = opening.result
      const tx = db.transaction('entries', 'readwrite')
      tx.onabort = () => { db.close(); reject(tx.error) }
      tx.oncomplete = () => { db.close(); resolve() }
      for (const entry of entries) tx.objectStore('entries').put(entry)
    }
  })), entries)
}

const storedEntry = (page, op) => page.evaluate(op => new Promise((resolve, reject) => {
  const opening = indexedDB.open('tether-outbox', 1)
  opening.onerror = () => reject(opening.error)
  opening.onsuccess = () => {
    const db = opening.result
    const tx = db.transaction('entries')
    const request = tx.objectStore('entries').get(op)
    tx.onabort = () => { db.close(); reject(tx.error) }
    tx.oncomplete = () => { db.close(); resolve(request.result) }
  }
}), op)

function pending(path, body, label) {
  return { op: randomUUID(), path, body, label, created: Date.now() / 1000, attempts: 0, state: 'pending' }
}

async function replayEntry(page, entry) {
  await seedEntries(page, [entry])
  const reply = page.waitForResponse(response => response.request().headers()['x-tether-op'] === entry.op)
  await wake(page)
  const response = await reply
  await replayIdle(page)
  return response
}

const wake = page => page.evaluate(() => window.dispatchEvent(new Event('online')))
const replayIdle = page => page.evaluate(() => navigator.locks.request('tether-outbox', () => {}))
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
  for (const [mode, text] of [
    ['reject', 'Fetch rejected'], ['hang', 'Fetch timed out'],
    ['lose', 'Server wrote before response was lost'], [500, 'Complete 500 queues the reminder'],
  ]) {
    await t.test(text, async t => {
      const { origin, fault, attempts } = await proxy(t, info)
      const { page, sheet } = await open(t, browser, origin, info)
      fault.set(route, mode)
      const first = page.waitForRequest(request => request.method() === 'POST' && request.url().endsWith('/' + route))
      await add(sheet, text)
      await sheet.getByRole('status').filter({ hasText: reminderNotice }).waitFor()
      await queued(sheet, text).waitFor()
      assert.equal(await sheet.getByRole('textbox', { name: 'Remind me to' }).inputValue(), '')
      assert.equal(await queued(sheet, text).getByRole('button').count(), 0)
      assert.equal((await reminders(text)).length, mode === 'lose' ? 1 : 0)
      fault.delete(route)
      // A timer may also have replayed the fault, so wait for the 200 that confirms this write.
      const replay = page.waitForResponse(response => response.url().endsWith('/' + route) && response.status() === 200)
      await wake(page)
      await sheet.getByRole('button', { name: 'Done: ' + text }).waitFor()
      assert.deepEqual((await replay).request().postDataJSON(), (await first).postDataJSON())
      assert.equal((await reminders(text)).length, 1)
      assert.equal(attempts.filter(attempt => !attempt.mode).length, 1)
      assert.match(attempts[0].op, uuid)
      assert.equal(new Set(attempts.map(attempt => attempt.op)).size, 1)
    })
  }

  await t.test('A complete 400 rejects the first send and leaves no outbox row', async t => {
    const { origin, fault, attempts } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    await observeEntryCommits(page)
    const text = 'A known rejection stays in the form'
    fault.set(route, 400)
    await add(sheet, text)
    await sheet.getByRole('alert').filter({ hasText: 'Fixture response 400' }).waitFor()
    assert.equal(await sheet.getByRole('textbox', { name: 'Remind me to' }).inputValue(), text)
    assert.equal(await storedEntry(page, attempts[0].op), undefined)
    assert.equal(await page.evaluate(() => window.outboxCommits.length), 0)
    assert.equal(attempts.length, 1)
  })

  for (const phase of ['first send', 'replay']) {
    await t.test(`A response cut after headers on ${phase} replays exactly once`, async t => {
      const { origin, fault, attempts } = await proxy(t, info)
      const { page, sheet } = await open(t, browser, origin, info)
      const text = 'Cut reminder reply on ' + phase
      if (phase === 'replay') {
        fault.set(route, 'reject')
        await add(sheet, text)
        await queued(sheet, text).waitFor()
        await replayIdle(page)
      }
      fault.set(route, 'cut')
      const isAdd = request => request.url().endsWith('/' + route) && request.method() === 'POST'
      const headers = page.waitForResponse(response => isAdd(response.request()) && response.status() === 200)
      if (phase === 'replay') await wake(page)
      else await add(sheet, text)
      await headers
      const failedRead = page.waitForEvent('requestfailed', { predicate: isAdd })
      fault.set(route, 'reject')
      attempts.find(attempt => attempt.mode === 'cut').cut()
      await failedRead
      if (phase === 'first send') {
        await sheet.getByRole('status').filter({ hasText: reminderNotice }).waitFor()
        assert.equal(await sheet.getByRole('textbox', { name: 'Remind me to' }).inputValue(), '')
      }
      await replayIdle(page)
      await queued(sheet, text).waitFor()
      assert.equal((await reminders(text)).length, 1)
      fault.delete(route)
      await wake(page)
      await sheet.getByRole('button', { name: 'Done: ' + text }).waitFor()
      assert.equal((await reminders(text)).length, 1)
      assert.equal(attempts.filter(attempt => !attempt.mode).length, 1)
      assert.match(attempts[0].op, uuid)
      assert.equal(new Set(attempts.map(attempt => attempt.op)).size, 1)
    })
  }

  await t.test('A saved reminder uses wall time when the page clock falls behind', async t => {
    const { origin, fault } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    const text = 'Queue after the device resumes'
    await observeEntryCommits(page)
    const before = await page.evaluate(() => {
      Object.defineProperty(performance, 'timeOrigin', { value: performance.timeOrigin - 8 * 86400_000 })
      return Date.now() / 1000
    })
    fault.set(route, 'reject')
    await add(sheet, text)
    await queued(sheet, text).waitFor()
    const { entry, after } = await page.evaluate(() => ({ entry: window.outboxCommits[0], after: Date.now() / 1000 }))
    assert.ok(entry.created >= before && entry.created <= after)
    assert.equal(entry.body.created, entry.created)
  })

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

  for (const [mode, text] of [
    [{ reply: { ok: true } }, 'Save the backlog item locally'],
    [500, 'Complete 500 queues the backlog add'],
  ]) {
    await t.test(text, async t => {
      const { origin, attempts, fault } = await proxy(t, info)
      const { page } = await open(t, browser, origin, info, { chat: true })
      const start = Date.now()
      await page.clock.setFixedTime(new Date(start))
      await observeEntryCommits(page)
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
      const backlogRoute = 'projects/backlog-add'
      fault.set(backlogRoute, mode)
      const first = page.waitForRequest(request => request.method() === 'POST' && request.url().endsWith('/' + backlogRoute))
      await addSheet.getByRole('button', { name: 'Add', exact: true }).click()
      await addSheet.waitFor({ state: 'detached' })
      await page.getByRole('status').filter({ hasText: 'Saved on this device. Tether adds it to the backlog when the server answers.' }).waitFor()
      await page.getByRole('button', { name: /^Backlog.*1 waiting/ }).first().click()
      const backlog = page.getByRole('dialog', { name: 'Backlog', exact: true })
      await queued(backlog, text).waitFor()
      await replayIdle(page)
      await wake(page)
      await savedEntry(page, attempts[0].op, { attempts: 1, state: 'pending', retryAt: start + 30_000 })
      assert.ok(await queued(backlog, text).isVisible())
      await replayIdle(page)
      fault.delete(backlogRoute)
      await page.clock.setFixedTime(new Date(start + 30_000))
      const replay = page.waitForResponse(response => response.url().endsWith('/' + backlogRoute) && response.status() === 200)
      await wake(page)
      await queued(backlog, text).waitFor({ state: 'detached' })
      await backlog.getByText(text, { exact: true }).waitFor()
      const saved = await (await api('projects/backlog')).json()
      assert.equal(saved.text.split('\n').filter(line => line.includes(text)).length, 1)
      assert.match(saved.text, /  - Keep this detail/)
      assert.deepEqual((await replay).request().postDataJSON(), (await first).postDataJSON())
      assert.equal(await storedEntry(page, attempts[0].op), undefined)
      assert.equal(attempts.filter(attempt => !attempt.mode).length, 1)
      assert.equal(new Set(attempts.map(attempt => attempt.op)).size, 1)
    })
  }

  await t.test('Sidebar counts pending and failed entries for each list', async t => {
    const { origin } = await proxy(t, info)
    const { page } = await open(t, browser, origin, info, { chat: true })
    const now = Date.now()
    const entries = []
    for (const [path, pending] of [[route, 1], ['projects/backlog-add', 2]]) {
      for (const state of ['pending', 'failed']) {
        for (let i = 0; i < (state === 'pending' ? pending : 3 - pending); i++) {
          entries.push({ op: randomUUID(), path, body: {}, label: path, state, created: now / 1000, attempts: 0, retryAt: now + 3600_000 })
        }
      }
    }
    await seedEntries(page, entries)
    await wake(page)
    for (const [name, pending, failed] of [['Reminders', 1, 2], ['Backlog', 2, 1]]) {
      const button = page.getByRole('button', { name: new RegExp(`^${name}.*${pending} waiting, ${failed} not sent$`) }).first()
      await button.getByText(`+${pending} waiting`, { exact: true }).waitFor()
      await button.getByText(`${failed} not sent`, { exact: true }).waitFor()
    }
  })

  await t.test('Home can discard a failed change and act on the due reminder again', async t => {
    const { origin, fault } = await proxy(t, info)
    const text = 'Review the due reminder on Home'
    const created = Date.now() / 1000 - 60
    const response = await api(route, { body: { text, created, due: created + 10 }, 'X-Tether-Op': randomUUID() })
    const { reminder } = await response.json()
    assert.equal(reminder.state, 'due')
    const { page } = await open(t, browser, origin, info, { chat: true })
    await page.getByRole('button', { name: /^Home(?:,|$)/ }).first().click()
    const openReminder = page.getByRole('button', { name: new RegExp(`^Reminder: ${text}.*Open Reminders$`) })
    const card = page.getByRole('listitem').filter({ has: openReminder })
    const done = card.getByRole('button', { name: 'Done', exact: true })
    fault.set('reminders/done', 'reject')
    await done.click()
    await card.getByRole('status').filter({ hasText: 'Change not sent yet' }).waitFor()
    fault.set('reminders/done', 409)
    await wake(page)
    await card.getByRole('status').filter({ hasText: 'Not sent: Fixture response 409' }).waitFor()
    const discard = card.getByRole('button', { name: 'Discard: ' + text })
    page.once('dialog', dialog => dialog.dismiss())
    await discard.click()
    await discard.waitFor()
    page.once('dialog', dialog => dialog.accept())
    await discard.focus()
    await discard.press('Enter')
    await done.waitFor()
    await card.getByRole('button', { name: 'Snooze 1 h' }).waitFor()
    assert.equal(await openReminder.evaluate(button => document.activeElement === button), true)
    assert.equal((await reminders(text))[0].state, 'due')
  })

  await t.test('A cold page loads the shell and last good list after one online visit', async t => {
    const { origin, offline } = await proxy(t, info)
    const text = 'Read the last good list after relaunch'
    const seeded = await api(route, { body: { text, due: Date.now() / 1000 + 3600 } })
    assert.equal(seeded.status, 200)
    const { context, page } = await open(t, browser, origin, info, { worker: true })
    await page.waitForFunction(() => !!navigator.serviceWorker.controller)
    await page.evaluate(async () => {
      const hasShell = async () => {
        for (const key of await caches.keys()) {
          if (key.startsWith('tether-shell-') && await (await caches.open(key)).match('/chat/')) return true
        }
        return false
      }
      await new Promise((resolve, reject) => {
        const timeout = setTimeout(() => reject(new Error('No complete shell in the cache')), 15_000)
        const check = () => hasShell().then(ready => {
          if (!ready) return requestAnimationFrame(check)
          clearTimeout(timeout)
          resolve()
        }, reject)
        check()
      })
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
    await observeEntryCommits(page)
    fault.set(route, 'reject')
    await add(sheet, text)
    await queued(sheet, text).waitFor()
    const saved = fields => savedEntry(page, attempts[0].op, fields)
    for (const status of [401, 403]) {
      fault.set(route, status)
      const refused = page.waitForResponse(response => response.url().endsWith('/' + route) && response.status() === status)
      await wake(page)
      await refused
      await sheet.getByText(/Sign in to send/).waitFor()
    }
    await saved({ attempts: 0, error: 'Sign in to send', state: 'pending' })
    fault.set(route, 503)
    let now = start
    for (let count = 1; count <= 5; count++) {
      const retryAt = count < 5 ? now + 30_000 * 2 ** (count - 1) : undefined
      await wake(page)
      await saved({ attempts: count, retryAt, state: count < 5 ? 'pending' : 'failed' })
      assert.equal(attempts.filter(attempt => attempt.mode === 503).length, count)
      if (count < 5) {
        now = retryAt
        await page.clock.setFixedTime(new Date(now))
      }
    }
    await sheet.getByRole('button', { name: 'Try again: ' + text }).waitFor()
    assert.equal((await reminders(text)).length, 0)
    assert.equal(attempts.filter(attempt => attempt.mode === 503).length, 5)
    assert.equal(new Set(attempts.map(attempt => attempt.op)).size, 1)
  })

  await t.test('Receipts-full queues the first send and Try again keeps its operation ID', async t => {
    const { origin, fault, attempts } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    const text = 'Wait for receipt space'
    const error = 'Tether holds too many recent offline changes. Try again later.'
    const full = { status: 503, reply: { error, code: 'receipts-full' } }
    let now = Date.now()
    await page.clock.setFixedTime(new Date(now))
    await observeEntryCommits(page)
    fault.set(route, full)
    await add(sheet, text)
    await queued(sheet, text).waitFor()
    const [{ op }] = attempts
    await savedEntry(page, op, { attempts: 0, state: 'pending' })
    for (let count = 1; count <= 5; count++) {
      await replayIdle(page)
      const retryAt = count < 5 ? now + 30_000 * 2 ** (count - 1) : undefined
      await page.clock.setFixedTime(new Date(now))
      await wake(page)
      await savedEntry(page, op, { attempts: count, retryAt, error, state: retryAt ? 'pending' : 'failed' })
      assert.equal(attempts.filter(attempt => attempt.mode === full).length, count + 1)
      now = retryAt
    }
    await sheet.getByText('Not sent: ' + error, { exact: true }).waitFor()
    assert.ok(await sheet.getByRole('button', { name: 'Discard: ' + text }).isVisible())
    await replayIdle(page)
    fault.delete(route)
    await sheet.getByRole('button', { name: 'Try again: ' + text }).press('Enter')
    await sheet.getByRole('button', { name: 'Done: ' + text }).waitFor()
    assert.equal(await storedEntry(page, op), undefined)
    assert.equal(attempts.length, 7)
    assert.ok(attempts.every(attempt => attempt.op === op))
    assert.equal((await reminders(text)).length, 1)
  })

  await t.test('Wrong reminder acknowledgements back off, fail, and clear only on a valid retry', async t => {
    const { origin, fault, attempts } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    await page.setViewportSize({ width: 320, height: 800 })
    let now = Date.now()
    await page.clock.setFixedTime(new Date(now))
    await observeEntryCommits(page)
    const text = 'Keep the change after an unconfirmed reply'
    fault.set(route, { reply: null })
    await add(sheet, text)
    await queued(sheet, text).waitFor()
    const replies = [{ reply: null }, { reply: { reminder: {} } }, { reply: [] }, 'html', { reply: null }]
    for (const [index, mode] of replies.entries()) {
      await replayIdle(page)
      const count = index + 1
      const retryAt = count < replies.length ? now + 30_000 * 2 ** index : undefined
      fault.set(route, mode)
      await page.clock.setFixedTime(new Date(now))
      await wake(page)
      await savedEntry(page, attempts[0].op, { attempts: count, retryAt, state: retryAt ? 'pending' : 'failed' })
      if (retryAt) {
        assert.ok(await queued(sheet, text).isVisible())
        now = retryAt
      }
    }
    const message = sheet.getByText('Not sent: Tether did not confirm this change.')
    await message.waitFor()
    assert.ok(await message.evaluate(node => node.scrollWidth <= node.clientWidth))
    assert.ok(await sheet.getByRole('button', { name: 'Discard: ' + text }).isVisible())
    assert.equal((await reminders(text)).length, 0)
    await replayIdle(page)
    fault.clear()
    await sheet.getByRole('button', { name: 'Try again: ' + text }).press('Enter')
    await sheet.getByRole('button', { name: 'Done: ' + text }).waitFor()
    assert.equal((await reminders(text)).length, 1)
    assert.equal(new Set(attempts.map(attempt => attempt.op)).size, 1)
  })

  await t.test('Cut 4xx replies reject first sends and still block or fail replays', async t => {
    const { origin, fault, attempts } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    await observeEntryCommits(page)
    const text = 'Keep the known rejection'
    const isAdd = request => request.url().endsWith('/' + route) && request.method() === 'POST'
    const cut = async (status, send) => {
      const mode = { cutStatus: status }
      fault.set(route, mode)
      const headers = page.waitForResponse(response => isAdd(response.request()) && response.status() === status)
      await send()
      await headers
      const failedRead = page.waitForEvent('requestfailed', { predicate: isAdd })
      attempts.find(attempt => attempt.mode === mode).cut()
      await failedRead
    }
    const message = status => `Request failed (${status}). Please try again.`
    for (const status of [409, 404]) {
      await cut(status, () => add(sheet, text))
      await sheet.getByRole('alert').filter({ hasText: message(status) }).waitFor()
      assert.equal(await page.evaluate(() => window.outboxCommits.length), 0)
    }
    await cut(401, () => add(sheet, text))
    await page.getByRole('heading', { name: 'Sign in', exact: true }).waitFor()
    assert.equal(await page.evaluate(() => window.outboxCommits.length), 0)
    const query = new URLSearchParams({ session: info.pane, go: 'reminders' })
    await page.goto(origin + '/chat/?' + query)
    await sheet.waitFor()
    fault.set(route, 'reject')
    await add(sheet, text)
    await queued(sheet, text).waitFor()
    await replayIdle(page)
    await cut(401, () => wake(page))
    await sheet.getByText(/Sign in to send/).waitFor()
    await replayIdle(page)
    await cut(409, () => wake(page))
    await sheet.getByText('Not sent: ' + message(409), { exact: true }).waitFor()
    await sheet.getByRole('button', { name: 'Try again: ' + text }).waitFor()
    assert.equal(new Set(attempts.slice(3).map(attempt => attempt.op)).size, 1)
  })

  await t.test('An overlapping view refresh cannot replay a stale pending row', async t => {
    const { origin, fault, attempts } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    const text = 'Use the queue on disk for replay'
    fault.set(route, 'reject')
    await add(sheet, text)
    await queued(sheet, text).waitFor()
    const op = attempts[0].op
    await seedEntries(page, [{
      op, path: route, body: { text, due: Date.now() / 1000 + 3600 }, label: text,
      created: Date.now() / 1000, attempts: 5, state: 'failed', error: 'Failed in another tab',
    }])
    fault.clear()
    await page.evaluate(async () => {
      const getAll = IDBObjectStore.prototype.getAll
      IDBObjectStore.prototype.getAll = function (...args) {
        if (this.transaction.db.name === 'tether-outbox' && this.name === 'entries') {
          IDBObjectStore.prototype.getAll = getAll
          queueMicrotask(() => window.dispatchEvent(new Event('online')))
        }
        return getAll.apply(this, args)
      }
      window.dispatchEvent(new Event('tether-api-success'))
      // Wait for the pass that started above to release its lock.
      await navigator.locks.request('tether-outbox', () => {})
    })
    await sheet.getByText('Not sent: Failed in another tab').waitFor()
    assert.equal(attempts.filter(attempt => !attempt.mode).length, 0)
    assert.equal((await reminders(text)).length, 0)
  })

  await t.test('Storage persistence is requested once across a reload even if refused', async t => {
    const { origin, fault } = await proxy(t, info)
    const { context, page, sheet } = await open(t, browser, origin, info)
    await context.addInitScript(() => {
      navigator.storage.persist = async () => {
        localStorage.persistCalls = Number(localStorage.persistCalls || 0) + 1
        return false
      }
    })
    await page.goto(origin + '/chat/?go=reminders')
    fault.set(route, 'reject')
    await add(sheet, 'First device save')
    await queued(sheet, 'First device save').waitFor()
    await page.waitForFunction(() => localStorage.persistCalls === '1')
    await page.reload()
    await page.getByRole('button', { name: /^Reminders/ }).first().click()
    await add(sheet, 'Second device save')
    await queued(sheet, 'Second device save').waitFor()
    assert.equal(await page.evaluate(() => localStorage.persistCalls), '1')
  })

  await t.test('Closed IndexedDB connections recover on close, version change and InvalidStateError', async t => {
    const { origin, fault } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    await page.evaluate(() => {
      const transaction = IDBDatabase.prototype.transaction
      const open = IDBFactory.prototype.open
      window.outboxOpens = 0
      window.upgradeOutbox = () => new Promise((resolve, reject) => {
        const request = open.call(indexedDB, 'tether-outbox', 2)
        request.onblocked = () => reject(new Error('The old connection blocked the upgrade'))
        request.onerror = () => reject(request.error)
        request.onsuccess = () => { request.result.close(); resolve() }
      })
      IDBFactory.prototype.open = function (name, ...args) {
        if (name === 'tether-outbox') window.outboxOpens++
        return open.call(this, name, ...args)
      }
      IDBDatabase.prototype.transaction = function (...args) {
        if (this.name === 'tether-outbox') window.outboxDB = this
        return transaction.apply(this, args)
      }
    })
    const close = mode => page.evaluate(async mode => {
      const db = window.outboxDB
      if (mode === 'versionchange') await window.upgradeOutbox()
      else {
        db.close()
        if (mode) db.dispatchEvent(new Event(mode))
      }
      try { db.transaction('entries'); return false } catch (error) { return error.name === 'InvalidStateError' }
    }, mode)
    fault.set(route, 'reject')
    await add(sheet, 'Before IndexedDB disconnects')
    await queued(sheet, 'Before IndexedDB disconnects').waitFor()
    for (const [index, mode] of ['close', 'versionchange', null].entries()) {
      assert.equal(await close(mode), true)
      const text = 'Save after ' + (mode ?? 'an unannounced close')
      await add(sheet, text)
      await queued(sheet, text).waitFor()
      assert.equal(await page.evaluate(() => window.outboxOpens), index + 1)
    }
    fault.clear()
    await wake(page)
    await sheet.getByRole('button', { name: 'Done: Save after an unannounced close' }).waitFor()
    for (const text of ['Before IndexedDB disconnects', 'Save after close', 'Save after versionchange', 'Save after an unannounced close']) {
      assert.equal((await reminders(text)).length, 1)
    }
  })

  await t.test('Expired add, edit and snooze times explain the failure and allow keyboard discard only', async t => {
    const { origin } = await proxy(t, info)
    const now = Date.now() / 1000
    const entries = []
    for (const action of ['add', 'edit', 'snooze']) {
      const label = 'Expired ' + action
      const time = now - 240
      const created = now - 120
      let body = { text: label, created, due: time }
      if (action !== 'add') {
        const { reminder } = await (await api(route, { body: { text: label, due: now + 3600 } })).json()
        body = action === 'edit' ? { id: reminder.id, due: time } : { id: reminder.id, occ: reminder.occ, until: time }
      }
      entries.push({ op: randomUUID(), path: 'reminders/' + action, body, label, created, attempts: 0, state: 'pending' })
    }
    const { page, sheet } = await open(t, browser, origin, info)
    await seedEntries(page, entries)
    await wake(page)
    for (const { label, path } of entries) {
      const row = sheet.getByRole('listitem').filter({ hasText: label }).first()
      const time = path === route ? 'The time' : 'The new time'
      await row.getByText(`Not sent: ${time} passed before Tether could send it.`, { exact: true }).waitFor()
      assert.equal(await row.getByRole('button', { name: /^Try again/ }).count(), 0)
      const discard = row.getByRole('button', { name: 'Discard: ' + label })
      page.once('dialog', dialog => dialog.accept())
      await discard.focus()
      await discard.press('Enter')
      await discard.waitFor({ state: 'detached' })
      assert.deepEqual((await reminders(label)).map(item => item.due), path === route ? [] : [now + 3600])
    }
  })

  const tooOldMessage = 'This change waited too long to send safely. Check whether it was saved, then discard this row.'

  await t.test('An old pending row is discard only and a fresh row still sends', async t => {
    const { origin, attempts } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    await page.setViewportSize({ width: 320, height: 800 })
    const now = Date.now()
    await page.clock.setFixedTime(new Date(now))
    const old = pending(route, { text: 'Old pending reminder', due: now / 1000 + 3600 }, 'Old pending reminder')
    old.created = now / 1000 - 8 * 86400
    const fresh = pending(route, { text: 'Send within the limit', due: now / 1000 + 3600 }, 'Send within the limit')
    fresh.created = now / 1000 - 6 * 86400
    await seedEntries(page, [old])
    assert.equal((await replayEntry(page, fresh)).status(), 200)
    assert.deepEqual(attempts.map(attempt => attempt.op), [fresh.op])
    assert.equal(await storedEntry(page, fresh.op), undefined)
    const { state, discardOnly, error } = await storedEntry(page, old.op)
    assert.deepEqual({ state, discardOnly, error }, { state: 'failed', discardOnly: true, error: tooOldMessage })

    const row = sheet.getByRole('listitem').filter({ hasText: old.label })
    const status = row.getByRole('status')
    await status.filter({ hasText: tooOldMessage }).waitFor()
    assert.equal(await status.textContent(), tooOldMessage)
    assert.ok(await status.evaluate(node => node.scrollWidth <= node.clientWidth))
    assert.equal(await row.getByRole('button').count(), 1)
    const discard = row.getByRole('button', { name: 'Discard: ' + old.label })
    page.once('dialog', dialog => dialog.accept())
    await discard.focus()
    await discard.press('Enter')
    await row.waitFor({ state: 'detached' })
    assert.equal(await storedEntry(page, old.op), undefined)
    assert.ok(await sheet.locator('.sheet-heading button').first().evaluate(button => document.activeElement === button))
  })

  await t.test('Try again on an old failed row makes it discard only without sending', async t => {
    const { origin, attempts } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    const label = 'Old failed reminder'
    const entry = pending(route, { text: label, due: Date.now() / 1000 + 3600 }, label)
    entry.created -= 8 * 86400
    entry.state = 'failed'
    entry.error = 'Earlier send failed'
    await seedEntries(page, [entry])
    await wake(page)
    const row = sheet.getByRole('listitem').filter({ hasText: label })
    const sent = page.waitForResponse(response => response.request().headers()['x-tether-op'] === entry.op)
    const status = row.getByText(tooOldMessage, { exact: true })
    const result = Promise.race([sent.then(() => 'sent'), status.waitFor().then(() => 'discard only')])
    await row.getByRole('button', { name: 'Try again: ' + label }).press('Enter')
    assert.equal(await result, 'discard only')
    await replayIdle(page)
    assert.equal(attempts.filter(attempt => attempt.op === entry.op).length, 0)
    assert.equal(await row.getByRole('button').count(), 1)
    assert.ok(await row.getByRole('button', { name: 'Discard: ' + label }).isVisible())
    const { state, discardOnly, error } = await storedEntry(page, entry.op)
    assert.deepEqual({ state, discardOnly, error }, { state: 'failed', discardOnly: true, error: tooOldMessage })
  })

  for (const [name, path, body, reply] of [
    ['empty reminder ID', route, { text: 'Empty acknowledgement', due: Date.now() / 1000 + 3600 }, { reminder: { id: '' } }],
    ['wrong snooze ID', 'reminders/snooze', { id: 'r1', occ: 1, for: 600 }, { reminder: { id: 'R2' } }],
    ['empty backlog line and ref', 'projects/backlog-add', { text: 'Empty backlog acknowledgement' }, { line: '', ref: '' }],
    ['backlog line without an ID', 'projects/backlog-add', { text: 'Missing ID' }, { line: 'x', ref: 'B1' }],
    ['backlog line with a different ID', 'projects/backlog-add', { text: 'Different ID' }, { line: '- [ ] a #B2', ref: 'B3' }],
    ['backlog line with a zero-width space only', 'projects/backlog-add', { text: 'Invisible line' }, { line: '\u200b', ref: 'B1' }],
    ['backlog ID preceded by a byte order mark', 'projects/backlog-add', { text: 'Missing separator' }, { line: 'Task\ufeff#B1', ref: 'B1' }],
  ]) {
    await t.test(`A reply with ${name} keeps the queued entry`, async t => {
      const { origin, fault } = await proxy(t, info)
      const { page } = await open(t, browser, origin, info)
      const entry = pending(path, body, name)
      fault.set(path, { reply })
      assert.equal((await replayEntry(page, entry)).status(), 200)
      const stored = await storedEntry(page, entry.op)
      assert.equal(stored?.state, 'pending')
      assert.equal(stored?.attempts, 1)
      assert.equal(stored?.error, 'Tether did not confirm this change.')
    })
  }

  await t.test('Real acknowledgements clear the outbox for all eight routes', async t => {
    const { origin, fault } = await proxy(t, info)
    const { page } = await open(t, browser, origin, info)
    const text = 'Check each real acknowledgement'
    const send = async (path, body) => {
      const entry = pending(path, body, text)
      const response = await replayEntry(page, entry)
      assert.equal(response.status(), 200, path)
      assert.equal(await storedEntry(page, entry.op), undefined, path)
      return response.json()
    }
    const first = (await send(route, { text, due: Date.now() / 1000 + 3600, repeat: { every: 'day' } })).reminder
    const id = first.id.toLowerCase()
    const edited = (await send('reminders/edit', { id, text: text + ' edited' })).reminder
    const snoozed = (await send('reminders/snooze', { id, occ: edited.occ, for: 600 })).reminder
    assert.equal(snoozed.id, first.id)
    assert.equal(snoozed.repeat.every, 'day')
    const done = (await send('reminders/done', { id, occ: snoozed.occ })).reminder
    assert.equal(done.id, first.id)
    assert.match(done.next_id, /^R[0-9]+$/)
    assert.notEqual(done.next_id, done.id)
    assert.equal((await send('reminders/reopen', { id })).reminder.id, first.id)
    assert.deepEqual(await send('reminders/delete', { id }), { reminder: null })
    assert.equal((await send('reminders/restore', { id })).reminder.id, first.id)
    const added = await send('projects/backlog-add', { text })
    assert.match(added.ref, /^B[0-9]+$/)
    assert.equal(added.line, '- [ ] ' + text + ' #' + added.ref)
    const refs = new Set([added.ref, 'B999'])
    for (const title of ['Follow up on #' + added.ref, 'Follow up on #B999', '#' + added.ref]) {
      const reply = await send('projects/backlog-add', { text: title })
      assert.ok(!refs.has(reply.ref))
      assert.equal(reply.line, '- [ ] ' + title + ' #' + reply.ref)
      refs.add(reply.ref)
    }
    const saved = await (await api('projects/backlog')).json()
    assert.ok(saved.text.split('\n').includes(added.line))
    for (const reply of [
      { line: '- [ ] Check cache #B1', ref: 'B1' },
      { line: '- [ ] Check cache #B007', ref: 'B007' },
      { line: '- [ ] Check cache\u0085#B007\t', ref: 'B007' },
    ]) {
      fault.set('projects/backlog-add', { reply })
      assert.deepEqual(await send('projects/backlog-add', { text }), reply)
    }
  })

  await t.test('An unknown backlog outcome shows the server message and allows keyboard discard only', async t => {
    const { origin, fault, attempts } = await proxy(t, info)
    const message = 'Tether cannot confirm that this item was saved. Check the backlog, then discard this row.'
    const text = 'Check the backlog before discarding'
    const entry = pending('projects/backlog-add', { text }, text)
    const { page } = await open(t, browser, origin, info, { chat: true })
    fault.set(entry.path, { status: 409, reply: { code: 'unknown-outcome', error: message } })
    assert.equal((await replayEntry(page, entry)).status(), 409)
    await page.getByRole('button', { name: /^Backlog.*1 not sent/ }).first().click()
    const sheet = page.getByRole('dialog', { name: 'Backlog', exact: true })
    const row = sheet.getByRole('listitem').filter({ hasText: text })
    const status = row.getByRole('status').filter({ hasText: message })
    await status.waitFor()
    assert.equal(await row.getByRole('button', { name: /^Try again/ }).count(), 0)
    assert.equal(await status.textContent(), message)
    await page.setViewportSize({ width: 320, height: 800 })
    await status.waitFor()
    assert.ok(await status.evaluate(node => node.scrollWidth <= node.clientWidth))
    await page.setViewportSize({ width: 1280, height: 800 })
    assert.ok(await status.evaluate(node => node.scrollWidth <= node.clientWidth))
    const discard = row.getByRole('button', { name: 'Discard: ' + text })
    page.once('dialog', dialog => dialog.accept())
    await discard.focus()
    await discard.press('Enter')
    await row.waitFor({ state: 'detached' })
    assert.equal(await storedEntry(page, entry.op), undefined)
    assert.equal(await sheet.locator('.sheet-heading button').first().evaluate(button => document.activeElement === button), true)
    assert.equal(attempts.filter(attempt => attempt.op === entry.op).length, 1)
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
