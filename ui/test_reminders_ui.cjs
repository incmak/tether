// Chromium against a scratch build: DIST=<dir> node ui/test_reminders_ui.cjs
// Every API response is a fixture. Only the local static fixture server receives HTTP requests.
const assert = require('node:assert/strict')
const { readFile } = require('node:fs/promises')
const http = require('node:http')
const path = require('node:path')
const { test } = require('node:test')
const { getBrowser, serveLocal, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')
const wallVectors = require('../server/fixtures/wall_time_vectors.json')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const NOW = Date.parse('2026-11-18T06:30:00Z') / 1000
const TOMORROW = Date.parse('2026-11-19T04:30:00Z') / 1000
const KOLKATA = 'Asia/Kolkata'
const KOLKATA_LABEL = 'UTC+05:30'
const KOLKATA_TOMORROW = { when: '2026-11-19T10:00:00', zone: KOLKATA }
const pickBody = (text, pick, picked_at, extra = {}) => ({ text, pick, picked_at, zone: KOLKATA, repeat: null, ...extra })
const KOLKATA_TIMES = {
  [KOLKATA_TOMORROW.when]: ['2026-11-19T04:30:00Z', 19800],
  '2026-11-20T10:00:00': ['2026-11-20T04:30:00Z', 19800],
  '2026-11-21T10:00:00': ['2026-11-21T04:30:00Z', 19800],
  '2026-11-30T10:00:00': ['2026-11-30T04:30:00Z', 19800],
}
const API = '/mobile/api/'
const MISSING_OCC = 'Include the reminder occurrence (occ) as an integer.'
const STALE_OCC = 'This reminder changed after that notice. Open Reminders to see it.'
const PANE = { id: '%3', tmux_session: '$1', pane_name: 'Deploy check', label: 'project:0.3', agent: 'claude',
  dir: '/srv/project', state: 'Idle', writable: true, thread: 't3', approval: null, ask: null }
const fixtures = {
  'autonomy/review': emptyApiFixtures['autonomy/review'],
  undo: emptyApiFixtures.undo,
  chat: { messages: [], busy: false, thread: PANE.thread, agent: PANE.agent, writable: true, session: PANE.id, earlier: 0, limit: 100, state: 'Idle' },
  footer: { observed: false, notices: [] },
  subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Fixture', office: false },
  catalog: { commands: [], plugins: [], mcp: [], note: '' }, 'codex-runs': { pane: PANE.id, running: 0, runs: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] }, usage: { claude: null, codex: null },
  'work/board': { revision: 1, projects: [], items: [], stages: [] },
}
const STARTED = { pane: '%20', name: 'Reminder tab' }
const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml',
  '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }

function reminder(id, text, extra = {}) {
  return { id, text, due: TOMORROW, created: NOW - 7200, by: 'you', state: 'scheduled', fired_at: null,
    late: false, snoozes: 0, done_at: null, link: null, occ: 1, repeat: null, next_id: null, ...extra }
}

const repeatRule = (every, anchor) => ({ every, anchor, zone: 'Asia/Kolkata' })
/** The rule the server stores for a request's `repeat`: a rule name or { every, interval?, last_day? }. */
function ruleFrom(repeat, anchor) {
  if (!repeat) return null
  const spec = typeof repeat === 'string' ? { every: repeat } : repeat
  const date = new Date((anchor + 19800) * 1000)
  const rule = repeatRule(spec.every, anchor)
  if (spec.interval > 1) rule.interval = spec.interval
  if (spec.every === 'month' || spec.every === 'year') rule.day = spec.last_day ? -1 : date.getUTCDate()
  if (spec.every === 'year') rule.month = date.getUTCMonth() + 1
  return rule
}

async function fixtureServer(t) {
  await readFile(path.join(DIST, 'index.html'))
  const server = http.createServer(async (request, response) => {
    try {
      const { pathname } = new URL(request.url, 'http://localhost')
      if (request.method !== 'GET' || !pathname.startsWith('/chat/')) throw new Error('Only static chat files are served')
      const file = path.resolve(DIST, decodeURIComponent(pathname.slice('/chat/'.length)) || 'index.html')
      if (!file.startsWith(DIST + path.sep)) throw new Error('Outside the scratch build')
      const body = await readFile(file)
      response.writeHead(200, { 'Content-Type': mime[path.extname(file)] ?? 'application/octet-stream', 'Cache-Control': 'no-store' })
      response.end(body)
    } catch { response.writeHead(404).end() }
  })
  await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
  t.after(() => new Promise(resolve => { server.close(resolve); server.closeAllConnections() }))
  return `http://127.0.0.1:${server.address().port}`
}

async function open(t, browser, origin, viewport, {
  records = [], panes = [PANE], selected = PANE.id, layout = 'islands', theme = 'light', now = NOW,
  loadGate, failFirst = false, go = true, zone = KOLKATA, holdPrefsSave = false, wallTimes = KOLKATA_TIMES,
  nowLocal, browserZone, skew = 0, dated, pausedClock = false, instantOffset = () => nowLocal?.offset ?? 19800,
  removed = [], editFails = false, sessionsGate, delegateDelay = 0,
} = {}) {
  const context = await browser.newContext({ viewport, serviceWorkers: 'block', reducedMotion: 'reduce', timezoneId: 'UTC' })
  const prefs = prefsStore({ zone })
  const errors = []
  const live = new Map(records.map(item => [item.id, item]))
  const deleted = new Map(removed.map(item => [item.id, item]))
  let nextId = 10, reads = 0, closing = false
  const delegated = []
  let releasePrefsGet, releasePrefsSave
  const prefsPostStarted = new Promise(resolve => { releasePrefsGet = resolve })
  const prefsSaveReleased = new Promise(resolve => { releasePrefsSave = resolve })
  t.after(async () => {
    closing = true
    releasePrefsGet()
    releasePrefsSave()
    await context.close()
    assert.deepEqual(errors, [], 'uncaught page errors')
  })
  await context.routeWebSocket('**/*', socket => socket.close())
  const respond = async route => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.origin !== origin) return route.abort('blockedbyclient')
    if (url.pathname.startsWith(API)) {
      const endpoint = url.pathname.slice(API.length)
      if (endpoint === 'prefs') {
        const read = request.method() === 'GET'
        if (holdPrefsSave) {
          // Return the server zone while the local seen stamp is in flight.
          if (read) await prefsPostStarted
          else {
            releasePrefsGet()
            await prefsSaveReleased
          }
        }
        return route.fulfill({ json: read ? prefs.get() : prefs.post(request.postDataJSON()) })
      }
      if (endpoint === 'reminders') {
        const first = ++reads === 1
        if (first && loadGate) await loadGate
        if (first && failFirst) return route.fulfill({ status: 503, json: { error: 'Reminders fixture unavailable' } })
        // dated.hold: a promise that holds this list reply in flight. dated.at: the server time the reply states, read
        // after the hold, or null for a reply without a usable Date.
        if (dated?.hold) await dated.hold
        const at = dated ? dated.at : skew ? now : null
        const headers = at !== null ? { Date: new Date(at * 1000).toUTCString(), 'Cache-Control': 'no-store' } : undefined
        return route.fulfill({ headers, json: { reminders: [...live.values()], deleted: [...deleted.values()], now, now_local: nowLocal } })
      }
      if (endpoint.startsWith('reminders/')) {
        const action = endpoint.slice('reminders/'.length)
        const body = request.postDataJSON()
        const old = live.get(body.id)
        const reject = (status, error) => route.fulfill({ status, json: { error } })
        let time = { due: body.due }
        if (action === 'resolve' && body.zone === zone && body.when?.endsWith('Z')) {
          const due = Date.parse(body.when) / 1000
          if (Number.isFinite(due)) return route.fulfill({ json: { due, due_local: { zone, offset: instantOffset(due) } } })
        }
        if ('when' in body) {
          const match = body.zone === zone && wallTimes[body.when]
          if (!match) return reject(400, 'Unexpected wall time in fixture')
          time = { due: Date.parse(match[0]) / 1000, due_local: { zone, offset: match[1] } }
        }
        if (action === 'add' && 'pick' in body) {
          // The UI tests check the request. Supply a saved time for the rows that render its reply.
          const offset = nowLocal?.offset ?? 19800
          const local = new Date((now + offset) * 1000)
          const tomorrow = body.pick === 'tomorrow 10:00'
          local.setUTCDate(local.getUTCDate() + Number(tomorrow))
          local.setUTCHours(tomorrow ? 10 : 18, 0, 0, 0)
          time = { due: body.pick === 'in 1 hour' ? now + 3600 : local.getTime() / 1000 - offset,
            due_local: { zone, offset } }
        }
        if (action === 'resolve') return route.fulfill({ json: time })
        if (action === 'done' || action === 'snooze') {
          if (!Number.isInteger(body.occ)) return reject(400, MISSING_OCC)
          if (old && body.occ !== old.occ) return reject(409, STALE_OCC)
        }
        if (!old && action !== 'add' && action !== 'restore') {
          return reject(404, `No reminder ${body.id}. It may have been deleted.`)
        }
        let item
        switch (action) {
          case 'add': {
            item = reminder(`R${nextId++}`, body.text, {
              ...time, link: body.link ?? null, repeat: ruleFrom(body.repeat, time.due),
            })
            break
          }
          case 'done': {
            item = old.state === 'done' ? old : { ...old, state: 'done', done_at: NOW }
            if (item !== old && old.repeat) {
              const due = old.repeat.anchor + 86400
              const next = reminder(`R${nextId++}`, old.text, { due, created: NOW, by: old.by, link: old.link,
                repeat: { ...old.repeat, anchor: due } })
              live.set(next.id, next)
              item = { ...item, repeat: null, next_id: next.id }
            }
            break
          }
          case 'reopen': item = { ...old, state: 'due', done_at: null }; break
          case 'snooze': {
            if (old.state === 'done') return reject(409, 'That reminder is done. Reopen it first.')
            const due = 'for' in body ? now + body.for : body.until ?? time.due
            item = { ...old, state: 'scheduled', due, due_local: time.due_local, fired_at: null, late: false, occ: old.occ + 1, snoozes: old.snoozes + 1 }
            break
          }
          case 'edit': {
            if (editFails && 'link' in body) return reject(409, 'Link fixture failed')
            const changedDue = time.due !== undefined && time.due !== old.due
            item = { ...old, ...('text' in body && { text: body.text }), ...('link' in body && { link: body.link }), ...(changedDue && { ...time, occ: old.occ + 1 }) }
            if ('repeat' in body) item.repeat = ruleFrom(body.repeat, old.repeat?.anchor ?? old.due)
            if (changedDue && item.repeat) item.repeat = { ...item.repeat, anchor: item.due }
            break
          }
          case 'delete': {
            live.delete(old.id)
            deleted.set(old.id, { ...old, deleted_at: NOW })
            item = null
            break
          }
          case 'restore': {
            if (old) { item = old; break }
            const record = deleted.get(body.id)
            if (!record) return reject(404, 'That reminder is no longer in Recently deleted.')
            item = { ...record }
            delete item.deleted_at
            deleted.delete(body.id)
            break
          }
          default: return reject(404, 'Unknown reminder action')
        }
        if (item) live.set(item.id, item)
        return route.fulfill({ json: { reminder: item } })
      }
      if (endpoint === 'stream') return route.fulfill({ status: 204 })
      if (endpoint === 'delegate') {
        delegated.push(request.postDataJSON())
        // The real server answers when the tab has started, which can take longer than a plain write.
        if (delegateDelay) await new Promise(resolve => setTimeout(resolve, delegateDelay))
        return route.fulfill({ json: STARTED }).catch(() => {})
      }
      if (endpoint === 'sessions') { if (sessionsGate) await sessionsGate; if (closing) return route.abort().catch(() => {}) }
      if (endpoint === 'sessions') return route.fulfill({ json: { sessions: panes, default_thread: panes[0]?.thread ?? null } })
      if (endpoint === 'chat') {
        const pane = panes.find(item => item.id === url.searchParams.get('session')) ?? panes[0]
        return route.fulfill({ json: { ...fixtures.chat, session: pane?.id, thread: pane?.thread } })
      }
      return route.fulfill({ json: fixtures[endpoint] ?? {} })
    }
    if (url.pathname.startsWith('/chat/') && !url.pathname.endsWith('/sw.js')) return serveLocal(route)
    return route.abort('blockedbyclient')
  }
  await context.route('**/*', async route => {
    try { await respond(route) } catch (error) {
      // The app prefetches assets. Closing the context can cancel those requests.
      if (!closing) throw error
    }
  })
  await context.addInitScript(({ selected, layout, theme, zone, browserZone }) => {
    localStorage.setItem('tmux-chat.prefs.synced', '1')
    localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ theme, voiceOff: true, voiceSound: false,
      selected, look: { layout, surface: 'flat', backdrop: 'ember' } }))
    if (browserZone) {
      // Keep the older browser rules in this regression after Chromium updates its time-zone data.
      Intl.DateTimeFormat = new Proxy(Intl.DateTimeFormat, {
        construct(target, [locale, options]) {
          if (options?.timeZone !== zone) return new target(locale, options)
          if (typeof browserZone === 'string') return new target(locale, { ...options, timeZone: browserZone })
          const before = new target(locale, { ...options, timeZone: browserZone.before })
          const after = new target(locale, { ...options, timeZone: browserZone.after })
          return new Proxy(before, {
            get(formatter, property) {
              if (property === 'format' || property === 'formatToParts') {
                return at => (at < browserZone.transition ? before : after)[property](at)
              }
              const value = Reflect.get(formatter, property, formatter)
              return typeof value === 'function' ? value.bind(formatter) : value
            },
          })
        },
      })
    }
  }, { selected, layout, theme, zone, browserZone })
  const time = new Date((now + skew) * 1000)
  if (pausedClock) {
    // Pause Date and performance.now() before any page script runs, including on reload.
    await context.clock.install({ time })
    await context.clock.pauseAt(time)
  } else {
    await context.clock.setFixedTime(time)
  }
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  page.on('pageerror', error => errors.push(error.message))
  await page.goto(`${origin}/chat/${go === true ? '?go=reminders' : go || ''}`)
  const sheet = page.getByRole('dialog', { name: 'Reminders', exact: true })
  return { page, sheet, releasePrefsSave, delegated, live }
}

