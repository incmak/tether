// B1211: a saved layout finds its tabs again. A chat's thread finds it first, in any pane; a reused pane id counts only
// when no pane has the thread and its folder and agent match; closed tabs drop out; the layout moves to a live session when its own is gone.
const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')
const compilerOptions = { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS }
const transpile = code => ts.transpileModule(code, { compilerOptions }).outputText
function load(file, modules = {}) {
  const exports = {}
  runInNewContext(transpile(readFileSync(file, 'utf8')), { exports, require: name => modules[name] ?? {} })
  return exports
}
const search = load('src/search.ts')
const sidebar = { paneTitle: pane => pane.pane_name || pane.agent_name || 'Claude' }
const saved = load('src/savedLayouts.ts', { './search': search, './Sidebar': sidebar, react: {} })
const { tabsOf, resolveSaved, suggestName, clashOf, tabNames, layoutScore, cleanName } = saved
const plain = value => JSON.parse(JSON.stringify(value))

const pane = (id, session, name, dir = '/srv/a', thread = `t${id.slice(1)}`) => ({ id, tmux_session: session, label: `${session} label`, pane_name: name, dir, thread, agent: 'claude' })
const live = [pane('%1', '$1', 'Alpha'), pane('%2', '$1', 'Beta'), pane('%3', '$2', 'Gamma')]
const snap = { desk: '$1', selected: '%2', count: 3, stack: false, panes: ['%1', '%2', '%3'], focus: 1, guests: ['%3'], cols: { 3: [0.3, 0.6] },
  panels: { cols: [{ id: 'c1', items: [{ id: 'p1', kind: 'chat', pane: '%2' }, { id: 'p2', kind: 'shell' }] }] } }
const layout = (over = {}) => ({ id: 'abcdefabcdef', name: 'Trio', snap, tabs: tabsOf(snap, live), created: 1, updated: 1, used: 1, ...over })

// Saved tabs carry what finds them again.
assert.deepEqual(plain(tabsOf(snap, live)[2]), { pane: '%3', name: 'Gamma', dir: '/srv/a', thread: 't3', session: '$2', agent: 'claude' })
assert.deepEqual(plain(tabsOf({ ...snap, panes: ['%9'] }, live)), [{ pane: '%9', name: '', dir: '', thread: null, session: '', agent: '' }])

// All tabs open: the layout comes back as saved.
let result = resolveSaved(layout(), live)
assert.deepEqual(plain(result.snap), plain(snap))
assert.equal(result.missing.length, 0)

// A tmux restart: %1 now belongs to another folder, and Alpha's chat runs in %7. %3 is closed.
const restarted = [pane('%1', '$1', 'Other', '/srv/other', 'tX'), pane('%2', '$1', 'Beta'), pane('%7', '$1', 'Alpha', '/srv/a', 't1')]
result = resolveSaved(layout(), restarted)
assert.deepEqual(plain(result.snap.panes), ['%7', '%2'])
assert.equal(result.snap.count, 2)
assert.equal(result.snap.selected, '%2')
assert.equal(result.snap.focus, 1)
assert.deepEqual(plain(result.snap.guests), [])
assert.deepEqual(plain(result.missing.map(tab => tab.name)), ['Gamma'])
// The side chat of Beta stays on Beta; a panel item without a pane stays as it is.
assert.deepEqual(plain(result.snap.panels.cols[0].items), [{ id: 'p1', kind: 'chat', pane: '%2' }, { id: 'p2', kind: 'shell' }])

// A tmux restart in the same folder: %1 is reused by another chat, and Alpha's chat runs in %7. The thread wins.
result = resolveSaved(layout(), [pane('%1', '$1', 'Other', '/srv/a', 'tX'), pane('%2', '$1', 'Beta'), pane('%7', '$1', 'Alpha', '/srv/a', 't1')])
assert.deepEqual(plain(result.snap.panes), ['%7', '%2'])
assert.deepEqual(plain(tabNames(layout(), [pane('%1', '$1', 'Other', '/srv/a', 'tX'), pane('%7', '$1', 'Alpha', '/srv/a', 't1')]).map(tab => tab.name)), ['Alpha', 'Beta', 'Gamma'])
// A chat cleared since the save: no pane has its thread, so its old pane in the same folder and agent keeps it.
result = resolveSaved(layout(), [pane('%1', '$1', 'Alpha'), pane('%2', '$1', 'Beta', '/srv/a', 'tNew'), pane('%3', '$2', 'Gamma')])
assert.deepEqual(plain(result.snap.panes), ['%1', '%2', '%3'])
// ... but not when another agent now runs there.
result = resolveSaved(layout(), [pane('%1', '$1', 'Alpha'), { ...pane('%2', '$1', 'Beta', '/srv/a', 'tNew'), agent: 'codex' }])
assert.deepEqual(plain(result.snap.panes), ['%1'])
// A tmux restart gave %1 to a new chat in the same folder and Alpha's chat is closed: Alpha is closed, not that chat (B1245).
result = resolveSaved(layout(), [pane('%1', '$1', 'Other', '/srv/a', 'tX'), pane('%2', '$1', 'Beta')])
assert.deepEqual(plain(result.snap.panes), ['%2'])
assert.deepEqual(plain(result.missing.map(tab => tab.name)), ['Alpha', 'Gamma'])
// Unnamed chats all show the agent's name, or the session's: neither says that it is the saved chat.
for (const name of ['Claude', '$1 label']) {
  const unnamed = layout({ tabs: tabsOf(snap, live).map((tab, at) => at ? tab : { ...tab, name }) })
  result = resolveSaved(unnamed, [pane('%1', '$1', undefined, '/srv/a', 'tX'), pane('%2', '$1', 'Beta')])
  assert.deepEqual(plain(result.snap.panes), ['%2'])
}
// A cleared chat that has no thread yet keeps its pane under any name.
result = resolveSaved(layout(), [pane('%1', '$1', 'New chat', '/srv/a', null)])
assert.deepEqual(plain(result.snap.panes), ['%1'])
// A saved tab whose old id now holds another saved tab's chat does not take that pane: the thread match comes first.
result = resolveSaved(layout(), [pane('%1', '$1', 'Beta', '/srv/a', 't2')])
assert.deepEqual(plain(result.snap.panes), ['%1'])
assert.deepEqual(plain(result.missing.map(tab => tab.name)), ['Alpha', 'Gamma'])
assert.equal(result.snap.selected, '%1')

