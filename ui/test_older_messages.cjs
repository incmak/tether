// Older chat rows load a page at a time and stay in front of the live rows (B1931).
const assert = require('node:assert/strict')
const path = require('node:path')
const esbuild = require('esbuild')

const built = esbuild.buildSync({ entryPoints: [path.join(__dirname, 'src/olderMessages.ts')], bundle: true, write: false, format: 'cjs' }).outputFiles[0].text
const module_ = { exports: {} }
new Function('module', 'exports', built)(module_, module_.exports)
const { addedAbove, joinLive, joinPage, leftRows, rememberRows } = module_.exports

const row = n => ({ id: `${n}`, role: 'user', text: `row ${n}`, time: `t${n}` })
const span = (from, to) => Array.from({ length: to - from }, (_, index) => row(from + index))
const live = (from, to, thread = 'a') => ({ session: '%1', thread, messages: span(from, to), earlier: from })
const ids = joined => joined.rows.map(item => Number(item.id))
const range = (from, to) => span(from, to).map(item => Number(item.id))

// New rows at the end push old ones out of the live window; they stay on the page.
let joined = joinLive(undefined, live(100, 140), true)
joined = joinLive(joined, live(103, 143), true)
assert.deepEqual([ids(joined), joined.earlier], [range(100, 143), 100])

// A page goes in front, once, also when the same page comes twice.
joined = joinPage(joined, 'a', '100', span(40, 100), 40)
assert.deepEqual([ids(joined), joined.earlier], [range(40, 143), 40])
// A search pick and a normal page can be on their way together, in either order.
const start = joinLive(undefined, live(100, 140), true)
const near = [span(40, 100), 40], far = [span(10, 100), 10]
for (const pages of [[near, far], [far, near]]) {
  const both = pages.reduce((shown, [page, earlier]) => joinPage(shown, 'a', '100', page, earlier), start)
  assert.deepEqual([ids(both), both.earlier], [range(10, 140), 10])
}
assert.equal(joinPage(joined, 'a', 'gone', span(0, 40), 0), joined)

// Row ids repeat between conversations: a page that arrives after the chat moved to another one is dropped.
const other = joinLive(joined, live(100, 140, 'b'), false)
assert.equal(joinPage(other, 'a', '100', span(40, 100), 40), other)
assert.deepEqual(ids(joinPage(other, 'b', '100', span(40, 100), 40)), range(40, 140))

// Only rows above the reader's row may move the scroll place.
const more = joinPage(start, 'a', '100', span(40, 100), 40)
assert.equal(addedAbove(start, more, '120'), true)
assert.equal(addedAbove(start, more, 'watch:120'), true)
assert.equal(addedAbove(more, joinPage(more, 'a', '100', span(40, 100), 40), '120'), false)
assert.equal(addedAbove(start, more, 'gone'), false)

// A changed live row replaces the copy that is shown.
const changed = live(103, 143)
changed.messages[39] = { ...row(142), text: 'longer' }
assert.equal(joinLive(joined, changed, false).rows.at(-1).text, 'longer')

// After a long pause the live rows no longer meet the shown ones. The reader keeps their place and the gap fills.
let away = joinLive(joined, live(300, 340), false)
assert.deepEqual(away.gap, { before: '300', until: '142' })
away = joinLive(away, live(305, 345), false)
assert.deepEqual([away.gap, ids(away)], [{ before: '300', until: '142' }, [...range(40, 143), ...range(300, 345)]])
const filled = joinPage(away, 'a', '300', span(132, 300), 132)
assert.deepEqual([ids(filled), filled.earlier, filled.gap], [range(40, 345), 40, null])
assert.equal(addedAbove(away, filled, '120'), false)
assert.equal(addedAbove(away, filled, '310'), true)
assert.deepEqual(ids(joinLive(joined, live(300, 340), true)), range(300, 340))

// Another conversation, or the same ids with other times, starts over.
assert.deepEqual(ids(joinLive(joined, live(103, 143, 'b'), false)), range(103, 143))
const reused = live(103, 143)
reused.messages = reused.messages.map(item => ({ ...item, time: 'other' }))
assert.deepEqual(ids(joinLive(joined, reused, false)), range(103, 143))

// At the end of the chat, far rows are let go; a reader who is up keeps them all.
const long = joinPage(joinLive(undefined, live(600, 640), true), 'a', '600', span(100, 600), 100)
assert.equal(joinLive(long, live(601, 641), false).rows.length, 541)
const rested = joinLive(long, live(601, 641), true)
assert.deepEqual([ids(rested), rested.earlier], [range(501, 641), 501])

for (let n = 0; n < 12; n++) rememberRows(`%${n}`, joined)
assert.equal(leftRows.size, 8)
rememberRows('%11', null)
assert.equal(leftRows.has('%11'), false)
console.log('PASS older rows join the live rows')
