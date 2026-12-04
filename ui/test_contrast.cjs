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
const { contrast, mix, luminance, accentFill, accentInk, markTone, markGrounds, groundTones, MARK_TINTS, TAG_TONES, HOVER_SHARE, TINT_SHARE } = tones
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
// The dots of a built-in layout theme, as applyLayoutTheme makes them: the set for its mode, moved as far as its grounds
// need. Each colour has one tone on every ground there.
const layoutTags = t => Object.fromEntries(Object.entries(luminance(t.bg) < 0.2 ? tagDark : tagLight).map(([tag, colour]) => {
  const tones = groundTones(colour, markGrounds({ bg: t.bg, surface: t.surface, sidebar: t.sidebar ?? t.bg, hover: t.hover ?? t.line, accent: t.accent, attention: t.attention }))
  assert.equal(new Set(Object.values(tones)).size, 1, `layout theme on ${t.bg}: ${tag} has one tone`)
  return [tag, tones.page]
}))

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
  check(`layout theme ${index + 1}`, { ...t, fill: accentFill(t.accent, t.accentText), ink: accentInk(t.accent, SURFACES.map(key => t[key])), tags: layoutTags(t) }); checked++
})

// 3b. Custom layout themes. The importer takes any layout whose text reaches 4.5:1 on bg and surface; nothing else is
// checked. Each dot gets a tone for each ground it sits on (tones.ts markGrounds, groundTones): the page (also the swatch,
// whose tick is --bg), the sidebar, a hovered or selected row, and the tints rows paint over the sidebar. Sidebar
// defaults to bg, hover to line (layouts.ts applyLayoutTheme).
const groundsOf = t => {
  const sidebar = t.sidebar ?? t.bg, accent = t.accent ?? t.text
  return markGrounds({ bg: t.bg, surface: t.surface, sidebar, hover: t.hover ?? t.line, accent, attention: t.attention ?? accent })
}
const setOf = t => luminance(t.bg) < 0.2 ? tagDark : tagLight
// Every dot on every ground, and the swatch tick (--bg) on the page tone.
const dots = (name, t, toneOf) => {
  const grounds = groundsOf(t)
  for (const [tag, colour] of Object.entries(setOf(t))) {
    const tones = toneOf(colour, grounds)
    for (const [ground, colours] of Object.entries(grounds)) for (const surface of colours) {
      assert.ok(contrast(tones[ground], surface) >= 3, `${name}: ${tag} color dot on ${ground} is ${contrast(tones[ground], surface).toFixed(2)}:1 (${tones[ground]} on ${surface}), needs 3:1`)
    }
    assert.ok(contrast(t.bg, tones.page) >= 3, `${name}: tick on the ${tag} swatch is ${contrast(t.bg, tones.page).toFixed(2)}:1, needs 3:1`)
  }
}
// One tone for all grounds, as before round 4: it fails when the grounds have no common tone.
const oneTone = (colour, grounds) => { const tone = markTone(colour, Object.values(grounds).flat()); return Object.fromEntries(Object.keys(grounds).map(key => [key, tone])) }
const customTheme = bg => {
  const text = contrast('#000000', bg) >= contrast('#ffffff', bg) ? '#000000' : '#ffffff'
  return { bg, surface: bg, text, line: mix(text, bg, 0.12) }
}
const hsl = (h, s, l) => '#' + [0, 8, 4].map(n => { const k = (n + h / 30) % 12, a = s * Math.min(l, 1 - l); return Math.round(255 * (l - a * Math.max(-1, Math.min(k - 3, 9 - k, 1)))).toString(16).padStart(2, '0') }).join('')
const greys = Array.from({ length: 256 }, (_, v) => '#' + v.toString(16).padStart(2, '0').repeat(3))
const hues = Array.from({ length: 12 }, (_, i) => [0.35, 0.45, 0.55, 0.65].map(l => hsl(i * 30, 0.45, l))).flat()
for (const bg of ['#888888', '#717171', ...greys, ...hues]) { dots(`custom layout on ${bg}`, customTheme(bg), groundTones); checked++ }
// Layouts whose sidebar and page need different tones (review of f6f80886): a white page with a #555555 or #585858 sidebar,
// and a dark page with a light sidebar. One tone for all grounds fails each of them; a tone for each ground passes.
const splits = [
  ['white page, #555555 sidebar', { bg: '#ffffff', surface: '#ffffff', sidebar: '#555555', text: '#000000', line: '#e0e0e0' }],
  ['white page, #585858 sidebar', { bg: '#ffffff', surface: '#ffffff', sidebar: '#585858', text: '#000000', line: '#ffffff' }],
  ['dark page, #d0d0d0 sidebar', { bg: '#111111', surface: '#111111', sidebar: '#d0d0d0', text: '#ffffff', line: '#333333' }],
]
for (const [name, t] of splits) {
  assert.throws(() => dots(`${name}, one tone`, t, oneTone), /needs 3:1/)
  dots(name, t, groundTones); checked++
}
// A colour that one tone serves keeps that one tone on every ground, so layouts that passed before look the same.
for (const bg of ['#ffffff', '#1f1f1f', '#888888']) for (const colour of Object.values(setOf({ bg }))) {
  const tones = groundTones(colour, groundsOf(customTheme(bg)))
  assert.equal(new Set(Object.values(tones)).size, 1, `custom layout on ${bg}: ${colour} keeps one tone`)
}
// The guarantee: every layout the importer accepts. Random layouts, fixed seed; every other colour is random too.
let seed = 7
const random = () => { seed = (seed + 0x6d2b79f5) | 0; let x = Math.imul(seed ^ (seed >>> 15), 1 | seed); x = (x + Math.imul(x ^ (x >>> 7), 61 | x)) ^ x; return ((x ^ (x >>> 14)) >>> 0) / 4294967296 }
const anyHex = () => '#' + Math.floor(random() * 0x1000000).toString(16).padStart(6, '0')
let accepted = 0, split = 0
for (let i = 0; i < 1000000 && accepted < 2000; i++) {
  const t = { bg: anyHex(), sidebar: anyHex(), surface: anyHex(), hover: anyHex(), line: anyHex(), text: anyHex(), accent: anyHex(), attention: anyHex() }
  if (contrast(t.text, t.bg) < 4.5 || contrast(t.text, t.surface) < 4.5) continue
  accepted++; dots(`random layout ${i}`, t, groundTones); checked++
  try { dots('one tone', t, oneTone) } catch { split++ }
}
assert.equal(accepted, 2000, 'found 2000 random layouts that the importer accepts')
assert.ok(split > 100, `one tone for all grounds fails some of them (${split})`)
// The tints in markGrounds are the ones the CSS paints.
const tint = (file, rule) => Number(readFileSync(`src/${file}`, 'utf8').match(rule)[1]) / 100
assert.equal(tint('App.css', /\.pane-children button\.picked, \.session-main\.picked \{[^}]*?background: color-mix\(in srgb, var\(--accent\) (\d+)%, transparent/), MARK_TINTS.picked, 'App.css .picked tint and tones.ts MARK_TINTS.picked match')
assert.equal(tint('App.css', /li\.drop-over > \.swipe-row > \.session-row \{[^}]*var\(--accent\) (\d+)%, var\(--sidebar\)/), MARK_TINTS.drop, 'App.css .drop-over tint and MARK_TINTS.drop match')
assert.equal(tint('HelperTabs.css', /\.task-row\.needs\.child \{[^}]*var\(--attention\) (\d+)%, var\(--sidebar\)/), MARK_TINTS.needs, 'HelperTabs.css .needs tint and MARK_TINTS.needs match')
// Each MARK_GROUNDS rule is a rule of the CSS that paints its ground (or clears it), so a renamed rule fails here.
const allCss = readdirSync('src').filter(name => name.endsWith('.css')).map(name => readFileSync(`src/${name}`, 'utf8').replace(/\/\*[\s\S]*?\*\//g, '')).join('\n')
const painted = new Map()
for (const [, selector, body] of allCss.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
  const key = selector.trim().replace(/\s+/g, ' '), fill = body.match(/background(?:-color)?:\s*([^;]+)/)?.[1]
  if (fill) painted.set(key, [...painted.get(key) ?? [], fill])
}
const paints = { page: /var\(--(bg|surface)\)/, sidebar: /var\(--sidebar\)/, hover: /var\(--hover\)/, picked: /var\(--accent\) \d+%, transparent/, drop: /var\(--accent\) \d+%, var\(--sidebar\)/, needs: /var\(--attention\) \d+%, var\(--sidebar\)/, inherit: /transparent/ }
// A copy that joins two CSS rules: the open tab's pill paints --bg, and the picked tint of its button lies over it.
const joined = { '.pane-tabs.has-pill button.active.picked': [['.pane-tab-pill', 'page'], ['.pane-tabs button.picked, .pane-tabs.has-pill button.picked', 'picked']] }
const marks = [...readFileSync('src/layouts.ts', 'utf8').match(/MARK_GROUNDS[^=]*= \[([\s\S]*?)\n\]/)[1].matchAll(/\['(\w+)', '([^']+)'\]/g)]
assert.ok(marks.length >= 20, 'found the MARK_GROUNDS rules')
for (const [, ground, selector] of marks.flatMap(([all, ground, selector]) => joined[selector] ? joined[selector].map(([part, kind]) => [all, kind, part]) : [[all, ground, selector]])) {
  const fills = painted.get(selector)
  assert.ok(fills, `layouts.ts MARK_GROUNDS: no CSS rule ${selector} paints a ground`)
  assert.ok(fills.some(fill => paints[ground].test(fill)), `layouts.ts MARK_GROUNDS: ${selector} paints ${fills.join(' or ')}, not the ${ground} ground`)
}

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
