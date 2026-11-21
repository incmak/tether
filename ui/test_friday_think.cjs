// Friday's thinking chat tools (B347): request bodies, the server grant, short and full reads, the reply watch, ask once.
const fs = require('fs'), path = require('path'), Module = require('module'), ts = require('typescript'), assert = require('assert')
Module._extensions['.ts'] = (mod, file) => mod._compile(ts.transpileModule(fs.readFileSync(file, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, esModuleInterop: true, jsx: ts.JsxEmit.ReactJSX } }).outputText, file)
const think = require(path.resolve(__dirname, 'src/fridayThink.ts'))

const SPEAK = '\n\n```tether-speak\nShort form.\n```\n'
const chat = (over = {}) => ({ id: 'T1', title: 'Weekly review', state: 'ready', error: null, folder: '/srv/user/T1', context: null,
  started: 1, updated: 2, closed_at: null, chat: { pane: '%5', thread: 'th', name: 'Think' }, asked_close: false, turns: [], ...over })
const turn = (n, reply, over = {}) => ({ n, said: 'x', skill: null, at: 1, reply, short: reply && 'Start with decisions.', short_cut: true, replied_at: reply && 2, ...over })

// Run timers at once, in order, so the watch's 3 s polls take no real time.
const realTimeout = global.setTimeout, realClear = global.clearTimeout
function fastTimers() {
  const live = new Set()
  global.setTimeout = (fn, ms) => { const id = { ms }; live.add(id); if (ms < 60000) Promise.resolve().then(() => { if (live.delete(id)) fn() }); return id }
  global.clearTimeout = id => live.delete(id)
  return () => { global.setTimeout = realTimeout; global.clearTimeout = realClear }
}
const settle = () => new Promise(resolve => realTimeout(resolve, 20))

