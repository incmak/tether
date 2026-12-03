const assert = require('node:assert/strict')
const { execFileSync } = require('node:child_process')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const { test } = require('node:test')
const { hasCurrentSourceHash, sourceHash } = require('./tools/build-legacy-ime.cjs')

const server = path.join(__dirname, '../server')

test('the legacy IME bundle records the current source hash', () => {
  const bundle = readFileSync(path.join(server, 'terminal_ime.js'), 'utf8')
  const hash = sourceHash()
  const changedHash = (hash[0] === '0' ? '1' : '0') + hash.slice(1)
  assert.equal(hasCurrentSourceHash(bundle, hash), true)
  assert.equal(hasCurrentSourceHash(bundle, changedHash), false)
})

test('every legacy page that frames ttyd attaches the IME fix', () => {
  // Committed files only: ignored build output and work notes under server/ are not served pages.
  const tracked = execFileSync('git', ['ls-files', '-z', '--', '.'], { cwd: server, encoding: 'utf8' }).split('\0').filter(Boolean)
  assert.ok(tracked.includes('app.js') && tracked.includes('termius.js'), 'git ls-files must list the legacy pages')
  for (const name of tracked) {
    const base = path.basename(name)
    if (!/\.(js|html)$/.test(base)) continue
    if (base === 'terminal_ime.js' || /(^test_|\.test\.)/.test(base)) continue
    if (name.split('/').some(part => ['test', 'tests', 'fixtures'].includes(part))) continue
    const source = readFileSync(path.join(server, name), 'utf8')
    if (source.includes('/terminal/live/')) assert.match(source, /\battachTerminalIme\b/, name)
  }
})

for (const [page, script] of [['index.html', '/mobile/app.js'], ['termius.html', '/mobile/termius.js']]) {
  test(`${page} loads the IME bundle before its page script`, () => {
    const html = readFileSync(path.join(server, page), 'utf8')
    const scripts = Array.from(html.matchAll(/<script\b[^>]*\bsrc=["']([^"']+)["']/g), match => match[1].split('?')[0])
    const ime = scripts.indexOf('/mobile/terminal-ime.js')
    assert.ok(ime !== -1 && ime < scripts.indexOf(script), `${page} must load the IME bundle before ${script}`)
  })
}
