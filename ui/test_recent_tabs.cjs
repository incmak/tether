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
const { RECENT_MAX, dismissRecent, dropClosed, paneOrderNumber, recordRecent, removeRecent, reorderRecent, shownRecent, syncRecentOrder, undismissRecent } = load('recentTabs', { './tabArchive': load('tabArchive') })

const list = ['a', 'gone', 'b']
const live = new Set(['a', 'b', 'c'])
assert.deepEqual([...recordRecent(list, 'c')], ['c', 'a', 'gone', 'b'], 'new id first, saved ids stay')
assert.equal(recordRecent(list, 'b'), list, 'reopening a listed id preserves the list and its reference')
assert.deepEqual([...removeRecent(list, 'a')], ['gone', 'b'])
assert.deepEqual([...removeRecent(list, 'absent')], list)
assert.deepEqual([...removeRecent(['a', 'a'], 'a')], [])
assert.deepEqual([...dismissRecent(['b', 'other', 'a'], 'b')], ['other', 'a', 'b'], 'dismiss keeps other ids and appends id once')
assert.deepEqual([...undismissRecent(['a', 'b'], 'a')], ['b'], 'undismiss removes id')
const stableDismissed = ['a']
assert.equal(undismissRecent(stableDismissed, 'b'), stableDismissed, 'undismiss returns same reference when unchanged')
assert.deepEqual([...dropClosed(list, live)], ['a', 'b'], 'the first look drops every closed tab')
assert.deepEqual([...dropClosed(list, live, new Set(['a', 'gone']))], ['a', 'b'], 'a tab this window saw close is dropped')
assert.equal(dropClosed(list, live, new Set(['a', 'b'])), list, 'a tab this window never knew stays')
assert.equal(RECENT_MAX, 30)
assert.equal(paneOrderNumber('%2108'), 2108)
assert.equal(paneOrderNumber('other'), -1)
assert.deepEqual([...recordRecent([], 'first')], ['first'])

const pane = (id, extra = {}) => ({ id, dir: '/fixture', thread: id, ...extra })
const openPanes = [pane('%10'), pane('%25'), pane('%3'), pane('%99', { task: '%10' })]
assert.deepEqual([...syncRecentOrder([], openPanes)], ['%25', '%10', '%3'], 'initial sync sorts open non-task panes by last-opened descending')
const seeded = ['%25', '%10', '%3']
assert.equal(syncRecentOrder(seeded, openPanes), seeded, 'sync returns same reference when unchanged')
assert.deepEqual([...syncRecentOrder(seeded, [...openPanes, pane('%40')])], ['%40', '%25', '%10', '%3'], 'new pane prepends without shifting existing order')
assert.deepEqual([...syncRecentOrder(seeded, openPanes, ['%10'])], ['%25', '%3'], 'sync drops dismissed panes')
// B1994: windows that know different tabs share one list. It must settle, whichever window looks first.
for (const views of [[[1, 2, 3], [1, 2]], [[1, 2], [1, 2, 3]], [[1, 2, 4], [1, 3, 5], [6]]]) {
  const windows = views.map(ids => ({ panes: ids.map(id => pane('%' + id)), known: undefined }))
  let shared = [], writes = 0
  for (let round = 0; round < 50; round++) for (const window of windows) {
    const now = new Set(window.panes.map(item => item.id))
    const next = syncRecentOrder(dropClosed(shared, now, window.known), window.panes)
    window.known = now
    if (next !== shared) { shared = next; writes++ }
  }
  assert.deepEqual([...shared].sort(), [...new Set(views.flat())].sort().map(id => '%' + id), 'every tab of every window is saved')
  assert.ok(writes <= 2 * windows.length, 'the windows stop writing, got ' + writes)
}
assert.deepEqual([...reorderRecent(['%25', '%10', '%3'], ['%3', '%25', '%10'])], ['%3', '%25', '%10'], 'reorder commits drag order')

const panes = [pane('a'), pane('b'), pane('c'), pane('d'), pane('child', { task: 'b' })]
const archived = { a: { dir: '/fixture', thread: 'a' }, c: { dir: '/fixture', thread: 'old' } }
const saved = ['c', 'gone', 'a', 'b', 'c', 'a']
const shown = (selected, dismissed = []) => Array.from(shownRecent(saved, panes, archived, selected, dismissed), item => item.id)
assert.deepEqual(shown('b'), ['c', 'b', 'd'], 'skip archived, gone and child task panes; include all other open panes after recent list')
assert.deepEqual(shown('a'), ['c', 'a', 'b', 'd'], 'keep the selected archived pane once')
assert.deepEqual(shown('b', ['d', 'c']), ['b'], 'dismissed panes stay out of recent even when open')
assert.deepEqual(shown('b', ['b', 'd']), ['c', 'b'], 'selected pane stays visible in recent even if dismissed')
assert.deepEqual(Array.from(shownRecent(['gone'], panes, archived, undefined), item => item.id), ['b', 'c', 'd'], 'all open non-archived panes show even when saved list has only gone ids')
console.log('recent tabs helpers ok')