async function postRequest(page, action, trigger, status = 200) {
  const [response] = await Promise.all([
    page.waitForResponse(response => new URL(response.url()).pathname === `${API}reminders/${action}`, { timeout: 5000 }),
    trigger(),
  ])
  const request = response.request()
  assert.equal(request.method(), 'POST')
  assert.equal(request.headers()['x-codex-mobile'], '1')
  assert.equal(response.status(), status)
  if (action === 'resolve') {
    assert.equal(request.headers()['x-tether-op'], undefined)
  } else {
    assert.match(request.headers()['x-tether-op'], /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/)
  }
  return request
}

async function post(page, action, trigger, status = 200) {
  const request = await postRequest(page, action, trigger, status)
  const body = request.postDataJSON()
  if (action !== 'add') return body
  const { created, ...reminder } = body
  // The operation time is the server-time estimate: the device clock plus the offset from the last dated reply.
  const now = await page.evaluate(() => (Date.now() + (Number(localStorage.getItem('tether.server-clock-offset')) || 0)) / 1000)
  assert.ok(Number.isFinite(created) && Math.abs(now - created) < 60)
  assert.equal(request.headers()['x-tether-op-created'], String(created))
  return reminder
}

async function queuedBody(page, request) {
  const op = request.headers()['x-tether-op']
  return page.evaluate(op => new Promise((resolve, reject) => {
    const opening = indexedDB.open('tether-outbox')
    opening.onerror = () => reject(opening.error)
    opening.onsuccess = () => {
      const db = opening.result
      const tx = db.transaction('entries')
      const entry = tx.objectStore('entries').get(op)
      tx.onabort = () => { db.close(); reject(tx.error) }
      tx.oncomplete = () => { db.close(); resolve(entry.result?.body) }
    }
  }), op)
}

function assertPick(request, expected, age) {
  const { created, ...body } = request.postDataJSON()
  assert.deepEqual(body, expected)
  assert.ok(Number.isFinite(created))
  assert.equal(request.headers()['x-tether-op-created'], String(created))
  assert.equal(request.headers()['x-tether-pick-age'], age === null ? undefined : String(age))
}

async function postPick(page, trigger, body, age, status = 200) {
  const request = await postRequest(page, 'add', trigger, status)
  assertPick(request, body, age)
  return request
}

async function postWallPick(page, trigger, expected) {
  const request = await postRequest(page, 'add', trigger)
  const { created, ...body } = request.postDataJSON()
  assert.deepEqual(body, expected)
  assert.ok(Number.isFinite(created))
  assert.equal(request.headers()['x-tether-op-created'], String(created))
  assert.equal(request.headers()['x-tether-pick-age'], undefined)
}

function fixtureWrite(page, action, body) {
  return page.evaluate(async ({ url, body }) => {
    const response = await fetch(url, {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Codex-Mobile': '1' }, body: JSON.stringify(body),
    })
    return { status: response.status, data: await response.json() }
  }, { url: `${API}reminders/${action}`, body })
}

const button = (scope, name) => scope.getByRole('button', { name, exact: true })
const late = reminder('R1', 'Send the deploy note', { state: 'due', due: NOW - 3600, fired_at: NOW - 60, late: true, occ: 4 })
const upcoming = reminder('R2', 'Read the report', { link: { project: 'project' } })
const done = reminder('R3', 'File the receipt', { state: 'done', due: NOW - 7200, done_at: NOW - 3600 })
const due = reminder('R4', 'Check the queue', { state: 'due', due: NOW - 60, fired_at: NOW - 60, occ: 2 })

