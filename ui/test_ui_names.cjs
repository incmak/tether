// B120: the build gives a label that holds a name a fixed form (uiNames.ts), and the usage log reads that form
// (src/uiName.ts). Run: cd ui && node test_ui_names.cjs
const path = require('node:path')
const esbuild = require('esbuild')

const load = entry => {
  const code = esbuild.buildSync({ entryPoints: [path.join(__dirname, entry)], bundle: true, write: false, format: 'cjs', platform: 'node', external: ['typescript', 'vite'], logLevel: 'silent' }).outputFiles[0].text
  const module = { exports: {} }
  new Function('module', 'exports', 'require', code)(module, module.exports, require)
  return module.exports
}
const { withUiNames } = load('uiNames.ts')
const { uiName, fixedName } = load('src/uiName.ts')

let failed = 0
const check = (name, got, want) => { if (got === want) console.log(`ok ${name}`); else { failed++; console.log(`FAIL ${name}: got ${JSON.stringify(got)}, want ${JSON.stringify(want)}`) } }

// Build one attribute, run it with the values, and return what the log would store.
function logged(expression, values = {}, before = '', attribute = 'aria-label') {
  const source = `export function C(props) { const {${Object.keys(values).join(',')}} = props.values; ${before} return <button ${attribute}={${expression}} /> }`
  const built = withUiNames(source, 'C.tsx', 'x') ?? source
  const js = esbuild.transformSync(built.replace(/^import \{ uiName as __uiName \} from 'x'; /, ''), { loader: 'tsx', jsxFactory: 'h', format: 'cjs' }).code
  const module = { exports: {} }
  new Function('module', 'exports', 'h', '__uiName', 'paneTitle', 'words', js)(module, module.exports, (_tag, props) => props, uiName, pane => pane.title, { pane: 'tab' })
  return fixedName(module.exports.C({ values })[attribute])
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
check('a prop keeps the form its caller recorded', (() => { uiName('Actions for Fix login', 'Actions for …'); return fixedName('Actions for Fix login') })(), 'Actions for …')
check('a literal is not wrapped', withUiNames('const a = <button aria-label="Close" title={open ? \'A\' : \'B\'} />', 'a.tsx', 'x'), null)
check('lines keep their numbers', withUiNames('const a = <button\n  aria-label={`Pin ${title}`}\n/>', 'a.tsx', 'x').split('\n').length, 3)
console.log(failed ? `${failed} failed` : 'all passed')
process.exitCode = failed ? 1 : 0
