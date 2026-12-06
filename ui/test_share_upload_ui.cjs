// Share's upload contract and queue, against the built UI and fixture-only requests.
// Also a recipe for node tools/verify.cjs --recipe test_share_upload_ui.cjs.
const assert = require('node:assert/strict')
const { createHash } = require('node:crypto')
const http = require('node:http')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, serveLocal, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const API = '**/mobile/api/share/'
const common = Buffer.alloc(72 * 1024, 65)
const original = Buffer.concat([common, Buffer.from('original suffix')])
const altered = Buffer.concat([common, Buffer.from('replaced suffix')])
const sha = bytes => createHash('sha256').update(bytes).digest('hex')
const pending = (name, bytes, id, options = {}) => ({
  id, name, size: bytes.length, sha256: sha(bytes), offset: common.length,
  mime: 'application/octet-stream', created: '2026-12-01T00:00:00Z', expires: 2000000000, ...options,
})
const stored = ({ id, name, size, mime, created }) => ({
  id, name, size, mime, kind: 'other', created, modified: created, has_thumb: false, source: 'you',
})
const verified = pending('field-packet.bin', original, 'a'.repeat(32))
const legacy = pending('older-packet.bin', original, 'b'.repeat(32), { sha256: null })
const share = page => page.getByRole('region', { name: 'Share', exact: true })
const tile = (page, name) => share(page).locator('.sh-tile').filter({ hasText: name })
const away = page => page.locator('.sh-upload-bar, .sh-uploads-away')

function navigation(page, ctx) {
  return page.locator(ctx.phone ? '.phone-tabbar' : '.app-rail')
}

async function openShare(page, ctx) {
  const nav = navigation(page, ctx)
  await nav.getByRole('button', { name: 'More', exact: true }).click()
  if (ctx.phone) await nav.getByRole('menuitem', { name: 'Share', exact: true }).click()
  else await page.getByRole('dialog', { name: 'More', exact: true }).getByRole('button', { name: 'Share', exact: true }).click()
  await share(page).waitFor()
}

async function choose(page, entries) {
  const picker = page.waitForEvent('filechooser')
  await share(page).getByRole('button', { name: 'Resume', exact: true }).press('Enter')
  await (await picker).setFiles(entries.map(([name, buffer]) => ({ name, buffer, mimeType: 'application/octet-stream' })))
}

async function lists(page, sessions, files = []) {
  await page.route(API + 'uploads', route => {
    assert.equal(route.request().method(), 'GET', 'Resume must reuse the server session')
    return route.fulfill({ json: { uploads: sessions } })
  })
  await page.route(API + 'list**', route => {
    const query = new URL(route.request().url()).searchParams
    return route.fulfill({ json: { files: query.get('source') === 'agent' ? [] : files, next: null, usage: usage(files) } })
  })
}

function usage(files) {
  return { used: files.reduce((sum, entry) => sum + entry.size, 0), count: files.length, quota: 2 ** 30 }
}

async function network(page, onLine) {
  await page.evaluate(online => {
    Object.defineProperty(navigator, 'onLine', { value: online, configurable: true })
    if (online) window.dispatchEvent(new Event('online'))
  }, onLine)
}

async function queue(page, ctx, { extra = [], renamed = false } = {}) {
  const inputs = [0, 1, 2].map(i => [`packet-${i + 1}.bin`, Buffer.concat([common, Buffer.from([i])])])
  const sessions = inputs.map(([name, bytes], i) => pending(name, bytes, String(i + 1).repeat(32)))
  const open = [...sessions, ...extra], files = [], cancelled = []
  await lists(page, open, files)
  await page.route(API + 'uploads/*/cancel', async route => {
    const id = new URL(route.request().url()).pathname.split('/').at(-2)
    cancelled.push(id)
    const index = open.findIndex(session => session.id === id)
    if (index >= 0) open.splice(index, 1)
    await route.fulfill({ json: { ok: true } })
  })
  await page.route(API + 'uploads/*?offset=*', async route => {
    const request = route.request(), url = new URL(request.url())
    const index = sessions.findIndex(session => url.pathname.endsWith(session.id))
    assert.notEqual(index, -1)
    const session = sessions[index]
    assert.equal(request.headers()['x-upload-sha256'], session.sha256)
    assert.equal(Number(url.searchParams.get('offset')), common.length)
    assert.deepEqual(request.postDataBuffer(), inputs[index][1].subarray(common.length))
    assert.ok(open.includes(session), 'The queued session still exists')
    const file = stored(session)
    files.push(file)
    open.splice(open.indexOf(session), 1)
    await route.fulfill({ json: { upload: { ...session, offset: session.size }, file } })
  })
  await openShare(page, ctx)
  await network(page, false)
  await choose(page, renamed ? inputs.map(([name, bytes]) => ['copy-' + name, bytes]) : inputs)
  await share(page).getByText('Waiting for a connection', { exact: true }).waitFor()
  return { inputs, sessions, files, cancelled }
}

