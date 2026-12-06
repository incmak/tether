// Friday's thinking chat tools (B347): request bodies, the server grant, short and full reads, the reply watch, ask once.
const fs = require('fs'), path = require('path'), Module = require('module'), ts = require('typescript'), assert = require('assert')
Module._extensions['.ts'] = (mod, file) => mod._compile(ts.transpileModule(fs.readFileSync(file, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, esModuleInterop: true, jsx: ts.JsxEmit.ReactJSX } }).outputText, file)
const think = require(path.resolve(__dirname, 'src/fridayThink.ts'))
const { setup } = require('./test_friday_start.cjs')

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
  // Same fence rules as the server: tildes count, a longer outer fence keeps nested code, other blocks stay.
  assert.strictEqual(think.withoutSpeak('Text.\n\n~~~tether-speak\nShort.\n~~~\n'), 'Text.')
  assert.strictEqual(think.withoutSpeak('Before.\n```tether-speak\nShort.\n```\nAfter.'), 'Before.\nAfter.')
  const nested = 'Use this:\n\n````markdown\n```js\nrun()\n```\n````'
  assert.strictEqual(think.withoutSpeak(nested + SPEAK), nested)
  assert.strictEqual(think.withoutSpeak('```js\nconst a = 1\n```'), '```js\nconst a = 1\n```')
  assert.strictEqual(think.withoutSpeak('Text.\r\n\r\n~~~tether-speak\r\nShort.\r\n~~~\r\n'), 'Text.', 'CRLF replies lose the voice block too')

  // think_start: topic and first words are required; the named chat is optional.
  const calls = []
  const watched = [], watchedFrom = []
  let api = async (url, body) => { calls.push({ url, body }); return { id: 'T3', state: 'starting', chat: '%9' } }
  assert.ok((await think.thinkStart(api, { topic: ' ', first: 'x' }, id => watched.push(id))).error)
  assert.deepStrictEqual(await think.thinkStart(api, { topic: 'Review', first: 'Shorter.' }, () => undefined),
    { error: 'Friday did not approve this message.' })
  assert.strictEqual(calls.length, 0)
  const context = { chat: 'API Server', chat_pane: '%42', chat_thread: 'docs-thread' }
  const started = await think.thinkStart(api, { topic: ' Weekly review ', first: ' Shorter. ', ...context, ticket: 'start-ticket' }, id => watched.push(id))
  assert.deepStrictEqual(calls.pop(), { url: 'friday-think/start', body: { title: 'Weekly review', first: ' Shorter. ', ...context, ticket: 'start-ticket' } })
  assert.strictEqual(started.ok, true)
  assert.deepStrictEqual(watched, ['T3'])
  await think.thinkStart(api, { topic: 'A', first: 'B', ticket: 'other-ticket' }, () => undefined)
  assert.deepStrictEqual(calls.pop().body, { title: 'A', first: 'B', ticket: 'other-ticket' })

  // think_say: without the server's grant (id, pane, thread) nothing is sent.
  assert.deepStrictEqual(await think.thinkSay(api, { text: 'hi' }, () => undefined), { error: 'No thinking chat is open.' })
  assert.deepStrictEqual(await think.thinkSay(api, { id: 'T1', pane: '%5', thread: 'th', text: 'hi' }, () => undefined),
    { error: 'Friday did not approve this message.' })
  assert.strictEqual(calls.length, 0)
  api = async (url, body) => { calls.push({ url, body }); return { id: 'T1', n: 2, state: 'thinking' } }
  const said = await think.thinkSay(api, { id: 'T1', pane: '%5', thread: 'th', text: ' Keep rollout for later. ', skill: '/grilling', ticket: 'say-ticket' }, (id, from) => { watched.push(id); watchedFrom.push([id, from]) })
  assert.deepStrictEqual(calls.pop(), { url: 'friday-think/say', body: { id: 'T1', pane: '%5', thread: 'th', text: ' Keep rollout for later. ', skill: '/grilling', ticket: 'say-ticket' } })
  assert.strictEqual(said.ok, true)
  assert.strictEqual(watched.at(-1), 'T1')
  assert.deepStrictEqual(watchedFrom.at(-1), ['T1', 2], 'the watch starts at the turn just sent')
  api = async () => { throw new Error('The thinking chat closed.') }
  assert.deepStrictEqual(await think.thinkSay(api, { id: 'T1', pane: '%5', thread: 'th', text: 'x', ticket: 'other-say-ticket' }, () => undefined), { error: 'The thinking chat closed.' })

  // think_close: closes exactly the chat the server resolved, never whichever chat is open now.
  let list = { open: 'T2', chats: [chat({ id: 'T2', chat: { pane: '%7', thread: 'other', name: 'x' } })] }
  api = async (url, body) => { calls.push({ url, body }); return url === 'friday-think' ? list : { ok: true } }
  assert.deepStrictEqual(await think.thinkClose(api, { id: 'T1', pane: '%5', thread: 'th' }), { ok: true })
  assert.deepStrictEqual(calls.pop(), { url: 'friday-think/close', body: { id: 'T1', pane: '%5', thread: 'th' } })
  assert.strictEqual(calls.length, 0, 'no list read decides the target')
  assert.deepStrictEqual(await think.thinkClose(api, {}), { error: 'No thinking chat is open.' })
  assert.strictEqual(calls.length, 0)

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

    // Two turns that both land between polls are both spoken, in order; earlier turns are not.
    spoken.length = 0
    const two = [turn(1, 'Old.', { short: 'Old.' }), turn(2, 'A.', { short: 'Second.', short_cut: false }), turn(3, 'B.', { short: 'Third.', short_cut: false })]
    api = async () => ({ open: 'T5', chats: [chat({ id: 'T5', turns: two })] })
    think.createThinkWatch(api, text => spoken.push(text)).start('T5', 2)
    await settle()
    assert.deepStrictEqual(spoken, ['Claude: Second.', 'Claude: Third.'])

    // A second watch on the same chat keeps the earlier unread turn: turn 2's reply lands after turn 3 is sent.
    spoken.length = 0
    const restart = think.createThinkWatch(async () => ({ open: 'T8', chats: [chat({ id: 'T8', turns: [
      turn(1, 'Old.', { short: 'Old.' }), turn(2, 'A.', { short: 'Two.', short_cut: false }), turn(3, 'B.', { short: 'Three.', short_cut: false })] })] }), text => spoken.push(text))
    restart.start('T8', 2)
    restart.start('T8', 3)
    await settle()
    assert.deepStrictEqual(spoken, ['Claude: Two.', 'Claude: Three.'])

    // A failed read retries; it does not end the watch.
    spoken.length = 0
    let reads = 0
    api = async () => { if (++reads < 3) throw new Error('offline'); return { open: 'T6', chats: [chat({ id: 'T6', turns: [turn(1, 'R.', { short: 'Back.', short_cut: false })] })] } }
    think.createThinkWatch(api, text => spoken.push(text)).start('T6')
    await settle()
    assert.deepStrictEqual(spoken, ['Claude: Back.'])

    // Closed is final: a spoken reply is not repeated and a late one is not spoken.
    spoken.length = 0
    let step = 0
    const closing = think.createThinkWatch(async () => (++step === 1
      ? { open: 'T7', chats: [chat({ id: 'T7', state: 'thinking', turns: [turn(1, 'R.', { short: 'One.', short_cut: false }), turn(2, null)] })] }
      : { open: null, chats: [chat({ id: 'T7', state: 'closed', turns: [turn(1, 'R.', { short: 'One.', short_cut: false }), turn(2, 'L.', { short: 'Late.' })] })] }), text => spoken.push(text))
    closing.start('T7')
    await settle()
    assert.deepStrictEqual(spoken, ['Claude: One.'])
    closing.start('T7')
    await settle()
    assert.deepStrictEqual(spoken, ['Claude: One.'])
    spoken.length = 0

    // A failed chat says why; clear() stops a watch before it speaks.
    api = async () => ({ open: null, chats: [chat({ state: 'failed', error: 'Claude did not start.', turns: [turn(1, null)] })] })
    const failing = think.createThinkWatch(api, text => spoken.push(text))
    failing.start('T1')
    await settle()
    assert.strictEqual(spoken.at(-1), 'The thinking chat about Weekly review stopped. Claude did not start.')
    const cleared = think.createThinkWatch(async () => { throw new Error('never') }, text => spoken.push(text))
    cleared.start('T1'); cleared.clear()
    await settle()
    assert.strictEqual(spoken.length, 1)
  } finally { restore() }

  // A is spoken before its receipt reaches the server. B's first watch is lost, then sent again before C.
  const restoreWatchTimers = fastTimers()
  const spoken = [], starts = []
  let savedTurns = [turn(1, 'A.', { short: 'A.', short_cut: false })]
  const watch = think.createThinkWatch(async () => ({ open: 'T1', chats: [chat({ turns: savedTurns })] }), text => spoken.push(text))
  const start = (id, n) => { starts.push([id, n]); watch.start(id, n) }
  const friday = setup({ onThinkWatch: start })
  const message = d => friday.serverMessage({ t: 'think_watch', d })
  const receipts = () => friday.sent.filter(({ t }) => t === 'think_watch_started')
  const watchA = { id: 'T1', n: 1 }, watchB = { id: 'T1', n: 2 }
  const receiptA = { t: 'think_watch_started', d: watchA }
  const receiptB = { t: 'think_watch_started', d: watchB }
  try {
    await friday.agent.open()
    friday.channel({ readyState: 'open' })
    for (const invalid of [undefined, { n: 2 }, { id: '', n: 2 }, { id: 'T1', n: 0 },
      { id: 'T1', n: '2' }, { id: 'T1', n: Number.MAX_SAFE_INTEGER + 1 }]) message(invalid)
    assert.deepStrictEqual(starts, [])
    assert.deepStrictEqual(receipts(), [])

    message(watchA)
    assert.deepStrictEqual(receipts(), [receiptA])
    await new Promise(setImmediate)
    assert.deepStrictEqual(starts, [['T1', 1]])
    assert.deepStrictEqual(spoken, ['Claude: A.'])

    start('T1', 1)
    await new Promise(setImmediate)
    assert.deepStrictEqual(spoken, ['Claude: A.'], 'the browser watch cannot speak A again')

    friday.channel({ readyState: 'closed' })
    message(watchA)
    assert.deepStrictEqual(receipts(), [receiptA])
    friday.channel({ readyState: 'open' })
    message(watchA)
    assert.deepStrictEqual(receipts(), [receiptA, receiptA])
    await new Promise(setImmediate)
    assert.deepStrictEqual(spoken, ['Claude: A.'])

    savedTurns = [...savedTurns, turn(2, 'B.', { short: 'B.', short_cut: false }), turn(3, 'C.', { short: 'C.', short_cut: false })]
    message(watchB)
    message(watchB)
    const sayC = await think.thinkSay(async () => ({ id: 'T1', n: 3, state: 'thinking' }),
      { id: 'T1', pane: '%5', thread: 'th', text: 'C', ticket: 'c-ticket' }, start)
    assert.strictEqual(sayC.ok, true)
    await new Promise(setImmediate)
    assert.deepStrictEqual(spoken, ['Claude: A.', 'Claude: B.', 'Claude: C.'])

    friday.agent.close()
    message({ id: 'T1', n: 4 })
    assert.deepStrictEqual(starts, [['T1', 1], ['T1', 1], ['T1', 1], ['T1', 1], ['T1', 2], ['T1', 2], ['T1', 3]])
    assert.deepStrictEqual(receipts(), [receiptA, receiptA, receiptB, receiptB])
  } finally {
    friday.agent.close()
    watch.clear()
    restoreWatchTimers()
  }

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
