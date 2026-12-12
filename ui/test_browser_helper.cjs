const assert = require('node:assert/strict')
const crypto = require('node:crypto')
const { EventEmitter } = require('node:events')
const fs = require('node:fs')
const http = require('node:http')
const os = require('node:os')
const path = require('node:path')
const vm = require('node:vm')
const { sharedEndpoint, movedEndpoint, serveLocal } = require('./browser_test_helper.cjs')

const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tether-browser-helper-'))
try {
  const env = { MOBILE_TMUX_HOME: root }
  assert.equal(sharedEndpoint(env), null)
  assert.deepEqual(sharedEndpoint({ ...env, TETHER_CDP_URL: 'ws://fixture' }), { url: 'ws://fixture', source: 'TETHER_CDP_URL' })
  const configDir = path.join(root, '.config/mobile-tmux')
  fs.mkdirSync(configDir, { recursive: true })
  const configPath = path.join(configDir, 'agent-browser.json')
  const config = { enabled: true, port: 29123, token: 'a'.repeat(43) }
  fs.writeFileSync(configPath, JSON.stringify(config))
  assert.equal(sharedEndpoint(env).url, `ws://127.0.0.1:29123/cdp/${config.token}`)
  assert.equal(sharedEndpoint({ MOBILE_TMUX_CONFIG: configDir }).source, 'Tether browser config')
  // B1392: live_port is where Tether listens this run; a stale TETHER_CDP_URL moves only for the same token.
  fs.writeFileSync(configPath, JSON.stringify({ ...config, live_port: 29124 }))
  assert.equal(sharedEndpoint(env).url, `ws://127.0.0.1:29124/cdp/${config.token}`)
  assert.deepEqual(movedEndpoint(`ws://127.0.0.1:29123/cdp/${config.token}`, env), { url: `ws://127.0.0.1:29124/cdp/${config.token}`, port: '29124' })
  assert.equal(movedEndpoint(`ws://127.0.0.1:29124/cdp/${config.token}`, env), null)
  assert.equal(movedEndpoint(`ws://127.0.0.1:29123/cdp/${'b'.repeat(43)}`, env), null)
  assert.equal(movedEndpoint(`ws://localhost:29123/cdp/${config.token}`, env), null)
  assert.equal(movedEndpoint(`wss://127.0.0.1:29123/cdp/${config.token}`, env), null)
  assert.equal(movedEndpoint('not a url', env), null)
  fs.writeFileSync(configPath, JSON.stringify({ ...config, live_port: 0 }))
  assert.throws(() => sharedEndpoint(env), /Invalid Tether browser config/)
  assert.equal(movedEndpoint(`ws://127.0.0.1:29123/cdp/${config.token}`, env), null)
  fs.writeFileSync(configPath, JSON.stringify(config))
  fs.writeFileSync(configPath, '{')
  assert.throws(() => sharedEndpoint(env), /Cannot read Tether browser config/)
  fs.writeFileSync(configPath, 'null')
  assert.throws(() => sharedEndpoint(env), /Invalid Tether browser config/)
  for (const invalid of [{ enabled: false }, { port: 0 }, { port: '29123' }, { token: '../private' }]) {
    fs.writeFileSync(configPath, JSON.stringify({ ...config, ...invalid }))
    assert.throws(() => sharedEndpoint(env), /disabled|Invalid Tether browser config/)
  }
  console.log('Browser helper: config discovery, overrides, missing config, and invalid config pass')
} finally { fs.rmSync(root, { recursive: true, force: true }) }