async function finish(page, sessions) {
  const responses = sessions.map(session => page.waitForResponse(response =>
    response.url().includes('/uploads/' + session.id + '?offset=') && response.status() === 200))
  await network(page, true)
  await Promise.all(responses)
}

async function composerDoesNotOverlap(page, draft) {
  const input = page.locator('.composer textarea').first()
  await input.waitFor()
  if (draft) {
    await input.fill('A line of the draft\n'.repeat(5) + 'Sixth line')
    await input.evaluate(element => element.blur())
  }
  const exposed = await input.evaluate(element => {
    const field = element.getBoundingClientRect()
    const status = document.querySelector('.sh-upload-bar, .sh-uploads-away').getBoundingClientRect()
    const hits = document.elementFromPoint(field.x + field.width / 2, field.y + field.height / 2) === element
    const overlap = field.left < status.right && status.left < field.right && field.top < status.bottom && status.top < field.bottom
    return hits && !overlap
  })
  assert.ok(exposed, draft ? 'The six-line draft stays visible and clickable' : 'The empty composer stays visible and clickable')
  await input.click()
  assert.equal(await input.evaluate(element => document.activeElement === element), true)
  await input.evaluate(element => element.blur())
}

const scenarios = {
  'share-legacy': {
    landmark: '.sh-resume',
    prepare: page => lists(page, [legacy]),
    open: openShare,
  },
  'share-different-file': {
    landmark: '.sh-uploads .error',
    async open(page, ctx) {
      let writes = 0
      await lists(page, [verified])
      await page.route(API + 'uploads/*?offset=*', route => {
        writes++
        return route.fulfill({ json: { upload: { ...verified, offset: verified.size }, file: stored(verified) } })
      })
      await openShare(page, ctx)
      assert.equal(original.length, altered.length)
      await choose(page, [[verified.name, altered]])
      await page.getByText(/Choose the original file/).waitFor()
      assert.equal(writes, 0)
      await page.getByText('field-packet.bin did not finish', { exact: true }).waitFor()
    },
  },
  'share-receipt': {
    landmark: '.sh-grid',
    async open(page, ctx) {
      const sessions = [legacy], files = []
      let finalWrites = 0, receiptReads = 0
      await lists(page, sessions, files)
      await page.route(API + 'uploads/' + legacy.id + '?offset=*', async route => {
        const request = route.request()
        assert.equal(new URL(request.url()).searchParams.get('offset'), '0')
        assert.equal(request.headers()['x-upload-sha256'], sha(original))
        assert.deepEqual(request.postDataBuffer(), original)
        finalWrites++
        sessions.pop()
        files.push(stored(legacy))
        await route.fulfill({ status: 200, contentType: 'application/json', body: '{' })
      })
      await page.route(API + 'uploads/' + legacy.id, route => {
        receiptReads++
        return route.fulfill({ json: { upload: { ...legacy, sha256: sha(original), offset: legacy.size }, file: stored(legacy) } })
      })
      await openShare(page, ctx)
      await choose(page, [[legacy.name, original]])
      await page.getByText('Added 1 file', { exact: true }).waitFor()
      assert.equal(finalWrites, 1)
      assert.equal(receiptReads, 1)
      await page.reload()
      await openShare(page, ctx)
      await tile(page, legacy.name).waitFor()
      assert.equal(await page.locator('.sh-resume').count(), 0)
    },
  },
  'share-protected-session': {
    landmark: '.sh-head',
    async open(page, ctx) {
      const unrelated = pending('untouched.bin', Buffer.concat([original, Buffer.from('more')]), 'f'.repeat(32))
      const { sessions, cancelled } = await queue(page, ctx, { extra: [unrelated] })
      const uploads = share(page).locator('.sh-uploads')
      await uploads.getByText(/^Paused at/).nth(1).waitFor()
      await uploads.getByText('Waiting', { exact: true }).waitFor()
      const answer = page.waitForResponse(response => response.url().includes(unrelated.id + '/cancel'))
      await share(page).getByRole('button', { name: 'Discard', exact: true }).click()
      await answer
      assert.deepEqual(cancelled, [unrelated.id])
      await finish(page, sessions)
      await page.getByText('Added 3 files', { exact: true }).waitFor()
    },
  },
  'share-away-chat': {
    landmark: '.sh-upload-bar',
    async open(page, ctx) {
      await queue(page, ctx)
      await navigation(page, ctx).getByRole('button', { name: 'Chats', exact: true }).click()
      await away(page).getByText('Adding 3 files', { exact: true }).waitFor()
      await composerDoesNotOverlap(page, false)
      await composerDoesNotOverlap(page, true)
    },
  },
  'share-queue-finished': {
    landmark: '.sh-grid',
    async open(page, ctx) {
      await page.route('**/mobile/api/attention', route => route.fulfill({ json: { handled_today: 0 } }))
      const { inputs, sessions, files } = await queue(page, ctx, { renamed: true })
      await navigation(page, ctx).getByRole('button', { name: 'Home', exact: true }).click()
      await away(page).getByText('Adding 3 files', { exact: true }).waitFor()
      await away(page).getByRole('button', { name: 'Open Share', exact: true }).press('Enter')
      await share(page).waitFor()
      await navigation(page, ctx).getByRole('button', { name: 'Home', exact: true }).click()
      await away(page).getByRole('button', { name: 'Hide upload progress' }).click()
      await away(page).waitFor({ state: 'hidden' })
      await finish(page, sessions)
      assert.equal(files.length, 3)
      await openShare(page, ctx)
      for (const [name] of inputs) await tile(page, name).waitFor()
      assert.equal(await page.locator('.sh-resume').count(), 0)
    },
  },
  'share-pagination': {
    landmark: '.sh-head',
    async open(page, ctx) {
      const first = Array.from({ length: 60 }, (_, i) => stored(pending(`First page ${i + 1}.bin`, original, `first-${i}`)))
      const second = stored(pending('Second page.bin', original, 'second'))
      const newFile = stored(pending('New upload.bin', original, 'new'))
      let firstReads = 0, added = false
      await lists(page, [])
      await page.route(API + 'list**', route => {
        const query = new URL(route.request().url()).searchParams
        const agent = query.get('source') === 'agent', cursor = query.has('cursor'), usageOnly = query.get('limit') === '1'
        if (!agent && !cursor && !usageOnly) firstReads++
        const latest = added ? [newFile, ...first] : first
        const files = agent ? [] : cursor ? [second] : usageOnly ? latest.slice(0, 1) : latest.slice(0, 60)
        return route.fulfill({ json: { files, next: agent || cursor || usageOnly ? null : 'page-2', usage: usage([...latest, second]) } })
      })
      await page.route(API + 'upload', route => {
        added = true
        return route.fulfill({ json: { file: newFile } })
      })
      await openShare(page, ctx)
      await tile(page, first[0].name).waitFor()
      await share(page).locator('.sh-more').scrollIntoViewIfNeeded()
      await tile(page, second.name).waitFor()
      await share(page).locator('input[type=file]').setInputFiles({ name: newFile.name, buffer: original, mimeType: newFile.mime })
      await tile(page, newFile.name).waitFor()
      assert.equal(firstReads, 1, 'A completion must not reload page one')
      assert.equal(await tile(page, second.name).count(), 1, 'The already loaded next page must stay in the grid')
    },
  },
}

