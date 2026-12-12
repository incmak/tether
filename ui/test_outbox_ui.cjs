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
const hour = 3_600_000
const day = 24 * hour
const isPost = path => request => request.method() === 'POST' && request.url().endsWith('/' + path)
const reminderNotice = 'Saved on this device. Tether sends it when the server answers. It cannot remind you until then.'
const tooOldMessage = 'This change is too old to send safely. Check whether it was saved, then discard this row.'
const clockAheadMessage = 'The clock on this device was ahead of Tether when you made this change. Discard this row, then make the change again.'
const formClockMessage = 'The clock on this device did not match Tether. Tether has corrected it. Try again.'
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
    viewport: { width: options.width ?? 1280, height: 800 }, serviceWorkers: options.worker ? 'allow' : 'block', reducedMotion: 'reduce',
  })
  t.after(() => context.close())
  await context.addCookies([{ ...info.cookie, url: origin }])
  await context.addInitScript(({ pane, fallback, paused }) => {
    if (fallback) Object.defineProperty(navigator, 'locks', { value: undefined })
    if (paused) {
      // Chromium's native AbortSignal.timeout ignores Playwright's fake clock; bind it to setTimeout.
      AbortSignal.timeout = ms => {
        const controller = new AbortController()
        setTimeout(() => controller.abort(new DOMException('signal timed out', 'TimeoutError')), ms)
        return controller.signal
      }
    }
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    if (!localStorage.getItem('tmux-chat.prefs.v1')) localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: pane, theme: 'light', voiceOff: true }))
  }, { pane: info.pane, fallback: !!options.fallback, paused: !!options.paused })
  // paused: the outbox timers (the 30 s interval and the first-send timer) never fire on their own, so a test that
  // counts sends only sees its own wakes. The calls go to the context before the page exists: Playwright then replays
  // them in the new document, and a replayed pause sets the time without a fast-forward, so a slow runner cannot
  // make it fail. Move the clock by hand where the app needs its timers.
  if (options.paused) {
    const time = options.time ?? Date.now()
    await context.clock.install({ time })
    await context.clock.pauseAt(time)
  }
  const page = await context.newPage()
  page.setDefaultTimeout(15000)
  // Install before navigation so an API reply cannot sample the clock during its initial change.
  if (!options.paused) await page.clock.install({ time: options.time })
  await options.beforeOpen?.(page)
  const query = new URLSearchParams({ session: info.pane })
  if (!options.chat) query.set('go', 'reminders')
  await page.goto(origin + '/chat/?' + query)
  await page.locator('.app-shell').waitFor()
  if (!options.chat) await page.waitForFunction(() => !!localStorage.getItem('tether.reminders.list.v1'))
  return { context, page, sheet: page.getByRole('dialog', { name: 'Reminders', exact: true }) }
}

async function add(sheet, text, when = 'in 2 h') {
  await sheet.getByRole('textbox', { name: 'Remind me to' }).fill(text)
  await sheet.getByRole('textbox', { name: /^When/ }).fill(when)
  await sheet.getByRole('button', { name: 'Add reminder' }).click()
}

async function backlogForm(page) {
  await page.getByText(selectionText, { exact: true }).evaluate(node => {
    const range = document.createRange()
    range.selectNodeContents(node)
    window.getSelection().removeAllRanges()
    window.getSelection().addRange(range)
  })
  await page.getByRole('button', { name: 'Add to backlog' }).click()
  return page.getByRole('dialog', { name: 'Add to backlog' })
}

async function holdPost(page, path) {
  const received = Promise.withResolvers()
  const release = Promise.withResolvers()
  await page.route('**/' + path, async route => {
    received.resolve(route.request())
    const respond = await release.promise
    await respond(route)
  }, { times: 1 })
  return { received: received.promise, release: release.resolve }
}

async function holdOtherApi(t, page, paths, { initialListing = false } = {}) {
  const gate = Promise.withResolvers()
  t.after(() => gate.resolve())
  await page.route('**/mobile/api/**', async route => {
    const request = route.request()
    if (initialListing && request.method() === 'GET' && new URL(request.url()).pathname === apiPrefix + 'reminders') {
      initialListing = false
    } else if (!paths.some(path => isPost(path)(request))) await gate.promise
    await route.continue().catch(() => {}) // A held request may have been canceled while the gate was closed.
  })
  return gate.resolve
}

async function withoutClockSample(t, page, skew) {
  const release = await holdOtherApi(t, page, ['reminders/add', 'outbox/discard'])
  // The previous document can still finish a request. Clear the offset before the new document imports the app.
  await page.addInitScript(() => localStorage.removeItem('tether.server-clock-offset'))
  await page.clock.setFixedTime(Date.now() + skew)
  const url = new URL(page.url())
  url.searchParams.set('go', 'reminders')
  await page.goto(url.href)
  return release
}

// Counts the page's API fetches that have no reply yet. The count drops before the caller's own continuation runs,
// and that continuation announces API success in the same microtask checkpoint, before any later page task.
async function countApiFetches(page) {
  await page.addInitScript(() => {
    const fetch = window.fetch
    window.apiFetches = 0
    window.fetch = function (input, init) {
      const reply = fetch.call(this, input, init)
      if (new URL(input instanceof Request ? input.url : String(input), location.href).pathname.startsWith('/mobile/api/')) {
        window.apiFetches++
        reply.then(() => { window.apiFetches-- }, () => { window.apiFetches-- })
      }
      return reply
    }
  })
}

// Every API success wakes the outbox, and a row whose delete fails resends on each wake (B877). A test that counts
// sends quiets the page first: after quiet(op), only that operation's write reaches the server (nothing when op is
// omitted). quiet() returns once each API reply that started earlier has arrived and any replay it woke has ended.
async function quietableApi(page) {
  let quiet = false
  let allowed
  await countApiFetches(page)
  await page.route('**/mobile/api/**', request => !quiet || (allowed !== undefined && request.request().headers()['x-tether-op'] === allowed)
    ? request.continue() : request.abort())
  return async op => {
    quiet = true
    allowed = op
    await page.waitForFunction(() => window.apiFetches === 0)
    await replayIdle(page)
  }
}

async function abortEntryWrites(page, methods) {
  await page.evaluate(methods => {
    for (const method of methods) {
      const write = IDBObjectStore.prototype[method]
      IDBObjectStore.prototype[method] = function (...args) {
        if (this.transaction.db.name === 'tether-outbox' && this.name === 'entries') {
          this.transaction.abort()
          return
        }
        return write.apply(this, args)
      }
    }
  }, methods)
}

async function pauseReplayOutcome(page) {
  // Lose the connection just before opening the entries write transaction. Hold
  // its reopen outside any real transaction so the other page can use the DB.
  await page.evaluate(() => {
    const transaction = IDBDatabase.prototype.transaction
    const open = IDBFactory.prototype.open
    let disconnected = false
    let resumed = false
    IDBDatabase.prototype.transaction = function (names, mode, ...args) {
      const outbox = this.name === 'tether-outbox' && mode === 'readwrite'
      if (outbox && !disconnected && [].concat(names).includes('entries')) {
        disconnected = true
        throw new DOMException('Fixture closed the connection', 'InvalidStateError')
      }
      const tx = transaction.call(this, names, mode, ...args)
      if (outbox && resumed && names === 'replay') {
        tx.addEventListener('complete', () => { window.outboxReplayDone = true }, { once: true })
      }
      return tx
    }
    IDBFactory.prototype.open = function (name, ...args) {
      if (!disconnected || name !== 'tether-outbox') return open.call(this, name, ...args)
      IDBFactory.prototype.open = open
      const request = {}
      window.resumeOutboxOpen = () => {
        const opening = open.call(this, name, ...args)
        opening.onerror = () => { request.error = opening.error; request.onerror() }
        opening.onsuccess = () => {
          resumed = true
          request.result = opening.result
          request.onsuccess()
        }
      }
      return request
    }
  })
}

