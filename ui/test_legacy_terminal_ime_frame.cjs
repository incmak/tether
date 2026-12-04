const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const { devices } = require('playwright-core')
const { getBrowser } = require('./browser_test_helper.cjs')
const { tabletDesktopSite, assertBrowserIdentity } = require('./android_browser_test_helper.cjs')
const { origin, livePath, textarea, stubTtyd, waitForTerminal, androidIme, assertPane, replayGboard } = require('./terminal_ime_test_helper.cjs')

const stock = process.argv.includes('--stock')
// This mutation must fail the before-load assertion, with one early install.
const withoutDocumentGuard = process.argv.includes('--without-document-guard')
assert.ok(!(stock && withoutDocumentGuard), 'Choose one mutation at a time')
const bundle = readFileSync(path.join(__dirname, '../server/terminal_ime.js'), 'utf8')
const documentGuard = ' || win.document !== frameDocument'
if (withoutDocumentGuard) assert.equal(bundle.split(documentGuard).length, 2, 'expected one document guard')
const firstUrl = origin + livePath + '?arg=z%251'
const secondUrl = origin + livePath + '?arg=%242'

async function withPage(browser, device, run, initialUrl = firstUrl, identity) {
  const context = await browser.newContext({ ...device, serviceWorkers: 'block' })
  try {
    const page = await context.newPage()
    if (identity) {
      const cdp = await context.newCDPSession(page)
      await cdp.send('Emulation.setUserAgentOverride', identity)
    }
    await stubTtyd(page)
    await page.route(origin + '/mobile/terminal-ime.js', route => route.fulfill({
      contentType: 'text/javascript', body: withoutDocumentGuard ? bundle.replace(documentGuard, '') : bundle,
    }))
    await page.route(origin + '/', route => route.fulfill({
      contentType: 'text/html',
      body: `<!doctype html><iframe id="terminal"></iframe>
        <script src="/mobile/terminal-ime.js"></script>
        <script>
          const frame = document.querySelector('#terminal')
          ${stock ? '' : 'TetherTerminalIme.attachTerminalIme(frame)'}
          frame.src = ${JSON.stringify(initialUrl)}
        </script>`,
    }))
    await page.goto(origin + '/')
    await run(page)
  } finally {
    await context.close()
  }
}

async function terminalFrame(page, url, patched) {
  const frame = await (await page.locator('#terminal').elementHandle()).contentFrame()
  assert.ok(frame)
  await frame.waitForURL(url)
  await frame.locator(textarea).focus()
  await waitForTerminal(frame)
  if (patched) await frame.waitForFunction(() => window.__tetherIme === true)
  return frame
}

async function androidFrames(page) {
  const first = await terminalFrame(page, firstUrl, !stock)
  const ime = await androidIme(page)
  await replayGboard(first, ime, stock)
  console.log('ok Android recomposition in a legacy iframe')
  if (stock) return

  await page.clock.resume()
  await page.locator('#terminal').evaluate(frame => { frame.src = 'about:blank' })
  await first.waitForURL('about:blank')
  assert.equal(await first.evaluate(() => window.__tetherIme), undefined)
  await page.locator('#terminal').evaluate((frame, url) => { frame.src = url }, firstUrl)
  const reused = await terminalFrame(page, firstUrl, true)
  assert.equal(reused, first)
  await ime.pause()
  await replayGboard(reused, ime, false)
  console.log('ok Android recomposition after the same iframe reloads')

  await page.clock.resume()
  await page.locator('#terminal').evaluate((oldFrame, url) => {
    const frame = document.createElement('iframe')
    frame.id = oldFrame.id
    window.TetherTerminalIme.attachTerminalIme(frame)
    frame.src = url
    oldFrame.replaceWith(frame)
  }, secondUrl)
  const second = await terminalFrame(page, secondUrl, true)
  assert.notEqual(second, first)
  console.log('ok a newly selected session frame installs the IME fix')
}

