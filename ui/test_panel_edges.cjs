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
const { handles, dragSize, closedSide, sizeVars, sizeKey, columnOverhead, fitPanelWidths, CHAT_MIN, WIDTH, RAIL_WIDTH } = mod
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
assert.equal(sizeKey({ name: 'waiting', edge: 'bottom' }), 'top', 'the bottom grip belongs to the top row')
assert.equal(sizeKey({ name: 'waiting', edge: 'top' }), 'bottom', 'the top grip belongs to the bottom row')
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
const fittedPanel = { ...sessions, rect: r(56, 201.4, 200, 900) }
assert.equal(dragSize(fittedPanel, -16, 0, 900, 310), 145, 'a fitted width under the floor cannot shrink')
assert.equal(dragSize(fittedPanel, 16, 0, 900, 310), 145, 'a fitted width under the floor cannot grow')
const narrow = { name: 'status', edge: 'left', rect: r(1000, 1160, 0, 900) }
assert.equal(dragSize(narrow, -16, 0, 900, 900), 176, 'a 160 px custom column grows when the window has room')
assert.equal(dragSize(narrow, -64, 0, 900, 900), 224, 'and grows past the 180 px floor')
assert.equal(dragSize(narrow, 16, 0, 900, 900), 160, 'a shrink input does not grow a narrow column')
assert.equal(dragSize(waiting, 0, 60, 900), 260, 'edge height grows')
assert.equal(dragSize(waiting, 0, 900, 900), 540, 'edge height cap is 60% of the shell')
assert.equal(dragSize({ ...waiting, rect: r(56, 300, 0, 65) }, 0, -16, 900), 65, 'a shrink input cannot grow a short row')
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
assert.deepEqual(plain(fitPanelWidths(500, [-12, NaN, 120], { chatMin: -1, floor: NaN })), [0, 0, 120])
assert.deepEqual(plain(fitPanelWidths(20, [])), [])
assert.deepEqual(plain(fitPanelWidths(840, [640, 360], { hard: [0, 360] })), [172, 360], 'only the width above the hard minimum scales')
assert.deepEqual(plain(fitPanelWidths(840, [640, 640], { hard: [0, 320] })), [191, 328], 'the hard minimum counts toward the floor')
assert.deepEqual(plain(fitPanelWidths(110, [90, 800], { hard: [500, 110] })), [49, 60], 'scale the clamped minima if they exceed the room')
assert.deepEqual(plain(fitPanelWidths(200, [90, 800], { hard: [500, 110] })), [90, 110], 'use the minima if they fill the room')
assert.deepEqual(plain(fitPanelWidths(690, [640, 640], { hard: [0, 180.75] })), [184, 185], 'fractional hard minima count toward the floor')
assert.deepEqual(plain(fitPanelWidths(680.75, [640, 640], { hard: [0, 180.75] })), [180, 180.75], 'rounding preserves a fractional hard minimum')
assert.equal(columnOverhead({ padding: 0, margins: 24, gap: 0, columns: 4, rail: 60 }), 84, 'Classic Glass margins count')
assert.equal(columnOverhead({ padding: 24, margins: 0, gap: 12, columns: 5, rail: 48 }), 120, 'grid padding and gaps count')

let seed = 650
function next(limit) {
  seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0
  return Math.floor(seed / 2 ** 32 * limit)
}
for (let i = 0; i < 500; i++) {
  const wanted = Array.from({ length: next(5) }, () => next(641)), room = next(2500)
  for (const hard of [wanted.map(() => 0), wanted.map(() => next(801))]) {
    const fitted = fitPanelWidths(room, wanted, { hard })
    const minima = wanted.map((width, index) => Math.min(width, hard[index]))
    const hardTotal = sum(minima)
    const flexibleFloors = sum(wanted.map((width, index) => Math.max(0, Math.min(WIDTH.min, width) - minima[index])))
    const chatShare = CHAT_MIN * Math.max(0, Math.min(1, (room - hardTotal) / (flexibleFloors + CHAT_MIN)))
    assert.equal(fitted.length, wanted.length)
    assert.ok(fitted.every((width, index) => Number.isInteger(width) && width >= 0 && width <= wanted[index]))
    assert.ok(sum(fitted) + chatShare <= room + 1e-9)
    if (hardTotal <= room) assert.ok(fitted.every((width, index) => width >= minima[index]))
    if (sum(wanted) + CHAT_MIN <= room) assert.deepEqual(plain(fitted), wanted)
  }
}

