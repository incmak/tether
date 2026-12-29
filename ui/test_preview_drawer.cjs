// The preview drawer: Claude artifact cards, artifact links, HTML file chips and links to dev servers (localhost) in a chat.
// Run against an existing build (DIST). Every API request stays in this page's fixtures.
const http = require('node:http')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser, serveLocal, prefsStore, emptyApiFixtures } = require('./browser_test_helper.cjs')

const DIST = path.resolve(process.env.DIST || path.join(__dirname, 'dist'))
const SHOTS = process.env.SHOTS || ''
const galleryOnly = process.argv.includes('--gallery')
const REMOTE = 'https://claude.ai/artifact/AbCdEf123456'
const ARTIFACT = { url: REMOTE, path: '/tmp/claude-1000/x/scratchpad/plan.html', title: 'Launch plan with a long title that has to wrap or cut' }
// A preview port answers 401 with a page that tells the drawer (server/dev_previews.py).
const ENDED = delay => `<!doctype html><meta charset="utf-8"><title>Ended</title><body><p id="ended">This preview has ended</p><script>setTimeout(() => parent.postMessage({ tetherPreview: 'expired' }, '*'), ${delay})</script></body>`
const SERVERS = [{ port: 5174, name: 'node', folder: 'shop-with-a-long-folder-name' }, { port: 5199, name: 'node', folder: 'old' }, { port: 8000, name: '', folder: '' }]
// The "Dev servers" view (... menu). 8000 stops only by force; 9000 is refused (it stopped being a dev server).
const MANAGED = [{ port: 5174, name: 'node', folder: 'shop-with-a-long-folder-name-that-has-to-wrap-on-a-phone' }, { port: 8000, name: 'python3', folder: 'site' },
  { port: 5300, name: 'vite', folder: 'docs' }, { port: 5301, name: 'vite', folder: 'blog' }, { port: 9000, name: 'node', folder: 'api' }]
const PAGE = '<!doctype html><meta charset="utf-8"><title>Page</title><body style="margin:0"><h1 id="made">Made by an agent</h1></body>'
const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACklEQVR4AWNgAAAAAgABc3UBGAAAAABJRU5ErkJggg==', 'base64')

function galleryPage(kind) {
  const images = (kind === 'trail' ? ['Trail', 'Bridge', 'Summit'] : ['Lighthouse', 'Horizon']).map(name => ({
    name, path: `${kind}/${name.toLowerCase()}.png`,
  }))
  return `<!doctype html><meta charset="utf-8"><h1>Image gallery</h1>
    <button id="outside">Try other folder</button>
    ${kind === 'trail' ? '<a href="coast.html" id="coast">Open coastal gallery</a>' : ''}
    <div style="height:1000px"></div>
    ${images.map(image => `<p><a href="${image.path}">${image.name}</a></p>`).join('')}
    <script>
      const images = ${JSON.stringify(images)}
      let clicked, ready = 0
      addEventListener('message', event => {
        if (event.source !== parent) return
        if (event.data?.tetherPreview === 'gallery-ready') document.body.dataset.ready = ++ready
        if (event.data?.tetherPreview === 'gallery-closed') clicked?.focus({ preventScroll: true })
      })
      const request = () => parent.postMessage({ tetherPreview: 'request-gallery' }, '*')
      document.querySelectorAll('p > a').forEach((link, index) => link.onclick = event => {
        if (!ready) return
        event.preventDefault()
        clicked = link
        parent.postMessage({ tetherPreview: 'open-gallery', page: location.href, index, images }, '*')
      })
      document.querySelector('#outside').onclick = () => {
        parent.postMessage({ tetherPreview: 'open-gallery', page: location.href, index: 0,
          images: [{ path: '/mobile/preview/unrelated/token.png', name: 'Other folder' }] }, '*')
        request()
      }
      request()
    </script>`
}

function fixtures() {
  const pane = { id: '%1', tmux_session: '$1', label: 'Preview test', agent: 'claude', dir: '/srv/project', state: 'Idle',
    writable: true, thread: 'preview-thread', approval: null }
  const messages = [{ id: 'm1', role: 'user', text: 'Make the plan page.', time: '2026-11-15T08:00:00Z' },
    { id: 'm2', role: 'assistant', kind: 'actions', text: 'Artifact', count: 1, time: '2026-11-15T08:00:05Z',
      tools: [{ id: 't1', name: 'Artifact', title: 'Publish plan.html', is_error: false, status: 'complete', artifact: ARTIFACT }] },
    { id: 'm3', role: 'assistant', time: '2026-11-15T08:00:09Z',
      text: `Done. Read [the plan](${REMOTE}), open \`site/index.html\` or \`site/broken.html\`, then \`site/trail.html\` or \`site/coast.html\`, or run [the dev server](http://localhost:5173/app?tab=1#top).`
        + ' The shop runs on `http://127.0.0.1:3000/`, the old one on `localhost:5199`, and [the stale one](http://localhost:5180/) has ended. A new app is on `localhost:5200`. [No port](http://localhost/) is a plain link.' }]
  return {
    reminders: emptyApiFixtures.reminders,
    undo: emptyApiFixtures.undo,
    sessions: { sessions: [pane], default_thread: pane.thread },
    chat: { messages, busy: false, thread: pane.thread, agent: pane.agent, writable: true, session: pane.id, earlier: 0, limit: 100,
      state: 'Idle', approval: null, attention: null },
    footer: { observed: true, model: 'Claude', mode: 'default', notices: [] },
    'projects/marks': {}, 'projects/backlog': { text: '' }, 'side-shells': { shells: [] },
    update: { current: '0.0.0', latest: '0.0.0', available: false }, host: { name: 'Test server', office: false },
    catalog: { commands: [], plugins: [], mcp: [], note: '' }, stream: {},
    'codex-runs': { pane: '%1', running: 0, runs: [] }, 'autonomy/review': { due: false, reason: null, new: 0, disputed: 0, total: 0, last_review: 0, snoozed_until: 0, groups: [] },
    'browser/agents': { enabled: false, available: false, reason: 'Fixture browser off', agents: [], asks: [] },
    'browser/signed/access': { browser: 'signed', requests: [], grants: [], ended: [] },
    'work/board': { revision: 1, projects: [], items: [], stages: [] },
    usage: { claude: null, codex: null }, subagents: { main: { model: null, context: null, title: null }, agents: [], tasks: [] },
  }
}

