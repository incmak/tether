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
const uploadPaths = load('src/uploadPaths.ts')
const shellCommand = load('src/shellCommand.ts', { './terminalText': load('src/terminalText.ts') })
const queueMatch = load('src/queueMatch.ts', { './uploadPaths': uploadPaths, './shellCommand': shellCommand })
const { postMessage, sendMessage, DELIVERY_UNKNOWN } = load('src/delivery.ts', { './api': apiMod,
  './queueMatch': queueMatch, './shellCommand': shellCommand, './uploadPaths': uploadPaths })
const { ApiError } = apiMod

const lost = () => { throw new DOMException('lost', 'NetworkError') }
const pressed = () => { throw new ApiError(503, 'Delivery is unconfirmed.', false, false, 'delivery-unconfirmed') }

/** A server with one handler for each route. `ids` lists the ids of the posted messages, `sends` answers sends=1. */
function server({ message, sends = () => ({ entered: [], enteredSince: 0 }), chat = () => ({ messages: [] }) }) {
  const ids = [], counts = { sends: 0, chat: 0 }
  const api = async (route, body) => {
    if (route === 'message') { ids.push(body.send); return message(ids.length, body) }
    if (route.startsWith('chat?')) return route.includes('sends=1') ? { messages: [], ...sends(++counts.sends, ids) } : chat(++counts.chat)
    throw new Error(route)
  }
  return { api, ids, counts }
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
    const { api, ids } = server({ message: () => ({ accepted: true, delivery }) })
    assert.equal(await postMessage(api, body()), delivery)
    assert.ok(ids[0].length > 0 && ids[0].length <= 64, 'The server keeps ids of up to 64 characters')
  }
})

test('a refusal is thrown at once, and each send has its own id', async () => {
  const { api, ids, counts } = server({ message: () => { throw new ApiError(409, 'Changed.') } })
  const same = body()
  await assert.rejects(postMessage(api, same), /Changed/)
  await assert.rejects(postMessage(api, same), /Changed/)
  assert.equal(counts.sends, 0)
  assert.notEqual(ids[0], ids[1])
})

test('a lost reply asks the server if the send may have reached the agent', async () => {
  const badGateway = status => () => { throw new ApiError(status, 'Bad gateway') }
  for (const message of [lost, badGateway(502), badGateway(504)]) {
    // The send is still open on the server at the first two reads.
    const { api, ids, counts } = server({ message, sends: (n, all) => n < 3 ? { entered: ['other'], enteredSince: 0, sending: true } : { entered: [all[0]], enteredSince: 0 } })
    const { value, error } = await timed(() => postMessage(api, body()))
    assert.equal(error, undefined)
    assert.equal(value, 'unconfirmed')
    assert.equal(ids.length, 1, 'Tether never sends the message again by itself')
    assert.equal(counts.sends, 3)
  }
})

test('a send that never reached the agent is reported as a loss after the check', async () => {
  const { api, ids } = server({ message: lost, sends: () => ({ entered: ['other'], enteredSince: 0 }) })
  const { error, ms } = await timed(() => postMessage(api, body()))
  assert.equal(apiMod.errorText(error), apiMod.NO_ANSWER)
  assert.ok(ms >= 10000 && ms <= 11000, `${ms} ms`)
  assert.equal(ids.length, 1)
})

test('without proof the send counts as one that may have arrived', async () => {
  // The server restarted after the send, so its list starts later.
  const restarted = server({ message: lost, sends: () => ({ entered: [], enteredSince: Date.now() + 1000 }) })
  assert.equal((await timed(() => postMessage(restarted.api, body()))).value, 'unconfirmed')
  // The send is still open at the end of the check.
  const open = server({ message: lost, sends: () => ({ entered: [], enteredSince: 0, sending: true }) })
  assert.equal((await timed(() => postMessage(open.api, body()))).value, 'unconfirmed')
  // The server cannot be asked at all.
  const offline = server({ message: lost, sends: lost })
  assert.equal((await timed(() => postMessage(offline.api, body()))).error?.message, DELIVERY_UNKNOWN)
})

test('sendMessage finds a message whose reply was lost', async () => {
  const same = body()
  const { api, ids } = server({ message: lost, sends: (_, all) => ({ entered: all, enteredSince: 0 }), chat: () => ({ thread: 't', state: 'Working', messages: [said(same.message)] }) })
  assert.equal((await timed(() => sendMessage(api, same))).error, undefined)
  assert.equal(ids.length, 1)
})

test('sendMessage waits for the message while the prompt hooks run', async () => {
  const same = body()
  let checking = 0
  const { api, ids } = server({ message: pressed,
    chat: n => ({ thread: 't', state: 'Working', messages: n < 20 ? [{ ...said(same.message), time: new Date(Date.now() - 60000).toISOString() }] : [said(same.message)] }) })
  const { error, ms } = await timed(() => sendMessage(api, same, () => checking++))
  assert.equal(error, undefined)
  assert.ok(ms > 20000, 'It goes on after 10 seconds because the agent works')
  assert.equal(checking, 1)
  assert.equal(ids.length, 1)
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
    const { api, ids } = server({ message: pressed, chat: () => ({ state, thread, messages: [],
      queued: [{ text: same.message, time: new Date(Date.now() - 120000).toISOString() }] }) })
    const { error, ms } = await timed(() => sendMessage(api, same))
    assert.equal(error?.message, DELIVERY_UNKNOWN, name)
    assert.ok(ms >= low && ms <= high, `${name}: ${ms} ms`)
    assert.equal(ids.length, 1)
  }
})

test('a chat that cannot be read does not end the check early', async () => {
  const same = body()
  const { api } = server({ message: pressed, chat: n => n < 15 ? lost() : { thread: 't', state: 'Idle', messages: [said(same.message)] } })
  assert.equal((await timed(() => sendMessage(api, same))).error, undefined)
})
