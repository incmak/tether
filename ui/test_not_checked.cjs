// B1546: the "Not checked:" line. notChecked.ts (chat callout, review card) and server/attention.py not_checked_text
// (notification) read the same cases the same way, and Markdown wraps the label line and its list in one red aside.
// Run: node test_not_checked.cjs
const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { execFileSync } = require('node:child_process')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

const mod = {}
runInNewContext(ts.transpileModule(readFileSync('src/notChecked.ts', 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText, { exports: mod })
const { notCheckedText, separateNotChecked, remarkNotChecked, checkRequest, addCheckRequest } = mod

// [reply, what the line says it skipped (null: no line)]
const CASES = [
  ['Not checked: checked 5 of 70', 'checked 5 of 70'],
  ['**Not checked:** the `rules` 6-70', 'the rules 6-70'],
  ['**Not checked**: logs', 'logs'],
  ['- Not checked: logs', 'logs'],
  ['> not checked: logs', 'logs'],
  ['Compared 5 practices.\nNot checked: checked 5 of 70', 'checked 5 of 70'],
  ['Not checked:\n- logs\n- metrics\n\nMore.', 'logs; metrics'],
  ['Not checked:\n\n1. logs\n2. metrics', 'logs; metrics'],
  ['**Not checked:**\nthe Codex screens', 'the Codex screens'],
  ['Not checked: first\nNot checked: second', 'first'],
  ['I have not checked: the logs', null],
  ['"Not checked:" marks a gap', null],
  ['`Not checked:` marks a gap', null],
  ['```\nNot checked: inside a fence\n```', null],
  ['Not checked thing: x', null],
  ['All checked.', null],
  ['', null],
]
for (const [reply, want] of CASES) assert.equal(notCheckedText(reply), want, JSON.stringify(reply))
assert.equal(notCheckedText('Not checked: ' + 'x'.repeat(200)), 'x'.repeat(159) + '…')

// The server reads every case the same way.
const python = execFileSync('python3', ['-c', [
  'import json, sys; sys.path.insert(0, "../server"); import attention',
  'print(json.dumps([attention.not_checked_text(reply) for reply in json.load(sys.stdin)]))',
].join('\n')], { input: JSON.stringify(CASES.map(([reply]) => reply)) })
assert.deepEqual(JSON.parse(String(python)), CASES.map(([, want]) => want), 'server/attention.py agrees')

// The callout's button: one line per skipped item, below an existing draft, and only once.
const request = checkRequest([{ text: 'the Codex\n screens', item: false }, { text: 'logs', item: true }, { text: ' ', item: true }])
assert.equal(request, 'Please check what you did not check:\nthe Codex screens\n- logs')
assert.equal(checkRequest([]), '')
assert.equal(addCheckRequest('', request), request)
assert.equal(addCheckRequest('1A\n', request), `1A\n${request}`)
assert.equal(addCheckRequest(`1A\n${request}`, request), `1A\n${request}`)
assert.equal(addCheckRequest('1A', ''), '1A')

// A label line inside a paragraph gets a paragraph of its own; fences, quotes and indented lines stay as they are.
assert.equal(separateNotChecked('Done.\nNot checked: logs'), 'Done.\n\nNot checked: logs')
assert.equal(separateNotChecked('Done.\n\nNot checked: logs'), 'Done.\n\nNot checked: logs')
assert.equal(separateNotChecked('```\nx\nNot checked: logs\n```'), '```\nx\nNot checked: logs\n```')
assert.equal(separateNotChecked('Done.\n> Not checked: logs'), 'Done.\n> Not checked: logs')
assert.equal(separateNotChecked('Done.\n    Not checked: logs'), 'Done.\n    Not checked: logs')

;(async () => {
  const React = require('react')
  const { renderToStaticMarkup } = require('react-dom/server')
  const { default: Markdown } = await import('react-markdown')
  const { default: remarkGfm } = await import('remark-gfm')
  const html = text => renderToStaticMarkup(React.createElement(Markdown, {
    remarkPlugins: [remarkGfm, remarkNotChecked],
    components: { aside: ({ node, ...props }) => React.createElement('aside', { ...props, 'data-label': 'Not checked' }) },
  }, separateNotChecked(text)))
  const ASIDE = '<aside class="not-checked" data-label="Not checked">'

  assert.equal(html('Compared 5 practices.\nNot checked: checked **5** of 70'),
    `<p>Compared 5 practices.</p>\n${ASIDE}<p>checked <strong>5</strong> of 70</p></aside>`)
  assert.equal(html('**Not checked:**\n- logs\n- metrics\n\nAfter.'),
    `${ASIDE}<ul>\n<li>logs</li>\n<li>metrics</li>\n</ul></aside>\n<p>After.</p>`)
  assert.equal(html('Not checked:\n\nthe Codex screens\n\n- one\n\nAfter.'),
    `${ASIDE}<p>the Codex screens</p><ul>\n<li>one</li>\n</ul></aside>\n<p>After.</p>`)
  assert.equal(html('**Not checked**: logs'), `${ASIDE}<p>logs</p></aside>`)
  assert.equal(html('**Not checked: logs**'), `${ASIDE}<p><strong>logs</strong></p></aside>`)
  assert.equal(html('- Not checked: logs'), `<ul>\n<li>\n${ASIDE}<p>logs</p></aside>\n</li>\n</ul>`)
  for (const plain of ['I have not checked: the logs', '"Not checked:" marks a gap', '`Not checked:` marks a gap',
    '```\nNot checked: x\n```', 'Not checked thing: x']) {
    assert.ok(!html(plain).includes('<aside'), plain)
  }
  console.log(`test_not_checked: ${CASES.length} cases ok, server agrees, Markdown wraps the callout`)
})().catch(error => { console.error(error); process.exit(1) })
