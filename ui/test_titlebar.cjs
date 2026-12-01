const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')
// The window controls inset rules (src/titlebar.ts), loaded without React.
const code = ts.transpileModule(readFileSync('src/titlebar.ts', 'utf8'), { compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS } }).outputText
const mod = {}
const browser = new EventTarget()
const overlay = new EventTarget()
const document = { documentElement: { clientWidth: 900 } }
let readSides, watchSides
runInNewContext(code, {
  exports: mod, window: browser, document, navigator: { windowControlsOverlay: overlay },
  require: () => ({ useSyncExternalStore: (subscribe, snapshot) => { watchSides = subscribe; readSides = snapshot; return snapshot() } }),
})
const { controlInsets, useTitlebarSides } = mod
const plain = value => JSON.parse(JSON.stringify(value))
const box = (left, right, top = 0, bottom = 900) => ({ left, right, top, bottom })
// Windows/Linux: controls on the right, 138px wide, strip 32px high, free area 0..1302 of 1440.
const win = { x: 0, width: 1302, height: 32 }
assert.deepEqual(plain(controlInsets(box(1100, 1440), win, 1440)), { left: 0, right: 138, height: 32 }, 'right column under the controls')
assert.deepEqual(plain(controlInsets(box(300, 1100), win, 1440)), { left: 0, right: 0, height: 0 }, 'middle panel is clear')
assert.deepEqual(plain(controlInsets(box(1320, 1430, 8), win, 1440)), { left: 0, right: 110, height: 24 }, 'a floating card 8px down: the whole card width, 24px down')
assert.deepEqual(plain(controlInsets(box(1100, 1440, 40), win, 1440)), { left: 0, right: 0, height: 0 }, 'below the strip')
assert.deepEqual(plain(controlInsets(box(900, 1432, 9, 450), win, 1440)), { left: 0, right: 130, height: 23 }, 'only the top-right slot overlaps')
assert.deepEqual(plain(controlInsets(box(900, 1432, 458), win, 1440)), { left: 0, right: 0, height: 0 }, 'the right slot on the next row stays clear')
// macOS: controls on the left, 80px; free area 80..1440.
const mac = { x: 80, width: 1360, height: 40 }
assert.deepEqual(plain(controlInsets(box(60, 300), mac, 1440)), { left: 20, right: 0, height: 40 }, 'sidebar next to the rail')
assert.deepEqual(plain(controlInsets(box(0, 60), mac, 1440)), { left: 60, right: 0, height: 40 }, 'the rail')
assert.deepEqual(plain(controlInsets(box(10, 58, 10), mac, 1440)), { left: 48, right: 0, height: 30 }, 'the 48 px rail set into the Islands look')
assert.deepEqual(plain(controlInsets(box(300, 1440), mac, 1440)), { left: 0, right: 0, height: 0 })
// Overlay hidden (height 0) or a panel with no size: nothing.
assert.deepEqual(plain(controlInsets(box(1100, 1440), { x: 0, width: 0, height: 0 }, 1440)), { left: 0, right: 0, height: 0 })
assert.deepEqual(plain(controlInsets(box(1100, 1440, 0, 0), win, 1440)), { left: 0, right: 0, height: 0 })

// The fit reads both sides on the first render and when the overlay geometry changes.
let area = { x: 50, width: 700 }
overlay.visible = true
overlay.getTitlebarAreaRect = () => area
const first = useTitlebarSides()
assert.deepEqual(plain(first), { left: 50, right: 150 })
assert.equal(readSides(), first, 'unchanged geometry returns the same snapshot')
const changes = []
const stop = watchSides(() => changes.push(readSides()))
area = { x: 40, width: 760 }
overlay.dispatchEvent(new Event('geometrychange'))
overlay.visible = false
overlay.dispatchEvent(new Event('geometrychange'))
overlay.visible = true
document.documentElement.clientWidth = 920
browser.dispatchEvent(new Event('resize'))
assert.deepEqual(plain(changes), [{ left: 40, right: 100 }, null, { left: 40, right: 120 }])
stop()
overlay.dispatchEvent(new Event('geometrychange'))
browser.dispatchEvent(new Event('resize'))
assert.equal(changes.length, 3)
console.log('titlebar ok')
