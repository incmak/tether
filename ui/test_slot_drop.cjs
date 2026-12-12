// B1212: where a pane lands in a window slot. One rule for native drags (sidebar, popovers) and the tab strip drag.
// Run: node test_slot_drop.cjs
const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

const code = ts.transpileModule(readFileSync('src/workspace.ts', 'utf8'), { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS } }).outputText
const m = {}
runInNewContext(code, { exports: m })
const { edgeDrop } = m

// One slot: every edge splits it.
assert.equal(edgeDrop(['a'], false, false, 0, 0.05, 0.5), 'left')
assert.equal(edgeDrop(['a'], false, false, 0, 0.95, 0.5), 'right')
assert.equal(edgeDrop(['a'], false, false, 0, 0.5, 0.05), 'top')
assert.equal(edgeDrop(['a'], false, false, 0, 0.5, 0.95), 'bottom')
assert.equal(edgeDrop(['a'], false, false, 0, 0.5, 0.5), 'replace')
// Near a corner, the nearer edge wins.
assert.equal(edgeDrop(['a'], false, false, 0, 0.1, 0.02), 'top')
assert.equal(edgeDrop(['a'], false, false, 0, 0.02, 0.1), 'left')
// A zoomed slot only takes a pane in place.
assert.equal(edgeDrop(['a'], false, true, 0, 0.02, 0.5), 'replace')

// Four slots in the grid: no edge has room for a fifth pane.
assert.equal(edgeDrop(['a', 'b', 'c', 'd'], false, false, 0, 0.02, 0.5), 'replace')
assert.equal(edgeDrop(['a', 'b', 'c', 'd'], false, false, 3, 0.5, 0.98), 'replace')
// Three columns: a fourth pane beside them makes the 2x2 grid.
assert.equal(edgeDrop(['a', 'b', 'c'], false, false, 1, 0.02, 0.5), 'left')
// Two stacked rows: a third row does not fit.
assert.equal(edgeDrop(['a', 'b'], true, false, 0, 0.5, 0.02), 'replace')

// The strip drag knows the pane. A pane already on screen moves, so its old slot can make room:
// slot a above slot b of [a, b, c] gives the grid; a new pane has no room for a row above 3 columns.
assert.equal(edgeDrop(['a', 'b', 'c'], false, false, 1, 0.5, 0.02, 'a'), 'top')
assert.equal(edgeDrop(['a', 'b', 'c'], false, false, 1, 0.5, 0.02), 'replace')
// A pane dropped on its own slot stays in place.
assert.equal(edgeDrop(['a', 'b'], false, false, 0, 0.98, 0.5, 'a'), 'replace')

console.log('slot drop ok')
