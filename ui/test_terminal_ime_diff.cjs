const assert = require('node:assert/strict')
const path = require('node:path')
const { runInNewContext } = require('node:vm')
const { buildSync } = require('esbuild')

const { outputFiles } = buildSync({
  entryPoints: [path.join(__dirname, 'src/terminalIme.ts')],
  bundle: true, format: 'iife', globalName: 'terminalIme', write: false,
})
const { imeDiff } = runInNewContext(`${outputFiles[0].text}\nterminalIme`)

assert.equal(imeDiff('the ', 'the '), '')
assert.equal(imeDiff('teh ', 'the '), '\x7f\x7f\x7fhe ')
assert.equal(imeDiff('a🙂b', 'a🙃c'), '\x7f\x7f🙃c')
assert.equal(imeDiff('a', 'a\r\nb\nc'), '\rb\rc')
console.log('terminal IME diff: unchanged text, rewritten suffix, Unicode and newlines pass')