;(async () => {
  // The voice block is for speech only: the page and "read all" leave it out.
  assert.strictEqual(think.withoutSpeak('## Plan\n\nDo A.' + SPEAK), '## Plan\n\nDo A.')
  assert.strictEqual(think.withoutSpeak('No block here.'), 'No block here.')
  assert.strictEqual(think.withoutSpeak('```tether-speak\nnot at the end\n```\nmore'), '```tether-speak\nnot at the end\n```\nmore')

  // think_start: topic and first words are required; the named chat is optional.
  const calls = []
  const watched = []
  let api = async (url, body) => { calls.push({ url, body }); return { id: 'T3', state: 'starting', chat: '%9' } }
  assert.ok((await think.thinkStart(api, { topic: ' ', first: 'x' }, id => watched.push(id))).error)
  const started = await think.thinkStart(api, { topic: ' Weekly review ', first: ' Shorter. ', chat: 'API Server' }, id => watched.push(id))
  assert.deepStrictEqual(calls.pop(), { url: 'friday-think/start', body: { title: 'Weekly review', first: 'Shorter.', chat: 'API Server' } })
  assert.strictEqual(started.ok, true)
  assert.deepStrictEqual(watched, ['T3'])
  await think.thinkStart(api, { topic: 'A', first: 'B' }, () => undefined)
  assert.deepStrictEqual(calls.pop().body, { title: 'A', first: 'B' })

  // think_say: without the server's grant (id, pane, thread) nothing is sent.
  assert.deepStrictEqual(await think.thinkSay(api, { text: 'hi' }, () => undefined), { error: 'No thinking chat is open.' })
  assert.strictEqual(calls.length, 0)
  api = async (url, body) => { calls.push({ url, body }); return { id: 'T1', n: 2, state: 'thinking' } }
  const said = await think.thinkSay(api, { id: 'T1', pane: '%5', thread: 'th', text: ' Keep rollout for later. ', skill: 'grilling' }, id => watched.push(id))
  assert.deepStrictEqual(calls.pop(), { url: 'friday-think/say', body: { id: 'T1', pane: '%5', thread: 'th', text: 'Keep rollout for later.', skill: 'grilling' } })
  assert.strictEqual(said.ok, true)
  assert.strictEqual(watched.at(-1), 'T1')
  api = async () => { throw new Error('The thinking chat closed.') }
  assert.deepStrictEqual(await think.thinkSay(api, { id: 'T1', pane: '%5', thread: 'th', text: 'x' }, () => undefined), { error: 'The thinking chat closed.' })

  // think_close: closes the open chat with its identity.
  let list = { open: 'T1', chats: [chat()] }
  api = async (url, body) => { calls.push({ url, body }); return url === 'friday-think' ? list : { ok: true } }
  assert.deepStrictEqual(await think.thinkClose(api), { ok: true, topic: 'Weekly review' })
  assert.deepStrictEqual(calls.pop(), { url: 'friday-think/close', body: { id: 'T1', pane: '%5', thread: 'th' } })
  list = { open: null, chats: [] }
  assert.deepStrictEqual(await think.thinkClose(api), { error: 'No thinking chat is open.' })

  // think_read: the short form, or all of it without the voice block.
  list = { open: 'T1', chats: [chat({ turns: [turn(1, 'First full reply.' + SPEAK), turn(2, null)] , state: 'thinking' })] }
  const short = await think.thinkRead(api, { which: 'short' })
  assert.deepStrictEqual([short.turn, short.text, short.cut], [1, 'Start with decisions.', true])
  const all = await think.thinkRead(api, { which: 'all' })
  assert.ok(all.text.includes('First full reply.') && !all.text.includes('Short form'), all.text)
  list = { open: 'T1', chats: [chat({ state: 'thinking', turns: [turn(1, null)] })] }
  assert.strictEqual((await think.thinkRead(api, { which: 'all' })).text, 'Claude is still thinking.')

  // The watch speaks a finished reply once, with the hint when the short form is cut.
  const restore = fastTimers()
  try {
    const spoken = []
    let polls = 0
    api = async () => { polls++; return { open: 'T1', chats: [polls < 3 ? chat({ state: 'thinking', turns: [turn(1, null)] }) : chat({ turns: [turn(1, 'Done.')] })] } }
    const watch = think.createThinkWatch(api, text => spoken.push(text))
    watch.start('T1')
    await settle()
    assert.deepStrictEqual(spoken, ['Claude: Start with decisions. Say read all of it for the rest.'])
    watch.start('T1')
    await settle()
    assert.strictEqual(spoken.length, 1, 'the same reply is not spoken twice')

    // A failed chat says why; clear() stops a watch before it speaks.
    api = async () => ({ open: null, chats: [chat({ state: 'failed', error: 'Claude did not start.', turns: [turn(1, null)] })] })
    const failing = think.createThinkWatch(api, text => spoken.push(text))
    failing.start('T1')
    await settle()
    assert.strictEqual(spoken.at(-1), 'The thinking chat about Weekly review stopped. Claude did not start.')
    const cleared = think.createThinkWatch(async () => { throw new Error('never') }, text => spoken.push(text))
    cleared.start('T1'); cleared.clear()
    await settle()
    assert.strictEqual(spoken.length, 2)
  } finally { restore() }

  // Ask once to close: only for an open chat the server has not asked about.
  const asked = []
  let ask = true
  api = async (url, body) => { if (url === 'friday-think/asked') { asked.push(body); return { ask_close: ask } } return list }
  list = { open: 'T1', chats: [chat()] }
  assert.strictEqual((await think.askToClose(api)).id, 'T1')
  assert.deepStrictEqual(asked, [{ id: 'T1' }])
  ask = false
  assert.strictEqual(await think.askToClose(api), null)
  list = { open: 'T1', chats: [chat({ asked_close: true })] }
  assert.strictEqual(await think.askToClose(api), null)
  assert.strictEqual(asked.length, 2)
  list = { open: null, chats: [] }
  assert.strictEqual(await think.askToClose(api), null)
  assert.strictEqual(await think.askToClose(async () => { throw new Error('down') }), null)
  console.log('friday think ok')
})().catch(error => { console.error(error); process.exit(1) })
