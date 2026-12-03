const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ts = require('typescript')

async function main() {
  const packages = ['react-markdown', 'remark-gfm', 'rehype-raw', 'rehype-sanitize']
  const modules = await Promise.all(packages.map(name => import(name)))
  const imports = Object.fromEntries(packages.map((name, index) => [name, modules[index]]))
  const exports = {}
  const { outputText } = ts.transpileModule(readFileSync(`${__dirname}/src/DocPreview.tsx`, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  })
  runInNewContext(outputText, { exports, require: name => imports[name] ?? require(name) })
  const render = text => renderToStaticMarkup(React.createElement(exports.default, { text, onSource: () => {} }))

  const teams = render(`# Teams draft: UAT release v0.2.144 (late post, not sent)

Channel: Example / "Deployments and Releases". Waiting for approval.

<p><b>UAT release v0.2.144</b> (28–29 Nov 2026): pipeline, backend.</p>
<p><b>What changed</b></p>
<ul>
<li>Compare: documents &gt; Tags.</li>
</ul>
<p><b>GitHub releases</b></p>
<ul>
<li><a href="https://github.com/example/repo/releases/tag/v0.2.144">pipeline v0.2.144</a></li>
</ul>`)
  assert.match(teams, /^<article class="text-viewer-doc">/)
  assert.match(teams, /<h1>Teams draft: UAT release v0\.2\.144 \(late post, not sent\)<\/h1>/)
  assert.match(teams, /Waiting for approval\./)
  assert.deepEqual([...teams.matchAll(/<b>(.*?)<\/b>/g)].map(match => match[1]), ['UAT release v0.2.144', 'What changed', 'GitHub releases'])
  assert.match(teams, /<li>Compare: documents &gt; Tags\.<\/li>/)
  assert.match(teams, /<li><a href="https:\/\/github\.com\/example\/repo\/releases\/tag\/v0\.2\.144" target="_blank" rel="noopener noreferrer">pipeline v0\.2\.144<\/a><\/li>/)

  // Deep nesting overflows the HTML parser's stack. Preview must show its note and the Source button, not throw to the app.
  for (const deep of ['<div>'.repeat(200000), '<p>' + '<b><i>'.repeat(100000) + 'x']) {
    const shown = render(deep)
    assert.match(shown, /role="alert"/)
    assert.match(shown, /Preview cannot show this file/)
    assert.match(shown, /<button type="button" class="secondary sm">Show Source<\/button>/)
  }

  const inline = render('Press <kbd>Ctrl</kbd>+<kbd>K</kbd> and <b>bold</b>, then <b>again</b>.\n\n<details><summary>More</summary>Hidden text</details>')
  assert.match(inline, /Press <kbd>Ctrl<\/kbd>\+<kbd>K<\/kbd> and <b>bold<\/b>, then <b>again<\/b>\./)
  assert.match(inline, /<details><summary>More<\/summary>Hidden text<\/details>/)

  const restrictions = render('<a href="mailto:test@example.com">Mail</a> [HTTP](http://example.com) [Local](./notes.md) <a href="//example.com">Relative</a>\n\n<table><tr><td>Cell</td></tr></table>\n\n- [x] Done\n- [ ] Pending')
  assert.match(restrictions, /<a href="mailto:test@example\.com" target="_blank" rel="noopener noreferrer">Mail<\/a>/)
  assert.match(restrictions, /<a href="http:\/\/example\.com" target="_blank" rel="noopener noreferrer">HTTP<\/a>/)
  assert.match(restrictions, /<span class="doc-link" title="\.\/notes\.md">Local<\/span>/)
  assert.match(restrictions, /<span class="doc-link" title="\/\/example\.com">Relative<\/span>/)
  assert.match(restrictions, /<div class="doc-table"><table><tbody><tr><td>Cell<\/td><\/tr><\/tbody><\/table><\/div>/)
  assert.match(restrictions, /<input type="checkbox" disabled="" checked=""\/>\s*Done/)
  assert.match(restrictions, /<input type="checkbox" disabled=""\/>\s*Pending/)

  const hostile = [
    '<script>alert(1)</script>',
    '<img src=x onerror=alert(1)>',
    '<a href="javascript:alert(1)">x</a>',
    '<iframe src=https://example.com>',
    '<style>body{display:none}</style>',
    '<form action=/x><input name=a><button>Go</button></form>',
    '<form action=/y><input type="checkbox" checked><button>Submit</button></form>',
    '<p style="position:fixed;inset:0">x</p>',
    '<a id="location" name="top">x</a>',
    '<svg onload=alert(1)>',
    '<object data="https://example.com/test"></object>',
    '<embed src="https://example.com/test">',
    '<base href="https://example.com/">',
    '<meta http-equiv=refresh content="0;url=https://example.com/">',
    '<picture><source srcset="https://example.com/test.webp"><img src="https://example.com/test.png" alt="Diagram"></picture>',
  ]
  for (const input of hostile) {
    const html = render(input)
    assert.doesNotMatch(html, /<(?:script|style|iframe|object|embed|form|input|button|base|meta|svg|img|source)\b/i, input)
    assert.doesNotMatch(html, /\s(?:on[\w-]+|style|src|srcset)\s*=/i, input)
    assert.doesNotMatch(html, /\shref="javascript:/i, input)
  }
  assert.match(render(hostile[1]), /<span class="doc-image" title="x">Image<\/span>/)
  assert.match(render(hostile.at(-1)), /<span class="doc-image"[^>]*>Diagram<\/span>/)
  const clobber = render('<a id="location" name="top">x</a> <a href="https://example.com" id="history" name="status">y</a>')
  assert.match(clobber, /<span class="doc-link"[^>]* id="user-content-location" name="user-content-top">x<\/span>/)
  assert.match(clobber, /<a href="https:\/\/example\.com" id="user-content-history" name="user-content-status"/)
  console.log('doc preview tests passed')
}

main().catch(error => { console.error(error); process.exitCode = 1 })
