// B613: Friday closes only the chats the user heard read back, each in the pane and conversation it saw.
const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { test } = require('node:test')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

function load(file, imports = {}) {
  const source = readFileSync(join(__dirname, 'src', file), 'utf8')
  const { outputText } = ts.transpileModule(source, {
    fileName: file,
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  })
  const exports = {}
  runInNewContext(outputText, { exports, require: name => imports[name] ?? {} }, { filename: file })
  return exports
}

const api = { errorText: error => error.message }
const tabSelection = load('tabSelection.ts', { './api': api })
const { closeChats, UNBOUND_CLOSE } = load('fridayClose.ts', { './api': api, './tabSelection': tabSelection })

const plain = value => JSON.parse(JSON.stringify(value))
const pane = (id, thread, pane_name) => ({ id, thread, pane_name, agent: 'claude', state: 'Idle' })
const title = item => item.pane_name

function server(refuse = {}) {
  const calls = []
  const call = async (path, body, signal, method) => {
    calls.push({ path, body: plain(body), method })
    if (refuse[body.pane]) throw new Error(refuse[body.pane])
    return { closed: body.pane }
  }
  return { call, calls }
}

test('closes each bound chat with the idle-only close route', async () => {
  const agents = [pane('%1', 't1', 'Docs'), pane('%2', 't2', 'API'), pane('%3', 't3', 'Web')]
  const { call, calls } = server()
  const result = await closeChats(call, agents, [['%1', 't1', 'Docs'], ['%2', 't2', 'API']], title)
  assert.deepEqual(plain(result), { ok: true, closed: ['Docs', 'API'], failed: [] })
  assert.deepEqual(calls, [
    { path: 'session', body: { pane: '%1', thread: 't1', if_idle: true }, method: 'DELETE' },
    { path: 'session', body: { pane: '%2', thread: 't2', if_idle: true }, method: 'DELETE' },
  ])
})

test('a chat that changed, is gone, or the server keeps stays open; the others still close', async () => {
  const agents = [pane('%1', 't1', 'Docs'), pane('%2', 'new-thread', 'API'), pane('%4', 't4', 'Notes')]
  const { call, calls } = server({ '%4': 'Notes is working, so it stays open.' })
  const result = await closeChats(call, agents,
    [['%1', 't1', 'Docs'], ['%2', 't2', 'API'], ['%3', 't3', 'Web'], ['%4', 't4', 'Notes']], title)
  assert.deepEqual(plain(result), {
    ok: true, closed: ['Docs'], failed: [
      { chat: 'API', error: 'API changed after I read it back, so it stays open.' },
      { chat: 'Web', error: 'Web changed after I read it back, so it stays open.' },
      { chat: 'Notes', error: 'Notes is working, so it stays open.' },
    ],
  })
  assert.deepEqual(calls.map(item => item.body.pane), ['%1', '%4'])
})

test('a server reason that does not name the chat gets its name', async () => {
  const agents = [pane('%1', 't1', 'Docs')]
  const { call } = server({ '%1': 'This task has helpers. Open its task close dialog.' })
  assert.deepEqual(plain(await closeChats(call, agents, [['%1', 't1', 'Docs']], title)),
    { error: 'Docs stayed open. This task has helpers. Open its task close dialog.' })
})

test('nothing closed is an error, and a call without the bound chats closes nothing', async () => {
  const agents = [pane('%1', 't1', 'Docs')]
  const { call, calls } = server({ '%1': 'Docs needs you, so it stays open.' })
  assert.deepEqual(plain(await closeChats(call, agents, [['%1', 't1', 'Docs']], title)),
    { error: 'Docs needs you, so it stays open.' })
  calls.length = 0
  for (const targets of [undefined, [], 'Docs', [['%1', 't1']], [['%1', '', 'Docs']], [['%1', 't1', 'Docs', 'x']], [[1, 't1', 'Docs']]]) {
    assert.deepEqual(plain(await closeChats(call, agents, targets, title)), { error: UNBOUND_CLOSE })
  }
  assert.equal(calls.length, 0)
})

test('the tab close route keeps its old body without ifIdle', async () => {
  const { call, calls } = server()
  await tabSelection.closeTab(call, { id: '%1', thread: null })
  assert.deepEqual(calls, [{ path: 'session', body: { pane: '%1', thread: null }, method: 'DELETE' }])
})
