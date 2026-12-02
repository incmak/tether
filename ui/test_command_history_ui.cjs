// Settings › Command history, against an existing build. All API requests stay in the fixtures.
// Run from ui/: DIST=/tmp/b515-dist node test_command_history_ui.cjs
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const http = require('node:http')
const path = require('node:path')
const { getBrowser, serveLocal, shotsDir, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = shotsDir('command-history')
const sizes = [[320, 640], [1280, 900]]
const zone = 'America/New_York'
// The clocks change on this day. The date range must span 25 hours in Tether's zone.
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

const localDate = new Intl.DateTimeFormat('sv-SE', { timeZone: zone, year: 'numeric', month: '2-digit', day: '2-digit' })
function expectedDay() {
  const today = localDate.format(now)
  // Find the UTC hours where the local date changes. New York's offsets are whole hours.
  const hour = 60 * 60 * 1000
  let from = now, next = now
  while (localDate.format(from - hour) === today) from -= hour
  while (localDate.format(next) === today) next += hour
  return { today, scope: { from, to: next - 1 } }
}

function historyFixture({ projects = false, empty = false, failGet = false, failDelete = false, paginate = false } = {}) {
  let all = empty ? [] : entries.map(entry => ({ ...entry }))
  if (projects) {
    all[0].project = 'Home'
    all[2].project = 'Studio'
    all[3].project = 'Studio'
  }
  const requests = []
  function respond(method, endpoint, params, body) {
    requests.push({ method, endpoint, params, body })
    if (method === 'GET' && endpoint === 'command-history') {
      if (failGet) {
        failGet = false
        return { status: 503, json: { error: 'Fixture load failure.' } }
      }
      const word = params.get('q')?.toLowerCase()
      const project = params.get('project')
      const matches = all.filter(entry => (!word || matchesWord(entry, word)) && (!project || entry.project === project))
      const result = { entries: matches, next: null }
      if (paginate && !word && !project) {
        if (!params.has('before')) {
          result.entries = matches.slice(0, 3)
          result.next = result.entries.at(-1).id
        } else if (params.get('before') === 'typed') {
          // Repeat a boundary entry to prove that Load more deduplicates it.
          result.entries = matches.slice(2)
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
        }
      }
      return { json: result }
    }
    if (method !== 'POST' || !['command-history/count', 'command-history/delete'].includes(endpoint)) {
      return { status: 405, json: { error: 'Unexpected history request.' } }
    }
    const match = scopeMatcher(body)
    if (!match) return { status: 400, json: { error: 'Expected exactly one deletion scope.' } }
    const matches = all.filter(match)
    if (endpoint === 'command-history/count') return { json: { matches: matches.length } }
    if (failDelete) return { status: 503, json: { error: 'Fixture delete failure.' } }
    // One entry in the bulk scope disappears between count and delete.
    const gone = body.all ? matches.slice(1) : matches
    all = all.filter(entry => !matches.includes(entry))
    return { json: { removed: gone.length } }
  }
  return { respond, requests }
}

function matchesWord(entry, word) {
  return [entry.text, entry.answer, entry.route?.target, entry.route?.task]
    .some(text => text?.toLowerCase().includes(word))
}

function scopeMatcher(body) {
  if (!body || typeof body !== 'object') return
  const keys = Object.keys(body).sort().join(',')
  if (keys === 'ids' && Array.isArray(body.ids)) return entry => body.ids.includes(entry.id)
  if (keys === 'from,to' && Number.isFinite(body.from) && Number.isFinite(body.to)) return entry => body.from <= entry.time && entry.time <= body.to
  if (keys === 'project' && typeof body.project === 'string') return entry => entry.project === body.project
  if (keys === 'keyword' && typeof body.keyword === 'string') return entry => matchesWord(entry, body.keyword.toLowerCase())
  if (keys === 'all' && body.all === true) return () => true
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
  const pageErrors = [], unexpected = new Set()
  const prefs = prefsStore({ zone })
  const server = assetServer()
  let browser, context, page, history, failed = 0
  try {
    await fs.mkdir(SHOTS, { recursive: true })
    await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
    const origin = `http://127.0.0.1:${server.address().port}`
    browser = await getBrowser({ local: true })
    context = await browser.newContext({ serviceWorkers: 'block', timezoneId: 'UTC' })
    page = await context.newPage()
    page.setDefaultTimeout(7000)
    page.on('pageerror', error => pageErrors.push(error.stack || error.message))
    await page.clock.setFixedTime(now)
    await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: 'light' })
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin === origin && url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        const method = request.method()
        if (endpoint.startsWith('command-history')) {
          const body = method === 'POST' ? request.postDataJSON() : undefined
          return route.fulfill(history.respond(method, endpoint, url.searchParams, body))
        }
        if (endpoint === 'prefs' && method === 'GET') return route.fulfill({ json: prefs.get() })
        if (endpoint === 'prefs' && method === 'POST') return route.fulfill({ json: prefs.post(request.postDataJSON()) })
        if (endpoint === 'ui-usage' && method === 'POST') return route.fulfill({ json: { gen: '' } })
        if (endpoint === 'stream' && method === 'GET') return route.fulfill({ status: 204, body: '' })
        if (method === 'GET') return route.fulfill({ json: fixture[endpoint] || {} })
      }
      if (url.origin === origin && url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
      if (url.origin === origin && url.pathname.startsWith('/chat/')) return serveLocal(route)
      unexpected.add(`${request.method()} ${url.origin}${url.pathname}`)
      return route.abort('blockedbyclient')
    })
    await page.addInitScript(() => {
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('off'))
      localStorage.clear()
      localStorage.setItem('tmux-chat.prefs.synced', '1')
      localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%1', theme: 'light', voiceOff: true, voiceSound: false }))
    })

    const settings = page.locator('dialog.preferences[open]')
    const section = settings.locator('section.command-history')
    const rows = section.locator('.history-row')
    const exchange = rows.filter({ hasText: 'Set a reminder.' })
    const search = section.getByRole('searchbox', { name: 'Search the command history' })
    const bulk = section.getByRole('button', { name: 'Delete…', exact: true })
    const dialog = page.getByRole('dialog', { name: 'Delete history', exact: true })
    const submit = dialog.locator('button[type="submit"]')
    const rowTrash = exchange.getByRole('button', { name: 'Delete this exchange', exact: true })
    const shot = name => page.screenshot({ path: path.join(SHOTS, `${name}.png`) })
    const status = text => section.getByRole('status').getByText(text, { exact: true }).waitFor()
    const bodies = endpoint => history.requests.filter(request => request.endpoint === `command-history/${endpoint}`).map(request => request.body)
    const reads = () => history.requests.filter(request => request.method === 'GET' && request.endpoint === 'command-history').map(request => Object.fromEntries(request.params))
    async function open(width, options) {
      history = historyFixture(options)
      await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
      if (width < 800) await page.getByRole('button', { name: /menu|sessions|open the list/i }).first().click()
      await page.getByRole('button', { name: 'Settings', exact: true }).first().click()
      await settings.locator('[data-group="voice"]:visible').first().click()
      await section.scrollIntoViewIfNeeded()
      await section.waitFor()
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

    for (const [width, height] of sizes) {
      await page.setViewportSize({ width, height })
      async function check(name, options, run) {
        try {
          await open(width, options)
          await run()
          console.log(`ok ${width} ${name}`)
        } catch (error) {
          if (page.isClosed()) throw error
          failed++
          console.error(`FAIL ${width} ${name}\n${error.stack || error}`)
          await shot(`failure-${width}-${failed}`).catch(() => {})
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
      await check('inline Delete posts both IDs and reports two deleted entries', {}, async () => {
        const question = await rowQuestion()
        await question.getByRole('button', { name: 'Delete', exact: true }).click()
        await status('Deleted 2 entries.')
        await section.getByText('Open the notes.', { exact: true }).waitFor()
        assert.equal(await exchange.count(), 0)
        assert.deepEqual(bodies('delete'), [{ ids: ['question', 'answer'] }])
      })
      await check('inline delete 503 shows the row alert and preserves the exchange', { failDelete: true }, async () => {
        const question = await rowQuestion()
        await question.getByRole('button', { name: 'Delete', exact: true }).click()
        const alert = exchange.getByRole('alert').filter({ hasText: 'Could not delete.' })
        await alert.waitFor()
        assert.equal(await exchange.locator('.history-words').count(), 2)
        assert.deepEqual(bodies('delete'), [{ ids: ['question', 'answer'] }])
      })
      await check('Days defaults to today and counts the inclusive Tether-zone range', {}, async () => {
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
      await check('A word opens from bank search, trims whitespace, and disables deletion for zero matches', {}, async () => {
        await exchange.waitFor()
        await search.fill('bank')
        await section.getByText('No matching commands', { exact: true }).waitFor()
        await openBulk()
        assert.equal(await dialog.getByRole('radio', { name: 'A word' }).isChecked(), true)
        const keyword = dialog.getByRole('textbox', { name: /^Word or text/ })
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
      await check('A project without project facets explains why Delete is disabled', {}, async () => {
        await exchange.waitFor()
        await openBulk()
        await dialog.getByText('4 entries will be deleted.', { exact: true }).waitFor()
        await dialog.getByRole('radio', { name: 'A project' }).check()
        await dialog.getByRole('status').getByText('No entry names a project yet.', { exact: true }).waitFor()
        assert.equal(await submit.isDisabled(), true)
        assert.deepEqual(bodies('count'), [expectedDay().scope])
      })
      await check('A project counts the selected project name', { projects: true }, async () => {
        await exchange.waitFor()
        await openBulk()
        await dialog.getByRole('radio', { name: 'A project' }).check()
        await dialog.getByText('1 entry will be deleted.', { exact: true }).waitFor()
        assert.deepEqual(bodies('count').at(-1), { project: 'Home' })
        await dialog.getByRole('button', { name: /^Project: Home/ }).click()
        await dialog.getByRole('option', { name: /^Studio/ }).click()
        await dialog.getByText('2 entries will be deleted.', { exact: true }).waitFor()
        assert.deepEqual(bodies('count').slice(-2), [{ project: 'Home' }, { project: 'Studio' }])
      })
      await check('Everything counts all entries, posts the same scope, and displays the server removed number', {}, async () => {
        await exchange.waitFor()
        await openBulk()
        await dialog.getByRole('radio', { name: 'Everything' }).check()
        const deleteAll = dialog.getByRole('button', { name: 'Delete all 4 entries', exact: true })
        await deleteAll.waitFor()
        const scope = bodies('count').at(-1)
        assert.deepEqual(scope, { all: true })
        await shot(`bulk-all-${width}`)
        await deleteAll.click()
        await dialog.waitFor({ state: 'hidden' })
        await status('Deleted 3 entries.')
        assert.deepEqual(bodies('delete'), [scope])
      })
      await check('bulk delete 503 leaves the alert and dialog open, then Escape closes only that dialog', { failDelete: true }, async () => {
        await exchange.waitFor()
        await openBulk()
        await dialog.getByRole('button', { name: 'Delete 4 entries', exact: true }).click()
        await dialog.getByRole('alert').filter({ hasText: 'Could not delete.' }).waitFor()
        assert.deepEqual(bodies('delete'), [bodies('count').at(-1)])
        await page.keyboard.press('Escape')
        await dialog.waitFor({ state: 'hidden' })
        assert.equal(await settings.isVisible(), true)
        assert.equal(await exchange.isVisible(), true)
      })
      await check('empty store hides search and bulk Delete', { empty: true }, async () => {
        await section.getByText('No commands yet', { exact: true }).waitFor()
        assert.equal(await search.isVisible(), false)
        assert.equal(await bulk.isVisible(), false)
        await shot(`empty-${width}`)
      })
      await check('load 503 shows the error and Retry makes a fresh GET', { failGet: true }, async () => {
        const alert = section.getByRole('alert').filter({ hasText: 'Could not load the command history.' })
        await alert.waitFor()
        assert.deepEqual(reads(), [{ facets: '1' }])
        await alert.getByRole('button', { name: 'Retry' }).click()
        await exchange.waitFor()
        assert.deepEqual(reads(), [{ facets: '1' }, { facets: '1' }])
        assert.equal(await alert.count(), 0)
      })
      await check('Load more sends the cursor and appends rows without duplicates', { paginate: true }, async () => {
        await exchange.waitFor()
        assert.equal(await rows.count(), 2)
        await section.getByRole('button', { name: 'Load more', exact: true }).click()
        await section.getByText('Check the calendar.', { exact: true }).waitFor()
        assert.deepEqual(reads(), [{ facets: '1' }, { before: 'typed' }])
        assert.deepEqual(await rows.locator('.history-words').allTextContents(), [
          'Set a reminder.', 'Your reminder is set.', 'Open the notes.', 'Check the calendar.',
        ])
        assert.equal(await rows.count(), 3)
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