const [classic, statusLayout, islands] = BUILT_INS
const shown = { rail: true, sessions: true, inbox: true }
const room = { available: 900 - RAIL_WIDTH, inbox: 240 }
assert.deepEqual(plain(fitColumns(classic, shown, room, undefined).caps), {})
assert.deepEqual(plain(fitColumns(classic, shown, room, { sessions: 640, inbox: 640 }).caps), { sessions: 260, inbox: 260 })
assert.deepEqual(plain(fitColumns(classic, shown, { ...room, inboxMin: 300 }, { inbox: 250 }).caps), { sessions: 237, inbox: 282 })
assert.deepEqual(plain(fitColumns(classic, shown, { ...room, inboxMin: 360, controlReach: { left: 0, right: 180 } }, { sessions: 640 }).caps), { sessions: 172 })
assert.deepEqual(plain(fitColumns(statusLayout, shown, room, { sessions: -1, status: NaN }).caps), { sessions: 175, status: 175, inbox: 175 })
// Window controls: the outer column needs reach + 180 px, also when its saved or default width is less.
const reached = fitColumns(statusLayout, shown, { ...room, controlReach: { left: 0, right: 180 } }, undefined)
assert.deepEqual(plain(reached.needs), { inbox: 360 }, 'the default 240 px inbox needs 360 px under a 180 px overlay')
assert.equal(reached.caps.inbox, undefined, 'the needed width is never capped')
assert.deepEqual(plain(reached.caps), { sessions: 127, status: 127 })
const reachedSaved = fitColumns(statusLayout, shown, { ...room, controlReach: { left: 0, right: 180 } }, { inbox: 200, sessions: 640 })
assert.deepEqual(plain(reachedSaved.needs), { inbox: 360 }, 'a saved width under the need does not lower it')
assert.equal(reachedSaved.caps.inbox, undefined)
assert.deepEqual(plain(fitColumns(islands, { ...shown, inbox: true }, { available: 1024 - RAIL_WIDTH, inbox: 240, controlReach: { left: 0, right: 180 } }, undefined).needs), { inbox: 360 })
assert.deepEqual(plain(fitColumns(statusLayout, { ...shown, inbox: false }, { ...room, controlReach: { left: 0, right: 150 } }, undefined).needs), { status: 330 }, 'the need goes to the last column')
assert.deepEqual(plain(fitColumns(statusLayout, shown, { ...room, controlReach: { left: 100, right: 0 } }, undefined).needs), { sessions: 280 }, 'left controls: the first side column')
assert.deepEqual(plain(fitColumns(statusLayout, shown, room, undefined).needs), {}, 'no controls: no need')
assert.deepEqual(plain(fitColumns(statusLayout, { ...shown, inbox: false }, room, undefined).caps), {})
const custom = { grid: { columns: [{ main: 'sessions', width: 220 }, { main: 'status' }, { main: 'waiting' }, { main: 'chat' }] } }
const customOverhead = columnOverhead({ padding: 20, margins: 0, gap: 10, columns: 6, rail: RAIL_WIDTH })
assert.deepEqual(plain(fitColumns(custom, shown, { ...room, available: 900 - customOverhead }, undefined).caps), { sessions: 133, status: 133, waiting: 133, inbox: 133 })
const swapped = { ...shown, sessions: false }
assert.deepEqual(plain(gridColumns(islands, swapped).map(column => column.main)), ['activity', 'waiting', 'chat', 'inbox'])
assert.deepEqual(plain(fitColumns(islands, swapped, room, { waiting: 640, sessions: 640 }).caps), { waiting: 321, inbox: 198 })
console.log('panel edges ok')
