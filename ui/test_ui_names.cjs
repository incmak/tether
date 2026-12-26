// B120: the build gives a label that holds a name a fixed form (uiNames.ts), and the usage log reads that form
// (src/uiUsage.ts). Run: cd ui && node test_ui_names.cjs
const fs = require('node:fs')
const path = require('node:path')
const esbuild = require('esbuild')

const load = entry => {
  const code = esbuild.buildSync({ entryPoints: [path.join(__dirname, entry)], bundle: true, write: false, format: 'cjs', platform: 'node', external: ['typescript', 'vite'], logLevel: 'silent' }).outputFiles[0].text
  const module = { exports: {} }
  new Function('module', 'exports', 'require', code)(module, module.exports, require)
  return module.exports
}
const { withUiNames } = load('uiNames.ts')

let failed = 0
const check = (name, got, want) => { if (got === want) console.log(`ok ${name}`); else { failed++; console.log(`FAIL ${name}: got ${JSON.stringify(got)}, want ${JSON.stringify(want)}`) } }

// Build one attribute, run it with the values, and return what the log would read.
function logged(expression, values = {}, before = '', attribute = 'aria-label') {
  const source = `export function C(props) { const {${Object.keys(values).join(',')}} = props.values; ${before} return <button ${attribute}={${expression}} /> }`
  const js = esbuild.transformSync(withUiNames(source, 'C.tsx') ?? source, { loader: 'tsx', jsxFactory: 'h', format: 'cjs' }).code
  const module = { exports: {} }
  new Function('module', 'exports', 'h', 'paneTitle', 'words', js)(module, module.exports, (_tag, props) => props, pane => pane.title, { pane: 'tab' })
  const props = module.exports.C({ values })
  return props[attribute === 'title' ? 'data-ui-title' : 'data-ui-label'] ?? props[attribute]
}

check('a name in a template', logged('`Pin ${paneTitle(pane)}`', { pane: { title: 'Fix login' } }), 'Pin …')
check('both sides of a condition', logged('pinned ? `Unpin ${title}` : `Pin ${title}`', { pinned: false, title: 'Fix login' }), 'Pin …')
check('a fixed word from a table and a count stay', logged('`Close ${words.pane}, ${tabs.length} more`', { tabs: [1] }), 'Close tab, 1 more')
check('a condition between literals stays', logged('`${open ? \'Hide\' : \'Show\'} ${title}`', { open: true, title: 'Fix login' }), 'Hide …')
check('a label built in a const', logged('label', { title: 'Fix login' }, 'const label = `Open ${title}`;'), 'Open …')
check('a joined list', logged('named', { title: 'Fix login', picked: true }, "const named = [title, picked && 'selected'].filter(Boolean).join(', ');"), '…, selected')
check('a bare title', logged('chat.title', { chat: { title: 'Fix login' } }), '…')
check('a fallback after a bare title', logged("chat.title || 'Chat'", { chat: { title: '' } }), 'Chat')
check('a title attribute', logged('`Remove ${item.name}`', { item: { name: 'Fix login' } }, '', 'title'), 'Remove …')
check('a list from elsewhere', logged("item.waiting.join(', ')", { item: { waiting: ['Fix login'] } }), '…')
check('an empty spread adds nothing', logged("['Backlog', ...notes].join(', ')", { notes: [] }), 'Backlog')
check('empty entries in a spread add nothing', logged("['Backlog', ...notes].filter(Boolean).join(', ')", { notes: ['', false] }), 'Backlog')
check('an entry of a fixed table stays', withUiNames('const a = SCREENS.map(({ label }) => <button aria-label={on ? `${label}, ${waiting} new` : label} />)', 'a.tsx').includes('data-ui-label={((on) ? ((label) + ", " + ((waiting) || (waiting) === 0 ? "…" : "") + " new") : (label))}'), true)
check('a part of a fixed table stays', logged('key ? `${title} (${key})` : title', { kind: 'a' }, "const PANELS = { a: { title: 'Files' } }; const { title, key } = PANELS[kind];"), 'Files')
check('a false part adds nothing', logged("['Files', extra && `${extra} new`].filter(Boolean).join(', ')", { extra: '' }), 'Files')
check('an empty value stays empty', logged('item.name', { item: { name: '' } }), '')
check('a name in an object', logged('item.label', { item: { label: 'Pin to acme project' } }), '…')
check('a trimmed template', logged('`Branch ${repo.branch} ${repo.upstream ?? \'\'}`.trim()', { repo: { branch: 'main' } }), 'Branch …')
check('a comment in a multiline condition', logged('open // why\n ? `Hide ${title}` : `Show ${title}`', { open: true, title: 'x' }), 'Hide …')
check('a prop is left to its caller', withUiNames('function C({ label }) { return <button aria-label={label} /> }', 'a.tsx'), null)
check('a prop shadows an outer const', withUiNames('const label = `a ${b}`; function C({ label }) { return <button aria-label={label} /> }', 'a.tsx'), null)
check('a literal is left as it is', withUiNames('const a = <button aria-label="Close" title={open ? \'A\' : \'B\'} />', 'a.tsx'), null)
check('a component prop gets no attribute', withUiNames('const a = <Item label={`Pin ${title}`} />', 'a.tsx'), null)
check('a value from a hook keeps its name', withUiNames('function C() { const home = useHost(); return <button aria-label={`Back to ${home}`} /> }', 'a.tsx').includes('data-ui-label={("Back to " + ((home) || (home) === 0 ? "…" : ""))}'), true)
// No component may get a second copy of a hook call: it stops the page (React error 310).
const src = path.join(__dirname, 'src')
const hooks = code => (code.match(/\buse(?:[A-Z0-9]\w*)?\(/g) ?? []).length
const copied = fs.readdirSync(src, { recursive: true }).filter(file => file.endsWith('.tsx') && !file.endsWith('.test.tsx')).filter(file => {
  const code = fs.readFileSync(path.join(src, file), 'utf8')
  const out = withUiNames(code, file)
  return out !== null && hooks(out) !== hooks(code)
})
check('no component gets a second copy of a hook call', copied.join(' '), '')
check('lines keep their numbers', withUiNames('const a = <button\n  aria-label={`Pin ${title}`}\n/>', 'a.tsx').split('\n').length, 3)
console.log(failed ? `${failed} failed` : 'all passed')
process.exitCode = failed ? 1 : 0
