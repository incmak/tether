// Text contrast of the accent and muted tokens (WCAG 2.2 AA: 4.5:1 for text, 3:1 for marks), for each color scheme and theme.
// The values come from the CSS and from schemes.ts, so a later token edit that fails contrast fails here. Run: node test_contrast.cjs
const { strict: assert } = require('node:assert')
const { readFileSync, readdirSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

const load = (file, require) => {
  const code = ts.transpileModule(readFileSync(file, 'utf8'), { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS } }).outputText
  const exports = {}
  runInNewContext(code, { exports, require })
  return exports
}
const tones = load('src/tones.ts')
const schemes = load('src/schemes.ts', name => { assert.equal(name, './tones'); return tones })
const { contrast, mix, luminance, accentFill, accentInk, markTone, TAG_TONES, HOVER_SHARE, TINT_SHARE } = tones
const SURFACES = ['bg', 'sidebar', 'surface', 'bubble', 'hover']
const warningShare = Number(readFileSync('src/App.css', 'utf8').match(/\.context-mark \{[^}]+var\(--error\) (\d+)%/)[1]) / 100
const tabletUsageShare = Number(readFileSync('src/TabletRail.css', 'utf8').match(/\.tablet-rail-attention \{[^}]+var\(--attention\) (\d+)%/)[1]) / 100
const compactRollups = readFileSync('src/SidebarCompact.css', 'utf8').match(/:is\(\.side-mode-count, \.rollup\) \{([^}]*)\}/)[1]
const compactPillFill = Number(compactRollups.match(/var\(--attention\) (\d+)%, transparent/)[1]) / 100
const compactPillInk = Number(compactRollups.match(/var\(--attention\) (\d+)%, var\(--text\)/)[1]) / 100
// Tab and session colors (App.css): a light-theme set and a dark-theme set. Each dot is a mark (3:1); the swatch tick is --bg.
const appCss = readFileSync('src/App.css', 'utf8')
const tagSet = block => Object.fromEntries([...block.matchAll(/--tag-([a-z]+):\s*(#[0-9a-f]{6})/g)].map(m => [m[1], m[2]]))
const tagLight = tagSet(appCss.match(/^:root \{ (--tag-[^}]*)\}/m)[1])
const tagDark = tagSet(appCss.match(/^:root\[data-theme="dark"\] \{ (--tag-[^}]*)\}/m)[1])
assert.deepEqual(tagSet(appCss.match(/:root:not\(\[data-theme="light"\]\) \{ (--tag-[^}]*)\}/)[1]), tagDark, 'App.css: the two dark tag blocks hold the same colors')
assert.deepEqual(Object.keys(tagLight), ['red', 'orange', 'yellow', 'green', 'blue', 'purple'], 'App.css: every tag color has a light value')
assert.deepEqual(Object.keys(tagDark), Object.keys(tagLight), 'App.css: every tag color has a dark value')
assert.deepEqual({ ...TAG_TONES.light }, tagLight, 'tones.ts TAG_TONES.light and App.css hold the same colors')
assert.deepEqual({ ...TAG_TONES.dark }, tagDark, 'tones.ts TAG_TONES.dark and App.css hold the same colors')
// The dots of a layout theme, as applyLayoutTheme makes them: the set for its mode, moved as far as its surfaces need.
const layoutTags = surfaces => Object.fromEntries(Object.entries(luminance(surfaces[0]) < 0.2 ? tagDark : tagLight).map(([tag, colour]) => [tag, markTone(colour, surfaces)]))

// One palette: { bg, sidebar, surface, bubble, hover, muted, accent, accentText, fill, ink }.
function check(name, p) {
  const at = (what, a, b, low) => assert.ok(contrast(a, b) >= low, `${name}: ${what} is ${contrast(a, b).toFixed(2)}:1 (${a} on ${b}), needs ${low}:1`)
  at('text on a filled control', p.accentText, p.fill, 4.5)
  at('text on a hovered filled control', p.accentText, mix(p.fill, '#000000', HOVER_SHARE), 4.5)
  const warning = mix(p.error ?? (luminance(p.bg) < 0.2 ? darkSet.error : light.error), p.text, warningShare)
  for (const key of ['sidebar', 'hover']) at(`context warning on ${key}`, warning, p[key], 4.5)
  const attention = p.attention ?? (luminance(p.bg) < 0.2 ? darkSet.attention : light.attention)
  const usage = mix(attention, p.text, tabletUsageShare)
  at('tablet plan usage on sidebar', usage, p.sidebar, 4.5)
  for (const surface of ['sidebar', 'hover', 'surface']) {
    at(`tablet count pill on ${surface}`, mix(attention, p.text, compactPillInk), mix(attention, p[surface], compactPillFill), 4.5)
  }
  for (const [tag, colour] of Object.entries(p.tags ?? (luminance(p.bg) < 0.2 ? tagDark : tagLight))) {
    for (const key of SURFACES) if (p[key]) at(`${tag} color dot on ${key}`, colour, p[key], 3)
    at(`tick on the ${tag} swatch`, p.bg, colour, 3)
  }
  for (const key of SURFACES) {
    at(`accent text on ${key}`, p.ink, p[key], 4.5)
    at(`accent text on an accent tint of ${key}`, p.ink, mix(p.accent, p[key], TINT_SHARE), 4.5)
    at(`accent mark on ${key}`, p.accent, p[key], 3)
    // Muted text sits on every surface, also on a hovered or selected row (B474: the 'from' line). A layout theme may leave a surface out.
    if (p[key]) at(`muted text on ${key}`, p.muted, p[key], 4.5)
  }
}
const vars = text => Object.fromEntries([...text.matchAll(/--([a-z-]+):\s*(#[0-9a-f]{6})\b/g)].map(m => [m[1], m[2]]))
const palette = v => ({ bg: v.bg, sidebar: v.sidebar, surface: v.surface, bubble: v.bubble, hover: v.hover, muted: v.muted, text: v.text, accent: v.accent, accentText: v['accent-text'], fill: v['accent-fill'], ink: v['accent-ink'] })
let checked = 0

// 1. The built-in palette, as index.css states it.
const css = readFileSync('src/index.css', 'utf8')
const light = vars(css.match(/^:root \{([^}]*)\}/m)[1])
const darkAuto = vars(css.match(/:root:not\(\[data-theme="light"\]\) \{([^}]*)\}/)[1])
const darkSet = vars(css.match(/^:root\[data-theme="dark"\] \{([^}]*)\}/m)[1])
assert.deepEqual(darkAuto, darkSet, 'index.css: the two dark blocks hold the same tokens')
for (const [name, v] of [['claude light (index.css)', light], ['claude dark (index.css)', { ...light, ...darkSet }]]) { check(name, palette(v)); checked++ }

// 2. Each scheme, as schemes.ts writes it to the page.
for (const scheme of schemes.SCHEMES) for (const mode of ['light', 'dark']) {
  const t = scheme[mode], made = vars(schemes.tones(t))
  check(`${scheme.id} ${mode}`, { ...t, fill: made['accent-fill'], ink: made['accent-ink'] }); checked++
  // "claude" adds no style: index.css must hold the same values.
  if (scheme.id === 'claude') {
    const own = palette(mode === 'light' ? light : { ...light, ...darkSet })
    assert.deepEqual(own, { ...Object.fromEntries(SURFACES.map(key => [key, t[key]])), muted: t.muted, text: t.text, accent: t.accent, accentText: t.accentText, fill: made['accent-fill'], ink: made['accent-ink'] }, `index.css and schemes.ts differ for claude ${mode}`)
  }
}

// 3. The built-in layout themes: applyLayoutTheme makes the two tones with the same functions.
const themes = [...readFileSync('src/layouts.ts', 'utf8').matchAll(/theme: \{ (bg: '#[^}]+) \}/g)].map(m => Object.fromEntries([...m[1].matchAll(/(\w+): '(#[0-9a-f]{6})'/g)].map(x => [x[1], x[2]])))
assert.ok(themes.length >= 3, 'found the layout themes')
themes.forEach((t, index) => {
  check(`layout theme ${index + 1}`, { ...t, fill: accentFill(t.accent, t.accentText), ink: accentInk(t.accent, SURFACES.map(key => t[key])), tags: layoutTags(SURFACES.map(key => t[key] ?? t.bg)) }); checked++
})

// 3b. Custom layout themes: the importer takes any background whose text reaches 4.5:1. A mid-grey fails both fixed sets
// (review of db6f78f0: orange on #888888, red on #717171), so the dots move. Sidebar defaults to bg, bubble and hover to line.
const dots = (name, t, tags) => {
  for (const [tag, colour] of Object.entries(tags)) for (const key of SURFACES) {
    const surface = t[key] ?? (key === 'sidebar' ? t.bg : t.line)
    assert.ok(contrast(colour, surface) >= 3, `${name}: ${tag} color dot on ${key} is ${contrast(colour, surface).toFixed(2)}:1 (${colour} on ${surface}), needs 3:1`)
  }
}
const customTheme = bg => {
  const text = contrast('#000000', bg) >= contrast('#ffffff', bg) ? '#000000' : '#ffffff'
  return { bg, surface: bg, text, line: mix(text, bg, 0.12) }
}
const custom = t => layoutTags(SURFACES.map(key => t[key] ?? (key === 'sidebar' ? t.bg : t.line)))
const hsl = (h, s, l) => '#' + [0, 8, 4].map(n => { const k = (n + h / 30) % 12, a = s * Math.min(l, 1 - l); return Math.round(255 * (l - a * Math.max(-1, Math.min(k - 3, 9 - k, 1)))).toString(16).padStart(2, '0') }).join('')
const greys = Array.from({ length: 256 }, (_, v) => '#' + v.toString(16).padStart(2, '0').repeat(3))
const hues = Array.from({ length: 12 }, (_, i) => [0.35, 0.45, 0.55, 0.65].map(l => hsl(i * 30, 0.45, l))).flat()
for (const bg of ['#888888', '#717171', ...greys, ...hues]) { const t = customTheme(bg); dots(`custom layout on ${bg}`, t, custom(t)); checked++ }
// The guarantee: when the layout's text reads (4.5:1) on all five surfaces, every dot reaches 3:1. Random layouts, fixed seed.
let seed = 7
const random = () => { seed = (seed + 0x6d2b79f5) | 0; let x = Math.imul(seed ^ (seed >>> 15), 1 | seed); x = (x + Math.imul(x ^ (x >>> 7), 61 | x)) ^ x; return ((x ^ (x >>> 14)) >>> 0) / 4294967296 }
const anyHex = () => '#' + Math.floor(random() * 0x1000000).toString(16).padStart(6, '0')
let readable = 0
for (let i = 0; i < 1000000 && readable < 300; i++) {
  const t = { bg: anyHex(), sidebar: anyHex(), surface: anyHex(), bubble: anyHex(), hover: anyHex(), text: anyHex() }
  if (!SURFACES.every(key => contrast(t.text, t[key]) >= 4.5)) continue
  readable++; dots(`random layout ${i}`, t, custom(t)); checked++
}
assert.equal(readable, 300, 'found 300 random layouts whose text reads on every surface')
// The limit (B869): the importer checks text on bg and surface only. A white page with a #555555 sidebar imports, its text
// fails on the sidebar, and no colour reaches 3:1 on both, so the dots stay under 3:1 there too.
const split = { bg: '#ffffff', surface: '#ffffff', sidebar: '#555555', line: '#ffffff' }
assert.ok(contrast('#000000', split.sidebar) < 4.5 && contrast('#ffffff', split.bg) < 4.5, 'no text colour reads on both')
assert.throws(() => dots('white page, #555555 sidebar', split, custom(split)), /needs 3:1/)
assert.throws(() => dots('custom #888888, fixed light set', customTheme('#888888'), tagLight), /red color dot on bg is 1\.47:1/)
assert.throws(() => dots('custom #717171, fixed dark set', customTheme('#717171'), tagDark), /red color dot on bg is 2\.32:1/)

// 4. The check is real: the old pair fails, and the functions change only what fails.
assert.throws(() => check('old claude light', { ...palette(light), fill: '#c96442', ink: '#c96442', hover: '#e4e1d8' }), /text on a filled control is 3\.76:1/)
assert.throws(() => check('old claude light muted', { ...palette(light), muted: '#6c6a62' }), /muted text on bubble is 4\.38:1/)
assert.throws(() => check('old tag colors', { ...palette(light), tags: { yellow: '#e2a336' } }), /yellow color dot on bg is 2\.02:1/)
assert.equal(accentFill('#3b5bab', '#ffffff'), '#3b5bab', 'a passing accent stays as it is')
assert.notEqual(accentFill('#c96442', '#fffaf5'), '#c96442')

// 5. The rules that use the tokens. Text takes --accent-ink; a fill under --accent-text is --accent-fill.
const share = Number(readFileSync('src/controls.css', 'utf8').match(/--accent-hover: color-mix\(in srgb, var\(--accent-fill\) (\d+)%, #000\)/)[1]) / 100
assert.equal(share, HOVER_SHARE, 'controls.css --accent-hover and tones.ts HOVER_SHARE match')
for (const file of readdirSync('src').filter(name => name.endsWith('.css'))) {
  for (const [, selector, body] of readFileSync(`src/${file}`, 'utf8').matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    const where = `${file}: ${selector.trim().slice(0, 80)}`
    assert.ok(!/(^|[^-\w])color:\s*var\(--accent[,)]/.test(body), `${where}: accent-colored text must use --accent-ink`)
    if (/(^|[^-\w])color:\s*var\(--accent-text\)/.test(body)) assert.ok(!/background(-color)?:\s*var\(--accent\)/.test(body), `${where}: text on an accent fill must use --accent-fill`)
    if (/(^|[^-\w])color:\s*var\(--accent-ink\)/.test(body)) for (const [, percent] of body.matchAll(/background(?:-color)?:[^;]*color-mix\(in srgb, var\(--accent\) (\d+)%/g)) {
      assert.ok(Number(percent) / 100 <= TINT_SHARE, `${where}: an accent tint under accent text can be ${TINT_SHARE * 100}% at most`)
    }
  }
}
assert.ok(!/var\(--accent\)/.test(readFileSync('src/SourceEditor.tsx', 'utf8')), 'SourceEditor.tsx: link text uses --accent-ink')

console.log(`contrast: ${checked} palettes pass`)