async function testConnections() {
  const logs = [], calls = [], stderr = []
  let configText = null
  function fakeBrowser(...contexts) {
    return {
      contexts: () => contexts,
      async newContext() {
        calls.push('context')
        const context = new EventEmitter()
        this.contexts().push(context)
        return context
      },
      close: async () => calls.push('close'),
    }
  }
  const shared = fakeBrowser(new EventEmitter(), new EventEmitter())
  const local = fakeBrowser()
  const chromium = {
    connectOverCDP: async (url, options) => { calls.push({ url, options }); return shared },
    launch: async options => { calls.push(options); if (!options.channel) throw new Error('missing'); return local },
  }
  const env = { TETHER_CDP_URL: 'ws://secret-endpoint' }
  const fakeProcess = Object.assign(new EventEmitter(), { env, platform: process.platform, exitCode: 0 })
  const sandbox = { module: { exports: {} }, process: fakeProcess, console: { log: text => logs.push(text), error: text => stderr.push(text) },
    require: name => name === 'playwright-core' ? { chromium }
      : name === 'node:child_process' ? { execFileSync: () => { throw new Error('not installed') } }
      : name === 'node:fs' ? {
        ...fs,
        readFileSync: () => { if (configText) return configText; throw Object.assign(new Error('absent'), { code: 'ENOENT' }) },
        writeSync: (fd, text) => { assert.equal(fd, 2); stderr.push(text.trimEnd()) },
      }
      : require(name) }
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, 'browser_test_helper.cjs'), 'utf8'), sandbox)
  const { getBrowser, guardCrashScreen, allowCrashScreen } = sandbox.module.exports
  assert.equal(await getBrowser(), shared)
  assert.equal(calls[0].url, env.TETHER_CDP_URL)
  assert.equal(calls.length, 1, 'Shared discovery must not launch another browser')
  assert(logs[0].includes('TETHER_CDP_URL'))
  for (const context of shared.contexts()) assert.equal(context.listenerCount('console'), 1)
  assert.equal((await shared.newContext()).listenerCount('console'), 1)
  chromium.connectOverCDP = async () => { throw new Error(env.TETHER_CDP_URL) }
  await assert.rejects(getBrowser, error => /Cannot connect/.test(error.message) && !error.message.includes('secret-endpoint'))
  // B1392 r1: the token goes only to a listener that proves it is Tether's proxy for this token and port.
  const token = 'c'.repeat(43)
  const seen = { tether: [], foreign: [], relay: [] }
  const serve = handler => new Promise(resolve => {
    const server = http.createServer(handler)
    server.listen(0, '127.0.0.1', () => resolve(server))
  })
  const answer = (port, url) => crypto.createHmac('sha256', token)
    .update(`${new URL(url, 'http://x').searchParams.get('nonce')}:${port}`).digest('hex')
  const tether = await serve((request, response) => {
    seen.tether.push(request.url)
    response.end(JSON.stringify({ service: 'tether-agent-browser', proof: answer(tether.address().port, request.url) }))
  })
  let foreignAnswer
  const foreign = await serve((request, response) => {
    seen.foreign.push(request.url)
    response.writeHead(foreignAnswer.code)
    response.end(foreignAnswer.body)
  })
  const relay = await serve((request, response) => {  // passes the nonce on to the real proxy on another port
    seen.relay.push(request.url)
    http.get({ host: '127.0.0.1', port: tether.address().port, path: request.url }, upstream => upstream.pipe(response))
  })
  const dead = await serve(() => {})
  const deadPort = dead.address().port
  await new Promise(resolve => dead.close(resolve))
  const at = port => `ws://127.0.0.1:${port}/cdp/${token}`
  const tetherUrl = at(tether.address().port)
  const tried = []
  chromium.connectOverCDP = async url => { tried.push(url); return shared }
  try {
    env.TETHER_CDP_URL = tetherUrl
    configText = JSON.stringify({ enabled: true, port: tether.address().port, token })
    assert.equal(await getBrowser(), shared)
    assert.deepEqual(tried, [tetherUrl], 'A URL that proves itself connects at once')
    assert.equal(seen.tether.length, 1)
    assert(/^\/proof\?nonce=[0-9a-f]{64}$/.test(seen.tether[0]) && !seen.tether[0].includes(token))
    configText = JSON.stringify({ enabled: true, port: deadPort, live_port: tether.address().port, token })
    for (const [name, port] of [['refused', deadPort], ['relay', relay.address().port]]) {
      tried.length = 0
      env.TETHER_CDP_URL = at(port)
      assert.equal(await getBrowser(), shared, name)
      assert.deepEqual(tried, [tetherUrl], `${name}: only the config port that proves itself gets the token`)
      assert(logs.at(-1).includes(`moved the shared browser to port ${tether.address().port}`) && !logs.join('\n').includes(token))
    }
    assert.equal(seen.relay.length, 1, 'The relay saw one proof request and no token')
    const wrong = JSON.stringify({ service: 'tether-agent-browser', proof: '0'.repeat(64) })
    for (const [code, body] of [[404, ''], [200, '{"ok": true}'], [503, '{"ok": false}'], [200, 'not json'], [200, wrong]]) {
      tried.length = 0
      foreignAnswer = { code, body }
      env.TETHER_CDP_URL = at(foreign.address().port)
      assert.equal(await getBrowser(), shared, `foreign ${code} ${body}`)
      assert.deepEqual(tried, [tetherUrl])
    }
    assert.equal(seen.foreign.length, 5)
    assert(seen.foreign.every(url => /^\/proof\?nonce=[0-9a-f]{64}$/.test(url)), 'A foreign listener gets only proof requests, never the token')
    // B1392 r2: every token-bearing form proves first, then connects in one form on 127.0.0.1; unknown forms refuse.
    const fp = foreign.address().port
    const tp = tether.address().port
    configText = JSON.stringify({ enabled: true, port: deadPort, token })  // no other port proves itself
    foreignAnswer = { code: 404, body: '' }
    for (const scheme of ['ws', 'http', 'wss', 'https']) {
      for (const tail of ['', '/', '/json/version', '/json/version/']) {
        for (const host of ['127.0.0.1', 'localhost']) {
          const insecure = scheme === 'ws' || scheme === 'http'
          tried.length = 0
          env.TETHER_CDP_URL = `${scheme}://${host}:${fp}/cdp/${token}${tail}`
          await assert.rejects(getBrowser, /did not prove/, `foreign ${env.TETHER_CDP_URL}`)
          assert.deepEqual(tried, [])
          env.TETHER_CDP_URL = `${scheme}://${host}:${tp}/cdp/${token}${tail}`
          if (insecure) {
            assert.equal(await getBrowser(), shared, env.TETHER_CDP_URL)
            assert.deepEqual(tried, [tetherUrl], `${env.TETHER_CDP_URL} connects as the proven URL`)
          } else {
            await assert.rejects(getBrowser, /did not prove/, 'TLS to a plain listener proves nothing')
          }
        }
      }
    }
    tried.length = 0
    env.TETHER_CDP_URL = `ws://127.0.0.1:${tp}/cdp/%63${token.slice(1)}`
    assert.equal(await getBrowser(), shared)
    assert.deepEqual(tried, [tetherUrl], 'A percent-encoded token is the same token')
    // Every character as %XX: the raw string then has no run of 3 token characters, only the decoded host has the token.
    const encodeAll = text => [...text].map(c => '%' + c.charCodeAt(0).toString(16)).join('')
    const foreignSeen = seen.foreign.length
    for (const url of [`ws://127.0.0.1:${fp}/health/${token}`, `ws://127.0.0.1:${fp}//cdp/${token}`,
      `ws://127.0.0.1:${fp}/CDP/${token}`, `ws://127.0.0.1:${fp}/cdp/${token}?x=1`, `ws://127.0.0.1:${fp}/cdp/${token}#x`,
      `ws://127.0.0.1:${fp}/cdp/${token}x`, `ws://u:${token}@127.0.0.1:${fp}/`, `ws://127.0.0.1:${fp}/?t=${token}`,
      `ws://127.0.0.1:${fp}/x/%${token}`, `ws://192.0.2.1:${fp}/cdp/${token}`, `ws://[::1]:${fp}/cdp/${token}`,
      `ftp://127.0.0.1:${fp}/cdp/${token}`, `not a url ${token}`,
      // A signed grant URL in any form but the one Tether issues (ws://127.0.0.1:<port>/cdp-signed/<token>).
      `ws://192.0.2.1:${fp}/cdp-signed/${token}`, `ws://[::1]:${fp}/cdp-signed/${token}`,
      `wss://127.0.0.1:${fp}/cdp-signed/${token}`, `http://127.0.0.1:${fp}/cdp-signed/${token}`,
      `https://127.0.0.1:${fp}/cdp-signed/${token}`, `ws://localhost:${fp}/cdp-signed/${token}`,
      `ws://u:p@127.0.0.1:${fp}/cdp-signed/${token}`, `ws://u@127.0.0.1:${fp}/cdp-signed/${token}`,
      `ws://127.0.0.1/cdp-signed/${token}`, `ws://127.0.0.1:${fp}/cdp-signed/${token}?x=1`,
      `ws://127.0.0.1:${fp}/cdp-signed/${token}#x`, `ws://127.0.0.1:${fp}/cdp-signed/${token}/`,
      `ws://127.0.0.1:${fp}/cdp-signed/%64${token.slice(1)}`, `ws://127.0.0.1:${fp}/cdp-signed/${token}x`,
      `ws://127.0.0.1:${fp}/x/cdp-signed/${token}`,
      // Forms that new URL() rewrites into the issued one: the raw string must match (review r4).
      `ws://127.1:${fp}/cdp-signed/${token}`, `ws://0x7f.0.0.1:${fp}/cdp-signed/${token}`,
      `ws://127.0.0.1:${fp}/cdp-signed/${token}?`, `ws://127.0.0.1:${fp}/cdp-signed/${token}#`,
      `ws://127.0.0.1:${fp}/x/../cdp-signed/${token}`, `ws://127.0.0.1:${fp}/./cdp-signed/${token}`,
      `ws://127.0.0.1:${fp}/cdp-signed/./${token}`, `ws://127.0.0.1:0${fp}/cdp-signed/${token}`,
      `WS://127.0.0.1:${fp}/cdp-signed/${token}`, ` ws://127.0.0.1:${fp}/cdp-signed/${token}`,
      `ws://127.0.0.1:${fp}/cdp-signed/${token} `, `ws:127.0.0.1:${fp}/cdp-signed/${token}`,
      `ws://127.0.0.1.:${fp}/cdp-signed/${token}`, `ws://127.0.0.1:${fp}\\cdp-signed\\${token}`,
      // A token in the host name, which the parsed parts above do not hold.
      `ws://${token}.example:${fp}/`,
      // A percent-encoded token in the host name: new URL() decodes it, so the raw string has no 43-character run.
      `ws://${encodeAll(token)}.example:${fp}/`, `http://${encodeAll(token)}.example:${fp}/`,
      `ws://x.${encodeAll(token)}:${fp}/devtools/browser/x`, `foo://${encodeAll(token)}/`,
      // A token-shaped scheme: no parsed part but the raw string holds it.
      `${'d'.repeat(43)}:opaque`]) {
      tried.length = 0
      env.TETHER_CDP_URL = url
      await assert.rejects(getBrowser, error => /form that Tether does not use/.test(error.message) && !error.message.includes(token), url)
      assert.deepEqual(tried, [], `${url} never connects`)
    }
    assert.equal(seen.foreign.length, foreignSeen, 'An unknown form sends not even a proof request')
    for (const url of [`ws://127.0.0.1:${fp}/devtools/browser/0b6c1f8e-5f1d-4c38-9a2e-6d1f0e2b9c7a`,
      `ws://127.0.0.1:${fp}/cdp-signed/${'d'.repeat(43)}`, `http://127.0.0.1:${fp}`]) {
      tried.length = 0
      env.TETHER_CDP_URL = url
      assert.equal(await getBrowser(), shared)
      assert.deepEqual(tried, [url], 'A URL without Tether\'s token connects as given')
    }
    assert.equal(seen.foreign.length, foreignSeen)
    env.TETHER_CDP_URL = at(fp)
    tried.length = 0
    configText = JSON.stringify({ enabled: true, port: foreign.address().port, token })  // the config port is foreign too
    await assert.rejects(getBrowser, error => /did not prove that it is Tether's, so the token was not sent/.test(error.message) && !error.message.includes(token))
    configText = JSON.stringify({ enabled: true, port: deadPort, live_port: foreign.address().port, token })
    env.TETHER_CDP_URL = at(deadPort)
    await assert.rejects(getBrowser, /did not prove/, 'A stale URL never moves to a config port that does not prove itself')
    configText = JSON.stringify({ enabled: true, port: deadPort, token })
    await assert.rejects(getBrowser, /did not prove/)
    delete env.TETHER_CDP_URL
    configText = JSON.stringify({ enabled: true, port: foreign.address().port, token })
    await assert.rejects(getBrowser, /did not prove/, 'The config URL must prove itself too')
    assert.deepEqual(tried, [], 'No connection to an unproven listener')
    assert(seen.foreign.length > 5 && seen.foreign.every(url => !url.includes(token)), 'The foreign listener never saw the token')
    configText = JSON.stringify({ enabled: true, port: tether.address().port, token })
    chromium.connectOverCDP = async () => { throw new Error(tetherUrl) }
    await assert.rejects(getBrowser, error => /Cannot connect/.test(error.message) && !error.message.includes(token))
  } finally {
    for (const server of [tether, foreign, relay]) server.close()
  }
  configText = null
  env.TETHER_CDP_URL = 'ws://secret-endpoint'
  delete env.TETHER_CDP_URL
  calls.length = 0
  assert.equal(await getBrowser(), local)
  assert.equal(calls[0].headless, true)
  assert.equal(calls[1].channel, 'chrome')
  assert.equal(calls[2], 'context')
  assert(logs.at(-1).includes('local headless system Chrome'))
  assert.equal(local.contexts()[0].listenerCount('console'), 1)
  const later = await local.newContext()
  assert.equal(later.listenerCount('console'), 1)
  chromium.launch = async () => { throw new Error('missing') }
  await assert.rejects(getBrowser, /pnpm exec playwright-core install --with-deps chromium/)
  console.log('Browser helper: shared connection, no secret leak, local fallback, and explicit failure pass (mocked browsers)')

  guardCrashScreen(later)
  assert.equal(later.listenerCount('console'), 1, 'Guarding twice must not add a second listener')
  assert.equal(fakeProcess.listenerCount('exit'), 1, 'One exit listener for all contexts')
  const closed = []
  const page = (context, url) => ({
    context: () => context,
    url: () => url,
    close: async options => closed.push({ url, reason: options.reason }),
  })
  const crashed = page(later, 'http://fixture.test/crashed')
  const healthy = page(later, 'http://fixture.test/healthy')
  const errorText = 'Tether stopped: TypeError: fixture entries are missing'
  const emit = (context, type, text, source) =>
    context.emit('console', { type: () => type, text: () => text, page: () => source })

  emit(later, 'warning', errorText, healthy)
  emit(later, 'error', `Other console error: ${errorText}`, healthy)
  for (const target of ['context', 'page']) {
    const context = new EventEmitter()
    const source = page(context, `http://fixture.test/allowed-${target}`)
    allowCrashScreen(target === 'context' ? context : source)
    guardCrashScreen(context)
    emit(context, 'error', errorText, source)
  }
  const onExit = fakeProcess.listeners('exit')[0]
  onExit()
  assert.equal(fakeProcess.exitCode, 0)
  assert.deepEqual(closed, [])
  assert.deepEqual(stderr, [])

  const stack = Array.from({ length: 30 }, (_, i) => `stack line ${i + 1}`).join('\n')
  emit(later, 'error', `${errorText}\n${stack}`, crashed)
  const reason = `CrashScreen: TypeError: fixture entries are missing\nPage: ${crashed.url()}\n${stack.split('\n').slice(0, 20).join('\n')}`
  assert.deepEqual(closed, [{ url: crashed.url(), reason }], 'Only the crashed page must close')
  assert.equal(calls.includes('close'), false, 'The guard must not close the browser')
  assert.match(stderr[0], /^UI test failure: CrashScreen: TypeError: fixture entries are missing/)
  emit(later, 'error', 'Tether stopped: ReferenceError: page unavailable', null)
  assert.equal(closed.length, 1)
  assert.equal(stderr.length, 2, 'Crashes without a page still log at once')
  assert.equal(fakeProcess.exitCode, 0, 'The guard must leave the process running')
  fakeProcess.emit('exit')
  assert.equal(fakeProcess.exitCode, 1)
  assert.equal(stderr.length, 4, 'The exit listener prints one line per crash')
  assert.ok(stderr.slice(2).every(line => !line.includes('\n')))
  console.log('Browser helper: CrashScreen filtering, opt-out, page close reason, and exit backstop pass')
}
async function testServingDuringTeardown() {
  const disposed = new Error('route.fetch: Request context disposed.\nCall log:\n  - GET fixture asset')
  let aborts = 0
  const sent = []
  const route = {
    fetch: async options => { sent.push(options); throw disposed },
    abort: async () => { aborts++ },
    request: () => ({ headers: () => ({ accept: '*/*' }), frame: () => ({ page: () => ({ isClosed: () => false }) }) }),
  }
  await serveLocal(route)
  assert.equal(aborts, 1, 'Cancel the intercepted request when its request context is disposed')
  assert.deepEqual(sent, [{ headers: { accept: '*/*', connection: 'close' } }], 'Keep the request headers and close the socket (B285)')

  const networkError = new Error('route.fetch: read ECONNRESET')
  await assert.rejects(serveLocal({ ...route, fetch: async () => { throw networkError } }), error => error === networkError)
  assert.equal(aborts, 1, 'A live fetch failure must still fail the test')

  // Teardown closes the page, then resets the local server: a fetch still in flight (often a prefetch) fails late.
  const closedPage = { isClosed: () => true }, livePage = { isClosed: () => false }
  const late = { fetch: async () => { throw networkError }, abort: async () => { aborts++; throw new Error('route.abort: Target closed') },
    request: () => ({ headers: () => ({}), frame: () => ({ page: () => closedPage }) }) }
  await serveLocal(late)
  assert.equal(aborts, 2, 'A fetch error after the page closed is teardown, not a test failure')
  const live = { ...late, request: () => ({ headers: () => ({}), frame: () => ({ page: () => livePage }) }) }
  await assert.rejects(serveLocal(live), error => error === networkError)
  const worker = { ...late, request: () => ({ headers: () => ({}), frame: () => { throw new Error('Service Worker requests do not have an associated frame.') } }) }
  await assert.rejects(serveLocal(worker), error => error === networkError)
  assert.equal(aborts, 2, 'An open page or a request with no page still fails the test')
}

Promise.all([testConnections(), testServingDuringTeardown()]).catch(error => { console.error(error); process.exitCode = 1 })
