// B1887: a message that starts with "!" runs as a shell command in Claude and Codex. In Antigravity it goes to the model
// as a normal message, so its composer must show no shell mode. Renders the real Composer.tsx with stubbed children.
const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const load = (file, imports) => {
  const code = ts.transpileModule(readFileSync(`src/${file}`, 'utf8'), { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
  const mod = {}
  runInNewContext(code, { exports: mod, matchMedia: () => ({ matches: false }), window: { matchMedia: () => ({ matches: false }) }, navigator: {}, localStorage: { getItem: () => null }, require: name => {
    if (['react', 'react/jsx-runtime', 'lucide-react'].includes(name)) return require(name)
    return imports[name] ?? {}
  } })
  return mod
}
const terminal = load('terminalText.ts', {})
const shell = load('shellCommand.ts', { './terminalText': terminal })
const none = () => null
const { Composer } = load('Composer.tsx', {
  './terminalText': terminal, './shellCommand': shell,
  './paneState': { shortFolder: folder => folder }, './keys': { keyLabel: key => key }, './history': { history: () => [], loadHistory() {}, remember() {} },
  './Sidebar': { chatTitle: () => 'Fixture' }, './AttachMenu': { useAttachMenu: () => ({ inputs: 'ATTACH-INPUTS', button: 'ATTACH-BUTTON', menu: null }) },
  './composerMorph': { useComposerMorph() {} }, './Suggest': { Suggestions: none }, './ImageViewer': { ImageViewer: none }, './Pasted': { PasteChip: none },
  './captainState': { CaptainSender: React.createContext(null) }, './useDictation': { useDictation: () => ({}) }, './host': { useHost: () => 'Test server' }, './wheelSideways': { wheelSideways() {} },
})
const render = (agent, draft) => renderToStaticMarkup(React.createElement(Composer, {
  api() {}, pane: { id: '%1', agent, dir: '/srv/project', writable: true }, thread: 't1', disabled: false, draft, setDraft() {}, recoverable: [], onRecover() {}, onSend() {}, onStop() {},
}))
const WORDING = [/shell-mode/, /Shell mode/, /shell-prompt/, /aria-label="Shell command"/, /aria-label="Run command"/, /Runs on Test server/]

for (const agent of ['claude', 'codex']) {
  const html = render(agent, '!ls')
  for (const words of WORDING) assert.match(html, words, `${agent} keeps shell mode`)
  assert.doesNotMatch(html, /ATTACH-INPUTS/, `${agent}: a shell command takes no files`)
  assert.match(render(agent, ''), /<kbd>!<\/kbd> shell/, `${agent} keeps the ! key hint`)
}
for (const draft of ['!ls', '! ls -la', '!']) {
  const html = render('antigravity', draft)
  for (const words of WORDING) assert.doesNotMatch(html, words, `Antigravity shows no shell mode for ${JSON.stringify(draft)}`)
  assert.match(html, /aria-label="Send message"/)
  assert.match(html, /ATTACH-INPUTS/, 'Antigravity still takes files')
}
const empty = render('antigravity', '')
assert.doesNotMatch(empty, /<kbd>!<\/kbd>/, 'Antigravity has no ! key hint')
assert.match(empty, /<kbd>\/<\/kbd> commands/)

// The sent message: a shell line for Claude and Codex, a normal message for Antigravity.
const Root = ({ className, children }) => React.createElement('div', { className }, children)
const { Message } = load('Messages.tsx', {
  './terminalText': terminal, './shellCommand': shell, './SentImages': { sentContent: () => null },
  './injectedPrompt': { INTERRUPTED: new Map() }, '@assistant-ui/react': { MessagePrimitive: { Root, Parts: () => 'PARTS' } },
})
const bubble = (agent, text) => renderToStaticMarkup(React.createElement(Message, { id: '7', role: 'user', text, agent, api() {}, session: '%1' }))
for (const agent of ['claude', 'codex']) {
  assert.match(bubble(agent, '!ls'), /aria-label="Shell command"/)
  assert.match(bubble(agent, '! ` ls `'), /aria-label="Shell command result"/)
}
for (const text of ['!ls', '! ` ls `']) assert.equal(bubble('antigravity', text), '<div class="user-message">PARTS</div>')

// The "Check git status" starter in an empty chat: a shell command only where "!" runs one.
for (const agent of ['claude', 'codex']) assert.equal(shell.gitStatusStarter(agent), '!git status --short --branch')
assert.doesNotMatch(shell.gitStatusStarter('antigravity'), /^!/)
console.log('Shell mode shows for Claude and Codex only')
