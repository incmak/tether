// The backlog's Markdown rules: every change keeps the other lines exactly as they were.
const { strict: assert } = require('node:assert')
const { readFileSync } = require('node:fs')
const { test } = require('node:test')
const { runInNewContext } = require('node:vm')
const ts = require('typescript')

const output = { exports: {} }
runInNewContext(ts.transpileModule(readFileSync('src/backlogItems.ts', 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText, { exports: output.exports })
const b = output.exports
const plain = value => JSON.parse(JSON.stringify(value))

for (const stamp of ['2026-11-22 02:10 +0530', '2026-11-01 01:30 -04:00']) {
  test(`Backlog shows the result and author of a Done line with ${stamp}`, () => {
    const raw = `  - Done: ${stamp} · fixed in abc123 (codex · pane %12)`
    const [row] = plain(b.parseBacklog(`- [x] Old #B7\n${raw}`))
    assert.equal(row.status.text, 'fixed in abc123')
    assert.deepEqual(row.status.source, { agent: 'codex', pane: '%12' })
    assert.equal(row.status.raw, raw)
  })
}

const file = '- [ ] Mine\n  - why\n  - [x] sub\n- [x] Old\n\nfree text\n\n## tether\n- [ ] Fix (codex · tmux $3 · pane %12 · chat 019a)\n'
const rows = plain(b.parseBacklog(file))
assert.deepEqual(rows.map(row => row.kind), ['item', 'item', 'note', 'note', 'item'])
assert.equal(rows[0].details.length, 2)
assert.equal(rows[0].details[1].done, true)
assert.equal(rows[2].heading, false)
assert.equal(rows[3].heading, true)
assert.equal(rows[3].text, 'tether')
assert.equal(rows[4].text, 'Fix')
assert.deepEqual(rows[4].source, { agent: 'codex', tmux: '$3', pane: '%12', chat: '019a' })
assert.equal(plain(b.parseBacklog('- [ ] (codex)'))[0].text, '(codex)', 'A whole line in brackets is the item')
const twins = plain(b.parseBacklog('- [ ] Same\n- [ ] Same\n'))
assert.notEqual(twins[0].id, twins[1].id, 'Equal lines keep their own row')
assert.deepEqual(plain(b.parseBacklog('* [X] Star'))[0].done, true)

assert.equal(b.addItem(' New\nline ')(''), '- [ ] New line\n')
assert.equal(b.addItem('New')('- [ ] A\n'), '- [ ] A\n- [ ] New\n')
assert.equal(b.addItem('New')('- [ ] A'), '- [ ] A\n- [ ] New\n')
assert.equal(b.addItem('New')('- [ ] A\n\n## x\n- [ ] B\n'), '- [ ] A\n- [ ] New\n\n## x\n- [ ] B\n')
assert.equal(b.addItem('New')('## x\n- [ ] B\n'), '- [ ] New\n\n## x\n- [ ] B\n')

assert.equal(b.setDone('- [ ] Mine', 0, true)(file), file.replace('- [ ] Mine', '- [x] Mine'))
assert.equal(b.setDone('  - [x] sub', 2, false)(file), file.replace('  - [x] sub', '  - [ ] sub'))
assert.equal(b.setDone('- [ ] Gone', 0, true)(file), null, 'A line that is gone is not guessed')
assert.equal(b.setDone('- [ ] Same', 1, true)('- [ ] Same\n- [ ] Same\n'), '- [ ] Same\n- [x] Same\n', 'The nearest twin changes')
assert.equal(b.setDone('- [ ] Mine', 0, true)('- [ ] Agent\n' + file), '- [ ] Agent\n' + file.replace('- [ ] Mine', '- [x] Mine'), 'The line is found after a shift')

const fix = plain(b.parseBacklog(file))[4]
assert.equal(b.rewordItem(fix, ' Fixed\nit ')(file), file.replace('- [ ] Fix (codex', '- [ ] Fixed it (codex'), 'Rewording keeps who added it')

const removed = b.blockOf(file, '- [ ] Mine', 0)
assert.deepEqual(plain(removed.lines), ['- [ ] Mine', '  - why', '  - [x] sub'])
const without = b.removeItem('- [ ] Mine', 0)(file)
assert.equal(without, file.replace('- [ ] Mine\n  - why\n  - [x] sub\n', ''), 'Details go with their item')
assert.equal(b.restoreItem(removed)(without), file, 'Undo puts it back')
const fixBlock = b.blockOf(file, fix.raw, fix.line)
assert.equal(b.restoreItem(fixBlock)(b.removeItem(fix.raw, fix.line)(file)), file, 'Undo after its heading')

const moving = '- [ ] A\n  - a1\n- [ ] B\n- [ ] C\n'
assert.equal(b.moveItem('- [ ] A', 0, '- [ ] C', 3, true)(moving), '- [ ] B\n- [ ] C\n- [ ] A\n  - a1\n', 'Down, with its details')
assert.equal(b.moveItem('- [ ] C', 3, '- [ ] A', 0, false)(moving), '- [ ] C\n- [ ] A\n  - a1\n- [ ] B\n', 'Up')
assert.equal(b.moveItem('- [ ] C', 3, '- [ ] A', 0, true)(moving), '- [ ] A\n  - a1\n- [ ] C\n- [ ] B\n', 'After a block')
assert.equal(b.moveItem('- [ ] A', 0, '- [ ] A', 0, true)(moving), moving, 'Onto itself')
assert.equal(b.moveItem('- [ ] A', 0, '- [ ] Gone', 0, true)(moving), null)
assert.equal(b.moveItem('- [ ] A', 0, '- [ ] Z', 3, false)('- [ ] A\n\n## x\n- [ ] Z\n'), '\n## x\n- [ ] A\n- [ ] Z\n', 'Into another group')

const groups = plain(b.openGroups(b.parseBacklog('- [ ] In\n\n## a\n- [x] Done\n\n## b\n- [ ] Open\n')))
assert.deepEqual(groups.map(group => group.heading && group.heading.text), [null, 'b'], 'A group with nothing open is hidden')
// IDs and status: the same rules as server/backlog.py (test_backlog.py uses the same text).
const unnumbered = '- [ ] One #B7\n- [ ] Two\n  - [ ] sub step\n\n## p\n* [x] Three\n'
const numbered = '- [ ] One #B7\n- [ ] Two #B8\n  - [ ] sub step\n\n## p\n* [x] Three #B9\n'
assert.equal(b.withIds(unnumbered), numbered)
assert.equal(b.withIds(numbered), numbered, 'IDs stay')
assert.equal(b.withIds('- [ ] A  \n'), '- [ ] A #B1\n')
assert.equal(b.withIds('- [ ] Old #B2\n- [ ] New\n', 9), '- [ ] Old #B2\n- [ ] New #B9\n', 'the server next_id counts IDs that left the list')
assert.equal(b.withIds('- [ ] Old #B12\n- [ ] New\n', 9), '- [ ] Old #B12\n- [ ] New #B13\n')
assert.equal(b.keptLength('- [x] Done\n  - why\n\n  - more\n- [ ] Open\n'), '- [ ] Open\n'.length, 'finished items and their details can move to DONE.md')
assert.equal(b.keptLength('- [ ] Open\n  - [x] sub\n'), '- [ ] Open\n  - [x] sub\n'.length, 'a finished detail line stays with its open item')
const tracked = '- [ ] Fix (codex · pane %12 · chat 019a) #B12\n  - Doing: claude · tmux $3 · pane %40 · chat abcd\n  - why\n- [x] Old #B7\n  - Done: fixed in 1234abc (claude · chat ef)\n'
const [open, old] = plain(b.parseBacklog(tracked))
assert.equal(open.text, 'Fix')
assert.equal(open.ref, 'B12')
assert.deepEqual(open.source, { agent: 'codex', pane: '%12', chat: '019a' })
assert.deepEqual([open.status.kind, open.status.source], ['doing', { agent: 'claude', tmux: '$3', pane: '%40', chat: 'abcd' }])
assert.deepEqual(open.details.map(detail => detail.text), ['why'], 'A status line is not a detail')
assert.deepEqual([old.ref, old.status.kind, old.status.text, old.status.source], ['B7', 'done', 'fixed in 1234abc', { agent: 'claude', chat: 'ef' }])
assert.equal(plain(b.parseBacklog('- [ ] #B5'))[0].ref, undefined, 'A bare ID is the text')
assert.equal(b.rewordItem(open, 'Fix it')(tracked), tracked.replace('- [ ] Fix (', '- [ ] Fix it ('), 'Rewording keeps the ID')
assert.equal(b.startItem(open.raw, 0, 'claude · pane %41')(tracked), tracked.replace('pane %40 · chat abcd', 'pane %41').replace('claude · tmux $3 · ', 'claude · '), 'A new send replaces the old')
assert.equal(b.startItem('- [x] Old #B7', 3, 'codex')(tracked), tracked.replace('  - Done: fixed in 1234abc (claude · chat ef)\n', '  - Doing: codex\n'))
const withTarget = '- [ ] Speed up open #B27\n  - Target: chat opens under 1 s on 3G\n  * Target: Linux test host\n  - check HTTP/2\n  - Target:\n'
const [targeted] = plain(b.parseBacklog(withTarget))
assert.equal(targeted.target, 'chat opens under 1 s on 3G', 'Target line is parsed out of details')
assert.deepEqual(targeted.details.map(detail => detail.text), ['Target: Linux test host', 'check HTTP/2'], 'Escaped star Target detail stays a detail')
assert.equal(b.startItem(targeted.raw, 0, 'claude · pane %9')(withTarget),
  '- [ ] Speed up open #B27\n  - Doing: claude · pane %9\n  - Target: chat opens under 1 s on 3G\n  * Target: Linux test host\n  - check HTTP/2\n  - Target:\n', 'startItem preserves the target')
const sendOut = { exports: {} }
runInNewContext(ts.transpileModule(readFileSync('src/backlogSend.ts', 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText, { exports: sendOut.exports, require: name => { assert.equal(name, './delivery'); return {} } })
assert.equal(
  sendOut.exports.itemPrompt(targeted, 'backlog-cli'),
  'Backlog item B27: Speed up open\n- Target: chat opens under 1 s on 3G\n- Target: Linux test host\n- check HTTP/2\n\nWhen it is finished, run `backlog-cli done B27 "what you did: the commit, PR or outcome"`.',
  'itemPrompt includes the target',
)
console.log('Backlog: parsing, add, tick, reword, delete, undo, move, groups, IDs, status and target passed')

test('A Needs line lists what an item waits on; only a done item frees it (B1458)', () => {
  const text = '- [ ] Base #B1\n- [x] Done one #B2\n- [ ] Top #B3\n  - Needs: B1, B2, B8, B9\n  - why\n  * Needs: B1\n'
    + '  - Needs: access to B1 logs\n- [x] Old top #B4\n  - Needs: B1\n'
  const rows = plain(b.parseBacklog(text, ['B8']))
  const top = rows.find(row => row.ref === 'B3')
  assert.deepEqual(top.needs, ['B1', 'B2', 'B8', 'B9'])
  assert.deepEqual(top.waiting, ['B1', 'B9'], 'open B1 and deleted B9 hold it; ticked B2 and archived-done B8 do not')
  assert.deepEqual(top.details.map(detail => detail.text), ['why', 'Needs: B1', 'Needs: access to B1 logs'],
    'an escaped star line and a note that only mentions an ID stay details')
  assert.equal(rows.find(row => row.ref === 'B4').waiting, undefined, 'a finished item waits on nothing')
  assert.deepEqual(plain(b.parseBacklog(text)).find(row => row.ref === 'B3').waiting, ['B1', 'B8', 'B9'],
    'without the server list, an archived item counts as not done')
  const ready = plain(b.parseBacklog(text.replace('- [ ] Base #B1', '- [x] Base #B1').replace(', B9', ''), ['B8']))
  assert.deepEqual(ready.find(row => row.ref === 'B3').waiting, [])
})