// The focused tab moved: its panel item follows the new id.
const moved = [pane('%1', '$1', 'Alpha'), pane('%8', '$1', 'Beta', '/srv/a', 't2')]
result = resolveSaved(layout(), moved)
assert.deepEqual(plain(result.snap.panes), ['%1', '%8'])
assert.equal(result.snap.selected, '%8')
assert.equal(result.snap.panels.cols[0].items[0].pane, '%8')

// The focused tab is closed: focus goes to the tab at the same place or the last one.
result = resolveSaved(layout(), [pane('%1', '$1', 'Alpha'), pane('%3', '$2', 'Gamma')])
assert.deepEqual(plain(result.snap.panes), ['%1', '%3'])
assert.equal(result.snap.selected, '%3')

// The layout's own session has none of its tabs: it moves to the focused tab's session.
result = resolveSaved(layout(), [pane('%3', '$2', 'Gamma')])
assert.equal(result.snap.desk, '$2')
assert.deepEqual(plain(result.snap.guests), [])
assert.equal(result.missing.length, 2)

// Nothing is open.
result = resolveSaved(layout(), [pane('%5', '$1', 'Other', '/srv/b', 'tZ')])
assert.equal(result.snap, null)
assert.equal(result.missing.length, 3)

// One live chat fills one slot only, also when two saved tabs point at it.
const twice = { ...snap, panes: ['%1', '%4'], count: 2, selected: '%1', focus: 0, guests: [] }
const twiceTabs = [{ pane: '%1', name: 'A', dir: '/srv/x', thread: 't9', session: '$1', agent: 'claude' }, { pane: '%4', name: 'A again', dir: '/srv/x', thread: 't9', session: '$1', agent: 'claude' }]
result = resolveSaved(layout({ snap: twice, tabs: twiceTabs }), [pane('%6', '$1', 'A', '/srv/x', 't9')])
assert.deepEqual(plain(result.snap.panes), ['%6'])
assert.equal(result.snap.stack, false)

// Names: from the tabs, unique without case, cut to 60 characters.
const tabs = tabsOf(snap, live)
assert.equal(suggestName(tabs, []), 'Alpha · Beta · Gamma')
assert.equal(suggestName(tabs, [layout({ name: 'alpha · beta · gamma' })]), 'Alpha · Beta · Gamma 2')
assert.equal(suggestName([], []), 'Layout')
assert.ok(suggestName(tabsOf(snap, live.map(item => ({ ...item, pane_name: 'x'.repeat(50) }))), []).length <= 60)
assert.equal(cleanName('  a   b '), 'a b')
assert.equal(clashOf([layout()], ' trio ')?.id, 'abcdefabcdef')
assert.equal(clashOf([layout()], 'trio', 'abcdefabcdef'), undefined)

// The list shows live names, and the saved name of a closed tab.
assert.deepEqual(plain(tabNames(layout(), [pane('%1', '$1', 'Alpha renamed')])), [{ name: 'Alpha renamed', open: true }, { name: 'Beta', open: false }, { name: 'Gamma', open: false }])

// Search finds a layout by its name and by its tab names; the name counts more.
assert.equal(layoutScore(layout(), live, ''), 0)
assert.ok(layoutScore(layout(), live, 'trio') > 0)
assert.ok(layoutScore(layout(), live, 'gamma') > 0)
assert.equal(layoutScore(layout(), live, 'zebra'), null)
assert.ok(layoutScore(layout({ name: 'Gamma' }), live, 'gamma') > layoutScore(layout(), live, 'gamma'))

console.log('saved layouts ok')
