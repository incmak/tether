// Real service-worker navigation over loopback. The routes serve only fixture data.
const assert = require('node:assert/strict')
const { once } = require('node:events')
const { readFileSync } = require('node:fs')
const http = require('node:http')
const path = require('node:path')
const { test } = require('node:test')
const { getBrowser } = require('./browser_test_helper.cjs')

const entry = '/chat/'
const worker = readFileSync(path.join(__dirname, 'public/sw.js'))
const versions = ['aaaaaaaaaaaaaaaa', 'bbbbbbbbbbbbbbbb']

function html(response, body) {
  response.writeHead(200, { 'Content-Type': 'text/html' })
  response.end(body)
}

function fixtureShell(routes, version, title, boot) {
  const assets = '/chat/assets/tether-shell-' + version.slice(0, 8) + '.json'
  routes.set(assets, response => response.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(boot)))
  return `<title>${title}</title><script type="application/json" id="tether-shell">${JSON.stringify({ version, boot, assets })}</script>`
}

async function fixture(t, browser, setup = () => {}) {
  const requests = []
  const routes = new Map([
    ['/chat/fixture', response => html(response, '<title>Worker fixture</title>')],
    ['/chat/sw.js', response => response.writeHead(200, { 'Content-Type': 'text/javascript' }).end(worker)],
  ])
  setup(routes)
  const server = http.createServer((request, response) => {
    const pathname = new URL(request.url, 'http://127.0.0.1').pathname
    requests.push(pathname)
    const serve = routes.get(pathname)
    if (serve) serve(response)
    else response.writeHead(503).end()
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  t.after(() => new Promise(resolve => { server.close(resolve); server.closeAllConnections() }))
  const origin = 'http://127.0.0.1:' + server.address().port
  const context = await browser.newContext()
  t.after(() => context.close())
  const page = await context.newPage()
  await page.goto(origin + '/chat/fixture')
  await page.evaluate(async () => {
    await navigator.serviceWorker.register('/chat/sw.js')
    await navigator.serviceWorker.ready
  })
  await page.waitForFunction(() => !!navigator.serviceWorker.controller)
  return { page, navigate: () => page.goto(origin + entry), routes, requests }
}

const cacheName = version => 'tether-shell-' + version

function cached(page, version, url = entry) {
  return page.evaluate(async ({ cacheName, url }) => {
    const deadline = performance.now() + 10_000
    while (!(await caches.match(url, { cacheName }))) {
      if (performance.now() >= deadline) throw new Error(`Missing ${url} in ${cacheName}`)
      await new Promise(requestAnimationFrame)
    }
  }, { cacheName: cacheName(version), url })
}

// Delay a real HTTP response or its body. Close the timer if the browser abandons the request.
function later(response, ms, send) {
  const timer = setTimeout(send, ms)
  response.once('close', () => clearTimeout(timer))
}

test('Outbox app shell handles slow connections', { timeout: 60_000 }, async t => {
  const browser = await getBrowser({ local: true })
  t.after(() => browser.close())

  await t.test('A first controlled navigation can wait six seconds for headers', async t => {
    const { page, navigate, routes } = await fixture(t, browser)
    assert.deepEqual(await page.evaluate(() => caches.keys()), [])
    routes.set(entry, response => later(response, 6000, () => html(response, '<title>Slow first entry</title>')))
    assert.ok((await navigate()).fromServiceWorker())
    assert.equal(await page.title(), 'Slow first entry')
  })

  await t.test('A response body can take five seconds after its headers arrive', async t => {
    const { page, navigate, routes } = await fixture(t, browser)
    assert.deepEqual(await page.evaluate(() => caches.keys()), [])
    routes.set(entry, response => {
      response.writeHead(200, { 'Content-Type': 'text/html' })
      response.write('<title>Slow body</title>')
      later(response, 5000, () => response.end('<p id="finished">The body finished</p>'))
    })
    assert.ok((await navigate()).fromServiceWorker())
    assert.equal(await page.locator('#finished').count(), 1)
  })

  function earlierShell(routes) {
    const boot = '/chat/assets/earlier-11111111.js'
    const body = fixtureShell(routes, versions[0], 'Earlier shell', [boot])
    routes.set(boot, response => response.writeHead(200, { 'Content-Type': 'text/javascript' }).end(''))
    routes.set(entry, response => html(response, body))
  }

  await t.test('A saved shell loads before six-second headers, then the new shell saves in the background', async t => {
    const { page, navigate, routes } = await fixture(t, browser, earlierShell)
    await cached(page, versions[0])
    const boot = '/chat/assets/later-22222222.js'
    const body = fixtureShell(routes, versions[1], 'Later shell', [boot])
    routes.set(boot, response => response.writeHead(200, { 'Content-Type': 'text/javascript' }).end(''))
    let headersSent = false
    routes.set(entry, response => later(response, 6000, () => {
      headersSent = true
      html(response, body)
    }))
    assert.ok((await navigate()).fromServiceWorker())
    assert.equal(await page.title(), 'Earlier shell')
    assert.equal(headersSent, false)
    await cached(page, versions[1])
    routes.delete(entry)
    await navigate()
    assert.equal(await page.title(), 'Later shell')
  })

  await t.test('A partial warm resumes and keeps the earlier shell until all boot files arrive', async t => {
    const { page, navigate, routes, requests } = await fixture(t, browser, earlierShell)
    const keep = '/chat/assets/kept-33333333.js'
    const missing = '/chat/assets/missing-44444444.js'
    const list = '/chat/assets/tether-shell-bbbbbbbb.json'
    const body = fixtureShell(routes, versions[1], 'Resumed shell', [keep, missing])
    routes.set(keep, response => response.writeHead(200, { 'Content-Type': 'text/javascript' }).end(''))
    routes.set(entry, response => html(response, body))
    await navigate()
    await cached(page, versions[1], keep)
    await cached(page, versions[1], '/chat/.shell-assets')
    routes.delete(entry)
    await navigate()
    assert.equal(await page.title(), 'Earlier shell')
    routes.set(entry, response => html(response, body))
    routes.set(missing, response => {
      response.writeHead(200, { 'Content-Type': 'text/javascript' }).flushHeaders()
      later(response, 5000, () => response.end(''))
    })
    await navigate()
    await cached(page, versions[1])
    await cached(page, versions[0])
    assert.equal(requests.filter(url => url === keep).length, 1)
    assert.equal(requests.filter(url => url === list).length, 1)
    assert.equal(requests.filter(url => url === missing).length, 2)
  })
})
