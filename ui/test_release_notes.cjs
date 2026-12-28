const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')

const UI = __dirname
const REPO = path.resolve(UI, '..')

function loadModule(relPath) {
  const source = fs.readFileSync(path.join(UI, relPath), 'utf8')
  const code = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText
  const mod = { exports: {} }
  const ctx = { module: mod, exports: mod.exports, URL, fetch: global.fetch }
  vm.runInNewContext(code, ctx, { filename: relPath })
  return mod.exports
}

const rn = loadModule('src/releaseNotes.ts')

// 1. Safe screenshot URL allowlisting (local /chat/release-notes/*.png and trusted GitHub hosts only)
assert.equal(rn.safeShotUrl('/chat/release-notes/v0.3.0/backlog.png'), '/chat/release-notes/v0.3.0/backlog.png')
assert.equal(rn.safeShotUrl('https://raw.githubusercontent.com/incmak/tether/v0.3.0/ui/public/release-notes/v0.3.0/backlog.png'),
  'https://raw.githubusercontent.com/incmak/tether/v0.3.0/ui/public/release-notes/v0.3.0/backlog.png')
assert.equal(rn.safeShotUrl('/chat/release-notes/../secrets.png'), '')
assert.equal(rn.safeShotUrl('/chat/release-notes/v0.3.0/shot.webp'), '')
assert.equal(rn.safeShotUrl('javascript:alert(1)'), '')
assert.equal(rn.safeShotUrl('data:image/png;base64,AAAA'), '')
assert.equal(rn.safeShotUrl('https://evil.example.com/tracker.png'), '')
assert.equal(rn.safeShotUrl('http://raw.githubusercontent.com/incmak/tether/v0.3.0/a.png'), '')
// Encoded dot-dot segments must not escape the allowed repository prefix after URL normalization
assert.equal(rn.safeShotUrl('https://raw.githubusercontent.com/incmak/tether/%2e%2e/%2e%2e/attacker/repo/main/x.png'), '')
assert.equal(rn.safeShotUrl('https://raw.githubusercontent.com/incmak/tether/%2E%2E/%2E%2E/attacker/repo/main/x.png'), '')

// 2. Safe release URL
assert.equal(rn.safeReleaseUrl('https://github.com/incmak/tether/releases/tag/v0.3.0'),
  'https://github.com/incmak/tether/releases/tag/v0.3.0')
assert.equal(rn.safeReleaseUrl('javascript:alert(1)'), '')
assert.equal(rn.safeReleaseUrl('http://github.com/incmak/tether'), '')

// 3. Inline run parsing (bold + code without HTML injection)
assert.deepEqual(JSON.parse(JSON.stringify(rn.parseInlineRuns('Track **Targets** with `needs` and <b>raw</b>.'))), [
  { kind: 'text', text: 'Track ' },
  { kind: 'strong', text: 'Targets' },
  { kind: 'text', text: ' with ' },
  { kind: 'code', text: 'needs' },
  { kind: 'text', text: ' and <b>raw</b>.' },
])

// 4. Bundled release-notes.json validates, exact version lookup returns null on miss, and all local PNGs exist
const manifestRaw = JSON.parse(fs.readFileSync(path.join(UI, 'public/release-notes.json'), 'utf8'))
const manifest = rn.normalizeManifest(manifestRaw)
assert.ok(manifest, 'release-notes.json must normalize')
const current = rn.findRelease(manifest, '0.3.0')
assert.ok(current, 'v0.3.0 entry must be found')
assert.equal(current.version, 'v0.3.0')
assert.equal(rn.findRelease(manifest, '0.2.0'), null, 'missing older version must not fall back to v0.3.0')
assert.equal(rn.findRelease(manifest, 'v0.3.1'), null, 'missing newer version must not fall back to v0.3.0')
assert.equal(rn.findRelease(manifest)?.version, 'v0.4.0', 'omitted version returns latest')
assert.ok(rn.findRelease(manifest, '0.4.0').highlights.length >= 3, 'v0.4.0 should have highlights')
assert.equal(rn.parseReleaseMarkdown('v0.4.0', fs.readFileSync(path.join(REPO, 'docs/releases/v0.4.0.md'), 'utf8'), 'https://github.com/incmak/tether/releases/tag/v0.4.0').highlights.length, 4)
assert.ok(current.highlights.length >= 3, 'v0.3.0 should have highlights')
let shotCount = 0
for (const h of current.highlights) {
  for (const shot of h.screenshots ?? []) {
    shotCount += 1
    assert.ok(shot.src.startsWith('/chat/release-notes/'), `unexpected shot src: ${shot.src}`)
    const disk = path.join(UI, 'public', shot.src.replace(/^\/chat\//, ''))
    assert.ok(fs.existsSync(disk), `missing screenshot file: ${disk}`)
  }
}
assert.ok(shotCount >= 3, 'v0.3.0 should bundle at least 3 UI screenshots')

// 5. Curated GitHub release markdown parses into highlights, screenshots, captions, and sections
const md = fs.readFileSync(path.join(REPO, 'docs/releases/v0.3.0.md'), 'utf8')
const parsed = rn.parseReleaseMarkdown('v0.3.0', md, 'https://github.com/incmak/tether/releases/tag/v0.3.0')
assert.equal(parsed.version, 'v0.3.0')
assert.equal(parsed.title, 'Tether v0.3.0')
assert.ok(parsed.summary && parsed.summary.includes('Personal Notes'))
assert.ok(parsed.highlights && parsed.highlights.length >= 4)
const mdShots = parsed.highlights.flatMap(h => h.screenshots ?? [])
assert.equal(mdShots.length, 3)
assert.ok(mdShots.every(s => s.caption && s.src.startsWith('https://raw.githubusercontent.com/incmak/tether/v0.3.0/')))
assert.ok(parsed.sections && parsed.sections.map(s => s.title).includes('New features'))
assert.ok(parsed.sections.map(s => s.title).includes('Fixes'))

// 6. Untrusted images (including %2e%2e traversal) in external markdown are silently stripped
const hostile = rn.parseReleaseMarkdown(
  'v0.4.0',
  '## Highlights\n### Test\n![x](https://tracker.invalid/p.png)\n![y](https://raw.githubusercontent.com/incmak/tether/%2e%2e/%2e%2e/evil/repo/main/p.png)\n- Safe item',
  'https://github.com/incmak/tether/releases/tag/v0.4.0',
)
assert.equal(hostile.highlights[0].screenshots, undefined)

console.log('ok test_release_notes')