test('Reminders in Chromium', async t => {
  const origin = await fixtureServer(t)
  const browser = await getBrowser()
  t.after(() => browser.close())
  const empty = sheet => sheet.getByText(/^No reminders yet\./)

  for (const [width, height] of [[360, 780], [1280, 800]]) {
    const viewport = { width, height }
    await t.test(`${width}px deep link, loading, GET error, Retry and empty state`, async t => {
      let release
      const loadGate = new Promise(resolve => { release = resolve })
      const { sheet } = await open(t, browser, origin, viewport, { loadGate, failFirst: true })
      const skeleton = sheet.getByRole('list', { name: 'Loading reminders' })
      try { await skeleton.waitFor(); assert.equal(await skeleton.getByRole('listitem').count(), 3) } finally { release() }
      const error = sheet.getByRole('alert').filter({ hasText: 'Cannot load reminders: Reminders fixture unavailable' })
      await error.waitFor()
      assert.equal(await skeleton.count(), 0)
      await button(error, 'Retry').click()
      await empty(sheet).waitFor()
      assert.equal(await error.count(), 0)
    })

    await t.test(`${width}px validates When and adds reminders with and without a tab link`, async t => {
      const { page, sheet } = await open(t, browser, origin, viewport)
      await empty(sheet).waitFor()
      const text = sheet.getByRole('textbox', { name: 'Remind me to' })
      const when = sheet.getByRole('textbox', { name: `When (${KOLKATA_LABEL})` })
      const add = button(sheet, 'Add reminder')
      const link = sheet.getByRole('checkbox', { name: 'Link to this tab: Deploy check' })
      await text.fill('  Send the invoice  ')
      await when.fill('soon')
      await sheet.getByText('Not a time. Try "tomorrow 10:00" or "in 2 h".', { exact: true }).waitFor()
      assert.ok(await add.isDisabled())
      assert.equal(await when.getAttribute('aria-invalid'), 'true')
      await button(sheet, 'Tomorrow 10:00').click()
      await sheet.getByText(`Thu 19 Nov 2026, 10:00 ${KOLKATA_LABEL}`, { exact: true }).waitFor()
      assert.equal(await when.inputValue(), 'tomorrow 10:00')
      await postWallPick(page, () => add.click(), { text: 'Send the invoice', ...KOLKATA_TOMORROW, repeat: null })
      await sheet.getByText('Send the invoice', { exact: true }).waitFor()
      await text.fill('Check the deployment')
      await button(sheet, 'Tomorrow 10:00').click()
      await link.check()
      await postWallPick(page, () => add.click(), { text: 'Check the deployment', ...KOLKATA_TOMORROW,
        link: { pane: PANE.id, thread: PANE.thread }, repeat: null,
      })
      const linked = sheet.getByRole('listitem').filter({ hasText: 'Check the deployment' })
      await button(linked, 'Deploy check').click()
      await sheet.waitFor({ state: 'hidden' })
    })

    await t.test(`${width}px section order, Sent late, and all row actions`, async t => {
      const { page, sheet } = await open(t, browser, origin, viewport, { records: [upcoming, done, late] })
      const dueSection = sheet.getByRole('region', { name: 'Due 1', exact: true })
      const upcomingSection = sheet.getByRole('region', { name: /^Upcoming / })
      await dueSection.waitFor()
      assert.deepEqual(await sheet.getByRole('heading', { level: 3 }).allTextContents(), ['Due 1', 'Upcoming 1', 'Done 1'])
      await dueSection.getByText('Sent late', { exact: true }).waitFor()
      const fold = button(sheet, 'Done 1')
      assert.equal(await fold.getAttribute('aria-expanded'), 'false')
      assert.equal(await sheet.getByText(done.text, { exact: true }).count(), 0)
      await fold.click()
      await sheet.getByText(done.text, { exact: true }).waitFor()
      assert.equal(await fold.getAttribute('aria-expanded'), 'true')
      assert.deepEqual(await post(page, 'done', () => button(dueSection, `Done: ${late.text}`).click()), { id: late.id, occ: late.occ })
      await dueSection.waitFor({ state: 'hidden' })
      assert.deepEqual(await post(page, 'reopen', () => button(sheet, `Reopen: ${late.text}`).click()), { id: late.id })
      await dueSection.getByText(late.text, { exact: true }).waitFor()

      // Two edits in a row: the second edit changes only the text, so it must not send the first edit's time again.
      const drafted = 'Draft the report'
      await button(sheet, `Edit: ${upcoming.text}`).click()
      const first = sheet.getByRole('form', { name: `Edit reminder: ${upcoming.text}` })
      await first.getByRole('textbox', { name: 'Reminder', exact: true }).fill(drafted)
      await first.getByRole('textbox', { name: /^When/ }).fill('in 2 h')
      const firstBody = await post(page, 'edit', () => button(first, 'Save').click())
      assert.deepEqual(Object.keys(firstBody).sort(), ['due', 'id', 'text'])
      assert.equal(firstBody.text, drafted)
      const updated = 'Finish the report'
      await button(sheet, `Edit: ${drafted}`).click()
      const edit = sheet.getByRole('form', { name: `Edit reminder: ${drafted}` })
      assert.equal(await edit.getByRole('textbox', { name: 'Reminder', exact: true }).inputValue(), drafted)
      assert.equal(await edit.getByRole('textbox', { name: /^When/ }).inputValue(), '')
      await edit.getByRole('textbox', { name: 'Reminder', exact: true }).fill(updated)
      assert.deepEqual(await post(page, 'edit', () => button(edit, 'Save').click()), { id: upcoming.id, text: updated })
      const remove = () => button(upcomingSection, `Delete: ${updated}`).click()
      const toast = sheet.getByRole('status').filter({ hasText: 'It stays in Recently deleted for 30 days.' })
      const deletedFold = button(sheet, 'Recently deleted 1')
      const deletedSection = sheet.getByRole('region', { name: 'Recently deleted 1', exact: true })
      const restore = button(deletedSection, `Restore: ${updated}`)

      assert.deepEqual(await post(page, 'delete', remove), { id: upcoming.id })
      await deletedFold.waitFor()
      assert.equal(await deletedFold.getAttribute('aria-expanded'), 'false')
      assert.equal(await restore.count(), 0)
      await toast.waitFor()
      assert.deepEqual(await post(page, 'restore', () => button(toast, 'Undo').click()), { id: upcoming.id })
      await upcomingSection.getByText(updated, { exact: true }).waitFor()
      await deletedFold.waitFor({ state: 'hidden' })

      assert.deepEqual(await post(page, 'delete', remove), { id: upcoming.id })
      await deletedFold.click()
      await restore.waitFor()
      assert.equal(await deletedFold.getAttribute('aria-expanded'), 'true')
      assert.deepEqual(await post(page, 'restore', () => restore.click()), { id: upcoming.id })
      await upcomingSection.getByText(updated, { exact: true }).waitFor()
      await deletedFold.waitFor({ state: 'hidden' })
    })

    await t.test(`${width}px opens from the ${width === 360 ? 'drawer' : 'rail'} and counts both due reminders in Catch up`, async t => {
      const { page, sheet } = await open(t, browser, origin, viewport, { records: [late, due], go: false })
      const side = width === 360 ? page.getByRole('dialog', { name: 'Sessions' }) : page.locator('aside.sidebar')
      const showSidebar = async () => {
        if (width === 360) await page.getByRole('button', { name: /^Open sessions/ }).click()
      }
      await showSidebar()
      const entry = button(width === 360 ? side : page.locator('.app-rail'), 'Reminders, 2 due')
      await entry.getByText(width === 360 ? '2 due' : '2', { exact: true }).waitFor()
      await entry.click()
      await sheet.waitFor()
      await button(sheet, 'Close').click()
      await showSidebar()
      const names = [`Reminder: ${late.text}. Late, was due Today 11:00`, `Reminder: ${due.text}. Due Today 11:59`]
      const catchUp = side.getByRole('region', { name: /^Needs you/ })
      await button(catchUp, names[0]).waitFor()
      assert.equal(await catchUp.getByRole('button', { name: /^Reminder: / }).count(), 2)
      assert.equal((await catchUp.locator('.catchup-count').textContent()).trim(), '· 2')
      await button(catchUp, names[1]).click()
      await sheet.waitFor()
      if (width === 1280) {
        await button(sheet, 'Close').click()
        const waiting = page.locator('.waiting-box')
        await waiting.getByRole('heading', { name: /^Waiting on you/ }).waitFor()
        assert.equal((await waiting.locator('.waiting-count').textContent()).trim(), '2')
        assert.equal(await waiting.getByRole('button', { name: /^Reminder: / }).count(), 2)
        await button(waiting, names[1]).waitFor()
        await button(waiting, names[0]).click()
        await sheet.waitFor()
      }
    })

    for (const [action, name, extra] of [['done', 'Done', {}], ['snooze', 'Snooze 1 h', { for: 3600 }]]) {
      await t.test(`${width}px Home without agents posts ${name} and focuses the blank state heading`, async t => {
        const { page } = await open(t, browser, origin, viewport, { records: [late], panes: [], selected: null, go: false })
        const home = page.getByRole('region', { name: 'Home', exact: true })
        await home.getByRole('heading', { name: '1 reminder due', level: 1, exact: true }).waitFor()
        const waiting = home.getByRole('region', { name: 'Waiting on you', exact: true })
        const card = waiting.getByRole('group', { name: `Reminder: ${late.text}`, exact: true })
        await button(card, 'Done').waitFor()
        await button(card, 'Snooze 1 h').waitFor()
        await button(card, name).focus()
        assert.deepEqual(await post(page, action, () => page.keyboard.press('Enter')), { id: late.id, occ: late.occ, ...extra })
        await card.waitFor({ state: 'detached' })
        const blank = page.getByRole('heading', { name: 'Space for your next task.', level: 1, exact: true })
        await blank.and(page.locator(':focus')).waitFor()
      })
    }
  }

  await t.test('1280px Ctrl+K offers Reminders in the workspace', async t => {
    const { page, sheet } = await open(t, browser, origin, { width: 1280, height: 800 }, { go: false })
    await page.getByRole('heading', { name: PANE.pane_name, exact: true }).waitFor()
    await page.keyboard.press('Control+k')
    const menu = page.locator('dialog.command-menu')
    await menu.getByRole('combobox').fill('reminders')
    await menu.getByRole('option', { name: 'Reminders', exact: true }).click()
    await sheet.waitFor()
  })

  const phone = { width: 360, height: 780 }

  await t.test('adds a weekday reminder using the Repeat picker keyboard controls', async t => {
    const { page, sheet } = await open(t, browser, origin, { width: 1280, height: 800 })
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill('Check weekday reports')
    await button(sheet, 'Tomorrow 10:00').click()
    await button(sheet, 'Repeat: Never').focus()
    for (const key of ['Enter', 'ArrowDown', 'ArrowDown', 'Enter']) await page.keyboard.press(key)
    await button(sheet, 'Repeat: Every weekday').and(page.locator('[aria-expanded="false"]')).waitFor()
    await postWallPick(page, () => button(sheet, 'Add reminder').click(),
      { text: 'Check weekday reports', ...KOLKATA_TOMORROW, repeat: 'weekday' })
    const row = sheet.getByRole('listitem').filter({ hasText: 'Check weekday reports' })
    const label = row.locator('.reminder-repeat')
    await label.waitFor()
    assert.match(await label.ariaSnapshot(), /Repeats:\s+Every weekday/)
    assert.equal(await label.evaluate(element => element.lastChild.textContent), 'Every weekday')
    await button(sheet, 'Repeat: Never').waitFor()
  })

  await t.test('Custom repeat: every N units with the rule in words, and a bad N blocks Add', async t => {
    const { page, sheet } = await open(t, browser, origin, { width: 320, height: 700 })
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill('Pay the quarterly tax')
    await button(sheet, 'Tomorrow 10:00').click()
    await sheet.getByText('Thu 19 Nov 2026, 10:00 UTC+05:30', { exact: true }).waitFor()
    await button(sheet, 'Repeat: Never').click()
    await sheet.getByRole('listbox', { name: 'Repeat' }).getByRole('option', { name: /^Custom/ }).click()
    const every = sheet.getByRole('spinbutton', { name: 'Repeat every' })
    assert.equal(await every.inputValue(), '2')
    const hint = sheet.locator('.reminder-every-hint')
    assert.equal(await hint.textContent(), 'Every 2 weeks on Thursday')
    await every.fill('0')
    assert.equal(await hint.textContent(), 'Type a number from 1 to 52.')
    assert.equal(await every.getAttribute('aria-invalid'), 'true')
    assert.equal(await button(sheet, 'Add reminder').isDisabled(), true)
    await every.fill('3')
    await button(sheet, 'Repeat unit: weeks').click()
    await sheet.getByRole('listbox', { name: 'Repeat unit' }).getByRole('option', { name: 'months' }).click()
    assert.equal(await hint.textContent(), 'Every 3 months on the 19th')
    await postWallPick(page, () => button(sheet, 'Add reminder').click(),
      { text: 'Pay the quarterly tax', ...KOLKATA_TOMORROW, repeat: { every: 'month', interval: 3 } })
    const label = sheet.getByRole('listitem').filter({ hasText: 'Pay the quarterly tax' }).locator('.reminder-repeat')
    await label.waitFor()
    assert.match(await label.ariaSnapshot(), /Repeats:\s+Every 3 months on the 19th/)
    await button(sheet, 'Repeat: Never').waitFor()
    assert.equal(await every.count(), 0, 'the form resets to Never')
  })

  await t.test('a 30 Nov reminder offers the last day of every month', async t => {
    const { page, sheet } = await open(t, browser, origin, phone)
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill('Send the rent')
    await sheet.getByRole('textbox', { name: /^When/ }).fill('2026-11-30 10:00')
    await sheet.getByText('Mon 30 Nov 2026, 10:00 UTC+05:30', { exact: true }).waitFor()
    await button(sheet, 'Repeat: Never').click()
    const list = sheet.getByRole('listbox', { name: 'Repeat' })
    assert.match(await list.getByRole('option', { name: /^Every month/ }).textContent(), /On the 30th, or the last day/)
    await list.getByRole('option', { name: /^Last day of every month/ }).click()
    assert.deepEqual(await post(page, 'add', () => button(sheet, 'Add reminder').click()), {
      text: 'Send the rent', when: '2026-11-30T10:00:00', zone: KOLKATA, repeat: { every: 'month', last_day: true },
    })
    const label = sheet.getByRole('listitem').filter({ hasText: 'Send the rent' }).locator('.reminder-repeat')
    await label.waitFor()
    assert.match(await label.ariaSnapshot(), /Every month on the last day/)
  })

  await t.test('Edit of a 28 Feb copy of a 31st series keeps the 31st and saves a custom interval', async t => {
    const feb28 = Date.UTC(2027, 1, 28, 4, 30) / 1000
    const monthly = reminder('R1', 'File the invoices', { due: feb28, repeat: { ...repeatRule('month', feb28), day: 31 } })
    const { page, sheet } = await open(t, browser, origin, phone, { records: [monthly] })
    const row = sheet.getByRole('listitem').filter({ hasText: monthly.text })
    assert.match(await row.locator('.reminder-repeat').ariaSnapshot(), /Every month on the 31st/)
    await button(sheet, `Edit: ${monthly.text}`).click()
    const edit = sheet.getByRole('form', { name: `Edit reminder: ${monthly.text}` })
    await button(edit, 'Repeat: Every month').click()
    const list = sheet.getByRole('listbox', { name: 'Repeat' })
    assert.match(await list.getByRole('option', { name: /^Every month/ }).textContent(), /On the 31st/)
    assert.equal(await list.getByRole('option', { name: /^Last day/ }).count(), 0)
    await list.getByRole('option', { name: /^Custom/ }).click()
    await button(edit, 'Repeat unit: weeks').click()
    await sheet.getByRole('listbox', { name: 'Repeat unit' }).getByRole('option', { name: 'months' }).click()
    assert.equal(await edit.locator('.reminder-every-hint').textContent(), 'Every 2 months on the 31st')
    assert.deepEqual(await post(page, 'edit', () => button(edit, 'Save').click()), { id: monthly.id, repeat: { every: 'month', interval: 2 } })
  })

  await t.test('Edit of an every-3-months last-day rule keeps the last day when N changes', async t => {
    const feb28 = Date.UTC(2027, 1, 28, 4, 30) / 1000
    const quarterly = reminder('R1', 'Close the books', { due: feb28, repeat: { ...repeatRule('month', feb28), interval: 3, day: -1 } })
    const { page, sheet } = await open(t, browser, origin, phone, { records: [quarterly] })
    await button(sheet, `Edit: ${quarterly.text}`).click()
    const edit = sheet.getByRole('form', { name: `Edit reminder: ${quarterly.text}` })
    const last = edit.getByRole('checkbox', { name: 'On the last day of the month' })
    assert.equal(await last.isChecked(), true)
    await edit.getByRole('spinbutton', { name: 'Repeat every' }).fill('4')
    assert.equal(await edit.locator('.reminder-every-hint').textContent(), 'Every 4 months on the last day')
    assert.deepEqual(await post(page, 'edit', () => button(edit, 'Save').click()),
      { id: quarterly.id, repeat: { every: 'month', interval: 4, last_day: true } })
    // Unchecked, the rule falls on the copy's date; another unit hides the checkbox.
    await button(sheet, `Edit: ${quarterly.text}`).click()
    await last.uncheck()
    assert.equal(await edit.locator('.reminder-every-hint').textContent(), 'Every 4 months on the 28th')
    await button(edit, 'Repeat unit: months').click()
    await sheet.getByRole('listbox', { name: 'Repeat unit' }).getByRole('option', { name: 'weeks' }).click()
    assert.equal(await last.count(), 0)
  })

  await t.test('weekly label uses the anchor even when the copy was snoozed', async t => {
    const weekly = reminder('R1', 'Review weekly reports', { due: TOMORROW + 86400, repeat: repeatRule('week', TOMORROW) })
    const { sheet } = await open(t, browser, origin, phone, { records: [weekly] })
    const row = sheet.getByRole('listitem').filter({ hasText: weekly.text })
    const label = row.locator('.reminder-repeat')
    await label.waitFor()
    assert.match(await label.ariaSnapshot(), /Repeats:\s+Every Thursday/)
  })

  await t.test('Stop repeating saves a rule-only edit and removes the label', async t => {
    const daily = reminder('R1', 'Review reports', { repeat: repeatRule('day', TOMORROW) })
    const { page, sheet } = await open(t, browser, origin, phone, { records: [daily] })
    await button(sheet, `Edit: ${daily.text}`).click()
    const edit = sheet.getByRole('form', { name: `Edit reminder: ${daily.text}` })
    await button(edit, 'Stop repeating').click()
    await edit.getByText('Repeating stops when you save.', { exact: true }).waitFor()
    assert.deepEqual(await post(page, 'edit', () => button(edit, 'Save').click()), { id: daily.id, repeat: null })
    const row = sheet.getByRole('listitem').filter({ hasText: daily.text })
    await row.locator('.reminder-text').waitFor()
    assert.equal(await row.locator('.reminder-text').textContent(), daily.text)
    await row.locator('.reminder-repeat').waitFor({ state: 'detached' })
    assert.equal(await row.locator('.reminder-repeat').count(), 0)
  })

  await t.test('Edit of a snoozed weekly copy names the series weekday in the Repeat menu, blank or re-typed', async t => {
    const weekly = reminder('R1', 'Review weekly reports', { due: TOMORROW + 86400, snoozes: 1, repeat: repeatRule('week', TOMORROW) })
    const { sheet } = await open(t, browser, origin, phone, { records: [weekly] })
    await button(sheet, `Edit: ${weekly.text}`).click()
    const edit = sheet.getByRole('form', { name: `Edit reminder: ${weekly.text}` })
    await button(edit, 'Repeat: Every week').click()
    const list = sheet.getByRole('listbox', { name: 'Repeat' })
    await list.waitFor()
    assert.match(await list.getByRole('option', { name: /^Every week(?!day)/ }).textContent(), /On Thursdays/)
    await list.press('Escape')
    // Re-typing the current (snoozed) due keeps the series day; a new time moves it.
    const when = edit.getByRole('textbox', { name: /^When/ })
    for (const [typed, date, day] of [['fri 10:00', 'Fri 20 Nov', 'Thursdays'], ['sat 10:00', 'Sat 21 Nov', 'Saturdays']]) {
      await when.fill(typed)
      await edit.getByText(`${date} 2026, 10:00 UTC+05:30`, { exact: true }).waitFor()
      await button(edit, 'Repeat: Every week').click()
      await list.waitFor()
      assert.match(await list.getByRole('option', { name: /^Every week(?!day)/ }).textContent(), new RegExp(`On ${day}`))
      await list.press('Escape')
    }
  })

  await t.test('a text-only edit keeps a repeat change that another tab made', async t => {
    const daily = reminder('R1', 'Review reports', { repeat: repeatRule('day', TOMORROW) })
    const { page, sheet } = await open(t, browser, origin, phone, { records: [daily] })
    await button(sheet, `Edit: ${daily.text}`).click()
    const edit = sheet.getByRole('form', { name: `Edit reminder: ${daily.text}` })
    await button(edit, 'Repeat: Every day').waitFor()
    // Another tab stops the rule; this tab's next load shows it while the edit stays open.
    assert.equal((await fixtureWrite(page, 'edit', { id: daily.id, repeat: null })).status, 200)
    await page.evaluate(() => window.dispatchEvent(new Event('tether-reminders-changed')))
    await button(edit, 'Repeat: Never').waitFor()
    await edit.getByRole('textbox', { name: 'Reminder' }).fill('Review the reports')
    assert.deepEqual(await post(page, 'edit', () => button(edit, 'Save').click()), { id: daily.id, text: 'Review the reports' })
    const row = sheet.getByRole('listitem').filter({ hasText: 'Review the reports' })
    await row.locator('.reminder-text').waitFor()
    assert.equal(await row.locator('.reminder-repeat').count(), 0)
  })

  await t.test('Done moves the repeat label to the next Upcoming copy', async t => {
    const daily = { ...late, repeat: repeatRule('day', late.due) }
    const { page, sheet } = await open(t, browser, origin, phone, { records: [daily] })
    assert.deepEqual(await post(page, 'done', () => button(sheet, `Done: ${daily.text}`).click()), { id: daily.id, occ: daily.occ })
    const upcoming = sheet.getByRole('region', { name: 'Upcoming 1', exact: true })
    const label = upcoming.locator('.reminder-repeat')
    await label.waitFor()
    assert.match(await label.ariaSnapshot(), /Repeats:\s+Every day/)
    await button(sheet, 'Done 1').click()
    const finished = sheet.getByRole('region', { name: 'Done 1', exact: true }).getByRole('listitem')
    await finished.locator('.reminder-text').waitFor()
    assert.equal(await finished.locator('.reminder-text').textContent(), daily.text)
    assert.equal(await finished.locator('.reminder-repeat').count(), 0)
  })

  await t.test('320px add form fits and the Repeat trigger names its selected value', async t => {
    const { sheet } = await open(t, browser, origin, { width: 320, height: 780 })
    const form = sheet.getByRole('form', { name: 'New reminder' })
    const repeat = button(form, 'Repeat: Never')
    await repeat.focus()
    await repeat.press('ArrowDown')
    const list = sheet.getByRole('listbox', { name: 'Repeat' })
    await list.waitFor()
    assert.deepEqual(await list.getByRole('option').evaluateAll(options => options.map(option => option.querySelector('.sm-label').textContent)),
      ['Never', 'Every day', 'Every weekday', 'Every week', 'Every month', 'Every year', 'Custom'])
    const box = await list.boundingBox()
    assert.ok(box.x >= 0 && box.x + box.width <= 320, `the Repeat menu fits 320 px: ${JSON.stringify(box)}`)
    await list.press('Escape')
    const layout = await form.evaluate(form => ({
      viewport: innerWidth, page: document.documentElement.scrollWidth, form: form.clientWidth, content: form.scrollWidth,
    }))
    assert.equal(layout.viewport, 320)
    assert.ok(layout.page <= layout.viewport)
    assert.ok(layout.content <= layout.form)
  })

  for (const [label, pick, clickTime, eveningBefore] of [
    ['In 1 h', 'in 1 hour', Date.parse('2026-11-18T11:29:00Z') / 1000, true],
    ['Tomorrow 10:00', 'tomorrow 10:00', Date.parse('2026-11-18T18:29:00Z') / 1000, false],
  ]) {
    await t.test(`${label} keeps its picked instant across the sheet clock refresh`, async t => {
      const { page, sheet } = await open(t, browser, origin, phone, { now: clickTime, pausedClock: true })
      const evening = button(sheet, 'This evening 18:00')
      await sheet.getByRole('textbox', { name: 'Remind me to' }).fill('Keep the time I picked')
      assert.equal(await evening.isVisible(), eveningBefore)
      await button(sheet, label).click()
      await page.clock.fastForward(120000)
      // Crossing 17:00 or midnight changes the evening pick only after the sheet reads the new time.
      await evening.waitFor({ state: eveningBefore ? 'hidden' : 'visible' })
      const submit = () => button(sheet, 'Add reminder').click()
      if (pick === 'in 1 hour') {
        await postPick(page, submit, pickBody('Keep the time I picked', pick, clickTime), 120000)
      } else {
        await postWallPick(page, submit, { text: 'Keep the time I picked', ...KOLKATA_TOMORROW, repeat: null })
      }
    })
  }

  for (const [label, pick, now, skew] of [
    ['In 1 h', 'in 1 hour', NOW, 14400],
    ['Tomorrow 10:00', 'tomorrow 10:00', Date.parse('2026-11-18T17:30:00Z') / 1000, 10800],
  ]) {
    await t.test(`${label} saves the corrected time after a server clock correction`, async t => {
      // The device clock is ahead and no reply has stated the server time yet, so the first estimate is the device clock.
      const dated = { at: null }
      const { page, sheet } = await open(t, browser, origin, phone, { now, skew, dated, pausedClock: pick === 'in 1 hour' })
      await sheet.getByRole('textbox', { name: 'Remind me to' }).fill('Use the corrected clock')
      await button(sheet, label).click()
      const preview = sheet.locator('.reminder-parsed')
      if (pick === 'tomorrow 10:00') {
        await preview.getByText(`Fri 20 Nov 2026, 10:00 ${KOLKATA_LABEL}`, { exact: true }).waitFor()
      }
      await page.clock.fastForward(3000)
      if (pick === 'tomorrow 10:00') await page.clock.setFixedTime(new Date((now + skew + 3) * 1000))
      dated.at = now + 3
      await page.evaluate(() => window.dispatchEvent(new Event('tether-reminders-changed')))
      await page.waitForFunction(offset => Number(localStorage.getItem('tether.server-clock-offset')) === offset, -skew * 1000)
      const submit = () => button(sheet, 'Add reminder').click()
      if (pick === 'tomorrow 10:00') {
        await preview.getByText(`Thu 19 Nov 2026, 10:00 ${KOLKATA_LABEL}`, { exact: true }).waitFor()
        await postWallPick(page, submit, { text: 'Use the corrected clock', ...KOLKATA_TOMORROW, repeat: null })
      } else {
        await postPick(page, submit, pickBody('Use the corrected clock', pick, now), 3000)
      }
    })
  }

  await t.test('A wall pick enables Add only after the checked date appears', async t => {
    const { page, sheet } = await open(t, browser, origin, { width: 1280, height: 800 })
    const check = Promise.withResolvers()
    t.after(() => check.resolve())
    await page.route(`**${API}reminders/resolve`, async route => {
      await check.promise
      await route.fallback()
    })
    const text = 'Wait for the checked date'
    const add = button(sheet, 'Add reminder')
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill(text)
    await button(sheet, 'Tomorrow 10:00').click()
    await sheet.getByText('Checking time…', { exact: true }).waitFor()
    assert.equal(await add.isDisabled(), true)

    check.resolve()
    await sheet.getByText(`Thu 19 Nov 2026, 10:00 ${KOLKATA_LABEL}`, { exact: true }).waitFor()
    assert.equal(await add.isEnabled(), true)
    await postWallPick(page, () => add.click(), { text, ...KOLKATA_TOMORROW, repeat: null })
  })

  const offlineHint = 'Tether checks this time when the server answers.'
  for (const offline of [false, true]) await t.test(`A wall pick asks for confirmation after a clock change (${offline ? 'offline' : 'online'})`, async t => {
    const now = Date.parse('2026-11-18T17:30:00Z') / 1000
    const skew = 10800
    const dated = { at: null }
    const { page, sheet } = await open(t, browser, origin, { width: 320, height: 780 }, { now, skew, dated })
    const text = 'Check the corrected date before saving'
    const preview = sheet.locator('.reminder-parsed')
    const suffix = offline ? `. ${offlineHint}` : ''
    const oldHint = `Fri 20 Nov 2026, 10:00 ${KOLKATA_LABEL}${suffix}`
    const oldDate = preview.getByText(oldHint, { exact: true })
    const newDate = preview.getByText(`Thu 19 Nov 2026, 10:00 ${KOLKATA_LABEL}${suffix}`, { exact: true })
    const check = Promise.withResolvers()
    t.after(() => check.resolve())
    await page.route(`**${API}reminders/resolve`, async route => {
      if (route.request().postDataJSON().when === KOLKATA_TOMORROW.when) await check.promise
      return offline ? route.abort('internetdisconnected') : route.fallback()
    })
    if (offline) await page.route(`**${API}reminders/add`, route => route.abort('internetdisconnected'))
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill(text)
    await button(sheet, 'Tomorrow 10:00').click()
    await oldDate.waitFor()

    const notice = sheet.getByRole('status').filter({ hasText: 'The date changed after a clock update. Check it, then press Add again.' })
    const requests = []
    const isAdd = request => new URL(request.url()).pathname === `${API}reminders/add`
    page.on('request', request => { if (isAdd(request)) requests.push(request) })
    const add = button(sheet, 'Add reminder')
    // Press Add in the same event that reports the new estimate, before the form hears it.
    await add.evaluate(button => {
      window.addEventListener('tether-clock-changed', event => {
        event.stopImmediatePropagation()
        window.fixturePreviewAtSubmit = button.form.querySelector('.reminder-parsed').textContent
        button.click()
      }, { capture: true, once: true })
    })
    const outcome = Promise.race([
      page.waitForRequest(isAdd, { timeout: 5000 }).then(() => 'sent a request'),
      notice.waitFor().then(() => 'showed the notice'),
    ])
    dated.at = now
    await page.evaluate(() => window.dispatchEvent(new Event('tether-reminders-changed')))
    assert.equal(await outcome, 'showed the notice')
    assert.equal(await page.evaluate(() => window.fixturePreviewAtSubmit), oldHint)
    assert.equal(requests.length, 0)
    await preview.getByText('Checking time…', { exact: true }).waitFor()
    await add.evaluate(button => button.click())
    assert.equal(await add.isDisabled(), true)
    assert.equal(requests.length, 0)

    check.resolve()
    await newDate.waitFor()
    if (offline) {
      const failed = page.waitForEvent('requestfailed', isAdd)
      await add.click()
      const { created, ...body } = (await failed).postDataJSON()
      assert.deepEqual(body, { text, due: TOMORROW, zone: KOLKATA, repeat: null })
    } else {
      await postWallPick(page, () => add.click(), { text, ...KOLKATA_TOMORROW, repeat: null })
    }
    assert.equal(requests.length, 1)
  })

  const tomorrowHint = `Thu 19 Nov 2026, 10:00 ${KOLKATA_LABEL}. ${offlineHint}`
  for (const [input, pick, hint, timing] of [
    ['This evening 18:00', true, `Wed 18 Nov 2026, 18:00 ${KOLKATA_LABEL}. ${offlineHint}`, { due: Date.parse('2026-11-18T12:30:00Z') / 1000 }],
    ['tomorrow 10:00', false, tomorrowHint, { due: TOMORROW }],
    ['18:00', false, offlineHint, { when: '18:00:00' }],
  ]) {
    await t.test(`Offline Add queues ${input} as shown in the hint`, async t => {
      const { page, sheet } = await open(t, browser, origin, { width: 320, height: 780 })
      for (const action of ['resolve', 'add']) await page.route(`**${API}reminders/${action}`, route => route.abort('internetdisconnected'))
      const text = 'Keep the shown time offline'
      const form = sheet.getByRole('form', { name: 'New reminder' })
      await form.getByRole('textbox', { name: 'Remind me to' }).fill(text)
      if (pick) await button(form, input).click()
      else await form.getByRole('textbox', { name: /^When/ }).fill(input)
      const preview = form.locator('.reminder-parsed')
      await preview.getByText(offlineHint).waitFor()
      assert.equal(await preview.textContent(), hint)
      assert.equal(await preview.evaluate(node => node.scrollWidth <= node.clientWidth), true)

      const failed = page.waitForEvent('requestfailed', request => new URL(request.url()).pathname === `${API}reminders/add`)
      await button(form, 'Add reminder').click()
      const { created, ...body } = (await failed).postDataJSON()
      assert.deepEqual(body, { text, ...timing, zone: KOLKATA, repeat: null })
      await sheet.getByRole('list', { name: 'Reminders saved on this device' }).getByText(text, { exact: true }).waitFor()
    })
  }

  await t.test('An offline edit shows the date before Save', async t => {
    const { page, sheet } = await open(t, browser, origin, { width: 320, height: 780 }, { records: [upcoming] })
    for (const action of ['resolve', 'edit']) await page.route(`**${API}reminders/${action}`, route => route.abort('internetdisconnected'))
    await button(sheet, `Edit: ${upcoming.text}`).click()
    const form = sheet.getByRole('form', { name: `Edit reminder: ${upcoming.text}` })
    await form.getByRole('textbox', { name: /^When/ }).fill('tomorrow 10:00')
    const preview = form.locator('.reminder-parsed')
    await preview.getByText(offlineHint).waitFor()
    assert.equal(await preview.textContent(), tomorrowHint)
    assert.equal(await preview.evaluate(node => node.scrollWidth <= node.clientWidth), true)

    const failed = page.waitForEvent('requestfailed', request => new URL(request.url()).pathname === `${API}reminders/edit`)
    await button(form, 'Save').click()
    assert.deepEqual((await failed).postDataJSON(), { id: upcoming.id, due: TOMORROW, zone: KOLKATA })
    await sheet.getByRole('list', { name: 'Reminders saved on this device' }).getByText(upcoming.text, { exact: true }).waitFor()
  })

  for (const [mode, width, zone, when, shownAt, label, browserZone] of [
    ['quick pick', 320, 'America/New_York', '2026-03-08T10:00', '2026-03-08T14:00:00Z', 'Sun 8 Mar 2026, 10:00 UTC-04:00'],
    ['typed Add', 1280, 'America/New_York', '2026-03-08T02:30', '2026-03-08T07:30:00Z', 'Sun 8 Mar 2026, 03:30 UTC-04:00'],
    ['typed Edit', 320, 'America/New_York', '2026-03-08T02:30', '2026-03-08T07:30:00Z', 'Sun 8 Mar 2026, 03:30 UTC-04:00'],
    ['typed Add', 320, 'America/Havana', '2027-03-14T00:30', '2027-03-14T05:30:00Z', 'Sun 14 Mar 2027, 01:30 UTC-04:00',
      { before: 'Etc/GMT+5', after: 'Etc/GMT+4', transition: Date.parse('2027-03-14T05:00:00Z') }],
    ['typed Add', 1280, 'America/Havana', '2026-11-01T01:30', '2026-11-01T06:30:00Z', 'Sun 1 Nov 2026, 01:30 UTC-05:00', 'Etc/GMT+5'],
  ]) {
    await t.test(`Offline ${mode} queues the instant shown for ${zone} ${when}`, async t => {
      assert.ok(wallVectors.some(row => row.when === when && row.zone === zone))
      const now = Date.parse(`${when.slice(0, 10)}T16:00:00Z`) / 1000 - 86400
      const due = Date.parse(shownAt) / 1000
      const item = reminder('R1', 'Change the schedule across DST', { due: now + 3600 })
      const edit = mode === 'typed Edit'
      const action = edit ? 'edit' : 'add'
      const { page, sheet } = await open(t, browser, origin, { width, height: 800 }, {
        now, zone, browserZone, records: edit ? [item] : [],
      })
      await sheet.getByTitle(`Times are in UTC-05:00 (${zone})`, { exact: true }).waitFor()
      for (const endpoint of ['resolve', action]) {
        await page.route(`**${API}reminders/${endpoint}`, route => route.abort('internetdisconnected'))
      }
      if (edit) await button(sheet, `Edit: ${item.text}`).click()
      const form = sheet.getByRole('form', { name: edit ? `Edit reminder: ${item.text}` : 'New reminder' })
      if (!edit) await form.getByRole('textbox', { name: 'Remind me to' }).fill(item.text)
      if (mode === 'quick pick') await button(form, 'Tomorrow 10:00').click()
      else await form.getByRole('textbox', { name: /^When/ }).fill(when.replace('T', ' '))

      const preview = form.locator('.reminder-parsed')
      await preview.getByText(offlineHint).waitFor()
      assert.equal(await preview.textContent(), `${label}. ${offlineHint}`)
      assert.ok(await preview.evaluate(node => node.scrollWidth <= node.clientWidth), 'the hint fits')
      const failed = page.waitForEvent('requestfailed', request => new URL(request.url()).pathname === `${API}reminders/${action}`)
      await button(form, edit ? 'Save' : 'Add reminder').click()
      const request = await failed
      await sheet.getByRole('list', { name: 'Reminders saved on this device' }).getByText(item.text, { exact: true }).waitFor()
      const queued = JSON.parse(JSON.stringify(await queuedBody(page, request)))
      assert.deepEqual(queued, request.postDataJSON())
      const { created, ...body } = queued
      assert.deepEqual(body, edit ? { id: item.id, due, zone } : { text: item.text, due, zone, repeat: null })
    })
  }

  await t.test('Offline dated Add and Edit reject times that have passed', async t => {
    const { page, sheet } = await open(t, browser, origin, { width: 320, height: 780 }, { records: [upcoming] })
    await page.route(`**${API}reminders/resolve`, route => route.abort('internetdisconnected'))
    const add = sheet.getByRole('form', { name: 'New reminder' })
    await add.getByRole('textbox', { name: 'Remind me to' }).fill('A time in the past')
    await button(sheet, `Edit: ${upcoming.text}`).click()
    const edit = sheet.getByRole('form', { name: `Edit reminder: ${upcoming.text}` })
    for (const [form, submit] of [[add, 'Add reminder'], [edit, 'Save']]) {
      const input = form.getByRole('textbox', { name: /^When/ })
      await input.fill('2026-11-17 10:00')
      const hint = form.locator('.reminder-parsed')
      await hint.getByText(/That time has passed\.|Tether checks this time/).waitFor()
      assert.equal(await hint.textContent(), 'That time has passed.')
      assert.equal(await button(form, submit).isDisabled(), true)
    }
  })

  await t.test('In 1 h keeps the picked time when the device clock goes back and a reply corrects the estimate', async t => {
    const dated = { at: NOW }
    const { page, sheet } = await open(t, browser, origin, phone, { dated, pausedClock: true })
    await page.waitForFunction(() => localStorage.getItem('tether.server-clock-offset') === '0')
    dated.at = null
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill('Keep the time I picked')
    await button(sheet, 'In 1 h').click()
    await page.clock.setSystemTime(new Date(NOW * 1000 - 1_800_000))
    await page.clock.fastForward(5000)
    dated.at = NOW + 5
    await page.evaluate(() => window.dispatchEvent(new Event('tether-reminders-changed')))
    await page.waitForFunction(() => Number(localStorage.getItem('tether.server-clock-offset')) > 1_700_000)
    await postPick(page, () => button(sheet, 'Add reminder').click(),
      pickBody('Keep the time I picked', 'in 1 hour', NOW), 5000)
  })

  await t.test('Tomorrow 10:00 picked after midnight keeps its day when a slow reply written before midnight arrives', async t => {
    const before = Date.parse('2026-11-18T18:29:58Z') / 1000
    let release
    const dated = { at: before }
    const { page, sheet } = await open(t, browser, origin, phone, { now: before, dated, pausedClock: true })
    await page.waitForFunction(() => localStorage.getItem('tether.server-clock-offset') === '0')
    dated.at = null
    dated.hold = new Promise(resolve => { release = resolve })
    await page.clock.fastForward(1000)
    const sent = page.waitForRequest(request => new URL(request.url()).pathname === `${API}reminders`)
    const slow = page.waitForResponse(response => new URL(response.url()).pathname === `${API}reminders`)
    await page.evaluate(() => window.dispatchEvent(new Event('tether-reminders-changed')))
    await sent
    // The click is at 00:00:01 in Kolkata, so Tomorrow is 20 November.
    await page.clock.fastForward(2000)
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill('Keep the day I picked')
    await button(sheet, 'Tomorrow 10:00').click()
    await page.clock.fastForward(2000)
    dated.at = before + 1
    dated.hold = null
    release()
    await slow
    await postWallPick(page, () => button(sheet, 'Add reminder').click(),
      { text: 'Keep the day I picked', when: '2026-11-20T10:00:00', zone: KOLKATA, repeat: null })
  })

  await t.test('An offline quick pick sends a fresh age in the same page and omits it after reload', async t => {
    const { page, sheet } = await open(t, browser, origin, phone, { pausedClock: true })
    const body = pickBody('Send my offline pick', 'in 1 hour', NOW)
    const path = `${API}reminders/add`
    const matches = request => new URL(request.url()).pathname === path
    let offline = true
    await page.route(`**${path}`, route => offline ? route.abort('internetdisconnected') : route.fallback())
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill(body.text)
    await button(sheet, 'In 1 h').click()
    const firstFailed = page.waitForEvent('requestfailed', matches)
    await button(sheet, 'Add reminder').click()
    await sheet.getByRole('status').filter({ hasText: 'Saved on this device.' }).waitFor()
    const first = await firstFailed
    assertPick(first, body, 0)

    await page.clock.fastForward(5000)
    const retryFailed = page.waitForEvent('requestfailed', matches)
    await page.evaluate(() => window.dispatchEvent(new Event('online')))
    const retry = await retryFailed
    assertPick(retry, body, 5000)
    assert.equal(retry.postData(), first.postData())
    assert.equal(retry.headers()['x-tether-op'], first.headers()['x-tether-op'])

    page.once('framenavigated', () => { offline = false })
    const replayed = page.waitForResponse(response => matches(response.request()))
    await page.reload()
    const reply = await replayed
    assert.equal(reply.status(), 200)
    const replay = reply.request()
    assertPick(replay, body, null)
    assert.equal(replay.postData(), first.postData())
    assert.equal(replay.headers()['x-tether-op'], first.headers()['x-tether-op'])
  })

  await t.test('A clock refusal uses the corrected picked_at on the next submit', async t => {
    const skew = 3 * 3600
    const { page, sheet } = await open(t, browser, origin, phone, { skew, dated: { at: null }, pausedClock: true })
    const body = pickBody('Keep my pick after a refusal', 'in 1 hour', NOW + skew)
    await page.route(`**${API}reminders/add`, route => route.fulfill({
      status: 409, headers: { Date: new Date(NOW * 1000).toUTCString(), 'Cache-Control': 'no-store' },
      json: { code: 'clock-ahead', error: 'The clock on this device is ahead of Tether.' },
    }), { times: 1 })
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill(body.text)
    await button(sheet, 'In 1 h').click()
    const submit = button(sheet, 'Add reminder')
    const first = await postPick(page, () => submit.click(), body, 0, 409)
    await sheet.getByRole('alert').filter({ hasText: 'Tether has corrected it.' }).waitFor()
    await page.clock.fastForward(5000)
    const second = await postPick(page, () => submit.click(), { ...body, picked_at: NOW }, 5000)
    assert.notEqual(second.headers()['x-tether-op'], first.headers()['x-tether-op'])
    assert.equal(Number(second.headers()['x-tether-op-created']), NOW + 5)
  })

  await t.test('sheet snooze sends durations for 10 min and 1 h and a wall time for Tomorrow', async t => {
    const next = reminder('R5', 'Review the log', { state: 'due', due: NOW - 300, occ: 7 })
    const { page, sheet } = await open(t, browser, origin, phone, { records: [late, due, next] })
    const upcoming = sheet.getByRole('region', { name: /^Upcoming / })
    for (const [item, name, timing, at] of [
      [late, /^10 min\b/, { for: 600 }, NOW + 600],
      [due, /^1 h\b/, { for: 3600 }, NOW + 3600],
      [next, /^Tomorrow 10:00\b/, KOLKATA_TOMORROW, TOMORROW],
    ]) {
      await button(sheet, `Snooze: ${item.text}`).click()
      const option = page.getByRole('listbox', { name: 'Snooze' }).getByRole('option', { name })
      assert.deepEqual(await post(page, 'snooze', () => option.click()), { id: item.id, occ: item.occ, ...timing })
      const row = upcoming.getByRole('listitem').filter({ hasText: item.text })
      const datetime = new Date(at * 1000).toISOString()
      await row.locator(`time[datetime="${datetime}"]`).waitFor()
    }
  })

  await t.test('Tomorrow snooze uses the server calendar day when the device clock is three hours ahead', async t => {
    const now = Date.parse('2026-11-18T17:30:00Z') / 1000
    const { page, sheet } = await open(t, browser, origin, phone, { now, skew: 10800, records: [due] })
    await page.waitForFunction(() => Number(localStorage.getItem('tether.server-clock-offset')) === -10800000)
    await button(sheet, `Snooze: ${due.text}`).click()
    const option = page.getByRole('listbox', { name: 'Snooze' }).getByRole('option', { name: /^Tomorrow 10:00\b/ })
    assert.deepEqual(await post(page, 'snooze', () => option.click()), { id: due.id, occ: due.occ, ...KOLKATA_TOMORROW })
    await sheet.getByRole('region', { name: /^Upcoming / }).locator(`time[datetime="${new Date(TOMORROW * 1000).toISOString()}"]`).waitFor()
  })

  await t.test('Done and Snooze require occ, and a stale Done shows the 409 message', async t => {
    const { page, sheet } = await open(t, browser, origin, phone, { records: [late] })
    const doneButton = button(sheet, `Done: ${late.text}`)
    await doneButton.waitFor()
    for (const [action, extra] of [['done', {}], ['snooze', { for: 3600 }]]) {
      assert.deepEqual(await fixtureWrite(page, action, { id: late.id, ...extra }), { status: 400, data: { error: MISSING_OCC } })
    }
    // A write from another client changes the occurrence without refreshing this sheet.
    const snooze = { id: late.id, occ: late.occ, for: 3600 }
    const updated = await fixtureWrite(page, 'snooze', snooze)
    assert.equal(updated.status, 200)
    assert.equal(updated.data.reminder.occ, late.occ + 1)
    assert.deepEqual(await fixtureWrite(page, 'snooze', snooze), { status: 409, data: { error: STALE_OCC } })
    assert.deepEqual(await post(page, 'done', () => doneButton.click(), 409), { id: late.id, occ: late.occ })
    await sheet.getByRole('alert').getByText(STALE_OCC, { exact: true }).waitFor()
  })

  const linked = { ...upcoming, link: { pane: PANE.id, thread: PANE.thread } }
  const replaced = { ...PANE, thread: 'replacement' }
  const moved = { ...PANE, id: '%8', pane_name: 'Moved conversation', label: 'project:0.8' }
  await t.test('a linked reminder opens the matching thread in its new pane', async t => {
    const { page, sheet } = await open(t, browser, origin, phone, { records: [linked], panes: [replaced, moved] })
    const row = sheet.getByRole('listitem').filter({ hasText: linked.text })
    await button(row, moved.pane_name).waitFor()
    assert.equal(await button(row, PANE.pane_name).count(), 0)
    await button(row, moved.pane_name).click()
    await sheet.waitFor({ state: 'hidden' })
    await page.getByRole('heading', { name: moved.pane_name, exact: true }).waitFor()
  })

  await t.test('a linked reminder has no tab link when its thread has closed', async t => {
    const { sheet } = await open(t, browser, origin, phone, { records: [linked], panes: [replaced] })
    const row = sheet.getByRole('listitem').filter({ hasText: linked.text })
    await row.getByText('Conversation closed', { exact: true }).waitFor()
    // B1241: the only button left starts a new tab for the reminder.
    assert.deepEqual(await row.locator('.reminder-links').getByRole('button').allTextContents(), ['Start a tab'])
  })

  // B1241: a notification opens its own reminder; a reminder opens the tab that set it, or starts one for it.
  const byTab = chat => `claude · tmux $1 · pane %9 · chat ${chat}`
  for (const width of [320, 1280]) {
    await t.test(`${width}px a notification link unfolds and focuses its done reminder`, async t => {
      const { sheet } = await open(t, browser, origin, { width, height: 700 }, { records: [late, upcoming, done], go: `?go=reminders&reminder=${done.id.toLowerCase()}` })
      const row = sheet.getByRole('listitem').filter({ hasText: done.text })
      await row.waitFor()
      assert.equal(await button(sheet, 'Done 1').getAttribute('aria-expanded'), 'true')
      await row.and(sheet.locator('.reminder-row.focused:focus')).waitFor()
      assert.equal(await row.getAttribute('aria-current'), 'true')
    })
  }

  await t.test('a notification link reaches a done reminder older than the newest 20', async t => {
    const old = Array.from({ length: 25 }, (_, n) => reminder(`R${40 + n}`, `Old chore ${n}`, { state: 'done', due: NOW - 90000, done_at: NOW - 3600 - n * 60 }))
    const { sheet } = await open(t, browser, origin, phone, { records: old, go: '?go=reminders&reminder=R64' })
    const row = sheet.getByRole('listitem').filter({ hasText: 'Old chore 24' })
    await row.and(sheet.locator('.reminder-row.focused:focus')).waitFor()
    assert.equal(await sheet.getByRole('listitem').filter({ hasText: 'Old chore 20' }).count(), 0)
  })

  await t.test('a notification link unfolds and focuses a deleted reminder', async t => {
    const gone = reminder('R7', 'Renew the cert', { deleted_at: NOW - 600 })
    const { sheet } = await open(t, browser, origin, phone, { records: [upcoming], removed: [gone], go: '?go=reminders&reminder=R7' })
    await sheet.getByText('Reminder R7 is deleted. Restore it from Recently deleted.', { exact: true }).waitFor()
    await sheet.getByRole('listitem').filter({ hasText: gone.text }).and(sheet.locator('.reminder-row.focused:focus')).waitFor()
  })

  await t.test('a notification tap while the sheet shows Todos switches to Reminders', async t => {
    const { page, sheet } = await open(t, browser, origin, phone, { records: [upcoming, done] })
    await sheet.getByRole('tab', { name: /^Todos/ }).click()
    assert.equal(await sheet.getByRole('tab', { name: /^Todos/ }).getAttribute('aria-selected'), 'true')
    await page.evaluate(id => navigator.serviceWorker.dispatchEvent(new MessageEvent('message', { data: { go: 'reminders', reminder: id } })), done.id)
    await sheet.getByRole('listitem').filter({ hasText: done.text }).and(sheet.locator('.reminder-row.focused:focus')).waitFor()
    assert.equal(await sheet.getByRole('tab', { name: /^Reminders/ }).getAttribute('aria-selected'), 'true')
  })

  await t.test('a tab start that takes longer than a plain write still opens its tab and links it', async t => {
    const set = reminder('R6', 'QA bug job alert', { by: 'claude' })
    const { page, sheet, delegated, live } = await open(t, browser, origin, phone, { records: [set], panes: [PANE], delegateDelay: 11000 })
    const row = sheet.getByRole('listitem').filter({ hasText: set.text })
    await button(row, 'Start a tab').click()
    await row.getByRole('button', { name: `New claude tab in project, beside ${PANE.pane_name}` }).click()
    await sheet.waitFor({ state: 'hidden', timeout: 20000 })
    assert.equal(delegated.length, 1)
    await page.getByText(`Started ${STARTED.name} for R6.`, { exact: true }).waitFor()
    assert.equal(live.get('R6').link?.pane, STARTED.pane)
  })

  await t.test('a new tab whose link does not save still opens, and the notice says so', async t => {
    const set = reminder('R6', 'QA bug job alert', { by: 'claude' })
    const { page, sheet, delegated } = await open(t, browser, origin, phone, { records: [set], panes: [PANE], editFails: true })
    const row = sheet.getByRole('listitem').filter({ hasText: set.text })
    await button(row, 'Start a tab').click()
    await row.getByRole('button', { name: `New claude tab in project, beside ${PANE.pane_name}` }).click()
    await sheet.waitFor({ state: 'hidden' })
    assert.equal(delegated.length, 1)
    await page.getByText(`Started ${STARTED.name} for R6. R6 is not linked to it: Link fixture failed`).waitFor()
  })

  await t.test('a notification for a missing or deleted reminder says so', async t => {
    const { sheet } = await open(t, browser, origin, phone, { records: [upcoming], go: '?go=reminders&reminder=R99' })
    await sheet.getByText('Reminder R99 is gone. Tether keeps deleted reminders for 30 days.', { exact: true }).waitFor()
  })

  await t.test('a reminder an agent set opens its tab with the reminder in the message box, unsent', async t => {
    const set = reminder('R5', 'Check the QA job', { by: byTab(PANE.thread) })
    const { page, sheet } = await open(t, browser, origin, phone, { records: [set], panes: [PANE] })
    const row = sheet.getByRole('listitem').filter({ hasText: set.text })
    assert.equal(await button(row, 'Start a tab').count(), 0)
    await button(row, PANE.pane_name).click()
    await sheet.waitFor({ state: 'hidden' })
    const box = page.locator('.composer textarea')
    await box.waitFor()
    assert.match(await box.inputValue(), /^Tether reminder R5 \(.+\): Check the QA job$/)
    await page.getByText(`Added the reminder to the message for ${PANE.pane_name}. Nothing is sent.`).waitFor()
  })

  await t.test('before the tab list loads, a reminder shows neither Start a tab nor a closed tab', async t => {
    const set = reminder('R5', 'Check the QA job', { by: byTab(PANE.thread) })
    let release
    const sessionsGate = new Promise(resolve => { release = resolve })
    t.after(() => release())
    const { sheet } = await open(t, browser, origin, phone, { records: [set], panes: [PANE], sessionsGate, go: '?go=reminders&reminder=R5' })
    const row = sheet.getByRole('listitem').filter({ hasText: set.text })
    await row.and(sheet.locator('.reminder-row.focused')).waitFor()
    assert.equal(await row.locator('.reminder-links > *').count(), 0)
    release()
    await button(row, PANE.pane_name).waitFor()
    assert.equal(await button(row, 'Start a tab').count(), 0)
  })

  for (const [name, by, closed] of [['a closed tab', byTab('gone'), true], ['a cron job', 'claude', false]]) {
    await t.test(`a reminder from ${name} starts a new tab with the reminder as its task`, async t => {
      const set = reminder('R6', 'QA bug job alert', { by, link: { project: 'qa' } })
      const { page, sheet, delegated, live } = await open(t, browser, origin, phone, { records: [set], panes: [PANE] })
      const row = sheet.getByRole('listitem').filter({ hasText: set.text })
      await button(row, 'Start a tab').waitFor()
      assert.equal(await row.getByText('Its tab is closed', { exact: true }).count(), closed ? 1 : 0)
      await button(row, 'Start a tab').click()
      const panel = row.getByRole('group', { name: 'Start a tab for R6' })
      const edit = page.waitForRequest(request => new URL(request.url()).pathname === `${API}reminders/edit`)
      await panel.getByRole('button', { name: `New claude tab in project, beside ${PANE.pane_name}` }).click()
      const body = (await edit).postDataJSON()
      assert.deepEqual({ id: body.id, link: body.link }, { id: 'R6', link: { pane: STARTED.pane, project: 'qa' } })
      assert.equal(delegated.length, 1)
      assert.deepEqual({ ...delegated[0], message: undefined }, { session: PANE.id, thread: PANE.thread, agent: 'claude', message: undefined, context: false, review: false })
      const [head, ...rest] = delegated[0].message.split('\n')
      assert.match(head, /^Tether reminder R6 \(.+\): QA bug job alert$/)
      assert.deepEqual(rest, [`- Set by: ${by}`, '- Project: qa', '', 'This tab is for this reminder. When it is finished, mark R6 done in Tether (Reminders, or the reminder command `done R6`).'])
      await sheet.waitFor({ state: 'hidden' })
      assert.equal(live.get('R6').link.pane, STARTED.pane)
    })
  }

  for (const width of [320, 1280]) {
    await t.test(`${width}px uses the synced zone to schedule a typed time after a DST change`, async t => {
      const now = Date.parse('2026-03-07T16:00:00Z') / 1000
      const zone = 'America/New_York', when = '2026-03-08T10:00:00'
      const { page, sheet, releasePrefsSave } = await open(t, browser, origin, { width, height: 800 }, {
        now, zone, holdPrefsSave: width === 320, wallTimes: { [when]: ['2026-03-08T14:00:00Z', -14400] },
      })
      await sheet.getByTitle('Times are in UTC-05:00 (America/New_York)', { exact: true }).waitFor()
      releasePrefsSave()
      await sheet.getByRole('textbox', { name: 'Remind me to' }).fill('Check the rollout')
      await sheet.getByRole('textbox', { name: 'When (UTC-05:00)' }).fill('tomorrow 10:00')
      await sheet.getByText('Sun 8 Mar 2026, 10:00 UTC-04:00', { exact: true }).waitFor()
      assert.deepEqual(await post(page, 'add', () => button(sheet, 'Add reminder').click()), { text: 'Check the rollout', when, zone, repeat: null })
      await sheet.getByRole('listitem').filter({ hasText: 'Check the rollout' }).getByText('Tomorrow 10:00').waitFor()
      assert.ok(await sheet.evaluate(dialog => dialog.scrollWidth <= dialog.clientWidth), 'zone guidance fits the sheet')
    })
  }

  await t.test('a Havana time uses the server preview and keeps the draft after a preview error', async t => {
    const zone = 'America/Havana', when = '2026-11-01T01:30:00', revised = '2026-11-01T02:30:00'
    const { page, sheet } = await open(t, browser, origin, phone, {
      now: Date.parse('2026-10-31T16:00:00Z') / 1000, zone,
      wallTimes: { [when]: ['2026-11-01T05:30:00Z', -14400], [revised]: ['2026-11-01T06:30:00Z', -14400] },
    })
    const field = sheet.getByRole('textbox', { name: /^When/ })
    const save = button(sheet, 'Add reminder')
    const resolve = '**/mobile/api/reminders/resolve'
    await sheet.getByTitle(/Times are in .*America\/Havana/).waitFor()
    await page.route(resolve, route => route.fulfill({ status: 503, json: { error: 'Time check unavailable' } }), { times: 1 })
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill('Havana fixture reminder')
    await field.fill('2026-11-01 01:30')
    assert.equal(await save.isDisabled(), true)
    await sheet.getByText('Time check unavailable', { exact: true }).waitFor()
    assert.equal(await field.inputValue(), '2026-11-01 01:30')
    assert.deepEqual(await post(page, 'resolve', () => button(sheet, 'Retry time check').click()), { when, zone })
    assert.equal(await field.evaluate(input => input === document.activeElement), true)
    const preview = 'Sun 1 Nov 2026, 01:30 UTC-04:00'
    await sheet.getByText(preview, { exact: true }).waitFor()
    assert.deepEqual(await post(page, 'add', () => save.click()), { text: 'Havana fixture reminder', when, zone, repeat: null })
    const row = sheet.getByRole('listitem').filter({ hasText: 'Havana fixture reminder' })
    const time = row.locator('time')
    await time.waitFor()
    assert.equal(await time.getAttribute('datetime'), '2026-11-01T05:30:00.000Z')
    assert.equal(await time.textContent(), 'Tomorrow 01:30')
    assert.equal(await time.getAttribute('aria-label'), preview)
    await button(row, 'Edit: Havana fixture reminder').click()
    await field.last().fill('2026-11-01 02:30')
    await sheet.getByText('Sun 1 Nov 2026, 02:30 UTC-04:00', { exact: true }).waitFor()
    assert.deepEqual(await post(page, 'edit', () => button(sheet, 'Save').click()), { id: 'R10', when: revised, zone })
    await time.waitFor()
    assert.equal(await time.getAttribute('datetime'), '2026-11-01T06:30:00.000Z')
  })

  const havana = 'America/Havana'
  const havanaOffset = { zone: havana, offset: -14400 }
  const oldHavana = { zone: havana, nowLocal: havanaOffset, browserZone: 'Etc/GMT+5' }
  const midnight = Date.parse('2026-11-02T04:30:00Z') / 1000

  for (const [width, seconds, label] of [[320, 7200, 'Mon 2 Nov 2026, 00:30'], [1280, 3600, 'Sun 1 Nov 2026, 23:30']]) {
    await t.test(`${width}px Havana elapsed preview uses the server offset and saves the elapsed time`, async t => {
      const now = midnight - 7170
      const { page, sheet } = await open(t, browser, origin, { width, height: 800 }, { ...oldHavana, now, pausedClock: true })
      const field = sheet.getByRole('textbox', { name: 'When (UTC-04:00)' })
      const add = button(sheet, 'Add reminder')
      await field.waitFor()
      await sheet.getByRole('textbox', { name: 'Remind me to' }).fill('Use the server offset')
      const typed = seconds === 7200
      const request = await post(page, 'resolve', async () => {
        if (typed) await field.fill('in 2 h')
        else await button(sheet, 'In 1 h').click()
        await page.clock.runFor(250)
      })
      assert.deepEqual(request, { when: new Date((now + seconds) * 1000).toISOString(), zone: havana })
      await sheet.getByText(`${label} UTC-04:00`, { exact: true }).waitFor()
      if (typed) {
        await button(sheet, 'Repeat: Never').press('Enter')
        const weekly = sheet.getByRole('option', { name: /^Every week(?!day)/ })
        assert.match(await weekly.textContent(), /On Mondays/)
        await sheet.getByRole('listbox', { name: 'Repeat' }).press('Escape')
      }
      const body = await post(page, 'add', () => add.click())
      assert.deepEqual(body, { text: 'Use the server offset', repeat: null,
        ...(typed ? { due: now + seconds + 0.25 } : { pick: 'in 1 hour', picked_at: now, zone: havana }),
      })
    })
  }

  const spring = Date.parse('2026-03-08T05:00:00Z') / 1000
  const springOffset = at => at < spring ? -18000 : -14400

  await t.test('Havana elapsed edit previews the offset at the target across a transition', async t => {
    const now = spring - 1800
    const { page, sheet } = await open(t, browser, origin, { width: 320, height: 800 }, {
      ...oldHavana, now, nowLocal: { zone: havana, offset: springOffset(now) }, instantOffset: springOffset, records: [upcoming],
    })
    await button(sheet, `Edit: ${upcoming.text}`).click()
    const edit = sheet.getByRole('form', { name: `Edit reminder: ${upcoming.text}` })
    await edit.getByRole('textbox', { name: 'When (UTC-05:00)' }).fill('in 2 h')
    await edit.getByText('Sun 8 Mar 2026, 02:30 UTC-04:00', { exact: true }).waitFor()
    assert.deepEqual(await post(page, 'edit', () => button(edit, 'Save').click()), { id: upcoming.id, due: now + 7200 })
  })

  await t.test('Havana elapsed preview keeps its resolved label until the next minute reply', async t => {
    const now = spring - 7230
    const { page, sheet } = await open(t, browser, origin, { width: 1280, height: 800 }, {
      ...oldHavana, now, pausedClock: true, nowLocal: { zone: havana, offset: springOffset(now) }, instantOffset: springOffset,
    })
    const field = sheet.getByRole('textbox', { name: 'When (UTC-05:00)' })
    const hint = sheet.getByText('Sat 7 Mar 2026, 23:59 UTC-05:00', { exact: true })
    const requests = []
    const refresh = Promise.withResolvers()
    t.after(() => refresh.resolve())
    await page.route(`**${API}reminders/resolve`, async route => {
      requests.push(route.request().postDataJSON())
      if (requests.length === 1) {
        const due = spring - 30
        return route.fulfill({ json: { due: due + 7200, due_local: { zone: havana, offset: springOffset(due) } } })
      }
      await refresh.promise
      return route.fallback()
    })
    await field.waitFor()
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill('Keep the checked label')
    await field.fill('in 2 h')
    await sheet.getByText('Checking time…', { exact: true }).waitFor()
    assert.ok(await button(sheet, 'Add reminder').isEnabled())
    await page.clock.runFor(15000)
    await hint.waitFor()
    assert.deepEqual(requests, [{ when: '2026-03-08T04:59:30.000Z', zone: havana }])
    const refreshed = page.waitForRequest(request => request.url().endsWith('/reminders/resolve'))
    await page.clock.runFor(15000)
    await page.clock.runFor(1000)
    assert.deepEqual((await refreshed).postDataJSON(), { when: '2026-03-08T05:00:00.000Z', zone: havana })
    assert.ok(await hint.isVisible())
    refresh.resolve()
    await sheet.getByText('Sun 8 Mar 2026, 01:00 UTC-04:00', { exact: true }).waitFor()
  })

  for (const [name, fail] of [
    ['network abort', route => route.abort('internetdisconnected')],
    ['server error', route => route.fulfill({ status: 503, json: { error: 'Time check unavailable' } })],
    ['wrong zone', route => route.fulfill({ json: { due: midnight, due_local: { zone: 'UTC', offset: -14400 } } })],
    ['invalid offset', route => route.fulfill({ json: { due: midnight, due_local: { zone: havana, offset: '-14400' } } })],
  ]) {
    await t.test(`Havana elapsed preview falls back after ${name} and keeps Add available`, async t => {
      const now = midnight - 7200
      const { page, sheet } = await open(t, browser, origin, { width: 320, height: 800 }, { ...oldHavana, now })
      await page.route(`**${API}reminders/resolve`, fail)
      await sheet.getByRole('textbox', { name: 'Remind me to' }).fill('Use the device estimate')
      await sheet.getByRole('textbox', { name: 'When (UTC-04:00)' }).fill('in 2 h')
      await sheet.getByText('Sun 1 Nov 2026, 23:30 UTC-05:00. Tether checks this time when the server answers.', { exact: true }).waitFor()
      assert.equal(await button(sheet, 'Retry time check').count(), 0)
      const add = button(sheet, 'Add reminder')
      assert.ok(await add.isEnabled())
      assert.deepEqual(await post(page, 'add', () => add.click()), { text: 'Use the device estimate', due: midnight, repeat: null })
    })
  }

  await t.test('Havana uses the listing time zone when the browser is still on the previous day', async t => {
    const when = '2026-11-03T01:30:00'
    const { page, sheet } = await open(t, browser, origin, phone, {
      ...oldHavana, now: midnight, wallTimes: { [when]: ['2026-11-03T05:30:00Z', havanaOffset.offset] },
    })
    const day = await page.evaluate(zone => new Intl.DateTimeFormat('en', { timeZone: zone, day: 'numeric' }).format(Date.now()), havana)
    assert.equal(day, '1', 'the browser and the server must disagree on the local date')
    const field = sheet.getByRole('textbox', { name: 'When (UTC-04:00)' })
    await field.waitFor()
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill('Use the server date')
    assert.deepEqual(await post(page, 'resolve', () => field.fill('tomorrow 01:30')), { when, zone: havana })
    await sheet.getByText('Tue 3 Nov 2026, 01:30 UTC-04:00', { exact: true }).waitFor()
    assert.deepEqual(await post(page, 'add', () => button(sheet, 'Add reminder').click()), {
      text: 'Use the server date', when, zone: havana, repeat: null,
    })
    await sheet.getByRole('listitem').filter({ hasText: 'Use the server date' }).getByText('Tomorrow 01:30').waitFor()
  })

  await t.test('Havana wall-time picks and snooze use server times', async t => {
    const tonight = '2026-12-01T18:00:00', tomorrow = '2026-12-02T10:00:00'
    const now = Date.parse('2026-12-01T16:00:00Z') / 1000
    const { page, sheet } = await open(t, browser, origin, phone, {
      ...oldHavana, now,
      wallTimes: { [tonight]: ['2026-12-01T22:00:00Z', -14400], [tomorrow]: ['2026-12-02T14:00:00Z', -14400] },
    })
    await sheet.getByRole('textbox', { name: 'When (UTC-04:00)' }).waitFor()
    for (const [label, when, due, preview] of [
      ['This evening 18:00', tonight, '2026-12-01T22:00:00.000Z', 'Tue 1 Dec 2026, 18:00 UTC-04:00'],
      ['Tomorrow 10:00', tomorrow, '2026-12-02T14:00:00.000Z', 'Wed 2 Dec 2026, 10:00 UTC-04:00'],
    ]) {
      await sheet.getByRole('textbox', { name: 'Remind me to' }).fill(label + ' reminder')
      assert.deepEqual(await post(page, 'resolve', () => button(sheet, label).click()), { when, zone: havana })
      await sheet.getByText(preview, { exact: true }).waitFor()
      await postWallPick(page, () => button(sheet, 'Add reminder').click(),
        { text: label + ' reminder', when, zone: havana, repeat: null })
      await sheet.getByRole('listitem').filter({ hasText: label + ' reminder' }).locator(`time[datetime="${due}"]`).waitFor()
    }
    await button(sheet, 'Snooze: This evening 18:00 reminder').click()
    const choice = page.getByRole('listbox', { name: 'Snooze' }).getByRole('option', { name: 'Tomorrow 10:00', exact: true })
    assert.deepEqual(await post(page, 'snooze', () => choice.click()), { id: 'R10', occ: 1, when: tomorrow, zone: havana })
    const time = sheet.getByRole('listitem').filter({ hasText: 'This evening 18:00 reminder' }).locator('time[datetime="2026-12-02T14:00:00.000Z"]')
    await time.waitFor()
    assert.equal(await time.textContent(), 'Tomorrow 10:00')
  })

  for (const home of [true, false]) {
    await t.test(`${home ? 'Home' : 'Waiting on you'} uses the reminder and reference offsets across midnight`, async t => {
      const item = reminder('R1', 'Check Havana reminder', {
        state: 'due', due: midnight - 900, due_local: havanaOffset,
      })
      const { page } = await open(t, browser, origin, home ? phone : { width: 1280, height: 800 }, {
        ...oldHavana, now: midnight, records: [item], go: false, ...(home && { selected: null }),
      })
      const scope = home ? page.getByRole('region', { name: 'Waiting on you', exact: true }) : page.locator('.waiting-box')
      const row = button(scope, `Reminder: ${item.text}. Due Today 00:15${home ? '. Open Reminders' : ''}`)
      await row.waitFor()
      if (home) assert.equal(await row.locator('time').getAttribute('title'), 'Mon 2 Nov 2026, 00:15 UTC-04:00')
      else await row.getByText('Due Today 00:15', { exact: true }).waitFor()
    })
  }

  await t.test('bare clocks show the next occurrence after the previewed time passes', async t => {
    const now = Date.parse('2026-11-18T04:29:55Z') / 1000
    const tomorrow = '2026-11-19T04:30:00.000Z'
    const { page, sheet } = await open(t, browser, origin, phone, {
      now, wallTimes: { [tomorrow]: [tomorrow, 19800] },
    })
    let reads = 0
    await page.route('**/mobile/api/reminders/resolve', route => {
      assert.deepEqual(route.request().postDataJSON(), { when: '10:00:00', zone: KOLKATA })
      const due = Date.parse(++reads === 1 ? '2026-11-18T04:30:00Z' : tomorrow) / 1000
      return route.fulfill({ json: { due, due_local: { zone: KOLKATA, offset: 19800 } } })
    })
    await sheet.getByRole('textbox', { name: 'Remind me to' }).fill('Check after the clock advances')
    await sheet.getByRole('textbox', { name: /^When/ }).fill('10:00')
    await sheet.getByText('Wed 18 Nov 2026, 10:00 UTC+05:30', { exact: true }).waitFor()
    await page.clock.setFixedTime(new Date((now + 6) * 1000))
    await page.clock.runFor(6500)
    await sheet.getByText('Thu 19 Nov 2026, 10:00 UTC+05:30', { exact: true }).waitFor()
    assert.deepEqual(await post(page, 'add', () => button(sheet, 'Add reminder').click()), {
      text: 'Check after the clock advances', when: tomorrow, zone: KOLKATA, repeat: null,
    })
  })

  for (const edit of [false, true]) {
    await t.test(`${edit ? 'Edit' : 'Add'} says when a selected time passes between clock refreshes`, async t => {
      const when = '2026-11-18T12:00:05'
      const { page, sheet } = await open(t, browser, origin, phone, {
        records: edit ? [upcoming] : [], wallTimes: { [when]: ['2026-11-18T06:30:05Z', 19800] },
      })
      if (edit) await button(sheet, `Edit: ${upcoming.text}`).click()
      else await sheet.getByRole('textbox', { name: 'Remind me to' }).fill('Check when the date passes')
      const form = sheet.getByRole('form', { name: edit ? `Edit reminder: ${upcoming.text}` : 'New reminder' })
      await form.getByRole('textbox', { name: /^When/ }).fill('2026-11-18 12:00:05')
      await form.getByText('Wed 18 Nov 2026, 12:00 UTC+05:30', { exact: true }).waitFor()
      const save = button(form, edit ? 'Save' : 'Add reminder')
      assert.equal(await save.isEnabled(), true)
      await page.clock.setFixedTime(new Date((NOW + 6) * 1000))
      const writes = []
      page.on('request', request => {
        if (new URL(request.url()).pathname === `${API}reminders/${edit ? 'edit' : 'add'}`) writes.push(request)
      })
      await save.click()
      await form.getByText('That time has passed.', { exact: true }).waitFor()
      assert.equal(await save.isDisabled(), true)
      assert.equal(writes.length, 0)
    })
  }

  await t.test('Home keeps the IST time after two seconds and moves focus to the next card after Done', async t => {
    const working = { ...PANE, state: 'Working', since: NOW - 10 }
    const { page, sheet } = await open(t, browser, origin, phone, { records: [late], panes: [working], selected: null, go: false })
    const waiting = page.getByRole('region', { name: 'Waiting on you', exact: true })
    const openReminder = button(waiting, `Reminder: ${late.text}. Late, was due Today 11:00. Open Reminders`)
    const next = page.getByRole('region', { name: 'Working', exact: true }).getByRole('button', { name: /Deploy check/ })
    const agentTimer = next.locator('.home-time')
    const time = openReminder.locator('time')
    assert.equal(await agentTimer.textContent(), '10s')
    assert.equal(await time.textContent(), 'Today 11:00')
    await page.clock.setFixedTime(new Date((NOW + 2) * 1000))
    await page.clock.runFor(2000)
    await agentTimer.and(page.getByText('12s', { exact: true })).waitFor()
    assert.equal(await time.textContent(), 'Today 11:00')
    assert.equal(await time.getAttribute('title'), `Wed 18 Nov 2026, 11:00 ${KOLKATA_LABEL}`)
    await openReminder.click()
    await sheet.waitFor()
    await button(sheet, 'Close').click()
    const actions = waiting.getByRole('group', { name: `Reminder: ${late.text}`, exact: true })
    await button(actions, 'Done').focus()
    assert.deepEqual(await post(page, 'done', () => page.keyboard.press('Enter')), { id: late.id, occ: late.occ })
    await openReminder.waitFor({ state: 'detached' })
    await next.and(page.locator(':focus')).waitFor()
  })

  for (const theme of ['light', 'dark']) {
    await t.test(`When input border meets 3:1 contrast in ${theme} theme`, async t => {
      const { page, sheet } = await open(t, browser, origin, phone, { layout: 'classic', theme })
      await page.locator(`html[data-theme="${theme}"]`).waitFor({ state: 'attached' })
      const result = await sheet.getByRole('textbox', { name: `When (${KOLKATA_LABEL})` }).evaluate(input => {
        const border = getComputedStyle(input).borderTopColor
        const background = getComputedStyle(input.closest('dialog')).backgroundColor
        // Canvas converts computed colors such as color(srgb ...) to sRGB channels.
        const canvas = document.createElement('canvas')
        canvas.width = canvas.height = 1
        const pixel = canvas.getContext('2d', { willReadFrequently: true })
        const luminance = () => {
          const [r, g, b] = Array.from(pixel.getImageData(0, 0, 1, 1).data).slice(0, 3).map(channel => {
            const value = channel / 255
            return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4
          })
          return 0.2126 * r + 0.7152 * g + 0.0722 * b
        }
        pixel.fillStyle = background
        pixel.fillRect(0, 0, 1, 1)
        const bg = luminance()
        pixel.fillStyle = border
        pixel.fillRect(0, 0, 1, 1)
        const fg = luminance()
        return { border, background, ratio: (Math.max(fg, bg) + 0.05) / (Math.min(fg, bg) + 0.05) }
      })
      assert.ok(result.ratio >= 3, `${theme} When border ${result.border} against sheet ${result.background}: ${result.ratio.toFixed(2)}:1`)
    })
  }

  await t.test('320px fits a 500-character reminder and names every row action', async t => {
    const long = { ...late, text: 'X'.repeat(500) }
    const { page, sheet } = await open(t, browser, origin, { width: 320, height: 780 }, { records: [long, done] })
    await sheet.getByText(long.text, { exact: true }).waitFor()
    await button(sheet, 'Done 1').click()
    const buttons = sheet.locator('.reminder-actions button')
    await button(sheet, `Reopen: ${done.text}`).waitFor()
    assert.equal(await buttons.count(), 6)
    for (const action of ['Done', 'Snooze', 'Edit', 'Delete']) assert.equal(await buttons.and(button(sheet, `${action}: ${long.text}`)).count(), 1)
    for (const action of ['Reopen', 'Delete']) assert.equal(await buttons.and(button(sheet, `${action}: ${done.text}`)).count(), 1)
    await button(sheet, `Delete: ${done.text}`).click()
    await button(sheet, 'Recently deleted 1').click()
    const restore = buttons.and(button(sheet, `Restore: ${done.text}`))
    await restore.waitFor()
    assert.equal(await restore.count(), 1)
    const { scrollWidth, sheetWidth, sheetScroll, width } = await sheet.evaluate(element => ({
      scrollWidth: document.scrollingElement.scrollWidth, sheetWidth: element.clientWidth, sheetScroll: element.scrollWidth, width: innerWidth,
    }))
    assert.equal(width, 320)
    assert.ok(scrollWidth <= width, `document scroll width ${scrollWidth} exceeds viewport ${width}`)
    assert.ok(sheetScroll <= sheetWidth, `sheet scroll width ${sheetScroll} exceeds sheet width ${sheetWidth}`)
  })

  await t.test('add locks form fields while saving and refreshes outbox before announcing the new row', async t => {
    const { page, sheet } = await open(t, browser, origin, phone)
    await empty(sheet).waitFor()
    const text = sheet.getByRole('textbox', { name: 'Remind me to' })
    const when = sheet.getByRole('textbox', { name: `When (${KOLKATA_LABEL})` })
    const tomorrow = button(sheet, 'Tomorrow 10:00')
    const link = sheet.getByRole('checkbox', { name: 'Link to this tab: Deploy check' })
    const add = button(sheet, 'Add reminder')

    // Hold the first POST /reminders/add in flight to confirm fields lock while saving.
    let releaseAdd, addSeen, heldAdd = false
    const addGate = new Promise(resolve => { releaseAdd = resolve })
    const addStarted = new Promise(resolve => { addSeen = resolve })
    t.after(() => releaseAdd())
    await page.route(`**${API}reminders/add`, async route => {
      if (!heldAdd) {
        heldAdd = true
        addSeen()
        await addGate
      }
      return route.fallback()
    })

    // Gate all readonly tether-outbox transactions (including outbox.refresh() after commitOutcome).
    await page.evaluate(() => {
      window.__holdOutboxRead = false
      window.__outboxReadWaiting = 0
      const releases = []
      window.__releaseOutboxRead = () => {
        window.__holdOutboxRead = false
        while (releases.length) releases.shift()()
      }
      const origTx = IDBDatabase.prototype.transaction
      IDBDatabase.prototype.transaction = function(names, mode) {
        const tx = origTx.call(this, names, mode)
        if (window.__holdOutboxRead && this.name === 'tether-outbox' && (!mode || mode === 'readonly')) {
          const desc = Object.getOwnPropertyDescriptor(IDBTransaction.prototype, 'oncomplete')
          Object.defineProperty(tx, 'oncomplete', {
            set(fn) {
              desc.set.call(this, function(ev) {
                window.__outboxReadWaiting += 1
                releases.push(() => fn && fn.call(this, ev))
              })
            },
            get() { return desc.get.call(this) },
          })
        }
        return tx
      }
    })

    await text.fill('First reminder')
    await tomorrow.click()
    await sheet.getByText(`Thu 19 Nov 2026, 10:00 ${KOLKATA_LABEL}`, { exact: true }).waitFor()
    const firstPost = postWallPick(page, () => add.click(), { text: 'First reminder', ...KOLKATA_TOMORROW, repeat: null })
    await addStarted
    await button(sheet, 'Adding…').waitFor()
    assert.ok(await text.isDisabled(), 'textarea should be disabled while saving')
    assert.ok(await when.isDisabled(), 'When input should be disabled while saving')
    assert.ok(await tomorrow.isDisabled(), 'quick picks should be disabled while saving')
    assert.ok(await link.isDisabled(), 'tab link checkbox should be disabled while saving')

    // Arm the outbox refresh() gate before letting POST /reminders/add resolve.
    await page.evaluate(() => { window.__holdOutboxRead = true })
    releaseAdd()
    await firstPost
    await page.waitForFunction(() => window.__outboxReadWaiting > 0)
    // Outbox must finish refresh() before acknowledging REMINDERS_CHANGED, so the row is not shown before form reset.
    assert.equal(await sheet.getByRole('listitem').filter({ hasText: 'First reminder' }).count(), 0)
    assert.ok(await text.isDisabled())

    await page.evaluate(() => window.__releaseOutboxRead())
    await sheet.getByText('First reminder', { exact: true }).waitFor()
    assert.equal(await text.isDisabled(), false)
    assert.equal(await text.inputValue(), '')
    await text.and(page.locator(':focus')).waitFor()

    // Immediately add a second reminder with tab link; nothing from the first save can wipe it.
    await text.fill('Second reminder')
    await tomorrow.click()
    await link.check()
    await postWallPick(page, () => add.click(), {
      text: 'Second reminder', ...KOLKATA_TOMORROW, link: { pane: PANE.id, thread: PANE.thread }, repeat: null,
    })
    await sheet.getByText('Second reminder', { exact: true }).waitFor()
  })
})
