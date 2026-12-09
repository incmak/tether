// Run from ui/: node test_waiting_on.cjs
// What a tab waits on (B1244): started tabs from the start record, and its watches.
const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

function load(name, dependencies = {}) {
  const code = ts.transpileModule(readFileSync(`src/${name}.ts`, 'utf8'), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
  }).outputText
  const exports = {}
  runInNewContext(code, { exports, require: name => { assert.ok(name in dependencies, name); return dependencies[name] } })
  return exports
}
const { waitingBadge, waitingOn, waitingIndex, waitingSummary, watchStateLabel } = load('waitingOn', { './helperTabs': load('helperTabs') })
const tab = (id, more = {}) => ({ id, tmux_session: '$1', dir: '/w', thread: `t${id}`, state: 'Idle', agent: 'claude', ...more })
const ids = found => found ? Array.from(found.tabs, item => `${item.pane.id}:${item.state}`) : null

const opener = tab('%1')
// A tab started with --owner self or as a helper: both carry `parent` from the start record.
assert.deepEqual(ids(waitingOn(opener, [opener, tab('%2', { parent: '%1', state: 'Working' })])), ['%2:working'])
assert.deepEqual(ids(waitingOn(opener, [tab('%2', { parent: '%1', state: 'Approval' })])), ['%2:needs'])
assert.deepEqual(ids(waitingOn(opener, [tab('%2', { parent: '%1', ask: { next: 'Pick one' } })])), ['%2:needs'])
assert.deepEqual(ids(waitingOn(opener, [tab('%2', { parent: '%1', state: 'Stopped' })])), ['%2:stopped'])
// Another tab's child does not count.
assert.equal(waitingOn(opener, [tab('%2', { parent: '%9', state: 'Working' })]), null)
// A calm tab counts until its last finished turn reached the opener.
assert.deepEqual(ids(waitingOn(opener, [tab('%2', { parent: '%1', finished: 100 })])), ['%2:idle'])
assert.deepEqual(ids(waitingOn(opener, [tab('%2', { parent: '%1', finished: 100, reported: 90 })])), ['%2:idle'])
assert.equal(waitingOn(opener, [tab('%2', { parent: '%1', finished: 100, reported: 100 })]), null)
assert.deepEqual(ids(waitingOn(opener, [tab('%2', { parent: '%1', finished: 100, sleeping: { agent: 'claude' } })])), ['%2:asleep'])
// No finished turn seen (a new or restarted backend): a calm tab does not count.
assert.equal(waitingOn(opener, [tab('%2', { parent: '%1' })]), null)
// A reported tab that works again counts again.
assert.deepEqual(ids(waitingOn(opener, [tab('%2', { parent: '%1', finished: 100, reported: 100, state: 'Working' })])), ['%2:working'])
// A Done tab and a calm linked reviewer do not count; a working reviewer does.
assert.equal(waitingOn(opener, [tab('%2', { parent: '%1', finished: 100, done: true })]), null)
const worker = tab('%1', { reviewers: ['%3'] })
assert.equal(waitingOn(worker, [tab('%3', { parent: '%1', finished: 100 })]), null)
assert.deepEqual(ids(waitingOn(worker, [tab('%3', { parent: '%1', state: 'Working' })])), ['%3:working'])
// Watches come from the listing.
const watch = { id: 'W4', name: 'coord-stalls', state: 'running', last_event_at: null }
const watching = waitingOn(tab('%1', { watches: [watch] }), [])
assert.deepEqual(watching.watches, [watch])
assert.equal(waitingSummary(watching), 'Waiting on 1 watch')
assert.equal(waitingSummary({ tabs: [{}, {}], watches: [watch, watch] }), 'Waiting on 2 tabs and 2 watches')
assert.equal(waitingSummary({ tabs: [{}], watches: [] }), 'Waiting on 1 tab')
assert.equal(watchStateLabel({ ...watch, state: 'failed' }), 'Stopped after repeated crashes')
assert.equal(watchStateLabel(watch), '')
// The index has the same answer for each tab, in one pass.
const panes = [tab('%1', { watches: [watch] }), tab('%2', { parent: '%1', state: 'Working' }), tab('%3', { parent: '%2', finished: 5 }), tab('%4')]
const index = waitingIndex(panes)
assert.deepEqual([...index.keys()].sort(), ['%1', '%2'])
assert.deepEqual(ids(index.get('%1')), ['%2:working'])
assert.deepEqual(ids(index.get('%2')), ['%3:idle'])
// The composer badge (B1248): one count, a mark that shows without opening it, and a full accessible name
// that starts with the visible text, "3 waiting" (B1264, WCAG 2.5.3).
const plain = waitingBadge({ tabs: [{ state: 'working' }], watches: [watch, watch] })
assert.deepEqual([plain.total, plain.mark, plain.label], [3, null, '3 waiting: 1 tab, 2 watches'])
const needy = waitingBadge({ tabs: [{ state: 'needs' }, { state: 'stopped' }, { state: 'needs' }], watches: [] })
assert.deepEqual([needy.total, needy.mark, needy.label], [3, 'needs', '3 waiting: 3 tabs. 2 need you, 1 stopped'])
const crashed = waitingBadge({ tabs: [], watches: [{ ...watch, state: 'failed' }] })
assert.deepEqual([crashed.total, crashed.mark, crashed.label], [1, 'stopped', '1 waiting: 1 watch. 1 stopped'])
assert.equal(waitingBadge({ tabs: [{ state: 'needs' }], watches: [] }).label, '1 waiting: 1 tab. 1 needs you')
assert.equal(waitingBadge({ tabs: [{ state: 'idle' }, { state: 'asleep' }], watches: [{ ...watch, state: 'backoff' }] }).mark, null)
console.log('waiting on: ok')
