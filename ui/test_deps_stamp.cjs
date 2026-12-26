// B779: run the build plugin with a fake pnpm. No browser or server.
const { strict: assert } = require('node:assert')
const { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } = require('node:fs')
const { tmpdir } = require('node:os')
const { join } = require('node:path')
const ts = require('typescript')

function loadConfig(fakes = {}) {
  const exports = {}
  const source = ts.transpileModule(readFileSync(join(__dirname, 'vite.config.ts'), 'utf8').replaceAll('import.meta.url', '__filename'),
    { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS } }).outputText
  const stub = () => ({ default: () => ({}) })
  const modules = { './uiNames': () => ({ uiNames: () => ({}) }), vite: () => ({ defineConfig: value => value }), '@vitejs/plugin-react': stub, '@tailwindcss/vite': stub }
  new Function('exports', 'require', '__filename', source)(exports, name => fakes[name] || (modules[name] ? modules[name]() : require(name)), join(__dirname, 'vite.config.ts'))
  return exports
}

const { depsVerified } = loadConfig()
const root = mkdtempSync(join(tmpdir(), 'tether-deps-stamp-'))
const originalPath = process.env.PATH
try {
  const dir = join(root, 'dist')
  const bin = join(root, 'bin')
  const emptyBin = join(root, 'empty-bin')
  for (const folder of [dir, bin, emptyBin]) mkdirSync(folder)

  const pnpm = join(bin, 'pnpm')
  writeFileSync(pnpm, `#!/bin/sh
case "$*" in
  'store status') read -r status < store-status && exit "$status" ;;
  '--version') printf '%s\\n' '11.8.0' ;;
  *) exit 2 ;;
esac
`)
  chmodSync(pnpm, 0o755)

  const stamp = join(dir, '.deps-verified')
  const statusFile = join(root, 'store-status')
  const build = () => {
    const warnings = []
    depsVerified.buildStart()
    depsVerified.writeBundle.call({ warn: message => warnings.push(message) }, { dir })
    return warnings
  }

  depsVerified.configResolved({ root })
  process.env.PATH = bin
  writeFileSync(statusFile, '0\n')
  assert.deepEqual(build(), [])
  assert.equal(JSON.parse(readFileSync(stamp, 'utf8')).pnpmVersion, '11.8.0')

  writeFileSync(statusFile, '1\n')
  let warnings = build()
  assert.equal(existsSync(stamp), false, 'a failed store check must remove the previous stamp')
  assert.equal(warnings.length, 1)
  assert.match(warnings[0], /^pnpm store status failed:/)

  writeFileSync(stamp, 'stale stamp')
  process.env.PATH = emptyBin
  warnings = build()
  assert.equal(existsSync(stamp), false, 'a missing pnpm must remove the previous stamp')
  assert.equal(warnings.length, 1)
  assert.match(warnings[0], /^pnpm store status failed:/)

  // B1765: a check that hits the time limit says so.
  const timedOut = loadConfig({ 'node:child_process': { spawnSync: () => ({ status: null, stdout: '', stderr: '',
    error: Object.assign(new Error('spawnSync pnpm ETIMEDOUT'), { code: 'ETIMEDOUT' }) }) } }).depsVerified
  warnings = []
  timedOut.configResolved({ root })
  timedOut.buildStart()
  timedOut.writeBundle.call({ warn: message => warnings.push(message) }, { dir })
  assert.equal(existsSync(stamp), false)
  assert.match(warnings[0], /^pnpm store status failed: not finished after 120 s/)
  console.log('B779 dependency stamp: 4 cases passed')
} finally {
  if (originalPath === undefined) delete process.env.PATH
  else process.env.PATH = originalPath
  rmSync(root, { recursive: true, force: true })
}
