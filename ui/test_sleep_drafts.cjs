// B577 with B715's conversation draft keys (src/chatDrafts.ts, src/sleep.ts): text typed in a sleeping tab keeps its
// key through Wake, and the page refuses Sleep for any draft of the pane, as the server's _web_draft does.
const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { test } = require('node:test')
const ts = require('typescript')

const load = (file, deps = {}) => {
  const mod = new module.constructor(file)
  mod.require = name => deps[name] ?? require(name)
  mod._compile(ts.transpileModule(readFileSync(file, 'utf8'), { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
  } }).outputText, file)
  return mod.exports
}
const drafts = load('src/chatDrafts.ts')
const sleep = load('src/sleep.ts', { './chatDrafts': drafts })

const THREAD = '0f8fad5b-d9cb-469f-a165-70867728950e'

test('a sleeping chat and the same chat after Wake share one draft key', () => {
  const asleep = drafts.chatDraftKey('%5', { thread: null, agent: 'shell', writable: false, sleeping: { agent: 'claude', thread: THREAD } })
  const awake = drafts.chatDraftKey('%5', { thread: THREAD, agent: 'claude', writable: true })
  assert.equal(asleep, awake)
  // The sleeping chat wins over another id that the shell pane reports.
  assert.equal(drafts.chatDraftKey('%5', { thread: 'other', agent: 'claude', writable: true, sleeping: { agent: 'claude', thread: THREAD } }), awake)
  // An awake tab without a chat keeps B715's key.
  assert.equal(drafts.chatDraftKey('%5', { thread: null, agent: 'claude', writable: false }), '["%5",null,"claude"]')
})

test('Sleep is refused for a draft of any conversation of the pane, and only that pane', () => {
  const pane = { id: '%5', agent: 'claude', thread: THREAD }
  const key = drafts.chatDraftKey('%5', { thread: THREAD, agent: 'claude', writable: true })
  const refusal = 'Clear or send the draft in Tether first.'
  assert.equal(sleep.localSleepVeto(pane, { [key]: { text: 'half a thought' } }), refusal)
  assert.equal(sleep.localSleepVeto(pane, { '["%5",null,"claude"]': { text: 'before the id' } }), refusal)
  assert.equal(sleep.localSleepVeto(pane, { '%5': { text: 'an old pane-only draft' } }), refusal)
  assert.equal(sleep.localSleepVeto(pane, { [key]: { text: '  \n' } }), null)
  assert.equal(sleep.localSleepVeto(pane, { '["%50","x"]': { text: 'another pane' }, '%50': { text: 'old' } }), null)
})
