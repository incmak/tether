// Production board fixture size, including changes that do not advance an item's version.
const assert = require('node:assert/strict')
const ts = require('typescript')
const source = require('node:fs').readFileSync('src/pollData.ts', 'utf8')
const mod = new module.constructor('pollData')
mod._compile(ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText, 'pollData')
const { shareBoard, sameData } = mod.exports
const board = { revision: 1, items: [], projects: [], stages: [], backlog: { error: '', items:
  Array.from({ length: 800 }, (_, i) => ({ id: 'B' + i, rank: i, version: 1, details: ['one'] })) } }
for (let i = 0; i < 20; i++) assert.equal(shareBoard(board, structuredClone(board)), board)
const changed = structuredClone(board)
changed.backlog.items[2].details.push('two')
changed.backlog.items[3].rank++
changed.backlog.items.reverse()
const next = shareBoard(board, changed)
assert.deepEqual(next, changed)
assert.equal(next.backlog.items[799], board.backlog.items[0])
assert.notEqual(next.backlog.items[797], board.backlog.items[2])
assert.notEqual(next.backlog.items[796], board.backlog.items[3])
const error = shareBoard(board, { ...structuredClone(board), feeds: {}, backlog: { ...structuredClone(board.backlog), error: 'offline' } })
assert.equal(error.backlog.items, board.backlog.items)
assert.equal(error.backlog.error, 'offline')
assert.deepEqual(shareBoard(board, { ...board, backlog: undefined }).backlog, undefined)
assert.equal(sameData({ a: null }, { b: null }), false)
assert.equal(sameData([], {}), false)
console.log('Board identity, edits, order, rank, feed and error changes passed')
