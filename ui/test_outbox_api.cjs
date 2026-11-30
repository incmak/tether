const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const { test } = require('node:test')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

const source = ts.transpileModule(readFileSync(path.join(__dirname, 'src/api.ts'), 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText

function api(fetch, online = true, signal = AbortSignal) {
  const exports = {}
  runInNewContext(source, { exports, require: () => ({}), console, fetch, navigator: { onLine: online }, AbortSignal: signal,
    DOMException, Error, TypeError, SyntaxError, ReferenceError, RangeError, EvalError, URIError })
  return exports
}

const op = '12345678-1234-4321-9876-0123456789ab'
const post = (client, signal) => client.request('reminders/add', { text: 'Check the build' }, signal, undefined, 10, undefined, op)

test('No HTTP response covers fetch rejection and both timeout error names', async () => {
  for (const error of [new TypeError('fetch failed'), new DOMException('Timed out', 'TimeoutError'), new DOMException('Aborted', 'AbortError')]) {
    const client = api(async () => { throw error })
    await assert.rejects(post(client), failure => client.noResponse(failure)
      && client.errorText(failure) === 'Tether cannot reach the server.')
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
    const client = api(async () => ({ status, ok: status === 200, json: async () => { throw error } }))
    await assert.rejects(post(client), failure => client.noResponse(failure)
      && client.errorText(failure) === 'Tether cannot reach the server.')
  }
})

function timedReply(status, phase, caller) {
  const deadline = new AbortController()
  const parsed = { error: 'Tether answered', code: 'fixture-rejection' }
  const expire = () => deadline.abort(new DOMException('Timed out', 'TimeoutError'))
  const client = api(async () => ({ status, ok: status === 200, json: async () => {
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
        && client.errorText(failure) === 'Tether cannot reach the server.')
    }
  }
})

test('The first attempt sends its operation ID and write headers', async () => {
  const client = api(async (path, init) => {
    assert.equal(path, '/mobile/api/reminders/add')
    assert.equal(init.method, 'POST')
    assert.equal(init.credentials, 'same-origin')
    assert.equal(init.headers['X-Tether-Op'], op)
    assert.equal(init.headers['X-Codex-Mobile'], '1')
    return Response.json({ reminder: { id: 'R1' } })
  })
  assert.equal((await post(client)).reminder.id, 'R1')
})
