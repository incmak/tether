// Settings › Command history, against an existing build. All API requests stay in the fixtures.
// Run from ui/: DIST=/tmp/b515-dist node test_command_history_ui.cjs
const assert = require('node:assert/strict')
const { createHash } = require('node:crypto')
const fs = require('node:fs/promises')
const http = require('node:http')
const path = require('node:path')
const { getBrowser, serveLocal, shotsDir, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = shotsDir('command-history')
const sizes = [[320, 640], [1280, 900]]
const zone = 'America/New_York'
const cachedZone = 'Asia/Tokyo'
// The clocks change on this day, and Tokyo is already on the next calendar day.
const now = Date.parse('2026-11-01T18:00:00Z')
const pane = { id: '%1', tmux_session: '$1', label: 'project:0.0', pane_name: 'History test', agent: 'claude', dir: '/srv/project', state: 'Idle', writable: true, thread: 't1', approval: null }
const fixture = {
  ...emptyApiFixtures,
  sessions: { sessions: [pane], default_thread: 't1' },
  chat: { messages: [], busy: false, thread: 't1', agent: 'claude', writable: true, session: '%1', earlier: 0, limit: 100, state: 'Idle', approval: null },
  footer: { observed: true, model: 'Opus', mode: 'default', notices: [] },
  subagents: { main: null, agents: [], tasks: [] },
  update: { current: '0.0.0', latest: '0.0.0', available: false },
  host: { name: 'Test server', office: false },
  'side-shells': { shells: [] },
  'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
  'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
  'work/board': { revision: 1, projects: [], items: [], stages: [] },
  catalog: { commands: [], plugins: [], mcp: [], note: '' },
  'codex-runs': { pane: '%1', running: 0, runs: [] },
  usage: { claude: null, codex: null },
  'projects/marks': {},
  'projects/backlog': { text: '' },
  'push/config': { enabled: false },
}

const entries = [
  { id: 'answer', time: now - 1000, channel: 'conversation', source: 'friday', answer: 'Your reminder is set.', call: 'call-1', turn: 1 },
  { id: 'question', time: now - 2000, channel: 'conversation', text: 'Set a reminder.', call: 'call-1', turn: 1 },
  { id: 'typed', time: now - 3000, channel: 'typed', text: 'Open the notes.' },
  { id: 'older', time: now - 4000, channel: 'dictation', text: 'Check the calendar.' },
]
const projectEntries = [
  { ...entries[0], project: 'Home' },
  entries[1],
  { ...entries[2], project: 'Studio' },
  { ...entries[3], project: 'Studio' },
]
const reusedEntries = [
  entries[2],
  { ...entries[3], id: entries[2].id },
  { ...entries[2], time: now - 5000, text: 'Find the invoice.' },
]
const crossMonthExchange = [
  { ...entries[0], time: Date.parse('2026-11-01T00:00:01Z') },
  { ...entries[1], time: Date.parse('2026-10-31T23:59:59Z') },
]
const partialDeleteError = '1 entry was deleted before an error. Check what is left, then try again.'
const partialDeleteAllError = '2 entries were deleted before an error. Check what is left, then try again.'
const deleteError = 'Fixture delete failure.'

const rollbackZone = 'America/St_Johns'
// Same first local midnight as the server's Days test on the 2009 DST rollback.
const firstMidnight = Date.parse('2009-11-01T02:30:00Z')
const rollbackEntries = [
  { ...entries[2], time: firstMidnight + 90 * 60_000, text: 'After midnight returned.' },
  { ...entries[3], time: firstMidnight + 30 * 60_000, text: 'During the repeated hour.' },
  { ...entries[2], id: 'first-midnight', time: firstMidnight, text: 'At the first midnight.' },
]

const sha256 = text => createHash('sha256').update(text).digest('hex')
// The fixture stores each record as this JSON line, without a line end.
const lineToken = record => sha256(JSON.stringify(record))
const confirmation = (records, unreadable = []) => sha256([...records.map(lineToken), ...unreadable.map(sha256)].sort().join('\n'))

const allConfirm = confirmation(entries)
const exchangeDelete = {
  entries: [entries[1], entries[0]].map(({ id, time }) => ({ id, time })),
  confirm: confirmation(entries.slice(0, 2)),
}

function localDate(timeZone) {
  return new Intl.DateTimeFormat('sv-SE', { timeZone, year: 'numeric', month: '2-digit', day: '2-digit' }).format
}

function expectedDay(timeZone = zone) {
  const today = localDate(timeZone)(now)
  return { today, scope: { from: today, to: today, zone: timeZone } }
}

function historyFixture({
  records = entries, unreadable = [], failGet = false, failGetAfterDelete = false, failDelete = false,
  partialDelete = false, conflict = false, deleteOutcomes = [], pageSize = 0, failFirstLoadMore = false, omitTokenFor,
} = {}) {
  let all = records.map(entry => ({ ...entry }))
  const requests = []
  const outcomes = [...deleteOutcomes]
  function replaceRecord({ id, time }, changes) {
    all = all.map(entry => entry.id === id && entry.time === time ? { ...entry, ...changes } : entry)
  }
  function removeRecord({ id, time }) {
    all = all.filter(entry => entry.id !== id || entry.time !== time)
  }
  function receive(method, endpoint, params, body) {
    requests.push({ method, endpoint, params, body })
    if (method === 'POST' && endpoint === 'command-history/delete') {
      // Choose the outcome in request order, but apply the write when its response is released.
      const outcome = outcomes.shift()
      return () => {
        const response = respond(method, endpoint, params, body, outcome)
        if (failGetAfterDelete) failGet = true
        return response
      }
    }
    // A held GET keeps the snapshot it read, even if a later delete finishes before it answers.
    const response = respond(method, endpoint, params, body)
    return () => response
  }
  function respond(method, endpoint, params, body, outcome) {
    if (method === 'GET' && endpoint === 'command-history') {
      const failLoadMore = failFirstLoadMore && params.has('before')
      if (failLoadMore) failFirstLoadMore = false
      if (failGet || failLoadMore) {
        failGet = false
        return { status: 503, json: { error: 'Fixture load failure.' } }
      }
      const word = params.get('q')?.toLowerCase()
      const project = params.get('project')
      const matches = all.filter(entry => (!word || matchesWord(entry, word)) && (!project || entry.project === project))
      const result = { entries: matches, next: null }
      if (pageSize && matches.length > pageSize && !word && !project) {
        const boundary = matches[pageSize - 1]
        const cursor = `${boundary.time}:${boundary.id}`
        if (!params.has('before')) {
          result.entries = matches.slice(0, pageSize)
          result.next = cursor
        } else if (params.get('before') === cursor) {
          // Repeat a boundary entry to prove that Load more deduplicates it.
          result.entries = matches.slice(pageSize - 1)
        } else {
          return { status: 400, json: { error: 'Unexpected cursor.' } }
        }
      }
      if (params.get('facets') === '1') {
        const names = [...new Set(all.map(entry => entry.project).filter(Boolean))].sort()
        result.facets = {
          total: all.length,
          projects: names.map(name => ({ name, count: all.filter(entry => entry.project === name).length })),
          oldest: all.at(-1)?.time ?? null,
          newest: all[0]?.time ?? null,
          unreadable: unreadable.length,
        }
      }
      result.entries = result.entries.map(entry => entry.id === omitTokenFor ? entry : { ...entry, token: lineToken(entry) })
      return { json: result }
    }
    if (method !== 'POST' || !['command-history/count', 'command-history/delete'].includes(endpoint)) {
      return { status: 405, json: { error: 'Unexpected history request.' } }
    }
    if (!body || typeof body !== 'object') {
      return { status: 400, json: { error: 'Expected a JSON deletion scope.' } }
    }
    const deleting = endpoint === 'command-history/delete'
    const { confirm, ...scope } = body
    if (deleting ? typeof confirm !== 'string' || !/^[0-9a-f]{64}$/.test(confirm) : 'confirm' in body) {
      return { status: 400, json: { error: 'Expected a confirmation token on delete only.' } }
    }
    const match = scopeMatcher(scope)
    if (!match) return { status: 400, json: { error: 'Expected exactly one deletion scope.' } }
    if (deleting && (outcome === 'conflict' || (outcome === undefined && conflict))) {
      const changed = all.find(match)
      if (scope.entries) changed.time += 1
      else all = all.filter(entry => entry !== changed)
      conflict = false
    }
    const matches = all.filter(match)
    const damaged = scope.all ? unreadable : []
    const token = confirmation(matches, damaged)
    if (!deleting) return { json: { matches: matches.length, unreadable: damaged.length, confirm: token } }
    if (outcome === 'conflict-without-change' || confirm !== token) {
      return { status: 409, json: { error: 'The history changed. Check the count and delete again.', matches: matches.length } }
    }
    if (outcome === undefined && partialDelete === 'all') {
      // Every record of the row went, then the answer failed: the row leaves the list.
      all = all.filter(entry => !matches.includes(entry))
      return { status: 503, json: { error: partialDeleteAllError } }
    }
    if (outcome === 'partial' || (outcome === undefined && partialDelete)) {
      all = all.filter(entry => entry !== matches[0])
      return { status: 503, json: { error: partialDeleteError } }
    }
    if (outcome === 'fail-500') return { status: 500, json: { error: deleteError } }
    if (outcome === 'fail' || (outcome === undefined && failDelete)) return { status: 503, json: { error: deleteError } }
    all = all.filter(entry => !matches.includes(entry))
    if (scope.all) unreadable = []
    return { json: { removed: matches.length, unreadable: damaged.length } }
  }
  return { receive, requests, replaceRecord, removeRecord, get records() { return all } }
}

function matchesWord(entry, word) {
  return [entry.text, entry.answer, entry.route?.target, entry.route?.task]
    .some(text => text?.toLowerCase().includes(word))
}

function scopeMatcher(body) {
  const keys = Object.keys(body).sort().join(',')
  if (keys === 'entries' && Array.isArray(body.entries)) {
    return entry => body.entries.some(shown => shown.id === entry.id && shown.time === entry.time)
  }
  if (keys === 'from,to,zone' && [body.from, body.to].every(day => typeof day === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(day)) && typeof body.zone === 'string') {
    const dayInZone = localDate(body.zone)
    return entry => {
      const day = dayInZone(entry.time)
      return body.from <= day && day <= body.to
    }
  }
  if (keys === 'project' && typeof body.project === 'string') return entry => entry.project === body.project
  if (keys === 'keyword' && typeof body.keyword === 'string') return entry => matchesWord(entry, body.keyword.toLowerCase())
  if (keys === 'all' && body.all === true) return () => true
}

function luminance(color) {
  const rgb = /^rgb\((\d+), (\d+), (\d+)\)$/.exec(color)
  assert.ok(rgb, `Expected an opaque RGB color, got ${color}`)
  const [red, green, blue] = rgb.slice(1).map(channel => {
    const value = Number(channel) / 255
    return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4
  })
  return 0.2126 * red + 0.7152 * green + 0.0722 * blue
}

function assetServer() {
  return http.createServer(async (req, res) => {
    res.setHeader('Connection', 'close')
    const pathname = new URL(req.url, 'http://127.0.0.1').pathname
    const file = path.resolve(DIST, pathname === '/chat/' ? 'index.html' : '.' + decodeURIComponent(pathname.slice('/chat'.length)))
    if (pathname.startsWith('/chat/') && file.startsWith(DIST + path.sep)) {
      try {
        const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }
        const bytes = await fs.readFile(file)
        res.writeHead(200, { 'Content-Type': mime[path.extname(file)] || 'application/octet-stream', 'Cache-Control': 'no-store' })
        res.end(bytes)
        return
      } catch { /* The requested asset does not exist. */ }
    }
    res.writeHead(404)
    res.end()
  })
}

