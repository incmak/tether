const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')
// Panel handle rules (src/panelEdges.ts): which side of a panel faces the chat, sizes, and where a closed panel reopens.
function load(name, deps = {}) {
  const exports = {}
  const compilerOptions = { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS, esModuleInterop: true }
  const code = ts.transpileModule(readFileSync(`src/${name}.ts`, 'utf8'), { compilerOptions }).outputText
  runInNewContext(code, { exports, require: source => deps[source] })
  return exports
}
const mod = load('panelEdges')
const { handles, dragSize, closedSide, sizeVars, sizeKey, fitPanelWidths, CHAT_MIN, WIDTH, RAIL_WIDTH } = mod
const { BUILT_INS, fitColumns, gridColumns } = load('layouts', {
  react: require('react'), './panelEdges': mod, '../../server/ui_manifest.json': require('../server/ui_manifest.json'),
})
const plain = value => JSON.parse(JSON.stringify(value))
const r = (left, right, top, bottom) => ({ left, right, top, bottom })
const chat = r(300, 1100, 0, 900)
const layout = { columns: [{ main: 'sessions', top: 'waiting' }, { main: 'chat' }, { main: 'status' }] }
// Sessions left, status right, waiting on top of the sessions column.
const found = [{ name: 'sessions', rect: r(56, 300, 200, 900) }, { name: 'waiting', rect: r(56, 300, 0, 200) }, { name: 'status', rect: r(1100, 1340, 0, 900) }]
assert.deepEqual(plain(handles(found, chat, layout).map(item => [item.name, item.edge])), [['sessions', 'right'], ['waiting', 'bottom'], ['status', 'left']])
assert.equal(sizeKey({ name: 'waiting', edge: 'bottom' }), 'bottom')
assert.equal(sizeKey({ name: 'status', edge: 'left' }), 'status')
const [sessions, waiting, status] = handles(found, chat, layout)
assert.equal(dragSize(sessions, 50, 0, 900), 294, 'column grows towards the chat')
assert.equal(dragSize(status, 50, 0, 900), 190, 'right column shrinks when dragged right')
assert.equal(dragSize(status, -900, 0, 900), 640, 'width cap')
assert.equal(dragSize(sessions, -900, 0, 900), 180, 'width floor')
// The chat keeps 320 px: a column grows only by what the chat can give up.
assert.equal(dragSize(sessions, 900, 0, 900, 400), sessions.rect.right - sessions.rect.left + 80, 'column stops when the chat is 320 px wide')
assert.equal(dragSize(sessions, 16, 0, 900, 320), sessions.rect.right - sessions.rect.left, 'no growth when the chat is at its floor')
assert.equal(dragSize(sessions, 16, 0, 900, 16), 180, 'a chat already under the floor: the next step gives room back, down to the width floor')
assert.equal(dragSize(status, -900, 0, 900, 2000), 640, 'a wide chat keeps the 640 px cap')
assert.equal(dragSize(waiting, 0, 60, 900), 260, 'edge height grows')
assert.equal(dragSize(waiting, 0, 900, 900), 540, 'edge height cap is 60% of the shell')
const grid = { columns: [{ main: 'sessions', top: 'waiting' }, { main: 'chat', bottom: 'status' }, { main: 'activity' }] }
assert.equal(closedSide(grid, 'waiting'), 'left')
assert.equal(closedSide(grid, 'status'), 'bottom')
assert.equal(closedSide(grid, 'activity'), 'right')
assert.deepEqual(plain(sizeVars({ sessions: 300.4, top: 120, 'bad;name': 9, status: -1 })), { '--lw-sessions': '300px', '--lh-top': '120px', '--lw-badname': '9px' })
// The sessions column closed: waiting fills the column alone and becomes a column.
assert.equal(handles([{ name: 'waiting', rect: r(56, 300, 0, 900) }], chat, layout)[0].edge, 'right')

