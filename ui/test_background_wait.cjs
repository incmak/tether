// Run from ui/: node test_background_wait.cjs
// B1368: a Claude tab whose turn ended while a background agent runs shows Idle. The server keeps state 'Working'
// for every writer and close path and adds backgroundWait; only the labels, dots, counts and timers read it.
const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

function load(name, dependencies = {}) {
  const code = ts.transpileModule(readFileSync(`src/${name}.ts`, 'utf8'), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
  }).outputText
  const exports = {}
  runInNewContext(code, { exports, localStorage: { getItem: () => null }, require: name => { assert.ok(name in dependencies, name); return dependencies[name] } })
  return exports
}
const paneState = load('paneState')
const groups = load('groups', { './paneState': paneState })
const helperTabs = load('helperTabs')
const { taskState } = load('taskTree', { './groups': groups, './helperTabs': helperTabs, './paneState': paneState })
const { waitingOn } = load('waitingOn', { './helperTabs': helperTabs })

const tab = (id, more = {}) => ({ id, tmux_session: '$1', dir: '/w', thread: `t${id}`, state: 'Idle', agent: 'claude', ...more })
const waiting = tab('%2', { parent: '%1', state: 'Working', backgroundWait: true })
const working = tab('%3', { parent: '%1', state: 'Working' })

// The label: only a Working state with the flag reads Idle.
assert.equal(paneState.shownState(waiting), 'Idle')
assert.equal(paneState.shownState(working), 'Working')
assert.equal(paneState.shownState({ state: 'Approval', backgroundWait: true }), 'Approval')
assert.equal(paneState.shownState({ state: 'Working', backgroundWait: false }), 'Working')
assert.equal(paneState.shownWorking(waiting), false)
assert.equal(paneState.shownWorking(working), true)

// The models behind the tab dot, the stack dot and the task row follow the label.
assert.notEqual(groups.topState([waiting], {}), 'working')
assert.equal(groups.topState([waiting, working], {}), 'working')
assert.notEqual(taskState(waiting), 'working')
assert.equal(taskState(working), 'working')
const ids = found => found ? Array.from(found.tabs, item => `${item.pane.id}:${item.state}`) : null
// The opener's "Waiting on" pill keeps the raw state: the child's work still runs, and no turn end was stamped.
assert.deepEqual(ids(waitingOn(tab('%1'), [waiting, working])), ['%2:working', '%3:working'])

console.log('background wait: ok')
