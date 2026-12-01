// Run from ui/: node test_legacy_screen_clock.cjs [SHOTS_DIR]. The legacy Terminal dialog (/mobile/chat/).
// Its clock uses the current Tether zone, the last known zone after a prefs failure, or a labeled browser time.
const { strict: assert } = require('node:assert')
const fs = require('node:fs/promises')
const path = require('node:path')
const { getBrowser } = require('./browser_test_helper.cjs')

const server = path.resolve(__dirname, '../server')
const shots = process.argv[2]
const origin = 'http://127.0.0.1:9878'
const pane = { id: '%21', tmux_session: '$1', label: 'Legacy', dir: '/fixture', agent: 'claude', state: 'Idle',
  writable: true, thread: 'legacy-thread', approval: null }
const tokyo = 'updated 21:34:56'
const kolkata = 'updated 18:04:56'
const browserTime = 'updated 05:34:56 GMT-7'

async function main() {
  const browser = await getBrowser({ local: true })
  try {
    const context = await browser.newContext({ timezoneId: 'America/Los_Angeles', locale: 'en-GB', serviceWorkers: 'block' })
    const page = await context.newPage()
    page.setDefaultTimeout(4000)
    const errors = []
    let prefs = { json: { zone: 'Asia/Tokyo' } }, slowPrefs = null
    page.on('pageerror', error => errors.push(error.message))
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (url.pathname.startsWith('/mobile/api/')) {
        const endpoint = url.pathname.slice('/mobile/api/'.length)
        if (request.method() !== 'GET') return route.fulfill({ json: { accepted: true, delivery: 'queued' } })
        if (endpoint === 'sessions') return route.fulfill({ json: { sessions: [pane], default_thread: pane.thread } })
        if (endpoint === 'chat') return route.fulfill({ json: { ...pane, session: pane.id, messages: [], busy: false, earlier: 0 } })
        if (endpoint === 'screen') return route.fulfill({ json: { text: 'fixture screen' } })
        if (endpoint === 'prefs') {
          const { delay, ...response } = prefs
          if (!delay) return route.fulfill(response)
          const slow = slowPrefs = { settled: false }
          slow.done = new Promise(resolve => setTimeout(resolve, delay)).then(() => route.fulfill(response)).then(() => { slow.settled = true })
          return slow.done
        }
        return route.fulfill({ json: {} })
      }
      if (url.pathname === '/mobile/chat/') return route.fulfill({ contentType: 'text/html', body: await fs.readFile(path.join(server, 'index.html')) })
      if (url.pathname === '/mobile/app.js') return route.fulfill({ contentType: 'text/javascript', body: await fs.readFile(path.join(server, 'app.js')) })
      if (url.pathname.startsWith('/mobile/vendor/')) {
        return route.fulfill({ contentType: 'text/javascript', body: await fs.readFile(path.join(server, 'vendor', path.basename(url.pathname))) })
      }
      return route.fulfill({ status: 204, body: '' })
    })
    await page.clock.setFixedTime(new Date('2026-07-15T12:34:56Z'))

    const meta = page.locator('#screen-meta')
    const load = async () => {
      await page.goto(`${origin}/mobile/chat/?session=%2521`)
      await page.locator('#tabs [aria-selected="true"]').waitFor({ state: 'attached' })
    }
    const open = async () => {
      await page.locator('#tools').click()
      await page.locator('#open-screen').click()
    }
    const close = () => page.locator('#close-screen').click()
    const expectClock = async (expected, label) => {
      const value = await page.waitForFunction(() => {
        const text = document.querySelector('#screen-meta').textContent
        return text && text !== 'loading…' && text
      })
      assert.equal(await value.jsonValue(), expected, label)
    }
    const recordClock = () => meta.evaluate(node => {
      window.screenClockUpdates = []
      new MutationObserver(records => {
        for (const record of records) {
          window.screenClockUpdates.push([...record.addedNodes].map(child => child.textContent).join(''))
        }
      }).observe(node, { childList: true })
    })
    const checkLayout = async name => {
      for (const width of [320, 1280]) {
        await page.setViewportSize({ width, height: 900 })
        const box = await meta.boundingBox()
        assert.ok(box && box.x >= 0 && box.x + box.width <= width && box.y >= 0 && box.y + box.height <= 900,
          `${name}, ${width} px: the clock fits inside the viewport`)
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, `${name}, ${width} px: no side scroll`)
        if (shots) {
          await fs.mkdir(shots, { recursive: true })
          await page.screenshot({ path: path.join(shots, `legacy-screen-clock-${name}-${width}.png`) })
        }
      }
      await page.setViewportSize({ width: 320, height: 900 })
    }

    await page.setViewportSize({ width: 320, height: 900 })
    await load()
    await open()
    await expectClock(tokyo, 'Tokyo prefs: the first clock uses the Tether zone')
    await checkLayout('zone')
    await close()
    prefs = { json: { zone: 'Asia/Kolkata' } }
    await open()
    await expectClock(kolkata, 'reopen with Kolkata prefs: the clock uses the new Tether zone')
    await close()
    prefs = { status: 500, json: {} }
    await open()
    await expectClock(kolkata, 'failed prefs on reopen: the clock keeps the last Tether zone')

    prefs = { json: {} }
    await load()
    await open()
    await expectClock(browserTime, 'missing zone: the clock labels the browser zone')

    prefs = { json: { zone: 'Not/AZone' } }
    await load()
    await recordClock()
    await open()
    await expectClock(browserTime, 'unsupported zone: the clock labels the browser zone')
    await page.waitForFunction(() => window.screenClockUpdates.length >= 3)
    assert.deepEqual(await page.evaluate(() => window.screenClockUpdates.slice(0, 3)),
      ['loading…', browserTime, browserTime], 'unsupported zone: the next tick still uses the browser zone')

    prefs = { status: 500, json: {} }
    await load()
    await open()
    await expectClock(browserTime, 'failed prefs on a fresh page: the clock labels the browser zone')
    await checkLayout('fallback')

    prefs = { delay: 1500, json: { zone: 'Asia/Tokyo' } }
    await load()
    await recordClock()
    await open()
    await expectClock(tokyo, 'slow prefs: the first clock uses the Tether zone')
    assert.deepEqual(await page.evaluate(() => [...new Set(window.screenClockUpdates)]), ['loading…', tokyo],
      'slow prefs: the clock never displays the browser time')

    // Reopen while the earlier open's prefs still load: its tick waits on the old zone and must never write it.
    prefs = { delay: 3000, json: { zone: 'Asia/Tokyo' } }
    await load()
    await open()
    // The screen text is written just before the tick waits for the zone, so the old tick is now waiting.
    await page.waitForFunction(() => document.querySelector('#screen-text').textContent === 'fixture screen')
    await close()
    prefs = { json: { zone: 'Asia/Kolkata' } }
    await recordClock()
    await open()
    await expectClock(kolkata, 'reopen while the earlier prefs load: the clock uses the new zone')
    assert.equal(slowPrefs.settled, false, 'reopen while the earlier prefs load: the first tick does not wait for the earlier open')
    await slowPrefs.done
    const seen = await page.evaluate(() => window.screenClockUpdates.length)
    await page.waitForFunction(count => window.screenClockUpdates.length >= count + 2, seen)   // two more ticks after the old zone arrived
    assert.deepEqual(await page.evaluate(() => [...new Set(window.screenClockUpdates)]), ['loading…', kolkata],
      'reopen while the earlier prefs load: a tick from the earlier open never writes its zone')

    assert.deepEqual(errors, [])
    console.log('Legacy Terminal clock: Tether zone and reopen, failed prefs, labeled browser fallback, slow prefs, a stale tick after reopen, and layout at 320 and 1280 px passed.')
  } finally { await browser.close() }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
