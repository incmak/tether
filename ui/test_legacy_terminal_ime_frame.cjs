const assert = require('node:assert/strict')
const path = require('node:path')
const { devices } = require('playwright-core')
const { getBrowser } = require('./browser_test_helper.cjs')
const { origin, livePath, textarea, stubTtyd, waitForTerminal, androidIme, assertPane, replayGboard } = require('./terminal_ime_test_helper.cjs')

const stock = process.argv.includes('--stock')
const bundle = path.join(__dirname, '../server/terminal_ime.js')
const firstUrl = origin + livePath + '?arg=z%251'
const secondUrl = origin + livePath + '?arg=%242'

async function withPage(browser, device, run) {
  const context = await browser.newContext({ ...device, serviceWorkers: 'block' })
  try {
    const page = await context.newPage()
    await stubTtyd(page)
    await page.route(origin + '/mobile/terminal-ime.js', route => route.fulfill({ path: bundle, contentType: 'text/javascript' }))
    await page.route(origin + '/', route => route.fulfill({
      contentType: 'text/html',
      body: `<!doctype html><iframe id="terminal"></iframe>
        <script src="/mobile/terminal-ime.js"></script>
        <script>
          const frame = document.querySelector('#terminal')
          ${stock ? '' : 'TetherTerminalIme.attachTerminalIme(frame)'}
          frame.src = ${JSON.stringify(firstUrl)}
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

async function main() {
  const browser = await getBrowser({ local: true })
  try {
    const android = devices['Pixel 7']
    await withPage(browser, { ...android, viewport: { ...android.viewport, width: 320 } }, androidFrames)
    if (stock) return
    await withPage(browser, devices['Desktop Chrome'], async page => {
      const frame = await terminalFrame(page, firstUrl, false)
      assert.equal(await frame.evaluate(() => window.__tetherIme), undefined)
      await page.keyboard.type('hello')
      await assertPane(frame, 'hello')
      console.log('ok desktop iframe uses xterm input')
    })
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
