const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

function load(name, deps = {}) {
  const exports = {}
  runInNewContext(ts.transpileModule(readFileSync(path.join(__dirname, 'src', name + '.ts'), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText, { exports, require: source => deps[source] })
  return exports
}
const { RECENT_MAX, recordRecent, removeRecent, shownRecent } = load('recentTabs', { './tabArchive': load('tabArchive') })

const list = ['a', 'gone', 'b']
const live = new Set(['a', 'b', 'c'])
assert.deepEqual([...recordRecent(list, 'c', live)], ['c', 'a', 'b'], 'new id first, gone id dropped')
assert.equal(recordRecent(list, 'b', live), list, 'reopening a listed id preserves the list and its reference')
assert.deepEqual([...removeRecent(list, 'a')], ['gone', 'b'])
assert.deepEqual([...removeRecent(list, 'absent')], list)
assert.deepEqual([...removeRecent(['a', 'a'], 'a')], [])
assert.equal(RECENT_MAX, 30)
const full = Array.from({ length: RECENT_MAX }, (_, index) => String(index))
assert.deepEqual([...recordRecent(full, 'new', new Set(full))], ['new', ...full.slice(0, -1)])
assert.deepEqual([...recordRecent([], 'first', new Set(['first']))], ['first'])

const pane = id => ({ id, dir: '/fixture', thread: id })
const panes = ['a', 'b', 'c'].map(pane)
const archived = { a: { dir: '/fixture', thread: 'a' }, c: { dir: '/fixture', thread: 'old' } }
const saved = ['c', 'gone', 'a', 'b', 'c', 'a']
const shown = selected => Array.from(shownRecent(saved, panes, archived, selected), item => item.id)
assert.deepEqual(shown('b'), ['c', 'b'], 'skip archived and gone panes, retain a reused id and de-duplicate')
assert.deepEqual(shown('a'), ['c', 'a', 'b'], 'keep the selected archived pane once')
assert.deepEqual([...shownRecent(['gone'], panes, {}, undefined)], [])
console.log('recent tabs helpers ok')
