const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { test } = require('node:test')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

const exportsMap = {}
const source = readFileSync(`${__dirname}/src/terminalMouse.ts`, 'utf8')
runInNewContext(ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText, { exports: exportsMap })
const { touchScroll } = exportsMap

function terminal() {
  const win = new EventTarget(), screen = {
    style: {}, contains: target => target === screen,
    getBoundingClientRect: () => ({ left: 10, top: 20, width: 200, height: 100 }),
  }
  const sent = []
  const term = { cols: 20, rows: 10, element: { querySelector: () => screen } }
  const emit = (type, x, y, fingers = 1, target = screen) => {
    const event = new Event(type, { cancelable: true })
    const point = { clientX: x, clientY: y }
    event.touches = type === 'touchend' || type === 'touchcancel' ? [] : Array(fingers).fill(point)
    event.changedTouches = [point]
    Object.defineProperty(event, 'target', { value: target })
    win.dispatchEvent(event)
    return event.defaultPrevented
  }
  touchScroll(win, term, data => sent.push(data))
  return { emit, sent, win, term }
}

test('vertical drags send one touch scroll report per cell with the correct direction and position', () => {
  const { emit, sent } = terminal()
  emit('touchstart', 39, 51)
  assert.equal(emit('touchmove', 39, 57), false)
  assert.equal(emit('touchmove', 39, 62), true)
  emit('touchmove', 39, 80)
  emit('touchmove', 39, 83)
  emit('touchmove', 39, 71)
  emit('touchend', 39, 71)
  assert.deepEqual(sent, ['\x1b[<96;3;5M', '\x1b[<96;3;7M', '\x1b[<96;3;7M', '\x1b[<97;3;6M'])
})

test('dragging outside the grid clamps the coordinates, and attaching twice leaves one listener', () => {
  const { emit, sent, win, term } = terminal()
  touchScroll(win, term, data => sent.push(data))
  emit('touchstart', 211, 28)
  emit('touchmove', 214, 16)
  emit('touchend', 214, 16)
  assert.deepEqual(sent, ['\x1b[<97;20;1M'])
})

test('a tap and a horizontal drag keep the native default', () => {
  const { emit, sent } = terminal()
  emit('touchstart', 39, 51)
  emit('touchmove', 41, 56)
  assert.equal(emit('touchend', 41, 56), false)
  emit('touchstart', 39, 51)
  assert.equal(emit('touchmove', 69, 54), false)
  assert.equal(emit('touchmove', 70, 112), false)
  emit('touchend', 70, 112)
  assert.deepEqual(sent, [])
})

test('multitouch, cancellation and touches outside the screen do not scroll', () => {
  const { emit, sent } = terminal()
  emit('touchstart', 39, 51)
  emit('touchstart', 39, 51, 2)
  emit('touchmove', 39, 91, 2)
  emit('touchend', 39, 91)
  emit('touchstart', 39, 51)
  emit('touchcancel', 39, 51)
  emit('touchmove', 39, 90)
  emit('touchend', 39, 90)
  emit('touchstart', 39, 51, 1, {})
  emit('touchmove', 39, 91)
  emit('touchend', 39, 91)
  assert.deepEqual(sent, [])
})
