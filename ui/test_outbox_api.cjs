const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const { test } = require('node:test')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

const source = ts.transpileModule(readFileSync(path.join(__dirname, 'src/api.ts'), 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText

function api(fetch, online = true, signal = AbortSignal, globals = {}) {
  const exports = {}
  runInNewContext(source, { exports, require: () => ({}), console, fetch, navigator: { onLine: online }, AbortSignal: signal,
    DOMException, Error, TypeError, SyntaxError, ReferenceError, RangeError, EvalError, URIError, ...globals })
  return exports
}

const op = { id: '12345678-1234-4321-9876-0123456789ab', created: 1796120000.123 }
const post = (client, signal) => client.request('reminders/add', { text: 'Check the build' }, signal, undefined, 10, undefined, op)

test('No HTTP response covers fetch rejection and both timeout error names', async () => {
  for (const [error, text] of [[new TypeError('fetch failed'), 'Tether cannot reach the server.'],
    [new DOMException('Timed out', 'TimeoutError'), 'The server is slow to answer.'], [new DOMException('Aborted', 'AbortError'), 'The server is slow to answer.']]) {
    const client = api(async () => { throw error })
    await assert.rejects(post(client), failure => client.noResponse(failure) && client.errorText(failure) === text)
  }
})

test('A caller cancellation stays distinct even while offline', async () => {
  const client = api(async () => { throw new DOMException('Aborted', 'AbortError') }, false)
  await assert.rejects(post(client, AbortSignal.abort()), failure => !client.noResponse(failure)
    && client.errorText(failure) === 'The request was stopped.')
})

test('A received HTTP failure preserves its status even while offline', async () => {
  for (const status of [401, 409, 503]) {
    const client = api(async () => Response.json({ error: 'Tether answered' }, { status }), false)
    await assert.rejects(post(client), failure => !client.noResponse(failure) && failure.status === status
      && client.errorText(failure) === 'Tether answered')
  }
})

test('The server clock accepts dated errors and 304s even when storage is unavailable', async () => {
  const device = Date.UTC(2026, 0, 1)
  const server = device + 3_600_000
  let response
  const blocked = () => { throw new Error('Storage is unavailable') }
  const client = api(async () => response, true, AbortSignal, {
    Date: { now: () => device, parse: Date.parse }, localStorage: { getItem: blocked, setItem: blocked },
  })
  assert.equal(client.serverNow(), device)
  response = Response.json({ error: 'Tether answered' }, { status: 409, headers: { Date: new Date(server).toUTCString(), 'Cache-Control': 'no-store' } })
  await assert.rejects(post(client), { status: 409 })
  assert.equal(client.serverNow(), server)
  response = new Response(null, { status: 304, headers: { Date: new Date(server + 1000).toUTCString(), 'Cache-Control': 'private, no-cache' } })
  assert.deepEqual(await client.requestIfChanged('reminders', { data: [] }), [])
  assert.equal(client.serverNow(), server + 1000)
  // A reply the browser could take from its HTTP cache has an old Date: it must not move the clock.
  const cached = { Date: new Date(server - 86_400_000).toUTCString(), 'Cache-Control': 'max-age=600' }
  for (const headers of [{}, { Date: 'invalid', 'Cache-Control': 'no-store' }, cached]) {
    response = Response.json({}, { headers })
    await client.request('reminders')
    assert.equal(client.serverNow(), server + 1000)
  }
})

test('A complete non-JSON 2xx body is an invalid reply', async () => {
  for (const response of [
    new Response('<html>Sign in</html>', { headers: { 'Content-Type': 'text/html' } }),
    new Response(null, { status: 204 }),
  ]) {
    const client = api(async () => response)
    await assert.rejects(post(client), failure => !client.noResponse(failure) && failure.status === response.status
      && client.errorText(failure) === 'Tether did not return a valid response.')
  }
})

test('A body read interrupted after headers leaves the write outcome unknown', async () => {
  for (const [status, error] of [
    [200, new DOMException('Aborted', 'AbortError')],
    [200, new TypeError('Connection closed')],
    [503, new TypeError('Connection closed')],
    [200, new Error('Body read failed')],
  ]) {
    const client = api(async () => ({ status, headers: new Headers(), ok: status === 200, json: async () => { throw error } }))
    await assert.rejects(post(client), failure => client.noResponse(failure)
      && client.errorText(failure) === 'Tether cannot reach the server.')
  }
})

function timedReply(status, phase, caller) {
  const deadline = new AbortController()
  const parsed = { error: 'Tether answered', code: 'fixture-rejection' }
  const expire = () => deadline.abort(new DOMException('Timed out', 'TimeoutError'))
  const client = api(async () => ({ status, headers: new Headers(), ok: status === 200, json: async () => {
    caller?.abort()
    if (phase === 'cut body') throw new TypeError('Connection closed')
    if (phase === 'deadline during read') {
      expire()
      throw deadline.signal.reason
    }
    if (phase === 'malformed JSON') {
      expire()
      throw new SyntaxError('Invalid JSON')
    }
    expire()
    return parsed
  } }), true, { timeout: () => deadline.signal, any: signals => AbortSignal.any(signals) })
  return { client, parsed }
}

const bodyPhases = ['cut body', 'deadline during read', 'deadline after parse', 'malformed JSON']
for (const status of [401, 409, 404]) {
  for (const phase of bodyPhases) {
    test(`A received ${status} survives ${phase} unless the caller aborts`, async () => {
      const caller = new AbortController()
      const cancelled = timedReply(status, phase, caller).client
      await assert.rejects(post(cancelled, caller.signal), failure => !cancelled.noResponse(failure)
        && cancelled.errorText(failure) === 'The request was stopped.')

      const { client, parsed } = timedReply(status, phase)
      const complete = phase === 'deadline after parse'
      await assert.rejects(post(client), failure => failure instanceof client.ApiError && failure.status === status
        && !client.noResponse(failure) && failure.code === (complete ? parsed.code : undefined)
        && client.errorText(failure) === (complete ? parsed.error : `Request failed (${status}). Please try again.`))
    })
  }
}

test('Cut or late 2xx and 5xx bodies keep the write outcome unknown', async () => {
  for (const status of [200, 503]) {
    for (const phase of bodyPhases) {
      const { client } = timedReply(status, phase)
      await assert.rejects(post(client), failure => client.noResponse(failure)
        && client.errorText(failure) === (phase === 'cut body' ? 'Tether cannot reach the server.' : 'The server is slow to answer.'))
    }
  }
})

test('The first attempt sends its operation ID and write headers', async () => {
  const client = api(async (path, init) => {
    assert.equal(path, '/mobile/api/reminders/add')
    assert.equal(init.method, 'POST')
    assert.equal(init.credentials, 'same-origin')
    assert.equal(init.headers['X-Tether-Op'], op.id)
    assert.equal(init.headers['X-Tether-Op-Created'], String(op.created))
    assert.equal(init.headers['X-Codex-Mobile'], '1')
    return Response.json({ reminder: { id: 'R1' } })
  })
  assert.equal((await post(client)).reminder.id, 'R1')
})

test('Request sends the pick age header only when the operation supplies an age', async () => {
  const send = async operation => {
    const client = api(async (_, init) => {
      const expected = operation?.pickAge
      assert.equal(init.headers['X-Tether-Pick-Age'], expected === undefined ? undefined : String(expected))
      return Response.json({})
    })
    await client.request('reminders/add', { pick: 'in 1 hour' }, undefined, undefined, 10, undefined, operation)
  }
  for (const operation of [undefined, op, { ...op, pickAge: 0 }, { ...op, pickAge: 5000 }]) await send(operation)
})

test('A reply that moves the server-time estimate by more than a second announces the change once', async () => {
  const device = Date.UTC(2026, 0, 1)
  const events = []
  let response
  const client = api(async () => response, true, AbortSignal, {
    Date: { now: () => device, parse: Date.parse }, localStorage: { getItem: () => null, setItem: () => {} },
    window: { dispatchEvent: event => events.push(event.type) }, Event: class { constructor(type) { this.type = type } },
  })
  const dated = at => Response.json({}, { headers: { Date: new Date(at).toUTCString(), 'Cache-Control': 'no-store' } })
  response = dated(device + 4 * 3_600_000)
  await client.request('reminders')
  assert.equal(client.serverNow(), device + 4 * 3_600_000)
  response = dated(device + 4 * 3_600_000)
  await client.request('reminders')
  assert.deepEqual(events.filter(type => type === client.CLOCK_CHANGED), [client.CLOCK_CHANGED])
})

function clockedApi(clock) {
  let response
  const events = []
  const client = api(async () => {
    const reply = response
    if (clock.delay) clock.device += clock.delay
    return reply
  }, true, AbortSignal, {
    Date: { now: () => clock.device, parse: Date.parse },
    localStorage: { getItem: () => null, setItem: () => {} },
    window: { dispatchEvent: event => events.push(event.type) }, Event: class { constructor(type) { this.type = type } },
  })
  const reply = async (at, delay = 0) => {
    response = Response.json({}, { headers: { Date: new Date(at).toUTCString(), 'Cache-Control': 'no-store' } })
    clock.delay = delay
    await client.request('reminders')
    clock.delay = 0
  }
  return { client, events, reply }
}

test('A dated reply corrects the estimate after the device clock goes back', async () => {
  const server = Date.UTC(2026, 10, 18, 6, 30)
  const clock = { device: server }
  const { client, events, reply } = clockedApi(clock)
  await reply(server)
  // The device clock goes back 30 minutes, 5 seconds after the click.
  clock.device = server - 1_800_000 + 5000
  await reply(server + 5000)
  assert.equal(client.serverNow(), server + 5000)
  assert.deepEqual(events.filter(type => type === client.CLOCK_CHANGED), [client.CLOCK_CHANGED])
  assert.equal(client.serverNow() - clock.device, 1_800_000)
})

test('A slow reply that agrees with the earlier replies keeps the estimate', async () => {
  const server = Date.UTC(2026, 10, 18, 18, 29, 58)
  const clock = { device: server }
  const { client, events, reply } = clockedApi(clock)
  await reply(server)
  // Sent at 23:59:59 in Kolkata, written at 23:59:59, received 4 seconds later, after midnight.
  clock.device += 1000
  await reply(server + 1000, 4000)
  assert.equal(client.serverNow(), clock.device)
  assert.deepEqual(events.filter(type => type === client.CLOCK_CHANGED), [])
})