async function main() {
  let browser, page, server, passed = 0, failed = 0
  const check = (name, errors) => {
    if (errors.length) { failed++; console.log(`FAIL ${name}: ${errors.join('; ')}`) } else { passed++; console.log(`ok ${name}`) }
  }
  try {
    await fs.access(path.join(DIST, 'index.html'))
    if (SHOTS) await fs.mkdir(SHOTS, { recursive: true })
    server = http.createServer(async (req, res) => {
      const url = new URL(req.url, 'http://127.0.0.1')
      const file = url.pathname === '/chat/' ? path.join(DIST, 'index.html') : path.resolve(DIST, '.' + decodeURIComponent(url.pathname.slice('/chat'.length)))
      if (req.method !== 'GET' || url.pathname.endsWith('/sw.js') || !url.pathname.startsWith('/chat/') || !file.startsWith(DIST)) { res.writeHead(404); res.end(); return }
      try {
        const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.json': 'application/json', '.webmanifest': 'application/manifest+json' }
        const bytes = await fs.readFile(file)
        res.writeHead(200, { 'Content-Type': mime[path.extname(file)] || 'application/octet-stream', 'Cache-Control': 'no-store' })
        res.end(bytes)
      } catch { res.writeHead(404); res.end() }
    })
    await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
    const origin = `http://127.0.0.1:${server.address().port}`
    browser = await getBrowser()
    const context = browser.contexts()[0]
    if (!context || context.pages().length >= 3) throw new Error('Shared browser has no context or already has three tabs')
    for (const width of galleryOnly ? [320, 1280] : [320, 390, 768, 1280]) {
      const name = `drawer-${width}`, errors = [], posts = [], pageErrors = [], frames = []
      let unrelatedImageRequests = 0, holdGallery = null
      // One width waits past the time in which an ended frame means "the browser did not keep the cookie".
      const endedAfter = width === 390 ? 8300 : 50
      let released = 0
      let devList = SERVERS
      const killed = new Set()
      const idOf = row => row.id ?? `ino-${row.port}-${row.name}-${row.folder}`  // a new program on a port: a new id
      const running = port => devList.find(row => row.port === port && !killed.has(port))
      let listGate = null, lists = 0  // holds the list answer; counts list answers
      let stopRuns = false, stopGate = null  // the server's lock: one stop request at a time, else 429 busy
      const fixture = fixtures()
      if (page) await page.close().catch(() => {})
      page = await context.newPage()
      page.setDefaultTimeout(10000)
      // Playwright's own per-frame script reads navigator.serviceWorker, which throws in the sandboxed preview frame.
      page.on('pageerror', error => { if (!/Service worker is disabled because the context is sandboxed/.test(error.message)) pageErrors.push(error.message) })
      await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: 'light' })
      await page.routeWebSocket('**/*', socket => socket.close())
      const prefs = prefsStore()
      await page.route('**/*', async route => {
        const request = route.request(), url = new URL(request.url())
        if (url.pathname.endsWith('/sw.js')) return route.fulfill({ status: 404, body: '' })
        if (url.pathname === '/__tether_preview__/open' && /^77\d\d$/.test(url.port)) {
          frames.push(url.href)
          const delay = /^ended-(\d+)/.exec(url.searchParams.get('token'))
          return route.fulfill({ status: delay ? 401 : 200, contentType: 'text/html', body: delay ? ENDED(delay[1]) : PAGE })
        }
        if (url.pathname.startsWith('/mobile/preview/unrelated/')) unrelatedImageRequests++
        if (url.pathname.startsWith('/mobile/preview/') && url.pathname.endsWith('.png')) {
          return route.fulfill({ status: 200, contentType: 'image/png', body: PNG })
        }
        const gallery = /^\/mobile\/preview\/token123\/(trail|coast)\.html$/.exec(url.pathname)
        if (gallery) {
          if (holdGallery) await holdGallery
          return route.fulfill({ contentType: 'text/html', body: galleryPage(gallery[1]), headers: { 'Content-Security-Policy': 'sandbox allow-scripts' } })
        }
        if (url.pathname.startsWith('/mobile/preview/')) return route.fulfill({ status: 200, contentType: 'text/html', body: PAGE, headers: { 'Content-Security-Policy': 'sandbox allow-scripts' } })
        if (url.pathname.includes('/api/')) {
          const endpoint = url.pathname.split('/api/')[1]
          if (endpoint === 'prefs') return route.fulfill({ json: request.method() === 'GET' ? prefs.get() : prefs.post(request.postDataJSON()) })
          if (request.method() !== 'GET') {
            const body = request.postDataJSON() || {}
            posts.push({ endpoint, body })
            if (endpoint === 'file-check') return route.fulfill({ json: { results: Object.fromEntries(body.paths.map(item => [item, true])) } })
            if (endpoint === 'preview') return body.path === 'site/broken.html'
              ? route.fulfill({ status: 404, json: { error: 'That file is not there.' } })
              : route.fulfill({ json: { url: `/mobile/preview/token123/${body.path.split('/').pop()}`, name: 'x', path: body.path } })
            if (endpoint === 'dev-preview') {
              if (body.port === 5200 && !released) return route.fulfill({ status: 503, json: { error: 'All 2 preview ports are in use (localhost:5173, localhost:3000). Release one to preview port 5200.', code: 'pool-full' } })
              if (body.port === 5199) return route.fulfill({ status: 404, json: { error: 'Nothing listens on port 5199. Start the dev server, then try again.', code: 'not-listening' } })
              const pool = body.port === 3000 ? 7701 : 7700, turn = posts.filter(post => post.endpoint === 'dev-preview').length - 1
              const token = body.port === 5180 ? `ended-${endedAfter}-${turn}` : `frame${turn}`
              const next = `&next=${encodeURIComponent(body.path)}`
              return route.fulfill({ json: { port: pool, dev_port: body.port, frame: `/__tether_preview__/open?token=${token}${next}`, browser: `/__tether_preview__/open?token=browser${turn}${next}` } })
            }
            if (endpoint === 'dev-preview/stop') {
              if (stopRuns) return route.fulfill({ status: 429, json: { error: 'Tether is stopping other dev servers. Try again in a moment.', code: 'busy' } })
              // The server stops only the program the list named: an id for every port, or nothing stops (400).
              if (!body.expect || body.ports.some(port => typeof body.expect[port] !== 'string')) return route.fulfill({ status: 400, json: { error: 'Name the id that the list showed for each port.', code: 'bad-port' } })
              stopRuns = true
              const gate = stopGate  // the server checks and signals first, then waits for the socket to close
              const results = [...new Set(body.ports)].map(port => {
                const now = running(port)
                if (body.expect && String(port) in body.expect && now && idOf(now) !== body.expect[port]) return { port, state: 'changed' }
                if (port === 9000) return { port, state: 'refused', error: 'localhost:9000 is not a dev server now.' }
                if (port === 8000 && !body.force) return { port, state: 'still-running' }
                killed.add(port)
                return { port, state: 'stopped' }
              })
              await new Promise(resolve => setTimeout(resolve, 400))
              if (gate) await gate
              stopRuns = false
              return route.fulfill({ json: { results } })
            }
            if (endpoint === 'dev-preview/release') { released = body.port; return route.fulfill({ json: { ok: true, assigned: [{ port: 7701, dev_port: 3000 }], free: 1 } }) }
            if (endpoint === 'browser/new') return route.fulfill({ json: { id: 'tab9', url: body.url, title: '' } })
            return route.fulfill({ json: { ok: true, accepted: true } })
          }
          if (endpoint === 'stream') return route.fulfill({ status: 204, body: '' })
          if (endpoint === 'dev-preview') {
            if (listGate) await listGate
            lists += 1
            const full = posts.findLast(post => post.endpoint === 'dev-preview')?.body.port === 5200 && !released  // the pool is full only for the new app; other posts (ui-usage) may come after
            return route.fulfill({ json: { servers: devList.filter(row => !killed.has(row.port)).map(row => ({ ...row, id: idOf(row) })), previews: [{ port: 7700, dev_port: 5173, hint: null }, { port: 7701, dev_port: 3000, hint: 'next', worker: true }],
              assigned: [{ port: 7700, dev_port: 5174 }, { port: 7701, dev_port: 3000 }], free: full ? 0 : 8 } })
          }
          return route.fulfill({ json: fixture[endpoint] || {} })
        }
        if (url.origin === origin && url.pathname.startsWith('/chat/')) return serveLocal(route)
        return route.abort('blockedbyclient')
      })
      await page.addInitScript(() => {
        if (window !== window.top) return // The sandboxed preview frame has no storage or service workers.
        if ('serviceWorker' in navigator) navigator.serviceWorker.register = () => Promise.reject(new Error('Fixture disables service workers'))
        // Wrap MessageChannel so the stop-focus regression probe defers React's scheduler turn past one paint frame
        // even when a concurrent poll already queued the scheduler loop and skipped a fresh postMessage.
        const NativeChannel = window.MessageChannel
        const onmessageDesc = Object.getOwnPropertyDescriptor(MessagePort.prototype, 'onmessage')
        if (NativeChannel && onmessageDesc?.set) {
          window.MessageChannel = function (...args) {
            const channel = new NativeChannel(...args)
            let handler = null
            Object.defineProperty(channel.port1, 'onmessage', {
              configurable: true,
              get: () => handler,
              set(fn) {
                handler = fn
                onmessageDesc.set.call(channel.port1, fn ? function (event) {
                  if (window.__holdStopCommit && event.data === null) {
                    window.__holdStopCommit = false
                    requestAnimationFrame(() => {
                      document.documentElement.dataset.stopFocusBeforeCommit = document.activeElement?.getAttribute('aria-label') ?? ''
                      fn.call(this, event)
                    })
                    return
                  }
                  return fn.call(this, event)
                } : fn)
              },
            })
            return channel
          }
        }
        localStorage.clear()
        localStorage.setItem('tmux-chat.prefs.synced', '1')
        localStorage.setItem('tmux-chat.prefs.v1', JSON.stringify({ selected: '%1', theme: 'light', voiceOff: true, voiceSound: false, sidePins: [], look: { layout: 'classic', surface: 'flat', backdrop: 'ember' } }))
      })
      try {
        const height = 800
        await page.setViewportSize({ width, height })
        await page.goto(`${origin}/chat/?session=%251`, { waitUntil: 'load' })
        await page.waitForSelector('.composer textarea')
        const drawer = page.locator('dialog.preview-drawer')
        const frameShows = async () => {
          await drawer.locator('iframe').waitFor()
          await page.frameLocator('dialog.preview-drawer iframe').locator('#made').waitFor()
          await drawer.locator('.preview-loading').waitFor({ state: 'detached' })
        }
        const closeDrawer = async () => {
          await page.keyboard.press('Escape')
          await page.waitForFunction(() => !document.querySelector('dialog.preview-drawer')?.open)
        }

        const checkGallery = async () => {
          const galleryFrame = drawer.frameLocator('iframe')
          const viewer = page.locator('dialog.image-viewer[open]')
          const waitForThumbnailFocus = async link => {
            // Another test tab can take foreground focus while these documents still have the correct active elements.
            await page.waitForFunction(() => document.activeElement === document.querySelector('dialog.preview-drawer[open] iframe'))
            const thumbnail = await link.elementHandle()
            try {
              const owner = await thumbnail.ownerFrame()
              await owner.waitForFunction(node => node === document.activeElement, thumbnail)
            } finally { await thumbnail.dispose() }
          }
          await page.getByRole('button', { name: 'Open site/trail.html' }).click()
          const bridge = galleryFrame.getByRole('link', { name: 'Bridge', exact: true })
          await drawer.locator('.preview-loading').waitFor({ state: 'detached' })
          await bridge.click()
          await viewer.getByText('2 / 3', { exact: true }).waitFor().catch(async error => {
            if (!await bridge.count()) throw new Error('Opening the thumbnail replaced the gallery with the bare PNG')
            throw error
          })
          await viewer.getByRole('button', { name: 'Next image' }).click()
          await viewer.getByText('3 / 3', { exact: true }).waitFor()
          if (!await viewer.getByRole('button', { name: 'Next image' }).isDisabled()) errors.push('gallery advances beyond the last image')
          await page.keyboard.press('ArrowLeft')
          await viewer.getByText('2 / 3', { exact: true }).waitFor()
          await viewer.getByRole('button', { name: 'Previous image' }).click()
          await viewer.getByText('1 / 3', { exact: true }).waitFor()
          if (!await viewer.getByRole('button', { name: 'Previous image' }).isDisabled()) errors.push('gallery moves before the first image')
          await page.keyboard.press('ArrowRight')
          await viewer.getByText('2 / 3', { exact: true }).waitFor()
          if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-gallery.png`) })
          await page.keyboard.press('Escape')
          await viewer.waitFor({ state: 'hidden' })
          await waitForThumbnailFocus(bridge)
          await bridge.evaluate(link => { if (document.activeElement !== link || scrollY === 0) throw new Error('Gallery lost the opening link or its scroll position') })
          await bridge.click()
          await viewer.waitFor()
          await page.evaluate(() => history.back())
          await viewer.waitFor({ state: 'hidden' })
          await bridge.waitFor()
          await bridge.click()
          await viewer.waitFor()
          await page.waitForFunction(() => history.state?.layer === 2)
          await page.evaluate(() => history.go(-2))
          await drawer.waitFor({ state: 'hidden' })
          await viewer.waitFor({ state: 'hidden' })

          let releaseGallery
          holdGallery = new Promise(resolve => { releaseGallery = resolve })
          try {
            await page.getByRole('button', { name: 'Open site/trail.html' }).click()
            await drawer.locator('iframe').waitFor()
            if (await viewer.count()) errors.push('reopening the same token restored the old viewer before the new iframe loaded')
            if (await drawer.locator('.preview-loading').isHidden()) errors.push('reopening the same token reused its old loaded state')
          } finally {
            holdGallery = null
            releaseGallery()
          }
          await galleryFrame.locator('body[data-ready]').waitFor()
          await galleryFrame.getByRole('button', { name: 'Try other folder' }).click()
          if (unrelatedImageRequests || await viewer.count()) errors.push('gallery accepted an image outside this preview')
          await drawer.getByRole('button', { name: 'Reload' }).click()
          await galleryFrame.locator('body[data-ready]').waitFor()
          await bridge.click()
          await viewer.getByText('2 / 3', { exact: true }).waitFor()
          await viewer.getByRole('button', { name: 'Close viewer' }).click()
          await bridge.waitFor()
          await galleryFrame.getByRole('link', { name: 'Open coastal gallery', exact: true }).click()
          await galleryFrame.locator('body[data-ready]').waitFor()
          await galleryFrame.getByRole('link', { name: 'Lighthouse', exact: true }).click()
          await viewer.getByText('1 / 2', { exact: true }).waitFor()
          if (!await viewer.getByRole('button', { name: 'Previous image' }).isDisabled()) errors.push('gallery moves before the first image')
          await viewer.getByRole('button', { name: 'Next image' }).click()
          await viewer.getByText('Horizon', { exact: true }).waitFor()
          await viewer.getByRole('button', { name: 'Close viewer' }).click()
          await viewer.waitFor({ state: 'hidden' })
          await waitForThumbnailFocus(galleryFrame.getByRole('link', { name: 'Lighthouse', exact: true }))
          await drawer.getByRole('button', { name: 'Close', exact: true }).click()
          await drawer.waitFor({ state: 'hidden' })
        }
        if (galleryOnly) {
          await checkGallery()
          check(name, [...errors, ...pageErrors])
          continue
        }

        // 1. The artifact card under the tool group opens the local copy, and links to claude.ai.
        const card = page.locator('.tool-artifacts li')
        await card.waitFor()
        if (await card.count() !== 1) errors.push(`${await card.count()} artifact cards, want 1`)
        if (await card.getByRole('link', { name: /on claude\.ai/ }).getAttribute('href') !== REMOTE) errors.push('the card has no claude.ai link')
        const opener = card.locator('button.artifact-main')
        const cardBox = await card.boundingBox()
        if (!cardBox || cardBox.height < 44) errors.push(`the card is ${cardBox && Math.round(cardBox.height)} px high`)
        await opener.click()
        await frameShows()
        const preview = posts.find(post => post.endpoint === 'preview')
        if (preview?.body.path !== ARTIFACT.path || preview?.body.session !== '%1') errors.push(`preview asked for ${JSON.stringify(preview?.body)}`)
        if (!(await drawer.locator('h2').innerText()).startsWith('Launch plan')) errors.push('wrong drawer title')
        if (!(await drawer.locator('.preview-sub').innerText()).includes('Claude artifact')) errors.push('no artifact subtitle')
        if (await drawer.getByRole('link', { name: 'Open on claude.ai' }).getAttribute('href') !== REMOTE) errors.push('the drawer does not open claude.ai')
        if (await drawer.locator('iframe').getAttribute('sandbox') === null || (await drawer.locator('iframe').getAttribute('sandbox')).includes('allow-same-origin')) errors.push('the frame is not sandboxed')

        // 2. Geometry: a phone sheet leaves 5-10% of the chat in view; a wide screen gets a full-screen modal.
        let box = await drawer.boundingBox()
        if (width < 600) {
          const gap = box.y / height
          if (gap < 0.05 || gap > 0.1) errors.push(`the sheet starts at ${Math.round(gap * 100)}% of the height`)
          if (Math.round(box.width) !== width) errors.push(`the sheet is ${Math.round(box.width)} px wide`)
          if (await drawer.getByRole('button', { name: 'Phone width' }).isVisible()) errors.push('phone width shows on a phone')
          const title = await drawer.locator('h2').boundingBox()
          if (title.width < width * 0.6) errors.push(`the title gets ${Math.round(title.width)} px`)
        } else {
          if (Math.round(box.x) !== 0 || Math.round(box.y) !== 0 || Math.round(box.height) !== height || Math.round(box.width) !== width) errors.push(`the modal box is ${JSON.stringify(box)}`)
          if (await drawer.getByRole('button', { name: 'Full screen' }).isVisible()) errors.push('full screen shows on a wide screen')
          await drawer.getByRole('button', { name: 'Phone width' }).click()
          const frameBox = await drawer.locator('iframe').boundingBox()
          if (Math.round(frameBox.width) > 390) errors.push(`phone width frame is ${Math.round(frameBox.width)} px`)
          await drawer.getByRole('button', { name: 'Phone width' }).click()
        }
        // 3. Phone: full screen covers the whole view; a second press restores it.
        const full = drawer.getByRole('button', { name: 'Full screen' })
        if (width < 600) {
        await full.click()
        box = await drawer.boundingBox()
        if (Math.round(box.y) !== 0 || Math.round(box.height) !== height || Math.round(box.width) !== width) errors.push(`full screen box is ${JSON.stringify(box)}`)
        if (await full.getAttribute('aria-pressed') !== 'true') errors.push('full screen is not pressed')
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-full.png`) })
        await full.click()
        }
        for (const button of await drawer.locator('.preview-head :is(button, a)').all()) {
          if (!await button.isVisible()) continue
          const size = await button.boundingBox()
          if (size.height < 24 || size.width < 24) errors.push(`a drawer control is ${Math.round(size.width)}x${Math.round(size.height)} px`)
          if (!await button.getAttribute('aria-label')) errors.push('a drawer control has no name')
        }
        const headBox = await drawer.locator('.preview-head').boundingBox()
        if (Math.round(headBox.width) > width) errors.push('the drawer header is wider than the view')
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}.png`) })
        await closeDrawer()
        if (!await opener.evaluate(node => node === document.activeElement)) errors.push('focus does not return to the card')

        // 4. The claude.ai link in the reply opens the same local copy.
        await page.getByRole('button', { name: /^Preview Launch plan/ }).click()
        await frameShows()
        await closeDrawer()

        // 5. An HTML file chip opens the file by its path; a refused file shows the reason and a retry.
        await page.getByRole('button', { name: 'Open site/index.html' }).click()
        await frameShows()
        if (await drawer.locator('h2').innerText() !== 'index.html') errors.push('the file title is wrong')
        if (!(await drawer.getByRole('link', { name: 'Open in browser' }).getAttribute('href')).includes('/mobile/preview/token123/index.html')) errors.push('Open in browser has the wrong link')
        // View source reads the preview link (it also works for scratchpad pages) and offers no edit.
        await drawer.getByRole('button', { name: 'View source' }).click()
        const source = page.locator('dialog[open]').filter({ hasText: 'Made by an agent' }).filter({ hasNot: page.locator('iframe') })
        await source.waitFor({ timeout: 5000 }).catch(() => errors.push('View source does not show the HTML'))
        if (await source.getByRole('button', { name: 'Edit' }).count()) errors.push('the page source can be edited')
        await page.keyboard.press('Escape')
        await source.waitFor({ state: 'hidden', timeout: 5000 }).catch(() => errors.push('the source viewer does not close'))
        await closeDrawer()
        await page.getByRole('button', { name: 'Open site/broken.html' }).click()
        const alert = drawer.getByRole('alert')
        await alert.waitFor()
        if (!(await alert.innerText()).includes('That file is not there.')) errors.push('the error has no reason')
        if (!await alert.getByRole('button', { name: 'Try again' }).count()) errors.push('the error has no retry')
        // B1960: no white page behind the error, also in the dark theme.
        const colors = await alert.evaluate(node => [node, node.parentElement].map(item => getComputedStyle(item).backgroundColor))
        if (colors[0] !== colors[1]) errors.push(`the error sits on another color: ${colors.join(' on ')}`)
        await page.evaluate(() => { document.documentElement.dataset.theme = 'dark' })
        const dark = await alert.evaluate(node => getComputedStyle(node.parentElement).backgroundColor)
        if (dark === 'rgb(255, 255, 255)' || dark === colors[1]) errors.push(`the error screen ignores the dark theme: ${dark}`)
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-error-dark.png`) })
        const phoneWidth = drawer.getByRole('button', { name: 'Phone width' })
        if (await phoneWidth.isVisible()) {
          await phoneWidth.click()
          const narrow = await alert.evaluate(node => [node, node.parentElement].map(item => getComputedStyle(item).backgroundColor))
          if (narrow[0] !== narrow[1]) errors.push(`at phone width the error sits on another color: ${narrow.join(' on ')}`)
          await phoneWidth.click()
        }
        await page.evaluate(() => { delete document.documentElement.dataset.theme })
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-error.png`) })
        await closeDrawer()

        if (width === 320 || width === 1280) await checkGallery()

        // 6. A link to a dev server opens the forwarded origin in the drawer, by keyboard too. No port: a plain link.
        const plain = page.getByRole('link', { name: 'No port' })
        if (await plain.getAttribute('href') !== 'http://localhost/' || await plain.getAttribute('target') !== '_blank') errors.push('the link without a port changed')
        const local = page.getByRole('button', { name: 'Preview localhost:5173/app?tab=1#top' })
        await local.focus()
        await page.keyboard.press('Enter')
        await frameShows()
        const devPosts = () => posts.filter(post => post.endpoint === 'dev-preview')
        if (JSON.stringify(devPosts()[0]?.body) !== JSON.stringify({ port: 5173, path: '/app?tab=1#top' })) errors.push(`dev preview asked for ${JSON.stringify(devPosts()[0]?.body)}`)
        const host = new URL(origin).hostname
        const next = '&next=%2Fapp%3Ftab%3D1%23top'
        if (frames[0] !== `http://${host}:7700/__tether_preview__/open?token=frame0${next}`) errors.push(`the frame loads ${frames[0]}`)
        if (await drawer.locator('h2').innerText() !== 'localhost:5173') errors.push('the dev server title is wrong')
        if (!(await drawer.locator('.preview-sub').innerText()).includes('Dev server')) errors.push('no dev server subtitle')
        // The dev server needs its own origin (cookie, storage, hot reload); it is never Tether's origin.
        const sandbox = await drawer.locator('iframe').getAttribute('sandbox')
        if (!sandbox?.includes('allow-same-origin') || !sandbox.includes('allow-scripts') || sandbox.includes('allow-top-navigation')) errors.push(`dev sandbox is ${sandbox}`)
        if (await drawer.getByRole('link', { name: 'Open in browser' }).getAttribute('href') !== `http://${host}:7700/__tether_preview__/open?token=browser0${next}`) errors.push('Open in browser has the wrong dev link')
        if (await drawer.getByRole('button', { name: 'View source' }).count()) errors.push('a dev server offers View source')
        if (await drawer.locator('.preview-hint').count()) errors.push('a hint shows without a reason')
        await drawer.getByRole('button', { name: 'Reload' }).click()
        await page.waitForFunction(() => document.querySelector('dialog.preview-drawer iframe')?.src.includes('token=frame1'))
        await frameShows()
        if (devPosts().length !== 2) errors.push(`Reload made ${devPosts().length} dev preview requests`)
        for (const button of await drawer.locator('.preview-head :is(button, a)').all()) {
          if (await button.isVisible() && !await button.getAttribute('aria-label')) errors.push('a dev drawer control has no name')
        }
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-dev.png`) })
        await closeDrawer()
        if (!await local.evaluate(node => node === document.activeElement)) errors.push('focus does not return to the dev server link')

        // 7. A URL in code opens too. Next.js refused a request: the drawer shows the setting on one short note.
        await page.getByRole('button', { name: 'Preview localhost:3000' }).click()
        await frameShows()
        const hint = drawer.locator('.preview-hint').first()
        await hint.waitFor({ timeout: 6000 }).catch(() => errors.push('no Next.js hint'))
        const workerNote = drawer.locator('.preview-hint').nth(1)
        if (!(await workerNote.innerText().catch(() => '')).includes('Service workers are off in previews')) errors.push('no service worker note')
        const noteBox = await workerNote.boundingBox().catch(() => null)
        if (noteBox && Math.round(noteBox.width) > width) errors.push('the service worker note is wider than the view')
        if (!(await hint.innerText().catch(() => '')).includes(`allowedDevOrigins: ['${host}']`)) errors.push('the hint does not name the setting')
        const hintBox = await hint.boundingBox().catch(() => null)
        if (hintBox && Math.round(hintBox.width) > width) errors.push('the hint is wider than the view')
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-dev-hint.png`) })
        await closeDrawer()

        // 8. A port with no listener: the reason, a retry, and the dev servers that run now. One of them opens.
        await page.getByRole('button', { name: 'Preview localhost:5199' }).click()
        const down = drawer.getByRole('alert')
        await down.waitFor()
        if (!(await down.innerText()).includes('Nothing listens on port 5199')) errors.push('the dev error has no reason')
        if (!await down.getByRole('button', { name: 'Try again' }).count()) errors.push('the dev error has no retry')
        const rows = down.getByRole('list', { name: 'Dev servers that run now' }).getByRole('button', { name: /^localhost:/ })
        if (await rows.count() !== 2) errors.push(`${await rows.count()} dev servers listed, want 2 (not the dead port)`)
        for (const row of await rows.all()) {
          const size = await row.boundingBox()
          if (size.height < 44) errors.push(`a dev server row is ${Math.round(size.height)} px high`)
          if (size.x < 0 || size.x + size.width > width) errors.push('a dev server row leaves the view')
        }
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-dev-down.png`) })
        await rows.first().focus()
        await page.keyboard.press('Enter')
        await frameShows()
        if (devPosts().at(-1)?.body.port !== 5174 || devPosts().at(-1)?.body.path !== '/') errors.push(`the picked server asked for ${JSON.stringify(devPosts().at(-1)?.body)}`)
        if (await drawer.locator('h2').innerText() !== 'localhost:5174') errors.push('the picked server title is wrong')
        await closeDrawer()

        // 9. The preview port says the link ended: soon after a fresh link the cookie is missing; later the lease ended.
        await page.getByRole('button', { name: 'Preview localhost:5180' }).click()
        const ended = drawer.getByRole('alert')
        await ended.waitFor({ timeout: 12000 })
        const endedText = await ended.innerText()
        if (endedAfter > 8000 ? !endedText.includes('This preview has ended. Open it again.') : !endedText.includes('did not keep the preview’s cookie')) errors.push(`ended state says: ${endedText.split('\n')[0]}`)
        if (!await ended.getByRole('button', { name: 'Open again' }).count()) errors.push('the ended state has no retry')
        if (!(await ended.getByRole('link', { name: 'Open in browser' }).getAttribute('href').catch(() => '') || '').includes(':7700/__tether_preview__/open?token=browser')) errors.push('the ended state has no browser link')
        if (await drawer.locator('iframe').count()) errors.push('the ended frame is still there')
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-dev-ended.png`) })
        const before = devPosts().length
        await ended.getByRole('button', { name: 'Open again' }).click()
        await drawer.locator('iframe').waitFor()
        if (devPosts().length !== before + 1) errors.push('Open again did not ask for a new link')
        await closeDrawer()

        // 10. Every preview port is in use: Tether takes none back by itself. The person releases one, with a warning.
        await page.getByRole('button', { name: 'Preview localhost:5200' }).click()
        const fullAlert = drawer.getByRole('alert')
        await fullAlert.waitFor()
        if (!(await fullAlert.innerText()).includes('All 2 preview ports are in use')) errors.push('the full pool has no reason')
        if (!(await fullAlert.innerText()).includes('First close every tab and preview of that dev server')) errors.push('the release list has no warning')
        if (await fullAlert.getByRole('list', { name: 'Dev servers that run now' }).count()) errors.push('a full pool offers other servers')
        const releases = fullAlert.getByRole('list', { name: 'Preview ports in use' }).getByRole('button')
        if (await releases.count() !== 2) errors.push(`${await releases.count()} ports to release, want 2`)
        if (!(await releases.nth(0).innerText()).includes('running') || !(await releases.nth(1).innerText()).includes('not running')) errors.push('the release rows do not say what runs')
        for (const row of await releases.all()) {
          const size = await row.boundingBox()
          if (size.height < 44 || size.x < 0 || size.x + size.width > width) errors.push(`a release row is ${Math.round(size.width)}x${Math.round(size.height)} px or leaves the view`)
        }
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-dev-full.png`) })
        if (posts.some(post => post.endpoint === 'dev-preview/release')) errors.push('a port was released without the person')
        await releases.nth(1).focus()
        await page.keyboard.press('Enter')
        await frameShows()
        const releasePost = posts.find(post => post.endpoint === 'dev-preview/release')
        if (releasePost?.body.port !== 3000) errors.push(`release asked for ${JSON.stringify(releasePost?.body)}`)
        if (await drawer.locator('h2').innerText() !== 'localhost:5200') errors.push('the new app did not open after the release')
        await closeDrawer()

        // 11. The ... menu opens "Dev servers": what runs now, each row with Stop, and Select / Stop all.
        devList = MANAGED
        const more = page.getByRole('button', { name: /and keys$/ })
        await more.click()
        await page.locator('.keys-menu').getByRole('button', { name: 'Dev servers' }).click()
        await drawer.locator('h2', { hasText: 'Dev servers' }).waitFor()
        const list = drawer.getByRole('list', { name: /^Running now/ })
        await list.waitFor()
        const devRows = list.locator('> li')
        if (await devRows.count() !== 5) errors.push(`${await devRows.count()} rows in the manager, want 5`)
        if (await drawer.locator('iframe').count()) errors.push('the manager loads a frame')
        if (!await drawer.getByRole('list', { name: 'Preview ports in use' }).count()) errors.push('the manager does not show the preview ports in use')
        if (!await drawer.getByRole('button', { name: 'Refresh the list' }).count()) errors.push('the manager has no Refresh')
        for (const row of await devRows.all()) {
          const rowBox = await row.boundingBox(), stopBox = await row.getByRole('button', { name: /^Stop localhost:/ }).boundingBox()
          if (rowBox.x < 0 || rowBox.x + rowBox.width > width) errors.push('a manager row leaves the view')
          if (stopBox.width < 44 || stopBox.height < 44) errors.push(`a Stop button is ${Math.round(stopBox.width)}x${Math.round(stopBox.height)} px`)
        }
        if (await drawer.locator('.preview-body').evaluate(node => node.scrollWidth - node.clientWidth) > 0) errors.push('the manager scrolls sideways')
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-manager.png`) })
        const stopPosts = () => posts.filter(post => post.endpoint === 'dev-preview/stop')
        const confirm = page.getByRole('alertdialog')
        // One: Stop asks first. Escape closes only the box and gives focus back; nothing stops.
        const stop5174 = drawer.getByRole('button', { name: 'Stop localhost:5174' })
        await stop5174.click()
        await confirm.waitFor()
        if (await confirm.getByRole('heading').innerText() !== 'Stop localhost:5174?') errors.push('the confirm box has the wrong title')
        if (!(await confirm.innerText()).includes('Unsaved work in it is lost')) errors.push('the confirm box has no warning')
        if (!await confirm.getByRole('button', { name: 'Cancel' }).evaluate(node => node === document.activeElement)) errors.push('Cancel does not have focus')
        if (!(await confirm.getByRole('button', { name: 'Stop', exact: true }).getAttribute('class')).includes('danger')) errors.push('Stop is not a danger button')
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-manager-confirm.png`) })
        await page.keyboard.press('Escape')
        await confirm.waitFor({ state: 'detached' })
        if (!await drawer.evaluate(node => node.open)) errors.push('Escape in the confirm box closed the drawer')
        await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'Stop localhost:5174').catch(() => errors.push('focus does not return to Stop'))
        if (stopPosts().length) errors.push('Escape stopped a server')
        await page.keyboard.press('Enter')
        await confirm.waitFor()
        let finishStop
        if (width === 320 || width === 1280) stopGate = new Promise(resolve => { finishStop = resolve })
        const nextStop = drawer.getByRole('button', { name: 'Stop localhost:8000' })
        try {
          await confirm.getByRole('button', { name: 'Stop', exact: true }).click()
          await list.getByText('Stopping…').waitFor().catch(() => errors.push('the row does not say Stopping…'))
          if (width === 320) {
            await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'Stop localhost:5174')
            // Let the browser paint before React commits the stop result. The active button still exists in that frame.
            await page.evaluate(() => {
              const json = Response.prototype.json
              Response.prototype.json = async function () {
                const data = await json.call(this)
                if (!this.url.endsWith('/mobile/api/dev-preview/stop')) return data
                Response.prototype.json = json
                window.__holdStopCommit = true
                return data
              }
            })
          }
          if (width === 1280) await nextStop.focus()
        } finally {
          finishStop?.()
          stopGate = null
        }
        await stop5174.waitFor({ state: 'detached' })
        if (JSON.stringify(stopPosts()[0]?.body) !== JSON.stringify({ ports: [5174], force: false, expect: { 5174: `ino-5174-node-${MANAGED[0].folder}` } })) errors.push(`stop asked for ${JSON.stringify(stopPosts()[0]?.body)}`)
        if (width === 320 && await page.locator('html').getAttribute('data-stop-focus-before-commit') !== 'Stop localhost:5174') errors.push('stop focus probe did not paint before the row left')
        if (width === 1280) {
          if (!await nextStop.evaluate(node => node === document.activeElement)) errors.push('the stop took focus from another row')
        } else {
          await page.waitForFunction(() => document.activeElement?.id === 'dev-manager-title').catch(() => errors.push('focus is lost after the row went away'))
        }
        if (!(await drawer.getByRole('status').filter({ hasText: 'Stopped localhost:5174.' }).count())) errors.push('the stop is not announced')
        // Still running: the row offers Force stop, which asks again.
        await drawer.getByRole('button', { name: 'Stop localhost:8000' }).click()
        await confirm.getByRole('button', { name: 'Stop', exact: true }).click()
        const force = list.getByRole('button', { name: 'Force stop' })
        await force.waitFor()
        if (!(await list.locator('li', { hasText: 'localhost:8000' }).innerText()).includes('Still running')) errors.push('the row does not say Still running')
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-manager-still.png`) })
        await force.click()
        if (await confirm.getByRole('heading').innerText() !== 'Force stop localhost:8000?') errors.push('the force box has the wrong title')
        await confirm.getByRole('button', { name: 'Force stop' }).click()
        await list.locator('li', { hasText: 'localhost:8000' }).waitFor({ state: 'detached' })
        if (JSON.stringify(stopPosts().at(-1)?.body) !== JSON.stringify({ ports: [8000], force: true, expect: { 8000: 'ino-8000-python3-site' } })) errors.push(`force asked for ${JSON.stringify(stopPosts().at(-1)?.body)}`)
        // Several: Select gives checkboxes and a bar; Select all / Clear; Stop N asks with the list.
        await drawer.getByRole('button', { name: 'Select', exact: true }).click()
        const boxes = list.getByRole('checkbox')
        if (await boxes.count() !== 3) errors.push(`${await boxes.count()} checkboxes, want 3`)
        if (await list.getByRole('button', { name: /^Stop localhost/ }).count()) errors.push('Select mode still shows Stop per row')
        const bar = drawer.getByRole('group', { name: 'Selected dev servers' })
        await bar.getByRole('button', { name: 'Select all' }).click()
        if (!(await bar.innerText()).includes('3 selected')) errors.push('Select all did not select 3')
        await bar.getByRole('button', { name: 'Clear' }).click()
        if (!(await bar.innerText()).includes('0 selected')) errors.push('Clear did not clear')
        if (!await bar.getByRole('button', { name: /^Stop/ }).isDisabled()) errors.push('Stop is on with nothing selected')
        await list.getByRole('checkbox', { name: /localhost:5300/ }).check()
        await list.getByRole('checkbox', { name: /localhost:5301/ }).check()
        const barBox = await bar.boundingBox()
        if (barBox.x < 0 || barBox.x + barBox.width > width + 1) errors.push('the select bar leaves the view')
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-manager-select.png`) })
        await bar.getByRole('button', { name: 'Stop 2' }).click()
        if (await confirm.getByRole('heading').innerText() !== 'Stop 2 dev servers?') errors.push('the select box has the wrong title')
        if (await confirm.getByRole('listitem').count() !== 2) errors.push('the select box does not list the servers')
        await confirm.getByRole('button', { name: 'Stop 2' }).click()
        // While a stop runs the selection cannot change: the answer ends the selection it stopped.
        if (!await list.getByRole('checkbox', { name: /localhost:9000/ }).isDisabled()) errors.push('the selection can change while a stop runs')
        await list.locator('li', { hasText: 'localhost:5301' }).waitFor({ state: 'detached' })
        const asked = stopPosts().at(-1)?.body
        if (JSON.stringify(asked) !== JSON.stringify({ ports: [5300, 5301], force: false, expect: { 5300: 'ino-5300-vite-docs', 5301: 'ino-5301-vite-blog' } })) errors.push(`select stop asked for ${JSON.stringify(stopPosts().at(-1)?.body)}`)
        // All: after a refresh every server runs again. One is refused and says why; it stays.
        killed.clear()
        await drawer.getByRole('button', { name: 'Refresh the list' }).click()
        await list.locator('li', { hasText: 'localhost:5174' }).waitFor()
        await drawer.getByRole('button', { name: 'Stop all' }).click()
        if (await confirm.getByRole('heading').innerText() !== 'Stop 5 dev servers?') errors.push('the Stop all box has the wrong title')
        await confirm.getByRole('button', { name: 'Stop 5' }).click()
        await list.locator('li', { hasText: 'localhost:5174' }).waitFor({ state: 'detached' })
        if (JSON.stringify(stopPosts().at(-1)?.body.ports) !== JSON.stringify([5174, 8000, 5300, 5301, 9000])) errors.push(`Stop all asked for ${JSON.stringify(stopPosts().at(-1)?.body)}`)
        const refused = list.locator('li', { hasText: 'localhost:9000' })
        if (!(await refused.innerText().catch(() => '')).includes('Not stopped: localhost:9000 is not a dev server now.')) errors.push('the refused row does not say why')
        if (!(await list.locator('li', { hasText: 'localhost:8000' }).innerText().catch(() => '')).includes('Still running')) errors.push('Stop all lost the still-running row')
        // A refresh is the new truth: Still running and Not stopped describe the old program, so they go.
        await drawer.getByRole('button', { name: 'Refresh the list' }).click()
        await list.getByRole('button', { name: 'Stop localhost:8000' }).waitFor().catch(() => errors.push('a refresh kept Force stop'))
        if ((await list.innerText()).includes('Still running') || (await list.innerText()).includes('Not stopped')) errors.push('a refresh kept old row states')
        // An answer to a stop sent before a Refresh describes the old program: the new one on that port gets no state.
        let openGate
        stopGate = new Promise(resolve => { openGate = resolve })
        await list.getByRole('button', { name: 'Stop localhost:8000' }).click()
        await confirm.getByRole('button', { name: 'Stop', exact: true }).click()
        await list.locator('li[aria-busy="true"]', { hasText: 'localhost:8000' }).waitFor()
        if (await list.getByRole('button', { name: 'Stop localhost:9000' }).getAttribute('aria-disabled') !== 'true') errors.push('another Stop is on while a stop runs')
        devList = MANAGED.map(row => row.port === 8000 ? { ...row, name: 'replacement', folder: 'new-instance' } : row)
        await drawer.getByRole('button', { name: 'Refresh the list' }).click()
        await list.locator('li', { hasText: 'new-instance' }).waitFor()
        openGate(); stopGate = null
        await list.locator('li[aria-busy="true"]').waitFor({ state: 'detached' })
        const renewed = list.locator('li', { hasText: 'localhost:8000' })
        if ((await renewed.innerText()).includes('Still running') || await renewed.getByRole('button', { name: 'Force stop' }).count()) errors.push('an old stop answer marked the new program')
        if (await renewed.getByRole('button', { name: 'Stop localhost:8000' }).getAttribute('aria-disabled') === 'true') errors.push('Stop stays off after the old answer')
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-manager-renewed.png`) })
        // The list read again after a stop is new truth too: Still running goes when another program has the port.
        killed.delete(5174)
        await drawer.getByRole('button', { name: 'Refresh the list' }).click()
        await list.locator('li', { hasText: 'localhost:5174' }).waitFor()
        await list.getByRole('button', { name: 'Stop localhost:8000' }).click()
        await confirm.getByRole('button', { name: 'Stop', exact: true }).click()
        await renewed.getByRole('button', { name: 'Force stop' }).waitFor()
        devList = devList.map(row => row.port === 8000 ? { ...row, folder: 'third-program' } : row)
        await list.getByRole('button', { name: 'Stop localhost:5174' }).click()
        await confirm.getByRole('button', { name: 'Stop', exact: true }).click()
        await list.locator('li', { hasText: 'third-program' }).waitFor()
        if ((await renewed.innerText()).includes('Still running') || await renewed.getByRole('button', { name: 'Force stop' }).count()) errors.push('a reload after a stop kept Force stop on a new program')
        // A stop names the program the person saw: when another one took the port, nothing stops and the row says so.
        devList = devList.map(row => row.port === 8000 ? { ...row, folder: 'fourth-program' } : row)
        await list.getByRole('button', { name: 'Stop localhost:8000' }).click()
        await confirm.getByRole('button', { name: 'Stop', exact: true }).click()
        await list.locator('li', { hasText: 'fourth-program' }).waitFor()
        if (JSON.stringify(stopPosts().at(-1)?.body.expect) !== JSON.stringify({ 8000: 'ino-8000-replacement-third-program' })) errors.push(`Stop sent expect ${JSON.stringify(stopPosts().at(-1)?.body.expect)}`)
        if (!(await renewed.innerText()).includes('A new program uses this port now. Nothing was stopped.')) errors.push('a changed port does not say so')
        if (await renewed.getByRole('button', { name: 'Stop localhost:8000' }).count() !== 1) errors.push('a changed port has no Stop')
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-manager-changed.png`) })
        // An open box names the program it showed: when the list brings another program on that port (same name and
        // folder, new id), the box says so and its Yes is off.
        await list.getByRole('button', { name: 'Stop localhost:8000' }).click()
        await confirm.getByRole('button', { name: 'Stop', exact: true }).click()
        await renewed.getByRole('button', { name: 'Force stop' }).waitFor()
        let openList
        listGate = new Promise(resolve => { openList = resolve })
        await drawer.getByRole('button', { name: 'Release localhost:3000' }).click()  // reads the list again when done
        await renewed.getByRole('button', { name: 'Force stop' }).click()
        await confirm.waitFor()
        devList = devList.map(row => row.port === 8000 ? { ...row, id: 'ino-8000-B' } : row)
        const listsBefore = lists
        openList(); listGate = null
        await page.locator('.dev-stop-moved').waitFor({ timeout: 5000 }).catch(() => {})
        if (lists === listsBefore) errors.push('the list was not read again while the box was open')
        if (!(await confirm.innerText()).includes('localhost:8000 has changed')) errors.push('the box does not say the program changed')
        if (!await confirm.getByRole('button', { name: 'Force stop' }).isDisabled()) errors.push('the box can still force stop the new program')
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-manager-moved.png`) })
        const forcedBefore = stopPosts().length
        await confirm.getByRole('button', { name: 'Force stop' }).click({ timeout: 1000 }).catch(() => {})
        await page.waitForTimeout(600)
        if (stopPosts().length !== forcedBefore) errors.push(`the box sent ${JSON.stringify(stopPosts().at(-1)?.body)}`)
        if (await confirm.count()) await confirm.getByRole('button', { name: /^(Close|Cancel)$/ }).click()
        await confirm.waitFor({ state: 'detached' })
        await list.locator('li[aria-busy="true"]').waitFor({ state: 'detached' })
        // An answer that comes after the list showed another program does not mark the new one.
        devList = devList.map(row => row.port === 8000 ? { ...row, id: 'ino-8000-B2' } : row)
        await drawer.getByRole('button', { name: 'Refresh the list' }).click()
        await renewed.getByRole('button', { name: 'Stop localhost:8000' }).waitFor()
        stopGate = new Promise(resolve => { openGate = resolve })
        await list.getByRole('button', { name: 'Stop localhost:8000' }).click()
        await confirm.getByRole('button', { name: 'Stop', exact: true }).click()
        await list.locator('li[aria-busy="true"]', { hasText: 'localhost:8000' }).waitFor()
        devList = devList.map(row => row.port === 8000 ? { ...row, id: 'ino-8000-C' } : row)
        const listsC = lists
        await drawer.getByRole('button', { name: 'Release localhost:3000' }).click()
        for (let wait = 0; wait < 50 && lists === listsC; wait++) await page.waitForTimeout(100)
        if (lists === listsC) errors.push('Release did not read the list again')
        openGate(); stopGate = null
        await list.locator('li[aria-busy="true"]').waitFor({ state: 'detached' })
        await page.waitForTimeout(300)
        if ((await renewed.innerText()).includes('Still running') || await renewed.getByRole('button', { name: 'Force stop' }).count()) errors.push('a late answer marked the new program Still running')
        if (await renewed.getByRole('button', { name: 'Stop localhost:8000' }).count() !== 1) errors.push('the new program has no Stop after a late answer')
        // A row opens its preview, with a way back to the list.
        await refused.getByRole('button', { name: /^localhost:9000/ }).click()
        await frameShows()
        if (await drawer.locator('h2').innerText() !== 'localhost:9000') errors.push('the picked row did not open')
        await drawer.getByRole('button', { name: 'Back to dev servers' }).click()
        await list.waitFor()
        if (await drawer.locator('iframe').count()) errors.push('Back left the frame')
        // More servers than one request may name (64): Stop all sends them in parts, one after another. A Refresh
        // while a part runs drops the parts not sent yet: a new program on 6069 is not stopped.
        devList = Array.from({ length: 70 }, (_, index) => ({ port: 6000 + index, name: 'vite', folder: `app${index}` }))
        await drawer.getByRole('button', { name: 'Refresh the list' }).click()
        await list.locator('li', { hasText: 'localhost:6069' }).waitFor()
        const beforeHeld = stopPosts().length
        stopGate = new Promise(resolve => { openGate = resolve })
        await drawer.getByRole('button', { name: 'Stop all' }).click()
        await confirm.getByRole('button', { name: 'Stop 70' }).click()
        await list.locator('li[aria-busy="true"]').first().waitFor()
        devList = devList.map(row => row.port === 6069 ? { ...row, folder: 'new69' } : row)
        await drawer.getByRole('button', { name: 'Refresh the list' }).click()
        await list.locator('li', { hasText: 'new69' }).waitFor()
        openGate(); stopGate = null
        await list.locator('li', { hasText: 'localhost:6000' }).waitFor({ state: 'detached' })
        await page.waitForTimeout(1000)  // a second part would be sent now
        if (stopPosts().length - beforeHeld !== 1) errors.push(`a Refresh did not drop the unsent part: ${stopPosts().length - beforeHeld} requests`)
        if (killed.has(6069) || !await list.locator('li', { hasText: 'new69' }).count()) errors.push('Stop all reached the new program on 6069')
        if (await list.locator('li[aria-busy="true"], li.dev-row.failed, li.dev-row.changed').count()) errors.push('rows of a dropped part kept a state')
        killed.clear()
        devList = Array.from({ length: 70 }, (_, index) => ({ port: 6000 + index, name: 'vite', folder: `app${index}` }))
        await drawer.getByRole('button', { name: 'Refresh the list' }).click()
        await list.locator('li', { hasText: 'localhost:6000' }).waitFor()
        const before70 = stopPosts().length
        await drawer.getByRole('button', { name: 'Stop all' }).click()
        await confirm.getByRole('button', { name: 'Stop 70' }).click()
        await list.locator('li[aria-busy="true"]').first().waitFor()
        await list.locator('li[aria-busy="true"]').first().waitFor({ state: 'detached', timeout: 20000 })
        const parts = stopPosts().slice(before70).map(post => post.body.ports.length)
        if (JSON.stringify(parts) !== '[64,6]') errors.push(`Stop all of 70 sent parts of ${JSON.stringify(parts)}`)
        const left70 = await list.locator('li').count()
        if (left70) errors.push(`${left70} of 70 servers still listed: ${(await list.locator('li').first().innerText()).replace(/\s+/g, ' ')}`)
        if (left70) await drawer.getByRole('button', { name: 'Stop all' }).click().then(() => confirm.getByRole('button', { name: `Stop ${left70}` }).click()).then(() => list.waitFor({ state: 'detached' }))
        // Empty.
        devList = []
        await drawer.getByRole('button', { name: 'Refresh the list' }).click()
        const empty = drawer.getByRole('heading', { name: 'No dev servers run now' })
        await empty.waitFor().catch(() => errors.push('no empty state'))
        if (!(await drawer.locator('.dev-manager-empty').innerText().catch(() => '')).includes('run npm run dev in a tab')) errors.push('the empty state does not say what to do')
        if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}-manager-empty.png`) })
        await closeDrawer()
        if (!await more.evaluate(node => node === document.activeElement)) errors.push('focus does not return to the ... button')
        devList = SERVERS

        // 12. The error state's list stops a server too.
        killed.clear()
        await page.getByRole('button', { name: 'Preview localhost:5199' }).click()
        const downList = drawer.getByRole('list', { name: 'Dev servers that run now' })
        await downList.waitFor()
        await downList.getByRole('button', { name: 'Stop localhost:8000' }).click()
        await confirm.getByRole('button', { name: 'Stop', exact: true }).click()
        await downList.getByRole('button', { name: 'Force stop' }).click()
        await confirm.getByRole('button', { name: 'Force stop' }).click()
        await downList.locator('li', { hasText: 'localhost:8000' }).waitFor({ state: 'detached' })
        if (!await drawer.evaluate(node => node.open)) errors.push('a stop in the error state closed the drawer')
        await closeDrawer()

        const overflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)
        if (overflow > 0) errors.push(`the page scrolls sideways by ${overflow} px`)
      } catch (error) { errors.push(galleryOnly ? error.message : error.message.split('\n')[0]) }
      check(name, [...errors, ...pageErrors.map(text => `page error: ${text}`)])
    }
  } catch (error) { failed++; console.log(`FAIL setup: ${error.message}`) } finally {
    if (page) await page.close().catch(() => {})
    if (browser) await browser.close().catch(() => {})
    if (server) await new Promise(resolve => server.close(resolve))
  }
  console.log(`${passed} passed, ${failed} failed`)
  process.exit(failed ? 1 : 0)
}

main()
