const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

async function main() {
  const packages = ['@tiptap/markdown', 'micromark', 'micromark-extension-gfm-footnote']
  const modules = await Promise.all(packages.map(name => import(name)))
  const imports = Object.fromEntries(packages.map((name, index) => [name, modules[index]]))
  const exports = {}
  const { outputText } = ts.transpileModule(readFileSync(`${__dirname}/src/richSafety.ts`, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  })
  runInNewContext(outputText, { exports, require: name => imports[name] ?? require(name) })

  const html = [
    '<p><b>x</b></p>',
    'Press <kbd>Enter</kbd>.',
    '<!-- c -->',
    'Use <PATH>.',
    'Choose <session-id>.',
    'First<br>second',
    '# Heading <i>with markup</i>',
    '> A quote with <u>markup</u>',
    '- Parent\n  - Child with <u>markup</u>',
    '- [ ] x <u>t</u>',
    '1. First with <u>markup</u>',
    '| <u>Header</u> |\n| --- |\n| Cell |',
    '| Header |\n| --- |\n| <u>Cell</u> |',
  ]
  const allowed = [
    '',
    'A plain note.\n\n# Heading\n\n- A list',
    'a < b and c > d',
    '<https://example.com>',
    '`<div>`',
    '```html\n<div>\n```',
    '&gt; and &lt;div&gt;',
    'First\n\n---\n\nSecond',
    '---\n\nThere is no closing delimiter.',
    '```md\n[^1]: note\n```',
    '    [^1]: an indented code example',
    '`[^1]: an inline code example`',
    '\\[^1]: an escaped marker',
    'A footnote reference [^1] without a definition.',
    '[link]: https://example.com',
  ]
  const cases = [
    ...html.map(text => [text, ['html']]),
    ...allowed.map(text => [text, []]),
    ['---\ntitle: x\n---\n\n# Note', ['frontMatter']],
    ['---\r\ntitle: x\r\n...\r\n\r\n# Note', ['frontMatter']],
    ['[^1]: note', ['footnote']],
    ['[^first]: note\n[^second]: another', ['footnote']],
    ['[^1]: This definition has several words.', ['footnote']],
    ['> - [^details]: A footnote inside a quoted list.', ['footnote']],
    ['---\ntitle: x\n---\n\n# <b>Note</b>\n\n[^a]: one\n[^b]: two', ['html', 'frontMatter', 'footnote']],
  ]
  for (const [text, expected] of cases) {
    assert.deepEqual([...exports.richBlocks(text)], expected, JSON.stringify(text))
  }
  console.log(`rich safety tests passed (${cases.length} cases)`)
}

main().catch(error => { console.error(error); process.exitCode = 1 })