async function main() {
  const pageErrors = [], duplicateKeys = [], unexpected = new Set()
  const held = new Set()
  const server = assetServer()
  let browser, context, page, history, prefs, failed = 0
  try {
    await fs.mkdir(SHOTS, { recursive: true })
    await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
    const origin = `http://127.0.0.1:${server.address().port}`
    browser = await getBrowser({ local: true })
    context = await browser.newContext({ serviceWorkers: 'block', timezoneId: 'UTC' })
    page = await context.newPage()
    page.setDefaultTimeout(7000)
    page.on('pageerror', error => pageErrors.push(error.stack || error.message))
    page.on('console', message => {
      if (message.text().includes('Encountered two children with the same key')) duplicateKeys.push(message.text())
    })
    await page.clock.setFixedTime(now)
    await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: 'light' })
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin === origin && url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        const method = request.method()
        const pending = [...held].find(hold => hold.endpoint === endpoint &&
          (hold.method === '*' || (hold.method === method && !hold.claimed)))
        if (endpoint.startsWith('command-history')) {
          const body = method === 'POST' ? request.postDataJSON() : undefined
          const answer = history.receive(method, endpoint, url.searchParams, body)
          if (!pending) return route.fulfill(answer())
          await pending.wait(request)
          try { return await route.fulfill(answer()) } finally { pending.finish() }
        }
        if (endpoint === 'prefs' && method === 'GET') {
          if (pending) await pending.wait(request)
          return route.fulfill({ json: prefs.get() })
        }
        if (endpoint === 'prefs' && method === 'POST') {
          const body = request.postDataJSON()
          if (pending) await pending.wait(request)
          return route.fulfill({ json: prefs.post(body) })
        }
        if (endpoint === 'ui-usage' && method === 'POST') return route.fulfill({ json: { gen: '' } })
        if (endpoint === 'stream' && method === 'GET') return route.fulfill({ status: 204, body: '' })
        if (method === 'GET') return route.fulfill({ json: fixture[endpoint] || {} })
      }
      if (url.origin === origin && url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
      if (url.origin === origin && url.pathname.startsWith('/chat/')) return serveLocal(route)
      unexpected.add(`${request.method()} ${url.origin}${url.pathname}`)
      return route.abort('blockedbyclient')
    })
    await page.addInitScript(timeZone => {
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('off'))
      localStorage.clear()
      indexedDB.deleteDatabase('tether-prefs')
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%1', theme: 'light', voiceOff: true, voiceSound: false, timeZone }))
    }, cachedZone)

    // An in-page gate on fetch (B515 round 14). A Playwright route release lands each answer in its own browser task,
    // so React can render between them. The gate keeps a delete answer and a list answer, then resolves both inside one
    // task (microtask hops only), so the list answer lands after the delete's continuation and before React renders
    // and aborts that list request. Off unless a test arms it.
    await page.addInitScript(() => {
      const realFetch = window.fetch.bind(window)
      const armed = new Set(), kept = new Map()
      const kindOf = (input, init) => {
        const url = new URL(typeof input === 'string' ? input : input.url, location.href)
        const method = (init?.method || 'GET').toUpperCase()
        if (method === 'POST' && url.pathname === '/mobile/api/command-history/delete') return 'delete'
        if (method === 'GET' && url.pathname === '/mobile/api/command-history' && !url.searchParams.has('before')) return 'list'
        return ''
      }
      // api.ts reads only ok, status, headers.get and json().
      const fake = ({ status, json }) => ({ ok: status >= 200 && status < 300, status, headers: new Headers(), json: () => Promise.resolve(json) })
      window.fetch = async (input, init) => {
        const kind = kindOf(input, init)
        if (!kind || !armed.has(kind)) return realFetch(input, init)
        armed.delete(kind)
        const response = await realFetch(input, init)
        const json = await response.json().catch(() => ({}))
        const { promise, resolve } = Promise.withResolvers()
        kept.set(kind, { status: response.status, json, resolve })
        return promise
      }
      window.__historyGate = {
        arm: kind => { armed.add(kind) },
        has: kind => kept.has(kind),
        async releaseInOrder(first, second, override) {
          const a = kept.get(first), b = kept.get(second)
          kept.delete(first); kept.delete(second)
          a.resolve(fake(a))
          for (let hop = 0; hop < 200; hop++) await Promise.resolve()
          b.resolve(fake(override ?? b))
        },
        reset() { armed.clear(); for (const item of kept.values()) item.resolve(fake(item)); kept.clear() },
      }
    })
    const gate = {
      arm: kind => page.evaluate(name => window.__historyGate.arm(name), kind),
      has: kind => page.waitForFunction(name => window.__historyGate.has(name), kind),
      releaseInOrder: (first, second, override = null) => page.evaluate(([a, b, o]) => window.__historyGate.releaseInOrder(a, b, o), [first, second, override]),
    }
    const twoFrames = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))

    const settings = page.locator('dialog.preferences[open]')
    const section = settings.locator('section.command-history')
    const rows = section.locator('.history-row')
    const rowWords = rows.locator('.history-words')
    const exchange = rows.filter({ hasText: 'Set a reminder.' })
    const search = section.getByRole('searchbox', { name: 'Search the command history' })
    const bulk = section.getByRole('button', { name: 'Delete…', exact: true })
    const dialog = page.getByRole('dialog', { name: 'Delete history', exact: true })
    const submit = dialog.locator('.sheet-buttons button.danger')
    const heading = section.getByRole('heading', { name: 'Command history', exact: true, level: 3 })
    const emptyHistory = section.getByRole('heading', { name: 'No commands yet', exact: true })
    const headerTotal = async () => {
      const text = await section.locator('h3 + .setting-note').innerText()
      return text.match(/\b\d[\d,]* (?:entry|entries)\b/)?.[0] ?? null
    }
    const keyword = dialog.getByRole('textbox', { name: /^Word or text/ })
    const rowTrash = exchange.getByRole('button', { name: 'Delete this exchange', exact: true })
    const shot = name => page.screenshot({ path: path.join(SHOTS, `${name}.png`) })
    const notice = section.locator('.history-notice')
    const status = text => notice.getByText(text, { exact: true }).waitFor()
    const questions = section.getByRole('group', { name: /^Delete this .*\?$/ })
    const bodies = endpoint => history.requests.filter(request => request.endpoint === `command-history/${endpoint}`).map(request => request.body)
    const reads = () => history.requests.filter(request => request.method === 'GET' && request.endpoint === 'command-history').map(request => Object.fromEntries(request.params))
    const historyResponse = (method, endpoint) => page.waitForResponse(response =>
      response.request().method() === method && new URL(response.url()).pathname === `/mobile/api/${endpoint}`)
    async function openHistorySettings(width) {
      if (width < 800) await page.getByRole('button', { name: /menu|sessions|open the list/i }).first().click()
      await page.getByRole('button', { name: 'Settings', exact: true }).first().click()
      await settings.locator('[data-group="voice"]:visible').first().click()
      await section.scrollIntoViewIfNeeded()
      await section.waitFor()
    }
    async function open(width, options) {
      history = historyFixture(options)
      prefs = prefsStore({ zone: options.timeZone ?? zone })
      await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
      await openHistorySettings(width)
    }
    async function openBulk() {
      await bulk.click()
      await dialog.waitFor()
    }
    async function rowQuestion() {
      await rowTrash.click()
      const question = exchange.getByRole('group', { name: 'Delete this exchange?' })
      await question.getByText('Delete this exchange for good?').waitFor()
      return question
    }
    async function focused(locator) {
      await locator.and(page.locator(':focus')).waitFor()
    }
    function holdResponse(endpoint, method = 'POST') {
      const { promise, resolve } = Promise.withResolvers()
      const { promise: observed, resolve: observe } = Promise.withResolvers()
      const { promise: finished, resolve: finish } = Promise.withResolvers()
      const requested = page.waitForRequest(async request => {
        if ((method !== '*' && request.method() !== method) || new URL(request.url()).pathname !== `/mobile/api/${endpoint}`) return false
        // The browser can emit the request event before the route records it.
        return await observed === request
      })
      requested.catch(() => {}) // The check may fail before it waits for the request.
      function release() {
        held.delete(hold)
        resolve()
      }
      const hold = { endpoint, method, release, finish, claimed: false, wait(request) {
        hold.claimed = true
        observe(request)
        return promise
      } }
      held.add(hold)
      return { release, requested, finished }
    }

    for (const [width, height] of sizes) {
      await page.setViewportSize({ width, height })
      async function check(name, options, run, beforeOpen) {
        // ONLY: a regular expression; run only the checks whose name matches (for a quick red/green loop).
        if (process.env.ONLY && !new RegExp(process.env.ONLY).test(name)) return
        try {
          if (beforeOpen) beforeOpen()
          await open(width, options)
          await run()
          console.log(`ok ${width} ${name}`)
        } catch (error) {
          if (page.isClosed()) throw error
          failed++
          console.error(`FAIL ${width} ${name}\n${error.stack || error}`)
          await shot(`failure-${width}-${failed}`).catch(() => {})
        } finally {
          await page.evaluate(() => window.__historyGate?.reset()).catch(() => {})
          for (const hold of held) hold.release()
        }
      }

      await check('rows group one turn in You, Friday order', {}, async () => {
        await exchange.waitFor()
        assert.equal(await rows.count(), 3)
        assert.deepEqual(await exchange.locator('.history-who').allTextContents(), ['You', 'Friday'])
        assert.deepEqual(await exchange.locator('.history-words').allTextContents(), ['Set a reminder.', 'Your reminder is set.'])
        assert.deepEqual(reads(), [{ facets: '1' }])
        await shot(`rows-${width}`)
      })
      await check('debounced search sends one bank GET and Clear search restores rows', {}, async () => {
        await exchange.waitFor()
        await search.pressSequentially('bank')
        const empty = section.getByText('No matching commands', { exact: true })
        await empty.waitFor()
        assert.deepEqual(reads(), [{ facets: '1' }, { q: 'bank', facets: '1' }])
        await empty.locator('..').getByRole('button', { name: 'Clear search' }).click()
        await exchange.waitFor()
        assert.equal(await search.inputValue(), '')
        assert.deepEqual(reads(), [{ facets: '1' }, { q: 'bank', facets: '1' }, { facets: '1' }])
      })
      await check('inline Cancel gets focus and returns it to the trash button', {}, async () => {
        const question = await rowQuestion()
        await focused(question.getByRole('button', { name: 'Cancel' }))
        await shot(`row-confirm-${width}`)
        await question.getByRole('button', { name: 'Cancel' }).click()
        await question.waitFor({ state: 'hidden' })
        await focused(rowTrash)
        assert.deepEqual(bodies('delete'), [])
      })
      await check('a row question closes for good when search hides its exchange', {}, async () => {
        await rowQuestion()
        await search.fill('calendar')
        await rows.filter({ hasText: 'Check the calendar.' }).waitFor()
        await exchange.waitFor({ state: 'hidden' })
        await section.getByRole('button', { name: 'Clear search', exact: true }).click()
        await exchange.waitFor()
        assert.equal(await rowTrash.isVisible(), true)
        assert.equal(await questions.count(), 0)
        assert.deepEqual(bodies('delete'), [])
      })
      for (const filter of ['search text', 'project filter']) {
        await check(`clearing the ${filter} during a list request does not reopen a row question`, {
          records: projectEntries,
        }, async () => {
          await rowQuestion()
          const filteredList = holdResponse('command-history', 'GET')
          const params = filter === 'search text' ? { q: 'calendar' } : { project: 'Studio' }
          if (filter === 'search text') {
            await search.fill('calendar')
          } else {
            await section.getByRole('button', { name: /^Project: All projects/ }).click()
            await section.getByRole('option', { name: 'Studio', exact: true }).click()
          }
          await filteredList.requested
          assert.deepEqual(reads().at(-1), { ...params, facets: '1' })
          await questions.waitFor({ state: 'hidden' })

          const clearedList = page.waitForResponse(response => {
            const url = new URL(response.url())
            return response.request().method() === 'GET' && url.pathname === '/mobile/api/command-history' &&
              !url.searchParams.has('q') && !url.searchParams.has('project')
          })
          await section.getByRole('button', { name: 'Clear search', exact: true }).click()
          filteredList.release()
          assert.equal((await clearedList).ok(), true)
          await exchange.waitFor()
          assert.deepEqual({ questions: await questions.count(), trashVisible: await rowTrash.isVisible() },
            { questions: 0, trashVisible: true }, 'Clearing the filter restored the old row question')
          assert.deepEqual(bodies('delete'), [])
        })
      }
      await check('inline Delete posts both entries by ID and time with their confirmation token', {}, async () => {
        const question = await rowQuestion()
        await question.getByRole('button', { name: 'Delete', exact: true }).click()
        await status('Deleted 2 entries.')
        await section.getByText('Open the notes.', { exact: true }).waitFor()
        assert.equal(await exchange.count(), 0)
        assert.deepEqual(bodies('delete'), [exchangeDelete])
      })
      await check('inline Delete keeps focus on Search if focus moved there during the request', {}, async () => {
        const question = await rowQuestion()
        const deletion = holdResponse('command-history/delete')
        await question.getByRole('button', { name: 'Delete', exact: true }).click()
        await deletion.requested
        await search.focus()
        await focused(search)
        const listReload = historyResponse('GET', 'command-history')
        deletion.release()
        await status('Deleted 2 entries.')
        assert.equal((await listReload).ok(), true)
        await exchange.waitFor({ state: 'hidden' })
        // Let the next frame's focus action run before checking the focused control.
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)))
        await focused(search)
      })
      for (const failDelete of [false, true]) {
        await check(`row A ${failDelete ? '503' : 'success'} leaves row B’s question and focus intact`, {
          failDelete,
        }, async () => {
          const aQuestion = await rowQuestion()
          const bRow = rows.filter({ hasText: 'Open the notes.' })
          const bQuestion = bRow.getByRole('group', { name: 'Delete this entry?' })
          const bCancel = bQuestion.getByRole('button', { name: 'Cancel', exact: true })
          const bDelete = bQuestion.getByRole('button', { name: 'Delete', exact: true })
          const deletion = holdResponse('command-history/delete')
          await aQuestion.getByRole('button', { name: 'Delete', exact: true }).click()
          await deletion.requested
          await bRow.getByRole('button', { name: 'Delete this entry', exact: true }).click()
          await focused(bCancel)
          assert.equal(await bDelete.isEnabled(), true)
          assert.deepEqual(bodies('delete'), [exchangeDelete])

          const response = historyResponse('POST', 'command-history/delete')
          deletion.release()
          assert.equal((await response).status(), failDelete ? 503 : 200)
          const error = 'Could not delete. Fixture delete failure.'
          if (failDelete) {
            await exchange.getByRole('alert').getByText(error, { exact: true }).waitFor()
          } else {
            await exchange.waitFor({ state: 'hidden' })
          }
          // Let any focus action scheduled by the completed delete run first.
          await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)))
          const state = {
            questionVisible: await bQuestion.isVisible(),
            cancelFocused: await bCancel.and(page.locator(':focus')).count() === 1,
            deleteEnabled: await bDelete.and(page.locator(':enabled')).count() === 1,
            rowErrors: await bRow.getByRole('alert').count(),
          }
          if (failDelete) state.errorCopies = await section.getByText(error, { exact: true }).count()
          assert.deepEqual(state, {
            questionVisible: true, cancelFocused: true, deleteEnabled: true, rowErrors: 0,
            ...(failDelete ? { errorCopies: 1 } : {}),
          }, 'Row A’s delete changed row B’s question, focus, or the scope of the error')
        })
      }
      await check('deleting the first row of a day keeps focus on the second row’s Delete button', {
        records: entries.slice(0, 3),
      }, async () => {
        const firstQuestion = await rowQuestion()
        const secondRow = rows.filter({ hasText: 'Open the notes.' })
        const secondQuestion = secondRow.getByRole('group', { name: 'Delete this entry?' })
        const secondDelete = secondQuestion.getByRole('button', { name: 'Delete', exact: true })
        const deletion = holdResponse('command-history/delete')
        await firstQuestion.getByRole('button', { name: 'Delete', exact: true }).click()
        await deletion.requested
        await secondRow.getByRole('button', { name: 'Delete this entry', exact: true }).click()
        await focused(secondQuestion.getByRole('button', { name: 'Cancel', exact: true }))
        await secondDelete.focus()
        await focused(secondDelete)

        deletion.release()
        await status('Deleted 2 entries.')
        await exchange.waitFor({ state: 'hidden' })
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)))
        assert.equal(await secondQuestion.isVisible(), true, 'The second row’s question closed')
        assert.deepEqual(await page.locator(':focus').allTextContents(), ['Delete'], 'Focus moved off the second row’s Delete button')
      })
      await check('inline delete 503 reloads the list and reports the unfinished delete in the page status', { failDelete: true }, async () => {
        const question = await rowQuestion()
        const listReload = historyResponse('GET', 'command-history')
        await question.getByRole('button', { name: 'Delete', exact: true }).click()
        const alert = exchange.getByRole('alert').getByText('Could not delete. Fixture delete failure.', { exact: true })
        await alert.waitFor()
        // The page status says it in other words, so the row's alert is the only copy of the error text.
        await status('The delete did not finish. The list shows what is left.')
        assert.equal((await listReload).ok(), true)
        assert.deepEqual(reads(), [{ facets: '1' }, { facets: '1' }])
        assert.equal(await exchange.locator('.history-words').count(), 2)
        assert.deepEqual(bodies('delete'), [exchangeDelete])
      })
      await check('inline delete 503 shows the server error only once', { failDelete: true }, async () => {
        const error = 'Fixture delete failure.'
        const question = await rowQuestion()
        await question.getByRole('button', { name: 'Delete', exact: true }).click()
        await question.getByRole('alert').getByText(`Could not delete. ${error}`, { exact: true }).waitFor()
        await notice.getByText(/^The delete did not finish\./).waitFor()
        const errorCopies = (await section.innerText()).split(error).length - 1
        assert.equal(errorCopies, 1, 'The command history section repeats the server error')
      })
      await check('a failed row delete keeps focus inside the unchanged row after reload', {
        failDelete: true,
      }, async () => {
        const question = await rowQuestion()
        const button = question.getByRole('button', { name: 'Delete', exact: true })
        await button.focus()
        await focused(button)
        const deletion = historyResponse('POST', 'command-history/delete')
        const reload = historyResponse('GET', 'command-history')
        const pending = holdResponse('command-history/delete')
        await button.click()
        await pending.requested
        await question.getByRole('button', { name: 'Deleting…', exact: true }).waitFor()
        pending.release()
        const rejected = await deletion
        assert.equal(rejected.status(), 503)
        assert.deepEqual(await rejected.json(), { error: 'Fixture delete failure.' })
        const reloaded = await reload
        assert.equal(reloaded.status(), 200)
        assert.equal(await reloaded.finished(), null)
        await status('The delete did not finish. The list shows what is left.')
        assert.deepEqual(await exchange.locator('.history-words').allTextContents(), ['Set a reminder.', 'Your reminder is set.'])
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)))
        const rowControls = exchange.getByRole('button', { name: /^(Cancel|Delete|Delete this exchange)$/ })
        assert.deepEqual({
          focusOnBody: await page.evaluate(() => document.activeElement === document.body),
          rowControlFocused: await rowControls.and(page.locator(':focus')).count() === 1,
        }, { focusOnBody: false, rowControlFocused: true }, 'The failed delete lost focus from the unchanged row')
      })
      await check('a partial row delete focuses its trash button when the row moves to the previous day', {
        records: [
          { ...entries[0], time: Date.parse('2026-11-01T00:00:10Z') },
          { ...entries[1], time: Date.parse('2026-10-31T23:59:50Z') },
        ],
        timeZone: 'UTC', partialDelete: true,
      }, async () => {
        const dayHeading = section.locator('.audit-day h4')
        await section.getByRole('heading', { name: 'Today', exact: true }).waitFor()
        assert.deepEqual(await dayHeading.allTextContents(), ['Today'])
        assert.equal(await rows.count(), 1)
        const key = await exchange.getAttribute('data-key')
        const question = await rowQuestion()
        const button = question.getByRole('button', { name: 'Delete', exact: true })
        await button.focus()
        await focused(button)
        const deletion = historyResponse('POST', 'command-history/delete')
        const pending = holdResponse('command-history/delete')
        await button.click()
        await pending.requested
        await question.getByRole('button', { name: 'Deleting…', exact: true }).waitFor()
        pending.release()
        const rejected = await deletion
        assert.equal(rejected.status(), 503)
        assert.deepEqual(await rejected.json(), { error: partialDeleteError })
        await section.getByRole('heading', { name: 'Yesterday', exact: true }).waitFor()
        assert.deepEqual(await dayHeading.allTextContents(), ['Yesterday'])
        assert.equal(await rows.count(), 1)
        assert.equal(await exchange.getAttribute('data-key'), key)
        assert.deepEqual(await exchange.locator('.history-words').allTextContents(), ['Set a reminder.'])
        const trash = exchange.getByRole('button', { name: 'Delete this entry', exact: true })
        await trash.waitFor()
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)))
        assert.deepEqual({
          focusOnBody: await page.evaluate(() => document.activeElement === document.body),
          trashFocused: await trash.and(page.locator(':focus')).count() === 1,
        }, { focusOnBody: false, trashFocused: true }, 'The row moved to the previous day without restoring focus to its trash button')
      })
      await check('a partial row delete keeps its count visible after the exchange changes', {
        records: crossMonthExchange, partialDelete: true,
      }, async () => {
        const question = await rowQuestion()
        const reload = holdResponse('command-history', 'GET')
        const deletion = historyResponse('POST', 'command-history/delete')
        const countText = '1 entry was deleted before an error'
        const countCopies = async () => (await section.innerText()).split(countText).length - 1
        await question.getByRole('button', { name: 'Delete', exact: true }).click()
        assert.equal((await deletion).status(), 503)
        await reload.requested
        await question.getByRole('alert').getByText(countText, { exact: false }).waitFor()
        assert.equal(await countCopies(), 1, 'The open row alert should be the only copy of the partial count')

        reload.release()
        await section.getByText(/\b1 entry since\b/).waitFor()
        await question.waitFor({ state: 'hidden' })
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), ['Set a reminder.'])
        const pageStatus = notice.and(section.getByRole('status'))
        assert.match(await pageStatus.innerText(), /The delete did not finish/)
        assert.deepEqual({
          copies: await countCopies(),
          visibleInPageStatus: await pageStatus.getByText(countText, { exact: false }).isVisible(),
        }, { copies: 1, visibleInPageStatus: true }, 'The partial count disappeared when the exchange changed')
        // Focus was on the closed question's Delete button: it goes back to the row's trash button, not the page body.
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)))
        await focused(rows.filter({ hasText: 'Set a reminder.' }).getByRole('button', { name: /^Delete this / }))
      })
      await check('a partial row delete keeps its count visible after the row leaves the list', {
        records: crossMonthExchange, partialDelete: 'all',
      }, async () => {
        const question = await rowQuestion()
        const countText = '2 entries were deleted before an error'
        await question.getByRole('button', { name: 'Delete', exact: true }).click()
        await section.getByRole('heading', { name: 'No commands yet' }).waitFor()
        const pageStatus = notice.and(section.getByRole('status'))
        assert.equal(await pageStatus.innerText(), `The delete did not finish. ${partialDeleteAllError}`)
        assert.equal((await section.innerText()).split(countText).length - 1, 1, 'The count shows more or less than once')
        // The focused Delete button left the page with its row: focus goes to the section heading.
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)))
        await focused(section.getByRole('heading', { name: 'Command history', exact: true }))
      })

      const rowB = rows.filter({ hasText: entries[2].text })
      const rowC = rows.filter({ hasText: entries[3].text })
      const twoRows = { records: [entries[2], ...crossMonthExchange], timeZone: 'UTC' }
      const success = 'Deleted 1 entry.'
      const unfinishedPartial = `The delete did not finish. ${partialDeleteError}`
      const pageStatus = section.getByRole('status')
      const copies = (text, message) => text.split(message).length - 1
      const sectionCopies = async message => copies(await section.innerText(), message)

      async function startRowDelete(row) {
        await row.getByRole('button', { name: /^Delete this / }).click()
        const deletion = holdResponse('command-history/delete')
        await row.getByRole('group').getByRole('button', { name: 'Delete', exact: true }).click()
        await deletion.requested
        return deletion
      }

      async function releaseDelete(deletion, expectedStatus) {
        const request = await deletion.requested
        const response = page.waitForResponse(answer => answer.request() === request)
        deletion.release()
        assert.equal((await response).status(), expectedStatus)
      }

      async function failAAndDeleteB({ failureStatus = 503, latestReloadFirst = false } = {}) {
        const deleteA = await startRowDelete(exchange)
        const deleteB = await startRowDelete(rowB)
        const reloadA = holdResponse('command-history', 'GET')
        await releaseDelete(deleteA, failureStatus)
        await reloadA.requested
        if (failureStatus === 503) {
          await exchange.getByRole('alert').filter({ hasText: partialDeleteError }).waitFor()
          assert.equal(await sectionCopies(partialDeleteError), 1, 'Only the open row alert should show the partial error')
        }

        const reloadB = holdResponse('command-history', 'GET')
        await releaseDelete(deleteB, 200)
        await reloadB.requested
        const newestList = section.getByText(failureStatus === 409 ? /\b2 entries since\b/ : /\b1 entry since\b/)
        for (const reload of latestReloadFirst ? [reloadB, reloadA] : [reloadA, reloadB]) {
          reload.release()
          await reload.finished
          if (reload === reloadB) await newestList.waitFor()
        }
        await exchange.getByRole('group').waitFor({ state: 'hidden' })
        await rowB.waitFor({ state: 'hidden' })
      }

      await check('a partial row delete survives a concurrent success', {
        ...twoRows, deleteOutcomes: ['partial', 'success'],
      }, async () => {
        await failAAndDeleteB()
        const text = await pageStatus.innerText()
        const visible = await section.innerText()
        assert.deepEqual({
          noticeThenFailure: text.startsWith(success) && text.slice(success.length).includes(unfinishedPartial),
          successCopies: copies(visible, success),
          partialCopies: copies(visible, '1 entry was deleted before an error'),
        }, { noticeThenFailure: true, successCopies: 1, partialCopies: 1 },
        `The partial delete message should follow the success notice once. Page status was ${JSON.stringify(text)}`)
      })

      async function releaseHistoryRead(heldRead, expectedStatus = 200) {
        const request = await heldRead.requested
        const response = page.waitForResponse(answer => answer.request() === request)
        heldRead.release()
        const answer = await response
        assert.equal(answer.status(), expectedStatus)
        const result = await answer.json()
        // Give the browser a render after it receives the JSON, even when it discards the answer.
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
        return result
      }

      const settingsSearch = settings.getByRole('searchbox', { name: 'Search settings' })
      const settingsSearchResults = word => settings.getByText(`Results for “${word}”`, { exact: true })
      const settingsHistory = { records: entries.slice(2) }
      const partialCount = '1 entry was deleted before an error'

      await check('Settings search shows current history with at most one extra list GET', settingsHistory, async () => {
        const deletion = await startRowDelete(rowB)
        await settingsSearch.fill('font')
        await settingsSearchResults('font').waitFor()
        await section.waitFor({ state: 'hidden' })
        await releaseDelete(deletion, 200)
        await deletion.finished

        const beforeReshow = reads().length
        await settingsSearch.fill('')
        await rowC.waitFor()
        await rowB.waitFor({ state: 'hidden' })
        const addedReads = reads().slice(beforeReshow)
        assert.ok(addedReads.length <= 1, `Re-show sent ${addedReads.length} list GETs`)
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), [entries[3].text])
      })

      async function assertSettingsDeleteResult(message) {
        const result = pageStatus.filter({ hasText: message })
        // Report both missing status and stale rows when the response loses its Settings section.
        await Promise.allSettled([rowB.waitFor({ state: 'hidden' }), result.waitFor()])
        await rowC.waitFor()
        assert.deepEqual({
          deletedTextCopies: await section.getByText(entries[2].text, { exact: true }).count(),
          statusVisible: await result.isVisible(),
          resultCopies: await sectionCopies(message),
        }, { deletedTextCopies: 0, statusVisible: true, resultCopies: 1 })
      }

      for (const { outcome, code, message } of [
        { outcome: 'success', code: 200, message: success },
        { outcome: 'partial', code: 503, message: partialCount },
      ]) {
        await check(`Settings search preserves a pending row delete and its ${outcome} result`, {
          ...settingsHistory, deleteOutcomes: [outcome],
        }, async () => {
          const deletion = await startRowDelete(rowB)
          await settingsSearch.fill('font')
          await settingsSearchResults('font').waitFor()
          await section.waitFor({ state: 'hidden' })
          await settingsSearch.fill('')
          await rowB.waitFor()

          // The fixture answers the reload normally after the held delete is released.
          await releaseDelete(deletion, code)
          await assertSettingsDeleteResult(message)
        })
      }

      async function goToSettingsPage(group, title) {
        if (width < 800) await settings.getByRole('button', { name: 'All settings', exact: true }).click()
        await settings.locator(`[data-group="${group}"]:visible`).click()
        await settings.getByRole('heading', { name: title, exact: true, level: 3 }).waitFor()
      }

      await check('returning from General shows a row delete result that arrived while away', settingsHistory, async () => {
        const deletion = await startRowDelete(rowB)
        await goToSettingsPage('general', 'General')
        await section.waitFor({ state: 'hidden' })
        await releaseDelete(deletion, 200)
        await deletion.finished
        await goToSettingsPage('voice', 'Voice')
        await assertSettingsDeleteResult(success)
      })

      await check('Settings search for history shows Command history and its rows', settingsHistory, async () => {
        await rowB.waitFor()
        await settingsSearch.fill('history')
        await settingsSearchResults('history').waitFor()
        await heading.waitFor()
        await rowC.waitFor()
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), [entries[2].text, entries[3].text])
      })

      async function startWholeAndFilteredDeletes() {
        const [answer, prompt] = crossMonthExchange
        await rowTrash.waitFor()
        const whole = await startRowDelete(exchange)
        await search.fill(prompt.text)
        await exchange.getByRole('button', { name: 'Delete this entry', exact: true }).waitFor()
        assert.equal(await section.getByText(answer.answer, { exact: true }).count(), 0)
        const filtered = await startRowDelete(exchange)
        assert.deepEqual(bodies('delete'), [[prompt, answer], [prompt]].map(records => ({
          entries: records.map(({ id, time }) => ({ id, time })), confirm: confirmation(records),
        })))
        return { whole, filtered }
      }

      const conflictStatus = 'That entry changed on the server'
      const conflictAlert = 'This entry changed on the server'
      for (const { name, outcome, code, message, reverse } of [
        { name: 'the same exchange keeps its partial delete and later conflict', outcome: 'conflict', code: 409, message: conflictStatus },
        { name: 'the same exchange keeps its partial delete and later 503', outcome: 'fail', code: 503, message: deleteError },
        // Here the 409 must leave the whole exchange intact so the held partial delete can still use its token.
        { name: 'the same exchange keeps its conflict and later partial delete', outcome: 'conflict-without-change', code: 409, message: conflictStatus, reverse: true },
        { name: 'the same exchange keeps its partial delete and later success', outcome: 'success', code: 200, message: success },
      ]) {
        await check(name, { ...twoRows, deleteOutcomes: ['partial', outcome] }, async () => {
          const { whole, filtered } = await startWholeAndFilteredDeletes()

          const responses = [[whole, 503], [filtered, code]]
          if (reverse) responses.reverse()
          for (const [deletion, responseCode] of responses) {
            const reload = holdResponse('command-history', 'GET')
            await releaseDelete(deletion, responseCode)
            await releaseHistoryRead(reload)
          }

          const visible = await section.innerText()
          const statusText = (await notice.allTextContents()).join(' ')
          const alertText = (await exchange.getByRole('alert').allTextContents()).join(' ')
          assert.deepEqual({
            partialCopies: copies(visible, '1 entry was deleted before an error'),
            secondCopies: copies(visible, message) + (code === 409 ? copies(visible, conflictAlert) : 0),
            secondInStatusOrAlert: statusText.includes(message) ||
              (code !== 200 && alertText.includes(code === 409 ? conflictAlert : message)),
          }, { partialCopies: 1, secondCopies: 1, secondInStatusOrAlert: true },
          `Both delete results should appear once. Status: ${JSON.stringify(statusText)}. Row alert: ${JSON.stringify(alertText)}`)
        })
      }

      await check('a row success stays in the status before and after a later row failure reloads', {
        ...twoRows, deleteOutcomes: ['partial', 'success'],
      }, async () => {
        // A is pending when B succeeds: opening a question clears the notice, so A's question opens first.
        const deleteA = await startRowDelete(exchange)
        const deleteB = await startRowDelete(rowB)
        const reloadB = holdResponse('command-history', 'GET')
        await releaseDelete(deleteB, 200)
        await releaseHistoryRead(reloadB)
        await section.getByText(/\b2 entries since\b/).waitFor()
        await status(success)

        const reloadA = holdResponse('command-history', 'GET')
        await releaseDelete(deleteA, 503)
        await reloadA.requested
        const question = exchange.getByRole('group', { name: 'Delete this exchange?' })
        await question.getByRole('alert').getByText(partialDeleteError, { exact: false }).waitFor()
        const statusWhileOpen = await pageStatus.innerText()
        await releaseHistoryRead(reloadA)
        await question.waitFor({ state: 'hidden' })
        await section.getByText(/\b1 entry since\b/).waitFor()

        assert.deepEqual({
          statusWhileOpen,
          statusAfterReload: await pageStatus.innerText(),
          successCopies: await sectionCopies(success),
          partialCopies: await sectionCopies(partialDeleteError),
        }, {
          statusWhileOpen: `${success} The delete did not finish. The list shows what is left.`,
          statusAfterReload: `${success} ${unfinishedPartial}`,
          successCopies: 1,
          partialCopies: 1,
        })
      })

      await check('two conflicts on the same exchange show one 409 line', {
        ...twoRows, deleteOutcomes: ['conflict', 'conflict'],
      }, async () => {
        const { whole, filtered } = await startWholeAndFilteredDeletes()
        for (const deletion of [whole, filtered]) {
          const reload = holdResponse('command-history', 'GET')
          await releaseDelete(deletion, 409)
          await releaseHistoryRead(reload)
        }
        await exchange.getByRole('group').waitFor({ state: 'hidden' })
        const message = 'That entry changed on the server, so nothing was deleted. Check it, then delete again.'
        assert.equal(await pageStatus.innerText(), message)
        assert.equal(await sectionCopies(conflictStatus) + await sectionCopies(conflictAlert), 1)
      })

      await check('two row delete failures survive a third row’s success', {
        records: [...entries.slice(2), ...crossMonthExchange], timeZone: 'UTC',
        deleteOutcomes: ['partial', 'fail', 'success'],
      }, async () => {
        const deleteA = await startRowDelete(exchange)
        const deleteC = await startRowDelete(rowC)
        const reloadA = holdResponse('command-history', 'GET')
        await releaseDelete(deleteA, 503)
        await reloadA.requested
        const reloadC = holdResponse('command-history', 'GET')
        await releaseDelete(deleteC, 503)
        await reloadC.requested
        await rowC.getByRole('alert').filter({ hasText: deleteError }).waitFor()

        const deleteB = await startRowDelete(rowB)
        const reloadB = holdResponse('command-history', 'GET')
        await releaseDelete(deleteB, 200)
        await reloadB.requested
        for (const reload of [reloadA, reloadC, reloadB]) {
          reload.release()
          await reload.finished
        }
        await section.getByText(/\b2 entries since\b/).waitFor()
        await exchange.getByRole('group').waitFor({ state: 'hidden' })

        const text = await pageStatus.innerText()
        const cOpen = await rowC.getByRole('group').isVisible()
        assert.deepEqual({
          successInStatus: text.startsWith(success),
          partialInStatus: text.includes(unfinishedPartial),
          partialCopies: await sectionCopies(partialDeleteError),
          failureInExpectedPlace: cOpen
            ? await rowC.getByRole('alert').filter({ hasText: deleteError }).isVisible()
            : text.includes(`The delete did not finish. ${deleteError}`),
          failureCopies: await sectionCopies(deleteError),
        }, { successInStatus: true, partialInStatus: true, partialCopies: 1, failureInExpectedPlace: true, failureCopies: 1 },
        `Both failed deletes should be visible once after the success. Page status was ${JSON.stringify(text)}`)
      })

      await check('the partial delete message survives when the success reload answers first', {
        ...twoRows, deleteOutcomes: ['partial', 'success'],
      }, async () => {
        await failAAndDeleteB({ latestReloadFirst: true })
        assert.equal(await sectionCopies(partialDeleteError), 1,
          `The partial delete message should appear once after the success reload answers first. Page status was ${JSON.stringify(await pageStatus.innerText())}`)
      })

      await check('retrying the remaining row clears its partial delete message', {
        ...twoRows, deleteOutcomes: ['partial', 'success', 'success'],
      }, async () => {
        await failAAndDeleteB()
        const before = await sectionCopies(partialDeleteError)
        const retry = await startRowDelete(exchange)
        await releaseDelete(retry, 200)
        await emptyHistory.waitFor()
        assert.deepEqual({
          copiesBeforeRetry: before,
          copiesAfterRetry: await sectionCopies(partialDeleteError),
          statusAfterRetry: await pageStatus.innerText(),
        }, { copiesBeforeRetry: 1, copiesAfterRetry: 0, statusAfterRetry: success },
        'The partial delete message should be present before retry and clear after deleting the remaining entry')
      })

      async function openWordDelete(word, countText) {
        await openBulk()
        await dialog.getByRole('radio', { name: 'A word' }).check()
        await keyword.fill(word)
        await dialog.getByText(countText, { exact: true }).waitFor()
      }

      async function reopenHistorySettings(fromDeleteDialog = false) {
        if (fromDeleteDialog) {
          await dialog.getByRole('button', { name: 'Deleting…', exact: true }).waitFor()
          // The busy modal blocks a pointer click on Settings. Browser Back can leave both layers.
          await page.goBack()
          await page.goBack()
        } else {
          await settings.getByRole('button', { name: 'Close settings', exact: true }).click()
        }
        await settings.waitFor({ state: 'detached' })
        await openHistorySettings(width)
      }

      for (const mode of ['row', 'A word']) {
        await check(`reopened Settings reflects a pending ${mode} delete after it succeeds`, settingsHistory, async () => {
          let deletion
          if (mode === 'row') {
            deletion = await startRowDelete(rowB)
          } else {
            await openWordDelete('notes', '1 entry will be deleted.')
            deletion = holdResponse('command-history/delete')
            await submit.click()
            await deletion.requested
          }
          await reopenHistorySettings(mode !== 'row')
          await rowC.waitFor()
          await releaseDelete(deletion, 200)
          await rowB.waitFor({ state: 'hidden' })
          // A bulk success takes all rows off until its reload answers; wait for the reloaded list.
          await rowC.waitFor()
          assert.deepEqual(await rows.locator('.history-words').allTextContents(), [entries[3].text])
        })
      }

      for (const second of ['row', 'bulk']) {
        await check(`reopened Settings updates after a row delete while a ${second} delete is held`, settingsHistory, async () => {
          const first = await startRowDelete(rowB)
          let last
          if (second === 'row') {
            last = await startRowDelete(rowC)
          } else {
            await openWordDelete('calendar', '1 entry will be deleted.')
            last = holdResponse('command-history/delete')
            await submit.click()
            await last.requested
          }
          await reopenHistorySettings(second === 'bulk')
          await rowB.waitFor()
          await rowC.waitFor()

          await releaseDelete(first, 200)
          // Capture the result before releasing the second delete, even if the first row stays.
          await Promise.allSettled([rowB.waitFor({ state: 'hidden' })])
          await rowC.waitFor()
          const wordsWhileHeld = await rowWords.allTextContents()

          await releaseDelete(last, 200)
          await emptyHistory.waitFor()
          assert.deepEqual(await rowWords.allTextContents(), [])
          assert.deepEqual(wordsWhileHeld, [entries[3].text], 'The first deleted row stayed until the second delete answered')
        })
      }

      async function releasePartialRowToStatus(deletion, remaining = /\b2 entries since\b/) {
        await releaseDelete(deletion, 503)
        await section.getByText(remaining).waitFor()
        await exchange.getByRole('group', { name: 'Delete this exchange?' }).waitFor({ state: 'hidden' })
        assert.ok((await notice.innerText()).includes(unfinishedPartial))
        assert.equal(await sectionCopies(partialDeleteError), 1, 'The row failure should appear once in the page status')
      }

      async function finishBulkDelete(remaining = /\b1 entry since\b/) {
        const deletion = historyResponse('POST', 'command-history/delete')
        await submit.click()
        assert.equal((await deletion).status(), 200)
        await dialog.waitFor({ state: 'hidden' })
        await section.getByText(remaining).waitFor()
      }

      await check('a bulk success stays in the status after a later partial row failure', {
        ...twoRows, records: [entries[2], { ...entries[3], text: 'Check the notes.' }, ...crossMonthExchange],
        deleteOutcomes: ['partial', 'success'],
      }, async () => {
        const deletion = await startRowDelete(exchange)
        await openWordDelete('notes', '2 entries will be deleted.')
        await finishBulkDelete(/\b2 entries since\b/)
        const bulkSuccess = 'Deleted 2 entries.'
        await status(bulkSuccess)

        await releasePartialRowToStatus(deletion, /\b1 entry since\b/)
        assert.equal(await pageStatus.innerText(), `${bulkSuccess} ${unfinishedPartial}`)
        assert.equal(await sectionCopies(bulkSuccess), 1)
      })

      await check('bulk success clears only the earlier failure from the same exchange', {
        ...twoRows, deleteOutcomes: ['partial', 'fail', 'success'],
      }, async () => {
        const { whole, filtered } = await startWholeAndFilteredDeletes()
        await releasePartialRowToStatus(whole)

        // Show the other entry so the held subset delete can report its error in the page status.
        await search.fill('notes')
        await rowB.waitFor()
        await exchange.waitFor({ state: 'hidden' })
        await openWordDelete('notes', '1 entry will be deleted.')

        const reload = holdResponse('command-history', 'GET')
        await releaseDelete(filtered, 503)
        await releaseHistoryRead(reload)
        await dialog.waitFor()
        await notice.filter({ hasText: deleteError }).waitFor()
        await finishBulkDelete()

        assert.deepEqual({
          status: await notice.innerText(),
          newFailureCopies: await sectionCopies(deleteError),
          earlierFailureCopies: await sectionCopies(partialDeleteError),
        }, {
          status: `${success} The delete did not finish. ${deleteError}`,
          newFailureCopies: 1,
          earlierFailureCopies: 0,
        })
      })

      await check('bulk success keeps a row failure that arrived while the dialog was open', {
        ...twoRows, deleteOutcomes: ['partial', 'success'],
      }, async () => {
        const deletion = await startRowDelete(exchange)
        await openWordDelete('notes', '1 entry will be deleted.')
        await releasePartialRowToStatus(deletion)
        await finishBulkDelete()
        const text = await pageStatus.innerText()
        assert.deepEqual({
          bulkNotices: copies(text, success),
          partialInStatus: text.includes(unfinishedPartial),
          partialCopies: await sectionCopies('1 entry was deleted before an error'),
        }, { bulkNotices: 1, partialInStatus: true, partialCopies: 1 },
        `Bulk success should keep the new row failure once. Page status was ${JSON.stringify(text)}`)
      })

      await check('bulk success clears a row failure that was in the status before the dialog opened', {
        ...twoRows, deleteOutcomes: ['partial', 'success'],
      }, async () => {
        const deletion = await startRowDelete(exchange)
        await releasePartialRowToStatus(deletion)
        await openWordDelete('notes', '1 entry will be deleted.')
        await finishBulkDelete()
        assert.equal(await pageStatus.innerText(), success)
        assert.equal(await sectionCopies(partialDeleteError), 0, 'The prior row failure should be gone')
      })

      await check('reopening a failed row question keeps its message visible once', {
        ...twoRows, deleteOutcomes: ['fail'],
      }, async () => {
        const deletion = await startRowDelete(exchange)
        await releaseDelete(deletion, 503)
        const question = exchange.getByRole('group', { name: 'Delete this exchange?' })
        const alert = question.getByRole('alert').filter({ hasText: deleteError })
        await alert.waitFor()
        assert.equal(await sectionCopies(deleteError), 1, 'The open row alert should show the failure once')

        await question.getByRole('button', { name: 'Cancel', exact: true }).click()
        await status(`The delete did not finish. ${deleteError}`)
        assert.equal(await sectionCopies(deleteError), 1, 'Cancel should move the failure to the page status once')

        await rowQuestion()
        assert.equal(await sectionCopies(deleteError), 1, 'Reopening the question should keep the row failure visible once')
        assert.ok(await pageStatus.getByText(deleteError, { exact: false }).isVisible())
        assert.equal(await alert.count(), 0, 'The reopened question should have no row alert')
      })

      await check('bulk partial failure stays in the dialog after a concurrent row success reloads', {
        ...twoRows, deleteOutcomes: ['success', 'partial'],
      }, async () => {
        const rowDeletion = await startRowDelete(rowB)
        await openWordDelete('reminder', '2 entries will be deleted.')
        const bulkDeletion = historyResponse('POST', 'command-history/delete')
        await submit.click()
        const response = await bulkDeletion
        assert.equal(response.status(), 503)
        assert.deepEqual(await response.json(), { error: partialDeleteError })
        const alert = dialog.getByRole('alert').filter({ hasText: partialDeleteError })
        await alert.waitFor()
        await section.getByText(/\b2 entries since\b/).waitFor()
        await dialog.getByText('1 entry will be deleted.', { exact: true }).waitFor()
        assert.equal(await sectionCopies(partialDeleteError), 1, 'The dialog should show the bulk failure once')

        await releaseDelete(rowDeletion, 200)
        await section.getByText(/\b1 entry since\b/).waitFor()
        await rowB.waitFor({ state: 'hidden' })
        assert.deepEqual({
          dialogAlertVisible: await alert.isVisible(),
          partialCopies: await sectionCopies(partialDeleteError),
        }, { dialogAlertVisible: true, partialCopies: 1 }, 'The row success reload should keep the bulk failure in the dialog once')
      })

      await check('a row delete conflict survives a concurrent success', {
        ...twoRows, deleteOutcomes: ['conflict', 'success'],
      }, async () => {
        await failAAndDeleteB({ failureStatus: 409 })
        const conflictMessage = 'That entry changed on the server, so nothing was deleted.'
        assert.equal(await sectionCopies(conflictMessage), 1,
          `The conflict message should appear once after both reloads. Page status was ${JSON.stringify(await pageStatus.innerText())}`)
      })

      await check('inline delete 409 shows the row alert and reloads the list', { conflict: true }, async () => {
        const question = await rowQuestion()
        const reload = holdResponse('command-history', 'GET')
        await question.getByRole('button', { name: 'Delete', exact: true }).click()
        await question.getByRole('alert').getByText(/This entry changed on the server\. The list is reloading\./).waitFor()
        await reload.requested
        const response = historyResponse('GET', 'command-history')
        reload.release()
        assert.equal((await response).ok(), true)
        await question.waitFor({ state: 'hidden' })
        await focused(rowTrash)
        assert.deepEqual(reads(), [{ facets: '1' }, { facets: '1' }])
        assert.deepEqual(bodies('delete'), [exchangeDelete])
        await notice.getByText('That entry changed on the server, so nothing was deleted. Check it, then delete again.', { exact: true }).waitFor()
      })
      await check('a row delete conflict restores focus to the trash button when the exchange moves to the previous day', {
        records: crossMonthExchange, timeZone: 'UTC',
      }, async () => {
        const today = section.getByRole('heading', { name: 'Today', exact: true })
        await today.waitFor()
        assert.equal(await rows.count(), 1)
        const question = await rowQuestion()
        const button = question.getByRole('button', { name: 'Delete', exact: true })
        const [answer] = crossMonthExchange
        history.replaceRecord(answer, { time: Date.parse('2026-10-31T23:59:59.500Z') })
        const deletion = historyResponse('POST', 'command-history/delete')
        const reload = holdResponse('command-history', 'GET')
        await button.focus()
        await button.press('Enter')
        assert.equal((await deletion).status(), 409)
        await reload.requested
        await today.waitFor()

        reload.release()
        await section.getByRole('heading', { name: 'Yesterday', exact: true }).waitFor()
        assert.equal(await today.count(), 0)
        assert.equal(await rows.count(), 1)
        assert.deepEqual(await exchange.locator('.history-words').allTextContents(), ['Set a reminder.', 'Your reminder is set.'])
        await focused(rowTrash)
      })
      await check('inline delete rejects a text replacement under the same id and time', {}, async () => {
        const question = await rowQuestion()
        const replacement = 'Set a timer instead.'
        history.replaceRecord(entries[1], { text: replacement })
        const reload = holdResponse('command-history', 'GET')
        const response = historyResponse('POST', 'command-history/delete')
        await question.getByRole('button', { name: 'Delete', exact: true }).click()
        const rejected = await response
        assert.equal(rejected.status(), 409)
        assert.equal((await rejected.json()).matches, 2)
        await question.getByRole('alert').getByText(/This entry changed on the server/).waitFor()
        await reload.requested
        assert.deepEqual(bodies('delete'), [exchangeDelete])
        reload.release()
        await rows.filter({ hasText: replacement }).getByText('Your reminder is set.', { exact: true }).waitFor()
        // The stored line changed, so the question for the old words closes; the page status keeps the reason.
        await question.waitFor({ state: 'hidden' })
        await notice.getByText('That entry changed on the server, so nothing was deleted. Check it, then delete again.', { exact: true }).waitFor()
      })
      await check('a missing line token shows the row alert and sends no delete', { omitTokenFor: 'question' }, async () => {
        const question = await rowQuestion()
        await question.getByRole('button', { name: 'Delete', exact: true }).click()
        await question.getByRole('alert').getByText('Could not delete. This entry came without its check. Reload the list, then try again.', { exact: true }).waitFor()
        assert.deepEqual(bodies('delete'), [])
      })
      await check('deleting the only exchange returns focus to the history heading', { records: entries.slice(0, 2) }, async () => {
        const question = await rowQuestion()
        assert.equal(await rows.count(), 1)
        const button = question.getByRole('button', { name: 'Delete', exact: true })
        await button.focus()
        await button.press('Enter')
        await status('Deleted 2 entries.')
        await section.getByText('No commands yet', { exact: true }).waitFor()
        await focused(heading)
        assert.equal(await heading.getAttribute('tabindex'), '-1')
        assert.deepEqual(reads(), [{ facets: '1' }, { facets: '1' }])
      })
      await check('Days defaults to today and counts the local date in the Tether zone', {}, async () => {
        await exchange.waitFor()
        await openBulk()
        const { today, scope } = expectedDay()
        assert.equal(await dialog.getByRole('radio', { name: 'Days' }).isChecked(), true)
        assert.equal(await dialog.getByLabel('From', { exact: true }).inputValue(), today)
        assert.equal(await dialog.getByLabel('To', { exact: true }).inputValue(), today)
        await dialog.getByText('4 entries will be deleted.', { exact: true }).waitFor()
        assert.deepEqual(bodies('count'), [scope])
        await shot(`bulk-days-${width}`)
      })
      await check('returning to Days waits for a fresh count before enabling Delete', {}, async () => {
        await openBulk()
        const days = dialog.getByRole('radio', { name: 'Days' })
        await dialog.getByText('4 entries will be deleted.', { exact: true }).waitFor()
        await dialog.getByRole('radio', { name: 'Everything' }).check()
        await dialog.getByRole('button', { name: 'Delete all 4 entries', exact: true }).waitFor()
        const recount = holdResponse('command-history/count')
        await days.check()
        await recount.requested
        await dialog.getByText('Counting…', { exact: true }).waitFor()
        assert.equal(await submit.isDisabled(), true)
        assert.equal(await dialog.getByText(/entr(?:y|ies) will be deleted\./).count(), 0)
        const { scope } = expectedDay()
        assert.deepEqual(bodies('count'), [scope, { all: true }, scope])
        recount.release()
        await dialog.getByText('4 entries will be deleted.', { exact: true }).waitFor()
        assert.equal(await submit.isEnabled(), true)
      })
      let pendingZone
      await check('Days waits for the confirmed Tether zone and counts its local date', {}, async () => {
        await pendingZone.requested
        await openBulk()
        const from = dialog.getByLabel('From', { exact: true })
        const to = dialog.getByLabel('To', { exact: true })
        const cachedDay = expectedDay(cachedZone).today
        const { today, scope } = expectedDay()
        assert.notEqual(cachedDay, today)
        await dialog.getByText('Loading Tether’s time zone…', { exact: true }).waitFor()
        assert.equal(await from.inputValue(), cachedDay)
        assert.equal(await to.inputValue(), cachedDay)
        assert.equal(await submit.isDisabled(), true)
        assert.deepEqual(bodies('count'), [])
        pendingZone.release()
        await dialog.getByText('4 entries will be deleted.', { exact: true }).waitFor()
        assert.equal(await from.inputValue(), today)
        assert.equal(await to.inputValue(), today)
        assert.deepEqual(bodies('count'), [scope])
      // Hold every prefs answer: the answer to a prefs POST confirms the zone too (prefs.ts rememberZone).
      }, () => { pendingZone = holdResponse('prefs', '*') })
      await check('clearing the edited From day keeps it empty and sends no count', {}, async () => {
        await openBulk()
        const from = dialog.getByLabel('From', { exact: true })
        const counted = dialog.getByText('4 entries will be deleted.', { exact: true })
        await counted.waitFor()
        const recount = holdResponse('command-history/count')
        await from.fill('2026-10-31')
        await recount.requested
        const counts = bodies('count')
        const { scope } = expectedDay()
        assert.deepEqual(counts, [scope, { ...scope, from: '2026-10-31' }])
        recount.release()
        await counted.waitFor()
        await from.fill('')
        await dialog.getByRole('status').getByText('Choose both days.', { exact: true }).waitFor()
        assert.equal(await from.inputValue(), '')
        assert.equal(await submit.isDisabled(), true)
        // Give the range count's zero-delay timer a turn before checking for an absent request.
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => setTimeout(resolve, 0))))
        assert.deepEqual(bodies('count'), counts)
      })
      await check('A word opens from bank search, trims whitespace, and disables deletion for zero matches', {}, async () => {
        await exchange.waitFor()
        await search.fill('bank')
        await section.getByText('No matching commands', { exact: true }).waitFor()
        await openBulk()
        assert.equal(await dialog.getByRole('radio', { name: 'A word' }).isChecked(), true)
        assert.equal(await keyword.inputValue(), 'bank')
        const noMatch = dialog.getByText('No entry matches. Nothing to delete.', { exact: true })
        await noMatch.waitFor()
        assert.deepEqual(bodies('count'), [{ keyword: 'bank' }])
        // Wait for a different count first so the old bank result cannot satisfy the next assertion.
        await keyword.fill('reminder')
        await dialog.getByText('2 entries will be deleted.', { exact: true }).waitFor()
        await keyword.fill('  bank  ')
        await noMatch.waitFor()
        assert.deepEqual(bodies('count'), [{ keyword: 'bank' }, { keyword: 'reminder' }, { keyword: 'bank' }])
        assert.equal(await submit.isDisabled(), true)
      })
      await check('Enter in the keyword field with a positive count sends no delete', {}, async () => {
        await openBulk()
        await dialog.getByRole('radio', { name: 'A word' }).check()
        await keyword.fill('reminder')
        await dialog.getByText('2 entries will be deleted.', { exact: true }).waitFor()
        assert.equal(await submit.isEnabled(), true)
        await keyword.press('Enter')
        // Let the browser process the key's default action and any request it sends.
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => resolve())))
        assert.deepEqual(bodies('delete'), [])
        assert.equal(await dialog.isVisible(), true)
      })
      await check('adding spaces to the same keyword recounts and enables Delete again', {}, async () => {
        await openBulk()
        await dialog.getByRole('radio', { name: 'A word' }).check()
        await keyword.fill('reminder')
        const counted = dialog.getByText('2 entries will be deleted.', { exact: true })
        await counted.waitFor()
        assert.equal(await submit.isEnabled(), true)
        const recount = holdResponse('command-history/count')
        await keyword.fill(' reminder ')
        await recount.requested
        await dialog.getByText('Counting…', { exact: true }).waitFor()
        assert.equal(await submit.isDisabled(), true)
        assert.deepEqual(bodies('count').filter(body => 'keyword' in body), [{ keyword: 'reminder' }, { keyword: 'reminder' }])
        recount.release()
        await counted.waitFor()
        assert.equal(await submit.isEnabled(), true)
      })
      await check('search and keyword placeholders meet 4.5:1 contrast', {}, async () => {
        async function contrast(input, name) {
          const { foreground, background } = await input.evaluate(element => {
            const foreground = getComputedStyle(element, '::placeholder').color
            let background = getComputedStyle(element).backgroundColor
            // Search is transparent and takes the background of its enclosing label.
            while (background === 'rgba(0, 0, 0, 0)' && element.parentElement) {
              element = element.parentElement
              background = getComputedStyle(element).backgroundColor
            }
            return { foreground, background }
          })
          const light = luminance(foreground)
          const dark = luminance(background)
          const ratio = (Math.max(light, dark) + 0.05) / (Math.min(light, dark) + 0.05)
          assert.ok(ratio >= 4.5, `${name} placeholder contrast is ${ratio.toFixed(2)}:1`)
          return ratio.toFixed(2)
        }
        await exchange.waitFor()
        const searchRatio = await contrast(search, 'Search')
        await openBulk()
        await dialog.getByRole('radio', { name: 'A word' }).check()
        const keywordRatio = await contrast(keyword, 'Keyword')
        console.log(`contrast ${width} search ${searchRatio}:1, keyword ${keywordRatio}:1`)
      })
      await check('A project without project facets explains why Delete is disabled', {}, async () => {
        await exchange.waitFor()
        await openBulk()
        await dialog.getByText('4 entries will be deleted.', { exact: true }).waitFor()
        await dialog.getByRole('radio', { name: 'A project' }).check()
        await dialog.getByRole('status').getByText('No entry names a project yet.', { exact: true }).waitFor()
        assert.equal(await submit.isDisabled(), true)
        assert.deepEqual(bodies('count'), [expectedDay().scope])
      })
      await check('A project counts the selected name and disables the picker during delete', { records: projectEntries }, async () => {
        await exchange.waitFor()
        await openBulk()
        await dialog.getByRole('radio', { name: 'A project' }).check()
        await dialog.getByText('1 entry will be deleted.', { exact: true }).waitFor()
        assert.deepEqual(bodies('count').at(-1), { project: 'Home' })
        await dialog.getByRole('button', { name: /^Project: Home/ }).click()
        await dialog.getByRole('option', { name: /^Studio/ }).click()
        await dialog.getByText('2 entries will be deleted.', { exact: true }).waitFor()
        assert.deepEqual(bodies('count').slice(-2), [{ project: 'Home' }, { project: 'Studio' }])
        const picker = dialog.getByRole('button', { name: /^Project: Studio/ })
        assert.equal(await picker.isEnabled(), true)
        const deletion = holdResponse('command-history/delete')
        await submit.click()
        await deletion.requested
        assert.equal(await picker.isDisabled(), true)
        assert.deepEqual(bodies('delete'), [{ project: 'Studio', confirm: confirmation(projectEntries.slice(2)) }])
        deletion.release()
        await dialog.waitFor({ state: 'hidden' })
        await status('Deleted 2 entries.')
      })
      await check('Everything posts its confirmation token and returns focus to the history heading when empty', {}, async () => {
        await exchange.waitFor()
        await openBulk()
        await dialog.getByRole('radio', { name: 'Everything' }).check()
        const deleteAll = dialog.getByRole('button', { name: 'Delete all 4 entries', exact: true })
        await deleteAll.waitFor()
        const scope = bodies('count').at(-1)
        assert.deepEqual(scope, { all: true })
        await shot(`bulk-all-${width}`)
        await deleteAll.focus()
        await deleteAll.press('Enter')
        await dialog.waitFor({ state: 'hidden' })
        await status('Deleted 4 entries.')
        await section.getByText('No commands yet', { exact: true }).waitFor()
        await focused(heading)
        assert.equal(await heading.getAttribute('tabindex'), '-1')
        assert.deepEqual(bodies('delete'), [{ ...scope, confirm: allConfirm }])
        assert.deepEqual(reads(), [{ facets: '1' }, { facets: '1' }])
      })
      const fixtureWords = entries.map(entry => entry.text ?? entry.answer)
      async function oldWordsInSection() {
        const text = await section.innerText()
        return fixtureWords.filter(word => text.includes(word))
      }
      const failedReloadRetry = section.getByRole('alert').filter({ hasText: 'Fixture load failure.' })
        .getByRole('button', { name: 'Retry', exact: true })

      await check('reopened Settings hides deleted text after Everything succeeds and the reload fails', {
        failGetAfterDelete: true,
      }, async () => {
        await exchange.waitFor()
        await openBulk()
        await dialog.getByRole('radio', { name: 'Everything' }).check()
        const deletion = holdResponse('command-history/delete')
        await dialog.getByRole('button', { name: 'Delete all 4 entries', exact: true }).click()
        await deletion.requested
        await reopenHistorySettings(true)
        await rowC.waitFor()
        assert.deepEqual(await oldWordsInSection(), fixtureWords)

        const reload = holdResponse('command-history', 'GET')
        await releaseDelete(deletion, 200)
        await releaseHistoryRead(reload, 503)
        await failedReloadRetry.waitFor()
        assert.deepEqual(await oldWordsInSection(), [], 'Deleted text remained after the reload failed in reopened Settings')
      })

      await check('reopened Settings hides a successfully deleted row while its reload is held', settingsHistory, async () => {
        const deletion = await startRowDelete(rowB)
        await reopenHistorySettings()
        await rowB.waitFor()

        const reload = holdResponse('command-history', 'GET')
        await releaseDelete(deletion, 200)
        await reload.requested
        const copiesWhileHeld = await sectionCopies(entries[2].text)
        await releaseHistoryRead(reload)
        await rowB.waitFor({ state: 'hidden' })
        assert.equal(copiesWhileHeld, 0, 'The deleted row stayed visible while the reload was held')
      })

      await check('a partial row delete moves its error to page status when the reload fails, then Retry shows survivors', {
        ...twoRows, deleteOutcomes: ['partial'], failGetAfterDelete: true,
      }, async () => {
        const deletion = await startRowDelete(exchange)
        const reload = holdResponse('command-history', 'GET')
        await releaseDelete(deletion, 503)
        await releaseHistoryRead(reload, 503)
        await failedReloadRetry.waitFor()
        const [answer, prompt] = crossMonthExchange
        const afterFailure = {
          promptCopies: await sectionCopies(prompt.text),
          answerCopies: await sectionCopies(answer.answer),
          statusCopies: copies(await pageStatus.innerText(), partialDeleteError),
        }

        const retry = holdResponse('command-history', 'GET')
        await failedReloadRetry.click()
        await releaseHistoryRead(retry)
        await section.getByText(/\b2 entries since\b/).waitFor()
        assert.deepEqual(await rowWords.allTextContents(), [entries[2].text, prompt.text])
        assert.deepEqual(afterFailure, { promptCopies: 0, answerCopies: 0, statusCopies: 1 },
          'The failed reload should hide both lines of the exchange and show the partial error once in page status')
      })

      await check('a row delete 500 hides the row and puts its error in page status when the reload fails', {
        deleteOutcomes: ['fail-500'], failGetAfterDelete: true,
      }, async () => {
        const deletion = await startRowDelete(rowB)
        const reload = holdResponse('command-history', 'GET')
        await releaseDelete(deletion, 500)
        await releaseHistoryRead(reload, 503)
        await failedReloadRetry.waitFor()
        assert.deepEqual({
          rowCopies: await sectionCopies(entries[2].text),
          statusCopies: copies(await pageStatus.innerText(), deleteError),
        }, { rowCopies: 0, statusCopies: 1 }, 'The failed reload should hide the row and put the delete error in page status')
      })

      await check('a row delete 409 keeps the row with the refresh error when the reload fails', {
        deleteOutcomes: ['conflict-without-change'], failGetAfterDelete: true,
      }, async () => {
        const deletion = await startRowDelete(rowB)
        const reload = holdResponse('command-history', 'GET')
        await releaseDelete(deletion, 409)
        await releaseHistoryRead(reload, 503)
        await section.getByRole('alert').filter({ hasText: 'Could not refresh. Fixture load failure.' }).waitFor()
        assert.equal(await rowB.isVisible(), true, 'The row should stay visible after a conflict and a failed reload')
      })

      await check('a partial row delete keeps its row error while the reload is held', {
        ...twoRows, deleteOutcomes: ['partial'],
      }, async () => {
        const deletion = await startRowDelete(exchange)
        const reload = holdResponse('command-history', 'GET')
        await releaseDelete(deletion, 503)
        await reload.requested
        const alert = exchange.getByRole('alert').getByText(`Could not delete. ${partialDeleteError}`, { exact: true })
        await alert.waitFor()
        assert.deepEqual(await exchange.locator('.history-words').allTextContents(), ['Set a reminder.', 'Your reminder is set.'])
        assert.equal(await sectionCopies(partialDeleteError), 1)
        await releaseHistoryRead(reload)
        await alert.waitFor({ state: 'hidden' })
        await section.getByText(/\b2 entries since\b/).waitFor()
      })

      // B515 round 14: a list answer whose request started before a delete settled never replaces the page.
      await check('a list answer that started before a row delete succeeded never shows the deleted row', {
        ...twoRows, deleteOutcomes: ['conflict-without-change', 'success'],
      }, async () => {
        const deleteA = await startRowDelete(exchange)
        await gate.arm('delete')
        const deleteB = await startRowDelete(rowB)
        await gate.arm('list')
        await releaseDelete(deleteA, 409)
        // A's reload read the store while B was still held, so its answer lists B.
        await gate.has('list')
        const reload = holdResponse('command-history', 'GET')
        await releaseDelete(deleteB, 200)
        await gate.has('delete')
        await gate.releaseInOrder('delete', 'list')
        await reload.requested
        await twoFrames()
        const copiesWhileHeld = await sectionCopies(entries[2].text)
        await releaseHistoryRead(reload)
        await rowB.waitFor({ state: 'hidden' })
        await exchange.waitFor()
        assert.equal(copiesWhileHeld, 0, 'An older list answer brought back the deleted row while the reload was held')
      })

      await check('reopened Settings never shows a row deleted while its first list answer was in flight', {
        ...settingsHistory, failGetAfterDelete: true,
      }, async () => {
        await rowB.waitFor()
        await gate.arm('delete')
        const deletion = await startRowDelete(rowB)
        await gate.arm('list')
        await reopenHistorySettings()
        await gate.has('list')
        const reload = holdResponse('command-history', 'GET')
        await releaseDelete(deletion, 200)
        await gate.has('delete')
        await gate.releaseInOrder('delete', 'list')
        await reload.requested
        await twoFrames()
        const copiesWhileHeld = await sectionCopies(entries[2].text)
        await releaseHistoryRead(reload, 503)
        await failedReloadRetry.waitFor()
        assert.deepEqual({ copiesWhileHeld, copiesAfterFailure: await sectionCopies(entries[2].text) },
          { copiesWhileHeld: 0, copiesAfterFailure: 0 }, 'The first list answer of reopened Settings brought back the deleted row')
      })

      await check('a list failure that started before a partial row delete keeps the rows while the reload is held', {
        ...twoRows, deleteOutcomes: ['conflict-without-change', 'partial'],
      }, async () => {
        const deleteA = await startRowDelete(rowB)
        await gate.arm('delete')
        const deleteB = await startRowDelete(exchange)
        await gate.arm('list')
        await releaseDelete(deleteA, 409)
        await gate.has('list')
        const reload = holdResponse('command-history', 'GET')
        await releaseDelete(deleteB, 503)
        await gate.has('delete')
        await gate.releaseInOrder('delete', 'list', { status: 503, json: { error: 'Fixture load failure.' } })
        await reload.requested
        await twoFrames()
        const whileHeld = {
          exchangeWords: await exchange.locator('.history-words').allTextContents(),
          rowB: await rowB.isVisible(),
          partialAlert: await exchange.getByRole('alert').getByText(`Could not delete. ${partialDeleteError}`, { exact: true }).isVisible(),
          loadError: /Could not (load|refresh)/.test(await section.innerText()),
        }
        await releaseHistoryRead(reload)
        await section.getByText(/\b2 entries since\b/).waitFor()
        assert.deepEqual(whileHeld, { exchangeWords: ['Set a reminder.', 'Your reminder is set.'], rowB: true, partialAlert: true, loadError: false },
          'An older list failure took rows off while the reload after the partial delete was held')
      })

      // B515 round 14: a bulk delete that fails (not 409) after Settings opened again takes the rows off at once, as the
      // dialog does; a 409 keeps them.
      for (const [mode, outcome, code] of [['Everything', 'partial', 503], ['A word', 'fail-500', 500], ['Everything', 'conflict-without-change', 409]]) {
        await check(`reopened Settings ${code === 409 ? 'keeps' : 'takes off'} the rows when a pending ${mode} delete answers ${code}`, {
          deleteOutcomes: [outcome],
        }, async () => {
          await exchange.waitFor()
          let deletion
          if (mode === 'Everything') {
            await openBulk()
            await dialog.getByRole('radio', { name: 'Everything' }).check()
            deletion = holdResponse('command-history/delete')
            await dialog.getByRole('button', { name: 'Delete all 4 entries', exact: true }).click()
          } else {
            await openWordDelete('notes', '1 entry will be deleted.')
            deletion = holdResponse('command-history/delete')
            await submit.click()
          }
          await deletion.requested
          await reopenHistorySettings(true)
          await rowC.waitFor()
          const reload = holdResponse('command-history', 'GET')
          await releaseDelete(deletion, code)
          await reload.requested
          await twoFrames()
          const whileHeld = await oldWordsInSection()
          await releaseHistoryRead(reload)
          await section.getByText(new RegExp(`\\b${history.records.length} entries since\\b`)).waitFor()
          const text = await section.innerText()
          assert.deepEqual({
            whileHeld,
            failureLine: [deleteError, partialDeleteError, 'did not finish'].some(line => text.includes(line)),
          }, { whileHeld: code === 409 ? fixtureWords : [], failureLine: false },
          `Rows while the reload was held after a reopened ${mode} delete answered ${code}`)
        })
      }

      await check('reopened Settings keeps a partly deleted row while its reload is held', {
        ...twoRows, deleteOutcomes: ['partial'],
      }, async () => {
        const deletion = await startRowDelete(exchange)
        await reopenHistorySettings()
        await exchange.waitFor()
        const reload = holdResponse('command-history', 'GET')
        await releaseDelete(deletion, 503)
        await reload.requested
        await twoFrames()
        const whileHeld = await exchange.locator('.history-words').allTextContents()
        await releaseHistoryRead(reload)
        await section.getByText(/\b2 entries since\b/).waitFor()
        assert.deepEqual(whileHeld, ['Set a reminder.', 'Your reminder is set.'], 'The row left before its reload answered')
      })

      await check('reopened Settings drops its first list answer after a pending Everything fails part way', {
        deleteOutcomes: ['partial'], failGetAfterDelete: true,
      }, async () => {
        await exchange.waitFor()
        await openBulk()
        await dialog.getByRole('radio', { name: 'Everything' }).check()
        const deletion = holdResponse('command-history/delete')
        await dialog.getByRole('button', { name: 'Delete all 4 entries', exact: true }).click()
        await deletion.requested
        const first = holdResponse('command-history', 'GET')
        await reopenHistorySettings(true)
        await first.requested
        const reload = holdResponse('command-history', 'GET')
        await releaseDelete(deletion, 503)
        await reload.requested
        // The first list read the store before the delete; React has already dropped that request.
        first.release()
        await first.finished
        await releaseHistoryRead(reload, 503)
        await failedReloadRetry.waitFor()
        const afterFailure = await oldWordsInSection()
        const retry = holdResponse('command-history', 'GET')
        await failedReloadRetry.click()
        await releaseHistoryRead(retry)
        await section.getByText(/\b3 entries since\b/).waitFor()
        assert.deepEqual(afterFailure, [], 'Text from before the delete showed after the reload failed')
      })

      await check('Everything keeps deleted text off screen after a reload failure and Retry shows empty history', {
        failGetAfterDelete: true,
      }, async () => {
        await exchange.waitFor()
        await openBulk()
        await dialog.getByRole('radio', { name: 'Everything' }).check()
        const deletion = historyResponse('POST', 'command-history/delete')
        const reload = holdResponse('command-history', 'GET')
        await dialog.getByRole('button', { name: 'Delete all 4 entries', exact: true }).click()
        assert.equal((await deletion).status(), 200)
        await releaseHistoryRead(reload, 503)
        await status('Deleted 4 entries.')
        await failedReloadRetry.waitFor()
        const wordsAfterFailure = await oldWordsInSection()

        const retry = holdResponse('command-history', 'GET')
        await failedReloadRetry.click()
        await releaseHistoryRead(retry)
        await emptyHistory.waitFor()
        assert.deepEqual(wordsAfterFailure, [], 'Deleted text remained on screen after the reload failed')
      })

      await check('A word hides old rows during reload and after failure, then Retry shows survivors', {
        failGetAfterDelete: true,
      }, async () => {
        await rowB.waitFor()
        await openWordDelete('notes', '1 entry will be deleted.')
        const deletion = historyResponse('POST', 'command-history/delete')
        const reload = holdResponse('command-history', 'GET')
        await submit.click()
        assert.equal((await deletion).status(), 200)
        await reload.requested
        await status(success)
        const loading = section.locator('.audit-skeleton').filter({ hasText: 'Loading the command history' })
        const whileHeld = { loading: await loading.isVisible(), oldWords: await oldWordsInSection() }

        await releaseHistoryRead(reload, 503)
        await failedReloadRetry.waitFor()
        const wordsAfterFailure = await oldWordsInSection()

        const retry = holdResponse('command-history', 'GET')
        await failedReloadRetry.click()
        await releaseHistoryRead(retry)
        await failedReloadRetry.waitFor({ state: 'hidden' })
        assert.deepEqual(await rowWords.allTextContents(), ['Set a reminder.', 'Your reminder is set.', 'Check the calendar.'])
        assert.deepEqual({ whileHeld, wordsAfterFailure }, {
          whileHeld: { loading: true, oldWords: [] }, wordsAfterFailure: [],
        }, 'The reload should replace the old list with loading, then the error with Retry')
      })

      await check('a bulk delete 409 leaves the old rows on screen', {
        deleteOutcomes: ['conflict-without-change'],
      }, async () => {
        await exchange.waitFor()
        await openWordDelete('notes', '1 entry will be deleted.')
        const deletion = historyResponse('POST', 'command-history/delete')
        // Keep a fast reload from masking any gap in the rows when the conflict appears.
        holdResponse('command-history', 'GET')
        await submit.click()
        assert.equal((await deletion).status(), 409)
        await dialog.getByRole('alert')
          .getByText('Could not delete. The history changed since the count. Check the new count, then delete again.', { exact: true }).waitFor()
        assert.deepEqual(await oldWordsInSection(), fixtureWords)
      })

      await check('bulk delete 409 shows the alert and recounts without deleting or closing', { conflict: true }, async () => {
        await openBulk()
        await dialog.getByRole('radio', { name: 'Everything' }).check()
        await dialog.getByText('4 entries will be deleted.', { exact: true }).waitFor()
        const recount = holdResponse('command-history/count')
        await submit.click()
        await dialog.getByRole('alert').getByText(/The history changed since the count\. Check the new count, then delete again\./).waitFor()
        await recount.requested
        await dialog.getByText('Counting…', { exact: true }).waitFor()
        assert.equal(await submit.isDisabled(), true)
        recount.release()
        await dialog.getByText('3 entries will be deleted.', { exact: true }).waitFor()
        assert.equal(await dialog.isVisible(), true)
        assert.equal(await notice.count(), 0)
        assert.deepEqual(bodies('count').slice(-2), [{ all: true }, { all: true }])
        assert.deepEqual(bodies('delete'), [{ all: true, confirm: allConfirm }])
      })
      await check('bulk delete rejects a text replacement under the same id and time and recounts one entry', {
        records: projectEntries.slice(0, 3),
      }, async () => {
        const scope = { project: 'Studio' }
        const counted = dialog.getByText('1 entry will be deleted.', { exact: true })
        await openBulk()
        await dialog.getByRole('radio', { name: 'A project' }).check()
        await dialog.getByRole('button', { name: /^Project: Home/ }).click()
        await dialog.getByRole('option', { name: /^Studio/ }).click()
        await counted.waitFor()
        assert.deepEqual(bodies('count').filter(body => body.project === 'Studio'), [scope])

        history.replaceRecord(projectEntries[2], { text: 'Open the revised notes.' })
        const recount = holdResponse('command-history/count')
        const response = historyResponse('POST', 'command-history/delete')
        await submit.click()
        const rejected = await response
        assert.equal(rejected.status(), 409)
        assert.equal((await rejected.json()).matches, 1)
        await dialog.getByRole('alert').getByText(/The history changed since the count/).waitFor()
        await recount.requested
        assert.deepEqual(bodies('count').filter(body => body.project === 'Studio'), [scope, scope])
        assert.deepEqual(bodies('delete'), [{ ...scope, confirm: confirmation(projectEntries.slice(2, 3)) }])
        recount.release()
        await counted.waitFor()
        assert.equal(await submit.isEnabled(), true)
        assert.equal(await notice.count(), 0)
      })
      await check('bulk delete 503 shows the server error, reloads the list and counts again', { failDelete: true }, async () => {
        await exchange.waitFor()
        await openBulk()
        const deleteButton = dialog.getByRole('button', { name: 'Delete 4 entries', exact: true })
        await deleteButton.waitFor()
        const recount = holdResponse('command-history/count')
        const listReload = historyResponse('GET', 'command-history')
        await deleteButton.click()
        await dialog.getByRole('alert').getByText('Could not delete. Fixture delete failure.', { exact: true }).waitFor()
        await recount.requested
        assert.equal((await listReload).ok(), true)
        const { scope } = expectedDay()
        assert.deepEqual(reads(), [{ facets: '1' }, { facets: '1' }])
        assert.deepEqual(bodies('count'), [scope, scope])
        assert.deepEqual(bodies('delete'), [{ ...scope, confirm: allConfirm }])
        assert.equal(await submit.isDisabled(), true)
        recount.release()
        await deleteButton.waitFor()
        assert.equal(await deleteButton.isEnabled(), true)
        await page.keyboard.press('Escape')
        await dialog.waitFor({ state: 'hidden' })
        assert.equal(await settings.isVisible(), true)
        assert.equal(await exchange.isVisible(), true)
      })
      await check('empty store hides search and bulk Delete', { records: [] }, async () => {
        await section.getByText('No commands yet', { exact: true }).waitFor()
        assert.equal(await search.isVisible(), false)
        assert.equal(await bulk.isVisible(), false)
        await shot(`empty-${width}`)
      })
      await check('unreadable-only history opens Everything and enables Delete everything', {
        records: [], unreadable: ['{"id":', 'broken'],
      }, async () => {
        await section.getByRole('heading', { name: 'No readable commands', exact: true }).waitFor()
        await section.getByText('2 lines of history cannot be read. Delete everything to remove them.', { exact: true }).waitFor()
        await openBulk()
        assert.equal(await dialog.getByRole('radio', { name: 'Everything' }).isChecked(), true)
        await dialog.getByRole('status').getByText('2 unreadable lines will be deleted.', { exact: true }).waitFor()
        assert.equal(await dialog.getByRole('button', { name: 'Delete everything', exact: true }).isEnabled(), true)
        assert.deepEqual(bodies('count'), [{ all: true }])
      })
      const unreadable = ['{"id":', 'broken']
      for (const [removed, message] of [[0, 'Deleted 2 unreadable lines.'], [3, 'Deleted 3 entries and 2 unreadable lines.']]) {
        await check(`Everything announces ${removed} entries and 2 unreadable lines`, {
          records: entries.slice(0, removed), unreadable,
        }, async () => {
          await section.getByText(removed ? '2 lines cannot be read.' : 'No readable commands', { exact: !removed }).waitFor()
          await openBulk()
          await dialog.getByRole('radio', { name: 'Everything' }).check()
          const response = historyResponse('POST', 'command-history/delete')
          await dialog.getByRole('button', { name: 'Delete everything', exact: true }).click()
          assert.deepEqual(await (await response).json(), { removed, unreadable: 2 })
          await dialog.waitFor({ state: 'hidden' })
          await notice.waitFor()
          assert.equal(await notice.textContent(), message)
        })
      }
      await check('load 503 shows the error and Retry makes a fresh GET', { failGet: true }, async () => {
        const alert = section.getByRole('alert').filter({ hasText: 'Could not load the command history.' })
        await alert.waitFor()
        assert.deepEqual(reads(), [{ facets: '1' }])
        await alert.getByRole('button', { name: 'Retry' }).click()
        await exchange.waitFor()
        assert.deepEqual(reads(), [{ facets: '1' }, { facets: '1' }])
        assert.equal(await alert.count(), 0)
      })
      await check('clearing history search hides the earlier list error while the GET is held', { failGet: true }, async () => {
        const alert = section.getByRole('alert').filter({ hasText: 'Fixture load failure.' })
        const retry = section.getByRole('button', { name: 'Retry', exact: true })
        await retry.waitFor()
        await alert.waitFor()

        const searchRead = holdResponse('command-history', 'GET')
        await search.fill('calendar')
        await releaseHistoryRead(searchRead)
        await rowC.waitFor()

        const clearRead = holdResponse('command-history', 'GET')
        await section.getByRole('button', { name: 'Clear search', exact: true }).click()
        await clearRead.requested
        const loading = section.locator('.audit-skeleton').filter({ hasText: 'Loading the command history' })
        assert.deepEqual(reads(), [{ facets: '1' }, { q: 'calendar', facets: '1' }, { facets: '1' }])
        assert.deepEqual({ oldError: await alert.isVisible(), retry: await retry.isVisible() }, { oldError: false, retry: false })
        assert.ok(await loading.isVisible() || (await rows.count()) > 0, 'The pending list should show loading or rows')

        await releaseHistoryRead(clearRead)
        await exchange.waitFor()
      })
      await check('typing a history search word sends exactly one list GET', {}, async () => {
        await exchange.waitFor()
        const searchRead = holdResponse('command-history', 'GET')
        await search.pressSequentially('calendar')
        await releaseHistoryRead(searchRead)
        await rowC.waitFor()
        assert.deepEqual(reads(), [{ facets: '1' }, { q: 'calendar', facets: '1' }])
      })
      await check('deleting the only exchange shows loading until the empty list answers', {
        records: entries.slice(0, 2),
      }, async () => {
        const question = await rowQuestion()
        assert.equal(await rows.count(), 1)
        assert.equal(await headerTotal(), '2 entries')
        const reload = holdResponse('command-history', 'GET')
        const deletion = historyResponse('POST', 'command-history/delete')
        await question.getByRole('button', { name: 'Delete', exact: true }).click()
        assert.equal((await deletion).status(), 200)
        await reload.requested
        await status('Deleted 2 entries.')
        const loading = section.locator('.audit-skeleton').filter({ hasText: 'Loading the command history' })
        const pending = {
          rows: await rows.count(),
          emptyState: await emptyHistory.count(),
          headerTotal: await headerTotal(),
          loadingVisible: await loading.isVisible(),
        }

        const answer = historyResponse('GET', 'command-history')
        reload.release()
        assert.equal((await answer).status(), 200)
        await emptyHistory.waitFor()
        assert.deepEqual(pending, {
          rows: 0, emptyState: 0, headerTotal: null, loadingVisible: true,
        }, 'The pending reload should show loading with no rows, empty state, or header total')
      })
      await check('deleting the only row on the first page waits for the next row before showing the list', {
        records: entries.slice(1), pageSize: 1,
      }, async () => {
        await section.getByRole('button', { name: 'Load more', exact: true }).waitFor()
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), ['Set a reminder.'])
        await exchange.getByRole('button', { name: 'Delete this entry', exact: true }).click()
        const question = exchange.getByRole('group', { name: 'Delete this entry?' })
        const reload = holdResponse('command-history', 'GET')
        const deletion = historyResponse('POST', 'command-history/delete')
        await question.getByRole('button', { name: 'Delete', exact: true }).click()
        assert.equal((await deletion).status(), 200)
        await reload.requested
        await status('Deleted 1 entry.')
        const pending = { rows: await rows.count(), emptyState: await emptyHistory.count() }

        reload.release()
        await rows.getByText('Open the notes.', { exact: true }).waitFor()
        assert.deepEqual(pending, { rows: 0, emptyState: 0 }, 'The pending first-page reload should not show No commands yet')
      })
      await check('a reload failure after deleting the last row shows Retry before the empty state', {
        records: entries.slice(0, 2), failGetAfterDelete: true,
      }, async () => {
        const question = await rowQuestion()
        assert.equal(await rows.count(), 1)
        const deletion = historyResponse('POST', 'command-history/delete')
        const reload = historyResponse('GET', 'command-history')
        await question.getByRole('button', { name: 'Delete', exact: true }).click()
        assert.equal((await deletion).status(), 200)
        const failedLoad = await reload
        assert.equal(failedLoad.status(), 503)
        assert.deepEqual(await failedLoad.json(), { error: 'Fixture load failure.' })
        await status('Deleted 2 entries.')
        assert.deepEqual(reads(), [{ facets: '1' }, { facets: '1' }])
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)))

        const alert = section.getByRole('alert').filter({ hasText: 'Fixture load failure.' })
        const retry = alert.getByRole('button', { name: 'Retry', exact: true })
        assert.deepEqual({
          loadErrorVisible: await alert.isVisible(),
          retryVisible: await retry.isVisible(),
          emptyVisible: await emptyHistory.isVisible(),
        }, { loadErrorVisible: true, retryVisible: true, emptyVisible: false }, 'The failed reload showed an empty history instead of the load error and Retry')
        const totalWhileFailed = await headerTotal()

        const retryLoad = historyResponse('GET', 'command-history')
        await retry.click()
        assert.equal((await retryLoad).status(), 200)
        await emptyHistory.waitFor()
        assert.equal(await alert.isVisible(), false)
        assert.deepEqual(reads(), [{ facets: '1' }, { facets: '1' }, { facets: '1' }])
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)))
        assert.deepEqual({
          totalWhileFailed,
          focusOnBodyAfterRetry: await page.evaluate(() => document.activeElement === document.body),
        }, { totalWhileFailed: null, focusOnBodyAfterRetry: false }, 'The failed reload should hide the header total and Retry should keep focus off the page body')
      })
      await check('Load more sends the cursor and appends rows without duplicates', { pageSize: 3 }, async () => {
        await exchange.waitFor()
        assert.equal(await rows.count(), 2)
        await section.getByRole('button', { name: 'Load more', exact: true }).click()
        await section.getByText('Check the calendar.', { exact: true }).waitFor()
        assert.deepEqual(reads(), [{ facets: '1' }, { before: `${entries[2].time}:${entries[2].id}` }])
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), [
          'Set a reminder.', 'Your reminder is set.', 'Open the notes.', 'Check the calendar.',
        ])
        assert.equal(await rows.count(), 3)
      })

      const more = section.getByRole('button', { name: 'Load more', exact: true })
      const [firstPageEntry, keptPage2Entry, deletedPage2Entry] = entries.slice(1)
      const pagedHistory = { records: [firstPageEntry, keptPage2Entry, { ...deletedPage2Entry, project: 'Studio' }], pageSize: 1 }
      const deletedWords = section.getByText(deletedPage2Entry.text, { exact: true })

      async function assertLoadMoreAfterRefresh(reload, boundary, expectedWords) {
        await reload.requested
        const visible = await more.isVisible()
        const whileHeld = { visible, disabled: visible && await more.isDisabled() }
        await releaseHistoryRead(reload)
        await rows.getByText(boundary.text, { exact: true }).waitFor()
        await more.and(page.locator(':enabled')).waitFor()

        const beforeLoadMore = reads().length
        const page2 = holdResponse('command-history', 'GET')
        await more.click()
        await releaseHistoryRead(page2)
        await rows.getByText(expectedWords.at(-1), { exact: true }).waitFor()
        assert.deepEqual(reads().slice(beforeLoadMore), [{ before: `${boundary.time}:${boundary.id}` }])
        assert.deepEqual(await rowWords.allTextContents(), expectedWords)
        assert.deepEqual(whileHeld, { visible: true, disabled: true }, 'Load more should stay visible and disabled until the refresh answers')
      }

      await check('Load more waits until history refreshes after clearing Settings search', pagedHistory, async () => {
        await more.waitFor()
        await settingsSearch.fill('font')
        await settingsSearchResults('font').waitFor()
        await section.waitFor({ state: 'hidden' })

        const refreshed = { ...firstPageEntry, text: 'Move the reminder.' }
        history.replaceRecord(firstPageEntry, { text: refreshed.text })
        const reload = holdResponse('command-history', 'GET')
        await settingsSearch.fill('')
        await assertLoadMoreAfterRefresh(reload, refreshed, [refreshed.text, keptPage2Entry.text, deletedPage2Entry.text])
      })

      const invoiceEntry = reusedEntries[2]
      await check('A word delete keeps the loaded second page after the reload', {
        records: [...entries.slice(1), invoiceEntry], pageSize: 2,
      }, async () => {
        await more.waitFor()
        assert.deepEqual(await rowWords.allTextContents(), [firstPageEntry.text, keptPage2Entry.text])
        await more.click()
        await section.getByText(invoiceEntry.text, { exact: true }).waitFor()
        assert.deepEqual(await rowWords.allTextContents(), [firstPageEntry.text, keptPage2Entry.text, deletedPage2Entry.text, invoiceEntry.text])

        await openWordDelete('notes', '1 entry will be deleted.')
        const deletion = historyResponse('POST', 'command-history/delete')
        await submit.click()
        assert.equal((await deletion).status(), 200)
        await section.getByText(/\b3 entries since\b/).waitFor()
        assert.deepEqual(await rowWords.allTextContents(), [firstPageEntry.text, deletedPage2Entry.text, invoiceEntry.text],
          'The reload should keep both second-page entries without another Load more')
      })

      await check('Load more waits for the reload after a row delete', {
        records: [...entries.slice(1), invoiceEntry], pageSize: 2,
      }, async () => {
        await more.waitFor()
        const deletion = await startRowDelete(rowB)
        const reload = holdResponse('command-history', 'GET')
        await releaseDelete(deletion, 200)
        await assertLoadMoreAfterRefresh(reload, deletedPage2Entry, [firstPageEntry.text, deletedPage2Entry.text, invoiceEntry.text])
      })

      async function startHeldPage2() {
        await more.waitFor()
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), [firstPageEntry.text])
        const page2 = holdResponse('command-history', 'GET')
        await more.click()
        const cursor = `${firstPageEntry.time}:${firstPageEntry.id}`
        assert.equal(new URL((await page2.requested).url()).searchParams.get('before'), cursor)
        return page2
      }

      async function startBulkDeleteWithPage2Held(mode) {
        const page2 = await startHeldPage2()
        if (mode === 'A word') {
          await openWordDelete('calendar', '1 entry will be deleted.')
        } else {
          await openBulk()
          await dialog.getByRole('radio', { name: mode, exact: true }).check()
          await dialog.getByText(mode === 'Everything' ? '3 entries will be deleted.' : '1 entry will be deleted.', { exact: true }).waitFor()
        }
        const deletion = historyResponse('POST', 'command-history/delete')
        const reload = holdResponse('command-history', 'GET')
        await submit.click()
        const answer = await deletion
        assert.equal(answer.status(), 200)
        const removingAll = mode === 'Everything'
        assert.deepEqual(await answer.json(), { removed: removingAll ? 3 : 1, unreadable: 0 })
        await dialog.waitFor({ state: 'hidden' })
        await status(removingAll ? 'Deleted 3 entries.' : success)
        assert.equal(new URL((await reload.requested).url()).searchParams.has('before'), false)
        assert.deepEqual(history.records, removingAll ? [] : [firstPageEntry, keptPage2Entry])
        return { page2, reload }
      }

      async function releaseStalePage2(page2) {
        const answer = await releaseHistoryRead(page2)
        assert.ok(answer.entries.some(entry => entry.id === deletedPage2Entry.id),
          'The held second page should carry the pre-delete entry')
      }

      for (const mode of ['A word', 'A project', 'Everything']) {
        await check(`${mode} delete discards a stale Load more answer after the reload`, pagedHistory, async () => {
          const { page2, reload } = await startBulkDeleteWithPage2Held(mode)
          await releaseHistoryRead(reload)
          if (mode === 'Everything') await emptyHistory.waitFor()
          else await section.getByText(/\b2 entries since\b/).waitFor()
          await releaseStalePage2(page2)

          assert.equal(await deletedWords.count(), 0, 'The stale second page brought back the deleted entry')
          if (mode === 'Everything') {
            assert.equal(await rows.count(), 0)
            assert.equal(await emptyHistory.isVisible(), true)
          }
        })
      }

      await check('A word delete stays reflected when stale Load more answers before the reload', pagedHistory, async () => {
        const { page2, reload } = await startBulkDeleteWithPage2Held('A word')
        await releaseStalePage2(page2)
        await releaseHistoryRead(reload)
        await section.getByText(/\b2 entries since\b/).waitFor()
        assert.equal(await deletedWords.count(), 0, 'The reloaded list still shows the deleted entry')
      })

      await check('Load more after a word delete shows only entries still in the store', pagedHistory, async () => {
        const { page2, reload } = await startBulkDeleteWithPage2Held('A word')
        await releaseHistoryRead(reload)
        await section.getByText(/\b2 entries since\b/).waitFor()
        await releaseStalePage2(page2)
        if (await more.isVisible()) {
          const freshPage2 = holdResponse('command-history', 'GET')
          await more.click()
          assert.equal(new URL((await freshPage2.requested).url()).searchParams.has('before'), true)
          await releaseHistoryRead(freshPage2)
          await section.getByText(keptPage2Entry.text, { exact: true }).waitFor()
        }
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), [firstPageEntry.text, keptPage2Entry.text],
          'The list should show all remaining fixture entries and no deleted entry')
      })

      const pagedHistoryWithError = { ...pagedHistory, failFirstLoadMore: true }

      async function revisitHistoryWithPage2Held(filter) {
        const page2 = await startHeldPage2()
        const firstPageWords = section.getByText(firstPageEntry.text, { exact: true })
        if (filter === 'project') {
          await section.getByRole('button', { name: /^Project: All projects/ }).click()
          await section.getByRole('option', { name: 'Studio', exact: true }).click()
          await deletedWords.waitFor()
        } else {
          await search.fill('notes')
          await section.getByText(keptPage2Entry.text, { exact: true }).waitFor()
        }
        await firstPageWords.waitFor({ state: 'hidden' })
        // Another client removes the entry after the old page has taken its snapshot.
        history.removeRecord(deletedPage2Entry)

        const freshList = holdResponse('command-history', 'GET')
        if (filter === 'project') {
          await section.getByRole('button', { name: /^Project: Studio/ }).click()
          await section.getByRole('option', { name: 'All projects', exact: true }).click()
        } else {
          await section.getByRole('button', { name: 'Clear search', exact: true }).click()
        }
        const fresh = await releaseHistoryRead(freshList)
        assert.deepEqual(reads().at(-1), { facets: '1' })
        assert.equal(fresh.next, `${firstPageEntry.time}:${firstPageEntry.id}`)
        await firstPageWords.waitFor()
        return page2
      }

      await check('clearing history search allows new Load more while the old GET is held', pagedHistory, async () => {
        const oldPage2 = await revisitHistoryWithPage2Held('search')
        const loading = section.getByRole('button', { name: 'Loading…', exact: true })
        assert.equal(await loading.isVisible(), false, 'The fresh list still shows Loading… for the old GET')
        assert.equal(await more.and(section.locator('button:enabled')).isVisible(), true, 'The fresh list needs an enabled Load more')

        const freshPage2 = holdResponse('command-history', 'GET')
        await more.click()
        await freshPage2.requested
        assert.deepEqual(reads().at(-1), { before: `${firstPageEntry.time}:${firstPageEntry.id}` })
        await releaseHistoryRead(freshPage2)
        await section.getByText(keptPage2Entry.text, { exact: true }).waitFor()
        const expectedWords = [firstPageEntry.text, keptPage2Entry.text]
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), expectedWords)

        await releaseStalePage2(oldPage2)
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), expectedWords,
          'The old GET must not append a duplicate or deleted row')
      })

      await check('clearing history search resets a previous Load more error', pagedHistoryWithError, async () => {
        const loadError = section.getByRole('alert').filter({ hasText: 'Could not load more' })
        const page2 = holdResponse('command-history', 'GET')
        await more.click()
        await releaseHistoryRead(page2, 503)
        await loadError.waitFor()

        await search.fill('notes')
        await section.getByText(keptPage2Entry.text, { exact: true }).waitFor()
        const freshList = holdResponse('command-history', 'GET')
        await section.getByRole('button', { name: 'Clear search', exact: true }).click()
        await releaseHistoryRead(freshList)
        await section.getByText(firstPageEntry.text, { exact: true }).waitFor()

        assert.deepEqual({ oldError: await loadError.isVisible(), loadMore: await more.isVisible() },
          { oldError: false, loadMore: true }, 'The fresh list should show Load more without the old error')
      })

      await check('clearing history search discards a stale Load more answer', pagedHistory, async () => {
        const page2 = await revisitHistoryWithPage2Held('search')
        await releaseStalePage2(page2)
        assert.equal(await deletedWords.count(), 0, 'The stale second page brought back the deleted entry')
      })

      await check('clearing history search discards a stale Load more 503', pagedHistoryWithError, async () => {
        const page2 = await revisitHistoryWithPage2Held('search')
        await releaseHistoryRead(page2, 503)
        const loadError = section.getByRole('alert').filter({ hasText: 'Could not load more' })
        assert.deepEqual({
          loadError: await loadError.isVisible(),
          loadMoreEnabled: await more.and(section.locator('button:enabled')).isVisible(),
        }, { loadError: false, loadMoreEnabled: true })
      })

      await check('returning to All projects discards a stale Load more answer', pagedHistory, async () => {
        const page2 = await revisitHistoryWithPage2Held('project')
        await releaseStalePage2(page2)
        assert.equal(await deletedWords.count(), 0, 'The stale second page brought back the deleted entry')
      })

      await check('a new Load more after clearing history search appends the current second page', pagedHistory, async () => {
        const page2 = await revisitHistoryWithPage2Held('search')
        await releaseStalePage2(page2)
        assert.equal(await more.isVisible(), true, 'The stale answer removed the Load more button for the current list')
        const freshPage2 = holdResponse('command-history', 'GET')
        await more.click()
        await freshPage2.requested
        assert.deepEqual(reads().at(-1), { before: `${firstPageEntry.time}:${firstPageEntry.id}` })
        await releaseHistoryRead(freshPage2)
        await section.getByText(keptPage2Entry.text, { exact: true }).waitFor()
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), [firstPageEntry.text, keptPage2Entry.text])
        assert.equal(await deletedWords.count(), 0)
      })

      await check('a stale Load more error leaves the reloaded list and button unchanged', pagedHistoryWithError, async () => {
        const { page2, reload } = await startBulkDeleteWithPage2Held('A word')
        await releaseHistoryRead(reload)
        await section.getByText(/\b2 entries since\b/).waitFor()
        await releaseHistoryRead(page2, 503)

        assert.equal(await section.getByText(/Could not load more/).count(), 0)
        await more.waitFor()
        assert.equal(await more.isEnabled(), true)
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), [firstPageEntry.text])
      })

      await check('a stale Load more error leaves a newer Load more loading until its rows append', pagedHistoryWithError, async () => {
        const { page2, reload } = await startBulkDeleteWithPage2Held('A word')
        await releaseHistoryRead(reload)
        await section.getByText(/\b2 entries since\b/).waitFor()
        const freshPage2 = holdResponse('command-history', 'GET')
        await more.click()
        const cursor = `${firstPageEntry.time}:${firstPageEntry.id}`
        assert.equal(new URL((await freshPage2.requested).url()).searchParams.get('before'), cursor)
        const loading = section.getByRole('button', { name: 'Loading…', exact: true })
        await loading.waitFor()

        await releaseHistoryRead(page2, 503)
        const loadingAfterOldError = await loading.isVisible()
        const errorsAfterOldError = await section.getByText(/Could not load more/).count()
        const rowsAfterOldError = await rows.locator('.history-words').allTextContents()
        await releaseHistoryRead(freshPage2)
        await section.getByText(keptPage2Entry.text, { exact: true }).waitFor()

        assert.deepEqual({
          loadingAfterOldError,
          errorsAfterOldError,
          rowsAfterOldError,
          rowsAfterFreshAnswer: await rows.locator('.history-words').allTextContents(),
        }, {
          loadingAfterOldError: true,
          errorsAfterOldError: 0,
          rowsAfterOldError: [firstPageEntry.text],
          rowsAfterFreshAnswer: [firstPageEntry.text, keptPage2Entry.text],
        })
      })

      await check('a row delete refresh keeps the loaded second page and its open question', {
        records: entries.slice(1), pageSize: 1,
      }, async () => {
        const firstRow = rows.filter({ hasText: 'Set a reminder.' })
        const lastRow = rows.filter({ hasText: 'Check the calendar.' })
        const lastQuestion = lastRow.getByRole('group', { name: 'Delete this entry?' })
        const more = section.getByRole('button', { name: 'Load more', exact: true })
        await more.waitFor()
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), ['Set a reminder.'])
        await more.click()
        await lastRow.waitFor()
        await firstRow.getByRole('button', { name: 'Delete this entry', exact: true }).click()
        const deletion = holdResponse('command-history/delete')
        await firstRow.getByRole('group', { name: 'Delete this entry?' }).getByRole('button', { name: 'Delete', exact: true }).click()
        await deletion.requested
        await lastRow.getByRole('button', { name: 'Delete this entry', exact: true }).click()
        await lastQuestion.waitFor()

        deletion.release()
        await status('Deleted 1 entry.')
        // The list refresh updates the total. The delete response alone only removes the first row.
        await section.getByText(/\b2 entries since\b/).waitFor()
        assert.deepEqual({
          words: await rows.locator('.history-words').allTextContents(),
          questionVisible: await lastQuestion.isVisible(),
        }, {
          words: ['Open the notes.', 'Check the calendar.'],
          questionVisible: true,
        }, 'The refresh dropped loaded rows or closed the second page’s question')
      })
      await check('Load more closes the answer row question and returns focus to its trash button', { pageSize: 1 }, async () => {
        const answerRow = rows.filter({ hasText: 'Your reminder is set.' })
        await answerRow.getByRole('button', { name: 'Delete this entry', exact: true }).click()
        await focused(answerRow.getByRole('button', { name: 'Cancel', exact: true }))
        assert.deepEqual(await answerRow.locator('.history-words').allTextContents(), ['Your reminder is set.'])
        await section.getByRole('button', { name: 'Load more', exact: true }).click()
        await answerRow.getByText('Set a reminder.', { exact: true }).waitFor()
        await questions.waitFor({ state: 'hidden' })
        await focused(rowTrash)
        assert.deepEqual(reads(), [{ facets: '1' }, { before: `${entries[0].time}:${entries[0].id}` }])
        assert.deepEqual(bodies('delete'), [])
      })
      const collisionTime = 1793555999000
      await check('a record and a turn with matching key parts have separate rows and questions', {
        records: [
          { ...entries[2], time: collisionTime, id: '12345678' },
          { ...entries[0], time: collisionTime - 1000, call: String(collisionTime), turn: 12345678 },
          { ...entries[1], time: collisionTime - 2000, call: String(collisionTime), turn: 12345678 },
        ],
      }, async () => {
        const standalone = rows.filter({ hasText: 'Open the notes.' })
        await exchange.waitFor()
        assert.equal(await rows.count(), 2)
        assert.deepEqual(await standalone.locator('.history-words').allTextContents(), ['Open the notes.'])
        assert.deepEqual(await exchange.locator('.history-words').allTextContents(), ['Set a reminder.', 'Your reminder is set.'])
        await standalone.getByRole('button', { name: 'Delete this entry', exact: true }).click()
        assert.equal(await questions.count(), 1)
        assert.equal(await standalone.getByRole('group', { name: 'Delete this entry?' }).count(), 1)
        assert.equal(await rowTrash.isVisible(), true)
        await standalone.getByRole('button', { name: 'Cancel', exact: true }).click()
        await rowQuestion()
        assert.equal(await questions.count(), 1)
        assert.equal(await standalone.getByRole('button', { name: 'Delete this entry', exact: true }).isVisible(), true)
      })
      await check('reused ids open one question and delete only the selected record', { records: reusedEntries.slice(0, 2) }, async () => {
        const [selected, kept] = reusedEntries
        const target = rows.filter({ hasText: selected.text })
        await target.waitFor()
        assert.equal(await rows.count(), 2)
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), [selected.text, kept.text])
        await target.getByRole('button', { name: /^Delete this / }).click()
        assert.equal(await questions.count(), 1)
        const reload = holdResponse('command-history', 'GET')
        await target.getByRole('group').getByRole('button', { name: 'Delete', exact: true }).click()
        await status('Deleted 1 entry.')
        await reload.requested
        assert.deepEqual(bodies('delete'), [{
          entries: [{ id: selected.id, time: selected.time }],
          confirm: confirmation([selected]),
        }])
        assert.equal(await rows.count(), 1)
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), [kept.text])
        reload.release()
      })
      await check('Load more adds a reused id with a new time and skips the repeated record', {
        records: reusedEntries, pageSize: 2,
      }, async () => {
        const [first, boundary, added] = reusedEntries
        const more = section.getByRole('button', { name: 'Load more', exact: true })
        const words = rows.locator('.history-words')
        await more.waitFor()
        assert.equal(await rows.count(), 2)
        assert.deepEqual(await words.allTextContents(), [first.text, boundary.text])
        await more.click()
        await section.getByText(added.text, { exact: true }).waitFor()
        assert.deepEqual(reads(), [{ facets: '1' }, { before: `${boundary.time}:${boundary.id}` }])
        assert.equal(await rows.count(), 3)
        assert.deepEqual(await words.allTextContents(), [first.text, boundary.text, added.text])
      })
      const firstWarning = duplicateKeys.length
      await check('deleting across a midnight clock rollback keeps each remaining row once', {
        records: rollbackEntries, timeZone: rollbackZone,
      }, async () => {
        const clock = new Intl.DateTimeFormat('sv-SE', {
          timeZone: rollbackZone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
        })
        assert.deepEqual(rollbackEntries.map(entry => localDate(rollbackZone)(entry.time)),
          ['2009-11-01', '2009-10-31', '2009-11-01'])
        assert.deepEqual(rollbackEntries.map(entry => clock.format(entry.time)), ['00:30', '23:30', '00:00'])

        // One group for each date: the 00:30 and 00:00 rows of 1 Nov share a heading although the repeated hour
        // of 31 Oct comes between them in time.
        const dayHeadings = section.locator('.audit-day h4')
        const [late, repeated, early] = rollbackEntries
        // The zone setting loads after the list: in the default zone all three rows share one date, so wait for the
        // second heading instead of reading the first render.
        await dayHeadings.nth(1).waitFor()
        const headings = await dayHeadings.allTextContents()
        assert.equal(headings.length, 2)
        assert.equal(new Set(headings).size, 2, 'A date has two headings')
        assert.deepEqual(await section.locator('.audit-day').first().locator('.history-words').allTextContents(),
          [late.text, early.text])
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), [late.text, early.text, repeated.text])

        // Deleting the first row of 1 Nov leaves the question and focus of the other 1 Nov row alone.
        const target = rows.filter({ hasText: late.text })
        const other = rows.filter({ hasText: early.text })
        const deletion = holdResponse('command-history/delete')
        await target.getByRole('button', { name: 'Delete this entry', exact: true }).click()
        await target.getByRole('group').getByRole('button', { name: 'Delete', exact: true }).click()
        await deletion.requested
        await other.getByRole('button', { name: 'Delete this entry', exact: true }).click()
        const otherDelete = other.getByRole('group').getByRole('button', { name: 'Delete', exact: true })
        await otherDelete.focus()
        await focused(otherDelete)
        deletion.release()
        await status('Deleted 1 entry.')
        await section.getByText(/\b2 entries since\b/).waitFor()
        await target.waitFor({ state: 'detached' })
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)))
        await focused(otherDelete)
        assert.equal(await other.getByRole('group').count(), 1, 'The other question closed')
        const remaining = history.records
        assert.deepEqual(remaining, rollbackEntries.slice(1))
        assert.deepEqual({
          rows: await rows.count(),
          words: await rows.locator('.history-words').allTextContents(),
          duplicateKeyWarnings: duplicateKeys.slice(firstWarning),
        }, {
          rows: remaining.length,
          // The repeated hour is now the newest row, so 31 Oct leads; 1 Nov moves below it without a remount.
          words: [repeated.text, early.text],
          duplicateKeyWarnings: [],
        }, 'The reloaded history must show each remaining record once without duplicate React keys')
      })
    }
    assert.deepEqual([...unexpected], [], 'Requests outside the fixtures')
    assert.deepEqual([...new Set(pageErrors)], [], 'Browser page errors')
  } finally {
    if (context) await context.close()
    if (browser) await browser.close()
    server.close()
  }
  console.log(failed ? `Command history: ${failed} checks failed` : 'Command history: all checks passed at 320x640 and 1280x900')
  console.log(`Screenshots: ${SHOTS}`)
  process.exitCode = failed ? 1 : 0
}

main().catch(error => { console.error(error); process.exitCode = 1 })
