const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { test } = require('node:test')
const ts = require('typescript')

function load(file, deps = {}) {
  const mod = new module.constructor(file)
  mod.require = name => deps[name] ?? {}
  mod._compile(ts.transpileModule(readFileSync(file, 'utf8'), { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
  } }).outputText, file)
  return mod.exports
}

const items = load('src/backlogItems.ts')
const search = load('src/search.ts')
const { itemTabs } = load('src/factoryModel.ts', { './backlogItems': items })
const { searchIndex } = load('src/Sidebar.tsx', { './search': search, react: require('react') })
const pane = (id, name, extra = {}) => ({ id, pane_name: name, label: 'Tether', tmux_session: '$9', agent: 'claude', ...extra })
const source = { agent: 'claude', pane: '%165', chat: 'chat-x' }
const reused = pane('%165', 'Unrelated', { thread: 'chat-y' })
const resumed = pane('%230', 'Tether Bugs', { thread: source.chat, reviewers: ['%231'], reviewers_paused: ['%232'] })
const rows = items.parseBacklog([
  '- [ ] Fix touch input #B606',
  '  - Doing: claude · tmux $9 · pane %165 · chat chat-x',
  '  - Worker tab: Diagnostics.',
  '  - Snowflake',
  '- [ ] Tune sound #B607',
  '- [x] Finished #B608',
  '  - Doing: claude · pane %608',
].join('\n'))

test('source resolution uses the chat when present and the pane only without a chat', () => {
  const { tabOfSource } = items
  assert.equal(tabOfSource(source, [reused, resumed]), resumed, 'a resumed chat can have a new pane ID')
  assert.equal(tabOfSource(source, [reused]), undefined, 'tmux can reuse a pane ID')
  assert.equal(tabOfSource(source, [{ ...reused, thread: null }]), undefined, 'an unknown chat does not prove a match')
  assert.equal(tabOfSource({ ...source, chat: undefined }, [reused, resumed]), reused, 'legacy record has only a pane ID')
  assert.equal(tabOfSource(source, [pane('%91', 'Another tab', { thread: 'chat-z' })]), undefined, 'closed chat is absent')
  assert.equal(tabOfSource({ agent: 'claude', chat: source.chat }, [resumed]), resumed, 'a chat record needs no pane ID')
  assert.equal(tabOfSource(undefined, [resumed]), undefined)
})

test('open items link Doing tabs, reviewers, named tabs and tabs in the notes', () => {
  const links = itemTabs([
    resumed, reused, pane('%231', 'Review'), pane('%232', 'Paused review'),
    pane('%607', 'B607 Audio'), pane('%17', 'Audio', { brief: { name: 'B607 Tune levels' } }), pane('%77', 'Diagnostics'),
    pane('%608', 'B608 Old'), pane('%222', 'B607 Advisor', { role: 'advisor' }), pane('%333', 'B607 Shell', { agent: 'shell' }),
  ], rows)
  assert.deepEqual([...links].map(([id, entries]) => [id, entries.map(({ ref, why }) => [ref, why])]), [
    ['%230', [['B606', 'doing']]], ['%77', [['B606', 'notes']]], ['%607', [['B607', 'named']]], ['%17', [['B607', 'named']]],
    ['%231', [['B606', 'reviews']]], ['%232', [['B606', 'reviews']]],
  ])
  assert.equal(links.get('%230')[0].title, 'Fix touch input')
})

test('the tab search index matches the linked ID and title but leaves out the details', () => {
  const sessions = [{ id: '$9', name: 'Tether', dir: '/apps/tether', panes: [reused, resumed] }]
  const prefs = { groups: [], groupOf: {} }
  const links = new Map([...itemTabs([reused, resumed], rows)].map(([id, entries]) => [id, entries.flatMap(({ ref, title }) => [ref, title])]))
  const [linked] = searchIndex(sessions, [], prefs, undefined, links)
  const [plain] = searchIndex(sessions, [], prefs)
  for (const query of ['606', 'b606', 'touch', 'touch tether']) {
    const words = search.searchWords(query)
    assert.deepEqual([...search.matchSessions(linked, words).get('$9').tabScores.keys()], ['%230'], query)
    assert.equal(search.matchSessions(plain, words).size, 0, query)
  }
  assert.equal(search.matchSessions(linked, ['snowflake']).size, 0)
  // Linked texts match as substrings only, not with a typo.
  assert.equal(search.matchSessions(linked, ['tuoch']).size, 0)
})

test('the tab on a reopened item’s Done line does not take a link by name', () => {
  const reopened = items.parseBacklog('- [ ] Reopened #B19\n  - Done: corrected (claude · pane %9)')
  const finisher = pane('%9', 'B19 finished')
  const worker = pane('%10', 'B19 changes')
  assert.deepEqual([...itemTabs([finisher, worker], reopened).keys()], ['%10'])
})
