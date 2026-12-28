// B331: foreignQueued keeps the Claude queue entries that this message box did not send. Real TS, no DOM.
const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const ts = require('typescript')

function load(file, modules) {
  const source = ts.transpileModule(readFileSync(file, 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText
  const module_ = { exports: {} }
  new Function('module', 'exports', 'require', source)(module_, module_.exports, name => modules[name])
  return module_.exports
}
const { foreignQueued, matchQueued, matchQueuedById } = load('src/queueMatch.ts', { './uploadPaths': load('src/uploadPaths.ts', {}) })

const entry = text => ({ text, time: null })
const local = text => ({ text, key: text.replace(/\s+/g, ' ').trim().slice(0, 80) })
const shown = (entries, mine) => foreignQueued(entries.map(entry), mine.map(local)).map(item => item.text)

// A local text inside a longer entry does not hide that entry (the review case).
assert.deepEqual(shown(['Do not run the tests until Friday', 'run the tests'], ['run the tests']), ['Do not run the tests until Friday'])
// A short local text never takes a longer entry, even when it is the only entry (round 2 review cases).
assert.deepEqual(shown(['run the tests after Friday'], ['run the tests']), ['run the tests after Friday'])
assert.deepEqual(shown(['check the logs for production'], ['check the logs']), ['check the logs for production'])
// Two prompts that share their first 80 characters: the exact text decides.
const head = 'x'.repeat(80)
assert.deepEqual(shown([`${head} first`, `${head} second`], [`${head} second`]), [`${head} first`])
// Each local bubble hides one entry only.
assert.deepEqual(shown(['again', 'again'], ['again']), ['again'])
assert.deepEqual(shown(['again', 'again'], ['again', 'again']), [])
// Whitespace and "! ls" vs "!ls" count as the same text.
assert.deepEqual(foreignQueued([{ ...entry('! ls  -la'), kind: 'queued' }, entry('other')], [local('!ls -la')]), [entry('other')])
// B1627: Claude queues "!ls" as "ls" and "!! ls" as "! ls" (captured on 2.1.358).
assert.deepEqual(shown(['echo one', '! echo two'], ['!echo one', '!! echo two']), [])
assert.deepEqual(matchQueued([entry('echo two'), entry('! echo two')], [local('!echo two'), local('!! echo two')]).matches, [entry('echo two'), entry('! echo two')])
assert.deepEqual(shown(['! echo two'], ['!echo two']), ['! echo two'])
assert.deepEqual(shown(['ls'], ['! ls']), [])
// B1558: after a turn, Claude puts a waiting "/plan TEXT" back in its queue as "Plan: TEXT" (2.1.358). Before that, it has the sent text.
assert.deepEqual(shown(['Plan: name one colour.', '/plan name one bird.'], ['/plan name one colour.', '/plan  name one bird.']), [])
assert.deepEqual(shown(['Plan: name one colour.'], ['/plan name one bird.']), ['Plan: name one colour.'])
assert.deepEqual(shown(['Plan:'], ['/plan']), ['Plan:'])
// Each command takes one entry, and the exact text comes first.
assert.deepEqual(shown(['ls', 'ls'], ['!ls']), ['ls'])
assert.deepEqual(matchQueued([entry('ls')], [local('!ls'), local('ls')]).matches, [undefined, entry('ls')])
// A plain prompt is not a command, a longer entry is not the command, and "!" alone takes nothing.
assert.deepEqual(shown(['! ls'], ['ls']), ['! ls'])
assert.deepEqual(shown(['ls the folder'], ['!ls']), ['ls the folder'])
assert.deepEqual(shown([''], ['!']), [''])
// Codex keeps the "!", so its entry without one is another prompt.
assert.deepEqual(matchQueued([{ ...entry('ls'), kind: 'queued' }], [local('!ls')]).matches, [undefined])
// Two long prompts that share their first 80 characters: only the same text hides an entry (round 3 review cases).
const start = 'Please check the deploy log for the share page and the files page, then list every error '
assert.deepEqual(shown([`${start}from Friday`], [`${start}from this tab`]), [`${start}from Friday`])
assert.deepEqual(shown([`${start}a`, `${start}b`], [`${start}b`]), [`${start}a`])
// Nothing local: every entry shows. Nothing queued: nothing shows.
assert.deepEqual(shown(['a', 'b'], []), ['a', 'b'])
assert.deepEqual(shown([], ['a']), [])
// Extra fields such as id pass through.
assert.deepEqual(foreignQueued([{ id: 7, text: 'a', time: 't' }], []), [{ id: 7, text: 'a', time: 't' }])

const cut = { ...entry('check\n the logs …'), partial: true, kind: 'steer' }
const exact = { ...entry('check the logs now'), kind: 'queued' }
const mine = local('check the logs now')
assert.deepEqual(matchQueued([cut], [mine]), { foreign: [], matches: [cut] })
assert.deepEqual(matchQueued([entry('check the logs')], [mine]), {
  foreign: [entry('check the logs')], matches: [undefined],
})
assert.deepEqual(matchQueued([cut, exact], [mine]), { foreign: [cut], matches: [exact] })
assert.deepEqual(matchQueued([cut, exact], [local('check the logs later'), local('other'), mine]), {
  foreign: [], matches: [cut, undefined, exact],
})
// A prefix match for an earlier bubble cannot consume a later bubble's exact match.
assert.deepEqual(matchQueued([cut], [mine, local('check the logs …')]), { foreign: [], matches: [undefined, cut] })
const cutToken = { ...entry('https://example.com/tra…'), partial: true, kind: 'rejected' }
assert.deepEqual(matchQueued([cutToken], [local('https://example.com/transcript')]), {
  foreign: [], matches: [cutToken],
})
// B638 review 1: words after a clipped URL. The server's prefix ends at the clip, so the text after it does not block a match.
const midUrl = { ...entry('fix https://example.com/keeps/going/an… and then fix it'), partial: true, kind: 'rejected', prefix: 'fix https://example.com/keeps/going/an' }
assert.deepEqual(matchQueued([midUrl], [local('fix https://example.com/keeps/going/and/going/further and then fix it')]), {
  foreign: [], matches: [midUrl],
})
// Another send with the same start after the clip point does not match a different start.
assert.deepEqual(matchQueued([midUrl], [local('fix https://example.com/other and then fix it')]), {
  foreign: [midUrl], matches: [undefined],
})
const emptyPrefix ={ ...entry('…'), partial: true, kind: 'rejected' }
assert.deepEqual(matchQueued([emptyPrefix], [mine]), { foreign: [emptyPrefix], matches: [undefined] })

// B1629: Claude queues a message of only uploaded pictures as labels. The bubble holds the paths.
const upload = name => `/srv/example/mobile-tmux/uploads/${name}-image.png`
assert.deepEqual(shown(['[Image #4]'], [upload('a')]), [])
assert.deepEqual(shown(['[Image #4] [Image #5]'], [`${upload('a')} ${upload('b')}`]), [])
// The number of pictures must agree, and each bubble hides one entry.
assert.deepEqual(shown(['[Image #4] [Image #5]'], [upload('a')]), ['[Image #4] [Image #5]'])
assert.deepEqual(shown(['[Image #4]', '[Image #5]'], [upload('a')]), ['[Image #5]'])
// Words beside a picture, or another file, are not a picture-only message.
assert.deepEqual(shown(['[Image #4]'], [`look ${upload('a')}`]), ['[Image #4]'])
assert.deepEqual(shown(['look [Image #4]'], [upload('a')]), ['look [Image #4]'])
assert.deepEqual(shown(['[Image #4]'], ['/tmp/image.png']), ['[Image #4]'])

// B1942: a direct-tab bubble that knows its entry id takes only that entry, even with equal texts.
const a = { id: 'a', text: 'hi', time: null, kind: 'queued' }, b = { id: 'b', text: 'hi', time: null, kind: 'queued' }
assert.deepEqual(matchQueuedById([a, b], [{ text: 'hi', queueId: 'b' }, { text: 'hi' }]), { foreign: [], matches: [b, a] })
// Its entry has left the queue: it takes no other entry with the same text.
assert.deepEqual(matchQueuedById([a], [{ text: 'hi', queueId: 'b' }]), { foreign: [a], matches: [undefined] })
// Without ids it matches as matchQueued does.
assert.deepEqual(matchQueuedById([a, b], [{ text: 'hi' }]), matchQueued([a, b], [{ text: 'hi' }]))

console.log('ok test_queue_match')
