const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')
// File manager rules without a browser: typed paths, thumbnail sources, the thumbnail queue and upload listeners.
function load(name, deps = {}, globals = {}) {
  const exports = {}
  const compilerOptions = { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, esModuleInterop: true }
  const code = ts.transpileModule(readFileSync(`src/${name}.ts`, 'utf8'), { compilerOptions }).outputText
  runInNewContext(code, { exports, require: source => deps[source] ?? {}, encodeURIComponent, decodeURIComponent, URL, ...globals })
  return exports
}
const plain = value => JSON.parse(JSON.stringify(value))
const { typedPath, thumbSources, pictureSources } = load('files')

// Typed and pasted paths.
assert.equal(typedPath(' ~/docs/a b.png \n', '~'), '~/docs/a b.png')
assert.equal(typedPath('"/srv/project/a.txt"', '~'), '/srv/project/a.txt', 'a shell or file manager may quote a copied path')
assert.equal(typedPath("'~/docs'", '~'), '~/docs')
assert.equal(typedPath('file:///srv/a%20b.txt', '~'), '/srv/a b.txt')
assert.equal(typedPath('hero/one.png', '~/pics'), '~/pics/hero/one.png', 'a relative path starts at the open folder')
assert.equal(typedPath('..', '~/pics'), '~/pics/..', 'the server folds the dots')
assert.equal(typedPath('~', '~/pics'), '~')
assert.equal(typedPath('/', '~/pics'), '/')

// The grid asks for a small copy first. The full file stands in only while it is small.
const small = thumbSources('~/a.png', { size: 1000, modified: 5 }), big = thumbSources('~/a.png', { size: 20_000_000, modified: 5 })
assert.match(small[0], /files\/thumb\?.*size=small/)
assert.match(small[1], /files\/raw\?/)
assert.equal(big.length, 1, 'a grid never loads a 20 MB original')
assert.notEqual(thumbSources('~/a.png', { size: 1000, modified: 6 })[0], small[0], 'a changed file gets a new URL')
assert.match(thumbSources('~/a.svg', { size: 1000, modified: 5 })[0], /files\/raw\?/)
assert.match(pictureSources('~/a.png', { modified: 5 })[0], /size=large/)
assert.match(pictureSources('~/a.gif', { modified: 5 })[0], /files\/raw\?/, 'a GIF keeps its animation')

// The queue: a limit, a hold that stops running loads, and the same loads first after it.
const { queueThumb, holdThumbs, THUMB_LIMIT } = load('thumbQueue')
const running = new Set(), order = []
const leave = Array.from({ length: 10 }, (_, i) => queueThumb({ start: () => { running.add(i); order.push(i) }, stop: () => running.delete(i) }))
const done = i => { leave[i](); running.delete(i) }
assert.equal(THUMB_LIMIT, 4)
assert.deepEqual([...running], [0, 1, 2, 3])
done(1)
assert.deepEqual([...running], [0, 2, 3, 4])
const release = holdThumbs(), second = holdThumbs()
assert.equal(running.size, 0, 'a full view stops every running thumbnail')
done(5); done(0)
release(); release()
assert.equal(running.size, 0, 'the second hold still counts, and a release works once')
second()
assert.deepEqual([...running], [2, 3, 4, 6], 'stopped loads start first; one that left does not come back')
for (const i of [2, 3, 4, 6, 7, 8, 9]) done(i)
assert.equal(running.size, 0)
assert.equal(new Set(order).size, 9, 'every load that stayed got a turn')

// Two file managers can be open at once: each hears about a finished upload until it stops listening.
const requests = []
class XHR { upload = {}; open() {} setRequestHeader() {} send() { requests.push(this) } abort() {} }
const writes = load('fileWrites', { react: require('react') }, { XMLHttpRequest: XHR, setTimeout, clearTimeout, crypto })
const heard = []
const stop = writes.onUploadDone(item => heard.push(['one', item.name]))
writes.onUploadDone(item => heard.push(['two', item.name]))
const finish = name => { const xhr = requests.at(-1); xhr.status = 200; xhr.responseText = JSON.stringify({ path: `~/${name}`, name }); xhr.onload() }
void (async () => {
  writes.startUploads('~', [{ name: 'a.txt', size: 1 }])
  await new Promise(resolve => setImmediate(resolve)); finish('a.txt')
  await new Promise(resolve => setImmediate(resolve))
  stop()
  writes.startUploads('~', [{ name: 'b.txt', size: 1 }])
  await new Promise(resolve => setImmediate(resolve)); finish('b.txt')
  assert.deepEqual(plain(heard), [['one', 'a.txt'], ['two', 'a.txt'], ['two', 'b.txt']])

  // The panel: one saved in a layout comes back with its folder.
  const { panelCols } = load('workspace')
  const item = { id: 'p1', kind: 'explorer', folder: '~/docs' }
  assert.deepEqual(plain(panelCols({ panels: { cols: [{ items: [item, { id: 'p2', kind: 'unknown' }] }] } })), [{ items: [item] }])
  console.log('PASS: file manager paths, thumbnails, queue and upload listeners')
})().catch(error => { console.error(error); process.exit(1) })
