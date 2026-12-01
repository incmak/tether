const assert = require('node:assert/strict')
const { createHash } = require('node:crypto')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

const exportsFromSource = {}
runInNewContext(ts.transpileModule(readFileSync(`${__dirname}/src/sha256.ts`, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText, { exports: exportsFromSource })

for (const length of [0, 1, 55, 56, 63, 64, 65, 119, 120, 128, 129, 1024 * 1024 + 73]) {
  const padded = Buffer.alloc(length + 5)
  for (let i = 0; i < padded.length; i++) padded[i] = (i * 29 + (i >>> 3)) % 256
  const bytes = padded.subarray(5)
  const expected = createHash('sha256').update(bytes).digest('hex')
  for (const slice of [3, 64, 103, 1024 * 1024]) {
    const hash = new exportsFromSource.Sha256()
    for (let i = 0; i < bytes.length; i += slice) hash.update(bytes.subarray(i, i + slice))
    assert.equal(hash.hex(), expected, `${length} bytes in ${slice}-byte slices`)
  }
}
console.log('SHA-256 matches Node for 48 padding and slice combinations.')
