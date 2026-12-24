// Unit tests for ui/src/delivery.ts: what Quick reply, Backlog, Notes, Factory and Live do when a send has no clear answer (B1657, B1659).
const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const { test, mock } = require('node:test')
const ts = require('typescript')

const load = (relPath, deps = {}) => {
  const file = path.join(__dirname, relPath)
  const mod = new module.constructor(file)
  mod.require = name => deps[name] ?? require(name)
  mod._compile(ts.transpileModule(readFileSync(file, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText, file)
  return mod.exports
}
const apiMod = load('src/api.ts', { './zone': load('src/zone.ts') })
const factoryApi = load('src/factoryApi.ts', { './api': apiMod, './approval': load('src/approval.ts', { './api': apiMod }) })
const uploadPaths = load('src/uploadPaths.ts')
const shellCommand = load('src/shellCommand.ts', { './terminalText': load('src/terminalText.ts') })
const queueMatch = load('src/queueMatch.ts', { './uploadPaths': uploadPaths, './shellCommand': shellCommand })
const { postMessage, sendMessage, DELIVERY_UNKNOWN } = load('src/delivery.ts', { './api': apiMod, './factoryApi': factoryApi,
  './queueMatch': queueMatch, './shellCommand': shellCommand, './uploadPaths': uploadPaths })
const { ApiError } = apiMod

const lost = () => { throw new DOMException('lost', 'NetworkError') }
const pressed = () => { throw new ApiError(503, 'Delivery is unconfirmed.', false, false, 'delivery-unconfirmed') }
const receipt = result => ({ found: true, receipt: { op_id: 'x', at: 1, result } })
const none = { found: false, receipt: null }

/** A server with one handler for each route. `ops` lists the ids of the posted messages. */
function server({ message, receipts = () => none, chat = () => ({ messages: [] }) }) {
  const ops = [], counts = { receipt: 0, chat: 0 }
  const api = async (route, body) => {
    if (route === 'message') { ops.push(body.op_id); return message(ops.length, body) }
    if (route.startsWith('command/receipt')) { assert.ok(route.endsWith(ops.at(-1))); return receipts(++counts.receipt) }
    if (route.startsWith('chat?')) return chat(++counts.chat)
    throw new Error(route)
  }
  return { api, ops, counts }
}
/** Run with a mock clock that moves on until the work ends. Returns the result, or the error, and the time it took. */
async function timed(work) {
  mock.timers.enable({ apis: ['setTimeout', 'Date'], now: 1_800_000_000_000 })
  try {
    const began = Date.now()
    let done, value, error
    work().then(result => { done = true; value = result }, failure => { done = true; error = failure })
    for (let i = 0; i < 2000 && !done; i++) {
      await new Promise(resolve => setImmediate(resolve))
      if (!done) mock.timers.tick(100)
    }
    assert.ok(done, 'The send never ended')
    return { value, error, ms: Date.now() - began }
  } finally { mock.timers.reset() }
}
let count = 0
const body = () => ({ session: '%1', thread: 't', message: `Prompt ${++count}` })
const said = text => ({ id: 'm', role: 'user', text, time: new Date().toISOString() })

test('an answered send says what the server says', async () => {
  for (const delivery of ['queued', 'submitted']) {
    const { api, ops } = server({ message: () => ({ accepted: true, delivery }) })
    assert.equal(await postMessage(api, body()), delivery)
    assert.match(ops[0], /^[A-Za-z0-9_-]{8,64}$/)
  }
})

test('a caller can give the id', async () => {
  const { api, ops } = server({ message: () => ({ accepted: true }) })
  await postMessage(api, body(), 'op_1234567890')
  assert.deepEqual(ops, ['op_1234567890'])
})

test('a refusal is thrown at once, and the next send has a new id', async () => {
  const { api, ops, counts } = server({ message: () => { throw new ApiError(409, 'Changed.') } })
  const same = body()
  await assert.rejects(postMessage(api, same), /Changed/)
  await assert.rejects(postMessage(api, same), /Changed/)
  assert.equal(counts.receipt, 0)
  assert.notEqual(ops[0], ops[1])
})

test('a lost reply takes the answer from the receipt', async () => {
  for (const [result, expected] of [[{ accepted: true, delivery: 'queued' }, 'queued'], [{ accepted: true, delivery: 'submitted' }, 'submitted'],
    [{ code: 'delivery-unconfirmed', draft: false }, 'unconfirmed']]) {
    // The send is still open on the server at the first two reads.
    const { api, ops, counts } = server({ message: lost, receipts: n => n < 3 ? none : receipt(result) })
    const { value, error } = await timed(() => postMessage(api, body()))
    assert.equal(error, undefined)
    assert.equal(value, expected)
    assert.equal(ops.length, 1, 'Tether never sends the message again by itself')
    assert.equal(counts.receipt, 3)
  }
  for (const status of [502, 504]) {
    const { api } = server({ message: () => { throw new ApiError(status, 'Bad gateway') }, receipts: () => receipt({ accepted: true }) })
    assert.equal((await timed(() => postMessage(api, body()))).value, 'submitted')
  }
})

test('a lost Antigravity reply keeps the unknown answer', async () => {
  const { api } = server({ message: lost, receipts: () => receipt({ delivery: 'unknown', error: 'Delivery unknown. Check the Antigravity terminal.', evidence: null }) })
  const { error } = await timed(() => postMessage(api, body()))
  assert.match(error.message, /Delivery unknown/)
})

test('without a receipt the loss is reported, and the same text uses its id again', async () => {
  for (const receipts of [() => none, lost]) {
    const { api, ops } = server({ message: n => n === 1 ? lost() : { accepted: true, replayed: true }, receipts })
    const same = body()
    const { error, ms } = await timed(() => postMessage(api, same))
    assert.equal(apiMod.errorText(error), apiMod.NO_ANSWER)
    assert.ok(ms >= 8000 && ms <= 10000, `${ms} ms`)
    assert.equal(await postMessage(api, { ...same, message: 'Another text' }), 'submitted')
    assert.equal(await postMessage(api, same), 'submitted')
    await postMessage(api, same)
    assert.notEqual(ops[1], ops[0], 'Another text is another send')
    assert.equal(ops[2], ops[0], 'The server can recognise the repeat')
    assert.notEqual(ops[3], ops[0], 'After an answer, the same text is a new message')
  }
})

test('sendMessage waits for the message while the prompt hooks run', async () => {
  const same = body()
  let checking = 0
  const { api, ops } = server({ message: pressed,
    chat: n => ({ thread: 't', state: 'Working', messages: n < 20 ? [{ ...said(same.message), time: new Date(Date.now() - 60000).toISOString() }] : [said(same.message)] }) })
  const { error, ms } = await timed(() => sendMessage(api, same, () => checking++))
  assert.equal(error, undefined)
  assert.ok(ms > 20000, 'It goes on after 10 seconds because the agent works')
  assert.equal(checking, 1)
  assert.equal(ops.length, 1)
})

test('a message in the queue of the agent has arrived', async () => {
  const same = body()
  const { api } = server({ message: pressed, chat: () => ({ thread: 't', state: 'Working', messages: [], queued: [{ text: same.message, time: new Date().toISOString() }] }) })
  assert.equal((await timed(() => sendMessage(api, same))).error, undefined)
})

test('sendMessage says "Delivery unknown" when the chat never shows it', async () => {
  for (const [name, state, thread, low, high] of [['the agent stopped', 'Idle', 't', 10000, 13000], ['a long turn', 'Working', 't', 60000, 63000], ['another chat', 'Working', 'other', 0, 1000]]) {
    const same = body()
    // An equal prompt that waited in the queue before this send is not this one.
    const { api, ops } = server({ message: pressed, chat: () => ({ state, thread, messages: [],
      queued: [{ text: same.message, time: new Date(Date.now() - 120000).toISOString() }] }) })
    const { error, ms } = await timed(() => sendMessage(api, same))
    assert.equal(error?.message, DELIVERY_UNKNOWN, name)
    assert.ok(ms >= low && ms <= high, `${name}: ${ms} ms`)
    assert.equal(ops.length, 1)
  }
})

test('a chat that cannot be read does not end the check early', async () => {
  const same = body()
  const { api } = server({ message: pressed, chat: n => n < 15 ? lost() : { thread: 't', state: 'Idle', messages: [said(same.message)] } })
  assert.equal((await timed(() => sendMessage(api, same))).error, undefined)
})