const sum = values => values.reduce((total, value) => total + value, 0)
assert.deepEqual(plain(fitPanelWidths(840, [248, 240])), [248, 240], 'Classic fits without a cap')
assert.deepEqual(plain(fitPanelWidths(840, [220, 230, 240])), [175, 175, 175], 'Status and inbox fit at 900px')
assert.equal(840 - sum(fitPanelWidths(840, [220, 230, 240])), 315, 'the floors and chat minimum cannot all fit')
assert.ok(sum(fitPanelWidths(964, [220, 230, 240])) + CHAT_MIN <= 964, 'Status keeps 320px of chat when its floors fit')
assert.deepEqual(plain(fitPanelWidths(840, [248, 240, 240, 240])), [145, 145, 145, 145], 'chat and four side columns scale together')
assert.deepEqual(plain(fitPanelWidths(740, [120, 640])), [120, 300], 'a column below the floor keeps its width')
assert.deepEqual(plain(fitPanelWidths(800, [640, 240])), [286, 193], 'each column gives up the same share of its excess')
assert.deepEqual(plain(fitPanelWidths(NaN, [180, NaN])), [0, 0])
assert.deepEqual(plain(fitPanelWidths(-1, [180])), [0])
assert.deepEqual(plain(fitPanelWidths(500, [-12, NaN, 120], -1, NaN)), [0, 0, 120])
assert.deepEqual(plain(fitPanelWidths(20, [])), [])

let seed = 650
function next(limit) {
  seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0
  return Math.floor(seed / 2 ** 32 * limit)
}
for (let i = 0; i < 500; i++) {
  const wanted = Array.from({ length: next(5) }, () => next(641)), room = next(2500)
  const fitted = fitPanelWidths(room, wanted)
  const floors = sum(wanted.map(width => Math.min(WIDTH.min, width)))
  const chatShare = CHAT_MIN * Math.min(1, room / (floors + CHAT_MIN))
  assert.equal(fitted.length, wanted.length)
  assert.ok(fitted.every((width, index) => Number.isInteger(width) && width >= 0 && width <= wanted[index]))
  assert.ok(sum(fitted) + chatShare <= room + 1e-9)
  if (sum(wanted) + CHAT_MIN <= room) assert.deepEqual(plain(fitted), wanted)
}

const [classic, statusLayout, islands] = BUILT_INS
const shown = { rail: true, sessions: true, inbox: true }
const room = { width: 900, rail: RAIL_WIDTH, gap: 0, padding: 0, inbox: 240 }
assert.deepEqual(plain(fitColumns(classic, shown, room, undefined)), {})
assert.deepEqual(plain(fitColumns(classic, shown, room, { sessions: 640, inbox: 640 })), { sessions: 260, inbox: 260 })
assert.deepEqual(plain(fitColumns(classic, shown, { ...room, inboxMin: 300 }, { inbox: 250 })), { sessions: 237, inbox: 282 })
assert.deepEqual(plain(fitColumns(statusLayout, shown, room, { sessions: -1, status: NaN })), { sessions: 175, status: 175, inbox: 175 })
assert.deepEqual(plain(fitColumns(statusLayout, { ...shown, inbox: false }, room, undefined)), {})
const custom = { grid: { columns: [{ main: 'sessions', width: 220 }, { main: 'status' }, { main: 'waiting' }, { main: 'chat' }] } }
assert.deepEqual(plain(fitColumns(custom, shown, { ...room, gap: 10, padding: 10 }, undefined)), { sessions: 133, status: 133, waiting: 133, inbox: 133 })
const swapped = { ...shown, sessions: false }
assert.deepEqual(plain(gridColumns(islands, swapped).map(column => column.main)), ['activity', 'waiting', 'chat', 'inbox'])
assert.deepEqual(plain(fitColumns(islands, swapped, room, { waiting: 640, sessions: 640 })), { waiting: 321, inbox: 198 })
console.log('panel edges ok')
