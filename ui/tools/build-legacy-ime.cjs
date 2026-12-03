const { createHash } = require('node:crypto')
const { existsSync, readFileSync, writeFileSync } = require('node:fs')
const path = require('node:path')

const sources = ['terminalIme.ts', 'legacyTerminalIme.ts', 'androidBrowser.ts'].map(name => path.join(__dirname, '../src', name))
const output = path.join(__dirname, '../../server/terminal_ime.js')
const regenerate = 'cd ui && node tools/build-legacy-ime.cjs'

function sourceHash() {
  const hash = createHash('sha256')
  for (const source of sources) hash.update(readFileSync(source))
  return hash.digest('hex')
}

function hasCurrentSourceHash(bundle, hash) {
  return /^\/\/ source-sha256: ([a-f0-9]{64})$/m.exec(bundle)?.[1] === hash
}

function main() {
  const hash = sourceHash()
  if (process.argv.includes('--check')) {
    if (!existsSync(output) || !hasCurrentSourceHash(readFileSync(output, 'utf8'), hash)) {
      console.error(`server/terminal_ime.js is missing or stale. Regenerate with: ${regenerate}`)
      process.exitCode = 1
    }
    return
  }

  const { buildSync } = require('esbuild')
  const { outputFiles } = buildSync({
    entryPoints: [sources[1]],
    bundle: true, format: 'iife', globalName: 'TetherTerminalIme',
    target: 'es2020', minify: false, write: false,
    banner: { js: `// Generated file. Do not edit.\n// Regenerate: ${regenerate}\n// source-sha256: ${hash}` },
  })
  writeFileSync(output, outputFiles[0].text)
}

if (require.main === module) main()
module.exports = { hasCurrentSourceHash, sourceHash }
