// Run from ui/ with --mutation to prove both pages need their attach calls.
// Use --shots DIR [--server-dir PATH] to capture the current or baseline pages.
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const { parseArgs } = require('node:util')
const { devices } = require('playwright-core')
const { getBrowser } = require('./browser_test_helper.cjs')
const { origin, livePath, textarea, stubTtyd, waitForTerminal, androidIme, replayGboard } = require('./terminal_ime_test_helper.cjs')

const { values: options } = parseArgs({ options: {
  mutation: { type: 'boolean' }, shots: { type: 'string' }, 'server-dir': { type: 'string' },
} })
const baseline = options['server-dir'] !== undefined
const server = path.resolve(options['server-dir'] ?? path.join(__dirname, '../server'))
assert.ok(!baseline || (options.shots && !options.mutation), '--server-dir requires --shots and cannot be used with --mutation')

const pane = { id: '%21', tmux_session: '$1', label: 'Legacy', dir: '/fixture', agent: 'claude', state: 'Idle',
  writable: true, thread: 'legacy-thread', approval: null }
const sessions = [{ id: '$1', name: 'First', windows: 1 }, { id: '$2', name: 'Second', windows: 1 }]
const api = {
  sessions: { sessions: [pane], default_thread: pane.thread },
  chat: { ...pane, session: pane.id, messages: [], busy: false, earlier: 0 },
  prefs: { zone: 'UTC' },
  screen: { text: 'Fixture terminal screen' },
  shortcuts: { shortcuts: [] },
  'tmux-sessions': { sessions },
}
const assets = {
  '/mobile/chat/': ['index.html', 'text/html'],
  '/mobile/terminal/': ['termius.html', 'text/html'],
  '/mobile/app.js': ['app.js', 'text/javascript'],
  '/mobile/termius.js': ['termius.js', 'text/javascript'],
  '/mobile/terminal-ime.js': ['terminal_ime.js', 'text/javascript'],
  '/mobile/manifest.webmanifest': ['manifest.webmanifest', 'application/manifest+json'],
  '/mobile/icon-192.png': ['icon-192.png', 'image/png'],
  '/mobile/apple-touch-icon.png': ['apple-touch-icon.png', 'image/png'],
}

async function servePages(page, mutation) {
  let mutatedBody
  if (mutation) {
    const source = await fs.readFile(path.join(server, assets[mutation.script][0]), 'utf8')
    const attach = `window.TetherTerminalIme?.attachTerminalIme(${mutation.frame});`
    assert.equal(source.split(attach).length, 2, `expected one attach call in ${mutation.script}`)
    mutatedBody = source.replace(attach, '')
  }
  await stubTtyd(page)
  await page.route(url => url.origin === origin && url.pathname.startsWith('/mobile/'), route => {
    const request = route.request()
    const { pathname } = new URL(request.url())
    if (request.method() !== 'GET') return route.fulfill({ status: 405, json: { error: 'Fixture is read-only' } })
    if (pathname === '/mobile/api/stream') return route.fulfill({ status: 204 })
    if (pathname.startsWith('/mobile/api/')) {
      const endpoint = pathname.slice('/mobile/api/'.length)
      return route.fulfill({ json: api[endpoint] ?? {} })
    }
    if (pathname === mutation?.script) return route.fulfill({ contentType: 'text/javascript', body: mutatedBody })
    if (/^\/mobile\/vendor\/[\w.-]+\.js$/.test(pathname)) {
      return route.fulfill({ contentType: 'text/javascript', path: path.join(server, 'vendor', path.basename(pathname)) })
    }
    const asset = assets[pathname]
    if (!asset) return route.abort()
    const [file, contentType] = asset
    return route.fulfill({ contentType, path: path.join(server, file) })
  })
}

async function liveFrame(page, selector, arg) {
  const frame = await (await page.locator(selector).elementHandle()).contentFrame()
  assert.ok(frame)
  await frame.waitForURL(`${origin}${livePath}?arg=${encodeURIComponent(arg)}`)
  await frame.locator(textarea).focus()
  await waitForTerminal(frame)
  if (!baseline && !options.mutation) await frame.waitForFunction(() => window.__tetherIme === true)
  return frame
}

async function checkReplay(frame, ime, step) {
  if (options.mutation) {
    assert.equal(await frame.evaluate(() => window.__tetherIme), undefined, `${step}: attach call removed`)
    await assert.rejects(() => replayGboard(frame, ime, true), error => {
      assert.equal(error.code, 'ERR_ASSERTION', step)
      assert.deepEqual(error.expected, { line: 'what m', submitted: [] }, step)
      assert.match(error.actual?.line ?? '', /what.*what/, `${step}: stock xterm repeats the draft`)
      return true
    })
  } else {
    await replayGboard(frame, ime, false)
  }
  console.log(`ok ${step}: ${options.mutation ? 'removed attach call reproduces the repeat' : 'pane receives what m'}`)
}

async function openChatTerminal(page) {
  await page.locator('#tabs [aria-selected="true"]').waitFor({ state: 'attached' })
  await page.locator('#tools').click()
  await page.locator('#open-screen').click()
  await page.locator('#screen-interact').click()
  return liveFrame(page, '#model-frame', `z${pane.id}`)
}

const surfaces = [
  {
    name: 'chat', script: '/mobile/app.js', frame: 'modelFrame',
    open: openChatTerminal,
    async next(page, first) {
      await page.locator('#close-model').click()
      await first.waitForURL('about:blank')
      assert.equal(await first.evaluate(() => window.__tetherIme), undefined)
      const reopened = await openChatTerminal(page)
      assert.equal(reopened, first, 'chat reuses the iframe across documents')
      return reopened
    },
    nextStep: 'chat reopened',
  },
  {
    name: 'terminal', script: '/mobile/termius.js', frame: 'frame',
    open: page => liveFrame(page, '#screen iframe', sessions[0].id),
    async next(page, first) {
      await page.getByRole('tab', { name: sessions[1].name, exact: true }).click()
      const second = await liveFrame(page, '#screen iframe', sessions[1].id)
      assert.notEqual(second, first, 'terminal selects a new iframe')
      assert.equal(first.isDetached(), true)
      return second
    },
    nextStep: 'terminal second session',
  },
]

async function exercise(browser, surface, viewport) {
  const context = await browser.newContext({ ...devices['Pixel 7'], viewport, serviceWorkers: 'block' })
  try {
    const page = await context.newPage()
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await servePages(page, options.mutation ? surface : undefined)
    await page.goto(`${origin}/mobile/${surface.name}/`)
    const first = await surface.open(page)
    if (options.shots) {
      const screenshot = path.join(options.shots, `${surface.name}-${viewport.width}.png`)
      await page.screenshot({ path: screenshot, scale: 'css' })
      console.log(`Saved ${screenshot}`)
    }
    if (!baseline) {
      const ime = await androidIme(page)
      await checkReplay(first, ime, `${surface.name} first open at ${viewport.width} px`)
      await page.clock.resume()
      const next = await surface.next(page, first)
      await ime.pause()
      await checkReplay(next, ime, `${surface.nextStep} at ${viewport.width} px`)
    }
    assert.deepEqual(errors, [])
  } finally {
    await context.close()
  }
}

async function main() {
  const browser = await getBrowser({ local: true })
  try {
    const viewports = [{ width: 320, height: 700 }]
    if (options.shots) {
      await fs.mkdir(options.shots, { recursive: true })
      viewports.push({ width: 1280, height: 800 })
    }
    for (const viewport of viewports) {
      for (const surface of surfaces) await exercise(browser, surface, viewport)
    }
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