async function openSecondPage(context, origin, { time, fixedTime, beforeOpen } = {}) {
  const page = await context.newPage()
  page.setDefaultTimeout(15000)
  if (time !== undefined) await page.clock.install({ time })
  await page.addInitScript(fixedTime => {
    // Playwright's clock is shared by the context. Set Date.now here for tab-local clock skew.
    if (fixedTime !== undefined) Date.now = () => fixedTime
    const getAll = IDBObjectStore.prototype.getAll
    IDBObjectStore.prototype.getAll = function (...args) {
      const request = getAll.apply(this, args)
      if (this.transaction.db.name === 'tether-outbox' && this.name === 'entries') {
        this.transaction.addEventListener('complete', () => { window.outboxLoaded = true }, { once: true })
      }
      return request
    }
  }, fixedTime)
  await beforeOpen?.(page)
  await page.goto(origin + '/chat/?go=reminders')
  await page.waitForFunction(() => window.outboxLoaded)
  return { page, sheet: page.getByRole('dialog', { name: 'Reminders', exact: true }) }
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
  await page.evaluate(entries => {
    const seed = () => new Promise((resolve, reject) => {
      const opening = indexedDB.open('tether-outbox', 1)
      opening.onerror = () => reject(opening.error)
      opening.onsuccess = () => {
        const db = opening.result
        const tx = db.transaction('entries', 'readwrite')
        tx.onabort = () => { db.close(); reject(tx.error) }
        tx.oncomplete = () => { db.close(); resolve() }
        for (const entry of entries) tx.objectStore('entries').put(entry)
      }
    })
    return navigator.locks ? navigator.locks.request('tether-outbox', seed) : seed()
  }, entries)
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

const operationHeaders = entry => ({ 'X-Tether-Op': entry.op, 'X-Tether-Op-Created': String(entry.created) })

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

// One deadline covers every subtest and matches the runner's limit for one file.
// Each wait inside a subtest keeps its 15 s limit.
test('Offline outbox through Tether', { timeout: 600_000 }, async t => {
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
  const backlogRoute = 'projects/backlog-add'
  const storageError = 'Tether could not save this change on this device. Nothing was sent.'
  await t.test('An offline dated reminder replays and saves the same instant', async t => {
    const { origin, offline } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info, { width: 320 })
    const listing = await (await api('reminders')).json()
    const { zone, offset } = listing.now_local
    const tomorrow = new Date((listing.now + offset) * 1000 + day).toISOString().slice(0, 10)
    const when = `${tomorrow} 10:00`
    const preview = await api('reminders/resolve', { body: { when, zone } })
    assert.equal(preview.status, 200)
    const expected = await preview.json()
    const label = 'Send the wall-time reminder after reconnecting'
    offline(true)
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill(label)
    await sheet.getByRole('textbox', { name: /^When/ }).fill(when)
    await sheet.getByText(/\. Tether checks this time when the server answers\.$/).waitFor()
    const first = page.waitForRequest(isPost(route))
    await sheet.getByRole('button', { name: 'Add reminder' }).click()
    await queued(sheet, label).waitFor()
    await replayIdle(page)
    const request = await first
    const op = request.headers()['x-tether-op']
    const body = request.postDataJSON()
    const { created, ...saved } = body
    assert.deepEqual(saved, { text: label, due: expected.due, zone, repeat: null })
    assert.equal(String(created), request.headers()['x-tether-op-created'])
    assert.deepEqual(JSON.parse(JSON.stringify((await storedEntry(page, op)).body)), body)
    const reply = page.waitForResponse(response => response.request().headers()['x-tether-op'] === op)
    offline(false)
    await wake(page)
    const response = await reply
    assert.equal(response.status(), 200)
    assert.equal(response.request().postData(), request.postData())
    assert.equal(response.request().headers()['x-tether-op-created'], String(created))
    const { reminder } = await response.json()
    assert.equal(reminder.due, expected.due)
    assert.deepEqual(reminder.due_local, expected.due_local)
    await sheet.getByRole('button', { name: 'Done: ' + label }).waitFor()
    assert.equal(await storedEntry(page, op), undefined)
    assert.equal((await reminders(label)).length, 1)
  })

  for (const [path, name] of [[route, 'Reminder'], [backlogRoute, 'Backlog item']]) {
    const isBacklog = path === backlogRoute
    const form = async (page, sheet, when) => {
      if (!isBacklog) return { sheet, submit: text => add(sheet, text, when) }
      sheet = await backlogForm(page)
      return { sheet, submit: async text => {
        await sheet.getByRole('textbox', { name: 'Item' }).fill(text)
        await sheet.getByRole('textbox', { name: /Details/ }).fill('Keep this detail')
        await sheet.getByRole('button', { name: 'Add', exact: true }).click()
      } }
    }

    for (const [skew, shift, when] of [['3 hours ahead', 3 * hour, 'in 2 h'], ['8 days behind', -8 * day, 'in 9 d']]) {
      await t.test(`${name} uses server time with the device clock ${skew}`, async t => {
        const { origin } = await proxy(t, info)
        const { page, sheet } = await open(t, browser, origin, info, { chat: isBacklog, time: Date.now() + shift })
        await page.waitForFunction(() => !!localStorage.getItem('tether.reminders.list.v1'))
        const { submit } = await form(page, sheet, when)
        const reply = page.waitForResponse(response => isPost(path)(response.request()))
        await submit(`${name} from a device ${skew}`)
        const response = await reply
        assert.equal(response.status(), 200, await response.text())
        const request = response.request()
        const created = Number(request.headers()['x-tether-op-created'])
        assert.ok(Math.abs(created * 1000 - Date.parse(response.headers().date)) < 5000)
        if (!isBacklog) assert.equal(request.postDataJSON().created, created)
      })
    }

    await t.test(`${name} operation ID is stored before its POST`, async t => {
      const { origin } = await proxy(t, info)
      const { page, sheet } = await open(t, browser, origin, info, { chat: isBacklog })
      const { submit } = await form(page, sheet)
      const observed = Promise.withResolvers()
      await page.route('**/' + path, async request => {
        const headers = request.request().headers()
        const op = headers['x-tether-op']
        try { observed.resolve({ op, created: headers['x-tether-op-created'], entry: await storedEntry(page, op) }) }
        catch (error) { observed.reject(error) }
        await request.continue()
      }, { times: 1 })
      const text = `Save the ${name.toLowerCase()} before sending`
      await submit(text)
      const { op, created, entry } = await observed.promise
      assert.match(op, uuid)
      assert.ok(entry, 'The POST must have a durable row')
      assert.equal(created, String(entry.created))
      assert.deepEqual({ op: entry.op, path: entry.path, label: entry.label, state: entry.state, attempts: entry.attempts },
        { op, path, label: text, state: 'pending', attempts: 0 })
      assert.ok(entry.sendingUntil > entry.created * 1000 + 10_000)
      if (isBacklog) await page.getByRole('status').filter({ hasText: /Added B\d+ to the backlog/ }).waitFor()
      else await sheet.getByRole('button', { name: 'Done: ' + text }).waitFor()
    })

    await t.test(`${name} stays in the form when write-ahead storage fails`, async t => {
      const { origin, fault, attempts } = await proxy(t, info)
      const { page, sheet } = await open(t, browser, origin, info, { chat: isBacklog })
      const view = await form(page, sheet)
      const text = `Keep the ${name.toLowerCase()} in the form`
      fault.set(path, 500)
      await abortEntryWrites(page, ['add', 'put'])
      await view.submit(text)
      const alert = view.sheet.getByRole('alert')
      await alert.waitFor()
      assert.equal(attempts.length, 0)
      assert.equal(await alert.textContent(), storageError)
      assert.equal(await view.sheet.getByRole('textbox', { name: isBacklog ? 'Item' : 'Remind me to' }).inputValue(), text)
      assert.equal(await view.sheet.getByRole('textbox', { name: isBacklog ? /Details/ : /^When/ }).inputValue(),
        isBacklog ? 'Keep this detail' : 'in 2 h')
    })
  }

  for (const mode of [500, 'lost reply']) {
    await t.test(`A ${mode} with failed outcome storage still replays the first ID`, async t => {
      const { origin, fault, attempts } = await proxy(t, info)
      let quiet
      const { context, page, sheet } = await open(t, browser, origin, info, { beforeOpen: async page => { quiet = await quietableApi(page) } })
      const first = await holdPost(page, route)
      const text = `Keep the durable ID after a ${mode}`
      await add(sheet, text)
      const op = (await first.received).headers()['x-tether-op']
      await abortEntryWrites(page, ['put', 'delete'])
      const headers = mode === 'lost reply' ? page.waitForResponse(response => response.request().headers()['x-tether-op'] === op) : undefined
      fault.set(route, headers ? 'cut' : 500)
      first.release(request => request.continue())
      if (headers) {
        // The server has saved the reminder. Cut the body so Chromium cannot resend before seeing headers.
        assert.equal((await headers).status(), 200)
        attempts[0].cut()
      }
      const feedback = sheet.locator('[role="status"], [role="alert"]').filter({ hasText: /Saved on this device|Tether could not save/ })
      await feedback.waitFor()
      assert.equal(await feedback.textContent(), reminderNotice)
      assert.equal(await sheet.getByRole('textbox', { name: 'Remind me to' }).inputValue(), '')
      const entry = await storedEntry(page, op)
      assert.equal(entry?.op, op)
      assert.equal((await reminders(text)).length, mode === 500 ? 0 : 1)
      fault.clear()
      // This page keeps the row and cannot delete it. Only the second page may send it, so the test can count.
      await quiet()
      assert.equal(attempts.length, 1)
      const other = await openSecondPage(context, origin, { time: entry.sendingUntil - 15_000 })
      await replayIdle(other.page)
      assert.equal(attempts.length, 1)
      const replay = other.page.waitForResponse(response => response.request().headers()['x-tether-op'] === op)
      await other.page.clock.fastForward(16_000)
      assert.equal((await replay).status(), 200)
      await other.sheet.getByRole('button', { name: 'Done: ' + text }).waitFor()
      await replayIdle(other.page)
      assert.deepEqual(attempts.map(attempt => attempt.op), [op, op])
      assert.equal(await storedEntry(other.page, op), undefined)
      assert.equal((await reminders(text)).length, 1)
    })
  }

  await t.test('A page that stays open replays a closed page’s first send on its timer', async t => {
    const { origin, fault, attempts } = await proxy(t, info)
    const { context, page, sheet } = await open(t, browser, origin, info)
    const other = await openSecondPage(context, origin, { time: Date.now() })
    await other.sheet.waitFor()
    assert.equal(await page.evaluate(() => document.visibilityState), 'visible')
    await other.page.evaluate(() => {
      // Make the first-send timer due before the 30 s replay interval.
      const now = Date.now
      Date.now = () => now() + 10_000
      window.outboxLoaded = false
      window.outboxWakeEvents = []
      window.addEventListener('online', event => window.outboxWakeEvents.push(event.type))
      document.addEventListener('visibilitychange', event => window.outboxWakeEvents.push(event.type))
    })
    const text = 'Recover a first send in a page that is already open'
    fault.set(route, 'cut')
    const headers = page.waitForResponse(response => response.url().endsWith('/' + route) && response.status() === 200)
    await add(sheet, text)
    const op = (await headers).request().headers()['x-tether-op']
    const entry = await storedEntry(page, op)
    assert.ok(entry, 'Closing the page must leave a durable row')
    await page.close()
    fault.clear()

    await other.page.waitForFunction(() => window.outboxLoaded)
    assert.equal(await other.page.evaluate(() => document.visibilityState), 'visible')
    assert.equal(await queued(other.sheet, text).count(), 0)
    assert.deepEqual(attempts.map(attempt => attempt.op), [op])
    const replay = other.page.waitForResponse(response => response.url().endsWith('/' + route))
    const remaining = entry.sendingUntil - await other.page.evaluate(() => Date.now())
    assert.ok(remaining > 0)
    await other.page.clock.fastForward(remaining + 1_000)
    const reply = await replay
    assert.equal(reply.status(), 200)
    assert.equal(reply.request().headers()['x-tether-op'], op)
    const done = other.sheet.getByRole('button', { name: 'Done: ' + text })
    await done.waitFor()
    await replayIdle(other.page)
    assert.equal(await done.count(), 1)
    assert.equal(await storedEntry(other.page, op), undefined)
    assert.deepEqual(attempts.map(attempt => attempt.op), [op, op])
    assert.deepEqual(await other.page.evaluate(() => window.outboxWakeEvents), [])
    assert.equal((await reminders(text)).length, 1)
  })

  await t.test('Closing a page mid-send replays the same operation once after reopening', async t => {
    const { origin, fault, attempts } = await proxy(t, info)
    const { context, page, sheet } = await open(t, browser, origin, info)
    const text = 'Recover a first send after the page closes'
    fault.set(route, 'cut')
    const headers = page.waitForResponse(response => response.url().endsWith('/' + route) && response.status() === 200)
    await add(sheet, text)
    const op = (await headers).request().headers()['x-tether-op']
    const entry = await storedEntry(page, op)
    assert.ok(entry, 'Closing the page must leave a durable row')
    assert.equal((await reminders(text)).length, 1)
    await page.close()
    fault.clear()
    const other = await openSecondPage(context, origin, { time: entry.sendingUntil - 15_000 })
    assert.equal(await queued(other.sheet, text).count(), 0)
    await replayIdle(other.page)
    assert.equal(attempts.length, 1)
    const replay = other.page.waitForResponse(response => response.request().headers()['x-tether-op'] === op)
    await other.page.clock.fastForward(16_000)
    assert.equal((await replay).status(), 200)
    const done = other.sheet.getByRole('button', { name: 'Done: ' + text })
    await done.waitFor()
    await replayIdle(other.page)
    assert.equal(await done.count(), 1)
    assert.equal(await storedEntry(other.page, op), undefined)
    assert.deepEqual(attempts.map(attempt => attempt.op), [op, op])
    assert.equal((await reminders(text)).length, 1)
  })

  for (const status of [500, 401]) {
    await t.test(`A late first-send ${status} cannot override a successful replay`, async t => {
      const { origin, fault, attempts } = await proxy(t, info)
      const { context, page, sheet } = await open(t, browser, origin, info, { paused: true })
      const first = await holdPost(page, route)
      const text = `Resolve the late ${status} in the other tab`
      await add(sheet, text)
      const op = (await first.received).headers()['x-tether-op']
      const entry = await storedEntry(page, op)
      assert.ok(entry, 'The second tab must be able to claim the first send')
      const other = await openSecondPage(context, origin, { fixedTime: entry.sendingUntil + 1 })
      await other.sheet.getByRole('button', { name: 'Done: ' + text }).waitFor()
      await replayIdle(other.page)
      assert.equal(await storedEntry(other.page, op), undefined)
      fault.set(route, status)
      first.release(request => request.continue())
      await sheet.getByRole('status').filter({ hasText: reminderNotice }).waitFor()
      assert.equal(await sheet.getByRole('alert').count(), 0)
      assert.equal(await storedEntry(page, op), undefined)
      await Promise.all([wake(page), wake(other.page)])
      await Promise.all([replayIdle(page), replayIdle(other.page)])
      assert.deepEqual(attempts.map(attempt => [attempt.op, attempt.mode]), [[op, undefined], [op, status]])
      assert.equal((await reminders(text)).length, 1)
    })
  }

  await t.test('A first POST released after another tab discards gets a definite rejection', async t => {
    const { origin, fault } = await proxy(t, info)
    const { page, context, sheet } = await open(t, browser, origin, info, { paused: true })
    const text = 'Do not send after discarding'
    const held = await holdPost(page, route)
    await add(sheet, text)
    const request = await held.received
    const op = request.headers()['x-tether-op']
    const entry = await storedEntry(page, op)
    fault.set(route, 400)
    const other = await openSecondPage(context, origin, { fixedTime: entry.sendingUntil + 1 })
    const discard = other.sheet.getByRole('button', { name: 'Discard: ' + text })
    const row = other.sheet.getByRole('listitem').filter({ hasText: text })
    let discardReply
    other.page.on('response', reply => { if (reply.url().endsWith('/outbox/discard')) discardReply = reply })
    other.page.once('dialog', dialog => dialog.accept())
    await discard.click()
    await row.waitFor({ state: 'detached' })
    fault.delete(route)
    const response = page.waitForResponse(reply => reply.request() === request)
    held.release(intercepted => intercepted.continue())
    const late = await response
    assert.equal(late.status(), 409)
    assert.deepEqual(await late.json(), { code: 'discarded', error: 'This change was discarded.' })
    assert.equal(discardReply?.status(), 200)
    assert.deepEqual(await discardReply.json(), { outcome: 'discarded' })
    assert.deepEqual(await reminders(text), [])
    await sheet.getByRole('alert').filter({ hasText: 'This change was discarded.' }).waitFor()
    assert.equal(await sheet.getByText(reminderNotice, { exact: true }).count(), 0)
    assert.equal(await sheet.getByRole('textbox', { name: 'Remind me to' }).inputValue(), text)
  })

  await t.test('A late lease holder gets the receipt after the new holder removes the row', async t => {
    const { origin, attempts } = await proxy(t, info)
    const now = Date.now()
    const { context, page } = await open(t, browser, origin, info, { fallback: true, paused: true, time: now })
    const text = 'One reminder when the lease expires'
    const entry = pending(route, { text, due: now / 1000 + 3600 }, text)
    const first = await holdPost(page, route)
    await seedEntries(page, [entry])
    await wake(page)
    const firstRequest = await first.received
    assert.equal(firstRequest.headers()['x-tether-op'], entry.op)
    assert.equal(attempts.length, 0)
    let replayed
    const other = await openSecondPage(context, origin, {
      fixedTime: now + 61_000,
      beforeOpen: async tab => {
        replayed = tab.waitForResponse(reply => reply.request().headers()['x-tether-op'] === entry.op)
        await tab.addInitScript(op => {
          const remove = IDBObjectStore.prototype.delete
          IDBObjectStore.prototype.delete = function (key) {
            if (this.transaction.db.name === 'tether-outbox' && this.name === 'entries' && key === op) {
              this.transaction.addEventListener('complete', () => { window.outboxRowRemoved = true }, { once: true })
            }
            return remove.call(this, key)
          }
        }, entry.op)
      },
    })
    const secondReply = await replayed
    assert.equal(secondReply.status(), 200)
    await other.page.waitForFunction(() => window.outboxRowRemoved)
    assert.equal(await storedEntry(page, entry.op), undefined)

    await page.evaluate(() => {
      const transaction = IDBDatabase.prototype.transaction
      IDBDatabase.prototype.transaction = function (names, mode, ...args) {
        const tx = transaction.call(this, names, mode, ...args)
        if (this.name === 'tether-outbox' && names === 'replay' && mode === 'readwrite') {
          tx.addEventListener('complete', () => { window.outboxLeaseReleased = true }, { once: true })
        }
        return tx
      }
    })
    const late = page.waitForResponse(reply => reply.request() === firstRequest)
    first.release(intercepted => intercepted.continue())
    const firstReply = await late
    assert.equal(firstReply.status(), 200)
    assert.deepEqual(await firstReply.json(), await secondReply.json())
    await page.waitForFunction(() => window.outboxLeaseReleased)
    assert.deepEqual(attempts.map(attempt => attempt.op), [entry.op, entry.op])
    assert.equal((await reminders(text)).length, 1)
    assert.equal(await storedEntry(page, entry.op), undefined)
  })

  await t.test('An offline discard stays visible across reload until the server confirms it', async t => {
    const { origin, fault } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info, { width: 320 })
    const now = Date.now()
    await page.clock.setFixedTime(now)
    await observeEntryCommits(page)
    const label = 'Keep this failed reminder until discard is confirmed'
    const entry = { ...pending(route, { text: label, due: now / 1000 + 3600 }, label), state: 'failed', error: 'Earlier rejection' }
    await seedEntries(page, [entry])
    await wake(page)
    fault.set('outbox/discard', 'reject')
    page.once('dialog', dialog => dialog.accept())
    await sheet.getByRole('button', { name: 'Discard: ' + label }).press('Enter')
    const row = sheet.getByRole('listitem').filter({ hasText: label })
    const status = row.getByRole('status').filter({ hasText: 'Discarding…' })
    await status.waitFor()
    assert.equal(await row.getByRole('button').count(), 0)
    assert.ok(await status.evaluate(node => node.scrollWidth <= node.clientWidth))
    await page.locator('button[aria-label^="Reminders"][aria-label$="1 not sent"]').first().waitFor({ state: 'attached' })
    await savedEntry(page, entry.op, { state: 'discarding', attempts: 1, retryAt: now + 30_000 })

    await page.reload()
    await page.setViewportSize({ width: 1280, height: 800 })
    await page.getByRole('button', { name: /^Reminders.*1 not sent$/ }).first().click()
    await status.waitFor()
    assert.equal((await storedEntry(page, entry.op)).state, 'discarding')
    assert.ok(await status.evaluate(node => node.scrollWidth <= node.clientWidth))
    const held = await holdPost(page, 'outbox/discard')
    await page.clock.setFixedTime(now + 30_000)
    await wake(page)
    const request = await held.received
    assert.equal(request.headers()['x-tether-op-created'], String(entry.created))
    assert.deepEqual(request.postDataJSON(), { op: entry.op, path: entry.path, created: entry.created })
    assert.ok(await status.isVisible())
    fault.delete('outbox/discard')
    const reply = page.waitForResponse(response => response.request() === request)
    held.release(intercepted => intercepted.continue())
    assert.deepEqual(await (await reply).json(), { outcome: 'discarded' })
    await row.waitFor({ state: 'detached' })
    assert.equal(await storedEntry(page, entry.op), undefined)
    assert.deepEqual(await reminders(label), [])
  })

  await t.test('A POST that reaches the server before a held discard is reported as already saved', async t => {
    const { origin } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    const label = 'Save before the discard reaches Tether'
    const entry = { ...pending(route, { text: label, due: Date.now() / 1000 + 3600 }, label), state: 'failed' }
    await seedEntries(page, [entry])
    await wake(page)
    const held = await holdPost(page, 'outbox/discard')
    page.once('dialog', dialog => dialog.accept())
    await sheet.getByRole('button', { name: 'Discard: ' + label }).click()
    const request = await held.received
    await sheet.getByText('Discarding…', { exact: true }).waitFor()
    assert.equal((await api(route, { body: entry.body, ...operationHeaders(entry) })).status, 200)
    const reply = page.waitForResponse(response => response.request() === request)
    held.release(intercepted => intercepted.continue())
    assert.deepEqual(await (await reply).json(), { outcome: 'applied' })
    await sheet.getByRole('status').filter({ hasText: 'This change was already saved.' }).waitFor()
    await sheet.getByRole('button', { name: 'Done: ' + label }).waitFor()
    // On a slow runner the saved reminder can render before the outbox row leaves: wait for one row, not a delay.
    // A duplicate that stays still fails here (B1306 follow-up).
    await sheet.getByRole('listitem').filter({ hasText: label }).nth(1).waitFor({ state: 'detached' })
    assert.equal(await sheet.getByRole('listitem').filter({ hasText: label }).count(), 1)
    assert.equal(await storedEntry(page, entry.op), undefined)
    assert.equal((await reminders(label)).length, 1)
  })

  await t.test('Discard retries sign-in and server failures beyond five attempts and shows a definite rejection', async t => {
    const { origin, fault } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    let now = Date.now()
    await page.clock.setFixedTime(now)
    await observeEntryCommits(page)
    const label = 'Retain this row when discard fails'
    const entry = { ...pending(route, { text: label }, label), state: 'failed', discardOnly: true, error: 'Earlier rejection' }
    await seedEntries(page, [entry])
    await wake(page)
    const row = sheet.getByRole('listitem').filter({ hasText: label })
    const discard = row.getByRole('button', { name: 'Discard: ' + label })
    for (const [index, status] of [503, 401, 403, 503, 503, 503].entries()) {
      fault.set('outbox/discard', status)
      if (index === 0) {
        page.once('dialog', dialog => dialog.accept())
        await discard.click()
      } else {
        await page.clock.setFixedTime(now)
        await wake(page)
      }
      const retryAt = now + 30_000 * 2 ** Math.min(index, 3)
      await savedEntry(page, entry.op, { state: 'discarding', attempts: index + 1, retryAt })
      await replayIdle(page)
      now = retryAt
    }
    fault.set('outbox/discard', 400)
    await page.clock.setFixedTime(now)
    await wake(page)
    await row.getByText('Fixture response 400', { exact: true }).waitFor()
    assert.equal(await row.getByRole('button', { name: /^Try again/ }).count(), 0)
    assert.equal((await storedEntry(page, entry.op)).discardOnly, true)
    fault.delete('outbox/discard')
    page.once('dialog', dialog => dialog.accept())
    await discard.click()
    await row.waitFor({ state: 'detached' })
    assert.equal(await storedEntry(page, entry.op), undefined)
  })

  await t.test('Replay shows server expiry and an ahead clock as discard only', async t => {
    const { origin } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    const now = Date.now()
    for (const [code, created, message] of [
      ['clock-ahead', now / 1000 + 7200, clockAheadMessage],
      ['expired', now / 1000 - 7 * 86400, tooOldMessage],
    ]) {
      const label = 'Server refused this operation as ' + code
      const entry = { ...pending(route, { text: label, due: now / 1000 + 3600 }, label), created }
      const reply = await replayEntry(page, entry)
      assert.equal(reply.status(), 409)
      assert.equal((await reply.json()).code, code)
      const discard = sheet.getByRole('button', { name: 'Discard: ' + label })
      await discard.waitFor()
      assert.equal(await sheet.getByRole('button', { name: 'Try again: ' + label }).count(), 0, 'There must be no Try again button')
      const saved = await storedEntry(page, entry.op)
      assert.equal(saved.state, 'failed')
      assert.equal(saved.discardOnly, true)
      assert.equal(saved.error, message)
      assert.equal(saved.created, created)
      const discarded = page.waitForResponse(reply => isPost('outbox/discard')(reply.request()))
      page.once('dialog', dialog => dialog.accept())
      await discard.press('Enter')
      assert.deepEqual(await (await discarded).json(), { outcome: 'discarded' })
      await discard.waitFor({ state: 'detached' })
      await replayIdle(page)
      assert.equal(await storedEntry(page, entry.op), undefined)
      assert.deepEqual(await reminders(label), [])
    }
  })

  await t.test('A slow first send stays hidden in both tabs and only a queued send requests persistence', async t => {
    const { origin, fault, attempts } = await proxy(t, info)
    const { context, page, sheet } = await open(t, browser, origin, info, { width: 320 })
    await page.evaluate(() => {
      window.persistCalls = 0
      navigator.storage.persist = async () => { window.persistCalls++; return false }
    })
    const first = await holdPost(page, route)
    const text = 'Hide the reminder until the first send ends'
    await add(sheet, text)
    const op = (await first.received).headers()['x-tether-op']
    const other = await openSecondPage(context, origin)
    await other.sheet.waitFor()
    await replayIdle(other.page)
    assert.equal(await queued(sheet, text).count(), 0)
    assert.equal(await queued(other.sheet, text).count(), 0)
    assert.equal(attempts.length, 0)
    first.release(request => request.continue())
    await sheet.getByRole('button', { name: 'Done: ' + text }).waitFor()
    assert.equal(await storedEntry(page, op), undefined)
    assert.equal(await page.evaluate(() => window.persistCalls), 0)
    // The persistence check uses the tab with the storage stub.
    await other.page.close()
    fault.set(route, 500)
    await add(sheet, 'Request persistence after a complete 500')
    await queued(sheet, 'Request persistence after a complete 500').waitFor()
    await page.waitForFunction(() => window.persistCalls === 1)
    await add(sheet, 'Reuse the persistence decision')
    await queued(sheet, 'Reuse the persistence decision').waitFor()
    assert.equal(await page.evaluate(() => window.persistCalls), 1)
  })

  await t.test('A clock that falls behind the first-send window does not hide the row', async t => {
    const { origin, attempts } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    const now = Date.now()
    await page.clock.setFixedTime(now)
    const text = 'Replay after the wall clock moves back'
    const entry = { ...pending(route, { text, due: now / 1000 + 3600 }, text), sendingUntil: now + 120_000 }
    assert.equal((await replayEntry(page, entry)).status(), 200)
    await sheet.getByRole('button', { name: 'Done: ' + text }).waitFor()
    assert.deepEqual(attempts.map(attempt => attempt.op), [entry.op])
    assert.equal(await storedEntry(page, entry.op), undefined)
  })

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
      const replay = page.waitForResponse(response => response.url().endsWith('/' + route) && response.status() === 200)
      fault.delete(route)
      if (mode === 500) {
        // A concurrent poll can wake replay before the fixture clears the 500.
        await replayIdle(page)
        const retryAt = (await storedEntry(page, attempts[0].op))?.retryAt
        if (retryAt) await page.clock.setFixedTime(retryAt)
      }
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
    const text = 'A known rejection stays in the form'
    fault.set(route, 400)
    await add(sheet, text)
    await sheet.getByRole('alert').filter({ hasText: 'Fixture response 400' }).waitFor()
    assert.equal(await sheet.getByRole('textbox', { name: 'Remind me to' }).inputValue(), text)
    assert.equal(await storedEntry(page, attempts[0].op), undefined)
    assert.equal(attempts.length, 1)
  })

  await t.test('A failed delete after a first-send 400 reports queued and leaves the row', async t => {
    const { origin, fault, attempts } = await proxy(t, info)
    // The row stays stored. A paused clock keeps the outbox timers from resending it before the count.
    const { page, sheet } = await open(t, browser, origin, info, { paused: true })
    await abortEntryWrites(page, ['delete'])
    fault.set(route, 400)
    await add(sheet, 'Keep the durable row when rejection cleanup fails')
    await sheet.getByRole('status').filter({ hasText: reminderNotice }).waitFor()
    assert.equal(await sheet.getByRole('alert').count(), 0)
    assert.equal(attempts.length, 1)
    assert.equal((await storedEntry(page, attempts[0].op))?.op, attempts[0].op)
  })

  // Review 13: the old pause read the page time in one call and paused 1 s later in another, so a runner that stalled
  // for more than 1 s between them failed with "Cannot fast-forward to the past". The stall is the point of this test.
  await t.test('A paused page clock holds through a stall of more than 1 s after the page loads', async t => {
    const { origin, fault, attempts } = await proxy(t, info)
    const time = Date.now()
    const { page, sheet } = await open(t, browser, origin, info, { paused: true, time })
    await abortEntryWrites(page, ['delete'])
    fault.set(route, 400)
    await add(sheet, 'Hold the clock through a slow runner')
    await sheet.getByRole('status').filter({ hasText: reminderNotice }).waitFor()
    await new Promise(resolve => setTimeout(resolve, 1500)) // The injected stall, where the old two calls were.
    assert.equal(await page.evaluate(() => Date.now()), time)
    await replayIdle(page)
    assert.equal(attempts.length, 1)
    // The outbox timers run only when the test moves the clock: 31 s by hand lets the stored row send once more.
    const resend = page.waitForResponse(response => response.request().headers()['x-tether-op'] === attempts[0].op)
    await page.clock.runFor(31_000)
    assert.equal((await resend).status(), 400)
    await replayIdle(page)
    assert.equal(attempts.length, 2)
    assert.equal(await page.evaluate(() => Date.now()), time + 31_000)
  })

  await t.test('A failed delete after a first-send 200 still confirms the change', async t => {
    const { origin, attempts } = await proxy(t, info)
    let quiet
    // The outbox timers run on real time, even under setFixedTime, and each would resend this row. The clock stays
    // paused until page 1 closes, so only the test's own wake sends while it counts.
    const { context, page, sheet } = await open(t, browser, origin, info, { paused: true, beforeOpen: async page => { quiet = await quietableApi(page) } })
    await abortEntryWrites(page, ['delete'])
    const text = 'Trust the confirmed write when cleanup fails'
    await add(sheet, text)
    await sheet.getByRole('button', { name: 'Add reminder' }).waitFor()
    await sheet.getByRole('button', { name: 'Done: ' + text }).waitFor()
    assert.equal(await sheet.getByRole('status').filter({ hasText: reminderNotice }).count(), 0)
    const op = attempts[0].op
    const entry = await storedEntry(page, op)
    assert.equal(entry?.op, op)
    // Only the replay may reach the server now. The row is still inside its first-send window, so a wake from an
    // earlier reply cannot send it.
    await quiet(op)
    assert.deepEqual(attempts.map(attempt => attempt.op), [op])
    await page.clock.setFixedTime(entry.sendingUntil + 1)
    const failedCleanup = page.waitForResponse(response => response.request().headers()['x-tether-op'] === op)
    await wake(page)
    assert.equal((await failedCleanup).status(), 200)
    await replayIdle(page)
    const stored = await storedEntry(page, op)
    assert.equal(stored?.op, op)
    assert.equal(stored.sendingUntil, undefined)
    assert.deepEqual(attempts.map(attempt => attempt.op), [op, op])
    await page.close()
    await context.clock.resume()
    const other = await context.newPage()
    other.setDefaultTimeout(15000)
    await other.clock.setFixedTime(entry.sendingUntil + 1)
    const replay = other.waitForResponse(response => response.request().headers()['x-tether-op'] === op)
    await other.goto(origin + '/chat/?go=reminders')
    assert.equal((await replay).status(), 200)
    await replayIdle(other)
    assert.equal(await storedEntry(other, op), undefined)
    assert.deepEqual(attempts.map(attempt => attempt.op), [op, op, op])
    assert.equal((await reminders(text)).length, 1)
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

  for (const [direction, days] of [['ahead', 8], ['behind', -8]]) {
    await t.test(`A fresh queued row replays before any reply after the clock jumps ${direction}`, async t => {
      const { origin, offline, attempts } = await proxy(t, info)
      const { page, sheet } = await open(t, browser, origin, info, {
        beforeOpen: page => holdOtherApi(t, page, [route], { initialListing: true }),
      })
      const label = 'Replay before a new clock sample: ' + direction
      offline(true)
      const first = page.waitForRequest(isPost(route))
      await add(sheet, label)
      await queued(sheet, label).waitFor()
      await replayIdle(page)
      const original = await first
      const op = original.headers()['x-tether-op']
      const created = original.headers()['x-tether-op-created']
      assert.equal((await storedEntry(page, op)).created, Number(created))

      await page.clock.setFixedTime(Date.now() + days * day)
      const replies = []
      page.on('response', reply => {
        if (reply.request().headers()['x-tether-op'] === op) replies.push(reply)
      })
      offline(false)
      await wake(page)
      const row = sheet.getByRole('listitem').filter({ hasText: label })
      // A replay can finish by either removing the pending status or replacing it with a failure.
      await row.getByText('Not sent yet', { exact: true }).waitFor({ state: 'detached' })
      assert.equal(replies.length, 1, 'Replay must POST the original operation before another API reply')
      assert.equal(replies[0].status(), 200, await replies[0].text())
      assert.deepEqual(replies[0].request().postDataJSON(), original.postDataJSON())
      assert.equal(replies[0].request().headers()['x-tether-op-created'], created)
      assert.equal(attempts.filter(attempt => attempt.op === op && !attempt.mode).length, 1)
      assert.equal(await storedEntry(page, op), undefined)
      assert.equal((await reminders(label)).length, 1)
    })
  }

  await t.test('An offline row created three hours ahead without a clock sample can only be discarded', async t => {
    const { origin, offline } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    const label = 'Queued with no sample and the clock ahead'
    const release = await withoutClockSample(t, page, 3 * hour)
    offline(true)
    const first = page.waitForRequest(isPost(route))
    await add(sheet, label)
    await queued(sheet, label).waitFor()
    await replayIdle(page)
    const request = await first
    const op = request.headers()['x-tether-op']
    const created = request.headers()['x-tether-op-created']
    assert.equal(await page.evaluate(() => localStorage.getItem('tether.server-clock-offset')), null)
    assert.ok(Number(created) * 1000 - Date.now() > 2 * hour)

    offline(false)
    const replayed = page.waitForResponse(reply => reply.request().headers()['x-tether-op'] === op)
    await wake(page)
    const refusal = await replayed
    assert.equal(refusal.status(), 409)
    assert.equal((await refusal.json()).code, 'clock-ahead')
    assert.equal(refusal.request().headers()['x-tether-op-created'], created)
    const row = sheet.getByRole('listitem').filter({ hasText: label })
    const discard = row.getByRole('button', { name: 'Discard: ' + label })
    await discard.waitFor()
    assert.equal((await storedEntry(page, op)).discardOnly, true, 'A clock-ahead refusal must be discard only')
    assert.equal((await storedEntry(page, op)).created, Number(created))
    assert.equal(await row.getByRole('status').textContent(), clockAheadMessage)
    assert.equal(await row.getByRole('button', { name: /^Try again/ }).count(), 0)
    const discarded = page.waitForResponse(reply => isPost('outbox/discard')(reply.request()))
    page.once('dialog', dialog => dialog.accept())
    await discard.press('Enter')
    assert.deepEqual(await (await discarded).json(), { outcome: 'discarded' })
    assert.equal((await discarded).request().postDataJSON().created, Number(created))
    await row.waitFor({ state: 'detached' })
    assert.equal(await storedEntry(page, op), undefined)
    assert.deepEqual(await reminders(label), [])
    release()
  })

  for (const [code, skew] of [['clock-ahead', 3 * hour], ['expired', -8 * day]]) {
    await t.test(`First Add corrects the ${code} refusal and keeps the reminder draft`, async t => {
      const { origin } = await proxy(t, info)
      const { page, sheet } = await open(t, browser, origin, info)
      const label = 'Keep the form after ' + code
      const release = await withoutClockSample(t, page, skew)
      const first = page.waitForResponse(reply => isPost(route)(reply.request()))
      await add(sheet, label)
      const refusal = await first
      assert.equal(refusal.status(), 409)
      assert.equal((await refusal.json()).code, code)
      await sheet.getByRole('alert').waitFor()
      assert.equal(await sheet.getByRole('alert').textContent(), formClockMessage)
      assert.equal(await sheet.getByRole('textbox', { name: 'Remind me to' }).inputValue(), label)
      assert.equal(await sheet.getByRole('textbox', { name: /^When/ }).inputValue(), 'in 2 h')
      assert.equal(await storedEntry(page, refusal.request().headers()['x-tether-op']), undefined)
      const second = page.waitForResponse(reply => isPost(route)(reply.request()))
      await sheet.getByRole('button', { name: 'Add reminder' }).click()
      const accepted = await second
      assert.equal(accepted.status(), 200, await accepted.text())
      const request = accepted.request()
      const now = Date.parse(accepted.headers().date) / 1000
      assert.notEqual(request.headers()['x-tether-op'], refusal.request().headers()['x-tether-op'])
      assert.ok(Math.abs(Number(request.headers()['x-tether-op-created']) - now) < 5)
      assert.ok(Math.abs((await accepted.json()).reminder.due - now - 7200) < 5)
      assert.equal((await reminders(label)).length, 1)
      release()
    })
  }

  for (const [name, seconds] of [['typed in 2 h', 7200], ['In 1 h quick pick', 3600]]) {
    await t.test(`A reminder set with ${name} uses server time on a device three hours ahead`, async t => {
      const { origin } = await proxy(t, info)
      const { page, sheet } = await open(t, browser, origin, info, { time: Date.now() + 3 * hour })
      assert.ok(Number(await page.evaluate(() => localStorage.getItem('tether.server-clock-offset'))) < -2 * hour)
      const label = 'Correct relative due: ' + name
      const replied = page.waitForResponse(reply => isPost(route)(reply.request()))
      if (seconds === 7200) await add(sheet, label)
      else {
        await sheet.getByRole('textbox', { name: 'Remind me to' }).fill(label)
        await sheet.getByRole('button', { name: 'In 1 h', exact: true }).click()
        await sheet.getByRole('button', { name: 'Add reminder' }).click()
      }
      const reply = await replied
      assert.equal(reply.status(), 200, await reply.text())
      const now = Date.parse(reply.headers().date) / 1000
      const { reminder } = await reply.json()
      assert.ok(Math.abs(reminder.due - now - seconds) < 5, `Due in ${reminder.due - now} s, expected ${seconds} s`)
      assert.equal((await reminders(label)).length, 1)
    })
  }

  await t.test('A wall-clock preview after a clock jump corrects the time before Add', async t => {
    const { origin } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info, {
      beforeOpen: page => holdOtherApi(t, page, ['reminders/resolve', route], { initialListing: true }),
    })
    const listing = await (await api('reminders')).json()
    const due = Math.floor((listing.now + 3600) / 60) * 60
    const when = new Date((due + listing.now_local.offset) * 1000).toISOString().slice(11, 16)
    const label = 'Use the preview clock sample'
    await page.clock.setSystemTime(Date.now() + 3 * hour)
    const previewed = page.waitForResponse(reply => isPost('reminders/resolve')(reply.request()))
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill(label)
    await sheet.getByRole('textbox', { name: /^When/ }).fill(when)
    const preview = await previewed
    assert.equal((await preview.json()).due, due)
    await sheet.getByText('Checking time…', { exact: true }).waitFor({ state: 'detached' })
    const addButton = sheet.getByRole('button', { name: 'Add reminder' })
    assert.equal(await addButton.isEnabled(), true, 'The dated wall-clock preview must make Add available')
    const replied = page.waitForResponse(reply => isPost(route)(reply.request()))
    await addButton.click()
    const reply = await Promise.race([
      replied,
      sheet.getByText('That time has passed.', { exact: true }).waitFor().then(() => null),
    ])
    assert.ok(reply, 'Add must POST the previewed time instead of classifying it as past')
    assert.equal(reply.status(), 200, await reply.text())
    assert.equal((await reply.json()).reminder.due, due)
    assert.ok(Math.abs(Number(reply.request().headers()['x-tether-op-created']) * 1000 - Date.parse(reply.headers().date)) < 5000)
    assert.equal((await reminders(label)).length, 1)
  })

  await t.test('An offline reminder replays in server time after the device clock jumps ahead', async t => {
    const { origin, offline } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info, { time: Date.now() + 3 * hour })
    const label = 'Replay after the device clock jumps ahead'
    offline(true)
    const first = page.waitForRequest(isPost(route))
    await add(sheet, label)
    await queued(sheet, label).waitFor()
    await replayIdle(page)
    const original = await first
    const op = original.headers()['x-tether-op']
    const created = original.headers()['x-tether-op-created']

    await page.clock.setSystemTime(Date.now() + 8 * day)
    const replies = []
    page.on('response', response => { if (response.request().headers()['x-tether-op'] === op) replies.push(response) })
    offline(false)
    // The refresh supplies a new clock sample before its API success event wakes replay.
    await page.evaluate(() => window.dispatchEvent(new Event('tether-reminders-changed')))
    await sheet.getByRole('button', { name: 'Done: ' + label }).or(sheet.getByRole('button', { name: 'Discard: ' + label })).waitFor()
    assert.equal(replies.length, 1, (await storedEntry(page, op))?.error)
    const [response] = replies
    assert.equal(response.status(), 200, await response.text())
    assert.equal(response.request().headers()['x-tether-op-created'], created)
    assert.equal(response.request().postDataJSON().created, Number(created))
    assert.ok(Math.abs(Number(created) * 1000 - Date.parse(response.headers().date)) < 5000)
    assert.equal(await storedEntry(page, op), undefined)
  })

  await t.test('The server clock offset survives a reload before any API reply', async t => {
    const { origin } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info, { time: Date.now() + 3 * hour })
    await page.route('**/mobile/api/**', request => request.abort())
    await page.evaluate(() => {
      const url = new URL(location.href)
      url.searchParams.set('go', 'reminders')
      history.replaceState(history.state, '', url)
    })
    await page.reload()
    await sheet.getByText('Not up to date: Tether cannot reach the server.', { exact: true }).waitFor()
    const first = page.waitForRequest(isPost(route))
    const label = 'Save after a cold offline reload'
    const before = Date.now()
    await add(sheet, label)
    await queued(sheet, label).waitFor()
    const request = await first
    const entry = await storedEntry(page, request.headers()['x-tether-op'])
    assert.ok(entry.created * 1000 >= before - 5000 && entry.created * 1000 <= Date.now() + 5000)
    assert.equal(request.headers()['x-tether-op-created'], String(entry.created))
    assert.equal(entry.body.created, entry.created)
  })

  await t.test('A saved reminder uses wall time when the page clock falls behind', async t => {
    const { origin, fault } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    const text = 'Queue after the device resumes'
    await observeEntryCommits(page)
    await page.evaluate(() => {
      Object.defineProperty(performance, 'timeOrigin', { value: performance.timeOrigin - 8 * 86400_000 })
    })
    const before = Date.now()
    fault.set(route, 'reject')
    await add(sheet, text)
    await queued(sheet, text).waitFor()
    const entry = await page.evaluate(() => window.outboxCommits[0])
    assert.ok(entry.created * 1000 >= before - 5000 && entry.created * 1000 <= Date.now() + 5000)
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
    assert.equal(attempts.filter(attempt => attempt.route === 'reminders/done' && !attempt.mode).length, 2)
    assert.equal(attempts.filter(attempt => attempt.route === 'outbox/discard').length, 1)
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
      const addSheet = await backlogForm(page)
      await addSheet.getByRole('textbox', { name: 'Item' }).fill(text)
      await addSheet.getByRole('textbox', { name: /Details/ }).fill('Keep this detail')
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

  // Reminders has `few` waiting and `many` failed, Backlog the reverse. 10 and 100 pass the cap; [1, 10] caps one chip only.
  for (const [few, many] of [[1, 2], [1, 10], [10, 10], [100, 100]]) {
    await t.test(`The desktop rail shows ${few} and ${many} outbox entries without covering the icon`, async t => {
      const { origin } = await proxy(t, info)
      const { page } = await open(t, browser, origin, info, { chat: true })
      const now = Date.now()
      const counts = [['Reminders', route, few, many], ['Backlog', 'projects/backlog-add', many, few]]
      const entries = []
      for (const [, path, pending, failed] of counts) {
        for (const [state, count] of [['pending', pending], ['failed', failed]]) {
          for (let i = 0; i < count; i++) {
            // A retry time past the 4 min backoff limit counts as a clock error and sends at once. Keep the rows waiting.
            entries.push({ op: randomUUID(), path, body: {}, label: path, state, created: now / 1000, attempts: 1, retryAt: now + 180_000 })
          }
        }
      }
      await seedEntries(page, entries)
      await wake(page)
      const chip = (mark, count) => mark === '!' ? '!' + (count > 9 ? '9+' : count) : count > 9 ? '9+' : '+' + count
      for (const [name, , pending, failed] of counts) {
        const button = page.getByRole('navigation', { name: 'Tether' }).getByRole('button', { name: new RegExp(`^${name}.*, ${pending} waiting, ${failed} not sent$`) })
        const waiting = button.locator('.desktop-rail-waiting')
        const notSent = button.locator('.desktop-rail-failed')
        // The name and the counts come from the same render.
        await button.waitFor()
        assert.equal(await waiting.textContent(), chip('+', pending))
        assert.equal(await notSent.textContent(), chip('!', failed))
        const box = locator => locator.evaluate(node => node.getBoundingClientRect().toJSON())
        const [frame, icon, label, ...chips] = await Promise.all([button, button.locator('svg'), button.locator('.desktop-rail-label'), waiting, notSent].map(box))
        for (const part of chips) {
          assert.ok(part.right <= icon.left, `${name}: a count ends at ${part.right}, the icon starts at ${icon.left}`)
          assert.ok(part.left >= frame.left, `${name}: a count starts at ${part.left}, the button at ${frame.left}`)
          assert.ok(part.bottom <= label.top, `${name}: a count ends at ${part.bottom}, the label starts at ${label.top}`)
        }
      }
    })
  }

  await t.test('Home can discard a failed change and act on the due reminder again', async t => {
    const { origin, fault } = await proxy(t, info)
    const text = 'Review the due reminder on Home'
    const created = Date.now() / 1000 - 60
    const response = await api(route, { body: { text, created, due: created + 10 }, ...operationHeaders({ op: randomUUID(), created }) })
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

  await t.test('A clock rollback makes both pending and discarding backoffs due on the next wake', async t => {
    const { origin, attempts } = await proxy(t, info)
    const { page } = await open(t, browser, origin, info)
    const release = await holdOtherApi(t, page, [route, 'outbox/discard'])
    const now = Date.now()
    const entries = ['pending', 'discarding'].map(state => {
      const label = 'Wake after clock rollback: ' + state
      const entry = pending(route, { text: label, due: now / 1000 + 3600 }, label)
      return { ...entry, state, attempts: 1, retryAt: now + 30_000 }
    })
    await seedEntries(page, entries)
    await page.clock.setFixedTime(now - 8 * day)
    await page.evaluate(() => {
      const request = navigator.locks.request.bind(navigator.locks)
      navigator.locks.request = (name, options, run) => request(name, options, async lock => {
        await run(lock)
        if (name === 'tether-outbox' && lock) window.outboxReplayDone = true
      })
    })
    await wake(page)
    await page.waitForFunction(() => window.outboxReplayDone)
    assert.deepEqual(attempts.map(attempt => attempt.route), ['outbox/discard', route],
      'An out-of-range retryAt must allow both discard and send on the next wake')
    for (const entry of entries) assert.equal(await storedEntry(page, entry.op), undefined)
    assert.equal((await reminders(entries[0].label)).length, 1)
    assert.deepEqual(await reminders(entries[1].label), [])
    release()
  })

  await t.test('A clock rollback lets a new page take the closed page’s fallback lease', async t => {
    const { origin, attempts } = await proxy(t, info)
    const { context, page } = await open(t, browser, origin, info, { fallback: true })
    const now = Date.now()
    await page.clock.setFixedTime(now)
    const label = 'Replay from a closed page after a clock rollback'
    const entry = pending(route, { text: label, due: now / 1000 + 3600 }, label)
    await page.evaluate(() => {
      const fetch = window.fetch.bind(window)
      window.fetch = (url, init) => {
        if (url !== '/mobile/api/reminders/add') return fetch(url, init)
        window.heldOutboxOp = init.headers['X-Tether-Op']
        return new Promise(() => {})
      }
    })
    await seedEntries(page, [entry])
    await wake(page)
    await page.waitForFunction(op => window.heldOutboxOp === op, entry.op)
    await page.close()
    const other = await openSecondPage(context, origin, {
      fixedTime: now - 8 * day,
      beforeOpen: tab => tab.addInitScript(() => {
        const transaction = IDBDatabase.prototype.transaction
        const put = IDBObjectStore.prototype.put
        const renewed = new WeakSet()
        IDBObjectStore.prototype.put = function (...args) {
          if (this.name === 'replay') renewed.add(this.transaction)
          return put.apply(this, args)
        }
        IDBDatabase.prototype.transaction = function (names, mode, ...args) {
          const tx = transaction.call(this, names, mode, ...args)
          if (this.name === 'tether-outbox' && names === 'replay' && mode === 'readwrite') {
            // An acquisition refusal or the release ends the replay attempt.
            tx.addEventListener('complete', () => { if (!renewed.has(tx)) window.outboxReplayDone = true })
          }
          return tx
        }
      }),
    })
    await other.page.waitForFunction(() => window.outboxReplayDone)
    assert.deepEqual(attempts.map(attempt => attempt.op), [entry.op], 'The new page must take a lease beyond the 60 s window')
    assert.equal(await storedEntry(other.page, entry.op), undefined)
    assert.equal((await reminders(label)).length, 1)
  })

  await t.test('A queued wall pick replays in a second page while the origin stays open', async t => {
    const { origin } = await proxy(t, info)
    const { context, page, sheet } = await open(t, browser, origin, info)
    await holdOtherApi(t, page, [route, 'reminders/resolve'])
    await page.route('**/' + route, request => request.abort('internetdisconnected'))
    const text = 'Send the wall pick from another page'
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill(text)
    await sheet.getByRole('button', { name: 'Tomorrow 10:00', exact: true }).click()
    const failed = page.waitForEvent('requestfailed', isPost(route))
    await sheet.getByRole('button', { name: 'Add reminder' }).click()
    const first = await failed
    await queued(sheet, text).waitFor()
    await replayIdle(page)

    const op = first.headers()['x-tether-op']
    let replayed
    const other = await openSecondPage(context, origin, {
      beforeOpen: otherPage => {
        replayed = otherPage.waitForResponse(response => response.request().headers()['x-tether-op'] === op)
      },
    })
    await wake(other.page)
    const response = await replayed
    assert.equal(response.status(), 200)
    const sent = response.request()
    assert.equal(sent.headers()['x-tether-pick-age'], undefined)
    assert.equal(sent.postData(), first.postData())
    const { when, zone, pick, picked_at } = sent.postDataJSON()
    assert.match(when, /^\d{4}-\d\d-\d\dT10:00:00$/)
    assert.ok(zone)
    assert.equal(pick, undefined)
    assert.equal(picked_at, undefined)
    await replayIdle(other.page)
    assert.equal(await storedEntry(other.page, op), undefined)
    assert.equal(page.isClosed(), false)
  })

  await t.test('A queued quick pick keeps its replay page until that page closes', async t => {
    const { origin } = await proxy(t, info)
    const { context, page, sheet } = await open(t, browser, origin, info)
    await holdOtherApi(t, page, [route])
    let offline = true
    await page.route('**/' + route, request => offline ? request.abort('internetdisconnected') : request.continue())

    const queuePick = async text => {
      await sheet.getByRole('textbox', { name: 'Remind me to' }).fill(text)
      await sheet.getByRole('button', { name: 'In 1 h', exact: true }).click()
      const failed = page.waitForEvent('requestfailed', isPost(route))
      await sheet.getByRole('button', { name: 'Add reminder' }).click()
      const request = await failed
      await queued(sheet, text).waitFor()
      await replayIdle(page)
      return request
    }

    const first = await queuePick('Send the pick from the page that clicked')
    const op = first.headers()['x-tether-op']
    const queuedPick = await storedEntry(page, op)
    assert.equal(queuedPick.attempts, 0)
    const next = pending(route, { text: 'Send the later reminder', due: queuedPick.created + 3600 }, 'Send the later reminder')
    next.created = queuedPick.created + 1
    const sentByOther = []
    const other = await openSecondPage(context, origin, {
      beforeOpen: async otherPage => {
        otherPage.on('request', request => {
          if (isPost(route)(request)) sentByOther.push(request)
        })
        await holdOtherApi(t, otherPage, [route])
      },
    })
    assert.equal((await replayEntry(other.page, next)).status(), 200)
    assert.deepEqual(sentByOther.map(request => request.headers()['x-tether-op']), [next.op])
    assert.deepEqual(await storedEntry(other.page, op), queuedPick)

    offline = false
    const fromOrigin = page.waitForResponse(response => response.request().headers()['x-tether-op'] === op)
    await wake(page)
    const sent = await fromOrigin
    assert.equal(sent.status(), 200)
    assert.match(sent.request().headers()['x-tether-pick-age'], /^[0-9]+$/)
    assert.equal(sent.request().postData(), first.postData())
    await replayIdle(page)
    assert.equal(await storedEntry(page, op), undefined)

    offline = true
    const last = await queuePick('Send the pick after its page closes')
    const lastOp = last.headers()['x-tether-op']
    const { click: { session } } = await storedEntry(page, lastOp)
    const afterClose = other.page.waitForResponse(response => response.request().headers()['x-tether-op'] === lastOp)
    await page.close()
    // Wait for Chromium to release the closed page's lock before waking replay.
    await other.page.evaluate(session => navigator.locks.request('tether-pick-session-' + session,
      { signal: AbortSignal.timeout(5000) }, () => {}), session)
    await wake(other.page)
    const delivered = await afterClose
    assert.equal(delivered.status(), 200)
    assert.equal(delivered.request().headers()['x-tether-pick-age'], undefined)
    assert.equal(delivered.request().postData(), last.postData())
    await replayIdle(other.page)
    assert.equal(await storedEntry(other.page, lastOp), undefined)
  })

  for (const [otherLocks, skew, heartbeat, width] of [
    [true, 5 * 60_000, 60_000, 320],
    [false, -5 * 60_000, -4 * 60_000, 1280],
  ]) {
    const clock = skew > 0 ? 'ahead' : 'behind'
    await t.test(`An elapsed pick stays with its no-lock origin when the clock is ${clock}`, async t => {
      const { origin } = await proxy(t, info)
      const discard = 'outbox/discard'
      const withoutLocks = () => Object.defineProperty(navigator, 'locks', { value: undefined })
      const { context, page, sheet } = await open(t, browser, origin, info, {
        width,
        beforeOpen: async page => {
          await page.addInitScript(withoutLocks)
          await holdOtherApi(t, page, [route], { initialListing: true })
        },
      })
      // After the initial list, no other reply can correct the origin's changed wall clock.
      await page.evaluate(skew => {
        const now = Date.now
        Date.now = () => now() + skew
      }, skew)

      const receivedAt = new Map()
      const answerAdd = request => {
        const body = request.request().postDataJSON()
        if (body.pick !== 'in 1 hour') return request.continue()
        const headers = request.request().headers()
        const received = Date.now() / 1000
        receivedAt.set(headers['x-tether-op'], received)
        const age = headers['x-tether-pick-age']
        // server/reminders.py _pick_due and op_log.client_created.
        const keep = 7 * day / 1000
        const maxAge = 6.5 * day
        const valid = !('due' in body) && !('when' in body) && Number.isFinite(body.picked_at) && (age === undefined
          ? body.picked_at >= received - keep && body.picked_at <= received + 60
          : /^[0-9]+$/.test(age) && Number(age) <= maxAge)
        if (!valid) return request.fulfill({ status: 400, json: { error: 'Pick a time again.' } })
        const click = age === undefined ? body.picked_at : received - Number(age) / 1000
        return request.fulfill({ json: { reminder: { id: 'R1', due: click + 3600 } } })
      }

      let offline = true
      let loseReply = false
      await page.route('**/' + route, async request => {
        if (loseReply) {
          const saved = await request.fetch()
          assert.equal(saved.status(), 200, await saved.text())
          return request.abort('internetdisconnected')
        }
        return offline ? request.abort('internetdisconnected') : answerAdd(request)
      })
      const queuePick = async text => {
        await sheet.getByRole('textbox', { name: 'Remind me to' }).fill(text)
        const before = Date.now() / 1000
        await sheet.getByRole('button', { name: 'In 1 h', exact: true }).click()
        const after = Date.now() / 1000
        const failed = page.waitForEvent('requestfailed', isPost(route))
        await sheet.getByRole('button', { name: 'Add reminder' }).click()
        const first = await failed
        await queued(sheet, text).waitFor()
        return { first, before, after, entry: await storedEntry(page, first.headers()['x-tether-op']) }
      }

      const sentByOther = []
      const other = await openSecondPage(context, origin, {
        beforeOpen: async tab => {
          if (!otherLocks) {
            await tab.addInitScript(withoutLocks)
            await tab.addInitScript(() => {
              // Record the lease release after a row commits so the origin can wake without racing it.
              window.outboxCompletedReplays = new Set()
              let lastSent
              const remove = IDBObjectStore.prototype.delete
              IDBObjectStore.prototype.delete = function (key) {
                if (this.name === 'entries' && this.transaction.db.name === 'tether-outbox') {
                  this.transaction.addEventListener('complete', () => { lastSent = key })
                } else if (this.name === 'replay' && key === 'replay') {
                  this.transaction.addEventListener('complete', () => window.outboxCompletedReplays.add(lastSent))
                }
                return remove.call(this, key)
              }
            })
          }
          await holdOtherApi(t, tab, [route, discard])
          await tab.route('**/' + route, request => {
            sentByOther.push(request.request().headers()['x-tether-op'])
            return answerAdd(request)
          })
        },
      })
      assert.equal(await other.page.evaluate(() => !!navigator.locks), otherLocks)
      const text = 'Send this elapsed pick from the origin'
      const { first, before, after, entry } = await queuePick(text)
      assert.ok(Math.abs(first.postDataJSON().picked_at - before - skew / 1000) < 5, 'the body keeps the skewed clock')
      await page.evaluate(({ session, heartbeat }) => new Promise((resolve, reject) => {
        const opening = indexedDB.open('tether-outbox')
        opening.onerror = () => reject(opening.error)
        opening.onsuccess = () => {
          const db = opening.result
          const tx = db.transaction('replay', 'readwrite')
          tx.onabort = () => { db.close(); reject(tx.error) }
          tx.oncomplete = () => { db.close(); resolve() }
          // Use the shared test clock as seen by the unskewed tab.
          tx.objectStore('replay').put(new Date().getTime() + heartbeat, 'pick-session:' + session)
        }
      }), { session: entry.click.session, heartbeat })

      const replayLaterRow = async (pick, label) => {
        const next = pending(route, { text: label, due: Date.now() / 1000 + 7200 }, label)
        next.created = pick.created + 1
        await seedEntries(other.page, [next])
        const response = other.page.waitForResponse(reply => reply.request().headers()['x-tether-op'] === next.op)
        await wake(other.page)
        const reply = await response
        assert.equal(reply.status(), 200, await reply.text())
        if (otherLocks) await replayIdle(other.page)
        else await other.page.waitForFunction(op => window.outboxCompletedReplays.has(op), next.op)
        return next.op
      }

      const later = await replayLaterRow(entry, 'Send the row behind the live origin: ' + clock)
      assert.deepEqual(sentByOther, [later], 'the other page only sends the unrelated row')
      assert.deepEqual(await storedEntry(other.page, entry.op), entry, 'the other page leaves attempt state intact')
      assert.equal(entry.click.originOnly, true)
      assert.equal('originOnly' in first.postDataJSON(), false)
      const waiting = 'Waiting for the tab where you added it. Open that tab, or discard this and add it again.'
      const waitingList = other.sheet.getByRole('list', { name: 'Reminders saved on this device' })
      const waitingRow = label => waitingList.getByRole('listitem').filter({ hasText: label })
      const row = waitingRow(text)
      const status = row.getByRole('status').getByText(waiting, { exact: true })
      await status.waitFor()
      assert.ok(await status.evaluate(node => node.scrollWidth <= node.clientWidth), 'the waiting text fits')
      assert.deepEqual(await row.getByRole('button').allTextContents(), ['Discard'])
      await queued(sheet, text).waitFor()

      offline = false
      const fromOrigin = page.waitForResponse(reply => reply.request().headers()['x-tether-op'] === entry.op)
      await wake(page)
      const saved = await fromOrigin
      assert.equal(saved.status(), 200, await saved.text())
      const sent = saved.request()
      assert.equal(sent.postData(), first.postData())
      const age = sent.headers()['x-tether-pick-age']
      assert.match(age, /^[0-9]+$/)
      const { reminder: { due } } = await saved.json()
      assert.equal(due, receivedAt.get(entry.op) - Number(age) / 1000 + 3600)
      assert.ok(due >= before + 3599 && due <= after + 3601, 'due is one hour after the click')
      await row.waitFor({ state: 'detached' })

      offline = true
      loseReply = !otherLocks
      const lastText = 'Keep the pick queued after its origin closes'
      const { entry: last } = await queuePick(lastText)
      await waitingRow(lastText).getByText(waiting, { exact: true }).waitFor()
      if (otherLocks) {
        const afterReload = []
        page.on('request', request => {
          if (isPost(route)(request)) afterReload.push(request.headers()['x-tether-op'])
        })
        // The app consumes the Reminders deep link, so pass it again on this new document.
        const reopen = new URL(page.url())
        reopen.searchParams.set('go', 'reminders')
        await page.goto(reopen.href)
        await sheet.getByRole('listitem').filter({ hasText: lastText }).getByText(waiting, { exact: true }).waitFor()
        assert.deepEqual(afterReload, [], 'the reloaded page does not send the pick')
      }
      await page.close()
      const afterClose = await replayLaterRow(last, 'Send the row behind the closed origin: ' + clock)
      assert.deepEqual(sentByOther, [later, afterClose], 'closing the origin does not let another page send its pick')
      assert.deepEqual(await storedEntry(other.page, last.op), last)

      const button = waitingRow(lastText).getByRole('button', { name: 'Discard: ' + lastText })
      other.page.once('dialog', dialog => dialog.dismiss())
      await button.press('Enter')
      await button.waitFor()
      other.page.once('dialog', dialog => dialog.accept())
      const discarded = other.page.waitForResponse(reply => isPost(discard)(reply.request()))
      await button.press('Enter')
      const reply = await discarded
      assert.equal(reply.status(), 200, await reply.text())
      assert.deepEqual(reply.request().postDataJSON(), { op: last.op, path: route, created: last.created })
      assert.equal((await reply.json()).outcome, loseReply ? 'applied' : 'discarded')
      await waitingRow(lastText).waitFor({ state: 'detached' })
      if (loseReply) await other.sheet.getByText('This change was already saved.', { exact: true }).waitFor()
      assert.equal(await other.sheet.getByRole('button', { name: 'Close', exact: true }).evaluate(node => node === document.activeElement), true)
    })
  }

  await t.test('Two pages without Web Locks use one replayer', async t => {
    const { origin, fault, attempts } = await proxy(t, info)
    const { context, page, sheet } = await open(t, browser, origin, info, {
      fallback: true,
      // Share one wall clock so this test isolates lease contention from clock skew.
      beforeOpen: page => page.clock.setFixedTime(Date.now()),
    })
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

  for (const interrupted of ['held reply', 'failed claim']) {
    await t.test(`A page that lost the lease after a ${interrupted} cannot send the next row`, async t => {
      const { origin } = await proxy(t, info)
      const { context, page } = await open(t, browser, origin, info, { fallback: true })
      const other = await openSecondPage(context, origin)
      const now = Date.now()
      await page.clock.setFixedTime(now)
      const due = now / 1000 + 3600
      const firstLabel = `First lease row after a ${interrupted}`
      const nextLabel = `Next lease row after a ${interrupted}`
      const first = pending(route, { text: firstLabel, due }, firstLabel)
      const next = pending(route, { text: nextLabel, due }, nextLabel)
      next.created = first.created + 1
      if (interrupted === 'failed claim') first.sendingUntil = now - 1
      const sentByFirstPage = []
      page.on('request', request => {
        const op = request.headers()['x-tether-op']
        if (op) sentByFirstPage.push(op)
      })
      await other.page.route('**/' + route, request => request.request().headers()['x-tether-op'] === next.op
        ? request.fulfill({ status: 409, json: { error: 'The second page failed this row' } })
        : request.continue())
      await seedEntries(page, [first, next])
      await pauseReplayOutcome(page)
      const held = interrupted === 'held reply' ? await holdPost(page, route) : undefined
      await wake(page)
      if (held) assert.equal((await held.received).headers()['x-tether-op'], first.op)
      else await page.waitForFunction(() => !!window.resumeOutboxOpen)

      await other.page.evaluate(now => { Date.now = () => now }, now + 61_000)
      await wake(other.page)
      await other.sheet.getByRole('button', { name: 'Done: ' + first.label }).waitFor()
      await other.sheet.getByRole('button', { name: 'Try again: ' + next.label }).waitFor()
      const outcome = await storedEntry(other.page, next.op)
      assert.equal(outcome?.state, 'failed')
      assert.equal(outcome?.error, 'The second page failed this row')
      if (held) {
        held.release(request => request.continue())
        await page.waitForFunction(() => !!window.resumeOutboxOpen)
      }
      await page.evaluate(() => window.resumeOutboxOpen())
      await page.waitForFunction(() => window.outboxReplayDone)
      assert.deepEqual(sentByFirstPage, held ? [first.op] : [])
      assert.deepEqual(await storedEntry(page, next.op), outcome)
    })
  }

  for (const outcome of [500, 200, 'server expiry']) {
    await t.test(`An expired lease cannot apply a stale ${outcome} replay outcome`, async t => {
      const { origin, fault, attempts } = await proxy(t, info)
      const { context, page } = await open(t, browser, origin, info, { fallback: true })
      const other = await openSecondPage(context, origin)
      const now = Date.now()
      await page.clock.setFixedTime(now)
      const text = `Apply only the new owner after ${outcome}`
      const entry = pending(route, { text, due: now / 1000 + 3600 }, text)
      if (outcome === 'server expiry') entry.created = now / 1000 - 7 * 86400
      await seedEntries(page, [entry])
      await pauseReplayOutcome(page)
      const first = await holdPost(page, route)
      await wake(page)
      const request = await first.received
      assert.equal(request.headers()['x-tether-op'], entry.op)
      if (outcome === 'server expiry') {
        const replayed = page.waitForResponse(reply => reply.request() === request)
        first.release(held => held.continue())
        const refusal = await replayed
        assert.equal(refusal.status(), 409)
        assert.equal((await refusal.json()).code, 'expired')
      } else {
        first.release(held => held.fulfill({ status: outcome, json: outcome === 500
          ? { error: 'Stale first owner' } : { reminder: { id: 'R999999999' } } }))
      }
      await page.waitForFunction(() => !!window.resumeOutboxOpen)
      // A held open adds no time to the lease. Model another tab observing its expiry.
      await other.page.evaluate(now => { Date.now = () => now }, now + 61_000)
      if (outcome === 200) fault.set(route, 409)
      await wake(other.page)
      if (outcome === 'server expiry') {
        const discard = other.sheet.getByRole('button', { name: 'Discard: ' + text })
        await discard.waitFor()
        assert.equal((await storedEntry(other.page, entry.op)).error, tooOldMessage)
        other.page.once('dialog', dialog => dialog.accept())
        await discard.press('Enter')
        await other.sheet.getByRole('listitem').filter({ hasText: text }).waitFor({ state: 'detached' })
      } else if (outcome === 200) {
        await other.sheet.getByRole('button', { name: 'Try again: ' + text }).waitFor()
      } else {
        await other.sheet.getByRole('button', { name: 'Done: ' + text }).waitFor()
      }
      const newOutcome = await storedEntry(other.page, entry.op)
      assert.equal(newOutcome?.state, outcome === 200 ? 'failed' : undefined)
      // Keep the second page's polls from clearing a restored row before the assertion.
      await other.page.close()
      await page.evaluate(() => window.resumeOutboxOpen())
      await page.waitForFunction(() => window.outboxReplayDone)
      assert.deepEqual(await storedEntry(page, entry.op), newOutcome)
      const expectedRoutes = outcome === 'server expiry' ? [route, route, 'outbox/discard'] : [route]
      assert.deepEqual(attempts.map(attempt => [attempt.route, attempt.op]), expectedRoutes.map(path => [path, entry.op]))
      assert.equal((await reminders(text)).length, outcome === 500 ? 1 : 0)
    })
  }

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
    // A poll's success event can start the first replay at once, so look at every commit, not only the last one.
    await page.waitForFunction(op => window.outboxCommits.some(entry => (
      entry.op === op && entry.attempts === 0 && entry.state === 'pending' && entry.sendingUntil === undefined
    )), op)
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
      assert.equal(await storedEntry(page, attempts.at(-1).op), undefined)
    }
    await cut(401, () => add(sheet, text))
    await page.getByRole('heading', { name: 'Sign in', exact: true }).waitFor()
    assert.equal(await storedEntry(page, attempts.at(-1).op), undefined)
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

  await t.test('A second submit opens a new connection after a write-ahead UnknownError', async t => {
    const { origin, attempts } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    await page.evaluate(() => {
      const transaction = IDBDatabase.prototype.transaction
      let broken
      window.outboxBrokenWrites = 0
      IDBDatabase.prototype.transaction = function (names, mode, ...args) {
        if (this.name === 'tether-outbox' && names === 'entries' && mode === 'readwrite') {
          broken ??= this
          if (this === broken) {
            window.outboxBrokenWrites++
            throw new DOMException('Fixture broke this connection', 'UnknownError')
          }
          const tx = transaction.call(this, names, mode, ...args)
          tx.addEventListener('complete', () => { window.outboxSavedOnNewConnection = true }, { once: true })
          return tx
        }
        return transaction.call(this, names, mode, ...args)
      }
    })
    const text = 'Save after a write-ahead connection error'
    await add(sheet, text)
    const alert = sheet.getByRole('alert')
    await alert.waitFor()
    assert.equal(await alert.textContent(), storageError)
    assert.deepEqual(attempts, [])
    assert.equal(await sheet.getByRole('textbox', { name: 'Remind me to' }).inputValue(), text)

    const post = await holdPost(page, route)
    await sheet.getByRole('button', { name: 'Add reminder' }).click()
    await page.waitForFunction(() => window.outboxSavedOnNewConnection || window.outboxBrokenWrites > 1)
    assert.equal(await page.evaluate(() => window.outboxBrokenWrites), 1)
    const op = (await post.received).headers()['x-tether-op']
    assert.equal((await storedEntry(page, op))?.label, text)
    post.release(request => request.continue())
    await sheet.getByRole('button', { name: 'Done: ' + text }).waitFor()
    assert.deepEqual(attempts.map(attempt => attempt.op), [op])
    assert.equal((await reminders(text)).length, 1)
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
    const formReady = () => page.waitForFunction(() => {
      const form = document.querySelector('dialog[open] form.reminder-add')
      return form && form.querySelector('textarea')?.value === '' && form.querySelector('button.reminder-submit')?.textContent === 'Add reminder'
    })
    fault.set(route, 'reject')
    await add(sheet, 'Before IndexedDB disconnects')
    await queued(sheet, 'Before IndexedDB disconnects').waitFor()
    await formReady()
    for (const [index, mode] of ['close', 'versionchange', null].entries()) {
      assert.equal(await close(mode), true)
      const text = 'Save after ' + (mode ?? 'an unannounced close')
      await add(sheet, text)
      await queued(sheet, text).waitFor()
      await formReady()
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

  await t.test('The server refuses an old pending row and accepts the next row', async t => {
    const { origin, attempts } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    await page.setViewportSize({ width: 320, height: 800 })
    const now = Date.now()
    await page.clock.setFixedTime(new Date(now))
    const old = pending(route, { text: 'Old pending reminder', due: now / 1000 + 3600 }, 'Old pending reminder')
    old.created = (now - 7 * day) / 1000
    const fresh = pending(route, { text: 'Send within the limit', due: now / 1000 + 3600 }, 'Send within the limit')
    fresh.created = (now - 6 * day - 6 * hour) / 1000
    await seedEntries(page, [old])
    const expired = page.waitForResponse(reply => reply.request().headers()['x-tether-op'] === old.op)
    assert.equal((await replayEntry(page, fresh)).status(), 200)
    const refusal = await expired
    assert.equal(refusal.status(), 409)
    assert.equal((await refusal.json()).code, 'expired')
    assert.deepEqual(attempts.map(attempt => attempt.op), [old.op, fresh.op])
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

  await t.test('Try again on an old failed row becomes discard only after the server refuses it', async t => {
    const { origin, attempts } = await proxy(t, info)
    const { page, sheet } = await open(t, browser, origin, info)
    const label = 'Old failed reminder'
    const entry = pending(route, { text: label, due: Date.now() / 1000 + 3600 }, label)
    entry.created -= 7 * day / 1000
    entry.state = 'failed'
    entry.error = 'Earlier send failed'
    await seedEntries(page, [entry])
    await wake(page)
    const row = sheet.getByRole('listitem').filter({ hasText: label })
    const sent = page.waitForResponse(response => response.request().headers()['x-tether-op'] === entry.op)
    await row.getByRole('button', { name: 'Try again: ' + label }).press('Enter')
    const refusal = await sent
    assert.equal(refusal.status(), 409)
    assert.equal((await refusal.json()).code, 'expired')
    await replayIdle(page)
    await row.getByText(tooOldMessage, { exact: true }).waitFor()
    assert.equal(attempts.filter(attempt => attempt.op === entry.op).length, 1)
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
      assert.equal(response.request().headers()['x-tether-op-created'], String(entry.created), path)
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
    assert.deepEqual(attempts.filter(attempt => attempt.op === entry.op).map(attempt => attempt.route),
      [entry.path, 'outbox/discard'])
  })

  await t.test('Operation IDs never bypass the cookie, Origin or write header', async () => {
    const { randomUUID } = require('node:crypto')
    const body = { text: 'Check replay auth', due: Date.now() / 1000 + 3600 }
    const headers = { body, ...operationHeaders({ op: randomUUID(), created: Date.now() / 1000 }) }
    assert.equal((await api(route, headers)).status, 200)
    assert.equal((await api(route, { ...headers, Cookie: '' })).status, 401)
    assert.equal((await api(route, { ...headers, Origin: 'https://example.test' })).status, 403)
    assert.equal((await api(route, { ...headers, 'X-Codex-Mobile': '' })).status, 403)
    assert.equal((await reminders(body.text)).length, 1)
  })
})
