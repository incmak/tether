const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const { test } = require('node:test')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

const source = ts.transpileModule(readFileSync(path.join(__dirname, 'src/api.ts'), 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText

function api(fetch, online = true) {
  const exports = {}
  runInNewContext(source, { exports, require: () => ({}), console, fetch, navigator: { onLine: online }, AbortSignal,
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

test('An unreadable 2xx body does not confirm an outbox write or count as offline', async () => {
  for (const response of [
    new Response('<html>Sign in</html>', { headers: { 'Content-Type': 'text/html' } }),
    new Response(null, { status: 204 }),
    { status: 200, ok: true, headers: new Headers(), json: async () => {
      throw new DOMException('Aborted', 'AbortError')
    } },
  ]) {
    const client = api(async () => response)
    await assert.rejects(post(client), failure => !client.noResponse(failure) && failure.status === response.status
      && client.errorText(failure) === 'Tether did not return a valid response.')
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