module.exports = scenarios

if (require.main === module) run().catch(error => { console.error(error); process.exitCode = 1 })

async function run() {
  const dist = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
  const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.json': 'application/json',
    '.svg': 'image/svg+xml', '.png': 'image/png', '.webmanifest': 'application/manifest+json' }
  const server = http.createServer(async (request, reply) => {
    const url = new URL(request.url, 'http://127.0.0.1')
    const file = path.resolve(dist, '.' + decodeURIComponent(url.pathname.slice('/chat'.length)), url.pathname === '/chat/' ? 'index.html' : '')
    try {
      if (!url.pathname.startsWith('/chat/') || !file.startsWith(dist + path.sep) || file.endsWith('/sw.js')) throw new Error('outside the fixture build')
      const data = await fs.readFile(file)
      reply.writeHead(200, { 'Content-Type': mime[path.extname(file)] || 'application/octet-stream' })
      reply.end(data)
    } catch { reply.writeHead(404); reply.end() }
  })
  await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
  const origin = 'http://127.0.0.1:' + server.address().port
  const pane = { id: '%3', tmux_session: '$1', label: 'Fixture', pane_name: 'Fixture', agent: 'claude',
    dir: '/project', state: 'Idle', writable: true, thread: 't3', approval: null }
  const fixture = {
    reminders: emptyApiFixtures.reminders,
    sessions: { sessions: [pane], default_thread: pane.thread },
    chat: { messages: [], busy: false, session: pane.id, agent: pane.agent, thread: pane.thread, writable: true,
      state: 'Idle', approval: null, earlier: 0, limit: 100 },
    footer: { observed: true, mode: 'default', notices: [] },
    subagents: { main: null, agents: [], tasks: [] },
    'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
    update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Fixture' },
    catalog: { commands: [], plugins: [], mcp: [], note: '' }, 'codex-runs': { pane: pane.id, running: 0, runs: [] },
    'browser/agents': { enabled: false, available: false, reason: 'off', agents: [], asks: [] },
    'browser/signed/access': { enabled: false, requests: [], grants: [], ended: [] },
    'autonomy/review': { due: false, new: 0, disputed: 0, total: 0, groups: [] },
    undo: { entries: [], next_undo: null, next_redo: null, next_undo_label: null, next_redo_label: null },
    usage: { claude: null, codex: null }, 'work/board': { projects: [], items: [] },
  }
  let browser
  const failed = []
  try {
    browser = await getBrowser()
    const context = browser.contexts()[0]
    if (!context || context.pages().length >= 3) throw new Error('No room for a Share fixture tab')
    const routeAssets = origin + '/chat/**'
    await context.route(routeAssets, serveLocal)
    try {
      for (const [width, height] of [[320, 640], [1280, 800]]) {
        for (const [name, scenario] of Object.entries(scenarios)) {
          const page = await context.newPage()
          try {
            const prefs = prefsStore({ prefs: { selected: pane.id, voiceOff: true } })
            const errors = []
            page.on('pageerror', error => errors.push(error.stack || error.message))
            page.setDefaultTimeout(7000)
            await page.setViewportSize({ width, height })
            await page.emulateMedia({ reducedMotion: 'reduce' })
            await page.routeWebSocket('**/*', socket => socket.close())
            await page.route('**/*', route => {
              const request = route.request(), url = new URL(request.url())
              if (url.origin !== origin) return route.abort('blockedbyclient')
              if (url.pathname.startsWith('/chat/')) return route.fallback()
              const endpoint = url.pathname.slice('/mobile/api/'.length)
              if (endpoint.endsWith('stream')) return route.fulfill({ status: 204 })
              if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
              return route.fulfill({ json: fixture[endpoint] ?? {} })
            })
            await page.addInitScript(() => { localStorage.clear(); navigator.serviceWorker?.getRegistrations().then(items => items.forEach(item => item.unregister())) })
            const ctx = { width, phone: width < 768 }
            if (scenario.prepare) await scenario.prepare(page, ctx)
            await page.goto(origin + '/chat/?session=' + encodeURIComponent(pane.id))
            await scenario.open(page, ctx)
            await page.locator(scenario.landmark).first().waitFor()
            assert.deepEqual(errors, [])
            console.log(`ok ${name} ${width}`)
          } catch (error) {
            failed.push(`${name} ${width}: ${error.message}`)
          } finally { await page.close() }
        }
      }
    } finally { await context.unroute(routeAssets, serveLocal) }
  } finally {
    await browser?.close()
    server.close()
  }
  assert.deepEqual(failed, [])
}