async function supersededDocument(page) {
  const waitingUrl = origin + '/ime-waiting'
  const replacementUrl = origin + '/ime-replacement'
  const { promise: holdLoad, resolve: releaseLoad } = Promise.withResolvers()
  await page.route(waitingUrl, route => route.fulfill({
    contentType: 'text/html',
    body: `<!doctype html><script>
      window.termReads = 0
      Object.defineProperty(window, 'term', { get() { window.termReads++ } })
    </script>`,
  }))
  await page.route(replacementUrl, route => route.fulfill({
    contentType: 'text/html',
    body: `<!doctype html><textarea class="xterm-helper-textarea"></textarea>
      <script>
        window.installs = 0
        window.term = { element: document.body, input() {}, onKey() { window.installs++ } }
      </script>
      <img src="/ime-hold-load">`,
  }))
  await page.route(origin + '/ime-hold-load', async route => {
    await holdLoad
    await route.fulfill({ status: 204 })
  })

  const iframe = page.locator('#terminal')
  const frame = await (await iframe.elementHandle()).contentFrame()
  assert.ok(frame)
  await page.clock.install()
  await page.clock.pauseAt(await page.evaluate(() => Date.now() + 1000))
  await iframe.evaluate((el, url) => {
    el.addEventListener('load', () => { el.dataset.loaded = el.contentDocument.URL })
    el.src = url
  }, waitingUrl)
  const loaded = url => page.locator(`#terminal[data-loaded="${url}"]`).waitFor({ state: 'attached' })
  await loaded(waitingUrl)
  assert.equal(await frame.evaluate(() => window.termReads), 1)
  await page.clock.runFor(250)
  assert.equal(await frame.evaluate(() => window.termReads), 2, 'the first document still waits for term')

  let beforeLoad
  try {
    await iframe.evaluate((el, url) => {
      el.previousWindow = el.contentWindow
      el.previousDocument = el.contentDocument
      el.src = url
    }, replacementUrl)
    await frame.waitForURL(replacementUrl, { waitUntil: 'domcontentloaded' })
    assert.equal(await frame.evaluate(() => typeof window.term.input), 'function')
    // The second document has a term but its load listener has not run. Only the old poll can install now.
    await page.clock.runFor(250)
    beforeLoad = await iframe.evaluate(el => ({
      sameWindow: el.contentWindow === el.previousWindow,
      newDocument: el.contentDocument !== el.previousDocument,
      loaded: el.dataset.loaded,
      installs: el.contentWindow.installs,
    }))
  } finally {
    releaseLoad()
  }
  await loaded(replacementUrl)
  assert.deepEqual(beforeLoad, { sameWindow: true, newDocument: true, loaded: waitingUrl, installs: 0 },
    'the superseded poll must leave the new document for its own load event')
  await page.clock.runFor(250)
  assert.deepEqual(await frame.evaluate(() => ({ installed: window.__tetherIme, installs: window.installs })),
    { installed: true, installs: 1 }, 'the new document installs once')
  console.log('ok a superseded document poll stops even when the iframe keeps its WindowProxy')
}

async function main() {
  const browser = await getBrowser({ local: true })
  try {
    const android = devices['Pixel 7']
    const device = { ...android, viewport: { ...android.viewport, width: 320 } }
    if (!withoutDocumentGuard) await withPage(browser, device, androidFrames)
    if (stock) return
    await withPage(browser, device, supersededDocument, 'about:blank')
    if (withoutDocumentGuard) return
    await withPage(browser, devices['Desktop Chrome'], async page => {
      const frame = await terminalFrame(page, firstUrl, false)
      assert.equal(await frame.evaluate(() => window.__tetherIme), undefined)
      await page.keyboard.type('hello')
      await assertPane(frame, 'hello')
      console.log('ok desktop iframe uses xterm input')
    })
    await withPage(browser, devices['Desktop Chrome'], async page => {
      const frame = await terminalFrame(page, firstUrl, false)
      await assertBrowserIdentity(frame, tabletDesktopSite)
      await frame.waitForFunction(() => window.__tetherIme === true)
      console.log('ok desktop-site tablet installs the legacy IME fix inside the iframe')
    }, firstUrl, tabletDesktopSite)
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
